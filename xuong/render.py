"""Render final doc/ngang mp4s: base + tpad end card + ass subtitles + mix."""
from __future__ import annotations

from pathlib import Path

from . import ff, paths
from .config import Config


def render_format(slug: str, fmt: str, cfg: Config,
                  log=print) -> Path:
    vdir = paths.video_dir(slug)
    size = cfg.video.doc if fmt == "doc" else cfg.video.ngang
    end_s = cfg.video.end_card_seconds
    import json
    timeline = json.loads((vdir / "audio" / "timeline.json").read_text())
    out_frames = timeline["total_frames"] + round(end_s * cfg.video.fps)
    out_seconds = out_frames / cfg.video.fps
    out = vdir / "out" / f"{slug}_{fmt}.mp4"
    out.parent.mkdir(parents=True, exist_ok=True)
    fontsdir = paths.fonts_dir()
    vfilter = (
        f"tpad=stop_mode=add:stop_duration={end_s}:color=black,"
        f"ass=subs_{fmt}.ass:fontsdir={fontsdir}"
    )
    ff.ffmpeg(cfg, [
        "-i", f"base_{fmt}.mp4",
        "-i", "audio/mix.wav",
        "-vf", vfilter,
        "-map", "0:v", "-map", "1:a",
        "-c:v", "libx264", "-preset", cfg.video.preset,
        "-crf", str(cfg.video.crf), "-pix_fmt", "yuv420p",
        "-r", str(cfg.video.fps),
        "-c:a", "aac", "-b:a", "192k", "-ar", "48000",
        "-movflags", "+faststart",
        "-frames:v", str(out_frames),
        "-t", f"{out_seconds:.4f}",
        f"out/{slug}_{fmt}.mp4",
    ], cwd=vdir, timeout=3600)
    got = ff.count_frames(cfg, out)
    if got != out_frames:
        raise ff.FFError(f"{out.name} có {got} frame, cần {out_frames}")
    log(f"  {fmt}: {out.name} ({out_frames} frames, {size[0]}x{size[1]})")
    return out
