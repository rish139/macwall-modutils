#!/bin/bash
# Oracle launcher: vanilla blob (no -scriptsBlobPath, no cache writes), RED4ext + FridaGadget injected.
# Place in the game dir like launch_epic_test.sh. Opt-ins: ORACLE_OVERLAY=1 ORACLE_ALLOW_UNVERIFIED=1 ORACLE_DUMP_RTTI=1
# 45s watchdog example:
#   ( sleep 45; pkill -f "Cyberpunk2077.app/Contents/MacOS/Cyberpunk2077" ) &
#   bash launch_epic_oracle.sh
set -u
GAME_DIR="${GAME_DIR:-$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)}"
BIN="$GAME_DIR/Cyberpunk2077.app/Contents/MacOS/Cyberpunk2077"
export DYLD_INSERT_LIBRARIES="$GAME_DIR/red4ext/RED4ext.dylib:$GAME_DIR/red4ext/FridaGadget.dylib"
export DYLD_FORCE_FLAT_NAMESPACE=1
if [ "${ORACLE_OVERLAY:-0}" = "1" ]; then
  export DYLD_INSERT_LIBRARIES="$DYLD_INSERT_LIBRARIES:$GAME_DIR/red4ext/libcyberconsole_overlay.dylib"
fi
if [ "${ORACLE_ALLOW_UNVERIFIED:-0}" = "1" ]; then
  export RED4EXT_ALLOW_UNVERIFIED_ADDRESSES=1
fi
if [ "${ORACLE_DUMP_RTTI:-0}" = "1" ]; then
  export RED4EXT_DUMP_RTTI=1
fi
cd "$GAME_DIR"
echo "launching $BIN with $DYLD_INSERT_LIBRARIES"
exec "$BIN" "$@"
