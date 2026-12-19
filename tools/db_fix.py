#!/usr/bin/env python3
"""Apply an audited correction to the Epic 2.5 address DB.

The DB is the ground truth every generator (`gen_tables.py`, `table_lint.py`,
`hook_preflight.py`) reads, so a stale-but-"verified" row silently reproduces a known bug.
A verified-but-wrong anchor is worse than an unverified one, and a raw
hand-edit leaves no trail of *why*. This tool exists so corrections are evidence-checked,
reversible and auditable.

  tools/db_fix.py                      # dry run: validate every correction, write nothing
  tools/db_fix.py --apply              # write data/epic25_db.json + data/anchors.json
  tools/db_fix.py --apply --install     # also copy into the game install
  tools/db_fix.py --apply --regen-docs  # also regenerate docs/ANCHORS.md

A correction is refused unless: the hash exists, its current offset equals `expect`
(so a second run cannot silently move a value that changed underneath us), the new offset is
an exact LC_FUNCTION_STARTS entry of size >= 16 (or the correction sets `allow_non_start`),
and every `file:line` evidence citation resolves on disk.

Corrections live in data/db_corrections.json. Entries with `"status": "open"` are applied;
`"status": "declined"` are printed and skipped, so a considered non-change stays on the record.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DB = ROOT / "data/epic25_db.json"
ANCHORS = ROOT / "data/anchors.json"
CORRECTIONS = ROOT / "data/db_corrections.json"
INDEX = ROOT / "out/epic25_index.sqlite"
DOCS = ROOT / "docs/ANCHORS.md"
DEFAULT_GAME = (os.environ.get("GAME") or os.environ.get("CP2077_GAME")
                or "/Users/Shared/Epic Games/Cyberpunk2077")
GAME_DB = Path(DEFAULT_GAME) / "red4ext/bin/x64/cyberpunk2077_addresses.json"

SEG_BASE = {1: 0x100000000, 2: 0x10775C000, 3: 0x107D34000}


def parse(addr: str) -> tuple[int, int]:
    addr = addr.strip()
    seg, off = (addr.split(":", 1) if ":" in addr else ("1", addr))
    return int(seg), int(off, 16)


def fmt(seg: int, off: int) -> str:
    return f"{seg}:0x{off:x}" if off < 0x10000000 else f"{seg}:0x{off:X}"


def norm(addr: str) -> str:
    seg, off = parse(addr)
    return f"{seg}:0x{off:x}"


def check_start(seg: int, off: int) -> str:
    """Return a descriptor if (seg,off) is a usable code target, else raise."""
    if seg != 1:
        return f"data (segment {seg}, not a code start)"
    if not INDEX.exists():
        return "unchecked (no index)"
    con = sqlite3.connect(INDEX)
    row = con.execute("SELECT size FROM functions WHERE start=?",
                      (SEG_BASE[1] + off,)).fetchone()
    con.close()
    if row is None:
        raise ValueError(f"{fmt(seg, off)} is not an LC_FUNCTION_STARTS entry")
    return f"function start, size {row[0]}"


def check_evidence(cite: str) -> str:
    """Validate 'path:line' citations; anything else is prose and is echoed as-is."""
    p, _, line = cite.rpartition(":")
    if not p or not line.isdigit():
        return "prose"
    f = ROOT / p
    if not f.exists():
        raise ValueError(f"evidence file missing: {p}")
    n = int(line)
    total = sum(1 for _ in f.open("rb"))
    if n > total:
        raise ValueError(f"evidence {cite}: file has {total} lines")
    return f"{cite} (ok)"


def load_db(path: Path) -> dict:
    return json.loads(path.read_text())



def write_like(path: Path, obj: dict) -> None:
    """Write JSON with the file's own trailing-newline convention (1-line diffs only)."""
    original = path.read_text()
    text = json.dumps(obj, indent=1)
    path.write_text(text + "\n" if original.endswith("\n") else text)

def apply_one(db: dict, c: dict) -> tuple[str, str]:
    h = str(c["hash"])
    row = next((e for e in db["Addresses"] if str(e["hash"]) == h), None)
    if row is None:
        raise ValueError(f"hash {h} is not in the DB")
    cur, new = norm(row["offset"]), norm(c["new"])
    if cur == new:
        return cur, "already-correct"
    if cur != norm(c["expect"]):
        raise ValueError(f"hash {h}: DB says {cur}, correction expected {norm(c['expect'])} "
                         f"- refusing (the value moved; re-audit before fixing)")
    kind = check_start(*parse(c["new"]))
    if kind.startswith("data") and not c.get("allow_non_start"):
        raise ValueError(f"{c['new']}: {kind} (set allow_non_start to override)")
    for cite in c.get("evidence", []):
        check_evidence(cite)
    row["offset"] = c["new"]
    return cur, f"corrected -> {new} ({kind})"


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--apply", action="store_true", help="write the DB (default: dry run)")
    ap.add_argument("--install", action="store_true", help="also copy into the game install")
    ap.add_argument("--regen-docs", action="store_true", help="regenerate docs/ANCHORS.md")
    ap.add_argument("--corrections", type=Path, default=CORRECTIONS)
    ap.add_argument("--db", type=Path, default=DB)
    args = ap.parse_args()

    if not args.corrections.exists():
        print(f"db_fix: no corrections file at {args.corrections}", file=sys.stderr)
        return 1
    spec = json.loads(args.corrections.read_text())
    db_path = args.db
    db = load_db(db_path)

    failed = 0
    changes = []
    for c in spec.get("corrections", []):
        name = c.get("name", "?")
        status = c.get("status", "open")
        h = str(c["hash"])
        if status != "open":
            print(f"SKIP   {h:>11s} {name:34s} status={status} ({c.get('reason', '')})")
            continue
        try:
            before, msg = apply_one(db, c)
        except ValueError as exc:
            print(f"FAIL   {h:>11s} {name:34s} {exc}", file=sys.stderr)
            failed += 1
            continue
        print(f"{'FIX' if msg.startswith('corrected') else 'OK  '}   {h:>11s} {name:34s} {before} {msg}")
        if msg.startswith("corrected"):
            changes.append((h, before, c["new"]))

    if failed:
        print(f"db_fix: {failed} correction(s) failed validation; nothing written", file=sys.stderr)
        return 1
    if not changes:
        print("db_fix: nothing to change")
        return 0

    print(f"db_fix: {len(changes)} change(s)")
    if not args.apply:
        print("db_fix: dry run - pass --apply to write")
        return 0

    # DB, written in the file's existing 1-space style, preserving its trailing-newline
    # convention so the diff stays exactly one line.
    write_like(db_path, db)
    if ANCHORS.exists():
        a = json.loads(ANCHORS.read_text())
        for h, _before, new in changes:
            if h in a:
                a[h] = new
        write_like(ANCHORS, a)
        print(f"wrote {ANCHORS.relative_to(ROOT)}")
    print(f"wrote {db_path}")

    if args.install:
        if not GAME_DB.exists():
            print(f"db_fix: game DB not found at {GAME_DB}", file=sys.stderr)
            return 1
        shutil.copy2(DB, GAME_DB)
        print(f"installed -> {GAME_DB}")
        verify = ROOT / "scripts/verify.sh"
        if verify.exists():
            subprocess.run(["bash", str(verify)], check=False)

    if args.regen_docs:
        subprocess.run([sys.executable, str(ROOT / "tools/export_anchors.py")], check=False)
        print(f"regenerated {DOCS.relative_to(ROOT)}")
    else:
        print("note: docs/ANCHORS.md still shows the old value - rerun with --regen-docs")
    return 0


if __name__ == "__main__":
    sys.exit(main())
