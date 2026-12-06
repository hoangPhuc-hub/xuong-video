"""Console entry point: xuong <lenh> ..."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from . import config as config_mod
from . import contact as contact_mod
from . import paths, pipeline
from .schema import validate_script

STEPS = pipeline.STEPS


def _cmd_validate(slug: str, cfg) -> int:
    vdir = paths.video_dir(slug)
    sf = vdir / "script.json"
    if not sf.exists():
        print(f"[{slug}] không có script.json")
        return 1
    data = json.loads(sf.read_text(encoding="utf-8"))
    errors, warnings = validate_script(data)
    for w in warnings:
        print(f"  cảnh báo: {w}")
    for e in errors:
        print(f"  LỖI: {e}")
    if errors:
        print(f"[{slug}] {len(errors)} lỗi")
        return 1
    print(f"[{slug}] script.json hợp lệ ({len(warnings)} cảnh báo)")
    return 0


def _cmd_status(cfg) -> int:
    slugs = []
    vd = paths.videos_dir()
    if vd.is_dir():
        slugs = sorted(p.name for p in vd.iterdir()
                       if p.is_dir() and paths.SLUG_RE.match(p.name))
    headers = ["slug", *STEPS, "QA", "sẵn sàng", "duyệt", "độ dài"]
    rows = []
    for slug in slugs:
        vdir = paths.video_dir(slug)
        state = {}
        st_file = vdir / "state.json"
        if st_file.exists():
            state = json.loads(st_file.read_text("utf-8")).get("steps", {})
        marks = []
        for s in STEPS:
            marks.append("✓" if state.get(s, {}).get("done") else "–")
        qa_str = "–"
        ready = "–"
        dur = "–"
        qa_file = vdir / "qa.json"
        if qa_file.exists():
            qa = json.loads(qa_file.read_text("utf-8"))
            dat = sum(1 for c in qa.get("checks", []) if c.get("dat"))
            qa_str = f"{dat}/8"
            ready = "có" if qa.get("ready_for_review") else "không"
            d = qa.get("measured", {}).get("duration_doc")
            if d:
                dur = f"{d:.1f}s"
        status_file = vdir / "status.json"
        review = "chờ duyệt"
        if status_file.exists():
            review = json.loads(status_file.read_text("utf-8")).get(
                "status", "cho_duyet")
        review = {"cho_duyet": "chờ duyệt", "da_duyet": "đã duyệt",
                  "tra_lai": "trả lại", "dang_sua": "đang sửa",
                  "sua_loi": "sửa lỗi", "can_hoi": "cần hỏi"}.get(
                  review, review)
        rows.append([slug, *marks, qa_str, ready, review, dur])
    widths = [max(len(headers[i]), *(len(str(r[i])) for r in rows))
              for i in range(len(headers))] if rows else [len(h) for h in headers]
    line = "  ".join(h.ljust(widths[i]) for i, h in enumerate(headers))
    print(line)
    print("  ".join("-" * widths[i] for i in range(len(headers))))
    for r in rows:
        print("  ".join(str(r[i]).ljust(widths[i]) for i in range(len(headers))))
    if not rows:
        print("(chưa có video nào trong videos/)")
    return 0


def _cmd_write(slug: str, topic: str, backend_name: str, force: bool,
               cfg) -> int:
    from .script_writer import ScriptWriter, make_backend, BackendError
    vdir = paths.video_dir(slug)
    sf = vdir / "script.json"
    if sf.exists() and not force:
        print(f"[{slug}] đã có script.json — dùng --force để ghi đè")
        return 1
    backend = make_backend(backend_name, cfg.llm.devin_bin,
                           cfg.llm.devin_worktree)
    writer = ScriptWriter(backend)
    try:
        script = writer.write_script(topic)
    except BackendError as e:
        print(f"[{slug}] lỗi backend: {e}")
        return 1
    except Exception as e:
        print(f"[{slug}] lỗi: {e}")
        return 1
    vdir.mkdir(parents=True, exist_ok=True)
    sf.write_text(json.dumps(script, ensure_ascii=False, indent=2),
                  encoding="utf-8")
    print(f"[{slug}] đã ghi script.json ({len(script['scenes'])} cảnh)")
    return 0


def _cmd_factcheck(slug: str, backend_name: str, cfg) -> int:
    from .script_writer import ScriptWriter, make_backend, BackendError
    vdir = paths.video_dir(slug)
    sf = vdir / "script.json"
    if not sf.exists():
        print(f"[{slug}] không có script.json")
        return 1
    backend = make_backend(backend_name, cfg.llm.devin_bin,
                           cfg.llm.devin_worktree)
    writer = ScriptWriter(backend)
    try:
        script = json.loads(sf.read_text(encoding="utf-8"))
        result = writer.factcheck(script)
    except BackendError as e:
        print(f"[{slug}] lỗi backend: {e}")
        return 1
    except Exception as e:
        print(f"[{slug}] lỗi: {e}")
        return 1
    (vdir / "factcheck.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[{slug}] đã ghi factcheck.json")
    return 0


def _cmd_serve(port: int | None, cfg) -> int:
    import uvicorn
    from .web.app import create_app
    app = create_app(cfg)
    uvicorn.run(app, host=cfg.web.host, port=port or cfg.web.port,
                log_level="info")
    return 0


def main(argv: list[str] | None = None) -> int:
    try:
        sys.stdout.reconfigure(line_buffering=True)
    except Exception:
        pass
    parser = argparse.ArgumentParser(
        prog="xuong", description="Xưởng video — dây chuyền sản xuất tự động")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("run", help="chạy pipeline cho một video")
    p.add_argument("slug")
    p.add_argument("--force", action="store_true")
    p.add_argument("--from", dest="from_step", choices=STEPS)
    p.add_argument("--only", dest="only_step", choices=STEPS,
                   help="chỉ chạy đúng một bước, bỏ qua trạng thái")

    p = sub.add_parser("batch", help="chạy pipeline cho mọi video")
    p.add_argument("--force", action="store_true")

    sub.add_parser("status", help="bảng trạng thái các video")

    p = sub.add_parser("validate", help="kiểm script.json")
    p.add_argument("slug")

    p = sub.add_parser("contact", help="vẽ lại ảnh lưới")
    p.add_argument("slug")

    p = sub.add_parser("candidates", help="ảnh lưới ứng viên NASA theo cảnh")
    p.add_argument("slug")
    p.add_argument("--n", type=int, default=24)

    p = sub.add_parser("write", help="AI viết kịch bản")
    p.add_argument("slug")
    p.add_argument("--topic", required=True)
    p.add_argument("--backend", choices=["devin", "openai"], default="devin")
    p.add_argument("--force", action="store_true")

    p = sub.add_parser("factcheck", help="AI soát lỗi kịch bản")
    p.add_argument("slug")
    p.add_argument("--backend", choices=["devin", "openai"], default="devin")

    p = sub.add_parser("serve", help="trang duyệt video")
    p.add_argument("--port", type=int, default=None)

    args = parser.parse_args(argv)
    cfg = config_mod.load()

    if args.cmd == "run":
        return 0 if pipeline.run_video(args.slug, cfg, force=args.force,
                                       from_step=args.from_step,
                                       only_step=args.only_step) else 1
    if args.cmd == "batch":
        return 0 if pipeline.run_batch(cfg, force=args.force) else 1
    if args.cmd == "status":
        return _cmd_status(cfg)
    if args.cmd == "validate":
        return _cmd_validate(args.slug, cfg)
    if args.cmd == "contact":
        contact_mod.make_all(args.slug, cfg)
        return 0
    if args.cmd == "candidates":
        from .candidates import run_candidates
        return run_candidates(args.slug, cfg, n=args.n)
    if args.cmd == "write":
        return _cmd_write(args.slug, args.topic, args.backend, args.force, cfg)
    if args.cmd == "factcheck":
        return _cmd_factcheck(args.slug, args.backend, cfg)
    if args.cmd == "serve":
        return _cmd_serve(args.port, cfg)
    return 2


if __name__ == "__main__":
    sys.exit(main())
