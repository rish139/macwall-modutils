#!/bin/bash
set -u
GAME_DIR="${GAME_DIR:-$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)}"
BIN="$GAME_DIR/Cyberpunk2077.app/Contents/MacOS/Cyberpunk2077"
MODDED="$GAME_DIR/r6/cache/modded/final.redscripts"
export DYLD_INSERT_LIBRARIES="$GAME_DIR/red4ext/RED4ext.dylib"
export DYLD_FORCE_FLAT_NAMESPACE=1
export REDSCRIPT_NO_POPUP=1
cd "$GAME_DIR"
echo "launching with scripts blob $MODDED"
exec "$BIN" "-scriptsBlobPath=$MODDED" "$@"
