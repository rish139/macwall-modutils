#!/bin/bash
# Install the working Epic-2.5 DB and config into the game, backing up what is replaced.
#   ./scripts/restore.sh ["/path/to/Cyberpunk 2077"]
#   ./scripts/restore.sh --snapshot <tar.gz> ["/path/to/Cyberpunk 2077"]
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

if [[ "${1:-}" == "--snapshot" ]]; then
  SNAP="${2:-}"
  GAME="${3:-${GAME:-}}"
  if [[ -z "$GAME" ]]; then
    GAME="$( "$ROOT/scripts/detect_epic.sh" )" || {
      echo "cannot locate Cyberpunk 2077; set GAME=/path/to/Cyberpunk2077" >&2
      exit 1
    }
  fi
  [[ -f "$SNAP" ]] || { echo "snapshot not found: $SNAP"; exit 1; }
  [[ -d "$GAME" ]] || { echo "Game not found at: $GAME"; exit 1; }
  stamp="$(date +%Y-%m-%d-%H%M%S)"
  backup="$GAME/_modkit_backup/snapshot-$stamp"
  for item in \
    red4ext/plugins \
    red4ext/config.ini \
    red4ext/bin/x64/cyberpunk2077_addresses.json \
    archive/Mac/mod \
    r6/scripts \
    r6/tweaks \
    r6/cache/modded \
    r6/input \
    engine/config/platform/mac; do
    if [[ -e "$GAME/$item" ]]; then
      mkdir -p "$backup/$(dirname "$item")"
      cp -pR "$GAME/$item" "$backup/$item"
    fi
  done
  tar -xzf "$SNAP" -C "$GAME"
  echo "restored snapshot: $SNAP"
  echo "backup of replaced items: $backup"
  exit 0
fi

GAME="${1:-${GAME:-}}"
if [[ -z "$GAME" ]]; then
  GAME="$( "$ROOT/scripts/detect_epic.sh" )" || {
    echo "cannot locate Cyberpunk 2077; set GAME=/path/to/Cyberpunk2077" >&2
    exit 1
  }
fi
BIN="$GAME/Cyberpunk2077.app/Contents/MacOS/Cyberpunk2077"
DB="$GAME/red4ext/bin/x64/cyberpunk2077_addresses.json"
CFG="$GAME/red4ext/config.ini"

[[ -f "$BIN" ]] || { echo "Game not found at: $GAME"; exit 1; }
[[ -f "$ROOT/data/epic25_db.json" ]] || { echo "Missing data/epic25_db.json"; exit 1; }

stamp="$(date +%Y-%m-%d-%H%M%S)"
backup="$GAME/_modkit_backup/epic-handoff-$stamp"
mkdir -p "$backup/red4ext/bin/x64"
[[ -f "$DB" ]] && cp -p "$DB" "$backup/red4ext/bin/x64/"
[[ -f "$CFG" ]] && cp -p "$CFG" "$backup/red4ext/"
echo "Backed up replaced files to $backup"

install -m 644 "$ROOT/data/epic25_db.json" "$DB"
install -m 644 "$ROOT/config/config.ini" "$CFG"
install -m 755 "$ROOT/config/launch_epic_test.sh" "$GAME/launch_epic_test.sh"

echo "Installed Epic 2.5 DB and config (Codeware ignored)."
echo "Launch: \"$GAME/launch_epic_test.sh\""
"$ROOT/scripts/verify.sh" "$GAME" || true
