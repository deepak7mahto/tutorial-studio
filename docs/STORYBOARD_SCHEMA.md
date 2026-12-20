# Storyboard Schema & Declarative Actions

`tutorial-studio build` accepts either a `.yaml` or `.json` storyboard file.
Run `tutorial-studio init walkthrough.yaml` to generate a starter file.

## Top-Level Fields

| Field | Required | Default | Description |
| :--- | :---: | :--- | :--- |
| `base_url` | Conditional | — | Base URL of the target web app (overridable with `--base-url`). Optional when `renderer: hyperframes` and no scene uses `steps`/`auth`. |
| `scenes` | Yes | — | Non-empty ordered list of scenes to record or render. |
| `renderer` | No | `"playwright"` | Rendering backend: `"playwright"` or `"hyperframes"` (HTML/CSS/GSAP BeginFrame). |
| `orientation` | No | `"horizontal"` | `"horizontal"` (`1920x1080`), `"vertical"` (`1080x1920`), or `"both"` (renders both from shared TTS cache). |
| `burn_captions` | No | `false` | Burn styled pill captions directly onto the output MP4 (also via `--burn-captions`). |
| `fps` | No | `30` | Target frame rate when `renderer: hyperframes`. |
| `hyperframes` | No | `{}` | Optional HyperFrames settings (`quality`, `chroma_subsampling`, `workers`, `gpu`, `motion_blur`, `bin`). |
| `slug` | No | Storyboard filename stem | Sanitized output filename prefix (`[a-zA-Z0-9_-]`). |
| `output_dir` | No | `./tutorial_output` | Output directory resolved relative to the storyboard file (overridable with `--out-dir`). |
| `fail_on_api_error` | No | `true` | Abort recording when any matching API call returns HTTP 4xx/5xx. |
| `api_error_pattern` | No | `"/api/"` | URL substring watched by the API gate (set `""` to match all requests). |
| `wait_until` | No | `"load"` | Playwright navigation wait strategy (`"load"`, `"domcontentloaded"`, `"networkidle"`, `"commit"`). |
| `timeout_ms` | No | `15000` | Default Playwright wait/navigation timeout in milliseconds. |
| `brand` | No | See below | Visual theme for overlays, intro/outro cards, and thumbnail. |
| `audio` | No | Kokoro `af_heart` | TTS provider, voice, speed, optional BGM, and pronunciation overrides. |
| `youtube` | No | Derived from `brand`/`intro`/`scenes` | Metadata written to `<slug>_youtube.txt`. |
| `auth` | No | `null` | Optional silent login flow captured in memory before recording. |
| `intro` | No | `null` | Optional 1080p branded intro card + intro narration. Omit to start directly on screen. |
| `outro` | No | `null` | Optional 1080p branded outro card + outro narration. |
| `thumbnail` | No | Falls back to `intro` (or first scene) | Optional 1280×720 thumbnail card override. |

## `brand` (Visual Theme)

All fields are optional; defaults are shown below:

```yaml
brand:
  name: "Product Studio"
  tagline: "Product Walkthrough"
  logo_letter: "P"            # Defaults to first uppercase letter of brand.name
  accent_color: "#2563eb"     # Valid CSS color
  accent_dark: "#1d4ed8"      # Valid CSS color
  website: "https://example.com"  # Defaults to base_url
```

## `audio`

All fields are optional:

```yaml
audio:
  provider: "kokoro"          # "kokoro" (local MLX) | "edge" (free online neural)
  voice: "af_heart"           # Defaults: af_heart (kokoro), en-IN-NeerjaExpressiveNeural (edge)
  speed: 1.0                  # Speech speed multiplier (supported by both kokoro and edge)
  bgm: "~/Music/lofi.mp3"     # Optional track (relative paths resolve from storyboard folder)
  pronunciation:              # Applied ONLY to TTS input; .srt subtitles keep clean spelling
    GSTIN: "G S T I N"
    GPS: "G P S"
    API: "A P I"
```

## `youtube`

All fields are optional:

```yaml
youtube:
  title: "MyProduct — Complete Walkthrough Tutorial"
  description: "Step-by-step product walkthrough showing key features in action."
  tags: "Product Demo, Tutorial, Walkthrough"
  intro_label: "Introduction"
  outro_label: "Summary"
```

## `auth` (Optional Authenticated Recording)

Logs in once inside a silent, non-recorded browser context, captures `storage_state` **in memory** (never written to disk), and passes it to the 1080p recording context. Fails fast if any matching auth request returns HTTP 4xx/5xx.

- **Required when `auth` is set:** `login_url` (resolved relative to `base_url`), `email_selector`, `password_selector`, `submit_selector`, plus credentials.
- **Credential precedence:** `TUTORIAL_EMAIL` and `TUTORIAL_PASSWORD` environment variables override `auth.email` and `auth.password` in YAML.
- **Optional:** `wait_url_not_contains` (waits up to `timeout_ms` for the URL to leave the login route).

```yaml
auth:
  login_url: "/?login=true"
  email_selector: "input[type='email']"
  password_selector: "input[type='password']"
  submit_selector: "button[type='submit']"
  email: "demo@example.com"          # Overridden by TUTORIAL_EMAIL env var
  password: "password123"            # Overridden by TUTORIAL_PASSWORD env var
  wait_url_not_contains: "login=true"
```

## `intro`, `outro` & `thumbnail`

- `intro` and `outro` are optional. When provided, `title` and `narration` are **required**; `eyebrow`, `subtitle`, `pills`, and `footer` (right-side footer text, defaults to `brand.website`) are optional.
- `thumbnail` is optional. When omitted, it reuses `intro` (or falls back to `youtube.title` / first scene title if `intro` is omitted). If specified, `eyebrow` defaults to `"{brand.name} Tutorial"` and `pills` defaults to `["1080p Live Demo"]`.

```yaml
intro:
  eyebrow: "Product Walkthrough"
  title: "Getting Started Guide"
  subtitle: "Core workflow in under two minutes."
  pills: ["1080p Live Demo", "Step-by-Step"]
  footer: "https://example.com"
  narration: "Welcome to MyProduct. In this walkthrough..."

outro:
  eyebrow: "Get Started"
  title: "Try It Today"
  subtitle: "Visit our website to explore the live platform."
  pills: ["Fast Setup"]
  narration: "Thanks for watching. Visit our website to get started."
```

## HyperFrames Scene Options (`renderer: hyperframes`)

When using `--renderer hyperframes` (or `renderer: hyperframes`), each scene (and `intro`/`outro`) can optionally define:
- `composition: "compositions/hook.html"` — mount a custom HyperFrames `<template>` HTML composition directly.
- `visual:` — compile a built-in GSAP motion-graphics template (`type`: `card`, `hero_kpi`, `ui_focus`, `split_cards`, `cta`).
- `steps:` — run Playwright live browser capture (`goto`, `click`, `type`, `fill`, `select`, `highlight`, `scroll`), sliced into per-scene clips and composited inside a `browser_frame` template.

## `scenes` & Declarative `steps`

Each scene requires `title` and `narration`. Optional fields: `id` (defaults to `01_scene`, sanitized), `chapter_num` (defaults to `01`), `subtitle` (defaults to `""`), `post_pause_sec` (defaults to `0.65`), and `steps` (defaults to `[]`).

```yaml
scenes:
  - id: "01_overview"
    chapter_num: "01"
    title: "Home Overview"
    subtitle: "Landing Page & Key Actions"
    post_pause_sec: 0.65
    narration: "Start on the main page where key navigation is immediately accessible."
    steps:
      - goto: "/"
      - highlight: { selector: "h1", hold: 1.2 }
      - scroll: 240
```

Selectors use standard [Playwright selector syntax](https://playwright.dev/docs/selectors) (CSS, `text=...`, `button:has-text(...)`).

| Step | Example | Behavior |
| :--- | :--- | :--- |
| `goto` | `- goto: "/dashboard"` or `- goto: { url: "/dashboard", wait_until: "networkidle", timeout_ms: 20000 }` | Navigates relative to `base_url` (or full URL), restores overlay/chapter badge, waits `0.35s`. |
| `click` | `- click: "button:has-text('Save')"` or `- click: { selector: "button" }` | Glides cursor to target, triggers click ripple, and clicks. |
| `type` | `- type: { selector: "input[name='q']", text: "Dolo 650", delay_ms: 26 }` | Clicks, clears, and types character-by-character (`delay_ms` optional, default `26`). |
| `fill` | `- fill: { selector: "input[type='month']", value: "2028-11" }` | Glides cursor, triggers click ripple, clicks, and calls Playwright `.fill()` (required for native date/month inputs). |
| `select` | `- select: { selector: "select#role", label: "Admin" }` | Selects dropdown option by `label`, `value`, or `index` (at least one is required). |
| `highlight` | `- highlight: "h1"` or `- highlight: { selector: ".card", hold: 1.2, clear: true }` | Draws spotlight border for `hold` seconds (default `1.0`) and clears it afterward unless `clear: false`. |
| `clear_highlight` | `- clear_highlight: true` | Explicitly hides an active spotlight border (useful after `clear: false`). |
| `scroll` | `- scroll: 320` | Smoothly scrolls vertically by `delta_y` pixels via mouse wheel (negative values scroll up). |
| `wait` | `- wait: 0.8` | Pauses in seconds using Playwright's event-loop-safe timer. |
| `wait_visible` | `- wait_visible: "text=Saved"` or `- wait_visible: { selector: "text=Saved", timeout_ms: 20000 }` | Waits up to `timeout_ms` (default from storyboard `timeout_ms`) for selector to become visible. |
