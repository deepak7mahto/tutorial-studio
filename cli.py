#!/usr/bin/env python3
"""tutorial-studio — Generic Declarative YouTube Tutorial & Local TTS CLI.

Commands:
    tutorial-studio init <storyboard.yaml> [--force]
    tutorial-studio build <storyboard.yaml> [--base-url ...] [--out-dir ...] [--provider kokoro|edge] [--voice ...] [--bgm ...]
    tutorial-studio tts "Narration text" -o out.mp3 [--provider kokoro|edge] [--voice af_heart] [--speed 1.0] [--master]
    tutorial-studio voices
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path
from typing import Any

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))

from engine import (  # noqa: E402
    DEFAULT_EDGE_EN_VOICE,
    DEFAULT_KOKORO_VOICE,
    EDGE_VOICES,
    KOKORO_VOICES,
    BrandTheme,
    SceneSpec,
    StudioPage,
    assemble_youtube_video,
    build_karaoke_timeline,
    build_overlay_init_script,
    burn_captions_on_video,
    master_audio_timeline,
    mux_video_and_audio,
    probe_duration,
    render_animated_card,
    render_branded_card,
    run_cmd,
    run_video_qa_checks,
    sanitize_filename_token,
    synthesize_all_narration,
    synthesize_single_clip,
    write_srt_and_chapters,
)
from hyperframes_renderer import (  # noqa: E402
    HyperFramesSceneInput,
    compile_and_render_hyperframes,
    render_thumbnail_with_hyperframes,
    slice_playwright_recording,
)


STARTER_YAML = """# Generic Tutorial Studio Storyboard
# Build with: tutorial-studio build storyboard.yaml
slug: product_walkthrough
base_url: "https://example.com"
output_dir: "./tutorial_output"
fail_on_api_error: true
api_error_pattern: "/api/"
wait_until: "load"
timeout_ms: 15000

brand:
  name: "MyProduct"
  tagline: "Product Walkthrough"
  logo_letter: "M"
  accent_color: "#2563eb"
  accent_dark: "#1d4ed8"
  website: "https://example.com"

audio:
  # provider: kokoro (100% local Apple Silicon MLX) | edge (free Microsoft Neural, great for Hindi)
  provider: "kokoro"
  voice: "af_heart"   # kokoro: af_heart, am_michael, bf_emma, bm_george | edge: en-IN-NeerjaExpressiveNeural, hi-IN-SwaraNeural
  speed: 1.0
  # bgm: "~/Music/soft-background.mp3"
  pronunciation:
    API: "A P I"
    GSTIN: "G S T I N"
    GPS: "G P S"

youtube:
  title: "MyProduct — Complete Walkthrough Tutorial"
  description: "Step-by-step product walkthrough showing key features in action."
  tags: "Product Demo, Tutorial, Walkthrough"
  intro_label: "Introduction"
  outro_label: "Summary"

# Optional login flow (credentials can also come from TUTORIAL_EMAIL / TUTORIAL_PASSWORD env vars)
# auth:
#   login_url: "/login"
#   email_selector: "input[type='email']"
#   password_selector: "input[type='password']"
#   submit_selector: "button[type='submit']"
#   email: "demo@example.com"
#   password: "password123"
#   wait_url_not_contains: "login"

# Optional intro card (omit for direct-to-screen recordings)
intro:
  eyebrow: "Product Walkthrough"
  title: "Getting Started Guide"
  subtitle: "A fast, clear overview of the core workflow in under two minutes."
  pills: ["Live 1080p Demo", "Step-by-Step"]
  narration: "Welcome to MyProduct. In this quick walkthrough, we will explore the main interface and core workflow."

# Optional outro card
outro:
  eyebrow: "Ready to Try It?"
  title: "Get Started Today"
  subtitle: "Visit our website to explore the live platform."
  pills: ["Fast Setup", "Built for Teams"]
  narration: "Thanks for watching. Visit our website to get started today."

scenes:
  - id: "01_overview"
    title: "Home Overview"
    subtitle: "Landing Page & Key Actions"
    narration: "Start on the main page where key navigation and documentation are immediately accessible."
    steps:
      - goto: "/"
      - wait: 0.6
      - highlight: { selector: "h1", hold: 1.2 }
      - scroll: 240
"""


def _resolve_url(base_url: str, target: str) -> str:
    if target.startswith(("http://", "https://", "file://")):
        return target
    return f"{base_url.rstrip('/')}/{target.lstrip('/')}"


def _execute_declarative_steps(
    st: StudioPage,
    base_url: str,
    steps: list[dict[str, Any]],
    scene_label: str,
) -> None:
    for step_idx, raw_step in enumerate(steps, start=1):
        if not isinstance(raw_step, dict) or len(raw_step) != 1:
            raise ValueError(f"[{scene_label}] Step #{step_idx} must be a single-key mapping: {raw_step!r}")
        if "goto" in raw_step:
            cfg = raw_step["goto"]
            if isinstance(cfg, dict):
                target = str(cfg["url"])
                wait_until = cfg.get("wait_until")
                timeout_ms = int(cfg["timeout_ms"]) if "timeout_ms" in cfg else None
                st.goto(_resolve_url(base_url, target), wait_until=wait_until, timeout_ms=timeout_ms)
            else:
                st.goto(_resolve_url(base_url, str(cfg)))
        elif "wait" in raw_step:
            st.wait(float(raw_step["wait"]))
        elif "click" in raw_step:
            cfg = raw_step["click"]
            sel = cfg if isinstance(cfg, str) else cfg["selector"]
            st.smooth_click(st.page.locator(sel).first)
        elif "type" in raw_step:
            cfg = raw_step["type"]
            st.smooth_type(
                st.page.locator(cfg["selector"]).first,
                str(cfg["text"]),
                delay_ms=int(cfg.get("delay_ms", 26)),
            )
        elif "fill" in raw_step:
            cfg = raw_step["fill"]
            st.smooth_fill(st.page.locator(cfg["selector"]).first, str(cfg["value"]))
        elif "select" in raw_step:
            cfg = raw_step["select"]
            if not any(k in cfg for k in ("label", "value", "index")):
                raise ValueError(
                    f"[{scene_label}] 'select' step must specify one of 'label', 'value', or 'index': {cfg!r}"
                )
            loc = st.page.locator(cfg["selector"]).first
            st.smooth_click(loc, pause_before=0.25, pause_after=0.15)
            if "label" in cfg:
                loc.select_option(label=str(cfg["label"]))
            elif "value" in cfg:
                loc.select_option(value=str(cfg["value"]))
            elif "index" in cfg:
                loc.select_option(index=int(cfg["index"]))
            st.wait(0.25)
        elif "highlight" in raw_step:
            cfg = raw_step["highlight"]
            sel = cfg if isinstance(cfg, str) else cfg["selector"]
            hold = 1.0 if isinstance(cfg, str) else float(cfg.get("hold", 1.0))
            clear = True if isinstance(cfg, str) else bool(cfg.get("clear", True))
            st.highlight(st.page.locator(sel).first, hold_sec=hold)
            if clear:
                st.clear_highlight()
        elif "clear_highlight" in raw_step:
            st.clear_highlight()
        elif "scroll" in raw_step:
            st.smooth_scroll(int(raw_step["scroll"]))
        elif "wait_visible" in raw_step:
            cfg = raw_step["wait_visible"]
            if isinstance(cfg, dict):
                sel = str(cfg["selector"])
                timeout_ms = int(cfg.get("timeout_ms", st._timeout_ms))
            else:
                sel = str(cfg)
                timeout_ms = st._timeout_ms
            st.page.locator(sel).first.wait_for(state="visible", timeout=timeout_ms)
        else:
            raise ValueError(f"[{scene_label}] Unknown declarative step: {raw_step!r}")

        st.assert_no_api_errors(f"{scene_label} (step #{step_idx})")


def _validate_card_section(name: str, section: Any) -> dict[str, Any]:
    if not isinstance(section, dict):
        raise SystemExit(f"Storyboard '{name}' must be a mapping.")
    for req in ("title", "narration"):
        val = section.get(req)
        if not isinstance(val, str) or not val.strip():
            raise SystemExit(f"Storyboard '{name}.{req}' must be a non-empty string.")
    return section


def _validate_storyboard(cfg: Any, sb_path: Path) -> dict[str, Any]:
    if not isinstance(cfg, dict):
        raise SystemExit(f"Storyboard must be a YAML/JSON object: {sb_path}")
    raw_scenes = cfg.get("scenes")
    if not isinstance(raw_scenes, list) or not raw_scenes:
        raise SystemExit("Storyboard must define a non-empty 'scenes' list.")
    seen_ids: set[str] = set()
    for idx, sc in enumerate(raw_scenes, start=1):
        if not isinstance(sc, dict):
            raise SystemExit(f"Scene #{idx} must be a mapping.")
        for req in ("title", "narration"):
            val = sc.get(req)
            if not isinstance(val, str) or not val.strip():
                raise SystemExit(f"Scene #{idx} must define a non-empty '{req}'.")
        sc_id = sanitize_filename_token(str(sc.get("id", f"{idx:02d}_scene")), f"{idx:02d}_scene")
        if sc_id in seen_ids:
            raise SystemExit(f"Duplicate scene id after sanitization: {sc_id!r}")
        seen_ids.add(sc_id)
    if "intro" in cfg and cfg["intro"] is not None:
        _validate_card_section("intro", cfg["intro"])
    if "outro" in cfg and cfg["outro"] is not None:
        _validate_card_section("outro", cfg["outro"])
    return cfg


def cmd_init(args: argparse.Namespace) -> None:
    target = Path(args.path)
    if target.exists() and not args.force:
        raise SystemExit(f"File already exists: {target} (use --force to overwrite)")
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(STARTER_YAML, encoding="utf-8")
    print(f"✅ Created starter storyboard: {target}")
    print(f"   Build it with: tutorial-studio build {target}")


def cmd_voices(_args: argparse.Namespace) -> None:
    print("🎙️  Local Apple Silicon MLX Voices (--provider kokoro · 100% offline, ~25x realtime):")
    for voice_id, desc in KOKORO_VOICES:
        print(f"   {voice_id:<12} — {desc}")
    print("")
    print("🌐 Free Neural Voices (--provider edge · zero API key, requires internet, best for Hindi & Indian English):")
    for voice_id, desc in EDGE_VOICES:
        print(f"   {voice_id:<30} — {desc}")


def cmd_tts(args: argparse.Namespace) -> None:
    out = Path(args.output).expanduser().resolve()
    t0 = time.monotonic()
    dur = synthesize_single_clip(
        args.text,
        out,
        provider=args.provider,
        voice=args.voice or (DEFAULT_KOKORO_VOICE if args.provider == "kokoro" else DEFAULT_EDGE_EN_VOICE),
        speed=args.speed,
        master=args.master,
    )
    dt = time.monotonic() - t0
    print(f"✅ Generated {out} ({dur:.2f}s audio in {dt:.2f}s · provider={args.provider}, master={args.master})")


def _resolve_storyboard_path(raw: Any, sb_dir: Path, label: str = "Asset") -> Path:
    p = Path(str(raw)).expanduser()
    resolved = p.resolve() if p.is_absolute() else (sb_dir / p).resolve()
    if not resolved.exists():
        raise SystemExit(f"{label} file not found: {resolved}")
    return resolved


def _resolve_visual_paths(raw_visual: Any, sb_dir: Path) -> dict[str, Any]:
    if not isinstance(raw_visual, dict):
        return {}
    vis = dict(raw_visual)
    if vis.get("image"):
        vis["image"] = str(_resolve_storyboard_path(vis["image"], sb_dir, "Scene visual image"))
    if isinstance(vis.get("cards"), list):
        resolved_cards = []
        for card in vis["cards"]:
            if isinstance(card, dict):
                c = dict(card)
                if c.get("image"):
                    c["image"] = str(_resolve_storyboard_path(c["image"], sb_dir, "Card image"))
                resolved_cards.append(c)
            else:
                resolved_cards.append(card)
        vis["cards"] = resolved_cards
    return vis


def _capture_auth_state(
    browser: Any,
    auth_cfg: dict[str, Any],
    *,
    base_url: str,
    api_error_pattern: str,
    wait_until: str,
    timeout_ms: int,
) -> dict[str, Any]:
    for req in ("login_url", "email_selector", "password_selector", "submit_selector"):
        if not auth_cfg.get(req):
            raise SystemExit(f"Storyboard 'auth.{req}' is required when auth is configured.")
    email = os.environ.get("TUTORIAL_EMAIL") or auth_cfg.get("email", "")
    password = os.environ.get("TUTORIAL_PASSWORD") or auth_cfg.get("password", "")
    if not email or not password:
        raise SystemExit(
            "Auth requires credentials via TUTORIAL_EMAIL / TUTORIAL_PASSWORD env vars "
            "or auth.email / auth.password in the storyboard."
        )

    print("🔐 Capturing authenticated session (in-memory)...", flush=True)
    auth_ctx = browser.new_context(viewport={"width": 1920, "height": 1080})
    try:
        ap = auth_ctx.new_page()
        auth_errors: list[str] = []

        def _on_auth_res(res) -> None:
            if res.status >= 400 and (not api_error_pattern or api_error_pattern in res.url):
                auth_errors.append(f"HTTP {res.status} {res.request.method} {res.url}")

        ap.on("response", _on_auth_res)
        ap.goto(_resolve_url(base_url, auth_cfg["login_url"]), wait_until=wait_until, timeout=timeout_ms)
        ap.wait_for_selector(auth_cfg["email_selector"], timeout=timeout_ms)
        ap.fill(auth_cfg["email_selector"], email)
        ap.fill(auth_cfg["password_selector"], password)
        ap.click(auth_cfg["submit_selector"])
        wait_not = auth_cfg.get("wait_url_not_contains")
        if wait_not:
            ap.wait_for_url(lambda u: wait_not not in u, timeout=timeout_ms)
        ap.wait_for_load_state(wait_until, timeout=timeout_ms)
        if auth_errors:
            raise RuntimeError("Authentication failed with HTTP error(s): " + "; ".join(auth_errors))
        return auth_ctx.storage_state()
    finally:
        auth_ctx.close()


def _resolve_card_image(section: dict[str, Any] | None, orientation: str, sb_dir: Path) -> Path | None:
    if not section:
        return None
    raw = section.get("poster") or section.get("image")
    if not raw:
        return None
    if isinstance(raw, dict):
        raw = raw.get(orientation) or raw.get("horizontal") or raw.get("vertical")
    if not raw:
        return None
    p = Path(str(raw)).expanduser()
    resolved = p.resolve() if p.is_absolute() else (sb_dir / p).resolve()
    if not resolved.exists():
        raise SystemExit(f"Poster/image file not found: {resolved}")
    return resolved


def _load_brand_override(brand_file_arg: str) -> tuple[dict[str, Any], str | None]:
    p = Path(brand_file_arg).expanduser().resolve()
    if not p.exists():
        raise SystemExit(f"Brand override file not found: {p}")
    raw = p.read_text(encoding="utf-8")
    data = json.loads(raw) if p.suffix.lower() == ".json" else yaml.safe_load(raw)
    if not isinstance(data, dict):
        raise SystemExit(f"Brand override file must be a YAML/JSON object: {p}")
    brand_map = dict(data["brand"]) if isinstance(data.get("brand"), dict) else dict(data)
    base_url_override = data.get("base_url") or brand_map.pop("base_url", None)
    return brand_map, (str(base_url_override).rstrip("/") if base_url_override else None)


def _build_for_orientation(
    *,
    orientation: str,
    args: argparse.Namespace,
    cfg: dict[str, Any],
    sb_path: Path,
    slug: str,
    renderer: str,
    base_url: str,
    out_dir: Path,
    cache_dir: Path,
    brand: BrandTheme,
    bgm_path: Path | None,
    intro_cfg: dict[str, Any] | None,
    outro_cfg: dict[str, Any] | None,
    yt_cfg: dict[str, Any],
    scenes: list[SceneSpec],
    intro_audio_res: tuple[Path, float] | None,
    outro_audio_res: tuple[Path, float] | None,
    recorded_scenes: list[Any],
    burn_captions: bool,
    caption_style: str = "pill",
    skip_qa: bool = False,
) -> None:
    work_dir = cache_dir / f"{slug}_{orientation}_work"
    raw_video_dir = work_dir / "raw_video"
    work_dir.mkdir(parents=True, exist_ok=True)
    raw_video_dir.mkdir(parents=True, exist_ok=True)

    intro_audio = intro_audio_res[0] if intro_audio_res else None
    intro_audio_dur = intro_audio_res[1] if intro_audio_res else 0.0
    intro_card_dur = (intro_audio_dur + 1.0) if intro_audio_res else 0.0

    outro_audio = outro_audio_res[0] if outro_audio_res else None
    outro_audio_dur = outro_audio_res[1] if outro_audio_res else 0.0
    outro_card_dur = (outro_audio_dur + 1.1) if outro_audio_res else 0.0

    intro_png = (work_dir / "intro_card.png") if intro_cfg else None
    outro_png = (work_dir / "outro_card.png") if outro_cfg else None

    is_vertical = orientation == "vertical"
    vid_w, vid_h = (1080, 1920) if is_vertical else (1920, 1080)
    vp_w, vp_h, vp_scale = (1080, 1920, 1) if is_vertical else (1920, 1080, 1)
    rec_w, rec_h = (1080, 1920) if is_vertical else (1920, 1080)
    thumb_w, thumb_h = (1080, 1920) if is_vertical else (1280, 720)
    thumb_png = out_dir / (f"{slug}_thumbnail_1080x1920.png" if is_vertical else f"{slug}_thumbnail_1280x720.png")

    fail_on_api_error = bool(cfg.get("fail_on_api_error", True))
    api_error_pattern = str(cfg.get("api_error_pattern", "/api/"))
    wait_until = str(cfg.get("wait_until", "load"))
    timeout_ms = int(cfg.get("timeout_ms", 15000))
    transition = str(cfg.get("transition", "smoothleft"))
    transition_dur = float(cfg.get("transition_dur", 0.6))
    animated_cards = bool(cfg.get("animated_cards", True))

    out_mp4 = out_dir / (f"{slug}_vertical_1080x1920.mp4" if is_vertical else f"{slug}_1080p.mp4")
    out_srt = out_dir / f"{slug}.srt"
    out_desc = out_dir / f"{slug}_youtube.txt"

    if renderer == "hyperframes":
        hf_cfg = cfg.get("hyperframes") or {}
        hf_fps = int(args.hf_fps or cfg.get("fps") or hf_cfg.get("fps") or 30)
        hf_quality = str(args.hf_quality or hf_cfg.get("quality") or "looks")
        if args.export_hf_project:
            base_export = Path(args.export_hf_project).expanduser().resolve()
            hf_project_dir = (base_export / orientation) if str(args.orientation or "").lower() == "both" else base_export
        else:
            hf_project_dir = work_dir / "hf_project"

        captured_clips_by_id: dict[str, Path] = {}
        live_scenes = [sc for sc, raw in zip(recorded_scenes, cfg["scenes"]) if raw.get("steps")]
        if live_scenes:
            from playwright.sync_api import sync_playwright

            print(f"🎥 Capturing {len(live_scenes)} live browser scene(s) for HyperFrames ({vid_w}x{vid_h})...", flush=True)
            with sync_playwright() as p:
                browser = p.chromium.launch(headless=True)
                try:
                    storage_state: dict[str, Any] | None = None
                    if cfg.get("auth"):
                        storage_state = _capture_auth_state(
                            browser,
                            cfg["auth"],
                            base_url=base_url,
                            api_error_pattern=api_error_pattern,
                            wait_until=wait_until,
                            timeout_ms=timeout_ms,
                        )

                    ctx_kwargs: dict[str, Any] = {
                        "viewport": {"width": vp_w, "height": vp_h},
                        "device_scale_factor": vp_scale,
                        "bypass_csp": True,
                        "record_video_dir": str(raw_video_dir),
                        "record_video_size": {"width": rec_w, "height": rec_h},
                    }
                    if storage_state is not None:
                        ctx_kwargs["storage_state"] = storage_state

                    rec_ctx = browser.new_context(**ctx_kwargs)
                    try:
                        rec_ctx.add_init_script(build_overlay_init_script(brand))
                        page = rec_ctx.new_page()
                        studio = StudioPage(
                            page,
                            brand=brand,
                            api_error_pattern=api_error_pattern,
                            fail_on_api_error=fail_on_api_error,
                            wait_until=wait_until,
                            timeout_ms=timeout_ms,
                        )
                        recording_t0 = time.monotonic()
                        for sc in live_scenes:
                            sc.start_sec = time.monotonic() - recording_t0
                            label = f"[{sc.spec.chapter_num}] {sc.spec.title}"
                            print(f"   ▶️  {label} (at {sc.start_sec:.2f}s)...", flush=True)
                            sc.spec.action(studio)
                            studio.assert_no_api_errors(label)
                            elapsed = (time.monotonic() - recording_t0) - sc.start_sec
                            target = sc.audio_duration + sc.spec.post_pause_sec
                            studio.wait(max(0.45, target - elapsed))
                            studio.assert_no_api_errors(f"{label} (post-hold)")
                            sc.end_sec = time.monotonic() - recording_t0
                        studio.clear_highlight()
                        studio.wait(0.3)
                        raw_video_path = Path(page.video.path())
                    finally:
                        rec_ctx.close()
                finally:
                    browser.close()

            sliced = slice_playwright_recording(
                raw_video_path,
                live_scenes,
                work_dir / "hf_clips",
                width=vid_w,
                height=vid_h,
                fps=hf_fps,
            )
            for sc, clip_path in zip(live_scenes, sliced):
                captured_clips_by_id[sc.spec.id] = clip_path
            for stale_webm in raw_video_dir.glob("*.webm"):
                stale_webm.unlink(missing_ok=True)

        hf_inputs: list[HyperFramesSceneInput] = []
        if intro_cfg:
            intro_comp = (
                _resolve_storyboard_path(intro_cfg["composition"], sb_path.parent, "Intro composition")
                if intro_cfg.get("composition")
                else None
            )
            hf_inputs.append(
                HyperFramesSceneInput(
                    id="intro",
                    chapter_num="00",
                    title=intro_cfg["title"],
                    subtitle=intro_cfg.get("subtitle", ""),
                    duration=intro_card_dur,
                    audio_path=intro_audio,
                    audio_duration=intro_audio_dur,
                    audio_offset=0.30,
                    visual=_resolve_visual_paths(intro_cfg.get("visual"), sb_path.parent),
                    composition_src=intro_comp,
                    background_image=_resolve_card_image(intro_cfg, orientation, sb_path.parent),
                    eyebrow=intro_cfg.get("eyebrow", f"{brand.name} · Walkthrough"),
                    pills=list(intro_cfg.get("pills", [])),
                    footer=intro_cfg.get("footer"),
                    kind="intro",
                )
            )

        for sc, raw_sc in zip(recorded_scenes, cfg["scenes"]):
            comp_src = (
                _resolve_storyboard_path(raw_sc["composition"], sb_path.parent, f"Scene {sc.spec.id} composition")
                if raw_sc.get("composition")
                else None
            )
            cap_vid = captured_clips_by_id.get(sc.spec.id)
            if cap_vid is not None:
                scene_dur = max(probe_duration(cap_vid), sc.audio_duration + sc.spec.post_pause_sec)
            else:
                scene_dur = max(1.0, sc.audio_duration + sc.spec.post_pause_sec)
            hf_inputs.append(
                HyperFramesSceneInput(
                    id=sc.spec.id,
                    chapter_num=sc.spec.chapter_num,
                    title=sc.spec.title,
                    subtitle=sc.spec.subtitle,
                    duration=scene_dur,
                    audio_path=sc.audio_path,
                    audio_duration=sc.audio_duration,
                    audio_offset=0.0,
                    visual=_resolve_visual_paths(raw_sc.get("visual"), sb_path.parent),
                    composition_src=comp_src,
                    captured_video=cap_vid,
                    background_image=_resolve_card_image(raw_sc, orientation, sb_path.parent),
                    eyebrow=str(raw_sc.get("eyebrow") or ""),
                    pills=list(raw_sc.get("pills") or []),
                    footer=raw_sc.get("footer"),
                    kind="scene",
                )
            )

        if outro_cfg:
            outro_comp = (
                _resolve_storyboard_path(outro_cfg["composition"], sb_path.parent, "Outro composition")
                if outro_cfg.get("composition")
                else None
            )
            hf_inputs.append(
                HyperFramesSceneInput(
                    id="outro",
                    chapter_num="99",
                    title=outro_cfg["title"],
                    subtitle=outro_cfg.get("subtitle", ""),
                    duration=outro_card_dur,
                    audio_path=outro_audio,
                    audio_duration=outro_audio_dur,
                    audio_offset=0.30,
                    visual=_resolve_visual_paths(outro_cfg.get("visual") or {"type": "cta"}, sb_path.parent),
                    composition_src=outro_comp,
                    background_image=_resolve_card_image(outro_cfg, orientation, sb_path.parent),
                    eyebrow=outro_cfg.get("eyebrow", "Get Started"),
                    pills=list(outro_cfg.get("pills", [])),
                    footer=outro_cfg.get("footer"),
                    kind="outro",
                )
            )

        hf_video_only = work_dir / "hf_video_only.mp4"
        hf_res = compile_and_render_hyperframes(
            slug=slug,
            brand=brand,
            scenes=hf_inputs,
            project_dir=hf_project_dir,
            out_video_only=hf_video_only,
            width=vid_w,
            height=vid_h,
            fps=hf_fps,
            quality=hf_quality,
            bgm_path=bgm_path,
            hf_cfg=hf_cfg,
            run_check=not args.skip_hf_check,
            include_audio=bool(args.export_hf_project),
        )

        for sc, (s_start, s_end) in zip(recorded_scenes, hf_res.scene_timings):
            sc.start_sec = s_start
            sc.end_sec = s_end

        print(f"🎚️  Mastering studio audio (-14 LUFS) & muxing {vid_w}x{vid_h} MP4...", flush=True)
        mixed_audio = master_audio_timeline(
            total_video_dur=hf_res.total_duration,
            intro_audio=intro_audio,
            intro_duration=hf_res.intro_duration,
            outro_audio=outro_audio,
            outro_start=hf_res.outro_start,
            outro_duration=outro_card_dur if outro_cfg else 0.0,
            scenes=recorded_scenes,
            work_dir=work_dir,
            bgm_path=bgm_path,
            effective_intro_offset=hf_res.intro_duration,
        )
        mux_video_and_audio(hf_res.video_path, mixed_audio, out_mp4)

        thumb_raw = work_dir / "thumb_raw.png"
        render_thumbnail_with_hyperframes(
            project_dir=hf_project_dir,
            out_png=thumb_raw,
            at_sec=min(1.5, max(0.4, hf_res.total_duration * 0.15)),
            explicit_bin=hf_cfg.get("bin"),
        )
        if thumb_w == vid_w and thumb_h == vid_h:
            thumb_raw.replace(thumb_png)
        else:
            run_cmd(
                [
                    "ffmpeg", "-y", "-v", "error",
                    "-i", str(thumb_raw),
                    "-vf", f"scale={thumb_w}:{thumb_h}:flags=lanczos",
                    str(thumb_png),
                ],
                "ffmpeg:hf_thumbnail",
            )
            thumb_raw.unlink(missing_ok=True)

        fallback_title = intro_cfg["title"] if intro_cfg else scenes[0].title
        fallback_desc = intro_cfg.get("subtitle", "") if intro_cfg else brand.tagline
        cues = write_srt_and_chapters(
            out_srt,
            out_desc,
            brand=brand,
            video_title=yt_cfg.get("title", f"{brand.name} — {fallback_title}"),
            description_body=yt_cfg.get("description", fallback_desc),
            tags=yt_cfg.get("tags", f"{brand.name}, Tutorial, Walkthrough"),
            intro_narration=intro_cfg["narration"] if intro_cfg else None,
            intro_duration=hf_res.intro_duration,
            intro_audio_duration=intro_audio_dur if intro_cfg else None,
            outro_narration=outro_cfg["narration"] if outro_cfg else None,
            outro_start=hf_res.outro_start,
            outro_duration=outro_card_dur,
            outro_audio_duration=outro_audio_dur if outro_cfg else None,
            scenes=recorded_scenes,
            intro_label=yt_cfg.get("intro_label", "Introduction"),
            outro_label=yt_cfg.get("outro_label", "Summary"),
        )
        if burn_captions:
            karaoke_cues = None
            eff_style = caption_style
            if caption_style == "karaoke":
                print("🎙️  Aligning word-level timestamps with mlx-whisper...", flush=True)
                karaoke_cues = build_karaoke_timeline(
                    intro_audio=intro_audio,
                    intro_duration=hf_res.intro_duration,
                    outro_audio=outro_audio,
                    outro_start=hf_res.outro_start,
                    outro_duration=outro_card_dur,
                    scenes=recorded_scenes,
                    cache_dir=cache_dir,
                )
                if not karaoke_cues:
                    print("ℹ️  mlx-whisper unavailable or returned no words; falling back to pill captions.", flush=True)
                    eff_style = "pill"
            print(f"💬 Burning {eff_style} captions onto {out_mp4.name}...", flush=True)
            burn_captions_on_video(
                out_mp4,
                cues,
                out_mp4,
                width=vid_w,
                height=vid_h,
                work_dir=work_dir,
                brand=brand,
                caption_style=eff_style,
                karaoke_cues=karaoke_cues,
            )

        if not skip_qa:
            qa = run_video_qa_checks(out_mp4)
            if qa.get("black_segments"):
                print(f"⚠️  QA black frames detected: {qa['black_segments']}", flush=True)
            elif qa.get("freeze_segments"):
                print(f"ℹ️  QA static segments (>=4s): {len(qa['freeze_segments'])} found", flush=True)
            else:
                print("✅ QA check passed (no black or stuck frames).", flush=True)

        final_dur = probe_duration(out_mp4)
        size_mb = out_mp4.stat().st_size / (1024 * 1024)
        print(f"\n🎉 DONE! HyperFrames ({orientation}) tutorial package ready:", flush=True)
        print(f"   📹 Video:       {out_mp4} ({final_dur:.1f}s, {size_mb:.1f} MB)", flush=True)
        print(f"   💬 Subtitles:   {out_srt}", flush=True)
        print(f"   📝 YT Chapters: {out_desc}", flush=True)
        print(f"   🖼️  Thumbnail:   {thumb_png}", flush=True)
        if args.export_hf_project:
            print(f"   🧩 HF Project:  {hf_project_dir}", flush=True)
        return

    intro_anim_webm: Path | None = None
    outro_anim_webm: Path | None = None

    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            print(f"🎨 Rendering branded cards & thumbnail ({vid_w}x{vid_h}, animated={animated_cards})...", flush=True)
            if intro_cfg and intro_png is not None:
                if animated_cards:
                    intro_anim_webm = render_animated_card(
                        browser, raw_video_dir, brand=brand, width=vid_w, height=vid_h,
                        duration_sec=intro_card_dur,
                        eyebrow=intro_cfg.get("eyebrow", f"{brand.name} · Walkthrough"),
                        title=intro_cfg["title"],
                        subtitle=intro_cfg.get("subtitle", ""),
                        pills=intro_cfg.get("pills", []),
                        footer=intro_cfg.get("footer"),
                        background_image=_resolve_card_image(intro_cfg, orientation, sb_path.parent),
                    )
                else:
                    render_branded_card(
                        browser, intro_png, brand=brand, width=vid_w, height=vid_h,
                        eyebrow=intro_cfg.get("eyebrow", f"{brand.name} · Walkthrough"),
                        title=intro_cfg["title"],
                        subtitle=intro_cfg.get("subtitle", ""),
                        pills=intro_cfg.get("pills", []),
                        footer=intro_cfg.get("footer"),
                        background_image=_resolve_card_image(intro_cfg, orientation, sb_path.parent),
                    )
            if outro_cfg and outro_png is not None:
                if animated_cards:
                    outro_anim_webm = render_animated_card(
                        browser, raw_video_dir, brand=brand, width=vid_w, height=vid_h,
                        duration_sec=outro_card_dur,
                        eyebrow=outro_cfg.get("eyebrow", "Get Started"),
                        title=outro_cfg["title"],
                        subtitle=outro_cfg.get("subtitle", ""),
                        pills=outro_cfg.get("pills", []),
                        footer=outro_cfg.get("footer"),
                        background_image=_resolve_card_image(outro_cfg, orientation, sb_path.parent),
                    )
                else:
                    render_branded_card(
                        browser, outro_png, brand=brand, width=vid_w, height=vid_h,
                        eyebrow=outro_cfg.get("eyebrow", "Get Started"),
                        title=outro_cfg["title"],
                        subtitle=outro_cfg.get("subtitle", ""),
                        pills=outro_cfg.get("pills", []),
                        footer=outro_cfg.get("footer"),
                        background_image=_resolve_card_image(outro_cfg, orientation, sb_path.parent),
                    )
            default_thumb = intro_cfg or {
                "title": yt_cfg.get("title", f"{brand.name} — {scenes[0].title}"),
                "subtitle": yt_cfg.get("description", brand.tagline),
            }
            thumb_cfg = cfg.get("thumbnail") or default_thumb
            render_branded_card(
                browser, thumb_png, brand=brand, width=thumb_w, height=thumb_h,
                eyebrow=thumb_cfg.get("eyebrow", f"{brand.name} Tutorial"),
                title=thumb_cfg.get("title", default_thumb["title"]),
                subtitle=thumb_cfg.get("subtitle", ""),
                pills=thumb_cfg.get("pills", ["1080p Live Demo"]),
                footer=thumb_cfg.get("footer"),
                background_image=_resolve_card_image(thumb_cfg, orientation, sb_path.parent),
            )

            storage_state: dict[str, Any] | None = None
            auth_cfg = cfg.get("auth")
            if auth_cfg:
                storage_state = _capture_auth_state(
                    browser,
                    auth_cfg,
                    base_url=base_url,
                    api_error_pattern=api_error_pattern,
                    wait_until=wait_until,
                    timeout_ms=timeout_ms,
                )

            print(f"🎥 Recording {vid_w}x{vid_h} ({orientation}) walkthrough...", flush=True)
            ctx_kwargs: dict[str, Any] = {
                "viewport": {"width": vp_w, "height": vp_h},
                "device_scale_factor": vp_scale,
                "bypass_csp": True,
                "record_video_dir": str(raw_video_dir),
                "record_video_size": {"width": rec_w, "height": rec_h},
            }
            if storage_state is not None:
                ctx_kwargs["storage_state"] = storage_state

            rec_ctx = browser.new_context(**ctx_kwargs)
            try:
                rec_ctx.add_init_script(build_overlay_init_script(brand))
                page = rec_ctx.new_page()
                studio = StudioPage(
                    page,
                    brand=brand,
                    api_error_pattern=api_error_pattern,
                    fail_on_api_error=fail_on_api_error,
                    wait_until=wait_until,
                    timeout_ms=timeout_ms,
                )
                recording_t0 = time.monotonic()

                for sc_idx, sc in enumerate(recorded_scenes, start=1):
                    sc.start_sec = time.monotonic() - recording_t0
                    label = f"[{sc.spec.chapter_num}] {sc.spec.title}"
                    print(f"   ▶️  {label} (at {sc.start_sec:.2f}s)...", flush=True)
                    studio.set_chapter(sc.spec.chapter_num, sc.spec.title, sc.spec.subtitle)
                    studio.set_progress((sc_idx / len(recorded_scenes)) * 100.0)
                    sc.spec.action(studio)
                    studio.assert_no_api_errors(label)
                    studio.set_chapter(sc.spec.chapter_num, sc.spec.title, sc.spec.subtitle)
                    studio.set_progress((sc_idx / len(recorded_scenes)) * 100.0)

                    elapsed = (time.monotonic() - recording_t0) - sc.start_sec
                    target = sc.audio_duration + sc.spec.post_pause_sec
                    studio.wait(max(0.45, target - elapsed))
                    studio.assert_no_api_errors(f"{label} (post-hold)")
                    sc.end_sec = time.monotonic() - recording_t0
                    print(
                        f"   ✅ {label} {sc.end_sec - sc.start_sec:.2f}s visual vs {sc.audio_duration:.2f}s audio",
                        flush=True,
                    )

                studio.clear_chapter()
                studio.clear_highlight()
                studio.wait(0.45)
                studio.assert_no_api_errors("final teardown")

                raw_video_path = Path(page.video.path())
            finally:
                rec_ctx.close()
        finally:
            browser.close()

    print(f"🎞️  Mastering {vid_w}x{vid_h} MP4 with studio audio EQ & -14 LUFS loudness...", flush=True)
    assembly = assemble_youtube_video(
        intro_png=intro_png if not animated_cards else None,
        intro_video=intro_anim_webm,
        intro_audio=intro_audio,
        intro_duration=intro_card_dur,
        outro_png=outro_png if not animated_cards else None,
        outro_video=outro_anim_webm,
        outro_audio=outro_audio,
        outro_duration=outro_card_dur,
        raw_screen_video=raw_video_path,
        scenes=recorded_scenes,
        out_mp4=out_mp4,
        work_dir=work_dir,
        bgm_path=bgm_path,
        video_width=vid_w,
        video_height=vid_h,
        transition=transition,
        transition_dur=transition_dur,
    )

    # Prune raw WebM recordings after successful muxing to prevent unbounded disk growth
    for stale_webm in raw_video_dir.glob("*.webm"):
        stale_webm.unlink(missing_ok=True)

    fallback_title = intro_cfg["title"] if intro_cfg else scenes[0].title
    fallback_desc = intro_cfg.get("subtitle", "") if intro_cfg else brand.tagline
    cues = write_srt_and_chapters(
        out_srt,
        out_desc,
        brand=brand,
        video_title=yt_cfg.get("title", f"{brand.name} — {fallback_title}"),
        description_body=yt_cfg.get("description", fallback_desc),
        tags=yt_cfg.get("tags", f"{brand.name}, Tutorial, Walkthrough"),
        intro_narration=intro_cfg["narration"] if intro_cfg else None,
        intro_duration=assembly.intro_duration,
        intro_audio_duration=intro_audio_dur if intro_cfg else None,
        outro_narration=outro_cfg["narration"] if outro_cfg else None,
        outro_start=assembly.outro_start,
        outro_duration=outro_card_dur,
        outro_audio_duration=outro_audio_dur if outro_cfg else None,
        scenes=recorded_scenes,
        intro_label=yt_cfg.get("intro_label", "Introduction"),
        outro_label=yt_cfg.get("outro_label", "Summary"),
    )
    if burn_captions:
        karaoke_cues = None
        eff_style = caption_style
        if caption_style == "karaoke":
            print("🎙️  Aligning word-level timestamps with mlx-whisper...", flush=True)
            karaoke_cues = build_karaoke_timeline(
                intro_audio=intro_audio,
                intro_duration=assembly.intro_duration,
                outro_audio=outro_audio,
                outro_start=assembly.outro_start,
                outro_duration=outro_card_dur,
                scenes=recorded_scenes,
                cache_dir=cache_dir,
            )
            if not karaoke_cues:
                print("ℹ️  mlx-whisper unavailable or returned no words; falling back to pill captions.", flush=True)
                eff_style = "pill"
        print(f"💬 Burning {eff_style} captions onto {out_mp4.name}...", flush=True)
        burn_captions_on_video(
            out_mp4,
            cues,
            out_mp4,
            width=vid_w,
            height=vid_h,
            work_dir=work_dir,
            brand=brand,
            caption_style=eff_style,
            karaoke_cues=karaoke_cues,
        )

    if not skip_qa:
        qa = run_video_qa_checks(out_mp4)
        if qa.get("black_segments"):
            print(f"⚠️  QA black frames detected: {qa['black_segments']}", flush=True)
        elif qa.get("freeze_segments"):
            print(f"ℹ️  QA static segments (>=4s): {len(qa['freeze_segments'])} found", flush=True)
        else:
            print("✅ QA check passed (no black or stuck frames).", flush=True)

    final_dur = probe_duration(out_mp4)
    size_mb = out_mp4.stat().st_size / (1024 * 1024)
    print(f"\n🎉 DONE! YouTube ({orientation}) tutorial package ready:", flush=True)
    print(f"   📹 Video:       {out_mp4} ({final_dur:.1f}s, {size_mb:.1f} MB)", flush=True)
    print(f"   💬 Subtitles:   {out_srt}", flush=True)
    print(f"   📝 YT Chapters: {out_desc}", flush=True)
    print(f"   🖼️  Thumbnail:   {thumb_png}", flush=True)


def cmd_build(args: argparse.Namespace) -> None:
    sb_path = Path(args.storyboard).expanduser().resolve()
    if not sb_path.exists():
        raise SystemExit(f"Storyboard not found: {sb_path}")

    raw_text = sb_path.read_text(encoding="utf-8")
    loaded = json.loads(raw_text) if sb_path.suffix.lower() == ".json" else yaml.safe_load(raw_text)
    cfg = _validate_storyboard(loaded, sb_path)

    slug = sanitize_filename_token(str(args.slug or cfg.get("slug") or sb_path.stem), "tutorial")
    renderer = str(args.renderer or cfg.get("renderer", "playwright")).lower()
    if renderer not in ("playwright", "hyperframes"):
        raise SystemExit(f"Unsupported renderer: {renderer!r} (expected 'playwright' or 'hyperframes')")

    brand_override: dict[str, Any] = {}
    brand_base_url: str | None = None
    if args.brand_file:
        brand_override, brand_base_url = _load_brand_override(args.brand_file)

    needs_browser_steps = any(bool(sc.get("steps")) for sc in cfg["scenes"]) or bool(cfg.get("auth"))
    base_url = (args.base_url or brand_base_url or cfg.get("base_url") or "").rstrip("/")
    if not base_url:
        if renderer == "hyperframes" and not needs_browser_steps:
            base_url = str(brand_override.get("website") or (cfg.get("brand") or {}).get("website") or "https://example.com").rstrip("/")
        else:
            raise SystemExit("Storyboard must define base_url (or pass --base-url)")

    out_dir = (
        Path(args.out_dir).expanduser().resolve()
        if args.out_dir
        else (sb_path.parent / cfg.get("output_dir", "tutorial_output")).resolve()
    )
    cache_dir = out_dir / ".cache"
    out_dir.mkdir(parents=True, exist_ok=True)
    cache_dir.mkdir(parents=True, exist_ok=True)

    b = {**(cfg.get("brand") or {}), **brand_override}
    brand_name = str(b.get("name") or "Product Studio").strip() or "Product Studio"
    logo_letter = str(b.get("logo_letter") or brand_name[0].upper())
    brand = BrandTheme(
        name=brand_name,
        tagline=str(b.get("tagline", "Product Walkthrough")),
        logo_letter=logo_letter,
        logo_path=str(b.get("logo_path") or ""),
        accent_color=str(b.get("accent_color", "#2563eb")),
        accent_dark=str(b.get("accent_dark", "#1d4ed8")),
        website=str(b.get("website", base_url)),
    )

    audio_cfg = cfg.get("audio") or {}
    provider = args.provider or audio_cfg.get("provider", "kokoro")
    voice = args.voice or audio_cfg.get("voice") or (
        DEFAULT_KOKORO_VOICE if provider == "kokoro" else DEFAULT_EDGE_EN_VOICE
    )
    speed = float(audio_cfg.get("speed", 1.0))
    pronunciation = audio_cfg.get("pronunciation") or {}
    instruct = audio_cfg.get("instruct")

    bgm_path: Path | None = None
    if args.bgm:
        bgm_path = Path(args.bgm).expanduser().resolve()
    elif audio_cfg.get("bgm"):
        raw_bgm = Path(str(audio_cfg["bgm"])).expanduser()
        bgm_path = raw_bgm.resolve() if raw_bgm.is_absolute() else (sb_path.parent / raw_bgm).resolve()
    if bgm_path is not None and not bgm_path.exists():
        raise SystemExit(f"Background music file not found: {bgm_path}")

    intro_cfg = cfg.get("intro")
    outro_cfg = cfg.get("outro")
    yt_cfg = cfg.get("youtube") or {}

    scenes: list[SceneSpec] = []
    for idx, sc in enumerate(cfg["scenes"], start=1):
        steps = sc.get("steps") or []
        sc_id = sanitize_filename_token(str(sc.get("id", f"{idx:02d}_scene")), f"{idx:02d}_scene")
        ch_num = str(sc.get("chapter_num", f"{idx:02d}"))
        scene_label = f"[{ch_num}] {sc['title']}"
        scenes.append(
            SceneSpec(
                id=sc_id,
                chapter_num=ch_num,
                title=sc["title"],
                subtitle=sc.get("subtitle", ""),
                narration=sc["narration"],
                post_pause_sec=float(sc.get("post_pause_sec", 0.65)),
                action=(lambda st, _steps=steps, _lbl=scene_label: _execute_declarative_steps(st, base_url, _steps, _lbl)),
            )
        )

    print(f"🎬 tutorial-studio build [{slug}] (brand={brand.name}, provider={provider}, voice={voice})", flush=True)

    intro_audio_res, outro_audio_res, recorded_scenes = synthesize_all_narration(
        intro_narration=intro_cfg["narration"] if intro_cfg else None,
        outro_narration=outro_cfg["narration"] if outro_cfg else None,
        scenes=scenes,
        cache_dir=cache_dir,
        provider=provider,
        voice=voice,
        speed=speed,
        pronunciation=pronunciation,
        instruct=instruct,
    )

    orientation_raw = str(args.orientation or cfg.get("orientation", "horizontal")).lower()
    if orientation_raw not in ("horizontal", "vertical", "both"):
        raise SystemExit(
            f"Unsupported orientation: {orientation_raw!r} (expected 'horizontal', 'vertical', or 'both')"
        )
    orientations = ["horizontal", "vertical"] if orientation_raw == "both" else [orientation_raw]
    burn_captions = bool(args.burn_captions or cfg.get("burn_captions", False))
    caption_style = str(args.caption_style or cfg.get("caption_style", "pill")).lower()
    if caption_style not in ("pill", "karaoke"):
        raise SystemExit(f"Unsupported caption style: {caption_style!r} (expected 'pill' or 'karaoke')")
    skip_qa = bool(args.skip_qa)

    for ori in orientations:
        _build_for_orientation(
            orientation=ori,
            args=args,
            cfg=cfg,
            sb_path=sb_path,
            slug=slug,
            renderer=renderer,
            base_url=base_url,
            out_dir=out_dir,
            cache_dir=cache_dir,
            brand=brand,
            bgm_path=bgm_path,
            intro_cfg=intro_cfg,
            outro_cfg=outro_cfg,
            yt_cfg=yt_cfg,
            scenes=scenes,
            intro_audio_res=intro_audio_res,
            outro_audio_res=outro_audio_res,
            recorded_scenes=recorded_scenes,
            burn_captions=burn_captions,
            caption_style=caption_style,
            skip_qa=skip_qa,
        )


def _scrape_url_for_draft(url: str) -> dict[str, Any]:
    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            ctx = browser.new_context(viewport={"width": 1440, "height": 900})
            page = ctx.new_page()
            page.goto(url, wait_until="domcontentloaded", timeout=20000)
            page.wait_for_timeout(1200)
            info = page.evaluate(
                """() => {
  const title = (document.title || '').trim();
  const metaDesc = (document.querySelector('meta[name="description"]')?.content || '').trim();
  const themeColor = (document.querySelector('meta[name="theme-color"]')?.content || '').trim();
  const h1El = document.querySelector('h1');
  const h1 = h1El ? h1El.innerText.trim().replace(/\\s+/g, ' ') : '';

  const rgbToHex = (rgb) => {
    const m = rgb && rgb.match(/rgba?\\((\\d+),\\s*(\\d+),\\s*(\\d+)/);
    if (!m) return null;
    const [r, g, b] = [Number(m[1]), Number(m[2]), Number(m[3])];
    const spread = Math.max(r, g, b) - Math.min(r, g, b);
    const luma = 0.299 * r + 0.587 * g + 0.114 * b;
    if (spread < 36 || luma > 210 || luma < 25) return null;
    return '#' + [r, g, b].map(x => x.toString(16).padStart(2, '0')).join('');
  };

  let accent = /^#[0-9a-fA-F]{6}$/.test(themeColor) ? themeColor : null;
  if (!accent) {
    for (const el of document.querySelectorAll('a, button')) {
      const bg = rgbToHex(getComputedStyle(el).backgroundColor);
      if (bg) { accent = bg; break; }
    }
  }

  const sections = [];
  const seen = new Set();
  for (const el of document.querySelectorAll('h2, [role="tab"], section h3')) {
    const txt = (el.innerText || '').trim().replace(/\\s+/g, ' ');
    const rect = el.getBoundingClientRect();
    if (!txt || txt.length < 3 || txt.length > 64 || rect.width === 0 || rect.height === 0) continue;
    if (seen.has(txt)) continue;
    seen.add(txt);
    let sel = el.id ? `#${CSS.escape(el.id)}` : null;
    if (!sel) {
      const tag = el.tagName.toLowerCase();
      if (tag === 'h2' || tag === 'h3') {
        sel = `${tag}:has-text(${JSON.stringify(txt.slice(0, 36))})`;
      } else {
        sel = `text=${txt.slice(0, 36)}`;
      }
    }
    sections.push({ text: txt, selector: sel, y: Math.max(0, Math.round(rect.top + window.scrollY - 120)) });
    if (sections.length >= 3) break;
  }

  let cta = null;
  for (const el of document.querySelectorAll('main a, main button, header a, header button, a.btn, button')) {
    const txt = (el.innerText || '').trim().replace(/\\s+/g, ' ');
    const rect = el.getBoundingClientRect();
    if (!txt || txt.length < 2 || txt.length > 32 || rect.width === 0 || rect.height === 0) continue;
    if (/get started|start|try|demo|sign up|book|explore|learn/i.test(txt)) {
      cta = { text: txt, selector: el.id ? `#${CSS.escape(el.id)}` : `${el.tagName.toLowerCase()}:has-text(${JSON.stringify(txt)})` };
      break;
    }
  }

  return { title, metaDesc, h1, accent: accent || '#2563eb', sections, cta };
}"""
            )
            ctx.close()
        finally:
            browser.close()
    return info


def cmd_draft(args: argparse.Namespace) -> None:
    from urllib.parse import urlparse

    url = args.url.strip()
    if not url.startswith(("http://", "https://")):
        url = f"https://{url}"
    parsed = urlparse(url)
    host = (parsed.hostname or "product").replace("www.", "")
    default_slug = sanitize_filename_token(args.slug or host.split(".")[0], "product_demo")
    out_path = Path(args.output or f"{default_slug}.yaml").expanduser()
    if out_path.exists() and not args.force:
        raise SystemExit(f"File already exists: {out_path} (use --force to overwrite)")

    print(f"🔎 Inspecting {url} with Playwright...", flush=True)
    scraped = _scrape_url_for_draft(url)

    brand_name = args.brand_name or (scraped["title"].split("—")[0].split("|")[0].split("-")[0].strip() or host)
    brand_name = brand_name[:48]
    tagline = (scraped["metaDesc"] or "Product Walkthrough")[:90]
    headline = (scraped["h1"] or scraped["title"] or brand_name)[:90]

    scenes_yaml: list[dict[str, Any]] = [
        {
            "id": "01_overview",
            "chapter_num": "01",
            "title": "Platform Overview",
            "subtitle": headline[:52],
            "post_pause_sec": 0.5,
            "narration": f"Welcome to {brand_name}. {headline.rstrip('.')}.",
            "steps": [
                {"goto": "/"},
                {"highlight": {"selector": "h1" if scraped["h1"] else "body", "hold": 1.1}},
            ],
        }
    ]

    for idx, sec in enumerate(scraped.get("sections") or [], start=2):
        sec_title = sec["text"][:44]
        steps: list[dict[str, Any]] = []
        if sec.get("y", 0) > 180:
            steps.append({"scroll": min(900, sec["y"])})
        steps.append({"highlight": {"selector": sec["selector"], "hold": 1.0}})
        scenes_yaml.append(
            {
                "id": f"{idx:02d}_{sanitize_filename_token(sec_title.lower(), 'section')[:22]}",
                "chapter_num": f"{idx:02d}",
                "title": sec_title,
                "subtitle": brand_name,
                "post_pause_sec": 0.45,
                "narration": f"Next, explore {sec_title} — built to streamline your core workflow.",
                "steps": steps,
            }
        )

    if scraped.get("cta"):
        cta = scraped["cta"]
        idx = len(scenes_yaml) + 1
        scenes_yaml.append(
            {
                "id": f"{idx:02d}_get_started",
                "chapter_num": f"{idx:02d}",
                "title": cta["text"][:44],
                "subtitle": host,
                "post_pause_sec": 0.6,
                "narration": f"Ready to try {brand_name}? Select {cta['text']} to get started.",
                "steps": [{"highlight": {"selector": cta["selector"], "hold": 1.1}}],
            }
        )

    storyboard: dict[str, Any] = {
        "slug": default_slug,
        "base_url": f"{parsed.scheme}://{parsed.netloc}",
        "output_dir": "./tutorial_output",
        "renderer": args.renderer,
        "orientation": args.orientation,
        "fail_on_api_error": True,
        "api_error_pattern": "/api/",
        "brand": {
            "name": brand_name,
            "tagline": tagline,
            "logo_letter": brand_name[0].upper(),
            "accent_color": scraped["accent"],
            "accent_dark": scraped["accent"],
            "website": f"{parsed.scheme}://{parsed.netloc}",
        },
        "audio": {
            "provider": args.provider,
            "voice": DEFAULT_KOKORO_VOICE if args.provider == "kokoro" else DEFAULT_EDGE_EN_VOICE,
            "speed": 1.0,
        },
        "intro": {
            "eyebrow": "Product Walkthrough",
            "title": brand_name,
            "subtitle": tagline,
            "pills": ["Live Demo", "1080p"],
            "narration": f"Meet {brand_name}. Here is a quick walkthrough of what you can do.",
        },
        "outro": {
            "eyebrow": "Get Started",
            "title": f"Explore {brand_name}",
            "subtitle": f"Visit {host} to learn more.",
            "pills": [host],
            "narration": f"Thanks for watching. Visit {host} to get started today.",
        },
        "scenes": scenes_yaml,
    }

    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(yaml.safe_dump(storyboard, sort_keys=False, allow_unicode=True), encoding="utf-8")
    print(f"✅ Drafted storyboard: {out_path} ({len(scenes_yaml)} scenes, accent={scraped['accent']})")
    print(f"   Build it with: tutorial-studio build {out_path} --orientation both --burn-captions")


def cmd_ui(args: argparse.Namespace) -> None:
    import shutil
    import subprocess
    import webbrowser
    from studio_server import start_server

    server = start_server(host=args.host, port=args.port)
    url = f"http://{args.host}:{server.server_address[1]}"
    print(f"🖥️  Tutorial Studio UI running at {url} (Ctrl+C to stop)", flush=True)

    if not args.no_browser:
        chrome_app = Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")
        if chrome_app.is_file():
            subprocess.Popen(
                [str(chrome_app), f"--app={url}"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        elif shutil.which("google-chrome"):
            subprocess.Popen(
                ["google-chrome", f"--app={url}"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        else:
            webbrowser.open(url)

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n👋 Stopping Tutorial Studio UI...")
    finally:
        server.server_close()


def main() -> None:
    parser = argparse.ArgumentParser(
        prog="tutorial-studio",
        description="Generic YouTube Tutorial & Local Apple Silicon TTS Studio",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser("init", help="Create a starter declarative YAML storyboard")
    p_init.add_argument("path", help="Destination YAML path (e.g. tutorial.yaml)")
    p_init.add_argument("--force", action="store_true", help="Overwrite existing file")
    p_init.set_defaults(func=cmd_init)

    p_draft = sub.add_parser("draft", help="Inspect a live URL and scaffold a starter storyboard YAML")
    p_draft.add_argument("url", help="Target website/app URL to inspect")
    p_draft.add_argument("-o", "--output", default=None, help="Output YAML path (default: <host>.yaml)")
    p_draft.add_argument("--slug", default=None, help="Override storyboard slug")
    p_draft.add_argument("--brand-name", default=None, help="Override detected brand name")
    p_draft.add_argument("--provider", choices=["kokoro", "qwen3", "edge"], default="kokoro", help="Default TTS provider")
    p_draft.add_argument("--orientation", choices=["horizontal", "vertical", "both"], default="both", help="Default orientation")
    p_draft.add_argument("--renderer", choices=["playwright", "hyperframes"], default="playwright", help="Default renderer")
    p_draft.add_argument("--force", action="store_true", help="Overwrite existing output file")
    p_draft.set_defaults(func=cmd_draft)

    p_build = sub.add_parser("build", help="Build 1080p YouTube video from a YAML/JSON storyboard")
    p_build.add_argument("storyboard", help="Path to storyboard.yaml or storyboard.json")
    p_build.add_argument("--slug", default=None, help="Override storyboard output slug")
    p_build.add_argument("--base-url", default=None, help="Override storyboard base_url")
    p_build.add_argument("--brand-file", default=None, help="YAML/JSON brand override file (name, accent_color, website, base_url)")
    p_build.add_argument("--out-dir", default=None, help="Override output directory")
    p_build.add_argument("--provider", choices=["kokoro", "qwen3", "edge"], default=None, help="Override TTS provider")
    p_build.add_argument("--voice", default=None, help="Override TTS voice")
    p_build.add_argument("--bgm", default=None, help="Optional background music MP3 (auto-ducked)")
    p_build.add_argument("--orientation", choices=["horizontal", "vertical", "both"], default=None, help="Video orientation: horizontal (1920x1080), vertical (1080x1920), or both")
    p_build.add_argument("--burn-captions", action="store_true", help="Burn styled subtitle pills directly onto the output MP4")
    p_build.add_argument(
        "--caption-style",
        choices=("pill", "karaoke"),
        default=None,
        help="Burned caption style: 'pill' (default) or 'karaoke' (word-level mlx-whisper highlight)",
    )
    p_build.add_argument("--skip-qa", action="store_true", help="Skip FFmpeg blackdetect/freezedetect post-render QA check")
    p_build.add_argument("--renderer", choices=["playwright", "hyperframes"], default=None, help="Rendering backend: playwright (default) or hyperframes (HTML/CSS/GSAP BeginFrame)")
    p_build.add_argument("--hf-quality", choices=["draft", "looks", "delivery"], default=None, help="HyperFrames render quality (default: looks)")
    p_build.add_argument("--hf-fps", type=int, default=None, help="HyperFrames target FPS (default: 30)")
    p_build.add_argument("--export-hf-project", default=None, help="Keep/export compiled HyperFrames project to this directory")
    p_build.add_argument("--skip-hf-check", action="store_true", help="Skip `hyperframes check` preflight before rendering")
    p_build.set_defaults(func=cmd_build)

    p_tts = sub.add_parser("tts", help="Generate a standalone voiceover MP3 locally")
    p_tts.add_argument("text", help="Narration text to synthesize")
    p_tts.add_argument("-o", "--output", required=True, help="Output MP3 path")
    p_tts.add_argument("--provider", choices=["kokoro", "qwen3", "edge"], default="kokoro")
    p_tts.add_argument("--voice", default=None, help="Voice name (default: af_heart for kokoro, en-IN-NeerjaExpressiveNeural for edge)")
    p_tts.add_argument("--speed", type=float, default=1.0, help="Speech speed multiplier (Kokoro and Edge)")
    p_tts.add_argument("--master", action="store_true", help="Apply studio EQ + compression + -14 LUFS")
    p_tts.set_defaults(func=cmd_tts)

    p_voices = sub.add_parser("voices", help="List recommended local Kokoro and free Edge voices")
    p_voices.set_defaults(func=cmd_voices)

    p_ui = sub.add_parser("ui", help="Launch Local Web Studio GUI (desktop app window)")
    p_ui.add_argument("--host", default="127.0.0.1", help="Bind address (default: 127.0.0.1)")
    p_ui.add_argument("--port", type=int, default=4190, help="Port (default: 4190)")
    p_ui.add_argument("--no-browser", action="store_true", help="Do not open a browser window")
    p_ui.set_defaults(func=cmd_ui)

    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
