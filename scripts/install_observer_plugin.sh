#!/bin/bash
# Build and install the optional MacWall Observer plugin (porting/macwall_observer/) into
# the Epic 2.5.0 game dir, or remove it again. It is NOT part of the 8-framework stack:
# verify.sh / frameworks.json do not expect it, and removing it changes nothing else.
# Never launches the game; refuses while Cyberpunk2077 is running.
#
# Usage:
#   ./scripts/install_observer_plugin.sh [--verify-only] [--dry-run] ["/path/to/Cyberpunk2077"]
#   ./scripts/install_observer_plugin.sh --uninstall [--dry-run] ["/path/to/Cyberpunk2077"]
#   GAME_DIR="/path/to/Cyberpunk2077" ./scripts/install_observer_plugin.sh
#
# Install: cmake build into out/macwall-observer-build, copy macwall_observer.dylib to
# <game>/red4ext/plugins/macwall_observer/, ad-hoc sign + verify, and copy the example
# macwall_observer.ini only when no ini exists (a user ini is never overwritten).
# Old installs: if <game>/red4ext/plugins/macwall_perf/ exists it is migrated (user ini
# values copied to macwall_observer.ini only when that file is missing, profiles/ and
# live*.json* moved into the new folder, old dylib/ini/folder removed) so both plugins
# never hook Metal at once.
# Uninstall: moves the installed plugin dir(s) to <game>/_modkit_backup/macwall-observer-<stamp>/.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
EXPECTED_UUID="C2BDBD51-5F20-3C93-BBC2-8A0A3C7D36D6"
BUILD_DIR="$ROOT/out/macwall-observer-build"

usage() {
  printf '%s\n' \
    "Usage: $0 [--verify-only | --uninstall] [--dry-run] [\"/path/to/Cyberpunk2077\"]" \
    "  (no args)     build and install the plugin into the Epic install" \
    "  --verify-only check the game, the build and the installed copy; write nothing" \
    "  --uninstall   move the installed plugin dir(s) to _modkit_backup" \
    "  --dry-run     print what would be done; write nothing" \
    "  GAME_DIR      env override for the game dir" \
    "  -h/--help     this help" \
    "" \
    "MacWall Observer is an observer: it measures and logs, it does not make the game faster." \
    "The fps gain on this Mac came from the settings presets (tools/perf_bench.py), not the plugin."
}

MODE="install"
DRY_RUN=0
GAME_ARG=""
for arg in "$@"; do
  case "$arg" in
    --verify-only) MODE="verify" ;;
    --uninstall) MODE="uninstall" ;;
    --dry-run) DRY_RUN=1 ;;
    -h|--help) usage; exit 0 ;;
    -*) echo "install_observer_plugin: unknown option: $arg" >&2; usage >&2; exit 2 ;;
    *) GAME_ARG="$arg" ;;
  esac
done

GAME="${GAME_ARG:-${GAME_DIR:-/Users/Shared/Epic Games/Cyberpunk2077}}"
BIN="$GAME/Cyberpunk2077.app/Contents/MacOS/Cyberpunk2077"
PLUGIN_DIR="$GAME/red4ext/plugins/macwall_observer"
DYLIB="$PLUGIN_DIR/macwall_observer.dylib"
INI="$PLUGIN_DIR/macwall_observer.ini"
OLD_PLUGIN_DIR="$GAME/red4ext/plugins/macwall_perf"
OLD_DYLIB="$OLD_PLUGIN_DIR/macwall_perf.dylib"
OLD_INI="$OLD_PLUGIN_DIR/macwall_perf.ini"
BACKUP_ROOT="$GAME/_modkit_backup"

if [[ ! -f "$BIN" ]]; then
  echo "install_observer_plugin: game executable not found: $BIN" >&2
  exit 1
fi
uuid="$(dwarfdump --uuid "$BIN" 2>/dev/null | awk '{print $2}' | head -1)"
if [[ "$uuid" != "$EXPECTED_UUID" ]]; then
  echo "install_observer_plugin: game UUID is ${uuid:-unknown}, expected $EXPECTED_UUID; refusing" >&2
  exit 2
fi
if [[ "$MODE" != "verify" ]] && pgrep -x Cyberpunk2077 >/dev/null 2>&1; then
  echo "install_observer_plugin: Cyberpunk2077 is running; close the game first" >&2
  exit 2
fi

if [[ "$MODE" == "uninstall" ]]; then
  present=()
  [[ -d "$PLUGIN_DIR" ]] && present+=("$PLUGIN_DIR")
  [[ -d "$OLD_PLUGIN_DIR" ]] && present+=("$OLD_PLUGIN_DIR")
  if [[ "${#present[@]}" -eq 0 ]]; then
    echo "not installed: $PLUGIN_DIR"
    exit 0
  fi
  backup="$BACKUP_ROOT/macwall-observer-$(date +%Y-%m-%d-%H%M%S)"
  if [[ "$DRY_RUN" -eq 1 ]]; then
    echo "dry-run: would create backup dir $backup"
    for dir in "${present[@]}"; do
      echo "dry-run: would move $dir -> $backup/$(basename "$dir")"
    done
    exit 0
  fi
  mkdir -p "$backup"
  for dir in "${present[@]}"; do
    name="$(basename "$dir")"
    mv "$dir" "$backup/$name"
    echo "removed: $dir -> $backup/$name"
  done
  exit 0
fi

if [[ "$MODE" == "verify" ]]; then
  echo "game: $GAME (uuid $uuid)"
  if [[ -f "$BUILD_DIR/macwall_observer.dylib" ]]; then
    echo "build: $BUILD_DIR/macwall_observer.dylib"
  else
    echo "build: missing ($BUILD_DIR/macwall_observer.dylib)"
  fi
  if [[ -f "$DYLIB" ]]; then
    codesign --verify "$DYLIB" && echo "installed: $DYLIB (signature ok)"
    [[ -f "$INI" ]] && echo "ini: $INI"
  else
    echo "installed: no"
  fi
  if [[ -d "$OLD_PLUGIN_DIR" ]]; then
    echo "legacy: old plugin folder present ($OLD_PLUGIN_DIR); install migrates and removes it"
  fi
  exit 0
fi

# Print (and with DRY_RUN=1 stop before any write) the migration of an old macwall_perf
# install. Both plugins hook Metal, so the old folder must not stay behind.
migrate_old_install() {
  if [[ ! -d "$OLD_PLUGIN_DIR" ]]; then
    return 0
  fi
  if [[ "$DRY_RUN" -eq 1 ]]; then
    echo "dry-run: legacy plugin folder present: $OLD_PLUGIN_DIR"
    if [[ -f "$OLD_INI" && ! -f "$INI" ]]; then
      echo "dry-run: would migrate ini values: $OLD_INI -> $INI"
    elif [[ -f "$INI" ]]; then
      echo "dry-run: would keep existing $INI (old ini not copied)"
    fi
    if [[ -d "$OLD_PLUGIN_DIR/profiles" ]]; then
      echo "dry-run: would move $OLD_PLUGIN_DIR/profiles -> $PLUGIN_DIR/profiles"
    fi
    shopt -s nullglob
    for f in "$OLD_PLUGIN_DIR"/live*.json*; do
      echo "dry-run: would move $f -> $PLUGIN_DIR/$(basename "$f")"
    done
    shopt -u nullglob
    echo "dry-run: would remove $OLD_DYLIB, $OLD_INI and $OLD_PLUGIN_DIR"
    return 0
  fi

  if [[ -f "$OLD_INI" && ! -f "$INI" ]]; then
    cp -p "$OLD_INI" "$INI"
    echo "ini: migrated values $OLD_INI -> $INI"
  elif [[ -f "$OLD_INI" ]]; then
    echo "ini: kept existing $INI (old ini not copied)"
  fi
  if [[ -d "$OLD_PLUGIN_DIR/profiles" ]]; then
    if [[ ! -e "$PLUGIN_DIR/profiles" ]]; then
      mv "$OLD_PLUGIN_DIR/profiles" "$PLUGIN_DIR/profiles"
      echo "moved: $OLD_PLUGIN_DIR/profiles -> $PLUGIN_DIR/profiles"
    else
      mkdir -p "$PLUGIN_DIR/profiles"
      for item in "$OLD_PLUGIN_DIR/profiles"/* "$OLD_PLUGIN_DIR/profiles"/.[!.]*; do
        [[ -e "$item" ]] || continue
        mv -f "$item" "$PLUGIN_DIR/profiles/$(basename "$item")"
        echo "moved: $item -> $PLUGIN_DIR/profiles/$(basename "$item")"
      done
      rmdir "$OLD_PLUGIN_DIR/profiles" 2>/dev/null || true
    fi
  fi
  shopt -s nullglob
  for f in "$OLD_PLUGIN_DIR"/live*.json*; do
    mv -f "$f" "$PLUGIN_DIR/$(basename "$f")"
    echo "moved: $f -> $PLUGIN_DIR/$(basename "$f")"
  done
  shopt -u nullglob
  [[ -f "$OLD_DYLIB" ]] && rm -f "$OLD_DYLIB" && echo "removed old dylib: $OLD_DYLIB"
  [[ -f "$OLD_INI" ]] && rm -f "$OLD_INI" && echo "removed old ini: $OLD_INI"
  rm -rf "$OLD_PLUGIN_DIR"
  echo "removed old plugin folder: $OLD_PLUGIN_DIR"
}

if [[ "$DRY_RUN" -eq 1 ]]; then
  echo "dry-run: game: $GAME (uuid $uuid)"
  if [[ -d "$OLD_PLUGIN_DIR" ]]; then
    migrate_old_install
  fi
  echo "dry-run: would build $BUILD_DIR/macwall_observer.dylib"
  echo "dry-run: would install $DYLIB and ad-hoc sign + verify it"
  if [[ -f "$INI" ]]; then
    echo "dry-run: would keep existing $INI"
  elif [[ -f "$OLD_INI" ]]; then
    echo "dry-run: would take ini values from $OLD_INI into $INI"
  else
    echo "dry-run: would create $INI from macwall_observer.ini.example"
  fi
  exit 0
fi

cmake -S "$ROOT/porting/macwall_observer" -B "$BUILD_DIR" -G Ninja -DCMAKE_BUILD_TYPE=Release >/dev/null
cmake --build "$BUILD_DIR"
for sym in _Main _Query _Supports; do
  if ! nm -gU "$BUILD_DIR/macwall_observer.dylib" | grep -q " T $sym\$"; then
    echo "install_observer_plugin: built dylib does not export $sym; refusing to install" >&2
    exit 1
  fi
done

mkdir -p "$PLUGIN_DIR"
install -m 755 "$BUILD_DIR/macwall_observer.dylib" "$DYLIB"
codesign --force --sign - "$DYLIB"
codesign --verify "$DYLIB"

# Migrate the old plugin folder if present (before creating the default ini, so the
# user's old ini values win).
migrate_old_install

if [[ ! -f "$INI" ]]; then
  install -m 644 "$ROOT/porting/macwall_observer/macwall_observer.ini.example" "$INI"
  echo "ini: created $INI from the example"
else
  echo "ini: kept existing $INI"
fi
echo "installed: $DYLIB"
echo "profile: touch \"$PLUGIN_DIR/profile.request\" while the game runs; output in $PLUGIN_DIR/profiles/"
