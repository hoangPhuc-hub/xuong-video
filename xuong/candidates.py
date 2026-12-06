"""`xuong candidates <slug>` — preview sheets of filtered NASA candidates."""
from __future__ import annotations

import json
import re
import tempfile
from pathlib import Path

from . import ff, nasa, paths, visuals
from .config import Config

TILE = (240, 135)
COLS = 6
FONT = "Arial Bold.ttf"


def _sheet_name(media_type: str, query: str) -> str:
    safe = re.sub(r"[^A-Za-z0-9]+", "_", query).strip("_") or "query"
    return f"{media_type}__{safe}.png"


def image_preview_urls(urls: list[str]) -> list[str]:
    for tag in ("~thumb", "~small", "~medium"):
        for u in urls:
            if tag in u and re.search(r"\.(jpe?g|png)$", u.lower()):
                return [nasa.fix_url(u)]
    return []


def video_preview_urls(urls: list[str]) -> list[str]:
    def find(tag_n: str) -> str | None:
        for u in urls:
            if re.search(re.escape(tag_n) + r"\.(jpe?g|png)$", u.lower()):
                return u
        return None

    preferred = [u for n in ("~small_1", "~small_3", "~small_5")
                 if (u := find(n))]
    if preferred:
        return [nasa.fix_url(u) for u in preferred]
    numbered = []
    for u in urls:
        m = re.search(r"~(small|thumb|medium|preview)_(\d+)\.(jpe?g|png)$",
                      u.lower())
        if m:
            rank = {"small": 0, "thumb": 1, "medium": 2, "preview": 3}[m.group(1)]
            numbered.append((rank, int(m.group(2)), u))
    if numbered:
        numbered.sort()
        return [nasa.fix_url(u) for _r, _n, u in numbered[:3]]
    for u in urls:
        if "~thumb" in u and re.search(r"\.(jpe?g|png)$", u.lower()):
            return [nasa.fix_url(u)]
    return []


def _drawtext(font: Path, number: int) -> str:
    return (f"drawtext=fontfile='{font}':text='{number}':fontsize=28:"
            "fontcolor=white:box=1:boxcolor=black@0.75:x=6:y=6")


def _make_tile(cfg: Config, src: Path, number: int, out: Path,
               font: Path) -> None:
    vf = (
        f"scale={TILE[0]}:{TILE[1]}:force_original_aspect_ratio=decrease,"
        f"pad={TILE[0]}:{TILE[1]}:(ow-iw)/2:(oh-ih)/2:color=0x222222,"
        + _drawtext(font, number)
        + ",format=rgb24,setsar=1"
    )
    ff.ffmpeg(cfg, ["-i", str(src), "-vf", vf, "-frames:v", "1", str(out)])


def _tile_sheet(cfg: Config, tiles: list[Path], out: Path) -> None:
    rows = -(-len(tiles) // COLS)
    ff.ffmpeg(cfg, [
        "-framerate", "1", "-i", str(tiles[0].parent / "%03d.png"),
        "-vf", f"tile={COLS}x{rows}:nb_frames={len(tiles)}"
               f":padding=3:margin=3:color=0x111111",
        "-frames:v", "1", str(out),
    ])


def run_candidates(slug: str, cfg: Config, n: int = 24, log=print) -> int:
    vdir = paths.video_dir(slug)
    script_file = vdir / "script.json"
    if not script_file.exists():
        log(f"[{slug}] không có script.json")
        return 1
    script = json.loads(script_file.read_text(encoding="utf-8"))
    cache_root = paths.nasa_cache()
    blocklist = nasa.load_blocklist()
    out_dir = vdir / "candidates"
    out_dir.mkdir(parents=True, exist_ok=True)
    font = paths.fonts_dir() / FONT

    # unique (query alt, media type) pairs, in scene order
    pairs: dict[tuple[str, str], list[int]] = {}
    for i, sc in enumerate(script.get("scenes", []), 1):
        vm = sc.get("visual_media", "auto")
        mtypes = ["video", "image"] if vm == "auto" else [vm]
        for alt in (sc.get("visual_query") or "").split("|"):
            alt = alt.strip()
            if not alt:
                continue
            for mt in mtypes:
                pairs.setdefault((alt, mt), []).append(i)

    index: dict[str, dict] = {}
    for (query, mtype), scene_nums in pairs.items():
        limit = n if mtype == "image" else max(1, n // 2)
        items = nasa.search_items(query, mtype, cfg.visuals.search_page_size,
                                  cache_root)
        cands = visuals.rank_candidates(
            visuals.filter_candidates(
                [(it, mtype) for it in items], cfg, blocklist), "auto")
        picked = cands[:limit]
        tiles: list[Path] = []
        index_items: list[dict] = []
        num = 0
        with tempfile.TemporaryDirectory(dir=out_dir) as tmp:
            tmpdir = Path(tmp)
            for c in picked:
                meta = c["meta"]
                try:
                    urls = nasa.collection_assets(c["item"], cache_root)
                except Exception as e:
                    log(f"  bỏ qua {meta['nasa_id']}: {e}")
                    continue
                previews = (video_preview_urls(urls) if mtype == "video"
                            else image_preview_urls(urls))
                if not previews:
                    log(f"  bỏ qua {meta['nasa_id']}: không có preview")
                    continue
                num += 1
                adir = cache_root / "assets" / meta["nasa_id"]
                for u in previews[:3]:
                    name = Path(u.split("?")[0]).name
                    try:
                        local = nasa.download(u, adir / name)
                    except Exception as e:
                        log(f"  preview {meta['nasa_id']} lỗi: {e}")
                        continue
                    tile = tmpdir / f"{len(tiles):03d}.png"
                    _make_tile(cfg, local, num, tile, font)
                    tiles.append(tile)
                index_items.append({
                    "n": num, "nasa_id": meta["nasa_id"],
                    "title": meta["title"],
                    "description": (meta["description"] or "")[:160],
                })
            if not tiles:
                log(f"{mtype} | {query}: không có preview nào")
                continue
            fname = _sheet_name(mtype, query)
            # avoid collisions between sanitized names
            k = 2
            while fname in index:
                fname = _sheet_name(mtype, query)[:-4] + f"_{k}.png"
                k += 1
            _tile_sheet(cfg, tiles, out_dir / fname)
        index[fname] = {"query": query, "media_type": mtype,
                        "scenes": scene_nums, "items": index_items}
        log(f"{fname}  ({mtype} | {query} | cảnh {scene_nums})")
        for it in index_items:
            log(f"  {it['n']}. {it['nasa_id']} | {it['title'][:70]}")

    (out_dir / "index.json").write_text(
        json.dumps(index, ensure_ascii=False, indent=2), encoding="utf-8")
    log(f"Đã ghi {len(index)} sheet vào {out_dir}")
    return 0
