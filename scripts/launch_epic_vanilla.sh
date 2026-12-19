#!/bin/bash
# Launch the Epic Games Store (vanilla) Cyberpunk 2077. No mod injection, no Steam checks.
#
# Usage:
#   ./scripts/launch_epic_vanilla.sh             # ask Epic Launcher to start the game (vanilla URL)
#   ./scripts/launch_epic_vanilla.sh --direct    # exec local binary directly, pure unmodded
#   GAME_DIR="/path/to/Cyberpunk2077" ./scripts/launch_epic_vanilla.sh --direct
#
# Default mode does NOT exec the binary: it hands off to the Epic Games Launcher via
#   com.epicgames.launcher://apps/Ginger?action=launch&silent=true
# (Ginger, CatalogItemId 5beededaad9743df90e8f07d92df153f). This is the store vanilla
# launch: no DYLD_INSERT_LIBRARIES, no -scriptsBlobPath, no cache writes.
#
# --direct instead execs the local binary found by scripts/detect_epic.sh with NO
# DYLD_INSERT_LIBRARIES (and no other DYLD_* injection): a completely unmodded launch.
# Pass an explicit game path or set GAME_DIR to override detection.
set -u

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
LAUNCH_URL="com.epicgames.launcher://apps/Ginger?action=launch&silent=true"

usage() {
  printf '%s\n' \
    "Usage: $0 [--direct] [\"/path/to/Cyberpunk2077\"]" \
    "  (no args) open com.epicgames.launcher://apps/Ginger?action=launch&silent=true" \
    "  --direct  exec the local binary with NO DYLD_INSERT_LIBRARIES (pure unmodded)" \
    "  GAME_DIR  env override for the game dir (used by --direct)" \
    "  -h/--help this help"
}

DIRECT=0
OVERRIDE="${GAME_DIR:-}"
for a in "$@"; do
  case "$a" in
    --direct) DIRECT=1 ;;
    -h|--help) usage; exit 0 ;;
    *) OVERRIDE="$a" ;;
  esac
done

if [[ "$DIRECT" -eq 1 ]]; then
  if [[ -n "$OVERRIDE" ]]; then
    GAME="$( "$ROOT/scripts/detect_epic.sh" "$OVERRIDE" )"
  else
    GAME="$( "$ROOT/scripts/detect_epic.sh" )"
  fi
  BIN="$GAME/Cyberpunk2077.app/Contents/MacOS/Cyberpunk2077"
  # Pure unmodded: guarantee no dylib injection reaches the game.
  unset DYLD_INSERT_LIBRARIES DYLD_FORCE_FLAT_NAMESPACE DYLD_LIBRARY_PATH DYLD_FRAMEWORK_PATH
  cd "$GAME"
  echo "launching (direct, unmodded): $BIN"
  exec "$BIN"
fi

echo "launching Epic vanilla via store URL: $LAUNCH_URL"
open "$LAUNCH_URL"
