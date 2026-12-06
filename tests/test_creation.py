"""Tests for prompt-based creation jobs + web routes (stubs only, no real AI)."""
import hashlib
import json
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from xuong import paths
from xuong.config import load as load_config
from xuong.revisions import (QueueError, RevisionQueue, _write_json,
                             _creation_public)
from xuong.creation_content import DraftError, NeedsInput, materialize
from xuong.web.app import create_app

ROOT = Path(__file__).resolve().parent.parent

MINI_CONFIG = """
[tts]
voice = "vi-VN-NamMinhNeural"
rate = "+18%"
scene_gap = 0.1
tail_pad = 0.1
retries = 0

[video]
fps = 10
doc = [320, 568]
ngang = [568, 320]
clip_min = 1.0
clip_max = 3.0
clip_target = 2.0
end_card_seconds = 0.5
crf = 30
preset = "ultrafast"

[visuals]
search_page_size = 5
large_max_mb = 60
medium_max_mb = 150
image_max_mb = 30
min_source_seconds = 1
skip_head_frac = 0.0
skip_tail_frac = 0.0
min_luma = 0.0
face_check = false
image_zoom = 0.0
image_exclude_patterns = []
image_min_side = 0
image_min_aspect = 0.0
image_max_aspect = 99.0
exclude_patterns = []
exclude_id_regex = "^$"
prefer_patterns = []

[subtitles]
font_name = "Arial"
max_words = 4
max_chars = 40
break_gap = 0.1
size_doc = 40
size_ngang = 40
pos_y_doc = 0.5
pos_y_ngang = 0.5
outline = 2
shadow = 1
highlight_color = "&H0000F6FF"

[audio]
target_lufs = -16.0
true_peak = -1.5
lra = 11.0
music_below_voice_lu = 12.0
duck_threshold = 0.03
duck_ratio = 8
duck_attack_ms = 20
duck_release_ms = 400
sfx_enabled = false

[qa]
duration_min = 1.0
duration_max = 60.0
lufs_min = -40.0
lufs_max = 0.0
subtitle_coverage_min = 0.5

[music]
credit_license = "CC BY 4.0"

[web]
host = "127.0.0.1"
port = 9891

[llm]
devin_bin = "devin-khong-co"

[agent]
backend = "devin"
auto_run = false
timeout_minutes = 3

[agent.backends.devin]
argv = ["{python}", "{project_dir}/tools/fake_revision.py", "{prompt_file}"]

[agent.backends.codex]
argv = ["{python}", "{project_dir}/tools/fake_revision.py"]
stdin = true
"""


@pytest.fixture
def mini_root(tmp_path, monkeypatch):
    # hàng đợi test: bỏ qua cổng ghim phiên Devin (backend mini vẫn là
    # fake-subprocess, không liên quan pin thật)
    monkeypatch.setattr(RevisionQueue, "_require_devin",
                        lambda self: None)
    root = tmp_path / "proj"
    for d in ("videos", "assets/music", "assets/fonts", "prompts", "tools"):
        (root / d).mkdir(parents=True)
    (root / "config.toml").write_text(MINI_CONFIG, encoding="utf-8")
    (root / "prompts" / "revise.md").write_text(
        "Luật:\n{{RULES}}\nNgữ cảnh:\n{{CONTEXT}}\n", encoding="utf-8")
    (root / "tools" / "fake_revision.py").write_bytes(
        (ROOT / "tools" / "fake_revision.py").read_bytes())
    monkeypatch.setenv("XUONG_ROOT", str(root))
    return root


def _mini_cfg(mini_root):
    return load_config()


def _script():
    narr = ["Bạn có biết? Trăng tròn nhìn rất đẹp trên bầu trời đêm khuya."] + \
        ["Cảnh này nói về trăng và ánh sáng phản chiếu của mặt trời."
         for _ in range(9)]
    return {"title": "Video Mới", "hook": "Bạn có biết?", "description": "d",
            "scenes": [{"narration": n, "keyword": "trăng",
                        "visual_query": "moon night sky"} for n in narr],
            "claims": [{"text": "claim một", "source_url": "https://x.vn"}],
            "sources": ["https://x.vn"]}


def _wait(job, q, timeout=10):
    t0 = time.time()
    while time.time() - t0 < timeout:
        cur = next(j for j in q.creations() if j["id"] == job["id"])
        if cur["state"] not in ("queued", "running"):
            return cur
        time.sleep(0.05)
    raise AssertionError("việc tạo không xong")


# ---------- routes ----------

def test_creation_routes(mini_root):
    q = RevisionQueue(_mini_cfg(mini_root),
                      videos_dir=mini_root / "videos")
    app = create_app(load_config(), videos_dir=mini_root / "videos",
                     queue=q)
    with TestClient(app, base_url="http://127.0.0.1") as c:
        assert c.post("/api/creations", json={
            "prompt": "  ", "backend": "devin"}).status_code == 400
        assert c.post("/api/creations", json={
            "prompt": "x" * 4001, "backend": "devin"}).status_code == 400
        # độ dài kiểm TRƯỚC khi strip: 4000 ký tự + khoảng trắng vẫn từ chối
        assert c.post("/api/creations", json={
            "prompt": "x" * 4000 + "   ", "backend": "devin"
        }).status_code == 400
        assert c.post("/api/creations", json={
            "prompt": "ok", "backend": "fake"}).status_code == 422
        assert c.post("/api/creations", json={
            "prompt": "ok", "backend": "devin",
            "slug": "tron"}).status_code == 422
        assert c.post("/api/creations", json={
            "prompt": "ok", "backend": "devin"},
            headers={"Origin": "http://evil.com"}).status_code == 403
        r = c.post("/api/creations", json={
            "prompt": "Trăng có bao nhiêu vết đen?", "backend": "codex"})
        assert r.status_code == 202
        j = r.json()
        assert j["state"] == "queued" and j["backend"] == "codex"
        assert j["slug"].startswith("video-")
        lst = c.get("/api/creations").json()
        assert lst["default_backend"] == "devin"
        assert lst["jobs"][0]["id"] == j["id"]
        assert c.post("/api/creations/9999/cancel").status_code == 404
    q.shutdown()


def test_creation_distinct_ids(mini_root):
    q = RevisionQueue(_mini_cfg(mini_root),
                      videos_dir=mini_root / "videos")
    try:
        a = q.submit_creation("Trăng và biển", "devin")
        b = q.submit_creation("Trăng và biển", "codex")
        assert a["id"] != b["id"] and a["slug"] != b["slug"]
        assert a["backend"] == "devin" and b["backend"] == "codex"
        # registry persist: queue mới đọc lại vẫn giữ đúng provider
        q2 = RevisionQueue(_mini_cfg(mini_root),
                           videos_dir=mini_root / "videos")
        got = {j["id"]: j for j in q2.creations()}
        assert got[a["id"]]["backend"] == "devin"
        assert got[b["id"]]["backend"] == "codex"
        with pytest.raises(QueueError):
            q.submit_creation("x", "khong-co")
    finally:
        q.shutdown()


# ---------- vòng đời việc tạo ----------

def _stub_story(script=None, factcheck=None):
    def fake(brief, backend, ask, stage, save):
        stage("research"); stage("writing"); stage("checking")
        save("sources", [{"id": "x"}])
        return (script or _script(),
                factcheck or {"items": [], "checked_at": "t",
                              "checker": "stub"})
    return fake


def _stub_build_with_files(self, job, work, from_step, log):
    from xuong import revisions as rev
    slug = job["slug"]
    out = work / "out"
    out.mkdir(parents=True, exist_ok=True)
    for fmt in ("doc", "ngang"):
        (out / f"{slug}_{fmt}.mp4").write_bytes(b"fake mp4 " + fmt.encode())
    for name in paths.CONTACT_NAMES:
        (work / name).write_bytes(b"png")
    return True


def test_creation_success(mini_root, monkeypatch):
    from xuong import revisions as rev
    q = RevisionQueue(_mini_cfg(mini_root),
                      videos_dir=mini_root / "videos")
    q.cfg.raw["agent"]["auto_run"] = True
    monkeypatch.setattr(rev, "create_story", _stub_story())
    monkeypatch.setattr(rev.RevisionQueue, "_auth_check",
                        lambda self, b, log: (True, ""))
    monkeypatch.setattr(rev.RevisionQueue, "_run_build",
                        _stub_build_with_files)
    monkeypatch.setattr(rev.RevisionQueue, "_verify",
                        lambda self, w, s, snap, plan=None: [])
    try:
        job = q.submit_creation("Vì sao trăng đổi hình?", "devin")
        done = _wait(job, q)
        assert done["state"] == "succeeded" and done["stage"] == "done"
        d = mini_root / "videos" / done["slug"]
        assert (d / "script.json").is_file()
        assert (d / "out" / f"{done['slug']}_doc.mp4").is_file()
        st = json.loads((d / "status.json").read_text())
        assert st["status"] == "cho_duyet"
        assert st["created_by_job"] == job["id"]
        # chỉ file của bản mới nằm trong dest; không file lạ
        assert not (d / "versions").exists()
        # status chỉ được tạo khi publish thành công
    finally:
        q.shutdown()


def test_creation_needs_input_and_failure(mini_root, monkeypatch):
    from xuong import revisions as rev
    q = RevisionQueue(_mini_cfg(mini_root),
                      videos_dir=mini_root / "videos")
    q.cfg.raw["agent"]["auto_run"] = True
    monkeypatch.setattr(rev.RevisionQueue, "_auth_check",
                        lambda self, b, log: (True, ""))

    def need(brief, backend, ask, stage, save):
        raise NeedsInput("Bạn muốn kể về chủ đề nào rõ hơn?")
    monkeypatch.setattr(rev, "create_story", need)
    try:
        job = q.submit_creation("làm gì đó mơ hồ", "devin")
        done = _wait(job, q)
        assert done["state"] == "need_user"
        assert done["question"]
        assert not (mini_root / "videos" / job["slug"]).exists()
    finally:
        q.shutdown()

    def boom(brief, backend, ask, stage, save):
        raise DraftError("AI chưa trả đúng JSON.")
    monkeypatch.setattr(rev, "create_story", boom)
    q2 = RevisionQueue(_mini_cfg(mini_root),
                       videos_dir=mini_root / "videos")
    q2.cfg.raw["agent"]["auto_run"] = True
    try:
        job = q2.submit_creation("trăng", "codex")
        done = _wait(job, q2)
        assert done["state"] == "failed"
        assert "JSON" in done["error"]
        assert not (mini_root / "videos" / job["slug"]).exists()
    finally:
        q2.shutdown()


def test_creation_cancel_before_publish(mini_root, monkeypatch):
    from xuong import revisions as rev
    q = RevisionQueue(_mini_cfg(mini_root),
                      videos_dir=mini_root / "videos")
    # auto_run off: việc chỉ nằm trong hàng -> dừng ngay
    try:
        job = q.submit_creation("trăng", "devin")
        res = q.cancel_creation(job["id"])
        assert res["state"] == "cancelled"
        assert not (mini_root / "videos" / job["slug"]).exists()
        with pytest.raises(QueueError):
            q.cancel_creation(job["id"])  # đã xong rồi
        assert q.cancel_creation(424242) is None
    finally:
        q.shutdown()


def test_creation_restart_recovery(mini_root, monkeypatch):
    """Restart giữa chừng: việc chưa publish -> failed, không có video; việc
    đã publish (status created_by_job khớp) -> succeeded."""
    q = RevisionQueue(_mini_cfg(mini_root),
                      videos_dir=mini_root / "videos")
    try:
        j1 = q.submit_creation("a", "devin")
        j1["state"] = "running"
        j2 = q.submit_creation("b", "devin")
        j2["state"] = "running"
        # mô phỏng j2 đã publish trước crash
        dest = mini_root / "videos" / j2["slug"]
        dest.mkdir(parents=True)
        _write_json(dest / "status.json",
                    {"status": "cho_duyet", "created_by_job": j2["id"]})
        _write_json(dest / "script.json", {"title": "t"})
        q._save_reg()
        q2 = RevisionQueue(_mini_cfg(mini_root),
                           videos_dir=mini_root / "videos")
        got = {j["id"]: j for j in q2.creations()}
        assert got[j1["id"]]["state"] == "failed"
        assert got[j2["id"]]["state"] == "succeeded"
        # không status nào được ghi cho việc fail (không vdir)
        assert not (mini_root / "videos" / j1["slug"]).exists()
        # dữ liệu ngoài việc vẫn nguyên
        other = mini_root / "videos" / "vid-khac"
        other.mkdir()
        (other / "script.json").write_text("{}")
        q2._save_reg()
        assert (other / "script.json").is_file()
        q2.shutdown()
    finally:
        q.shutdown()


def test_vdir_gate_hides_incomplete(mini_root):
    """Thư mục slug thiếu script.json (creation dở) -> 404 mọi route."""
    q = RevisionQueue(_mini_cfg(mini_root),
                      videos_dir=mini_root / "videos")
    (mini_root / "videos" / "vid-do-dang").mkdir()
    app = create_app(load_config(), videos_dir=mini_root / "videos",
                     queue=q)
    with TestClient(app, base_url="http://127.0.0.1") as c:
        assert c.get("/api/videos/vid-do-dang").status_code == 404
        assert c.post("/api/videos/vid-do-dang/review",
                      json={"action": "reject", "note": "x"}
                      ).status_code == 404
    q.shutdown()




# ---------- publish an toàn ----------

def test_publish_creation_never_touches_existing_slug(mini_root):
    """Đích videos/<slug> tồn tại sẵn -> lỗi, không đụng file của người dùng."""
    q = RevisionQueue(_mini_cfg(mini_root),
                      videos_dir=mini_root / "videos")
    slug = "video-ton-tai"
    dest = mini_root / "videos" / slug
    dest.mkdir()
    sentinel = dest / "sentinel.txt"
    sentinel.write_text("giữ nguyên", encoding="utf-8")
    work = mini_root / "wk"
    work.mkdir()
    (work / "script.json").write_text("{}", encoding="utf-8")
    job = {"id": 9, "kind": "create", "slug": slug, "note": "x",
           "state": "running"}
    try:
        with pytest.raises(OSError):
            q._publish_creation(job, work)
        assert sentinel.read_text(encoding="utf-8") == "giữ nguyên"
        assert not (dest / "script.json").exists()
        assert job["state"] == "running"
        assert q._publishing is False
    finally:
        q.shutdown()


def test_creation_cancel_refused_during_publish(mini_root, monkeypatch):
    """Cancel đúng lúc đang copy bị từ chối; publish hoàn tất thành succeeded."""
    from xuong import revisions as rev
    q = RevisionQueue(_mini_cfg(mini_root),
                      videos_dir=mini_root / "videos")
    slug = "video-pub-race"
    work = mini_root / "wk"
    work.mkdir()
    (work / "script.json").write_text("{}", encoding="utf-8")
    (work / "timing.json").write_text("{}", encoding="utf-8")
    job = {"id": 9, "kind": "create", "slug": slug, "note": "x",
           "state": "running"}
    q._jobs.append(job)
    gate = threading.Event()
    orig_copy = rev._copy_file

    def slow_copy(src, dst):
        if Path(src).name != "script.json":
            gate.wait(5)
        orig_copy(src, dst)

    monkeypatch.setattr(rev, "_copy_file", slow_copy)
    t = threading.Thread(target=q._publish_creation, args=(job, work))
    try:
        t.start()
        for _ in range(200):
            if q._publishing:
                break
            time.sleep(0.02)
        assert q._publishing
        with pytest.raises(QueueError, match="không thể dừng"):
            q.cancel_creation(9)
        assert job["state"] == "running"
    finally:
        gate.set()
        t.join()
        q.shutdown()
    dest = mini_root / "videos" / slug
    assert job["state"] == "succeeded" and job["stage"] == "done"
    assert (dest / "script.json").is_file()
    st = json.loads((dest / "status.json").read_text(encoding="utf-8"))
    assert st["status"] == "cho_duyet" and st["created_by_job"] == 9
    assert q._publishing is False


# ---------- music_choice ----------

def _mc_video_and_queue(mini_root):
    q = RevisionQueue(_mini_cfg(mini_root),
                      videos_dir=mini_root / "videos")
    d = mini_root / "videos" / "video-mc"
    rd = d / "revisions" / "1"
    rd.mkdir(parents=True)
    (d / "script.json").write_text(
        json.dumps({"title": "MC"}), encoding="utf-8")
    q._jobs.append({"id": 7, "slug": "video-mc", "note": "x",
                    "backend": "devin", "state": "need_user", "rev": 1,
                    "question": "chọn nhạc?", "settings": {},
                    "created_at": "2026-01-01T00:00:00"})
    return q, d, rd


def test_music_choice_string_sid_precision(mini_root):
    """sid chuỗi 19 chữ số giữ nguyên chuỗi (JS không ép int mất precision)."""
    q, d, rd = _mc_video_and_queue(mini_root)
    sid = "1234567890123456789"
    _write_json(rd / "music-choice.json",
                {"job_id": 7, "title": "Ly Nhân Sầu – TSB Remix",
                 "tiktok_sound_id": sid})
    app = create_app(load_config(), videos_dir=mini_root / "videos",
                     queue=q)
    try:
        with TestClient(app, base_url="http://127.0.0.1") as c:
            j = c.get("/api/videos/video-mc").json()
            mc = j["music_choice"]
            assert mc["tiktok_sound_id"] == sid
            assert isinstance(mc["tiktok_sound_id"], str)
            assert mc["title"] == "Ly Nhân Sầu – TSB Remix"
            # apple ids hợp lệ truyền nguyên chuỗi
            _write_json(rd / "music-choice.json",
                        {"job_id": 7, "title": "T",
                         "tiktok_sound_id": sid,
                         "apple_album_id": "6773228368",
                         "apple_track_id": "6773228702"})
            mc2 = c.get("/api/videos/video-mc").json()["music_choice"]
            assert mc2["apple_album_id"] == "6773228368"
            assert mc2["apple_track_id"] == "6773228702"
            # id xấu/sai dạng bị bỏ qua, không lọt ra ngoài
            for bad_al, bad_tr in (
                    ("0", "6773228702"), ("6773228368", ""),
                    ("javascript:alert(1)", "6773228702"),
                    ("6773228368", "https://evil/x"), (123, "6773228702")):
                _write_json(rd / "music-choice.json",
                            {"job_id": 7, "title": "T",
                             "tiktok_sound_id": sid,
                             "apple_album_id": bad_al,
                             "apple_track_id": bad_tr})
                mc3 = c.get("/api/videos/video-mc").json()["music_choice"]
                assert "apple_album_id" not in mc3
                assert "apple_track_id" not in mc3
    finally:
        q.shutdown()


def test_music_choice_rejects_bad_records(mini_root):
    q, d, rd = _mc_video_and_queue(mini_root)
    app = create_app(load_config(), videos_dir=mini_root / "videos",
                     queue=q)
    try:
        with TestClient(app, base_url="http://127.0.0.1") as c:
            # int sid (mất precision risk) -> None
            _write_json(rd / "music-choice.json",
                        {"job_id": 7, "title": "T",
                         "tiktok_sound_id": 1234567890123456789})
            assert c.get("/api/videos/video-mc").json()[
                "music_choice"] is None
            # chuỗi ngắn / không phải số -> None
            for bad in ("123", "abc123456789012345678"):
                _write_json(rd / "music-choice.json",
                            {"job_id": 7, "title": "T",
                             "tiktok_sound_id": bad})
                assert c.get("/api/videos/video-mc").json()[
                    "music_choice"] is None
            # job_id lệch -> None
            _write_json(rd / "music-choice.json",
                        {"job_id": 8, "title": "T",
                         "tiktok_sound_id": "1234567890123456789"})
            assert c.get("/api/videos/video-mc").json()[
                "music_choice"] is None
            # state khác need_user -> None
            _write_json(rd / "music-choice.json",
                        {"job_id": 7, "title": "T",
                         "tiktok_sound_id": "1234567890123456789"})
            q._jobs[0]["state"] = "running"
            assert c.get("/api/videos/video-mc").json()[
                "music_choice"] is None
    finally:
        q.shutdown()

def test_voice_only_endpoint(mini_root):
    """Export 'chỉ giọng' khớp digest QA -> tải được; QA lệch -> 404/ẩn."""
    q, d, rd = _mc_video_and_queue(mini_root)
    qa_bytes = b'{"ready_for_review":true,"checks":[]}'
    (d / "qa.json").write_bytes(qa_bytes)
    key = hashlib.sha256(qa_bytes).hexdigest()
    exp = mini_root / "exports" / "video-mc" / key
    exp.mkdir(parents=True)
    (exp / "doc-giong-doc.mp4").write_bytes(b"voice only mp4")
    _write_json(rd / "music-choice.json",
                {"job_id": 7, "title": "T",
                 "tiktok_sound_id": "1234567890123456789"})
    app = create_app(load_config(), videos_dir=mini_root / "videos",
                     queue=q)
    try:
        with TestClient(app, base_url="http://127.0.0.1") as c:
            j = c.get("/api/videos/video-mc").json()
            assert j["voice_only_url"] == "/api/videos/video-mc/voice-only"
            r = c.get(j["voice_only_url"])
            assert r.status_code == 200
            assert r.content == b"voice only mp4"
            # QA đổi -> export không còn khớp bản hiện tại -> ẩn + 404
            (d / "qa.json").write_bytes(b'{"ready_for_review":false}')
            assert (c.get("/api/videos/video-mc/voice-only")
                    .status_code == 404)
            assert c.get("/api/videos/video-mc").json()[
                "voice_only_url"] is None
            # không có pending music -> không lộ url dù file tồn tại
            q._jobs[0]["state"] = "running"
            (d / "qa.json").write_bytes(qa_bytes)
            assert c.get("/api/videos/video-mc").json()[
                "voice_only_url"] is None
    finally:
        q.shutdown()


# ---------- materialize (pure) ----------

def test_materialize_refuses_bad_evidence_and_ids():
    docs = [{"id": "NASA-1", "title": "Moon", "query": "moon",
             "url": "https://images.nasa.gov/details/NASA-1",
             "excerpt": "The Moon reflects sunlight and creates tides on "
                        "Earth through gravity."}]
    raw = {"title": "t", "hook": "Bạn có biết?", "description": "d",
           "scenes": [{"narration": f"cảnh {i} về trăng đêm khuya",
                       "keyword": "trăng", "images": ["NASA-1"]}
                      for i in range(10)],
           "claims": [{"text": "mặt trăng phản chiếu",
                       "source_id": "NASA-1",
                       "evidence": "reflects sunlight"}]}
    # id hình không có trong docs -> từ chối
    bad = json.loads(json.dumps(raw))
    bad["scenes"][0]["images"] = ["KHONG-CO"]
    with pytest.raises(DraftError):
        materialize(bad, docs)
    # evidence không khớp nguyên văn excerpt -> từ chối
    bad2 = json.loads(json.dumps(raw))
    bad2["claims"][0]["evidence"] = "nội dung bịa không có trong excerpt"
    with pytest.raises(DraftError):
        materialize(bad2, docs)
    # source_id không tồn tại -> từ chối
    bad3 = json.loads(json.dumps(raw))
    bad3["claims"][0]["source_id"] = "NASA-999"
    with pytest.raises(DraftError):
        materialize(bad3, docs)


# ---------- strict_visual_ids (visuals.build_visuals, NASA/FF mocked) ----------

def _strict_item(nid):
    return {"data": [{"nasa_id": nid, "title": f"Pic {nid}",
                      "media_type": "image", "keywords": ["moon"],
                      "center": "JPL", "photographer": "X"}],
            "links": [], "href": "https://images.nasa.gov/x"}


def _strict_mocks(monkeypatch, *, pick_image=("http://x/a.jpg", 10)):
    from xuong import visuals, nasa, ff, framecheck
    calls = {"search": 0}
    monkeypatch.setattr(nasa, "search_by_id",
                        lambda nid, root=None: [_strict_item(nid)])

    def fake_search(*a, **k):
        calls["search"] += 1
        return []
    monkeypatch.setattr(nasa, "search_items", fake_search)
    monkeypatch.setattr(nasa, "collection_assets",
                        lambda item, root=None: ["http://x/a.jpg"])
    monkeypatch.setattr(nasa, "has_captions", lambda urls: False)
    monkeypatch.setattr(nasa, "pick_image_asset",
                        lambda urls, mx: pick_image)

    def dl(url, dest):
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(b"img")
        return dest
    monkeypatch.setattr(nasa, "download", dl)
    monkeypatch.setattr(framecheck, "check_image", lambda *a, **k: None)
    frames_by_name = {}

    def fake_cut_img(cfg, img, frames, size, out, variant):
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(b"clip")
        frames_by_name[out.name] = frames
    monkeypatch.setattr(visuals, "_cut_image_clip", fake_cut_img)
    monkeypatch.setattr(ff, "count_frames",
                        lambda cfg, p: frames_by_name.get(p.name, 0))
    monkeypatch.setattr(visuals, "_concat_base", lambda *a, **k: None)
    return calls


def _strict_script(**kw):
    base = {"narration": "trăng đêm khuya đẹp lắm",
            "keyword": "trăng", "visual_query": "moon night"}
    base.update(kw)
    return {"scenes": [dict(base), dict(base)]}


def test_strict_visual_ids_repeat_pin_no_query(mini_root, monkeypatch):
    """Cùng 1 ảnh ghim strict ở 2 cảnh + 2 đoạn cùng cảnh: dùng đúng id,
    không gọi tìm kiếm query nào."""
    from xuong import visuals
    calls = _strict_mocks(monkeypatch)
    sc = {"visual_ids": ["PIC-A"], "strict_visual_ids": True}
    script = _strict_script(**sc)
    timeline = {"fps": 10, "scenes": [
        {"index": 1, "slot_frames": 40},
        {"index": 2, "slot_frames": 20}]}
    cfg = load_config()
    out = visuals.build_visuals("video-strict", script, timeline, cfg,
                                log=lambda *a: None)
    s1 = out["scenes"][0]["segments"]
    s2 = out["scenes"][1]["segments"]
    assert [s["nasa_id"] for s in s1] == ["PIC-A", "PIC-A"]
    assert all(s.get("pinned") is True for s in s1 + s2)
    assert s1[1].get("reused") is True
    assert [s["nasa_id"] for s in s2] == ["PIC-A"]
    assert s2[0].get("reused") is True
    assert calls["search"] == 0


def test_strict_visual_ids_fail_closed(mini_root, monkeypatch):
    """Pin không dùng được -> FFError, KHÔNG rơi về tìm kiếm khác."""
    from xuong import visuals, ff
    # tài nguyên pin không chuẩn bị được (không có bản ảnh đủ nhỏ)
    calls = _strict_mocks(monkeypatch, pick_image=None)
    sc = {"visual_ids": ["PIC-HONG"], "strict_visual_ids": True}
    timeline = {"fps": 10, "scenes": [
        {"index": 1, "slot_frames": 20},
        {"index": 2, "slot_frames": 20}]}
    with pytest.raises(ff.FFError, match="không dùng được hình đã chọn"):
        visuals.build_visuals("video-strict2", _strict_script(**sc),
                              timeline, load_config(), log=lambda *a: None)
    assert calls["search"] == 0
    # pin nằm trong blocklist -> cũng lỗi đóng, không fallback
    calls = _strict_mocks(monkeypatch)
    (mini_root / "config").mkdir(exist_ok=True)
    (mini_root / "config" / "blocklist.txt").write_text(
        "PIC-B\n", encoding="utf-8")
    with pytest.raises(ff.FFError, match="không dùng được hình đã chọn"):
        visuals.build_visuals("video-strict3",
                              _strict_script(visual_ids=["PIC-B"],
                                             strict_visual_ids=True),
                              timeline, load_config(), log=lambda *a: None)
    assert calls["search"] == 0
