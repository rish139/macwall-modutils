#!/bin/bash
# Install the Epic 2.5.0 framework stack from a GitHub Release bundle into the CP2077 game dir.
#
# Usage:
#   ./scripts/install_frameworks.sh [--bundle <path-to-zip-or-dir>] [--verify-only] ["/path/to/Cyberpunk2077"]
#   GAME_DIR="/path/to/Cyberpunk2077" ./scripts/install_frameworks.sh
#
# Bundle layout (zip or directory): red4ext/RED4ext.dylib,
# red4ext/bin/x64/cyberpunk2077_addresses.json, and red4ext/plugins/<name>/ trees for
# TweakXL, ArchiveXL, Codeware, cyber_engine_tweaks, mod_settings, macwall_gateway, RedData and
# RedFileSystem. A SHA256SUMS file at the bundle root, when present, is checked before anything is
# installed (scripts/build_bundle.sh writes one).
#
# Steps: detect game (scripts/detect_epic.sh), gate on CFBundleVersion, fetch the bundle with
# `gh release download` unless --bundle is given, install the red4ext/ payload with every replaced
# file backed up under $GAME/_modkit_backup/frameworks-<stamp>/, codesign --verify each installed
# dylib (ad-hoc FAIL is a warning), and print the framework-stack status block. NEVER touches
# $GAME/r6/, $GAME/Mods, the launcher or config.ini (install_epic.sh owns those), never installs
# per-user state (Codeware/Persistent/, cyber_engine_tweaks/mods/) and never overwrites an existing
# user config (mod_settings/user.ini; CET config.json, bindings.json, layout.ini, persistent.json).
# --verify-only does the gate, codesign and status checks only.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

EXPECTED_VERSION="5814786"
BUNDLE_PATTERN="macwall-frameworks-epic25-*.zip"
BUNDLE_PLUGINS=( TweakXL ArchiveXL Codeware cyber_engine_tweaks mod_settings macwall_gateway RedData RedFileSystem )
BUNDLE_HINT="download $BUNDLE_PATTERN from the macwall-modutils GitHub Releases page and pass --bundle <path>"

die() {
  echo "install_frameworks: $*" >&2
  exit 1
}

usage() {
  printf '%s\n' \
    "Usage: $0 [--bundle <path-to-zip-or-dir>] [--verify-only] [\"/path/to/Cyberpunk2077\"]" \
    "  (no args)     fetch $BUNDLE_PATTERN with gh, gate the build, install the payload under \$GAME/red4ext/" \
    "  --bundle      local bundle zip or extracted bundle directory (skips the gh download)" \
    "  --verify-only run the gate, codesign and status checks; perform NO writes" \
    "  GAME_DIR      env override for the game dir (GAME also accepted)" \
    "  -h/--help     this help"
}

VERIFY_ONLY=0
BUNDLE_ARG=""
GAME_ARG=""
while [[ $# -gt 0 ]]; do
  case "$1" in
    --verify-only) VERIFY_ONLY=1; shift ;;
    --bundle)
      [[ $# -ge 2 && -n "$2" ]] || die "--bundle needs a path (a $BUNDLE_PATTERN zip or an extracted directory)"
      BUNDLE_ARG="$2"; shift 2 ;;
    --bundle=*)
      BUNDLE_ARG="${1#--bundle=}"
      [[ -n "$BUNDLE_ARG" ]] || die "--bundle needs a path (a $BUNDLE_PATTERN zip or an extracted directory)"
      shift ;;
    -h|--help) usage; exit 0 ;;
    -*) die "unknown option: $1 (try --help)" ;;
    *) GAME_ARG="$1"; shift ;;
  esac
done

override="${GAME_ARG:-${GAME_DIR:-${GAME:-}}}"
if [[ -n "$override" ]]; then
  GAME="$( "$ROOT/scripts/detect_epic.sh" "$override" )"
else
  GAME="$( "$ROOT/scripts/detect_epic.sh" )"
fi

PLIST="$GAME/Cyberpunk2077.app/Contents/Info.plist"

echo "game dir: $GAME"

# --- version gate (refuse on mismatch, same wording style as install_epic.sh) --------------
[[ -f "$PLIST" ]] || die "Info.plist missing: $PLIST"

bundle_ver="$(/usr/libexec/PlistBuddy -c 'Print :CFBundleVersion' "$PLIST" 2>/dev/null || true)"
[[ -z "$bundle_ver" ]] && bundle_ver="$(defaults read "${PLIST%.plist}" CFBundleVersion 2>/dev/null || true)"
if [[ "$bundle_ver" != "$EXPECTED_VERSION" ]]; then
  echo "install_frameworks: CFBundleVersion mismatch (expected $EXPECTED_VERSION, got '${bundle_ver:-<none>}')." >&2
  echo "Refusing to install: the framework bundle only matches this build." >&2
  exit 1
fi
echo "CFBundleVersion: OK ($EXPECTED_VERSION)"

# Guard so no write step below can ever target the script layer, the game's Mods, the launcher
# or config.ini (all owned by install_epic.sh / the mod pipeline).
safe_install() {
  local src="$1" dst="$2" mode="$3"
  case "$dst" in
    "$GAME/r6"|"$GAME/r6/"*|"$GAME/Mods"|"$GAME/Mods/"*|"$GAME/red4ext/config.ini"|"$GAME/launch_epic"*)
      echo "install_frameworks: refusing to write outside the framework payload: $dst" >&2
      return 1 ;;
  esac
  install -m "$mode" "$src" "$dst"
}

STAMP="$(date +%Y-%m-%d-%H%M%S)"
BACKUP_DIR="$GAME/_modkit_backup/frameworks-$STAMP"
PAYLOAD=""
EXTRACT_DIR=""
DOWNLOAD_DIR=""
installed_dylibs=""

cleanup() {
  if [[ -n "${EXTRACT_DIR:-}" && -d "$EXTRACT_DIR" ]]; then
    rm -rf "$EXTRACT_DIR" || true
  fi
}
trap cleanup EXIT

if [[ "$VERIFY_ONLY" -eq 1 ]]; then
  echo "mode: verify-only (no writes)"
  echo "[verify-only] bundle: not fetched, nothing installed"
else
  # --- bundle acquisition -----------------------------------------------------
  bundle_zip=""
  bundle_dir=""
  if [[ -n "$BUNDLE_ARG" ]]; then
    if [[ -d "$BUNDLE_ARG" ]]; then
      bundle_dir="${BUNDLE_ARG%/}"
    elif [[ -f "$BUNDLE_ARG" ]]; then
      bundle_zip="$BUNDLE_ARG"
    else
      die "bundle not found: $BUNDLE_ARG (expected a $BUNDLE_PATTERN zip or an extracted directory)"
    fi
  else
    command -v gh >/dev/null 2>&1 || die "gh (GitHub CLI) not found; $BUNDLE_HINT"
    DOWNLOAD_DIR="$(mktemp -d "${TMPDIR:-/tmp}/macwall-frameworks-dl.XXXXXX")"
    # Try gh against this clone's remote first, then fall back to the public repo slug
    # (a private-source checkout's remote is not GitHub, so inference alone fails there).
    if ! ( cd "$ROOT" && gh release download --pattern "$BUNDLE_PATTERN" --dir "$DOWNLOAD_DIR" ) >/dev/null 2>&1; then
      if ! gh release download -R rish139/macwall-modutils --pattern "$BUNDLE_PATTERN" --dir "$DOWNLOAD_DIR" >/dev/null 2>&1; then
        rm -rf "$DOWNLOAD_DIR"
        die "gh release download failed; $BUNDLE_HINT"
      fi
    fi
    bundle_zip="$(ls "$DOWNLOAD_DIR"/macwall-frameworks-epic25-*.zip 2>/dev/null | head -1 || true)"
    [[ -n "$bundle_zip" ]] || { rm -rf "$DOWNLOAD_DIR"; die "gh download produced no $BUNDLE_PATTERN asset; $BUNDLE_HINT"; }
    echo "downloaded bundle: $bundle_zip (kept)"
  fi

  if [[ -n "$bundle_zip" ]]; then
    command -v unzip >/dev/null 2>&1 || die "unzip not found; extract $bundle_zip manually and pass --bundle <dir>"
    EXTRACT_DIR="$(mktemp -d "${TMPDIR:-/tmp}/macwall-frameworks-bundle.XXXXXX")"
    unzip -q -o "$bundle_zip" -d "$EXTRACT_DIR" || die "failed to unzip bundle: $bundle_zip"
    PAYLOAD="$EXTRACT_DIR"
    echo "bundle: $bundle_zip"
  else
    PAYLOAD="$bundle_dir"
    echo "bundle: $PAYLOAD (directory)"
  fi


  # A single wrapper directory inside the bundle (e.g. "frameworks-epic25-v0.2.0/") is unwrapped.
  if [[ ! -d "$PAYLOAD/red4ext" ]]; then
    wrapper=""
    wrapper="$(find "$PAYLOAD" -mindepth 1 -maxdepth 1 -type d | head -1 || true)"
    if [[ -n "$wrapper" && -d "$wrapper/red4ext" ]] \
       && [[ "$(find "$PAYLOAD" -mindepth 1 -maxdepth 1 | wc -l | tr -d ' ')" == "1" ]]; then
      PAYLOAD="$wrapper"
    fi
  fi
  # --- layout validation ------------------------------------------------------
  missing=""
  [[ -f "$PAYLOAD/red4ext/RED4ext.dylib" ]] || missing="$missing red4ext/RED4ext.dylib"
  [[ -f "$PAYLOAD/red4ext/bin/x64/cyberpunk2077_addresses.json" ]] || missing="$missing red4ext/bin/x64/cyberpunk2077_addresses.json"
  for p in "${BUNDLE_PLUGINS[@]}"; do
    [[ -d "$PAYLOAD/red4ext/plugins/$p" ]] || missing="$missing red4ext/plugins/$p/"
  done
  [[ -z "$missing" ]] || die "bundle layout incomplete (missing:$missing)"

  # --- integrity: bundles from scripts/build_bundle.sh carry SHA256SUMS at the root ---
  if [[ -f "$PAYLOAD/SHA256SUMS" ]]; then
    (cd "$PAYLOAD" && shasum -a 256 -c --quiet SHA256SUMS) \
      || die "bundle checksum mismatch (SHA256SUMS); re-download the bundle"
    echo "checksums: OK (SHA256SUMS)"
  else
    echo "checksums: none in bundle (older bundle); layout checked only"
  fi

  # --- install: backup replaced files, then write the payload under $GAME/red4ext ---
  backed_up=0
  installed=0
  while IFS= read -r -d '' src; do
    rel="${src#"$PAYLOAD"/}"
    case "$rel" in
      *.log|*.pre-*|*_modkit_backup*|.DS_Store|*/.DS_Store) continue ;;
    esac
    case "$rel" in
      red4ext/*) ;;
      *) echo "skipped (not part of the framework payload): $rel"; continue ;;
    esac
    if [[ "$rel" == "red4ext/config.ini" ]]; then
      echo "skipped (owned by install_epic.sh): $rel"
      continue
    fi
    case "$rel" in
      red4ext/plugins/Codeware/Persistent/*|red4ext/plugins/cyber_engine_tweaks/mods/*)
        echo "skipped (per-user state, never installed from a bundle): $rel"
        continue ;;
    esac
    dst="$GAME/$rel"
    case "$rel" in
      red4ext/plugins/mod_settings/user.ini|red4ext/plugins/cyber_engine_tweaks/config.json|\
      red4ext/plugins/cyber_engine_tweaks/bindings.json|red4ext/plugins/cyber_engine_tweaks/layout.ini|\
      red4ext/plugins/cyber_engine_tweaks/persistent.json)
        if [[ -e "$dst" ]]; then
          echo "kept (user config, never overwritten): $dst"
          continue
        fi ;;
    esac
    if [[ -e "$dst" ]]; then
      mkdir -p "$BACKUP_DIR/$(dirname "$rel")"
      cp -p "$dst" "$BACKUP_DIR/$rel"
      backed_up=$((backed_up + 1))
    fi
    mkdir -p "$(dirname "$dst")"
    mode=644
    if [[ -x "$src" || "$rel" == *.dylib ]]; then mode=755; fi
    safe_install "$src" "$dst" "$mode"
    installed=$((installed + 1))
    if [[ "$rel" == *.dylib ]]; then
      installed_dylibs="${installed_dylibs}${dst}"$'\n'
    fi
  done < <(find "$PAYLOAD" -type f -print0)
  echo "installed files: $installed"
  if [[ "$backed_up" -gt 0 ]]; then
    echo "backed up replaced files: $backed_up -> $BACKUP_DIR"
  else
    echo "backed up replaced files: 0 (nothing replaced)"
  fi
fi

# --- code signatures (ad-hoc builds may FAIL; warning only, never fatal) -------------------
echo
echo "=== code signatures (codesign --verify; FAIL is a warning, not fatal) ==="
if [[ "$VERIFY_ONLY" -eq 1 ]]; then
  if [[ -d "$GAME/red4ext" ]]; then
    while IFS= read -r -d '' f; do
      installed_dylibs="${installed_dylibs}${f}"$'\n'
    done < <(find "$GAME/red4ext" -type f -name '*.dylib' -print0 2>/dev/null)
  fi
fi
if [[ -z "$installed_dylibs" ]]; then
  echo "  no dylibs found under $GAME/red4ext"
else
  while IFS= read -r dylib; do
    [[ -n "$dylib" ]] || continue
    if codesign --verify "$dylib" >/dev/null 2>&1; then
      echo "  codesign OK  : $dylib"
    else
      echo "  codesign FAIL: $dylib (warning: ad-hoc signature; not fatal)"
    fi
  done <<< "$installed_dylibs"
fi

# --- framework stack status (versions pinned in data/frameworks.json) ----------------------
# Reads the version from the matching one-line entry in data/frameworks.json (no jq).
fw_version() {
  local key="$1" fw="$ROOT/data/frameworks.json" ver=""
  if [[ -f "$fw" ]]; then
    ver="$(sed -n 's/.*"key": "'"$key"'"[^}]*"version": "\([^"]*\)".*/\1/p' "$fw" | head -1)"
  fi
  printf '%s' "${ver:-?}"
}

echo
echo "=== framework stack (status; installed from the release bundle) ==="
for spec in \
  "RED4ext.dylib|RED4ext|red4ext/RED4ext.dylib" \
  "TweakXL|TweakXL|red4ext/plugins/TweakXL" \
  "ArchiveXL|ArchiveXL|red4ext/plugins/ArchiveXL" \
  "Codeware|Codeware|red4ext/plugins/Codeware" \
  "cyber_engine_tweaks|CET|red4ext/plugins/cyber_engine_tweaks" \
  "mod_settings|Mod Settings|red4ext/plugins/mod_settings" \
  "macwall_gateway|MacWall Gateway|red4ext/plugins/macwall_gateway" \
  "RedData|RedData|red4ext/plugins/RedData" \
  "RedFileSystem|RedFileSystem|red4ext/plugins/RedFileSystem"; do
  fw_name="${spec%%|*}"; rest="${spec#*|}"; fw_key="${rest%%|*}"; fw_rel="${rest#*|}"
  fw_ver="$(fw_version "$fw_key")"
  if [[ -e "$GAME/$fw_rel" ]]; then
    echo "  present : $fw_name $fw_ver ($fw_rel)"
  else
    echo "  MISSING : $fw_name $fw_ver ($fw_rel)"
  fi
done

echo
if [[ "$VERIFY_ONLY" -eq 1 ]]; then
  echo "mode: VERIFY-ONLY (no writes)"
else
  echo "mode: install (writes applied; backups under $GAME/_modkit_backup/frameworks-$STAMP/)"
fi
