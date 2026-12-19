#!/usr/bin/env python3
"""Plugin triage -- which address-resolution mechanism does a RED4ext plugin use, and how
much of its baked address material is unsafe on the Epic 2.5.0 build?

The mechanism decides the whole direction of a port (docs/JOURNEY.md sections 5 and 10):

  * loader-db   the plugin asks the host for addresses (RED4ext_ResolveAddress,
                cyberpunk2077_addresses.json / RED4EXT_SDK_ADDRESS_DB).  Fix the host DB,
                the plugin is fine.
  * own-tables  the plugin bakes its own tables (MacRows / macOSAddressTable / g_pools /
                Mac::Install*).  Every baked RVA has to be checked and replaced by hand.
  * both        both paths exist; both must be fixed.

Everything here is static: the tool never launches the game and never writes to the
artifacts it reads.

WHAT IT DOES
  1. mechanism detection from symbols (`nm -m` + c++filt) and from strings in the file.
  2. undefined symbols, split into "provided by <lib>" and "(dynamically looked up)".
     The second class is the flat-namespace import that makes dlopen fail
     ("symbol not found in flat namespace '_tweakxl_...'").
  3. baked table enumeration: scans the const/data sections of the Mach-O for runs of
     {u32 hash, u32 pad, u64 rva} (16-byte stride), {u32 hash, u64 rva} (12-byte stride)
     and {u32 hash, u32 rva} (8-byte stride) rows.  A run only counts as a table when its
     hashes are known address hashes (Epic DB / Steam DBs / hash_names.json) at a rate
     that noise cannot reach, or when it carries Mac-only 0xC0DE ids.  Identical copies
     (one per translation unit) are folded into one table with a copy count.
  4. addresses from `movz`/`movk` immediate pairs in __text whose 32-bit value is a known
     address hash (a hash literal compiled into code rather than into a table).
  5. every address is classified against the verified Epic DB and the Steam DBs:
        mapped      equals the verified Epic value (after segment derivation)
        mismatch    hash verified in the Epic DB, baked value differs, value is not Steam
        unverified  hash in the Epic DB but not verified -> does not resolve at runtime
        suspect     the baked value IS a Steam 2.x value for that hash (Steam residual)
        unmapped    hash absent from the Epic DB (Mac-only id or an SDK hash the DB lacks)
  6. the redscript/native surface (embedded .reds strings, `native func` declarations in a
     source tree when one is given).

WHAT IT DOES NOT DO
  * It does not prove that a `mapped` address is the *right* function: an exact
    LC_FUNCTION_STARTS entry can still be the wrong body (docs/JOURNEY.md, Handle_ctor).
    Prologue evidence is tools/hook_preflight.py (lane F); segment/function-start checks are
    tools/table_lint.py (lane C).
  * It cannot derive address hashes from redscript `native func` names: RED4ext address
    hashes are FNV-1a-style hashes of the decorated symbol in the address DB, and no
    generator for that mapping exists in this repository.  The redscript section therefore
    reports names and counts and says "unknown" for hashes instead of guessing.
  * A table whose hashes are all unknown to every local DB is indistinguishable from noise
    and is not reported (see `--min-known-frac`).

USAGE
  python3 tools/plugin_triage.py out/Codeware.working.dylib
  python3 tools/plugin_triage.py out/modsettings-build/mod_settings.dylib \
      --source upstream/mod_settings-src/src --out-dir out/triage
  python3 tools/plugin_triage.py X.dylib --no-write --json -            # JSON to stdout
Exit code: 0 on a completed analysis, 1 on a real failure (unreadable/not a Mach-O,
missing dependencies table).  --fail-on-suspect turns "suspect rows found" into exit 2.
"""
import argparse
import collections
import json
import os
import re
import struct
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent

SEG_NUM = {"__TEXT": 1, "__DATA_CONST": 2, "__DATA": 3}
TEXT_BASE = 0x100000000  # vmaddr of __TEXT == image base

# A row's rva has to land inside the game image (__TEXT .. end of __DATA).
RVA_MIN = 0x1000
LITERAL_MIN = 0x100000
RVA_MAX = 0x200000000

# Mac-only hash ids the Mac ports use for rows that have no SDK hash.
MAC_ONLY_MASK = 0xFFFF0000
MAC_ONLY_TAG = 0xC0DE0000

LAYOUTS = [
    ("u32hash+u32pad+u64rva", 16, struct.Struct("<IIQ")),
    ("u32hash+u64rva", 12, struct.Struct("<IQ")),
    ("u32hash+u32rva", 8, struct.Struct("<II")),
]

MECH_SYMBOL_NEEDLES = [
    "RED4ext_ResolveAddress",
    "MacAddressResolver",
    "MacRows",
    "MacGameBase",
    "Mac::Install",
    "MacAddresses",
    "g_pools",
    "PoolStorageProxy",
    "OpcodeHandlers",
    "Mac::Vault",
    "MacVault",
    "macOSAddressTable",
    "UniversalReloc",
]
MECH_STRING_NEEDLES = [
    "cyberpunk2077_addresses.json",
    "RED4EXT_SDK_ADDRESS_DB",
    "cyberpunk2077_addresses",
    "addresses.json",
    "RED4ext_ResolveAddress",
]
RESOLVER_SYMBOL_NEEDLES = ["MacAddressResolver", "ResolveAddress", "MacRows"]
SDK_SYMBOL_NEEDLES = ["UniversalReloc", "macOSAddressTable"]

# First rows of the two address maps a Mac port bakes. A row with one of these hashes
# starts a new table (and names it). 240386859 is "Main", the first row of the vendored
# SDK table (RED4ext/Relocation-inl.hpp, macOSAddressTable); 0xC0DE0001 is the first row of
# the port's own resolver map (MacRows in MacAddressResolver.cpp). Override with
# --anchors FILE = {"2420386859": "name", ...} (decimal or 0x hash keys).
TABLES_START_SIGNATURE = {
    240386859: "macOSAddressTable",
    0xC0DE0001: "MacRows",
}

RISK = {"suspect": 0, "mismatch": 1, "unverified": 2, "unmapped": 3, "mapped": 4}

ACTION = {
    "suspect": "replace the Steam RVA with the verified Epic value (or a derived one)",
    "mismatch": "review: baked value differs from the verified Epic entry; one of the two is wrong",
    "unverified": "no verified Epic anchor: derive the address and verify it before use",
    "unmapped": "no Epic DB entry (Mac-only id or SDK hash the DB lacks): needs prologue evidence",
    "mapped": "none",
}


# ----------------------------------------------------------------------------- helpers
def hx(v):
    return "0x%x" % v


def load_json(path, default=None):
    try:
        with open(path, "r") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return default


def parse_db_offset(text):
    """'1:0x19cde68' or '0x19cde68' -> (segment, offset)."""
    if isinstance(text, int):
        return 1, text
    text = str(text).strip()
    if ":" in text:
        seg, off = text.split(":", 1)
        return int(seg), int(off, 16)
    return 1, int(text, 16)


class HashDB:
    """Verified Epic addresses + Steam 2.5 values + optional Steam dictionary + names."""

    def __init__(self, epic_db_path, steam_paths, steam_dict_path, names_path,
                 index_sqlite=None, warnings=None):
        self.warnings = warnings if warnings is not None else []
        self.epic = {}          # hash -> (seg, off, verified)
        self.steam = collections.defaultdict(set)   # hash -> {steam rva}
        self.names = {}         # hash -> name
        self.known = set()      # every hash any local source knows
        self.segments = []      # [(name, vmaddr, vmsize)]

        db = load_json(epic_db_path, {}) or {}
        for entry in db.get("Addresses", []):
            try:
                h = int(entry["hash"])
            except (KeyError, TypeError, ValueError):
                continue
            seg, off = parse_db_offset(entry.get("offset", "1:0x0"))
            self.epic[h] = (seg, off, bool(entry.get("verified")))
            self.known.add(h)
            if entry.get("name"):
                self.names.setdefault(h, entry["name"])

        for path in steam_paths:
            data = load_json(path, {}) or {}
            for entry in data.get("Addresses", []):
                try:
                    h = int(entry["hash"])
                except (KeyError, TypeError, ValueError):
                    continue
                self.known.add(h)
                seg, off = parse_db_offset(entry.get("offset", "1:0x0"))
                if off:
                    self.steam[h].add(off)

        # lane A's dictionary: {"values":{"0x<rva>":{"hash","name","sources"}},
        #                        "by_hash":{"<hash>":{"steam":"1:0x...","name"}}}
        steam_dict = load_json(steam_dict_path, {}) or {}
        for key, val in (steam_dict.get("values") or {}).items():
            if not isinstance(val, dict):
                continue
            hashes = val.get("hashes") or ([val.get("hash")] if val.get("hash") else [])
            rva = self._rva(key)
            for hash_text in hashes:
                try:
                    h = int(hash_text)
                except (TypeError, ValueError):
                    continue
                self.known.add(h)
                if rva is not None:
                    self.steam[h].add(rva)
                if val.get("name"):
                    self.names.setdefault(h, val["name"])
        for key, val in (steam_dict.get("by_hash") or {}).items():
            if not isinstance(val, dict):
                continue
            try:
                h = int(key)
            except (TypeError, ValueError):
                continue
            self.known.add(h)
            rva = self._rva(val.get("steam"))
            if rva is not None:
                self.steam[h].add(rva)
            if val.get("name"):
                self.names.setdefault(h, val["name"])

        names = load_json(names_path, {}) or {}
        for key, name in names.items():
            try:
                h = int(key)
            except (TypeError, ValueError):
                continue
            self.known.add(h)
            self.names.setdefault(h, name)

        self.segments = self._load_segments(index_sqlite)

    @staticmethod
    def _rva(text):
        """'1:0x37d60cc' or '0x37d60cc' or 0x37d60cc -> the image-relative rva."""
        if text is None:
            return None
        if isinstance(text, int):
            return text
        text = str(text).strip()
        if ":" in text:
            text = text.split(":", 1)[1]
        try:
            return int(text, 16)
        except ValueError:
            return None

    def _load_segments(self, index_sqlite):
        if not index_sqlite:
            return []
        try:
            import sqlite3
            con = sqlite3.connect("file:%s?mode=ro" % index_sqlite, uri=True)
            rows = list(con.execute("select name, vmaddr, vmsize from segments"))
            con.close()
        except Exception as exc:                      # noqa: BLE001 - report, do not crash
            self.warnings.append("index segments unavailable (%s): %s" % (index_sqlite, exc))
            return []
        return [(n, va, vs) for n, va, vs in rows if n in SEG_NUM]

    def derive(self, rva):
        """Image-relative rva -> (seg, seg-relative offset) using the real game segment map."""
        absolute = TEXT_BASE + rva
        for name, vmaddr, vmsize in self.segments:
            if vmaddr <= absolute < vmaddr + vmsize:
                return SEG_NUM[name], absolute - vmaddr
        return None, None

    def classify(self, hash_value, rva):
        epic = self.epic.get(hash_value)
        steam_hit = rva in self.steam.get(hash_value, ())
        if epic is not None:
            seg, off, verified = epic
            if steam_hit:
                return "suspect"
            if verified and rva == off:
                return "mapped"
            if verified:
                # the value is right when it is the same address expressed segment-relative
                dseg, doff = self.derive(rva)
                if dseg == seg and doff == off:
                    return "mapped"
                return "mismatch"
            return "unverified"
        if steam_hit:
            return "suspect"
        return "unmapped"

    def name(self, hash_value):
        return self.names.get(hash_value)


# ----------------------------------------------------------------------------- Mach-O
class MachO:
    def __init__(self, path, warnings):
        self.path = Path(path)
        self.warnings = warnings
        self.raw = self.path.read_bytes()
        if self.raw[:4] not in (b"\xcf\xfa\xed\xfe", b"\xfe\xed\xfa\xcf",
                                b"\xca\xfe\xba\xbe", b"\xbe\xba\xfe\xca"):
            raise ValueError("%s is not a Mach-O file" % path)
        import lief
        self.binary = lief.parse(str(self.path))
        if self.binary is None:
            raise ValueError("lief could not parse %s" % path)
        if not hasattr(self.binary, "segments"):      # a fat file: take the first slice
            fat = lief.MachO.parse(str(self.path))
            self.binary = fat.at(0)
            warnings.append("%s is a fat Mach-O; analysing the first slice" % path)
        header = self.binary.header
        self.arch = {0x0100000C: "arm64", 0x01000007: "x86_64",
                     12: "arm", 7: "i386"}.get(int(header.cpu_type), str(header.cpu_type))
        self.segments = []
        for seg in self.binary.segments:
            sections = []
            for sect in seg.sections:
                if sect.size and sect.offset:
                    sections.append((sect.name, sect.virtual_address, sect.size,
                                     sect.offset))
            self.segments.append((seg.name, seg.virtual_address, seg.file_offset,
                                  seg.file_size, sections))
        self.libraries = [lib.name for lib in self.binary.libraries]
        self.symbols = self._symbols()

    def _symbols(self):
        """[(address, demangled name)] for defined symbols, via nm + c++filt."""
        try:
            raw = subprocess.run(["nm", "-m", str(self.path)], capture_output=True,
                                 text=True, timeout=600)
            lines = raw.stdout.splitlines()
        except (OSError, subprocess.SubprocessError) as exc:
            self.warnings.append("nm failed (%s); table naming will be anonymous" % exc)
            return []
        defined = []
        for line in lines:
            m = re.match(r"^([0-9a-fA-F]{16}) \(([^,]+),([^)]+)\) (.*)$", line)
            if not m:
                continue
            addr = int(m.group(1), 16)
            rest = m.group(4)
            # strip the symbol kind: "external", "non-external (was a private external)",
            # "weak external", "internal", ...
            rest = re.sub(r"^(non-external|weak external|external|internal|undefined)"
                          r"( \(was a private external\))? ", "", rest)
            defined.append((addr, rest))
        names = [n for _, n in defined]
        demangled = self._demangle(names)
        return [(addr, demangled[i] if i < len(demangled) else names[i])
                for i, (addr, _) in enumerate(defined)]

    @staticmethod
    def _demangle(names):
        if not names:
            return []
        try:
            raw = subprocess.run(["c++filt"], input="\n".join(names), capture_output=True,
                                 text=True, timeout=600)
            out = raw.stdout.splitlines()
            return out if len(out) == len(names) else names
        except (OSError, subprocess.SubprocessError):
            return names

    def section_bytes(self, name_filter=None, min_size=64):
        """Yield (segname, sectname, fileoff, size) for sections with real file content."""
        for segname, _vmaddr, _fileoff, _filesize, sections in self.segments:
            if segname == "__LINKEDIT":
                continue
            for sectname, _vaddr, size, offset in sections:
                if size < min_size:
                    continue
                if name_filter and sectname not in name_filter:
                    continue
                if offset + size > len(self.raw):
                    size = max(0, len(self.raw) - offset)
                if size < min_size:
                    continue
                yield segname, sectname, offset, size

    def text_sections(self):
        return list(self.section_bytes(name_filter={"__text"}, min_size=16))

    def nearest_symbol(self, fileoff):
        """Nearest defined symbol at or before fileoff (file offset, not vmaddr)."""
        if not self.symbols:
            return None
        target = self.text_vmaddr_for(fileoff)
        if target is None:
            return None
        best = None
        for addr, name in self.symbols:
            if addr <= target and (best is None or addr > best[0]):
                best = (addr, name)
        if best is None:
            return None
        return best[1], target - best[0]

    def text_vmaddr_for(self, fileoff):
        for segname, vmaddr, file_offset, file_size, _sections in self.segments:
            if file_size and file_offset <= fileoff < file_offset + file_size:
                return vmaddr + (fileoff - file_offset)
        return None

    def owner_symbol(self, fileoff, max_distance=0x8000):
        near = self.nearest_symbol(fileoff)
        if not near:
            return None, None
        name, distance = near
        if distance <= max_distance:
            return name, distance
        return None, distance


def undefined_symbols(path, warnings):
    """Undefined imports split by provider. '(dynamically looked up)' = flat namespace."""
    try:
        raw = subprocess.run(["nm", "-m", str(path)], capture_output=True, text=True,
                             timeout=600)
    except (OSError, subprocess.SubprocessError) as exc:
        warnings.append("nm -m failed: %s" % exc)
        return [], []
    provided, looked_up = [], []
    for line in raw.stdout.splitlines():
        if "(undefined)" not in line:
            continue
        m = re.match(r"^\s+\(undefined\)\s+(weak external|external)\s+(.*)$", line)
        if not m:
            continue
        kind, body = m.group(1), m.group(2)
        prov = re.search(r"\(from ([^)]+)\)\s*$", body)
        dyn = "(dynamically looked up)" in body
        symbol = re.sub(r"\s*\((from [^)]+|dynamically looked up)\)\s*$", "", body).strip()
        entry = {"symbol": symbol, "kind": kind,
                 "provider": prov.group(1) if prov else None,
                 "flat_namespace": bool(dyn) and not prov}
        (looked_up if entry["flat_namespace"] else provided).append(entry)
    return provided, looked_up


# ----------------------------------------------------------------------------- tables
def plausible_row(vals, stride):
    if stride == 16:
        hash_value, pad, rva = vals
        return pad == 0 and hash_value != 0 and RVA_MIN <= rva < RVA_MAX
    hash_value, rva = vals
    return hash_value != 0 and RVA_MIN <= rva < RVA_MAX


def row_of(vals, stride):
    if stride == 16:
        return vals[0], vals[2]
    return vals[0], vals[1]


def scan_layout(mo, stride, st, min_rows):
    """Maximal structurally-plausible runs of this row layout, split at a repeated hash."""
    tables = []
    for segname, sectname, offset, size in mo.section_bytes(min_size=min_rows * stride):
        end = offset + size
        i = offset
        while i + stride <= end:
            vals = st.unpack_from(mo.raw, i)
            if not plausible_row(vals, stride):
                i += 1
                continue
            start = i
            rows = []
            seen = {}
            while i + stride <= end:
                vals = st.unpack_from(mo.raw, i)
                if not plausible_row(vals, stride):
                    break
                hash_value, rva = row_of(vals, stride)
                if hash_value in seen and seen[hash_value] != rva:
                    break          # same hash, different target: a new table started
                seen[hash_value] = rva
                rows.append((i, hash_value, rva))
                i += stride
            if len(rows) >= min_rows:
                tables.append({"segname": segname, "sectname": sectname, "fileoff": start,
                               "rows": rows})
            i = max(i, start + stride)
    return tables


def gate_table(table, known, min_rows, min_known_frac, min_known_hits):
    rows = table["rows"]
    hits = sum(1 for _o, h, _r in rows if h in known)
    mac_only = sum(1 for _o, h, _r in rows if (h & MAC_ONLY_MASK) == MAC_ONLY_TAG)
    table["known_hits"] = hits
    table["mac_only"] = mac_only
    if mac_only >= 2:
        return True
    if hits < min_known_hits:
        return False
    return hits >= min_known_frac * len(rows)


def split_at_signatures(rows, signatures, min_rows):
    """Split a structural run wherever a known table-start row appears."""
    starts = [i for i, (_o, h, _r) in enumerate(rows) if h in signatures]
    if not starts or starts[0] != 0:
        starts = [0] + starts
    pieces = []
    for n, begin in enumerate(starts):
        finish = starts[n + 1] if n + 1 < len(starts) else len(rows)
        piece = rows[begin:finish]
        if len(piece) >= min_rows:
            signature = signatures.get(piece[0][1])
            pieces.append((piece, signature))
    return pieces


def name_table(table, mo):
    """Give a table a name and say where the name came from."""
    symbol, distance = mo.owner_symbol(table["fileoff"])
    if symbol:
        for needle in ("MacRows", "macOSAddressTable", "g_pools", "Rows", "Table"):
            if needle in symbol:
                return symbol, "symbol", distance
    return None, None, distance


def build_tables(mo, db, signatures=None, min_rows=8, min_known_frac=0.30,
                 min_known_hits=3):
    signatures = signatures or TABLES_START_SIGNATURE
    candidates = []
    for label, stride, st in LAYOUTS:
        # {u32 hash, u32 rva} is the ambiguous one (any two integers look like a row), so it
        # has to clear a higher known-hash bar before it counts as a table.
        frac, hits = min_known_frac, min_known_hits
        if stride == 8:
            frac, hits = max(frac, 0.50), max(hits, 6)
        for table in scan_layout(mo, stride, st, min_rows):
            if not gate_table(table, db.known, min_rows, frac, hits):
                continue
            for rows, signature in split_at_signatures(table["rows"], signatures,
                                                       min_rows):
                piece = dict(table)
                piece["rows"] = rows
                piece["signature"] = signature
                piece["kind"] = label
                piece["stride"] = stride
                if len(rows) != len(table["rows"]):
                    gate_table(piece, db.known, min_rows, frac, hits)
                candidates.append(piece)
    # keep the longest candidate for every byte range (a run read at a wrong phase is a
    # subset of the run read at the right one, and the right one has the known hashes)
    kept = []
    for table in sorted(candidates, key=lambda t: (-len(t["rows"]), t["fileoff"])):
        start = table["fileoff"]
        end = start + len(table["rows"]) * table["stride"]
        if any(o["stride"] == table["stride"] and o["fileoff"] <= start and
               end <= o["fileoff"] + len(o["rows"]) * o["stride"] for o in kept):
            continue
        kept.append(table)
    kept.sort(key=lambda t: t["fileoff"])

    # fold identical copies (one per translation unit) into one entry
    grouped = collections.OrderedDict()
    for table in kept:
        key = tuple((h, r) for _o, h, r in table["rows"])
        grouped.setdefault(key, []).append(table)

    has_resolver = any(any(n in sym for n in RESOLVER_SYMBOL_NEEDLES)
                       for sym in (name for _a, name in mo.symbols))
    has_sdk = any(any(n in sym for n in SDK_SYMBOL_NEEDLES)
                  for sym in (name for _a, name in mo.symbols))

    out = []
    anonymous = 0
    for _key, sites in grouped.items():
        first = sites[0]
        mac_only = sum(1 for _o, h, _r in first["rows"] if (h & MAC_ONLY_MASK) == MAC_ONLY_TAG)
        signature = first.get("signature")
        symbol, _sym_source, distance = name_table(first, mo)
        if signature:
            name, name_source = signature, "table-start-signature"
        elif symbol:
            name, name_source = "%s+%s" % (symbol, hx(distance)), "enclosing-symbol"
        elif mac_only >= 2 and has_resolver:
            name, name_source = "MacRows?", "mac-only-ids+resolver-symbol"
        elif len(sites) > 1 and has_sdk:
            name, name_source = "macOSAddressTable?", "sdk-symbol+per-TU-copies"
        elif len(sites) > 1:
            name, name_source = "table-copies?", "per-TU-copies"
        else:
            anonymous += 1
            name = "table%d@%s" % (anonymous, hx(first["fileoff"]))
            name_source = "anonymous"
        counts = collections.Counter()
        for _off, h, rva in first["rows"]:
            counts[db.classify(h, rva)] += 1
        out.append({
            "name": name,
            "name_source": name_source,
            "kind": first["kind"],
            "segname": first["segname"],
            "sectname": first["sectname"],
            "fileoff": hx(first["fileoff"]),
            "vmaddr": hx(mo.text_vmaddr_for(first["fileoff"]) or 0),
            "rows": len(first["rows"]),
            "mapped": counts.get("mapped", 0),
            "suspect": counts.get("suspect", 0),
            "unmapped": counts.get("unmapped", 0),
            "mismatch": counts.get("mismatch", 0),
            "unverified": counts.get("unverified", 0),
            "mac_only_rows": mac_only,
            "known_hashes": first["known_hits"],
            "copies": len(sites),
            "sites": [hx(s["fileoff"]) for s in sites],
            "_rows": first["rows"],
        })
    return out



# ----------------------------------------------------------------------------- literals
IMM_RE = re.compile(r"^\s*(w\d+|x\d+)\s*,\s*#(0x[0-9a-fA-F]+|\d+)"
                     r"(?:\s*,\s*lsl\s*#(\d+))?\s*$")


def hash_literals(mo, db, warnings, wanted=()):
    """`movz`+`movk` immediate pairs in __text whose 32-bit value is a known address hash.

    These are the hash IDs compiled into code (`...Resolve(0xba0c115d)`), i.e. addresses
    asked for at run time from the plugin's own table or from the host.  A literal is not
    an address, so it is classified by hash only.
    """
    try:
        from capstone import Cs, CS_ARCH_ARM64, CS_MODE_ARM
    except ImportError:
        warnings.append("capstone unavailable: hash-literal scan skipped")
        return []
    md = Cs(CS_ARCH_ARM64, CS_MODE_ARM)
    found = []
    for _seg, _sect, offset, size in mo.text_sections():
        code = mo.raw[offset:offset + size]
        pending = {}          # register -> (value, address)
        for insn in md.disasm(code, offset):
            mnemonic = insn.mnemonic
            if mnemonic not in ("movz", "mov", "movk"):
                pending.clear()
                continue
            m = IMM_RE.match(insn.op_str)
            if not m:
                pending.clear()
                continue
            reg, imm, shift = m.group(1), int(m.group(2), 0), int(m.group(3) or 0)
            if mnemonic == "movk":
                base = pending.pop(reg, None)
                if base is None:
                    continue
                value = (base[0] | ((imm << shift) & 0xFFFFFFFF)) & 0xFFFFFFFF
                # an address hash is a large 32-bit value; small immediates are counters,
                # sizes and enums that only look like hashes in a name table
                if value >= LITERAL_MIN and (value in db.known or value in wanted):
                    found.append((base[1], value))
            else:
                pending[reg] = ((imm << shift) & 0xFFFFFFFF, insn.address)
    return found


def classify_hash_only(db, hash_value):
    epic = db.epic.get(hash_value)
    if epic is None:
        return "unmapped"
    return "mapped" if epic[2] else "unverified"



# ----------------------------------------------------------------------------- mechanism
def find_needles(raw, needles):
    hits = []
    for needle in needles:
        if needle in ("Mac::Install", "Mac::Vault"):
            pattern = needle.encode().replace(b"::", b"")
            idx = raw.find(pattern)
            if idx >= 0:
                hits.append(needle)
            continue
        if needle.encode() in raw:
            hits.append(needle)
    return hits


def detect_mechanism(mo, symbol_names, raw):
    symbol_hits = [n for n in MECH_SYMBOL_NEEDLES
                   if any(n in sym for sym in symbol_names)]
    string_hits = find_needles(raw, MECH_STRING_NEEDLES)
    loader = any(n in ("RED4ext_ResolveAddress", "cyberpunk2077_addresses.json",
                       "RED4EXT_SDK_ADDRESS_DB") for n in symbol_hits + string_hits)
    own = bool(symbol_hits) or bool(string_hits)
    if loader and own:
        mechanism = "both"
    elif loader:
        mechanism = "loader-db"
    elif own:
        mechanism = "own-tables"
    else:
        mechanism = "unknown"
    return mechanism, symbol_hits, string_hits


# ----------------------------------------------------------------------------- source hashes
RELOC_TYPES = ("UniversalRelocFunc", "UniversalRelocPtr", "UniversalRelocVtbl", "RawFunc",
               "RawPtr", "RawVtbl", "UniversalRelocBase", "RelocFunc", "RelocPtr",
               "UniRelocFunc", "UniRelocPtr", "UniRelocVtbl")
HASH_ARG_RE = re.compile(r"\(\s*(0x[0-9a-fA-F]{5,8}|\d{5,10})\s*\)")
HOOK_MACRO_RE = re.compile(r"REGISTER_HOOK_HASH\s*\(\s*[^,]+,\s*(0x[0-9a-fA-F]+|\d+)"
                           r"\s*,\s*([A-Za-z_]\w*)")


def source_hashes(source_dir, warnings):
    """Address hashes declared in a plugin source tree.

    A plugin writes its hooks as `UniversalRelocFunc<T> Fn(<hash>)` / `RawFunc<T> Fn(<hash>)`.
    Those hashes are the ones that must resolve at run time; the ones a local DB does not
    know are the plugin's open work.  Parsed with regex over C/C++ sources -- it is a
    declaration-scanner, not a compiler.
    """
    out = []
    if not source_dir:
        return out
    root = Path(source_dir)
    if not root.is_dir():
        warnings.append("source dir %s does not exist" % root)
        return out
    for path in sorted(list(root.rglob("*.cpp")) + list(root.rglob("*.hpp")) +
                       list(root.rglob("*.h")) + list(root.rglob("*.cc"))):
        try:
            text = path.read_text(errors="replace")
        except OSError:
            continue
        for lineno, line in enumerate(text.splitlines(), 1):
            commented = line.lstrip().startswith("//")
            macro = HOOK_MACRO_RE.search(line)
            if macro:
                out.append({"hash": int(macro.group(1), 0), "name": macro.group(2),
                            "file": str(path), "line": lineno, "commented": commented})
            if not any(t in line for t in RELOC_TYPES):
                continue
            for match in HASH_ARG_RE.finditer(line):
                try:
                    value = int(match.group(1), 0)
                except ValueError:
                    continue
                if value < 0x10000 and not match.group(1).lower().startswith("0x"):
                    continue
                name = None
                declared = re.search(r"([A-Za-z_]\w*)\s*\(\s*" + re.escape(match.group(1)),
                                     line)
                if declared:
                    name = declared.group(1)
                out.append({"hash": value, "name": name, "file": str(path),
                            "line": lineno, "commented": commented})
    return out


# ----------------------------------------------------------------------------- redscript
def redscript_surface(mo, source_dir, warnings):
    """Embedded .reds strings + `native func` declarations from a source tree, if given."""
    embedded = collections.Counter()
    for token in (b"native func", b"module ", b"@addMethod", b"@wrapMethod", b"packed.reds",
                  b".reds"):
        count = mo.raw.count(token)
        if count:
            embedded[token.decode("ascii", "replace")] = count
    result = {
        "embedded_token_counts": dict(embedded),
        "source_dir": None,
        "reds_files": 0,
        "native_func_count": 0,
        "native_funcs": [],
        "hash_status": "unknown",
        "hash_note": ("RED4ext address hashes are hashes of the decorated symbol in the "
                      "address DB; this repository has no generator for redscript native "
                      "names, so no hash is asserted here."),
    }
    if not source_dir:
        return result
    root = Path(source_dir)
    if not root.is_dir():
        warnings.append("redscript source dir %s does not exist" % root)
        return result
    files = sorted(root.rglob("*.reds"))
    result["source_dir"] = str(root)
    result["reds_files"] = len(files)
    decls = []
    pattern = re.compile(r"native\s+func\s+([A-Za-z_][A-Za-z0-9_]*)\s*\(")
    for path in files:
        try:
            text = path.read_text(errors="replace")
        except OSError:
            continue
        for match in pattern.finditer(text):
            line = text[:match.start()].count("\n") + 1
            decls.append({"name": match.group(1),
                          "file": str(path.relative_to(root)),
                          "line": line,
                          "hash": None})
    result["native_func_count"] = len(decls)
    result["native_funcs"] = decls[:400]
    if len(decls) > 400:
        result["native_funcs_truncated"] = len(decls) - 400
    return result


# ----------------------------------------------------------------------------- report
def plugin_stem(path):
    name = Path(path).name
    for suffix in (".dylib", ".so"):
        if name.endswith(suffix):
            name = name[: -len(suffix)]
    return name


def human_table(report, max_rows=18):
    lines = []
    lines.append("plugin     %s" % report["plugin"])
    lines.append("path       %s" % report["path"])
    lines.append("arch       %s" % report["arch"])
    lines.append("mechanism  %s" % report["mechanism"])
    for ev in report["mechanism_evidence"]:
        lines.append("           - %s" % ev)
    tables = report["tables"]
    lines.append("tables     %d" % len(tables))
    if tables:
        lines.append("  %-22s %-24s %10s %6s %7s %8s %8s %7s %6s" %
                     ("name", "kind", "fileoff", "rows", "mapped", "suspect", "mismatch",
                      "unmapped", "copies"))
        for tab in tables:
            lines.append("  %-22s %-24s %10s %6d %7d %8d %8d %7d %6d" % (
                tab["name"][:22], tab["kind"][:24], tab["fileoff"], tab["rows"],
                tab["mapped"], tab["suspect"], tab["mismatch"], tab["unmapped"],
                tab["copies"]))
    summary = report["summary"]
    lines.append("addresses  %d classified: %s" % (
        summary["addresses"], ", ".join("%s %d" % (k, v) for k, v in
                                        sorted(summary["by_status"].items()))))
    flat = report["flat_namespace_symbols"]
    lines.append("imports    %d undefined (%d provided by a declared lib, %d flat-namespace)" % (
        summary["undefined_symbols"], summary["undefined_provided"], len(flat)))
    for sym in flat:
        lines.append("           MISSING %s (flat namespace: no declared provider)" %
                     sym["symbol"])
    worklist = report["addresses"][:max_rows]
    if worklist:
        lines.append("worklist   (highest risk first)")
        lines.append("  %-11s %-40s %-14s %-12s %-28s %s" %
                     ("status", "where", "value", "hash", "name", "action"))
        for entry in worklist:
            lines.append("  %-11s %-40s %-14s %-12s %-28s %s" % (
                entry["status"], entry["where"][:40], entry["value"], entry["hash"],
                (entry["name"] or "-")[:28], entry["action"][:60]))
        if len(report["addresses"]) > max_rows:
            lines.append("  ... %d more in the JSON" % (len(report["addresses"]) - max_rows))
    lines.append("verdict    %s" % report["verdict"])
    return "\n".join(lines)


def build_report(args):
    warnings = []
    mo = MachO(args.dylib, warnings)
    db = HashDB(args.db, args.steam_db, args.steam_dict, args.names, args.index,
                warnings=warnings)

    symbol_names = [name for _addr, name in mo.symbols]
    mechanism, symbol_hits, string_hits = detect_mechanism(mo, symbol_names, mo.raw)

    tables = build_tables(mo, db, min_rows=args.min_rows,
                         min_known_frac=args.min_known_frac,
                         min_known_hits=args.min_known_hits)
    declared = source_hashes(args.source, warnings)
    literals = hash_literals(mo, db, warnings,
                             wanted={e["hash"] for e in declared})

    addresses = []
    for table in tables:
        for off, hash_value, rva in table["_rows"]:
            status = db.classify(hash_value, rva)
            seg, seg_off = db.derive(rva)
            addresses.append({
                "kind": "table-row",
                "where": "table:%s@%s row+%s" % (table["name"], table["fileoff"],
                                                 hx(off - int(table["fileoff"], 16))),
                "value": ("%d:%s" % (seg, hx(seg_off))) if seg else hx(rva),
                "raw_rva": hx(rva),
                "hash": str(hash_value),
                "name": db.name(hash_value),
                "status": status,
                "action": ACTION[status],
            })
    for addr, hash_value in literals:
        status = classify_hash_only(db, hash_value)
        epic = db.epic.get(hash_value)
        addresses.append({
            "kind": "hash-literal",
            "where": "text:%s" % hx(addr),
            "value": ("epic:%d:%s" % (epic[0], hx(epic[1]))) if epic else "no-anchor",
            "raw_rva": None,
            "hash": str(hash_value),
            "name": db.name(hash_value),
            "status": status,
            "action": ("resolved at run time through the plugin's own/SDK table; check that "
                       "row, not this literal" if status == "mapped" else
                       "hash literal has no verified Epic anchor: the lookup will fail or "
                       "return a trap stub" if status == "unmapped" else
                       "hash literal: Epic DB entry is unverified, it does not resolve at "
                       "run time"),
        })
    dedup = collections.OrderedDict()
    kind_rank = {"table-row": 0, "hash-literal": 1}
    for entry in sorted(addresses, key=lambda e: (RISK[e["status"]],
                                                  kind_rank[e["kind"]], e["where"])):
        dedup.setdefault((entry["kind"], entry["where"], entry["hash"], entry["value"]),
                         entry)
    addresses = list(dedup.values())
    # fold the same hash literal reached from many translation units
    folded = collections.OrderedDict()
    for entry in addresses:
        key = (entry["kind"], entry["hash"], entry["value"])
        if key in folded:
            folded[key]["occurrences"] += 1
        else:
            entry["occurrences"] = 1
            folded[key] = entry
    addresses = list(folded.values())
    if args.max_addresses and len(addresses) > args.max_addresses:
        warnings.append("address list truncated to %d of %d entries"
                        % (args.max_addresses, len(addresses)))
        addresses = addresses[: args.max_addresses]

    # Hashes the code actually asks for at run time ("live"), and which of those have no
    # verified Epic anchor.  A hash baked into a *table* only matters if some code path
    # resolves it, so the literals are the live set and the tables are the evidence.
    live = {hash_value for _addr, hash_value in literals}
    table_status = {}
    for entry in addresses:
        if entry["kind"] == "table-row":
            table_status.setdefault(int(entry["hash"]), entry["status"])
    unresolved_live = []
    for hash_value in sorted(live):
        status = table_status.get(hash_value) or classify_hash_only(db, hash_value)
        if status != "mapped":
            unresolved_live.append({
                "hash": str(hash_value),
                "name": db.name(hash_value),
                "status": status,
                "in_table": hash_value in table_status,
            })

    declared_by_hash = {}
    for entry in declared:
        declared_by_hash.setdefault(entry["hash"], entry)
    for hash_value, entry in declared_by_hash.items():
        status = table_status.get(hash_value) or classify_hash_only(db, hash_value)
        entry["status"] = status
        entry["in_binary_u32"] = struct.pack("<I", hash_value) in mo.raw
        entry["db_name"] = db.name(hash_value)
        if status != "mapped":
            entry["live_source"] = True
    source_unresolved = [e for e in declared_by_hash.values() if e["status"] != "mapped"]

    provided, flat = undefined_symbols(args.dylib, warnings)
    redscript = redscript_surface(mo, args.source, warnings)

    by_status = collections.Counter(entry["status"] for entry in addresses)
    suspect_addresses = [e for e in addresses if e["status"] == "suspect"]
    mismatch_addresses = [e for e in addresses if e["status"] == "mismatch"]

    evidence = []
    for name in symbol_hits:
        evidence.append("symbol %s" % name)
    for name in string_hits:
        evidence.append("string %s" % name)
    if not evidence:
        evidence.append("no mechanism symbol or string found")

    # verdict
    bits = [mechanism]
    if tables:
        bits.append("%d table%s (%s)" % (len(tables), "" if len(tables) == 1 else "s",
                                         ", ".join("%s:%d rows" % (t["name"], t["rows"])
                                                   for t in tables)))
    if suspect_addresses:
        bits.append("%d SUSPECT address%s carry Steam values" %
                    (len(suspect_addresses), "" if len(suspect_addresses) == 1 else "es"))
    else:
        bits.append("0 suspect (no Steam value survives)")
    if mismatch_addresses:
        bits.append("%d mismatch to review" % len(mismatch_addresses))
    unresolved = by_status.get("unverified", 0) + by_status.get("unmapped", 0)
    if unresolved:
        bits.append("%d address(es) without a verified Epic anchor" % unresolved)
    if live:
        bits.append("%d live hash(es) asked for by code, %d without a verified Epic anchor"
                    % (len(live), len(unresolved_live)))
    if declared_by_hash:
        bits.append("%d hash(es) declared in the source tree, %d without a verified Epic "
                    "anchor" % (len(declared_by_hash), len(source_unresolved)))
    if flat:
        bits.append("dlopen blocked by %d flat-namespace import(s): %s" %
                    (len(flat), ", ".join(sorted({e["symbol"] for e in flat})[:6])))
    verdict = "; ".join(bits)

    report = collections.OrderedDict()
    report["plugin"] = Path(args.dylib).name
    report["path"] = str(Path(args.dylib).resolve())
    report["arch"] = mo.arch
    report["mechanism"] = mechanism
    report["mechanism_evidence"] = evidence
    report["libraries"] = mo.libraries
    report["tables"] = [{k: v for k, v in t.items() if not k.startswith("_")}
                        for t in tables]
    report["addresses"] = addresses
    report["undefined_symbols"] = sorted({e["symbol"] for e in provided + flat})
    report["flat_namespace_symbols"] = flat
    report["undefined_provided_by_library"] = sorted({"%s (from %s)" % (
        e["symbol"], e["provider"]) for e in provided})
    report["redscript"] = redscript
    report["live_hashes"] = sorted(str(h) for h in live)
    report["unresolved_live_hashes"] = unresolved_live
    def _public(entry_hash, entry):
        out = {"hash": str(entry_hash)}
        out.update({k: v for k, v in entry.items() if k != "hash"})
        return out

    report["source_declared_hashes"] = [_public(h, e)
                                       for h, e in sorted(declared_by_hash.items())]
    report["unresolved_source_hashes"] = [_public(h, e)
                                         for h, e in sorted(declared_by_hash.items())
                                         if e["status"] != "mapped"]
    report["summary"] = {
        "addresses": len(addresses),
        "by_status": dict(by_status),
        "tables": len(tables),
        "rows": sum(t["rows"] for t in tables),
        "undefined_symbols": len(provided) + len(flat),
        "undefined_provided": len(provided),
        "flat_namespace": len(flat),
        "live_hashes": len(live),
        "unresolved_live_hashes": len(unresolved_live),
        "source_declared_hashes": len(declared_by_hash),
        "unresolved_source_hashes": len(source_unresolved),
        "known_hashes_in_db": len(db.known),
        "epic_db_entries": len(db.epic),
        "epic_db_verified": sum(1 for v in db.epic.values() if v[2]),
        "warnings": warnings,
    }
    report["verdict"] = verdict
    return report


def main(argv=None):
    ap = argparse.ArgumentParser(
        description="Triage a RED4ext plugin dylib: address-resolution mechanism, baked "
                    "tables, undefined imports, and a risk-ordered worklist "
                    "(static only, never launches the game).",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="Exit 0 on a completed analysis, 1 on a real failure, "
               "2 with --fail-on-suspect when Steam values survive.")
    ap.add_argument("dylib", help="the plugin dylib to triage")
    ap.add_argument("--db", default=str(REPO / "data" / "epic25_db.json"),
                    help="Epic address DB (default: data/epic25_db.json)")
    ap.add_argument("--steam-db", action="append", default=None,
                    help="Steam address DB (repeatable). Default: the 3 data/base DBs and "
                         "data/backup/steam_db.original.json")
    ap.add_argument("--steam-dict", default=str(REPO / "out" / "steam_values.json"),
                    help="optional lane-A Steam dictionary (used when present)")
    ap.add_argument("--names", default=str(REPO / "data" / "hash_names.json"),
                    help="hash -> name table (default: data/hash_names.json)")
    ap.add_argument("--index", default=str(REPO / "out" / "epic25_index.sqlite"),
                    help="game image index, for the segment map "
                         "(default: out/epic25_index.sqlite)")
    ap.add_argument("--source", default=None,
                    help="plugin source tree, for the redscript native surface")
    ap.add_argument("--out-dir", default=str(REPO / "out" / "triage"),
                    help="where to write <plugin>.json and <plugin>.txt "
                         "(default: out/triage)")
    ap.add_argument("--json", default=None,
                    help="write the JSON here instead ('-' for stdout)")
    ap.add_argument("--no-write", action="store_true", help="print only, write nothing")
    ap.add_argument("--min-rows", type=int, default=8, help="minimum rows in a table")
    ap.add_argument("--min-known-frac", type=float, default=0.30,
                    help="fraction of a table's hashes that must be known (default 0.30)")
    ap.add_argument("--min-known-hits", type=int, default=3,
                    help="minimum known hashes in a table (default 3)")
    ap.add_argument("--max-addresses", type=int, default=4000,
                    help="cap the worklist length (0 = no cap)")
    ap.add_argument("--worklist", type=int, default=18,
                    help="rows of the worklist to print (default 18)")
    ap.add_argument("--fail-on-suspect", action="store_true",
                    help="exit 2 when a Steam value survives")
    args = ap.parse_args(argv)

    if not Path(args.dylib).is_file():
        print("error: %s does not exist" % args.dylib, file=sys.stderr)
        return 1
    if args.steam_db is None:
        args.steam_db = [str(REPO / "data" / "base" / name) for name in (
            "jackmaxwil_steam_2.5.0.json",
            "fentz26_steam_2.5.0.json",
            "codeman101_v0.3.0_steam_2.5.0.json")]
        args.steam_db.append(str(REPO / "data" / "backup" / "steam_db.original.json"))

    try:
        report = build_report(args)
    except (ValueError, OSError) as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 1

    text = human_table(report, max_rows=args.worklist)
    print(text)

    stem = plugin_stem(args.dylib)
    if args.json == "-":
        print(json.dumps(report, indent=1))
    elif not args.no_write:
        out_dir = Path(args.out_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        json_path = Path(args.json) if args.json else out_dir / ("%s.json" % stem)
        json_path.write_text(json.dumps(report, indent=1) + "\n")
        txt_path = out_dir / ("%s.txt" % stem)
        txt_path.write_text(text + "\n")
        print("\nwrote %s" % json_path)
        print("wrote %s" % txt_path)
        for warning in report["summary"]["warnings"]:
            print("warning: %s" % warning)

    if args.fail_on_suspect and report["summary"]["by_status"].get("suspect"):
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
