"""Validate script.json structure. Pure logic, no IO."""
from __future__ import annotations

import re
from typing import Any

_WORD_RE = re.compile(r"\S+")
_DIGIT_RE = re.compile(r"\d+")
_SENT_SPLIT = re.compile(r"[.!?…]+")
_WS_RE = re.compile(r"\s+")

MIN_SCENES = 10
MAX_SCENES = 16
MAX_SCENE_SENTENCES = 2
MAX_SCENE_WORDS = 45
TOTAL_WORDS_MIN = 200
TOTAL_WORDS_MAX = 380
WARN_WORDS_MIN = 250
WARN_WORDS_MAX = 330
WORDS_PER_SECOND = 4.3
VISUAL_MEDIA = {"auto", "video", "image"}
SVS_URL_RE = re.compile(
    r"^https://svs\.gsfc\.nasa\.gov/vis/[A-Za-z0-9_./-]+\.(mp4|mov|webm)$")


def _is_number(x: Any) -> bool:
    return isinstance(x, (int, float)) and not isinstance(x, bool)


def _word_count(text: str) -> int:
    return len(_WORD_RE.findall(text))


def _sentence_count(text: str) -> int:
    return len([p for p in _SENT_SPLIT.split(text) if p.strip()])


def _norm_ws(text: str) -> str:
    return _WS_RE.sub(" ", text).strip()


def _is_url(value: Any) -> bool:
    return isinstance(value, str) and bool(re.match(r"^https?://", value.strip()))


def _check_visual_clips(clips: Any, i: int, errors: list[str]) -> None:
    if not isinstance(clips, list):
        errors.append(f"Cảnh {i}: 'visual_clips' phải là danh sách đối tượng")
        return
    seen_segs: set[int] = set()
    for k, clip in enumerate(clips, start=1):
        p = f"Cảnh {i}: 'visual_clips' mục {k}:"
        if not isinstance(clip, dict):
            errors.append(f"{p} phải là đối tượng JSON")
            continue
        seg = clip.get("seg")
        if (not isinstance(seg, int) or isinstance(seg, bool)
                or seg < 1):
            errors.append(f"{p} 'seg' phải là số nguyên >= 1")
        elif seg in seen_segs:
            errors.append(f"{p} 'seg' {seg} bị trùng")
        else:
            seen_segs.add(seg)
        if not (isinstance(clip.get("url"), str)
                and SVS_URL_RE.match(clip["url"])):
            errors.append(
                f"{p} 'url' phải là https://svs.gsfc.nasa.gov/vis/..."
                " (.mp4/.mov/.webm)")
        start = clip.get("start")
        if not _is_number(start) or start < 0:
            errors.append(f"{p} 'start' phải là số >= 0")
        speed = clip.get("speed", 1.0)
        if not _is_number(speed) or not (0.25 <= speed <= 8):
            errors.append(f"{p} 'speed' phải là số từ 0.25 đến 8")
        if clip.get("projection", "flat") not in ("flat", "equirect"):
            errors.append(f"{p} 'projection' phải là 'flat' hoặc 'equirect'")
        fov = clip.get("fov", 100)
        if not _is_number(fov) or not (30 <= fov <= 150):
            errors.append(f"{p} 'fov' phải là số từ 30 đến 150")
        yaw = clip.get("yaw", 0)
        if not _is_number(yaw) or not (-180 <= yaw <= 180):
            errors.append(f"{p} 'yaw' phải là số từ -180 đến 180")
        pitch = clip.get("pitch", 0)
        if not _is_number(pitch) or not (-90 <= pitch <= 90):
            errors.append(f"{p} 'pitch' phải là số từ -90 đến 90")
        focus_x = clip.get("focus_x", 0.5)
        if not _is_number(focus_x) or not (0 <= focus_x <= 1):
            errors.append(f"{p} 'focus_x' phải là số từ 0 đến 1")
        for f in ("title", "credit"):
            if not isinstance(clip.get(f), str) or not clip[f].strip():
                errors.append(f"{p} '{f}' rỗng hoặc thiếu")
        pu = clip.get("page_url")
        if not (isinstance(pu, str)
                and pu.startswith("https://svs.gsfc.nasa.gov/")):
            errors.append(
                f"{p} 'page_url' phải bắt đầu bằng https://svs.gsfc.nasa.gov/")


def validate_script(data: Any) -> tuple[list[str], list[str]]:
    """Return (errors, warnings) with Vietnamese messages."""
    errors: list[str] = []
    warnings: list[str] = []

    if not isinstance(data, dict):
        return ["script.json phải là một đối tượng JSON"], []

    title = data.get("title")
    hook = data.get("hook")
    description = data.get("description")
    scenes = data.get("scenes")
    claims = data.get("claims")
    sources = data.get("sources")

    if not isinstance(title, str) or not title.strip():
        errors.append("Thiếu hoặc rỗng trường 'title'")
    if not isinstance(hook, str) or not hook.strip():
        errors.append("Thiếu hoặc rỗng trường 'hook'")
    else:
        if "?" not in hook:
            errors.append("Trường 'hook' phải chứa dấu '?'")
        if not re.search(r"\bbạn\b", hook, flags=re.IGNORECASE):
            errors.append("Trường 'hook' phải chứa từ 'bạn'")
    if not isinstance(description, str) or not description.strip():
        errors.append("Thiếu hoặc rỗng trường 'description'")

    if not isinstance(scenes, list) or not scenes:
        errors.append("Trường 'scenes' phải là danh sách không rỗng")
        scenes = []
    elif not (MIN_SCENES <= len(scenes) <= MAX_SCENES):
        errors.append(
            f"Số cảnh phải từ {MIN_SCENES} đến {MAX_SCENES}, hiện có {len(scenes)}"
        )

    total_words = 0
    narration_digits: list[str] = []
    for i, scene in enumerate(scenes, start=1):
        if not isinstance(scene, dict):
            errors.append(f"Cảnh {i}: không phải đối tượng JSON")
            continue
        narration = scene.get("narration")
        if not isinstance(narration, str) or not narration.strip():
            errors.append(f"Cảnh {i}: trường 'narration' rỗng hoặc thiếu")
            narration = ""
        else:
            n_sent = _sentence_count(narration)
            if n_sent > MAX_SCENE_SENTENCES:
                errors.append(
                    f"Cảnh {i}: 'narration' có {n_sent} câu, tối đa {MAX_SCENE_SENTENCES}"
                )
            n_words = _word_count(narration)
            if n_words > MAX_SCENE_WORDS:
                errors.append(
                    f"Cảnh {i}: 'narration' có {n_words} từ, tối đa {MAX_SCENE_WORDS}"
                )
            total_words += n_words
            narration_digits.extend(_DIGIT_RE.findall(narration))
            if i == 1 and isinstance(hook, str) and hook.strip():
                if not _norm_ws(narration).lower().startswith(_norm_ws(hook).lower()):
                    errors.append("Cảnh 1: 'narration' phải bắt đầu bằng 'hook'")

        vq = scene.get("visual_query")
        if not isinstance(vq, str) or not vq.strip():
            errors.append(f"Cảnh {i}: trường 'visual_query' rỗng hoặc thiếu")
        elif not vq.isascii():
            errors.append(f"Cảnh {i}: 'visual_query' phải là ký tự ASCII")
        else:
            alts = [a.strip() for a in vq.split("|")]
            if any(not a for a in alts):
                errors.append(f"Cảnh {i}: 'visual_query' có phương án rỗng (dấu '|')")

        kw = scene.get("keyword")
        if not isinstance(kw, str) or not kw.strip():
            errors.append(f"Cảnh {i}: trường 'keyword' rỗng hoặc thiếu")
        elif narration and kw.lower() not in narration.lower():
            errors.append(
                f"Cảnh {i}: 'keyword' '{kw}' không xuất hiện trong 'narration'"
            )

        vm = scene.get("visual_media", "auto")
        if vm not in VISUAL_MEDIA:
            errors.append(
                f"Cảnh {i}: 'visual_media' phải là một trong {sorted(VISUAL_MEDIA)}"
            )

        vids = scene.get("visual_ids")
        if vids is not None:
            if (not isinstance(vids, list)
                    or any(not isinstance(x, str) or not x.strip()
                           for x in vids)):
                errors.append(
                    f"Cảnh {i}: 'visual_ids' phải là danh sách nasa_id "
                    "(chuỗi không rỗng)"
                )
        if ("strict_visual_ids" in scene
                and (scene["strict_visual_ids"] is not True or not vids)):
            errors.append(
                f"Cảnh {i}: 'strict_visual_ids' chỉ hợp lệ khi là true "
                "và 'visual_ids' không rỗng"
            )

        vclips = scene.get("visual_clips")
        if vclips is not None:
            _check_visual_clips(vclips, i, errors)

    if not isinstance(claims, list) or not claims:
        errors.append("Trường 'claims' phải là danh sách không rỗng")
        claims = []
    claim_texts: list[str] = []
    for j, claim in enumerate(claims, start=1):
        if not isinstance(claim, dict):
            errors.append(f"Claim {j}: không phải đối tượng JSON")
            continue
        text = claim.get("text")
        surl = claim.get("source_url")
        if not isinstance(text, str) or not text.strip():
            errors.append(f"Claim {j}: trường 'text' rỗng hoặc thiếu")
        else:
            claim_texts.append(text)
        if not _is_url(surl):
            errors.append(f"Claim {j}: 'source_url' phải bắt đầu bằng http(s)")

    if not isinstance(sources, list) or not sources:
        errors.append("Trường 'sources' phải là danh sách URL không rỗng")
        sources = []
    else:
        for j, s in enumerate(sources, start=1):
            if not _is_url(s):
                errors.append(f"Nguồn {j}: không phải URL http(s)")

    source_set = {s.strip() for s in sources if isinstance(s, str)}
    for j, claim in enumerate(claims, start=1):
        if isinstance(claim, dict):
            surl = claim.get("source_url")
            if _is_url(surl) and surl.strip() not in source_set:
                errors.append(
                    f"Claim {j}: 'source_url' không nằm trong danh sách 'sources'"
                )

    if scenes and not (TOTAL_WORDS_MIN <= total_words <= TOTAL_WORDS_MAX):
        errors.append(
            f"Tổng số từ lời đọc là {total_words}, phải từ {TOTAL_WORDS_MIN} đến {TOTAL_WORDS_MAX}"
        )

    if scenes and not (WARN_WORDS_MIN <= total_words <= WARN_WORDS_MAX):
        est = total_words / WORDS_PER_SECOND
        warnings.append(
            f"Tổng số từ {total_words} nằm ngoài khoảng khuyến nghị {WARN_WORDS_MIN}-{WARN_WORDS_MAX} "
            f"(ước tính ~{est:.0f} giây đọc)"
        )

    if narration_digits and claim_texts:
        all_claim_text = " ".join(claim_texts)
        missing = sorted({d for d in narration_digits if d not in all_claim_text})
        for d in missing:
            warnings.append(
                f"Số '{d}' trong lời đọc không xuất hiện trong bất kỳ claim nào"
            )

    return errors, warnings
