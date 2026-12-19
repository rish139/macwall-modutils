#!/bin/bash
# Read-only status check for the Epic-2.5 port.
#   ./scripts/verify.sh ["/path/to/Cyberpunk 2077"]
set -u

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
GAME="${1:-${GAME:-}}"
if [[ -z "$GAME" ]]; then
  GAME="$( "$ROOT/scripts/detect_epic.sh" )" || {
    echo "cannot locate Cyberpunk 2077; set GAME=/path/to/Cyberpunk2077" >&2
    exit 1
  }
fi
BIN="$GAME/Cyberpunk2077.app/Contents/MacOS/Cyberpunk2077"
DB="$GAME/red4ext/bin/x64/cyberpunk2077_addresses.json"

echo "game: $GAME"
echo -n "binary UUID: "; dwarfdump --uuid "$BIN" 2>/dev/null | awk '{print $2}' || echo "?"
python3 - "$DB" "$ROOT/data/anchors.json" <<'EOF'
import json, sys
db = json.load(open(sys.argv[1]))
a = json.load(open(sys.argv[2]))
print(f"db: uuid={db.get('uuid')} game_version={db.get('game_version')} entries={len(db['Addresses'])} verified={sum(1 for e in db['Addresses'] if e.get('verified'))}")
print(f"anchors.json: {len(a)}")
EOF
echo "--- installed frameworks (expected 8; codesign must be valid) ---"
EXPECTED=(TweakXL ArchiveXL Codeware cyber_engine_tweaks mod_settings macwall_gateway RedData RedFileSystem)
missing=0
for p in "${EXPECTED[@]}"; do
  dylib=$(ls "$GAME/red4ext/plugins/$p"/*.dylib 2>/dev/null | head -1)
  if [[ -z "$dylib" ]]; then
    echo "$p: MISSING  (fix: install the $p framework into $GAME/red4ext/plugins/$p)"
    missing=1
    continue
  fi
  printf "%s: " "$p"
  if codesign --verify "$dylib" >/dev/null 2>&1; then
    printf "codesign=OK "
  else
    printf 'codesign=BAD  (fix: codesign --force --sign - "%s")\n' "$dylib"
    missing=1
    continue
  fi
  case "$p" in
    TweakXL|ArchiveXL|Codeware)
      "$GAME/red4ext/bin/red4ext_plugin_check" "$DB" "$dylib" 2>&1 | head -1 ;;
    *)
      echo "present" ;;
  esac
done
echo "--- modded script cache ---"
MODDED="$GAME/r6/cache/modded/final.redscripts"
if [[ -f "$MODDED" ]]; then
  echo "r6/cache/modded/final.redscripts: present"
else
  echo "r6/cache/modded/final.redscripts: MISSING (needed by the modded launch; fix: tools/macwall_admit.py --apply <id> for an scc: true mod)"
  missing=1
fi
echo "--- legacy plugin paths (must be absent) ---"
if [[ -e "$GAME/red4ext/plugins/inkguard" ]]; then
  echo "inkguard: PRESENT (legacy; fix: rm -rf \"$GAME/red4ext/plugins/inkguard\" so only MacWall Gateway hooks the helper)"
else
  echo "inkguard: absent"
fi
echo "--- config ---"
grep -E "^ignored|^core_hooks" "$GAME/red4ext/config.ini" 2>/dev/null
echo "--- latest loader log ---"
f=$(ls -t "$GAME"/red4ext/logs/red4ext-*.log 2>/dev/null | head -1)
[[ -n "$f" ]] && { echo "$f"; tail -5 "$f"; } || echo "no log yet"
exit "$missing"
