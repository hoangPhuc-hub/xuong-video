"""TTS via edge-tts: per-scene mp3 + word timings, then voice.wav + timeline.json."""
from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path

import edge_tts

from . import ff
from .config import Config
from .timing import build_timeline, distribute_words

BACKOFF_S = [2, 4, 8, 16, 30, 30]
NS100 = 10_000_000


class TTSError(RuntimeError):
    pass


async def _synth(text: str, voice: str, rate: str, boundary: str):
    audio = bytearray()
    events: list[dict] = []
    comm = edge_tts.Communicate(text, voice, rate=rate, boundary=boundary)
    async for chunk in comm.stream():
        t = chunk.get("type")
        if t == "audio":
            audio += chunk["data"]
        elif t in ("WordBoundary", "SentenceBoundary"):
            events.append(chunk)
    return bytes(audio), events


def _synth_with_retries(text: str, voice: str, rate: str, boundary: str,
                        retries: int) -> tuple[bytes, list[dict]]:
    last: Exception | None = None
    for attempt in range(retries + 1):
        try:
            audio, events = asyncio.run(_synth(text, voice, rate, boundary))
            if audio:
                return audio, events
            last = TTSError("Không nhận được audio")
        except Exception as e:  # edge-tts raises various connection errors
            last = e
        if attempt < retries:
            time.sleep(BACKOFF_S[min(attempt, len(BACKOFF_S) - 1)])
    raise TTSError(f"TTS thất bại sau {retries + 1} lần thử: {last}")


def _words_from_events(events: list[dict]) -> list[dict]:
    words = []
    for ev in events:
        text = (ev.get("text") or "").strip()
        if not text:
            continue
        start = ev["offset"] / NS100
        end = (ev["offset"] + ev.get("duration", 0)) / NS100
        words.append({"text": text, "start": round(start, 4), "end": round(end, 4)})
    return words


def _words_from_sentences(events: list[dict]) -> list[dict]:
    words: list[dict] = []
    for ev in events:
        text = (ev.get("text") or "").strip()
        if not text:
            continue
        start = ev["offset"] / NS100
        end = (ev["offset"] + ev.get("duration", 0)) / NS100
        words.extend(distribute_words(text, start, end))
    return words


def synthesize_scenes(script: dict, vdir: Path, cfg: Config,
                      log=print) -> dict:
    """Generate scene mp3s, words.json files, timeline.json and voice.wav."""
    audio_dir = vdir / "audio"
    audio_dir.mkdir(parents=True, exist_ok=True)
    scenes = script["scenes"]
    timeline_input = []

    for i, scene in enumerate(scenes, start=1):
        text = scene["narration"]
        mp3 = audio_dir / f"scene_{i:02d}.mp3"
        words_json = audio_dir / f"scene_{i:02d}.words.json"

        meta = None
        if mp3.exists() and words_json.exists():
            cached = json.loads(words_json.read_text(encoding="utf-8"))
            if (cached.get("narration") == text
                    and cached.get("voice") == cfg.tts.voice
                    and cached.get("rate") == cfg.tts.rate):
                meta = cached
                log(f"  cảnh {i}: đã có audio, bỏ qua TTS")
        if meta is None:
            audio, events = _synth_with_retries(
                text, cfg.tts.voice, cfg.tts.rate, "WordBoundary", cfg.tts.retries
            )
            words = _words_from_events(events)
            method = "word_boundary"
            if not words:
                audio, events = _synth_with_retries(
                    text, cfg.tts.voice, cfg.tts.rate, "SentenceBoundary",
                    cfg.tts.retries,
                )
                words = _words_from_sentences(events)
                method = "sentence_chars" if words else "scene_chars"
            mp3.write_bytes(audio)
            if not words:
                duration = ff.probe_duration(cfg, mp3)
                words = distribute_words(text, 0.0, duration)
            meta = {"method": method, "words": words, "narration": text,
                    "voice": cfg.tts.voice, "rate": cfg.tts.rate}
            words_json.write_text(
                json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            log(f"  cảnh {i}: TTS xong ({method}, {len(words)} từ)")
            time.sleep(0.5)

        file_duration = ff.probe_duration(cfg, mp3)
        timeline_input.append(
            {
                "index": i,
                "file": mp3.name,
                "file_duration": file_duration,
                "method": meta["method"],
                "words": meta["words"],
            }
        )

    timeline = build_timeline(
        timeline_input, cfg.video.fps, cfg.tts.scene_gap, cfg.tts.tail_pad
    )
    (audio_dir / "timeline.json").write_text(
        json.dumps(timeline, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    build_voice_track(timeline, audio_dir, cfg)
    return timeline


def build_voice_track(timeline: dict, audio_dir: Path, cfg: Config) -> Path:
    """Concatenate scene audio into voice.wav (48 kHz stereo)."""
    scenes = timeline["scenes"]
    inputs: list[str] = []
    for s in scenes:
        inputs += ["-i", s["file"]]
    parts = []
    labels = []
    for i, s in enumerate(scenes):
        eff = s["eff"]
        slot = s["slot_frames"] / timeline["fps"]
        chain = f"[{i}:a]atrim=0:{eff:.4f},asetpts=PTS-STARTPTS"
        if eff > 0.021:
            chain += f",afade=t=out:st={eff - 0.02:.4f}:d=0.02"
        chain += f",apad,atrim=0:{slot:.4f}[a{i}]"
        parts.append(chain)
        labels.append(f"[a{i}]")
    n = len(scenes)
    parts.append(
        "".join(labels)
        + f"concat=n={n}:v=0:a=1,aformat=sample_rates=48000:channel_layouts=stereo[out]"
    )
    ff.ffmpeg(
        cfg,
        inputs
        + ["-filter_complex", ";".join(parts), "-map", "[out]",
           "-ar", "48000", "-ac", "2", "voice.wav"],
        cwd=audio_dir,
    )
    return audio_dir / "voice.wav"
