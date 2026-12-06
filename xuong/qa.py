"""QA checks -> qa.json. Pure check functions fed by measurement wrappers."""
from __future__ import annotations

import datetime
import json
from pathlib import Path

from . import audio as audio_mod
from . import ff, paths, subtitles
from .config import Config


def _chk(cid: str, ten: str, dat: bool, chi_tiet: str, gia_tri) -> dict:
    return {"id": cid, "ten": ten, "dat": bool(dat),
            "chi_tiet": chi_tiet, "gia_tri": gia_tri}


# ---------- pure checks ----------

def check_duration(d_doc: float | None, d_ng: float | None, cfg: Config) -> dict:
    lo, hi = cfg.qa.duration_min, cfg.qa.duration_max
    ok = (d_doc is not None and d_ng is not None
          and lo <= d_doc <= hi and lo <= d_ng <= hi)
    return _chk("do_dai", "Độ dài 55–90 giây", ok,
                f"dọc={d_doc}, ngang={d_ng}, yêu cầu {lo}–{hi}s",
                {"doc": d_doc, "ngang": d_ng})


def check_files(meta_doc: dict, meta_ng: dict, cfg: Config) -> dict:
    want = {"doc": cfg.video.doc, "ngang": cfg.video.ngang}
    problems = []
    for fmt, meta in (("doc", meta_doc), ("ngang", meta_ng)):
        if not meta.get("exists"):
            problems.append(f"{fmt}: thiếu file")
            continue
        if not meta.get("ok"):
            problems.append(f"{fmt}: ffprobe không đọc được")
            continue
        W, H = want[fmt]
        if (meta.get("width"), meta.get("height")) != (W, H):
            problems.append(
                f"{fmt}: kích thước {meta.get('width')}x{meta.get('height')} "
                f"khác {W}x{H}")
        if meta.get("fps") != cfg.video.fps:
            problems.append(f"{fmt}: fps {meta.get('fps')} != {cfg.video.fps}")
        if meta.get("n_video") != 1 or meta.get("n_audio") != 1:
            problems.append(
                f"{fmt}: {meta.get('n_video')} video stream, "
                f"{meta.get('n_audio')} audio stream")
    return _chk("tep_video", "Hai file video đọc được, đúng khung",
                not problems,
                "; ".join(problems) if problems else "đúng kích thước, 30fps, 1v+1a",
                {"doc": meta_doc, "ngang": meta_ng})


def check_sound(mv_doc: float | None, mv_ng: float | None) -> dict:
    ok = (mv_doc is not None and mv_ng is not None
          and mv_doc > -50.0 and mv_ng > -50.0)
    return _chk("co_tieng", "Có tiếng (không câm)", ok,
                f"mean_volume dọc={mv_doc} dB, ngang={mv_ng} dB",
                {"doc": mv_doc, "ngang": mv_ng})


def check_visuals(visuals: dict | None, missing_clips: list[str]) -> dict:
    if visuals is None:
        return _chk("du_hinh", "Đủ hình cho mọi cảnh", False,
                    "không có visuals.json", None)
    missing = visuals.get("missing_scenes") or []
    problems = []
    if missing:
        problems.append(f"thiếu hình cảnh {missing}")
    for s in visuals.get("scenes", []):
        total = sum(seg["frames"] for seg in s["segments"])
        if total != s["slot_frames"]:
            problems.append(
                f"cảnh {s['index']}: {total} frame != slot {s['slot_frames']}")
    if missing_clips:
        problems.append(f"thiếu {len(missing_clips)} file clip")
    return _chk("du_hinh", "Đủ hình cho mọi cảnh", not problems,
                "; ".join(problems) if problems else "đủ",
                {"missing_scenes": missing, "missing_clips": missing_clips})


def check_subtitles(coverage: float, bounds_ok: bool, ass_doc: bool,
                    ass_ng: bool, cfg: Config) -> dict:
    ok = (coverage >= cfg.qa.subtitle_coverage_min and bounds_ok
          and ass_doc and ass_ng)
    chi = (f"coverage={coverage:.3f} (min {cfg.qa.subtitle_coverage_min}), "
           f"bounds={'ok' if bounds_ok else 'lệch'}, "
           f"ass doc={ass_doc} ngang={ass_ng}")
    return _chk("phu_de", "Phụ đề phủ hết lời đọc", ok, chi,
                {"coverage": coverage, "bounds_ok": bounds_ok})


def check_sources(script: dict, factcheck: dict | None) -> dict:
    claims = script.get("claims") or []
    problems = []
    for i, c in enumerate(claims, 1):
        su = c.get("source_url") or ""
        if not su.startswith(("http://", "https://")):
            problems.append(f"claim {i} thiếu source_url")
    n_chua_chac = 0
    if factcheck is None:
        problems.append("không có factcheck.json")
    else:
        items = factcheck.get("items") or []
        by_claim = {it.get("claim"): it for it in items}
        claim_set = {c.get("text") for c in claims}
        for it in items:
            if it.get("verdict") == "sai" and it.get("claim") not in claim_set:
                problems.append(
                    f"mục soát 'sai' ngoài kịch bản: "
                    f"{(it.get('claim') or '')[:60]}")
        for i, c in enumerate(claims, 1):
            it = by_claim.get(c.get("text"))
            if it is None:
                problems.append(f"claim {i} chưa được soát")
            elif it.get("verdict") == "sai":
                problems.append(f"claim {i} bị đánh 'sai'")
        n_chua_chac = sum(1 for it in items if it.get("verdict") == "chưa chắc")
    chi = ("; ".join(problems) if problems else "đủ nguồn, không có mục 'sai'")
    if n_chua_chac:
        chi += f"; {n_chua_chac} mục 'chưa chắc'"
    return _chk("nguon", "Nguồn & soát lỗi", not problems, chi,
                {"chua_chac": n_chua_chac})


def check_loudness(lufs_doc: float | None, tp_doc: float | None,
                   lufs_ng: float | None, tp_ng: float | None,
                   cfg: Config) -> dict:
    lo, hi = cfg.qa.lufs_min, cfg.qa.lufs_max
    ok = (lufs_doc is not None and lufs_ng is not None
          and lo <= lufs_doc <= hi and lo <= lufs_ng <= hi)
    return _chk("do_to", "Độ to -16..-12 LUFS", ok,
                f"dọc={lufs_doc} LUFS (TP {tp_doc}), "
                f"ngang={lufs_ng} LUFS (TP {tp_ng})",
                {"doc": lufs_doc, "ngang": lufs_ng,
                 "tp_doc": tp_doc, "tp_ng": tp_ng})


def check_credits(credits: dict | None, n_clips: int) -> dict:
    if credits is None:
        return _chk("ghi_nguon", "Ghi nguồn đầy đủ", False,
                    "không có credits.json", None)
    bad = [v.get("clip") for v in credits.get("visuals", [])
           if not (v.get("nasa_id") and v.get("title") and v.get("page_url"))]
    return _chk("ghi_nguon", "Ghi nguồn đầy đủ", not bad,
                f"{len(credits.get('visuals', []))} clip, "
                f"{'thiếu thông tin: ' + str(bad) if bad else 'đủ'}",
                {"n_visuals": len(credits.get("visuals", [])),
                 "bad": bad})


def music_license_warnings(cfg: Config, slug: str) -> list[str]:
    track = cfg.music_track_for(slug)
    if track is not None and track.source == "user":
        return ["Nhạc chưa rõ giấy phép — kiểm tra trước khi đăng công khai"]
    return []


# ---------- measurement wrapper ----------

def _stream_summary(cfg: Config, path: Path) -> dict:
    if not path.exists():
        return {"exists": False}
    try:
        info = ff.ffprobe_json(cfg, path)
    except ff.FFError:
        return {"exists": True, "ok": False}
    vids = [s for s in info.get("streams", []) if s.get("codec_type") == "video"]
    auds = [s for s in info.get("streams", []) if s.get("codec_type") == "audio"]
    meta = {"exists": True, "ok": True,
            "n_video": len(vids), "n_audio": len(auds)}
    if vids:
        v = vids[0]
        meta["width"] = v.get("width")
        meta["height"] = v.get("height")
        rate = v.get("avg_frame_rate") or v.get("r_frame_rate") or "0/1"
        try:
            num, den = rate.split("/")
            meta["fps"] = round(int(num) / max(int(den), 1))
        except ValueError:
            meta["fps"] = None
    try:
        meta["duration"] = float(info["format"]["duration"])
    except (KeyError, ValueError):
        meta["duration"] = None
    return meta


def run_qa(slug: str, cfg: Config, log=print) -> dict:
    vdir = paths.video_dir(slug)
    script = json.loads((vdir / "script.json").read_text(encoding="utf-8"))
    timeline = json.loads((vdir / "audio" / "timeline.json").read_text("utf-8"))
    fc_file = vdir / "factcheck.json"
    factcheck = (json.loads(fc_file.read_text("utf-8"))
                 if fc_file.exists() else None)
    vis_file = vdir / "visuals.json"
    visuals = (json.loads(vis_file.read_text("utf-8"))
               if vis_file.exists() else None)
    cred_file = vdir / "credits.json"
    credits = (json.loads(cred_file.read_text("utf-8"))
               if cred_file.exists() else None)

    out_doc = vdir / "out" / f"{slug}_doc.mp4"
    out_ng = vdir / "out" / f"{slug}_ngang.mp4"
    meta_doc = _stream_summary(cfg, out_doc)
    meta_ng = _stream_summary(cfg, out_ng)

    mv_doc = audio_mod.measure_mean_volume(cfg, out_doc) if out_doc.exists() else None
    mv_ng = audio_mod.measure_mean_volume(cfg, out_ng) if out_ng.exists() else None
    loud_doc = audio_mod.measure_file_loudness(cfg, out_doc) if out_doc.exists() else {}
    loud_ng = audio_mod.measure_file_loudness(cfg, out_ng) if out_ng.exists() else {}

    missing_clips: list[str] = []
    n_video_clips = n_image_clips = 0
    if visuals:
        for s in visuals["scenes"]:
            for seg in s["segments"]:
                if seg["media_type"] == "video":
                    n_video_clips += 1
                else:
                    n_image_clips += 1
                for fmt in ("doc", "ngang"):
                    if not (vdir / "clips" / fmt / seg["clip"]).exists():
                        missing_clips.append(f"{fmt}/{seg['clip']}")

    words = [w for s in timeline["scenes"] for w in s["words"]]
    kw = {i + 1: sc.get("keyword", "")
          for i, sc in enumerate(script["scenes"])}
    caps = subtitles.chunk_words(
        subtitles.mark_keywords(words, kw),
        cfg.subtitles.max_words, cfg.subtitles.max_chars,
        cfg.subtitles.break_gap)
    coverage = subtitles.subtitle_coverage(words, caps)
    bounds_ok = subtitles.coverage_bounds_ok(words, caps)

    checks = [
        check_duration(meta_doc.get("duration"), meta_ng.get("duration"), cfg),
        check_files(meta_doc, meta_ng, cfg),
        check_sound(mv_doc, mv_ng),
        check_visuals(visuals, missing_clips),
        check_subtitles(coverage, bounds_ok,
                        (vdir / "subs_doc.ass").exists(),
                        (vdir / "subs_ngang.ass").exists(), cfg),
        check_sources(script, factcheck),
        check_loudness(loud_doc.get("integrated_lufs"),
                       loud_doc.get("true_peak"),
                       loud_ng.get("integrated_lufs"),
                       loud_ng.get("true_peak"), cfg),
        check_credits(credits, n_video_clips + n_image_clips),
    ]
    warnings = music_license_warnings(cfg, slug)
    qa = {
        "slug": slug,
        "checked_at": datetime.datetime.now().isoformat(timespec="seconds"),
        "ready_for_review": all(c["dat"] for c in checks),
        "warnings": warnings,
        "checks": checks,
        "measured": {
            "duration_doc": meta_doc.get("duration"),
            "duration_ngang": meta_ng.get("duration"),
            "lufs_doc": loud_doc.get("integrated_lufs"),
            "lufs_ngang": loud_ng.get("integrated_lufs"),
            "true_peak_doc": loud_doc.get("true_peak"),
            "true_peak_ngang": loud_ng.get("true_peak"),
            "mean_volume_doc": mv_doc,
            "mean_volume_ngang": mv_ng,
            "subtitle_coverage": round(coverage, 4),
            "n_scenes": len(timeline["scenes"]),
            "n_clips": n_video_clips + n_image_clips,
            "n_video_clips": n_video_clips,
            "n_image_clips": n_image_clips,
            "tts_methods": timeline.get("methods", {}),
        },
    }
    (vdir / "qa.json").write_text(
        json.dumps(qa, ensure_ascii=False, indent=2), encoding="utf-8")
    dat = sum(1 for c in checks if c["dat"])
    log(f"  QA: {dat}/8 mục đạt, sẵn sàng duyệt: {qa['ready_for_review']}")
    return qa
