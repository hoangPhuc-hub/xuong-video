"""Path helpers for the project layout."""
from __future__ import annotations

import os
import re
from pathlib import Path

_ROOT_DEFAULT = Path(__file__).resolve().parent.parent
_VIDEO_DIR_OVERRIDES: dict[str, Path] = {}

SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]*$")

CONTACT_NAMES = {
    "contact_doc.png",
    "contact_ngang.png",
    "endcard_doc.png",
    "endcard_ngang.png",
    "clips_sheet.png",
}


def check_slug(slug: str) -> str:
    if not SLUG_RE.match(slug):
        raise ValueError(f"Slug khong hop le: {slug!r}")
    return slug


def _root() -> Path:
    override = os.environ.get("XUONG_ROOT")
    return Path(override).resolve() if override else _ROOT_DEFAULT


def videos_dir() -> Path:
    return _root() / "videos"


def set_video_dir_override(slug: str, path: Path) -> None:
    """Redirect video_dir(slug) to a staged work dir (trusted worker only)."""
    _VIDEO_DIR_OVERRIDES[check_slug(slug)] = Path(path)


def video_dir(slug: str) -> Path:
    check_slug(slug)
    if slug in _VIDEO_DIR_OVERRIDES:
        return _VIDEO_DIR_OVERRIDES[slug]
    return videos_dir() / slug


def cache_dir() -> Path:
    return _root() / "cache"


def nasa_cache() -> Path:
    return cache_dir() / "nasa"


def svs_cache() -> Path:
    return cache_dir() / "svs"


def assets_dir() -> Path:
    return _root() / "assets"


def fonts_dir() -> Path:
    return assets_dir() / "fonts"


def music_dir() -> Path:
    return assets_dir() / "music"


def prompts_dir() -> Path:
    return _root() / "prompts"


def blocklist_file() -> Path:
    return _root() / "config" / "blocklist.txt"


def config_file() -> Path:
    return _root() / "config.toml"


def list_video_slugs() -> list[str]:
    vd = videos_dir()
    if not vd.is_dir():
        return []
    return sorted(
        p.name for p in vd.iterdir()
        if p.is_dir() and SLUG_RE.match(p.name) and (p / "script.json").is_file()
    )
