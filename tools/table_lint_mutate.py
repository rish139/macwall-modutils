#!/usr/bin/env python3
"""Mutation test for tools/table_lint.py.

Writes a COPY of a plugin dylib with exactly one `{u32 hash, u32 pad, u64 rva}`
table row's RVA replaced by the Steam 2.5 value for that same hash, re-signs the
copy ad-hoc (so it stays loadable), and prints what it changed.  The linter must
then report that one row as FAIL:steam-residual and nothing else new.

  table_lint_mutate.py --dylib out/Codeware.working.dylib \\
      --out out/infra/Codeware.mutated.dylib [--table-fileoff 0x210f70] \\
      [--row 22] [--value 0x426c760] [--no-sign]

The source dylib is never modified.  Exits non-zero when no mutation was written.
"""
from __future__ import annotations

import argparse
import glob
import hashlib
import json
import shutil
import struct
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SEG_BASE = {1: 0, 2: 0x775C000, 3: 0x7D34000}
GAME_IMAGE_BASE = 0x100000000


def load_steam(steam_dict, db_dir):
    """hash -> [image-relative values] from lane A's dict or the raw Steam DBs."""
    by_hash = {}
    used = []
    for p in sorted(glob.glob(str(Path(db_dir) / "*.json"))) + [
            str(ROOT / "data/backup/steam_db.original.json")]:
        if not Path(p).is_file():
            continue
        n = 0
        for a in json.loads(Path(p).read_text()).get("Addresses", []):
            off = str(a.get("offset", ""))
            if ":" not in off:
                continue
            seg_s, val_s = off.split(":", 1)
            val = int(val_s, 16)
            if val == 0:
                continue
            by_hash.setdefault(int(a["hash"]), []).append(SEG_BASE[int(seg_s)] + val)
            n += 1
        used.append("%s (%d)" % (Path(p).name, n))
    if steam_dict and Path(steam_dict).is_file():
        n = 0
        for key, meta in (json.loads(Path(steam_dict).read_text()).get("values") or {}).items():
            seg_s, val_s = key.split(":", 1) if ":" in key else ("1", key)
            h = str(meta.get("hash", "")).strip()
            try:
                by_hash.setdefault(int(h, 16) if h.lower().startswith("0x") else int(h),
                                   []).append(SEG_BASE[int(seg_s, 0)] + int(val_s, 0))
                n += 1
            except (TypeError, ValueError):
                continue
        used.append("%s (%d)" % (Path(steam_dict).name, n))
    return by_hash, used


def load_epic(db):
    out = {}
    for a in json.loads(Path(db).read_text()).get("Addresses", []):
        off = str(a.get("offset", ""))
        if ":" not in off:
            continue
        seg_s, val_s = off.split(":", 1)
        out[int(a["hash"])] = SEG_BASE[int(seg_s)] + int(val_s, 16)
    return out


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--dylib", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--table-fileoff", default="0x210f70",
                    help="file offset of the row table (default: Codeware MacRows)")
    ap.add_argument("--row", type=int, default=None, help="row index to mutate")
    ap.add_argument("--value", default=None, help="RVA to write (default: that hash's Steam value)")
    ap.add_argument("--db", default=str(ROOT / "data/epic25_db.json"))
    ap.add_argument("--steam-dict", default=str(ROOT / "out/steam_values.json"))
    ap.add_argument("--steam-db-dir", default=str(ROOT / "data/base"))
    ap.add_argument("--index", default=str(ROOT / "out/epic25_index.sqlite"))
    ap.add_argument("--no-sign", action="store_true", help="skip ad-hoc codesign of the copy")
    args = ap.parse_args(argv)

    src = Path(args.dylib)
    dst = Path(args.out)
    if not src.is_file():
        print("mutate: no such dylib: %s" % src, file=sys.stderr)
        return 2
    if src.resolve() == dst.resolve():
        print("mutate: refusing to overwrite the source dylib", file=sys.stderr)
        return 2
    table = int(args.table_fileoff, 0)
    data = bytearray(src.read_bytes())
    steam, steam_sources = load_steam(args.steam_dict, args.steam_db_dir)
    epic = load_epic(args.db)

    import sqlite3
    con = sqlite3.connect("file:%s?mode=ro" % args.index, uri=True) if Path(args.index).is_file() else None

    def func_size(rel):
        if con is None:
            return None
        row = con.execute("select size from functions where start=?",
                          (GAME_IMAGE_BASE + rel,)).fetchone()
        return row[0] if row else None

    pick = None
    if args.row is not None and args.value is not None:
        off = table + args.row * 16
        h, _pad, rva = struct.unpack_from("<IIQ", data, off)
        pick = (args.row, h, rva, int(args.value, 0))
    else:
        for i in range(139):
            off = table + i * 16
            if off + 16 > len(data):
                break
            if args.row is not None and i != args.row:
                continue
            h, _pad, rva = struct.unpack_from("<IIQ", data, off)
            for cand in steam.get(h, []):
                size = func_size(cand)
                if cand == rva or cand == epic.get(h) or not size or size < 16:
                    continue
                pick = (i, h, rva, cand)
                break
            if pick:
                break
    if pick is None:
        print("mutate: no eligible row found (need a Steam value that differs from the "
              "current RVA and is a >=16-byte function start)", file=sys.stderr)
        return 1

    i, h, old, new = pick
    # sanity: the new value must equal this hash's Steam value unless --value was explicit
    print("mutate: row %d at fileoff 0x%x hash=%d (%s)" % (i, table + i * 16, h, hex(h)))
    print("  hash is in the Epic DB: %s (%s)" % (h in epic, "0x%x" % epic[h] if h in epic else "-"))
    print("  steam values for hash: %s" % ", ".join("0x%x" % v for v in steam.get(h, []) or []))
    print("  RVA: 0x%x -> 0x%x" % (old, new))
    print("  new value is a function start of size %s" % func_size(new))

    struct.pack_into("<Q", data, table + i * 16 + 8, new)
    dst.parent.mkdir(parents=True, exist_ok=True)
    dst.write_bytes(bytes(data))
    print("  wrote %s (%d bytes, sha256 %s)" % (dst, len(data),
                                                hashlib.sha256(bytes(data)).hexdigest()))
    print("  source untouched: %s sha256 %s" % (src.name,
                                                hashlib.sha256(src.read_bytes()).hexdigest()))
    if not args.no_sign:
        if shutil.which("codesign") is None:
            print("  codesign not found; copy stays with the original signature")
        else:
            r = subprocess.run(["codesign", "--force", "--sign", "-", str(dst)],
                               capture_output=True, text=True)
            print("  codesign --force --sign - rc=%d%s" % (
                r.returncode, (": " + (r.stdout + r.stderr).strip()) if (r.stdout or r.stderr) else ""))
            v = subprocess.run(["codesign", "-v", str(dst)], capture_output=True, text=True)
            print("  codesign -v rc=%d %s" % (v.returncode, (v.stdout + v.stderr).strip()))
    return 0


if __name__ == "__main__":
    sys.exit(main())
