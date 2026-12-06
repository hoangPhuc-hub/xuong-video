"""Find NASA sources per scene, pick offsets, cut clips, concat base videos."""
from __future__ import annotations

import json
import math
import random
import re
from pathlib import Path

from . import ff, framecheck, nasa, paths
from .config import Config


# ---------- pure helpers ----------

def plan_segments(slot_frames: int, fps: int, clip_min: float,
                  clip_max: float, clip_target: float) -> list[int]:
    """Split slot_frames into near-equal parts of clip_min..clip_max seconds."""
    seconds = slot_frames / fps
    if seconds <= 0:
        return [slot_frames]
    if seconds <= clip_min:
        n = 1
    else:
        n_lo = -(-seconds // clip_max)  # ceil
        n_lo = int(n_lo)
        n_hi = int(seconds // clip_min)
        if n_hi >= max(1, n_lo):
            want = max(1, round(seconds / clip_target))
            n = min(max(want, n_lo), n_hi)
        else:
            best_n, best_err = 1, float("inf")
            for cand in range(1, 6):
                seg = seconds / cand
                if seg < clip_min:
                    err = clip_min - seg
                elif seg > clip_max:
                    err = seg - clip_max
                else:
                    err = 0.0
                if err < best_err:
                    best_err, best_n = err, cand
            n = best_n
    base = slot_frames // n
    rem = slot_frames % n
    return [base + (1 if i < rem else 0) for i in range(n)]


def item_text(meta: dict) -> str:
    return " ".join(
        [meta.get("title") or "", meta.get("description") or "",
         meta.get("keywords") or ""]
    ).lower()


def is_excluded(meta: dict, cfg: Config, blocklist: set[str],
                id_re: re.Pattern | None = None,
                media_type: str | None = None,
                image_re: list[re.Pattern] | None = None) -> bool:
    nid = meta.get("nasa_id") or ""
    if nid in blocklist:
        return True
    if id_re and id_re.match(nid):
        return True
    text = item_text(meta)
    if any(p in text for p in cfg.visuals.exclude_patterns):
        return True
    if media_type == "image" and image_re:
        if any(r.search(text) for r in image_re):
            return True
    return False


def _image_pattern_res(cfg: Config) -> list[re.Pattern]:
    return [
        re.compile(r"\b" + re.escape(p) + r"\b", re.IGNORECASE)
        for p in cfg.visuals.image_exclude_patterns
    ]


def is_preferred(meta: dict, cfg: Config) -> bool:
    text = item_text(meta)
    return any(p in text for p in cfg.visuals.prefer_patterns)


def filter_candidates(items: list[tuple[dict, str]], cfg: Config,
                      blocklist: set[str]) -> list[dict]:
    """items: [(search_item, media_type)] -> kept candidates with meta."""
    id_re = re.compile(cfg.visuals.exclude_id_regex) if cfg.visuals.exclude_id_regex else None
    image_re = _image_pattern_res(cfg)
    seen_ids: set[str] = set()
    out = []
    for item, mtype in items:
        meta = nasa.item_meta(item)
        if not meta["nasa_id"] or meta["nasa_id"] in seen_ids:
            continue
        if is_excluded(meta, cfg, blocklist, id_re, mtype, image_re):
            continue
        seen_ids.add(meta["nasa_id"])
        out.append({"item": item, "meta": meta, "media_type": mtype,
                    "preferred": is_preferred(meta, cfg)})
    return out


def rank_candidates(cands: list[dict], visual_media: str = "auto") -> list[dict]:
    """Videos before images in 'auto'; preferred first; no-caption first;
    then API order (stable)."""
    type_order = {"video": 0, "image": 1}
    if visual_media == "video":
        cands = [c for c in cands if c["media_type"] == "video"]
    elif visual_media == "image":
        cands = [c for c in cands if c["media_type"] == "image"]
    return sorted(
        cands,
        key=lambda c: (
            type_order[c["media_type"]] if visual_media == "auto" else 0,
            0 if c.get("preferred") else 1,
            1 if c.get("has_captions") else 0,
        ),
    )


def order_candidates(pins: list[dict], cands: list[dict],
                     blocklist: set[str]) -> tuple[list[dict], list[dict]]:
    """Pins first (given order), then query candidates minus pin ids.
    Returns (ordered, blocked_pins)."""
    pin_ids = {p["meta"]["nasa_id"] for p in pins}
    ok = [p for p in pins if p["meta"]["nasa_id"] not in blocklist]
    blocked = [p for p in pins if p["meta"]["nasa_id"] in blocklist]
    rest = [c for c in cands if c["meta"]["nasa_id"] not in pin_ids]
    return ok + rest, blocked


# ---------- visual_clips: explicit SVS footage ----------

def flat_fov(fov_long: float, w: int, h: int) -> tuple[float, float]:
    """(h_fov, v_fov) degrees; fov_long applies to the longer output side."""
    if w >= h:
        vf = math.degrees(2 * math.atan(
            math.tan(math.radians(fov_long) / 2) * h / w))
        return (round(fov_long, 2), round(vf, 2))
    hf = math.degrees(2 * math.atan(
        math.tan(math.radians(fov_long) / 2) * w / h))
    return (round(hf, 2), round(fov_long, 2))


def parse_svs_id(url: str) -> str:
    """SVS page id from the file url's parent dir: a014576 -> 14576."""
    parts = url.split("?")[0].rstrip("/").split("/")
    parent = parts[-2] if len(parts) >= 2 else ""
    m = re.fullmatch(r"a(\d+)", parent)
    return str(int(m.group(1))) if m else parent


def place_explicit(needed: int,
                   clips: list[dict]) -> tuple[dict[int, dict], list[dict]]:
    """{0-based position: clip} plus clips whose seg exceeds `needed`."""
    placed: dict[int, dict] = {}
    extra: list[dict] = []
    for c in clips:
        pos = c["seg"] - 1
        if 0 <= pos < needed:
            placed[pos] = c
        else:
            extra.append(c)
    return placed, extra


def direct_vf(clip: dict, size: tuple[int, int], fps: int) -> str:
    W, H = size
    speed = clip.get("speed", 1.0)
    prefix = f"setpts=PTS/{speed:g}," if speed != 1 else ""
    if clip.get("projection", "flat") == "equirect":
        hf, vf = flat_fov(clip.get("fov", 100), W, H)
        return (prefix +
                f"v360=input=equirect:output=flat:h_fov={hf:g}:v_fov={vf:g}"
                f":yaw={clip.get('yaw', 0):g}:pitch={clip.get('pitch', 0):g}"
                f":w={W}:h={H}:interp=cubic,setsar=1,fps={fps}")
    focus_x = clip.get("focus_x", 0.5)
    crop = f"crop={W}:{H}" if focus_x == 0.5 else (
        f"crop={W}:{H}:(iw-{W})*{focus_x:g}:(ih-{H})/2")
    return (prefix +
            f"scale={W}:{H}:force_original_aspect_ratio=increase,"
            f"{crop},setsar=1,fps={fps}")


# ---------- download / probe / offsets ----------

def _resolve_pin(nasa_id: str, cfg: Config, rejected: list[dict],
                 scene_idx: int, cache_root: Path) -> dict | None:
    """Resolve a pinned nasa_id via search-by-id into a candidate dict."""
    try:
        items = nasa.search_by_id(nasa_id, cache_root)
    except Exception as e:
        rejected.append({"nasa_id": nasa_id, "title": "", "scene": scene_idx,
                         "reason": f"pin không đọc được: {e}"})
        return None
    if not items:
        rejected.append({"nasa_id": nasa_id, "title": "", "scene": scene_idx,
                         "reason": "pin không tìm thấy trên NASA"})
        return None
    item = items[0]
    meta = nasa.item_meta(item)
    mtype = ((item.get("data") or [{}])[0].get("media_type") or "").lower()
    if mtype not in ("video", "image"):
        rejected.append({"nasa_id": nasa_id, "title": meta["title"],
                         "scene": scene_idx,
                         "reason": f"pin không phải video/image ({mtype})"})
        return None
    return {"item": item, "meta": meta, "media_type": mtype,
            "preferred": False, "pinned": True}


class _Source:
    def __init__(self, cand, asset_url, local: Path, duration=0.0, height=0):
        self.nasa_id = cand["meta"]["nasa_id"]
        self.meta = cand["meta"]
        self.media_type = cand["media_type"]
        self.asset_url = asset_url
        self.local = local
        self.duration = duration
        self.height = height
        self.used_ranges: list[tuple[float, float]] = []


def _prepare_source(cand: dict, cfg: Config, rejected: list[dict],
                    cache_root: Path) -> _Source | None:
    meta = cand["meta"]
    try:
        urls = nasa.collection_assets(cand["item"], cache_root)
    except Exception as e:
        rejected.append({"nasa_id": meta["nasa_id"], "title": meta["title"],
                         "reason": f"không đọc được collection: {e}"})
        return None
    cand["has_captions"] = nasa.has_captions(urls)
    adir = cache_root / "assets" / meta["nasa_id"]

    if cand["media_type"] == "video":
        picked = nasa.pick_video_asset(urls, cfg.visuals.large_max_mb,
                                       cfg.visuals.medium_max_mb)
        if not picked:
            rejected.append({"nasa_id": meta["nasa_id"], "title": meta["title"],
                             "reason": "không có bản video nào đủ nhỏ"})
            return None
        url, _size = picked
        local = adir / Path(url.split("?")[0]).name
        try:
            nasa.download(url, local)
        except Exception as e:
            rejected.append({"nasa_id": meta["nasa_id"], "title": meta["title"],
                             "reason": f"tải thất bại: {e}"})
            return None
        vs = ff.video_stream_info(cfg, local)
        if not vs:
            rejected.append({"nasa_id": meta["nasa_id"], "title": meta["title"],
                             "reason": "không có video stream"})
            return None
        duration = float(vs.get("duration") or ff.probe_duration(cfg, local))
        height = int(vs.get("height") or 0)
        if duration < cfg.visuals.min_source_seconds:
            rejected.append({"nasa_id": meta["nasa_id"], "title": meta["title"],
                             "reason": f"video quá ngắn ({duration:.1f}s)"})
            return None
        if height < 360:
            rejected.append({"nasa_id": meta["nasa_id"], "title": meta["title"],
                             "reason": f"độ phân giải thấp ({height}p)"})
            return None
        return _Source(cand, url, local, duration=duration, height=height)

    picked = nasa.pick_image_asset(urls, cfg.visuals.image_max_mb)
    if not picked:
        rejected.append({"nasa_id": meta["nasa_id"], "title": meta["title"],
                         "reason": "không có bản ảnh nào đủ nhỏ"})
        return None
    url, _size = picked
    local = adir / Path(url.split("?")[0]).name
    try:
        nasa.download(url, local)
    except Exception as e:
        rejected.append({"nasa_id": meta["nasa_id"], "title": meta["title"],
                         "reason": f"tải thất bại: {e}"})
        return None
    return _Source(cand, url, local)


def _prepare_direct(cfg: Config, clip: dict, frames: int,
                    scene_idx: int) -> Path:
    """Fetch the SVS file into cache/svs/<id>/ and check its duration."""
    url = clip["url"]
    local = (paths.svs_cache() / parse_svs_id(url)
             / Path(url.split("?")[0]).name)
    if not (local.exists() and local.stat().st_size > 0):
        try:
            nasa.download(url, local)
        except Exception as e:
            raise ff.FFError(
                f"cảnh {scene_idx} đoạn {clip['seg']}: "
                f"tải {url} thất bại: {e}")
    vs = ff.video_stream_info(cfg, local)
    duration = (float(vs["duration"]) if vs and vs.get("duration")
                else ff.probe_duration(cfg, local))
    speed = clip.get("speed", 1.0)
    need_end = clip["start"] + frames / cfg.video.fps * speed
    if need_end > duration + 0.05:
        raise ff.FFError(
            f"cảnh {scene_idx} đoạn {clip['seg']}: {url} cần tới "
            f"{need_end:.2f}s nhưng nguồn chỉ dài {duration:.2f}s")
    return local


def _ranges_overlap(a0, a1, b0, b1) -> bool:
    return a0 < b1 and b0 < a1


def _pick_offset(src: _Source, seg_len: float, cfg: Config,
                 seed: str) -> float | None:
    L = src.duration
    lo = cfg.visuals.skip_head_frac * L
    hi = (1.0 - cfg.visuals.skip_tail_frac) * L - seg_len
    if hi <= lo:
        return None
    rng = random.Random(seed)
    for _ in range(24):
        start = rng.uniform(lo, hi)
        end = start + seg_len
        if any(_ranges_overlap(start, end, u0, u1) for u0, u1 in src.used_ranges):
            continue
        return start
    return None


# ---------- cutting ----------

def _cut_video_clip(cfg: Config, src_path: Path, start: float, frames: int,
                    size: tuple[int, int], out: Path) -> None:
    W, H = size
    ff.ffmpeg(cfg, [
        "-ss", f"{start:.4f}", "-i", str(src_path), "-an",
        "-vf", f"scale={W}:{H}:force_original_aspect_ratio=increase,"
               f"crop={W}:{H},setsar=1,fps={cfg.video.fps}",
        "-frames:v", str(frames),
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "16",
        "-pix_fmt", "yuv420p", str(out),
    ])


def _cut_direct_clip(cfg: Config, src_path: Path, clip: dict, frames: int,
                     size: tuple[int, int], out: Path) -> None:
    ff.ffmpeg(cfg, [
        "-ss", f"{clip['start']:.4f}", "-i", str(src_path), "-an",
        "-vf", direct_vf(clip, size, cfg.video.fps),
        "-frames:v", str(frames),
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "16",
        "-pix_fmt", "yuv420p", str(out),
    ])


def _cut_image_clip(cfg: Config, img_path: Path, frames: int,
                    size: tuple[int, int], out: Path, variant: int) -> None:
    """variant picks zoom direction + drift axis deterministically."""
    W, H = size
    fps = cfg.video.fps
    z = cfg.visuals.image_zoom
    span = max(frames - 1, 1)
    zoom_out = (variant % 2) == 1
    if zoom_out:
        zexpr = f"1+{z}*(1-on/{span})"
    else:
        zexpr = f"1+{z}*on/{span}"
    # pan within the pannable margin (~9% of frame at zoom=1+z); <=4% drift
    drift = variant % 4
    xexpr = "(iw-iw/zoom)/2"
    yexpr = "(ih-ih/zoom)/2"
    if drift == 0:
        xexpr = f"(iw-iw/zoom)*(0.3+0.4*on/{span})"
    elif drift == 1:
        xexpr = f"(iw-iw/zoom)*(0.7-0.4*on/{span})"
    elif drift == 2:
        yexpr = f"(ih-ih/zoom)*(0.3+0.4*on/{span})"
    elif drift == 3:
        yexpr = f"(ih-ih/zoom)*(0.7-0.4*on/{span})"
    vf = (
        "crop=iw*0.92:ih*0.92,"  # trim scan borders / frame edges
        f"scale={2*W}:{2*H}:force_original_aspect_ratio=increase,"
        f"crop={2*W}:{2*H},"
        f"zoompan=z='{zexpr}':x='{xexpr}':y='{yexpr}'"
        f":d={frames}:s={W}x{H}:fps={fps},setsar=1"
    )
    ff.ffmpeg(cfg, [
        "-i", str(img_path),
        "-vf", vf,
        "-frames:v", str(frames),
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "16",
        "-pix_fmt", "yuv420p", str(out),
    ])


# ---------- clip manifest / plan ----------

def clip_signature(seg: dict, src: "_Source | None", variant: int | None) -> dict:
    if seg.get("direct"):
        clip = seg["_clip"]
        return {
            "nasa_id": seg["nasa_id"],
            "asset_url": seg["asset_url"],
            "start": seg["start"],
            "frames": seg["frames"],
            "media_type": "video",
            "variant": variant,
            "fx": 2,
            "direct": True,
            "speed": clip.get("speed", 1.0),
            "projection": clip.get("projection", "flat"),
            "fov": clip.get("fov", 100),
            "yaw": clip.get("yaw", 0),
            "pitch": clip.get("pitch", 0),
            "focus_x": clip.get("focus_x", 0.5),
        }
    return {
        "nasa_id": src.nasa_id,
        "asset_url": src.asset_url,
        "start": seg.get("start", 0.0),
        "frames": seg["frames"],
        "media_type": src.media_type,
        "variant": variant,
        "fx": 2,  # bump when the cutting filters change, to force a recut
    }


def clip_needs_cut(manifest: dict, name: str, sig: dict,
                   exists: bool) -> bool:
    """Recut unless the file exists AND its manifest signature matches."""
    return not exists or manifest.get(name) != sig


def _seg_record(seg_i: int, seg_frames: list[int], src: "_Source",
                start: float, reused: bool, pinned: bool = False) -> dict:
    seg = {"frames": seg_frames[seg_i], "nasa_id": src.nasa_id,
           "media_type": src.media_type, "asset_url": src.asset_url,
           "title": src.meta["title"], "start": round(start, 3),
           "center": src.meta.get("center", ""),
           "creator": src.meta.get("creator", ""), "_src": src}
    if reused:
        seg["reused"] = True
    if pinned:
        seg["pinned"] = True
    return seg


def _direct_record(clip: dict, frames: int) -> dict:
    seg = {"frames": frames, "nasa_id": "svs-" + parse_svs_id(clip["url"]),
           "media_type": "video", "asset_url": clip["url"],
           "title": clip["title"], "start": clip["start"],
           "center": "GSFC", "creator": clip["credit"],
           "pinned": True, "direct": True,
           "page_url": clip["page_url"], "speed": clip.get("speed", 1.0),
           "projection": clip.get("projection", "flat"), "_clip": clip}
    if seg["projection"] == "equirect":
        seg["fov"] = clip.get("fov", 100)
        seg["yaw"] = clip.get("yaw", 0)
        seg["pitch"] = clip.get("pitch", 0)
    if "focus_x" in clip:
        seg["focus_x"] = clip["focus_x"]
    return seg


# ---------- main entry ----------

def build_visuals(slug: str, script: dict, timeline: dict, cfg: Config,
                  log=print) -> dict:
    vdir = paths.video_dir(slug)
    cache_root = paths.nasa_cache()
    blocklist = nasa.load_blocklist()
    fps = timeline["fps"]
    rejected: list[dict] = []
    missing: list[int] = []
    out_scenes: list[dict] = []
    sources_by_id: dict[str, _Source] = {}
    used_order: list[str] = []          # nasa_ids in order of first use
    dropped_ids: set[str] = set()       # rejected for this whole video
    plan: list[tuple[str, dict, _Source]] = []  # (clip_name, seg, src)

    all_pins = {pid for sc in script["scenes"]
                for pid in sc.get("visual_ids") or []}
    for scene, slot in zip(script["scenes"], timeline["scenes"]):
        idx = slot["index"]
        slot_frames = slot["slot_frames"]
        seg_frames = plan_segments(
            slot_frames, fps, cfg.video.clip_min, cfg.video.clip_max,
            cfg.video.clip_target,
        )
        needed = len(seg_frames)
        segments: list[dict | None] = [None] * needed

        # explicit SVS clips occupy their seg positions first
        placed, overflow = place_explicit(needed,
                                          scene.get("visual_clips") or [])
        for c in overflow:
            rejected.append({
                "nasa_id": "svs-" + parse_svs_id(c["url"]),
                "title": c.get("title", ""), "scene": idx,
                "url": c["url"],
                "reason": "visual_clips: seg vượt quá số đoạn của cảnh"})
        for pos, clip in placed.items():
            dseg = _direct_record(clip, seg_frames[pos])
            dseg["_local"] = _prepare_direct(cfg, clip, seg_frames[pos], idx)
            segments[pos] = dseg
        free = [i for i in range(needed) if segments[i] is None]
        fi = 0
        local_ids: list[str] = []
        pin_ids: set[str] = set()
        ordered: list[dict] = []
        strict = scene.get("strict_visual_ids") is True

        if free and not strict:
            media_pref = scene.get("visual_media", "auto")
            raw_items: list[tuple[dict, str]] = []
            for alt in scene["visual_query"].split("|"):
                alt = alt.strip()
                if not alt:
                    continue
                if media_pref != "image":
                    for it in nasa.search_items(alt, "video",
                                                cfg.visuals.search_page_size,
                                                cache_root):
                        raw_items.append((it, "video"))
                if media_pref != "video":
                    for it in nasa.search_items(alt, "image",
                                                cfg.visuals.search_page_size,
                                                cache_root):
                        raw_items.append((it, "image"))
            cands = filter_candidates(raw_items, cfg, blocklist)
            # rank order without caption info first
            meta_ranked = rank_candidates(cands, "auto")
            # resolve captions only for the bounded head pool, re-rank it;
            # the tail keeps metadata rank order
            pool_n = min(len(meta_ranked), max(3 * len(seg_frames), 8))
            pool = meta_ranked[:pool_n]
            for cand in pool:
                try:
                    urls = nasa.collection_assets(cand["item"], cache_root)
                    cand["has_captions"] = nasa.has_captions(urls)
                except Exception:
                    cand["has_captions"] = False
            ordered = rank_candidates(pool, "auto") + meta_ranked[pool_n:]

            # pinned nasa_ids come first, in the given order
            pins: list[dict] = []
            for pid in (scene.get("visual_ids") or []):
                pc = _resolve_pin(pid.strip(), cfg, rejected, idx, cache_root)
                if pc:
                    pins.append(pc)
            pin_ids = {p["meta"]["nasa_id"] for p in pins}
            ordered, blocked = order_candidates(pins, ordered, blocklist)
            for p in blocked:
                rejected.append({"nasa_id": p["meta"]["nasa_id"],
                                 "title": p["meta"]["title"], "scene": idx,
                                 "reason": "pin nằm trong blocklist"})

        def luma_min(src: _Source) -> float:
            pinned_image = src.nasa_id in all_pins and src.media_type == "image"
            return 0.0 if pinned_image else cfg.visuals.min_luma

        def face_on(src: _Source) -> bool:
            return cfg.visuals.face_check and src.nasa_id not in all_pins

        def try_source_for(seg_i: int, src: _Source) -> dict | None:
            seg_len = seg_frames[seg_i] / fps
            if src.media_type == "image":
                reason = framecheck.check_image(
                    src.local, luma_min(src), face_on(src),
                    cfg.visuals.image_min_side, cfg.visuals.image_min_aspect,
                    cfg.visuals.image_max_aspect)
                if reason:
                    rejected.append({"nasa_id": src.nasa_id,
                                     "title": src.meta["title"],
                                     "scene": idx, "reason": reason})
                    dropped_ids.add(src.nasa_id)
                    return None
                return {"start": 0.0}
            for attempt in range(3):
                start = _pick_offset(
                    src, seg_len, cfg,
                    f"{slug}:{idx}:{seg_i}:{attempt}:{src.nasa_id}")
                if start is None:
                    break
                reason = framecheck.check_video_segment(
                    src.local, start, seg_len, luma_min(src),
                    face_on(src))
                if reason is None:
                    src.used_ranges.append((start, start + seg_len))
                    return {"start": start}
            rejected.append({"nasa_id": src.nasa_id, "title": src.meta["title"],
                             "scene": idx, "reason": "framecheck thất bại"})
            dropped_ids.add(src.nasa_id)
            return None

        # strict_visual_ids: chỉ dùng đúng các mã đã ghim — không tìm
        # kiếm theo query, không mượn nguồn cảnh khác; hết phương án -> lỗi
        if free and strict:
            pin_cands: list[dict] = []
            seen_pid: set[str] = set()
            for pid in (scene.get("visual_ids") or []):
                pid = pid.strip()
                if not pid or pid in seen_pid:
                    continue
                seen_pid.add(pid)
                pc = _resolve_pin(pid, cfg, rejected, idx, cache_root)
                if pc is None:
                    continue
                nid = pc["meta"]["nasa_id"]
                if nid != pid:
                    rejected.append({"nasa_id": nid,
                                     "title": pc["meta"]["title"],
                                     "scene": idx,
                                     "reason": "pin trả về id khác yêu cầu"})
                    continue
                if nid in blocklist:
                    rejected.append({"nasa_id": nid,
                                     "title": pc["meta"]["title"],
                                     "scene": idx,
                                     "reason": "pin nằm trong blocklist"})
                    continue
                pin_cands.append(pc)
            pin_ids = {pc["meta"]["nasa_id"] for pc in pin_cands}

            def strict_source(cand: dict) -> _Source | None:
                nid = cand["meta"]["nasa_id"]
                if nid in sources_by_id:
                    return sources_by_id[nid]
                src = _prepare_source(cand, cfg, rejected, cache_root)
                if src is not None:
                    sources_by_id[nid] = src
                return src

            for k, seg_i in enumerate(free):
                seg = None
                src_used = None
                for pc in pin_cands[k:] + pin_cands[:k]:
                    src = strict_source(pc)
                    if src is None:
                        continue
                    seg = try_source_for(seg_i, src)
                    if seg is not None:
                        src_used = src
                        break
                if seg is None:
                    ids = (", ".join(p["meta"]["nasa_id"] for p in pin_cands)
                           or "không có mã hợp lệ")
                    raise ff.FFError(
                        f"Cảnh {idx}: không dùng được hình đã chọn: "
                        f"đoạn {seg_i + 1} hết phương án ({ids})")
                nid = src_used.nasa_id
                already = nid in used_order
                if not already:
                    used_order.append(nid)
                if nid not in local_ids:
                    local_ids.append(nid)
                segments[seg_i] = _seg_record(
                    seg_i, seg_frames, src_used, seg["start"],
                    reused=already, pinned=True)
            fi = len(free)

        # (a) sources never used in this video, lazy in rank order
        for cand in ordered:
            if fi >= len(free):
                break
            nid = cand["meta"]["nasa_id"]
            if nid in dropped_ids or nid in sources_by_id:
                continue
            src = _prepare_source(cand, cfg, rejected, cache_root)
            if src is None:
                dropped_ids.add(nid)
                continue
            sources_by_id[nid] = src
            used_order.append(nid)
            seg_i = free[fi]
            seg = try_source_for(seg_i, src)
            if seg is None:
                continue
            segments[seg_i] = _seg_record(seg_i, seg_frames, src,
                                          seg["start"], reused=False,
                                          pinned=src.nasa_id in pin_ids)
            local_ids.append(nid)
            fi += 1

        # (b) video sources already used in this video — other scenes
        # first, then this scene's own — at new non-overlapping offsets
        if fi < len(free):
            reuse_list = (
                [sources_by_id[n] for n in used_order
                 if n not in local_ids and n not in dropped_ids
                 and sources_by_id[n].media_type == "video"]
                + [sources_by_id[n] for n in local_ids
                   if n not in dropped_ids
                   and sources_by_id[n].media_type == "video"])
            while fi < len(free) and reuse_list:
                progressed = False
                for src in list(reuse_list):
                    if fi >= len(free):
                        break
                    seg_i = free[fi]
                    seg = try_source_for(seg_i, src)
                    if seg is None:
                        reuse_list.remove(src)
                        continue
                    segments[seg_i] = _seg_record(
                        seg_i, seg_frames, src, seg["start"], reused=True,
                        pinned=src.nasa_id in pin_ids)
                    if src.nasa_id not in local_ids:
                        local_ids.append(src.nasa_id)
                    fi += 1
                    progressed = True
                if not progressed:
                    break

        # (c) last resort: an image already used in another scene
        if fi < len(free):
            other_imgs = [sources_by_id[n] for n in used_order
                          if n not in local_ids and n not in dropped_ids
                          and sources_by_id[n].media_type == "image"]
            for src in other_imgs:
                if fi >= len(free):
                    break
                seg_i = free[fi]
                segments[seg_i] = _seg_record(
                    seg_i, seg_frames, src, 0.0, reused=True,
                    pinned=src.nasa_id in pin_ids)
                fi += 1

        if fi < len(free):
            missing.append(idx)
            log(f"  cảnh {idx}: THIẾU nguồn hình "
                f"({needed - (len(free) - fi)}/{needed} đoạn)")
        else:
            log(f"  cảnh {idx}: {needed} đoạn hình OK")

        for k, seg in enumerate(segments):
            if seg is None:
                continue
            name = f"s{idx:02d}_c{k + 1:02d}.mp4"
            seg["clip"] = name
            plan.append((name, seg, seg.get("_src")))
        out_scenes.append({"index": idx, "slot_frames": slot_frames,
                           "segments": [s for s in segments
                                        if s is not None]})

    # variant per image clip, in plan order (deterministic)
    img_n = 0
    sigs: dict[str, dict] = {}
    for name, seg, src in plan:
        variant = None
        if seg["media_type"] == "image":
            variant = img_n
            img_n += 1
        seg["_variant"] = variant
        sigs[name] = clip_signature(seg, src, variant)

    # delete clips no longer in the plan (both formats)
    planned_names = set(sigs)
    for fmt in ("doc", "ngang"):
        cdir = vdir / "clips" / fmt
        cdir.mkdir(parents=True, exist_ok=True)
        for f in cdir.glob("s*_c*.mp4"):
            if f.name not in planned_names:
                f.unlink()

    manifest_path = vdir / "clips" / "manifest.json"
    old_manifest: dict = {}
    if manifest_path.exists():
        try:
            old_manifest = json.loads(manifest_path.read_text("utf-8"))
        except json.JSONDecodeError:
            old_manifest = {}

    recut = 0
    for name, seg, src in plan:
        sig = sigs[name]
        for fmt, size in (("doc", cfg.video.doc), ("ngang", cfg.video.ngang)):
            out = vdir / "clips" / fmt / name
            exists = out.exists() and out.stat().st_size > 0
            if exists and not clip_needs_cut(old_manifest, name, sig, True):
                continue
            if seg.get("direct"):
                _cut_direct_clip(cfg, seg["_local"], seg["_clip"],
                                 seg["frames"], size, out)
            elif seg["media_type"] == "video":
                _cut_video_clip(cfg, src.local, seg["start"], seg["frames"],
                                size, out)
            else:
                _cut_image_clip(cfg, src.local, seg["frames"], size, out,
                                seg["_variant"] or 0)
            recut += 1
            got = ff.count_frames(cfg, out)
            if got != seg["frames"]:
                out.unlink(missing_ok=True)
                raise ff.FFError(
                    f"Clip {name} ({fmt}) có {got} frame, cần {seg['frames']}"
                )
    manifest_path.write_text(json.dumps(sigs, indent=1), encoding="utf-8")
    log(f"  clips: {len(plan)} đoạn, cắt lại {recut}")

    for seg in (s for sc in out_scenes for s in sc["segments"]):
        seg.pop("_src", None)
        seg.pop("_variant", None)
        seg.pop("_local", None)
        seg.pop("_clip", None)

    visuals = {"scenes": out_scenes, "rejected": rejected,
               "missing_scenes": missing}
    (vdir / "visuals.json").write_text(
        json.dumps(visuals, ensure_ascii=False, indent=2), encoding="utf-8")

    _write_credits(slug, script, cfg, visuals)
    for fmt in ("doc", "ngang"):
        _concat_base(cfg, vdir, fmt, visuals, timeline)
    return visuals


def music_credit(cfg: Config, slug: str) -> dict | None:
    """Credit for the track assigned to this video, or None if it is not on disk."""
    track = cfg.music_track_for(slug)
    if not track or not (paths.music_dir() / track.file).is_file():
        return None
    if track.source == "user":
        return {
            "title": track.title,
            "artist": track.artist or "do người dùng cung cấp",
            "site": None,
            "license": None,
            "license_url": None,
            "file": track.file,
        }
    return {
        "title": track.title,
        "artist": "Kevin MacLeod",
        "site": "incompetech.com",
        "license": "CC BY 4.0",
        "license_url": "http://creativecommons.org/licenses/by/4.0/",
        "file": track.file,
    }


def refresh_credits_music(slug: str, cfg: Config) -> None:
    """Keep credits.json in step with the music the render step really used."""
    path = paths.video_dir(slug) / "credits.json"
    credits = json.loads(path.read_text(encoding="utf-8"))
    credits["music"] = music_credit(cfg, slug)
    path.write_text(json.dumps(credits, ensure_ascii=False, indent=2),
                    encoding="utf-8")


def _write_credits(slug: str, script: dict, cfg: Config, visuals: dict) -> None:
    vdir = paths.video_dir(slug)
    seen = set()
    vis_credits = []
    for scene in visuals["scenes"]:
        for seg in scene["segments"]:
            key = (scene["index"], seg["clip"])
            if key in seen:
                continue
            seen.add(key)
            vis_credits.append({
                "scene": scene["index"],
                "clip": seg["clip"],
                "nasa_id": seg["nasa_id"],
                "title": seg["title"],
                "media_type": seg["media_type"],
                "asset_url": seg["asset_url"],
                "page_url": seg.get("page_url")
                or f"https://images.nasa.gov/details/{seg['nasa_id']}",
                "center": seg.get("center", ""),
                "creator": seg.get("creator", ""),
            })
    credits = {
        "visuals": vis_credits,
        "music": music_credit(cfg, slug),
        "statement": "Video tạo bằng quy trình tự động có AI hỗ trợ",
    }
    (vdir / "credits.json").write_text(
        json.dumps(credits, ensure_ascii=False, indent=2), encoding="utf-8")


def _concat_base(cfg: Config, vdir: Path, fmt: str, visuals: dict,
                 timeline: dict) -> Path:
    cdir = vdir / "clips" / fmt
    names = [seg["clip"] for s in visuals["scenes"] for seg in s["segments"]]
    list_file = cdir / "list.txt"
    list_file.write_text("".join(f"file '{n}'\n" for n in names),
                         encoding="utf-8")
    out = vdir / f"base_{fmt}.mp4"
    ff.ffmpeg(cfg, ["-f", "concat", "-safe", "0", "-i",
                    f"clips/{fmt}/list.txt", "-c", "copy", out.name],
              cwd=vdir)
    got = ff.count_frames(cfg, out)
    want = timeline["total_frames"]
    if got != want:
        raise ff.FFError(f"base_{fmt}.mp4 có {got} frame, cần {want}")
    return out
