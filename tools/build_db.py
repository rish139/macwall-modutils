#!/usr/bin/env python3
"""Rebuild data/epic25_db.json from the Epic anchors and a Steam-2.5 base DB.

  build_db.py [--anchors data/anchors.json] [--base data/base/jackmaxwil_steam_2.5.0.json]
              [--out data/epic25_db.json]

Rule: every hash in anchors.json becomes verified with its Epic offset; every other
entry inherited from the base DB is kept but marked unverified, so the loader's
verified-only gate refuses it. The output UUID is the Epic 2.5.0 Mach-O UUID.
"""
import argparse
import json
from pathlib import Path

EPIC_UUID = "C2BDBD51-5F20-3C93-BBC2-8A0A3C7D36D6"
GAME_VERSION = "2.5.0"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--anchors", type=Path, default=Path("data/anchors.json"))
    ap.add_argument("--base", type=Path, default=Path("data/base/jackmaxwil_steam_2.5.0.json"))
    ap.add_argument("--out", type=Path, default=Path("data/epic25_db.json"))
    a = ap.parse_args()

    anchors = json.loads(a.anchors.read_text())
    base = json.loads(a.base.read_text())
    by_hash = {e["hash"]: e for e in base["Addresses"]}

    for h, off in anchors.items():
        if h in by_hash:
            by_hash[h]["offset"] = off
            by_hash[h]["verified"] = True
        else:
            base["Addresses"].append({"hash": h, "offset": off, "verified": True})

    for e in base["Addresses"]:
        if e["hash"] not in anchors:
            e["verified"] = False

    base["uuid"] = EPIC_UUID
    base["game_version"] = GAME_VERSION
    base["stats"] = {
        "total": len(base["Addresses"]),
        "verified": sum(1 for e in base["Addresses"] if e.get("verified")),
    }
    a.out.write_text(json.dumps(base, indent=1))
    print(f"{a.out}: {base['stats']['total']} entries, {base['stats']['verified']} verified, uuid {EPIC_UUID}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
