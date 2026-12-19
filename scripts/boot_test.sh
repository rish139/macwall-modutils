#!/bin/bash
# Reusable, trap-restoring boot test harness for Cyberpunk 2077 (Epic / macOS).
#
# Boots the VANILLA script blob with RED4ext as the only injected dylib, optionally
# installing a DB / Codeware dylib / config for the trial, then restores every file
# it touched on exit (verified by sha256). Never launches unless explicitly run.
#
# Usage:
#   scripts/boot_test.sh --tag NAME [--dylib PATH] [--db PATH] \
#                        [--ignored 'JSON'] [--watchdog 60] [--config PATH]
#
#   --tag NAME        required; names out/boot-NAME.log and the verdict file
#   --db PATH         copy PATH over <game>/red4ext/bin/x64/cyberpunk2077_addresses.json
#   --dylib PATH      copy PATH over <game>/red4ext/plugins/Codeware/Codeware.dylib
#   --config PATH     copy PATH over <game>/red4ext/config.ini
#   --ignored 'JSON'  exact replace of the `ignored = [...]` line with `ignored = JSON`
#   --watchdog SEC    seconds before pkill (default 60)
#
# Env: GAME overrides the default game dir.
# Safety: no -scriptsBlobPath, no FridaGadget/overlay, r6/cache/final.redscripts is
# never written. All touched files are backed up under /tmp and restored on EXIT.
set -u

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
if [[ -z "${GAME:-}" ]]; then
  GAME="$( "$ROOT/scripts/detect_epic.sh" )" || {
    echo "cannot locate Cyberpunk 2077; set GAME=/path/to/Cyberpunk2077" >&2
    exit 1
  }
fi
BINARY="$GAME/Cyberpunk2077.app/Contents/MacOS/Cyberpunk2077"
DB_PATH="$GAME/red4ext/bin/x64/cyberpunk2077_addresses.json"
CONFIG_PATH="$GAME/red4ext/config.ini"
CODEWARE_PATH="$GAME/red4ext/plugins/Codeware/Codeware.dylib"
LOADER_LOG_DIR="$GAME/red4ext/logs"

TAG=""
DB_SRC=""
DYLIB_SRC=""
CONFIG_SRC=""
IGNORED_JSON=""
WATCHDOG=60

usage() {
  printf '%s\n' \
    "Usage: $0 --tag NAME [--dylib PATH] [--db PATH] [--ignored 'JSON'] [--watchdog 60] [--config PATH]" \
    "  --tag NAME        required; names out/boot-NAME.log" \
    "  --db PATH         install DB at red4ext/bin/x64/cyberpunk2077_addresses.json" \
    "  --dylib PATH      install Codeware.dylib (chmod 755)" \
    "  --ignored 'JSON'  replace the config.ini 'ignored = [...]' line exactly" \
    "  --config PATH     replace config.ini wholesale" \
    "  --watchdog SEC    kill the game after SEC seconds (default 60)" \
    "  GAME              env override for the game directory"
}

die() { printf 'boot_test: %s\n' "$*" >&2; exit 1; }

while [[ $# -gt 0 ]]; do
  case "$1" in
    --tag)      [[ $# -ge 2 ]] || die "--tag needs a value"; TAG="$2"; shift 2 ;;
    --db)       [[ $# -ge 2 ]] || die "--db needs a value"; DB_SRC="$2"; shift 2 ;;
    --dylib)    [[ $# -ge 2 ]] || die "--dylib needs a value"; DYLIB_SRC="$2"; shift 2 ;;
    --config)   [[ $# -ge 2 ]] || die "--config needs a value"; CONFIG_SRC="$2"; shift 2 ;;
    --ignored)  [[ $# -ge 2 ]] || die "--ignored needs a value"; IGNORED_JSON="$2"; shift 2 ;;
    --watchdog) [[ $# -ge 2 ]] || die "--watchdog needs a value"; WATCHDOG="$2"; shift 2 ;;
    -h|--help)  usage; exit 0 ;;
    *)          die "unknown argument: $1 (try --help)" ;;
  esac
done

[[ -n "$TAG" ]] || { usage >&2; die "--tag NAME is required"; }
[[ "$WATCHDOG" =~ ^[0-9]+$ ]] || die "--watchdog must be a non-negative integer"
[[ -x "$BINARY" ]] || die "game binary missing or not executable: $BINARY"
[[ -f "$DB_PATH" ]] || die "DB missing: $DB_PATH"
[[ -f "$CONFIG_PATH" ]] || die "config.ini missing: $CONFIG_PATH"
for pair in "db:$DB_SRC" "dylib:$DYLIB_SRC" "config:$CONFIG_SRC"; do
  name="${pair%%:*}"; src="${pair#*:}"
  [[ -z "$src" || -f "$src" ]] || die "--$name source not found: $src"
done

TS="$(date +%Y%m%d-%H%M%S)"
SAFE_TAG="$(printf '%s' "$TAG" | tr -c 'A-Za-z0-9._-' '_')"
BKP_DIR="/tmp/cp2077-boot-${SAFE_TAG}-${TS}"
mkdir -p "$BKP_DIR" "$ROOT/out" || die "cannot create $BKP_DIR or $ROOT/out"

sha() { shasum -a 256 "$1" 2>/dev/null | awk '{print $1}'; }

DB_BKP=""; CONFIG_BKP=""; DYLIB_BKP=""
DB_SHA=""; CONFIG_SHA=""; DYLIB_SHA=""
HAVE_DB=0; HAVE_CONFIG=0; HAVE_DYLIB=0; DYLIB_CREATED=0

backup_file() {
  # $1=source $2=backup-name ; echoes nothing, sets globals by name
  local src="$1" name="$2"
  cp -p "$src" "$BKP_DIR/$name" || die "backup failed: $src"
}

backup_file "$DB_PATH" "addresses.json"
DB_BKP="$BKP_DIR/addresses.json"; DB_SHA="$(sha "$DB_PATH")"; HAVE_DB=1

backup_file "$CONFIG_PATH" "config.ini"
CONFIG_BKP="$BKP_DIR/config.ini"; CONFIG_SHA="$(sha "$CONFIG_PATH")"; HAVE_CONFIG=1

if [[ -n "$DYLIB_SRC" && -f "$CODEWARE_PATH" ]]; then
  backup_file "$CODEWARE_PATH" "Codeware.dylib"
  DYLIB_BKP="$BKP_DIR/Codeware.dylib"; DYLIB_SHA="$(sha "$CODEWARE_PATH")"; HAVE_DYLIB=1
elif [[ -n "$DYLIB_SRC" ]]; then
  DYLIB_CREATED=1
fi

printf 'backup dir: %s\n' "$BKP_DIR" >&2
printf 'pre sha256: db=%s config=%s dylib=%s\n' \
  "${DB_SHA:-none}" "${CONFIG_SHA:-none}" "${DYLIB_SHA:-none}" >&2

restore_one() {
  # $1=label $2=backup $3=dest $4=pre-sha
  local label="$1" bkp="$2" dest="$3" want="$4" got
  if [[ ! -f "$bkp" ]]; then
    printf 'RESTORE_FAILED %s (no backup)\n' "$label"
    return 1
  fi
  if cp -p "$bkp" "$dest"; then
    got="$(sha "$dest")"
    if [[ "$got" == "$want" ]]; then
      printf 'RESTORED %s %s\n' "$label" "$dest"
      return 0
    fi
    printf 'RESTORE_FAILED %s sha mismatch (want %s got %s)\n' "$label" "$want" "$got"
    return 1
  fi
  printf 'RESTORE_FAILED %s (copy failed)\n' "$label"
  return 1
}

RESTORE_RC=0
FINAL_RC=1
restore_all() {
  trap - EXIT
  if [[ "$HAVE_DYLIB" -eq 1 ]]; then
    restore_one "Codeware.dylib" "$DYLIB_BKP" "$CODEWARE_PATH" "$DYLIB_SHA" || RESTORE_RC=1
  elif [[ "$DYLIB_CREATED" -eq 1 ]]; then
    if rm -f "$CODEWARE_PATH"; then
      printf 'RESTORED Codeware.dylib (removed newly created file)\n'
    else
      printf 'RESTORE_FAILED Codeware.dylib (could not remove created file)\n'
      RESTORE_RC=1
    fi
  fi
  if [[ "$HAVE_CONFIG" -eq 1 ]]; then
    restore_one "config.ini" "$CONFIG_BKP" "$CONFIG_PATH" "$CONFIG_SHA" || RESTORE_RC=1
  fi
  if [[ "$HAVE_DB" -eq 1 ]]; then
    restore_one "addresses.json" "$DB_BKP" "$DB_PATH" "$DB_SHA" || RESTORE_RC=1
  fi
  [[ "$RESTORE_RC" -eq 0 ]] && printf 'RESTORE_OK\n'
  if [[ "$RESTORE_RC" -ne 0 ]]; then
    exit 1
  fi
  exit "$FINAL_RC"
}
trap restore_all EXIT

# --- install only what was provided ---------------------------------------
if [[ -n "$DB_SRC" && ! "$DB_SRC" -ef "$DB_PATH" ]]; then
  cp -p "$DB_SRC" "$DB_PATH" || die "failed to install DB: $DB_SRC"
  printf 'installed db: %s\n' "$DB_PATH" >&2
fi

if [[ -n "$DYLIB_SRC" && ! "$DYLIB_SRC" -ef "$CODEWARE_PATH" ]]; then
  cp -p "$DYLIB_SRC" "$CODEWARE_PATH" || die "failed to install dylib: $DYLIB_SRC"
  chmod 755 "$CODEWARE_PATH" || die "failed to chmod $CODEWARE_PATH"
  printf 'installed dylib: %s\n' "$CODEWARE_PATH" >&2
elif [[ -n "$DYLIB_SRC" ]]; then
  chmod 755 "$CODEWARE_PATH" || die "failed to chmod $CODEWARE_PATH"
fi

if [[ -n "$CONFIG_SRC" && ! "$CONFIG_SRC" -ef "$CONFIG_PATH" ]]; then
  cp -p "$CONFIG_SRC" "$CONFIG_PATH" || die "failed to install config: $CONFIG_SRC"
  printf 'installed config: %s\n' "$CONFIG_PATH" >&2
elif [[ -n "$IGNORED_JSON" ]]; then
  python3 - "$CONFIG_PATH" "$IGNORED_JSON" <<'PY' || die "failed to replace ignored line"
import re, sys
path, value = sys.argv[1], sys.argv[2]
with open(path, "r", encoding="utf-8") as fh:
    text = fh.read()
new, count = re.subn(r"(?m)^ignored\s*=.*$", "ignored = " + value, text, count=1)
if count != 1:
    sys.exit("no 'ignored = [...]' line found in " + path)
with open(path, "w", encoding="utf-8") as fh:
    fh.write(new)
PY
  printf 'set ignored line: %s\n' "$IGNORED_JSON" >&2
fi

# --- boot: vanilla blob, RED4ext only --------------------------------------
BOOT_LOG="$ROOT/out/boot-$TAG.log"
cd "$GAME" || die "cannot cd to game dir: $GAME"
printf 'booting: %s (watchdog %ss)\n' "$BINARY" "$WATCHDOG" >&2

(
  sleep "$WATCHDOG"
  pkill -f "Cyberpunk2077.app/Contents/MacOS/Cyberpunk2077" 2>/dev/null || true
) &
WD_PID=$!

env DYLD_INSERT_LIBRARIES="$GAME/red4ext/RED4ext.dylib" \
    DYLD_FORCE_FLAT_NAMESPACE=1 \
    "$BINARY" -skipStartScreen > "$BOOT_LOG" 2>&1
rc=$?

kill "$WD_PID" 2>/dev/null || true
wait "$WD_PID" 2>/dev/null || true

printf 'rc=%s\n' "$rc"
printf 'boot log: %s\n' "$BOOT_LOG"

NEWEST_LOG="$(ls -t "$LOADER_LOG_DIR"/red4ext-*.log 2>/dev/null | head -n 1)"
if [[ -n "$NEWEST_LOG" ]]; then
  printf 'loader log: %s\n' "$NEWEST_LOG"
else
  printf 'loader log: (none found under %s)\n' "$LOADER_LOG_DIR"
fi

# Classifier is read-only; the EXIT trap restores the game files afterwards.
( cd "$ROOT" && GAME="$GAME" python3 tools/classify_boot.py --tag "$TAG" --rc "$rc" )
classify_rc=$?

FINAL_RC=$classify_rc
exit "$classify_rc"
