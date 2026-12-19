#!/bin/bash
set -u
GAME_DIR="${GAME_DIR:-$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)}"
BIN="$GAME_DIR/Cyberpunk2077.app/Contents/MacOS/Cyberpunk2077"
export DYLD_INSERT_LIBRARIES="$GAME_DIR/red4ext/RED4ext.dylib"
export DYLD_FORCE_FLAT_NAMESPACE=1
cd "$GAME_DIR"
echo "launching $BIN with $DYLD_INSERT_LIBRARIES"
exec "$BIN" "$@"
