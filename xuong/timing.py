"""Timeline math — pure functions, everything quantized to frames."""
from __future__ import annotations


def distribute_words(text: str, start: float, end: float) -> list[dict]:
    """Distribute the words of `text` evenly over [start, end] by char count."""
    words = text.split()
    if not words:
        return []
    if end <= start:
        end = start + 0.01 * len(words)
    total_chars = sum(len(w) for w in words)
    span = end - start
    out = []
    cursor = start
    acc = 0
    for w in words:
        acc += len(w)
        w_end = start + span * acc / total_chars
        out.append({"text": w, "start": round(cursor, 4), "end": round(w_end, 4)})
        cursor = w_end
    out[-1]["end"] = round(end, 4)
    return out


def build_timeline(
    scenes: list[dict],
    fps: int,
    scene_gap: float,
    tail_pad: float,
) -> dict:
    """scenes: [{index, file, file_duration, method, words:[{text,start,end}]}].

    Returns the timeline dict written to audio/timeline.json.
    """
    out_scenes = []
    start_frame = 0
    methods: dict[str, int] = {}
    for s in scenes:
        file_duration = float(s["file_duration"])
        words = s.get("words") or []
        if words:
            last_end = max(w["end"] for w in words)
            eff = min(file_duration, last_end + tail_pad)
        else:
            eff = file_duration
        slot_frames = round((eff + scene_gap) * fps)
        offset = start_frame / fps
        gwords = [
            {
                "text": w["text"],
                "start": round(w["start"] + offset, 4),
                "end": round(w["end"] + offset, 4),
                "scene": s["index"],
            }
            for w in words
        ]
        method = s.get("method", "word_boundary")
        methods[method] = methods.get(method, 0) + 1
        out_scenes.append(
            {
                "index": s["index"],
                "file": s["file"],
                "file_duration": round(file_duration, 4),
                "eff": round(eff, 4),
                "start_frame": start_frame,
                "slot_frames": slot_frames,
                "method": method,
                "words": gwords,
            }
        )
        start_frame += slot_frames

    return {
        "fps": fps,
        "scene_gap": scene_gap,
        "tail_pad": tail_pad,
        "total_frames": start_frame,
        "total_seconds": round(start_frame / fps, 4),
        "methods": methods,
        "scenes": out_scenes,
    }


def all_words(timeline: dict) -> list[dict]:
    return [w for s in timeline["scenes"] for w in s["words"]]
