"""Pure-logic tests: schema, timing, subtitles, segments, candidates, QA."""
import json
import re

import pytest

from xuong import subtitles, timing, visuals
from xuong.config import load as load_config
from xuong.schema import validate_script

CFG = load_config()


def valid_script() -> dict:
    hook = "Nếu Mặt Trời biến mất thì bạn sẽ thấy gì?"
    scenes = []
    for i in range(10):
        base = ("Mặt Trời là ngôi sao trung tâm của hệ mặt trời. "
                "Nó chiếu sáng tám hành tinh quanh ta")
        nar = f"{hook} Mặt Trời là ngôi sao." if i == 0 else base
        scenes.append({
            "narration": nar,
            "visual_query": f"sun surface | solar flare {i}",
            "keyword": "Mặt Trời",
        })
    # pad word totals into 200-380
    return {
        "title": "Mặt Trời",
        "hook": hook,
        "description": "Video thử nghiệm về Mặt Trời",
        "scenes": scenes,
        "claims": [{"text": "Mặt Trời chiếu sáng 8 hành tinh",
                    "source_url": "https://nasa.gov/sun"}],
        "sources": ["https://nasa.gov/sun"],
    }


def big_script() -> dict:
    """A script with 10 scenes x ~30 words = ~300 words (valid)."""
    hook = "Nếu Mặt Trời biến mất thì bạn sẽ thấy gì?"
    sent = ("Mặt Trời chiếu sáng hệ mặt trời mỗi ngày rất xa "
            "xôi nhưng rất quen thuộc với mọi người trong chúng "
            "ta hôm nay và cả ngày mai nữa luôn luôn vậy")
    scenes = []
    for i in range(10):
        nar = f"{hook} {sent}." if i == 0 else f"{sent}."
        scenes.append({
            "narration": nar,
            "visual_query": "sun surface | solar wind",
            "keyword": "Mặt Trời",
        })
    return {
        "title": "Mặt Trời", "hook": hook,
        "description": "Mo ta video",
        "scenes": scenes,
        "claims": [{"text": "so hai", "source_url": "https://nasa.gov/a"}],
        "sources": ["https://nasa.gov/a"],
    }


# ---------- schema ----------

def test_valid_script_passes():
    errors, warnings = validate_script(big_script())
    assert errors == []


def test_missing_title():
    d = big_script()
    d["title"] = ""
    errors, _ = validate_script(d)
    assert any("title" in e for e in errors)


def test_hook_needs_question_and_ban():
    d = big_script()
    d["hook"] = "Mặt Trời rất to"
    errors, _ = validate_script(d)
    assert any("hook" in e and "?" in e for e in errors)
    assert any("'bạn'" in e for e in errors)


def test_scene_count_bounds():
    d = big_script()
    d["scenes"] = d["scenes"][:5]
    errors, _ = validate_script(d)
    assert any("cảnh" in e.lower() for e in errors)


def test_scene_fields():
    d = big_script()
    d["scenes"][2]["narration"] = ""
    d["scenes"][3]["visual_query"] = "mặt trời"
    d["scenes"][4]["keyword"] = "không có trong lời"
    d["scenes"][5]["visual_media"] = "weird"
    d["scenes"][6]["visual_query"] = "sun || earth"
    errors, _ = validate_script(d)
    assert any("Cảnh 3" in e and "narration" in e for e in errors)
    assert any("Cảnh 4" in e and "visual_query" in e for e in errors)
    assert any("Cảnh 5" in e and "keyword" in e for e in errors)
    assert any("Cảnh 6" in e and "visual_media" in e for e in errors)
    assert any("Cảnh 7" in e and "visual_query" in e for e in errors)


def test_scene_too_long():
    d = big_script()
    d["scenes"][0]["narration"] = ("từ " * 60).strip() + "."
    errors, _ = validate_script(d)
    assert any("Cảnh 1" in e for e in errors)


def test_claims_sources_rules():
    d = big_script()
    d["claims"] = [{"text": "x", "source_url": "https://other.net/z"}]
    errors, _ = validate_script(d)
    assert any("sources" in e for e in errors)
    d2 = big_script()
    d2["claims"] = []
    errors2, _ = validate_script(d2)
    assert any("claims" in e for e in errors2)


def test_total_words_and_warnings():
    d = big_script()
    for sc in d["scenes"]:
        sc["narration"] = "ngắn."
    errors, warnings = validate_script(d)
    assert any("Tổng số từ" in e for e in errors)
    d3 = big_script()  # 300 words -> no warnings
    _, w3 = validate_script(d3)
    assert w3 == []
    d4 = big_script()
    d4["scenes"][0]["narration"] += " Có 999 thứ."
    d4["scenes"][0]["narration"] = d4["scenes"][0]["narration"]
    _, w4 = validate_script(d4)
    assert any("999" in w for w in w4)


def test_first_scene_starts_with_hook():
    d = big_script()
    d["scenes"][0]["narration"] = "Câu khác hẳn. Hai."
    errors, _ = validate_script(d)
    assert any("Cảnh 1" in e and "hook" in e for e in errors)


# ---------- timing ----------

def test_distribute_words():
    ws = timing.distribute_words("một hai ba bốn", 1.0, 2.0)
    assert len(ws) == 4
    assert ws[0]["start"] == 1.0
    assert ws[-1]["end"] == 2.0
    for a, b in zip(ws, ws[1:]):
        assert a["end"] == b["start"]
    assert timing.distribute_words("", 0, 1) == []


def test_build_timeline():
    scenes = [
        {"index": 1, "file": "scene_01.mp3", "file_duration": 3.0,
         "method": "word_boundary",
         "words": [{"text": "a", "start": 0.1, "end": 0.5},
                   {"text": "b", "start": 0.5, "end": 0.8}]},
        {"index": 2, "file": "scene_02.mp3", "file_duration": 2.0,
         "method": "word_boundary", "words": []},
    ]
    tl = timing.build_timeline(scenes, fps=30, scene_gap=0.12, tail_pad=0.18)
    # scene1: eff = min(3.0, 0.8+0.18)=0.98 -> slot = round(1.10*30)=33
    assert tl["scenes"][0]["slot_frames"] == 33
    # scene2: no words -> eff=2.0 -> slot = round(2.12*30)=64
    assert tl["scenes"][1]["slot_frames"] == 64
    assert tl["scenes"][1]["start_frame"] == 33
    assert tl["total_frames"] == 97
    w = tl["scenes"][1]["words"]
    assert w == []
    w1 = tl["scenes"][0]["words"][0]
    assert w1["start"] == pytest.approx(0.1)
    assert tl["methods"]["word_boundary"] == 2


# ---------- subtitles ----------

def _words(pairs):
    return [{"text": t, "start": s, "end": e, "scene": 1} for t, s, e in pairs]


def test_chunk_words_basic():
    ws = _words([("xin", 0.0, 0.2), ("chào", 0.25, 0.5),
                 ("bạn", 0.6, 0.9)])
    caps = subtitles.chunk_words(ws, max_words=2, max_chars=12,
                                 break_gap=0.10)
    assert caps[0]["text"] == "XIN CHÀO"
    assert caps[1]["text"] == "BẠN"
    # no overlap, every word in exactly one caption
    seen = sum(len(c["words"]) for c in caps)
    assert seen == 3
    for a, b in zip(caps, caps[1:]):
        assert a["end"] <= b["start"]


def test_chunk_words_caps_chars_and_gap():
    ws = _words([("dài", 0.0, 0.2), ("quádài", 0.21, 0.5),
                 ("xa", 1.0, 1.2), ("nhau", 1.25, 1.5)])
    caps = subtitles.chunk_words(ws, max_words=2, max_chars=6,
                                 break_gap=0.10)
    texts = [c["text"] for c in caps]
    assert "DÀI" in texts and "QUÁDÀI" in texts
    # gap 0.5 > break_gap -> "XA" starts a new caption anyway
    assert texts.count("XA NHau".upper()) or "XA" in texts
    ws2 = _words([("một", 0, 0.3), ("hai", 0.5, 0.8)])
    caps2 = subtitles.chunk_words(ws2, break_gap=0.10)
    assert len(caps2) == 2  # gap 0.2 > break_gap


def test_chunk_words_upper_vietnamese():
    ws = _words([("mặt", 0, 0.2), ("trời", 0.22, 0.5)])
    caps = subtitles.chunk_words(ws)
    assert caps[0]["text"] == "MẶT TRỜI"


def test_mark_keywords_and_highlight():
    ws = _words([("Mặt", 0, 0.2), ("Trời,", 0.2, 0.4), ("nóng", 0.4, 0.7)])
    marked = subtitles.mark_keywords(ws, {1: "mặt trời"})
    assert marked[0]["highlight"] and marked[1]["highlight"]
    assert not marked[2]["highlight"]
    caps = subtitles.chunk_words(marked)
    assert caps[0]["highlight"]


def test_subtitle_coverage_and_bounds():
    ws = _words([("a", 0.0, 0.5), ("b", 0.6, 1.0)])
    caps = [{"start": 0.0, "end": 1.0}]
    assert subtitles.subtitle_coverage(ws, caps) == 1.0
    caps2 = [{"start": 0.0, "end": 0.25}]
    # word durations: 0.5 + 0.4 = 0.9; covered = 0.25
    assert subtitles.subtitle_coverage(ws, caps2) == pytest.approx(0.25 / 0.9)
    real = subtitles.chunk_words(ws)
    assert subtitles.coverage_bounds_ok(ws, real)


def test_write_ass(tmp_path):
    ws = _words([("Mặt", 0.0, 0.3), ("Trời", 0.31, 0.6)])
    marked = subtitles.mark_keywords(ws, {1: "mặt"})
    caps = subtitles.chunk_words(marked)
    from xuong.config import MusicTrack
    out = subtitles.write_ass(tmp_path / "s.ass", caps, (1080, 1920), CFG,
                              "doc", total_seconds=60.0,
                              track=MusicTrack("Lightless Dawn",
                                               "Lightless Dawn.mp3"))
    txt = out.read_text(encoding="utf-8")
    assert "PlayResX: 1080" in txt and "PlayResY: 1920" in txt
    assert "WrapStyle: 2" in txt
    assert "MẶT TRỜI" in txt
    assert "\\c&H0000F6FF&" in txt  # highlighted keyword
    assert "0:00:00.00" in txt
    assert "HÌNH ẢNH: NASA" in txt
    assert "LIGHTLESS DAWN" in txt
    assert "0:01:00.00" in txt  # end card starts at 60s
    assert "KEVIN MACLEOD" in txt


def test_endcard_without_music(tmp_path):
    caps = [{"text": "A", "start": 0.0, "end": 0.5, "words": [{}],
             "highlight": False}]
    out = subtitles.write_ass(tmp_path / "s.ass", caps, (1920, 1080), CFG,
                              "ngang", 30.0, None)
    txt = out.read_text(encoding="utf-8")
    assert "KHÔNG DÙNG NHẠC NỀN" in txt


# ---------- plan_segments ----------

def test_plan_segments_sum_and_bounds():
    fps = 30
    for slot in [180, 200, 240, 300, 61, 100]:
        segs = visuals.plan_segments(slot, fps, 2.0, 3.0, 2.5)
        assert sum(segs) == slot
        assert max(segs) - min(segs) <= 1
        secs = [s / fps for s in segs]
        if slot / fps >= 2.0 and not (3.0 < slot / fps < 4.0):
            assert all(2.0 <= x <= 3.0 for x in secs)


def test_plan_segments_short_slot():
    segs = visuals.plan_segments(45, 30, 2.0, 3.0, 2.5)
    assert segs == [45]


# ---------- candidate filter / rank ----------

def _item(nasa_id, title, desc="", kw=""):
    return {"data": [{"nasa_id": nasa_id, "title": title,
                      "description": desc, "keywords": [kw],
                      "center": "JPL"}],
            "href": f"https://x/{nasa_id}.json"}


def test_filter_exclude_patterns_and_blocklist():
    items = [
        (_item("a1", "sun animation"), "video"),
        (_item("a2", "NASA podcast about sun"), "video"),
        (_item("ksc_01234", "old news clip"), "video"),
        (_item("a4", "sun"), "video"),
    ]
    out = visuals.filter_candidates(items, CFG, {"a4"})
    ids = [c["meta"]["nasa_id"] for c in out]
    assert ids == ["a1"]


def test_image_exclude_patterns_word_boundary():
    items = [
        (_item("i1", "a map of Mars"), "image"),
        (_item("i2", "mapping Mars from orbit"), "image"),
        (_item("i3", "astronaut portrait"), "image"),
        (_item("i4", "Mars landscape"), "image"),
    ]
    out = visuals.filter_candidates(items, CFG, set())
    ids = [c["meta"]["nasa_id"] for c in out]
    # "map" as word excluded; "mapping" kept; "portrait" excluded
    assert "i1" not in ids and "i3" not in ids
    assert "i2" in ids and "i4" in ids
    # video with same words not affected by image-only patterns
    items2 = [(_item("v1", "a map of Mars"), "video")]
    out2 = visuals.filter_candidates(items2, CFG, set())
    assert [c["meta"]["nasa_id"] for c in out2] == ["v1"]


def test_rank_candidates_order():
    cands = [
        {"item": None, "meta": {"nasa_id": "v_nocap"}, "media_type": "video",
         "preferred": False, "has_captions": False},
        {"item": None, "meta": {"nasa_id": "v_cap"}, "media_type": "video",
         "preferred": False, "has_captions": True},
        {"item": None, "meta": {"nasa_id": "v_pref"}, "media_type": "video",
         "preferred": True, "has_captions": True},
        {"item": None, "meta": {"nasa_id": "img"}, "media_type": "image",
         "preferred": True, "has_captions": False},
    ]
    out = visuals.rank_candidates(cands, "auto")
    assert [c["meta"]["nasa_id"] for c in out] == [
        "v_pref", "v_nocap", "v_cap", "img"]
    out_v = visuals.rank_candidates(cands, "video")
    assert all(c["media_type"] == "video" for c in out_v)
    out_i = visuals.rank_candidates(cands, "image")
    assert [c["meta"]["nasa_id"] for c in out_i] == ["img"]


# ---------- QA pure checks ----------

from xuong import qa as qa_mod


def test_qa_duration():
    c = qa_mod.check_duration(60.0, 61.0, CFG)
    assert c["dat"]
    c = qa_mod.check_duration(30.0, 60.0, CFG)
    assert not c["dat"]


def test_qa_files():
    good = {"exists": True, "ok": True, "width": 1080, "height": 1920,
            "fps": 30, "n_video": 1, "n_audio": 1}
    good_ng = dict(good, width=1920, height=1080)
    assert qa_mod.check_files(good, good_ng, CFG)["dat"]
    bad = dict(good, width=720)
    assert not qa_mod.check_files(bad, good_ng, CFG)["dat"]
    no_audio = dict(good, n_audio=0)
    assert not qa_mod.check_files(good, no_audio, CFG)["dat"]


def test_qa_sound():
    assert qa_mod.check_sound(-20.0, -18.0)["dat"]
    assert not qa_mod.check_sound(-70.0, -18.0)["dat"]


def test_qa_visuals():
    visuals_ok = {"missing_scenes": [],
                  "scenes": [{"index": 1, "slot_frames": 90,
                              "segments": [{"frames": 45, "clip": "a.mp4"},
                                           {"frames": 45, "clip": "b.mp4"}]}]}
    assert qa_mod.check_visuals(visuals_ok, [])["dat"]
    vis_missing = {"missing_scenes": [3], "scenes": []}
    assert not qa_mod.check_visuals(vis_missing, [])["dat"]
    vis_bad = {"missing_scenes": [],
               "scenes": [{"index": 1, "slot_frames": 90,
                           "segments": [{"frames": 40, "clip": "a.mp4"}]}]}
    assert not qa_mod.check_visuals(vis_bad, [])["dat"]
    assert not qa_mod.check_visuals(visuals_ok, ["doc/a.mp4"])["dat"]


def test_qa_subtitles():
    assert qa_mod.check_subtitles(0.99, True, True, True, CFG)["dat"]
    assert not qa_mod.check_subtitles(0.90, True, True, True, CFG)["dat"]
    assert not qa_mod.check_subtitles(0.99, False, True, True, CFG)["dat"]
    assert not qa_mod.check_subtitles(0.99, True, False, True, CFG)["dat"]


def test_qa_sources():
    script = {"claims": [{"text": "A", "source_url": "https://x"},
                          {"text": "B", "source_url": "https://y"}]}
    fc_ok = {"items": [{"claim": "A", "verdict": "đúng"},
                       {"claim": "B", "verdict": "chưa chắc"}]}
    c = qa_mod.check_sources(script, fc_ok)
    assert c["dat"] and "chưa chắc" in c["chi_tiet"]
    fc_sai = {"items": [{"claim": "A", "verdict": "sai"},
                        {"claim": "B", "verdict": "đúng"}]}
    assert not qa_mod.check_sources(script, fc_sai)["dat"]
    fc_thieu = {"items": [{"claim": "A", "verdict": "đúng"}]}
    assert not qa_mod.check_sources(script, fc_thieu)["dat"]
    fc_sai_khac = {"items": [{"claim": "A", "verdict": "đúng"},
                             {"claim": "B", "verdict": "đúng"},
                             {"claim": "không khớp", "verdict": "sai"}]}
    assert not qa_mod.check_sources(script, fc_sai_khac)["dat"]
    assert not qa_mod.check_sources(script, None)["dat"]
    script_no_src = {"claims": [{"text": "A", "source_url": ""}]}
    assert not qa_mod.check_sources(script_no_src, fc_ok)["dat"]


def test_qa_loudness():
    assert qa_mod.check_loudness(-14.0, -2.0, -14.5, -2.0, CFG)["dat"]
    assert not qa_mod.check_loudness(-20.0, -2.0, -14.5, -2.0, CFG)["dat"]
    assert not qa_mod.check_loudness(-14.0, -2.0, -10.0, -2.0, CFG)["dat"]


def test_qa_credits():
    credits = {"visuals": [{"clip": "a.mp4", "nasa_id": "x",
                            "title": "t", "page_url": "https://images.nasa.gov/x"}]}
    assert qa_mod.check_credits(credits, 1)["dat"]
    bad = {"visuals": [{"clip": "a.mp4", "nasa_id": "", "title": "t",
                        "page_url": "u"}]}
    assert not qa_mod.check_credits(bad, 1)["dat"]
    assert not qa_mod.check_credits(None, 0)["dat"]


# ---------- clip manifest ----------

def test_clip_needs_cut():
    class FakeSrc:
        nasa_id = "n1"
        asset_url = "https://x/n1~small.mp4"
        media_type = "video"
    seg = {"start": 12.0, "frames": 75}
    sig = visuals.clip_signature(seg, FakeSrc(), None)
    assert sig == {"nasa_id": "n1", "asset_url": "https://x/n1~small.mp4",
                   "start": 12.0, "frames": 75, "media_type": "video",
                   "variant": None, "fx": 2}
    manifest = {"s01_c01.mp4": sig}
    assert not visuals.clip_needs_cut(manifest, "s01_c01.mp4", sig, True)
    # signature changed -> recut
    sig2 = visuals.clip_signature({**seg, "start": 9.0}, FakeSrc(), None)
    assert visuals.clip_needs_cut(manifest, "s01_c01.mp4", sig2, True)
    # missing file -> recut even if signature matches
    assert visuals.clip_needs_cut(manifest, "s01_c01.mp4", sig, False)
    # unknown clip -> recut
    assert visuals.clip_needs_cut(manifest, "s02_c01.mp4", sig, True)


def test_split_multiword_keeps_span_and_scene():
    from xuong.subtitles import split_multiword
    words = [{"text": "khoảng", "start": 0.0, "end": 0.3, "scene": 6},
             {"text": "3 giờ", "start": 0.3, "end": 0.8, "scene": 6}]
    out = split_multiword(words)
    assert [w["text"] for w in out] == ["khoảng", "3", "giờ"]
    assert out[1]["start"] == 0.3 and out[2]["end"] == 0.8
    assert out[1]["end"] == out[2]["start"]
    assert all(w["scene"] == 6 for w in out)


# ---------- visual_ids pins ----------

def test_visual_ids_schema():
    d = big_script()
    d["scenes"][0]["visual_ids"] = ["PIA12345", "GSFC_abc"]
    errors, _ = validate_script(d)
    assert errors == []
    d["scenes"][1]["visual_ids"] = "PIA12345"
    errors, _ = validate_script(d)
    assert any("Cảnh 2" in e and "visual_ids" in e for e in errors)
    d2 = big_script()
    d2["scenes"][0]["visual_ids"] = ["ok", ""]
    errors2, _ = validate_script(d2)
    assert any("visual_ids" in e for e in errors2)


def test_order_candidates_pins_first_bypass_filters_not_blocklist():
    pin_ok = {"item": None, "meta": {"nasa_id": "pin1",
                                     "title": "NASA podcast — would be excluded"},
              "media_type": "image", "pinned": True}
    pin_blocked = {"item": None, "meta": {"nasa_id": "pin2", "title": "t"},
                   "media_type": "video", "pinned": True}
    q1 = {"item": None, "meta": {"nasa_id": "q1", "title": "t"},
          "media_type": "video"}
    q2 = {"item": None, "meta": {"nasa_id": "q2", "title": "t"},
          "media_type": "image"}
    ordered, blocked = visuals.order_candidates(
        [pin_ok, pin_blocked], [q1, q2, pin_ok], {"pin2"})
    assert [c["meta"]["nasa_id"] for c in ordered] == ["pin1", "q1", "q2"]
    assert [p["meta"]["nasa_id"] for p in blocked] == ["pin2"]


# ---------- visual_clips (SVS direct footage) ----------

def _svs_clip(**kw):
    c = {"seg": 1,
         "url": ("https://svs.gsfc.nasa.gov/vis/a010000/"
                 "a014500/a014576/x.mp4"),
         "start": 12.0,
         "title": "NASA Black Hole Visualization",
         "credit": "NASA's Goddard Space Flight Center",
         "page_url": "https://svs.gsfc.nasa.gov/14576/"}
    c.update(kw)
    return c


def _script_with_clip(**kw):
    d = big_script()
    d["scenes"][0]["visual_clips"] = [_svs_clip(**kw)]
    return d


def test_visual_clips_valid():
    errors, _ = validate_script(_script_with_clip())
    assert errors == []


def test_visual_clips_url_domain():
    for url in ("https://example.com/a.mp4",
                "http://svs.gsfc.nasa.gov/vis/a/b.mp4"):
        errors, _ = validate_script(_script_with_clip(url=url))
        assert any("visual_clips" in e for e in errors)


def test_visual_clips_required_fields():
    for field in ("title", "credit"):
        c = _svs_clip()
        del c[field]
        d = big_script()
        d["scenes"][0]["visual_clips"] = [c]
        errors, _ = validate_script(d)
        assert any("visual_clips" in e for e in errors)
    errors, _ = validate_script(
        _script_with_clip(page_url="https://example.com/x"))
    assert any("visual_clips" in e for e in errors)


def test_visual_clips_seg():
    d = big_script()
    d["scenes"][0]["visual_clips"] = [_svs_clip(), _svs_clip()]
    errors, _ = validate_script(d)
    assert any("visual_clips" in e and "trùng" in e for e in errors)
    for bad in (0, 1.5, "1", True):
        errors, _ = validate_script(_script_with_clip(seg=bad))
        assert any("visual_clips" in e for e in errors), bad


def test_visual_clips_ranges():
    for kw in ({"speed": 0.1}, {"speed": 9}, {"projection": "fisheye"},
               {"fov": 10}, {"start": -1}):
        errors, _ = validate_script(_script_with_clip(**kw))
        assert any("visual_clips" in e for e in errors), kw


def test_flat_fov():
    hf, vf = visuals.flat_fov(100, 1920, 1080)
    assert hf == pytest.approx(100.0, abs=0.05)
    assert vf == pytest.approx(67.68, abs=0.05)
    hf, vf = visuals.flat_fov(100, 1080, 1920)
    assert hf == pytest.approx(67.68, abs=0.05)
    assert vf == pytest.approx(100.0, abs=0.05)
    assert visuals.flat_fov(90, 1000, 1000) == (90.0, 90.0)


def test_parse_svs_id():
    assert visuals.parse_svs_id(
        "https://svs.gsfc.nasa.gov/vis/a010000/a014500/a014576/x.mp4"
    ) == "14576"
    assert visuals.parse_svs_id(
        "https://svs.gsfc.nasa.gov/vis/a020000/a020300/a020308/V.mp4"
    ) == "20308"


def test_place_explicit():
    placed, extra = visuals.place_explicit(3, [{"seg": 2}])
    assert placed == {1: {"seg": 2}} and extra == []
    placed, extra = visuals.place_explicit(2, [{"seg": 3}])
    assert placed == {} and extra == [{"seg": 3}]


def test_clip_signature_keys():
    class Src:
        nasa_id = "x"
        asset_url = "u"
        media_type = "video"
    seg = {"frames": 66, "start": 3.0}
    sig = visuals.clip_signature(seg, Src(), None)
    assert set(sig) == {"nasa_id", "asset_url", "start", "frames",
                        "media_type", "variant", "fx"}
    seg_d = {"frames": 66, "nasa_id": "svs-14576", "asset_url": "u",
             "media_type": "video", "start": 3.0, "direct": True,
             "_clip": {"start": 3.0, "speed": 2.0,
                       "projection": "equirect", "fov": 100,
                       "yaw": 5, "pitch": -5}}
    sig_d = visuals.clip_signature(seg_d, None, None)
    assert {"direct", "speed", "projection", "fov", "yaw",
            "pitch"} <= set(sig_d)


def test_direct_vf():
    flat = visuals.direct_vf({"start": 5.0, "speed": 1.0},
                             (1080, 1920), 30)
    assert flat == ("scale=1080:1920:force_original_aspect_ratio=increase,"
                    "crop=1080:1920,setsar=1,fps=30")
    fast = visuals.direct_vf({"start": 5.0, "speed": 2}, (1080, 1920), 30)
    assert fast.startswith("setpts=PTS/2")
    assert ("scale=1080:1920:force_original_aspect_ratio=increase,"
            "crop=1080:1920") in fast
    eq = visuals.direct_vf({"start": 16.0, "speed": 2.0,
                            "projection": "equirect"}, (1080, 1920), 30)
    assert "v360=input=equirect:output=flat" in eq
    assert "w=1080:h=1920" in eq
    assert "v_fov=100" in eq
    assert "crop=" not in eq


def test_direct_vf_focus_x():
    fx = visuals.direct_vf({"start": 0, "focus_x": 1.0},
                           (1080, 1920), 30)
    assert "crop=1080:1920:(iw-1080)*1:(ih-1920)/2" in fx
    half = visuals.direct_vf({"start": 0, "focus_x": 0.5},
                             (1080, 1920), 30)
    assert half == visuals.direct_vf({"start": 0}, (1080, 1920), 30)
    for kw in ({"focus_x": 1.5}, {"focus_x": "0.5"}):
        errors, _ = validate_script(_script_with_clip(**kw))
        assert any("visual_clips" in e for e in errors), kw
    for good in (0, 1):
        errors, _ = validate_script(_script_with_clip(focus_x=good))
        assert errors == []
