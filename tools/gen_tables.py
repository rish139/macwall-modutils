#!/usr/bin/env python3
"""Generate every baked Steam-RVA table a macOS plugin needs, from the Epic DB.

Instead of hand-editing tables per port round, this emits them from the ground truth
(``data/epic25_db.json``, verified rows only) and validates each emitted RVA against
the binary index (``out/epic25_index.sqlite``: exact ``LC_FUNCTION_STARTS`` entry,
size, segment).

Tables
------
macrows  Codeware ``MacRows()``: ``{u32 hash, u32 pad, u64 rva}``, 16-byte stride.
         Membership/order comes from a *spec* (the plugin's Steam-era table dump),
         the RVA from the DB.  Default spec: ``out/macrows_analysis.json``.
sdk      ``macOSAddressTable`` / ``MacSdkRows.inc`` rows: ``{ hash, rva }``.
         Default spec: ``upstream/codeware-codeman101/macos/MacSdkRows.inc``.
pools    ``MacSupport.cpp`` ``g_pools``: 20 ``PoolStorageProxy`` RVAs, resolved by
         mangled symbol name through the index ``symbols`` table (never guessed).
         Default spec: ``upstream/codeware-codeman101/macos/MacSupport.cpp``.

Formats: ``cpp`` (array literal), ``inc`` (``{ hash, 0xRVA },  // name`` rows),
``json`` (machine readable) plus one combined ``tables.json``.

Address convention: ``seg:0xOFF``; ``1:`` __TEXT
(image-relative), ``2:`` __DATA_CONST, ``3:`` __DATA.  The emitted RVA is always
image-relative to the ``__TEXT`` base (0x100000000), so a seg-2/3 DB offset is
converted with the segment bases read from the index, not hard-coded.

Examples
--------
  tools/gen_tables.py --only all --emit cpp --emit inc --emit json
  tools/gen_tables.py --only macrows --emit json --fail-on-missing
  tools/gen_tables.py --only macrows --emit inc \\
      --compare out/codeware_rows_final.json --compare out/codeware_macsdk_rows_epic.inc

Exit codes: 0 success, 2 rows could not be resolved and ``--fail-on-missing``,
3 ``--strict-compare`` saw a mismatch/unexpected row, 1 hard error.
"""
from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
import time
from pathlib import Path

TOOL = "tools/gen_tables.py"
GAME_UUID = "C2BDBD51-5F20-3C93-BBC2-8A0A3C7D36D6"  # Epic 2.5.0 arm64, cross-checked below

# Fallback segment bases (image-relative) used only if the index has no segments.
FALLBACK_SEG_BASE = {1: 0x0, 2: 0x775C000, 3: 0x7D34000}
SEG_LABEL = {1: "__TEXT", 2: "__DATA_CONST", 3: "__DATA"}

ROOT = Path(__file__).resolve().parent.parent

DEFAULT_DB = "data/epic25_db.json"
DEFAULT_INDEX = "out/epic25_index.sqlite"
DEFAULT_NAMES = "data/hash_names.json"
DEFAULT_MACROWS_SPEC = "out/macrows_analysis.json"
DEFAULT_SDK_SPEC = "upstream/codeware-codeman101/macos/MacSdkRows.inc"
DEFAULT_POOLS_SPEC = "upstream/codeware-codeman101/macos/MacSupport.cpp"
DEFAULT_OUTDIR = "out/gen_tables"
DEFAULT_PREFIX = "codeware"

TABLES = ("macrows", "sdk", "pools")
FORMATS = ("cpp", "inc", "json")


# --------------------------------------------------------------------------- io
def die(msg: str, code: int = 1):
    print("gen_tables: error: %s" % msg, file=sys.stderr)
    raise SystemExit(code)


def warn(msg: str):
    print("gen_tables: warning: %s" % msg, file=sys.stderr)


def read_json(path):
    p = Path(path)
    if not p.is_absolute():
        p = ROOT / p
    try:
        with p.open() as fh:
            return json.load(fh)
    except OSError as exc:
        die("cannot read %s: %s" % (p, exc.strerror or exc))
    except ValueError as exc:
        die("invalid JSON in %s: %s" % (p, exc))


def parse_offset(text):
    """'seg:0xOFF' | '0xOFF' | int -> (seg, off).  seg defaults to 1 (__TEXT)."""
    if isinstance(text, int):
        return 1, text
    s = str(text).strip()
    if not s:
        raise ValueError("empty offset")
    if ":" in s:
        seg_s, off_s = s.split(":", 1)
        return int(seg_s), int(off_s, 16)
    return 1, int(s, 16) if s.lower().startswith("0x") else int(s)


def hx(v):
    return "0x%x" % v


# ------------------------------------------------------------------------ db
class Db:
    """data/epic25_db.json — only verified rows resolve, as at runtime."""

    def __init__(self, path):
        self.path = str(path)
        raw = read_json(path)
        self.uuid = (raw.get("uuid") or "").upper()
        self.game_version = raw.get("game_version")
        self.stats = raw.get("stats") or {}
        self.by_hash = {}
        for entry in raw.get("Addresses") or []:
            key = str(entry.get("hash"))
            self.by_hash.setdefault(key, []).append(entry)

    def lookup(self, hash_int):
        """-> (status, offset_text, verified) with status in ok|unverified|absent."""
        entries = self.by_hash.get(str(hash_int)) or []
        if not entries:
            return "absent", None, None
        verified = [e for e in entries if e.get("verified")]
        if verified:
            return "ok", verified[0].get("offset"), True
        return "unverified", entries[0].get("offset"), False


class Index:
    """out/epic25_index.sqlite — segments, functions, symbols."""

    def __init__(self, path):
        p = Path(path)
        if not p.is_absolute():
            p = ROOT / p
        if not p.exists():
            die("index not found: %s (build it with tools/image_index.py)" % p)
        self.path = str(path)
        self.conn = sqlite3.connect("file:%s?mode=ro" % p, uri=True)
        self.conn.row_factory = sqlite3.Row
        self.seg_base = dict(FALLBACK_SEG_BASE)
        self.text_base = FALLBACK_SEG_BASE[1]
        self._load_segments()
        self._functions = None
        self._symbols = None

    def _load_segments(self):
        try:
            rows = list(self.conn.execute("SELECT name, vmaddr, vmsize FROM segments"))
        except sqlite3.Error:
            return
        text = next((r for r in rows if r["name"] == "__TEXT"), None)
        if text:
            self.text_base = int(text["vmaddr"])
        wanted = {"__TEXT": 1, "__DATA_CONST": 2, "__DATA": 3}
        for r in rows:
            seg = wanted.get(r["name"])
            if seg:
                self.seg_base[seg] = int(r["vmaddr"]) - self.text_base

    def meta(self, key):
        try:
            row = self.conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
            return row["value"] if row else None
        except sqlite3.Error:
            return None

    @property
    def functions(self):
        """start(vmaddr) -> size, for the exact-start check."""
        if self._functions is None:
            self._functions = {
                int(r["start"]): int(r["size"])
                for r in self.conn.execute("SELECT start, size FROM functions")
            }
        return self._functions

    @property
    def symbols(self):
        if self._symbols is None:
            self._symbols = {
                r["name"]: int(r["addr"])
                for r in self.conn.execute("SELECT name, addr FROM symbols")
            }
        return self._symbols

    def rva(self, seg, off):
        base = self.seg_base.get(seg)
        if base is None:
            raise ValueError("unknown segment %r" % (seg,))
        return base + off

    def symbol_rva(self, name):
        """Mangled symbol -> image-relative RVA.  nm-style names carry a leading '_'."""
        syms = self.symbols
        for candidate in (name, "_" + name, "__" + name.lstrip("_")):
            if candidate in syms:
                return syms[candidate] - self.text_base
        return None

    def classify(self, seg, rva):
        """Exact-start / size / segment class for an emitted RVA."""
        if seg != 1:
            return {"class": "data", "size": None}
        size = self.functions.get(self.text_base + rva)
        if size is None:
            return {"class": "not-a-function-start", "size": None}
        if size < 16:
            return {"class": "thunk", "size": size}
        return {"class": "function-start", "size": size}


# --------------------------------------------------------------------- specs
def spec_macrows(path):
    """Ordered MacRows rows: [{'hash', 'spec_rva'}] from a JSON table dump or hash list.

    ``spec_rva`` is the table's *current* (Steam-era) value when the spec provides one
    (``steam_offset``/``rva``).  It is only used to count how many emitted rows are
    literally unchanged, i.e. whether the emission actually re-resolved anything.
    """
    data = read_json(path)
    if isinstance(data, dict):
        rows = data.get("rows") or data.get("Addresses") or []
    else:
        rows = data
    out = []
    for row in rows:
        if isinstance(row, dict):
            h = row.get("hash")
            if h is None:
                continue
            spec_rva = None
            raw = row.get("steam_offset", row.get("rva"))
            if raw is not None and not isinstance(raw, bool):
                try:
                    seg, off = parse_offset(raw)
                    spec_rva = seg_base_for_compare(seg) + off
                except (ValueError, TypeError):
                    spec_rva = None
            out.append({"hash": int(h), "spec_rva": spec_rva})
        else:
            out.append({"hash": int(row), "spec_rva": None})
    if not out:
        die("macrows spec %s yielded no hashes" % path)
    return out


INC_ROW_RE = re.compile(r"\{\s*(0x[0-9A-Fa-f]+|\d+)\s*,\s*(0x[0-9A-Fa-f]+|\d+)\s*\}")


def spec_inc(path):
    """Ordered hashes (and spec RVAs) from {'inc'} rows: { hash, 0xRVA }, // name."""
    p = Path(path)
    if not p.is_absolute():
        p = ROOT / p
    text = p.read_text(errors="replace")
    rows = []
    for m in INC_ROW_RE.finditer(text):
        rows.append({"hash": int(m.group(1), 0), "spec_rva": int(m.group(2), 0)})
    if not rows:
        die("inc spec %s yielded no rows" % path)
    return rows


POOL_ENTRY_RE = re.compile(
    r'\{\s*"(?P<name>[^"]+)"\s*,\s*(?P<tag>\w+)\s*,\s*\{(?P<rvas>[^}]*)\}', re.S
)


def spec_pools(path):
    """g_pools entries: name, tag token, spec RVAs (Steam-era values)."""
    p = Path(path)
    if not p.is_absolute():
        p = ROOT / p
    text = p.read_text(errors="replace")
    rows = []
    for m in POOL_ENTRY_RE.finditer(text):
        rvas = [int(x, 16) for x in re.findall(r"0x[0-9A-Fa-f]+", m.group("rvas"))]
        rows.append({"name": m.group("name"), "tag": m.group("tag"), "spec_rvas": rvas})
    if not rows:
        die("pools spec %s yielded no g_pools entries" % path)
    return rows


def load_names(path):
    try:
        data = read_json(path)
    except (OSError, ValueError):
        return {}
    return {str(k): v for k, v in data.items()} if isinstance(data, dict) else {}


# --------------------------------------------------------------------- extras
EXTRA_LIST_KEYS = ("rows", "Addresses", "targets", "items", "entries")


def _extra_hash(row):
    for key in ("hash", "id", "target", "target_hash"):
        value = row.get(key)
        if value is None:
            continue
        if isinstance(value, int):
            return value
        m = re.search(r"0x[0-9A-Fa-f]+|\d+", str(value))
        if m:
            return int(m.group(0), 0)
    return None


def _extra_offset(row):
    """First usable image-relative/seg offset in a derivation record."""
    for key in ("epic_offset", "offset", "rva", "seg_offset"):
        value = row.get(key)
        if isinstance(value, str) and value.strip() and value.strip().lower() != "none":
            return value
    for nest in ("best", "candidate", "best_candidate", "chosen"):
        inner = row.get(nest)
        if not isinstance(inner, dict) or inner.get("exact_start") is False:
            continue
        for key in ("seg_offset", "offset", "rva"):
            value = inner.get(key)
            if isinstance(value, str) and value.strip():
                return value
    return None


class ExtraSources:
    """Optional derivation JSONs used only to fill hashes the DB cannot resolve.

    Rows taken from here are tagged ``extra`` in the output and never count as a
    DB resolution: ``data/epic25_db.json`` stays the gate.  Sources are searched in
    the order given on the command line.  Accepted shapes: a top-level list, or a
    dict with one of ``rows``/``Addresses``/``targets``/``items``/``entries``; per
    record ``hash``/``id``/``target`` plus ``epic_offset``/``offset``/``rva`` or a
    nested ``best``/``candidate`` dict.
    """

    def __init__(self, paths):
        self.sources = []
        for path in paths or []:
            data = read_json(path)
            rows = None
            if isinstance(data, list):
                rows = data
            elif isinstance(data, dict):
                for key in EXTRA_LIST_KEYS:
                    if isinstance(data.get(key), list):
                        rows = data[key]
                        break
            table = {}
            for row in rows or []:
                if not isinstance(row, dict):
                    continue
                hash_int = _extra_hash(row)
                off = _extra_offset(row)
                if hash_int is None or off is None:
                    continue
                table.setdefault(str(hash_int), (off, row.get("name")))
            if table:
                self.sources.append((str(path), table))
            else:
                warn("--extra %s yielded no usable hash/offset rows" % path)

    def lookup(self, hash_int):
        for path, table in self.sources:
            hit = table.get(str(hash_int))
            if hit:
                return path, hit[0], hit[1]
        return None, None, None


# ---------------------------------------------------------------------- rows
def resolve_row(idx_num, hash_int, db, index, extras, names, spec_rva=None):
    """One table row: DB first (verified only), then extras, then unresolved."""
    name = names.get(str(hash_int))
    status, offset_text, verified = db.lookup(hash_int)
    source = "db"
    seg = off = rva = None
    if status == "ok":
        seg, off = parse_offset(offset_text)
        rva = index.rva(seg, off)
    else:
        xpath, xoff, xname = extras.lookup(hash_int)
        if xpath:
            seg, off = parse_offset(xoff)
            rva = index.rva(seg, off)
            status = "extra"
            source = xpath
            if not name:
                name = xname
    if rva is not None:
        check = index.classify(seg, rva)
    else:
        check = {"class": "unresolved", "size": None}
    row = {
        "index": idx_num,
        "hash": hash_int,
        "hash_hex": hx(hash_int),
        "name": name,
        "status": status,  # ok | extra | unverified | absent
        "source": source if rva is not None else None,
        "seg": seg,
        "offset": offset_text,
        "rva": rva,
        "rva_hex": hx(rva) if rva is not None else None,
        "class": check["class"],
        "size": check["size"],
    }
    if spec_rva is not None:
        row["spec_rva"] = spec_rva
        row["spec_rva_hex"] = hx(spec_rva)
    return row


def table_summary(rows):
    s = {"rows": len(rows), "resolved": 0, "unresolved": [], "by_status": {},
         "by_class": {}, "spec_compared": 0, "spec_equal": 0,
         "not_function_start": []}
    for row in rows:
        s["by_status"][row["status"]] = s["by_status"].get(row["status"], 0) + 1
        s["by_class"][row["class"]] = s["by_class"].get(row["class"], 0) + 1
        if row.get("spec_rva") is not None and row["rva"] is not None:
            s["spec_compared"] += 1
            if row["spec_rva"] == row["rva"]:
                s["spec_equal"] += 1
        if row["class"] not in ("function-start", "unchecked"):
            s["not_function_start"].append({"index": row["index"],
                                            "hash_hex": row["hash_hex"],
                                            "name": row["name"], "class": row["class"],
                                            "size": row["size"], "rva": row["rva_hex"]})
        if row["rva"] is None:
            s["unresolved"].append({"index": row["index"], "hash": row["hash"],
                                    "hash_hex": row["hash_hex"], "name": row["name"],
                                    "status": row["status"]})
        else:
            s["resolved"] += 1
    return s


def gen_macrows(args, db, index, extras, names):
    spec = spec_macrows(args.macrows_from)
    rows = [
        resolve_row(i, item["hash"], db, index, extras, names, spec_rva=item["spec_rva"])
        for i, item in enumerate(spec)
    ]
    return {
        "table": "macrows",
        "layout": "std::pair<const uint32_t,uint64_t>, 16-byte stride: {u32 hash, u32 pad, u64 rva}; rva image-relative to __TEXT (Epic 2.5.0 arm64)",
        "spec": str(args.macrows_from),
        "rows": rows,
    }


def gen_sdk(args, db, index, extras, names):
    spec = spec_inc(args.sdk_from)
    rows = [
        resolve_row(i, item["hash"], db, index, extras, names, spec_rva=item["spec_rva"])
        for i, item in enumerate(spec)
    ]
    return {
        "table": "sdk",
        "layout": "{ hash, rva } (macOSAddressTable / MacSdkRows.inc shape); rva image-relative to __TEXT",
        "spec": str(args.sdk_from),
        "rows": rows,
    }


POOL_SUFFIXES = (
    "8AllocateEy",
    "15AllocateAlignedEyj",
    "10ReallocateERNS0_5BlockEy",
    "17ReallocateAlignedERNS0_5BlockEyj",
    "4FreeERNS0_5BlockE",
)
POOL_SYMBOL = "_ZN3red6memory16PoolStorageProxyINS_%sEE%s"


def gen_pools(args, db, index, extras, names):
    spec = spec_pools(args.pools_from)
    rows = []
    for entry in spec:
        name = entry["name"]
        methods = []
        for pos, suffix in enumerate(POOL_SUFFIXES):
            symbol = POOL_SYMBOL % (name, suffix)
            rva = index.symbol_rva(symbol)
            methods.append({
                "pos": pos,
                "symbol": symbol,
                "suffix": suffix,
                "rva": rva,
                "rva_hex": hx(rva) if rva is not None else None,
                "class": index.classify(1, rva)["class"] if rva is not None else "unresolved",
                "size": index.classify(1, rva)["size"] if rva is not None else None,
                "spec_rva": entry["spec_rvas"][pos] if pos < len(entry["spec_rvas"]) else None,
            })
        resolved = [m["rva"] for m in methods if m["rva"] is not None]
        rows.append({
            "index": len(rows),
            "pool": name,
            "tag": entry["tag"],
            "methods": methods,
            "resolved": len(resolved),
            "rvas": resolved,
            "rvas_hex": [hx(v) for v in resolved],
        })
    flat = [{"pool": r["pool"], "pos": m["pos"], "symbol": m["symbol"],
             "rva": m["rva"], "class": m["class"]} for r in rows for m in r["methods"]]
    return {
        "table": "pools",
        "layout": "g_pools[] PoolStorageProxy RVAs resolved by mangled dlsym-able symbol name; rva image-relative to __TEXT",
        "spec": str(args.pools_from),
        "rows": rows,
        "symbol_rows": flat,
    }


GENERATORS = {"macrows": gen_macrows, "sdk": gen_sdk, "pools": gen_pools}


# -------------------------------------------------------------------- emitters
def hdr_comment(table, args, db, count, extra="", source=None):
    src = source or ("%s (game %s, uuid %s)" % (args.db, db.game_version or "?",
                                                db.uuid or "?"))
    lines = [
        "// Generated by %s — do not hand-edit; regenerate instead." % TOOL,
        "// table: %s   rows: %d%s" % (table, count, ("   " + extra) if extra else ""),
        "// source: %s" % src,
        "// spec:   %s" % (getattr(args, table + "_from", "") or ""),
        "// RVAs are image-relative to the Epic 2.5.0 arm64 __TEXT base (0x100000000).",
        "// status per row: ok (verified DB row) | extra (derivation source, see source) | unverified | absent.",
    ]
    return "\n".join(lines)


def emit_macrows(table, fmt, args, db):
    rows = table["rows"]
    out = [hdr_comment("macrows", args, db, len(rows),
                       "(std::pair<const uint32_t,uint64_t>, 16-byte stride)")]
    if fmt == "inc":
        out.append("// Format: { hash, RVA },  // name")
        for r in rows:
            rva = r["rva_hex"] if r["rva"] is not None else "0x0"
            flag = "" if r["rva"] is not None else "  // UNRESOLVED (%s)" % r["status"]
            out.append("        { %d, %s },  // [%d] %s%s%s" % (
                r["hash"], rva, r["index"], r["name"] or "?",
                class_note(r), flag))
        return "\n".join(out) + "\n"
    if fmt == "cpp":
        out += [
            "#include <cstdint>",
            "",
            "struct MacRow { uint32_t hash; uint32_t pad; uint64_t rva; };",
            "static const MacRow kMacRows[] = {",
        ]
        for r in rows:
            rva = (r["rva_hex"] + "ull") if r["rva"] is not None else "0ull"
            flag = "" if r["rva"] is not None else "  // UNRESOLVED (%s)" % r["status"]
            out.append("    /* %3d */ { %du, 0u, %s },  // %s%s%s" % (
                r["index"], r["hash"], rva, r["name"] or "?", class_note(r), flag))
        out.append("};")
        out.append("static const uint32_t kMacRowsCount = %du;" % len(rows))
        return "\n".join(out) + "\n"
    # json
    return json.dumps({"table": "macrows", "generated": tstamp(), "tool": TOOL,
                       "game_uuid": db.uuid, "game_version": db.game_version,
                       "db": str(args.db), "spec": table["spec"],
                       "layout": table["layout"], "summary": table_summary(rows),
                       "rows": rows}, indent=1) + "\n"


def emit_sdk(table, fmt, args, db):
    rows = table["rows"]
    out = [hdr_comment("sdk", args, db, len(rows), "( { hash, rva } )")]
    if fmt == "inc":
        for r in rows:
            rva = r["rva_hex"] if r["rva"] is not None else "0x0"
            flag = "" if r["rva"] is not None else "  // UNRESOLVED (%s)" % r["status"]
            out.append("        { %d, %s },  // %s%s%s" % (
                r["hash"], rva, r["name"] or "?", class_note(r), flag))
        return "\n".join(out) + "\n"
    if fmt == "cpp":
        out += [
            "#include <cstdint>",
            "",
            "struct SdkRow { uint32_t hash; uint64_t rva; };",
            "static const SdkRow kMacSdkRows[] = {",
        ]
        for r in rows:
            rva = (r["rva_hex"] + "ull") if r["rva"] is not None else "0ull"
            flag = "" if r["rva"] is not None else "  // UNRESOLVED (%s)" % r["status"]
            out.append("    { %du, %s },  // %s%s%s" % (
                r["hash"], rva, r["name"] or "?", class_note(r), flag))
        out.append("};")
        out.append("static const uint32_t kMacSdkRowCount = %du;" % len(rows))
        return "\n".join(out) + "\n"
    return json.dumps({"table": "sdk", "generated": tstamp(), "tool": TOOL,
                       "game_uuid": db.uuid, "game_version": db.game_version,
                       "db": str(args.db), "spec": table["spec"],
                       "layout": table["layout"], "summary": table_summary(rows),
                       "rows": rows}, indent=1) + "\n"


def emit_pools(table, fmt, args, db):
    rows = table["rows"]
    total = sum(len(r["methods"]) for r in rows)
    out = [hdr_comment("pools", args, db, total,
                       "(g_pools[] PoolStorageProxy RVAs: %d pools x %d methods)" % (
                           len(rows), len(POOL_SUFFIXES)),
                       source="%s symbols table, mangled PoolStorageProxy<Pool>::<method> "
                              "names (not the DB; pool methods are exports, not hashes)"
                              % args.index)]
    if fmt == "inc":
        out.append("// Format: { hash-less } pool entry -> 5 RVAs in "
                   "Allocate, AllocateAligned, Reallocate, ReallocateAligned, Free order.")
        for r in rows:
            vals = ", ".join(m["rva_hex"] if m["rva"] is not None else "0x0"
                             for m in r["methods"])
            out.append('        { "%s", %s, { %s } },  // %d/%d resolved' % (
                r["pool"], r["tag"], vals, r["resolved"], len(r["methods"])))
        return "\n".join(out) + "\n"
    if fmt == "cpp":
        out += ["#include <cstdint>",
                "",
                "// g_pools[] rows; nullptr placeholders match the source declaration shape.",
                "static const PoolOps kPools[] = {"]
        for r in rows:
            vals = ", ".join(m["rva_hex"] if m["rva"] is not None else "0x0"
                             for m in r["methods"])
            out.append('    {"%s", %s, { %s }, nullptr, nullptr, nullptr, nullptr, nullptr},'
                       % (r["pool"], r["tag"], vals))
        out.append("};")
        return "\n".join(out) + "\n"
    return json.dumps({"table": "pools", "generated": tstamp(), "tool": TOOL,
                       "game_uuid": db.uuid, "game_version": db.game_version,
                       "db": str(args.db), "spec": table["spec"],
                       "layout": table["layout"], "rows": rows,
                       "symbol_rows": table["symbol_rows"]}, indent=1) + "\n"


EMITTERS = {"macrows": emit_macrows, "sdk": emit_sdk, "pools": emit_pools}


def class_note(row):
    """Short comment tag for rows that are not exact function starts of size >= 16."""
    cls = row.get("class")
    if cls in ("function-start", "unchecked", "unresolved", None):
        return ""
    if cls == "thunk":
        return " [thunk size=%s]" % row.get("size")
    if cls == "data":
        return " [data seg=%s]" % row.get("seg")
    return " [%s]" % cls


_GENERATED = None


def tstamp():
    """Deterministic build stamp: the DB file mtime, so reruns are byte-identical."""
    return _GENERATED or "unknown"


def set_tstamp(path):
    global _GENERATED
    p = Path(path)
    if not p.is_absolute():
        p = ROOT / p
    try:
        _GENERATED = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(p.stat().st_mtime))
    except OSError:
        _GENERATED = "unknown"
    return _GENERATED


# ------------------------------------------------------------------- comparing
def known_json_rows(path):
    data = read_json(path)
    rows = data.get("rows") if isinstance(data, dict) else data
    out = []
    for i, row in enumerate(rows or []):
        if not isinstance(row, dict):
            continue
        off = row.get("epic_offset", row.get("offset", row.get("rva")))
        item = {"index": row.get("index", i), "hash": int(row["hash"]),
                "name": row.get("name"), "rva": None, "raw": off}
        if off is not None:
            try:
                seg, o = parse_offset(off)
            except (ValueError, TypeError):
                seg, o = 1, int(off)
            item["seg"] = seg
            item["off"] = o
            item["rva"] = seg_base_for_compare(seg) + o
        out.append(item)
    return out


def known_inc_rows(path):
    p = Path(path)
    if not p.is_absolute():
        p = ROOT / p
    text = p.read_text(errors="replace")
    out = []
    for i, m in enumerate(INC_ROW_RE.finditer(text)):
        out.append({"index": i, "hash": int(m.group(1), 0),
                    "rva": int(m.group(2), 0), "name": None})
    return out


def known_pool_rows(path):
    out = []
    for entry in spec_pools(path):
        out.append({"index": len(out), "pool": entry["name"],
                    "rvas": entry["spec_rvas"], "tag": entry["tag"]})
    return out


_CMP_SEG_BASE = dict(FALLBACK_SEG_BASE)


def seg_base_for_compare(seg):
    return _CMP_SEG_BASE.get(seg, 0)


def compare_macrows(table, known, known_path):
    gen = {r["hash"]: r for r in table["rows"]}
    order_gen = [r["hash"] for r in table["rows"]]
    order_known = [r["hash"] for r in known]
    res = {"kind": "macrows", "known": str(known_path),
           "rows_generated": len(order_gen), "rows_known": len(order_known),
           "hash_order_identical": order_gen == order_known,
           "match": [], "rva_mismatch": [], "generated_unresolved": [],
           "known_unresolved": [], "only_in_known": [], "only_in_generated": []}
    for idx, krow in enumerate(known):
        h = krow["hash"]
        grow = gen.get(h)
        pos = order_known.index(h) if h in order_known else idx
        if grow is None:
            res["only_in_known"].append({"index": pos, "hash": h, "hash_hex": hx(h),
                                         "known_rva": hx(krow["rva"]) if krow["rva"] is not None else None})
            continue
        if grow["rva"] is None and krow["rva"] is None:
            res["generated_unresolved"].append({"index": pos, "hash": h, "reason": "both-unresolved"})
        elif grow["rva"] is None:
            res["generated_unresolved"].append({
                "index": pos, "hash": h, "hash_hex": hx(h), "name": grow["name"],
                "status": grow["status"],
                "known_rva": hx(krow["rva"]), "known_name": krow["name"]})
        elif krow["rva"] is None:
            res["known_unresolved"].append({
                "index": pos, "hash": h, "hash_hex": hx(h), "name": grow["name"],
                "generated_rva": grow["rva_hex"]})
        elif grow["rva"] == krow["rva"]:
            res["match"].append({"index": pos, "hash": h})
        else:
            res["rva_mismatch"].append({
                "index": pos, "hash": h, "hash_hex": hx(h), "name": grow["name"],
                "generated_rva": grow["rva_hex"], "known_rva": hx(krow["rva"]),
                "known_name": krow["name"]})
    known_hashes = set(order_known)
    res["only_in_generated"] = [
        {"index": i, "hash": h, "hash_hex": hx(h)} for i, h in enumerate(order_gen)
        if h not in known_hashes]
    return res


def compare_inc(table, known, known_path):
    gen = {r["hash"]: r for r in table["rows"]}
    order_gen = [r["hash"] for r in table["rows"]]
    order_known = [k["hash"] for k in known]
    res = {"kind": "inc", "known": str(known_path),
           "rows_generated": len(order_gen), "rows_known": len(order_known),
           "hash_order_identical": order_gen == order_known,
           "match": [], "rva_mismatch": [], "generated_unresolved": [],
           "known_unresolved": [], "only_in_known": [], "only_in_generated": []}
    for idx, krow in enumerate(known):
        h = krow["hash"]
        grow = gen.get(h)
        if grow is None:
            res["only_in_known"].append({"index": idx, "hash": h, "hash_hex": hx(h),
                                         "known_rva": hx(krow["rva"])})
            continue
        if grow["rva"] is None:
            res["generated_unresolved"].append({
                "index": idx, "hash": h, "hash_hex": hx(h), "name": grow["name"],
                "status": grow["status"], "known_rva": hx(krow["rva"])})
        elif grow["rva"] == krow["rva"]:
            res["match"].append({"index": idx, "hash": h})
        else:
            spec = grow.get("spec_rva")
            res["rva_mismatch"].append({
                "index": idx, "hash": h, "hash_hex": hx(h), "name": grow["name"],
                "generated_rva": grow["rva_hex"], "known_rva": hx(krow["rva"]),
                "generated_class": grow["class"], "generated_size": grow["size"],
                "known_matches_spec": (krow["rva"] == spec) if spec is not None else None,
                "generated_matches_spec": (grow["rva"] == spec) if spec is not None else None})
    known_hashes = set(order_known)
    res["only_in_generated"] = [
        {"index": i, "hash": h, "hash_hex": hx(h)} for i, h in enumerate(order_gen)
        if h not in known_hashes]
    return res


def compare_pools(table, known, known_path):
    gen = {r["pool"]: r for r in table["rows"]}
    res = {"kind": "pools", "known": str(known_path),
           "rows_generated": len(gen), "rows_known": len(known),
           "match": [], "rva_mismatch": [], "generated_unresolved": [],
           "only_in_known": [], "only_in_generated": [], "hash_order_identical": None}
    known_names = [k["pool"] for k in known]
    for krow in known:
        grow = gen.get(krow["pool"])
        if grow is None:
            res["only_in_known"].append({"pool": krow["pool"]})
            continue
        for pos, exp in enumerate(krow["rvas"]):
            method = grow["methods"][pos] if pos < len(grow["methods"]) else None
            if method is None or method["rva"] is None:
                res["generated_unresolved"].append({
                    "pool": krow["pool"], "pos": pos, "known_rva": hx(exp)})
            elif method["rva"] == exp:
                res["match"].append({"pool": krow["pool"], "pos": pos})
            else:
                res["rva_mismatch"].append({
                    "pool": krow["pool"], "pos": pos, "symbol": method["symbol"],
                    "generated_rva": method["rva_hex"], "known_rva": hx(exp)})
    res["only_in_generated"] = [{"pool": n} for n in gen if n not in known_names]
    return res


def infer_kind(path, args):
    if args.compare_as:
        return args.compare_as
    low = str(path).lower()
    if ("macsupport" in low or "machsupport" in low or "pools" in low
            or low.endswith(".cpp")):
        return "pools"
    if "macsdk" in low or low.endswith(".inc") or "sdk" in low or "cet_epic_rows" in low:
        return "inc"
    return "json"


def run_compare(path, kind, tables, args):
    if kind == "pools":
        table = tables.get("pools")
        if table is None:
            warn("--compare %s is a pools target but --only does not include pools" % path)
            return None
        known = known_pool_rows(path)
        return compare_pools(table, known, path)
    if kind == "inc":
        table = tables.get("sdk")
        if table is None:
            warn("--compare %s is an sdk/inc target but --only does not include sdk" % path)
            return None
        known = known_inc_rows(path)
        return compare_inc(table, known, path)
    table = tables.get("macrows")
    if table is None:
        warn("--compare %s is a macrows/JSON target but --only does not include macrows" % path)
        return None
    known = known_json_rows(path)
    return compare_macrows(table, known, path)


def print_compare(res):
    if res is None:
        return
    kind = res["kind"]
    print("\n== compare %s (%s)" % (res["known"], kind))
    if kind == "pools":
        total = len(res["match"]) + len(res["rva_mismatch"]) + len(res["generated_unresolved"])
        print("   rvas compared      : %d" % total)
    else:
        print("   rows generated     : %d" % res["rows_generated"])
        print("   rows known-good    : %d" % res["rows_known"])
        print("   hash set/order     : %s" % ("identical" if res["hash_order_identical"]
                                                else "DIFFERENT"))
        if res.get("only_in_known"):
            print("   only in known-good : %d" % len(res["only_in_known"]))
        if res.get("only_in_generated"):
            print("   only in generated  : %d" % len(res["only_in_generated"]))
    print("   exact match        : %d" % len(res["match"]))
    print("   rva mismatch       : %d" % len(res["rva_mismatch"]))
    print("   generated missing  : %d" % len(res["generated_unresolved"]))
    if res.get("known_unresolved"):
        print("   known-good missing : %d" % len(res["known_unresolved"]))
    for item in res["rva_mismatch"]:
        if kind == "pools":
            print("     MISMATCH %s[%d] %s: generated %s known %s" % (
                item["pool"], item["pos"], item["symbol"], item["generated_rva"],
                item["known_rva"]))
        else:
            print("     MISMATCH [%d] %s %s: generated %s known %s%s" % (
                item["index"], item["hash_hex"], item.get("name") or "?",
                item["generated_rva"], item["known_rva"],
                (" (generated class %s/%s)" % (item.get("generated_class"),
                                               item.get("generated_size"))
                 if item.get("generated_class") else "")))
    for item in res["generated_unresolved"]:
        if kind == "pools":
            print("     UNRESOLVED %s[%d]: known %s" % (item["pool"], item["pos"],
                                                        item["known_rva"]))
        else:
            print("     UNRESOLVED [%d] %s %s (%s): known %s" % (
                item["index"], item["hash_hex"], item.get("name") or "?",
                item.get("status"), item.get("known_rva")))
    for item in res.get("known_unresolved") or []:
        print("     NEW-RESOLUTION [%d] %s %s: generated %s (known-good had none)" % (
            item["index"], item["hash_hex"], item.get("name") or "?", item["generated_rva"]))
    for item in res.get("only_in_known") or []:
        print("     MISSING-IN-GENERATED %s" % item)
    for item in res.get("only_in_generated") or []:
        print("     EXTRA-IN-GENERATED %s" % item)


# ------------------------------------------------------------------------ main
def parse_args(argv):
    p = argparse.ArgumentParser(
        description="Emit baked Steam-RVA tables (MacRows, SDK table, g_pools) from the Epic DB.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="Exit codes: 0 ok, 2 unresolved rows with --fail-on-missing, "
               "3 --strict-compare mismatch, 1 hard error.")
    p.add_argument("--db", default=DEFAULT_DB, help="Epic DB (default %(default)s)")
    p.add_argument("--index", default=DEFAULT_INDEX,
                   help="binary index sqlite (default %(default)s)")
    p.add_argument("--names", default=DEFAULT_NAMES,
                   help="hash -> name JSON for comments (default %(default)s)")
    p.add_argument("--only", action="append", default=None, metavar="T",
                   help="macrows|sdk|pools|all (comma separated or repeated, default all)")
    p.add_argument("--emit", action="append", default=None, metavar="F",
                   help="cpp|inc|json (comma separated or repeated, default cpp,inc,json)")
    p.add_argument("--outdir", default=DEFAULT_OUTDIR, help="default %(default)s")
    p.add_argument("--prefix", default=DEFAULT_PREFIX,
                   help="output file prefix (default %(default)s)")
    p.add_argument("--macrows-from", default=DEFAULT_MACROWS_SPEC,
                   help="MacRows membership/order spec (default %(default)s)")
    p.add_argument("--sdk-from", default=DEFAULT_SDK_SPEC,
                   help="SDK row spec with the hash list (default %(default)s)")
    p.add_argument("--pools-from", default=DEFAULT_POOLS_SPEC,
                   help="g_pools spec (pool names + tags) (default %(default)s)")
    p.add_argument("--extra", action="append", default=[],
                   help="derivation JSON used ONLY to fill hashes the DB cannot resolve")
    p.add_argument("--fail-on-missing", action="store_true",
                   help="exit 2 if any row stays unresolved")
    p.add_argument("--compare", action="append", default=[], metavar="PATH",
                   help="known-good table to diff against (JSON rows / {hash,rva} inc / "
                        "MacSupport.cpp). Repeatable.")
    p.add_argument("--compare-as", choices=["macrows", "inc", "pools"], default=None,
                   help="force the compare target kind instead of inferring from the name")
    p.add_argument("--strict-compare", action="store_true",
                   help="exit 3 if any compare target shows a mismatch or extra/missing row")
    p.add_argument("--no-binary-check", action="store_true",
                   help="skip the LC_FUNCTION_STARTS check of every emitted RVA")
    p.add_argument("--dry-run", action="store_true", help="print the summary, write nothing")
    p.add_argument("-q", "--quiet", action="store_true", help="summary only")
    return p.parse_args(argv)


def split_multi(values, allowed, default):
    if not values:
        return list(default)
    out = []
    for value in values:
        for part in str(value).split(","):
            part = part.strip().lower()
            if not part:
                continue
            if part == "all":
                for t in allowed:
                    if t not in out:
                        out.append(t)
                continue
            if part not in allowed:
                die("unknown value %r (allowed: %s)" % (part, ", ".join(allowed)))
            if part not in out:
                out.append(part)
    return out


def main(argv=None):
    args = parse_args(argv if argv is not None else sys.argv[1:])
    only = split_multi(args.only, TABLES, TABLES)
    formats = split_multi(args.emit, FORMATS, FORMATS)

    set_tstamp(args.db)
    db = Db(args.db)
    index = Index(args.index)
    # The index tells us the segment bases; keep the comparison parser in sync so
    # a seg-2/seg-3 DB offset is converted the same way on both sides.
    _CMP_SEG_BASE.update(index.seg_base)
    if db.uuid and db.uuid != GAME_UUID:
        warn("DB uuid %s differs from the expected Epic 2.5.0 uuid %s" % (db.uuid, GAME_UUID))
    names = load_names(args.names)
    extras = ExtraSources(args.extra)

    tables = {}
    for name in only:
        tables[name] = GENERATORS[name](args, db, index, extras, names)

    if args.no_binary_check:
        for table in tables.values():
            for row in table["rows"]:
                if "class" in row:
                    row["class"] = "unchecked"
                for method in row.get("methods", []):
                    method["class"] = "unchecked"

    outdir = Path(args.outdir)
    if not outdir.is_absolute():
        outdir = ROOT / outdir
    written = []
    if not args.dry_run:
        outdir.mkdir(parents=True, exist_ok=True)

    for name, table in tables.items():
        for fmt in formats:
            text = EMITTERS[name](table, fmt, args, db)
            path = outdir / ("%s_%s.%s" % (args.prefix, name, fmt))
            if not args.dry_run:
                path.write_text(text)
                written.append(str(path.relative_to(ROOT)) if str(path).startswith(str(ROOT)) else str(path))

    # combined plain-JSON form
    combined = {
        "generated": tstamp(), "tool": TOOL, "game_uuid": db.uuid,
        "game_version": db.game_version, "db": str(args.db), "index": str(args.index),
        "db_stats": db.stats, "index_uuid": index.meta("uuid"),
        "index_binary": index.meta("binary"),
        "tables": {},
    }
    for name, table in tables.items():
        entry = {"layout": table["layout"], "spec": table["spec"], "rows": table["rows"]}
        if name != "pools":
            entry["summary"] = table_summary(table["rows"])
        if name == "pools":
            entry["symbol_rows"] = table["symbol_rows"]
        combined["tables"][name] = entry
    # combined plain-JSON form is always written: it is the machine-readable table set
    path = outdir / "tables.json"
    if not args.dry_run:
        path.write_text(json.dumps(combined, indent=1) + "\n")
        written.append(str(path.relative_to(ROOT)) if str(path).startswith(str(ROOT)) else str(path))

    # ---- summary
    unresolved_total = 0
    print("gen_tables: db=%s (uuid %s, %s verified / %s total)" % (
        args.db, db.uuid, db.stats.get("verified", "?"), db.stats.get("total", "?")))
    print("            index=%s (uuid %s, %s functions)" % (
        args.index, index.meta("uuid"), index.meta("function_count")))
    for name, table in tables.items():
        if name == "pools":
            flat = table["symbol_rows"]
            unresolved = [r for r in flat if r["rva"] is None]
            unresolved_total += len(unresolved)
            classes = {}
            for r in flat:
                classes[r["class"]] = classes.get(r["class"], 0) + 1
            print("  %-8s %3d pools / %3d RVAs  resolved %d  classes %s" % (
                name, len(table["rows"]), len(flat), len(flat) - len(unresolved), classes))
            for r in unresolved:
                print("           UNRESOLVED %s[%d] %s" % (r["pool"], r["pos"], r["symbol"]))
            continue
        s = table_summary(table["rows"])
        unresolved_total += len(s["unresolved"])
        print("  %-8s %3d rows   resolved %d  status %s  classes %s" % (
            name, s["rows"], s["resolved"], s["by_status"], s["by_class"]))
        if s["spec_compared"]:
            print("           spec-vs-generated: %d of %d unchanged (spec %s)" % (
                s["spec_equal"], s["spec_compared"], table["spec"]))
        for item in s["not_function_start"]:
            print("           NOTE [%d] %s %s is %s%s" % (
                item["index"], item["hash_hex"], item["name"] or "?", item["class"],
                (" size=%s" % item["size"]) if item["size"] else ""))
        for item in s["unresolved"]:
            print("           UNRESOLVED [%d] %s %s (%s)" % (
                item["index"], item["hash_hex"], item["name"] or "?", item["status"]))

    compare_results = []
    for path in args.compare:
        kind = infer_kind(path, args)
        res = run_compare(path, kind, tables, args)
        if res is not None:
            compare_results.append(res)
            print_compare(res)

    if written:
        print("wrote %d files under %s" % (len(written), args.outdir))
        print("  " + "\n  ".join(written))
    elif args.dry_run:
        print("dry run: nothing written")

    failed = False
    if args.fail_on_missing and unresolved_total:
        print("gen_tables: FAIL unresolved rows: %d (--fail-on-missing)" % unresolved_total,
              file=sys.stderr)
        failed = True
    if args.strict_compare:
        for res in compare_results:
            bad = (res["rva_mismatch"] or res["generated_unresolved"]
                   or res.get("only_in_known") or res.get("only_in_generated"))
            if bad:
                print("gen_tables: FAIL compare %s shows mismatches (--strict-compare)"
                      % res["known"], file=sys.stderr)
                failed = True
    return 3 if (failed and args.strict_compare) else (2 if failed else 0)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except BrokenPipeError:
        sys.exit(0)
