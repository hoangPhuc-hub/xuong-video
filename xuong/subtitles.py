"""Caption chunking + ASS writer. Pure logic where possible."""
from __future__ import annotations

import re
from pathlib import Path

from .config import Config
from .timing import distribute_words

_PUNCT_RE = re.compile(r"[^\wÀ-ỹ]+", re.UNICODE)


def strip_word(text: str) -> str:
    return _PUNCT_RE.sub("", text).lower()


def mark_keywords(words: list[dict], scene_keywords: dict[int, str]) -> list[dict]:
    """Return a copy of words with a 'highlight' flag from scene keywords."""
    kw_sets = {
        idx: {strip_word(w) for w in kw.split() if strip_word(w)}
        for idx, kw in scene_keywords.items()
    }
    out = []
    for w in words:
        scene = w.get("scene")
        hl = strip_word(w["text"]) in kw_sets.get(scene, set())
        out.append({**w, "highlight": hl})
    return out


def split_multiword(words: list[dict]) -> list[dict]:
    """TTS may return one boundary for several tokens ("3 giờ"); split by chars."""
    out = []
    for w in words:
        if len(w["text"].split()) < 2:
            out.append(w)
            continue
        for part in distribute_words(w["text"], w["start"], w["end"]):
            out.append({**w, **part})
    return out


def chunk_words(words: list[dict], max_words: int = 2, max_chars: int = 12,
                break_gap: float = 0.10) -> list[dict]:
    """Group a global word list into captions of 1..max_words words."""
    captions: list[dict] = []
    for w in words:
        if captions:
            prev = captions[-1]
            gap = w["start"] - prev["words"][-1]["end"]
            combined = prev["text_raw"] + " " + w["text"]
            if (len(prev["words"]) < max_words
                    and gap <= break_gap
                    and len(combined) <= max_chars):
                prev["words"].append(w)
                prev["text_raw"] = combined
                prev["highlight"] = prev["highlight"] or bool(
                    w.get("highlight"))
                continue
        captions.append({
            "text_raw": w["text"],
            "words": [w],
            "highlight": bool(w.get("highlight")),
        })
    for i, cap in enumerate(captions):
        cap["text"] = cap.pop("text_raw").upper()
        cap["start"] = cap["words"][0]["start"]
        own_end = cap["words"][-1]["end"]
        if i + 1 < len(captions):
            nxt_start = captions[i + 1]["words"][0]["start"]
            if nxt_start - own_end < 0.30:
                cap["end"] = nxt_start
            else:
                cap["end"] = own_end + 0.10
        else:
            cap["end"] = own_end + 0.10
    return captions


def subtitle_coverage(words: list[dict], captions: list[dict]) -> float:
    """Share of total word duration lying inside caption intervals."""
    if not words:
        return 0.0
    iv = [(c["start"], c["end"]) for c in captions]
    total = 0.0
    covered = 0.0
    for w in words:
        d = max(0.0, w["end"] - w["start"])
        total += d
        for s, e in iv:
            ov = min(w["end"], e) - max(w["start"], s)
            if ov > 0:
                covered += min(ov, d)
                break
    return covered / total if total else 0.0


def coverage_bounds_ok(words: list[dict], captions: list[dict]) -> bool:
    if not words or not captions:
        return False
    return (captions[0]["start"] <= words[0]["start"] + 0.05
            and captions[-1]["end"] >= words[-1]["end"] - 0.05)


def _ass_time(t: float) -> str:
    if t < 0:
        t = 0.0
    cs = round(t * 100)
    h = cs // 360000
    m = (cs % 360000) // 6000
    s = (cs % 6000) // 100
    c = cs % 100
    return f"{h}:{m:02d}:{s:02d}.{c:02d}"


def _ass_safe(text: str) -> str:
    """Text for inside ASS Dialogue lines: no override braces/backslashes."""
    return text.replace("{", "(").replace("}", ")").replace("\\", "/")


def endcard_lines(track) -> str:
    if track is not None:
        from . import music as music_mod
        from .config import MusicTrack
        safe = MusicTrack(title=_ass_safe(track.title), file=track.file,
                          source=track.source,
                          artist=_ass_safe(track.artist))
        mid = music_mod.credit_line(safe)
    else:
        mid = "KHÔNG DÙNG NHẠC NỀN"
    return ("HÌNH ẢNH: NASA\\N"
            f"{mid}\\N"
            "\\N"
            "VIDEO TẠO BẰNG QUY TRÌNH TỰ ĐỘNG\\N"
            "CÓ AI HỖ TRỢ")


def write_ass(path: Path, captions: list[dict], size: tuple[int, int],
              cfg: Config, fmt: str, total_seconds: float,
              track) -> Path:
    W, H = size
    sc = cfg.subtitles
    base_size = sc.size_doc if fmt == "doc" else sc.size_ngang
    pos_y = sc.pos_y_doc if fmt == "doc" else sc.pos_y_ngang
    credit_size = 46 if fmt == "doc" else 44
    hl = sc.highlight_color
    if not hl.startswith("&H"):
        hl = "&H" + hl
    if not hl.endswith("&"):
        hl_color = hl + "&"
    else:
        hl_color = hl

    max_w = 0.9 * W

    def fs_for(text: str) -> int:
        n = max(len(text), 1)
        fit = int(max_w / (0.62 * n))
        return max(8, min(base_size, fit))

    header = (
        "[Script Info]\n"
        "ScriptType: v4.00+\n"
        f"PlayResX: {W}\n"
        f"PlayResY: {H}\n"
        "WrapStyle: 2\n"
        "ScaledBorderAndShadow: yes\n"
        "\n"
        "[V4+ Styles]\n"
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, "
        "OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, "
        "ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, "
        "Alignment, MarginL, MarginR, MarginV, Encoding\n"
        f"Style: Cap,{sc.font_name},{base_size},&H00FFFFFF,&H00FFFFFF,"
        f"&H00000000,&H00000000,-1,0,0,0,100,100,0,0,1,{sc.outline},"
        f"{sc.shadow},5,20,20,20,1\n"
        f"Style: Credit,{sc.font_name},{credit_size},&H00FFFFFF,&H00FFFFFF,"
        f"&H00000000,&H00000000,-1,0,0,0,100,100,0,0,1,3,0,5,20,20,20,1\n"
        "\n"
        "[Events]\n"
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, "
        "Effect, Text\n"
    )
    lines = [header]
    for cap in captions:
        fs = fs_for(cap["text"])
        ov = (f"{{\\pos({W // 2},{int(pos_y * H)})\\fs{fs}"
              f"\\fscx88\\fscy88\\t(0,70,\\fscx100\\fscy100)")
        if cap.get("highlight"):
            ov += f"\\c{hl_color}"
        ov += "}"
        lines.append(
            f"Dialogue: 0,{_ass_time(cap['start'])},{_ass_time(cap['end'])},"
            f"Cap,,0,0,0,,{ov}{cap['text']}\n"
        )
    end_s = cfg.video.end_card_seconds
    ec_text = endcard_lines(track)
    lines.append(
        f"Dialogue: 0,{_ass_time(total_seconds)},"
        f"{_ass_time(total_seconds + end_s)},Credit,,0,0,0,,"
        f"{{\\pos({W // 2},{H // 2})}}{ec_text}\n"
    )
    path.write_text("".join(lines), encoding="utf-8")
    return path


def build_subtitles(slug: str, script: dict, timeline: dict,
                    cfg: Config) -> dict:
    """Write subs_doc.ass and subs_ngang.ass; return coverage info."""
    from . import paths
    vdir = paths.video_dir(slug)
    words = split_multiword([w for s in timeline["scenes"] for w in s["words"]])
    kw = {i + 1: sc.get("keyword", "")
          for i, sc in enumerate(script["scenes"])}
    caps = chunk_words(mark_keywords(words, kw),
                       cfg.subtitles.max_words, cfg.subtitles.max_chars,
                       cfg.subtitles.break_gap)
    from . import music as music_mod
    track = cfg.music_track_for(slug)
    if track and not music_mod.ensure_track(track):
        track = None
    write_ass(vdir / "subs_doc.ass", caps, cfg.video.doc, cfg, "doc",
              timeline["total_seconds"], track)
    write_ass(vdir / "subs_ngang.ass", caps, cfg.video.ngang, cfg, "ngang",
              timeline["total_seconds"], track)
    return {
        "captions": len(caps),
        "coverage": subtitle_coverage(words, caps),
        "bounds_ok": coverage_bounds_ok(words, caps),
    }
