"""Load config.toml into dataclasses."""
from __future__ import annotations

import copy
import math
import re
import shutil
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

from . import paths


class ConfigError(RuntimeError):
    pass


@dataclass
class TTSConfig:
    voice: str
    rate: str
    scene_gap: float
    tail_pad: float
    retries: int


@dataclass
class VideoConfig:
    fps: int
    doc: tuple[int, int]
    ngang: tuple[int, int]
    clip_min: float
    clip_max: float
    clip_target: float
    end_card_seconds: float
    crf: int
    preset: str


@dataclass
class VisualsConfig:
    search_page_size: int
    large_max_mb: int
    medium_max_mb: int
    image_max_mb: int
    min_source_seconds: float
    skip_head_frac: float
    skip_tail_frac: float
    min_luma: float
    face_check: bool
    image_zoom: float
    image_exclude_patterns: list[str]
    image_min_side: int
    image_min_aspect: float
    image_max_aspect: float
    exclude_patterns: list[str]
    exclude_id_regex: str
    prefer_patterns: list[str]


@dataclass
class SubtitlesConfig:
    font_name: str
    max_words: int
    max_chars: int
    break_gap: float
    size_doc: int
    size_ngang: int
    pos_y_doc: float
    pos_y_ngang: float
    outline: int
    shadow: int
    highlight_color: str


@dataclass
class AudioConfig:
    target_lufs: float
    true_peak: float
    lra: float
    music_below_voice_lu: float
    duck_threshold: float
    duck_ratio: int
    duck_attack_ms: int
    duck_release_ms: int
    sfx_enabled: bool


@dataclass
class QAConfig:
    duration_min: float
    duration_max: float
    lufs_min: float
    lufs_max: float
    subtitle_coverage_min: float


# Năm track Kevin MacLeod khai báo sẵn trong config.toml gốc; mọi file khác
# không ghi source thì mặc định là nhạc người dùng, không gán nhầm CC-BY.
_KEVIN_FILES = {"Lightless Dawn.mp3", "Interloper.mp3", "Black Vortex.mp3",
                "The Escalation.mp3", "All This.mp3"}


@dataclass
class MusicTrack:
    title: str
    file: str
    source: str = "kevin_macleod"
    artist: str = "Kevin MacLeod"

    def __post_init__(self):
        if self.source == "user" and self.artist == "Kevin MacLeod":
            self.artist = "do người dùng cung cấp"


@dataclass
class MusicConfig:
    credit_license: str
    tracks: list[MusicTrack]
    assign: dict[str, str]
    file: str | None = None
    user_artist: str | None = None


@dataclass
class WebConfig:
    host: str
    port: int


@dataclass
class LLMConfig:
    devin_bin: str
    devin_worktree: str | None = None


@dataclass
class Config:
    tts: TTSConfig
    video: VideoConfig
    visuals: VisualsConfig
    subtitles: SubtitlesConfig
    audio: AudioConfig
    qa: QAConfig
    music: MusicConfig
    web: WebConfig
    llm: LLMConfig
    ffmpeg_bin: str
    ffprobe_bin: str
    raw: dict = field(default_factory=dict)

    def music_track_for(self, slug: str) -> MusicTrack | None:
        """Priority: per-video music.file > [music.assign] > round-robin."""
        if self.music.file:
            from . import music as _music_mod  # lazy: tránh vòng import
            for t in _music_mod.available_tracks(self):
                if t.file == self.music.file:
                    return t
            # file selected but absent on disk: surface a user track so the
            # render step fails loudly instead of substituting another track
            return MusicTrack(
                title=Path(self.music.file).stem, file=self.music.file,
                source="user",
                artist=self.music.user_artist or "do người dùng cung cấp")
        title = self.music.assign.get(slug)
        if title is None:
            # round-robin over sorted slugs for unassigned videos
            slugs = paths.list_video_slugs()
            if slug in slugs and self.music.tracks:
                title = self.music.tracks[slugs.index(slug) % len(self.music.tracks)].title
        if title is None:
            return None
        for t in self.music.tracks:
            if t.title == title:
                return t
        return None


def _default_ffprobe() -> str:
    found = shutil.which("ffprobe")
    if found:
        return found
    return "/usr/local/bin/ffprobe"


def _default_ffmpeg() -> str:
    import imageio_ffmpeg

    return imageio_ffmpeg.get_ffmpeg_exe()


def load(path: Path | None = None) -> Config:
    path = path or paths.config_file()
    raw = tomllib.loads(path.read_text(encoding="utf-8"))
    return _build(raw)


def _build(raw: dict) -> Config:
    tts = raw["tts"]
    vid = raw["video"]
    vis = raw["visuals"]
    sub = raw["subtitles"]
    aud = raw["audio"]
    qa = raw["qa"]
    mus = raw["music"]
    web = raw["web"]
    llm = raw.get("llm", {})

    return Config(
        tts=TTSConfig(
            voice=tts["voice"],
            rate=tts["rate"],
            scene_gap=float(tts["scene_gap"]),
            tail_pad=float(tts["tail_pad"]),
            retries=int(tts["retries"]),
        ),
        video=VideoConfig(
            fps=int(vid["fps"]),
            doc=tuple(vid["doc"]),
            ngang=tuple(vid["ngang"]),
            clip_min=float(vid["clip_min"]),
            clip_max=float(vid["clip_max"]),
            clip_target=float(vid["clip_target"]),
            end_card_seconds=float(vid["end_card_seconds"]),
            crf=int(vid["crf"]),
            preset=vid["preset"],
        ),
        visuals=VisualsConfig(
            search_page_size=int(vis["search_page_size"]),
            large_max_mb=int(vis["large_max_mb"]),
            medium_max_mb=int(vis["medium_max_mb"]),
            image_max_mb=int(vis["image_max_mb"]),
            min_source_seconds=float(vis["min_source_seconds"]),
            skip_head_frac=float(vis["skip_head_frac"]),
            skip_tail_frac=float(vis["skip_tail_frac"]),
            min_luma=float(vis["min_luma"]),
            face_check=bool(vis["face_check"]),
            image_zoom=float(vis["image_zoom"]),
            image_exclude_patterns=list(vis.get("image_exclude_patterns", [])),
            image_min_side=int(vis.get("image_min_side", 0)),
            image_min_aspect=float(vis.get("image_min_aspect", 0.0)),
            image_max_aspect=float(vis.get("image_max_aspect", 99.0)),
            exclude_patterns=list(vis["exclude_patterns"]),
            exclude_id_regex=vis["exclude_id_regex"],
            prefer_patterns=list(vis["prefer_patterns"]),
        ),
        subtitles=SubtitlesConfig(
            font_name=sub["font_name"],
            max_words=int(sub["max_words"]),
            max_chars=int(sub["max_chars"]),
            break_gap=float(sub["break_gap"]),
            size_doc=int(sub["size_doc"]),
            size_ngang=int(sub["size_ngang"]),
            pos_y_doc=float(sub["pos_y_doc"]),
            pos_y_ngang=float(sub["pos_y_ngang"]),
            outline=int(sub["outline"]),
            shadow=int(sub["shadow"]),
            highlight_color=sub["highlight_color"],
        ),
        audio=AudioConfig(
            target_lufs=float(aud["target_lufs"]),
            true_peak=float(aud["true_peak"]),
            lra=float(aud["lra"]),
            music_below_voice_lu=float(aud["music_below_voice_lu"]),
            duck_threshold=float(aud["duck_threshold"]),
            duck_ratio=int(aud["duck_ratio"]),
            duck_attack_ms=int(aud["duck_attack_ms"]),
            duck_release_ms=int(aud["duck_release_ms"]),
            sfx_enabled=bool(aud["sfx_enabled"]),
        ),
        qa=QAConfig(
            duration_min=float(qa["duration_min"]),
            duration_max=float(qa["duration_max"]),
            lufs_min=float(qa["lufs_min"]),
            lufs_max=float(qa["lufs_max"]),
            subtitle_coverage_min=float(qa["subtitle_coverage_min"]),
        ),
        music=MusicConfig(
            credit_license=mus["credit_license"],
            tracks=[MusicTrack(
                title=t["title"], file=t["file"],
                source=t.get("source") or (
                    "kevin_macleod" if t["file"] in _KEVIN_FILES
                    else "user"),
                artist=t.get("artist") or (
                    "Kevin MacLeod"
                    if t.get("source") == "kevin_macleod"
                    or (t.get("source") is None
                        and t["file"] in _KEVIN_FILES)
                    else "do người dùng cung cấp"))
                for t in mus.get("tracks", [])],
            assign=dict(mus.get("assign", {})),
            file=mus.get("file"),
            user_artist=mus.get("user_artist"),
        ),
        web=WebConfig(host=web["host"], port=int(web["port"])),
        llm=LLMConfig(devin_bin=llm.get("devin_bin", "devin"),
                      devin_worktree=llm.get("devin_worktree")),
        ffmpeg_bin=raw.get("ffmpeg_bin") or _default_ffmpeg(),
        ffprobe_bin=raw.get("ffprobe_bin") or _default_ffprobe(),
        raw=raw,
    )


# ---------- per-video overrides (videos/<slug>/config.toml) ----------

_OVERRIDE_ALLOW: dict[str, set[str]] = {
    "tts": {"rate", "voice"},
    "audio": set(AudioConfig.__dataclass_fields__),
    "subtitles": set(SubtitlesConfig.__dataclass_fields__),
    "music": {"file"},
}

_RATE_RE = re.compile(r"^[+-]\d{1,3}%$")
_VOICE_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_ASS_COLOR_RE = re.compile(r"^&H[0-9A-Fa-f]{8}$")
_MUSIC_EXTS = {".mp3", ".m4a", ".wav"}

# sane bounds for numeric overrides (min, max); int-only fields use int bounds
_NUMERIC_RULES: dict[tuple[str, str], tuple[float, float]] = {
    ("audio", "target_lufs"): (-60.0, 0.0),
    ("audio", "true_peak"): (-10.0, 0.0),
    ("audio", "lra"): (0.0, 60.0),
    ("audio", "music_below_voice_lu"): (0.0, 60.0),
    ("audio", "duck_threshold"): (0.0, 1.0),
    ("audio", "duck_ratio"): (1.0, 100.0),
    ("audio", "duck_attack_ms"): (0.0, 2000.0),
    ("audio", "duck_release_ms"): (0.0, 60000.0),
    ("subtitles", "max_words"): (1, 10),
    ("subtitles", "max_chars"): (1, 80),
    ("subtitles", "break_gap"): (0.0, 2.0),
    ("subtitles", "size_doc"): (8, 400),
    ("subtitles", "size_ngang"): (8, 400),
    ("subtitles", "pos_y_doc"): (0.0, 1.0),
    ("subtitles", "pos_y_ngang"): (0.0, 1.0),
    ("subtitles", "outline"): (0, 30),
    ("subtitles", "shadow"): (0, 30),
}


def _has_ctrl(text: str) -> bool:
    return any(ord(c) < 32 or ord(c) == 127 for c in text)


def _check_str(section: str, key: str, value) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"cấu hình riêng [{section}] '{key}' phải là chuỗi không rỗng")
    if _has_ctrl(value):
        raise ConfigError(f"cấu hình riêng [{section}] '{key}' chứa ký tự điều khiển")
    return value


def check_music_filename(name) -> str:
    """Safe on-disk basename for a user-supplied audio file."""
    if not isinstance(name, str):
        raise ConfigError("[music] 'file' phải là chuỗi tên file")
    if (not name or name != name.strip() or name.startswith(".")
            or ".." in name or "/" in name or "\\" in name or _has_ctrl(name)):
        raise ConfigError(f"[music] 'file' '{name}' không phải tên file hợp lệ")
    if Path(name).suffix.lower() not in _MUSIC_EXTS:
        raise ConfigError(f"[music] 'file' '{name}' phải là .mp3/.m4a/.wav")
    p = paths.music_dir() / name
    if p.is_symlink():
        raise ConfigError(f"[music] 'file' '{name}' là symlink — không cho phép")
    return name


def validate_overrides(raw: dict) -> dict:
    """Validate a per-video override table; return a cleaned dict."""
    if not isinstance(raw, dict):
        raise ConfigError("config.toml của video phải là bảng TOML")
    out: dict[str, dict] = {}
    for section, kv in raw.items():
        if section not in _OVERRIDE_ALLOW:
            raise ConfigError(f"config.toml của video: mục '[{section}]' không được phép đổi")
        if not isinstance(kv, dict):
            raise ConfigError(f"config.toml của video: '[{section}]' phải là bảng")
        allowed = _OVERRIDE_ALLOW[section]
        cleaned: dict = {}
        for key, value in kv.items():
            if key not in allowed:
                raise ConfigError(
                    f"config.toml của video: khoá '{section}.{key}' không được phép đổi")
            if section == "tts" and key == "rate":
                if not isinstance(value, str) or not _RATE_RE.match(value):
                    raise ConfigError(
                        f"[tts] 'rate' phải dạng '+N%'/'-N%', nhận {value!r}")
                pct = int(value[:-1])
                if not -50 <= pct <= 100:
                    raise ConfigError(f"[tts] 'rate' {value!r} ngoài khoảng -50%..+100%")
            elif section == "tts" and key == "voice":
                value = _check_str(section, key, value)
                if not _VOICE_RE.match(value):
                    raise ConfigError(f"[tts] 'voice' '{value}' không hợp lệ")
            elif section == "music" and key == "file":
                value = check_music_filename(value)
            elif (section, key) == ("audio", "sfx_enabled"):
                if not isinstance(value, bool):
                    raise ConfigError(f"[audio] 'sfx_enabled' phải là true/false")
            elif (section, key) in _NUMERIC_RULES:
                if isinstance(value, bool) or not isinstance(value, (int, float)):
                    raise ConfigError(f"[{section}] '{key}' phải là số")
                if not math.isfinite(value):
                    raise ConfigError(f"[{section}] '{key}' phải là số hữu hạn")
                lo, hi = _NUMERIC_RULES[(section, key)]
                if not lo <= value <= hi:
                    raise ConfigError(
                        f"[{section}] '{key}' = {value} ngoài khoảng {lo}..{hi}")
            elif section == "subtitles" and key == "highlight_color":
                value = _check_str(section, key, value)
                if not _ASS_COLOR_RE.match(value):
                    raise ConfigError(
                        f"[subtitles] 'highlight_color' phải dạng '&HAABBGGRR'")
            else:
                value = _check_str(section, key, value)
            cleaned[key] = value
        if cleaned:
            out[section] = cleaned
    return out


def for_video(cfg: Config, vdir: Path) -> Config:
    """Config with this video's config.toml merged over the allowlist."""
    vf = Path(vdir) / "config.toml"
    if not vf.exists():
        return cfg
    raw_ov = tomllib.loads(vf.read_text(encoding="utf-8"))
    validated = validate_overrides(raw_ov)
    if not validated:
        return cfg
    raw = copy.deepcopy(cfg.raw)
    for section, kv in validated.items():
        raw.setdefault(section, {})
        if not isinstance(raw[section], dict):
            raw[section] = {}
        raw[section].update(kv)
    return _build(raw)


def _toml_value(v) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, float):
        return repr(v)
    if isinstance(v, int):
        return str(v)
    if isinstance(v, str):
        return '"' + v.replace("\\", "\\\\").replace('"', '\\"') + '"'
    raise ConfigError(f"Không ghi được giá trị TOML: {v!r}")


def save_video_settings(vdir: Path, updates: dict) -> Path:
    """Merge updates into videos/<slug>/config.toml, preserving other fields.

    updates keys: 'rate'/'voice' -> [tts], 'music_file' -> [music], or
    '<section>.<key>' for any allowed key. None deletes the key.
    """
    vf = Path(vdir) / "config.toml"
    raw_ov = tomllib.loads(vf.read_text(encoding="utf-8")) if vf.exists() else {}
    merged = validate_overrides(raw_ov) if raw_ov else {}
    inc: dict[str, dict] = {}
    for key, value in updates.items():
        if key in ("rate", "voice"):
            sec, k = "tts", key
        elif key == "music_file":
            sec, k = "music", "file"
        elif "." in key:
            sec, k = key.split(".", 1)
        else:
            raise ConfigError(f"Khoá cài đặt không biết: {key!r}")
        if sec not in _OVERRIDE_ALLOW or k not in _OVERRIDE_ALLOW[sec]:
            raise ConfigError(f"Khoá cài đặt không được phép: {sec}.{k}")
        inc.setdefault(sec, {})[k] = value
    # validate incoming values by round-tripping through the validator
    validate_overrides({s: {k: v for k, v in kv.items() if v is not None}
                        for s, kv in inc.items()})
    for sec, kv in inc.items():
        merged.setdefault(sec, {})
        for k, v in kv.items():
            if v is None:
                merged[sec].pop(k, None)
            else:
                merged[sec][k] = v
    merged = {s: kv for s, kv in merged.items() if kv}
    lines = ["# Cấu hình riêng của video này (chỉ các mục được phép đổi)", ""]
    for section in ("tts", "audio", "subtitles", "music"):
        kv = merged.get(section)
        if not kv:
            continue
        lines.append(f"[{section}]")
        for k, v in kv.items():
            lines.append(f"{k} = {_toml_value(v)}")
        lines.append("")
    vf.write_text("\n".join(lines), encoding="utf-8")
    return vf
