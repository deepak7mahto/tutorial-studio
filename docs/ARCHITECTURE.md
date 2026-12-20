# Architecture & Audio-First Pipeline

## Why Audio-First?
Recording the screen first and fitting narration afterward causes rushed clicks or awkward silences. `tutorial-studio` reverses the order:

```
Storyboard (YAML/JSON)
   │
   ├─► 1. Upfront Schema Validation + Batch TTS Synthesis (Kokoro MLX / Qwen3 / Edge)
   │        ├─► Atomic writes + SHA-256 cache in <output_dir>/.cache/
   │        └─► Measure exact duration of every clip via ffprobe
   │
   ├─► 2. Renderer Dispatch (--renderer playwright | hyperframes)
   │        │
   │        ├─► [playwright] Silent Auth + Continuous 1080p Recording (bypass_csp=True)
   │        │        ├─► Persistent overlay (cursor, ripples, highlights, chapter pill, progress)
   │        │        ├─► Zero-error API gate checked after every step, hold, and teardown
   │        │        └─► Hold each scene + FFmpeg xfade intro/main/outro assembly
   │        │
   │        └─► [hyperframes] HTML/CSS/GSAP BeginFrame Renderer (HYPERFRAMES_NO_TELEMETRY=1)
   │                 ├─► Optional Playwright live capture sliced per scene (if `steps` exist)
   │                 ├─► Compile index.html + <template> compositions + vendored gsap.min.js
   │                 ├─► Preflight `hyperframes check --json` (lint + layout + contrast)
   │                 └─► `hyperframes render` -> deterministic frame-accurate video_only.mp4
   │
   └─► 3. Shared Studio Audio Mastering & Packaging
            ├─► `master_audio_timeline()`: adelay + STUDIO_VOX_FILTERS + 2-pass -14 LUFS + sidechain BGM
            ├─► `mux_video_and_audio()`: stream-copy MP4 (+faststart)
            ├─► Optional `burn_captions_on_video()`: Playwright PNG overlays (`pill` or `mlx-whisper` word-level `karaoke`) + FFmpeg `overlay` (`gte(t,start)*lt(t,end)`)
            ├─► `get_h264_encoder_args()`: Apple Silicon `h264_videotoolbox` with `libx264` fallback
            ├─► `run_video_qa_checks()`: FFmpeg `blackdetect` / `freezedetect` post-render gate
            └─► Export <slug>_1080p.mp4 and/or <slug>_vertical_1080x1920.mp4 (`--orientation both`),
                <slug>.srt, <slug>_youtube.txt, and thumbnail PNG(s)
```

## Local Web Studio (`studio_server.py` + `studio_ui/`)
- **`tutorial-studio ui`** starts a localhost-only `ThreadingHTTPServer` (`127.0.0.1:4190`) and launches Chrome in `--app=` standalone window mode. On macOS, you can optionally wrap it in `~/Applications/Tutorial Studio.app` for one-click startup from Spotlight/Finder.
- Clean white-theme workbench supporting URL-driven state (`?tab=visual|yaml&sb=...`), segmented **Pill / Karaoke (`mlx-whisper`)** caption controls, **Auto QA** toggle, live URL storyboard drafting (`/api/draft`), Kokoro/Edge/Qwen3 voice audition (`/api/tts/preview`), background `cli.py build` execution with real-time SSE log streaming (`/api/jobs/<id>/events`), and HTTP `Range`-capable MP4 preview streaming (`/api/media`) confined to workspace/temp directories.

## HyperFrames Integration (`hyperframes_renderer.py`)
- **Three Scene Modes:**
  1. **Motion-Graphics / Asset Scenes (`visual`):** Declarative `hero_kpi`, `ui_focus`, `split_cards`, `cta`, or `card` templates compiled to GSAP `fromTo` timelines (zero Playwright overhead when no live `steps` exist).
  2. **Custom Compositions (`composition`):** Point any `intro`, `outro`, or scene at a hand-crafted HyperFrames `<template>` `.html` file; `tutorial-studio` binds `data-start`/`data-duration` from TTS, masters audio, and writes `.srt` + chapters.
  3. **Hybrid Live Browser Capture (`steps`):** Playwright executes `auth` + `steps` + `fail_on_api_error`, slices per-scene MP4 segments (`slice_playwright_recording`), and embeds them inside `browser_frame` compositions with animated GSAP chapter badges and progress bars.
- **Offline & Zero-Prompt Execution:** Resolves cached `hyperframes` binaries (`HYPERFRAMES_BIN`, `PATH`, `~/.npm/_npx/*/node_modules/.bin/hyperframes`, or `npx --yes`), sets `HYPERFRAMES_NO_TELEMETRY=1`, and copies vendored `gsap.min.js` into the compiled project.

## Key Design Decisions
- **Single Continuous Recording + Probed Timestamps:** Playwright records one continuous 1080p session and tracks each scene's monotonic start offset (`sc.start_sec`). After encoding `00_intro.mp4` at 30fps, FFmpeg probes its actual frame-aligned duration (`AssemblyResult.intro_duration`) and places each narration clip at `intro_duration + sc.start_sec` via `adelay`. If `01_main.mp4` is shorter than the last scene's audio end, `tpad` clones the final frame so narration is never truncated.
- **Persistent Overlay via `add_init_script` + CSP Bypass:** The cursor, click ripple CSS, spotlight box, and floating chapter pill are injected on every document load via `context.add_init_script(...)` with `bypass_csp=True`. All brand strings are JSON/HTML-escaped so quotes or special characters never break overlays or cards.
- **Event-Loop-Safe Waits & Zero-Error API Gate:** `StudioPage.wait()` uses Playwright's `page.wait_for_timeout()` (never `time.sleep()`) so `page.on("response")` callbacks fire during narration holds. `assert_no_api_errors()` runs after every declarative step, after every scene's post-action hold, and before context close.
- **In-Memory Auth State & Cache Hygiene:** `auth_ctx.storage_state()` is passed in memory to the recording context — session tokens are never persisted to disk. Raw `.webm` recordings in `<output_dir>/.cache/<slug>_work/raw_video/` are pruned after successful muxing. To clear cached TTS audio, delete `<output_dir>/.cache/*.mp3`.

## Extending with Custom Python
Install the package (`pip install -e .`) and import `engine.py` directly for workflows that require custom API seeding, complex widgets, or dynamic assertions:

```python
from pathlib import Path
from playwright.sync_api import sync_playwright
from engine import (
    BrandTheme,
    SceneSpec,
    StudioPage,
    assemble_youtube_video,
    build_overlay_init_script,
    render_branded_card,
    synthesize_all_narration,
    write_srt_and_chapters,
)

brand = BrandTheme(name="Acme", tagline="Quickstart", website="https://acme.example")
scenes = [
    SceneSpec(
        id="01_home",
        chapter_num="01",
        title="Dashboard",
        subtitle="Overview",
        narration="Here is the main dashboard.",
        action=lambda st: st.goto("https://acme.example/dashboard"),
    )
]
intro_res, outro_res, recorded = synthesize_all_narration(
    intro_narration=None,
    outro_narration=None,
    scenes=scenes,
    cache_dir=Path("./out/.cache"),
    provider="kokoro",
)
```
