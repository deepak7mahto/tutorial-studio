# Audio Engines, Voices & Studio Mastering

`tutorial-studio` requires **zero API keys** and supports both local Apple Silicon synthesis and free online neural voices.

## 1. Local Offline TTS (`--provider kokoro`)
Powered by **`mlx-community/Kokoro-82M-bf16`** via `mlx-audio` running natively on Apple Silicon GPU (~25× realtime on M5 Pro).
The model downloads once from Hugging Face on first use, then runs 100% offline. It loads **once per build**, synthesizes missing clips in one batch, and caches validated MP3s in `<output_dir>/.cache/` keyed by SHA-256 of `(provider, model_id, voice, edge_rate, speed, spoken_text)`.

| Voice ID | Language / Accent | Character |
| :--- | :--- | :--- |
| `af_heart` *(default)* | English (US) | Warm, clear female product trainer |
| `af_bella` | English (US) | Bright female narrator |
| `am_michael` | English (US) | Deep, authoritative male narrator |
| `bf_emma` | English (UK) | Crisp British female |
| `bm_george` | English (UK) | British male |
| `hf_alpha` | Hindi (offline) | 100% local Hindi female |

## 2. Free Online Neural TTS (`--provider edge`)
Powered by `edge-tts` (no API key required; **requires internet access** and sends narration text to Microsoft's neural TTS endpoint, with automatic retry/backoff on transient drops). Recommended for **Indian English**, **Hindi / Hinglish**, or non-Apple-Silicon machines:

| Voice ID | Language | Character |
| :--- | :--- | :--- |
| `en-IN-NeerjaExpressiveNeural` *(default)* | Indian English | Expressive, warm female |
| `en-IN-PrabhatNeural` | Indian English | Clear Indian male |
| `hi-IN-SwaraNeural` | Hindi / Hinglish | Natural conversational Hindi female |
| `hi-IN-MadhurNeural` | Hindi / Hinglish | Natural Hindi male |

`speed` (e.g., `1.1` or `0.9`) works on both `kokoro` and `edge` (automatically converted to Edge's percentage `rate`, such as `+10%` / `-10%`).

## 3. Standalone Voiceover CLI
Generate individual mastered MP3 voiceovers for external editors (DaVinci Resolve, Final Cut, Remotion, etc.):

```bash
tutorial-studio tts "Welcome to our platform." -o voiceover.mp3 --master
tutorial-studio tts "नमस्ते, आज हम डैशबोर्ड देखेंगे।" -o hi.mp3 --provider edge --voice hi-IN-SwaraNeural --speed 1.05 --master
```

## 4. FFmpeg Studio Mastering Chain
Every rendered video (and `tts --master` clip, mastered in a single pass from Kokoro WAV) passes through this vocal chain:
1. **`highpass=f=85`** — removes low-end rumble.
2. **`equalizer=f=220:width_type=o:width=1.2:g=1.4`** + **`equalizer=f=3200:width_type=o:width=1.2:g=2.0`** — adds warmth and vocal clarity across laptop/phone speakers.
3. **`acompressor=threshold=-20dB:ratio=2.4:attack=10:release=120`** — evens out vocal dynamics.
4. **`loudnorm=I=-14:TP=-1.5:LRA=11`** — normalizes voice loudness to YouTube's `-14 LUFS` target *before* BGM mixing (so dynamic loudness normalization never pumps background music up during pauses).
5. **Optional Auto-Ducked BGM (`--bgm track.mp3`)** — loops the track, trims to video length, sets bed level (`volume=0.14`) with `1.2s` fade-in / `1.5s` fade-out, ducks under speech via `sidechaincompress=threshold=0.02:ratio=6:attack=25:release=350`, and applies `alimiter=limit=0.95` on the final mix.

## 5. Pronunciation Map
Acronyms like `GSTIN`, `GPS`, `C++`, or `GRN` can be mispronounced by TTS engines. Define a `pronunciation` map in your storyboard's `audio` block:

```yaml
audio:
  pronunciation:
    GSTIN: "G S T I N"
    GRN: "G R N"
    "C++": "C plus plus"
```

Matching is **case-sensitive**, compiled into a single-pass longest-match-first regex with word-boundary guards on alphanumeric edges (preventing substring collisions like `API` inside `rapid`, while still supporting punctuation keys like `C++` or `.NET`). Replacements apply **only** to TTS input — `.srt` captions and YouTube chapters keep the original spelling.
