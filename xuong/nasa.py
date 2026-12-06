"""NASA image/video library API client (images-api.nasa.gov)."""
from __future__ import annotations

import hashlib
import json
import re
import urllib.parse
from pathlib import Path

import httpx

from . import paths

API = "https://images-api.nasa.gov"
TIMEOUT = 60


def fix_url(url: str) -> str:
    """Rewrite http:// -> https:// and percent-encode unsafe chars (spaces...)."""
    url = url.strip()
    if url.startswith("http://"):
        url = "https://" + url[len("http://"):]
    parts = urllib.parse.urlsplit(url)
    path = urllib.parse.quote(parts.path, safe="/:%@+~!$&'()*+,;=-._")
    query = urllib.parse.quote(parts.query, safe="=&%")
    return urllib.parse.urlunsplit((parts.scheme, parts.netloc, path, query, ""))


def _client() -> httpx.Client:
    return httpx.Client(timeout=TIMEOUT, follow_redirects=True)


def search(query: str, media_type: str, page_size: int,
           cache_root: Path | None = None) -> dict:
    """Cached search -> parsed JSON of the search response."""
    cache_root = cache_root or paths.nasa_cache()
    cdir = cache_root / "search"
    cdir.mkdir(parents=True, exist_ok=True)
    key = hashlib.sha256(f"{query}|{media_type}|{page_size}".encode()).hexdigest()[:24]
    cfile = cdir / f"{key}.json"
    if cfile.exists():
        return json.loads(cfile.read_text(encoding="utf-8"))
    with _client() as c:
        resp = c.get(
            f"{API}/search",
            params={"q": query, "media_type": media_type, "page_size": page_size},
        )
        resp.raise_for_status()
        data = resp.json()
    cfile.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return data


def search_items(query: str, media_type: str, page_size: int,
                 cache_root: Path | None = None) -> list[dict]:
    data = search(query, media_type, page_size, cache_root)
    return (data.get("collection") or {}).get("items") or []


def search_by_id(nasa_id: str, cache_root: Path | None = None) -> list[dict]:
    """GET /search?nasa_id=<id> — cached like normal searches."""
    cache_root = cache_root or paths.nasa_cache()
    cdir = cache_root / "search"
    cdir.mkdir(parents=True, exist_ok=True)
    key = hashlib.sha256(f"nasa_id|{nasa_id}".encode()).hexdigest()[:24]
    cfile = cdir / f"{key}.json"
    if cfile.exists():
        data = json.loads(cfile.read_text(encoding="utf-8"))
    else:
        with _client() as c:
            resp = c.get(f"{API}/search", params={"nasa_id": nasa_id})
            resp.raise_for_status()
            data = resp.json()
        cfile.write_text(json.dumps(data, ensure_ascii=False),
                         encoding="utf-8")
    return (data.get("collection") or {}).get("items") or []


def item_meta(item: dict) -> dict:
    d = (item.get("data") or [{}])[0]
    return {
        "nasa_id": d.get("nasa_id", ""),
        "title": d.get("title", ""),
        "description": d.get("description", ""),
        "keywords": " ".join(d.get("keywords") or []),
        "center": d.get("center", ""),
        "creator": d.get("photographer") or d.get("secondary_creator") or "",
        "href": item.get("href", ""),
    }


def collection_assets(item: dict, cache_root: Path | None = None) -> list[str]:
    """Fetch the collection.json URL list for a search item (cached)."""
    meta = item_meta(item)
    nasa_id = meta["nasa_id"]
    href = meta["href"]
    cache_root = cache_root or paths.nasa_cache()
    adir = cache_root / "assets" / nasa_id
    adir.mkdir(parents=True, exist_ok=True)
    cfile = adir / "collection.json"
    if cfile.exists():
        return json.loads(cfile.read_text(encoding="utf-8"))
    url = fix_url(href)
    with _client() as c:
        resp = c.get(url)
        resp.raise_for_status()
        data = resp.json()
    if not isinstance(data, list):
        raise ValueError(f"collection.json không phải danh sách: {nasa_id}")
    cfile.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return data


def head_size(url: str) -> int | None:
    """HEAD request -> Content-Length in bytes, or None."""
    try:
        with _client() as c:
            resp = c.head(fix_url(url))
            if resp.status_code >= 400:
                return None
            cl = resp.headers.get("Content-Length")
            return int(cl) if cl else None
    except (httpx.HTTPError, ValueError):
        return None


def download(url: str, dest: Path) -> Path:
    """Download to dest atomically (.part then rename); reuse if present."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists() and dest.stat().st_size > 0:
        return dest
    part = dest.with_suffix(dest.suffix + ".part")
    with _client() as c:
        with c.stream("GET", fix_url(url)) as resp:
            resp.raise_for_status()
            with open(part, "wb") as fh:
                for chunk in resp.iter_bytes(1 << 20):
                    fh.write(chunk)
    part.rename(dest)
    return dest


def pick_video_asset(urls: list[str], large_max_mb: int,
                     medium_max_mb: int) -> tuple[str, int] | None:
    """Choose a video rendition URL per the size ladder. Returns (url, bytes)."""
    def find(tag: str) -> str | None:
        for u in urls:
            if tag in u and u.lower().endswith(".mp4"):
                return u
        return None

    ladder = [
        ("~large.mp4", large_max_mb),
        ("~medium.mp4", medium_max_mb),
        ("~small.mp4", medium_max_mb),
    ]
    for tag, max_mb in ladder:
        u = find(tag)
        if not u:
            continue
        size = head_size(u)
        if size is None:
            continue
        if size <= max_mb * 1024 * 1024:
            return fix_url(u), size
    return None


def pick_image_asset(urls: list[str], image_max_mb: int) -> tuple[str, int] | None:
    def find(*tags: str) -> str | None:
        for u in urls:
            lu = u.lower()
            if any(t in lu for t in tags) and re.search(r"\.(jpe?g|png)$", lu):
                return u
        return None

    candidates = [find("~large"), find("~orig"), find("~medium"), find("~small")]
    limit = image_max_mb * 1024 * 1024
    for u in candidates:
        if not u:
            continue
        size = head_size(u)
        if size is None:
            continue
        if size <= limit:
            return fix_url(u), size
    # last resort: any image
    for u in urls:
        if re.search(r"\.(jpe?g|png)$", u.lower()):
            size = head_size(u)
            if size and size <= limit:
                return fix_url(u), size
    return None


def has_captions(urls: list[str]) -> bool:
    return any(re.search(r"\.(vtt|srt)$", u.lower()) for u in urls)


def load_blocklist(path: Path | None = None) -> set[str]:
    path = path or paths.blocklist_file()
    if not path.exists():
        return set()
    out = set()
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            out.add(line)
    return out
