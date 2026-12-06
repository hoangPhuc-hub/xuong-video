"""Hàng đợi sửa video: ghi chú web -> kế hoạch (local/CLI agent) -> dựng tách biệt -> xuất bản."""
from __future__ import annotations

import contextlib
import datetime
import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from pathlib import Path

from . import config as config_mod
from . import ff, music as music_mod, paths
from .creation_content import DraftError, NeedsInput, create_story
from .config import Config
from .devin_session import SessionError, resolve_session
from .schema import validate_script
from .script_writer import extract_json_object

JOB_STATES = {"queued", "running", "succeeded", "failed", "need_user",
              "cancelled"}
_ACTIVE = {"queued", "running"}
REVIEW_BY_STATE = {
    "queued": "dang_sua", "running": "dang_sua",
    "succeeded": "cho_duyet", "failed": "sua_loi",
    "need_user": "can_hoi", "cancelled": "tra_lai",
}
REQUIRED_QA_IDS = {"do_dai", "tep_video", "co_tieng", "du_hinh", "phu_de",
                   "nguon", "do_to", "ghi_nguon"}

# đầu vào đã biết được seed sang bản làm việc (KHÔNG gồm out/, qa.json,
# contact PNG — những thứ đó bắt buộc phải được tạo mới trong việc)
_SEED_FILES = [
    "script.json", "config.toml", "factcheck.json", "credits.json",
    "visuals.json", "state.json", "timing.json",
    "subs_doc.ass", "subs_ngang.ass", "base_doc.mp4", "base_ngang.mp4",
]
_SEED_AUDIO_RE = re.compile(
    r"^(timeline\.json|voice\.wav|mix\.wav|mix\.json|premix\.wav|"
    r"scene_\d+\.mp3|scene_\d+\.words\.json)$")
_CLIP_RE = re.compile(r"^s\d+_c\d+\.mp4$")
_PUBLISH_FILES = [
    "script.json", "config.toml", "factcheck.json", "qa.json", "credits.json",
    "subs_doc.ass", "subs_ngang.ass", "visuals.json", "state.json",
    "timing.json", "base_doc.mp4", "base_ngang.mp4",
]
_CODEX_BUNDLED = ("/Applications/ChatGPT.app/Contents/Resources/codex-cli"
                  "/bin/codex")
_MARKER = "_publishing.json"

_SCENE_STEP = {"narration": "tts", "keyword": "subtitles",
               "visual_media": "visuals", "visual_query": "visuals",
               "visual_ids": "visuals", "visual_clips": "visuals"}
_SCENE_FIELDS = set(_SCENE_STEP)
_SECTION_STEP = {"tts": "tts", "subtitles": "subtitles",
                 "audio": "render", "music": "subtitles"}
_STEP_ORDER = ["validate", "tts", "visuals", "subtitles", "render", "qa",
               "contact"]

_SPEED_RE = re.compile(
    r"^\s*giọng(?:\s+đọc)?(?:\s+(?:đang\s+hơi\s+chậm\s+)?"
    r"(?:tăng\s+lên|giảm\s+xuống|tốc\s+độ))?\s*[x×]?\s*"
    r"(\d+(?:[.,]\d+)?)\s*[x×]?"
    r"(?:\s+thì\s+sẽ\s+ok\s+hơn)?[.!]?\s*$",
    re.IGNORECASE)
_INPUT_FILES = ("script.json", "config.toml", "factcheck.json")


class QueueError(RuntimeError):
    pass


def _now() -> str:
    return datetime.datetime.now().isoformat(timespec="seconds")


def _read_json(path: Path, default=None):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return default


def _atomic_write(path: Path, data: bytes) -> None:
    """Ghi qua tempfile duy nhất trong thư mục đích rồi os.replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".",
                             suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def _write_json(path: Path, data) -> None:
    _atomic_write(path, json.dumps(data, ensure_ascii=False, indent=2)
                  .encode("utf-8"))


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _status_path(vdir: Path) -> Path:
    return vdir / "status.json"


def _reject_symlink_ancestors(base: Path, *components: str) -> None:
    """Không ghi qua symlink: versions/revisions/out/audio/clips/... phải là
    thư mục thật trong vdir."""
    p = base
    for comp in components:
        p = p / comp
        if p.is_symlink():
            raise QueueError(f"{p} là symlink — từ chối ghi ra ngoài")


def _input_hashes(d: Path) -> dict:
    return {rel: (_sha256(d / rel)
                  if (d / rel).is_file() and not (d / rel).is_symlink()
                  else None)
            for rel in _INPUT_FILES}


def _set_review(vdir: Path, status: str, note: str, hist_extra: dict) -> None:
    st = _read_json(_status_path(vdir)) or {}
    history = st.get("history", [])
    history.append({"status": status, "note": note, "at": _now(),
                    **hist_extra})
    _write_json(_status_path(vdir), {
        "status": status, "note": note,
        "updated_at": _now(), "history": history})


def _copy_file(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=dst.parent, prefix=dst.name + ".",
                             suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as fh, open(src, "rb") as sf:
            shutil.copyfileobj(sf, fh, 1 << 20)
        os.replace(tmp, dst)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def _safe_seed_copy(src: Path, dst: Path) -> None:
    if src.is_file() and not src.is_symlink():
        _copy_file(src, dst)


def _seed_work(src_vdir: Path, work: Path, slug: str) -> None:
    """Chép CHỈ các đầu vào đã biết; bỏ out/, qa.json, contact PNG để việc
    phải tạo mới đầu ra thật."""
    work.mkdir(parents=True, exist_ok=True)
    for rel in _SEED_FILES:
        _safe_seed_copy(src_vdir / rel, work / rel)
    adir = src_vdir / "audio"
    if adir.is_dir() and not adir.is_symlink():
        for f in sorted(adir.iterdir()):
            if _SEED_AUDIO_RE.match(f.name):
                _safe_seed_copy(f, work / "audio" / f.name)
    cdir = src_vdir / "clips"
    if cdir.is_dir() and not cdir.is_symlink():
        _safe_seed_copy(cdir / "manifest.json",
                        work / "clips" / "manifest.json")
        for fmt in ("doc", "ngang"):
            sub = cdir / fmt
            if not sub.is_dir() or sub.is_symlink():
                continue
            for f in sorted(sub.iterdir()):
                if _CLIP_RE.match(f.name) or f.name == "list.txt":
                    _safe_seed_copy(f, work / "clips" / fmt / f.name)


def _snapshot_version(vdir: Path, slug: str, *,
                      source: Path | None = None) -> int:
    """Chép input+output đã biết từ `source` vào vdir/versions/v<n> đỉnh;
    trả n. Không bao giờ lồng versions vào trong snapshot."""
    src = source or vdir
    vroot = vdir / "versions"
    _reject_symlink_ancestors(vdir, "versions")
    vroot.mkdir(exist_ok=True)
    existing = [int(p.name[1:]) for p in vroot.iterdir()
                if p.is_dir() and p.name[1:].isdigit()]
    n = max(existing, default=0) + 1
    vdir_n = vroot / f"v{n}"
    vdir_n.mkdir()          # mục tiêu mới, không ghi đè
    names = list(_SEED_FILES) + ["qa.json", "status.json"]
    names += sorted(paths.CONTACT_NAMES)
    out = src / "out"
    if out.is_dir() and not out.is_symlink():
        for fmt in ("doc", "ngang"):
            names.append(f"out/{slug}_{fmt}.mp4")
    for rel in names:
        _safe_seed_copy(src / rel, vdir_n / rel)
    adir = src / "audio"
    if adir.is_dir() and not adir.is_symlink():
        for f in sorted(adir.iterdir()):
            if _SEED_AUDIO_RE.match(f.name):
                _safe_seed_copy(f, vdir_n / "audio" / f.name)
    cdir = src / "clips"
    if cdir.is_dir() and not cdir.is_symlink():
        _safe_seed_copy(cdir / "manifest.json",
                        vdir_n / "clips" / "manifest.json")
        for fmt in ("doc", "ngang"):
            sub = cdir / fmt
            if not sub.is_dir() or sub.is_symlink():
                continue
            for f in sorted(sub.iterdir()):
                if _CLIP_RE.match(f.name):
                    _safe_seed_copy(f, vdir_n / "clips" / fmt / f.name)
    return n


def _earliest_step(plan: dict) -> str:
    idx = len(_STEP_ORDER) - 1
    for sec in (plan.get("settings") or {}):
        step = _SECTION_STEP.get(sec)
        if step:
            idx = min(idx, _STEP_ORDER.index(step))
    for sc in (plan.get("scenes") or []):
        for field in sc:
            step = _SCENE_STEP.get(field)
            if step:
                idx = min(idx, _STEP_ORDER.index(step))
    return _STEP_ORDER[idx]


def _job_view(job: dict | None) -> dict | None:
    """Bản sao job đưa ra web/API: cắt trường nội bộ như _devin_binding."""
    if job is None:
        return None
    view = dict(job)
    view.pop("_devin_binding", None)
    return view


def speed_note_plan(note: str) -> dict | None:
    """Kế hoạch cục bộ chỉ cho ghi chú khớp toàn phần về tốc độ giọng.
    Mọi câu khác (phủ định, nhiều yêu cầu, mơ hồ) trả None -> backend AI."""
    m = _SPEED_RE.match(note or "")
    if not m:
        return None
    try:
        factor = float(m.group(1).replace(",", "."))
    except ValueError:
        return None
    if not 0.5 <= factor <= 2.0:
        return {"status": "need_user", "summary": "", "changes": [],
                "question": f"Hệ số giọng {factor} nghe bất thường — ý bạn là "
                            f"x{factor} hay mức khác?"}
    pct = round((factor - 1.0) * 100)
    rate = f"{pct:+d}%"
    return {"status": "done",
            "summary": f"Đặt tốc độ giọng {rate} (x{factor:g}) cho video này",
            "changes": [f"tts.rate = {rate}"],
            "settings": {"tts": {"rate": rate}}, "scenes": []}


def normalize_settings(settings: dict) -> dict:
    """Flat web keys -> {section: {key: value}} (theo allowlist)."""
    out: dict[str, dict] = {}
    for key, value in (settings or {}).items():
        if key in ("rate", "voice"):
            sec, k = "tts", key
        elif key == "music_file":
            sec, k = "music", "file"
        elif "." in key:
            sec, k = key.split(".", 1)
        else:
            raise QueueError(f"Khoá cài đặt không biết: {key!r}")
        out.setdefault(sec, {})[k] = value
    return out


def settings_plan(settings: dict) -> dict:
    flat = [f"{s}.{k} = {v}" for s, kv in settings.items()
            for k, v in kv.items()]
    return {"status": "done",
            "summary": "Đổi cài đặt: " + ", ".join(flat),
            "changes": flat, "settings": settings, "scenes": []}


def validate_plan(plan) -> dict:
    """Kiểm giao kèo kế hoạch; trả plan đã chuẩn hoá hoặc raise QueueError."""
    if not isinstance(plan, dict):
        raise QueueError("kế hoạch không phải đối tượng JSON")
    allowed = {"status", "summary", "changes", "question", "settings",
               "scenes"}
    extra = set(plan) - allowed
    if extra:
        raise QueueError(f"kế hoạch có khoá lạ: {sorted(extra)}")
    status = plan.get("status")
    if status not in ("done", "need_user", "failed"):
        raise QueueError(f"kế hoạch có status không hợp lệ: {status!r}")
    out = {"status": status,
           "summary": plan.get("summary") or "",
           "changes": plan.get("changes") or [],
           "settings": {}, "scenes": []}
    if not isinstance(out["summary"], str):
        raise QueueError("kế hoạch: 'summary' phải là chuỗi")
    if not isinstance(out["changes"], list) or not all(
            isinstance(c, str) for c in out["changes"]):
        raise QueueError("kế hoạch: 'changes' phải là danh sách chuỗi")
    if status == "need_user":
        q = plan.get("question")
        if not isinstance(q, str) or not q.strip():
            raise QueueError("kế hoạch need_user thiếu 'question'")
        out["question"] = q
    if status == "done":
        settings = plan.get("settings") or {}
        scenes = plan.get("scenes") or []
        if not isinstance(settings, dict) or not isinstance(scenes, list):
            raise QueueError("kế hoạch: 'settings'/'scenes' sai kiểu")
        try:
            out["settings"] = config_mod.validate_overrides(settings)
        except config_mod.ConfigError as e:
            raise QueueError(f"kế hoạch: settings không hợp lệ — {e}")
        for item in scenes:
            if not isinstance(item, dict):
                raise QueueError("kế hoạch: mục 'scenes' phải là đối tượng")
            idx = item.get("index")
            if not isinstance(idx, int) or isinstance(idx, bool) or idx < 1:
                raise QueueError(
                    "kế hoạch: 'scenes[].index' phải là số nguyên >= 1")
            bad = set(item) - _SCENE_FIELDS - {"index"}
            if bad:
                raise QueueError(
                    f"kế hoạch: scenes cảnh {idx} có trường không được phép: "
                    f"{sorted(bad)}")
            out["scenes"].append(dict(item))
        if not out["settings"] and not out["scenes"]:
            raise QueueError("kế hoạch 'done' không có thay đổi nào")
    return out


def _current_value(cfg_eff: Config, sec: str, key: str):
    if sec == "music":
        return cfg_eff.music.file
    return getattr(getattr(cfg_eff, sec), key)


def _prune_noops(plan: dict, vdir: Path, cfg: Config) -> dict:
    """Bỏ thay đổi trùng giá trị hiện tại; lỗi khi không còn gì đổi."""
    eff = config_mod.for_video(cfg, vdir)
    settings = {}
    for sec, kv in plan["settings"].items():
        keep = {k: v for k, v in kv.items()
                if _current_value(eff, sec, k) != v}
        if keep:
            settings[sec] = keep
    script = _read_json(vdir / "script.json") or {}
    scenes_src = script.get("scenes") or []
    scenes = []
    for item in plan["scenes"]:
        i = item["index"]
        if i > len(scenes_src):
            raise QueueError(f"kế hoạch: không có cảnh {i} trong kịch bản")
        cur = scenes_src[i - 1]
        keep = {k: v for k, v in item.items()
                if k == "index" or cur.get(k) != v}
        if len(keep) > 1:
            scenes.append(keep)
    if not settings and not scenes:
        raise QueueError("no_actual_change")
    return {**plan, "settings": settings, "scenes": scenes}


def _apply_plan(vdir: Path, work: Path, plan: dict) -> str:
    script_path = work / "script.json"
    if plan["settings"]:
        flat = {f"{s}.{k}": v for s, kv in plan["settings"].items()
                for k, v in kv.items()}
        config_mod.save_video_settings(work, flat)
    if plan["scenes"]:
        script = _read_json(script_path) or {}
        scenes = script.get("scenes") or []
        known_ids = {vid for sc in scenes
                     for vid in (sc.get("visual_ids") or [])}
        vis = _read_json(work / "visuals.json") or {}
        for s in vis.get("scenes", []):
            for seg in s.get("segments", []):
                if seg.get("nasa_id"):
                    known_ids.add(seg["nasa_id"])
        claims_text = json.dumps(
            _read_json(vdir / "factcheck.json") or {},
            ensure_ascii=False)
        for item in plan["scenes"]:
            i = item["index"]
            target = scenes[i - 1]
            for k, v in item.items():
                if k == "index":
                    continue
                if k == "narration" and isinstance(v, str):
                    old_nums = set(re.findall(r"[0-9]+(?:[.,][0-9]+)?",
                                              target.get("narration", "")))
                    for n in sorted(set(re.findall(
                            r"[0-9]+(?:[.,][0-9]+)?", v)) - old_nums):
                        alt = (n.replace(",", ".") if "," in n
                               else n.replace(".", ","))
                        if n not in claims_text and alt not in claims_text:
                            raise QueueError(
                                f"kế hoạch: lời cảnh {i} có số mới '{n}' "
                                "không thấy trong lời cũ hay nguồn đã kiểm "
                                "— cần người xác minh nguồn trước")
                if k == "visual_ids":
                    if not isinstance(v, list) or not all(
                            isinstance(x, str) for x in v):
                        raise QueueError(
                            f"kế hoạch: visual_ids cảnh {i} sai kiểu")
                    bad = [x for x in v if x not in known_ids]
                    if bad:
                        raise QueueError(
                            f"kế hoạch: visual_ids cảnh {i} có id chưa từng "
                            f"dùng trong dự án: {bad}")
                if k == "visual_clips" and not isinstance(v, list):
                    raise QueueError(
                        f"kế hoạch: visual_clips cảnh {i} sai kiểu")
                target[k] = v
        errors, _w = validate_script(script)
        if errors:
            raise QueueError("kế hoạch làm kịch bản không hợp lệ: "
                             + "; ".join(errors[:4]))
        _write_json(script_path, script)
    return _earliest_step(plan)


def _kill_group(proc: subprocess.Popen, grace: float = 3.0) -> None:
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError):
        pass
    try:
        proc.wait(timeout=grace)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
        proc.wait()


class RevisionQueue:
    """Một luồng nền nối tiếp; registry lưu trong videos/_revision_queue.json."""

    def __init__(self, cfg: Config, videos_dir: Path | None = None):
        self.cfg = cfg
        self.vids = Path(videos_dir) if videos_dir else paths.videos_dir()
        self._reg_file = self.vids / "_revision_queue.json"
        self._lock = threading.Lock()
        self._jobs: list[dict] = []
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._procs: dict[int, subprocess.Popen] = {}
        self._publishing = False
        self._load_reg()
        # phục hồi khi dựng đối tượng: chỉ các việc đã lưu từ phiên trước
        stale = False
        for j in self._jobs:
            if j["state"] in _ACTIVE:
                j["finished_at"] = _now()
                if j.get("kind") == "create":
                    # chỉ thành công nếu đích thật sự có script + marker
                    dest = self.vids / j["slug"]
                    st = _read_json(dest / "status.json") or {}
                    sp = dest / "script.json"
                    if (st.get("created_by_job") == j["id"]
                            and sp.is_file() and not sp.is_symlink()):
                        j["state"] = "succeeded"
                        j["published"] = True
                        j["stage"] = "done"
                        j["summary"] = ("Đã dựng video mới — mở xem và "
                                        "duyệt khi sẵn sàng")
                    else:
                        j["state"] = "failed"
                        j["error"] = "máy chủ khởi động lại giữa chừng"
                else:
                    j["state"] = "failed"
                    j["error"] = "máy chủ khởi động lại giữa chừng"
                    vdir = self.vids / j["slug"]
                    if vdir.is_dir():
                        _set_review(vdir, "sua_loi", j.get("note", ""),
                                    {"job_id": j["id"]})
                stale = True
        if stale:
            self._save_reg()

    # ---------- registry ----------

    def _load_reg(self) -> None:
        data = _read_json(self._reg_file)
        self._jobs = [j for j in (data or {}).get("jobs", [])
                      if j.get("state") in JOB_STATES]

    def _save_reg(self) -> None:
        _write_json(self._reg_file, {"jobs": self._jobs})

    def _find(self, slug: str) -> dict | None:
        for j in reversed(self._jobs):
            if j["slug"] == slug:
                return j
        return None

    # ---------- lifecycle ----------

    def start(self) -> None:
        with self._lock:
            if self._thread is None or not self._thread.is_alive():
                self._stop.clear()
                self._thread = threading.Thread(
                    target=self._loop, name="xuong-revisions", daemon=True)
                self._thread.start()

    def shutdown(self) -> None:
        self._stop.set()
        with self._lock:
            procs = list(self._procs.values())
        for proc in procs:
            if proc.poll() is None:
                _kill_group(proc)
        if self._thread:
            self._thread.join(timeout=10)

    # ---------- public API ----------

    def submit(self, slug: str, note: str, *, settings=None,
               backend=None) -> dict:
        paths.check_slug(slug)
        vdir = self.vids / slug
        if not vdir.is_dir():
            raise QueueError("Không có video này")
        if settings:
            settings = normalize_settings(settings)
            try:
                config_mod.validate_overrides(settings)
            except config_mod.ConfigError as e:
                raise QueueError(str(e))
        backend = backend or self._agent_cfg()["backend"]
        if backend not in self._agent_cfg()["backends"]:
            raise QueueError(f"backend '{backend}' chưa khai báo trong config.toml")
        session = None
        if (backend == "devin" and not settings
                and speed_note_plan(note) is None):
            session = self._require_devin()
        with self._lock:
            cur = self._find(slug)
            if cur and cur["state"] in _ACTIVE:
                raise QueueError(
                    "Video này đang có việc sửa — chờ xong hoặc bấm Dừng")
            job = {
                "id": max((j["id"] for j in self._jobs), default=0) + 1,
                "slug": slug, "note": note or "",
                "settings": settings or {}, "backend": backend,
                "state": "queued", "created_at": _now(),
                "started_at": None, "finished_at": None,
                "rev": None, "version": None,
                "summary": "", "question": "", "error": "",
            }
            if session is not None:
                job["_devin_binding"] = session.binding_key
            self._jobs.append(job)
            self._save_reg()
            _set_review(vdir, "dang_sua", note or "",
                        {"job_id": job["id"], "backend": backend})
        self.start()
        return _job_view(job)

    def approve(self, slug: str, note: str = "") -> dict:
        """Duyệt: chỉ khi đang cho_duyet + QA sẵn sàng + không có việc."""
        paths.check_slug(slug)
        vdir = self.vids / slug
        if not vdir.is_dir():
            raise QueueError("Không có video này")
        with self._lock:
            cur = self._find(slug)
            if cur and cur["state"] in _ACTIVE:
                raise QueueError(
                    "Video đang có việc sửa — chờ xong hoặc bấm Dừng")
            st = _read_json(_status_path(vdir)) or {}
            if st.get("status", "cho_duyet") != "cho_duyet":
                raise QueueError(
                    "Chỉ duyệt được video đang ở trạng thái chờ duyệt")
            qa = _read_json(vdir / "qa.json") or {}
            if not qa.get("ready_for_review"):
                raise QueueError("Video chưa đạt kiểm lỗi — không thể duyệt")
            history = st.get("history", []) + [{
                "status": "da_duyet", "note": note, "at": _now()}]
            _write_json(_status_path(vdir), {
                "status": "da_duyet", "note": note,
                "updated_at": _now(), "history": history})
        return {"status": "da_duyet"}

    def cancel(self, slug: str) -> dict:
        with self._lock:
            job = self._find(slug)
            if not job or job["state"] not in _ACTIVE:
                raise QueueError(
                    "Không có việc sửa nào đang chạy cho video này")
            if job.get("kind") == "create":
                raise QueueError(
                    "Việc tạo mới — dừng từ trang Tạo video")
            if job.get("published") or job["state"] == "succeeded":
                raise QueueError("Bản mới đã lên — không dừng được")
            if self._publishing and job["state"] == "running":
                raise QueueError("Đang xuất bản bản mới — thử lại sau giây lát")
            job["state"] = "cancelled"
            job["finished_at"] = _now()
            self._save_reg()
            proc = self._procs.get(job["id"])
            _set_review(self.vids / slug, "tra_lai", job.get("note", ""),
                        {"job_id": job["id"], "backend": job.get("backend")})
        if proc and proc.poll() is None:
            _kill_group(proc)
        return _job_view(job)

    def job_for(self, slug: str) -> dict | None:
        with self._lock:
            job = self._find(slug)
            if not job:
                return None
            j = dict(job)
        j.pop("_devin_binding", None)
        j["elapsed"] = self._elapsed(j)
        j["log_tail"] = self._log_tail(j)
        return j

    def versions(self, slug: str) -> list[int]:
        vroot = self.vids / slug / "versions"
        if not vroot.is_dir():
            return []
        return sorted(int(p.name[1:]) for p in vroot.iterdir()
                      if p.is_dir() and p.name[1:].isdigit())

    def _elapsed(self, job: dict) -> float:
        base = job.get("started_at") or job.get("created_at")
        try:
            t0 = datetime.datetime.fromisoformat(base)
        except (TypeError, ValueError):
            return 0.0
        end = (datetime.datetime.fromisoformat(job["finished_at"])
               if job.get("finished_at") else datetime.datetime.now())
        return round((end - t0).total_seconds(), 1)

    def _log_tail(self, job: dict, n: int = 12) -> list[str]:
        if not job.get("rev"):
            return []
        log = (self.vids / job["slug"] / "revisions" / str(job["rev"])
               / "agent.log")
        if not log.is_file():
            return []
        try:
            lines = log.read_text(encoding="utf-8",
                                  errors="replace").splitlines()
        except OSError:
            return []
        return lines[-n:]

    # ---------- worker loop ----------

    def _loop(self) -> None:
        while not self._stop.is_set():
            job = None
            with self._lock:
                if self._agent_cfg().get("auto_run", True):
                    for j in self._jobs:
                        if j["state"] == "queued":
                            job = j
                            j["state"] = "running"
                            j["started_at"] = _now()
                            self._save_reg()
                            break
            if job is None:
                self._stop.wait(0.5)
                continue
            try:
                if job.get("kind") == "create":
                    self._run_creation(job)
                else:
                    self._run_job(job)
            except Exception as e:
                self._finish(job, "failed", error=str(e)[:800])
            self._stop.wait(0.1)

    def _finish(self, job: dict, state: str, *, error="", summary="",
                question="") -> None:
        with self._lock:
            if job["state"] == "cancelled":
                return
            job["state"] = state
            job["finished_at"] = _now()
            job["error"] = error
            if summary:
                job["summary"] = summary
            if question:
                job["question"] = question
            self._save_reg()
            if job.get("kind") != "create":
                _set_review(self.vids / job["slug"], REVIEW_BY_STATE[state],
                            job.get("note", ""),
                            {"job_id": job["id"],
                             "backend": job.get("backend"),
                             "detail": error or question or summary})

    def _vdir(self, slug: str) -> Path:
        return self.vids / slug

    def _job_dir(self, job: dict) -> Path:
        return self._vdir(job["slug"]) / "revisions" / str(job["rev"])

    def _display_vdir(self, vdir: Path) -> Path:
        """Nguồn đọc khi đang có marker xuất bản dở: dùng last-good."""
        mk = _read_json(vdir / _MARKER)
        if mk and mk.get("version"):
            snap = vdir / "versions" / f"v{mk['version']}"
            if snap.is_dir():
                return snap
        return vdir

    def _job_cancelled(self, job: dict) -> bool:
        with self._lock:
            return job["state"] == "cancelled" or self._stop.is_set()

    def _register_proc(self, job: dict,
                       proc: subprocess.Popen) -> bool:
        """Đăng ký tiến trình con theo job id; nếu việc vừa bị dừng trong
        lúc spawn thì kill ngay nhóm vừa tạo và trả False."""
        with self._lock:
            dead = (job["state"] == "cancelled" or self._stop.is_set())
            if not dead:
                self._procs[job["id"]] = proc
        if dead:
            if proc.poll() is None:
                _kill_group(proc)
            return False
        return True

    # ---------- một việc ----------

    def _run_job(self, job: dict) -> None:
        slug = job["slug"]
        vdir = self._vdir(slug)
        for name in ("versions", "revisions"):
            _reject_symlink_ancestors(vdir, name)
        src_dir = self._display_vdir(vdir)
        rroot = vdir / "revisions"
        revs = [int(p.name) for p in rroot.iterdir()
                if p.is_dir() and p.name.isdigit()] if rroot.is_dir() else []
        with self._lock:
            job["rev"] = max(revs, default=0) + 1
            job["input_hashes"] = _input_hashes(src_dir)
            job["version"] = _snapshot_version(vdir, slug, source=src_dir)
            self._save_reg()
        job_dir = self._job_dir(job)
        job_dir.mkdir(parents=True, exist_ok=True)
        _write_json(job_dir / "request.json", {
            "job_id": job["id"], "slug": slug, "note": job["note"],
            "settings": job["settings"], "backend": job["backend"],
            "at": job["started_at"]})
        logf = open(job_dir / "agent.log", "a", encoding="utf-8")

        def log(line: str) -> None:
            logf.write(line.rstrip("\n") + "\n")
            logf.flush()

        def cancelled_result() -> None:
            _write_json(job_dir / "result.json", {
                "status": "cancelled", "summary": "", "question": "",
                "changes": [], "error": "việc đã bị dừng",
                "verified": False,
                "version": job["version"], "rev": job["rev"],
                "finished_at": _now()})

        def bail(state: str, msg: str, question: str = "",
                 changes=None) -> None:
            _write_json(job_dir / "result.json", {
                "status": {"failed": "failed", "need_user": "need_user",
                           "succeeded": "done"}[state],
                "summary": "" if state != "succeeded" else msg,
                "question": question,
                "changes": changes or [],
                "error": "" if state == "succeeded" else msg,
                "verified": state == "succeeded",
                "version": job["version"], "rev": job["rev"],
                "finished_at": _now()})
            self._finish(job, state, error="" if state == "succeeded" else msg,
                         summary=msg if state == "succeeded" else "",
                         question=question)

        try:
            # 1) kế hoạch
            plan = None
            if job["settings"]:
                plan = settings_plan(job["settings"])
                log("kế hoạch cục bộ từ cài đặt trang")
            if plan is None and job["note"]:
                plan = speed_note_plan(job["note"])
                if plan:
                    log("kế hoạch cục bộ từ ghi chú tốc độ giọng")
            if plan is None:
                if not self._loopback_ok():
                    return bail("failed",
                                "web.host không phải loopback — không chạy agent")
                ok, msg = self._auth_check(job["backend"], log)
                if not ok:
                    return bail("failed", msg)
                raw, err = self._run_backend(job, job_dir, log)
                if job["state"] == "cancelled":
                    return cancelled_result()
                if err:
                    return bail("failed", err)
                try:
                    plan = extract_json_object(raw)
                except Exception as e:
                    return bail("failed",
                                f"agent không trả JSON hợp lệ: {e}")
            _write_json(job_dir / "plan.json", plan)
            try:
                plan = validate_plan(plan)
            except QueueError as e:
                return bail("failed", f"kế hoạch không hợp lệ: {e}")
            if plan["status"] == "need_user":
                return bail("need_user", "", question=plan["question"])
            if plan["status"] == "failed":
                return bail("failed",
                            plan["summary"] or "agent báo không làm được")

            # 2) lọc thay đổi trùng hiện tại; không còn gì đổi -> hỏi lại
            try:
                plan = _prune_noops(plan, src_dir, self.cfg)
            except QueueError as e:
                if str(e) == "no_actual_change":
                    return bail("need_user", "",
                                question="Không có thay đổi nào so với hiện "
                                         "tại — kiểm tra lại cài đặt/ghi chú.")
                return bail("failed", str(e))

            # 3) áp vào bản làm việc + dựng
            if self._job_cancelled(job):
                return cancelled_result()
            work = job_dir / "work"
            _seed_work(src_dir, work, slug)
            try:
                from_step = _apply_plan(src_dir, work, plan)
            except QueueError as e:
                return bail("failed", str(e))
            log(f"áp xong kế hoạch, chạy pipeline từ bước {from_step}")
            if self._job_cancelled(job):
                return
            ok = self._run_build(job, work, from_step, log)
            if job["state"] == "cancelled":
                return cancelled_result()
            if not ok:
                return bail("failed",
                            "bước dựng trong bản làm việc lỗi — xem agent.log")

            # 4) kiểm lại thật chặt rồi mới xuất bản
            snap = vdir / "versions" / f"v{job['version']}"
            errs = self._verify(work, slug, snap, plan)
            if errs:
                return bail("failed",
                            "bản mới không đạt: " + "; ".join(errs))
            if self._job_cancelled(job):
                return cancelled_result()
            try:
                self._publish(vdir, work, slug, snap, job)
            except QueueError as e:
                return bail("failed", str(e))
            except Exception as e:
                # marker đã ghi -> trang vẫn phục vụ bản cũ
                return bail("failed", f"xuất bản gián đoạn: {e}")
            log("đã xuất bản bản mới")
            return bail("succeeded",
                        plan["summary"] or "đã sửa theo ghi chú",
                        changes=plan.get("changes"))
        finally:
            logf.close()

    # ---------- backend ----------

    def _agent_cfg(self) -> dict:
        agent = self.cfg.raw.get("agent") or {}
        return {
            "backend": agent.get("backend", "devin"),
            "auto_run": agent.get("auto_run", True),
            "timeout_minutes": float(agent.get("timeout_minutes", 60)),
            "backends": agent.get("backends") or {},
        }

    def _loopback_ok(self) -> bool:
        return self.cfg.web.host in ("127.0.0.1", "localhost")

    def _bins(self) -> dict:
        codex = shutil.which("codex")
        if not codex and Path(_CODEX_BUNDLED).is_file():
            codex = _CODEX_BUNDLED
        return {"devin_bin": self.cfg.llm.devin_bin,
                "codex_bin": codex or "codex",
                "python": sys.executable,
                "project_dir": str(paths._root())}

    def _devin_session(self, *, pin: bool):
        return resolve_session(self.cfg.llm.devin_bin,
                               self.cfg.llm.devin_worktree, pin=pin)

    def _require_devin(self):
        """Cổng trước khi xếp việc: phiên + argv phải hợp lệ, không ghi gì."""
        try:
            sess = self._devin_session(pin=True)
            sess.argv(self.cfg.llm.devin_bin)      # kiểm chính sách, không chạy
            return sess
        except SessionError as e:
            raise QueueError(str(e)) from e

    def devin_status(self) -> dict:
        """Trạng thái chỉ đọc cho trang — không ghim, không tạo phiên."""
        try:
            sess = self._devin_session(pin=False)
            sess.argv(self.cfg.llm.devin_bin)      # kiểm chính sách, không chạy
        except SessionError as e:
            return {"available": False, "message": str(e)}
        return {"available": True,
                "message": "Devin dùng lại một phiên trong worktree."}

    def _backend_def(self, name: str) -> dict | None:
        return self._agent_cfg()["backends"].get(name)

    def _fmt_argv(self, argv: list[str], job_dir: Path | None,
                  prompt_file: Path | None) -> list[str]:
        repl = dict(self._bins())
        repl["job_dir"] = str(job_dir) if job_dir else ""
        repl["prompt_file"] = str(prompt_file) if prompt_file else ""
        out = []
        for a in argv:
            for k, v in repl.items():
                a = a.replace("{" + k + "}", v)
            out.append(a)
        return out

    def _auth_check(self, backend: str, log) -> tuple[bool, str]:
        bdef = self._backend_def(backend)
        if not bdef:
            return False, f"backend '{backend}' chưa khai báo trong config.toml"
        auth_argv = bdef.get("auth")
        if not auth_argv:
            return True, ""
        argv = self._fmt_argv(auth_argv, None, None)
        try:
            proc = subprocess.run(argv, capture_output=True, text=True,
                                  timeout=5)
        except FileNotFoundError:
            return False, (f"không tìm thấy lệnh '{argv[0]}' của backend "
                           f"{backend} — kiểm tra lại cài đặt")
        except subprocess.TimeoutExpired:
            return False, (f"lệnh kiểm đăng nhập '{argv[0]}' quá 5 giây — "
                           "không chạy agent")
        text = (proc.stdout or "") + (proc.stderr or "")
        low = text.lower()
        if (proc.returncode != 0 or "not logged in" in low
                or "login canceled" in low or "chưa đăng nhập" in low):
            hint = f"{argv[0]} login" if backend == "codex" \
                else f"{argv[0]} auth login"
            if backend not in ("devin", "codex"):
                hint = " ".join(argv[:-1])
            return False, (f"backend {backend} chưa đăng nhập — chạy "
                           f"'{hint}' trên máy rồi thử lại")
        return True, ""

    def _prompt(self, slug: str, note: str) -> str:
        tpl = (paths.prompts_dir() / "revise.md").read_text(encoding="utf-8")
        rules_path = paths._root() / "AGENTS.md"
        rules = (rules_path.read_text(encoding="utf-8")
                 if rules_path.exists() else "")
        vdir = self._display_vdir(self._vdir(slug))
        st = _read_json(_status_path(self._vdir(slug))) or {}
        eff = config_mod.for_video(self.cfg, vdir)
        track = eff.music_track_for(slug)
        context = {
            "slug": slug, "note": note,
            "history": st.get("history", []),
            "script": _read_json(vdir / "script.json"),
            "config": {
                "tts": {"voice": eff.tts.voice, "rate": eff.tts.rate},
                "subtitles": {k: getattr(eff.subtitles, k)
                              for k in eff.subtitles.__dataclass_fields__},
                "audio": {k: getattr(eff.audio, k)
                          for k in eff.audio.__dataclass_fields__},
                "music": {"file": track.file if track else None},
            },
            "music_files": [t.file for t in music_mod.available_tracks(eff)],
        }
        ctx = json.dumps(context, ensure_ascii=False, indent=2)
        for k, v in (("RULES", rules), ("CONTEXT", ctx)):
            tpl = tpl.replace("{{" + k + "}}", v)
        return tpl

    def _run_backend(self, job: dict, job_dir: Path,
                     log) -> tuple[str, str | None]:
        return self._call_provider(job, job_dir,
                                   self._prompt(job["slug"], job["note"]),
                                   log)

    def _call_provider(self, job: dict, job_dir: Path, prompt_text: str,
                       log) -> tuple[str, str | None]:
        """Chạy CLI read-only; trả (stdout, error). Không ghi output thô vào
        log — chỉ giai đoạn + mã thoát."""
        backend = job["backend"]
        prompt_file = job_dir / "prompt.md"
        prompt_file.write_text(prompt_text, encoding="utf-8")
        cwd = job_dir
        lease = contextlib.nullcontext()
        if backend == "devin":
            # Devin luôn resume đúng phiên đã ghim tại gốc worktree; mọi argv
            # template cũ bị bỏ qua. Không pin được -> lỗi trước khi launch.
            try:
                sess = self._devin_session(pin=True)
            except SessionError as e:
                return "", str(e)
            if job.get("_devin_binding", sess.binding_key) != sess.binding_key:
                return "", ("Phiên Devin đã đổi sau khi xếp việc — dừng, "
                            "không gửi sang chat khác.")
            try:
                argv = sess.argv(self.cfg.llm.devin_bin) + [
                    "--prompt-file", str(prompt_file.resolve()), "-p"]
            except SessionError as e:
                return "", str(e)
            cwd = sess.worktree
            lease = sess.lease()
            use_stdin = False
        else:
            bdef = self._backend_def(backend)
            if not bdef:
                return "", (f"backend '{backend}' chưa khai báo trong "
                            "config.toml")
            argv = self._fmt_argv(list(bdef.get("argv") or []), job_dir,
                                  prompt_file)
            if not argv:
                return "", f"backend '{backend}' không có argv"
            use_stdin = bool(bdef.get("stdin"))
        timeout = self._agent_cfg()["timeout_minutes"] * 60
        log(f"chạy backend {backend} (argv[0]={Path(argv[0]).name}, "
            f"stdin={use_stdin})")
        # lease giữ từ trước Popen tới hết communicate/dọn dẹp khi bị huỷ
        try:
            with lease:
                try:
                    proc = subprocess.Popen(
                        argv, cwd=str(cwd),
                        stdin=(subprocess.PIPE if use_stdin
                               else subprocess.DEVNULL),
                        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                        text=True, start_new_session=True)
                except FileNotFoundError:
                    return "", (f"không tìm thấy lệnh '{argv[0]}' của "
                                f"backend {backend}")
                if not self._register_proc(job, proc):
                    return "", ""   # bị dừng lúc spawn — nhóm đã bị kill
                try:
                    out, _ = proc.communicate(
                        input=prompt_text if use_stdin else None,
                        timeout=timeout)
                except subprocess.TimeoutExpired:
                    _kill_group(proc)
                    return "", f"backend {backend} quá {timeout:.0f} giây"
                finally:
                    with self._lock:
                        self._procs.pop(job["id"], None)
        except SessionError as e:
            return "", str(e)
        log(f"backend {backend} thoát với mã {proc.returncode}")
        if job["state"] == "cancelled":
            return "", ""
        if proc.returncode != 0:
            tail = (" — không tự mở/đổi phiên chat khác"
                    if backend == "devin" else "")
            return "", (f"backend {backend} thoát với mã {proc.returncode}"
                        + tail + " — xem lệnh trạng thái đăng nhập/đổi backend")
        return out or "", None

    # ---------- dựng + kiểm + xuất bản ----------

    def _run_build(self, job: dict, work: Path, from_step: str, log) -> bool:
        argv = [sys.executable, "-m", "xuong.revision_worker",
                "--slug", job["slug"], "--work", str(work),
                "--from-step", from_step]
        timeout = self._agent_cfg()["timeout_minutes"] * 60
        log(f"dựng bản làm việc từ bước {from_step}")
        try:
            proc = subprocess.Popen(
                argv, cwd=str(paths._root()), stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT, text=True,
                start_new_session=True)
        except OSError as e:
            log(f"không chạy được worker: {e}")
            return False
        if not self._register_proc(job, proc):
            return False
        try:
            out, _ = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            _kill_group(proc)
            log("worker quá giờ — đã dừng nhóm tiến trình")
            return False
        finally:
            with self._lock:
                self._procs.pop(job["id"], None)
        if out:  # output pipeline nội bộ, chỉ giữ đuôi an toàn
            for line in out.splitlines()[-60:]:
                log("  " + line[:400])
        if job["state"] == "cancelled":
            return False
        return proc.returncode == 0

    def _required_changed_formats(self, plan: dict | None) -> set:
        """Định dạng bắt buộc đổi hash; đổi chỉ size/pos_y một định dạng
        thì chỉ định dạng đó phải đổi."""
        settings = (plan or {}).get("settings") or {}
        scenes = (plan or {}).get("scenes") or []
        if scenes or set(settings) - {"subtitles"}:
            return {"doc", "ngang"}   # nội dung/âm thanh dùng chung
        sub = set(settings.get("subtitles") or {})
        if sub and sub <= {"size_doc", "pos_y_doc"}:
            return {"doc"}
        if sub and sub <= {"size_ngang", "pos_y_ngang"}:
            return {"ngang"}
        return {"doc", "ngang"}

    def _verify(self, work: Path, slug: str, snap: Path,
                plan: dict | None = None) -> list[str]:
        errs = []
        qa = _read_json(work / "qa.json")
        if not qa:
            errs.append("thiếu qa.json")
        else:
            checks = qa.get("checks") or []
            ids = {c.get("id") for c in checks}
            if ids != REQUIRED_QA_IDS:
                errs.append(f"qa.json thiếu/thừa mục kiểm: {sorted(ids)}")
            elif (not all(c.get("dat") for c in checks)
                    or not qa.get("ready_for_review")):
                errs.append("qa.json có mục không đạt")
        must_change = self._required_changed_formats(plan)
        for fmt in ("doc", "ngang"):
            f = work / "out" / f"{slug}_{fmt}.mp4"
            if not f.is_file():
                errs.append(f"thiếu out/{f.name}")
                continue
            try:
                info = ff.ffprobe_json(self.cfg, f)
            except ff.FFError:
                errs.append(f"out/{f.name} không đọc được bằng ffprobe")
                continue
            types = {s.get("codec_type") for s in info.get("streams", [])}
            if not {"video", "audio"} <= types:
                errs.append(f"out/{f.name} thiếu stream video/audio")
            old = snap / "out" / f"{slug}_{fmt}.mp4"
            if (old.is_file() and fmt in must_change
                    and _sha256(old) == _sha256(f)):
                errs.append(f"out/{f.name} giống hệt bản cũ — chưa đổi thật")
        for name in paths.CONTACT_NAMES:
            f = work / name
            if not f.is_file() or f.stat().st_size == 0:
                errs.append(f"thiếu hoặc rỗng: {name}")
        # liên tục ghim: đoạn đã ghim không được rơi về tự chọn / vượt số đoạn
        vis_new = _read_json(work / "visuals.json") or {}
        for r in vis_new.get("rejected", []):
            if "visual_clips" in str(r.get("reason", "")):
                errs.append("ghim visual_clips bị vượt số đoạn mới — "
                            "cần người xem lại mốc thời gian")
                break
        vis_old = _read_json(snap / "visuals.json") or {}
        new_by_idx = {s.get("index"): s.get("segments", [])
                      for s in vis_new.get("scenes", [])}
        for sc in vis_old.get("scenes", []):
            old_segs = sc.get("segments", [])
            if not old_segs:
                continue
            new_segs = new_by_idx.get(sc.get("index"), [])
            lost = [k for k, x in enumerate(old_segs[:len(new_segs)])
                    if (x.get("pinned") or x.get("direct"))
                    and not (new_segs[k].get("pinned")
                             or new_segs[k].get("direct"))]
            if lost:
                errs.append(f"cảnh {sc.get('index')}: đoạn ghim {lost} rơi "
                            "về tự chọn — cần người xem lại")
            if all(x.get("pinned") or x.get("direct") for x in old_segs):
                auto = [k for k, x in enumerate(new_segs)
                        if not (x.get("pinned") or x.get("direct"))]
                if auto:
                    errs.append(f"cảnh {sc.get('index')}: đoạn mới tự chọn "
                                f"{auto} trong cảnh từng ghim đủ — cần người "
                                "xem lại")
        # strict_visual_ids: mọi đoạn thực tế phải là pin đã chọn
        sc_new = _read_json(work / "script.json") or {}
        for i, sc in enumerate(sc_new.get("scenes") or [], start=1):
            if sc.get("strict_visual_ids") is not True:
                continue
            want = {x.strip() for x in sc.get("visual_ids") or []}
            segs = new_by_idx.get(i, [])
            if not segs:
                errs.append(f"cảnh {i}: strict_visual_ids nhưng không có "
                            "đoạn hình nào")
                continue
            bad = [k + 1 for k, x in enumerate(segs)
                   if x.get("nasa_id") not in want
                   or x.get("pinned") is not True]
            if bad:
                errs.append(f"cảnh {i}: đoạn {bad} không phải hình đã ghim "
                            "(strict_visual_ids)")
        return errs

    def _publish(self, vdir: Path, work: Path, slug: str, snap: Path,
                 job: dict) -> None:
        # Đầu vào người dùng đổi trong lúc sửa -> từ chối ghi đè. File còn
        # OLD hoặc đã TARGET (retry sau publish dở) đều hợp lệ; giá trị thứ
        # ba là sửa ngoài luồng -> giữ bản người dùng.
        prev = job.get("input_hashes") or {}
        target = _input_hashes(work)
        for rel in _INPUT_FILES:
            live = vdir / rel
            h = (_sha256(live)
                 if live.is_file() and not live.is_symlink() else None)
            if h != prev.get(rel) and h != target.get(rel):
                raise QueueError(
                    f"{rel} đã đổi trong lúc sửa — giữ bản người dùng")
        for comp in ("versions", "revisions", "out", "audio",
                     "clips/doc", "clips/ngang"):
            _reject_symlink_ancestors(vdir, *comp.split("/"))
        with self._lock:
            if job["state"] == "cancelled":
                raise QueueError("việc đã bị dừng")
            self._publishing = True
        marker = vdir / _MARKER
        published = False
        try:
            _write_json(marker, {
                "version": job["version"], "job_id": job["id"],
                "started_at": _now(),
                "previous_hashes": prev, "target_hashes": target})
            for rel in _PUBLISH_FILES:
                src = work / rel
                if src.is_file():
                    _copy_file(src, vdir / rel)
            adir = work / "audio"
            if adir.is_dir():
                for src in sorted(adir.iterdir()):
                    if src.is_file() and not src.is_symlink():
                        _copy_file(src, vdir / "audio" / src.name)
            cdir = work / "clips"
            if cdir.is_dir():
                if (cdir / "manifest.json").is_file():
                    _copy_file(cdir / "manifest.json",
                               vdir / "clips" / "manifest.json")
                for fmt in ("doc", "ngang"):
                    sub = cdir / fmt
                    if not sub.is_dir():
                        continue
                    for src in sorted(sub.iterdir()):
                        if src.is_file() and not src.is_symlink():
                            _copy_file(src, vdir / "clips" / fmt / src.name)
            for fmt in ("doc", "ngang"):
                src = work / "out" / f"{slug}_{fmt}.mp4"
                if src.is_file():
                    _copy_file(src, vdir / "out" / src.name)
            for name in paths.CONTACT_NAMES:
                src = work / name
                if src.is_file():
                    _copy_file(src, vdir / name)
            marker.unlink(missing_ok=True)
            published = True
        finally:
            with self._lock:
                self._publishing = False
                if published:
                    # terminal ngay trong lock: không còn cửa sổ cancel sau
                    # khi file đã lên
                    job["state"] = "succeeded"
                    job["finished_at"] = _now()
                    self._save_reg()



    # ---------- tạo video mới từ prompt ----------

    def submit_creation(self, prompt: str, backend: str) -> dict:
        if backend not in self._agent_cfg()["backends"]:
            raise QueueError(
                f"backend '{backend}' chưa khai báo trong config.toml")
        session = self._require_devin() if backend == "devin" else None
        with self._lock:
            slug = "video-" + uuid.uuid4().hex[:12]
            used = {j["slug"] for j in self._jobs}
            while slug in used or (self.vids / slug).exists():
                slug = "video-" + uuid.uuid4().hex[:12]
            job = {
                "id": max((j["id"] for j in self._jobs), default=0) + 1,
                "kind": "create", "slug": slug, "note": prompt,
                "settings": {}, "backend": backend, "state": "queued",
                "stage": "queued", "created_at": _now(), "started_at": None,
                "finished_at": None, "rev": None, "version": None,
                "summary": "", "question": "", "error": "",
            }
            if session is not None:
                job["_devin_binding"] = session.binding_key
            self._jobs.append(job)
            self._save_reg()
        self.start()
        return _job_view(job)

    def public_creation(self, job: dict) -> dict:
        return _creation_public(job)

    def creations(self) -> list[dict]:
        with self._lock:
            return [_creation_public(j) for j in reversed(self._jobs)
                    if j.get("kind") == "create"]

    def cancel_creation(self, job_id: int) -> dict | None:
        with self._lock:
            job = next((j for j in self._jobs
                        if j["id"] == job_id and j.get("kind") == "create"),
                       None)
            if job is None:
                return None
            if job.get("published") or job["state"] == "succeeded":
                raise QueueError("Video đã dựng xong — không dừng được")
            if job["state"] not in _ACTIVE:
                raise QueueError("Việc này đã xong — không dừng được")
            if self._publishing and job["state"] == "running":
                raise QueueError(
                    "Đang lưu bản hoàn chỉnh — không thể dừng.")
            job["state"] = "cancelled"
            job["finished_at"] = _now()
            self._save_reg()
            proc = self._procs.get(job["id"])
        if proc and proc.poll() is None:
            _kill_group(proc)
        return _job_view(job)

    def _set_stage(self, job: dict, key: str) -> None:
        with self._lock:
            if job["state"] == "cancelled" or self._stop.is_set():
                raise QueueError("việc đã bị dừng")
            job["stage"] = key
            self._save_reg()

    def _log_error_hint(self, cdir: Path) -> str:
        """Dòng lỗi hữu ích cuối trong agent.log nội bộ (tối đa 300 ký tự)."""
        try:
            lines = (cdir / "agent.log").read_text(
                encoding="utf-8", errors="replace").splitlines()
        except OSError:
            return ""
        keys = ("lỗi", "thất bại", "thiếu", "error", "traceback")
        for ln in reversed(lines):
            if any(k in ln.lower() for k in keys):
                return ln.strip()[:300]
        for ln in reversed(lines):
            if ln.strip():
                return ln.strip()[:300]
        return ""

    def _first_available_music_file(self) -> str | None:
        """File nhạc Kevin khai báo đầu tiên tồn tại thật trên đĩa."""
        mdir = paths.music_dir()
        for t in self.cfg.music.tracks:
            if t.source != "kevin_macleod":
                continue
            f = mdir / t.file
            if f.is_file() and not f.is_symlink():
                return t.file
        return None

    def _run_creation(self, job: dict) -> None:
        slug = job["slug"]
        croot = self.vids / "_creations"
        _reject_symlink_ancestors(self.vids, "_creations")
        croot.mkdir(exist_ok=True)
        cdir = croot / str(job["id"])
        cdir.mkdir()                      # mục riêng của việc, không ghi đè
        work = cdir / "work"
        work.mkdir()
        _write_json(cdir / "request.json", {
            "job_id": job["id"], "slug": slug, "brief": job["note"],
            "backend": job["backend"], "at": _now()})
        logf = open(cdir / "agent.log", "a", encoding="utf-8")

        def log(line: str) -> None:
            logf.write(line.rstrip("\n") + "\n")
            logf.flush()

        def bail(state: str, msg: str, question: str = "") -> None:
            self._finish(job, state,
                         error="" if state == "succeeded" else msg,
                         summary=msg if state == "succeeded" else "",
                         question=question)

        def stage(key: str) -> None:
            self._set_stage(job, key)

        def save(key: str, obj) -> None:
            _write_json(cdir / f"{key}.json", obj)

        def ask(label: str, prompt_text: str) -> str:
            if self._job_cancelled(job):
                raise _ProviderError("việc đã bị dừng")
            sub = cdir / "asks" / label
            sub.mkdir(parents=True, exist_ok=True)
            out, err = self._call_provider(job, sub, prompt_text, log)
            if job["state"] == "cancelled":
                raise _ProviderError("việc đã bị dừng")
            if err:
                raise _ProviderError(err)
            return out

        try:
            if not self._loopback_ok():
                return bail("failed",
                            "web.host không phải loopback — không chạy agent")
            ok, msg = self._auth_check(job["backend"], log)
            if not ok:
                return bail("failed", msg)
            mus = self._first_available_music_file()
            if mus:
                config_mod.save_video_settings(work, {"music.file": mus})
                log(f"nhạc cố định: {mus}")
            if self._job_cancelled(job):
                return
            script, factcheck = create_story(job["note"], job["backend"],
                                             ask, stage, save)
            if self._job_cancelled(job):
                return
            _write_json(work / "script.json", script)
            _write_json(work / "factcheck.json", factcheck)
            stage("rendering")
            if self._job_cancelled(job):
                return
            ok = self._run_build(job, work, "validate", log)
            if job["state"] == "cancelled":
                return
            if not ok:
                hint = self._log_error_hint(cdir)
                return bail(
                    "failed",
                    "bước dựng lỗi: " + (hint or "xem agent.log của việc"))
            stage("verifying")
            errs = self._verify(work, slug, cdir / "no-prior-version")
            if errs:
                return bail("failed",
                            "bản mới không đạt: " + "; ".join(errs))
            if self._job_cancelled(job):
                return
            self._publish_creation(job, work)
        except NeedsInput as e:
            return bail("need_user", "", question=str(e)[:700])
        except DraftError as e:
            return bail("failed", f"kịch bản nháp không đạt: {e}")
        except (_ProviderError, QueueError) as e:
            return bail("failed", str(e))
        except Exception as e:
            return bail("failed", f"lỗi không mong đợi: {e}"[:800])
        finally:
            logf.close()

    def _publish_creation(self, job: dict, work: Path) -> None:
        """Đưa bản mới sang videos/<slug> mới: mkdir độc quyền, script.json
        chuyển cuối cùng như commit marker."""
        slug = job["slug"]
        dest = self.vids / slug
        _write_json(work / "status.json", {
            "status": "cho_duyet", "note": job["note"],
            "updated_at": _now(),
            "created_by_job": job["id"],
            "history": [{"status": "cho_duyet",
                         "note": "dựng mới từ prompt",
                         "at": _now(), "job_id": job["id"]}]})
        with self._lock:
            if job["state"] == "cancelled" or self._stop.is_set():
                raise QueueError("việc đã bị dừng")
            self._publishing = True
        try:
            _reject_symlink_ancestors(self.vids, slug)
            dest.mkdir()                  # tồn tại sẵn/symlink -> lỗi, không chiếm
            names = [rel for rel in _PUBLISH_FILES if rel != "script.json"]
            names += ["status.json"]
            for rel in names:
                src = work / rel
                if src.is_file() and not src.is_symlink():
                    _copy_file(src, dest / rel)
            adir = work / "audio"
            if adir.is_dir():
                for src in sorted(adir.iterdir()):
                    if (src.is_file() and not src.is_symlink()
                            and _SEED_AUDIO_RE.fullmatch(src.name)):
                        _copy_file(src, dest / "audio" / src.name)
            cdir = work / "clips"
            if cdir.is_dir():
                if (cdir / "manifest.json").is_file():
                    _copy_file(cdir / "manifest.json",
                               dest / "clips" / "manifest.json")
                for fmt in ("doc", "ngang"):
                    sub = cdir / fmt
                    if not sub.is_dir():
                        continue
                    for src in sorted(sub.iterdir()):
                        if (src.is_file() and not src.is_symlink()
                                and (_CLIP_RE.fullmatch(src.name)
                                     or src.name == "list.txt")):
                            _copy_file(src, dest / "clips" / fmt / src.name)
            for fmt in ("doc", "ngang"):
                src = work / "out" / f"{slug}_{fmt}.mp4"
                if src.is_file() and not src.is_symlink():
                    _copy_file(src, dest / "out" / src.name)
            for name in paths.CONTACT_NAMES:
                src = work / name
                if src.is_file() and not src.is_symlink():
                    _copy_file(src, dest / name)
            # script.json cuối cùng như commit marker — chốt trong cùng lock
            # với kiểm tra cancel/stop, không còn cửa sổ huỷ sau khi file lên
            with self._lock:
                if job["state"] == "cancelled" or self._stop.is_set():
                    raise QueueError("việc đã bị dừng")
                _copy_file(work / "script.json", dest / "script.json")
                job.update(
                    published=True, state="succeeded", stage="done",
                    finished_at=_now(),
                    summary="Đã dựng video mới — mở xem và duyệt khi sẵn sàng")
                self._save_reg()
        finally:
            with self._lock:
                self._publishing = False


class _ProviderError(RuntimeError):
    """Lỗi gọi backend — không phải lỗi nháp, để việc báo failed đúng."""


def _creation_public(j: dict) -> dict:
    """Trường công khai của việc tạo video (đúng tập khoá đã định)."""
    return {"id": j["id"], "slug": j["slug"], "note": j.get("note", ""),
            "backend": j.get("backend"), "state": j["state"],
            "stage": j.get("stage", ""), "error": j.get("error", ""),
            "question": j.get("question", ""), "summary": j.get("summary", "")}
