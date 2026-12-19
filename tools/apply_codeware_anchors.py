#!/usr/bin/env python3
"""Merge the derived Codeware gate anchors into data/anchors.json.

  apply_codeware_anchors.py [--anchors data/anchors.json]

Sources (highest priority first): out/codeware_rows_final.json rows with epic_offset,
out/extra_rows_final2.json + out/extra_rows_m{1,2,3,4}.json resolved entries, then
out/c_proposals2.json for any of the 111 requirement hashes still missing.

These entries exist so the installed loader's address gate accepts Codeware. The
standard Codeware resolves through its own embedded table (out/codeware_rows_final.json);
it never reads this DB, and TweakXL/ArchiveXL use none of these hashes.
"""
import argparse
import json
from pathlib import Path

DATA_SEG3 = {"2890273101": "3:0x1dbf888"}


def normalize(hash_str: str, off: str) -> str:
    """Coerce an offset to the project's `seg:0xHEX` form."""
    if not off:
        return off
    off = str(off).strip()
    if ":" in off:
        seg, val = off.split(":", 1)
        return f"{seg}:0x{int(val, 16):x}"
    if hash_str in DATA_SEG3:
        return DATA_SEG3[hash_str]
    return f"1:0x{int(off, 16):x}"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--anchors", type=Path, default=Path("data/anchors.json"))
    ap.add_argument("--requirements", type=Path, default=Path("data/codeware_requirements.json"))
    a = ap.parse_args()

    anchors = json.loads(a.anchors.read_text())
    best = {}
    try:
        for r in json.loads(Path("out/codeware_rows_final.json").read_text())["rows"]:
            if r.get("epic_offset"):
                best[str(r["hash"])] = r["epic_offset"]
    except FileNotFoundError:
        pass
    for f in ("out/extra_rows_final2.json", "out/extra_rows_m1.json", "out/extra_rows_m2.json",
              "out/extra_rows_m3.json", "out/extra_rows_m4.json"):
        try:
            for r in json.loads(Path(f).read_text()).get("resolved", []):
                best.setdefault(str(r["hash"]), r.get("offset"))
        except FileNotFoundError:
            pass
    cp = {str(i["hash"]): i.get("offset") for i in json.loads(Path("out/c_proposals2.json").read_text())["items"]}
    req = [str(i["hash"]) for i in json.loads(a.requirements.read_text())["items"]]

    added = updated = 0
    for h in req:
        off = normalize(h, best.get(h) or cp.get(h))
        if not off or off.endswith("0x0") or off == "0":
            continue
        if h in anchors:
            if anchors[h] != off:
                anchors[h] = off
                updated += 1
        else:
            anchors[h] = off
            added += 1
    a.anchors.write_text(json.dumps(anchors, indent=1) + "\n")
    print(f"anchors: {len(anchors)} (added {added}, updated {updated}); sources: best={len(best)} c_proposals2={len(cp)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
