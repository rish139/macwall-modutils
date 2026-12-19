#!/bin/bash
# One-boot RTTI/native-function oracle launcher (Epic 2.5 CP2077).
# Reads the game dir and writes only /tmp/cp2077-rtti-gadget + repo out/.
#
# Usage:
#   bash config/launch_epic_rtti_oracle.sh [--watchdog N]   # default N=100s
#   GAME_DIR="/path/to/Cyberpunk2077" bash config/launch_epic_rtti_oracle.sh
#
# 100s watchdog wrapper (also installed by default; --watchdog 0 disables):
#   ( sleep 100; pkill -f "Cyberpunk2077.app/Contents/MacOS/Cyberpunk2077" ) &
set -u

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
GAME_DIR="${GAME_DIR:-/Users/Shared/Epic Games/Cyberpunk2077}"
SCRATCH_DIR="/tmp/cp2077-rtti-gadget"
OUT_DIR="$REPO_DIR/out"
OUT_JSONL="$OUT_DIR/rtti_walk.jsonl"
BOOT_LOG="$OUT_DIR/rtti_walk_boot.log"
BIN="$GAME_DIR/Cyberpunk2077.app/Contents/MacOS/Cyberpunk2077"
GADGET_SRC="$GAME_DIR/red4ext/FridaGadget.dylib"
GADGET_DST="$SCRATCH_DIR/FridaGadget.dylib"
GADGET_CONFIG="$SCRATCH_DIR/FridaGadget.config"
ORACLE_JS="$REPO_DIR/tools/oracle_rtti_walk.js"
RENDERED_JS="$SCRATCH_DIR/oracle_rtti_walk.js"

WATCHDOG=100
while [ "$#" -gt 0 ]; do
  case "$1" in
    --watchdog)
      if [ "$#" -ge 2 ]; then WATCHDOG="$2"; shift 2; else WATCHDOG=100; shift; fi
      ;;
    --watchdog=*)
      WATCHDOG="${1#*=}"; shift
      ;;
    --)
      shift; break
      ;;
    *)
      break
      ;;
  esac
done
case "$WATCHDOG" in
  ''|*[!0-9]*) WATCHDOG=100 ;;
esac

if [ ! -d "$GAME_DIR" ]; then
  echo "error: GAME_DIR not found: $GAME_DIR" >&2
  exit 1
fi
if [ ! -x "$BIN" ]; then
  echo "error: game binary not executable: $BIN" >&2
  exit 1
fi
if [ ! -f "$GADGET_SRC" ]; then
  echo "error: FridaGadget not found: $GADGET_SRC" >&2
  exit 1
fi
if [ ! -f "$ORACLE_JS" ]; then
  echo "error: oracle script not found: $ORACLE_JS" >&2
  exit 1
fi

mkdir -p "$SCRATCH_DIR" "$OUT_DIR"
sed "s|__MACWALL_REPO__|$REPO_DIR|g" "$ORACLE_JS" > "$RENDERED_JS" || {
  echo "error: cannot render oracle script: $RENDERED_JS" >&2
  exit 1
}
cp -f "$GADGET_SRC" "$GADGET_DST"
printf '{"interaction":{"type":"script","path":"%s","on_load":"resume"}}\n' "$RENDERED_JS" > "$GADGET_CONFIG"
: > "$OUT_JSONL"

export DYLD_INSERT_LIBRARIES="$GAME_DIR/red4ext/RED4ext.dylib:$GADGET_DST"
export DYLD_FORCE_FLAT_NAMESPACE=1
export RED4EXT_DUMP_RTTI=1
export RED4EXT_BACKGROUND=1

cd "$GAME_DIR" || exit 1

if [ "$WATCHDOG" -gt 0 ] 2>/dev/null; then
  ( sleep "$WATCHDOG"; pkill -f "Cyberpunk2077.app/Contents/MacOS/Cyberpunk2077" ) &
fi

exec "$BIN" -skipStartScreen "$@" > "$BOOT_LOG" 2>&1
