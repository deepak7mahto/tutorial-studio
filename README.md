# Tutorial Studio

Turn any declarative **YAML/JSON storyboard** into a synced **1080p MP4** (16:9 YouTube or 9:16 Shorts/Reels), word-level **karaoke or pill captions**, `.srt` subtitles, chapter timestamps, and a branded thumbnail — with **zero paid API keys**.

Runs **100% locally on Apple Silicon** (MLX voiceover + `mlx-whisper` alignment + `h264_videotoolbox` hardware encoding) and also works cross-platform using free `edge-tts` and `libx264`.

---

## Screenshots

### Standalone Web Studio UI (`tutorial-studio ui`)
![Tutorial Studio White-Theme Web Workbench](docs/images/studio_ui.png)

### Rendered 1080p Output (HyperFrames + `mlx-whisper` Karaoke Captions)
| Title Card + Karaoke Captions | Motion Graphics (`hero_kpi`) + Word Highlight |
| :---: | :---: |
| ![Intro card with karaoke caption highlight](docs/images/intro_preview.png) | ![HyperFrames hero KPI slide with karaoke caption highlight](docs/images/karaoke_preview.png) |

---

## Features

- **Audio-First Sync Engine:** Synthesizes narration first, measures exact durations with `ffprobe`, and paces every animation and browser action to match the audio.
- **Dual Rendering Backends:**
  - **Playwright (`--renderer playwright`):** Records live web app walkthroughs with animated cursor glides, click ripples, spotlight highlights, floating chapter pills, and an automatic zero-error API gate.
  - **HyperFrames (`--renderer hyperframes`):** Compiles HTML/CSS/GSAP motion-graphics templates (`hero_kpi`, `ui_focus`, `split_cards`, `cta`, `card`) or custom `<template>` compositions via Chrome BeginFrame.
- **Zero-Key Voiceover Engines:**
  - **Local Offline MLX:** `Kokoro-82M-bf16` and `Qwen3-TTS-12Hz-1.7B-VoiceDesign-4bit` via `mlx-audio` on Apple Silicon.
  - **Free Neural Fallback:** `edge-tts` for Indian English, Hindi/Hinglish, and Linux/Intel/CI machines.
- **Word-Level Karaoke Captions:** Optional `--burn-captions --caption-style karaoke` powered by local `mlx-whisper` (`whisper-large-v3-turbo`) with SHA-256 sidecar caching and transparent Playwright PNG overlays.
- **Studio Audio Mastering:** FFmpeg vocal EQ, compression, two-pass `-14 LUFS` loudness normalization, and optional sidechain-ducked background music (`--bgm`).
- **Fast Encoding & Auto QA:** Auto-detects Apple Silicon `h264_videotoolbox` (`TUTORIAL_STUDIO_HWACCEL=0` forces `libx264`), and runs FFmpeg `blackdetect`/`freezedetect` checks after every render (`--skip-qa` to opt out).
- **Standalone Local Web Studio (`tutorial-studio ui`):** Clean white-theme workbench with URL auto-drafting, visual scene cards, YAML editor, voice audition, live SSE build logs, and an inline Range-streaming MP4 player.

---

## Recommended Hardware

| Tier | System | Experience |
| :--- | :--- | :--- |
| **Best (Recommended)** | **Apple Silicon Mac (M2/M3/M4/M5 Pro or Max, 16 GB+ unified RAM, macOS 13+)** | Runs the full local stack with zero bottlenecks: `Kokoro-82M` / `Qwen3-TTS` on MLX GPU, `mlx-whisper` word-level karaoke sync (~1,000+ frames/s), `h264_videotoolbox` hardware encoding, and Playwright/HyperFrames 1080p renders. |
| **Good** | **Apple Silicon Mac (M1–M4 base, 8–16 GB RAM)** | Fast hardware encoding and `Kokoro-82M` synthesis. **16 GB RAM** is recommended if enabling `mlx-whisper` (`whisper-large-v3-turbo`) or `Qwen3-TTS`. |
| **Cross-Platform / CI** | **Linux or Intel Mac (4+ CPU cores, 8 GB+ RAM)** | Fully functional using `--provider edge`, software `libx264`, and `--caption-style pill` (MLX and VideoToolbox are Apple Silicon only). |

*Storage:* ~4–6 GB free disk space recommended if downloading all local Hugging Face models (`Kokoro-82M-bf16`, `whisper-large-v3-turbo`, and optionally `Qwen3-TTS`).

---

## Installation

### Prerequisites
- Python **3.11+** (3.12 recommended)
- `ffmpeg` and `ffprobe` on `PATH` (e.g., `brew install ffmpeg`)
- Optional (for `--renderer hyperframes`): **Node.js 22.19+** (`npx hyperframes`)

### Setup
```bash
# 1. Create and activate a virtual environment
python3 -m venv .venv
source .venv/bin/activate

# 2. Install base package (Playwright + free Edge TTS)
pip install -e .

# 3. Optional (macOS Apple Silicon): local offline Kokoro-82M & Qwen3 MLX TTS
pip install -e '.[mlx]'

# 4. Optional (macOS Apple Silicon): local word-level karaoke caption sync
pip install mlx-whisper

# 5. Install Playwright's Chromium binary
playwright install chromium
```

> **First run note:** Hugging Face models (`Kokoro-82M-bf16`, `whisper-large-v3-turbo`) download automatically on first use and then run 100% offline. On non-Apple-Silicon hosts (Linux/Intel/CI), use `--provider edge`.

---

## Quickstart & CLI Reference

```bash
# Try the included sample showcase storyboard
tutorial-studio build storyboards/upgrade_showcase.yaml \
  --renderer hyperframes \
  --orientation horizontal \
  --burn-captions \
  --caption-style karaoke

# Scaffold a starter storyboard (--force overwrites an existing file)
tutorial-studio init walkthrough.yaml [--force]

# Auto-draft a storyboard by inspecting any live URL with Playwright
tutorial-studio draft https://app.example.com -o walkthrough.yaml \
  [--brand-name "Acme"] [--orientation both] [--force]

# Full build command
tutorial-studio build walkthrough.yaml \
  [--slug custom_slug] \
  [--base-url https://app.example.com] \
  [--brand-file brand.yaml] \
  [--out-dir ./out] \
  [--provider kokoro|qwen3|edge] \
  [--voice af_heart] \
  [--bgm ~/Music/lofi.mp3] \
  [--orientation horizontal|vertical|both] \
  [--burn-captions] \
  [--caption-style pill|karaoke] \
  [--skip-qa] \
  [--renderer playwright|hyperframes] \
  [--hf-quality draft|looks|delivery] \
  [--hf-fps 30] \
  [--export-hf-project ./hf_proj]

# Generate a standalone mastered voiceover MP3
tutorial-studio tts "Welcome to our platform." -o intro.mp3 \
  [--provider kokoro|edge] [--voice af_heart] [--speed 1.0] [--master]

# List recommended local Kokoro and free Edge voices
tutorial-studio voices

# Launch the white-theme Web Studio GUI (opens in standalone Chrome app window)
tutorial-studio ui [--port 4190] [--no-browser]
```

> On macOS, you can also wrap `tutorial-studio ui` inside `~/Applications/Tutorial Studio.app` to launch the white-theme workbench directly from Spotlight or Finder without a terminal.

---

## Documentation

- [Storyboard Schema & Actions](docs/STORYBOARD_SCHEMA.md) — YAML/JSON schema, brand theming, auth, pronunciation map, and declarative UI actions.
- [Audio Engines, Voices & Studio Mastering](docs/AUDIO_AND_VOICES.md) — Local Apple Silicon MLX (`Kokoro-82M`), free `edge-tts`, FFmpeg mastering chain, and pronunciation rules.
- [Architecture & Pipeline](docs/ARCHITECTURE.md) — Audio-first sync, Playwright overlays, HyperFrames compiler, hardware encoding, QA gate, and extending with Python.

---

## Testing

```bash
python3 -m unittest discover -s tests -v
```

---

## Acknowledgments & Open-Source Credits

Tutorial Studio is built on top of incredible open-source projects, models, and communities. Huge thanks to all their maintainers and contributors:

### Rendering, Automation & Media
- [**Playwright**](https://playwright.dev/) (Microsoft) — reliable Chromium automation, live walkthrough capture, and transparent PNG caption rendering.
- [**HyperFrames**](https://github.com/hyperframes) — deterministic HTML/CSS/GSAP → Chrome BeginFrame video rendering.
- [**GSAP**](https://gsap.com/) (GreenSock) — smooth timeline animations for motion-graphics scenes.
- [**FFmpeg**](https://ffmpeg.org/) — video/audio mastering, `h264_videotoolbox` hardware encoding, `-14 LUFS` normalization, sidechain ducking, overlay compositing, and `blackdetect`/`freezedetect` QA.

### Speech Synthesis & Alignment
- [**MLX**](https://github.com/ml-explore/mlx) (Apple Machine Learning Research) — fast local ML inference on Apple Silicon.
- [**mlx-audio**](https://github.com/Blaizzy/mlx-audio) — MLX audio & TTS inference runtime.
- [**mlx-whisper**](https://github.com/ml-explore/mlx-examples/tree/main/whisper) — high-speed local Whisper transcription and word-level timestamps on Apple Silicon.
- [**Kokoro-82M**](https://huggingface.co/hexgrad/Kokoro-82M) & [**mlx-community**](https://huggingface.co/mlx-community) — open-weight models (`Kokoro-82M-bf16`, `Qwen3-TTS-12Hz-1.7B-VoiceDesign-4bit`, and `whisper-large-v3-turbo`).
- [**edge-tts**](https://github.com/rany2/edge-tts) — accessible neural TTS fallback across English, Indian English, and Hindi/Hinglish.

### Core Python Dependencies
- [**PyYAML**](https://pyyaml.org/), [**NumPy**](https://numpy.org/), and [**python-soundfile**](https://github.com/bastibe/python-soundfile).

### Ecosystem Inspiration
- Inspired by the broader programmatic video ecosystem including [**Remotion**](https://www.remotion.dev/), [**Revideo**](https://re.video/), and [**Motion Canvas**](https://motioncanvas.io/).

---

## License

Released under the [MIT License](LICENSE).
