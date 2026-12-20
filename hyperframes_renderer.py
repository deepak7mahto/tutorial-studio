#!/usr/bin/env python3
"""HyperFrames Rendering Backend for Tutorial Studio.

Compiles declarative storyboards (pure motion-graphics scenes, custom HTML
compositions, or hybrid Playwright-captured live walkthrough segments) into a
self-contained HyperFrames project, runs `hyperframes check` (optional) and
`hyperframes render` with `HYPERFRAMES_NO_TELEMETRY=1`, and returns the
deterministic silent video track for studio `-14 LUFS` audio mastering & muxing.
"""

from __future__ import annotations

import base64
import html as html_lib
import json
import os
import re
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from engine import BrandTheme, RecordedScene, _validate_css_color, get_h264_encoder_args, probe_duration, run_cmd

PINNED_HYPERFRAMES_VERSION = "0.10.45"
GSAP_CDN_FALLBACK = "https://cdn.jsdelivr.net/npm/gsap@3.15.0/dist/gsap.min.js"


@dataclass
class HyperFramesSceneInput:
    """Resolved scene input for HyperFrames project compilation."""

    id: str
    chapter_num: str
    title: str
    subtitle: str
    duration: float
    audio_path: Path | None
    audio_duration: float
    audio_offset: float = 0.0
    visual: dict[str, Any] = field(default_factory=dict)
    composition_src: Path | None = None
    captured_video: Path | None = None
    background_image: Path | None = None
    eyebrow: str = ""
    pills: list[str] = field(default_factory=list)
    footer: str | None = None
    kind: str = "scene"  # "intro" | "scene" | "outro"


@dataclass
class HyperFramesBuildResult:
    """Result of compiling and rendering a HyperFrames project."""

    project_dir: Path
    video_path: Path
    total_duration: float
    intro_duration: float
    outro_start: float
    scene_timings: list[tuple[float, float]]  # (start_sec, end_sec) relative to main start
    check_report: dict[str, Any] | None = None


def _hyperframes_env() -> dict[str, str]:
    env = os.environ.copy()
    env["HYPERFRAMES_NO_TELEMETRY"] = "1"
    env["DO_NOT_TRACK"] = "1"
    env["CI"] = env.get("CI", "1")
    return env


def resolve_hyperframes_command(explicit_bin: str | None = None) -> list[str]:
    """Resolve the HyperFrames CLI without interactive npm prompts."""
    if explicit_bin:
        return [explicit_bin]

    env_bin = os.environ.get("HYPERFRAMES_BIN", "").strip()
    if env_bin:
        return [env_bin]

    which_bin = shutil.which("hyperframes")
    if which_bin:
        return [which_bin]

    npx_cache = Path.home() / ".npm" / "_npx"
    if npx_cache.exists():
        candidates: list[tuple[float, Path]] = []
        for bin_path in npx_cache.glob("*/node_modules/.bin/hyperframes"):
            if bin_path.is_file() and os.access(bin_path, os.X_OK):
                pkg_json = bin_path.parent.parent / "hyperframes" / "package.json"
                ver_score = 1.0 if pkg_json.exists() else 0.0
                try:
                    if pkg_json.exists():
                        data = json.loads(pkg_json.read_text(encoding="utf-8"))
                        if data.get("version") == PINNED_HYPERFRAMES_VERSION:
                            ver_score = 2.0
                except Exception:
                    pass
                candidates.append((ver_score + bin_path.stat().st_mtime * 1e-12, bin_path))
        if candidates:
            candidates.sort(key=lambda item: item[0], reverse=True)
            return [str(candidates[0][1])]

    npx_bin = shutil.which("npx")
    if npx_bin:
        return [npx_bin, "--yes", f"hyperframes@{PINNED_HYPERFRAMES_VERSION}"]

    raise RuntimeError(
        "HyperFrames CLI not found. Install Node.js (>=22.19) or set HYPERFRAMES_BIN."
    )


def _find_vendored_gsap(hf_cmd: list[str]) -> Path | None:
    """Locate vendored gsap.min.js shipped inside the cached HyperFrames package."""
    exe = Path(hf_cmd[0])
    if exe.name == "hyperframes":
        resolved = exe.resolve()
        # .../node_modules/hyperframes/bin/hyperframes.mjs -> .../hyperframes/dist/vendor/npm/gsap@*/dist/gsap.min.js
        pkg_root = resolved.parent.parent
        vendor_root = pkg_root / "dist" / "vendor" / "npm"
        if vendor_root.exists():
            matches = sorted(vendor_root.glob("gsap@*/dist/gsap.min.js"), reverse=True)
            if matches:
                return matches[0]
    return None


def _run_hf(cmd: list[str], cwd: Path, label: str) -> str:
    proc = subprocess.run(
        cmd,
        cwd=str(cwd),
        env=_hyperframes_env(),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        raise RuntimeError(
            f"[{label}] Command failed (rc={proc.returncode}):\n"
            f"CMD: {' '.join(cmd)}\n"
            f"STDOUT:\n{proc.stdout[-1200:]}\n"
            f"STDERR:\n{proc.stderr[-1500:]}"
        )
    return proc.stdout.strip()


def _image_data_uri(path: Path) -> str:
    ext = path.suffix.lower().lstrip(".")
    mime = "image/jpeg" if ext in ("jpg", "jpeg") else ("image/webp" if ext == "webp" else ("image/svg+xml" if ext == "svg" else "image/png"))
    b64 = base64.b64encode(path.read_bytes()).decode("ascii")
    return f"data:{mime};base64,{b64}"


def _copy_asset(src: Path, assets_dir: Path, target_name: str | None = None) -> str:
    assets_dir.mkdir(parents=True, exist_ok=True)
    dest_name = target_name or src.name
    dest = assets_dir / dest_name
    if not dest.exists() or dest.stat().st_size != src.stat().st_size:
        shutil.copy2(src, dest)
    return f"assets/{dest_name}"


def _render_card_template(
    comp_id: str,
    *,
    brand: BrandTheme,
    width: int,
    height: int,
    duration: float,
    eyebrow: str,
    title: str,
    subtitle: str,
    pills: list[str],
    footer: str | None,
    background_image_rel: str | None,
) -> str:
    esc = html_lib.escape
    accent = _validate_css_color(brand.accent_color, "#2563eb")
    accent_dark = _validate_css_color(brand.accent_dark, "#1d4ed8")
    is_vertical = height > width
    card_w = "88%" if is_vertical else "84%"
    card_pad = "72px 56px" if is_vertical else "76px 88px"
    h1_size = 64 if is_vertical else 74
    sub_size = 28 if is_vertical else 30
    pill_size = 20
    foot_size = 20 if is_vertical else 22
    foot_dir = "column" if is_vertical else "row"
    foot_align = "flex-start" if is_vertical else "center"
    foot_gap = "10px" if is_vertical else "0px"
    footer_right = esc(footer or brand.website)
    pills_html = "".join(f'<span class="pill">{esc(str(p))}</span>' for p in pills)

    poster_html = ""
    poster_css = ""
    if background_image_rel:
        poster_html = f'<img id="{comp_id}-poster" class="poster-bg" src="{esc(background_image_rel)}" alt="" /><div class="poster-scrim"></div>'
        poster_css = """
    #root { background: #020617; color: #f8fafc; }
    .blob1, .blob2 { display: none; }
    .poster-bg {
      position: absolute; inset: 0; width: 100%; height: 100%;
      object-fit: cover; z-index: 0;
    }
    .poster-scrim {
      position: absolute; inset: 0;
      background: linear-gradient(160deg, rgba(2, 6, 23, 0.35) 0%, rgba(0, 20, 64, 0.72) 55%, rgba(2, 6, 23, 0.88) 100%);
      z-index: 1;
    }
    .card {
      background: rgba(15, 23, 42, 0.62);
      border: 1.5px solid rgba(148, 163, 184, 0.28);
      box-shadow: 0 32px 80px rgba(0, 0, 0, 0.45);
    }
    .eyebrow { color: #38bdf8; }
    h1 { color: #ffffff; }
    .subtitle { color: #e2e8f0; }
    .pill {
      background: rgba(2, 132, 199, 0.22);
      border: 1.5px solid rgba(56, 189, 248, 0.45);
      color: #e0f2fe;
    }
    .footer { border-top: 1.5px solid rgba(148, 163, 184, 0.25); color: #cbd5e1; }
    .footer strong { color: #38bdf8; }
"""

    fade_out_at = max(0.3, duration - 0.35)
    poster_tween = (
        f'.fromTo("#{comp_id}-poster", {{ scale: 1 }}, {{ scale: 1.07, duration: {duration:.2f}, ease: "none" }}, 0)'
        if background_image_rel
        else ""
    )

    return f"""<template>
  <style>
    #root {{
      position: absolute;
      inset: 0;
      font-family: Inter, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
      background: radial-gradient(circle at 18% 20%, color-mix(in srgb, {accent} 10%, #ffffff) 0%, #ffffff 50%, color-mix(in srgb, {accent} 14%, #ffffff) 100%);
      color: #0f172a;
      display: flex;
      align-items: center;
      justify-content: center;
      overflow: hidden;
    }}
    .blob1 {{
      position: absolute; width: 640px; height: 640px; border-radius: 9999px;
      background: radial-gradient(circle, color-mix(in srgb, {accent} 24%, transparent), transparent 70%);
      top: -180px; right: -120px;
    }}
    .blob2 {{
      position: absolute; width: 520px; height: 520px; border-radius: 9999px;
      background: radial-gradient(circle, rgba(14,165,233,0.18), rgba(14,165,233,0));
      bottom: -160px; left: -100px;
    }}
    .card {{
      position: relative; z-index: 2; width: {card_w}; max-width: 1480px;
      background: rgba(255, 255, 255, 0.94);
      border: 1.5px solid #e2e8f0; border-radius: 36px; padding: {card_pad};
      box-shadow: 0 32px 80px rgba(15, 23, 42, 0.08);
    }}
    .brand-row {{ display: flex; align-items: center; gap: 16px; margin-bottom: 34px; }}
    .logo {{
      width: 56px; height: 56px; border-radius: 16px;
      background: linear-gradient(135deg, {accent}, {accent_dark});
      display: flex; align-items: center; justify-content: center;
      color: #fff; font-weight: 800; font-size: 28px;
    }}
    .eyebrow {{
      font-size: 20px; font-weight: 700; letter-spacing: 0.08em;
      text-transform: uppercase; color: {accent};
    }}
    h1 {{
      font-size: {h1_size}px; font-weight: 800; line-height: 1.08;
      letter-spacing: -0.03em; color: #0f172a; margin-bottom: 24px;
    }}
    .subtitle {{
      font-size: {sub_size}px; line-height: 1.45; color: #475569;
      max-width: 1120px; margin-bottom: 42px;
    }}
    .pills {{ display: flex; flex-wrap: wrap; gap: 14px; margin-bottom: 48px; }}
    .pill {{
      padding: 12px 22px; border-radius: 9999px;
      background: color-mix(in srgb, {accent} 8%, #ffffff);
      border: 1.5px solid color-mix(in srgb, {accent} 25%, #ffffff);
      color: {accent_dark}; font-size: {pill_size}px; font-weight: 600;
    }}
    .footer {{
      display: flex; flex-direction: {foot_dir}; align-items: {foot_align};
      justify-content: space-between; gap: {foot_gap}; padding-top: 28px;
      border-top: 1.5px solid #e2e8f0; font-size: {foot_size}px;
      color: #64748b; font-weight: 600;
    }}
    .footer strong {{ color: {accent}; }}
    {poster_css}
  </style>

  <div id="root" data-composition-id="{comp_id}" data-width="{width}" data-height="{height}">
    {poster_html}
    <div id="{comp_id}-b1" class="blob1"></div>
    <div id="{comp_id}-b2" class="blob2"></div>
    <div id="{comp_id}-card" class="card">
      <div id="{comp_id}-brand" class="brand-row">
        <div class="logo">{esc(brand.logo_letter)}</div>
        <div class="eyebrow">{esc(eyebrow)}</div>
      </div>
      <h1 id="{comp_id}-h1">{esc(title)}</h1>
      <p id="{comp_id}-sub" class="subtitle">{esc(subtitle)}</p>
      <div id="{comp_id}-pills" class="pills">{pills_html}</div>
      <div id="{comp_id}-footer" class="footer">
        <span>{esc(brand.name)} · {esc(brand.tagline)}</span>
        <strong>{footer_right}</strong>
      </div>
    </div>
  </div>

  <script>
    const tl = gsap.timeline({{ paused: true }});
    tl.fromTo("#{comp_id}-card", {{ opacity: 0, y: 28, scale: 0.985 }}, {{ opacity: 1, y: 0, scale: 1, duration: 0.5, ease: "power3.out" }}, 0.05)
      .fromTo("#{comp_id}-brand", {{ opacity: 0, y: 18 }}, {{ opacity: 1, y: 0, duration: 0.45, ease: "power3.out" }}, 0.14)
      .fromTo("#{comp_id}-h1", {{ opacity: 0, y: 24 }}, {{ opacity: 1, y: 0, duration: 0.5, ease: "power3.out" }}, 0.24)
      .fromTo("#{comp_id}-sub", {{ opacity: 0, y: 18 }}, {{ opacity: 1, y: 0, duration: 0.45, ease: "power3.out" }}, 0.36)
      .fromTo("#{comp_id}-pills", {{ opacity: 0, y: 14 }}, {{ opacity: 1, y: 0, duration: 0.45, ease: "power3.out" }}, 0.48)
      .fromTo("#{comp_id}-footer", {{ opacity: 0, y: 12 }}, {{ opacity: 1, y: 0, duration: 0.4, ease: "power3.out" }}, 0.58)
      .fromTo("#{comp_id}-b1", {{ x: 0, y: 0, scale: 1 }}, {{ x: -36, y: 28, scale: 1.08, duration: {duration:.2f}, ease: "sine.inOut" }}, 0)
      .fromTo("#{comp_id}-b2", {{ x: 0, y: 0, scale: 1 }}, {{ x: 34, y: -24, scale: 1.08, duration: {duration:.2f}, ease: "sine.inOut" }}, 0)
      {poster_tween}
      .fromTo("#root", {{ opacity: 1 }}, {{ opacity: 0, duration: 0.32, ease: "power2.in" }}, {fade_out_at:.2f});
    window.__timelines = window.__timelines || {{}};
    window.__timelines["{comp_id}"] = tl;
  </script>
</template>
"""


def _render_hero_kpi_template(
    comp_id: str,
    *,
    brand: BrandTheme,
    width: int,
    height: int,
    duration: float,
    scene: HyperFramesSceneInput,
) -> str:
    esc = html_lib.escape
    vis = scene.visual
    accent = _validate_css_color(brand.accent_color, "#2563eb")
    accent_dark = _validate_css_color(brand.accent_dark, "#1d4ed8")
    is_vertical = height > width

    badge_text = str(vis.get("badge") or scene.eyebrow or f"{brand.name} · {brand.tagline}")
    headline = str(vis.get("headline") or scene.title)
    accent_phrase = str(vis.get("accent_text") or "")
    if accent_phrase and accent_phrase in headline:
        parts = headline.split(accent_phrase, 1)
        headline_html = f'{esc(parts[0])}<span class="accent">{esc(accent_phrase)}</span>{esc(parts[1])}'
    else:
        headline_html = esc(headline)

    sub_text = str(vis.get("subtitle") or scene.subtitle or "")
    kpis = vis.get("kpis") or []
    cols = 2 if is_vertical else max(1, min(4, len(kpis) or 1))
    pad = "64px 56px" if is_vertical else "80px 120px"
    h1_size = 64 if is_vertical else 82
    sub_size = 28 if is_vertical else 32
    fade_out_at = max(0.3, duration - 0.35)

    kpi_cards_html = []
    kpi_tweens = []
    for idx, kpi in enumerate(kpis, start=1):
        val = esc(str(kpi.get("value", "")))
        lbl = esc(str(kpi.get("label", "")))
        kpi_cards_html.append(
            f'<div id="{comp_id}-kpi-{idx}" class="kpi-card">'
            f'<div class="kpi-val">{val}</div>'
            f'<div class="kpi-label">{lbl}</div>'
            f"</div>"
        )
        t_at = 0.85 + (idx - 1) * 0.14
        kpi_tweens.append(
            f'.fromTo("#{comp_id}-kpi-{idx}", {{ opacity: 0, y: 28, scale: 0.96 }}, {{ opacity: 1, y: 0, scale: 1, duration: 0.4, ease: "power3.out" }}, {t_at:.2f})'
        )

    kpis_block = f'<div class="hook-kpis">{"".join(kpi_cards_html)}</div>' if kpis else ""
    tweens_joined = "\n      ".join(kpi_tweens)

    return f"""<template>
  <style>
    #root {{
      position: absolute; inset: 0;
      background: radial-gradient(circle at 80% 15%, color-mix(in srgb, {accent} 10%, #ffffff) 0%, #f8fafc 55%, #f1f5f9 100%);
      display: flex; flex-direction: column; align-items: center; justify-content: center;
      padding: {pad}; font-family: Inter, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
      color: #0f172b;
    }}
    .hook-badge {{
      display: inline-flex; align-items: center; gap: 14px;
      padding: 12px 26px; border-radius: 999px;
      background: #ffffff; border: 1.5px solid #e2e8f0;
      box-shadow: 0 8px 24px rgba(15, 23, 43, 0.06); margin-bottom: 34px;
    }}
    .hook-dot {{
      width: 28px; height: 28px; border-radius: 8px;
      background: linear-gradient(135deg, {accent}, {accent_dark});
      color: #fff; font-size: 16px; font-weight: 800;
      display: flex; align-items: center; justify-content: center;
    }}
    .hook-badge span {{ font-size: 22px; font-weight: 600; color: {accent}; }}
    .hook-title {{
      text-align: center; font-size: {h1_size}px; font-weight: 800; line-height: 1.08;
      letter-spacing: -0.035em; color: #0f172b; max-width: 1440px; margin-bottom: 26px;
    }}
    .hook-title .accent {{ color: {accent}; }}
    .hook-sub {{
      text-align: center; font-size: {sub_size}px; font-weight: 500; line-height: 1.4;
      color: #45556c; max-width: 1120px; margin-bottom: 52px;
    }}
    .hook-kpis {{
      display: grid; grid-template-columns: repeat({cols}, 1fr);
      gap: 24px; width: 100%; max-width: 1440px;
    }}
    .kpi-card {{
      background: #ffffff; border: 1.5px solid #e2e8f0; border-radius: 20px;
      padding: 28px 26px; box-shadow: 0 12px 30px rgba(15, 23, 43, 0.05); text-align: center;
    }}
    .kpi-val {{ font-size: 46px; font-weight: 800; color: {accent}; letter-spacing: -0.03em; margin-bottom: 8px; }}
    .kpi-label {{ font-size: 20px; font-weight: 600; color: #45556c; }}
  </style>

  <div id="root" data-composition-id="{comp_id}" data-width="{width}" data-height="{height}">
    <div id="{comp_id}-badge" class="hook-badge">
      <div class="hook-dot">{esc(brand.logo_letter)}</div>
      <span>{esc(badge_text)}</span>
    </div>
    <h1 id="{comp_id}-title" class="hook-title">{headline_html}</h1>
    <p id="{comp_id}-sub" class="hook-sub">{esc(sub_text)}</p>
    {kpis_block}
  </div>

  <script>
    const tl = gsap.timeline({{ paused: true }});
    tl.fromTo("#{comp_id}-badge", {{ opacity: 0, y: 22 }}, {{ opacity: 1, y: 0, duration: 0.42, ease: "power3.out" }}, 0.08)
      .fromTo("#{comp_id}-title", {{ opacity: 0, y: 30 }}, {{ opacity: 1, y: 0, duration: 0.52, ease: "power3.out" }}, 0.25)
      .fromTo("#{comp_id}-sub", {{ opacity: 0, y: 22 }}, {{ opacity: 1, y: 0, duration: 0.48, ease: "power3.out" }}, 0.5)
      {tweens_joined}
      .fromTo("#root", {{ opacity: 1 }}, {{ opacity: 0, duration: 0.32, ease: "power2.in" }}, {fade_out_at:.2f});
    window.__timelines = window.__timelines || {{}};
    window.__timelines["{comp_id}"] = tl;
  </script>
</template>
"""


def _render_ui_focus_template(
    comp_id: str,
    *,
    brand: BrandTheme,
    width: int,
    height: int,
    duration: float,
    scene: HyperFramesSceneInput,
    image_rel: str,
) -> str:
    esc = html_lib.escape
    vis = scene.visual
    accent = _validate_css_color(brand.accent_color, "#2563eb")
    is_vertical = height > width
    kicker = str(vis.get("kicker") or f"Chapter {scene.chapter_num}")
    headline = str(vis.get("headline") or scene.title)
    pill = str(vis.get("pill") or scene.subtitle or brand.name)
    pad = "48px 40px" if is_vertical else "48px 96px"
    frame_w = 980 if is_vertical else 1640
    frame_h = 1480 if is_vertical else 810
    head_size = 38 if is_vertical else 46
    fade_out_at = max(0.3, duration - 0.35)

    zoom = vis.get("zoom") or {}
    zoom_scale = float(zoom.get("scale", 1.18))
    zoom_x = int(zoom.get("x", -90))
    zoom_y = int(zoom.get("y", -25))
    zoom_at = float(zoom.get("at", min(1.2, duration * 0.25)))
    zoom_dur = float(zoom.get("duration", 1.4))

    cursor = vis.get("cursor_target")
    cursor_html = ""
    cursor_tween = ""
    if isinstance(cursor, dict):
        cx = int(cursor.get("x", frame_w // 2))
        cy = int(cursor.get("y", frame_h // 2))
        move_at = float(cursor.get("at", zoom_at + 0.6))
        click_at = float(cursor.get("click_at", move_at + 0.9))
        cursor_html = f"""
      <svg id="{comp_id}-cursor" class="ui-cursor" viewBox="0 0 32 32" fill="none">
        <path d="M5 3L25 14L15.5 17.2L12.2 26.5L5 3Z" fill="#0F172B" stroke="#FFFFFF" stroke-width="2.5" stroke-linejoin="round" />
      </svg>"""
        cursor_tween = (
            f'.fromTo("#{comp_id}-cursor", {{ x: {frame_w - 80}, y: {frame_h - 60}, opacity: 0 }}, {{ x: {cx}, y: {cy}, opacity: 1, duration: 0.8, ease: "power3.out" }}, {move_at:.2f})'
            f'.fromTo("#{comp_id}-cursor", {{ scale: 1 }}, {{ scale: 0.82, duration: 0.12, yoyo: true, repeat: 1 }}, {click_at:.2f})'
        )

    return f"""<template>
  <style>
    #root {{
      position: absolute; inset: 0; background: #f8fafc;
      display: flex; flex-direction: column; align-items: center; justify-content: center;
      padding: {pad}; font-family: Inter, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
    }}
    .ui-header {{
      width: 100%; max-width: {frame_w}px; display: flex;
      align-items: center; justify-content: space-between; margin-bottom: 22px; gap: 16px;
    }}
    .ui-kicker {{
      font-size: 20px; font-weight: 700; color: {accent};
      text-transform: uppercase; letter-spacing: 0.08em; margin-bottom: 4px;
    }}
    .ui-headline {{ font-size: {head_size}px; font-weight: 800; color: #0f172b; letter-spacing: -0.025em; }}
    .ui-pill {{
      padding: 12px 24px; border-radius: 999px; background: {accent};
      color: #ffffff; font-size: 22px; font-weight: 700; white-space: nowrap;
      box-shadow: 0 10px 28px color-mix(in srgb, {accent} 28%, transparent);
    }}
    .ui-frame {{
      position: relative; width: {frame_w}px; height: {frame_h}px;
      border-radius: 24px; overflow: hidden; border: 2px solid #cbd5e1;
      background: #ffffff; box-shadow: 0 28px 70px rgba(15, 23, 43, 0.14);
    }}
    .ui-screen {{
      width: 100%; height: 100%; object-fit: cover; object-position: center top;
      transform-origin: 65% 50%;
    }}
    .ui-cursor {{
      position: absolute; width: 46px; height: 46px; left: 0; top: 0;
      pointer-events: none; filter: drop-shadow(0 6px 12px rgba(15, 23, 43, 0.35));
    }}
  </style>

  <div id="root" data-composition-id="{comp_id}" data-width="{width}" data-height="{height}">
    <div id="{comp_id}-header" class="ui-header">
      <div>
        <div class="ui-kicker">{esc(kicker)}</div>
        <div class="ui-headline">{esc(headline)}</div>
      </div>
      <div id="{comp_id}-pill" class="ui-pill">{esc(pill)}</div>
    </div>
    <div id="{comp_id}-frame" class="ui-frame">
      <img id="{comp_id}-screen" class="ui-screen" src="{esc(image_rel)}" alt="" />
      {cursor_html}
    </div>
  </div>

  <script>
    const tl = gsap.timeline({{ paused: true }});
    tl.fromTo("#{comp_id}-header", {{ opacity: 0, y: 20 }}, {{ opacity: 1, y: 0, duration: 0.42, ease: "power3.out" }}, 0.05)
      .fromTo("#{comp_id}-frame", {{ opacity: 0, y: 28, scale: 0.97 }}, {{ opacity: 1, y: 0, scale: 1, duration: 0.52, ease: "power3.out" }}, 0.15)
      .fromTo("#{comp_id}-screen", {{ scale: 1, x: 0, y: 0 }}, {{ scale: {zoom_scale:.3f}, x: {zoom_x}, y: {zoom_y}, duration: {zoom_dur:.2f}, ease: "power2.inOut" }}, {zoom_at:.2f})
      {cursor_tween}
      .fromTo("#root", {{ opacity: 1 }}, {{ opacity: 0, duration: 0.32, ease: "power2.in" }}, {fade_out_at:.2f});
    window.__timelines = window.__timelines || {{}};
    window.__timelines["{comp_id}"] = tl;
  </script>
</template>
"""


def _render_split_cards_template(
    comp_id: str,
    *,
    brand: BrandTheme,
    width: int,
    height: int,
    duration: float,
    scene: HyperFramesSceneInput,
    card_image_rels: list[str | None],
) -> str:
    esc = html_lib.escape
    vis = scene.visual
    accent = _validate_css_color(brand.accent_color, "#2563eb")
    is_vertical = height > width
    kicker = str(vis.get("kicker") or f"Chapter {scene.chapter_num}")
    headline = str(vis.get("headline") or scene.title)
    tags = vis.get("tags") or []
    cards = vis.get("cards") or []
    cols = 1 if is_vertical else max(1, min(3, len(cards) or 2))
    img_h = 460 if is_vertical else 620
    pad = "48px 44px" if is_vertical else "52px 96px"
    fade_out_at = max(0.3, duration - 0.35)

    tags_html = "".join(f'<div class="plat-tag">{esc(str(t))}</div>' for t in tags)
    cards_html = []
    card_tweens = []
    for idx, card in enumerate(cards, start=1):
        img_rel = card_image_rels[idx - 1] if idx - 1 < len(card_image_rels) else None
        img_tag = f'<img src="{esc(img_rel)}" alt="" />' if img_rel else ""
        c_title = esc(str(card.get("title", f"Highlight {idx}")))
        c_badge = esc(str(card.get("badge", "")))
        cards_html.append(
            f'<div id="{comp_id}-card-{idx}" class="plat-card">'
            f"{img_tag}"
            f'<div class="plat-cap">{c_title} <span>{c_badge}</span></div>'
            f"</div>"
        )
        x_from = -32 if idx % 2 == 1 else 32
        t_at = 0.22 + (idx - 1) * 0.25
        card_tweens.append(
            f'.fromTo("#{comp_id}-card-{idx}", {{ opacity: 0, x: {x_from} }}, {{ opacity: 1, x: 0, duration: 0.52, ease: "power3.out" }}, {t_at:.2f})'
        )

    return f"""<template>
  <style>
    #root {{
      position: absolute; inset: 0; background: #0f172b; color: #ffffff;
      display: flex; flex-direction: column; align-items: center; justify-content: center;
      padding: {pad}; font-family: Inter, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
    }}
    .plat-top {{
      width: 100%; max-width: 1640px; display: flex; flex-wrap: wrap;
      align-items: flex-end; justify-content: space-between; gap: 16px; margin-bottom: 28px;
    }}
    .plat-kicker {{
      font-size: 20px; font-weight: 700; color: color-mix(in srgb, {accent} 38%, #ffffff);
      text-transform: uppercase; letter-spacing: 0.08em; margin-bottom: 6px;
    }}
    .plat-title {{ font-size: {38 if is_vertical else 46}px; font-weight: 800; letter-spacing: -0.025em; }}
    .plat-tags {{ display: flex; flex-wrap: wrap; gap: 12px; }}
    .plat-tag {{
      padding: 10px 18px; border-radius: 999px;
      background: rgba(255, 255, 255, 0.1); border: 1px solid rgba(255, 255, 255, 0.18);
      font-size: 20px; font-weight: 600; color: #f8fafc;
    }}
    .plat-grid {{
      display: grid; grid-template-columns: repeat({cols}, 1fr);
      gap: 28px; width: 100%; max-width: 1640px;
    }}
    .plat-card {{
      background: #1e293b; border: 1.5px solid #334155; border-radius: 22px;
      overflow: hidden; box-shadow: 0 24px 60px rgba(0, 0, 0, 0.35);
    }}
    .plat-card img {{ width: 100%; height: {img_h}px; object-fit: cover; object-position: top center; display: block; }}
    .plat-cap {{
      padding: 20px 26px; font-size: 24px; font-weight: 700; color: #f8fafc;
      display: flex; justify-content: space-between; align-items: center; gap: 12px;
    }}
    .plat-cap span {{ font-size: 18px; font-weight: 600; color: #38bdf8; }}
  </style>

  <div id="root" data-composition-id="{comp_id}" data-width="{width}" data-height="{height}">
    <div id="{comp_id}-top" class="plat-top">
      <div>
        <div class="plat-kicker">{esc(kicker)}</div>
        <div class="plat-title">{esc(headline)}</div>
      </div>
      <div class="plat-tags">{tags_html}</div>
    </div>
    <div class="plat-grid">{"".join(cards_html)}</div>
  </div>

  <script>
    const tl = gsap.timeline({{ paused: true }});
    tl.fromTo("#{comp_id}-top", {{ opacity: 0, y: 20 }}, {{ opacity: 1, y: 0, duration: 0.45, ease: "power3.out" }}, 0.05)
      {" ".join(card_tweens)}
      .fromTo("#root", {{ opacity: 1 }}, {{ opacity: 0, duration: 0.32, ease: "power2.in" }}, {fade_out_at:.2f});
    window.__timelines = window.__timelines || {{}};
    window.__timelines["{comp_id}"] = tl;
  </script>
</template>
"""


def _render_cta_template(
    comp_id: str,
    *,
    brand: BrandTheme,
    width: int,
    height: int,
    duration: float,
    scene: HyperFramesSceneInput,
) -> str:
    esc = html_lib.escape
    vis = scene.visual
    accent = _validate_css_color(brand.accent_color, "#2563eb")
    accent_dark = _validate_css_color(brand.accent_dark, "#1d4ed8")
    is_vertical = height > width
    headline = str(vis.get("headline") or scene.title)
    sub = str(vis.get("subtitle") or scene.subtitle or brand.tagline)
    cta_label = str(vis.get("cta_label") or "Get Started →")
    cta_url = str(vis.get("url") or scene.footer or brand.website)

    return f"""<template>
  <style>
    #root {{
      position: absolute; inset: 0;
      background: radial-gradient(circle at 50% 35%, color-mix(in srgb, {accent_dark} 75%, #0f172b) 0%, #0f172b 65%, #020617 100%);
      display: flex; flex-direction: column; align-items: center; justify-content: center;
      font-family: Inter, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
      color: #ffffff; text-align: center; padding: {64 if is_vertical else 80}px;
    }}
    .cta-mark {{ display: flex; align-items: center; gap: 20px; margin-bottom: 34px; }}
    .cta-logo {{
      width: 68px; height: 68px; border-radius: 18px;
      background: linear-gradient(135deg, {accent}, {accent_dark});
      display: flex; align-items: center; justify-content: center;
      font-size: 36px; font-weight: 800; color: #fff;
    }}
    .cta-brand {{ font-size: {44 if is_vertical else 54}px; font-weight: 800; letter-spacing: -0.03em; }}
    .cta-headline {{
      font-size: {58 if is_vertical else 74}px; font-weight: 800;
      letter-spacing: -0.035em; line-height: 1.1; margin-bottom: 22px; max-width: 1200px;
    }}
    .cta-sub {{ font-size: {26 if is_vertical else 32}px; font-weight: 500; color: #cbd5e1; margin-bottom: 46px; }}
    .cta-row {{ display: flex; flex-wrap: wrap; align-items: center; justify-content: center; gap: 20px; }}
    .cta-btn {{
      padding: 22px 42px; border-radius: 16px; background: {accent};
      color: #ffffff; font-size: 28px; font-weight: 700;
      box-shadow: 0 18px 40px color-mix(in srgb, {accent} 45%, transparent);
    }}
    .cta-url {{
      padding: 22px 34px; border-radius: 16px; background: rgba(255, 255, 255, 0.08);
      border: 1.5px solid rgba(255, 255, 255, 0.22); color: #f8fafc; font-size: 28px; font-weight: 700;
    }}
  </style>

  <div id="root" data-composition-id="{comp_id}" data-width="{width}" data-height="{height}">
    <div id="{comp_id}-mark" class="cta-mark">
      <div class="cta-logo">{esc(brand.logo_letter)}</div>
      <div class="cta-brand">{esc(brand.name)}</div>
    </div>
    <h2 id="{comp_id}-headline" class="cta-headline">{esc(headline)}</h2>
    <p id="{comp_id}-sub" class="cta-sub">{esc(sub)}</p>
    <div id="{comp_id}-row" class="cta-row">
      <div class="cta-btn">{esc(cta_label)}</div>
      <div class="cta-url">{esc(cta_url)}</div>
    </div>
  </div>

  <script>
    const tl = gsap.timeline({{ paused: true }});
    tl.fromTo("#{comp_id}-mark", {{ opacity: 0, scale: 0.9 }}, {{ opacity: 1, scale: 1, duration: 0.45, ease: "power3.out" }}, 0.1)
      .fromTo("#{comp_id}-headline", {{ opacity: 0, y: 24 }}, {{ opacity: 1, y: 0, duration: 0.5, ease: "power3.out" }}, 0.32)
      .fromTo("#{comp_id}-sub", {{ opacity: 0, y: 18 }}, {{ opacity: 1, y: 0, duration: 0.45, ease: "power3.out" }}, 0.52)
      .fromTo("#{comp_id}-row", {{ opacity: 0, y: 20 }}, {{ opacity: 1, y: 0, duration: 0.45, ease: "power3.out" }}, 0.74);
    window.__timelines = window.__timelines || {{}};
    window.__timelines["{comp_id}"] = tl;
  </script>
</template>
"""


def _render_browser_frame_template(
    comp_id: str,
    *,
    brand: BrandTheme,
    width: int,
    height: int,
    duration: float,
    scene: HyperFramesSceneInput,
    video_rel: str,
    progress_start_pct: float,
    progress_end_pct: float,
) -> str:
    esc = html_lib.escape
    accent = _validate_css_color(brand.accent_color, "#2563eb")
    accent_dark = _validate_css_color(brand.accent_dark, "#1d4ed8")
    is_vertical = height > width
    sub_text = scene.subtitle or f"{brand.name} · {brand.tagline}"
    badge_left = 18 if is_vertical else 28
    badge_bottom = 22 if is_vertical else 28
    fade_out_at = max(0.3, duration - 0.28)

    return f"""<template>
  <style>
    #root {{
      position: absolute; inset: 0; background: #0f172a; overflow: hidden;
      font-family: Inter, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
    }}
    .rec-video {{
      position: absolute; left: 0; top: 0; width: {width}px; height: {height}px;
      object-fit: contain; background: #ffffff;
    }}
    .hf-progress {{
      position: absolute; top: 0; left: 0; height: 4px; width: {progress_start_pct:.1f}%;
      background: linear-gradient(90deg, {accent}, {accent_dark}); z-index: 10;
    }}
    .hf-chapter {{
      position: absolute; left: {badge_left}px; bottom: {badge_bottom}px; z-index: 10;
      display: flex; align-items: center; gap: 12px; padding: 12px 18px;
      border-radius: 14px; background: rgba(15, 23, 42, 0.92); color: #ffffff;
      border: 1px solid color-mix(in srgb, {accent} 45%, transparent);
      box-shadow: 0 16px 36px rgba(15, 23, 42, 0.28);
    }}
    .hf-badge-num {{
      display: inline-flex; align-items: center; justify-content: center;
      min-width: 30px; height: 30px; padding: 0 8px; border-radius: 9px;
      background: linear-gradient(135deg, {accent}, {accent_dark});
      color: #ffffff; font-weight: 700; font-size: 13px;
    }}
    .hf-badge-text {{ display: flex; flex-direction: column; gap: 2px; }}
    .hf-badge-title {{ font-size: 15px; font-weight: 600; color: #f8fafc; line-height: 1.2; }}
    .hf-badge-sub {{ font-size: 12px; color: #cbd5e1; line-height: 1.2; }}
  </style>

  <div id="root" data-composition-id="{comp_id}" data-width="{width}" data-height="{height}">
    <video
      id="{comp_id}-vid"
      class="clip rec-video"
      src="{esc(video_rel)}"
      data-start="0"
      data-duration="{duration:.3f}"
      muted
      playsinline
    ></video>
    <div id="{comp_id}-prog" class="hf-progress"></div>
    <div id="{comp_id}-chap" class="hf-chapter">
      <span class="hf-badge-num">{esc(scene.chapter_num)}</span>
      <div class="hf-badge-text">
        <span class="hf-badge-title">{esc(scene.title)}</span>
        <span class="hf-badge-sub">{esc(sub_text)}</span>
      </div>
    </div>
  </div>

  <script>
    const tl = gsap.timeline({{ paused: true }});
    tl.fromTo("#{comp_id}-prog", {{ width: "{progress_start_pct:.1f}%" }}, {{ width: "{progress_end_pct:.1f}%", duration: 0.65, ease: "power2.out" }}, 0)
      .fromTo("#{comp_id}-chap", {{ opacity: 0, y: 18 }}, {{ opacity: 1, y: 0, duration: 0.4, ease: "power3.out" }}, 0.08)
      .fromTo("#{comp_id}-chap", {{ opacity: 1 }}, {{ opacity: 0, duration: 0.25, ease: "power2.in" }}, {fade_out_at:.2f});
    window.__timelines = window.__timelines || {{}};
    window.__timelines["{comp_id}"] = tl;
  </script>
</template>
"""


def _prepare_custom_composition(src_path: Path, comp_id: str, project_dir: Path, assets_dir: Path) -> str:
    """Copy a user-supplied HyperFrames <template> composition and align its composition id."""
    text = src_path.read_text(encoding="utf-8")
    # Copy relative assets/* referenced inside the custom composition if they exist beside src_path
    src_root = src_path.parent.parent if src_path.parent.name == "compositions" else src_path.parent
    for rel_match in re.findall(r"""(?:src|href)=["'](assets/[^"']+)["']""", text):
        candidate = src_root / rel_match
        if candidate.is_file():
            dest = project_dir / rel_match
            dest.parent.mkdir(parents=True, exist_ok=True)
            if not dest.exists():
                shutil.copy2(candidate, dest)

    # Align data-composition-id="..." and window.__timelines["..."] to comp_id
    text = re.sub(
        r'data-composition-id=["\'][^"\']+["\']',
        f'data-composition-id="{comp_id}"',
        text,
        count=1,
    )
    text = re.sub(
        r'window\.__timelines\[["\'][^"\']+["\']\]',
        f'window.__timelines["{comp_id}"]',
        text,
        count=1,
    )
    return text


def slice_playwright_recording(
    raw_video: Path,
    scenes: list[RecordedScene],
    out_dir: Path,
    *,
    width: int,
    height: int,
    fps: int = 30,
) -> list[Path]:
    """Slice a continuous Playwright recording into per-scene frame-accurate MP4 clips."""
    out_dir.mkdir(parents=True, exist_ok=True)
    clips: list[Path] = []
    for idx, sc in enumerate(scenes):
        clip_path = out_dir / f"{idx:02d}_{sc.spec.id}.mp4"
        seg_dur = max(0.5, (sc.end_sec - sc.start_sec) if sc.end_sec > sc.start_sec else sc.audio_duration)
        target_dur = max(seg_dur, sc.audio_duration + sc.spec.post_pause_sec)
        pad_sec = max(0.0, target_dur - seg_dur)
        vf = [
            f"scale={width}:{height}:flags=lanczos:force_original_aspect_ratio=decrease",
            f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2:color=white",
            f"fps={fps}",
        ]
        if pad_sec > 0.04:
            vf.append(f"tpad=stop_mode=clone:stop_duration={pad_sec:.3f}")
        run_cmd(
            [
                "ffmpeg", "-y", "-v", "error",
                "-ss", f"{max(0.0, sc.start_sec):.3f}",
                "-t", f"{seg_dur:.3f}",
                "-i", str(raw_video),
                "-vf", ",".join(vf),
                *get_h264_encoder_args(quality="high"),
                "-g", str(max(10, fps // 2)),
                "-an",
                str(clip_path),
            ],
            f"ffmpeg:slice:{sc.spec.id}",
        )
        clips.append(clip_path)
    return clips


def compile_and_render_hyperframes(
    *,
    slug: str,
    brand: BrandTheme,
    scenes: list[HyperFramesSceneInput],
    project_dir: Path,
    out_video_only: Path,
    width: int = 1920,
    height: int = 1080,
    fps: int = 30,
    quality: str = "looks",
    bgm_path: Path | None = None,
    hf_cfg: dict[str, Any] | None = None,
    run_check: bool = True,
    explicit_bin: str | None = None,
    include_audio: bool = True,
) -> HyperFramesBuildResult:
    """Compile a deterministic HyperFrames project and render video_only MP4."""
    hf_cfg = hf_cfg or {}
    hf_cmd = resolve_hyperframes_command(explicit_bin or hf_cfg.get("bin"))

    if project_dir.exists():
        shutil.rmtree(project_dir)
    comp_dir = project_dir / "compositions"
    assets_dir = project_dir / "assets"
    comp_dir.mkdir(parents=True, exist_ok=True)
    assets_dir.mkdir(parents=True, exist_ok=True)

    # Copy vendored gsap.min.js when available for 100% offline execution
    gsap_src = _find_vendored_gsap(hf_cmd)
    if gsap_src is not None:
        vendor_dir = assets_dir / "vendor"
        vendor_dir.mkdir(parents=True, exist_ok=True)
        shutil.copy2(gsap_src, vendor_dir / "gsap.min.js")
        gsap_script_tag = '<script src="assets/vendor/gsap.min.js"></script>'
    else:
        gsap_script_tag = f'<script src="{GSAP_CDN_FALLBACK}"></script>'

    (project_dir / "package.json").write_text(
        json.dumps({"name": slug, "private": True, "type": "module"}, indent=2),
        encoding="utf-8",
    )
    (project_dir / "hyperframes.json").write_text(
        json.dumps(
            {
                "paths": {
                    "blocks": "compositions",
                    "components": "compositions/components",
                    "assets": "assets",
                },
                "media": {"autoProxy": True},
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    (project_dir / "meta.json").write_text(
        json.dumps({"id": slug, "name": brand.name}, indent=2),
        encoding="utf-8",
    )

    has_video_sources = False
    scene_hosts: list[str] = []
    audio_clips: list[str] = []

    cursor_sec = 0.0
    intro_duration = 0.0
    outro_start = 0.0
    scene_timings: list[tuple[float, float]] = []

    main_scenes = [s for s in scenes if s.kind == "scene"]
    main_idx = 0

    for item in scenes:
        comp_id = re.sub(r"[^a-zA-Z0-9_-]+", "_", item.id).strip("_") or "scene"
        if not comp_id[0].isalpha():
            comp_id = f"sc_{comp_id}"
        start_sec = round(cursor_sec, 3)
        dur_sec = round(max(1.0, item.duration), 3)
        cursor_sec = start_sec + dur_sec

        if item.kind == "intro":
            intro_duration = dur_sec
        elif item.kind == "outro":
            outro_start = start_sec
        else:
            scene_timings.append((start_sec - intro_duration, (start_sec - intro_duration) + dur_sec))
            main_idx += 1

        # Build sub-composition HTML
        if item.composition_src is not None:
            comp_html = _prepare_custom_composition(item.composition_src, comp_id, project_dir, assets_dir)
        elif item.captured_video is not None:
            has_video_sources = True
            vid_rel = _copy_asset(item.captured_video, assets_dir, f"{comp_id}.mp4")
            n_main = max(1, len(main_scenes))
            p0 = ((main_idx - 1) / n_main) * 100.0
            p1 = (main_idx / n_main) * 100.0
            comp_html = _render_browser_frame_template(
                comp_id,
                brand=brand,
                width=width,
                height=height,
                duration=dur_sec,
                scene=item,
                video_rel=vid_rel,
                progress_start_pct=p0,
                progress_end_pct=p1,
            )
        else:
            vis = item.visual or {}
            vtype = str(vis.get("type", "card")).lower()
            if vtype == "hero_kpi":
                comp_html = _render_hero_kpi_template(
                    comp_id, brand=brand, width=width, height=height, duration=dur_sec, scene=item
                )
            elif vtype == "ui_focus":
                raw_img = vis.get("image") or item.background_image
                if not raw_img:
                    raise ValueError(f"Scene {item.id!r} with visual.type='ui_focus' requires 'image'")
                img_path = Path(str(raw_img))
                img_rel = _copy_asset(img_path, assets_dir, f"{comp_id}_{img_path.name}")
                comp_html = _render_ui_focus_template(
                    comp_id,
                    brand=brand,
                    width=width,
                    height=height,
                    duration=dur_sec,
                    scene=item,
                    image_rel=img_rel,
                )
            elif vtype == "split_cards":
                card_rels: list[str | None] = []
                for c_idx, card in enumerate(vis.get("cards") or [], start=1):
                    c_img = card.get("image")
                    if c_img:
                        p = Path(str(c_img))
                        card_rels.append(_copy_asset(p, assets_dir, f"{comp_id}_c{c_idx}_{p.name}"))
                    else:
                        card_rels.append(None)
                comp_html = _render_split_cards_template(
                    comp_id,
                    brand=brand,
                    width=width,
                    height=height,
                    duration=dur_sec,
                    scene=item,
                    card_image_rels=card_rels,
                )
            elif vtype == "cta":
                comp_html = _render_cta_template(
                    comp_id, brand=brand, width=width, height=height, duration=dur_sec, scene=item
                )
            else:
                bg_rel = None
                if item.background_image is not None:
                    bg_rel = _copy_asset(
                        item.background_image,
                        assets_dir,
                        f"{comp_id}_bg{item.background_image.suffix}",
                    )
                comp_html = _render_card_template(
                    comp_id,
                    brand=brand,
                    width=width,
                    height=height,
                    duration=dur_sec,
                    eyebrow=item.eyebrow or f"{brand.name} · {brand.tagline}",
                    title=item.title,
                    subtitle=item.subtitle,
                    pills=item.pills,
                    footer=item.footer,
                    background_image_rel=bg_rel,
                )

        (comp_dir / f"{comp_id}.html").write_text(comp_html, encoding="utf-8")

        scene_hosts.append(
            f"""      <div
        id="{comp_id}"
        class="clip"
        data-composition-id="{comp_id}"
        data-composition-src="compositions/{comp_id}.html"
        data-start="{start_sec:.3f}"
        data-duration="{dur_sec:.3f}"
        data-track-index="0"
        data-track-kind="graphics"
        data-width="{width}"
        data-height="{height}"
      ></div>"""
        )

        if include_audio and item.audio_path is not None and item.audio_duration > 0:
            aud_rel = _copy_asset(item.audio_path, assets_dir, f"vo_{comp_id}{item.audio_path.suffix}")
            vo_start = round(start_sec + item.audio_offset, 3)
            audio_clips.append(
                f"""      <audio
        id="vo-{comp_id}"
        class="clip"
        data-start="{vo_start:.3f}"
        data-duration="{item.audio_duration:.3f}"
        data-track-index="2"
        data-volume="1"
        src="{html_lib.escape(aud_rel)}"
      ></audio>"""
            )

    total_duration = round(max(1.0, cursor_sec), 3)
    if outro_start == 0.0:
        outro_start = total_duration

    if include_audio and bgm_path is not None:
        bgm_rel = _copy_asset(bgm_path, assets_dir, f"bgm{bgm_path.suffix}")
        audio_clips.insert(
            0,
            f"""      <audio
        id="bgm"
        class="clip"
        data-start="0"
        data-duration="{total_duration:.3f}"
        data-track-index="1"
        data-volume="0.14"
        data-fade-in="0.8"
        data-fade-out="1.5"
        src="{html_lib.escape(bgm_rel)}"
      ></audio>""",
        )

    res_label = "portrait" if height > width else "landscape"
    motion_blur_attr = ' data-motion-blur="on"' if hf_cfg.get("motion_blur") else ""
    index_html = f"""<!doctype html>
<html lang="en" data-resolution="{res_label}">
  <head>
    <meta charset="UTF-8" />
    <meta name="viewport" content="width={width}, height={height}" />
    {gsap_script_tag}
    <style>
      * {{ margin: 0; padding: 0; box-sizing: border-box; }}
      html, body {{
        margin: 0; width: {width}px; height: {height}px;
        overflow: hidden; background: #0f172a;
        font-family: Inter, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
      }}
      #root {{ position: relative; width: 100%; height: 100%; overflow: hidden; }}
    </style>
  </head>
  <body>
    <div
      id="root"
      data-composition-id="main"
      data-start="0"
      data-duration="{total_duration:.3f}"
      data-fps="{fps}"
      data-width="{width}"
      data-height="{height}"{motion_blur_attr}
    >
{chr(10).join(scene_hosts)}

{chr(10).join(audio_clips)}
    </div>
    <script>
      const tl = gsap.timeline({{ paused: true }});
      window.__timelines = window.__timelines || {{}};
      window.__timelines["main"] = tl;
      tl.seek(0);
    </script>
  </body>
</html>
"""
    (project_dir / "index.html").write_text(index_html, encoding="utf-8")

    check_report: dict[str, Any] | None = None
    if run_check:
        print("🔍 Running HyperFrames preflight check (lint + layout + contrast)...", flush=True)
        chk_out = _run_hf(
            [*hf_cmd, "check", "--json", "--no-craft", "--no-cache"],
            project_dir,
            "hyperframes:check",
        )
        try:
            check_report = json.loads(chk_out)
            errors = [
                i for i in (check_report.get("issues") or [])
                if str(i.get("severity", "")).lower() == "error"
            ]
            if errors:
                summary = "; ".join(f"{e.get('rule')}: {e.get('message')}" for e in errors[:5])
                raise RuntimeError(f"HyperFrames check failed with {len(errors)} error(s): {summary}")
        except json.JSONDecodeError:
            pass

    out_video_only.parent.mkdir(parents=True, exist_ok=True)
    render_cmd = [
        *hf_cmd,
        "render",
        ".",
        "--output",
        str(out_video_only),
        "--fps",
        str(fps),
        "--quality",
        str(hf_cfg.get("quality", quality)),
        "--quiet",
    ]
    if has_video_sources or hf_cfg.get("video_frame_format"):
        render_cmd.extend(["--video-frame-format", str(hf_cfg.get("video_frame_format", "png"))])
    if hf_cfg.get("chroma_subsampling"):
        render_cmd.extend(["--chroma-subsampling", str(hf_cfg["chroma_subsampling"])])
    if hf_cfg.get("workers"):
        render_cmd.extend(["--workers", str(hf_cfg["workers"])])
    if hf_cfg.get("gpu"):
        render_cmd.append("--gpu")

    print(f"🎬 Rendering {width}x{height} @ {fps}fps via HyperFrames BeginFrame...", flush=True)
    _run_hf(render_cmd, project_dir, "hyperframes:render")
    probe_duration(out_video_only)

    return HyperFramesBuildResult(
        project_dir=project_dir,
        video_path=out_video_only,
        total_duration=total_duration,
        intro_duration=intro_duration,
        outro_start=outro_start,
        scene_timings=scene_timings,
        check_report=check_report,
    )


def render_thumbnail_with_hyperframes(
    *,
    project_dir: Path,
    out_png: Path,
    at_sec: float = 1.0,
    explicit_bin: str | None = None,
) -> Path:
    """Capture a crisp PNG thumbnail from the compiled HyperFrames project."""
    hf_cmd = resolve_hyperframes_command(explicit_bin)
    out_png.parent.mkdir(parents=True, exist_ok=True)
    snap_dir = project_dir / ".hf_thumb"
    if snap_dir.exists():
        shutil.rmtree(snap_dir)
    _run_hf(
        [
            *hf_cmd,
            "snapshot",
            "--at",
            f"{at_sec:.2f}",
            "--no-end",
            "--out",
            str(snap_dir),
        ],
        project_dir,
        "hyperframes:snapshot",
    )
    pngs = sorted(snap_dir.glob("*.png"))
    if not pngs:
        raise RuntimeError(f"HyperFrames snapshot produced no PNG in {snap_dir}")
    shutil.copy2(pngs[0], out_png)
    shutil.rmtree(snap_dir, ignore_errors=True)
    return out_png
