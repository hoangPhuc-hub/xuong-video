"""Mix voice + ducked music, two-pass loudnorm, measure with ebur128."""
from __future__ import annotations

import json
import re
from pathlib import Path

from . import ff
from .config import Config

_LOUDNORM_JSON_RE = re.compile(r"\{[^{}]*\"input_i\"[^{}]*\}", re.S)


def _parse_loudnorm(stderr: str) -> dict:
    m = _LOUDNORM_JSON_RE.search(stderr)
    if not m:
        raise ff.FFError("Không đọc được kết quả loudnorm pass 1")
    return json.loads(m.group(0))


def _parse_ebur128(stderr: str) -> dict:
    ints = re.findall(r"I:\s+(-?[\d.]+)\s+LUFS", stderr)
    peaks = re.findall(r"Peak:\s+(-?[\d.]+)\s+dBFS", stderr)
    return {
        "integrated_lufs": float(ints[-1]) if ints else None,
        "true_peak": float(peaks[-1]) if peaks else None,
    }


def measure_file_loudness(cfg: Config, path: Path) -> dict:
    proc = ff.run([cfg.ffmpeg_bin, "-hide_banner", "-i", str(path),
                   "-af", "ebur128=peak=true", "-f", "null", "-"])
    return _parse_ebur128(proc.stderr)


def measure_mean_volume(cfg: Config, path: Path) -> float | None:
    proc = ff.run([cfg.ffmpeg_bin, "-hide_banner", "-i", str(path),
                   "-af", "volumedetect", "-f", "null", "-"])
    m = re.findall(r"mean_volume:\s+(-?[\d.]+)\s+dB", proc.stderr)
    return float(m[-1]) if m else None


def build_mix(vdir: Path, cfg: Config, total_seconds: float,
              music_file: Path | None, log=print) -> dict:
    """voice.wav + music -> mix.wav (48k stereo, total+end_card length)."""
    audio_dir = vdir / "audio"
    T = total_seconds + cfg.video.end_card_seconds
    ac = cfg.audio
    premix = audio_dir / "premix.wav"
    mix = audio_dir / "mix.wav"

    music_gain_db = None
    levels = {}
    if music_file and music_file.exists():
        strip = "silenceremove=start_periods=1:start_threshold=-45dB"
        voice_lufs = measure_file_loudness(cfg, audio_dir / "voice.wav")["integrated_lufs"]
        p = ff.run([cfg.ffmpeg_bin, "-hide_banner", "-t", f"{T + 30:.0f}",
                    "-i", str(music_file),
                    "-af", f"{strip},atrim=0:{T:.4f},ebur128", "-f", "null", "-"])
        music_lufs = _parse_ebur128(p.stderr)["integrated_lufs"]
        if voice_lufs is None or music_lufs is None:
            raise ff.FFError("Không đo được độ to của giọng hoặc nhạc")
        music_gain_db = round(voice_lufs - ac.music_below_voice_lu - music_lufs, 2)
        levels = {"voice_lufs": voice_lufs, "music_raw_lufs": music_lufs,
                  "music_gain_db": music_gain_db}
        graph = (
            f"[0:a]apad=whole_dur={T:.4f},asplit=2[voice][key];"
            f"[1:a]silenceremove=start_periods=1:start_threshold=-45dB,"
            f"atrim=0:{T:.4f},asetpts=PTS-STARTPTS,"
            f"volume={music_gain_db}dB,"
            f"afade=t=in:st=0:d=1.0,"
            f"afade=t=out:st={T - 2.5:.4f}:d=2.5[mus];"
            f"[mus][key]sidechaincompress=threshold={ac.duck_threshold}"
            f":ratio={ac.duck_ratio}:attack={ac.duck_attack_ms}"
            f":release={ac.duck_release_ms}[ducked];"
            f"[voice][ducked]amix=inputs=2:normalize=0[premix]"
        )
        ff.ffmpeg(cfg, [
            "-i", "voice.wav",
            "-stream_loop", "-1", "-i", str(music_file),
            "-filter_complex", graph, "-map", "[premix]",
            "-ar", "48000", "-ac", "2", str(premix),
        ], cwd=audio_dir)
    else:
        ff.ffmpeg(cfg, [
            "-i", "voice.wav",
            "-af", f"apad=whole_dur={T:.4f}",
            "-ar", "48000", "-ac", "2", str(premix),
        ], cwd=audio_dir)

    norm = (f"I={ac.target_lufs}:TP={ac.true_peak}:LRA={ac.lra}")
    p1 = ff.run([cfg.ffmpeg_bin, "-hide_banner", "-i", str(premix),
                 "-af", f"loudnorm={norm}:print_format=json",
                 "-f", "null", "-"])
    measured = _parse_loudnorm(p1.stderr)

    norm2 = (
        f"loudnorm={norm}"
        f":measured_I={measured['input_i']}"
        f":measured_TP={measured['input_tp']}"
        f":measured_LRA={measured['input_lra']}"
        f":measured_thresh={measured['input_thresh']}"
        f":offset={measured['target_offset']}"
        f":linear=true"
    )
    ff.ffmpeg(cfg, ["-i", str(premix), "-af", norm2,
                    "-ar", "48000", "-ac", "2", str(mix)])

    ebur = measure_file_loudness(cfg, mix)
    mix_json = {
        "length_seconds": T,
        "music": music_file.name if music_file else None,
        "levels": levels,
        "loudnorm_pass1": measured,
        "ebur128_mix": ebur,
    }
    (audio_dir / "mix.json").write_text(
        json.dumps(mix_json, ensure_ascii=False, indent=2), encoding="utf-8")
    log(f"  mix: {T:.1f}s, độ to sau loudnorm: {ebur.get('integrated_lufs')} LUFS")
    return mix_json
