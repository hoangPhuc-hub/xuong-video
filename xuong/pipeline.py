"""Step orchestration: state.json + timing.json, skip-if-fresh logic."""
from __future__ import annotations

import datetime
import hashlib
import json
import time
from pathlib import Path

from . import audio as audio_mod
from . import contact as contact_mod
from . import music as music_mod
from . import paths, qa as qa_mod, render as render_mod
from . import subtitles as subs_mod
from . import tts as tts_mod
from . import visuals as visuals_mod
from .config import Config, for_video
from .schema import validate_script

STEPS = ["validate", "tts", "visuals", "subtitles", "render", "qa", "contact"]

_STEP_CFG = {
    "validate": [],
    "tts": ["tts", "video"],
    "visuals": ["visuals", "video"],
    "subtitles": ["subtitles", "video", "music"],
    "render": ["audio", "video", "music"],
    "qa": ["qa", "subtitles"],
    "contact": ["video"],
}

_STEP_OUTPUTS = {
    "validate": [],
    "tts": ["audio/timeline.json", "audio/voice.wav"],
    "visuals": ["visuals.json", "credits.json", "base_doc.mp4",
                "base_ngang.mp4"],
    "subtitles": ["subs_doc.ass", "subs_ngang.ass"],
    "render": ["audio/mix.wav", "audio/mix.json"],
    "qa": ["qa.json"],
    "contact": ["contact_doc.png", "contact_ngang.png", "endcard_doc.png",
                "endcard_ngang.png", "clips_sheet.png"],
}


def _now() -> str:
    return datetime.datetime.now().isoformat(timespec="seconds")


def _load_json(path: Path, default):
    if path.exists():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            pass
    return default


def _input_hash(slug: str, step: str, cfg: Config, prev_hash: str,
                vdir: Path) -> str:
    h = hashlib.sha256()
    script_file = vdir / "script.json"
    if script_file.exists():
        h.update(script_file.read_bytes())
    if step in ("qa",):
        fc = vdir / "factcheck.json"
        if fc.exists():
            h.update(fc.read_bytes())
    if step == "visuals":
        bl = paths.blocklist_file()
        if bl.exists():
            h.update(bl.read_bytes())
    sections = {s: cfg.raw.get(s) for s in _STEP_CFG[step]}
    h.update(json.dumps(sections, sort_keys=True, default=str).encode())
    if "music" in _STEP_CFG[step]:
        track = cfg.music_track_for(slug)
        if track is not None:
            mf = paths.music_dir() / track.file
            if mf.is_file() and not mf.is_symlink():
                h.update(mf.read_bytes())
    h.update(slug.encode())
    h.update(prev_hash.encode())
    return h.hexdigest()[:16]


def _outputs_exist(vdir: Path, step: str, slug: str) -> bool:
    outs = list(_STEP_OUTPUTS[step])
    if step == "render":
        outs += [f"out/{slug}_doc.mp4", f"out/{slug}_ngang.mp4"]
    return all((vdir / o).exists() for o in outs)


# ---------- step bodies ----------

def _load_script(vdir: Path) -> dict:
    return json.loads((vdir / "script.json").read_text(encoding="utf-8"))


def _load_timeline(vdir: Path) -> dict:
    return json.loads((vdir / "audio" / "timeline.json").read_text("utf-8"))


def _step_validate(slug, cfg, log):
    vdir = paths.video_dir(slug)
    script = _load_script(vdir)
    errors, warnings = validate_script(script)
    for w in warnings:
        log(f"  cảnh báo: {w}")
    if errors:
        raise RuntimeError("Kịch bản không hợp lệ:\n" +
                           "\n".join(f"  - {e}" for e in errors))


def _step_tts(slug, cfg, log):
    vdir = paths.video_dir(slug)
    tts_mod.synthesize_scenes(_load_script(vdir), vdir, cfg, log)


def _step_visuals(slug, cfg, log):
    vdir = paths.video_dir(slug)
    visuals_mod.build_visuals(slug, _load_script(vdir), _load_timeline(vdir),
                              cfg, log)


def _step_subtitles(slug, cfg, log):
    vdir = paths.video_dir(slug)
    info = subs_mod.build_subtitles(slug, _load_script(vdir),
                                    _load_timeline(vdir), cfg)
    log(f"  phụ đề: {info['captions']} caption, coverage {info['coverage']:.3f}")


def _step_render(slug, cfg, log):
    vdir = paths.video_dir(slug)
    timeline = _load_timeline(vdir)
    track = cfg.music_track_for(slug)
    music_file = None
    if track:
        music_file = music_mod.ensure_track(track)
        if music_file is None:
            log(f"  không tải được nhạc '{track.title}', làm không nhạc")
    audio_mod.build_mix(vdir, cfg, timeline["total_seconds"], music_file, log)
    visuals_mod.refresh_credits_music(slug, cfg)
    for fmt in ("doc", "ngang"):
        render_mod.render_format(slug, fmt, cfg, log)


def _step_qa(slug, cfg, log):
    qa_mod.run_qa(slug, cfg, log)


def _step_contact(slug, cfg, log):
    contact_mod.make_all(slug, cfg, log)


_STEP_FN = {
    "validate": _step_validate,
    "tts": _step_tts,
    "visuals": _step_visuals,
    "subtitles": _step_subtitles,
    "render": _step_render,
    "qa": _step_qa,
    "contact": _step_contact,
}


# ---------- runner ----------

def run_video(slug: str, cfg: Config, force: bool = False,
              from_step: str | None = None, only_step: str | None = None,
              log=print) -> bool:
    vdir = paths.video_dir(slug)
    if not (vdir / "script.json").exists():
        log(f"[{slug}] không có script.json — bỏ qua")
        return False
    cfg = for_video(cfg, vdir)
    state = _load_json(vdir / "state.json", {"steps": {}})
    timing = _load_json(vdir / "timing.json", {"steps": {}, "total_seconds": 0})
    state.setdefault("steps", {})
    timing.setdefault("steps", {})

    start_at = STEPS.index(from_step) if from_step else 0
    ok = True
    chain = ""
    t0_all = time.time()
    for i, step in enumerate(STEPS):
        st = state["steps"].get(step, {})
        ih = _input_hash(slug, step, cfg, chain, vdir)
        chain = ih
        skipped = False
        if only_step:
            skipped = step != only_step
        elif (i < start_at or (not force and st.get("done")
                               and st.get("input_hash") == ih
                               and _outputs_exist(vdir, step, slug))):
            skipped = True
        if skipped:
            timing["steps"].setdefault(step, {})
            timing["steps"][step]["skipped_last_run"] = True
            log(f"[{slug}] {step}: bỏ qua (đã xong)")
            continue
        t0 = time.time()
        try:
            log(f"[{slug}] {step}: đang chạy...")
            _STEP_FN[step](slug, cfg, log)
            secs = round(time.time() - t0, 2)
            state["steps"][step] = {
                "done": True, "input_hash": ih,
                "finished_at": _now(), "seconds": secs,
            }
            timing["steps"][step] = {"seconds": secs, "finished_at": _now(),
                                     "skipped_last_run": False}
            log(f"[{slug}] {step}: xong ({secs}s)")
        except Exception as e:
            secs = round(time.time() - t0, 2)
            state["steps"][step] = {
                "done": False, "input_hash": ih,
                "finished_at": _now(), "seconds": secs,
                "error": str(e)[:2000],
            }
            timing["steps"][step] = {"seconds": secs, "finished_at": _now(),
                                     "skipped_last_run": False}
            log(f"[{slug}] {step}: LỖI — {e}")
            ok = False
        # persist after every step so a crash keeps progress
        state["updated_at"] = _now()
        (vdir / "state.json").write_text(
            json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
        timing["total_seconds"] = round(
            sum(s.get("seconds", 0) for s in timing["steps"].values()), 2)
        timing["last_run_wall"] = round(time.time() - t0_all, 2)
        (vdir / "timing.json").write_text(
            json.dumps(timing, ensure_ascii=False, indent=2), encoding="utf-8")
        if not ok:
            break
    return ok


def run_batch(cfg: Config, force: bool = False, log=print) -> bool:
    slugs = paths.list_video_slugs()
    if not slugs:
        log("Không có video nào có script.json")
        return True
    all_ok = True
    for slug in slugs:
        try:
            ok = run_video(slug, cfg, force=force, log=log)
        except Exception as e:
            log(f"[{slug}] LỖI không mong đợi: {e}")
            ok = False
        all_ok = all_ok and ok
    return all_ok
