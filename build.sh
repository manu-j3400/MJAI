#!/usr/bin/env bash
set -e

cd "$(dirname "$0")"
WORKSPACE="$(pwd)"

echo "Building UnamOS..."

.venv/bin/pyinstaller --windowed \
  --collect-all rumps \
  --collect-all pynput \
  --collect-all whisper \
  --collect-all AVFoundation \
  --collect-all fastapi \
  --collect-all uvicorn \
  --collect-all httpx \
  --collect-all WebKit \
  --add-data "engine:engine" \
  --add-data "dashboard:dashboard" \
  --add-data "workflows:workflows" \
  --name UnamOS \
  --noconfirm \
  menubar.py

PLIST="dist/UnamOS.app/Contents/Info.plist"

/usr/libexec/PlistBuddy -c "Add    :NSMicrophoneUsageDescription string 'UnamOS uses the microphone for voice commands.'"    "$PLIST" 2>/dev/null || \
/usr/libexec/PlistBuddy -c "Set    :NSMicrophoneUsageDescription 'UnamOS uses the microphone for voice commands.'"          "$PLIST"

/usr/libexec/PlistBuddy -c "Add    :NSAccessibilityUsageDescription string 'UnamOS needs Accessibility for the global hotkey.'" "$PLIST" 2>/dev/null || \
/usr/libexec/PlistBuddy -c "Set    :NSAccessibilityUsageDescription 'UnamOS needs Accessibility for the global hotkey.'"        "$PLIST"

/usr/libexec/PlistBuddy -c "Add    :NSAppleEventsUsageDescription string 'UnamOS controls apps via Apple Events.'" "$PLIST" 2>/dev/null || \
/usr/libexec/PlistBuddy -c "Set    :NSAppleEventsUsageDescription 'UnamOS controls apps via Apple Events.'"        "$PLIST"

/usr/libexec/PlistBuddy -c "Set    :CFBundleIdentifier com.unamosvos.app"    "$PLIST"
/usr/libexec/PlistBuddy -c "Add    :CFBundleName string UnamOS"               "$PLIST" 2>/dev/null || true
/usr/libexec/PlistBuddy -c "Add    :CFBundleDisplayName string UnamOS"        "$PLIST" 2>/dev/null || true

# No Dock icon — pure background agent with menubar presence only
/usr/libexec/PlistBuddy -c "Add    :LSUIElement bool true"  "$PLIST" 2>/dev/null || \
/usr/libexec/PlistBuddy -c "Set    :LSUIElement true"        "$PLIST"

# Sign with the stable "UnamOS Dev Signing" identity so TCC grants
# (Accessibility, mic, Full Disk Access) survive rebuilds. Falls back to
# ad-hoc if the identity is missing (grants will reset in that case).
if security find-identity -v -p codesigning 2>/dev/null | grep -q "UnamOS Dev Signing"; then
    codesign --force --deep --sign "UnamOS Dev Signing" --entitlements entitlements.plist dist/UnamOS.app
else
    echo "WARNING: 'UnamOS Dev Signing' identity not found — ad-hoc signing (TCC grants will reset)"
    codesign --force --deep --sign - --entitlements entitlements.plist dist/UnamOS.app
fi

echo "Built: dist/UnamOS.app"

# ── Deploy ────────────────────────────────────────────────────────────────────

# Stop any running instance cleanly — SIGTERM lets rumps remove its NSStatusItem
# before exiting, avoiding ghost menubar icons. Unload the LaunchAgent first so
# it doesn't respawn the process during the shutdown window.
launchctl unload "$HOME/Library/LaunchAgents/com.mjai.startup.plist" 2>/dev/null || true

# Kill by lock-file PID (most reliable for compiled app)
_LOCK="$HOME/.mjai/.lock"
if [ -f "$_LOCK" ]; then
    _PID=$(cat "$_LOCK" 2>/dev/null)
    if [ -n "$_PID" ] && kill -0 "$_PID" 2>/dev/null; then
        kill -TERM "$_PID" 2>/dev/null || true
        for _i in 1 2 3 4 5; do
            kill -0 "$_PID" 2>/dev/null || break
            sleep 1
        done
        kill -0 "$_PID" 2>/dev/null && kill -9 "$_PID" 2>/dev/null || true
    fi
fi
# Kill compiled binary by name (catches instances not tracked by lock file)
pkill -TERM -f "UnamOS.app/Contents/MacOS/UnamOS" 2>/dev/null || true
# Catch any dev-mode instance
pkill -TERM -f "menubar.py" 2>/dev/null || true

# Wait for port 7700 to be free before deploying
echo "Waiting for port 7700 to clear..."
for _i in $(seq 1 10); do
    lsof -i :7700 -t 2>/dev/null | xargs kill -9 2>/dev/null || true
    lsof -i :7700 2>/dev/null | grep -q LISTEN || break
    sleep 1
done

# Install fresh bundle
rm -rf /Applications/UnamOS.app
ditto dist/UnamOS.app /Applications/UnamOS.app

# Update LaunchAgent to point at the installed bundle
LAUNCH_PLIST="$HOME/Library/LaunchAgents/com.mjai.startup.plist"
/usr/libexec/PlistBuddy -c "Set :ProgramArguments:0 /Applications/UnamOS.app/Contents/MacOS/UnamOS" "$LAUNCH_PLIST" 2>/dev/null || true
/usr/libexec/PlistBuddy -c "Delete :ProgramArguments:1" "$LAUNCH_PLIST" 2>/dev/null || true
/usr/libexec/PlistBuddy -c "Delete :WorkingDirectory" "$LAUNCH_PLIST" 2>/dev/null || true

rm -f "$HOME/.mjai/.pid"
launchctl load "$LAUNCH_PLIST" 2>/dev/null || true
launchctl start com.mjai.startup 2>/dev/null || true

echo "Deployed: /Applications/UnamOS.app — UnamOS is running."
echo ""
echo "To switch back to dev mode after changes:"
echo "  launchctl stop com.mjai.startup"
echo "  NUMBA_DISABLE_JIT=1 .venv/bin/python menubar.py"
