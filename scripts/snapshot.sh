#!/bin/bash
# Offline snapshot of the working GAME-SIDE state (loader, plugins, DB, config, cache).
# This is a local safety copy; it is deliberately NOT committed (third-party binaries
# and a CDPR/NightCity script cache).
#   ./scripts/snapshot.sh [output-dir]                       whole working state (default)
#   ./scripts/snapshot.sh [output-dir] --path P [--path P]   only those game-relative paths
#   ./scripts/snapshot.sh [output-dir] --paths-file F        only the paths listed in F
#
# A targeted snapshot ("paths mode") archives exactly the listed paths, game-relative, plus
# a SNAPSHOT_MANIFEST.txt recording what was requested, captured and missing. It lands in
# the same output dir with the same naming scheme and is only meant to make a small change
# (macwall_remove.py uses it for the destinations it is about to delete) cheap to undo.
# With no path flags the script behaves exactly as before: the fixed `items` list below.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
if [[ -z "${GAME:-}" ]]; then
  GAME="$( "$ROOT/scripts/detect_epic.sh" )" || {
    echo "cannot locate Cyberpunk 2077; set GAME=/path/to/Cyberpunk2077" >&2
    exit 1
  }
fi
OUT_DIR=""
paths_file=""
path_args=()

while [[ $# -gt 0 ]]; do
  case "$1" in
    --path) path_args+=("${2:?--path needs a value}"); shift 2 ;;
    --path=*) path_args+=("${1#*=}"); shift ;;
    --paths-file) paths_file="${2:?--paths-file needs a file}"; shift 2 ;;
    --paths-file=*) paths_file="${1#*=}"; shift ;;
    -h|--help) sed -n '2,13p' "${BASH_SOURCE[0]}"; exit 0 ;;
    -*) echo "snapshot: unknown flag: $1"; exit 2 ;;
    *) if [[ -n "$OUT_DIR" ]]; then
         echo "snapshot: unexpected argument: $1"; exit 2
       fi
       OUT_DIR="$1"; shift ;;
  esac
done

OUT="${OUT_DIR:-$ROOT/out/snapshots}"
stamp="$(date +%Y-%m-%d-%H%M%S)"
archive="$OUT/cp2077-epic-working-$stamp.tar.gz"

[[ -d "$GAME" ]] || { echo "Game not found: $GAME"; exit 1; }
mkdir -p "$OUT"

items=(
  "red4ext/RED4ext.dylib"
  "red4ext/bin/x64/cyberpunk2077_addresses.json"
  "red4ext/config.ini"
  "red4ext/plugins/TweakXL"
  "red4ext/plugins/ArchiveXL"
  "red4ext/plugins/Codeware"
  "red4ext/plugins/cyber_engine_tweaks"
  "red4ext/plugins/mod_settings"
  "red4ext/plugins/macwall_gateway"
  "red4ext/plugins/inkguard"
  "archive/Mac/mod"
  "r6/scripts"
  "r6/tweaks"
  "r6/cache/modded/final.redscripts"
  "r6/cache/inputContexts.xml"
  "r6/cache/inputUserMappings.xml"
  "engine/config/platform/mac/input_loader.ini"
  "r6/input"
  "launch_epic_test.sh"
  "launch_epic_modded.sh"
)

targeted=0
requested=()
if [[ -n "$paths_file" ]]; then
  [[ -f "$paths_file" ]] || { echo "snapshot: paths file not found: $paths_file"; exit 2; }
  targeted=1
  while IFS= read -r line || [[ -n "$line" ]]; do
    line="${line%$'\r'}"
    [[ -z "$line" || "$line" == \#* ]] && continue
    requested+=("$line")
  done < "$paths_file"
fi
if [[ ${#path_args[@]} -gt 0 ]]; then
  targeted=1
  requested+=("${path_args[@]}")
fi

present=()
missing=()
(( targeted )) && [[ ${#requested[@]} -eq 0 ]] && { echo "snapshot: no paths given"; exit 2; }

if (( targeted )); then
  for p in "${requested[@]}"; do
    # game-relative only: never an absolute path, never a `..` escape
    case "$p" in
      ""|/*|*..*|*\\*|*:*) echo "snapshot: refused unsafe path: $p"; exit 1 ;;
    esac
    if [[ -e "$GAME/$p" ]]; then present+=("$p"); else missing+=("$p"); fi
  done
else
  for i in "${items[@]}"; do [[ -e "$GAME/$i" ]] && present+=("$i"); done
fi

if (( targeted )); then
  manifest_dir="$(mktemp -d)"
  trap 'rm -rf "$manifest_dir"' EXIT
  {
    echo "# snapshot manifest (targeted)"
    echo "stamp: $stamp"
    echo "game: $GAME"
    echo "requested: ${#requested[@]}"
    for p in "${requested[@]}"; do echo "requested-path: $p"; done
    echo "captured: ${#present[@]}"
    if [[ ${#present[@]} -gt 0 ]]; then
      for p in "${present[@]}"; do echo "captured-path: $p"; done
    fi
    echo "missing: ${#missing[@]}"
    if [[ ${#missing[@]} -gt 0 ]]; then
      for p in "${missing[@]}"; do echo "missing-path: $p"; done
    fi
  } > "$manifest_dir/SNAPSHOT_MANIFEST.txt"
  # (bash 3.2 + set -u: never expand an empty array)
  if [[ ${#present[@]} -gt 0 ]]; then
    tar -czf "$archive" -C "$GAME" "${present[@]}" -C "$manifest_dir" SNAPSHOT_MANIFEST.txt
  else
    tar -czf "$archive" -C "$manifest_dir" SNAPSHOT_MANIFEST.txt
  fi
else
  tar -czf "$archive" -C "$GAME" "${present[@]}"
fi

echo "snapshot: $archive"
if (( targeted )); then
  echo "scope: targeted (${#present[@]} captured, ${#missing[@]} missing)"
fi
echo "contents:"
tar -tzf "$archive" | head -20
