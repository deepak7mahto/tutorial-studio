#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
APP_NAME="Tutorial Studio"
APP_VERSION="${APP_VERSION:-0.2.0}"
ARCH="$(uname -m)"
DIST_DIR="$ROOT_DIR/dist"
APP_BUNDLE="$DIST_DIR/${APP_NAME}.app"
DMG_NAME="Tutorial-Studio-${APP_VERSION}-${ARCH}.dmg"
DMG_PATH="$DIST_DIR/$DMG_NAME"
ICONSET_DIR="$DIST_DIR/AppIcon.iconset"
WORK_TMP="$DIST_DIR/.dmg_stage"

echo "==> Building ${APP_NAME}.app (v${APP_VERSION}, ${ARCH})"
rm -rf "$APP_BUNDLE" "$ICONSET_DIR" "$WORK_TMP" "$DMG_PATH"
mkdir -p "$APP_BUNDLE/Contents/MacOS" "$APP_BUNDLE/Contents/Resources/app" "$ICONSET_DIR"

# 1. Copy application source into Contents/Resources/app
cp "$ROOT_DIR/cli.py" \
   "$ROOT_DIR/engine.py" \
   "$ROOT_DIR/hyperframes_renderer.py" \
   "$ROOT_DIR/studio_server.py" \
   "$ROOT_DIR/pyproject.toml" \
   "$ROOT_DIR/README.md" \
   "$APP_BUNDLE/Contents/Resources/app/"
cp -R "$ROOT_DIR/studio_ui" "$APP_BUNDLE/Contents/Resources/app/"
mkdir -p "$APP_BUNDLE/Contents/Resources/app/storyboards"
cp "$ROOT_DIR/storyboards/upgrade_showcase.yaml" "$APP_BUNDLE/Contents/Resources/app/storyboards/"

# 2. Generate high-res AppIcon.icns from docs/images/logo.svg
PY_BIN="${PYTHON_BIN:-}"
if [[ -z "$PY_BIN" ]]; then
  if [[ -x "$HOME/.local/share/tutorial-studio/venv-tts/bin/python" ]]; then
    PY_BIN="$HOME/.local/share/tutorial-studio/venv-tts/bin/python"
  else
    PY_BIN="$(command -v python3)"
  fi
fi

BASE_PNG="$DIST_DIR/icon_1024.png"
"$PY_BIN" - "$ROOT_DIR/docs/images/logo.svg" "$BASE_PNG" << 'PY'
import sys
from pathlib import Path
from playwright.sync_api import sync_playwright

svg_text = Path(sys.argv[1]).read_text(encoding="utf-8")
out_png = sys.argv[2]
html = f"""<!doctype html>
<html><head><meta charset="utf-8"/>
<style>
  html, body {{ margin: 0; padding: 0; width: 1024px; height: 1024px; background: transparent; overflow: hidden; display: flex; align-items: center; justify-content: center; }}
  svg {{ width: 920px; height: 920px; }}
</style></head><body>{svg_text}</body></html>"""

with sync_playwright() as p:
    b = p.chromium.launch(headless=True)
    page = b.new_page(viewport={"width": 1024, "height": 1024}, device_scale_factor=1)
    page.set_content(html, wait_until="load")
    page.screenshot(path=out_png, type="png", omit_background=True)
    b.close()
PY

for size in 16 32 128 256 512; do
  sips -z "$size" "$size" "$BASE_PNG" --out "$ICONSET_DIR/icon_${size}x${size}.png" >/dev/null
  double=$((size * 2))
  sips -z "$double" "$double" "$BASE_PNG" --out "$ICONSET_DIR/icon_${size}x${size}@2x.png" >/dev/null
done
iconutil -c icns "$ICONSET_DIR" -o "$APP_BUNDLE/Contents/Resources/AppIcon.icns"
rm -rf "$ICONSET_DIR" "$BASE_PNG"

# 3. Write Info.plist
cat > "$APP_BUNDLE/Contents/Info.plist" << EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>CFBundleExecutable</key>
  <string>TutorialStudio</string>
  <key>CFBundleIconFile</key>
  <string>AppIcon</string>
  <key>CFBundleIdentifier</key>
  <string>local.tutorialstudio.app</string>
  <key>CFBundleName</key>
  <string>${APP_NAME}</string>
  <key>CFBundleDisplayName</key>
  <string>${APP_NAME}</string>
  <key>CFBundleVersion</key>
  <string>${APP_VERSION}</string>
  <key>CFBundleShortVersionString</key>
  <string>${APP_VERSION}</string>
  <key>CFBundlePackageType</key>
  <string>APPL</string>
  <key>NSHighResolutionCapable</key>
  <true/>
  <key>LSMinimumSystemVersion</key>
  <string>13.0</string>
</dict>
</plist>
EOF

# 4. Write launcher executable
cat > "$APP_BUNDLE/Contents/MacOS/TutorialStudio" << 'EOF'
#!/usr/bin/env bash
set -euo pipefail

export PATH="/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:$HOME/.local/bin:$PATH"
CONTENTS_DIR="$(cd "$(dirname "$0")/.." && pwd)"
APP_SRC="$CONTENTS_DIR/Resources/app"
DATA_DIR="$HOME/Library/Application Support/Tutorial Studio"
LOG_FILE="$DATA_DIR/app.log"
URL="http://127.0.0.1:4190"
mkdir -p "$DATA_DIR"

resolve_python() {
  for candidate in \
    "$HOME/.local/share/tutorial-studio/venv-tts/bin/python" \
    "$DATA_DIR/venv/bin/python" \
    "$CONTENTS_DIR/Resources/venv/bin/python"; do
    if [[ -x "$candidate" ]]; then
      echo "$candidate"
      return 0
    fi
  done
  return 1
}

if ! PY_BIN="$(resolve_python)"; then
  osascript -e 'display notification "Setting up Python environment (first run)..." with title "Tutorial Studio"' >/dev/null 2>&1 || true
  SYS_PY="$(command -v python3 || true)"
  if [[ -z "$SYS_PY" ]]; then
    osascript -e 'display dialog "Python 3.11+ is required. Install Python 3 and FFmpeg, then relaunch Tutorial Studio." buttons {"OK"} default button 1 with icon stop with title "Tutorial Studio"' >/dev/null 2>&1 || true
    exit 1
  fi
  "$SYS_PY" -m venv "$DATA_DIR/venv" >>"$LOG_FILE" 2>&1
  "$DATA_DIR/venv/bin/pip" install --upgrade pip >>"$LOG_FILE" 2>&1
  "$DATA_DIR/venv/bin/pip" install -e "$APP_SRC" >>"$LOG_FILE" 2>&1
  "$DATA_DIR/venv/bin/playwright" install chromium >>"$LOG_FILE" 2>&1 || true
  PY_BIN="$DATA_DIR/venv/bin/python"
fi

if ! curl -sf "$URL/api/health" >/dev/null 2>&1; then
  nohup "$PY_BIN" "$APP_SRC/cli.py" ui --port 4190 --no-browser >>"$LOG_FILE" 2>&1 &
  for _ in $(seq 1 40); do
    if curl -sf "$URL/api/health" >/dev/null 2>&1; then
      break
    fi
    sleep 0.25
  done
fi

CHROME="/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
if [[ -x "$CHROME" ]]; then
  exec "$CHROME" --app="$URL"
else
  exec open "$URL"
fi
EOF
chmod +x "$APP_BUNDLE/Contents/MacOS/TutorialStudio"

# 5. Build drag-and-drop DMG installer
mkdir -p "$WORK_TMP"
cp -R "$APP_BUNDLE" "$WORK_TMP/"
ln -s /Applications "$WORK_TMP/Applications"
hdiutil create \
  -volname "$APP_NAME" \
  -srcfolder "$WORK_TMP" \
  -ov \
  -format UDZO \
  "$DMG_PATH" >/dev/null
rm -rf "$WORK_TMP"

echo "==> Done:"
echo "    App: $APP_BUNDLE"
echo "    DMG: $DMG_PATH"
