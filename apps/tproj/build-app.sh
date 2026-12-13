#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "$0")" && pwd -P)"
REPO_ROOT="$(cd "$ROOT_DIR/../.." && pwd -P)"
APP_NAME="tproj"
BUNDLE_ID="${BUNDLE_ID:-com.tproj.desktop}"
APP_VERSION="${APP_VERSION:-0.1.0}"
BUNDLE_VERSION="${BUNDLE_VERSION:-1}"
DIST_DIR="$ROOT_DIR/dist"
APP_DIR="$DIST_DIR/release-app/$APP_NAME.app"
CONTENTS_DIR="$APP_DIR/Contents"
MACOS_DIR="$CONTENTS_DIR/MacOS"
RES_DIR="$CONTENTS_DIR/Resources"
MODE="${1:---release}"
[[ "$MODE" == "--release" || "$MODE" == "--debug" ]] || { echo "usage: build-app.sh [--debug|--release]" >&2; exit 2; }
BIN_SRC=""
BIN_DST="$MACOS_DIR/$APP_NAME"
ICON_SRC="$ROOT_DIR/Resources/AppIcon.icns"
RUNTIME_SEED_NAME="tproj-runtime-seed.tar.gz"

mkdir -p "$DIST_DIR"

pushd "$ROOT_DIR" >/dev/null
# Keep the forkpty release; later upstream versions changed process launching.
# Reapply its narrow upstream clipboard fix after dependency resolution.
if [[ ! -f .build/checkouts/SwiftTerm/Sources/SwiftTerm/SelectionService.swift ]]; then
  swift package resolve
fi
python3 "$ROOT_DIR/patch-swiftterm-selection.py"
if [[ "$MODE" == "--debug" ]]; then
  swift build
  BIN_SRC="$(swift build --show-bin-path)/tproj"
else
  swift build -c release --arch arm64 --arch x86_64
  BIN_SRC="$(swift build -c release --arch arm64 --arch x86_64 --show-bin-path)/tproj"
fi
popd >/dev/null

rm -rf "$APP_DIR"
mkdir -p "$MACOS_DIR" "$RES_DIR"
cp "$BIN_SRC" "$BIN_DST"
chmod +x "$BIN_DST"

RUNTIME_TMP="$(mktemp -d /tmp/tproj-runtime-seed.XXXXXX)"
cleanup() {
  rm -rf "$RUNTIME_TMP"
}
trap cleanup EXIT

mkdir -p "$RUNTIME_TMP/tproj-runtime"
cp -R "$REPO_ROOT/bin" "$RUNTIME_TMP/tproj-runtime/bin"
cp -R "$REPO_ROOT/config" "$RUNTIME_TMP/tproj-runtime/config"
find "$RUNTIME_TMP/tproj-runtime" -name '.DS_Store' -delete
tar -C "$RUNTIME_TMP" -czf "$RES_DIR/$RUNTIME_SEED_NAME" "tproj-runtime"
python3 - "$REPO_ROOT" "$RES_DIR/tproj-runtime-critical.json" <<'PYMANIFEST'
import hashlib, json, sys
from pathlib import Path
root = Path(sys.argv[1])
Path(sys.argv[2]).write_text(json.dumps({"bin/"+name: hashlib.sha256((root/"bin"/name).read_bytes()).hexdigest()
    for name in ["tproj", "tproj-role-query", "tproj-remote-client", "tproj-remote-host", "tproj-respawn-guard", "tproj-kill-pane", "tproj-drop-column", "tproj-cli-update", "tproj-msg-check"]}, sort_keys=True))
PYMANIFEST

python3 "$ROOT_DIR/verify-runtime.py" "$APP_DIR"

if [[ -f "$ICON_SRC" ]]; then
  cp "$ICON_SRC" "$RES_DIR/AppIcon.icns"
fi

cat > "$CONTENTS_DIR/Info.plist" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>CFBundleDevelopmentRegion</key>
  <string>en</string>
  <key>CFBundleExecutable</key>
  <string>$APP_NAME</string>
  <key>CFBundleIdentifier</key>
  <string>$BUNDLE_ID</string>
  <key>CFBundleInfoDictionaryVersion</key>
  <string>6.0</string>
  <key>CFBundleIconFile</key>
  <string>AppIcon.icns</string>
  <key>CFBundleName</key>
  <string>$APP_NAME</string>
  <key>CFBundlePackageType</key>
  <string>APPL</string>
  <key>CFBundleShortVersionString</key>
  <string>$APP_VERSION</string>
  <key>CFBundleVersion</key>
  <string>$BUNDLE_VERSION</string>
  <key>LSMinimumSystemVersion</key>
  <string>13.0</string>
  <key>LSUIElement</key>
  <true/>
  <key>NSHighResolutionCapable</key>
  <true/>
</dict>
</plist>
PLIST

# ad-hoc sign to reduce launch friction on local machine
codesign --force --deep --sign - "$APP_DIR" >/dev/null 2>&1 || true

echo "Built app: $APP_DIR"
echo "Run: open '$APP_DIR'"
