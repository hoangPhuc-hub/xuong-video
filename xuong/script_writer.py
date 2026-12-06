"""ScriptWriter: render prompt, call an LLM backend, extract + validate JSON."""
from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path
from typing import Protocol

import httpx

from . import paths
from .devin_session import SessionError, resolve_session
from .schema import validate_script


class BackendError(RuntimeError):
    pass


class ScriptInvalidError(RuntimeError):
    def __init__(self, errors: list[str]):
        self.errors = errors
        super().__init__("Kịch bản không hợp lệ:\n" + "\n".join(f"- {e}" for e in errors))


class LLMBackend(Protocol):
    name: str

    def complete(self, prompt: str) -> str: ...


class DevinCliBackend:
    """Devin CLI: luôn resume đúng phiên đã ghim trong Git worktree.

    Không pin được -> BackendError trước khi gửi prompt; không tự tạo phiên,
    không mở song song, không in stderr/chat cũ vào lỗi.
    """

    name = "devin"

    def __init__(self, bin: str | None = None, model: str | None = None,
                 timeout: int = 900, worktree: str | None = None):
        self.bin = bin or os.environ.get("XUONG_DEVIN_BIN") or "devin"
        self.model = model or os.environ.get("XUONG_DEVIN_MODEL") or None
        self.timeout = timeout
        self.worktree = worktree

    def complete(self, prompt: str) -> str:
        try:
            sess = resolve_session(self.bin, self.worktree, pin=True)
            cmd = sess.argv(self.bin)
            if self.model:
                cmd += ["--model", self.model]
            cmd += ["-p", "--", prompt]
            with sess.lease():
                proc = subprocess.run(
                    cmd, cwd=sess.worktree, stdin=subprocess.DEVNULL,
                    capture_output=True, text=True, timeout=self.timeout
                )
        except SessionError as e:
            raise BackendError(str(e)) from e
        except FileNotFoundError as e:
            raise BackendError(f"Không tìm thấy devin CLI: {self.bin}") from e
        except subprocess.TimeoutExpired as e:
            raise BackendError(
                f"devin CLI quá thời gian ({self.timeout}s)") from e
        if proc.returncode != 0:
            raise BackendError(
                f"phiên Devin ghim lỗi (exit {proc.returncode}) — "
                "không tự mở/đổi phiên khác"
            )
        return proc.stdout


class OpenAICompatBackend:
    """POST {base}/chat/completions against an OpenAI-compatible server.

    Trang thai: chua chay thu voi may chu that.
    """

    name = "openai"

    def __init__(self, timeout: int = 900):
        self.base_url = os.environ.get("XUONG_LLM_BASE_URL", "").rstrip("/")
        self.api_key = os.environ.get("XUONG_LLM_API_KEY")
        self.model = os.environ.get("XUONG_LLM_MODEL")
        self.timeout = timeout
        if not self.base_url or not self.model:
            raise BackendError(
                "Thiếu XUONG_LLM_BASE_URL hoặc XUONG_LLM_MODEL trong môi trường"
            )

    def complete(self, prompt: str) -> str:
        headers = {}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        payload = {
            "model": self.model,
            "messages": [{"role": "user", "content": prompt}],
        }
        try:
            resp = httpx.post(
                f"{self.base_url}/chat/completions",
                json=payload,
                headers=headers,
                timeout=self.timeout,
            )
            resp.raise_for_status()
            data = resp.json()
            return data["choices"][0]["message"]["content"]
        except (httpx.HTTPError, KeyError, IndexError, ValueError) as e:
            raise BackendError(f"OpenAI-compatible backend lỗi: {e}") from e


def make_backend(name: str, devin_bin: str | None = None,
                 devin_worktree: str | None = None) -> LLMBackend:
    if name == "devin":
        return DevinCliBackend(bin=devin_bin, worktree=devin_worktree)
    if name == "openai":
        return OpenAICompatBackend()
    raise BackendError(f"Backend không biết: {name}")


_FENCE_RE = re.compile(r"^```(?:json)?\s*|\s*```$", re.MULTILINE)


def extract_json_object(reply: str) -> dict:
    """Extract the first JSON object from a reply (tolerates ```json fences/prose)."""
    text = _FENCE_RE.sub("", reply)
    start = text.find("{")
    if start < 0:
        raise BackendError("Câu trả lời không chứa đối tượng JSON")
    depth = 0
    in_str = False
    esc = False
    for i in range(start, len(text)):
        c = text[i]
        if in_str:
            if esc:
                esc = False
            elif c == "\\":
                esc = True
            elif c == '"':
                in_str = False
            continue
        if c == '"':
            in_str = True
        elif c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
            if depth == 0:
                try:
                    return json.loads(text[start:i + 1])
                except json.JSONDecodeError as e:
                    raise BackendError(f"JSON không đọc được: {e}") from e
    raise BackendError("Câu trả lời có '{' nhưng không có '}' tương ứng")


class ScriptWriter:
    def __init__(self, backend: LLMBackend, prompts_dir: Path | None = None):
        self.backend = backend
        self.prompts_dir = prompts_dir or paths.prompts_dir()

    def _render(self, template_name: str, **repl: str) -> str:
        tpl = (self.prompts_dir / template_name).read_text(encoding="utf-8")
        for k, v in repl.items():
            tpl = tpl.replace("{{" + k + "}}", v)
        return tpl

    def write_script(self, topic: str) -> dict:
        prompt = self._render("script.md", TOPIC=topic)
        reply = self.backend.complete(prompt)
        data = extract_json_object(reply)
        errors, _warnings = validate_script(data)
        if errors:
            raise ScriptInvalidError(errors)
        return data

    def factcheck(self, script: dict) -> dict:
        prompt = self._render(
            "factcheck.md", SCRIPT_JSON=json.dumps(script, ensure_ascii=False, indent=2)
        )
        reply = self.backend.complete(prompt)
        return extract_json_object(reply)
