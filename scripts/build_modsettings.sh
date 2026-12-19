#!/bin/bash
# Clean, reproducible Mod Settings build from tracked sources.
#   scripts/build_modsettings.sh [work-src-dir] [build-dir]
# Reconstructs an upstream tree, overlays porting/modsettings (the tracked macOS
# port), builds, signs, and runs the authoritative static link gate.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SRC="$ROOT/upstream/mod_settings-src"
PORT="$ROOT/porting/modsettings"
WORK="${1:-$ROOT/out/modsettings-clean-src}"
BUILD="${2:-$ROOT/out/modsettings-clean-build}"

[[ -d "$SRC" ]] || { echo "missing upstream tree: $SRC" >&2; exit 1; }
[[ -d "$PORT/macos" ]] || { echo "missing tracked port: $PORT" >&2; exit 1; }

rm -rf "$WORK" "$BUILD"
mkdir -p "$WORK"

rsync -a --exclude '.git' --exclude 'build*' "$SRC/" "$WORK/"
rsync -a "$PORT/macos/" "$WORK/macos/"
rsync -a "$PORT/src/" "$WORK/src/"
rsync -a "$PORT/deps/" "$WORK/deps/"
rsync -a "$PORT/include/" "$WORK/include/"

cmake -S "$WORK/macos" -B "$BUILD" -G Ninja -DCMAKE_BUILD_TYPE=Release
cmake --build "$BUILD"

DY="$BUILD/mod_settings.dylib"
codesign --force --sign - "$DY"
file "$DY"
codesign --verify --verbose=2 "$DY"

python3 "$ROOT/tools/plugin_loadcheck.py" --dylib "$DY"
