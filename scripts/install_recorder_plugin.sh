#!/bin/bash
# Build, test and install the optional MacWall Recorder plugin (porting/macwall_recorder/), or remove it.
# It only watches and writes; removing it changes nothing else. Never launches the game, refuses while it runs.
#
#   scripts/install_recorder_plugin.sh             build, run its tests, snapshot the game folder, install
#   scripts/install_recorder_plugin.sh --verify    is the installed copy the built one, and did the last launch load it
#   scripts/install_recorder_plugin.sh --uninstall remove the plugin; recordings move to out/recorder-sessions/
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
GAME="${GAME_DIR:-/Users/Shared/Epic Games/Cyberpunk2077}"
BUILD="$ROOT/out/macwall-recorder-build"
DIR="$GAME/red4ext/plugins/macwall_recorder"
DYLIB="$DIR/macwall_recorder.dylib"

[[ -d "$GAME/red4ext/plugins" ]] || { echo "no RED4ext plugin folder in $GAME" >&2; exit 1; }
closed() { ! pgrep -x Cyberpunk2077 >/dev/null || { echo "close the game first" >&2; exit 2; }; }
snapshot() { python3 "$ROOT/tools/macwall_state.py" snapshot -m "$1" --tag "$2-$(date +%Y%m%d-%H%M%S)" --quiet || true; }

verify() {
  [[ -f "$DYLIB" ]] || { echo "not installed"; return 1; }
  codesign --verify "$DYLIB" || { echo "the signature is broken"; return 1; }
  [[ ! -f "$BUILD/macwall_recorder.dylib" ]] || cmp -s "$BUILD/macwall_recorder.dylib" "$DYLIB" ||
    { echo "installed, but not the copy in $BUILD"; return 1; }
  local log; log="$(ls -t "$GAME"/red4ext/logs/red4ext-*.log 2>/dev/null | head -1)"
  if [[ -n "$log" && "$log" -nt "$DYLIB" ]]; then
    grep -q 'MacWall Recorder (version.*has been loaded' "$log" ||
      { echo "installed, but the last launch did not load it"; return 1; }
    echo "ok: installed, and loaded in the last launch"
  else
    echo "ok: installed, not launched since"
  fi
}

case "${1:-}" in
  --verify) verify ;;
  --uninstall)
    closed
    [[ -d "$DIR" ]] || { echo "not installed"; exit 0; }
    snapshot "before removing MacWall Recorder" before-recorder-remove
    if [[ -d "$DIR/sessions" ]]; then
      mkdir -p "$ROOT/out/recorder-sessions"
      mv -n "$DIR"/sessions/session-*.log "$ROOT/out/recorder-sessions/" 2>/dev/null || true
      rmdir "$DIR/sessions" 2>/dev/null || true
    fi
    rm -f "$DYLIB"
    rmdir "$DIR" 2>/dev/null || echo "kept $DIR: it holds files this script did not write"
    echo "removed" ;;
  "")
    closed
    cmake -S "$ROOT/porting/macwall_recorder" -B "$BUILD" -G Ninja -DCMAKE_BUILD_TYPE=Release >/dev/null
    nice cmake --build "$BUILD" -j 6 >/dev/null
    "$BUILD/recorder_test" | tail -1
    codesign --force --sign - "$BUILD/macwall_recorder.dylib" 2>/dev/null
    snapshot "before installing MacWall Recorder" before-recorder-install
    mkdir -p "$DIR"
    # A fresh file, never a copy over the old one: overwriting a signed library in place gets the game killed.
    cp "$BUILD/macwall_recorder.dylib" "$DYLIB.new" && mv -f "$DYLIB.new" "$DYLIB"
    verify
    snapshot "MacWall Recorder installed" recorder-installed ;;
  *) sed -n 2,8p "$0"; exit 2 ;;
esac
