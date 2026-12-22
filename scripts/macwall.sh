#!/bin/bash
# MACWALL-TUI launcher — builds the TUI on first run, then execs it from the repo root.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
BIN="$ROOT/tui/target/release/macwall-tui"

if [[ ! -x "$BIN" || -n "$(find "$ROOT/tui/src" "$ROOT/tui/Cargo.toml" -newer "$BIN" 2>/dev/null | head -1)" ]]; then
  if ! command -v cargo >/dev/null 2>&1; then
    if [[ -x "$BIN" ]]; then
      echo "macwall-tui: cargo not found; using the existing prebuilt binary at $BIN" >&2
    else
      echo "macwall-tui: Rust (cargo) is required to build the TUI." >&2
      echo "  install Rust from https://rustup.rs and re-run, or provide a prebuilt binary at $BIN" >&2
      exit 1
    fi
  else
    # Sources are newer than the binary: rebuild (~20 s on Apple silicon).
    # Cargo's progress goes to stderr so a rebuild never looks like a hang.
    echo "macwall-tui: sources changed, building release binary (about 20 s)…" >&2
    (cd "$ROOT/tui" && cargo build --release 1>&2)
  fi
fi

exec "$BIN" --repo "$ROOT" "$@"
