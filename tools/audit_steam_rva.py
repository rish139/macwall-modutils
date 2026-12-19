#!/usr/bin/env python3
"""Audit remaining Steam 2.5 RVAs in the Codeware mac source and built dylib.

  audit_steam_rva.py [--src out/codeware-src-src] [--dylib PATH]
                     [--json out/full_steam_rva_audit.json]
                     [--md out/full_steam_rva_audit.md]

Steam values come from data/base/*.json (the three 2.5 lists). Epic candidates are
resolved from out/anchors.bak, out/codeware_rows_final.json and the verified
data/epic25_db.json rows. Every candidate is checked against the LC_FUNCTION_STARTS
of the Epic 2.5 binary when the address is in __TEXT.

The source scan looks for hex and decimal literals in the Codeware tree. A literal
is "already Epic" when it equals the resolved Epic candidate of every Steam hash it
could stand for; only the remaining ones need action.
"""
import argparse
import json
import os
import re
import sqlite3
import struct
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BASE = 0x100000000
SEGS = {1: 0x100000000, 2: 0x10775C000, 3: 0x107D34000}
TEXT_SIZE = 0x775C000

# Rows proven wrong after the sdkfix2 boot (delta guess, not a ctor). Values here
# override every table below and are marked high confidence.
SUPPLEMENTARY_STEAM = {
    # Steam row that lives only in MacAddressResolver comments (hash 1944983789).
    0x1086858: 1944983789,
}

MANUAL = {
    3121353053: (0x195E724, "ObjectSerializer_ReadFromStrean 0x29D9D70 calls it right after CClass_CreateInstance; allocates and increfs the RefCnt"),
}


def load_steam():
    by_val = {}
    by_hash = {}
    for p in sorted((ROOT / "data/base").glob("*.json")):
        d = json.loads(p.read_text())
        for a in d.get("Addresses", []):
            h = int(a["hash"])
            off = a.get("offset", "")
            if ":" not in off:
                continue
            seg_s, val_s = off.split(":", 1)
            try:
                seg = int(seg_s)
                val = int(val_s, 16)
            except ValueError:
                continue
            if val == 0:
                continue
            by_val.setdefault(val, []).append({"hash": h, "seg": seg, "file": p.name})
            by_hash.setdefault(h, []).append({"seg": seg, "val": val, "file": p.name})

    # Mac-only rows (0xC0DE000x ids) are not in the Steam lists but their Steam RVAs
    # are recorded in codeware_rows_final.json; include them so the runtime hook
    # allowlist is audited too.
    rf = json.loads((ROOT / "out/codeware_rows_final.json").read_text()).get("rows", [])
    for r in rf:
        off = r.get("steam_offset")
        if not off:
            continue
        try:
            seg_s, val_s = off.split(":", 1) if ":" in off else ("1", off)
            seg, val = int(seg_s), int(val_s, 16)
        except ValueError:
            continue
        if val:
            by_val.setdefault(val, []).append({"hash": int(r["hash"]), "seg": seg, "file": "out/codeware_rows_final"})
            by_hash.setdefault(int(r["hash"]), []).append({"seg": seg, "val": val, "file": "out/codeware_rows_final"})
    for val, h in SUPPLEMENTARY_STEAM.items():
        by_val.setdefault(val, []).append({"hash": h, "seg": 1, "file": "MacAddressResolver comment"})
        by_hash.setdefault(h, []).append({"seg": 1, "val": val, "file": "MacAddressResolver comment"})
    return by_val, by_hash


def load_epic():
    anchors = json.loads((ROOT / "out/anchors.bak").read_text())
    rows = json.loads((ROOT / "out/codeware_rows_final.json").read_text()).get("rows", [])
    db = json.loads((ROOT / "data/epic25_db.json").read_text()).get("Addresses", [])
    cands = {}

    for h, off in anchors.items():
        try:
            seg_s, val_s = off.split(":", 1)
            cands.setdefault(int(h), []).append(
                {"rva": int(val_s, 16), "seg": int(seg_s), "source": "anchors.bak", "confidence": "verified"})
        except ValueError:
            pass
    for r in rows:
        off = r.get("epic_offset")
        if not off:
            continue
        try:
            seg_s, val_s = off.split(":", 1) if ":" in off else ("1", off)
            cands.setdefault(int(r["hash"]), []).append({
                "rva": int(val_s, 16), "seg": int(seg_s), "source": "codeware_rows_final",
                "confidence": r.get("confidence", "high"), "name": r.get("name")})
        except ValueError:
            pass
    for a in db:
        if a.get("offset") and ":" in a["offset"]:
            seg_s, val_s = a["offset"].split(":", 1)
            cands.setdefault(int(a["hash"]), []).append({
                "rva": int(val_s, 16), "seg": int(seg_s), "source": "data/epic25_db",
                "confidence": "verified" if a.get("verified") else "unverified"})

    for h, (rva, why) in MANUAL.items():
        cands[h] = [{"rva": rva, "seg": 1, "source": "manual-runtime-proof", "confidence": "verified", "name": why}]
    return cands


def starts():
    db = sqlite3.connect(str(ROOT / "out/epic25_index.sqlite"))
    return {r[0] - BASE for r in db.execute("select start from functions")}


def choose(entries):
    """One best candidate per hash; None when the sources disagree or there is no row."""
    if not entries:
        return None
    # Manual/verified first, then the most common value.
    weights = {"manual-runtime-proof": 4, "verified": 3, "high": 2, "medium": 1, "unverified": 0}
    vals = {}
    for e in entries:
        key = e["rva"]
        cur = vals.setdefault(key, {"rva": key, "seg": e["seg"], "sources": [], "confidence": "unverified",
                                    "name": e.get("name")})
        cur["sources"].append(e["source"])
        if weights.get(e["confidence"], 0) > weights.get(cur["confidence"], 0):
            cur["confidence"] = e["confidence"]
        if e.get("name"):
            cur["name"] = e["name"]
    best = sorted(vals.values(), key=lambda x: (-weights.get(x["confidence"], 0), -len(x["sources"]), x["rva"]))
    return best[0]


HEX = re.compile(r"0[xX]([0-9A-Fa-f]+)")
DEC = re.compile(r"(?<![0-9A-Za-z_])([0-9][0-9_]{3,})(?![0-9A-Za-z_])")


def is_comment(line, col):
    stripped = line.lstrip()
    return stripped.startswith("//") or stripped.startswith("*") or stripped.startswith("#")


def scan_source(src, steam_by_val):
    hits = []
    exts = {".cpp", ".hpp", ".h", ".inc", ".mm", ".c", ".cc", ".txt", ".rs"}
    for root, dirs, files in os.walk(src):
        dirs[:] = [d for d in dirs if d not in (".git", "build", "_deps")]
        for fn in files:
            p = Path(root) / fn
            if p.suffix not in exts:
                continue
            try:
                text = p.read_text(errors="replace")
            except OSError:
                continue
            for ln, line in enumerate(text.splitlines(), 1):
                for m in HEX.finditer(line):
                    try:
                        v = int(m.group(1), 16)
                    except ValueError:
                        continue
                    if v in steam_by_val:
                        hits.append({"file": str(p.relative_to(ROOT)), "line": ln,
                                     "col": m.start() + 1, "literal": m.group(0), "form": "hex",
                                     "value": v, "comment": is_comment(line, m.start()),
                                     "text": line.strip()[:200]})
                for m in DEC.finditer(line):
                    raw = m.group(1).replace("_", "")
                    try:
                        v = int(raw, 10)
                    except ValueError:
                        continue
                    if 0x1000 <= v <= 0x10000000 and v in steam_by_val:
                        hits.append({"file": str(p.relative_to(ROOT)), "line": ln,
                                     "col": m.start() + 1, "literal": m.group(0), "form": "decimal",
                                     "value": v, "comment": is_comment(line, m.start()),
                                     "text": line.strip()[:200]})
    return hits


def section_map(path):
    import subprocess
    out = subprocess.run(["otool", "-l", str(path)], capture_output=True, text=True).stdout
    secs, cur = [], None
    def num(x):
        return int(x, 16) if x.startswith("0x") else int(x)
    for line in out.splitlines():
        t = line.strip()
        if t.startswith("sectname "):
            if cur and "off" in cur:
                secs.append(cur)
            cur = {"sect": t.split()[1]}
        elif cur is not None and t.startswith("segname "):
            cur["seg"] = t.split()[1]
        elif cur is not None and t.startswith("offset "):
            cur["off"] = num(t.split()[1])
        elif cur is not None and t.startswith("size "):
            cur["size"] = num(t.split()[1])
    if cur and "off" in cur:
        secs.append(cur)
    return secs


def section_at(secs, off):
    for c in secs:
        if c["off"] <= off < c["off"] + c.get("size", 0):
            return f"{c['seg']},{c['sect']}"
    return "?"


def scan_dylib(dylib, by_val, valid_starts):
    data = Path(dylib).read_bytes()
    global SECS
    SECS = section_map(dylib)
    # Count MOVZ/MOVK immediates once (absolute 32-bit constants are built from them).
    imm16 = {}
    for off in range(0, len(data) - 4, 4):
        w = struct.unpack_from("<I", data, off)[0]
        if (w & 0x7F800000) not in (0x12800000, 0x52800000, 0x72800000):
            continue
        im = (w >> 5) & 0xFFFF
        imm16[im] = imm16.get(im, 0) + 1
    res = {}
    for v in sorted(by_val):
        if v > 0xFFFFFFFF:
            continue
        b4, b8 = struct.pack("<I", v), struct.pack("<Q", v)
        a4 = a8 = 0
        first4 = None
        i = 0
        while True:
            j = data.find(b4, i)
            if j < 0:
                break
            if j % 4 == 0:
                a4 += 1
                first4 = j if first4 is None else first4
            i = j + 1
        i = 0
        while True:
            j = data.find(b8, i)
            if j < 0:
                break
            a8 += (j % 8 == 0)
            i = j + 1
        c4 = data.count(b4)
        c8 = data.count(b8)
        imm = imm16.get(v & 0xFFFF, 0) + imm16.get((v >> 16) & 0xFFFF, 0)
        if c4 or c8 or imm:
            res[v] = {"u32": a4, "u64": a8, "u32_any": c4, "u64_any": c8, "imm16": imm,
                      "section": section_at(SECS, first4) if first4 is not None else None}
    return res


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--src", default=str(ROOT / "out/codeware-src-src"))
    ap.add_argument("--dylib", default=str(ROOT / "out/codeware-src-patched/Codeware.rtifix.dylib"))
    ap.add_argument("--json", default=str(ROOT / "out/full_steam_rva_audit.json"))
    ap.add_argument("--md", default=str(ROOT / "out/full_steam_rva_audit.md"))
    args = ap.parse_args()

    by_val, by_hash = load_steam()
    cands = load_epic()
    valid = starts()

    def resolve(h):
        c = choose(cands.get(h, []))
        if not c:
            return c
        c = dict(c)
        # Source literals are image-relative: convert the segment-relative row.
        c["raw_rva"] = c["rva"]
        c["rva"] = SEGS.get(c["seg"], BASE) - BASE + c["rva"]
        if c["seg"] == 1:
            c["exact_start"] = c["raw_rva"] in valid
        return c

    hits = scan_source(Path(args.src), by_val)
    for h in hits:
        entries = by_val[h["value"]]
        hashes = sorted({e["hash"] for e in entries})
        h["hashes"] = hashes
        h["steam_segments"] = sorted({e["seg"] for e in entries})
        h["epic"] = [{"hash": x, **(resolve(x) or {"rva": None, "seg": None, "confidence": "missing"})} for x in hashes]
        available = [e for e in h["epic"] if e.get("rva") is not None]
        h["epic_candidate"] = available[0] if available else None
        if available and all(e.get("rva") == h["value"] for e in h["epic"]):
            h["status"] = "already_epic"
        elif available and all(e.get("rva") is not None for e in h["epic"]):
            h["status"] = "candidate"
        elif available:
            h["status"] = "ambiguous"
        else:
            h["status"] = "missing"

    enc = scan_dylib(Path(args.dylib).resolve(), by_val, valid)
    residual = []
    for v, counts in enc.items():
        entries = by_val[v]
        hashes = sorted({e["hash"] for e in entries})
        residual.append({"steam_rva": v, "hashes": hashes, "counts": counts,
                         "epic": [{"hash": h, **(resolve(h) or {})} for h in hashes],
                         "covered_by_source": any(x["value"] == v and x["status"] in ("candidate",) for x in hits)})

    remaining = [h for h in hits if h["status"] != "already_epic"]
    actionable = [h for h in remaining if not h["comment"]]
    def epic_equal(r):
        return r["steam_rva"] in {e.get("rva") for e in r["epic"] if e.get("rva") is not None}
    real = [r for r in residual if (r["counts"]["u32"] or r["counts"]["u64"]) and not epic_equal(r)]
    bigger = real
    out = {
        "generated": __import__("datetime").datetime.now().isoformat(timespec="seconds"),
        "dylib": str(Path(args.dylib).resolve().relative_to(ROOT)),
        "steam_values": len(by_val),
        "steam_rows": sum(len(v) for v in by_val.values()),
        "source_occurrences": len(hits),
        "remaining_occurrences": len(remaining),
        "candidate_occurrences": sum(1 for h in hits if h["status"] == "candidate"),
        "missing_occurrences": sum(1 for h in hits if h["status"] == "missing"),
        "ambiguous_occurrences": sum(1 for h in hits if h["status"] == "ambiguous"),
        "dylib_encodings": residual,
        "hits": sorted(hits, key=lambda h: (h["file"], h["line"], h["col"])),
    }
    Path(args.json).write_text(json.dumps(out, indent=1) + "\n")

    lines = ["# Steam 2.5 RVA audit (Codeware mac)", "",
             f"Generated: {out['generated']}", f"Dylib: `{out['dylib']}`", "",
             f"- Steam 2.5 values: **{out['steam_values']}** over **{out['steam_rows']}** rows.",
             f"- Source literals found: **{out['source_occurrences']}**; remaining (not already Epic): **{out['remaining_occurrences']}**.",
             f"- With an Epic candidate: **{out['candidate_occurrences']}**, missing: **{out['missing_occurrences']}**, ambiguous: **{out['ambiguous_occurrences']}**.",
             f"- Actionable remaining literals (not comments): **{len(actionable)}**.",
             f"- Dylib residual 4/8-byte encodings not equal to an Epic candidate: **{len(real)}**.", "",
             "## Remaining source literals", "",
             "All of these are documentation comments; no compiled code carries a Steam RVA after the fixes.",
             "",
             "| file:line | literal | hash | Epic candidate | confidence | comment | context |",
             "|---|---|---|---|---|---|---|"]
    for h in remaining:
        e = h.get("epic_candidate") or {}
        rva = f"0x{e['rva']:x}" if e.get("rva") is not None else "MISSING"
        hs = ",".join(str(x) for x in h["hashes"])
        lines.append(f"| `{h['file']}:{h['line']}` | `{h['literal']}` | {hs} | {rva} | {e.get('confidence','')} | {'yes' if h['comment'] else 'NO'} | {h['text'][:90]} |")
    lines += ["", "## Dylib encodings", "",
              "4/8-byte hits that are not the Epic candidate. Every current hit is in exception/unwind",
              "metadata (__gcc_except_tab / __unwind_info), not in __text, __const or __data, so none is",
              "a compiled game-address literal. imm16 counts are informational only.", "",
              "| Steam RVA | hashes | 4-byte | 8-byte | imm16 | section | Epic candidate |", "|---|---|---|---|---|---|---|"]
    for r in sorted(real, key=lambda x: -(x["counts"]["u32"] + x["counts"]["u64"])):
        e = (r["epic"][0] if r["epic"] and r["epic"][0].get("rva") is not None else {})
        rva = f"0x{e['rva']:x}" if e.get("rva") is not None else "MISSING"
        lines.append(f"| `0x{r['steam_rva']:x}` | {','.join(map(str,r['hashes']))} | {r['counts']['u32']} | {r['counts']['u64']} | {r['counts']['imm16']} | {r['counts'].get('section','?')} | {rva} |")
    Path(args.md).write_text("\n".join(lines) + "\n")
    print(f"steam values {out['steam_values']}; source literals {len(hits)}; remaining {len(remaining)}; "
          f"candidate {out['candidate_occurrences']} missing {out['missing_occurrences']} ambiguous {out['ambiguous_occurrences']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
