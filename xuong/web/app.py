"""FastAPI review page: list videos, details, review queue, music, media."""
from __future__ import annotations

import hashlib
import json
import mimetypes
import os
import re
import tempfile
import urllib.parse
from pathlib import Path

from typing import Literal

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from pydantic import BaseModel

from .. import music as music_mod
from .. import paths
from ..config import Config, ConfigError, check_music_filename
from ..config import load as load_config, for_video
from ..revisions import QueueError, RevisionQueue

_SAFE_NAME = re.compile(r"^[A-Za-z0-9_.-]+$")
STATUS_LABELS = {"cho_duyet": "chờ duyệt", "da_duyet": "đã duyệt",
                 "tra_lai": "trả lại", "dang_sua": "đang sửa",
                 "sua_loi": "sửa lỗi", "can_hoi": "cần hỏi"}
_LOOPBACK = {"127.0.0.1", "localhost", "::1", "[::1]"}
_MAX_UPLOAD = 50 * 1024 * 1024
_WEB_BACKENDS = {"devin", "codex"}


def _read_json(path: Path):
    if path.exists():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            return None
    return None


_MARKER = "_publishing.json"


def _display_dir(vdir: Path) -> Path:
    """Khi đang xuất bản dở: đọc từ snapshot last-good thay file đang ghi đè."""
    mk = _read_json(vdir / _MARKER)
    if mk and isinstance(mk.get("version"), int):
        snap = vdir / "versions" / f"v{mk['version']}"
        if snap.is_dir():
            return snap
    return vdir


def _status(vdir: Path) -> dict:
    st = _read_json(vdir / "status.json") or {}
    return {
        "status": st.get("status", "cho_duyet"),
        "note": st.get("note", ""),
        "updated_at": st.get("updated_at"),
        "history": st.get("history", []),
    }


def _media_path(vdir: Path, name: str) -> Path | None:
    if not _SAFE_NAME.match(name) or ".." in name:
        return None
    if name in paths.CONTACT_NAMES:
        p = vdir / name
    else:
        p = vdir / "out" / name
    try:
        p.resolve().relative_to(vdir.resolve())
    except ValueError:
        return None
    if not p.is_file() or p.is_symlink():
        return None
    return p


def _range_response(request: Request, path: Path) -> Response:
    data_len = path.stat().st_size
    ctype = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
    rng = request.headers.get("range")
    if not rng:
        return FileResponse(path, media_type=ctype,
                            headers={"Accept-Ranges": "bytes"})
    m = re.match(r"bytes=(\d*)-(\d*)$", rng.strip())
    if not m:
        return Response(status_code=416)
    start_s, end_s = m.groups()
    if start_s == "" and end_s == "":
        return Response(status_code=416)
    if start_s == "":
        length = int(end_s)
        start = max(0, data_len - length)
        end = data_len - 1
    else:
        start = int(start_s)
        end = int(end_s) if end_s else data_len - 1
    end = min(end, data_len - 1)
    if start > end:
        return Response(status_code=416)
    with open(path, "rb") as fh:
        fh.seek(start)
        body = fh.read(end - start + 1)
    return Response(
        content=body, status_code=206, media_type=ctype,
        headers={
            "Content-Range": f"bytes {start}-{end}/{data_len}",
            "Accept-Ranges": "bytes",
            "Content-Length": str(len(body)),
        })


class ReviewBody(BaseModel):
    action: str
    note: str = ""
    backend: str | None = None


class SettingsBody(BaseModel):
    rate: str | None = None
    music_file: str | None = None


class CreateBody(BaseModel):
    model_config = {"extra": "forbid"}
    prompt: str
    backend: Literal["devin", "codex"]


def _music_choice(d: Path, job: dict | None) -> dict | None:
    """Đọc revisions/<rev>/music-choice.json hợp lệ — chỉ khi việc hiện tại
    đang need_user, đúng job_id, thư mục nội bộ không symlink."""
    rev = job.get("rev") if job else None
    if (not job or job.get("state") != "need_user"
            or not isinstance(rev, int) or isinstance(rev, bool)):
        return None
    rroot = d / "revisions"
    rdir = rroot / str(rev)
    try:
        if (not rdir.is_dir() or rdir.is_symlink()
                or rroot.is_symlink()):
            return None
        f = rdir / "music-choice.json"
        if not f.is_file() or f.is_symlink():
            return None
        f.resolve().relative_to(d.resolve())
    except (OSError, ValueError):
        return None
    data = _read_json(f)
    if not isinstance(data, dict):
        return None
    if data.get("job_id") != job.get("id"):
        return None
    title = data.get("title")
    sid = data.get("tiktok_sound_id")
    # sid là chuỗi số (có thể 19 chữ số) — giữ nguyên chuỗi, không ép int
    if (not isinstance(title, str) or not title.strip() or len(title) > 160
            or not isinstance(sid, str)
            or not re.fullmatch(r"[0-9]{15,21}", sid)):
        return None
    result = {"title": title.strip(), "tiktok_sound_id": sid}
    album = data.get("apple_album_id")
    track = data.get("apple_track_id")
    if all(isinstance(x, str)
           and re.fullmatch(r"[1-9][0-9]{5,13}", x)
           for x in (album, track)):
        result.update(apple_album_id=album, apple_track_id=track)
    return result


def _voice_only_file(d: Path, dd: Path) -> Path | None:
    """File xuất 'chỉ giọng' khớp đúng QA snapshot hiện tại — không dựng,
    chỉ phục vụ bản đã dựng sẵn dưới exports/<slug>/<sha256(qa.json)>/."""
    qa = dd / "qa.json"
    if not qa.is_file() or qa.is_symlink():
        return None
    try:
        key = hashlib.sha256(qa.read_bytes()).hexdigest()
    except OSError:
        return None
    root = paths._root() / "exports" / d.name
    f = root / key / "doc-giong-doc.mp4"
    try:
        for pth in (paths._root() / "exports", root, root / key, f):
            if pth.is_symlink():
                return None
        if not f.is_file():
            return None
        f.resolve().relative_to((paths._root() / "exports").resolve())
    except (OSError, ValueError):
        return None
    return f


def create_app(cfg: Config | None = None,
               videos_dir: Path | None = None,
               queue: RevisionQueue | None = None) -> FastAPI:
    cfg = cfg or load_config()
    vids = Path(videos_dir) if videos_dir else paths.videos_dir()
    if queue is None:
        queue = RevisionQueue(cfg, videos_dir=vids)
    app = FastAPI(title="Xưởng video — trang duyệt")
    index_html = (Path(__file__).parent / "index.html").read_text("utf-8")

    @app.middleware("http")
    async def _mutation_guard(request: Request, call_next):
        if request.method in ("POST", "PUT", "DELETE", "PATCH"):
            if cfg.web.host not in ("127.0.0.1", "localhost"):
                return JSONResponse(
                    status_code=403,
                    content={"detail": "web.host không phải loopback — "
                                       "mọi thay đổi bị khoá"})
            host_header = (request.headers.get("host") or "").lower()
            host = host_header.split(":")[0].strip("[]")
            if host not in _LOOPBACK:
                return JSONResponse(
                    status_code=403,
                    content={"detail": "chỉ nhận thay đổi từ loopback"})
            origin = request.headers.get("origin")
            if origin:
                o = urllib.parse.urlparse(origin)
                if (o.scheme not in ("http", "https")
                        or o.scheme != request.url.scheme
                        or o.netloc.lower() != host_header):
                    return JSONResponse(
                        status_code=403,
                        content={"detail": "Origin khác nguồn — từ chối"})
        return await call_next(request)

    @app.on_event("startup")
    def _startup():
        queue.start()

    @app.on_event("shutdown")
    def _shutdown():
        queue.shutdown()

    def vdir(slug: str) -> Path:
        try:
            paths.check_slug(slug)
        except ValueError:
            raise HTTPException(404, "Slug không hợp lệ")
        d = vids / slug
        sp = d / "script.json"
        if (not d.is_dir() or d.is_symlink()
                or not sp.is_file() or sp.is_symlink()):
            raise HTTPException(404, "Không có video này")
        try:
            d.resolve().relative_to(vids.resolve())
        except ValueError:
            raise HTTPException(404, "Không có video này")
        return d

    @app.get("/", response_class=Response)
    def index():
        return Response(index_html, media_type="text/html")

    @app.get("/api/videos")
    def list_videos():
        out = []
        if vids.is_dir():
            for d in sorted(vids.iterdir()):
                if not (d.is_dir() and not d.is_symlink()
                        and paths.SLUG_RE.match(d.name)):
                    continue
                active = _display_dir(d)
                sp = active / "script.json"
                if not sp.is_file() or sp.is_symlink():
                    continue
                script = _read_json(sp)
                if script is None:
                    continue
                qa = _read_json(active / "qa.json") or {}
                checks = qa.get("checks") or []
                n_ok = sum(1 for c in checks if c.get("dat"))
                job = queue.job_for(d.name)
                out.append({
                    "slug": d.name,
                    "title": script.get("title", d.name),
                    "duration": (qa.get("measured") or {}).get("duration_doc"),
                    "ready_for_review": bool(qa.get("ready_for_review")),
                    "qa_passed": n_ok,
                    "qa_total": len(checks),
                    "review": _status(d),
                    "job_state": job["state"] if job else None,
                })
        return out

    def _effective_settings(d: Path) -> dict:
        try:
            eff = for_video(cfg, _display_dir(d))
        except (ConfigError, OSError) as e:
            return {"error": str(e)}
        tr = eff.music_track_for(d.name)
        return {
            "rate": eff.tts.rate, "voice": eff.tts.voice,
            "music_file": eff.music.file,
            "music_selected": tr.file if tr else None,
            "music_title": tr.title if tr else None,
            "music_source": tr.source if tr else None,
        }

    @app.get("/api/videos/{slug}")
    def video_detail(slug: str):
        d = vdir(slug)
        dd = _display_dir(d)
        job = queue.job_for(slug)
        mc = _music_choice(d, job)
        vf = _voice_only_file(d, dd) if mc else None
        return {
            "slug": slug,
            "script": _read_json(dd / "script.json"),
            "factcheck": _read_json(dd / "factcheck.json"),
            "credits": _read_json(dd / "credits.json"),
            "qa": _read_json(dd / "qa.json"),
            "timing": _read_json(dd / "timing.json"),
            "status": _status(d),
            "job": job,
            "music_choice": mc,
            "voice_only_url": (f"/api/videos/{slug}/voice-only"
                               if vf else None),
            "versions": queue.versions(slug),
            "settings": _effective_settings(d),
            "backend": (cfg.raw.get("agent") or {}).get("backend", "devin"),
        }

    @app.get("/api/videos/{slug}/voice-only")
    def voice_only(slug: str):
        d = vdir(slug)
        f = _voice_only_file(d, _display_dir(d))
        if f is None:
            raise HTTPException(404, "Không có bản chỉ giọng cho bản hiện tại")
        return FileResponse(f, media_type="video/mp4",
                            filename=f"{slug}-chi-giong-doc.mp4")

    @app.post("/api/creations", status_code=202)
    def create_video(body: CreateBody):
        if len(body.prompt) > 4000:
            return JSONResponse(
                status_code=400,
                content={"detail": "Ý tưởng tối đa 4000 ký tự"})
        prompt = body.prompt.strip()
        if not prompt:
            return JSONResponse(
                status_code=400,
                content={"detail": "Nêu ý tưởng video (1–4000 ký tự)"})
        try:
            job = queue.submit_creation(prompt, body.backend)
        except QueueError as e:
            return JSONResponse(status_code=409,
                                content={"detail": str(e)})
        return queue.public_creation(job)

    @app.get("/api/devin-worktree")
    def devin_worktree():
        return queue.devin_status()

    @app.get("/api/creations")
    def creations_list():
        return {"jobs": queue.creations(),
                "default_backend":
                    (cfg.raw.get("agent") or {}).get("backend", "devin")}

    @app.post("/api/creations/{job_id}/cancel")
    def cancel_creation(job_id: int):
        try:
            job = queue.cancel_creation(job_id)
        except QueueError as e:
            return JSONResponse(status_code=409,
                                content={"detail": str(e)})
        if job is None:
            raise HTTPException(404, "Không có việc tạo này")
        return queue.public_creation(job)

    @app.post("/api/videos/{slug}/review")
    def review(slug: str, body: ReviewBody):
        d = vdir(slug)
        if body.action not in ("approve", "reject"):
            raise HTTPException(400, "action phải là approve hoặc reject")
        job = queue.job_for(slug)
        if job and job["state"] in ("queued", "running"):
            return JSONResponse(status_code=409, content={
                "detail": "Video đang có việc sửa — chờ xong hoặc bấm Dừng"})
        if body.action == "approve":
            try:
                res = queue.approve(slug, body.note)
            except QueueError as e:
                return JSONResponse(status_code=409,
                                    content={"detail": str(e)})
            return {"ok": True, "status": res["status"]}
        note = body.note.strip()
        if not note or len(note) > 4000:
            raise HTTPException(400, "Ghi chú trả lại phải có nội dung, tối đa 4000 ký tự")
        backend = body.backend
        if backend is not None and backend not in _WEB_BACKENDS:
            raise HTTPException(400, "backend chỉ được là devin hoặc codex")
        try:
            job = queue.submit(slug, note, backend=backend)
        except QueueError as e:
            return JSONResponse(status_code=409, content={"detail": str(e)})
        return {"ok": True, "status": "dang_sua", "job": job}

    @app.post("/api/videos/{slug}/settings")
    def settings(slug: str, body: SettingsBody):
        d = vdir(slug)
        updates = {}
        if body.rate is not None:
            updates["rate"] = body.rate
        if body.music_file is not None:
            updates["music_file"] = body.music_file
        if not updates:
            raise HTTPException(400, "Phải có 'rate' hoặc 'music_file'")
        try:
            job = queue.submit(
                slug, note="đổi cài đặt qua trang", settings=updates)
        except QueueError as e:
            return JSONResponse(status_code=409, content={"detail": str(e)})
        return {"ok": True, "status": "dang_sua", "job": job}

    @app.post("/api/videos/{slug}/cancel")
    def cancel(slug: str):
        vdir(slug)
        try:
            job = queue.cancel(slug)
        except QueueError as e:
            return JSONResponse(status_code=409, content={"detail": str(e)})
        return {"ok": True, "job": job}

    @app.get("/api/music")
    def music_list():
        mdir = paths.music_dir()
        tracks = []
        for t in music_mod.available_tracks(cfg):
            f = mdir / t.file
            if f.is_file() and not f.is_symlink():
                tracks.append({"file": t.file, "title": t.title,
                               "source": t.source, "artist": t.artist})
        return {"tracks": tracks}

    @app.put("/api/music/{filename}")
    async def music_upload(filename: str, request: Request):
        try:
            check_music_filename(filename)
        except ConfigError as e:
            raise HTTPException(400, str(e))
        mdir = paths.music_dir()
        if mdir.is_symlink():
            raise HTTPException(500, "thư mục nhạc là symlink — từ chối")
        mdir.mkdir(parents=True, exist_ok=True)
        dest = mdir / filename
        if dest.exists() or dest.is_symlink():
            raise HTTPException(409, "Đã có file này — đổi tên khác")
        suffix = Path(filename).suffix.lower()
        fd, tmp = tempfile.mkstemp(dir=mdir, prefix=filename + ".",
                                   suffix=".part")
        tmp_p = Path(tmp)
        size = 0
        try:
            with os.fdopen(fd, "wb") as fh:
                async for chunk in request.stream():
                    size += len(chunk)
                    if size > _MAX_UPLOAD:
                        raise HTTPException(413, "File quá 50 MiB")
                    fh.write(chunk)
            from .. import ff
            try:
                info = ff.ffprobe_json(
                    cfg, tmp_p,
                    extra=["-protocol_whitelist", "file",
                           "-format_whitelist", "mp3,mov,wav"])
            except ff.FFError:
                raise HTTPException(400, "File không đọc được — không phải audio")
            fmt = (info.get("format") or {}).get("format_name", "")
            streams = info.get("streams") or []
            by_suffix = {".mp3": {"mp3"}, ".wav": {"wav"},
                         ".m4a": {"mov,mp4,m4a,3gp,3g2,mj2"}}
            has_audio = any(s.get("codec_type") == "audio"
                            for s in streams)
            has_video = any(s.get("codec_type") == "video"
                            and s.get("disposition", {}).get("attached_pic", 0)
                            == 0 for s in streams)
            if (not has_audio or has_video
                    or fmt not in by_suffix.get(suffix, set())):
                raise HTTPException(
                    400, f"File không phải audio {suffix} (định dạng: {fmt})")
            try:
                os.link(tmp, dest)  # không ghi đè: EEXIST -> 409
            except FileExistsError:
                raise HTTPException(409, "Đã có file này — đổi tên khác")
            except FileNotFoundError:
                raise HTTPException(409, "Đã có file này — đổi tên khác")
        finally:
            tmp_p.unlink(missing_ok=True)
        return {"ok": True, "file": filename}

    @app.get("/media/{slug}/versions/{number}/{name}")
    def media_version(slug: str, number: int, name: str, request: Request):
        d = vdir(slug)
        if number < 1:
            raise HTTPException(404, "Không có phiên bản")
        if name not in paths.CONTACT_NAMES and name not in (
                f"{slug}_doc.mp4", f"{slug}_ngang.mp4"):
            raise HTTPException(404, "Không có file")
        base = d / "versions" / f"v{number}"
        try:
            base.resolve().relative_to(d.resolve())
        except ValueError:
            raise HTTPException(404, "Không có file")
        if base.is_symlink():
            raise HTTPException(404, "Không có file")
        p = base / name if name in paths.CONTACT_NAMES else base / "out" / name
        try:
            p.resolve().relative_to(base.resolve())
        except ValueError:
            raise HTTPException(404, "Không có file")
        if not p.is_file() or p.is_symlink():
            raise HTTPException(404, "Không có file")
        return _range_response(request, p)

    @app.get("/media/{slug}/{name}")
    def media(slug: str, name: str, request: Request):
        d = vdir(slug)
        p = _media_path(_display_dir(d), name)
        if p is None:
            raise HTTPException(404, "Không có file")
        return _range_response(request, p)

    return app
