#!/bin/bash
# Detect the Epic Games Store Cyberpunk 2077 install (read-only).
# Prints the absolute game dir on ONE line; exits 1 with a clear message if not found.
#   ./scripts/detect_epic.sh ["/path/to/Cyberpunk2077"]
# Detection scans Epic .item manifests for MandatoryAppFolderName == "Cyberpunk2077"
# (launcher Data/Manifests plus Epic .egstore dirs), then validates that
# Cyberpunk2077.app/Contents/MacOS/Cyberpunk2077 actually exists. The optional
# path arg overrides detection. Never launches the game; never writes anything.
set -u

DEFAULT_GAME="/Users/Shared/Epic Games/Cyberpunk2077"
MANIFEST_DIRS=(
  "$HOME/Library/Application Support/Epic/EpicGamesLauncher/Data/Manifests"
  "/Users/Shared/Epic Games/.egstore"
  "/Users/Shared/Epic Games/Cyberpunk2077/.egstore"
)

# Explicit override wins; still validate that it is a real CP2077 install.
if [[ $# -ge 1 && -n "${1:-}" ]]; then
  override="$1"
  if [[ -f "$override/Cyberpunk2077.app/Contents/MacOS/Cyberpunk2077" ]]; then
    ( cd "$override" && pwd )
    exit 0
  fi
  echo "detect_epic: override is not a valid CP2077 install: $override" >&2
  echo "detect_epic: expected $override/Cyberpunk2077.app/Contents/MacOS/Cyberpunk2077" >&2
  exit 1
fi

shopt -s nullglob
found=""
for d in "${MANIFEST_DIRS[@]}"; do
  [[ -d "$d" ]] || continue
  for item in "$d"/*.item; do
    [[ -f "$item" ]] || continue
    loc="$(python3 - "$item" <<'PY'
import json, sys
try:
    m = json.load(open(sys.argv[1]))
except Exception:
    sys.exit(0)
if m.get("MandatoryAppFolderName") == "Cyberpunk2077":
    print(m.get("InstallLocation", ""))
PY
)"
    [[ -n "$loc" ]] || continue
    if [[ -f "$loc/Cyberpunk2077.app/Contents/MacOS/Cyberpunk2077" ]]; then
      found="$loc"
      break
    fi
  done
  [[ -n "$found" ]] && break
done
shopt -u nullglob

# Last resort: the standard Epic Games Store install location on macOS.
if [[ -z "$found" && -f "$DEFAULT_GAME/Cyberpunk2077.app/Contents/MacOS/Cyberpunk2077" ]]; then
  found="$DEFAULT_GAME"
fi

if [[ -z "$found" ]]; then
  echo "detect_epic: Epic CP2077 install not found." >&2
  echo "detect_epic: no .item manifest with MandatoryAppFolderName == \"Cyberpunk2077\" and a valid Cyberpunk2077.app/Contents/MacOS/Cyberpunk2077." >&2
  echo "detect_epic: pass an explicit path as an override, e.g. ./scripts/detect_epic.sh \"/Users/Shared/Epic Games/Cyberpunk2077\"." >&2
  exit 1
fi

( cd "$found" && pwd )
