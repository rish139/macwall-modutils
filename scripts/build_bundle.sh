#!/bin/bash
# Build the framework release bundle (macwall-frameworks-epic25-<version>.zip) from the framework
# stack installed in the Epic 2.5.0 game folder — the exact binaries that were verified in game.
#
# Usage:
#   ./scripts/build_bundle.sh <version> ["/path/to/Cyberpunk2077"]     e.g. v0.2.0
#   ./scripts/build_bundle.sh --force <version>                        overwrite an existing zip
#
# Output: out/macwall-frameworks-epic25-<version>.zip with one wrapper folder
# frameworks-epic25-<version>/ holding README.txt, SHA256SUMS and red4ext/ (RED4ext.dylib, the
# address database and the eight framework plugin folders). scripts/install_frameworks.sh checks
# SHA256SUMS before installing.
#
# Never shipped: logs, *.pre-* and *.bak backups, _modkit_backup/, .DS_Store, per-user state
# (Codeware/Persistent/, cyber_engine_tweaks/mods/) and user configs (mod_settings/user.ini*;
# CET config.json, bindings.json, layout.ini, persistent.json, imgui.ini). Reads the game folder
# only; writes only under out/.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
EXPECTED_VERSION="5814786"
PLUGINS=( TweakXL ArchiveXL Codeware cyber_engine_tweaks mod_settings macwall_gateway RedData RedFileSystem )

die() { echo "build_bundle: $*" >&2; exit 1; }

FORCE=0
if [[ "${1:-}" == "--force" ]]; then FORCE=1; shift; fi
VERSION="${1:-}"
[[ "$VERSION" =~ ^v[0-9]+\.[0-9]+\.[0-9]+$ ]] || die "usage: build_bundle.sh [--force] <vX.Y.Z> [game dir]"
if [[ -n "${2:-}" ]]; then
  GAME="$( "$ROOT/scripts/detect_epic.sh" "$2" )"
else
  GAME="$( "$ROOT/scripts/detect_epic.sh" )"
fi

PLIST="$GAME/Cyberpunk2077.app/Contents/Info.plist"
bundle_ver="$(/usr/libexec/PlistBuddy -c 'Print :CFBundleVersion' "$PLIST" 2>/dev/null || true)"
[[ "$bundle_ver" == "$EXPECTED_VERSION" ]] \
  || die "CFBundleVersion mismatch (expected $EXPECTED_VERSION, got '${bundle_ver:-<none>}')"

NAME="frameworks-epic25-$VERSION"
ZIP="$ROOT/out/macwall-frameworks-epic25-$VERSION.zip"
[[ ! -e "$ZIP" || "$FORCE" -eq 1 ]] || die "$ZIP exists (pass --force to rebuild it)"

STAGE="$(mktemp -d "${TMPDIR:-/tmp}/macwall-bundle.XXXXXX")"
trap 'rm -rf "$STAGE"' EXIT
OUT="$STAGE/$NAME"
mkdir -p "$OUT/red4ext/bin/x64" "$OUT/red4ext/plugins"

echo "game dir: $GAME"
cp -p "$GAME/red4ext/RED4ext.dylib" "$OUT/red4ext/RED4ext.dylib"
cp -p "$GAME/red4ext/bin/x64/cyberpunk2077_addresses.json" "$OUT/red4ext/bin/x64/"

for p in "${PLUGINS[@]}"; do
  [[ -d "$GAME/red4ext/plugins/$p" ]] || die "framework not installed: red4ext/plugins/$p"
  rsync -a \
    --exclude '*.log' --exclude '*.pre-*' --exclude '*.bak' --exclude '*_modkit_backup*' \
    --exclude '.DS_Store' --exclude 'user.ini*' --exclude 'imgui.ini' \
    --exclude '/Persistent/' --exclude '/mods/' --exclude '/logs/' \
    --exclude '/config.json' --exclude '/bindings.json' --exclude '/layout.ini' \
    --exclude '/persistent.json' --exclude '*.sqlite3' \
    "$GAME/red4ext/plugins/$p/" "$OUT/red4ext/plugins/$p/"
done

# RedData and RedFileSystem keep their MIT licence beside the scripts in r6/; ship a copy next to
# each binary, as every other framework does.
for p in RedData RedFileSystem; do
  if [[ ! -f "$OUT/red4ext/plugins/$p/LICENSE" ]]; then
    [[ -f "$GAME/r6/scripts/$p/LICENSE" ]] || die "licence missing for $p (r6/scripts/$p/LICENSE)"
    cp -p "$GAME/r6/scripts/$p/LICENSE" "$OUT/red4ext/plugins/$p/LICENSE"
  fi
done

# Remove empty folders left by the exclusions.
find "$OUT" -mindepth 1 -type d -empty -delete

versions="$(python3 -I - "$ROOT/data/frameworks.json" <<'PY'
import json, sys
d = json.load(open(sys.argv[1]))
rows = [(d["loader"]["label"], d["loader"]["version"])]
rows += [(f["label"], f["version"]) for f in d["frameworks"]]
print("\n".join(f"  {label:<20} {ver}" for label, ver in rows))
PY
)"
cat > "$OUT/README.txt" <<EOF
MACWALL framework bundle $VERSION for Cyberpunk 2077 2.5.0 (Epic Games Store, macOS arm64,
CFBundleVersion $EXPECTED_VERSION).

$versions

Built from the pinned upstream revisions listed in THIRD_PARTY_NOTICES.md. Install with
scripts/install_frameworks.sh --bundle <this zip>; it checks SHA256SUMS first and never
overwrites your own settings files.
EOF

(cd "$OUT" && find . -type f ! -name SHA256SUMS -print0 | sort -z | xargs -0 shasum -a 256 \
  | sed 's#  \./#  #' > SHA256SUMS)

mkdir -p "$ROOT/out"
rm -f "$ZIP"
ditto -c -k --norsrc --noextattr --noqtn --keepParent "$OUT" "$ZIP"

files="$(find "$OUT" -type f | wc -l | tr -d ' ')"
echo "bundle: $ZIP"
echo "files:  $files (incl. README.txt and SHA256SUMS)"
echo "sha256: $(shasum -a 256 "$ZIP" | cut -d' ' -f1)"
