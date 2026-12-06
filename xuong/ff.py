"""ffmpeg/ffprobe process helpers."""
from __future__ import annotations

import json
import subprocess
from pathlib import Path


class FFError(RuntimeError):
    pass


def run(cmd: list[str], cwd: Path | None = None, timeout: int = 1800) -> subprocess.CompletedProcess:
    proc = subprocess.run(
        [str(c) for c in cmd],
        cwd=str(cwd) if cwd else None,
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    if proc.returncode != 0:
        tail = (proc.stderr or "").strip()[-1200:]
        raise FFError(f"Lệnh thất bại ({proc.returncode}): {cmd[0]} ...\n{tail}")
    return proc


def ffprobe_json(cfg, path: Path, extra: list[str] | None = None) -> dict:
    cmd = [
        cfg.ffprobe_bin, "-v", "error", "-print_format", "json",
        "-show_format", "-show_streams",
    ]
    if extra:
        cmd += extra
    cmd.append(str(path))
    proc = run(cmd)
    return json.loads(proc.stdout or "{}")


def probe_duration(cfg, path: Path) -> float:
    info = ffprobe_json(cfg, path)
    try:
        return float(info["format"]["duration"])
    except (KeyError, ValueError):
        for s in info.get("streams", []):
            if s.get("duration"):
                return float(s["duration"])
    raise FFError(f"Không đọc được thời lượng: {path}")


def video_stream_info(cfg, path: Path) -> dict | None:
    info = ffprobe_json(cfg, path)
    for s in info.get("streams", []):
        if s.get("codec_type") == "video":
            return s
    return None


def count_frames(cfg, path: Path) -> int:
    cmd = [
        cfg.ffprobe_bin, "-v", "error", "-select_streams", "v:0",
        "-count_frames", "-show_entries", "stream=nb_read_frames",
        "-print_format", "json", str(path),
    ]
    proc = run(cmd, timeout=600)
    data = json.loads(proc.stdout or "{}")
    try:
        return int(data["streams"][0]["nb_read_frames"])
    except (KeyError, IndexError, ValueError) as e:
        raise FFError(f"Không đếm được frame: {path}") from e


def ffmpeg(cfg, args: list[str], cwd: Path | None = None, timeout: int = 1800) -> subprocess.CompletedProcess:
    return run([cfg.ffmpeg_bin, "-hide_banner", "-y", *args], cwd=cwd, timeout=timeout)
