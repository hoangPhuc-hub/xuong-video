"""Tiến trình con đáng tin: dựng lại video trong bản làm việc của một revision.

Chỉ tiến trình này mới được đặt paths.video_dir(slug) -> work dir; các luồng
web của tiến trình cha không bị ảnh hưởng.
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

from . import config as config_mod
from . import paths, pipeline


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="xuong.revision_worker")
    ap.add_argument("--slug", required=True)
    ap.add_argument("--work", required=True)
    ap.add_argument("--from-step", dest="from_step",
                    choices=pipeline.STEPS, default="subtitles")
    args = ap.parse_args(argv)
    cfg = config_mod.load()
    work = Path(args.work).resolve()
    paths.set_video_dir_override(args.slug, work)
    # validate luôn chạy trong bản làm việc trước khi dựng tiếp
    from .schema import validate_script
    import json
    script = json.loads((work / "script.json").read_text(encoding="utf-8"))
    errors, warnings = validate_script(script)
    for w in warnings:
        print(f"  cảnh báo: {w}", flush=True)
    if errors:
        print("Kịch bản không hợp lệ:\n" + "\n".join(errors), flush=True)
        return 1
    ok = pipeline.run_video(args.slug, cfg, from_step=args.from_step)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
