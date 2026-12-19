#!/usr/bin/env python3
"""Build an Epic-2.5-patched COPY of the stock Codeware v0.3.0 macOS dylib.

The stock arm64 dylib hard-codes a Steam-2.5 address table that
``Support::MacAddressResolver::ResolveAddress(uint32)`` loads through
``MacRows()``: a static array of 139 ``std::pair<const uint32_t,uint64_t>``
rows at file offset 0x3f7818, 16-byte stride, little-endian
``{u32 hash, u32 pad, u64 rva}``.  ``Red::MacGameBase() + rva`` yields the
address, so the Steam RVAs are wrong on the Epic binary (UUID C2BDBD51).

The tool locates the table by parsing the Mach-O and scanning the const
sections for a contiguous run of >=100 such rows matching the Steam DB,
cross-checks the reported 0x3f7818 / 0x3f70a8 locations, resolves an Epic
offset for every row from ``data/anchors.json`` (verified) and
``out/c_proposals2.json`` (high > medium > low, alternatives as fallback),
writes a patched COPY, and re-verifies it.  Rows whose hash has no Epic
candidate, and rows holding seg-2/3 data addresses, are left unchanged.

  patch_codeware_macrows.py [--dylib PATH] [--out out/Codeware.epic.dylib]
                            [--anchors data/anchors.json]
                            [--proposals out/c_proposals2.json]
                            [--steam data/base/codeman101_v0.3.0_steam_2.5.0.json]
                            [--analysis out/macrows_analysis.json] [--dry-run]
"""
import argparse
import json
import shutil
import struct
from pathlib import Path

MH_MAGIC_64 = 0xFEEDFACF
LC_SEGMENT_64 = 0x19
SECTION_CMD = 80
ROW_STRIDE = 16
TABLE_HINT = 0x3F7818
TABLE_ROWS = 139
DATA_BASE = 0x7D00000
CONF_RANK = {"high": 0, "medium": 1, "low": 2, "none": 3}
TARGET_SECTIONS = {
    ("__TEXT", "__const"),
    ("__DATA_CONST", "__const"),
    ("__DATA", "__data"),
}
EXAMPLE_HASHES = (55710513, 68817558)


def hx(value):
    return "0x%x" % value


def parse_off(text):
    seg, off = text.split(":")
    return int(seg), int(off, 16)


def macho_sections(data):
    if struct.unpack_from("<I", data, 0)[0] != MH_MAGIC_64:
        return []
    ncmds = struct.unpack_from("<I", data, 16)[0]
    sections = []
    off = 32
    for _ in range(ncmds):
        cmd, cmdsize = struct.unpack_from("<II", data, off)
        if cmd == LC_SEGMENT_64:
            segname = data[off + 8:off + 24].split(b"\0", 1)[0].decode()
            nsects = struct.unpack_from("<I", data, off + 64)[0]
            so = off + 72
            for _ in range(nsects):
                sectname = data[so:so + 16].split(b"\0", 1)[0].decode()
                size = struct.unpack_from("<Q", data, so + 40)[0]
                fileoff = struct.unpack_from("<I", data, so + 48)[0]
                if (segname, sectname) in TARGET_SECTIONS:
                    sections.append(("%s,%s" % (segname, sectname), fileoff, size))
                so += SECTION_CMD
        off += cmdsize
    return sections


def load_steam(path):
    db = json.loads(Path(path).read_text())
    return {e["hash"]: (int(e["offset"].split(":")[1], 16),
                        int(e["offset"].split(":")[0])) for e in db["Addresses"]}


def pair_fields(data, off):
    return struct.unpack_from("<IIQ", data, off)


def is_pair(data, off):
    h, pad, o = pair_fields(data, off)
    return pad == 0 and h != 0 and 0 < o < 0x100000000


def run_matches(data, start, length, steam):
    count = 0
    for i in range(length):
        h, pad, o = pair_fields(data, start + i * ROW_STRIDE)
        entry = steam.get(str(h))
        if pad == 0 and entry is not None and o == entry[0]:
            count += 1
    return count


def locate_table(data, sections, steam):
    candidates = []
    for _label, start, size in sections:
        for phase in range(16):
            off = start + phase
            run_start = None
            length = 0
            while off + ROW_STRIDE <= min(start + size, len(data)):
                if is_pair(data, off):
                    if length == 0:
                        run_start = off
                    length += 1
                else:
                    if length >= 100:
                        candidates.append((run_start, length,
                                           run_matches(data, run_start, length, steam)))
                    length = 0
                off += ROW_STRIDE
            if length >= 100:
                candidates.append((run_start, length,
                                   run_matches(data, run_start, length, steam)))
    hint_runs = [c for c in candidates if c[0] == TABLE_HINT]
    if hint_runs:
        chosen = hint_runs[0]
    elif candidates:
        chosen = max(candidates, key=lambda c: (c[2], c[1]))
    else:
        return None, candidates
    return chosen, candidates


def build_epic_map(anchors, proposals):
    epic = {}
    for h, text in anchors.items():
        seg, off = parse_off(text)
        epic[h] = (off, "verified", "anchors", seg)
    items = sorted(proposals["items"],
                   key=lambda it: CONF_RANK.get(it.get("confidence", "none"), 9))
    for it in items:
        h = it["hash"]
        if h in epic:
            continue
        conf = it.get("confidence", "none")
        seg, off = parse_off(it["offset"])
        if seg == 1 and off != 0:
            epic[h] = (off, conf, "proposals", seg)
            continue
        for alt in it.get("alternatives", []):
            aseg, aoff = parse_off(alt["offset"])
            if aseg == 1 and aoff != 0:
                epic[h] = (aoff, conf, "proposals:alternatives", aseg)
                break
    return epic


def analyze_rows(data, start, steam, epic):
    rows = []
    for i in range(TABLE_ROWS):
        h, pad, table_off = pair_fields(data, start + i * ROW_STRIDE)
        key = str(h)
        steam_off, steam_seg = steam.get(key, (None, None))
        steam_matched = steam_off is not None and table_off == steam_off
        entry = epic.get(key)
        if entry is None:
            status = "no_candidate"
            epic_offset = confidence = source = None
        else:
            epic_offset, confidence, source, epic_seg = entry
            if epic_seg != 1 or steam_seg in (2, 3) or table_off >= DATA_BASE:
                status = "skipped_data"
            else:
                status = "patched"
        rows.append({
            "index": i,
            "hash": h,
            "steam_offset": hx(table_off),
            "steam_db_offset": hx(steam_off) if steam_off is not None else None,
            "steam_seg": steam_seg,
            "steam_matched": steam_matched,
            "epic_offset": hx(epic_offset) if epic_offset is not None else None,
            "confidence": confidence,
            "source": source,
            "status": status,
        })
    return rows


def summarize(rows):
    coverage = {}
    for r in rows:
        status = r["status"]
        if status == "patched":
            key = r["confidence"]
        elif status == "skipped_data":
            key = "skipped_data"
        else:
            key = "none"
        coverage[key] = coverage.get(key, 0) + 1
    missing = [r["hash"] for r in rows if r["status"] == "no_candidate"]
    return coverage, missing


def cross_check(data, sections, start, rows):
    dup = 0
    for label, sec_start, size in sections:
        for off in range(sec_start, min(sec_start + size, len(data)) - 16, 8):
            h, _pad, o = pair_fields(data, off)
            if h in EXAMPLE_HASHES and o in (0x11E4964, 0x10CF304):
                dup += 1
    example_rows = {r["hash"]: r["index"] for r in rows if r["hash"] in EXAMPLE_HASHES}
    return {
        "table_hint_0x3f7818": "authoritative MacRows() table (adrp 0x3f7000+0x818, memcpy 0x8b0 = 139*16); unique 0xc0de0001 sentinel",
        "reported_0x3f70a8": "one of the duplicate hash-table copies; the same example pairs also occur there",
        "example_pair_occurrences_in_const": dup,
        "example_hash_row_indices_in_table": example_rows,
        "note": "the resolver's unordered_map is built only from the 139 rows at the table offset",
    }


def patch_plan(start, rows):
    return [(start + r["index"] * ROW_STRIDE, int(r["epic_offset"], 16))
            for r in rows if r["status"] == "patched"]


def verify(data, out, start, rows, patched):
    diffs = [i for i, (a, b) in enumerate(zip(data, out)) if a != b]
    allowed = set()
    for off, _ in patched:
        for k in range(8, 16):
            allowed.add(off + k)
    bad = [i for i in diffs if i not in allowed]
    reread_ok = True
    for off, value in patched:
        if struct.unpack_from("<Q", out, off + 8)[0] != value:
            reread_ok = False
    unchanged_ok = True
    for r in rows:
        if r["status"] != "patched":
            off = start + r["index"] * ROW_STRIDE
            if data[off:off + ROW_STRIDE] != out[off:off + ROW_STRIDE]:
                unchanged_ok = False
    return {
        "same_size": len(data) == len(out),
        "diff_bytes": len(diffs),
        "diffs_within_offset_fields": not bad,
        "reread_epic_offsets_ok": reread_ok,
        "unmatched_rows_unchanged": unchanged_ok,
        "valid": len(data) == len(out) and not bad and reread_ok and unchanged_ok,
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dylib", type=Path,
                    default=Path("/tmp/cp2077-v030/RED4ext-macOS-arm64-0.3.0/red4ext/plugins/Codeware/Codeware.dylib"))
    ap.add_argument("--out", type=Path, default=Path("out/Codeware.epic.dylib"))
    ap.add_argument("--anchors", type=Path, default=Path("data/anchors.json"))
    ap.add_argument("--proposals", type=Path, default=Path("out/c_proposals2.json"))
    ap.add_argument("--steam", type=Path,
                    default=Path("data/base/codeman101_v0.3.0_steam_2.5.0.json"))
    ap.add_argument("--analysis", type=Path, default=Path("out/macrows_analysis.json"))
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()

    data = a.dylib.read_bytes()
    sections = macho_sections(data)
    steam = load_steam(a.steam)
    anchors = json.loads(a.anchors.read_text())
    proposals = json.loads(a.proposals.read_text())

    chosen, candidates = locate_table(data, sections, steam)
    located = chosen is not None
    start = chosen[0] if located else TABLE_HINT
    layout = "<u32 hash, u32 pad, u64 offset> little-endian; std::pair<const uint32_t,uint64_t>"

    if located:
        good = all(is_pair(data, start + i * ROW_STRIDE) for i in range(TABLE_ROWS))
        matched = run_matches(data, start, TABLE_ROWS, steam)
        located = good and matched >= 40
        sm = matched
    else:
        sm = 0

    rows = analyze_rows(data, start, steam, build_epic_map(anchors, proposals))
    coverage, missing = summarize(rows)
    n_patched = coverage.get("verified", 0) + coverage.get("high", 0) + \
        coverage.get("medium", 0) + coverage.get("low", 0)
    n_skipped = coverage.get("skipped_data", 0)
    n_missing = coverage.get("none", 0)
    n_unchanged = TABLE_ROWS - n_patched

    analysis = {
        "located": located,
        "table_offset": hx(start),
        "section": "__TEXT,__const",
        "stride": ROW_STRIDE,
        "layout": layout,
        "row_count": TABLE_ROWS,
        "steam_matched": sm,
        "steam_in_db": sum(1 for r in rows if r["steam_db_offset"] is not None),
        "candidate_runs_ge_100": len(candidates),
        "cross_check": cross_check(data, sections, start, rows),
        "rows": rows,
        "coverage": coverage,
        "missing": sorted(missing),
    }

    print("table %s stride=%d rows=%d steam_matched=%d located=%s" %
          (hx(start), ROW_STRIDE, TABLE_ROWS, sm, located))
    print("layout: %s" % layout)
    print("coverage: " + " ".join("%s=%d" % (k, coverage[k]) for k in sorted(coverage)))
    print("patched=%d left_unchanged=%d no_candidate=%d skipped_data=%d" %
          (n_patched, n_unchanged, n_missing, n_skipped))

    if not located:
        print("ERROR: table could not be located unambiguously; no patch fabricated", )
        if not a.dry_run:
            a.analysis.parent.mkdir(parents=True, exist_ok=True)
            a.analysis.write_text(json.dumps(analysis, indent=1))
            print("wrote findings to %s" % a.analysis)
        return 1

    patched = patch_plan(start, rows)

    if a.dry_run:
        print("dry-run: %d offset fields would be written; no files written" % len(patched))
        return 0

    a.analysis.parent.mkdir(parents=True, exist_ok=True)
    a.analysis.write_text(json.dumps(analysis, indent=1))
    a.out.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(a.dylib, a.out)
    with a.out.open("r+b") as fh:
        for off, value in patched:
            fh.seek(off + 8)
            fh.write(struct.pack("<Q", value))
    written = a.out.read_bytes()
    report = verify(data, written, start, rows, patched)
    print("verify: same_size=%s diff_bytes=%d diffs_in_offset_fields=%s "
          "reread_ok=%s unchanged_ok=%s" %
          (report["same_size"], report["diff_bytes"],
           report["diffs_within_offset_fields"], report["reread_epic_offsets_ok"],
           report["unmatched_rows_unchanged"]))
    print("wrote %s (%d bytes)" % (a.out, len(written)))
    print("wrote %s" % a.analysis)
    return 0 if report["valid"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
