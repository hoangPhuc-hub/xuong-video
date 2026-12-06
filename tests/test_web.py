"""Web API tests with FastAPI TestClient on a tmp videos dir."""
import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from xuong.config import load as load_config
from xuong.revisions import RevisionQueue
from xuong.web.app import create_app


@pytest.fixture
def client(tmp_path):
    vids = tmp_path / "videos"
    d = vids / "video-mot"
    (d / "out").mkdir(parents=True)
    (d / "script.json").write_text(json.dumps({
        "title": "Video Một", "hook": "Bạn?", "description": "d",
        "scenes": [{"narration": "n", "visual_query": "q",
                    "keyword": "k"}] * 10,
        "claims": [{"text": "c", "source_url": "https://x"}],
        "sources": ["https://x"],
    }))
    (d / "qa.json").write_text(json.dumps({
        "ready_for_review": False,
        "checks": [{"id": "a", "ten": "t", "dat": True, "chi_tiet": "",
                    "gia_tri": 1}],
        "measured": {"duration_doc": 60.0},
    }))
    (d / "out" / "video-mot_doc.mp4").write_bytes(b"0123456789" * 20)
    (d / "contact_doc.png").write_bytes(b"png")
    # a ready video
    d2 = vids / "video-hai"
    d2.mkdir(parents=True)
    (d2 / "script.json").write_text(json.dumps({"title": "Video Hai"}))
    (d2 / "qa.json").write_text(json.dumps({"ready_for_review": True,
                                            "checks": []}))
    cfg = load_config()
    cfg.raw.setdefault("agent", {})["backend"] = "fake"
    cfg.raw["agent"]["auto_run"] = False
    app = create_app(cfg, videos_dir=vids,
                     queue=RevisionQueue(cfg, videos_dir=vids))
    return TestClient(app, base_url="http://127.0.0.1")


def test_list(client):
    r = client.get("/api/videos")
    assert r.status_code == 200
    slugs = [v["slug"] for v in r.json()]
    assert slugs == ["video-hai", "video-mot"]
    v1 = [v for v in r.json() if v["slug"] == "video-mot"][0]
    assert v1["title"] == "Video Một"
    assert v1["qa_passed"] == 1 and v1["qa_total"] == 1
    assert v1["review"]["status"] == "cho_duyet"


def test_detail(client):
    r = client.get("/api/videos/video-mot")
    assert r.status_code == 200
    j = r.json()
    assert j["script"]["title"] == "Video Một"
    assert j["qa"]["ready_for_review"] is False
    assert j["status"]["status"] == "cho_duyet"


def test_approve_not_ready_409(client):
    r = client.post("/api/videos/video-mot/review",
                    json={"action": "approve", "note": ""})
    assert r.status_code == 409
    assert "kiểm lỗi" in r.json()["detail"]


def test_reject_writes_status(client, tmp_path):
    r = client.post("/api/videos/video-mot/review",
                    json={"action": "reject", "note": "xem lại"})
    assert r.status_code == 200
    assert r.json()["status"] == "dang_sua"
    st = json.loads((tmp_path / "videos" / "video-mot" / "status.json")
                    .read_text())
    assert st["note"] == "xem lại"
    assert st["history"][-1]["status"] in ("dang_sua", "sua_loi")


def test_approve_ready(client):
    r = client.post("/api/videos/video-hai/review",
                    json={"action": "approve", "note": "ok"})
    assert r.status_code == 200
    assert r.json()["status"] == "da_duyet"


def test_media_range(client):
    r = client.get("/media/video-mot/video-mot_doc.mp4",
                   headers={"Range": "bytes=0-99"})
    assert r.status_code == 206
    assert len(r.content) == 100
    assert r.headers["Content-Range"].startswith("bytes 0-99/")
    r2 = client.get("/media/video-mot/contact_doc.png")
    assert r2.status_code == 200
    r3 = client.get("/media/video-mot/script.json")
    assert r3.status_code == 404  # only out/ files + contact PNGs


def test_traversal_and_bad_slug(client):
    r = client.get("/media/video-mot/..%2Fscript.json")
    assert r.status_code in (404, 422, 400)
    r2 = client.get("/api/videos/Bad_Slug")
    assert r2.status_code == 404
    r3 = client.get("/media/video-mot/secret.txt")
    assert r3.status_code == 404
