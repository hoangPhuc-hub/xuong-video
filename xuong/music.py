"""Tracks: Kevin MacLeod downloads + user-supplied files in assets/music/."""
from __future__ import annotations

import datetime
import urllib.parse
from pathlib import Path

import httpx

from . import ff, paths
from .config import Config, MusicTrack

BASE = "https://incompetech.com/music/royalty-free/mp3-royaltyfree"
_AUDIO_EXTS = {".mp3", ".m4a", ".wav"}


def track_url(track: MusicTrack) -> str:
    return f"{BASE}/{urllib.parse.quote(track.title)}.mp3"


def available_tracks(cfg: Config) -> list[MusicTrack]:
    """Declared tracks plus user files dropped into assets/music/."""
    tracks = list(cfg.music.tracks)
    declared = {t.file for t in tracks}
    mdir = paths.music_dir()
    if mdir.is_dir():
        for f in sorted(mdir.iterdir()):
            if (f.is_file() and not f.is_symlink()
                    and f.suffix.lower() in _AUDIO_EXTS
                    and not f.name.startswith(".")
                    and f.name not in declared):
                tracks.append(MusicTrack(
                    title=f.stem, file=f.name, source="user",
                    artist=cfg.music.user_artist or "do người dùng cung cấp"))
    return tracks


def credit_line(track: MusicTrack) -> str:
    """One-line ASS/CREDITS credit for a track."""
    title = track.title.upper()
    if track.source == "user":
        artist = track.artist.upper()
        if artist == "DO NGƯỜI DÙNG CUNG CẤP":
            return f'NHẠC: "{title}" — {artist}'
        return (f'NHẠC: "{title}" — {artist} · '
                "DO NGƯỜI DÙNG CUNG CẤP")
    return (f'NHẠC: "{title}" — KEVIN MACLEOD\\N'
            "(INCOMPETECH.COM) · CC BY 4.0")


def ensure_track(track: MusicTrack) -> Path | None:
    """Local file for user tracks (fail loudly); download for built-ins."""
    mdir = paths.music_dir()
    if track.source == "user":
        dest = mdir / track.file
        if not dest.is_file() or dest.is_symlink():
            raise ff.FFError(
                f"nhạc '{track.file}' người dùng chọn không có trong assets/music/")
        _write_credits()
        return dest
    mdir.mkdir(parents=True, exist_ok=True)
    dest = mdir / track.file
    if not dest.exists() or dest.stat().st_size == 0:
        try:
            with httpx.Client(timeout=120, follow_redirects=True) as c:
                with c.stream("GET", track_url(track)) as resp:
                    resp.raise_for_status()
                    with open(dest, "wb") as fh:
                        for chunk in resp.iter_bytes(1 << 20):
                            fh.write(chunk)
        except Exception:
            dest.unlink(missing_ok=True)
            return None
    _write_credits()
    return dest


def _write_credits() -> None:
    from . import config as _config
    cfg = _config.load()
    lines = ["# Nhạc nền — Kevin MacLeod (incompetech.com)", ""]
    user_files = []
    for t in cfg.music.tracks:
        if t.source == "user":
            continue
        f = paths.music_dir() / t.file
        if not f.exists():
            continue
        size = f.stat().st_size
        mtime = datetime.datetime.fromtimestamp(f.stat().st_mtime)
        lines += [
            f'"{t.title}" Kevin MacLeod (incompetech.com)',
            "Licensed under Creative Commons: By Attribution 4.0",
            "http://creativecommons.org/licenses/by/4.0/",
            f"Nguồn: {track_url(t)}",
            f"Ngày tải: {mtime.date().isoformat()} — {size} bytes",
            "",
        ]
    for t in available_tracks(cfg):
        if t.source == "user":
            user_files.append(f'"{t.title}" — do người dùng cung cấp '
                              f"(file: {t.file})")
    if user_files:
        lines += ["# Nhạc do người dùng cung cấp — chưa rõ giấy phép,",
                  "# kiểm tra trước khi đăng công khai.", ""]
        lines += user_files + [""]
    (paths.music_dir() / "CREDITS.md").write_text(
        "\n".join(lines), encoding="utf-8")
