#!/usr/bin/env python3
"""Resolve the 139 Codeware MacRows hashes and the 8 hardcoded RVA sites to Epic.

The Codeware v0.3.0 macOS dylib stores a static 139-row table of
``std::pair<const uint32_t,uint64_t>`` at file offset 0x3f7818 (16-byte stride,
little-endian ``<u32 hash, u32 pad, u64 offset>``).  The offset field is a
Steam/Epic image-relative address: segment 1 (__TEXT) resolves to the absolute
address ``0x100000000 + offset``.

This tool merges every derivation produced so far into one canonical answer per
MacRows hash, in this priority order:

  1. out/anchors.bak                        (verified anchors)
  2. out/extra_rows_m1.json .. m4.json, extra_rows_final2.json,
     out/extra_rows_last2.json                (newly resolved, high/medium)
  3. out/last4_derivation.json              (high/medium, if present)
  4. out/remaining_rows_derivation.json     (high targets)
  5. out/remaining_derivation.json          (high/medium rows)
  6. out/remaining16_via_rtti.json          (high/medium resolved rows)
  7. out/c_proposals2.json                  (high/medium, exact_start only)
  8. out/codeware_aliases.json + explicit alias hashes
  9. null

Every segment-1 offset is validated against out/epic25_index.sqlite: it must be
an exact LC_FUNCTION_STARTS entry (``functions.start == 0x100000000 + offset``)
with ``size >= 16``.  A smaller exact entry is accepted only when it is a branch
thunk (``b <target>``, word ``0x14000000 | imm26``) and either the hash is a
documented gotcha or the offset comes from
``remaining16_via_rtti`` with a method that mentions a thunk.  Such rows record
``thunk: true`` and their real size.  Segment-2/3 offsets are accepted only for
rows whose Steam table offset is a data address (>= 0x7d00000 or a seg-2/3
Steam row); they are reported but never written by the build tool (seg-1 only).

The hardcoded MOVZ/MOVK RVA sites are resolved from the
``RVA site 0x...`` targets in out/remaining_derivation.json (and last4 when
present), with out/codeware_hardcoded_rvas.json as a fallback.  Site offsets are
validated the same way (exact LC_FUNCTION_STARTS, size >= 16).

Output: out/codeware_rows_final.json

  resolve_rows.py [--out out/codeware_rows_final.json]
                  [--anchors out/anchors.bak] [--proposals out/c_proposals2.json]
                  [--remaining out/remaining_derivation.json]
                  [--remaining16 out/remaining16_via_rtti.json]
                  [--last4 out/last4_derivation.json]
                  [--hardcoded out/codeware_hardcoded_rvas.json]
                  [--aliases out/codeware_aliases.json]
                  [--macrows out/macrows_analysis.json]
                  [--sqlite out/epic25_index.sqlite]
                  [--names data/hash_names.json]
                  [--game /path/to/Cyberpunk2077]
"""
import argparse
import json
import os
import re
import sqlite3
import struct
from pathlib import Path

GAME_UUID = "C2BDBD51-5F20-3C93-BBC2-8A0A3C7D36D6"
TABLE_OFFSET = 0x3F7818
ROW_STRIDE = 16
ROW_COUNT = 139
DATA_BASE = 0x7D00000
DATA_RVA_BASE = 0x7D34000  # __DATA vmaddr 0x107d34000 minus __TEXT base 0x100000000
SEG1_BASE = 0x100000000
MIN_FUNC_SIZE = 16
BRANCH_OPCODE = 0x14000000
DEFAULT_GAME_ROOT = (os.environ.get("GAME") or os.environ.get("CP2077_GAME")
                    or "/Users/Shared/Epic Games/Cyberpunk2077")
DEFAULT_GAME = os.path.join(DEFAULT_GAME_ROOT, "Cyberpunk2077.app/Contents/MacOS/Cyberpunk2077")
EXPLICIT_ALIAS_OFFSETS = {
    "225197914": "1:0x4cfbf50",
    "2342073570": "1:0x4cfbd84",
    "4097515464": "1:0x4d10f70",
    "1737563910": "1:0x2372e58",
    "1821516328": "1:0x3b63544",
    "2149588021": "1:0x19e70ac",
}
DEFAULT_EXTRAS = [
    Path("out/extra_rows_m1.json"),
    Path("out/extra_rows_m2.json"),
    Path("out/extra_rows_m3.json"),
    Path("out/extra_rows_m4.json"),
    Path("out/extra_rows_final2.json"),
    Path("out/extra_rows_last2.json"),
]


def hx(value):
    return "0x%x" % value


def parse_off(text):
    """Return (segment, offset) for "seg:0xOFF" or a bare "0xOFF" (seg 1)."""
    if isinstance(text, int):
        return 1, text
    text = str(text).strip()
    if ":" in text:
        seg, off = text.split(":", 1)
        return int(seg, 0), int(off, 0)
    return 1, int(text, 0)


def target_hash(target):
    """Extract a MacRows hash from a target without ever indexing a split.

    Targets come in several shapes: a numeric ``hash``/``id`` field, or a
    label such as "MacRows hash 3235774467".  Anything else returns None
    instead of raising (labels may be empty or non-numeric).
    """
    for key in ("hash", "id"):
        value = target.get(key)
        if value is None:
            continue
        text = str(value).strip()
        if text.isdigit():
            return text
    label = " ".join(
        str(target.get(key) or "") for key in ("target", "label", "name")
    )
    match = re.search(r"(?<!\d)(\d{6,})(?!\d)", label)
    return match.group(1) if match else None


def target_kind(target):
    kind = str(target.get("kind") or "")
    label = str(target.get("target") or "").lower()
    if (
        kind == "macrows"
        or "macrows" in label
        or (
            not kind
            and target.get("steam_offset") is not None
            and target.get("steam_rva") is None
            and str(target.get("hash") or "").isdigit()
        )
    ):
        return "macrows"
    if (
        kind in ("hardcoded_rva", "hardcoded_range")
        or label.startswith("rva site")
        or label.startswith("site_")
        or str(target.get("id") or "").startswith("site_")
    ):
        return "site"
    return None


def target_offset(target):
    best = target.get("best") or {}
    return best.get("offset") or target.get("offset")


def load_json(path):
    return json.loads(Path(path).read_text())


def load_extra_sources(paths):
    """Load the extra_rows_m*.json files.

    Returns (tiers, meta) where ``tiers[hash] = (offset, confidence, method)``
    and ``meta[hash] = {"kind", "size", "exact_start"}``.  Data rows are
    normalised to the seg-3 form ``3:0x...`` expected by pick_row: an image
    RVA (``0x9AF3888``) is converted with DATA_RVA_BASE.
    """
    tiers = {}
    meta = {}
    for path in paths:
        if not Path(path).exists():
            continue
        doc = load_json(path)
        for item in doc.get("resolved", []):
            h = str(item.get("hash"))
            if not h.isdigit():
                continue
            conf = item.get("confidence")
            if conf not in ("high", "medium"):
                continue
            offset = item.get("offset") or item.get("addr")
            if not offset:
                continue
            kind = str(item.get("kind") or "code").lower()
            if kind == "data":
                seg, off = parse_off(offset)
                if seg == 1:
                    if off >= DATA_RVA_BASE:
                        seg, off = 3, off - DATA_RVA_BASE
                    else:
                        seg = 3
                offset = "%d:0x%x" % (seg, off)
            tiers[h] = (offset, conf, str(item.get("method") or ""))
            meta[h] = {
                "kind": kind,
                "size": item.get("size"),
                "exact_start": bool(item.get("exact_start")),
            }
    return tiers, meta


def load_documented_gotchas(path=None):
    """Return the hashes documented in a markdown gotcha table, when one is supplied."""
    if not path or not Path(path).exists():
        return set()
    text = Path(path).read_text()
    match = re.search(r"(?m)^##\s*7\..*$([\s\S]*?)(?=^##\s*8\.|\Z)", text)
    if not match:
        return set()
    gotchas = set()
    for line in match.group(1).splitlines():
        if not line.lstrip().startswith("|"):
            continue
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        for cell in cells[:1]:
            found = re.search(r"(?<!\d)(\d{6,})(?!\d)", cell)
            if found:
                gotchas.add(found.group(1))
    return gotchas


def is_branch_thunk(data, offset, size=None):
    """True when one of the first words is ``b <target>``.

    A documented 4-byte thunk is a single ``b``; an 8-byte thunk may start with
    a load (e.g. ``ldr x0,[x0,#0x48]; b ...``).  ``size`` bounds the scan.
    """
    if data is None or offset < 0 or offset + 4 > len(data):
        return False
    if size is None:
        count = 2
    else:
        count = max(1, min(int(size) // 4, 4))
    for k in range(count):
        pos = offset + 4 * k
        if pos + 4 > len(data):
            break
        word = struct.unpack_from("<I", data, pos)[0]
        if (word & 0xFC000000) == BRANCH_OPCODE:
            return True
    return False


class FunctionIndex:
    def __init__(self, path):
        self.path = Path(path)
        self.con = sqlite3.connect(str(self.path)) if self.path.exists() else None
        self.cache = {}

    def lookup(self, offset):
        """Return (exact_start, size) for an image-relative seg-1 offset."""
        offset = int(offset)
        if offset in self.cache:
            return self.cache[offset]
        if self.con is None:
            self.cache[offset] = (False, None)
            return self.cache[offset]
        row = self.con.execute(
            "SELECT size FROM functions WHERE start = ?", (SEG1_BASE + offset,)
        ).fetchone()
        result = (True, int(row[0])) if row is not None else (False, None)
        self.cache[offset] = result
        return result


def valid_seg1(index, offset):
    exact, size = index.lookup(offset)
    return exact and size is not None and size >= MIN_FUNC_SIZE, size


def read_table_hashes(dylib, table_offset=TABLE_OFFSET):
    data = Path(dylib).read_bytes()
    rows = []
    for i in range(ROW_COUNT):
        h, pad, off = struct.unpack_from("<IIQ", data, table_offset + i * ROW_STRIDE)
        rows.append((h, pad, off))
    return rows


def derive_row_sources(args, index, macrows):
    """Build the priority maps for MacRows rows."""
    anchors = load_json(args.anchors) if Path(args.anchors).exists() else {}
    extras, extra_meta = load_extra_sources(args.extras)
    proposals = load_json(args.proposals) if Path(args.proposals).exists() else {}
    remaining = load_json(args.remaining) if Path(args.remaining).exists() else {}
    remaining_rows = (
        load_json(args.remaining_rows)
        if Path(args.remaining_rows).exists()
        else {}
    )
    last4 = load_json(args.last4) if Path(args.last4).exists() else {}
    remaining16 = (
        load_json(args.remaining16) if Path(args.remaining16).exists() else {}
    )
    names = load_json(args.names) if Path(args.names).exists() else {}

    data_hashes = set()
    for r in macrows.get("rows", []):
        h = str(r["hash"])
        off = int(r["steam_offset"], 16) if r.get("steam_offset") else 0
        if off >= DATA_BASE or r.get("steam_seg") in (2, 3):
            data_hashes.add(h)

    name_map = {str(k): v for k, v in names.items()}
    remaining_names = {}
    for path in args.extras:
        if not Path(path).exists():
            continue
        for item in load_json(path).get("resolved", []):
            h = str(item.get("hash"))
            if h.isdigit() and item.get("name"):
                remaining_names[h] = item["name"]

    proposals_by_hash = {}
    for item in proposals.get("items", []):
        h = str(item.get("hash"))
        if (
            item.get("confidence") in ("high", "medium")
            and item.get("exact_start")
            and item.get("offset")
        ):
            proposals_by_hash[h] = (item.get("offset"), item.get("confidence"))

    remaining_rows_by_hash = {}
    for target in remaining_rows.get("targets", []):
        kind = target_kind(target)
        offset = target_offset(target)
        h = target_hash(target)
        if h is None:
            continue
        remaining_names[h] = target.get("name") or remaining_names.get(h)
        if kind != "macrows" or not offset:
            continue
        conf = target.get("confidence", "none")
        if conf == "high":
            remaining_rows_by_hash[h] = (offset, conf)

    remaining_by_hash = {}
    remaining_sites_hm = {}
    remaining_sites_low = {}
    for target in remaining.get("targets", []):
        kind = target_kind(target)
        offset = target_offset(target)
        conf = target.get("confidence", "none")
        label = str(target.get("target", ""))
        if not offset:
            continue
        if kind == "macrows":
            h = target_hash(target)
            if h is None:
                continue
            if conf in ("high", "medium"):
                remaining_by_hash[h] = (offset, conf)
            remaining_names[h] = target.get("name") or remaining_names.get(h)
        elif kind == "site":
            steam = target.get("steam_rva")
            if steam:
                entry = (offset, conf, label)
                if conf in ("high", "medium"):
                    remaining_sites_hm[int(steam, 16)] = entry
                elif conf == "low":
                    remaining_sites_low[int(steam, 16)] = entry
    for ref in remaining.get("confirmed_reference", []):
        h = target_hash(ref)
        if h is None:
            continue
        offset = ref.get("seg_offset") or ref.get("offset")
        if offset:
            remaining_by_hash[h] = (offset, "high")
        remaining_names[h] = ref.get("name") or remaining_names.get(h)

    last4_by_hash = {}
    last4_sites = {}
    for target in last4.get("targets", []):
        kind = target_kind(target)
        offset = target_offset(target)
        conf = target.get("confidence", "none")
        label = str(target.get("target", ""))
        if not offset:
            continue
        if kind == "macrows":
            h = target_hash(target)
            if h is None:
                continue
            if conf in ("high", "medium"):
                last4_by_hash[h] = (offset, conf)
            remaining_names.setdefault(h, target.get("name"))
        elif kind == "site":
            steam = target.get("steam_rva")
            if steam and conf in ("high", "medium"):
                last4_sites[int(steam, 16)] = (offset, conf, label)

    remaining16_by_hash = {}
    remaining16_methods = {}
    for item in remaining16.get("resolved", []):
        h = str(item.get("hash"))
        if not h.isdigit():
            continue
        if item.get("confidence") not in ("high", "medium"):
            continue
        offset = item.get("addr") or item.get("offset")
        if not offset:
            continue
        remaining16_by_hash[h] = (offset, item.get("confidence"))
        remaining16_methods[h] = str(item.get("method") or "")
        remaining_names[h] = item.get("name") or remaining_names.get(h)

    aliases = {}
    alias_doc = load_json(args.aliases) if Path(args.aliases).exists() else {}
    for h, entry in alias_doc.items():
        aliases[str(h)] = (entry.get("offset"), "alias")
    for h, value in EXPLICIT_ALIAS_OFFSETS.items():
        aliases[h] = (value, "alias")
    for ref in remaining.get("confirmed_reference", []):
        h = target_hash(ref)
        if h is None:
            continue
        offset = ref.get("seg_offset") or ref.get("offset")
        if offset:
            aliases[h] = (offset, "alias")

    return {
        "anchors": anchors,
        "extras": extras,
        "extra_meta": extra_meta,
        "proposals": proposals_by_hash,
        "remaining_rows": remaining_rows_by_hash,
        "remaining": remaining_by_hash,
        "remaining16_rtti": remaining16_by_hash,
        "remaining16_methods": remaining16_methods,
        "last4": last4_by_hash,
        "aliases": aliases,
        "remaining_sites": remaining_sites_hm,
        "remaining_sites_low": remaining_sites_low,
        "last4_sites": last4_sites,
        "data_hashes": data_hashes,
        "names": name_map,
        "remaining_names": remaining_names,
    }


def pick_row(h, data_hash, sources, index, game_data, gotchas):
    """Return (epic_offset, source, confidence, exact_start, size, thunk)."""
    tiers = (
        ("anchors", sources["anchors"]),
        ("extra_rows", sources["extras"]),
        ("last4_derivation", sources["last4"]),
        ("remaining_rows_derivation", sources["remaining_rows"]),
        ("remaining_derivation", sources["remaining"]),
        ("remaining16_rtti", sources["remaining16_rtti"]),
        ("c_proposals2", sources["proposals"]),
        ("aliases", sources["aliases"]),
    )
    for name, table in tiers:
        if h not in table:
            continue
        if name == "anchors":
            value = table[h]
            conf = "verified"
            method = ""
        else:
            value, conf = table[h][:2]
            method = table[h][2] if len(table[h]) > 2 else ""
            if name == "remaining16_rtti":
                method = sources["remaining16_methods"].get(h, method)
        if not value:
            continue
        meta = sources["extra_meta"].get(h, {}) if name == "extra_rows" else {}
        if meta and meta.get("kind") == "code" and not meta.get("exact_start"):
            continue
        seg, off = parse_off(value)
        if seg == 1:
            exact, size = index.lookup(off)
            if exact and size is not None and size >= MIN_FUNC_SIZE:
                return off, name, conf, True, size, False
            if exact and size is not None and size < MIN_FUNC_SIZE:
                thunk_source = (
                    (name == "remaining16_rtti" or name == "extra_rows")
                    and "thunk" in method.lower()
                )
                if (h in gotchas or thunk_source) and is_branch_thunk(
                    game_data, off, size
                ):
                    return off, name, conf, True, size, True
            continue
        if seg in (2, 3) and data_hash:
            return "%d:0x%x" % (seg, off), name, conf, False, None, False
    return None


def site_entries(args, sources, index):
    hardcoded = load_json(args.hardcoded) if Path(args.hardcoded).exists() else {}
    found = hardcoded.get("found", [])
    sites = []
    for entry in found:
        file_offset = int(entry["file_offset"], 16)
        steam_value = int(entry["value"], 16)
        owner = entry.get("name", "")
        resolution = sources["last4_sites"].get(steam_value)
        if resolution is None:
            resolution = sources["remaining_sites"].get(steam_value)
        if resolution is None:
            resolution = sources["remaining_sites_low"].get(steam_value)
        confidence = entry.get("confidence", "none")
        epic_offset = None
        if resolution is not None:
            epic_offset, confidence, _ = resolution
        elif entry.get("epic_offset") and entry.get("confidence") in ("high", "medium"):
            epic_offset = entry["epic_offset"]
        if epic_offset:
            seg, off = parse_off(epic_offset)
            if seg == 1:
                ok, _size = valid_seg1(index, off)
                if not ok:
                    epic_offset = None
            else:
                epic_offset = None
        sites.append({
            "file_offset": hx(file_offset),
            "steam_value": hx(steam_value),
            "owner": owner,
            "epic_offset": hx(int(epic_offset, 16)) if epic_offset else None,
            "confidence": confidence if epic_offset else "none",
        })
    return sites


def row_name(h, sources):
    return sources["names"].get(h) or sources["remaining_names"].get(h) or ""


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--out", type=Path, default=Path("out/codeware_rows_final.json"))
    ap.add_argument("--anchors", type=Path, default=Path("out/anchors.bak"))
    ap.add_argument(
        "--extras",
        type=Path,
        nargs="+",
        default=DEFAULT_EXTRAS,
        help="extra_rows_m*.json files with newly resolved rows",
    )
    ap.add_argument("--proposals", type=Path, default=Path("out/c_proposals2.json"))
    ap.add_argument("--remaining", type=Path, default=Path("out/remaining_derivation.json"))
    ap.add_argument(
        "--remaining16",
        type=Path,
        default=Path("out/remaining16_via_rtti.json"),
    )
    ap.add_argument(
        "--remaining-rows",
        type=Path,
        default=Path("out/remaining_rows_derivation.json"),
    )
    ap.add_argument("--last4", type=Path, default=Path("out/last4_derivation.json"))
    ap.add_argument("--hardcoded", type=Path, default=Path("out/codeware_hardcoded_rvas.json"))
    ap.add_argument("--aliases", type=Path, default=Path("out/codeware_aliases.json"))
    ap.add_argument("--macrows", type=Path, default=Path("out/macrows_analysis.json"))
    ap.add_argument("--sqlite", type=Path, default=Path("out/epic25_index.sqlite"))
    ap.add_argument("--names", type=Path, default=Path("data/hash_names.json"))
    ap.add_argument("--game", type=Path, default=Path(DEFAULT_GAME))
    ap.add_argument("--gotchas", type=Path, default=None,
                    help="optional markdown file with a gotcha table")
    ap.add_argument(
        "--dylib",
        type=Path,
        default=Path(
            "/tmp/cp2077-v030/RED4ext-macOS-arm64-0.3.0/red4ext/plugins/"
            "Codeware/Codeware.dylib"
        ),
    )
    args = ap.parse_args()

    index = FunctionIndex(args.sqlite)
    macrows = load_json(args.macrows)
    sources = derive_row_sources(args, index, macrows)
    game_data = args.game.read_bytes() if Path(args.game).exists() else None
    gotchas = load_documented_gotchas(args.gotchas)

    table = read_table_hashes(args.dylib)
    rows = []
    by_conf = {}
    unresolved_names = []
    thunk_exceptions = []
    for i, (table_hash, _pad, table_off) in enumerate(table):
        h = str(table_hash)
        analysis_row = macrows["rows"][i]
        if analysis_row.get("hash") != table_hash:
            raise SystemExit(
                "MacRows/table mismatch at index %d: %s != %s"
                % (i, analysis_row.get("hash"), table_hash)
            )
        data_hash = h in sources["data_hashes"]
        picked = pick_row(h, data_hash, sources, index, game_data, gotchas)
        name = row_name(h, sources)
        if picked is None:
            entry = {
                "index": i,
                "hash": table_hash,
                "name": name,
                "steam_offset": hx(table_off),
                "epic_offset": None,
                "exact_start": False,
                "size": None,
                "thunk": False,
                "source": None,
                "confidence": "none",
            }
            unresolved_names.append(name or "hash %d" % table_hash)
        else:
            epic, source, conf, exact, size, thunk = picked
            entry = {
                "index": i,
                "hash": table_hash,
                "name": name,
                "steam_offset": hx(table_off),
                "epic_offset": epic if isinstance(epic, str) else hx(epic),
                "exact_start": bool(exact),
                "size": size if exact else None,
                "thunk": bool(thunk),
                "source": source,
                "confidence": conf,
            }
            if thunk:
                thunk_exceptions.append(
                    (table_hash, entry["epic_offset"], size, source)
                )
        by_conf[entry["confidence"]] = by_conf.get(entry["confidence"], 0) + 1
        rows.append(entry)

    sites = site_entries(args, sources, index)
    unresolved_sites = [
        s for s in sites if s["epic_offset"] is None
    ]

    rows_resolved = sum(1 for r in rows if r["epic_offset"] is not None)
    doc = {
        "game_uuid": GAME_UUID,
        "rows": rows,
        "rva_sites": sites,
        "summary": {
            "rows_total": ROW_COUNT,
            "rows_resolved": rows_resolved,
            "rows_unresolved": unresolved_names,
            "thunk_exceptions": [
                {
                    "hash": h,
                    "epic_offset": off,
                    "size": size,
                    "source": source,
                }
                for h, off, size, source in thunk_exceptions
            ],
            "rva_sites_total": len(sites),
            "rva_resolved": sum(1 for s in sites if s["epic_offset"] is not None),
            "by_confidence": by_conf,
        },
    }

    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(doc, indent=1) + "\n")

    print(
        "rows: %d/%d resolved  %s"
        % (
            rows_resolved,
            ROW_COUNT,
            " ".join("%s=%d" % (k, by_conf[k]) for k in sorted(by_conf)),
        )
    )
    if unresolved_names:
        print("unresolved rows (%d):" % len(unresolved_names))
        for r in rows:
            if r["epic_offset"] is None:
                print(
                    "  index=%d hash=%d name=%s steam=%s"
                    % (r["index"], r["hash"], r["name"] or "-", r["steam_offset"])
                )
    if thunk_exceptions:
        print("thunk exceptions (%d):" % len(thunk_exceptions))
        for h, off, size, source in thunk_exceptions:
            print(
                "  hash=%d epic=%s size=%s source=%s"
                % (h, off, size, source)
            )
    print(
        "rva sites: %d/%d resolved"
        % (doc["summary"]["rva_resolved"], len(sites))
    )
    for s in sites:
        state = s["epic_offset"] if s["epic_offset"] else "UNRESOLVED"
        print(
            "  %s steam=%s epic=%s conf=%s owner=%s"
            % (s["file_offset"], s["steam_value"], state, s["confidence"], s["owner"])
        )
    if unresolved_sites:
        print(
            "unresolved sites: "
            + ", ".join(
                "%s (steam %s)" % (s["file_offset"], s["steam_value"])
                for s in unresolved_sites
            )
        )
    print("wrote %s" % args.out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
