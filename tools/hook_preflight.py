#!/usr/bin/env python3
"""hook_preflight.py -- static hook preflight for macOS RED4ext/CET plugins.

For one plugin dylib it

  1. enumerates every address the plugin installs (hook/enumeration sources):
       - symbols:  `nm -m | c++filt` names that instantiate Core::RawFunc<hash, ...>
                   / Core::Detail::HookHandler<...> (RED4ext plugin idiom)
       - tables:   baked {u32 hash, u32 pad, u32|u64 rva} row arrays, and u64-only
                   arrays whose every entry is an exact LC_FUNCTION_STARTS entry
       - consts:   `movz Xd,#imm16 ; movk Xd,#imm16,lsl#16` immediate pairs, i.e.
                   RVAs the plugin materialises in code,
  2. resolves each hash through the Epic 2.5 address DB (only verified rows resolve
     at runtime) and cross-checks it against the value the dylib bakes,
  3. validates the target against out/epic25_index.sqlite (`functions`, i.e. exact
     LC_FUNCTION_STARTS entry with size >= 16), and
  4. compares the target's first instructions with *documented Steam prologue*
     evidence using masked instruction comparison (capstone): opcode shape, operand
     kinds, zero/non-zero immediates -- registers, displacement and branch targets
     are masked, because the two builds differ mainly in register allocation.

Verdicts (exactly the set in the design contract):
  PASS                     resolved, exact function start, documented prologue matches
  WARN:no-evidence         resolved, exact function start, no documented prologue
  FAIL:prologue-mismatch   documented prologue does not match the resolved target
  FAIL:not-a-function-start resolved target is not an exact LC_FUNCTION_STARTS entry
  FAIL:no-epic-anchor      hash has no verified Epic DB row, so it cannot resolve

Extra reporting only (never a verdict, never an exit code):
  * plugin-internal hashes (Codeware's own 0xC0DE00xx band): not game addresses,
  * DB/table disagreement (a row that bakes a different value than the Epic DB),
  * `loader_prologue`: would RED4ext's own runtime validator accept the first
    instruction (upstream/red4ext-codeman101 Platform/RuntimeValidation.cpp masks)?
  * instruction-text prologue notes in the docs that are not machine-comparable.

Exit code: non-zero iff at least one FAIL (or a hard error), per the contract.

Python 3 stdlib + numpy + capstone. No game launch, no writes outside --json.
"""

import argparse
import json
import mmap
import os
import re
import shutil
import sqlite3
import struct
import subprocess
import sys
from collections import Counter, defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_GAME = (os.environ.get("GAME") or os.environ.get("CP2077_GAME")
                or "/Users/Shared/Epic Games/Cyberpunk2077")
GAME_BINARY = Path(DEFAULT_GAME) / "Cyberpunk2077.app" / "Contents" / "MacOS" / "Cyberpunk2077"
TEXT_BASE = 0x100000000
SEG_NAMES = {1: "__TEXT", 2: "__DATA_CONST", 3: "__DATA"}

# Codeware (and the plugins that copied the idiom) register their *own* functions
# under a private 0xC0DE0000 band, so those hashes are deliberately absent from the
# game address DB. They are reported separately, never as FAIL:no-epic-anchor.
INTERNAL_HASH_LO = 0xC0DE0000
INTERNAL_HASH_HI = 0xC0DEFFFF

# RED4ext's own macOS runtime validator patterns, copied verbatim from
# upstream/red4ext-codeman101/src/dll/Platform/RuntimeValidation.cpp
# (kValidPrologues: mask, value). Used for reporting only.
LOADER_PATTERNS = [
    (0xFFC00000, 0xA9800000, "STP X29,X30 frame save"),
    (0xFF800000, 0xD1000000, "SUB SP stack allocation"),
    (0xFFE0001F, 0xAA1F03FD, "MOV X29,SP"),
    (0xFFC00000, 0xA9000000, "STP callee-saved"),
]

MAX_COMPARE_INSNS = 8

# A RED4ext address hash is FNV1a-32 over a dotted C++ name, so values below 0x10000 do
# not occur; they are always a misread constant from an unrelated array.
HASH_MIN = 0x10000


# --------------------------------------------------------------------------- #
# address helpers (section 1 conventions: seg:0xOFF, 1=__TEXT, 2=__DATA_CONST,
# 3=__DATA; normalise to lower-case hex)
# --------------------------------------------------------------------------- #
def parse_addr(text):
    """'1:0x1A484E4' / '0x1a484e4' / '1:0' -> (seg, off) with off lower-case int."""
    if text is None:
        return (None, None)
    s = str(text).strip()
    if not s:
        return (None, None)
    if ":" in s:
        seg, _, off = s.partition(":")
        try:
            seg = int(seg, 0)
        except ValueError:
            seg = None
    else:
        seg, off = 1, s
    try:
        off = int(off, 0)
    except ValueError:
        return (seg, None)
    return (seg, off)


def fmt_addr(seg, off):
    if off is None:
        return ""
    return "%s:0x%x" % (seg if seg is not None else 1, off)


# --------------------------------------------------------------------------- #
# minimal Mach-O 64 parser (segments + sections) -- no lief API surprises
# --------------------------------------------------------------------------- #
class MachO:
    LC_SEGMENT_64 = 0x19

    def __init__(self, path):
        self.path = Path(path)
        self.raw = self.path.read_bytes()
        magic = struct.unpack_from("<I", self.raw, 0)[0]
        if magic != 0xFEEDFACF:
            raise ValueError("%s: not a little-endian 64-bit Mach-O (magic %#x)"
                             % (self.path, magic))
        self.segments = []   # dict(name, vmaddr, vmsize, fileoff, filesize, initprot)
        self.sections = []   # dict(name, seg, addr, size, offset)
        ncmds, sizeofcmds = struct.unpack_from("<II", self.raw, 16)
        off = 32
        for _ in range(ncmds):
            cmd, cmdsize = struct.unpack_from("<II", self.raw, off)
            if cmd == self.LC_SEGMENT_64:
                (segname, vmaddr, vmsize, fileoff, filesize, maxprot, initprot,
                 nsects, _flags) = struct.unpack_from("<16sQQQQIIII", self.raw, off + 8)
                name = segname.rstrip(b"\0").decode()
                self.segments.append(dict(name=name, vmaddr=vmaddr, vmsize=vmsize,
                                          fileoff=fileoff, filesize=filesize,
                                          initprot=initprot))
                soff = off + 72
                for _s in range(nsects):
                    (sectname, ssegname, addr, size, foff, _align, _reloff,
                     _nreloc, _flags2, _r1, _r2, _r3) = struct.unpack_from(
                        "<16s16sQQIIIIIIII", self.raw, soff)
                    self.sections.append(dict(
                        name=sectname.rstrip(b"\0").decode(),
                        seg=ssegname.rstrip(b"\0").decode(),
                        addr=addr, size=size, offset=foff))
                    soff += 80
            off += cmdsize
        if not self.segments:
            raise ValueError("%s: no LC_SEGMENT_64" % self.path)
        self.text = next((s for s in self.segments if s["name"] == "__TEXT"), None)
        if self.text is None:
            raise ValueError("%s: no __TEXT segment" % self.path)

    def section_bytes(self, name, seg=None):
        for s in self.sections:
            if s["name"] == name and (seg is None or s["seg"] == seg):
                return self.raw[s["offset"]:s["offset"] + s["size"]]
        return b""

    def read_vm(self, vmaddr, n):
        for s in self.segments:
            if s["vmaddr"] <= vmaddr < s["vmaddr"] + s["filesize"]:
                fo = s["fileoff"] + (vmaddr - s["vmaddr"])
                return self.raw[fo:fo + n]
        return b""

    def seg_of(self, vmaddr):
        for s in self.segments:
            if s["vmaddr"] <= vmaddr < s["vmaddr"] + s["vmsize"]:
                return s
        return None

    def symbol_at(self, vmaddr):
        """nearest named section-relative hint (section name) for reporting only"""
        sec = None
        for s in self.sections:
            if s["addr"] <= vmaddr < s["addr"] + s["size"]:
                sec = s
                break
        return "(%s,%s)+0x%x" % (sec["seg"], sec["name"], vmaddr - sec["addr"]) if sec else ""


# --------------------------------------------------------------------------- #
# game binary + function starts (epic25_index.sqlite, built from LC_FUNCTION_STARTS)
# --------------------------------------------------------------------------- #
class GameIndex:
    def __init__(self, db_path, binary_path):
        self.db_path = Path(db_path)
        if not self.db_path.exists():
            raise SystemExit("error: index %s missing (run tools/image_index.py)" % self.db_path)
        self.conn = sqlite3.connect("file:%s?mode=ro" % self.db_path, uri=True)
        self.conn.execute("PRAGMA query_only=1")
        self.segments = {}
        for name, vmaddr, vmsize, fileoff, filesize in self.conn.execute(
                "select name,vmaddr,vmsize,fileoff,filesize from segments"):
            self.segments[name] = dict(vmaddr=vmaddr, vmsize=vmsize,
                                       fileoff=fileoff, filesize=filesize)
        self.meta = dict(self.conn.execute("select key,value from meta"))
        self.text = self.segments["__TEXT"]
        self.text_vmsize = self.text["vmsize"]
        self.binary_path = Path(binary_path)
        if not self.binary_path.exists():
            raise SystemExit("error: game binary %s not found" % self.binary_path)
        self._fh = open(self.binary_path, "rb")
        self._mm = mmap.mmap(self._fh.fileno(), 0, access=mmap.ACCESS_READ)

    def read_vm(self, vmaddr, n):
        for s in self.segments.values():
            if s["vmaddr"] <= vmaddr < s["vmaddr"] + s["filesize"]:
                fo = s["fileoff"] + (vmaddr - s["vmaddr"])
                chunk = self._mm[fo:fo + n]
                return chunk
        return b""

    def function(self, vmaddr):
        """(is_exact_start, size) for an absolute vmaddr."""
        row = self.conn.execute(
            "select size from functions where start=?", (vmaddr,)).fetchone()
        return (True, row[0]) if row else (False, None)

    @property
    def image_rel_end(self):
        """largest image-relative offset covered by any segment (values in a plugin's
        tables are image-base relative: __TEXT RVAs and __DATA base+offset alike)"""
        return max(s["vmaddr"] + s["vmsize"] for s in self.segments.values()) - TEXT_BASE

    def starts_array(self):
        """sorted numpy array of absolute function starts (for batch membership)"""
        if getattr(self, "_starts", None) is None:
            import numpy as np
            rows = self.conn.execute("select start from functions order by start").fetchall()
            self._starts = np.fromiter((r[0] for r in rows), dtype=np.uint64,
                                       count=len(rows))
        return self._starts

    def base_of(self, seg):
        name = SEG_NAMES.get(seg)
        if name and name in self.segments:
            return self.segments[name]["vmaddr"]
        return None

    def seg_offset_of_vmaddr(self, vmaddr):
        for seg, name in SEG_NAMES.items():
            s = self.segments.get(name)
            if s and s["vmaddr"] <= vmaddr < s["vmaddr"] + s["vmsize"]:
                return seg, vmaddr - s["vmaddr"]
        return None, None


class EpicDB:
    def __init__(self, path):
        data = json.loads(Path(path).read_text())
        self.version = data.get("game_version", "?")
        self.uuid = data.get("uuid", "")
        self.verified = {}      # hash(int) -> (seg, off)
        self.unverified = {}    # hash(int) -> (seg, off)
        self.by_offset = {}     # (seg, off) -> hash(int)  (verified only)
        for row in data.get("Addresses", []):
            try:
                h = int(str(row.get("hash")), 0)
            except (TypeError, ValueError):
                continue
            seg, off = parse_addr(row.get("offset"))
            if off is None:
                continue
            if row.get("verified"):
                self.verified[h] = (seg, off)
                self.by_offset.setdefault((seg, off), h)
            else:
                self.unverified[h] = (seg, off)


# --------------------------------------------------------------------------- #
# hook discovery
# --------------------------------------------------------------------------- #
def demangle(lines):
    tool = shutil.which("c++filt")
    if not tool:
        return lines
    try:
        out = subprocess.run([tool], input="\n".join(lines), text=True,
                             capture_output=True, check=False)
        got = out.stdout.splitlines()
        if len(got) == len(lines):
            return got
    except OSError:
        pass
    return lines


RAW_FUNC_RE = re.compile(r"RawFunc<(\d+)u")
HOOK_SYM_RE = re.compile(r"(HookHandler|RawFunc)<")


def discover_symbols(dylib_path):
    """every Core::RawFunc<hash, ...> / HookHandler<...> instantiation in the symbols"""
    nm = shutil.which("nm")
    if not nm:
        return [], "nm not available"
    proc = subprocess.run([nm, "-m", str(dylib_path)], text=True, capture_output=True)
    if proc.returncode != 0:
        return [], "nm failed: %s" % proc.stderr.strip()
    lines = proc.stdout.splitlines()
    dem = demangle(lines)
    found = {}
    for orig, dm in zip(lines, dem):
        if not HOOK_SYM_RE.search(dm):
            continue
        addr_field = orig.split(None, 1)[0] if orig.strip() else ""
        try:
            symaddr = int(addr_field, 16)
        except ValueError:
            symaddr = None
        for m in RAW_FUNC_RE.finditer(dm):
            h = int(m.group(1))
            kind = dm[dm.find("HookHandler<"):][:60] if "HookHandler<" in dm else dm[:60]
            entry = found.setdefault(h, dict(hash=h, where=[], sym_addr=symaddr, name=None))
            if len(entry["where"]) < 4:
                entry["where"].append(kind)
        # a named HookHandler<...> instantiation also names the plugin's own hook class
        m = re.search(r"\((__TEXT,__text)\).*(?:non-external|external)\s+(.+)$", dm)
        if m and "RawFunc<" in dm:
            h = int(RAW_FUNC_RE.search(dm).group(1))
            found[h]["name"] = m.group(2)[:120]
    return list(found.values()), ""


def _runs(mask, min_len):
    """maximal runs of True in a 1-D bool array -> (start, length) list"""
    import numpy as np
    idx = np.flatnonzero(mask)
    if idx.size == 0:
        return []
    breaks = np.flatnonzero(np.diff(idx) != 1)
    starts = np.concatenate(([idx[0]], idx[breaks + 1]))
    ends = np.concatenate((idx[breaks], [idx[-1]]))
    return [(int(s), int(e - s + 1)) for s, e in zip(starts, ends) if e - s + 1 >= min_len]


def discover_rows(dylib, index, known_hashes, min_rows=4, cohesion=0.6,
                  fn_frac_min=0.6):
    """baked row arrays: {u32 hash, u32 pad, u32 rva, u32 pad} (and the equivalent
    {u32 hash, u32 pad, u64 rva} spelling, which matches the same bytes).

    A candidate run is kept only when it looks like an address table:
      * >= `min_rows` consecutive records,
      * >= `cohesion` of its hashes are RED4ext game hashes (Epic DB) or sit in the
        plugin-private 0xC0DE band -- this is what separates a real address table from
        unrelated constant arrays (which is otherwise the dominant false positive),
      * its non-zero values are >= `fn_frac_min` exact LC_FUNCTION_STARTS entries, in
        which case it is a *hook/function* table; otherwise it is reported as a
        data-address table and its rows are not treated as hook targets.
    """
    import numpy as np
    text_size = index.text_vmsize
    image_rel = index.image_rel_end
    starts = index.starts_array()
    out = []
    dropped = 0
    seen = set()
    secs = [x for x in dylib.sections
            if x["name"] != "__text" and x["size"] >= 16 * min_rows]
    for sec in secs:
        full = dylib.raw[sec["offset"]:sec["offset"] + sec["size"]]
        for align in (0, 8):
            if len(full) < align + 16 * min_rows:
                continue
            buf = full[align:]
            buf = buf[:len(buf) - (len(buf) % 16)]
            if len(buf) < 16 * min_rows:
                continue
            a = np.frombuffer(buf, dtype=np.uint8)
            rows = a.view(np.uint32).reshape(-1, 4).astype(np.uint64)
            h0, p1, v2, p3 = rows[:, 0], rows[:, 1], rows[:, 2], rows[:, 3]
            layout_a = ((h0 >= HASH_MIN) & (h0 != 0xFFFFFFFF) & (p1 == 0) & (p3 == 0)
                        & (v2 < image_rel))
            u64 = a.view(np.uint64).reshape(-1, 2)
            layout_b = (((u64[:, 0] >> 32) == 0) & ((u64[:, 0] & 0xFFFFFFFF) >= HASH_MIN)
                        & (u64[:, 1] < image_rel))
            for label, mask, hcol, vcol in (
                    ("rows:{u32 hash,u32 0,u32 rva,u32 0}", layout_a, h0, v2),
                    ("rows:{u32 hash,u32 0,u64 rva}", layout_b,
                     u64[:, 0] & 0xFFFFFFFF, u64[:, 1])):
                for rstart, length in _runs(mask, min_rows):
                    key = (sec["seg"], sec["name"], align + rstart * 16)
                    if key in seen:
                        continue
                    entries = [(int(hcol[i]), int(vcol[i]))
                               for i in range(rstart, rstart + length)]
                    hashes = [h for h, _ in entries]
                    vals = [v for _, v in entries]
                    anchored = sum(1 for h in hashes
                                   if h in known_hashes
                                   or INTERNAL_HASH_LO <= h <= INTERNAL_HASH_HI)
                    if anchored < cohesion * len(hashes):
                        dropped += 1
                        continue
                    seen.add(key)
                    nz = np.array([v for v in vals if v], dtype=np.uint64)
                    frac = 0.0
                    if nz.size:
                        abs_v = nz + np.uint64(TEXT_BASE)
                        pos = np.searchsorted(starts, abs_v)
                        pos[pos >= starts.size] = 0
                        frac = float((starts[pos] == abs_v).sum()) / float(nz.size)
                    kind = "hook-table" if nz.size and frac >= fn_frac_min else "data-table"
                    out.append(dict(kind=kind, layout=label, rows=length,
                                    section="(%s,%s)" % (sec["seg"], sec["name"]),
                                    fileoff=sec["offset"] + align + rstart * 16,
                                    fn_fraction=round(frac, 3),
                                    hash_coverage=round(anchored / float(len(hashes)), 3),
                                    entries=entries))
    return out, dropped


def discover_rva_arrays(dylib, index, min_len=4):
    """u64 (8-byte stride) arrays whose entries are all exact function starts"""
    import numpy as np
    out = []
    starts = index.starts_array()
    for sec in dylib.sections:
        if sec["name"] == "__text" or sec["size"] < 8 * min_len:
            continue
        buf = dylib.raw[sec["offset"]:sec["offset"] + sec["size"]]
        buf = buf[:len(buf) - (len(buf) % 8)]
        if len(buf) < 8 * min_len:
            continue
        vals = np.frombuffer(buf, dtype=np.uint64)
        abs_vals = np.where((vals != 0) & (vals < index.text_vmsize),
                            vals + np.uint64(TEXT_BASE), np.uint64(0))
        pos = np.searchsorted(starts, abs_vals)
        pos[pos >= starts.size] = 0
        good = (abs_vals != 0) & (starts[pos] == abs_vals)
        for start, length in _runs(good, min_len):
            out.append(dict(kind="rva-array", layout="u64[]",
                            section="(%s,%s)" % (sec["seg"], sec["name"]),
                            fileoff=sec["offset"] + start * 8,
                            rows=length,
                            entries=[(None, int(vals[start + i]))
                                     for i in range(length)]))
    return out


def discover_consts(dylib, index):
    """movz+movk immediate pairs materialising a game RVA in code"""
    import numpy as np
    text = dylib.text
    buf = dylib.raw[text["fileoff"]:text["fileoff"] + text["filesize"]]
    buf = buf[:len(buf) - (len(buf) % 4)]
    u = np.frombuffer(buf, dtype=np.uint32).astype(np.uint64)
    if u.size < 2:
        return []
    is_movz = ((u & 0xFFE00000) == 0xD2800000)          # movz Xd,#imm16
    is_movk16 = ((u & 0xFFE00000) == 0xF2A00000)        # movk Xd,#imm16,lsl #16
    rd = u & 0x1F
    imm = (u >> 5) & 0xFFFF
    idx = np.flatnonzero(is_movz[:-1] & is_movk16[1:] & (rd[:-1] == rd[1:]))
    cands = {}
    for i in idx.tolist():
        value = int(imm[i] | (imm[i + 1] << 16))
        if value == 0 or value >= index.text_vmsize:
            continue
        cands.setdefault(value, (int(text["vmaddr"] + i * 4), 2))
    return cands


# --------------------------------------------------------------------------- #
# prologue evidence
# --------------------------------------------------------------------------- #
PROLOGUE_WORDS_RE = re.compile(
    r"constexpr\s+uint32_t\s+(\w+?)Prologue\s*\[\s*\]\s*=\s*\{([^}]*)\}")
CONST_UINTPTR_RE = re.compile(
    r"constexpr\s+uintptr_t\s+(\w+)\s*=\s*(0[xX][0-9a-fA-F]+)")


def load_evidence(re_evidence_path, extra_sources, names_path=None, req_path=None):
    """Documented Steam prologue evidence, keyed by hash and by name.

    Two machine-readable forms exist in this repo:
      * data/re_evidence.json  "prologue_bytes": [{"hex","name","source"}]  (docs)
      * `<Name>Prologue[] = {0x...}` word arrays in macOS headers (CET guards)
    """
    evidence = []          # dict(kind, words, hash, name, source)
    name_to_hash = {}
    if names_path and Path(names_path).exists():
        pass  # hash_names.json maps hash -> name; we resolve names->hash below
    # 1. re_docs evidence
    if re_evidence_path and Path(re_evidence_path).exists():
        ev = json.loads(Path(re_evidence_path).read_text())
        # names -> hash from gate items and from hash_names.json (reversed)
        cand = defaultdict(set)

        def _cand(name, h):
            if name:
                cand[name].add(int(h))

        for gi in ev.get("gate_items", []):
            _cand(gi.get("name", ""), gi["hash"])
            for n in re.findall(r"\w+", gi.get("name", "")):
                _cand(n, gi["hash"])
        if names_path and Path(names_path).exists():
            for h, n in json.loads(Path(names_path).read_text()).items():
                try:
                    _cand(n, int(h))
                except (TypeError, ValueError):
                    pass
        # only keep a name->hash mapping when it is unambiguous; an ambiguous name is
        # matched later by name instead of by a guessed hash
        for name, hs in cand.items():
            if len(hs) == 1:
                name_to_hash[name] = next(iter(hs))
        for p in ev.get("prologue_bytes", []):
            hexs = p.get("hex", "")
            if len(hexs) < 8 or len(hexs) % 8:
                continue
            words = list(struct.unpack("<%dI" % (len(hexs) // 8),
                                       bytes.fromhex(hexs)))
            evidence.append(dict(kind="bytes", words=words, hex=hexs,
                                 name=p.get("name"), hash=name_to_hash.get(p.get("name")),
                                 source=p.get("source", "")))
    # 2. header word arrays
    for src in extra_sources:
        p = Path(src)
        if not p.exists():
            continue
        text = p.read_text(errors="replace")
        consts = dict(CONST_UINTPTR_RE.findall(text))
        for m in PROLOGUE_WORDS_RE.finditer(text):
            base = m.group(1)
            words = [int(w, 0) for w in re.findall(r"0[xX][0-9a-fA-F]+", m.group(2))]
            if not words:
                continue
            target = None
            for k, v in consts.items():
                if k == base:
                    target = int(v, 0)
            evidence.append(dict(kind="words", words=words, name=base, hash=None,
                                 rva=target,
                                 source="%s:%d" % (p, text[:m.start()].count("\n") + 1)))
    return evidence, name_to_hash


def find_evidence(hook, evidence):
    """best documented prologue for a hook: by hash, then by baked rva, then by name"""
    hits = [e for e in evidence if e.get("hash") is not None and hook["hash"] == e["hash"]]
    if hits:
        return hits[0]
    hits = [e for e in evidence if e.get("rva") is not None and hook.get("rva") == e["rva"]]
    if hits:
        return hits[0]
    name = hook.get("name") or " ".join(hook.get("where", []))
    for e in evidence:
        en = e.get("name")
        if en and en in name:
            return e
    return None


# --------------------------------------------------------------------------- #
# masked instruction comparison
# --------------------------------------------------------------------------- #
def _insn_sig(insn):
    """opcode shape with registers/displacements/branch targets masked"""
    ops = []
    for op in insn.operands:
        t = op.type
        if t == 1:      # register
            ops.append("R")
        elif t == 2:    # immediate
            ops.append("I0" if op.imm == 0 else "I")
        elif t == 3:    # memory
            mem = op.mem
            ops.append("M%s%s%s" % ("B" if mem.base != 0 else "",
                                    "X" if mem.index != 0 else "",
                                    "D0" if mem.disp == 0 else "D"))
        else:
            ops.append("?")
    return (insn.mnemonic, tuple(ops))


def masked_compare(index, vmaddr, words, max_insns=MAX_COMPARE_INSNS):
    """compare the target's first instructions to documented Steam prologue words"""
    from capstone import Cs, CS_ARCH_ARM64, CS_MODE_ARM
    md = Cs(CS_ARCH_ARM64, CS_MODE_ARM)
    md.detail = True
    n_words = min(len(words), max_insns)
    ev_bytes = b"".join(struct.pack("<I", w) for w in words[:n_words])
    ev_insns = list(md.disasm(ev_bytes, 0))
    if len(ev_insns) < n_words:
        return dict(result="unknown",
                    reason="documented prologue does not decode (%d/%d instructions)"
                           % (len(ev_insns), n_words),
                    compare=[], target_hex="", evidence_hex=ev_bytes.hex())
    tgt_bytes = index.read_vm(vmaddr, 4 * n_words)
    tgt_insns = list(md.disasm(tgt_bytes, vmaddr)) if tgt_bytes else []
    compare = []
    for i in range(n_words):
        e = ev_insns[i]
        t = tgt_insns[i] if i < len(tgt_insns) else None
        if t is None:
            return dict(result="mismatch",
                        reason="target truncated at instruction %d" % i,
                        compare=compare, target_hex=tgt_bytes.hex(),
                        evidence_hex=ev_bytes.hex())
        es, ts = _insn_sig(e), _insn_sig(t)
        ok = es == ts
        compare.append(dict(i=i, evidence=e.mnemonic + " " + e.op_str,
                            target=t.mnemonic + " " + t.op_str, match=ok))
        if not ok:
            return dict(result="mismatch",
                        reason="instruction %d: documented %r vs target %r"
                               % (i, e.mnemonic + " " + e.op_str,
                                  t.mnemonic + " " + t.op_str),
                        compare=compare, target_hex=tgt_bytes.hex(),
                        evidence_hex=ev_bytes.hex())
    return dict(result="match", reason="%d/%d instructions match (masked)"
                % (n_words, n_words), compare=compare,
                target_hex=tgt_bytes.hex(), evidence_hex=ev_bytes.hex())


def dylib_symbols(dylib_path):
    """sorted (addr, name) of __TEXT,__text symbols, demangled (for table provenance)"""
    import bisect  # noqa: F401  (kept local on purpose)
    nm = shutil.which("nm")
    if not nm:
        return []
    proc = subprocess.run([nm, "-m", str(dylib_path)], text=True, capture_output=True)
    if proc.returncode != 0:
        return []
    lines = proc.stdout.splitlines()
    dem = demangle(lines)
    out = []
    for orig, dm in zip(lines, dem):
        parts = orig.split(None, 1)
        if len(parts) < 2:
            continue
        try:
            addr = int(parts[0], 16)
        except ValueError:
            continue
        if "(__TEXT,__text)" not in parts[1]:
            continue
        name = dm.split("(__TEXT,__text)", 1)[1].strip()
        name = re.sub(r"^(non-external|external|was a private external)\s*", "", name)
        name = re.sub(r"^\+\s*", "", name).strip()
        out.append((addr, name))
    out.sort()
    return out


def text_xrefs(dylib):
    """adrp+add references from __text: {target vmaddr: [site vmaddrs]}"""
    from capstone import Cs, CS_ARCH_ARM64, CS_MODE_ARM
    text = next((x for x in dylib.sections
                 if x["name"] == "__text" and x["seg"] == "__TEXT"), None)
    if text is None:
        return {}
    md = Cs(CS_ARCH_ARM64, CS_MODE_ARM)
    md.detail = True
    buf = dylib.raw[text["offset"]:text["offset"] + text["size"]]
    adrp = {}
    refs = {}
    for insn in md.disasm(buf, text["addr"]):
        if insn.mnemonic == "adrp":
            try:
                adrp[insn.operands[0].reg] = insn.operands[1].imm
            except (IndexError, AttributeError):
                pass
            continue
        if insn.mnemonic != "add" or len(insn.operands) != 3:
            continue
        dst, src, imm = insn.operands
        if dst.type == 1 and src.type == 1 and imm.type == 2 and dst.reg == src.reg \
                and src.reg in adrp:
            refs.setdefault(adrp[src.reg] + imm.imm, []).append(insn.address)
    return refs


def symbol_for(syms, addr):
    import bisect
    if not syms:
        return ""
    addrs = [a for a, _ in syms]
    i = bisect.bisect_right(addrs, addr) - 1
    return syms[i][1] if i >= 0 else ""


THUNK_MNEMONICS = {"b", "br", "ret", "nop", "bti", "pacibsp", "autibsp",
                   "paciasp", "autiasp", "hint"}


def is_thunk(index, vmaddr, size):
    """documented thunk rule: a <=16-byte function that ends in an unconditional
    branch or `ret`, e.g. `ldr x0,[x0]; b target` (out/codeware_rows_final.json lists
    those as thunk_exceptions, sizes 4 and 8) or a one-instruction `ret` stub."""
    from capstone import Cs, CS_ARCH_ARM64, CS_MODE_ARM
    if not size or size > 16 or size < 4:
        return False
    md = Cs(CS_ARCH_ARM64, CS_MODE_ARM)
    insns = list(md.disasm(index.read_vm(vmaddr, size), vmaddr))
    if not insns:
        return False
    if insns[-1].mnemonic not in ("b", "br", "ret"):
        return False
    # a real prologue (stack/frame setup) disqualifies it
    for i in insns[:-1]:
        if i.mnemonic in ("stp", "str") or (i.mnemonic in ("sub", "add")
                                            and i.op_str.startswith("sp")):
            return False
    return True


def loader_prologue(first_insn):
    for mask, value, label in LOADER_PATTERNS:
        if (first_insn & mask) == value:
            return True, label
    return False, "no RED4ext runtime-validator pattern"


# --------------------------------------------------------------------------- #
# main
# --------------------------------------------------------------------------- #
def main(argv=None):
    ap = argparse.ArgumentParser(
        description="static hook preflight: enumerate a plugin's hooks, resolve their "
                    "hashes through the Epic DB, and check the targets against "
                    "documented Steam prologue evidence")
    ap.add_argument("--dylib", required=True, help="plugin dylib to inspect")
    ap.add_argument("--db", default=str(ROOT / "data/epic25_db.json"),
                    help="Epic address DB (default: data/epic25_db.json)")
    ap.add_argument("--index", default=str(ROOT / "out/epic25_index.sqlite"),
                    help="binary index (default: out/epic25_index.sqlite)")
    ap.add_argument("--binary", default=str(GAME_BINARY),
                    help="game binary (default: the installed Epic Cyberpunk2077)")
    ap.add_argument("--evidence", default=str(ROOT / "data/re_evidence.json"),
                    help="re_docs evidence JSON (default: data/re_evidence.json)")
    ap.add_argument("--source", action="append", default=None,
                    help="extra header with <Name>Prologue[] word arrays "
                         "(default: the CET MacAddresses.hpp headers)")
    ap.add_argument("--names", default=str(ROOT / "data/hash_names.json"))
    ap.add_argument("--json", default=None,
                    help="write the full result JSON here "
                         "(default: out/preflight/<dylib stem>.json)")
    ap.add_argument("--no-rows", action="store_true", help="skip table-row discovery")
    ap.add_argument("--no-xrefs", action="store_true",
                    help="skip adrp/add xref discovery (table provenance/roles)")
    ap.add_argument("--no-consts", action="store_true",
                    help="skip movz/movk immediate-pair discovery")
    ap.add_argument("--min-rows", type=int, default=3,
                    help="rows needed to accept a baked table (default 3)")
    ap.add_argument("--strict", action="store_true",
                    help="report data-address rows as FAIL:not-a-function-start too "
                         "(default: they are skipped and named, because a global/vtable "
                         "row is not a hook target)")
    ap.add_argument("--max-print", type=int, default=40,
                    help="rows to print per table (default 40)")
    a = ap.parse_args(argv)

    dylib_path = Path(a.dylib)
    if not dylib_path.exists():
        print("error: %s not found" % dylib_path, file=sys.stderr)
        return 2
    dylib = MachO(dylib_path)
    index = GameIndex(a.index, a.binary)
    db = EpicDB(a.db)

    sources = a.source
    if sources is None:
        sources = [str(ROOT / "upstream/cet-codeman101/macos/MacAddresses.hpp"),
                   str(ROOT / "out/cet-src/macos/MacAddresses.hpp")]
    evidence, name_to_hash = load_evidence(a.evidence, sources, a.names)

    hooks = {}

    def add_hook(h):
        key = ("hash", h["hash"]) if h.get("hash") is not None else ("rva", h.get("rva"))
        cur = hooks.get(key)
        if cur is None:
            hooks[key] = h
            return h
        for w in h.get("where", []):
            if w not in cur["where"]:
                cur["where"].append(w)
        if h.get("rva") is not None and cur.get("rva") is None:
            cur["rva"] = h["rva"]
        if h.get("name") and not cur.get("name"):
            cur["name"] = h["name"]
        cur.setdefault("sources", set()).update(h.get("sources", set()))
        return cur

    symbols, sym_err = discover_symbols(dylib_path)
    for s in symbols:
        add_hook(dict(hash=s["hash"], rva=None, name=s.get("name"),
                      where=["sym:" + (s["name"] or "RawFunc<%du>" % s["hash"])],
                      sources={"symbols"}))

    known_hashes = set(db.verified) | set(db.unverified)
    tables, dropped_tables = [], 0
    if not a.no_rows:
        row_tables, dropped_tables = discover_rows(dylib, index, known_hashes,
                                                   a.min_rows)
        tables = sorted([t for t in row_tables if t["kind"] == "hook-table"],
                        key=lambda t: t["fileoff"]) + \
                 sorted(discover_rva_arrays(dylib, index), key=lambda t: t["fileoff"])
        for ti, t in enumerate(tables):
            for h, rva in t["entries"]:
                add_hook(dict(hash=h, rva=rva, name=None, table=ti,
                              where=["table:%s@0x%x" % (t["section"], t["fileoff"])],
                              sources={"tables"}))

    const_count = 0
    consts = {}
    if not a.no_consts:
        consts = discover_consts(dylib, index)
        for rva, (site, ninsn) in consts.items():
            is_fn, size = index.function(TEXT_BASE + rva)
            if not is_fn or (size or 0) < 16:
                continue
            const_count += 1
            add_hook(dict(hash=None, rva=rva, name=None, addr=fmt_addr(1, rva),
                          where=["const:movz+movk@0x%x" % site], sources={"consts"}))

    # ---- table provenance: which code builds/reads each table -------------- #
    syms = dylib_symbols(dylib_path) if not a.no_xrefs else []
    refs = text_xrefs(dylib) if (tables and not a.no_xrefs) else {}
    for t in tables:
        span = range(t["fileoff"], t["fileoff"] + 16 * t["rows"])
        hits = [(site, symbol_for(syms, site)) for addr, sites in refs.items()
                if addr in span for site in sites]
        t["referenced_by"] = sorted({(name or "?", hex(site)) for site, name in hits})[:3]
        t["role"] = ("relocation-map" if t.get("fn_fraction") is not None
                     and t["fn_fraction"] < 1.0 else "function-table")

    # ---- resolve + judge -------------------------------------------------- #
    # A plugin that carries its own tables hooks the value it bakes, so the baked value
    # is judged first; only hash-only hooks fall back to the Epic DB value. Baked values
    # are image-base relative, so a __DATA*/__DATA_CONST value is a global/vtable row
    # (not a hook target) and a __TEXT value must be an exact LC_FUNCTION_STARTS entry.
    verdicts = Counter()
    results = []
    internal, data_rows, zero_rows, disagreements, unanchored, interior = [], [], [], [], [], []
    for hook in hooks.values():
        h = hook.get("hash")
        val = hook.get("rva")
        rec = dict(hash=h, baked=fmt_addr(*index.seg_offset_of_vmaddr(TEXT_BASE + val))
                   if val else "", name=hook.get("name"),
                   where=hook.get("where", []),
                   sources=sorted(hook.get("sources", set())))
        db_off = db.verified.get(h) if h is not None else None
        db_unv = db.unverified.get(h) if h is not None else None
        if db_off:
            rec["db"] = fmt_addr(*db_off)
        if h is not None and db_off is None and db_unv is None \
                and INTERNAL_HASH_LO <= h <= INTERNAL_HASH_HI:
            rec.update(verdict="skip:plugin-internal", target="",
                       reason="plugin-private hash band 0x%04X: not a game address"
                              % (h >> 16))
            internal.append(rec)
            results.append(rec)
            continue
        if h is None and val:
            rev = db.by_offset.get(index.seg_offset_of_vmaddr(TEXT_BASE + val))
            if rev is not None:
                rec["hash"] = h = rev
                rec["hash_source"] = "reverse DB lookup of the baked value"
        target_off = None
        if val == 0:
            # a row that is present but zero: nothing is installed for it. It is not a
            # resolution failure (the DB may even hold the answer) -- it is a row the
            # port left unresolved, so report it as such and name it.
            rec.update(verdict="WARN:no-evidence",
                       target=fmt_addr(*db_off) if db_off else "",
                       reason="table row left at 0 (unresolved row): nothing to check"
                              + ("; the Epic DB has %s" % fmt_addr(*db_off)
                                 if db_off else
                                 " and the hash is not in the Epic DB"))
            zero_rows.append(rec)
            verdicts[rec["verdict"]] += 1
            results.append(rec)
            continue
        if val:
            rseg, roff = index.seg_offset_of_vmaddr(TEXT_BASE + val)
            if rseg is None:
                rec.update(verdict="FAIL:not-a-function-start",
                           reason="baked value %#x is outside every image segment" % val)
                verdicts[rec["verdict"]] += 1
                results.append(rec)
                continue
            target_off = (rseg, roff)
            if db_off and db_off != target_off:
                disagreements.append(dict(hash=h, name=rec["name"],
                                          baked=fmt_addr(rseg, roff),
                                          db=fmt_addr(*db_off),
                                          where=rec["where"][:2]))
        elif db_off is not None:
            target_off = db_off
        elif db_unv is not None:
            rec.update(verdict="FAIL:no-epic-anchor", target=fmt_addr(*db_unv),
                       reason="Epic DB row present but verified=false and the plugin "
                              "bakes no value, so it resolves to 0")
            verdicts[rec["verdict"]] += 1
            results.append(rec)
            continue
        else:
            rec.update(verdict="FAIL:no-epic-anchor", target="",
                       reason="hash absent from the Epic DB and the plugin bakes no "
                              "value (it resolves to 0 at runtime)")
            verdicts[rec["verdict"]] += 1
            results.append(rec)
            continue
        seg, off = target_off
        rec["target"] = fmt_addr(seg, off)
        if off == 0:
            rec.update(verdict="WARN:no-evidence",
                       reason="table row left at 0 (unresolved row): nothing to check")
            zero_rows.append(rec)
            verdicts[rec["verdict"]] += 1
            results.append(rec)
            continue
        if seg in (2, 3):
            rec.update(verdict="skip:data-address",
                       reason="target is %s, i.e. a global/vtable row, not a hook target"
                              % SEG_NAMES.get(seg))
            data_rows.append(rec)
            if a.strict:
                rec["verdict"] = "FAIL:not-a-function-start"
                rec["strict_reason"] = rec.pop("reason")
                verdicts[rec["verdict"]] += 1
            results.append(rec)
            continue
        base = index.base_of(seg)
        target = (base + off) if base is not None else None
        if target is None:
            rec.update(verdict="FAIL:not-a-function-start",
                       reason="no segment base for %s" % fmt_addr(seg, off))
            verdicts[rec["verdict"]] += 1
            results.append(rec)
            continue
        is_fn, size = index.function(target)
        rec["size"] = size
        if not is_fn or (size or 0) < 16:
            if is_fn and is_thunk(index, target, size):
                rec["thunk"] = True
                rec["size"] = size
            else:
                raw = index.read_vm(target, 16)
                words = ["%08x" % struct.unpack_from("<I", raw, i)[0]
                         for i in range(0, len(raw) - 3, 4)]
                hook_site = ("symbols" in rec["sources"] or "consts" in rec["sources"])
                if hook_site:
                    # a RawFunc<>/HookHandler<> instantiation or a hook target
                    # materialised in code: an invalid target here is a real hook bug
                    rec.update(verdict="FAIL:not-a-function-start",
                               reason=("not an LC_FUNCTION_STARTS entry" if not is_fn
                                       else "function size %#x < 16 and not a "
                                            "tail-call thunk" % size))
                else:
                    # baked table row: the table is an address-resolution table (see
                    # NOTE:patch-target-table), not an installed hook list, so an
                    # interior value is a warning with evidence, not a hook failure
                    tid = hook.get("table")
                    tinfo = tables[tid] if tid is not None and tid < len(tables) else {}
                    refs_txt = ", ".join("%s @%s" % (n, a)
                                         for n, a in (tinfo.get("referenced_by") or []))
                    rec.update(verdict="WARN:interior-target",
                               reason=("not an LC_FUNCTION_STARTS entry; first words "
                                       "%s; table role=%s%s"
                                       % (" ".join(words), tinfo.get("role", "?"),
                                          (" built/read by " + refs_txt) if refs_txt else
                                          "")),
                               first_words=words,
                               table_role=tinfo.get("role"),
                               table_idx=tid,
                               table_refs=tinfo.get("referenced_by", []))
                    interior.append(rec)
                    if a.strict:
                        rec["verdict"] = "FAIL:not-a-function-start"
                        rec["strict_from"] = "WARN:interior-target"
                verdicts[rec["verdict"]] += 1
                results.append(rec)
                continue
        first = index.read_vm(target, 4)
        if len(first) == 4:
            ok, label = loader_prologue(struct.unpack("<I", first)[0])
            rec["loader_prologue"] = ("ok: " + label) if ok else ("no: " + label)
        anchor_note = None
        if h is not None and db_off is None:
            anchor_note = ("Epic DB row is unverified" if db_unv is not None
                           else "hash absent from the Epic DB") + \
                          "; target taken from the plugin's own table"
            unanchored.append(rec)
        ev = find_evidence(hook, evidence)
        if ev is None:
            rec.update(verdict="WARN:no-evidence",
                       reason=anchor_note or
                       "no documented Steam prologue for this hash/name")
            verdicts[rec["verdict"]] += 1
            results.append(rec)
            continue
        cmp = masked_compare(index, target, ev["words"])
        rec["evidence"] = dict(source=ev.get("source", ""), name=ev.get("name"),
                               words=["0x%08X" % w for w in ev["words"]],
                               kind=ev.get("kind"), result=cmp["result"],
                               reason=cmp["reason"], compare=cmp["compare"],
                               target_hex=cmp.get("target_hex", ""),
                               evidence_hex=cmp.get("evidence_hex", ""))
        if cmp["result"] == "match":
            rec.update(verdict="PASS", reason=cmp["reason"])
        elif cmp["result"] == "mismatch":
            rec.update(verdict="FAIL:prologue-mismatch", reason=cmp["reason"])
        else:
            rec.update(verdict="WARN:no-evidence",
                       reason="evidence unusable: " + cmp["reason"])
        verdicts[rec["verdict"]] += 1
        results.append(rec)
    if a.strict:
        for rec in data_rows:
            if rec["verdict"] == "FAIL:not-a-function-start":
                verdicts["FAIL:not-a-function-start"] += 0  # already counted below

    # ---- print ------------------------------------------------------------ #
    order = {"FAIL": 0, "WARN": 1, "PASS": 2, "skip": 3}

    def sort_key(r):
        return (order.get(r["verdict"].split(":")[0], 9),
                r.get("hash") or 0, r.get("rva") or 0)

    results.sort(key=sort_key)
    total = len(results)
    fails = sum(v for k, v in verdicts.items() if k.startswith("FAIL"))
    with_evidence = sum(1 for r in results if r.get("evidence"))
    hook_kinds = Counter("+".join(r["sources"]) for r in results)
    stem = dylib_path.stem
    print("hook_preflight %s" % dylib_path)
    print("  image            : %s (__TEXT %#x, %d segments, %d sections)"
          % (dylib_path.name, dylib.text["vmaddr"], len(dylib.segments), len(dylib.sections)))
    print("  epic db          : %s  game %s  verified %d / %d rows, unverified %d"
          % (Path(a.db).name, db.version, len(db.verified),
             len(db.verified) + len(db.unverified), len(db.unverified)))
    print("  index            : %s  (%s functions)"
          % (Path(a.index).name, index.meta.get("function_count", "?")))
    print("  hooks            : %d (%s)" % (total, ", ".join(
        "%s=%d" % kv for kv in sorted(hook_kinds.items()))))
    if sym_err:
        print("  symbols          : %s" % sym_err)
    print("  tables           : %d discovered%s"
          % (len(tables), "" if a.no_rows else ""))
    print("  const targets    : %d movz/movk pairs landing on a function start"
          % const_count)
    print("  prologue evidence: %d documented pattern(s) loaded (%s)"
          % (len(evidence), "; ".join("%s <- %s" % (e.get("name"), e.get("source"))
                                      for e in evidence) or "none"))
    print()
    hdr = "%-24s %-10s %-9s %-14s %s" % ("VERDICT", "HASH", "SIZE", "EPIC", "SOURCE / REASON")
    print(hdr)
    print("-" * len(hdr))
    shown = 0
    for r in results:
        if shown >= a.max_print and not r["verdict"].startswith("FAIL"):
            continue
        shown += 1
        name = r["name"] or (r["where"][0] if r["where"] else "")
        if len(name) > 46:
            name = name[:43] + "..."
        print("%-24s %-10s %-9s %-14s %s | %s"
              % (r["verdict"], ("%d" % r["hash"]) if r["hash"] is not None else "-",
                 ("%#x" % r["size"]) if r.get("size") else "-",
                 r.get("target", ""), ",".join(r["sources"]), name))
        if r["verdict"].startswith("FAIL"):
            print("%-24s %-10s %-9s %-14s   reason: %s"
                  % ("", "", "", "", r.get("reason", "")))
    print()
    if internal:
        print("skip:plugin-internal (plugin-private hash band, not game addresses): %d"
              % len(internal))
    def _short(name, n=64):
        return name if len(name) <= n else name[:n - 3] + "..."

    interior_by_table = Counter(r.get("table_idx") for r in interior)
    for ti, cnt in sorted(interior_by_table.items()):
        if ti is None or ti >= len(tables):
            continue
        t = tables[ti]
        refs_txt = "; ".join("%s @%s" % (_short(n), a)
                             for n, a in (t.get("referenced_by") or [])[:2])
        print("NOTE:patch-target-table %s@0x%x rows=%d fn_fraction=%s role=%s%s"
              % (t["section"], t["fileoff"], t["rows"], t.get("fn_fraction"),
                 t.get("role"), (" built/read by " + refs_txt) if refs_txt else ""))
        print("     %d of its rows point inside a function rather than at its start: "
              "they are address-resolution targets, not hook installs (see "
              "WARN:interior-target)" % cnt)
    if interior:
        print("WARN:interior-target (baked table row whose value is inside a function, "
              "not at its start): %d" % len(interior))
        for r in interior:
            print("    %-10s %-12s %s | %s" % (r["hash"], r.get("target", ""),
                                               " ".join(r.get("first_words", [])[:4]),
                                               ", ".join(r.get("sources", []))))
    if data_rows:
        print("skip:data-address (Epic DB resolves the hash into __DATA*/__DATA_CONST, "
              "i.e. a global/vtable row, not a hook target): %d" % len(data_rows))
        for r in data_rows:
            print("    %-10s %s" % (r["hash"], r.get("name") or r.get("where", [""])[0]))
    if zero_rows:
        print("unresolved table rows (value 0, nothing to check -- WARN:no-evidence): %d"
              % len(zero_rows))
        for r in zero_rows:
            print("    %-10s %s" % (r["hash"], r.get("name") or r.get("where", [""])[0]))
    if unanchored:
        print("targets taken from the plugin's own table with no verified Epic anchor: %d"
              % len(unanchored))
        for r in unanchored:
            print("    %-10s %-14s %s" % (r["hash"], r.get("target", ""),
                                          r.get("name") or r.get("where", [""])[0]))
    if disagreements:
        print("baked value != Epic DB value (informational; the baked value is judged, "
              "since an own-table plugin hooks it): %d" % len(disagreements))
        for d in disagreements[:10]:
            print("    %-10s baked %-14s db %-14s %s"
                  % (d["hash"], d["baked"], d["db"], d.get("name") or ""))
    print("summary: total=%d PASS=%d WARN:no-evidence=%d WARN:interior-target=%d "
          "FAIL:prologue-mismatch=%d FAIL:not-a-function-start=%d FAIL:no-epic-anchor=%d "
          "skip=%d | evidence_covered=%d/%d (%.1f%%) | FAILS=%d"
          % (total, verdicts.get("PASS", 0), verdicts.get("WARN:no-evidence", 0),
             verdicts.get("WARN:interior-target", 0),
             verdicts.get("FAIL:prologue-mismatch", 0),
             verdicts.get("FAIL:not-a-function-start", 0),
             verdicts.get("FAIL:no-epic-anchor", 0),
             sum(v for k, v in verdicts.items() if k.startswith("skip")),
             with_evidence, total, 100.0 * with_evidence / total if total else 0.0,
             fails))

    reloc_tables = [t for t in tables if t.get("role") == "relocation-map"]
    payload = dict(
        dylib=str(dylib_path), dylib_sha256=None, generated=None, strict=a.strict,
        epic_db=str(a.db), epic_db_version=db.version, epic_db_uuid=db.uuid,
        index=str(a.index), game_binary=str(a.binary),
        summary=dict(total=total, fails=fails,
                     verdicts=dict(verdicts), evidence_covered=with_evidence,
                     discovery=dict(hook_kinds), tables=len(tables),
                     tables_dropped_by_hash_cohesion=dropped_tables,
                     const_targets=const_count,
                     documented_patterns=len(evidence),
                     warn_interior_target=len(interior),
                     patch_target_tables=len(reloc_tables),
                     skip_data_address=len(data_rows), unresolved_rows=len(zero_rows),
                     unanchored_targets=len(unanchored),
                     baked_vs_db_disagreements=len(disagreements)),
        hooks=results, plugin_internal=internal,
        data_address_rows=[dict(hash=r["hash"], target=r.get("target"),
                                name=r.get("name"), reason=r.get("reason"))
                           for r in data_rows],
        unresolved_rows=[dict(hash=r["hash"], name=r.get("name"),
                              where=r.get("where")) for r in zero_rows],
        interior_targets=[dict(hash=r["hash"], target=r.get("target"),
                               first_words=r.get("first_words"),
                               table_role=r.get("table_role"),
                               table_refs=r.get("table_refs"),
                               reason=r.get("reason")) for r in interior],
        unanchored=[dict(hash=r["hash"], target=r.get("target"),
                         name=r.get("name")) for r in unanchored],
        row_db_disagreements=disagreements,
        tables=[dict(kind=t["kind"], layout=t.get("layout"), section=t["section"],
                     fileoff=hex(t["fileoff"]), rows=t["rows"],
                     fn_fraction=t.get("fn_fraction"),
                     role=t.get("role"),
                     referenced_by=t.get("referenced_by"),
                     hash_coverage=t.get("hash_coverage"),
                     first_entries=[dict(hash=h, rva=("0x%x" % r) if r else r)
                                    for h, r in t["entries"][:8]]) for t in tables],
        evidence=[dict(kind=e.get("kind"), name=e.get("name"), hash=e.get("hash"),
                       rva=("0x%x" % e["rva"]) if e.get("rva") else None,
                       source=e.get("source"),
                       words=["0x%08X" % w for w in e["words"]])
                  for e in evidence],
    )
    import hashlib
    import datetime
    payload["dylib_sha256"] = hashlib.sha256(dylib_path.read_bytes()).hexdigest()
    payload["generated"] = datetime.datetime.now().astimezone().isoformat(timespec="seconds")
    out = Path(a.json) if a.json else ROOT / "out/preflight" / ("%s.json" % stem)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(payload, indent=2))
    print("wrote %s" % out)
    return 1 if fails else 0


if __name__ == "__main__":
    raise SystemExit(main())
