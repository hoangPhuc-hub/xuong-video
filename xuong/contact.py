"""Contact sheets + end-card stills + clips sheet (PNG)."""
from __future__ import annotations

import math
import tempfile
from pathlib import Path

import cv2

from . import ff, paths
from .config import Config


def contact_sheet(cfg: Config, video: Path, out_png: Path,
                  tile: tuple[int, int], cols: int = 4, rows: int = 2) -> Path:
    n = ff.count_frames(cfg, video)
    idxs = [int(n * (i + 0.5) / (cols * rows)) for i in range(cols * rows)]
    sel = "+".join(f"eq(n\\,{i})" for i in idxs)
    vf = f"select='{sel}',scale={tile[0]}:{tile[1]},tile={cols}x{rows}"
    ff.ffmpeg(cfg, ["-i", str(video), "-vf", vf, "-frames:v", "1",
                    str(out_png)])
    return out_png


def endcard_still(cfg: Config, video: Path, out_png: Path) -> Path:
    dur = ff.probe_duration(cfg, video)
    ff.ffmpeg(cfg, ["-ss", f"{max(dur - 1.0, 0):.3f}", "-i", str(video),
                    "-frames:v", "1", str(out_png)])
    return out_png


def clips_sheet(cfg: Config, clips_dir: Path, out_png: Path,
                cols: int = 6, tile: tuple[int, int] = (320, 180)) -> Path | None:
    clips = sorted(clips_dir.glob("s*_c*.mp4"))
    if not clips:
        return None
    rows = math.ceil(len(clips) / cols)
    font = paths.fonts_dir() / "Arial Bold.ttf"
    has_font = font.is_file()
    with tempfile.TemporaryDirectory(dir=clips_dir) as tmp:
        tmpdir = Path(tmp)
        for i, clip in enumerate(clips):
            n = ff.count_frames(cfg, clip)
            mid = n // 2
            dt = (f"drawtext=fontfile='{font}':text='{i + 1}':fontsize=28:"
                  "fontcolor=white:box=1:boxcolor=black@0.75:x=6:y=6")
            vf = f"select='eq(n\\,{mid})',scale={tile[0]}:{tile[1]}"
            if has_font:
                vf += "," + dt
            vf += ",format=yuv420p,setsar=1"
            pic = tmpdir / f"{i:03d}.png"
            ff.ffmpeg(cfg, [
                "-i", str(clip),
                "-vf", vf,
                "-frames:v", "1", str(pic),
            ])
            if not has_font:
                # không có font dự án: dùng OpenCV đánh số, tránh quét
                # fontconfig chậm trong ffmpeg khi fontfile thiếu
                im = cv2.imread(str(pic))
                if im is None:
                    raise ff.FFError("Không đọc được ảnh lưới")
                tag = str(i + 1)
                face = cv2.FONT_HERSHEY_SIMPLEX
                (width, height), baseline = cv2.getTextSize(
                    tag, face, 0.82, 2)
                cv2.rectangle(im, (5, 5),
                              (13 + width, 11 + height + baseline),
                              (0, 0, 0), -1)
                cv2.putText(im, tag, (9, 8 + height), face, 0.82,
                            (255, 255, 255), 2, cv2.LINE_AA)
                if not cv2.imwrite(str(pic), im):
                    raise ff.FFError(
                        "Không ghi được số thứ tự trên ảnh lưới")
        ff.ffmpeg(cfg, [
            "-framerate", "1", "-i", str(tmpdir / "%03d.png"),
            "-vf", f"tile={cols}x{rows}:nb_frames={len(clips)}"
                   f":padding=4:margin=4:color=black",
            "-frames:v", "1", str(out_png),
        ])
    return out_png


def make_all(slug: str, cfg: Config, log=print) -> list[Path]:
    vdir = paths.video_dir(slug)
    made: list[Path] = []
    specs = [
        ("doc", cfg.video.doc, (360, 640)),
        ("ngang", cfg.video.ngang, (480, 270)),
    ]
    for fmt, _size, tile in specs:
        video = vdir / "out" / f"{slug}_{fmt}.mp4"
        if video.exists():
            made.append(contact_sheet(cfg, video, vdir / f"contact_{fmt}.png",
                                      tile))
            made.append(endcard_still(cfg, video, vdir / f"endcard_{fmt}.png"))
    sheet = clips_sheet(cfg, vdir / "clips" / "ngang", vdir / "clips_sheet.png")
    if sheet:
        made.append(sheet)
    log(f"  ảnh lưới: {len(made)} file")
    return made
