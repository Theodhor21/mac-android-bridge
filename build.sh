#!/usr/bin/env bash
# Builds "Mac Android Bridge.app" (opens the picker) from launcher.applescript + bridge.py.
#   ./build.sh             build it in this folder
#   ./build.sh --install   build it and copy it to /Applications
set -euo pipefail
cd "$(dirname "$0")"

APP="Mac Android Bridge.app"
rm -rf "$APP"
osacompile -o "$APP" launcher.applescript
cp bridge.py "$APP/Contents/Resources/bridge.py"
# show the real name (not "applet") in macOS permission prompts and menus
PL="$APP/Contents/Info.plist"
/usr/libexec/PlistBuddy -c "Set :CFBundleName Mac Android Bridge" "$PL"
/usr/libexec/PlistBuddy -c "Add :CFBundleDisplayName string Mac Android Bridge" "$PL" 2>/dev/null || /usr/libexec/PlistBuddy -c "Set :CFBundleDisplayName Mac Android Bridge" "$PL"
codesign --force --deep -s - "$APP" >/dev/null 2>&1 || true   # ad-hoc signature for the local build
echo "Built: $PWD/$APP"

if [[ "${1:-}" == "--install" ]]; then
  rm -rf "/Applications/$APP"
  cp -R "$APP" /Applications/
  echo "Installed: /Applications/$APP"
fi
