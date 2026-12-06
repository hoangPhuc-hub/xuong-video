"""ScriptWriter JSON extraction + validation with a fake backend."""
import json

import pytest

from xuong.script_writer import (BackendError, ScriptWriter,
                                 ScriptInvalidError, extract_json_object)


class FakeBackend:
    name = "fake"

    def __init__(self, reply: str):
        self.reply = reply
        self.prompts = []

    def complete(self, prompt: str) -> str:
        self.prompts.append(prompt)
        return self.reply


SCRIPT = {
    "title": "T", "hook": "Bạn có biết Mặt Trời?",
    "description": "d",
    "scenes": [{
        "narration": "Bạn có biết Mặt Trời? " + ("từ " * 25).strip() + ".",
        "visual_query": "sun", "keyword": "Mặt",
    }] * 10,
    "claims": [{"text": "c", "source_url": "https://x"}],
    "sources": ["https://x"],
}


@pytest.fixture
def prompts(tmp_path):
    (tmp_path / "script.md").write_text("Viết về {{TOPIC}}", encoding="utf-8")
    (tmp_path / "factcheck.md").write_text("Soát: {{SCRIPT_JSON}}",
                                          encoding="utf-8")
    return tmp_path


def test_extract_json_plain():
    assert extract_json_object(json.dumps(SCRIPT))["title"] == "T"


def test_extract_json_with_fence_and_prose():
    reply = "Đây là kết quả:\n```json\n" + json.dumps(SCRIPT) + "\n```\nXong."
    assert extract_json_object(reply)["title"] == "T"


def test_extract_json_no_object():
    with pytest.raises(BackendError):
        extract_json_object("không có json nào")


def test_write_script_valid(prompts):
    backend = FakeBackend(json.dumps(SCRIPT, ensure_ascii=False))
    w = ScriptWriter(backend, prompts)
    out = w.write_script("mặt trời")
    assert out["title"] == "T"
    assert "mặt trời" in backend.prompts[0]


def test_write_script_invalid_raises(prompts):
    bad = dict(SCRIPT)
    bad["title"] = ""
    backend = FakeBackend(json.dumps(bad))
    w = ScriptWriter(backend, prompts)
    with pytest.raises(ScriptInvalidError):
        w.write_script("x")


def test_factcheck(prompts):
    fc = {"items": [{"claim": "c", "verdict": "đúng"}]}
    backend = FakeBackend(json.dumps(fc))
    w = ScriptWriter(backend, prompts)
    out = w.factcheck(SCRIPT)
    assert out["items"][0]["verdict"] == "đúng"
    assert "Mặt" in backend.prompts[0]
