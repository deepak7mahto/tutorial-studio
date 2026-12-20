<p align="left">
  <img src="docs/images/logo.svg" alt="Tutorial Studio logo" width="64" height="64" />
</p>

# Tutorial Studio

Declarative YAML/JSON storyboards to synced 1080p tutorials, with local Apple Silicon TTS, word-level captions, and FFmpeg mastering. No paid API keys required.

Python 3.11+ · FFmpeg · macOS (Apple Silicon) & Linux · [MIT License](LICENSE)

---

![Tutorial Studio web workbench](docs/images/studio_ui.png)

## Why audio-first

Recording the screen first and fitting voiceover afterward leads to rushed clicks and awkward pauses. Tutorial Studio reverses that order: narration is synthesized first, each clip is measured with `ffprobe`, and browser actions or motion-graphics frames are timed directly to the audio.

## What's included

- **Two renderers:** `playwright` for live web app walkthroughs (animated cursor, click ripples, element highlights, chapter badge, API error checks) and `hyperframes` for deterministic HTML/CSS/GSAP scenes via Chrome BeginFrame.
- **Local and fallback TTS:** offline `Kokoro-82M-bf16` and `Qwen3-TTS` via `mlx-audio` on Apple Silicon, plus free `edge-tts` for Indian English, Hindi, and non-MLX machines.
- **Captions:** `.srt` export plus optional burned-in `pill` or word-level `karaoke` overlays aligned locally with `mlx-whisper`.
- **Audio mastering:** vocal EQ, compression, two-pass `-14 LUFS` loudness normalization, and optional sidechain-ducked background music (`--bgm`).
- **Encoding & checks:** automatic `h264_videotoolbox` on macOS (`TUTORIAL_STUDIO_HWACCEL=0` forces `libx264`) and post-render FFmpeg `blackdetect`/`freezedetect` checks (`--skip-qa` to skip).
- **Local web UI:** `tutorial-studio ui` serves a light-theme workbench on `127.0.0.1:4190` with URL auto-drafting, voice audition, live SSE logs, and Range-streaming preview playback.

| Title card + karaoke captions | `hero_kpi` slide + active word highlight |
| :---: | :---: |
| ![Intro card with karaoke caption highlight](docs/images/intro_preview.png) | ![HyperFrames hero KPI slide with karaoke caption highlight](docs/images/karaoke_preview.png) |

## Hardware

| System | Notes |
| :--- | :--- |
| **Apple Silicon Mac (M2–M5 Pro/Max, 16 GB+ RAM)** | Recommended. Runs MLX TTS, `mlx-whisper`, `h264_videotoolbox`, and 1080p renders comfortably. |
| **Apple Silicon Mac (M1–M4 base, 8–16 GB RAM)** | Fast encoding and `Kokoro-82M`. 16 GB is recommended if using `mlx-whisper` or `Qwen3-TTS`. |
| **Linux / Intel Mac (4+ cores, 8 GB+ RAM)** | Supported with `--provider edge`, `libx264`, and `--caption-style pill`. |

Allow ~4–6 GB of disk space if you download all optional Hugging Face models (`Kokoro-82M-bf16`, `whisper-large-v3-turbo`, and `Qwen3-TTS`).

## Install

Requires Python 3.11+ and `ffmpeg`/`ffprobe` on `PATH` (`brew install ffmpeg`). Node.js 22.19+ is only needed for `--renderer hyperframes`.

```bash
python3 -m venv .venv
source .venv/bin/activate

# Base (Playwright + Edge TTS)
pip install -e .
playwright install chromium

# Optional on Apple Silicon: offline MLX TTS and word-level captions
pip install -e '.[mlx]'
pip install mlx-whisper
```

Models download from Hugging Face on first run and are cached locally for offline use.

## Usage

Render the included sample storyboard:

```bash
tutorial-studio build storyboards/upgrade_showcase.yaml \
  --renderer hyperframes \
  --orientation horizontal \
  --burn-captions \
  --caption-style karaoke
```

Common commands:

```bash
# Starter storyboard
tutorial-studio init walkthrough.yaml [--force]

# Auto-draft a storyboard from a live URL
tutorial-studio draft https://app.example.com -o walkthrough.yaml [--brand-name "Acme"]

# Build 16:9, 9:16, or both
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

# Standalone voiceover MP3
tutorial-studio tts "Welcome to our platform." -o intro.mp3 \
  [--provider kokoro|edge] [--voice af_heart] [--speed 1.0] [--master]

# Voices and local UI
tutorial-studio voices
tutorial-studio ui [--port 4190] [--no-browser]
```

## macOS app bundle

Build a self-contained `.app` bundle (with custom `AppIcon.icns`) and a drag-and-drop `.dmg` installer:

```bash
./packaging/build_macos_bundle.sh
```

Outputs `dist/Tutorial Studio.app` and `dist/Tutorial-Studio-0.2.0-arm64.dmg`. On first launch, the app bootstraps an isolated Python venv under `~/Library/Application Support/Tutorial Studio/venv` if one isn't already installed, starts the local workbench server, and opens the UI in a standalone window.

## Docs

- [Storyboard Schema & Actions](docs/STORYBOARD_SCHEMA.md)
- [Audio Engines, Voices & Mastering](docs/AUDIO_AND_VOICES.md)
- [Architecture & Pipeline](docs/ARCHITECTURE.md)

## Tests

```bash
python3 -m unittest discover -s tests -v
```

## Credits

Thanks to the authors and maintainers of the open-source projects and models used here:

- [Playwright](https://playwright.dev/), [HyperFrames](https://github.com/hyperframes), [GSAP](https://gsap.com/), and [FFmpeg](https://ffmpeg.org/)
- [MLX](https://github.com/ml-explore/mlx), [mlx-audio](https://github.com/Blaizzy/mlx-audio), and [mlx-whisper](https://github.com/ml-explore/mlx-examples/tree/main/whisper)
- [Kokoro-82M](https://huggingface.co/hexgrad/Kokoro-82M), [mlx-community](https://huggingface.co/mlx-community) quantized weights (`Kokoro-82M-bf16`, `Qwen3-TTS-12Hz-1.7B-VoiceDesign-4bit`, `whisper-large-v3-turbo`), and [edge-tts](https://github.com/rany2/edge-tts)
- [PyYAML](https://pyyaml.org/), [NumPy](https://numpy.org/), and [python-soundfile](https://github.com/bastibe/python-soundfile)

Also influenced by programmatic video tools like [Remotion](https://www.remotion.dev/), [Revideo](https://re.video/), and [Motion Canvas](https://motioncanvas.io/).

## License

[MIT](LICENSE)
