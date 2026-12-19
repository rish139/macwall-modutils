#!/usr/bin/env python3
"""Merge derived Epic anchors into data/anchors.json from out/c_proposals2.json.

  apply_proposals.py [--proposals out/c_proposals2.json] [--anchors data/anchors.json]
                     [--min-confidence low] [--dry-run]

Every proposal is an exact LC_FUNCTION_STARTS (or a segment 2/3 data anchor).
Existing verified anchors are never overwritten. Run tools/build_db.py afterwards.
"""
import argparse
import json
from pathlib import Path

ORDER = {"high": 0, "medium": 1, "low": 2, "none": 3}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--proposals", type=Path, default=Path("out/c_proposals2.json"))
    ap.add_argument("--anchors", type=Path, default=Path("data/anchors.json"))
    ap.add_argument("--min-confidence", choices=("high", "medium", "low"), default="low")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()

    doc = json.loads(a.proposals.read_text())
    items = doc["items"] if isinstance(doc, dict) else doc
    anchors = json.loads(a.anchors.read_text())
    before = len(anchors)

    added, skipped, conflicts = [], [], []
    for it in items:
        h, off, conf = str(it["hash"]), it.get("offset"), it.get("confidence", "none")
        if not off or ORDER.get(conf, 3) > ORDER[a.min_confidence]:
            skipped.append((h, conf, "no offset or below threshold"))
            continue
        if h in anchors:
            if anchors[h] != off:
                conflicts.append((h, anchors[h], off))
            continue
        anchors[h] = off
        added.append((h, it.get("name", ""), off, conf))

    print(f"before={before} added={len(added)} skipped={len(skipped)} conflicts={len(conflicts)} after={len(anchors)}")
    for h, old, new in conflicts:
        print(f"  CONFLICT {h}: existing {old} != proposed {new} (kept existing)")
    if not a.dry_run:
        a.anchors.write_text(json.dumps(anchors, indent=1) + "\n")
        print(f"wrote {a.anchors}")
    else:
        print("dry-run: not written")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
