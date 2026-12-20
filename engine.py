#!/usr/bin/env python3
"""Generic, Project-Agnostic YouTube Tutorial Studio Engine.

Works for any web app, SaaS product, or documentation walkthrough:
  - Parameterized BrandTheme (name, logo_letter, accent_color, website)
  - Audio-first TTS: local Apple Silicon MLX Kokoro-82M or free edge-tts
  - Pronunciation map (applied to TTS only; .srt subtitles keep clean spelling)
  - 1080p Playwright recorder with brand-themed animated cursor, click ripples,
    spotlight highlights, floating chapter badges, and zero-error API gate
  - FFmpeg YouTube mastering (studio voice EQ, compression, optional auto-ducked
    background music, -14 LUFS loudness, +faststart H.264/AAC)
  - Automatic .srt subtitles, YouTube chapters/description, and 1280x720 thumbnail.
"""

from __future__ import annotations

import asyncio
import base64
import concurrent.futures
import hashlib
import html as html_lib
import json
import math
import os
import re
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable

if TYPE_CHECKING:
    from playwright.sync_api import Browser, Locator, Page


DEFAULT_KOKORO_VOICE = "af_heart"
DEFAULT_EDGE_EN_VOICE = "en-IN-NeerjaExpressiveNeural"
DEFAULT_EDGE_HI_VOICE = "hi-IN-SwaraNeural"
KOKORO_MODEL_ID = "mlx-community/Kokoro-82M-bf16"
QWEN3_MODEL_ID = "mlx-community/Qwen3-TTS-12Hz-1.7B-VoiceDesign-4bit"
DEFAULT_WHISPER_MODEL = "mlx-community/whisper-large-v3-turbo"
_VIDEOTOOLBOX_AVAILABLE: bool | None = None


def _has_videotoolbox_h264() -> bool:
    """Return True if FFmpeg exposes h264_videotoolbox (Apple Silicon hardware H.264)."""
    global _VIDEOTOOLBOX_AVAILABLE
    if _VIDEOTOOLBOX_AVAILABLE is not None:
        return _VIDEOTOOLBOX_AVAILABLE
    try:
        res = subprocess.run(
            ["ffmpeg", "-hide_banner", "-encoders"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        _VIDEOTOOLBOX_AVAILABLE = "h264_videotoolbox" in (res.stdout or "")
    except Exception:
        _VIDEOTOOLBOX_AVAILABLE = False
    return _VIDEOTOOLBOX_AVAILABLE


def get_h264_encoder_args(*, quality: str = "standard") -> list[str]:
    """Return FFmpeg H.264 encoder flags, preferring Apple Silicon h264_videotoolbox when available.

    Set TUTORIAL_STUDIO_HWACCEL=0 to force software libx264.
    """
    env = os.environ.get("TUTORIAL_STUDIO_HWACCEL", "auto").strip().lower()
    use_hw = env not in {"0", "false", "no", "off"} and _has_videotoolbox_h264()
    if use_hw:
        if quality == "high":
            return [
                "-c:v", "h264_videotoolbox",
                "-b:v", "12M", "-maxrate", "16M", "-bufsize", "24M",
                "-allow_sw", "1", "-pix_fmt", "yuv420p",
            ]
        return [
            "-c:v", "h264_videotoolbox",
            "-b:v", "7M", "-maxrate", "10M", "-bufsize", "14M",
            "-allow_sw", "1", "-pix_fmt", "yuv420p",
        ]
    crf = "14" if quality == "high" else "18"
    return ["-c:v", "libx264", "-preset", "fast", "-crf", crf, "-pix_fmt", "yuv420p"]


def run_video_qa_checks(
    video_path: Path,
    *,
    black_min_dur: float = 1.2,
    freeze_min_dur: float = 4.0,
) -> dict[str, Any]:
    """Inspect a rendered MP4 using FFmpeg blackdetect and freezedetect filters."""
    vf = f"blackdetect=d={black_min_dur:.2f}:pix_th=0.05,freezedetect=n=0.002:d={freeze_min_dur:.2f}"
    try:
        res = subprocess.run(
            ["ffmpeg", "-hide_banner", "-v", "info", "-i", str(video_path), "-vf", vf, "-an", "-f", "null", "-"],
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
    except Exception as exc:
        return {"ok": True, "error": str(exc), "black_segments": [], "freeze_segments": []}

    stderr = res.stderr or ""
    black_segments: list[dict[str, float]] = []
    for m in re.finditer(
        r"black_start:([\d.]+)\s+black_end:([\d.]+)\s+black_duration:([\d.]+)",
        stderr,
    ):
        black_segments.append(
            {
                "start": float(m.group(1)),
                "end": float(m.group(2)),
                "duration": float(m.group(3)),
            }
        )

    freeze_segments: list[dict[str, float]] = []
    cur_start: float | None = None
    for line in stderr.splitlines():
        ms = re.search(r"freeze_start:\s*([\d.]+)", line)
        if ms:
            cur_start = float(ms.group(1))
        md = re.search(r"freeze_duration:\s*([\d.]+)", line)
        if md and cur_start is not None:
            dur = float(md.group(1))
            freeze_segments.append({"start": cur_start, "end": cur_start + dur, "duration": dur})
            cur_start = None
    return {
        "ok": len(black_segments) == 0,
        "black_segments": black_segments,
        "freeze_segments": freeze_segments,
    }


def extract_word_timestamps_whisper(
    audio_path: Path,
    *,
    model_id: str = DEFAULT_WHISPER_MODEL,
    cache_dir: Path | None = None,
) -> list[dict[str, Any]]:
    """Extract word-level timestamps using mlx-whisper (with SHA-256 JSON sidecar cache)."""
    if not audio_path.exists():
        return []
    try:
        import mlx_whisper  # type: ignore[import-not-found]
    except ImportError:
        return []

    digest = hashlib.sha256(audio_path.read_bytes() + model_id.encode("utf-8")).hexdigest()[:16]
    cache_file = (cache_dir or audio_path.parent) / f"{audio_path.stem}.words.{digest}.json"
    if cache_file.exists():
        try:
            data = json.loads(cache_file.read_text(encoding="utf-8"))
            if isinstance(data, list):
                return data
        except Exception:
            pass

    result = mlx_whisper.transcribe(
        str(audio_path),
        path_or_hf_repo=model_id,
        word_timestamps=True,
        verbose=False,
    )
    words: list[dict[str, Any]] = []
    for seg in result.get("segments") or []:
        for w in seg.get("words") or []:
            tok = str(w.get("word") or "").strip()
            if not tok:
                continue
            start_s = float(w.get("start", 0.0))
            end_s = float(w.get("end", start_s + 0.1))
            if end_s <= start_s:
                end_s = start_s + 0.08
            words.append({"word": tok, "start": start_s, "end": end_s})

    try:
        tmp = cache_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(words), encoding="utf-8")
        os.replace(tmp, cache_file)
    except Exception:
        pass
    return words


def build_karaoke_cues_from_words(
    words: list[dict[str, Any]],
    *,
    offset_sec: float = 0.0,
    max_words_per_cue: int = 5,
    max_chars_per_cue: int = 34,
) -> list[dict[str, Any]]:
    """Group word timestamps into active-word karaoke caption frames."""
    if not words:
        return []
    groups: list[list[dict[str, Any]]] = []
    cur: list[dict[str, Any]] = []
    cur_chars = 0
    for w in words:
        tok = str(w["word"]).strip()
        if not tok:
            continue
        add_len = len(tok) + (1 if cur else 0)
        if cur and (len(cur) >= max_words_per_cue or cur_chars + add_len > max_chars_per_cue):
            groups.append(cur)
            cur = []
            cur_chars = 0
        cur.append(w)
        cur_chars += len(tok) + (1 if len(cur) > 1 else 0)
        if tok.endswith((".", "!", "?", "।")) and len(cur) >= 2:
            groups.append(cur)
            cur = []
            cur_chars = 0
    if cur:
        groups.append(cur)

    frames: list[dict[str, Any]] = []
    for grp in groups:
        grp_texts = [str(x["word"]).strip() for x in grp]
        for idx, item in enumerate(grp):
            start_s = offset_sec + float(item["start"])
            if idx + 1 < len(grp):
                end_s = offset_sec + max(float(item["end"]), float(grp[idx + 1]["start"]))
            else:
                end_s = offset_sec + float(item["end"]) + 0.06
            if end_s <= start_s:
                end_s = start_s + 0.08
            frames.append(
                {
                    "start": start_s,
                    "end": end_s,
                    "words": grp_texts,
                    "active_idx": idx,
                }
            )
    # Clamp consecutive frames so no two karaoke pills ever overlap visually.
    for i in range(len(frames) - 1):
        nxt_start = float(frames[i + 1]["start"])
        if float(frames[i]["end"]) > nxt_start:
            frames[i]["end"] = max(float(frames[i]["start"]) + 0.02, nxt_start)
    return frames


def build_karaoke_timeline(
    *,
    intro_audio: Path | None,
    intro_duration: float,
    outro_audio: Path | None,
    outro_start: float,
    outro_duration: float,
    scenes: list[RecordedScene],
    cache_dir: Path | None = None,
    model_id: str = DEFAULT_WHISPER_MODEL,
) -> list[dict[str, Any]]:
    """Build combined word-level karaoke cues for intro, scenes, and outro via mlx-whisper."""
    all_frames: list[dict[str, Any]] = []
    if intro_audio is not None and intro_duration > 0:
        w = extract_word_timestamps_whisper(intro_audio, model_id=model_id, cache_dir=cache_dir)
        all_frames.extend(build_karaoke_cues_from_words(w, offset_sec=0.30))
    for sc in scenes:
        w = extract_word_timestamps_whisper(sc.audio_path, model_id=model_id, cache_dir=cache_dir)
        all_frames.extend(build_karaoke_cues_from_words(w, offset_sec=intro_duration + sc.start_sec))
    if outro_audio is not None and outro_duration > 0:
        w = extract_word_timestamps_whisper(outro_audio, model_id=model_id, cache_dir=cache_dir)
        all_frames.extend(build_karaoke_cues_from_words(w, offset_sec=outro_start + 0.30))
    return all_frames
DEFAULT_QWEN3_INSTRUCT = (
    "Warm, confident, natural Indian English female presenter, "
    "clear studio articulation, smooth conversational pacing, upbeat and friendly tone."
)

KOKORO_VOICES: tuple[tuple[str, str], ...] = (
    ("af_heart", "Warm female English (default)"),
    ("af_bella", "Bright female English"),
    ("am_michael", "Clear deep male English"),
    ("bf_emma", "Crisp British female English"),
    ("bm_george", "British male English"),
    ("hf_alpha", "Local offline Hindi female"),
)

EDGE_VOICES: tuple[tuple[str, str], ...] = (
    (DEFAULT_EDGE_EN_VOICE, "Expressive Indian English female (default)"),
    ("en-IN-PrabhatNeural", "Indian English male"),
    (DEFAULT_EDGE_HI_VOICE, "Natural conversational Hindi female"),
    ("hi-IN-MadhurNeural", "Natural Hindi male"),
)

STUDIO_VOX_FILTERS = (
    "highpass=f=85,"
    "equalizer=f=220:width_type=o:width=1.2:g=1.4,"
    "equalizer=f=3200:width_type=o:width=1.2:g=1.8,"
    "acompressor=threshold=-18dB:ratio=1.8:attack=25:release=250:knee=6"
)
LOUDNORM_FILTER = "loudnorm=I=-14:TP=-1.5:LRA=11"


def _measure_two_pass_loudnorm(audio_path: Path, af_prefix: str | None = None) -> str:
    """Measure audio loudness in pass 1 and return a constant-gain linear=true loudnorm filter."""
    af = f"{af_prefix},{LOUDNORM_FILTER}:print_format=json" if af_prefix else f"{LOUDNORM_FILTER}:print_format=json"
    proc = subprocess.run(
        ["ffmpeg", "-y", "-i", str(audio_path), "-af", af, "-f", "null", "-"],
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        return LOUDNORM_FILTER
    match = re.search(r"\{[^{}]*\"input_i\"[^{}]*\}", proc.stderr, re.DOTALL)
    if not match:
        return LOUDNORM_FILTER
    try:
        m = json.loads(match.group(0))
        return (
            f"{LOUDNORM_FILTER}:"
            f"measured_I={m['input_i']}:measured_TP={m['input_tp']}:"
            f"measured_LRA={m['input_lra']}:measured_thresh={m['input_thresh']}:"
            f"offset={m['target_offset']}:linear=true:print_format=summary"
        )
    except Exception:
        return LOUDNORM_FILTER

_CSS_COLOR_RE = re.compile(
    r"^(#[0-9a-fA-F]{3,8}|(?:rgb|rgba|hsl|hsla)\([0-9.,%\s/]+\)|[a-zA-Z]{3,24})$"
)


@dataclass
class BrandTheme:
    name: str = "Product Studio"
    tagline: str = "Product Walkthrough"
    logo_letter: str = "P"
    logo_path: str = ""
    accent_color: str = "#2563eb"
    accent_dark: str = "#1d4ed8"
    website: str = "https://example.com"


@dataclass
class SceneSpec:
    id: str
    chapter_num: str
    title: str
    subtitle: str
    narration: str
    action: Callable[["StudioPage"], None]
    post_pause_sec: float = 0.65


@dataclass
class RecordedScene:
    spec: SceneSpec
    audio_path: Path
    audio_duration: float
    start_sec: float = 0.0
    end_sec: float = 0.0


@dataclass
class AssemblyResult:
    intro_duration: float
    main_duration: float
    outro_start: float
    total_duration: float


def sanitize_filename_token(value: str, fallback: str = "item") -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9_-]+", "_", value.strip()).strip("_")
    return cleaned or fallback


def _validate_css_color(value: str, fallback: str) -> str:
    candidate = value.strip()
    if _CSS_COLOR_RE.match(candidate):
        return candidate
    return fallback


def _escape_concat_path(path: Path) -> str:
    return str(path.resolve()).replace("'", "'\\''")


def build_overlay_init_script(brand: BrandTheme) -> str:
    accent = _validate_css_color(brand.accent_color, "#2563eb")
    accent_dark = _validate_css_color(brand.accent_dark, "#1d4ed8")
    default_sub_js = json.dumps(f"{brand.name} · {brand.tagline}")
    return f"""
(() => {{
  if (window.__tutorialStudioInstalled) return;
  window.__tutorialStudioInstalled = true;
  const DEFAULT_SUB = {default_sub_js};

  function ensureOverlay() {{
    if (!document.body) return false;
    if (document.getElementById('ts-studio-cursor')) return true;

    const style = document.createElement('style');
    style.id = 'ts-studio-style';
    style.textContent = `
      #ts-studio-cursor {{
        position: fixed;
        top: 0;
        left: 0;
        width: 24px;
        height: 24px;
        pointer-events: none;
        z-index: 2147483647;
        transform: translate3d(960px, 540px, 0);
        transition: transform 0.45s cubic-bezier(0.22, 1, 0.36, 1);
        filter: drop-shadow(0 3px 6px rgba(15, 23, 42, 0.35));
      }}
      #ts-studio-cursor svg {{
        width: 24px;
        height: 24px;
        display: block;
      }}
      .ts-studio-ripple {{
        position: fixed;
        width: 44px;
        height: 44px;
        margin-left: -22px;
        margin-top: -22px;
        border-radius: 9999px;
        border: 3px solid {accent};
        background: color-mix(in srgb, {accent} 20%, transparent);
        pointer-events: none;
        z-index: 2147483646;
        animation: tsRipple 0.55s ease-out forwards;
      }}
      @keyframes tsRipple {{
        0% {{ transform: scale(0.3); opacity: 0.95; }}
        100% {{ transform: scale(2.1); opacity: 0; }}
      }}
      @keyframes tsPulse {{
        0%, 100% {{ box-shadow: 0 0 0 6px color-mix(in srgb, {accent} 22%, transparent), 0 12px 32px rgba(15, 23, 42, 0.2); }}
        50% {{ box-shadow: 0 0 0 12px color-mix(in srgb, {accent} 34%, transparent), 0 16px 40px rgba(15, 23, 42, 0.25); }}
      }}
      #ts-studio-highlight {{
        position: fixed;
        pointer-events: none;
        z-index: 2147483645;
        border: 3px solid {accent};
        border-radius: 14px;
        animation: tsPulse 1.8s ease-in-out infinite;
        transition: all 0.42s cubic-bezier(0.22, 1, 0.36, 1);
        opacity: 0;
      }}
      #ts-studio-progress {{
        position: fixed;
        top: 0;
        left: 0;
        height: 4px;
        width: 0%;
        z-index: 2147483647;
        pointer-events: none;
        background: linear-gradient(90deg, {accent}, {accent_dark});
        box-shadow: 0 0 12px color-mix(in srgb, {accent} 65%, transparent);
        transition: width 0.55s cubic-bezier(0.22, 1, 0.36, 1);
      }}
      #ts-studio-chapter {{
        position: fixed;
        left: 28px;
        bottom: 28px;
        z-index: 2147483646;
        pointer-events: none;
        display: flex;
        align-items: center;
        gap: 12px;
        padding: 12px 18px;
        border-radius: 14px;
        background: rgba(15, 23, 42, 0.92);
        color: #ffffff;
        font-family: -apple-system, BlinkMacSystemFont, "Inter", "Segoe UI", sans-serif;
        box-shadow: 0 16px 36px rgba(15, 23, 42, 0.28);
        border: 1px solid color-mix(in srgb, {accent} 45%, transparent);
        backdrop-filter: blur(10px);
        transform: translateY(18px);
        opacity: 0;
        transition: all 0.38s cubic-bezier(0.22, 1, 0.36, 1);
      }}
      #ts-studio-chapter.visible {{
        transform: translateY(0);
        opacity: 1;
      }}
      #ts-studio-chapter .ts-badge-num {{
        display: inline-flex;
        align-items: center;
        justify-content: center;
        min-width: 30px;
        height: 30px;
        padding: 0 8px;
        border-radius: 9px;
        background: linear-gradient(135deg, {accent}, {accent_dark});
        color: #ffffff;
        font-weight: 700;
        font-size: 13px;
        letter-spacing: 0.02em;
      }}
      #ts-studio-chapter .ts-badge-text {{
        display: flex;
        flex-direction: column;
        gap: 2px;
      }}
      #ts-studio-chapter .ts-badge-title {{
        font-size: 15px;
        font-weight: 600;
        line-height: 1.2;
        color: #f8fafc;
      }}
      #ts-studio-chapter .ts-badge-sub {{
        font-size: 12px;
        color: #cbd5e1;
        line-height: 1.2;
      }}
      @media (max-width: 720px) {{
        #ts-studio-chapter {{
          left: 14px;
          right: 14px;
          bottom: 16px;
          padding: 10px 14px;
          gap: 10px;
        }}
        #ts-studio-chapter .ts-badge-title {{
          font-size: 13px;
        }}
        #ts-studio-chapter .ts-badge-sub {{
          font-size: 11px;
        }}
      }}
    `;
    document.head.appendChild(style);

    const cursor = document.createElement('div');
    cursor.id = 'ts-studio-cursor';
    cursor.innerHTML = `
      <svg viewBox="0 0 24 24" fill="none" xmlns="http://www.w3.org/2000/svg">
        <path d="M4.5 2.5L19.5 11.2L12.6 13.1L9.8 20.5L4.5 2.5Z" fill="{accent}" stroke="#FFFFFF" stroke-width="1.8" stroke-linejoin="round"/>
      </svg>
    `;
    document.body.appendChild(cursor);

    const hl = document.createElement('div');
    hl.id = 'ts-studio-highlight';
    document.body.appendChild(hl);

    const prog = document.createElement('div');
    prog.id = 'ts-studio-progress';
    document.body.appendChild(prog);

    const ch = document.createElement('div');
    ch.id = 'ts-studio-chapter';
    ch.innerHTML = `
      <span class="ts-badge-num">01</span>
      <div class="ts-badge-text">
        <span class="ts-badge-title">Chapter</span>
        <span class="ts-badge-sub"></span>
      </div>
    `;
    ch.querySelector('.ts-badge-sub').textContent = DEFAULT_SUB;
    document.body.appendChild(ch);
    return true;
  }}

  window.__tsEnsureOverlay = ensureOverlay;
  window.__tsMoveCursor = (x, y) => {{
    if (!ensureOverlay()) return;
    const c = document.getElementById('ts-studio-cursor');
    if (c) c.style.transform = `translate3d(${{Math.round(x)}}px, ${{Math.round(y)}}px, 0)`;
  }};
  window.__tsClickRipple = (x, y) => {{
    if (!ensureOverlay()) return;
    for (let i = 0; i < 2; i++) {{
      setTimeout(() => {{
        const r = document.createElement('div');
        r.className = 'ts-studio-ripple';
        r.style.left = `${{Math.round(x)}}px`;
        r.style.top = `${{Math.round(y)}}px`;
        document.body.appendChild(r);
        setTimeout(() => r.remove(), 650);
      }}, i * 110);
    }}
  }};
  window.__tsSetProgress = (pct) => {{
    if (!ensureOverlay()) return;
    const p = document.getElementById('ts-studio-progress');
    if (p) p.style.width = `${{Math.max(0, Math.min(100, pct))}}%`;
  }};
  window.__tsHighlightRect = (rect) => {{
    if (!ensureOverlay()) return;
    const hl = document.getElementById('ts-studio-highlight');
    if (!hl) return;
    if (!rect) {{
      hl.style.opacity = '0';
      return;
    }}
    const pad = 6;
    hl.style.left = `${{Math.max(4, Math.round(rect.x - pad))}}px`;
    hl.style.top = `${{Math.max(4, Math.round(rect.y - pad))}}px`;
    hl.style.width = `${{Math.round(rect.width + pad * 2)}}px`;
    hl.style.height = `${{Math.round(rect.height + pad * 2)}}px`;
    hl.style.opacity = '1';
  }};
  window.__tsSetChapter = (num, title, subtitle) => {{
    if (!ensureOverlay()) return;
    const ch = document.getElementById('ts-studio-chapter');
    if (!ch) return;
    if (!title) {{
      ch.classList.remove('visible');
      return;
    }}
    ch.querySelector('.ts-badge-num').textContent = num;
    ch.querySelector('.ts-badge-title').textContent = title;
    ch.querySelector('.ts-badge-sub').textContent = subtitle || DEFAULT_SUB;
    ch.classList.add('visible');
  }};

  document.addEventListener('DOMContentLoaded', () => ensureOverlay());
}})();
"""


def run_cmd(cmd: list[str], label: str) -> str:
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        raise RuntimeError(
            f"[{label}] Command failed (rc={proc.returncode}):\n"
            f"CMD: {' '.join(cmd)}\n"
            f"STDERR:\n{proc.stderr[-1500:]}"
        )
    return proc.stdout.strip()


def _parse_float_duration(raw: str) -> float | None:
    for line in raw.splitlines():
        val = line.strip()
        if not val or val.upper() == "N/A":
            continue
        try:
            dur = float(val)
            if math.isfinite(dur) and dur > 0:
                return dur
        except ValueError:
            continue
    return None


def probe_duration(media_path: Path) -> float:
    """Return media duration in seconds, handling WebM containers where format.duration is N/A."""
    out = run_cmd(
        [
            "ffprobe", "-v", "error",
            "-show_entries", "format=duration",
            "-of", "default=noprint_wrappers=1:nokey=1",
            str(media_path),
        ],
        f"ffprobe:{media_path.name}",
    )
    dur = _parse_float_duration(out)
    if dur is not None:
        return dur

    stream_out = run_cmd(
        [
            "ffprobe", "-v", "error",
            "-show_entries", "stream=duration",
            "-of", "default=noprint_wrappers=1:nokey=1",
            str(media_path),
        ],
        f"ffprobe:stream:{media_path.name}",
    )
    dur = _parse_float_duration(stream_out)
    if dur is not None:
        return dur

    pkt_out = run_cmd(
        [
            "ffprobe", "-v", "error",
            "-select_streams", "v:0",
            "-show_entries", "packet=pts_time",
            "-of", "default=noprint_wrappers=1:nokey=1",
            str(media_path),
        ],
        f"ffprobe:packets:{media_path.name}",
    )
    times = [t for line in pkt_out.splitlines() if (t := _parse_float_duration(line)) is not None]
    if times:
        return max(times)

    raise RuntimeError(f"Unable to determine duration of media file: {media_path}")


def apply_pronunciation(text: str, pronunciation: dict[str, str] | None) -> str:
    if not pronunciation:
        return text
    keys = sorted((k for k in pronunciation if k), key=len, reverse=True)
    if not keys:
        return text
    parts: list[str] = []
    for k in keys:
        escaped = re.escape(k)
        prefix = r"(?<!\w)" if k[0].isalnum() or k[0] == "_" else ""
        suffix = r"(?!\w)" if k[-1].isalnum() or k[-1] == "_" else ""
        parts.append(f"{prefix}{escaped}{suffix}")
    pattern = re.compile("|".join(parts))
    return pattern.sub(lambda m: pronunciation[m.group(0)], text)


def _kokoro_lang_code(voice: str) -> str:
    if voice.startswith(("bf_", "bm_")):
        return "b"
    if voice.startswith(("hf_", "hm_")):
        return "h"
    return "a"


def _speed_to_edge_rate(speed: float, rate: str | None = None) -> str:
    if rate is not None:
        return rate
    pct = int(round((speed - 1.0) * 100))
    return f"{pct:+d}%"


def _run_coro(coro: Any) -> Any:
    """Run an async coroutine safely whether or not an event loop is already running."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(asyncio.run, coro).result()


def _load_kokoro_model() -> Any:
    try:
        from mlx_audio.tts.utils import load_model
    except ImportError as exc:
        raise RuntimeError(
            "Local Kokoro TTS requires 'mlx-audio' (Apple Silicon macOS). "
            "Install it with `pip install '.[mlx]'` or switch to `--provider edge`."
        ) from exc
    return load_model(KOKORO_MODEL_ID)


def _synthesize_kokoro_to_mp3(
    model: Any,
    spoken_text: str,
    out_mp3: Path,
    *,
    voice: str,
    speed: float,
    lang_code: str,
    master: bool = False,
    label: str = "kokoro",
) -> None:
    if not spoken_text.strip():
        raise ValueError(f"[{label}] Narration text cannot be empty.")

    import numpy as np
    import soundfile as sf

    sr = getattr(model, "sample_rate", 24000)
    chunks = [
        np.array(res.audio, dtype=np.float32).reshape(-1)
        for res in model.generate(
            text=spoken_text,
            voice=voice,
            speed=speed,
            lang_code=lang_code,
        )
    ]
    if not chunks:
        raise RuntimeError(f"[{label}] Kokoro produced no audio chunks for text: {spoken_text!r}")

    wav_tmp = out_mp3.with_name(f".{out_mp3.stem}.tmp.wav")
    mp3_tmp = out_mp3.with_name(f".{out_mp3.stem}.tmp.mp3")
    try:
        sf.write(str(wav_tmp), np.concatenate(chunks), sr)
        cmd = ["ffmpeg", "-y", "-v", "error", "-i", str(wav_tmp)]
        if master:
            cmd.extend(["-af", f"{STUDIO_VOX_FILTERS},{LOUDNORM_FILTER}"])
        cmd.extend(["-c:a", "libmp3lame", "-b:a", "192k", "-ar", "48000", str(mp3_tmp)])
        run_cmd(cmd, f"ffmpeg:{label}")
        probe_duration(mp3_tmp)
        os.replace(mp3_tmp, out_mp3)
    finally:
        wav_tmp.unlink(missing_ok=True)
        mp3_tmp.unlink(missing_ok=True)


async def _synthesize_edge_one(
    text: str,
    voice: str,
    out_mp3: Path,
    *,
    rate: str = "+0%",
    retries: int = 3,
) -> None:
    if not text.strip():
        raise ValueError("Narration text cannot be empty.")

    import edge_tts

    mp3_tmp = out_mp3.with_name(f".{out_mp3.stem}.tmp.mp3")
    last_err: Exception | None = None
    for attempt in range(1, retries + 1):
        try:
            communicate = edge_tts.Communicate(text, voice=voice, rate=rate)
            await communicate.save(str(mp3_tmp))
            probe_duration(mp3_tmp)
            os.replace(mp3_tmp, out_mp3)
            return
        except Exception as exc:
            last_err = exc
            mp3_tmp.unlink(missing_ok=True)
            if attempt < retries:
                await asyncio.sleep(1.0 * (2 ** (attempt - 1)))
    raise RuntimeError(f"edge-tts failed after {retries} attempts for voice={voice}: {last_err}") from last_err


def _master_mp3_in_place(src_mp3: Path, dst_mp3: Path, label: str = "master_single") -> None:
    tmp_mp3 = dst_mp3.with_name(f".{dst_mp3.stem}.master.tmp.mp3")
    try:
        run_cmd(
            [
                "ffmpeg", "-y", "-v", "error",
                "-i", str(src_mp3),
                "-af", f"{STUDIO_VOX_FILTERS},{LOUDNORM_FILTER}",
                "-c:a", "libmp3lame", "-b:a", "192k", "-ar", "48000",
                str(tmp_mp3),
            ],
            f"ffmpeg:{label}",
        )
        probe_duration(tmp_mp3)
        os.replace(tmp_mp3, dst_mp3)
    finally:
        tmp_mp3.unlink(missing_ok=True)


def _load_qwen3_model() -> Any:
    try:
        from mlx_audio.tts.utils import load_model
    except ImportError as exc:
        raise RuntimeError(
            "Local Qwen3-TTS requires 'mlx-audio' (Apple Silicon macOS). "
            "Install it with `pip install '.[mlx]'` or switch to `--provider edge`."
        ) from exc
    return load_model(QWEN3_MODEL_ID)


def _synthesize_qwen3_to_mp3(
    model: Any,
    spoken_text: str,
    out_mp3: Path,
    *,
    instruct: str,
    speed: float = 1.0,
    master: bool = False,
    label: str = "qwen3",
) -> None:
    if not spoken_text.strip():
        raise ValueError(f"[{label}] Narration text cannot be empty.")

    import numpy as np
    import soundfile as sf

    sr = getattr(model, "sample_rate", 24000)
    chunks = [
        np.array(res.audio, dtype=np.float32).reshape(-1)
        for res in model.generate(
            text=spoken_text,
            instruct=instruct,
            speed=speed,
            lang_code="English",
        )
    ]
    if not chunks:
        raise RuntimeError(f"[{label}] Qwen3-TTS produced no audio chunks for text: {spoken_text!r}")

    wav_tmp = out_mp3.with_name(f".{out_mp3.stem}.tmp.wav")
    mp3_tmp = out_mp3.with_name(f".{out_mp3.stem}.tmp.mp3")
    try:
        sf.write(str(wav_tmp), np.concatenate(chunks), sr)
        cmd = ["ffmpeg", "-y", "-v", "error", "-i", str(wav_tmp)]
        if master:
            cmd.extend(["-af", f"{STUDIO_VOX_FILTERS},{LOUDNORM_FILTER}"])
        cmd.extend(["-c:a", "libmp3lame", "-b:a", "192k", "-ar", "48000", str(mp3_tmp)])
        run_cmd(cmd, f"ffmpeg:{label}")
        probe_duration(mp3_tmp)
        os.replace(mp3_tmp, out_mp3)
    finally:
        wav_tmp.unlink(missing_ok=True)
        mp3_tmp.unlink(missing_ok=True)


def synthesize_single_clip(
    text: str,
    out_mp3: Path,
    *,
    provider: str = "kokoro",
    voice: str = DEFAULT_KOKORO_VOICE,
    speed: float = 1.0,
    rate: str | None = None,
    master: bool = False,
    pronunciation: dict[str, str] | None = None,
    instruct: str | None = None,
) -> float:
    """Standalone helper to synthesize one narration clip (optionally studio-mastered)."""
    spoken_text = apply_pronunciation(text, pronunciation)
    if not spoken_text.strip():
        raise ValueError("Narration text cannot be empty.")

    out_mp3.parent.mkdir(parents=True, exist_ok=True)

    if provider == "kokoro":
        model = _load_kokoro_model()
        _synthesize_kokoro_to_mp3(
            model,
            spoken_text,
            out_mp3,
            voice=voice,
            speed=speed,
            lang_code=_kokoro_lang_code(voice),
            master=master,
            label="kokoro_single",
        )
    elif provider == "qwen3":
        model = _load_qwen3_model()
        _synthesize_qwen3_to_mp3(
            model,
            spoken_text,
            out_mp3,
            instruct=instruct or DEFAULT_QWEN3_INSTRUCT,
            speed=speed,
            master=master,
            label="qwen3_single",
        )
    elif provider == "edge":
        edge_rate = _speed_to_edge_rate(speed, rate)
        if master:
            raw_mp3 = out_mp3.with_name(f".{out_mp3.stem}.raw.mp3")
            try:
                _run_coro(_synthesize_edge_one(spoken_text, voice, raw_mp3, rate=edge_rate))
                _master_mp3_in_place(raw_mp3, out_mp3)
            finally:
                raw_mp3.unlink(missing_ok=True)
        else:
            _run_coro(_synthesize_edge_one(spoken_text, voice, out_mp3, rate=edge_rate))
    else:
        raise ValueError(f"Unsupported provider: {provider!r} (expected 'kokoro', 'qwen3', or 'edge')")

    return probe_duration(out_mp3)


def _is_valid_cached_audio(path: Path) -> bool:
    if not path.exists() or path.stat().st_size == 0:
        return False
    try:
        return probe_duration(path) > 0
    except Exception:
        return False


def synthesize_all_narration(
    *,
    intro_narration: str | None,
    outro_narration: str | None,
    scenes: list[SceneSpec],
    cache_dir: Path,
    provider: str = "kokoro",
    voice: str = DEFAULT_KOKORO_VOICE,
    rate: str | None = None,
    speed: float = 1.0,
    pronunciation: dict[str, str] | None = None,
    instruct: str | None = None,
) -> tuple[tuple[Path, float] | None, tuple[Path, float] | None, list[RecordedScene]]:
    """Batch-generate cached voiceovers (loads local MLX model once in-process)."""
    cache_dir.mkdir(parents=True, exist_ok=True)
    edge_rate = _speed_to_edge_rate(speed, rate)
    qwen_instruct = instruct or DEFAULT_QWEN3_INSTRUCT
    model_sig = (
        KOKORO_MODEL_ID
        if provider == "kokoro"
        else (f"{QWEN3_MODEL_ID}|{qwen_instruct}" if provider == "qwen3" else "edge-tts")
    )

    items: list[tuple[str, str, Path]] = []
    optional_entries: list[tuple[str, str | None]] = [
        ("intro", intro_narration),
        ("outro", outro_narration),
    ]
    item_map: dict[str, Path] = {}

    for tag, raw_text in optional_entries + [(s.id, s.narration) for s in scenes]:
        if raw_text is None:
            continue
        spoken = apply_pronunciation(raw_text, pronunciation)
        if not spoken.strip():
            raise ValueError(f"Narration text for {tag!r} cannot be empty.")
        safe_tag = sanitize_filename_token(tag, "scene")
        key = hashlib.sha256(
            f"{provider}|{model_sig}|{voice}|{edge_rate}|{speed}|{spoken}".encode()
        ).hexdigest()[:12]
        mp3_path = cache_dir / f"{safe_tag}_{provider}_{key}.mp3"
        items.append((tag, spoken, mp3_path))
        item_map[tag] = mp3_path

    missing = [(tag, spoken, path) for tag, spoken, path in items if not _is_valid_cached_audio(path)]

    if missing:
        if provider == "kokoro":
            print(f"🎙️  Generating {len(missing)} voiceover(s) locally with Kokoro-82M ({voice})...", flush=True)
            model = _load_kokoro_model()
            lang_code = _kokoro_lang_code(voice)
            for tag, spoken, out_mp3 in missing:
                _synthesize_kokoro_to_mp3(
                    model,
                    spoken,
                    out_mp3,
                    voice=voice,
                    speed=speed,
                    lang_code=lang_code,
                    master=False,
                    label=f"kokoro:{tag}",
                )
                print(f"   ✅ [{tag}] synthesized", flush=True)
        elif provider == "qwen3":
            print(f"🎙️  Generating {len(missing)} voiceover(s) locally with Qwen3-TTS VoiceDesign...", flush=True)
            model = _load_qwen3_model()
            for tag, spoken, out_mp3 in missing:
                _synthesize_qwen3_to_mp3(
                    model,
                    spoken,
                    out_mp3,
                    instruct=qwen_instruct,
                    speed=speed,
                    master=False,
                    label=f"qwen3:{tag}",
                )
                print(f"   ✅ [{tag}] synthesized", flush=True)
        elif provider == "edge":
            async def _run_edge() -> None:
                for tag, spoken, out_mp3 in missing:
                    print(f"🎙️  [edge:{voice}] Generating {tag}...", flush=True)
                    await _synthesize_edge_one(spoken, voice, out_mp3, rate=edge_rate)

            _run_coro(_run_edge())
        else:
            raise ValueError(f"Unsupported provider: {provider!r} (expected 'kokoro', 'qwen3', or 'edge')")
    else:
        print(f"🎙️  Using {len(items)} cached voiceover(s) ({provider}:{voice})", flush=True)

    intro_res = (
        (item_map["intro"], probe_duration(item_map["intro"])) if "intro" in item_map else None
    )
    outro_res = (
        (item_map["outro"], probe_duration(item_map["outro"])) if "outro" in item_map else None
    )
    recorded: list[RecordedScene] = []
    for sc in scenes:
        mp3_path = item_map[sc.id]
        recorded.append(RecordedScene(spec=sc, audio_path=mp3_path, audio_duration=probe_duration(mp3_path)))

    return intro_res, outro_res, recorded


def _build_card_html(
    *,
    brand: BrandTheme,
    width: int,
    height: int,
    eyebrow: str,
    title: str,
    subtitle: str,
    pills: list[str],
    footer: str | None = None,
    background_image: Path | None = None,
    animated: bool = False,
) -> str:
    accent = _validate_css_color(brand.accent_color, "#2563eb")
    accent_dark = _validate_css_color(brand.accent_dark, "#1d4ed8")
    is_vertical = height > width
    card_w = "88%" if is_vertical else "84%"
    card_pad = "72px 56px" if is_vertical else "76px 88px"
    h1_size = 64 if is_vertical else (74 if width >= 1920 else 56)
    sub_size = 28 if is_vertical else (30 if width >= 1920 else 24)
    pill_size = 20 if is_vertical else (20 if width >= 1920 else 17)
    foot_size = 20 if is_vertical else (22 if width >= 1920 else 18)
    foot_dir = "column" if is_vertical else "row"
    foot_align = "flex-start" if is_vertical else "center"
    foot_gap = "10px" if is_vertical else "0px"
    esc = html_lib.escape
    footer_right = esc(footer or brand.website)
    pills_html = "".join(f'<span class="pill">{esc(str(p))}</span>' for p in pills)

    poster_html = ""
    poster_css = ""
    if background_image is not None:
        if not background_image.exists():
            raise FileNotFoundError(f"Card poster image not found: {background_image}")
        ext = background_image.suffix.lower().lstrip(".")
        mime = "image/jpeg" if ext in ("jpg", "jpeg") else ("image/webp" if ext == "webp" else "image/png")
        b64 = base64.b64encode(background_image.read_bytes()).decode("ascii")
        poster_html = f'<img class="poster-bg" src="data:{mime};base64,{b64}" /><div class="poster-scrim"></div>'
        poster_css = """
  body { background: #020617; color: #f8fafc; }
  .blob1, .blob2 { display: none; }
  .poster-bg {
    position: absolute;
    inset: 0;
    width: 100%;
    height: 100%;
    object-fit: cover;
    z-index: 0;
  }
  .poster-scrim {
    position: absolute;
    inset: 0;
    background: linear-gradient(160deg, rgba(2, 6, 23, 0.35) 0%, rgba(0, 20, 64, 0.72) 55%, rgba(2, 6, 23, 0.88) 100%);
    z-index: 1;
  }
  .card {
    background: rgba(15, 23, 42, 0.56);
    border: 1.5px solid rgba(148, 163, 184, 0.28);
    backdrop-filter: blur(18px);
    box-shadow: 0 32px 80px rgba(0, 0, 0, 0.45);
  }
  .eyebrow { color: #38bdf8; }
  h1 { color: #ffffff; text-shadow: 0 4px 24px rgba(0, 0, 0, 0.35); }
  .subtitle { color: #e2e8f0; }
  .pill {
    background: rgba(2, 132, 199, 0.22);
    border: 1.5px solid rgba(56, 189, 248, 0.45);
    color: #e0f2fe;
  }
  .footer {
    border-top: 1.5px solid rgba(148, 163, 184, 0.25);
    color: #cbd5e1;
  }
  .footer strong { color: #38bdf8; }
"""

    anim_css = ""
    if animated:
        anim_css = """
  @keyframes tsRise {
    0% { opacity: 0; transform: translateY(28px) scale(0.985); }
    100% { opacity: 1; transform: translateY(0) scale(1); }
  }
  @keyframes tsDriftA {
    0% { transform: translate3d(0, 0, 0) scale(1); }
    100% { transform: translate3d(-44px, 36px, 0) scale(1.12); }
  }
  @keyframes tsDriftB {
    0% { transform: translate3d(0, 0, 0) scale(1); }
    100% { transform: translate3d(42px, -32px, 0) scale(1.1); }
  }
  @keyframes tsKenBurns {
    0% { transform: scale(1.0); }
    100% { transform: scale(1.08); }
  }
  .blob1 { animation: tsDriftA 7s ease-in-out infinite alternate; }
  .blob2 { animation: tsDriftB 8s ease-in-out infinite alternate; }
  .poster-bg { animation: tsKenBurns 8s ease-out forwards; }
  .card { animation: tsRise 0.55s cubic-bezier(0.22, 1, 0.36, 1) both; }
  .brand-row { animation: tsRise 0.55s cubic-bezier(0.22, 1, 0.36, 1) 0.12s both; }
  h1 { animation: tsRise 0.6s cubic-bezier(0.22, 1, 0.36, 1) 0.24s both; }
  .subtitle { animation: tsRise 0.6s cubic-bezier(0.22, 1, 0.36, 1) 0.38s both; }
  .pills { animation: tsRise 0.6s cubic-bezier(0.22, 1, 0.36, 1) 0.52s both; }
  .footer { animation: tsRise 0.6s cubic-bezier(0.22, 1, 0.36, 1) 0.66s both; }
"""

    logo_html = f'<div class="logo">{esc(brand.logo_letter)}</div>'
    logo_css_override = ""
    if brand.logo_path:
        lp = Path(brand.logo_path).expanduser()
        if lp.is_file():
            import mimetypes
            mime = mimetypes.guess_type(str(lp))[0] or "image/png"
            if lp.suffix.lower() == ".svg":
                mime = "image/svg+xml"
            b64 = base64.b64encode(lp.read_bytes()).decode("ascii")
            logo_html = (
                f'<div class="logo logo-img">'
                f'<img src="data:{mime};base64,{b64}" alt="{esc(brand.name)}" />'
                f'</div>'
            )
            logo_css_override = """
  .logo.logo-img {
    width: 68px;
    height: 68px;
    padding: 6px;
    background: #ffffff;
    border: 1.5px solid #e2e8f0;
    box-shadow: 0 10px 24px rgba(15, 23, 42, 0.08);
    overflow: hidden;
  }
  .logo.logo-img img {
    width: 100%;
    height: 100%;
    object-fit: contain;
    display: block;
    border-radius: 10px;
  }"""

    return f"""<!doctype html>
<html>
<head>
<meta charset="utf-8" />
<style>
  * {{ box-sizing: border-box; margin: 0; padding: 0; }}
  body {{
    width: {width}px;
    height: {height}px;
    font-family: -apple-system, BlinkMacSystemFont, "Inter", "Segoe UI", sans-serif;
    background: radial-gradient(circle at 18% 20%, color-mix(in srgb, {accent} 10%, #ffffff) 0%, #ffffff 50%, color-mix(in srgb, {accent} 14%, #ffffff) 100%);
    color: #0f172a;
    display: flex;
    align-items: center;
    justify-content: center;
    position: relative;
    overflow: hidden;
  }}
  .blob1 {{
    position: absolute;
    width: 640px;
    height: 640px;
    border-radius: 9999px;
    background: radial-gradient(circle, color-mix(in srgb, {accent} 24%, transparent), transparent 70%);
    top: -180px;
    right: -120px;
  }}
  .blob2 {{
    position: absolute;
    width: 520px;
    height: 520px;
    border-radius: 9999px;
    background: radial-gradient(circle, rgba(14,165,233,0.18), rgba(14,165,233,0));
    bottom: -160px;
    left: -100px;
  }}
  .card {{
    position: relative;
    z-index: 2;
    width: {card_w};
    max-width: 1480px;
    background: rgba(255, 255, 255, 0.92);
    border: 1.5px solid #e2e8f0;
    border-radius: 36px;
    padding: {card_pad};
    box-shadow: 0 32px 80px rgba(15, 23, 42, 0.08);
  }}
  .brand-row {{
    display: flex;
    align-items: center;
    gap: 16px;
    margin-bottom: 34px;
  }}
  .logo {{
    width: 56px;
    height: 56px;
    border-radius: 16px;
    background: linear-gradient(135deg, {accent}, {accent_dark});
    display: flex;
    align-items: center;
    justify-content: center;
    color: #fff;
    font-weight: 800;
    font-size: 28px;
    box-shadow: 0 12px 24px color-mix(in srgb, {accent} 32%, transparent);
  }}
  .eyebrow {{
    font-size: 20px;
    font-weight: 700;
    letter-spacing: 0.08em;
    text-transform: uppercase;
    color: {accent};
  }}
  h1 {{
    font-size: {h1_size}px;
    font-weight: 800;
    line-height: 1.08;
    letter-spacing: -0.03em;
    color: #0f172a;
    margin-bottom: 24px;
  }}
  .subtitle {{
    font-size: {sub_size}px;
    line-height: 1.45;
    color: #475569;
    max-width: 1120px;
    margin-bottom: 42px;
  }}
  .pills {{
    display: flex;
    flex-wrap: wrap;
    gap: 14px;
    margin-bottom: 48px;
  }}
  .pill {{
    padding: 12px 22px;
    border-radius: 9999px;
    background: color-mix(in srgb, {accent} 8%, #ffffff);
    border: 1.5px solid color-mix(in srgb, {accent} 25%, #ffffff);
    color: {accent_dark};
    font-size: {pill_size}px;
    font-weight: 600;
  }}
  .footer {{
    display: flex;
    flex-direction: {foot_dir};
    align-items: {foot_align};
    justify-content: space-between;
    gap: {foot_gap};
    padding-top: 28px;
    border-top: 1.5px solid #e2e8f0;
    font-size: {foot_size}px;
    color: #64748b;
    font-weight: 600;
  }}
  .footer strong {{
    color: {accent};
  }}
  {poster_css}
  {anim_css}
  {logo_css_override}
</style>
</head>
<body>
  {poster_html}
  <div class="blob1"></div>
  <div class="blob2"></div>
  <div class="card">
    <div class="brand-row">
      {logo_html}
      <div class="eyebrow">{esc(eyebrow)}</div>
    </div>
    <h1>{esc(title)}</h1>
    <p class="subtitle">{esc(subtitle)}</p>
    <div class="pills">{pills_html}</div>
    <div class="footer">
      <span>{esc(brand.name)} · {esc(brand.tagline)}</span>
      <strong>{footer_right}</strong>
    </div>
  </div>
</body>
</html>"""


def render_branded_card(
    browser: "Browser",
    out_png: Path,
    *,
    brand: BrandTheme,
    width: int = 1920,
    height: int = 1080,
    eyebrow: str,
    title: str,
    subtitle: str,
    pills: list[str],
    footer: str | None = None,
    background_image: Path | None = None,
) -> Path:
    """Render a crisp 1080p or vertical branded card (with optional AI poster backdrop) to PNG via Playwright."""
    card_html = _build_card_html(
        brand=brand,
        width=width,
        height=height,
        eyebrow=eyebrow,
        title=title,
        subtitle=subtitle,
        pills=pills,
        footer=footer,
        background_image=background_image,
        animated=False,
    )
    ctx = browser.new_context(viewport={"width": width, "height": height}, device_scale_factor=1)
    try:
        page = ctx.new_page()
        page.set_content(card_html, wait_until="load")
        out_png.parent.mkdir(parents=True, exist_ok=True)
        page.screenshot(path=str(out_png), type="png")
    finally:
        ctx.close()
    return out_png


def render_animated_card(
    browser: "Browser",
    out_webm_dir: Path,
    *,
    brand: BrandTheme,
    width: int = 1920,
    height: int = 1080,
    duration_sec: float = 4.0,
    eyebrow: str,
    title: str,
    subtitle: str,
    pills: list[str],
    footer: str | None = None,
    background_image: Path | None = None,
) -> Path:
    """Record a motion-graphics intro/outro card with staggered entrance animations via Playwright."""
    card_html = _build_card_html(
        brand=brand,
        width=width,
        height=height,
        eyebrow=eyebrow,
        title=title,
        subtitle=subtitle,
        pills=pills,
        footer=footer,
        background_image=background_image,
        animated=True,
    )
    out_webm_dir.mkdir(parents=True, exist_ok=True)
    ctx = browser.new_context(
        viewport={"width": width, "height": height},
        device_scale_factor=1,
        record_video_dir=str(out_webm_dir),
        record_video_size={"width": width, "height": height},
    )
    try:
        page = ctx.new_page()
        page.set_content(card_html, wait_until="load")
        page.wait_for_timeout(int(round(max(1.0, duration_sec) * 1000)))
        video_path = Path(page.video.path())
    finally:
        ctx.close()
    return video_path


class StudioPage:
    """Wrapper over Playwright Page with smooth cursor, highlights, chapter badges & API gate."""

    def __init__(
        self,
        page: "Page",
        brand: BrandTheme,
        api_error_pattern: str = "/api/",
        *,
        fail_on_api_error: bool = True,
        wait_until: str = "load",
        timeout_ms: int = 15000,
    ):
        self.page = page
        self.brand = brand
        self._chapter: tuple[str, str, str] | None = None
        self.api_errors: list[str] = []
        self._api_error_pattern = api_error_pattern
        self._fail_on_api_error = fail_on_api_error
        self._wait_until = wait_until
        self._timeout_ms = timeout_ms

        if fail_on_api_error:
            def _on_response(res) -> None:
                if res.status >= 400 and (not self._api_error_pattern or self._api_error_pattern in res.url):
                    try:
                        body = res.text()[:240]
                    except Exception:
                        body = "<unreadable>"
                    self.api_errors.append(f"HTTP {res.status} {res.request.method} {res.url} :: {body}")

            page.on("response", _on_response)

    def assert_no_api_errors(self, context_label: str) -> None:
        if self._fail_on_api_error and self.api_errors:
            details = "\n  - ".join(self.api_errors)
            raise RuntimeError(f"API error(s) during {context_label}:\n  - {details}")

    def wait(self, seconds: float) -> None:
        if seconds > 0:
            self.page.wait_for_timeout(int(round(seconds * 1000)))

    def ensure_overlay(self) -> None:
        try:
            self.page.evaluate("window.__tsEnsureOverlay && window.__tsEnsureOverlay()")
        except Exception:
            pass

    def goto(self, url: str, wait_until: str | None = None, timeout_ms: int | None = None) -> None:
        self.page.goto(
            url,
            wait_until=wait_until or self._wait_until,
            timeout=timeout_ms or self._timeout_ms,
        )
        self.ensure_overlay()
        if self._chapter:
            n, t, s = self._chapter
            self.set_chapter(n, t, s)
        self.wait(0.35)

    def set_chapter(self, num: str, title: str, subtitle: str = "") -> None:
        self._chapter = (num, title, subtitle)
        self.ensure_overlay()
        self.page.evaluate(
            "([n, t, s]) => window.__tsSetChapter && window.__tsSetChapter(n, t, s)",
            [num, title, subtitle or f"{self.brand.name} · {self.brand.tagline}"],
        )

    def clear_chapter(self) -> None:
        self._chapter = None
        try:
            self.page.evaluate("window.__tsSetChapter && window.__tsSetChapter('', '', '')")
        except Exception:
            pass

    def highlight(self, locator: "Locator", hold_sec: float = 0.0, timeout_ms: int | None = None) -> None:
        self.ensure_overlay()
        locator.wait_for(state="visible", timeout=timeout_ms or self._timeout_ms)
        box = locator.evaluate(
            """el => {
                el.scrollIntoView({ behavior: 'instant', block: 'center', inline: 'nearest' });
                return new Promise(resolve => {
                    requestAnimationFrame(() => requestAnimationFrame(() => {
                        const r = el.getBoundingClientRect();
                        resolve({ x: r.x, y: r.y, width: r.width, height: r.height });
                    }));
                });
            }"""
        )
        if box and box.get("width", 0) > 0 and box.get("height", 0) > 0:
            self.page.evaluate("rect => window.__tsHighlightRect && window.__tsHighlightRect(rect)", box)
            self.page.evaluate(
                "([x, y]) => window.__tsMoveCursor && window.__tsMoveCursor(x, y)",
                [box["x"] + box["width"] * 0.5, box["y"] + box["height"] * 0.5],
            )
        if hold_sec > 0:
            self.wait(hold_sec)

    def clear_highlight(self) -> None:
        try:
            self.page.evaluate("window.__tsHighlightRect && window.__tsHighlightRect(null)")
        except Exception:
            pass

    def smooth_click(
        self,
        locator: "Locator",
        pause_before: float = 0.4,
        pause_after: float = 0.35,
        timeout_ms: int | None = None,
    ) -> None:
        self.ensure_overlay()
        locator.wait_for(state="visible", timeout=timeout_ms or self._timeout_ms)
        locator.scroll_into_view_if_needed()
        box = locator.bounding_box()
        if box:
            cx = box["x"] + box["width"] * 0.5
            cy = box["y"] + box["height"] * 0.5
            self.page.evaluate("([x, y]) => window.__tsMoveCursor && window.__tsMoveCursor(x, y)", [cx, cy])
            self.wait(pause_before)
            self.page.evaluate("([x, y]) => window.__tsClickRipple && window.__tsClickRipple(x, y)", [cx, cy])
        locator.click()
        self.wait(pause_after)

    def smooth_type(self, locator: "Locator", text: str, delay_ms: int = 26) -> None:
        self.smooth_click(locator, pause_before=0.3, pause_after=0.12)
        locator.fill("")
        locator.press_sequentially(text, delay=delay_ms)
        self.wait(0.22)

    def smooth_fill(self, locator: "Locator", value: str) -> None:
        self.smooth_click(locator, pause_before=0.25, pause_after=0.1)
        locator.fill(value)
        self.wait(0.22)

    def set_progress(self, pct: float) -> None:
        try:
            self.page.evaluate("p => window.__tsSetProgress && window.__tsSetProgress(p)", pct)
        except Exception:
            pass

    def smooth_scroll(self, delta_y: int, steps: int = 12, step_delay: float = 0.035) -> None:
        self.page.evaluate(
            "dy => window.scrollBy({ top: dy, left: 0, behavior: 'smooth' })",
            delta_y,
        )
        self.wait(max(0.45, steps * step_delay))


def _format_srt_time(seconds: float) -> str:
    ms_total = max(0, int(round(seconds * 1000)))
    hrs, rem = divmod(ms_total, 3600_000)
    mins, rem = divmod(rem, 60_000)
    secs, ms = divmod(rem, 1000)
    return f"{hrs:02d}:{mins:02d}:{secs:02d},{ms:03d}"


def _format_yt_time(seconds: float) -> str:
    total_sec = max(0, int(math.floor(seconds)))
    hrs, rem = divmod(total_sec, 3600)
    mins, secs = divmod(rem, 60)
    if hrs > 0:
        return f"{hrs}:{mins:02d}:{secs:02d}"
    return f"{mins:02d}:{secs:02d}"


def _split_chunks(text: str, max_chars: int = 84) -> list[str]:
    words = text.split()
    chunks: list[str] = []
    cur: list[str] = []
    for w in words:
        if cur and len(" ".join(cur + [w])) > max_chars:
            chunks.append(" ".join(cur))
            cur = [w]
        else:
            cur.append(w)
    if cur:
        chunks.append(" ".join(cur))
    return chunks


def build_srt_cues(
    *,
    intro_narration: str | None,
    intro_duration: float,
    intro_audio_duration: float | None = None,
    outro_narration: str | None,
    outro_start: float,
    outro_duration: float,
    outro_audio_duration: float | None = None,
    scenes: list[RecordedScene],
) -> list[tuple[float, float, str]]:
    """Compute timed (start_sec, end_sec, text) subtitle cues for intro, scenes, and outro."""
    cues: list[tuple[float, float, str]] = []

    def add_block(start_s: float, dur_s: float, text: str) -> None:
        chunks = _split_chunks(text)
        total_len = sum(len(c) for c in chunks) or 1
        cursor = start_s
        for c in chunks:
            slice_dur = dur_s * (len(c) / total_len)
            cues.append((cursor, cursor + slice_dur, c))
            cursor += slice_dur

    if intro_narration and intro_duration > 0:
        intro_dur = intro_audio_duration if intro_audio_duration is not None else max(1.0, intro_duration - 0.30)
        add_block(0.30, intro_dur, intro_narration)
    for sc in scenes:
        add_block(intro_duration + sc.start_sec, sc.audio_duration, sc.spec.narration)
    if outro_narration and outro_duration > 0:
        outro_dur = outro_audio_duration if outro_audio_duration is not None else max(1.0, outro_duration - 0.30)
        add_block(outro_start + 0.30, outro_dur, outro_narration)
    return cues


def write_srt_and_chapters(
    out_srt: Path,
    out_desc: Path,
    *,
    brand: BrandTheme,
    video_title: str,
    description_body: str,
    tags: str,
    intro_narration: str | None,
    intro_duration: float,
    intro_audio_duration: float | None = None,
    outro_narration: str | None,
    outro_start: float,
    outro_duration: float,
    outro_audio_duration: float | None = None,
    scenes: list[RecordedScene],
    intro_label: str = "Introduction",
    outro_label: str = "Summary",
) -> list[tuple[float, float, str]]:
    cues = build_srt_cues(
        intro_narration=intro_narration,
        intro_duration=intro_duration,
        intro_audio_duration=intro_audio_duration,
        outro_narration=outro_narration,
        outro_start=outro_start,
        outro_duration=outro_duration,
        outro_audio_duration=outro_audio_duration,
        scenes=scenes,
    )
    srt_lines: list[str] = []
    for idx, (start_s, end_s, text) in enumerate(cues, start=1):
        srt_lines.append(str(idx))
        srt_lines.append(f"{_format_srt_time(start_s)} --> {_format_srt_time(end_s)}")
        srt_lines.append(text)
        srt_lines.append("")
    out_srt.write_text("\n".join(srt_lines), encoding="utf-8")

    chapter_points: list[tuple[float, str]] = []
    if intro_duration > 0:
        chapter_points.append((0.0, intro_label))
    for sc in scenes:
        t = 0.0 if not chapter_points else (intro_duration + sc.start_sec)
        chapter_points.append((t, sc.spec.title))
    if outro_duration > 0:
        chapter_points.append((outro_start, outro_label))

    for i in range(len(chapter_points) - 1):
        gap = chapter_points[i + 1][0] - chapter_points[i][0]
        if gap < 10.0:
            print(
                f"⚠️  YouTube chapter '{chapter_points[i][1]}' is {gap:.1f}s (< 10s); "
                "YouTube may hide chapters unless each chapter is at least 10 seconds.",
                flush=True,
            )

    chapters = [f"{_format_yt_time(t)} {label}" for t, label in chapter_points]

    desc = "\n".join(
        [
            f"TITLE: {video_title}",
            "",
            "DESCRIPTION:",
            description_body,
            "",
            f"Learn more: {brand.website}",
            "",
            "CHAPTERS:",
            *chapters,
            "",
            "TAGS:",
            tags,
        ]
    )
    out_desc.write_text(desc, encoding="utf-8")
    return cues


def burn_captions_on_video(
    video_path: Path,
    cues: list[tuple[float, float, str]],
    out_video: Path,
    *,
    width: int,
    height: int,
    work_dir: Path,
    brand: BrandTheme | None = None,
    caption_style: str = "pill",
    karaoke_cues: list[dict[str, Any]] | None = None,
) -> Path:
    """Burn styled pill or word-level karaoke captions onto video_path using Playwright PNGs + FFmpeg overlay."""
    use_karaoke = caption_style == "karaoke" and bool(karaoke_cues)
    items_count = len(karaoke_cues or []) if use_karaoke else len(cues)
    if items_count == 0:
        if video_path != out_video:
            os.replace(video_path, out_video)
        return out_video

    from playwright.sync_api import sync_playwright

    is_vertical = height > width
    accent = _validate_css_color(brand.accent_color, "#2563eb") if brand else "#2563eb"
    cap_dir = work_dir / "captions"
    cap_dir.mkdir(parents=True, exist_ok=True)

    font_size = (40 if use_karaoke else 34) if is_vertical else (34 if use_karaoke else 30)
    max_w = int(width * (0.90 if is_vertical else 0.74))
    y_expr = "H-h-190" if is_vertical else "H-h-56"
    esc = html_lib.escape

    cue_pngs: list[tuple[float, float, Path]] = []
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            ctx = browser.new_context(
                viewport={"width": max_w, "height": 260},
                device_scale_factor=1,
            )
            page = ctx.new_page()
            if use_karaoke and karaoke_cues:
                for idx, kc in enumerate(karaoke_cues):
                    png_path = cap_dir / f"kar_{idx:04d}.png"
                    words_html = " ".join(
                        f'<span class="w active">{esc(str(w))}</span>'
                        if wi == kc["active_idx"]
                        else f'<span class="w">{esc(str(w))}</span>'
                        for wi, w in enumerate(kc["words"])
                    )
                    html = f"""<!doctype html>
<html><head><meta charset="utf-8" />
<style>
  * {{ box-sizing: border-box; margin: 0; padding: 0; }}
  html, body {{
    background: transparent;
    display: flex;
    align-items: center;
    justify-content: center;
    padding: 8px;
    font-family: -apple-system, BlinkMacSystemFont, "Inter", "Segoe UI", sans-serif;
  }}
  .cap-pill {{
    display: inline-flex;
    flex-wrap: wrap;
    align-items: center;
    justify-content: center;
    gap: 8px 10px;
    max-width: {max_w - 24}px;
    padding: 14px 26px;
    border-radius: 18px;
    background: rgba(10, 15, 30, 0.88);
    border: 1.5px solid color-mix(in srgb, {accent} 60%, rgba(255, 255, 255, 0.18));
    box-shadow: 0 12px 32px rgba(2, 6, 23, 0.55);
    color: rgba(226, 232, 240, 0.82);
    font-size: {font_size}px;
    font-weight: 700;
    line-height: 1.28;
    text-align: center;
  }}
  .w {{
    display: inline-block;
    padding: 2px 6px;
    border-radius: 8px;
  }}
  .w.active {{
    background: {accent};
    color: #ffffff;
    box-shadow: 0 4px 14px color-mix(in srgb, {accent} 55%, transparent);
  }}
</style></head>
<body><div id="cap" class="cap-pill">{words_html}</div></body></html>"""
                    page.set_content(html, wait_until="load")
                    page.locator("#cap").screenshot(path=str(png_path), type="png", omit_background=True)
                    cue_pngs.append((float(kc["start"]), float(kc["end"]), png_path))
            else:
                for idx, (start_s, end_s, text) in enumerate(cues):
                    png_path = cap_dir / f"cap_{idx:04d}.png"
                    html = f"""<!doctype html>
<html><head><meta charset="utf-8" />
<style>
  * {{ box-sizing: border-box; margin: 0; padding: 0; }}
  html, body {{
    background: transparent;
    display: flex;
    align-items: center;
    justify-content: center;
    padding: 8px;
    font-family: -apple-system, BlinkMacSystemFont, "Inter", "Segoe UI", sans-serif;
  }}
  .cap-pill {{
    display: inline-block;
    max-width: {max_w - 24}px;
    padding: 12px 24px;
    border-radius: 16px;
    background: rgba(15, 23, 42, 0.88);
    border: 1.5px solid color-mix(in srgb, {accent} 55%, rgba(255, 255, 255, 0.2));
    box-shadow: 0 10px 28px rgba(2, 6, 23, 0.45);
    color: #f8fafc;
    font-size: {font_size}px;
    font-weight: 600;
    line-height: 1.32;
    text-align: center;
  }}
</style></head>
<body><div id="cap" class="cap-pill">{esc(text)}</div></body></html>"""
                    page.set_content(html, wait_until="load")
                    page.locator("#cap").screenshot(path=str(png_path), type="png", omit_background=True)
                    cue_pngs.append((start_s, end_s, png_path))
            ctx.close()
        finally:
            browser.close()

    batch_size = 20
    current_src = video_path
    temp_outputs: list[Path] = []
    try:
        batches = [cue_pngs[i : i + batch_size] for i in range(0, len(cue_pngs), batch_size)]
        for b_idx, batch in enumerate(batches):
            is_last = b_idx == len(batches) - 1
            target = out_video.with_name(f".{out_video.stem}.cap_final.mp4") if is_last else (cap_dir / f"pass_{b_idx}.mp4")
            cmd = ["ffmpeg", "-y", "-v", "error", "-i", str(current_src)]
            for _, _, png in batch:
                cmd.extend(["-i", str(png)])

            filters: list[str] = []
            prev_label = "0:v"
            for i, (start_s, end_s, _) in enumerate(batch):
                in_idx = i + 1
                out_label = "vout" if i == len(batch) - 1 else f"v{i}"
                filters.append(
                    f"[{prev_label}][{in_idx}:v]overlay=x=(W-w)/2:y={y_expr}:"
                    f"enable='gte(t,{start_s:.3f})*lt(t,{end_s:.3f})'[{out_label}]"
                )
                prev_label = out_label

            cmd.extend(
                [
                    "-filter_complex", ";".join(filters),
                    "-map", "[vout]",
                    "-map", "0:a?",
                    *get_h264_encoder_args(quality="standard"),
                    "-c:a", "copy",
                    "-movflags", "+faststart",
                    str(target),
                ]
            )
            run_cmd(cmd, f"ffmpeg:burn_captions_{b_idx}")
            if not is_last:
                temp_outputs.append(target)
            current_src = target

        os.replace(current_src, out_video)
    finally:
        for tmp in temp_outputs:
            tmp.unlink(missing_ok=True)
        for _, _, png in cue_pngs:
            png.unlink(missing_ok=True)

    return out_video


def master_audio_timeline(
    *,
    total_video_dur: float,
    intro_audio: Path | None,
    intro_duration: float,
    outro_audio: Path | None,
    outro_start: float,
    outro_duration: float,
    scenes: list[RecordedScene],
    work_dir: Path,
    bgm_path: Path | None = None,
    effective_intro_offset: float | None = None,
) -> Path:
    """Place voiceovers on timeline, apply studio EQ/comp + 2-pass -14 LUFS + optional sidechain BGM."""
    if bgm_path is not None and not bgm_path.exists():
        raise FileNotFoundError(f"Background music file not found: {bgm_path}")

    work_dir.mkdir(parents=True, exist_ok=True)
    mixed_audio = work_dir / "mixed_audio.m4a"
    intro_off = intro_duration if effective_intro_offset is None else effective_intro_offset

    audio_inputs: list[tuple[Path, int]] = []
    if intro_audio is not None and intro_duration > 0:
        audio_inputs.append((intro_audio, 300))
    for sc in scenes:
        delay_ms = int(round((intro_off + sc.start_sec) * 1000))
        audio_inputs.append((sc.audio_path, delay_ms))
    if outro_audio is not None and outro_duration > 0:
        audio_inputs.append((outro_audio, int(round((outro_start + 0.30) * 1000))))

    if not audio_inputs:
        raise ValueError("No audio clips provided to master_audio_timeline.")

    filter_parts: list[str] = []
    mix_labels: list[str] = []
    for idx, (_, delay_ms) in enumerate(audio_inputs):
        lbl = f"a{idx}"
        filter_parts.append(
            f"[{idx}:a]aresample=48000,aformat=channel_layouts=stereo,adelay={delay_ms}|{delay_ms}[{lbl}]"
        )
        mix_labels.append(f"[{lbl}]")

    n_inputs = len(audio_inputs)
    vox_pre_wav = work_dir / "vox_pre_loudnorm.wav"
    vox_pre_chain = (
        f"{''.join(mix_labels)}amix=inputs={n_inputs}:duration=longest:dropout_transition=0:normalize=0,"
        f"apad=whole_dur={total_video_dur:.3f},"
        f"{STUDIO_VOX_FILTERS}[vox_pre]"
    )
    pre_cmd = ["ffmpeg", "-y"]
    for path, _ in audio_inputs:
        pre_cmd.extend(["-i", str(path)])
    pre_cmd.extend(
        [
            "-filter_complex", ";".join(filter_parts + [vox_pre_chain]),
            "-map", "[vox_pre]",
            "-t", f"{total_video_dur:.3f}",
            "-c:a", "pcm_s24le", "-ar", "48000",
            str(vox_pre_wav),
        ]
    )
    run_cmd(pre_cmd, "ffmpeg:mix_vox_pre")

    linear_loudnorm = _measure_two_pass_loudnorm(vox_pre_wav)

    if bgm_path is not None:
        final_audio_cmd = [
            "ffmpeg", "-y",
            "-i", str(vox_pre_wav),
            "-stream_loop", "-1", "-i", str(bgm_path),
            "-filter_complex",
            ";".join(
                [
                    f"[0:a]{linear_loudnorm},asplit=2[vox][vox_sc]",
                    (
                        f"[1:a]aresample=48000,aformat=channel_layouts=stereo,"
                        f"atrim=0:{total_video_dur:.3f},volume=0.14,"
                        f"afade=t=in:st=0:d=1.2,afade=t=out:st={max(1.0, total_video_dur - 1.5):.3f}:d=1.5[bgm]"
                    ),
                    "[bgm][vox_sc]sidechaincompress=threshold=0.02:ratio=6:attack=25:release=350[bgm_ducked]",
                    "[vox][bgm_ducked]amix=inputs=2:duration=first:normalize=0,alimiter=limit=0.95[aout]",
                ]
            ),
            "-map", "[aout]",
            "-t", f"{total_video_dur:.3f}",
            "-c:a", "aac", "-b:a", "192k", "-ar", "48000",
            str(mixed_audio),
        ]
    else:
        final_audio_cmd = [
            "ffmpeg", "-y",
            "-i", str(vox_pre_wav),
            "-af", linear_loudnorm,
            "-t", f"{total_video_dur:.3f}",
            "-c:a", "aac", "-b:a", "192k", "-ar", "48000",
            str(mixed_audio),
        ]
    run_cmd(final_audio_cmd, "ffmpeg:mix_audio")
    vox_pre_wav.unlink(missing_ok=True)
    return mixed_audio


def mux_video_and_audio(video_only: Path, mixed_audio: Path, out_mp4: Path) -> Path:
    """Stream-copy mux video and mastered audio with +faststart."""
    out_mp4.parent.mkdir(parents=True, exist_ok=True)
    run_cmd(
        [
            "ffmpeg", "-y",
            "-i", str(video_only),
            "-i", str(mixed_audio),
            "-map", "0:v:0", "-map", "1:a:0",
            "-c:v", "copy", "-c:a", "copy",
            "-movflags", "+faststart",
            "-shortest",
            str(out_mp4),
        ],
        "ffmpeg:final_mux",
    )
    return out_mp4


def assemble_youtube_video(
    *,
    intro_png: Path | None,
    intro_audio: Path | None,
    intro_duration: float,
    outro_png: Path | None,
    outro_audio: Path | None,
    outro_duration: float,
    raw_screen_video: Path,
    scenes: list[RecordedScene],
    out_mp4: Path,
    work_dir: Path,
    bgm_path: Path | None = None,
    video_width: int = 1920,
    video_height: int = 1080,
    intro_video: Path | None = None,
    outro_video: Path | None = None,
    transition: str = "smoothleft",
    transition_dur: float = 0.6,
) -> AssemblyResult:
    """Assemble optional intro + 1080p recording + optional outro with xfade transitions & studio audio."""
    if bgm_path is not None and not bgm_path.exists():
        raise FileNotFoundError(f"Background music file not found: {bgm_path}")

    work_dir.mkdir(parents=True, exist_ok=True)
    out_mp4.parent.mkdir(parents=True, exist_ok=True)

    intro_clip = work_dir / "00_intro.mp4"
    main_clip = work_dir / "01_main.mp4"
    outro_clip = work_dir / "02_outro.mp4"
    video_only = work_dir / "combined_video.mp4"

    clips_to_concat: list[tuple[Path, float]] = []
    use_xfade = transition.lower() not in ("", "none", "cut")

    actual_intro_dur = 0.0
    if (intro_video is not None or intro_png is not None) and intro_duration > 0:
        if intro_video is not None:
            iv_dur = probe_duration(intro_video)
            pad_i = max(0.0, intro_duration - iv_dur)
            vf_i = [f"scale={video_width}:{video_height}", "fps=30"]
            if pad_i > 0.05:
                vf_i.append(f"tpad=stop_mode=clone:stop_duration={pad_i:.3f}")
            vf_i.append("fade=t=in:st=0:d=0.35")
            if not use_xfade:
                vf_i.append(f"fade=t=out:st={max(0.2, intro_duration - 0.45):.3f}:d=0.45")
            run_cmd(
                [
                    "ffmpeg", "-y",
                    "-i", str(intro_video),
                    "-t", f"{intro_duration:.3f}",
                    "-vf", ",".join(vf_i),
                    *get_h264_encoder_args(quality="standard"),
                    "-an", str(intro_clip),
                ],
                "ffmpeg:intro_clip_anim",
            )
        else:
            vf_i = f"scale={video_width}:{video_height},fps=30,fade=t=in:st=0:d=0.4"
            if not use_xfade:
                vf_i += f",fade=t=out:st={max(0.2, intro_duration - 0.45):.3f}:d=0.45"
            run_cmd(
                [
                    "ffmpeg", "-y",
                    "-loop", "1", "-i", str(intro_png),
                    "-t", f"{intro_duration:.3f}",
                    "-vf", vf_i,
                    *get_h264_encoder_args(quality="standard"),
                    "-an", str(intro_clip),
                ],
                "ffmpeg:intro_clip",
            )
        actual_intro_dur = probe_duration(intro_clip)
        clips_to_concat.append((intro_clip, actual_intro_dur))

    raw_dur = probe_duration(raw_screen_video)
    required_main_dur = max(
        (sc.start_sec + sc.audio_duration + 0.35 for sc in scenes),
        default=0.0,
    )
    pad_sec = max(0.0, required_main_dur - raw_dur)
    effective_main_dur = raw_dur + pad_sec
    main_vf_parts = [
        f"scale={video_width}:{video_height}:flags=lanczos:force_original_aspect_ratio=decrease",
        f"pad={video_width}:{video_height}:(ow-iw)/2:(oh-ih)/2:color=white",
        "fps=30",
    ]
    if pad_sec > 0.05:
        main_vf_parts.append(f"tpad=stop_mode=clone:stop_duration={pad_sec:.3f}")
    if not (use_xfade and actual_intro_dur > 0):
        main_vf_parts.append("fade=t=in:st=0:d=0.35")
    if not (use_xfade and (outro_video is not None or outro_png is not None) and outro_duration > 0):
        main_vf_parts.append(f"fade=t=out:st={max(0.2, effective_main_dur - 0.4):.3f}:d=0.4")

    run_cmd(
        [
            "ffmpeg", "-y",
            "-i", str(raw_screen_video),
            "-vf", ",".join(main_vf_parts),
            *get_h264_encoder_args(quality="standard"),
            "-an", str(main_clip),
        ],
        "ffmpeg:main_clip",
    )
    main_clip_dur = probe_duration(main_clip)
    clips_to_concat.append((main_clip, main_clip_dur))

    actual_outro_dur = 0.0
    if (outro_video is not None or outro_png is not None) and outro_duration > 0:
        if outro_video is not None:
            ov_dur = probe_duration(outro_video)
            pad_o = max(0.0, outro_duration - ov_dur)
            vf_o = [f"scale={video_width}:{video_height}", "fps=30"]
            if pad_o > 0.05:
                vf_o.append(f"tpad=stop_mode=clone:stop_duration={pad_o:.3f}")
            if not use_xfade:
                vf_o.append("fade=t=in:st=0:d=0.4")
            vf_o.append(f"fade=t=out:st={max(0.2, outro_duration - 0.5):.3f}:d=0.5")
            run_cmd(
                [
                    "ffmpeg", "-y",
                    "-i", str(outro_video),
                    "-t", f"{outro_duration:.3f}",
                    "-vf", ",".join(vf_o),
                    *get_h264_encoder_args(quality="standard"),
                    "-an", str(outro_clip),
                ],
                "ffmpeg:outro_clip_anim",
            )
        else:
            vf_o = f"scale={video_width}:{video_height},fps=30"
            if not use_xfade:
                vf_o += ",fade=t=in:st=0:d=0.4"
            vf_o += f",fade=t=out:st={max(0.2, outro_duration - 0.5):.3f}:d=0.5"
            run_cmd(
                [
                    "ffmpeg", "-y",
                    "-loop", "1", "-i", str(outro_png),
                    "-t", f"{outro_duration:.3f}",
                    "-vf", vf_o,
                    *get_h264_encoder_args(quality="standard"),
                    "-an", str(outro_clip),
                ],
                "ffmpeg:outro_clip",
            )
        actual_outro_dur = probe_duration(outro_clip)
        clips_to_concat.append((outro_clip, actual_outro_dur))

    if use_xfade and len(clips_to_concat) > 1:
        xf_cmd = ["ffmpeg", "-y"]
        for c_path, _ in clips_to_concat:
            xf_cmd.extend(["-i", str(c_path)])
        xf_filters: list[str] = []
        for idx in range(len(clips_to_concat)):
            xf_filters.append(f"[{idx}:v]settb=AVTB,fps=30,format=yuv420p[v{idx}]")
        cur_label = "v0"
        cur_dur = clips_to_concat[0][1]
        td = max(0.2, min(1.5, transition_dur))
        for idx in range(1, len(clips_to_concat)):
            offset = max(0.1, cur_dur - td)
            next_label = f"xf{idx}" if idx < len(clips_to_concat) - 1 else "vout"
            xf_filters.append(
                f"[{cur_label}][v{idx}]xfade=transition={transition}:duration={td:.3f}:offset={offset:.3f}[{next_label}]"
            )
            cur_label = next_label
            cur_dur = offset + clips_to_concat[idx][1]
        xf_cmd.extend(
            [
                "-filter_complex", ";".join(xf_filters),
                "-map", "[vout]",
                *get_h264_encoder_args(quality="standard"),
                "-an", str(video_only),
            ]
        )
        run_cmd(xf_cmd, "ffmpeg:xfade_video")
        effective_intro_offset = max(0.0, actual_intro_dur - td) if actual_intro_dur > 0 else 0.0
        outro_start = max(0.0, effective_intro_offset + main_clip_dur - td) if actual_outro_dur > 0 else (effective_intro_offset + main_clip_dur)
    else:
        concat_list = work_dir / "concat.txt"
        concat_list.write_text(
            "".join(f"file '{_escape_concat_path(c)}'\n" for c, _ in clips_to_concat),
            encoding="utf-8",
        )
        run_cmd(
            ["ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", str(concat_list), "-c", "copy", str(video_only)],
            "ffmpeg:concat_video",
        )
        effective_intro_offset = actual_intro_dur
        outro_start = effective_intro_offset + main_clip_dur

    total_video_dur = probe_duration(video_only)
    mixed_audio = master_audio_timeline(
        total_video_dur=total_video_dur,
        intro_audio=intro_audio,
        intro_duration=actual_intro_dur,
        outro_audio=outro_audio,
        outro_start=outro_start,
        outro_duration=outro_duration,
        scenes=scenes,
        work_dir=work_dir,
        bgm_path=bgm_path,
        effective_intro_offset=effective_intro_offset,
    )
    mux_video_and_audio(video_only, mixed_audio, out_mp4)
    return AssemblyResult(
        intro_duration=effective_intro_offset,
        main_duration=main_clip_dur,
        outro_start=outro_start,
        total_duration=total_video_dur,
    )
