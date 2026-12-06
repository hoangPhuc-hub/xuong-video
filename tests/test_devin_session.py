"""Khoá phiên Devin trong Git worktree: pin, lease, cổng hàng đợi — all fake.

Không gọi devin/codex thật; fake binary chỉ ghi argv/cwd và thoát lỗi khi
thiếu --resume hoặc sai id phiên.
"""
import json
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from xuong.config import load as load_config
from xuong.devin_session import (PIN, DevinSession, SessionError,
                                 resolve_session)
from xuong.revisions import RevisionQueue
from xuong.script_writer import BackendError, DevinCliBackend
from xuong.web.app import create_app

ROOT = Path(__file__).resolve().parents[1]

FAKE_DEVIN = """#!/usr/bin/env python3
import json, os, sys
argv = sys.argv[1:]
if argv and argv[0] == "list":
    if os.environ.get("FAKE_DEVIN_LIST_FAIL"):
        sys.exit(9)
    sys.stdout.write(os.environ.get("FAKE_DEVIN_SESSIONS", "[]"))
    sys.exit(0)
# ghi mọi lời gọi KHÔNG phải list trước khi kiểm -> test bắt được unbound launch
with open(os.environ["FAKE_DEVIN_LOG"], "a") as f:
    f.write(json.dumps({"argv": argv, "cwd": os.getcwd()}) + "\\n")
if "--resume" not in argv:
    sys.stderr.write("missing --resume\\n")
    sys.exit(2)
sid = argv[argv.index("--resume") + 1]
if sid != os.environ.get("FAKE_DEVIN_ID"):
    sys.stderr.write("wrong session id\\n")
    sys.exit(3)
if os.environ.get("FAKE_DEVIN_RUN_FAIL"):
    sys.stderr.write("forced nonzero\\n")
    sys.exit(5)
sys.stdout.write(json.dumps({"ok": True, "session": sid}))
"""


def _git(repo: Path, *a: str) -> None:
    subprocess.run(["git", *a], cwd=repo, check=True,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


@pytest.fixture
def env(tmp_path, monkeypatch):
    main = tmp_path / "main"
    main.mkdir()
    _git(main, "init")
    _git(main, "-c", "user.name=Test",
         "-c", "user.email=test@example.invalid",
         "-c", "commit.gpgSign=false",
         "commit", "--allow-empty", "-m", "fixture")
    wt = tmp_path / "wt"
    _git(main, "worktree", "add", str(wt), "-b", "wt-branch")

    fake = tmp_path / "fake-devin"
    fake.write_text(FAKE_DEVIN)
    fake.chmod(0o755)
    calls = tmp_path / "calls.jsonl"

    monkeypatch.setenv("XUONG_ROOT", str(ROOT))
    monkeypatch.setenv("FAKE_DEVIN_LOG", str(calls))
    monkeypatch.setenv("FAKE_DEVIN_ID", "sess-ok")
    monkeypatch.setenv(
        "FAKE_DEVIN_SESSIONS",
        json.dumps([{"id": "sess-ok", "working_directory": str(wt)}]))
    return {"wt": wt, "main": main, "fake": str(fake), "calls": calls}


def _calls(path: Path) -> list[dict]:
    if not path.exists():
        return []
    return [json.loads(l) for l in path.read_text().splitlines()]


# ---------- pin lifecycle ----------

def test_pin_created_once_and_reused(env):
    wt = str(env["wt"])
    sess = resolve_session(env["fake"], wt, pin=True)
    assert sess.session_id == "sess-ok"
    pin = env["wt"] / PIN
    assert pin.read_text().strip() == "sess-ok"
    assert stat.S_IMODE(pin.stat().st_mode) == 0o600
    again = resolve_session(env["fake"], wt, pin=True)
    assert again.session_id == "sess-ok"
    assert _calls(env["calls"]) == []          # list/read-only, chưa launch


def test_status_read_only_leaves_no_pin(env):
    sess = resolve_session(env["fake"], str(env["wt"]), pin=False)
    assert sess.session_id == "sess-ok"
    assert not (env["wt"] / PIN).exists()


def test_argv_policy_and_resume(env):
    sess = resolve_session(env["fake"], str(env["wt"]), pin=False)
    argv = sess.argv(env["fake"])
    assert argv[0] == env["fake"]
    assert argv[-2:] == ["--resume", "sess-ok"]
    assert "--process-model" in argv and "in-process" in argv
    policy = argv[argv.index("--config") + 1]
    assert policy.endswith("config/text-only-devin.json")


# ---------- cùng một phiên qua mọi đường gọi ----------

def test_provider_calls_all_use_same_pinned_id(env, tmp_path):
    wt = str(env["wt"])
    cfg = load_config()
    cfg.llm.devin_bin = env["fake"]
    cfg.llm.devin_worktree = wt
    q = RevisionQueue(cfg, videos_dir=tmp_path / "videos")
    job = {"id": 1, "slug": "video-mot", "note": "n",
           "backend": "devin", "state": "running"}
    logs = []
    d1, d2 = tmp_path / "j1", tmp_path / "j2"
    d1.mkdir()
    d2.mkdir()
    out1, err1 = q._call_provider(job, d1, "prompt một", logs.append)
    out2, err2 = q._call_provider(job, d2, "prompt hai", logs.append)
    assert err1 is None and err2 is None
    calls = _calls(env["calls"])
    assert len(calls) == 2
    for c in calls:
        assert c["cwd"] == str(env["wt"].resolve())
        a = c["argv"]
        assert a[a.index("--resume") + 1] == "sess-ok"
        assert "--prompt-file" in a
    pfs = [c["argv"][c["argv"].index("--prompt-file") + 1] for c in calls]
    assert len(set(pfs)) == 2                # artifact dir riêng mỗi lượt


def test_devin_cli_backend_uses_pinned_session(env):
    wt = str(env["wt"])
    be = DevinCliBackend(bin=env["fake"], worktree=wt)
    out1 = be.complete("prompt A")
    out2 = be.complete("prompt B")
    calls = _calls(env["calls"])
    assert len(calls) == 2
    for c, p in zip(calls, ("prompt A", "prompt B")):
        a = c["argv"]
        assert c["cwd"] == str(env["wt"].resolve())
        assert a[a.index("--resume") + 1] == "sess-ok"
        assert a[-3:] == ["-p", "--", p]
    assert (env["wt"] / PIN).read_text().strip() == "sess-ok"


def test_devin_cli_backend_fails_before_prompt(env, monkeypatch):
    monkeypatch.setenv("FAKE_DEVIN_SESSIONS", "[]")
    be = DevinCliBackend(bin=env["fake"], worktree=str(env["wt"]))
    with pytest.raises(BackendError):
        be.complete("không được gửi")
    assert _calls(env["calls"]) == []


# ---------- fail-closed modes ----------

def test_missing_binary(env):
    with pytest.raises(SessionError, match="không tìm thấy"):
        resolve_session("/nonexistent/devin-xyz", str(env["wt"]), pin=True)
    assert _calls(env["calls"]) == []


def test_failed_list(env, monkeypatch):
    monkeypatch.setenv("FAKE_DEVIN_LIST_FAIL", "1")
    with pytest.raises(SessionError, match="thất bại"):
        resolve_session(env["fake"], str(env["wt"]), pin=True)


def test_bad_list_json(env, monkeypatch):
    monkeypatch.setenv("FAKE_DEVIN_SESSIONS", "khong-phai-json")
    with pytest.raises(SessionError, match="JSON"):
        resolve_session(env["fake"], str(env["wt"]), pin=True)


def test_no_candidates_leaves_no_pin(env, monkeypatch):
    monkeypatch.setenv("FAKE_DEVIN_SESSIONS", "[]")
    with pytest.raises(SessionError, match="chưa có phiên"):
        resolve_session(env["fake"], str(env["wt"]), pin=True)
    assert not (env["wt"] / PIN).exists()


def test_multiple_candidates_fail(env, monkeypatch):
    monkeypatch.setenv("FAKE_DEVIN_SESSIONS", json.dumps([
        {"id": "sess-ok", "working_directory": str(env["wt"])},
        {"id": "sess-hai", "working_directory": str(env["wt"])}]))
    with pytest.raises(SessionError, match="nhiều phiên"):
        resolve_session(env["fake"], str(env["wt"]), pin=True)
    assert not (env["wt"] / PIN).exists()


def test_main_checkout_rejected(env):
    # main checkout: git-dir == git-common-dir -> không phải worktree liên kết
    assert env["main"].exists()
    with pytest.raises(SessionError):
        resolve_session(env["fake"], str(env["main"]), pin=True)


def test_other_worktree_has_no_session(env, tmp_path):
    wt2 = tmp_path / "wt2"
    _git(env["main"], "worktree", "add", str(wt2), "-b", "wt2-branch")
    # worktree liên kết hợp lệ nhưng phiên ghim cho wt khác -> không ứng viên
    with pytest.raises(SessionError, match="chưa có phiên"):
        resolve_session(env["fake"], str(wt2), pin=True)
    assert not (wt2 / PIN).exists()


def test_subdir_rejected(env):
    sub = env["wt"] / "thu-muc-con"
    sub.mkdir()
    with pytest.raises(SessionError, match="gốc worktree"):
        resolve_session(env["fake"], str(sub), pin=True)


def test_not_a_git_dir(env, tmp_path):
    plain = tmp_path / "plain"
    plain.mkdir()
    with pytest.raises(SessionError):
        resolve_session(env["fake"], str(plain), pin=True)


def test_stale_pin_never_replaced(env, monkeypatch):
    pin = env["wt"] / PIN
    pin.write_text("sess-cu\n")
    monkeypatch.setenv("FAKE_DEVIN_ID", "sess-moi")
    monkeypatch.setenv("FAKE_DEVIN_SESSIONS", json.dumps(
        [{"id": "sess-moi", "working_directory": str(env["wt"])}]))
    with pytest.raises(SessionError, match="cũ"):
        resolve_session(env["fake"], str(env["wt"]), pin=True)
    assert pin.read_text() == "sess-cu\n"      # không bị ghi đè


def test_symlink_pin_rejected(env, tmp_path):
    target = tmp_path / "real-pin"
    target.write_text("sess-ok\n")
    (env["wt"] / PIN).symlink_to(target)
    with pytest.raises(SessionError):
        resolve_session(env["fake"], str(env["wt"]), pin=True)


def test_lease_contention(env):
    wt = str(env["wt"])
    s1 = resolve_session(env["fake"], wt, pin=True)
    s2 = DevinSession(Path(wt), "sess-ok")
    with s1.lease():
        with pytest.raises(SessionError, match="đang bận"):
            with s2.lease():
                pass
    with s2.lease():                            # nhả khoá -> lease lại được
        pass


# ---------- cổng web: thiếu phiên -> 409, không ghi việc ----------

def test_web_missing_session_blocks_devin_only(env, tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_DEVIN_SESSIONS", "[]")
    cfg = load_config()
    cfg.llm.devin_bin = env["fake"]
    cfg.llm.devin_worktree = str(env["wt"])
    cfg.raw["agent"]["auto_run"] = False
    vids = tmp_path / "videos"
    vdir = vids / "video-mot"
    vdir.mkdir(parents=True)
    (vdir / "script.json").write_text(json.dumps({"title": "T"}))
    (vdir / "qa.json").write_text(json.dumps({"ready_for_review": False}))
    q = RevisionQueue(cfg, videos_dir=vids)
    app = create_app(cfg, videos_dir=vids, queue=q)
    c = TestClient(app, base_url="http://127.0.0.1")

    st = c.get("/api/devin-worktree")
    assert st.status_code == 200
    assert st.json()["available"] is False
    assert not (env["wt"] / PIN).exists()      # GET không ghim

    r = c.post("/api/creations",
               json={"prompt": "về mặt trăng", "backend": "devin"})
    assert r.status_code == 409
    r = c.post("/api/videos/video-mot/review", json={
        "action": "reject", "note": "vẽ lại cảnh 2", "backend": "devin"})
    assert r.status_code == 409
    # không việc nào được enqueue/ghi
    assert not q.job_for("video-mot")
    assert not (vids / "_creations").exists()
    assert _calls(env["calls"]) == []

    # settings (local) + speed-note (local) + codex vẫn vào
    r = c.post("/api/videos/video-mot/settings", json={"rate": "+10%"})
    assert r.status_code == 200
    q.cancel("video-mot")
    r = c.post("/api/videos/video-mot/review", json={
        "action": "reject", "note": "giọng đọc tăng lên 1.2",
        "backend": "devin"})
    assert r.status_code == 200
    q.cancel("video-mot")
    r = c.post("/api/videos/video-mot/review", json={
        "action": "reject", "note": "đổi ảnh cảnh 1", "backend": "codex"})
    assert r.status_code == 200
    # codex/settings/speed-note không lưu binding nội bộ
    for j in q._jobs:
        assert "_devin_binding" not in j
    assert _calls(env["calls"]) == []


# ---------- hardening bổ sung ----------

def test_fifo_pin_rejected_immediately(env):
    os.mkfifo(env["wt"] / PIN)
    with pytest.raises(SessionError):
        resolve_session(env["fake"], str(env["wt"]), pin=True)


def test_missing_policy_is_backend_error_no_prompt(env, tmp_path, monkeypatch):
    # root giả không có config/text-only-devin.json -> argv() fail closed
    proj = tmp_path / "proj-nopolicy"
    (proj / "config").mkdir(parents=True)
    monkeypatch.setenv("XUONG_ROOT", str(proj))
    be = DevinCliBackend(bin=env["fake"], worktree=str(env["wt"]))
    with pytest.raises(BackendError):
        be.complete("không được gửi")
    assert _calls(env["calls"]) == []          # chưa launch dù phiên hợp lệ


def test_run_failure_single_attempt_no_fallback(env, monkeypatch):
    monkeypatch.setenv("FAKE_DEVIN_RUN_FAIL", "1")
    be = DevinCliBackend(bin=env["fake"], worktree=str(env["wt"]))
    with pytest.raises(BackendError, match="không tự mở"):
        be.complete("prompt lỗi")
    calls = _calls(env["calls"])
    assert len(calls) == 1                     # đúng một lần, không retry/fallback
    a = calls[0]["argv"]
    assert a[a.index("--resume") + 1] == "sess-ok"


def test_repin_mid_job_blocked_and_hidden(env, tmp_path, monkeypatch):
    """Pin đổi tay sau khi xếp việc -> việc không chạy phiên mới; không lộ
    binding/ID qua job_for hay API."""
    wt = str(env["wt"])
    cfg = load_config()
    cfg.llm.devin_bin = env["fake"]
    cfg.llm.devin_worktree = wt
    cfg.raw["agent"]["auto_run"] = False
    vids = tmp_path / "videos"
    vdir = vids / "video-mot"
    vdir.mkdir(parents=True)
    (vdir / "script.json").write_text(json.dumps({"title": "T"}))
    (vdir / "qa.json").write_text(json.dumps({"ready_for_review": False}))
    q = RevisionQueue(cfg, videos_dir=vids)
    app = create_app(cfg, videos_dir=vids, queue=q)
    c = TestClient(app, base_url="http://127.0.0.1")

    r = c.post("/api/videos/video-mot/review", json={
        "action": "reject", "note": "vẽ lại cảnh 2", "backend": "devin"})
    assert r.status_code == 200
    body = json.dumps(r.json())
    assert "_devin_binding" not in body and "sess-ok" not in body
    internal = q._jobs[-1]
    assert internal["_devin_binding"]           # khoá nội bộ có lưu
    j = q.job_for("video-mot")
    assert "_devin_binding" not in j
    assert "sess-ok" not in json.dumps(j)

    # pin được đổi tay sang phiên khác đang tồn tại
    (env["wt"] / PIN).write_text("sess-hai\n")
    monkeypatch.setenv("FAKE_DEVIN_ID", "sess-hai")
    monkeypatch.setenv("FAKE_DEVIN_SESSIONS", json.dumps(
        [{"id": "sess-hai", "working_directory": wt}]))
    jdir = tmp_path / "job-artifacts"
    jdir.mkdir()
    out, err = q._call_provider(internal, jdir, "prompt", lambda l: None)
    assert out == "" and "đổi sau khi xếp việc" in err
    assert _calls(env["calls"]) == []           # không launch phiên mới
