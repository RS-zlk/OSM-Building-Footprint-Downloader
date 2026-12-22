#!/usr/bin/env bash
# Build OSM Building Downloader.app (sharing frameworks between GUI and CLI) and package it into a macOS .dmg.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
PYTHON="${PYTHON:-python3}"
ARCH="$(uname -m)"
DIST_ROOT="${DIST_ROOT:-$ROOT/build/macos}"
WORK_ROOT="${WORK_ROOT:-$ROOT/build/pyinstaller-macos}"
OUT_DIR="${OUT_DIR:-$ROOT/build/release}"
DMG_NAME="${DMG_NAME:-OSM-Building-Downloader-macOS-${ARCH}.dmg}"
APP_NAME="OSM Building Downloader.app"

cd "$ROOT"
rm -rf "$DIST_ROOT" "$WORK_ROOT"
mkdir -p "$DIST_ROOT" "$WORK_ROOT" "$OUT_DIR"

echo "==> Building $APP_NAME (GUI + shared CLI)..."
"$PYTHON" -m PyInstaller packaging/osm_buildings_gui.spec \
  --noconfirm \
  --distpath "$DIST_ROOT/gui" \
  --workpath "$WORK_ROOT/gui"

APP_PATH="$DIST_ROOT/gui/$APP_NAME"
CLI_BUILT="$WORK_ROOT/gui/osm_buildings_gui/osm-buildings-cli"
CLI_BIN="$APP_PATH/Contents/MacOS/osm-buildings-cli"

if [[ ! -d "$APP_PATH" ]]; then
  echo "Expected app bundle not found: $APP_PATH" >&2
  exit 1
fi
if [[ ! -f "$CLI_BUILT" ]]; then
  echo "Expected compiled CLI binary not found: $CLI_BUILT" >&2
  exit 1
fi

echo "==> Embedding shared-framework osm-buildings-cli into $APP_NAME..."
cp "$CLI_BUILT" "$CLI_BIN"
chmod +x "$CLI_BIN"

if command -v codesign >/dev/null 2>&1; then
  echo "==> Ad-hoc signing $APP_NAME..."
  codesign --force --deep --sign - "$APP_PATH"
fi

STAGE_DIR="$DIST_ROOT/dmg-stage"
rm -rf "$STAGE_DIR"
mkdir -p "$STAGE_DIR"
cp -R "$APP_PATH" "$STAGE_DIR/$APP_NAME"
ln -s /Applications "$STAGE_DIR/Applications"

DMG_PATH="$OUT_DIR/$DMG_NAME"
rm -f "$DMG_PATH"

echo "==> Creating $DMG_PATH..."
hdiutil create \
  -volname "OSM Building Downloader" \
  -srcfolder "$STAGE_DIR" \
  -ov \
  -format ULMO \
  "$DMG_PATH"

echo "==> Done: $DMG_PATH"
ls -lh "$DMG_PATH"
