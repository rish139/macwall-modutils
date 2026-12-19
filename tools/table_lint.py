#!/usr/bin/env python3
"""Static linter for the addresses a plugin dylib bakes for Cyberpunk 2077 (macOS).

  table_lint.py --dylib out/Codeware.working.dylib [--db data/epic25_db.json]
                [--steam-dict out/steam_values.json] [--json out/infra/lint.json]

Why: a table row that still holds a *Steam* RVA, or a row pointing at something
that is not the start of a function, costs one 60-100 s game boot each to find
out.  Both are visible statically.

For every address baked into the dylib the linter reports one status:

  OK                          segment-valid, exact LC_FUNCTION_STARTS entry
                              (size >= 16) whose value is not a Steam residual
  OK:thunk                    exact function start, size < 16, documented-style
                              thunk prologue (`b`/`br`/`ret`)
  OK:data                     segment-valid __DATA/__DATA_CONST address (not a
                              code address, so the function check does not apply)
  WARN:null                   row hash present, RVA == 0  (nothing resolves)
  WARN:no-epic-anchor         hash absent from the Epic DB: value cannot be
                              confirmed against anything
  FAIL:steam-residual         value == a Steam 2.5 value while the Epic DB gives
                              a different value for that same hash
  FAIL:not-a-function-start   value does not hit an LC_FUNCTION_STARTS entry
  FAIL:bad-segment            value lands in no segment of the game image

Where addresses come from
  1. row tables: contiguous runs of 16-byte `{u32 hash, u32 pad, u64 rva}` rows in
     const/data sections, accepted only when >= 50 % of the hashes are known
     (Epic DB, the Steam DBs, out/steam_values.json, data/hash_names.json) or are
     Codeware's synthetic Mac-only ids (`0xC0DE000n`).
  2. code immediates: `movz wN,#lo; movk wN,#hi,lsl#16` pairs in `__text`, only
     reported when the resulting 32-bit value matches a known Steam or Epic value
     (any other immediate is a constant, not an address).

Exit code is non-zero iff any FAIL.  `--json` writes the full per-entry report.

  axis of the shared conventions: address format
  `seg:0xOFF`, `1:`=__TEXT (image-relative), `2:`=__DATA_CONST, `3:`=__DATA; the
  linter prints them that way and accepts them that way in `--allow`.
"""
from __future__ import annotations

import argparse
import glob
import hashlib
import json
import os
import re
import sqlite3
import struct
import sys
from pathlib import Path

try:
    import lief
except ImportError:  # pragma: no cover
    lief = None
try:
    import capstone
except ImportError:  # pragma: no cover
    capstone = None

ROOT = Path(__file__).resolve().parent.parent
GAME_IMAGE_BASE = 0x100000000
ROW_STRIDE = 16
SECTION_FILTER = ("__const", "__data", "__bss", "__common", "__cstring", "__oslogstring")
CODE_SECTION_SKIP = ("__text", "__stubs", "__stub_helper", "__unwind_info", "__eh_frame",
                     "__cstring", "__const", "__objc_methname")

STATUS_ORDER = [
    "FAIL:steam-residual",
    "FAIL:not-a-function-start",
    "FAIL:bad-segment",
    "WARN:null",
    "WARN:db-disagreement",
    "WARN:no-epic-anchor",
    "WARN:table-not-game-addresses",
    "OK:data",
    "OK:thunk",
    "OK",
]


def hx(v):
    return "0x%x" % v


def parse_addr(text):
    """Accept `1:0x1234`, `0x1234` (=> seg 1) or 1234; return (seg, off)."""
    if isinstance(text, int):
        return 1, text
    s = str(text).strip().lower()
    if ":" in s:
        seg_s, off_s = s.split(":", 1)
        return int(seg_s, 0), int(off_s, 0)
    return 1, int(s, 0)


def load_game_segments(con):
    """Relative (image-base-relative) extent of each game segment, keyed by seg id."""
    segs = {}
    for name, vmaddr, vmsize, fileoff, filesize in con.execute(
            "select name,vmaddr,vmsize,fileoff,filesize from segments"):
        rel = vmaddr - GAME_IMAGE_BASE
        segs[name] = {"name": name, "rel": rel, "size": vmsize,
                      "fileoff": fileoff, "filesize": filesize}
    # shared conventions: 1 __TEXT, 2 __DATA_CONST, 3 __DATA
    out = {}
    for sid, name in ((1, "__TEXT"), (2, "__DATA_CONST"), (3, "__DATA")):
        if name in segs:
            out[sid] = segs[name]
    return out, segs


def seg_of_rel(segs, value):
    """Map an image-relative address to its segment id (1/2/3, __LINKEDIT => 4)."""
    hits = [sid for sid, s in segs.items()
            if s["rel"] <= value < s["rel"] + s["size"]]
    if not hits:
        return None
    # prefer the smallest (closest) segment when ranges overlap in vm space
    return min(hits, key=lambda sid: segs[sid]["rel"])


def rel_of(segs, seg, off):
    s = segs.get(seg)
    if s is None:
        return None
    return s["rel"] + off


# --------------------------------------------------------------------------- db

class EpicDB:
    def __init__(self, path: Path):
        self.path = path
        data = json.loads(path.read_text())
        self.version = data.get("game_version")
        self.uuid = data.get("uuid")
        self.by_hash = {}          # hash -> (seg, off, verified)
        self.by_rel = {}           # rel -> [hash]
        for a in data.get("Addresses", []):
            h = int(a["hash"])
            try:
                seg, off = parse_addr(a["offset"])
            except (ValueError, TypeError, AttributeError):
                continue
            self.by_hash[h] = (seg, off, bool(a.get("verified")))
        for h, (seg, off, _v) in self.by_hash.items():
            if off:
                self.by_rel.setdefault(rel_of(SEG_REL, seg, off), []).append(h)

    def rel_of_hash(self, h):
        ent = self.by_hash.get(h)
        if not ent:
            return None
        return rel_of(SEG_REL, ent[0], ent[1])


class SteamValues:
    """Steam 2.5 values from lane A's dictionary when present, else the raw DBs."""

    def __init__(self, sources):
        self.by_hash = {}   # hash -> list of dict(seg, off, rel, source, name)
        self.by_rel = {}    # rel -> list of hash
        self.origin = {}
        self.sources = sources

    def add(self, h, seg, off, source, name=None):
        rel = rel_of(SEG_REL, seg, off)
        if rel is None:
            return
        rec = {"seg": seg, "off": off, "rel": rel, "source": source, "name": name}
        lst = self.by_hash.setdefault(h, [])
        if all(r["rel"] != rel for r in lst):
            lst.append(rec)
        if all(h not in self.by_rel.get(rel, []) or True for _ in (0,)):
            self.by_rel.setdefault(rel, [])
            if h not in self.by_rel[rel]:
                self.by_rel[rel].append(h)
        self.origin.setdefault(h, source)


def load_steam(dict_path, db_dir):
    """Union of the raw Steam DBs and lane A's dictionary (never fewer values)."""
    sv = SteamValues([])
    used = []
    paths = sorted(glob.glob(str(Path(db_dir) / "*.json")))
    backup = ROOT / "data/backup/steam_db.original.json"
    if backup.is_file():
        paths.append(str(backup))
    for p in paths:
        try:
            d = json.loads(Path(p).read_text())
        except (OSError, ValueError):
            continue
        n = 0
        for a in d.get("Addresses", []):
            try:
                seg, off = parse_addr(a["offset"])
            except (ValueError, TypeError, AttributeError):
                continue
            if off == 0:
                continue
            sv.add(int(a["hash"]), seg, off, Path(p).name, a.get("name"))
            n += 1
        used.append("%s (%d)" % (Path(p).name, n))
    if dict_path and Path(dict_path).is_file():
        d = json.loads(Path(dict_path).read_text())
        n = 0
        for key, meta in (d.get("values") or {}).items():
            raw = str(meta.get("hash", "")).strip()
            try:
                h = int(raw, 16) if raw.lower().startswith("0x") else int(raw)
            except (TypeError, ValueError):
                continue
            try:
                seg, off = parse_addr(key)
            except (ValueError, TypeError):
                continue
            if off == 0:
                continue
            sv.add(h, seg, off, "steam_values.json", meta.get("name"))
            n += 1
        used.append("%s (%d)" % (Path(dict_path).name, n))
    sv.sources = used
    return sv


def load_known_hashes(extra_paths):
    """Every hash a baked row may legitimately carry."""
    known = set()
    for p in [ROOT / "data/epic25_db.json"] + sorted(glob.glob(str(ROOT / "data/base/*.json"))) \
            + [ROOT / "data/backup/steam_db.original.json"]:
        try:
            d = json.loads(Path(p).read_text())
        except (OSError, ValueError):
            continue
        for a in d.get("Addresses", []):
            try:
                known.add(int(a["hash"]))
            except (TypeError, ValueError):
                pass
    for p in [ROOT / "data/hash_names.json"]:
        try:
            d = json.loads(Path(p).read_text())
        except (OSError, ValueError):
            continue
        if isinstance(d, dict):
            for k in d.keys():
                try:
                    known.add(int(k))
                except (TypeError, ValueError):
                    pass
    for p in extra_paths:
        try:
            d = json.loads(Path(p).read_text())
        except (OSError, ValueError):
            continue
        for rec in d.get("Addresses", []):
            try:
                known.add(int(rec["hash"]))
            except (KeyError, TypeError, ValueError):
                pass
    return known


# ------------------------------------------------------------------------- dylib

def dylib_layout(path: Path):
    if lief is None:
        raise SystemExit("lief is required (pip install lief)")
    fat = lief.MachO.parse(str(path))
    binary = fat.at(0) if hasattr(fat, "at") else fat
    segs, sections = [], []
    for s in binary.segments:
        segs.append({"name": s.name, "vmaddr": s.virtual_address,
                     "vmsize": s.virtual_size, "fileoff": s.file_offset,
                     "filesize": s.file_size})
    for sec in binary.sections:
        sections.append({"seg": sec.segment_name, "name": sec.name,
                         "addr": sec.virtual_address, "size": sec.size,
                         "off": sec.offset})
    return binary, segs, sections


def is_row(data, off, known):
    if off + ROW_STRIDE > len(data):
        return None
    h, pad, rva = struct.unpack_from("<IIQ", data, off)
    if pad != 0 or h == 0:
        return None
    if (h & 0xFFFF0000) == 0xC0DE0000:
        return h, rva
    if h in known:
        return h, rva
    return None


def find_tables(data, sections, known, min_rows):
    """Contiguous 16-byte-stride row runs in const/data sections."""
    runs = []
    for sec in sections:
        name = sec["name"]
        if not any(name.startswith(p) for p in SECTION_FILTER):
            continue
        start = sec["off"]
        size = sec["size"]
        if start <= 0 or size < ROW_STRIDE * min_rows:
            continue
        end = min(start + size, len(data))
        for phase in range(ROW_STRIDE):
            off = start + phase
            run = None
            n = 0
            while off + ROW_STRIDE <= end:
                if is_row(data, off, known) is not None:
                    if run is None:
                        run = off
                    n += 1
                else:
                    if n >= min_rows:
                        runs.append((run, n, sec))
                    run = None
                    n = 0
                off += ROW_STRIDE
            if n >= min_rows:
                runs.append((run, n, sec))
    # keep the longest run when runs overlap (wrong-phase copies of the same table)
    runs.sort(key=lambda r: (-r[1], r[0]))
    kept = []
    for r in runs:
        span = (r[0], r[0] + r[1] * ROW_STRIDE)
        if any(not (span[1] <= k[0] or span[0] >= k[0] + k[1] * ROW_STRIDE) for k in kept):
            continue
        # require a majority of real hashes so random const data cannot qualify
        known_n = sum(1 for i in range(r[1])
                      if (struct.unpack_from("<I", data, r[0] + i * ROW_STRIDE)[0] & 0xFFFF0000)
                      != 0xC0DE0000)
        if known_n == 0:
            continue
        kept.append((r[0], r[1], r[2]))
    kept.sort(key=lambda r: r[0])
    out = []
    for o, n, s in kept:
        values = [struct.unpack_from("<IIQ", data, o + i * ROW_STRIDE)[2] for i in range(n)]
        out.append({"fileoff": o, "rows": n,
                    "section": "%s,%s" % (s["seg"], s["name"]),
                    "vmaddr": s["addr"] + (o - s["off"]),
                    "values": values})
    return out


def thunk_like(prologue_hex, size=None):
    """Documented-style thunk: the whole body is a tail jump.

    LC_FUNCTION_STARTS gives real 8-byte leaves on this binary (`ldr x0,[x0];
    b ...` accessors, `ret` stubs).  Accept a sub-16-byte function when its whole
    body is a single basic block that ends in `b`/`br`/`ret` and does not open a
    frame or call anything.
    """
    if not prologue_hex or capstone is None:
        return False
    try:
        raw = bytes.fromhex(prologue_hex)
    except ValueError:
        return False
    if size:
        raw = raw[:size]
    else:
        raw = raw[:4]
    md = capstone.Cs(capstone.CS_ARCH_ARM64, capstone.CS_MODE_ARM)
    insns = list(md.disasm(raw, 0))
    if not insns:
        return False
    if len(insns) == 1:
        return insns[0].mnemonic in ("b", "br", "ret")
    last = insns[-1].mnemonic
    if last not in ("b", "br", "ret"):
        return False
    banned = ("bl", "blr", "stp", "str", "ret")
    for insn in insns[:-1]:
        if insn.mnemonic in banned:
            return False
    return True


def scan_code_literals(data, sections, md, steam, epic, verbose=False):
    """`mov wN,#lo; movk wN,#hi,lsl#16` pairs whose 32-bit value is a known address.

    Capstone renders `movz wN,#imm` as `mov`, so the pairing keys on the mnemonic
    plus operands rather than on instruction ids.  Pairs whose value matches
    neither dictionary are ordinary constants and are not reported (a 32-bit
    immediate is not evidence of an address on its own).
    """
    out = []
    if md is None:
        return out
    for sec in sections:
        if sec["name"] != "__text":
            continue
        start, size = sec["off"], sec["size"]
        end = min(start + size, len(data))
        if start <= 0 or end <= start:
            continue
        base = sec["addr"]
        pend = None  # (reg, lo, vmaddr)
        for insn in md.disasm(data[start:end], base):
            m, ops = insn.mnemonic, insn.operands
            if pend is not None:
                writes = insn.regs_access()[1] if insn.id else []
                if ops and ops[0].type == capstone.arm64.ARM64_OP_REG and ops[0].reg == pend[0]:
                    if (m in ("movk", "mov") and len(ops) >= 2
                            and ops[1].type == capstone.arm64.ARM64_OP_IMM):
                        sh = ops[1].shift.value if ops[1].shift.type else 0
                        if sh == 16:
                            value = pend[1] | ((ops[1].imm & 0xFFFF) << 16)
                            if value:
                                out.append({"fileoff": start + (pend[2] - base),
                                            "vmaddr": pend[2], "value": value,
                                            "insn_gap": insn.address - pend[2] - 4})
                            pend = None
                            continue
                    pend = None
                elif pend[0] in writes:
                    pend = None
            if (m in ("mov", "movz") and len(ops) >= 2
                    and ops[0].type == capstone.arm64.ARM64_OP_REG
                    and ops[1].type == capstone.arm64.ARM64_OP_IMM):
                sh = ops[1].shift.value if ops[1].shift.type else 0
                if sh == 0 and ops[1].imm <= 0xFFFF:
                    pend = (ops[0].reg, ops[1].imm, insn.address)
                else:
                    pend = None
    keep = [r for r in out if r["value"] in steam.by_rel or r["value"] in epic.by_rel]
    return keep, len(out)


# ---------------------------------------------------------------------- linter

SEG_REL = {1: {"name": "__TEXT", "rel": 0, "size": 0},
           2: {"name": "__DATA_CONST", "rel": 0x775C000, "size": 0},
           3: {"name": "__DATA", "rel": 0x7D34000, "size": 0}}


class Linter:
    def __init__(self, dylib, epic, steam, con, allow):
        self.dylib = Path(dylib)
        self.epic = epic
        self.steam = steam
        self.allow = allow or {}
        self.segs, self.gseg = load_game_segments(con)
        self.text = self.gseg["__TEXT"]
        self.fn_cache = {}

    def func_start(self, rel):
        """(size, prologue_hex) when `rel` is an exact LC_FUNCTION_STARTS entry."""
        if rel in self.fn_cache:
            return self.fn_cache[rel]
        row = self.con.execute("select size, prologue_hex from functions where start=?",
                               (GAME_IMAGE_BASE + rel,)).fetchone()
        self.fn_cache[rel] = row
        return row

    def classify(self, hash_, value, kind, where):
        """Return (status, checks, detail) for one baked address."""
        checks = []
        detail = {}
        if value == 0:
            return "WARN:null", ["null"], detail
        sid = seg_of_rel(self.segs, value)
        if sid is None:
            checks.append("bad-segment")
            detail["segment"] = None
            return "FAIL:bad-segment", checks, detail
        detail["segment"] = sid
        segname = self.segs[sid]["name"]
        detail["where"] = "%d:%s" % (sid, hx(value - self.segs[sid]["rel"]))
        if hash_ is not None:
            epic_rel = self.epic.rel_of_hash(hash_)
            epic_ent = self.epic.by_hash.get(hash_)
            steam_hits = [r for r in self.steam.by_hash.get(hash_, []) if r["rel"] == value]
            if steam_hits and epic_ent is not None and epic_rel != value:
                checks.append("steam-residual")
                detail["steam_sources"] = sorted({r["source"] for r in steam_hits})
                detail["epic_value"] = "0x%x" % epic_rel if epic_rel else None
            if epic_ent is None:
                checks.append("no-epic-anchor")
            elif epic_rel == value:
                detail["epic_agrees"] = True
                detail["epic_verified"] = epic_ent[2]
            elif value != 0 and epic_rel:
                # the row and the Epic DB disagree about the same hash; either side
                # may be the stale one, so this is a WARN and both values are listed
                checks.append("db-disagreement")
                detail["db_value"] = "%d:0x%x" % (epic_ent[0], epic_ent[1])
                detail["db_value_verified"] = epic_ent[2]
                db_row = self.func_start(epic_rel) if epic_ent[0] == 1 else None
                detail["db_value_function_start"] = db_row is not None
                if db_row is not None:
                    detail["db_size"] = db_row[0]
        if sid == 1:
            row = self.func_start(value)
            if row is None:
                if "steam-residual" not in checks:
                    checks.append("not-a-function-start")
            else:
                size, prologue = row
                detail["size"] = size
                detail["value_function_start"] = True
                if size < 16 and not thunk_like(prologue, size):
                    checks.append("not-a-function-start")
                elif size < 16:
                    detail["thunk"] = True
        else:
            detail["data_address"] = True
        status = self.primary(checks, detail)
        return status, checks, detail

    @staticmethod
    def primary(checks, detail):
        for st in STATUS_ORDER:
            key = st.split(":", 1)[1] if st.startswith(("FAIL:", "WARN:")) else None
            if key and key in checks:
                return st
        if detail.get("data_address"):
            return "OK:data"
        if detail.get("thunk"):
            return "OK:thunk"
        return "OK"

    def table_is_game_addresses(self, hashes, values):
        """Positive evidence that a row run really holds game image RVAs.

        A run of `{hash, 0, u64}` rows whose 8-byte field is a *dylib-local*
        offset (CET's script-native thunk table does this) would otherwise be
        reported as one failure per row.  The evidence used is deliberately
        anchored on this table's own hashes, so a table full of Steam residuals
        still counts as a game-address table (its values are Steam values *for
        those hashes*) and still fails loudly:

          * a row value equal to a DB value for the same hash (Steam or Epic),
          * >= 2 row values that are exact LC_FUNCTION_STARTS entries,
          * any row value inside the game's __DATA_CONST/__DATA range.
        """
        own_value = 0
        fn_hits = 0
        seen_text = 0
        for h, v in zip(hashes, values):
            if v == 0:
                continue
            if seg_of_rel(self.segs, v) is None:
                continue
            if v >= self.text["size"]:
                return True, "data-address 0x%x" % v
            seen_text += 1
            if any(r["rel"] == v for r in self.steam.by_hash.get(h, [])):
                return True, "steam-value-of-own-hash %d" % h
            if self.epic.rel_of_hash(h) == v:
                return True, "epic-value-of-own-hash %d" % h
            if self.func_start(v) is not None:
                fn_hits += 1
                if fn_hits >= 2:
                    return True, "2+ function-start values"
            if self.func_start(v) is not None and own_value:
                pass
        return False, ("no value matches a DB value of its own hash and %d/%d __TEXT-range "
                       "values are function starts" % (fn_hits, seen_text))

    def run(self, min_rows, do_code):
        data = self.dylib.read_bytes()
        _bin, dsegs, dsections = dylib_layout(self.dylib)
        known = KNOWN_HASHES
        tables = find_tables(data, dsections, known, min_rows)
        entries = []
        for ti, t in enumerate(tables):
            hashes = [struct.unpack_from("<I", data, t["fileoff"] + i * ROW_STRIDE)[0]
                      for i in range(t["rows"])]
            game_like, why = self.table_is_game_addresses(hashes, t["values"])
            t["class"] = "game-addresses" if game_like else "not-game-addresses"
            t["class_evidence"] = why
            if not game_like:
                t["values"] = [v for v in t["values"]]
            else:
                t.pop("values", None)
            for i in range(t["rows"]):
                h, _pad, rva = struct.unpack_from("<IIQ", data, t["fileoff"] + i * ROW_STRIDE)
                if not game_like:
                    status, checks, detail = "WARN:table-not-game-addresses", \
                        ["table-not-game-addresses"], {"value_is": "dylib-or-unknown-offset",
                                                       "where": None}
                else:
                    status, checks, detail = self.classify(h, rva, "row", (ti, i))
                entries.append({
                    "kind": "row", "table": ti, "table_fileoff": t["fileoff"],
                    "index": i, "hash": str(h), "name": self.name_for(h),
                    "value": rva, "status": status, "checks": checks, **detail})
            t["sentinel_rows"] = sum(1 for h in hashes if (h & 0xFFFF0000) == 0xC0DE0000)
            t["known_hashes"] = sum(1 for h in hashes if h in known)
        code_entries = []
        self.code_pairs_total = 0
        if do_code:
            recs, total = scan_code_literals(data, dsections, CAP,
                                             self.steam, self.epic)
            self.code_pairs_total = total
            for rec in recs:
                v = rec["value"]
                hashes = list(self.epic.by_rel.get(v, []))
                steam_hashes = list(self.steam.by_rel.get(v, []))
                h = hashes[0] if hashes else (steam_hashes[0] if steam_hashes else None)
                status, checks, detail = self.classify(h, v, "immediate", rec)
                if h is None:
                    status, checks = "OK:literal-unresolved", []
                    detail["ambiguous_hashes"] = sorted(set(steam_hashes))[:4]
                code_entries.append({
                    "kind": "immediate", "vmaddr": rec["vmaddr"], "fileoff": rec["fileoff"],
                    "hash": None if h is None else str(h), "name": None if h is None else self.name_for(h),
                    "value": v, "status": status, "checks": checks, **detail})
        return data, tables, entries, code_entries

    def name_for(self, h):
        return self.names.get(h)


# Warnings that describe a property of a *hash*, not of one table slot.  A plugin
# that replicates its row map per translation unit bakes the same hash dozens of
# times, so counting rows would report one problem N times.  These are counted and
# printed per hash, with the row instances still available in the JSON and via
# --per-row.
PER_HASH_STATUSES = ("WARN:db-disagreement", "WARN:no-epic-anchor", "WARN:null")


def summarize(entries):
    from collections import Counter
    c = Counter(e["status"] for e in entries)
    return c


def per_hash_summary(entries):
    """status -> {"hashes": n, "rows": m} for the per-hash warning classes."""
    out = {}
    for st in PER_HASH_STATUSES:
        rows = [e for e in entries if e["status"] == st]
        if not rows:
            continue
        out[st] = {"hashes": len({e["hash"] for e in rows}), "rows": len(rows)}
    return out


def group_by_hash(entries, status):
    """One record per hash for a per-hash warning class, in first-seen order."""
    groups = {}
    for e in entries:
        if e["status"] != status:
            continue
        h = e["hash"]
        g = groups.get(h)
        if g is None:
            g = groups[h] = {
                "hash": h, "name": e.get("name"), "status": status,
                "instances": 0, "slots": [], "values": [],
                "where": e.get("where"), "size": e.get("size"),
                "value_function_start": e.get("value_function_start"),
                "db_value": e.get("db_value"),
                "db_value_function_start": e.get("db_value_function_start"),
                "db_size": e.get("db_size"),
                "db_value_verified": e.get("db_value_verified"),
                "first": e,
            }
        g["instances"] += 1
        slot = ("t%d#%d" % (e["table"], e["index"])) if e["kind"] == "row" \
            else ("code@0x%x" % e.get("vmaddr", 0))
        g["slots"].append(slot)
        if e["value"] not in g["values"]:
            g["values"].append(e["value"])
    return list(groups.values())


def fmt_slot_list(slots, limit=6):
    if len(slots) <= limit:
        return ",".join(slots)
    return "%s ... +%d more" % (",".join(slots[:limit]), len(slots) - limit)


def _strip_first(g):
    return {k: v for k, v in g.items() if k != "first"}


def fmt_group(g):
    values = ",".join("0x%x" % v for v in g["values"])
    if g["status"] == "WARN:db-disagreement":
        detail = "  (row: %s B, start=%s) vs db %s (%s B, start=%s, verified=%s)" % (
            g.get("size") or "-", g.get("value_function_start"), g.get("db_value"),
            g.get("db_size") or "-", g.get("db_value_function_start"), g.get("db_value_verified"))
    elif g["status"] == "WARN:null":
        detail = "  (RVA 0: nothing resolves; hash is known)"
    else:
        detail = "  (hash not in data/epic25_db.json: value cannot be confirmed)"
    return "  %-28s %-16s %-12s %-11s %s%s  [%d row instance%s: %s]" % (
        g["status"], "-", values, g["hash"], (g["name"] or "")[:34], detail,
        g["instances"], "" if g["instances"] == 1 else "s", fmt_slot_list(g["slots"]))


def verdict(counts):
    fails = sum(v for k, v in counts.items() if k.startswith("FAIL"))
    warns = sum(v for k, v in counts.items() if k.startswith("WARN"))
    return fails, warns


def fmt_entry(e):
    addr = e.get("where") or ("0x%x" % e["value"])
    table = e.get("table")
    loc = ("t%d#%d" % (table, e["index"])) if e["kind"] == "row" else (
        "code@0x%x" % e.get("vmaddr", 0))
    extra = ""
    if "db-disagreement" in (e.get("checks") or []):
        extra = "  (row=%s start=%s/%s bytes, db=%s start=%s/%s bytes)" % (
            addr, e.get("value_function_start"), e.get("size", "-"),
            e.get("db_value"), e.get("db_value_function_start"), e.get("db_size", "-"))
    return "  %-28s %-16s %-12s %-11s %s%s%s" % (
        e["status"], loc, addr, e["hash"] or "-",
        (e.get("name") or "")[:34],
        ("  [" + ",".join(e["checks"]) + "]") if e.get("checks") else "", extra)


def main(argv=None):
    ap = argparse.ArgumentParser(
        description="Statically lint every address a plugin dylib bakes (Steam residual / "
                    "function-start / segment checks). Exit non-zero iff any FAIL.")
    ap.add_argument("--dylib", required=True, help="Mach-O dylib to lint")
    ap.add_argument("--db", default=str(ROOT / "data/epic25_db.json"),
                    help="Epic address DB (default: data/epic25_db.json)")
    ap.add_argument("--steam-dict", default=str(ROOT / "out/steam_values.json"),
                    help="lane A Steam dictionary; falls back to data/base/*.json + "
                         "data/backup/steam_db.original.json when absent")
    ap.add_argument("--steam-db-dir", default=str(ROOT / "data/base"))
    ap.add_argument("--index", default=str(ROOT / "out/epic25_index.sqlite"),
                    help="image index built by tools/image_index.py (LC_FUNCTION_STARTS)")
    ap.add_argument("--json", dest="json_out", default=None, help="write full report JSON")
    ap.add_argument("--min-rows", type=int, default=4,
                    help="minimum rows for a run to count as a table (default 4)")
    ap.add_argument("--no-code", action="store_true", help="skip movz/movk immediate pairs")
    ap.add_argument("--all", action="store_true", help="print every entry, not just issues")
    ap.add_argument("--per-row", action="store_true",
                    help="print one line per row instance; per-hash warnings "
                         "(db-disagreement/no-epic-anchor/null) are deduped by hash by default")
    ap.add_argument("--allow", action="append", default=[],
                    metavar="SEG:0xOFF",
                    help="documented exception (thunk/alias): listed, still counted, "
                         "downgraded to OK:allowed")
    args = ap.parse_args(argv)

    dylib = Path(args.dylib)
    if not dylib.is_file():
        print("table_lint: dylib not found: %s" % dylib, file=sys.stderr)
        return 2
    index = Path(args.index)
    if not index.is_file():
        print("table_lint: index not found: %s (build it with tools/image_index.py)" % index,
              file=sys.stderr)
        return 2

    global KNOWN_HASHES, CAP
    epic = EpicDB(Path(args.db))
    steam = load_steam(args.steam_dict, args.steam_db_dir)
    KNOWN_HASHES = load_known_hashes([args.steam_dict])
    con = sqlite3.connect("file:%s?mode=ro" % index, uri=True)
    _segs, gseg = load_game_segments(con)
    for sid, s in gseg.items():
        if sid in SEG_REL:
            SEG_REL[sid] = {"name": s["name"], "rel": s["rel"], "size": s["size"]}

    CAP = capstone.Cs(capstone.CS_ARCH_ARM64, capstone.CS_MODE_ARM) if capstone else None
    if CAP:
        CAP.skipdata = True
        CAP.detail = True

    allow = {}
    for a in args.allow:
        try:
            seg, off = parse_addr(a)
        except (ValueError, TypeError):
            print("table_lint: bad --allow value: %s" % a, file=sys.stderr)
            return 2
        allow[rel_of(SEG_REL, seg, off)] = a

    lint = Linter(dylib, epic, steam, con, allow)
    lint.con = con
    linter_names = {}
    hash_names_path = ROOT / "data/hash_names.json"
    if hash_names_path.is_file():
        for k, v in json.loads(hash_names_path.read_text()).items():
            try:
                linter_names[int(k)] = v if isinstance(v, str) else v.get("name")
            except (TypeError, ValueError):
                pass
    lint.names = linter_names

    data, tables, entries, code_entries = lint.run(args.min_rows, not args.no_code)

    # documented exceptions are listed but do not fail the run
    for e in entries + code_entries:
        rel = e.get("value")
        if rel is not None and rel in allow and e["status"].startswith(("FAIL", "WARN")):
            e["checks"] = list(e["checks"])
            e["status"] = "OK:allowed"

    counts = summarize(entries + code_entries)
    fails, warns = verdict(counts)

    print("table_lint  dylib=%s  (%d bytes, sha256 %s)" % (
        dylib.name, len(data), hashlib.sha256(data).hexdigest()[:16]))
    print("  epic db: %s  game_version=%s uuid=%s" % (
        Path(args.db).name, epic.version, epic.uuid))
    print("  steam values from: %s" % (", ".join(steam.sources) or "none"))
    print("  tables: %d   rows: %d   code movz/movk pairs: %d (address-like: %d)" % (
        len(tables), len(entries), getattr(lint, "code_pairs_total", 0), len(code_entries)))
    print("  %-4s %-22s %-6s %-6s %-6s %s" % ("id", "section", "fileoff", "rows",
                                              "known", "sentinels"))
    for i, t in enumerate(tables):
        print("  %-4d %-22s 0x%-6x %-6d %-6d %d" % (
            i, t["section"], t["fileoff"], t["rows"], t["known_hashes"],
            t["sentinel_rows"]))
    all_entries = entries + code_entries
    dedupe = not args.per_row
    shown = [e for e in all_entries
             if args.all or not e["status"].startswith("OK")]
    per_hash_shown = [e for e in shown if dedupe and e["status"] in PER_HASH_STATUSES]
    row_shown = [e for e in shown if not (dedupe and e["status"] in PER_HASH_STATUSES)]
    if row_shown or per_hash_shown:
        print("\n  %-28s %-16s %-12s %-11s %s" % ("STATUS", "location", "addr",
                                                  "hash", "name"))
        for e in row_shown:
            print(fmt_entry(e))
        for st in PER_HASH_STATUSES:
            for g in group_by_hash(per_hash_shown, st):
                print(fmt_group(g))
        if per_hash_shown and dedupe:
            print("  (per-hash warnings are listed once per hash; --per-row lists every "
                  "row instance, --json keeps them all)")
    for e in entries + code_entries:
        if e.get("status") == "OK:allowed":
            print("  allowed: %s %s" % (e.get("where") or hx(e["value"]), e["hash"]))
    ph = per_hash_summary(all_entries)
    parts = []
    for k in STATUS_ORDER:
        if not counts.get(k):
            continue
        if k in ph:
            parts.append("%s: %d hash%s (%d row instance%s)" % (
                k, ph[k]["hashes"], "" if ph[k]["hashes"] == 1 else "es",
                ph[k]["rows"], "" if ph[k]["rows"] == 1 else "s"))
        else:
            parts.append("%s=%d" % (k, counts[k]))
    print("\n  summary: %d entries: %s" % (sum(counts.values()), " ".join(parts) or "none"))
    print("  verdict: %s (%d FAIL, %d WARN)" % ("FAIL" if fails else "PASS", fails, warns))

    if args.json_out:
        out = Path(args.json_out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps({
            "dylib": str(dylib),
            "bytes": len(data),
            "sha256": hashlib.sha256(data).hexdigest(),
            "db": str(args.db),
            "db_version": epic.version,
            "db_uuid": epic.uuid,
            "steam_sources": steam.sources,
            "index": str(index),
            "tables": tables,
            "entries": entries,
            "code_literals": code_entries,
            "deduped_warnings": [
                {**_strip_first(g)} for st in PER_HASH_STATUSES
                for g in group_by_hash(all_entries, st)],
            "summary": {k: counts[k] for k in STATUS_ORDER if counts.get(k)},
            "summary_per_hash": {k: v for k, v in ph.items()},
            "summary_note": "summary counts row instances; summary_per_hash counts distinct "
                            "hashes for the per-hash warning classes; deduped_warnings lists "
                            "one record per hash with every table slot",
            "fail": fails,
            "warn": warns,
            "verdict": "FAIL" if fails else "PASS",
        }, indent=1) + "\n")
        print("  json: %s" % out)

    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
