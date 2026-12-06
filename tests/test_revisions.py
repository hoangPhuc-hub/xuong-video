"""Tests for per-video config, custom music, revision queue and web APIs."""
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from xuong import paths
from xuong.config import (ConfigError, check_music_filename, for_video,
                          load as load_config, save_video_settings,
                          validate_overrides, MusicTrack)
from xuong.revisions import (QueueError, RevisionQueue, _write_json,
                             normalize_settings,
                             settings_plan, speed_note_plan, validate_plan)
from xuong.web.app import create_app

ROOT = Path(__file__).resolve().parent.parent
FFMPEG = load_config().ffmpeg_bin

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
backend = "fake"
auto_run = true
timeout_minutes = 3

[agent.backends.fake]
argv = ["{python}", "{project_dir}/tools/fake_revision.py", "{prompt_file}"]
"""


def _ffmpeg(args, cwd=None):
    r = subprocess.run([FFMPEG, "-hide_banner", "-y", *args],
                       cwd=cwd, capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, r.stderr[-600:]
    return r


@pytest.fixture
def mini_root(tmp_path, monkeypatch):
    root = tmp_path / "proj"
    for d in ("videos", "assets/music", "assets/fonts", "prompts", "tools"):
        (root / d).mkdir(parents=True)
    (root / "config.toml").write_text(MINI_CONFIG, encoding="utf-8")
    (root / "AGENTS.md").write_text("Luật thử.", encoding="utf-8")
    (root / "prompts" / "revise.md").write_text(
        "Luật:\n{{RULES}}\nNgữ cảnh:\n{{CONTEXT}}\n", encoding="utf-8")
    (root / "tools" / "fake_revision.py").write_bytes(
        (ROOT / "tools" / "fake_revision.py").read_bytes())
    font = ROOT / "assets" / "fonts" / "Arial Bold.ttf"
    if font.is_file():
        (root / "assets" / "fonts" / "Arial Bold.ttf").write_bytes(
            font.read_bytes())
    monkeypatch.setenv("XUONG_ROOT", str(root))
    return root


def _mini_cfg(mini_root):
    return load_config()


def _make_video(root, slug="vid-thu"):
    """Minimal schema-valid built video: 10 scenes, ~20s, intermediates."""
    d = root / "videos" / slug
    for sub in ("out", "audio", "clips/doc", "clips/ngang"):
        (d / sub).mkdir(parents=True)
    narr = []
    narr.append("Bạn có biết? Trăng tròn trên bầu trời đêm nhìn rất đẹp "
                "và khiến người ta thắc mắc về vũ trụ rộng lớn.")
    for i in range(2, 11):
        narr.append("Cảnh này nói về trăng và cách ánh sáng mặt trời "
                    "phản chiếu tạo nên vẻ đẹp kỳ lạ trên bầu trời đêm khuya.")
    (d / "script.json").write_text(json.dumps({
        "title": "Video Thử", "hook": "Bạn có biết?", "description": "d",
        "scenes": [{"narration": n, "keyword": "trăng",
                    "visual_query": "moon night sky"} for n in narr],
        "claims": [{"text": "claim một", "source_url": "https://x.vn"}],
        "sources": ["https://x.vn"],
    }, ensure_ascii=False), encoding="utf-8")
    fps, slot = 10, 20
    scenes_tl, offset = [], 0.0
    for i, text in enumerate(narr, 1):
        toks = text.split()
        step = 1.8 / len(toks)
        words = [{"text": t, "start": round(offset + j * step, 3),
                  "end": round(offset + (j + 1) * step, 3), "scene": i}
                 for j, t in enumerate(toks)]
        scenes_tl.append({"index": i, "file": f"scene_{i:02d}.mp3",
                          "file_duration": 1.9, "eff": 1.9,
                          "start_frame": (i - 1) * slot, "slot_frames": slot,
                          "method": "word_boundary", "words": words})
        offset += slot / fps
    timeline = {"fps": fps, "scene_gap": 0.1, "tail_pad": 0.1,
                "total_frames": 10 * slot, "total_seconds": 10 * slot / fps,
                "methods": {"word_boundary": 10}, "scenes": scenes_tl}
    (d / "audio" / "timeline.json").write_text(
        json.dumps(timeline), encoding="utf-8")
    total_s = 10 * slot / fps
    _ffmpeg(["-f", "lavfi", "-i", f"sine=frequency=440:duration={total_s}",
             "-ar", "48000", "-ac", "2", str(d / "audio" / "voice.wav")])
    names = [f"s{i:02d}_c01.mp4" for i in range(1, 11)]
    for fmt, wh in (("doc", "320x568"), ("ngang", "568x320")):
        _ffmpeg(["-f", "lavfi", "-i",
                 f"color=c=0x334455:s={wh}:r={fps}:d={total_s}",
                 "-frames:v", str(10 * slot), "-c:v", "libx264",
                 "-preset", "ultrafast", "-pix_fmt", "yuv420p",
                 str(d / f"base_{fmt}.mp4")])
        one = d / "clips" / fmt / names[0]
        _ffmpeg(["-f", "lavfi", "-i",
                 f"color=c=0x553322:s={wh}:r={fps}:d=2",
                 "-frames:v", str(slot), "-c:v", "libx264",
                 "-preset", "ultrafast", "-pix_fmt", "yuv420p", str(one)])
        import shutil as _sh
        for c in names[1:]:
            _sh.copyfile(one, d / "clips" / fmt / c)
        _ffmpeg(["-f", "lavfi", "-i",
                 f"color=c=0x112233:s={wh}:r={fps}:d={total_s + 0.5}",
                 "-f", "lavfi", "-i",
                 f"sine=frequency=220:duration={total_s + 0.5}",
                 "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt",
                 "yuv420p", "-c:a", "aac", "-ar", "48000", "-shortest",
                 str(d / "out" / f"{slug}_{fmt}.mp4")])
    (d / "visuals.json").write_text(json.dumps({
        "scenes": [{"index": i, "slot_frames": slot,
                    "segments": [{"clip": f"s{i:02d}_c01.mp4", "frames": slot,
                                  "media_type": "image", "nasa_id": f"x{i}"}]}
                   for i in range(1, 11)],
        "missing_scenes": [], "rejected": []}), encoding="utf-8")
    (d / "credits.json").write_text(json.dumps({
        "visuals": [{"scene": i, "clip": f"s{i:02d}_c01.mp4",
                     "nasa_id": f"x{i}", "title": f"t{i}",
                     "page_url": f"https://images.nasa.gov/details/x{i}"}
                    for i in range(1, 11)],
        "music": None}), encoding="utf-8")
    (d / "factcheck.json").write_text(json.dumps(
        {"items": [{"claim": "claim một", "verdict": "đúng"}]}),
        encoding="utf-8")
    (d / "status.json").write_text(json.dumps(
        {"status": "tra_lai", "note": "sửa lại", "history": []}),
        encoding="utf-8")
    return d


def _wait_job(queue, slug, states=("succeeded", "failed", "need_user",
                                   "cancelled"), timeout=120.0):
    t0 = time.time()
    while time.time() - t0 < timeout:
        j = queue.job_for(slug)
        if j and j["state"] in states:
            return j
        time.sleep(0.3)
    raise AssertionError(f"job không xong sau {timeout}s: {queue.job_for(slug)}")


# ---------- per-video config ----------

def test_for_video_merge_isolation(mini_root):
    cfg = _mini_cfg(mini_root)
    d = mini_root / "videos" / "vid-a"
    d.mkdir(parents=True)
    (d / "config.toml").write_text(
        '[tts]\nrate = "+25%"\n[subtitles]\noutline = 5\n', encoding="utf-8")
    eff = for_video(cfg, d)
    assert eff.tts.rate == "+25%" and eff.subtitles.outline == 5
    assert eff is not cfg and eff.raw is not cfg.raw
    # base cfg không bị đụng
    assert cfg.tts.rate == "+18%" and cfg.subtitles.outline == 2
    d2 = mini_root / "videos" / "vid-b"
    d2.mkdir()
    eff2 = for_video(cfg, d2)
    assert eff2.tts.rate == "+18%"


def test_for_video_rejects(mini_root):
    cfg = _mini_cfg(mini_root)
    d = mini_root / "videos" / "vid-a"
    d.mkdir(parents=True)
    for text in ('[video]\nfps = 60\n',           # section không được phép
                 '[tts]\nscene_gap = 0.5\n',      # khoá không được phép
                 '[tts]\nrate = "25%"\n',         # thiếu dấu
                 '[tts]\nrate = "+150%"\n',       # quá nhanh
                 '[tts]\nrate = 25\n',            # sai kiểu
                 '[tts]\nrate = true\n',
                 '[tts]\nvoice = "a b c"\n',
                 '[audio]\ntarget_lufs = "x"\n',
                 '[audio]\nduck_ratio = 0.5\n',
                 '[subtitles]\nhighlight_color = "red"\n',
                 '[music]\nfile = "../x.mp3"\n',
                 '[music]\nfile = "/etc/p.mp3"\n',
                 '[music]\nfile = ".hidden.mp3"\n',
                 '[music]\nfile = "x.exe"\n',
                 '[music]\nfile = 3\n'):
        (d / "config.toml").write_text(text, encoding="utf-8")
        with pytest.raises(ConfigError):
            for_video(cfg, d)


def test_music_file_symlink_rejected(mini_root):
    cfg = _mini_cfg(mini_root)
    real = mini_root / "assets" / "music" / "real.mp3"
    real.write_bytes(b"not-audio")
    link = mini_root / "assets" / "music" / "link.mp3"
    link.symlink_to(real)
    with pytest.raises(ConfigError):
        check_music_filename("link.mp3")
    assert check_music_filename("Ly Nhân Sầu remix.mp3") == \
        "Ly Nhân Sầu remix.mp3"


def test_save_video_settings_preserves(mini_root):
    d = mini_root / "videos" / "vid-a"
    d.mkdir(parents=True)
    (d / "config.toml").write_text(
        '[tts]\nvoice = "vi-VN-HoaiMyNeural"\n[subtitles]\noutline = 5\n',
        encoding="utf-8")
    save_video_settings(d, {"rate": "+25%", "music_file": "b.mp3"})
    raw = for_video(load_config(), d)
    assert raw.tts.rate == "+25%" and raw.tts.voice == "vi-VN-HoaiMyNeural"
    assert raw.subtitles.outline == 5 and raw.music.file == "b.mp3"


# ---------- nhạc ----------

def test_available_and_priority(mini_root):
    cfg = _mini_cfg(mini_root)
    (mini_root / "assets" / "music" / "Ly Nhan Sau.mp3").write_bytes(b"x")
    from xuong import music as music_mod
    files = [t.file for t in music_mod.available_tracks(cfg)]
    assert "Ly Nhan Sau.mp3" in files
    d = mini_root / "videos" / "vid-a"
    d.mkdir(parents=True)
    (d / "config.toml").write_text(
        '[music]\nfile = "Ly Nhan Sau.mp3"\n', encoding="utf-8")
    eff = for_video(cfg, d)
    tr = eff.music_track_for("vid-a")
    assert tr.file == "Ly Nhan Sau.mp3" and tr.source == "user"


def test_user_track_missing_fails(mini_root):
    from xuong import music as music_mod
    tr = MusicTrack(title="x", file="khong-co.mp3", source="user",
                    artist="do người dùng cung cấp")
    with pytest.raises(Exception):
        music_mod.ensure_track(tr)


def test_user_credit_and_endcard(mini_root):
    from xuong import music as music_mod, visuals, subtitles
    (mini_root / "assets" / "music" / "b.mp3").write_bytes(b"x")
    d = mini_root / "videos" / "vid-a"
    d.mkdir(parents=True)
    (d / "config.toml").write_text('[music]\nfile = "b.mp3"\n',
                                   encoding="utf-8")
    eff = for_video(load_config(), d)
    tr = eff.music_track_for("vid-a")
    assert tr.source == "user"
    assert music_mod.credit_line(tr) == 'NHẠC: "B" — DO NGƯỜI DÙNG CUNG CẤP'
    line = subtitles.endcard_lines(tr)
    assert "DO NGƯỜI DÙNG CUNG CẤP" in line and "KEVIN" not in line
    mc = visuals.music_credit(eff, "vid-a")
    assert mc["license"] is None and mc["artist"] == "do người dùng cung cấp"
    from xuong import qa as qa_mod
    assert qa_mod.music_license_warnings(eff, "vid-a") == [
        "Nhạc chưa rõ giấy phép — kiểm tra trước khi đăng công khai"]


def test_endcard_lines_both_categories():
    from xuong import subtitles
    # track Kevin: giữ nguyên \N cấu trúc + dòng CC-BY
    kevin = MusicTrack(title="Heroic Age", file="kevin_heroic.mp3")
    line = subtitles.endcard_lines(kevin)
    assert "\\N" in line and "KEVIN MACLEOD" in line
    assert "INCOMPETECH.COM" in line
    # track user có dấu ngoặc/nháy -> chỉ escape trường, giữ \N nếu có
    evil = MusicTrack(title='Nhac }{' + chr(92) + 'N{" doc', file="x.mp3",
                      source="user")
    line2 = subtitles.endcard_lines(evil)
    assert "DO NGƯỜI DÙNG CUNG CẤP" in line2
    assert "{" not in line2 and "}" not in line2
    # \N cấu trúc giữ nguyên; \\N chèn trong trường user bị vô hiệu
    assert line2.count("\\N") == 4
    assert '\\N("' not in line2


# ---------- local planner ----------

def test_speed_note_plan():
    p = speed_note_plan("giọng đọc đang hơi chậm tăng lên 1.25 thì sẽ ok hơn")
    assert p["status"] == "done"
    assert p["settings"] == {"tts": {"rate": "+25%"}}
    p = speed_note_plan("giọng 1,25x")
    assert p["settings"] == {"tts": {"rate": "+25%"}}
    assert speed_note_plan("giọng 0.1")["status"] == "need_user"
    # phủ định / ghi chú nhiều yêu cầu -> None (để AI xử lý, không đoán phần)
    assert speed_note_plan("giọng 1.25 và đổi màu") is None
    assert speed_note_plan("đừng tăng giọng lên 1.25") is None
    assert speed_note_plan("đổi thumbnail cảnh 2") is None


def test_validate_plan():
    with pytest.raises(QueueError):
        validate_plan({"status": "x"})
    with pytest.raises(QueueError):
        validate_plan({"status": "done", "hack": 1, "changes": [],
                       "scenes": []})
    with pytest.raises(QueueError):
        validate_plan({"status": "done", "summary": "s", "changes": [],
                       "settings": {}, "scenes": []})
    with pytest.raises(QueueError):
        validate_plan({"status": "done", "summary": "s", "changes": [],
                       "settings": {"video": {"fps": 1}}, "scenes": []})
    with pytest.raises(QueueError):
        validate_plan({"status": "done", "summary": "s", "changes": [],
                       "scenes": [{"index": 0, "keyword": "k"}]})
    with pytest.raises(QueueError):
        validate_plan({"status": "done", "summary": "s", "changes": [],
                       "scenes": [{"index": 1, "claims": []}]})
    ok = validate_plan({"status": "done", "summary": "s", "changes": ["c"],
                        "settings": {"tts": {"rate": "-10%"}},
                        "scenes": [{"index": 1, "keyword": "k"}]})
    assert ok["settings"]["tts"]["rate"] == "-10%"


# ---------- queue mechanics (không auto_run) ----------

@pytest.fixture
def queued(mini_root):
    _make_video(mini_root)
    cfg = _mini_cfg(mini_root)
    cfg.raw["agent"]["auto_run"] = False
    q = RevisionQueue(cfg, videos_dir=mini_root / "videos")
    q.start()
    yield q
    q.shutdown()


def test_submit_cancel_and_states(queued, mini_root):
    job = queued.submit("vid-thu", "sửa lại phần đầu")
    assert job["state"] == "queued"
    st = json.loads((mini_root / "videos" / "vid-thu" / "status.json")
                    .read_text())
    assert st["status"] == "dang_sua" and st["note"] == "sửa lại phần đầu"
    assert st["history"][-1]["backend"] == "fake"
    with pytest.raises(QueueError):
        queued.submit("vid-thu", "thêm ghi chú")  # đã có việc
    done = queued.cancel("vid-thu")
    assert done["state"] == "cancelled"
    st = json.loads((mini_root / "videos" / "vid-thu" / "status.json")
                    .read_text())
    assert st["status"] == "tra_lai" and st["note"] == "sửa lại phần đầu"
    with pytest.raises(QueueError):
        queued.cancel("vid-thu")


def test_versions_allocated(queued, mini_root):
    d = mini_root / "videos" / "vid-thu"
    v1 = d / "versions" / "v1"
    v1.mkdir(parents=True)
    (v1 / "marker").write_text("x")
    queued.submit("vid-thu", "ghi chú")
    job = queued._find("vid-thu")
    queued._run_job.__wrapped__ if False else None
    # chạy nội dung tạo version qua _snapshot_version
    from xuong.revisions import _snapshot_version
    n = _snapshot_version(d, "vd1")
    assert n == 2 and (d / "versions" / "v2" / "script.json").is_file()


def test_restart_recovery(mini_root):
    d = _make_video(mini_root)
    reg = mini_root / "videos" / "_revision_queue.json"
    reg.write_text(json.dumps({"jobs": [{
        "id": 3, "slug": "vid-thu", "note": "n", "settings": {},
        "backend": "fake", "state": "running", "created_at": "x",
        "started_at": "x", "finished_at": None, "rev": 1,
        "version": 1, "summary": "", "question": "", "error": ""}]}))
    (d / "status.json").write_text(json.dumps(
        {"status": "dang_sua", "note": "n", "history": []}))
    q = RevisionQueue(_mini_cfg(mini_root), videos_dir=mini_root / "videos")
    q.start()
    j = q.job_for("vid-thu")
    assert j["state"] == "failed" and "khởi động lại" in j["error"]
    st = json.loads((d / "status.json").read_text())
    assert st["status"] == "sua_loi"
    q.shutdown()


def test_auth_failure(mini_root):
    q = RevisionQueue(_mini_cfg(mini_root), videos_dir=mini_root / "videos")
    q.cfg.raw["agent"]["backends"]["huy"] = {
        "argv": ["{python}", "-c", "print()"],
        "auth": ["/khong/ton/tai/exe"]}
    ok, msg = q._auth_check("huy", lambda x: None)
    assert not ok and "không tìm thấy lệnh" in msg
    # output "Not logged in" dù exit 0 vẫn bị coi là chưa đăng nhập
    q.cfg.raw["agent"]["backends"]["huy"]["auth"] = [
        sys.executable, "-c", "print('Not logged in')"]
    ok, msg = q._auth_check("huy", lambda x: None)
    assert not ok and "devin auth login" not in msg or not ok
    q.cfg.raw["agent"]["backends"]["huy"]["auth"] = [
        sys.executable, "-c", "print('Logged in ok')"]
    ok, _ = q._auth_check("huy", lambda x: None)
    assert ok
    q.shutdown()


def test_verify_stale_rejected(mini_root):
    d = _make_video(mini_root)
    q = RevisionQueue(_mini_cfg(mini_root), videos_dir=mini_root / "videos")
    work = d / "revisions" / "9" / "work"
    from xuong.revisions import _seed_work
    _seed_work(d, work, "vid-thu")
    snap = d / "versions" / "v9"
    # qa.json chưa có -> lỗi
    errs = q._verify(work, "vid-thu", snap)
    assert any("qa" in e for e in errs)
    (work / "qa.json").write_text(json.dumps(
        {"ready_for_review": False, "checks": []}))
    errs = q._verify(work, "vid-thu", snap)
    assert any("mục kiểm" in e or "không đạt" in e or "thiếu" in e
               for e in errs)
    q.shutdown()


def test_argv_substitution(mini_root):
    q = RevisionQueue(_mini_cfg(mini_root), videos_dir=mini_root / "videos")
    argv = q._fmt_argv(["{python}", "{project_dir}/x.py", "{prompt_file}",
                        "{job_dir}", "{devin_bin}", "{codex_bin}"],
                       Path("/jd"), Path("/pf"))
    assert argv[0] == sys.executable
    assert argv[1].endswith("/x.py") and argv[2] == "/pf" and argv[3] == "/jd"
    assert "{" not in " ".join(argv)
    q.shutdown()


# ---------- web API ----------

@pytest.fixture
def webclient(mini_root):
    _make_video(mini_root)
    cfg = _mini_cfg(mini_root)
    q = RevisionQueue(cfg, videos_dir=mini_root / "videos")
    app = create_app(cfg, videos_dir=mini_root / "videos", queue=q)
    with TestClient(app, base_url="http://127.0.0.1") as c:
        yield c, q, mini_root
    q.shutdown()


def test_review_reject_rules(webclient):
    c, q, root = webclient
    assert c.post("/api/videos/vid-thu/review",
                  json={"action": "reject", "note": "  "}).status_code == 400
    assert c.post("/api/videos/vid-thu/review",
                  json={"action": "reject", "note": "x" * 4001}
                  ).status_code == 400
    assert c.post("/api/videos/vid-thu/review",
                  json={"action": "reject", "note": "ok", "backend": "fake"}
                  ).status_code == 400
    r = c.post("/api/videos/vid-thu/review",
               json={"action": "reject", "note": "giai đoạn đầu hơi chậm"})
    assert r.status_code == 200 and r.json()["status"] == "dang_sua"
    # ghi chú giữ nguyên dữ liệu ký tự lạ
    q.cancel("vid-thu")
    r = c.post("/api/videos/vid-thu/review",
               json={"action": "reject", "note": 'a $b "c" {x}\ndòng 2'})
    assert r.status_code == 200
    st = json.loads((root / "videos" / "vid-thu" / "status.json").read_text())
    assert st["note"] == 'a $b "c" {x}\ndòng 2'


def test_approve_denied_states(webclient):
    c, q, root = webclient
    d = root / "videos" / "vid-thu"
    (d / "qa.json").write_text(json.dumps({"ready_for_review": True,
                                          "checks": []}))
    (d / "status.json").write_text(json.dumps({"status": "tra_lai",
                                               "note": "n", "history": []}))
    assert c.post("/api/videos/vid-thu/review",
                  json={"action": "approve"}).status_code == 409
    (d / "status.json").write_text(json.dumps({"status": "cho_duyet",
                                               "note": "n", "history": []}))
    assert c.post("/api/videos/vid-thu/review",
                  json={"action": "approve"}).json()["status"] == "da_duyet"


def test_host_origin_block(webclient):
    c, q, root = webclient
    r = c.post("/api/videos/vid-thu/cancel")
    assert r.status_code == 409  # không có việc — nhưng guard đã qua
    r2 = c.post("/api/videos/vid-thu/cancel", headers={"Host": "evil.com"})
    assert r2.status_code == 403
    r3 = c.post("/api/videos/vid-thu/cancel",
                headers={"Origin": "http://evil.com"})
    assert r3.status_code == 403
    # cùng hostname nhưng khác cổng -> vẫn chặn (same-origin đúng nghĩa)
    r3b = c.post("/api/videos/vid-thu/cancel",
                 headers={"Origin": "http://127.0.0.1:9999"})
    assert r3b.status_code == 403
    r4 = c.get("/api/videos", headers={"Host": "evil.com"})  # GET vẫn đọc được
    assert r4.status_code == 200


def test_music_upload_api(webclient):
    c, q, root = webclient
    # file nhạc thật do ffmpeg tạo
    src = root / "sine.mp3"
    _ffmpeg(["-f", "lavfi", "-i", "sine=frequency=330:duration=2",
             str(src)])
    body = src.read_bytes()
    r = c.put("/api/music/Thu%20Nhac.mp3", content=body)
    assert r.status_code == 200
    assert (root / "assets" / "music" / "Thu Nhac.mp3").is_file()
    assert c.put("/api/music/Thu%20Nhac.mp3", content=body).status_code == 409
    assert c.put("/api/music/x.mp3", content=b"not audio").status_code == 400
    assert c.put("/api/music/..%2Fx.mp3", content=body).status_code in (400, 404)
    lst = c.get("/api/music").json()["tracks"]
    assert any(t["file"] == "Thu Nhac.mp3" and t["source"] == "user"
               for t in lst)
    # file .part của người dùng không bị đụng vào khi upload hỏng
    part = root / "assets" / "music" / "nguoi_dung.mp3.dat.part"
    part.write_bytes(b"KEEP-ME")
    assert c.put("/api/music/x.mp3",
                 content=b"not audio").status_code == 400
    assert part.read_bytes() == b"KEEP-ME"
    # upload trùng tên không ghi đè file đầu
    first = (root / "assets" / "music" / "Thu Nhac.mp3").read_bytes()
    src2 = root / "sine2.mp3"
    _ffmpeg(["-f", "lavfi", "-i", "sine=frequency=440:duration=2",
             str(src2)])
    assert c.put("/api/music/Thu%20Nhac.mp3",
                 content=src2.read_bytes()).status_code == 409
    assert (root / "assets" / "music" / "Thu Nhac.mp3").read_bytes() == first


def test_versions_media(webclient):
    c, q, root = webclient
    d = root / "videos" / "vid-thu"
    (d / "versions" / "v1" / "out").mkdir(parents=True)
    (d / "versions" / "v1" / "out" / "vid-thu_doc.mp4").write_bytes(b"OLD")
    r = c.get("/media/vid-thu/versions/1/vid-thu_doc.mp4")
    assert r.status_code == 200 and r.content == b"OLD"
    assert c.get("/media/vid-thu/versions/1/script.json").status_code == 404
    assert c.get("/media/vid-thu/versions/99/vid-thu_doc.mp4").status_code == 404


def test_detail_extras(webclient):
    c, q, root = webclient
    j = c.get("/api/videos/vid-thu").json()
    assert "job" in j and "versions" in j and "settings" in j
    assert j["settings"]["rate"] == "+18%"
    assert j["backend"] == "fake"


# ---------- e2e: fake backend trọn vòng ----------

@pytest.mark.slow
def test_e2e_fake_backend(mini_root):
    d = _make_video(mini_root)
    cfg = _mini_cfg(mini_root)
    q = RevisionQueue(cfg, videos_dir=mini_root / "videos")
    app = create_app(cfg, videos_dir=mini_root / "videos", queue=q)
    with TestClient(app, base_url="http://127.0.0.1") as c:
        before = (d / "out" / "vid-thu_doc.mp4").read_bytes()
        r = c.post("/api/videos/vid-thu/review",
                   json={"action": "reject", "note": "đổi màu keyword đi"})
        assert r.status_code == 200
        job = _wait_job(q, "vid-thu", timeout=180)
        assert job["state"] == "succeeded", job
        st = json.loads((d / "status.json").read_text())
        assert st["status"] == "cho_duyet" and st["note"] == "đổi màu keyword đi"
        # version snapshot + plan + result
        assert (d / "versions" / "v1" / "out" / "vid-thu_doc.mp4").is_file()
        rev = d / "revisions" / "1"
        assert json.loads((rev / "plan.json").read_text())["status"] == "done"
        res = json.loads((rev / "result.json").read_text())
        assert res["status"] == "done" and res["verified"]
        # config riêng đã áp đúng vào bản đang chạy
        eff = for_video(cfg, d)
        assert eff.subtitles.highlight_color == "&H0000AA00"
        # bản mới khác bản cũ
        assert (d / "out" / "vid-thu_doc.mp4").read_bytes() != before
        # xem lại bản cũ
        r2 = c.get("/media/vid-thu/versions/1/vid-thu_doc.mp4")
        assert r2.status_code == 200 and r2.content == before
        detail = c.get("/api/videos/vid-thu").json()
        assert detail["job"]["state"] == "succeeded"
        assert detail["versions"] == [1]
        assert detail["settings"]["rate"] == "+18%"


def test_settings_plan_rate_path():
    # rate trong settings -> plan cục bộ, bước sớm nhất là tts
    from xuong.revisions import _earliest_step
    plan = settings_plan(normalize_settings({"rate": "+25%"}))
    assert plan["settings"] == {"tts": {"rate": "+25%"}}
    assert _earliest_step(plan) == "tts"
    plan2 = settings_plan(normalize_settings({"music_file": "x.mp3"}))
    assert _earliest_step(plan2) == "subtitles"


@pytest.mark.slow
def test_e2e_settings_no_ai(mini_root):
    d = _make_video(mini_root)
    cfg = _mini_cfg(mini_root)
    # nhạc người dùng: sine 6s làm nhạc riêng
    mdir = mini_root / "assets" / "music"
    _ffmpeg(["-f", "lavfi", "-i", "sine=frequency=180:duration=6",
             str(mdir / "Rieng.mp3")])
    q = RevisionQueue(cfg, videos_dir=mini_root / "videos")
    app = create_app(cfg, videos_dir=mini_root / "videos", queue=q)
    with TestClient(app, base_url="http://127.0.0.1") as c:
        r = c.post("/api/videos/vid-thu/settings",
                   json={"music_file": "Rieng.mp3"})
        assert r.status_code == 200, r.text
        job = _wait_job(q, "vid-thu", timeout=180)
        assert job["state"] == "succeeded", job
        eff = for_video(cfg, d)
        assert eff.tts.rate == "+18%" and eff.music.file == "Rieng.mp3"
        qa = json.loads((d / "qa.json").read_text())
        assert "Nhạc chưa rõ giấy phép" in (qa.get("warnings") or [""])[0]
        subs = (d / "subs_doc.ass").read_text(encoding="utf-8")
        assert "DO NGƯỜI DÙNG CUNG CẤP" in subs
        creds = json.loads((d / "credits.json").read_text())
        assert creds["music"]["license"] is None
        assert creds["music"]["file"] == "Rieng.mp3"


# ---------- tts cache validity ----------

def test_tts_cache_voice_rate(mini_root, monkeypatch):
    from xuong import tts as tts_mod
    d = mini_root / "videos" / "vid-a"
    (d / "audio").mkdir(parents=True)
    mp3 = d / "audio" / "scene_01.mp3"
    _ffmpeg(["-f", "lavfi", "-i", "sine=frequency=440:duration=1", str(mp3)])
    wj = d / "audio" / "scene_01.words.json"
    calls = []

    real_mp3 = mp3.read_bytes()

    def fake_synth(text, voice, rate, boundary, retries):
        calls.append((voice, rate))
        return real_mp3, []

    monkeypatch.setattr(tts_mod, "_synth_with_retries", fake_synth)
    script = {"scenes": [{"narration": "Một hai ba."}]}
    cfg = load_config()

    def write_meta(**kw):
        meta = {"method": "word_boundary", "words": [
            {"text": "Một", "start": 0.0, "end": 0.5}],
            "narration": "Một hai ba.", "voice": "vi-VN-NamMinhNeural",
            "rate": "+18%"}
        meta.update(kw)
        wj.write_text(json.dumps(meta), encoding="utf-8")

    write_meta()
    tts_mod.synthesize_scenes(script, d, cfg, log=lambda *a: None)
    assert calls == []          # cả ba trường khớp -> dùng lại
    write_meta(rate="+25%")     # rate khác -> tổng hợp lại
    tts_mod.synthesize_scenes(script, d, cfg, log=lambda *a: None)
    assert calls and calls[0] == ("vi-VN-NamMinhNeural", "+18%")
    calls.clear()
    write_meta(voice="vi-VN-HoaiMyNeural")  # voice khác -> tổng hợp lại
    tts_mod.synthesize_scenes(script, d, cfg, log=lambda *a: None)
    assert calls
    calls.clear()
    wj.write_text(json.dumps({"method": "m", "words": [],
                              "narration": "Một hai ba."}))
    tts_mod.synthesize_scenes(script, d, cfg, log=lambda *a: None)
    assert calls                 # file cũ không đủ trường -> không tin
    calls.clear()
    write_meta(narration="khác")  # lời khác -> tổng hợp lại
    tts_mod.synthesize_scenes(script, d, cfg, log=lambda *a: None)
    assert calls


# ---------- timeout: giết cả nhóm tiến trình ----------

def test_backend_timeout_kills(mini_root):
    _make_video(mini_root)
    cfg = _mini_cfg(mini_root)
    cfg.raw["agent"]["timeout_minutes"] = 0.001  # 0.06s
    cfg.raw["agent"]["backend"] = "ngu"
    cfg.raw["agent"]["backends"]["ngu"] = {
        "argv": [sys.executable, "-c", "import time; time.sleep(60)"]}
    q = RevisionQueue(cfg, videos_dir=mini_root / "videos")
    q.submit("vid-thu", "ghi chú bất kỳ, không trúng mẫu tốc độ zzz")
    j = _wait_job(q, "vid-thu", timeout=60)
    assert j["state"] == "failed" and "quá" in j["error"]
    q.shutdown()


# ---------- lỗi thì bản cũ không đổi ----------

def test_failure_keeps_old_outputs(mini_root, monkeypatch):
    d = _make_video(mini_root)
    cfg = _mini_cfg(mini_root)
    q = RevisionQueue(cfg, videos_dir=mini_root / "videos")
    monkeypatch.setattr(RevisionQueue, "_run_build",
                        lambda self, job, work, step, log: False)
    before = (d / "out" / "vid-thu_doc.mp4").read_bytes()
    q.submit("vid-thu", "đổi màu keyword đi")
    j = _wait_job(q, "vid-thu", timeout=60)
    assert j["state"] == "failed"
    assert (d / "out" / "vid-thu_doc.mp4").read_bytes() == before
    st = json.loads((d / "status.json").read_text())
    assert st["status"] == "sua_loi"
    q.shutdown()


def test_cancel_queued_other_slug(mini_root):
    """Dừng slug B trong hàng chờ không đụng vào tiến trình của slug A."""
    from unittest.mock import MagicMock
    _make_video(mini_root, "aaa")
    _make_video(mini_root, "bbb")
    q = RevisionQueue(_mini_cfg(mini_root),
                      videos_dir=mini_root / "videos")
    try:
        ja = q.submit("aaa", "note")
        jb = q.submit("bbb", "note")
        ja["state"] = "running"
        proc = MagicMock()
        proc.poll.return_value = None
        q._procs[ja["id"]] = proc
        q.cancel("bbb")
        proc.wait.assert_not_called()  # kill_group không chạm vào A
        j = q.job_for("bbb")
        assert j["state"] == "cancelled"
        assert q.job_for("aaa")["state"] == "running"
    finally:
        q.shutdown()


def test_approve_requires_queue(mini_root):
    """approve qua queue: chỉ khi cho_duyet + QA sẵn sàng; việc mới không
    được đánh dấu đã duyệt."""
    d = _make_video(mini_root)
    q = RevisionQueue(_mini_cfg(mini_root),
                      videos_dir=mini_root / "videos")
    try:
        with pytest.raises(QueueError):
            q.approve("vid-thu")  # chưa cho_duyet
        _write_json(d / "status.json",
                    {"status": "cho_duyet", "note": "", "history": []})
        (d / "qa.json").unlink(missing_ok=True)
        with pytest.raises(QueueError):
            q.approve("vid-thu")  # QA chưa sẵn sàng
        _write_json(d / "qa.json", {"ready_for_review": True})
        res = q.approve("vid-thu")
        assert res["status"] == "da_duyet"
        # đang có việc chạy -> chặn duyệt
        job = q.submit("vid-thu", "đổi màu", backend="fake")
        job["state"] = "running"
        _write_json(d / "status.json",
                    {"status": "cho_duyet", "note": "", "history": []})
        with pytest.raises(QueueError):
            q.approve("vid-thu")
        job["state"] = "queued"   # dọn trước khi shutdown
        q.cancel("vid-thu")
    finally:
        q.shutdown()


def test_noop_settings_needs_user(mini_root):
    """Cài đặt trùng giá trị hiện tại -> lỗi lọc, không 'done' giả."""
    d = _make_video(mini_root)
    cfg = _mini_cfg(mini_root)
    plan = {"status": "done", "summary": "", "changes": ["x"],
            "settings": {"tts": {"rate": cfg.tts.rate}}, "scenes": []}
    from xuong.revisions import _prune_noops
    with pytest.raises(QueueError):
        _prune_noops(plan, d, cfg)
    plan2 = {"status": "done", "summary": "", "changes": ["x"],
             "settings": {"tts": {"rate": "+25%"}}, "scenes": []}
    out = _prune_noops(plan2, d, cfg)
    assert out["settings"]["tts"]["rate"] == "+25%"


def test_seed_skips_outputs(mini_root):
    """_seed_work không mang out/, qa.json, contact PNG sang bản làm việc."""
    from xuong.revisions import _seed_work
    d = _make_video(mini_root)
    work = mini_root / "scratch" / "work"
    _seed_work(d, work, "vid-thu")
    assert (work / "script.json").is_file()
    assert (work / "audio" / "timeline.json").is_file()
    assert not (work / "qa.json").exists()
    assert not (work / "out").exists()
    for name in paths.CONTACT_NAMES:
        assert not (work / name).exists()


def test_verify_requires_fresh_outputs(mini_root):
    """Bản mới giống hệt file cũ (copy lại) -> không đạt."""
    d = _make_video(mini_root)
    q = RevisionQueue(_mini_cfg(mini_root),
                      videos_dir=mini_root / "videos")
    snap = mini_root / "videos" / "vid-thu" / "versions" / "v1"
    (snap / "out").mkdir(parents=True)
    import shutil as _sh
    for fmt in ("doc", "ngang"):
        _sh.copy2(d / "out" / f"vid-thu_{fmt}.mp4",
                  snap / "out" / f"vid-thu_{fmt}.mp4")
    work = mini_root / "scratch2" / "work"
    _sh.copytree(d, work, ignore=_sh.ignore_patterns(
        "versions", "revisions", "candidates"))
    _write_json(work / "qa.json", {
        "ready_for_review": True,
        "checks": [{"id": i, "dat": True} for i in
                   ("do_dai", "tep_video", "co_tieng", "du_hinh", "phu_de",
                    "nguon", "do_to", "ghi_nguon")]})
    errs = q._verify(work, "vid-thu", snap)
    assert any("giống hệt" in e for e in errs)
    q.shutdown()


def test_publish_marker_serves_old(mini_root):
    """Crash giữa xuất bản: marker giữ trang phục vụ bản cũ."""
    d = _make_video(mini_root)
    q = RevisionQueue(_mini_cfg(mini_root),
                      videos_dir=mini_root / "videos")
    snap = mini_root / "videos" / "vid-thu" / "versions" / "v1"
    (snap / "out").mkdir(parents=True)
    _write_json(snap / "qa.json", {"ready_for_review": True, "old": True})
    _write_json(d / "_publishing.json", {"version": 1, "job_id": 9})
    src = q._display_vdir(d)
    assert src == snap
    assert '"old": true' in (src / "qa.json").read_text()
    (d / "_publishing.json").unlink()
    assert q._display_vdir(d) == d
    q.shutdown()


def test_publish_refuses_stale_input(mini_root):
    """script.json đổi giữa lúc sửa -> không ghi đè bản người dùng."""
    d = _make_video(mini_root)
    q = RevisionQueue(_mini_cfg(mini_root),
                      videos_dir=mini_root / "videos")
    job = {"id": 1, "slug": "vid-thu", "version": 1, "state": "running"}
    snap = mini_root / "videos" / "vid-thu" / "versions" / "v1"
    snap.mkdir(parents=True)
    _write_json(snap / "script.json", {"scenes": []})
    orig = (d / "script.json").read_text()
    work = mini_root / "scratch3" / "work"
    work.mkdir(parents=True)
    _write_json(work / "script.json", {"scenes": [{"index": 1}]})
    with pytest.raises(QueueError):
        q._publish(d, work, "vid-thu", snap, job)
    assert (d / "script.json").read_text() == orig
    assert not (d / "_publishing.json").exists()
    q.shutdown()


def test_backend_stdin_no_noise(mini_root):
    """Backend đọc stdin: stderr rác không lọt vào log, plan JSON parse OK."""
    cfg = _mini_cfg(mini_root)
    stub = mini_root / "stub_backend.py"
    stub.write_text(
        "import sys, json\n"
        "sys.stderr.write('NOISE-SECRET-123\\n')\n"
        "data = sys.stdin.read()\n"
        "print(json.dumps({'status':'need_user','summary':'',"
        "'question':'hỏi lại','changes':[], 'got': len(data)},"
        " ensure_ascii=False))\n")
    cfg.raw["agent"]["backends"]["stub"] = {
        "argv": ["{python}", str(stub)], "stdin": True}
    cfg.raw["agent"]["backend"] = "stub"
    d = _make_video(mini_root)
    q = RevisionQueue(cfg, videos_dir=mini_root / "videos")
    try:
        jdir = d / "revisions" / "99"
        jdir.mkdir(parents=True, exist_ok=True)
        job = {"id": 99, "slug": "vid-thu", "backend": "stub",
               "note": 'giữ $ và {dấu} "nháy" đúng nguyên văn',
               "state": "running"}
        out, err = q._run_backend(job, jdir, lambda s: None)
        assert err is None
        plan = json.loads(out)
        assert plan["status"] == "need_user"
        assert plan["got"] > 50   # prompt đã đi qua stdin
        assert "NOISE" not in out  # stderr bị DEVNULL
    finally:
        q.shutdown()


def test_version_alloc_skips_existing(mini_root):
    """versions/v1 do người dùng tạo sẵn -> việc đầu tiên dùng v2."""
    from xuong.revisions import _snapshot_version
    d = _make_video(mini_root)
    (d / "versions" / "v1").mkdir(parents=True)
    (d / "versions" / "v1" / "qa.json").write_text("{}")
    n = _snapshot_version(d, "vid-thu")
    assert n == 2
    assert json.loads((d / "versions" / "v1" / "qa.json").read_text()) == {}
    assert (d / "versions" / "v2" / "script.json").is_file()


def test_kevin_default_only_five_files(mini_root):
    """Track khai báo không source: chỉ 5 file Kevin gốc -> kevin_macleod,
    file khác -> user + artist người dùng."""
    (mini_root / "config.toml").write_text(
        MINI_CONFIG.replace(
            "[music]\n", "[music]\n") +
        '\n[[music.tracks]]\ntitle = "Black Vortex"\n'
        'file = "Black Vortex.mp3"\n'
        '\n[[music.tracks]]\ntitle = "Nhac Khong Source"\n'
        'file = "nhac-khong-source.mp3"\n',
        encoding="utf-8")
    cfg = load_config()
    by_file = {t.file: t for t in cfg.music.tracks}
    assert by_file["Black Vortex.mp3"].source == "kevin_macleod"
    assert by_file["Black Vortex.mp3"].artist == "Kevin MacLeod"
    assert by_file["nhac-khong-source.mp3"].source == "user"
    assert by_file["nhac-khong-source.mp3"].artist == "do người dùng cung cấp"


def test_user_credit_with_supplied_artist():
    from xuong import music as music_mod
    tr = MusicTrack(title="Bai Hat", file="bai.mp3", source="user",
                    artist="Anh Em")
    line = music_mod.credit_line(tr)
    assert "ANH EM" in line and "DO NGƯỜI DÙNG CUNG CẤP" in line


def test_snapshot_nested_source_top_level(mini_root):
    """Snapshot từ bên trong versions/v2 phải ghi lên versions/v3 đỉnh,
    không lồng v2/versions/v1."""
    from xuong.revisions import _snapshot_version
    d = _make_video(mini_root)
    q = RevisionQueue(_mini_cfg(mini_root),
                      videos_dir=mini_root / "videos")
    v1 = d / "versions" / "v1"
    (v1 / "out").mkdir(parents=True)
    _write_json(v1 / "qa.json", {"ready_for_review": True, "tag": "v1-old"})
    v2 = d / "versions" / "v2"
    (v2 / "out").mkdir(parents=True)
    _write_json(v2 / "qa.json", {"ready_for_review": True, "tag": "v2-prior"})
    n = _snapshot_version(d, "vid-thu", source=v2)
    assert n == 3
    assert not (v2 / "versions").exists()  # không lồng
    assert json.loads((d / "versions" / "v3" / "qa.json")
                      .read_text())["tag"] == "v2-prior"
    assert q._display_vdir(d) == d
    q.shutdown()


def test_publish_marker_hash_recovery(mini_root):
    """Crash sau bản ghi đầu của publish: marker giữ last-good; file đã ghi
    TARGET vẫn hợp lệ khi retry; sửa ngoài luồng bị từ chối."""
    from unittest.mock import patch
    from xuong import revisions as rev
    d = _make_video(mini_root)
    q = RevisionQueue(_mini_cfg(mini_root),
                      videos_dir=mini_root / "videos")
    snap = mini_root / "videos" / "vid-thu" / "versions" / "v1"
    snap.mkdir(parents=True)
    _write_json(snap / "script.json",
                json.loads((d / "script.json").read_text()))
    job = {"id": 1, "slug": "vid-thu", "version": 1, "state": "running",
           "input_hashes": rev._input_hashes(d)}
    work = mini_root / "crashwork" / "work"
    work.mkdir(parents=True)
    _write_json(work / "script.json", {"scenes": [{"index": 99}]})
    _write_json(work / "config.toml", "[tts]\nrate = \"+9%\"\n")
    _write_json(work / "factcheck.json", {"claims": []})
    # ép lỗi sau bản copy đầu (script.json đứng đầu _PUBLISH_FILES)
    real_copy = rev._copy_file
    calls = {"n": 0}

    def flaky(src, dst):
        calls["n"] += 1
        if calls["n"] == 2:
            raise OSError("đĩa lỗi giả lập")
        return real_copy(src, dst)

    with patch.object(rev, "_copy_file", flaky):
        try:
            q._publish(d, work, "vid-thu", snap, job)
        except OSError:
            pass
    assert (d / "_publishing.json").is_file()   # marker còn -> cũ được phục vụ
    assert q._display_vdir(d) == snap
    assert not q._publishing                     # flag không kẹt
    # canonical script.json đã là TARGET -> retry phải qua được cửa hash
    calls["n"] = 0
    import pytest as _pt
    with _pt.raises((QueueError, OSError)):
        # retry với _copy_file vẫn lỗi -> fail nhưng KHÔNG phải do hash
        with patch.object(rev, "_copy_file", flaky):
            q._publish(d, work, "vid-thu", snap, job)
    # retry sạch: publish đầy đủ
    q._publish(d, work, "vid-thu", snap, job)
    assert not (d / "_publishing.json").exists()
    assert job["state"] == "succeeded"
    # sửa ngoài luồng lúc đang có marker -> từ chối
    _write_json(d / "_publishing.json", {"version": 1, "job_id": 2})
    (d / "factcheck.json").write_text('{"ngoai": "sua"}')
    job2 = {"id": 2, "slug": "vid-thu", "version": 1, "state": "running",
            "input_hashes": rev._input_hashes(snap)}
    import pytest as _pt
    with _pt.raises(QueueError):
        q._publish(d, work, "vid-thu", snap, job2)
    (d / "_publishing.json").unlink()
    q.shutdown()


def test_publish_does_not_copy_unknown_files(mini_root):
    """File lạ trong work không được publish; file người dùng trong vdir
    nguyên vẹn."""
    d = _make_video(mini_root)
    q = RevisionQueue(_mini_cfg(mini_root),
                      videos_dir=mini_root / "videos")
    (d / "user_note.txt").write_text("của tôi")
    snap = mini_root / "videos" / "vid-thu" / "versions" / "v1"
    snap.mkdir(parents=True)
    for rel in ("script.json",):
        _write_json(snap / rel, json.loads((d / rel).read_text()))
    import xuong.revisions as rev_mod
    job = {"id": 1, "slug": "vid-thu", "version": 1, "state": "running",
           "input_hashes": rev_mod._input_hashes(d)}
    work = mini_root / "xwork" / "work"
    (work / "out").mkdir(parents=True)
    _write_json(work / "script.json",
                json.loads((d / "script.json").read_text()))
    _write_json(work / "la_tin.mp4", {"khong": "phai"})
    q._publish(d, work, "vid-thu", snap, job)
    assert not (d / "la_tin.mp4").exists()
    assert (d / "user_note.txt").read_text() == "của tôi"
    assert job["state"] == "succeeded"
    q.shutdown()


def test_verify_one_format_only(mini_root):
    """Plan chỉ đổi size_doc: ngang giữ nguyên hash vẫn đạt."""
    d = _make_video(mini_root)
    q = RevisionQueue(_mini_cfg(mini_root),
                      videos_dir=mini_root / "videos")
    snap = mini_root / "videos" / "vid-thu" / "versions" / "v1"
    (snap / "out").mkdir(parents=True)
    import shutil as _sh
    for fmt in ("doc", "ngang"):
        _sh.copy2(d / "out" / f"vid-thu_{fmt}.mp4",
                  snap / "out" / f"vid-thu_{fmt}.mp4")
    work = mini_root / "w2" / "work"
    _sh.copytree(d, work, ignore=_sh.ignore_patterns(
        "versions", "revisions", "candidates"))
    _write_json(work / "qa.json", {
        "ready_for_review": True,
        "checks": [{"id": i, "dat": True} for i in
                   ("do_dai", "tep_video", "co_tieng", "du_hinh", "phu_de",
                    "nguon", "do_to", "ghi_nguon")]})
    # đổi chỉ doc: làm doc khác (thêm byte) — ngang giữ nguyên
    with open(work / "out" / "vid-thu_doc.mp4", "ab") as fh:
        fh.write(b"x")
    plan = {"settings": {"subtitles": {"size_doc": 90}}, "scenes": []}
    errs = q._verify(work, "vid-thu", snap, plan)
    assert not any("giống hệt" in e for e in errs)
    # cùng plan nhưng doc không đổi -> lỗi
    (work / "out" / "vid-thu_doc.mp4").write_bytes(
        (snap / "out" / "vid-thu_doc.mp4").read_bytes())
    errs = q._verify(work, "vid-thu", snap, plan)
    assert any("doc" in e and "giống" in e for e in errs)
    # plan chạm nội dung chung (narration) -> cả hai phải đổi
    plan2 = {"settings": {}, "scenes": [{"index": 1, "narration": "x"}]}
    with open(work / "out" / "vid-thu_doc.mp4", "ab") as fh:
        fh.write(b"y")
    errs = q._verify(work, "vid-thu", snap, plan2)
    assert any("ngang" in e and "giống" in e for e in errs)
    q.shutdown()


def test_verify_curated_continuity(mini_root):
    """Đoạn biến mất do retime -> OK; cảnh ghim đủ có đoạn mới tự chọn ->
    lỗi; pin rơi -> lỗi."""
    d = _make_video(mini_root)
    q = RevisionQueue(_mini_cfg(mini_root),
                      videos_dir=mini_root / "videos")
    snap = mini_root / "videos" / "vid-thu" / "versions" / "v1"
    snap.mkdir(parents=True)
    work = mini_root / "w3" / "work"
    work.mkdir(parents=True)
    old_vis = {"scenes": [
        {"index": 1, "segments": [{"pinned": True}, {"pinned": True},
                                  {"pinned": True}]},
        {"index": 2, "segments": [{"pinned": True}, {"direct": True}]}],
        "rejected": []}
    _write_json(snap / "visuals.json", old_vis)
    # cảnh 1 còn 2 đoạn (mất 1 do retime) vẫn ghim; cảnh 2 nguyên
    new_vis = {"scenes": [
        {"index": 1, "segments": [{"pinned": True}, {"pinned": True}]},
        {"index": 2, "segments": [{"pinned": True}, {"direct": True}]}],
        "rejected": []}
    _write_json(work / "visuals.json", new_vis)
    errs = q._verify(work, "vid-thu", snap,
                     {"settings": {}, "scenes": []})
    assert not any("cảnh" in e for e in errs)  # (lỗi khác do thiếu file: OK)
    # cảnh 1 ghim đủ nhưng giờ có đoạn tự chọn thứ 3 -> lỗi
    new_vis["scenes"][0]["segments"].append({"nasa_id": "x"})
    _write_json(work / "visuals.json", new_vis)
    errs = q._verify(work, "vid-thu", snap,
                     {"settings": {}, "scenes": []})
    assert any("tự chọn" in e for e in errs)
    # pin cũ rơi về tự chọn -> lỗi
    new_vis["scenes"][1]["segments"][0] = {"nasa_id": "x"}
    _write_json(work / "visuals.json", new_vis)
    errs = q._verify(work, "vid-thu", snap,
                     {"settings": {}, "scenes": []})
    assert any("rơi" in e for e in errs)
    q.shutdown()


def test_ambiguous_note_goes_to_ai():
    """Ghi chú không khớp ngữ pháp chặt -> None (để AI), kể cả 'rè'."""
    assert speed_note_plan("giọng đoạn 1 nghe bị rè") is None
    assert speed_note_plan("giọng đọc hơi nhanh") is None
    assert speed_note_plan("đừng tăng giọng lên 1.25") is None
    p = speed_note_plan("giọng đọc đang hơi chậm tăng lên 1.25 thì sẽ ok hơn")
    assert p["settings"]["tts"]["rate"] == "+25%"
    p = speed_note_plan("giọng 1,25x.")
    assert p["settings"]["tts"]["rate"] == "+25%"


def test_new_narration_number_rejected(mini_root):
    """Lời mới chứa số không có trong lời cũ/claims -> lỗi trước TTS."""
    from xuong.revisions import _apply_plan
    d = _make_video(mini_root)
    work = mini_root / "w4" / "work"
    from xuong.revisions import _seed_work
    _seed_work(d, work, "vid-thu")
    script = json.loads((work / "script.json").read_text())
    plan = {"status": "done", "summary": "", "changes": [],
            "settings": {},
            "scenes": [{"index": 1,
                        "narration": "con số 7777 hoàn toàn mới?"}]}
    with pytest.raises(QueueError) as ei:
        _apply_plan(d, work, plan)
    assert "7777" in str(ei.value)
    # số có trong claims đã kiểm thì qua được
    _write_json(d / "factcheck.json",
                {"claims": [{"text": "có 42 sự thật"}]})
    plan2 = {"status": "done", "summary": "", "changes": [],
             "settings": {},
             "scenes": [{"index": 1,
                         "narration": "Bạn có biết? Trăng còn giữ "
                                      "số 42 từ nguồn đã kiểm."}]}
    step = _apply_plan(d, work, plan2)
    assert step in ("tts", "validate", "subtitles", "visuals", "render")
