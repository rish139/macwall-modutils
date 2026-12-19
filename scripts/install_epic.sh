#!/bin/bash
# Install / verify the Epic Games Store (2.5.0) modkit into the CP2077 game dir.
# REPO-SIDE only: manages the mod launcher + managed mod dirs; never launches the game.
#
# Usage:
#   ./scripts/install_epic.sh [--verify-only] ["/path/to/Cyberpunk2077"]
#   GAME_DIR="/path/to/Cyberpunk2077" ./scripts/install_epic.sh
#   RESIGN=1 ./scripts/install_epic.sh          # OPT-IN risky ad-hoc re-sign
#
# Steps: detect game (Epic .item manifest), gate on Mach-O UUID + CFBundleVersion,
# ensure Mods/Frameworks/Profiles/LUT dirs, run scripts/restore.sh (DB/config/vanilla
# launcher; it backs up), install config/launch_epic_modded.sh, report the current
# code-signature entitlements (re-sign is OPT-IN via RESIGN=1 using a /tmp plist),
# and NEVER touch r6/cache/final.redscripts. --verify-only does all checks with no writes.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

EXPECTED_UUID="C2BDBD51-5F20-3C93-BBC2-8A0A3C7D36D6"
EXPECTED_VERSION="5814786"

ENT_KEYS=(
  "com.apple.security.cs.allow-dyld-environment-variables"
  "com.apple.security.cs.disable-library-validation"
  "com.apple.security.cs.allow-unsigned-executable-memory"
  "com.apple.security.cs.allow-jit"
  "com.apple.security.cs.disable-executable-page-protection"
)

usage() {
  printf '%s\n' \
    "Usage: $0 [--verify-only] [\"/path/to/Cyberpunk2077\"]" \
    "  (no args)    detect game, gate version, install DB/config/launchers, ensure mod dirs" \
    "  --verify-only do every check but perform NO writes" \
    "  GAME_DIR     env override for the game dir; RESIGN=1 opts into ad-hoc re-sign" \
    "  -h/--help    this help"
}

VERIFY_ONLY=0
GAME_ARG=""
for a in "$@"; do
  case "$a" in
    --verify-only) VERIFY_ONLY=1 ;;
    -h|--help) usage; exit 0 ;;
    *) GAME_ARG="$a" ;;
  esac
done

override="${GAME_ARG:-${GAME_DIR:-}}"
if [[ -n "$override" ]]; then
  GAME="$( "$ROOT/scripts/detect_epic.sh" "$override" )"
else
  GAME="$( "$ROOT/scripts/detect_epic.sh" )"
fi

APP="$GAME/Cyberpunk2077.app"
BIN="$APP/Contents/MacOS/Cyberpunk2077"
PLIST="$APP/Contents/Info.plist"
FINAL_REDSCRIPTS="$GAME/r6/cache/final.redscripts"

echo "game dir: $GAME"

# --- version gate (keep the UUID / build gate; refuse on mismatch) ---------
[[ -f "$BIN" ]] || { echo "install_epic: binary missing: $BIN" >&2; exit 1; }
[[ -f "$PLIST" ]] || { echo "install_epic: Info.plist missing: $PLIST" >&2; exit 1; }

uuid_out="$(dwarfdump --uuid "$BIN" 2>/dev/null || true)"
uuid_norm="$(printf '%s' "$uuid_out" | tr '[:lower:]' '[:upper:]')"
if [[ "$uuid_norm" != *"$EXPECTED_UUID"* ]]; then
  echo "install_epic: Mach-O UUID mismatch (expected $EXPECTED_UUID)." >&2
  printf '%s\n' "$uuid_out" >&2
  echo "Refusing to install: the Epic 2.5.0 DB only matches this exact binary." >&2
  exit 1
fi
echo "binary UUID: OK ($EXPECTED_UUID)"

bundle_ver="$(/usr/libexec/PlistBuddy -c 'Print :CFBundleVersion' "$PLIST" 2>/dev/null || true)"
[[ -z "$bundle_ver" ]] && bundle_ver="$(defaults read "${PLIST%.plist}" CFBundleVersion 2>/dev/null || true)"
if [[ "$bundle_ver" != "$EXPECTED_VERSION" ]]; then
  echo "install_epic: CFBundleVersion mismatch (expected $EXPECTED_VERSION, got '${bundle_ver:-<none>}')." >&2
  echo "Refusing to install: the Epic 2.5.0 DB only matches this build." >&2
  exit 1
fi
echo "CFBundleVersion: OK ($EXPECTED_VERSION)"

# --- protected script cache (NEVER written / overwritten) -----------------
if [[ -e "$FINAL_REDSCRIPTS" ]]; then
  echo "protected: $FINAL_REDSCRIPTS (present; kept untouched)"
else
  echo "protected: $FINAL_REDSCRIPTS (absent; will NOT be created)"
fi

# Guard so no write step below can ever target the protected cache.
safe_install() {
  local src="$1" dst="$2" mode="$3"
  if [[ "$dst" == "$FINAL_REDSCRIPTS" || "$dst" == "$FINAL_REDSCRIPTS/"* ]]; then
    echo "install_epic: refusing to overwrite protected path: $dst" >&2
    return 1
  fi
  install -m "$mode" "$src" "$dst"
}

# --- managed mod dirs ------------------------------------------------------
MANAGED_DIRS=( "$GAME/Mods" "$GAME/Frameworks" "$GAME/Profiles" "$GAME/LUT" )
if [[ "$VERIFY_ONLY" -eq 1 ]]; then
  echo "[verify-only] would ensure dirs: ${MANAGED_DIRS[*]}"
else
  mkdir -p "${MANAGED_DIRS[@]}"
  echo "ensured dirs: ${MANAGED_DIRS[*]}"
fi

# --- restore.sh (DB / config / vanilla launcher; it already backs up) ------
if [[ "$VERIFY_ONLY" -eq 1 ]]; then
  echo "[verify-only] would run: scripts/restore.sh \"$GAME\""
else
  bash "$ROOT/scripts/restore.sh" "$GAME"
fi

# --- modded launcher -------------------------------------------------------
if [[ "$VERIFY_ONLY" -eq 1 ]]; then
  echo "[verify-only] would install: config/launch_epic_modded.sh -> $GAME/launch_epic_modded.sh"
else
  safe_install "$ROOT/config/launch_epic_modded.sh" "$GAME/launch_epic_modded.sh" 755
  echo "installed: $GAME/launch_epic_modded.sh"
fi

# --- MacWall Gateway (native guard host; replaces legacy InkGuard) --------
MACWALL_SRC="$ROOT/out/macwall-gateway-build/macwall_gateway.dylib"
MACWALL_DIR="$GAME/red4ext/plugins/macwall_gateway"
LEGACY_INKGUARD="$GAME/red4ext/plugins/inkguard"
stamp="$(date +%Y-%m-%d-%H%M%S)"
if [[ "$VERIFY_ONLY" -eq 1 ]]; then
  if [[ -f "$MACWALL_SRC" ]]; then
    echo "[verify-only] would install MacWall Gateway: $MACWALL_SRC -> $MACWALL_DIR/macwall_gateway.dylib"
  else
    echo "[verify-only] MacWall Gateway artifact MISSING: $MACWALL_SRC"
  fi
  [[ -d "$LEGACY_INKGUARD" ]] && echo "[verify-only] legacy InkGuard present (would be moved to backup)"
else
  if [[ -f "$MACWALL_SRC" ]]; then
    mkdir -p "$MACWALL_DIR"
    safe_install "$MACWALL_SRC" "$MACWALL_DIR/macwall_gateway.dylib" 755
    codesign --force --sign - "$MACWALL_DIR/macwall_gateway.dylib"
    codesign --verify "$MACWALL_DIR/macwall_gateway.dylib"
    echo "installed: $MACWALL_DIR/macwall_gateway.dylib"
  else
    echo "install_epic: WARNING: MacWall Gateway artifact missing: $MACWALL_SRC" >&2
    echo "  build it: cmake -S porting/macwall_gateway -B out/macwall-gateway-build -G Ninja -DCMAKE_BUILD_TYPE=Release" >&2
  fi
  if [[ -d "$LEGACY_INKGUARD" ]]; then
    legacy_backup="$GAME/_modkit_backup/legacy-inkguard-$stamp"
    mkdir -p "$legacy_backup"
    mv "$LEGACY_INKGUARD" "$legacy_backup/inkguard"
    echo "moved legacy InkGuard -> $legacy_backup/inkguard (only MacWall Gateway may hook the helper)"
  fi
fi

# --- RedData (dependency plugin for HUD Painter; macOS port built from porting/reddata/) ----
REDDATA_SRC="$ROOT/out/reddata-build/RedData.dylib"
REDDATA_DIR="$GAME/red4ext/plugins/RedData"
if [[ "$VERIFY_ONLY" -eq 1 ]]; then
  if [[ -f "$REDDATA_SRC" ]]; then
    echo "[verify-only] would install RedData: $REDDATA_SRC -> $REDDATA_DIR/RedData.dylib"
  else
    echo "[verify-only] RedData artifact MISSING: $REDDATA_SRC"
  fi
else
  if [[ -f "$REDDATA_SRC" ]]; then
    mkdir -p "$REDDATA_DIR"
    safe_install "$REDDATA_SRC" "$REDDATA_DIR/RedData.dylib" 755
    codesign --force --sign - "$REDDATA_DIR/RedData.dylib"
    codesign --verify "$REDDATA_DIR/RedData.dylib"
    echo "installed: $REDDATA_DIR/RedData.dylib"
  else
    echo "install_epic: WARNING: RedData artifact missing: $REDDATA_SRC" >&2
    echo "  build it: see porting/reddata/README.md (cmake -S porting/reddata/macos -B out/reddata-build -G Ninja)" >&2
  fi
fi

# --- RedFileSystem (dependency plugin for HUD Painter; macOS port built from porting/redfilesystem/) ----
REDFS_SRC="$ROOT/out/redfs-build/RedFileSystem.dylib"
REDRF_DIR="$GAME/red4ext/plugins/RedFileSystem"
if [[ "$VERIFY_ONLY" -eq 1 ]]; then
  if [[ -f "$REDFS_SRC" ]]; then
    echo "[verify-only] would install RedFileSystem: $REDFS_SRC -> $REDRF_DIR/RedFileSystem.dylib"
  else
    echo "[verify-only] RedFileSystem artifact MISSING: $REDFS_SRC"
  fi
else
  if [[ -f "$REDFS_SRC" ]]; then
    mkdir -p "$REDRF_DIR"
    safe_install "$REDFS_SRC" "$REDRF_DIR/RedFileSystem.dylib" 755
    codesign --force --sign - "$REDRF_DIR/RedFileSystem.dylib"
    codesign --verify "$REDRF_DIR/RedFileSystem.dylib"
    echo "installed: $REDRF_DIR/RedFileSystem.dylib"
  else
    echo "install_epic: WARNING: RedFileSystem artifact missing: $REDFS_SRC" >&2
    echo "  build it: see porting/redfilesystem/README.md (cmake -S porting/redfilesystem/macos -B out/redfs-build -G Ninja)" >&2
  fi
fi

# --- code signature / entitlements ----------------------------------------
# By default: READ-ONLY report. Re-sign is OPT-IN (RESIGN=1) to avoid risking the
# working install; it uses a TEMP plist in /tmp and NEVER writes into the game repo.
cur_ent="$(codesign -d --entitlements :- "$BIN" 2>/dev/null || true)"
echo "current signature entitlements (codesign -d --entitlements :-):"
missing=0
for k in "${ENT_KEYS[@]}"; do
  if grep -qF "$k" <<<"$cur_ent"; then
    echo "  present: $k"
  else
    echo "  MISSING: $k"
    missing=1
  fi
done
if [[ "$missing" -eq 0 ]]; then
  echo "  -> all 5 required entitlements present"
else
  echo "  -> some entitlements missing (re-sign is opt-in: RESIGN=1)"
fi

RESIGN="${RESIGN:-0}"
if [[ "$RESIGN" == "1" ]]; then
  req="$(codesign -d -r- "$BIN" 2>/dev/null || true)"
  echo "existing designated requirement (preserved): ${req:-<none>}"
  if [[ "$VERIFY_ONLY" -eq 1 ]]; then
    echo "[verify-only] would create a TEMP entitlements plist in /tmp (NOT in the game) and run:"
    printf '  codesign --force --sign - --entitlements <tmp.plist> --options runtime --preserve-metadata=identifier,flags,requirements "%s"\n' "$BIN"
    echo "[verify-only] NOT executing re-sign (no writes)."
  else
    ENT_PLIST="$(mktemp "${TMPDIR:-/tmp}/cp2077-epic-entitlements.XXXXXX")"
    trap 'rm -f "$ENT_PLIST"' EXIT
    cat > "$ENT_PLIST" <<'PLIST'
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>com.apple.security.cs.allow-dyld-environment-variables</key><true/>
  <key>com.apple.security.cs.disable-library-validation</key><true/>
  <key>com.apple.security.cs.allow-unsigned-executable-memory</key><true/>
  <key>com.apple.security.cs.allow-jit</key><true/>
  <key>com.apple.security.cs.disable-executable-page-protection</key><true/>
</dict>
</plist>
PLIST
    echo "TEMP entitlements plist (in /tmp, NOT in the game): $ENT_PLIST"
    CMD=( codesign --force --sign - --entitlements "$ENT_PLIST" --options runtime --preserve-metadata=identifier,flags,requirements "$BIN" )
    echo "re-sign command:"
    printf '  %q ' "${CMD[@]}"; printf '\n'
    "${CMD[@]}"
    echo "re-signed: $BIN"
  fi
  echo "WARNING: ad-hoc re-signing changes the binary's code signature. If anything goes wrong, verify/repair the install via the Epic Games Launcher."
else
  echo "re-sign: skipped (default, read-only report only). Set RESIGN=1 to opt in."
fi

# --- summary ---------------------------------------------------------------
if [[ "$VERIFY_ONLY" -eq 1 ]]; then
  MODE="VERIFY-ONLY (no writes)"
  RESTORE_NOTE="planned (not run)"
else
  MODE="install (writes applied)"
  RESTORE_NOTE="run (DB + config + vanilla launcher; backed up)"
fi
echo
echo "=== summary ==="
echo "game dir      : $GAME"
echo "version gate  : UUID + CFBundleVersion OK (2.5.0 / $EXPECTED_VERSION)"
echo "managed dirs  : Mods Frameworks Profiles LUT"
echo "restore.sh    : $RESTORE_NOTE"
echo "mod launcher  : $GAME/launch_epic_modded.sh"
echo "macwall       : $MACWALL_DIR/macwall_gateway.dylib (guard host; legacy inkguard moved to backup)"
echo "script cache  : $FINAL_REDSCRIPTS (never overwritten)"
echo "mode          : $MODE"
echo
echo "How to launch:"
echo "  vanilla (Epic store) : \"$ROOT/scripts/launch_epic_vanilla.sh\""
echo "  vanilla (direct)     : \"$ROOT/scripts/launch_epic_vanilla.sh\" --direct"
echo "  modded               : \"$GAME/launch_epic_modded.sh\""
echo
echo "=== framework stack (status only; install with scripts/install_frameworks.sh) ==="
for spec in \
  "RED4ext.dylib:red4ext/RED4ext.dylib" \
  "TweakXL:red4ext/plugins/TweakXL" \
  "ArchiveXL:red4ext/plugins/ArchiveXL" \
  "Codeware:red4ext/plugins/Codeware" \
  "cyber_engine_tweaks:red4ext/plugins/cyber_engine_tweaks" \
  "mod_settings:red4ext/plugins/mod_settings"; do
  fw_name="${spec%%:*}"; fw_rel="${spec#*:}"
  if [[ -e "$GAME/$fw_rel" ]]; then
    echo "  present : $fw_name ($fw_rel)"
  else
    echo "  MISSING : $fw_name ($fw_rel)"
  fi
done
echo "frameworks come from scripts/install_frameworks.sh (release bundle); this script does not install them."
