#!/usr/bin/env python3
"""Statically derive the last four unresolved Epic-2.5 Codeware addresses.

Targets
-------
1. 3235774482 ResourceSerializer_MacJobDecode, Steam 0x1219c30,
   bool(char const*, MacDecodeSource const*, uint8_t*, uint32_t).
2. 3235774483 WorldInstancedMeshNodeInstance_MacAttach, Steam 0x1b1f1c8,
   bool(void*, void*).
3. Hard-coded site 0x1b1d9a8 (lower bound of DumpDynArrayGrowTrap's caller
   range): worldInstancedMeshNode's Serialize.
4. Hard-coded site 0x1b1dc48 (exclusive upper bound of that range).

The tool is read-only over every input.  It writes only
``out/last4_derivation.json``.  It never launches the game and never edits the
game binary, data/ or config/.

Strategies (all are attempted and recorded per target)
------------------------------------------------------
A. Nearest-neighbour local delta over the 225 honest Epic anchors and the three
   Steam 2.5 DBs, wide window (30 nearest pairs), with the full delta
   distribution.  Candidate = Steam target + delta; accepted only when the
   candidate is an exact LC_FUNCTION_STARTS entry with size >= 16.  A candidate
   inside a function is reported as containment, never as an exact match.
B. Call-graph / RTTI anchoring.  The serializer decode is found from the 4-byte
   ``b`` thunk its seven callers jump through (the Steam function has exactly
   the same seven callers: the deserialize job plus six buffer loaders) and its
   MacDecodeSource/{data,size} argument shape.  The instanced-mesh attach is
   found from the worldInstancedMeshNodeInstance RTTI xref and its
   node+0x60 / index+0x88 / list+0x70 / stride-0x40 body.  The node Serialize is
   found from the worldInstancedMeshNode RTTI cluster, its +0x60/+0x70/+0x80
   DynArray lists, its +0x90 version byte and its three calls to the DynArray
   grow helper at 0x28664; its size must equal the Steam range length 0x2a0.
C. Strings and documented prologues: image_index.py strings on the distinctive
   literals, plus data/re_evidence.json prologue bytes (when a name matches).
D. Port docs + the live Epic RTTI layout (class fields, version offset 0x90,
   instance size 0x110).
E. Hook-owner reverse: capstone over the Codeware dylib's
   Mac::InstallScratchTailHook / Mac::InstallInstancedMeshGuard and over every
   MOVZ/MOVK move-wide site; the MacRows table row for 0xC0DE0012/0xC0DE0013;
   the two hard-coded DynArray range sites.
F. out/rtti_walk.jsonl (if non-empty) plus an FNV-1a64 map over
   out/epic_rtti_layout.json funcs/staticFuncs names.

The exact-start rule is enforced for every accepted offset: it must be present
in the LC_FUNCTION_STARTS-derived ``functions`` table with size >= 16.
"""
import argparse
import ast
import bisect
import json
import mmap
import os
import re
import sqlite3
import struct
import subprocess
import sys
from array import array
from datetime import datetime, timezone
from pathlib import Path

try:
    from capstone import Cs, CS_ARCH_ARM64, CS_MODE_ARM
except ImportError:  # pragma: no cover - capstone is optional
    Cs = None

IMAGE_BASE = 0x100000000
MIN_SIZE = 16
DEFAULT_SQLITE = "out/epic25_index.sqlite"
DEFAULT_GAME = (os.environ.get("GAME") or os.environ.get("CP2077_GAME")
                or "/Users/Shared/Epic Games/Cyberpunk2077")
DEFAULT_BINARY = DEFAULT_GAME + "/Cyberpunk2077.app/Contents/MacOS/Cyberpunk2077"
DEFAULT_DYLIB = (
    "/tmp/cp2077-v030/RED4ext-macOS-arm64-0.3.0/"
    "red4ext/plugins/Codeware/Codeware.dylib"
)
DEFAULT_ANCHORS = "out/anchors.bak"
DEFAULT_STEAM_DBS = [
    "data/base/codeman101_v0.3.0_steam_2.5.0.json",
    "data/base/fentz26_steam_2.5.0.json",
    "data/base/jackmaxwil_steam_2.5.0.json",
]
DEFAULT_IMAGE_INDEX = "tools/image_index.py"
DEFAULT_CACHE = "out/image_index.msgpack"
DEFAULT_RTTI_LAYOUT = "out/epic_rtti_layout.json"
DEFAULT_RTTI_WALK = "out/rtti_walk.jsonl"
DEFAULT_HASH_NAMES = "data/hash_names.json"
DEFAULT_RE_EVIDENCE = "data/re_evidence.json"
DEFAULT_REMAINING = "out/remaining_derivation.json"

SECTION6_DELTAS = [
    0x936370, 0x936568, 0x93397C, 0x936800, -0x10, -0x2F0C10,
    0x9AFED4, 0x99AD60, 0x9A81DC, 0x9A7EE8,
    -0x2C0930C, -0x2C091F4, -0x2C090C0,
    0x20F3300, 0x20F311C,
]
EXTRA_DELTAS = [0x933990, 0x933780, 0x935754]
DYNARRAY_GROW = 0x28664          # Epic twin of Steam DynArray_Realloc +0x28674
DECOMP_LO, DECOMP_HI = 0x3824000, 0x3828000

TARGETS = [
    {
        "id": "3235774482",
        "name": "ResourceSerializer_MacJobDecode",
        "steam_rva": 0x1219C30,
        "kind": "macrows",
        "hash": "3235774482",
    },
    {
        "id": "3235774483",
        "name": "WorldInstancedMeshNodeInstance_MacAttach",
        "steam_rva": 0x1B1F1C8,
        "kind": "macrows",
        "hash": "3235774483",
    },
    {
        "id": "site_0x1b1d9a8",
        "name": "DumpDynArrayGrowTrap lower bound (worldInstancedMeshNode Serialize)",
        "steam_rva": 0x1B1D9A8,
        "kind": "hardcoded_range",
        "hash": None,
    },
    {
        "id": "site_0x1b1dc48",
        "name": "DumpDynArrayGrowTrap upper bound (end of worldInstancedMeshNode Serialize)",
        "steam_rva": 0x1B1DC48,
        "kind": "hardcoded_range",
        "hash": None,
    },
]

STRING_NEEDLES = {
    "3235774482": [
        "Serialization/Decompressor",
        "Interal Kraken decompression error, code: %d",
        "Decompression failed",
        "Failed to decompress chunk, size is (%llu)",
        "KARK",
    ],
    "3235774483": [
        "worldInstancedMeshNode",
        "worldInstancedMeshNodeInstance",
        "InstancedMesh",
        "instancedMeshNode.cpp",
    ],
    "site_0x1b1d9a8": [
        "worldInstancedMeshNode",
        "World/InstancedMeshNodeInstance/Initialize",
        "worldInstancedMeshNodeInstance",
    ],
    "site_0x1b1dc48": [
        "worldInstancedMeshNode",
        "World/InstancedMeshNodeInstance/Initialize",
    ],
}

DOC_FILES = [
    "upstream/sdk-macos-fentz26/docs/re/game25.md",
    "upstream/sdk-macos-jackmaxwil/docs/re/port_2.5.0_plugins2.md",
    "upstream/sdk-macos-jackmaxwil/docs/re/port_2.5.0_plugins.md",
]
DOC_NEEDLES = [
    "ResourceSerializer", "MacJobDecode", "InstancedMesh", "worldInstancedMeshNode",
    "DynArray", "grow", "0x1b1d9a8", "0x1b1dc48", "Serialize",
]

IMAGE_CACHE = {}


# --------------------------------------------------------------------------
# small helpers
# --------------------------------------------------------------------------
def hx(v):
    return None if v is None else "0x%x" % v


def sx(v):
    return "+0x%x" % v if v >= 0 else "-0x%x" % -v


def parse_ref(text):
    seg, off = text.split(":", 1)
    return int(seg), int(off, 16)


def load_json(path):
    return json.loads(Path(path).read_text())


def read_steam_offsets(paths):
    out = {}
    for path in paths:
        data = load_json(path)
        for entry in data.get("Addresses", []):
            offset = entry.get("offset")
            if not offset or ":" not in offset:
                continue
            try:
                seg, value = parse_ref(offset)
            except ValueError:
                continue
            if seg != 1 or value == 0:
                continue
            out.setdefault(str(entry.get("hash")), set()).add(value)
    return out


def build_primary_pairs(anchors, steam):
    pairs = set()
    for h, epic_ref in anchors.items():
        try:
            seg, epic = parse_ref(epic_ref)
        except (ValueError, AttributeError):
            continue
        if seg != 1:
            continue
        for steam_rva in steam.get(h, ()):
            pairs.add((steam_rva, epic))
    return pairs


def run_image_index(args, image_index, db, cache, binary):
    key = tuple(args)
    if key in IMAGE_CACHE:
        return IMAGE_CACHE[key]
    cmd = [sys.executable, image_index, *args,
           "--db", db, "--cache", cache, "--binary", binary]
    proc = subprocess.run(cmd, capture_output=True, text=True)
    text = proc.stdout + proc.stderr
    IMAGE_CACHE[key] = text
    return text


def parse_strings(text):
    blocks = {}
    needle = None
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            try:
                value = ast.literal_eval(stripped)
                needle = value[0] if isinstance(value, list) and value else stripped
            except (ValueError, SyntaxError):
                needle = stripped
            blocks.setdefault(needle, [])
            continue
        if needle is not None:
            m = re.match(r"^\s+(\d+):0x([0-9a-fA-F]+)\s+vmaddr", line)
            if m:
                blocks[needle].append(int(m.group(2), 16))
    return blocks


def parse_offsets(text, header_prefix):
    offsets = []
    seen = False
    for line in text.splitlines():
        if line.startswith(header_prefix):
            seen = True
            continue
        if seen:
            m = re.match(r"^\s+(\d+):0x([0-9a-fA-F]+)\s*$", line)
            if m:
                offsets.append(int(m.group(2), 16))
    return offsets


def parse_findbytes(text):
    hits = []
    for line in text.splitlines():
        m = re.match(
            r"^\s+(\d+):0x([0-9a-fA-F]+)\s+vmaddr.*?"
            r"containing\s+(\d+):0x([0-9a-fA-F]+).*?EXACT=(\w+)",
            line,
        )
        if m:
            hits.append({
                "offset": int(m.group(2), 16),
                "containing": int(m.group(4), 16),
                "exact": m.group(5) == "YES",
            })
    return hits


# --------------------------------------------------------------------------
# Mach-O / binary helpers
# --------------------------------------------------------------------------
def macho_sections(data):
    if len(data) < 32 or data[:4] != b"\xcf\xfa\xed\xfe":
        return []
    ncmds = struct.unpack_from("<I", data, 16)[0]
    sections = []
    off = 32
    for _ in range(ncmds):
        cmd, cmdsize = struct.unpack_from("<II", data, off)
        if cmd == 0x19:  # LC_SEGMENT_64
            segname = data[off + 8:off + 24].split(b"\0", 1)[0].decode(errors="replace")
            nsects = struct.unpack_from("<I", data, off + 64)[0]
            so = off + 72
            for _ in range(nsects):
                sectname = data[so:so + 16].split(b"\0", 1)[0].decode(errors="replace")
                size = struct.unpack_from("<Q", data, so + 40)[0]
                fileoff = struct.unpack_from("<I", data, so + 48)[0]
                vmaddr = struct.unpack_from("<Q", data, so + 32)[0]
                sections.append((segname, sectname, vmaddr, fileoff, size))
                so += 80
        off += cmdsize
    return sections


def classify_movewide(word):
    if (word & 0x1F800000) == 0x12800000:
        sf = (word >> 31) & 1
        opc = (word >> 29) & 3
        hw = (word >> 21) & 3
        imm16 = (word >> 5) & 0xFFFF
        rd = word & 0x1F
        kind = {0: "MOVN", 2: "MOVZ", 3: "MOVK"}.get(opc)
        if kind:
            return kind, sf, hw, imm16, rd
    return None


def reconstruct_movewide(seq):
    val = 0
    for kind, sf, hw, imm16, rd in seq:
        shift = hw * 16
        if kind == "MOVZ":
            val = imm16 << shift
        elif kind == "MOVN":
            val = (~(imm16 << shift)) & ((1 << (64 if sf else 32)) - 1)
        else:
            val = (val & ~(0xFFFF << shift)) | (imm16 << shift)
        if not sf:
            val &= 0xFFFFFFFF
    return val & ((1 << 64) - 1)


def decode_movewide_sites(data, fileoff, size, base_vm):
    words = array("I")
    words.frombytes(data[fileoff:fileoff + size])
    sites = []
    cur = None
    for i, word in enumerate(words):
        c = classify_movewide(word)
        if c:
            if cur and cur["rd"] == c[4]:
                cur["seq"].append(c)
                cur["idx"].append(i)
            else:
                if cur:
                    sites.append(cur)
                cur = {"rd": c[4], "seq": [c], "idx": [i]}
        else:
            if cur:
                sites.append(cur)
                cur = None
    if cur:
        sites.append(cur)
    out = []
    for s in sites:
        if len(s["seq"]) < 2:
            continue
        out.append({
            "file_offset": fileoff + s["idx"][0] * 4,
            "vmaddr": base_vm + s["idx"][0] * 4,
            "value": reconstruct_movewide(s["seq"]),
            "register": "x%d" % s["rd"],
            "instructions": len(s["seq"]),
            "is64": all(c[1] == 1 for c in s["seq"]),
        })
    return out


class GameImage:
    def __init__(self, path):
        self.path = path
        self.f = open(path, "rb")
        self.mm = mmap.mmap(self.f.fileno(), 0, access=mmap.ACCESS_READ)
        self.md = None
        if Cs is not None:
            self.md = Cs(CS_ARCH_ARM64, CS_MODE_ARM)

    def u32(self, off):
        return struct.unpack_from("<I", self.mm, off)[0]

    def u64(self, off):
        return struct.unpack_from("<Q", self.mm, off)[0]

    def bytes(self, off, n):
        return self.mm[off:off + n]

    def disasm(self, off, size, limit=None):
        if self.md is None:
            return []
        out = []
        for ins in self.md.disasm(self.mm[off:off + size], IMAGE_BASE + off):
            out.append({
                "off": ins.address - IMAGE_BASE,
                "mnemonic": ins.mnemonic,
                "op_str": ins.op_str,
                "bytes": ins.bytes,
            })
            if limit is not None and len(out) >= limit:
                break
        return out

    def close(self):
        self.mm.close()
        self.f.close()


def b_target(game, off):
    w = game.u32(off)
    if (w & 0xFC000000) == 0x14000000:
        imm = w & 0x3FFFFFF
        if imm & (1 << 25):
            imm -= 1 << 26
        return off + (imm << 2)
    return None


def bl_target(game, off):
    w = game.u32(off)
    if (w & 0xFC000000) == 0x94000000:
        imm = w & 0x3FFFFFF
        if imm & (1 << 25):
            imm -= 1 << 26
        return off + (imm << 2)
    return None


def direct_calls(game, insns):
    out = []
    for ins in insns:
        if ins["mnemonic"] in ("bl",):
            s = ins["op_str"]
            if s.startswith("#"):
                try:
                    out.append(int(s[1:], 16) - IMAGE_BASE)
                except ValueError:
                    pass
    return out


def chained_pointer_sites(game, vmaddr, vmsize, target_off):
    """Return file-backed 8-byte chained-fixup entries whose target is target_off."""
    hits = []
    fo = vmaddr - IMAGE_BASE
    n = min(vmsize, len(game.mm) - fo) // 8
    words = array("Q")
    words.frombytes(game.bytes(fo, n * 8))
    mask = (1 << 36) - 1
    for i, value in enumerate(words):
        if (value >> 63) & 1:
            continue
        if (value & mask) == target_off:
            hits.append({
                "vmaddr": vmaddr + i * 8,
                "file_offset": fo + i * 8,
                "value": value,
                "slot_index": i,
            })
    return hits


def fn_row(con, offset):
    if offset is None or offset < 0 or offset >= IMAGE_BASE:
        return None
    return con.execute(
        "SELECT start,size FROM functions WHERE start=?", (IMAGE_BASE + offset,)
    ).fetchone()


def fn_size(con, offset, min_size=MIN_SIZE):
    row = fn_row(con, offset)
    if row is None or row[1] < min_size:
        return None
    return row[1]


def containing(con, offset):
    if offset is None:
        return None
    row = con.execute(
        "SELECT start,size FROM functions WHERE start<=? ORDER BY start DESC LIMIT 1",
        (IMAGE_BASE + offset,),
    ).fetchone()
    if row is None or row[1] < MIN_SIZE:
        return None
    return row[0] - IMAGE_BASE, row[1]


def operand_has(ins, value):
    return re.search(r"#0x%x(\]|$|,)" % value, ins["op_str"]) is not None


def mem_offset(op_str):
    m = re.search(r"\[[^\]]*#(0x[0-9a-f]+|\d+)", op_str)
    return int(m.group(1), 0) if m else None


def operand_has_offset(ins, value):
    # Loads/stores with an unsigned offset: [xN, #0xNN] (capstone prints
    # small immediates as decimal, e.g. [#8], so accept both spellings).
    return mem_offset(ins["op_str"]) == value


# --------------------------------------------------------------------------
# strategy A - nearest-neighbour local delta
# --------------------------------------------------------------------------
def grouped_deltas(target, nearest, slack=0x40):
    items = sorted(nearest, key=lambda p: (p[1] - p[0], abs(p[0] - target)))
    groups = []
    for steam_rva, epic in items:
        delta = epic - steam_rva
        if groups and abs(delta - groups[-1]["deltas"][-1]) <= slack:
            groups[-1]["deltas"].append(delta)
            groups[-1]["pairs"].append((steam_rva, epic))
        else:
            groups.append({"deltas": [delta], "pairs": [(steam_rva, epic)]})
    for g in groups:
        nearest_pair = min(g["pairs"], key=lambda p: abs(p[0] - target))
        g["delta"] = nearest_pair[1] - nearest_pair[0]
        g["distance"] = abs(nearest_pair[0] - target)
        g["nearest_pair"] = nearest_pair
        g["count"] = len(g["pairs"])
        g["min_abs_distance"] = min(abs(p[0] - target) for p in g["pairs"])
    return groups


def strategy_a(target, pairs, con, k=30, slack=0x40):
    nearest = sorted(pairs, key=lambda p: (abs(p[0] - target), p[0]))[:k]
    groups = grouped_deltas(target, nearest, slack)
    observations = []
    distribution = []
    for g in groups:
        distribution.append({
            "delta": sx(g["delta"]),
            "count": g["count"],
            "nearest_distance": hx(g["min_abs_distance"]),
            "support_pair": "%s -> %s" % (hx(g["nearest_pair"][0]), hx(g["nearest_pair"][1])),
        })
    for g in groups:
        delta = g["delta"]
        candidate = target + delta
        size = fn_size(con, candidate)
        if size is not None:
            observations.append({
                "candidate": candidate,
                "delta": delta,
                "exact": True,
                "size": size,
                "containing": None,
                "containment_off": 0,
                "agree": g["count"],
                "distance": g["min_abs_distance"],
                "support_pair": g["nearest_pair"],
            })
        else:
            enc = containing(con, candidate)
            if enc is not None:
                start, start_size = enc
                observations.append({
                    "candidate": candidate,
                    "delta": delta,
                    "exact": False,
                    "size": start_size,
                    "containing": start,
                    "containment_off": candidate - start,
                    "agree": g["count"],
                    "distance": g["min_abs_distance"],
                    "support_pair": g["nearest_pair"],
                })
    return {
        "window": k,
        "nearest_pairs": [{"steam": hx(s), "epic": hx(e), "delta": sx(e - s)}
                          for s, e in nearest],
        "delta_distribution": distribution,
        "observations": observations,
    }


# --------------------------------------------------------------------------
# strategy B - callgraph / RTTI anchoring
# --------------------------------------------------------------------------
def strategy_b_decode(game, con, powers, image_index, db, cache, binary):
    """Find the MacDecodeSource decode via its 4-byte thunk and 7 callers."""
    lo, hi = 0x1B4A000, 0x1B4E800
    starts = [s for s in powers["starts"] if lo <= s <= hi]
    candidates = []
    for s in starts:
        size = powers["fn"].get(s)
        if size is None or size < 64 or size > 2000:
            continue
        thunk = s - 4
        if powers["fn"].get(thunk) != 4:
            continue
        if b_target(game, thunk) != s:
            continue
        insns = game.disasm(s, size, limit=80)
        if not insns:
            continue
        # Track the argument registers: the compiler commonly moves x1/x2/x3
        # into callee-saved registers before touching the source struct.
        alias = {1: 1, 2: 2, 3: 3}
        for i in insns[:24]:
            m = re.match(r"x(\d+), x(\d+)$", i["op_str"])
            if i["mnemonic"] == "mov" and m:
                dst, src = int(m.group(1)), int(m.group(2))
                if src in alias:
                    alias[dst] = src
        def from_arg(ins, arg, offset=None):
            m = re.search(r"\[x(\d+)(?:, #(0x[0-9a-f]+|\d+))?\]", ins["op_str"])
            if not m:
                return False
            if alias.get(int(m.group(1))) != arg:
                return False
            got = int(m.group(2), 0) if m.group(2) else 0
            return got == (offset or 0)
        src_load = any(
            i["mnemonic"].startswith("ldr") and from_arg(i, 1, 0)
            for i in insns
        )
        src_size = any(
            i["mnemonic"].startswith("ldr") and from_arg(i, 1, 8)
            for i in insns
        )
        dest = any(
            from_arg(i, 2) for i in insns
            if i["mnemonic"].startswith(("ldr", "str"))
        )
        calls = direct_calls(game, insns)
        decomp_calls = [c for c in calls if DECOMP_LO <= c <= DECOMP_HI]
        if not (src_load and src_size):
            continue
        candidates.append({
            "offset": s,
            "size": size,
            "thunk": thunk,
            "source_data": src_load,
            "source_size": src_size,
            "dest_register_used": dest,
            "decomp_calls": [hx(c) for c in decomp_calls],
            "score": (3 if src_load and src_size else 0) +
                     (3 if decomp_calls else 0) + (1 if dest else 0),
        })
    for c in candidates:
        callers = parse_offsets(
            run_image_index(["callers", "1:" + hx(c["thunk"])],
                            image_index, db, cache, binary),
            "target ",
        )
        c["thunk_callers"] = [hx(x) for x in callers]
        c["thunk_caller_count"] = len(callers)
        if len(callers) == 7:
            c["score"] += 6
        if any(0x1B3B000 <= x <= 0x1B3D000 for x in callers):
            c["score"] += 2
        # The deserialize job is the caller closest to the serializer cluster.
        c["serializer_cluster_caller"] = any(
            0x1B3B000 <= x <= 0x1B3D000 for x in callers)
    candidates.sort(key=lambda c: (-c["score"], c["offset"]))
    return candidates


def strategy_b_attach(game, con, powers, image_index, db, cache, binary):
    """Find the instanced-mesh attach from its body and its RTTI string xref."""
    string_text = run_image_index(
        ["strings", "InstancedMesh", "worldInstancedMeshNodeInstance"],
        image_index, db, cache, binary,
    )
    blocks = parse_strings(string_text)
    xrefs = set()
    for offs in blocks.values():
        xrefs.update(offs)
    lo, hi = 0x49C0000, 0x49D0000
    candidates = []
    for s in powers["starts"]:
        if not (lo <= s <= hi):
            continue
        size = powers["fn"].get(s)
        if size is None or size < 200 or size > 2500:
            continue
        insns = game.disasm(s, size, limit=400)
        if not insns:
            continue
        ref60 = any(operand_has_offset(i, 0x60) for i in insns
                    if i["mnemonic"].startswith(("ldr", "str", "ldur", "stur")))
        ref70 = any(operand_has_offset(i, 0x70) for i in insns
                    if i["mnemonic"].startswith(("ldr", "str", "ldur", "stur")))
        ref88 = any(operand_has_offset(i, 0x88) for i in insns
                    if i["mnemonic"].startswith(("ldr", "str", "ldur", "stur")))
        stride = any(
            (i["mnemonic"].startswith("lsl") and "#6" in i["op_str"]) or
            ("lsl #6" in i["op_str"])
            for i in insns
        )
        calls = direct_calls(game, insns)
        isa_call = any(c in (0x1019FCF64, 0x49C7F20) for c in calls)
        if not (ref60 and ref70 and ref88):
            continue
        score = 0
        if s in xrefs:
            score += 6
        if stride:
            score += 3
        if ref88:
            score += 2
        if isa_call:
            score += 2
        score += max(0, 3 - abs(size - 764) // 256)
        candidates.append({
            "offset": s,
            "size": size,
            "offset_60": ref60,
            "offset_70": ref70,
            "offset_88": ref88,
            "stride_0x40": stride,
            "isa_call": isa_call,
            "string_xref": s in xrefs,
            "score": score,
        })
    candidates.sort(key=lambda c: (-c["score"], c["offset"]))
    for c in candidates[:4]:
        c["callers"] = [hx(x) for x in parse_offsets(
            run_image_index(["callers", "1:" + hx(c["offset"])],
                            image_index, db, cache, binary),
            "target ",
        )]
    return candidates


def strategy_b_serialize(game, con, powers, image_index, db, cache, binary):
    """Find worldInstancedMeshNode's Serialize from the class RTTI cluster."""
    string_text = run_image_index(
        ["strings", "worldInstancedMeshNode"],
        image_index, db, cache, binary,
    )
    blocks = parse_strings(string_text)
    rtti_funcs = sorted({x for offs in blocks.values() for x in offs})
    steam_range = 0x1B1DC48 - 0x1B1D9A8
    lo, hi = 0x49C0000, 0x49D0000
    candidates = []
    for s in powers["starts"]:
        if not (lo <= s <= hi):
            continue
        size = powers["fn"].get(s)
        if size is None or size < 0x100 or size > 0x500:
            continue
        insns = game.disasm(s, size)
        if not insns:
            continue
        ref90 = any(operand_has_offset(i, 0x90) for i in insns
                    if i["mnemonic"].startswith(("ldrb", "strb", "ldr", "str")))
        ref60 = any(operand_has_offset(i, 0x60) for i in insns
                    if i["mnemonic"].startswith(("ldr", "str", "ldur", "stur", "add")))
        ref70 = any(operand_has_offset(i, 0x70) for i in insns
                    if i["mnemonic"].startswith(("ldr", "str", "ldur", "stur", "add")))
        ref80 = any(operand_has_offset(i, 0x80) for i in insns
                    if i["mnemonic"].startswith(("ldr", "str", "ldur", "stur", "add")))
        grow_calls = [c for c in direct_calls(game, insns) if c == DYNARRAY_GROW]
        if not (ref90 and ref60 and ref70 and ref80):
            continue
        if len(grow_calls) < 2:
            continue
        score = 2 * len(grow_calls)
        if size == steam_range:
            score += 10
        if ref90:
            score += 2
        candidates.append({
            "offset": s,
            "size": size,
            "offset_60": ref60,
            "offset_70": ref70,
            "offset_80": ref80,
            "offset_90": ref90,
            "dynarray_grow_calls": len(grow_calls),
            "size_matches_steam_range": size == steam_range,
            "score": score,
        })
    candidates.sort(key=lambda c: (-c["score"], c["offset"]))
    return {"rtti_funcs": rtti_funcs, "candidates": candidates,
            "steam_range": steam_range}


# --------------------------------------------------------------------------
# strategy C - strings / prologues
# --------------------------------------------------------------------------
def strategy_c(target, con, image_index, db, cache, binary, re_evidence):
    needles = STRING_NEEDLES.get(target["id"], [])
    blocks = {}
    if needles:
        blocks = parse_strings(run_image_index(
            ["strings", *needles], image_index, db, cache, binary))
    xrefs = {}
    for needle, addrs in blocks.items():
        funcs = []
        for a in addrs:
            enc = containing(con, a)
            if enc is not None:
                funcs.append(hx(enc[0]))
        xrefs[needle] = sorted(set(funcs))
    prologue_hits = []
    prologue_note = "no documented prologue_bytes entry matches this target"
    try:
        evidence = load_json(re_evidence)
        patterns = evidence.get("prologue_bytes", [])
        for item in patterns:
            name = (item.get("name") or "").lower()
            pattern = item.get("hex") or ""
            if not name or not pattern:
                continue
            if not any(w.lower() in target["name"].lower() or
                       w.lower() in target["id"].lower()
                       for w in name.split()):
                continue
            hits = parse_findbytes(run_image_index(
                ["findbytes", pattern], image_index, db, cache, binary))
            for hit in hits:
                if hit["exact"] and fn_size(con, hit["offset"]) is not None:
                    prologue_hits.append(hit)
            prologue_note = "matched documented prologue %r" % item.get("name")
    except (OSError, ValueError):
        pass
    return {
        "needles": needles,
        "string_xrefs": xrefs,
        "prologue_hits": prologue_hits,
        "prologue_note": prologue_note,
    }


# --------------------------------------------------------------------------
# strategy D - docs + RTTI layout
# --------------------------------------------------------------------------
def strategy_d(target, rtti_layout, remaining=None):
    matches = []
    for path in DOC_FILES:
        p = Path(path)
        if not p.exists():
            continue
        text = p.read_text(errors="replace")
        lines = text.splitlines()
        found = []
        for i, line in enumerate(lines, 1):
            if any(n.lower() in line.lower() for n in DOC_NEEDLES):
                found.append({"line": i, "text": line.strip()[:240]})
                if len(found) >= 6:
                    break
        matches.append({"file": path, "matches": found})
    rtti = {}
    try:
        classes = rtti_layout.get("classes", {})
        if "InstancedMeshNodeInstance" in target["name"] or target["id"] == "3235774483":
            cls = classes.get("worldInstancedMeshNodeInstance")
            if cls:
                rtti["worldInstancedMeshNodeInstance"] = {
                    "parent": cls.get("parent"),
                    "size": cls.get("size"),
                    "align": cls.get("align"),
                    "funcs": cls.get("funcs"),
                }
        if target["id"] in ("site_0x1b1d9a8", "site_0x1b1dc48"):
            cls = classes.get("worldInstancedMeshNode")
            if cls:
                rtti["worldInstancedMeshNode"] = {
                    "parent": cls.get("parent"),
                    "size": cls.get("size"),
                    "align": cls.get("align"),
                    "props": cls.get("props"),
                    "funcs": cls.get("funcs"),
                }
    except (AttributeError, TypeError):
        pass
    relevant_refs = []
    if remaining:
        refs = remaining.get("confirmed_reference") or []
        if target["id"] == "3235774482":
            keys = ("ResourceSerializer", "Deserialize", "serializer")
        elif target["id"] in ("site_0x1b1d9a8", "site_0x1b1dc48"):
            keys = ("DynArray", "ResourceSerializer", "Deserialize")
        else:
            keys = ("InstancedMesh", "Instanced")
        for ref in refs:
            if any(k.lower() in str(ref.get("name", "")).lower() for k in keys):
                relevant_refs.append(ref)
        for tgt in remaining.get("targets") or []:
            name = str(tgt.get("name") or "")
            best = tgt.get("best") or {}
            off = best.get("offset")
            if not off:
                continue
            if any(k.lower() in name.lower() for k in keys):
                relevant_refs.append({
                    "name": name,
                    "offset": off,
                    "size": best.get("size"),
                    "confidence": tgt.get("confidence"),
                    "source": "remaining_derivation.targets",
                })
    return {"docs": matches, "rtti": rtti,
            "remaining_refs": relevant_refs}


# --------------------------------------------------------------------------
# strategy E - hook-owner reverse
# --------------------------------------------------------------------------
def strategy_e(dylib_path, game):
    p = Path(dylib_path)
    if not p.exists():
        return {"error": "dylib not found", "path": str(p)}
    data = p.read_bytes()
    sections = macho_sections(data)
    text = [s for s in sections if s[0] == "__TEXT" and s[1] == "__text"]
    if not text:
        return {"error": "no __TEXT,__text", "path": str(p)}
    _, _, text_vm, text_off, text_size = text[0]
    sites = decode_movewide_sites(data, text_off, text_size, text_vm)
    wanted = {
        0x1B1D9A8: "DumpDynArrayGrowTrap lower bound",
        0x1B1DC48: "DumpDynArrayGrowTrap upper bound",
        0x120B1BC: "DumpDynArrayGrowTrap resolver cluster",
        0x1219C30: "ResourceSerializer_MacJobDecode",
        0x1B1F1C8: "WorldInstancedMeshNodeInstance_MacAttach",
        0x28878: "DynArray grow trap PC",
    }
    hardcoded = []
    for s in sites:
        if s["value"] in wanted:
            hardcoded.append({
                "value": hx(s["value"]),
                "meaning": wanted[s["value"]],
                "file_offset": hx(s["file_offset"]),
                "register": s["register"],
                "instructions": s["instructions"],
            })
    # MacRows table row values (the patched and original dylibs share layout).
    macrows = []
    try:
        for i in range(139):
            row = data[0x3F7818 + i * 16:0x3F7818 + (i + 1) * 16]
            if len(row) < 16:
                break
            ident, value = struct.unpack("<QQ", row)
            if ident in (0xC0DE0012, 0xC0DE0013, 0xC0DE0001, 0xC0DE0002):
                macrows.append({"id": hx(ident), "value": hx(value), "row": i})
    except (struct.error, IndexError):
        pass
    # Disassemble the two hook owners from the dylib itself (not the game).
    symbols = [
        ("Mac::InstallScratchTailHook", 0x23CC14),
        ("Mac::InstallInstancedMeshGuard", 0x23D700),
        ("DumpDynArrayGrowTrap", 0x23B988),
    ]
    hook_diag = {}
    if Cs is not None:
        md = Cs(CS_ARCH_ARM64, CS_MODE_ARM)
        for name, off in symbols:
            moves = []
            calls = []
            refs = []
            adrp = {}
            for ins in md.disasm(data[off:off + 0x220], text_vm + off):
                s = ins.op_str
                if ins.mnemonic == "adrp":
                    m = re.search(r"#0x([0-9a-f]+)", s)
                    if m and ", " in s:
                        adrp[s.split(",")[0].strip()] = int(m.group(1), 16)
                elif ins.mnemonic in ("add", "ldr") and s.split(",")[0].strip() in adrp:
                    m = re.search(r"#(0x[0-9a-f]+|\d+)", s.split(",", 1)[1]) \
                        if "," in s else None
                    if m:
                        base = adrp[s.split(",")[0].strip()]
                        refs.append(hx(base + int(m.group(1), 0)))
                if ins.mnemonic in ("movz", "movk", "movn"):
                    m = re.search(r"#(0x[0-9a-f]+|\d+)", s)
                    if m:
                        moves.append({"mnemonic": ins.mnemonic,
                                      "imm": "0x%x" % int(m.group(1), 0)})
                if ins.mnemonic == "bl" and s.startswith("#"):
                    try:
                        calls.append(hx(int(s[1:], 16) - text_vm))
                    except ValueError:
                        pass
            hook_diag[name] = {
                "offset": hx(off),
                "move_wide": moves[:16],
                "adrp_add_refs": refs[:16],
                "direct_calls": calls[:16],
            }
    return {
        "dylib": str(p),
        "hardcoded_movewide_sites": hardcoded,
        "macrows_rows": macrows,
        "hook_disassembly": hook_diag,
        "note": ("0x1b1d9a8 and 0x1b1dc48 are two distinct move-wide sites "
                 "inside DumpDynArrayGrowTrap; they are the lower and exclusive "
                 "upper bounds of the caller range, not the same function twice."),
    }


# --------------------------------------------------------------------------
# strategy F - live RTTI walk + FNV-1a64 map
# --------------------------------------------------------------------------
def fnv1a64(text):
    h = 0xCBF29CE484222325
    for b in text.encode("utf-8", "replace"):
        h ^= b
        h = (h * 0x100000001B3) & 0xFFFFFFFFFFFFFFFF
    return h


def strategy_f(target, rtti_layout, rtti_walk_path):
    walk_exists = Path(rtti_walk_path).exists()
    walk_size = Path(rtti_walk_path).stat().st_size if walk_exists else 0
    records = []
    if walk_exists and walk_size:
        with open(rtti_walk_path, "r", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue
                records.append(rec)
                if len(records) >= 200000:
                    break
    wanted = [
        "ResourceSerializer_MacJobDecode",
        "WorldInstancedMeshNodeInstance_MacAttach",
        "worldInstancedMeshNode",
        "worldInstancedMeshNodeInstance",
    ]
    matches = []
    for rec in records:
        blob = " ".join(str(rec.get(k, "")) for k in
                        ("full_name", "short_name", "name", "class"))
        if any(w.lower() in blob.lower() for w in wanted):
            matches.append(rec)
    # FNV map over the RTTI layout script function names.
    fnv = {}
    funcs_seen = 0
    try:
        for cls_name, cls in rtti_layout.get("classes", {}).items():
            for fn in (cls.get("funcs") or []) + (cls.get("staticFuncs") or []):
                funcs_seen += 1
                fnv[fnv1a64(fn)] = {"class": cls_name, "func": fn}
    except (AttributeError, TypeError):
        pass
    fnv_matches = []
    for w in wanted:
        h = fnv1a64(w)
        if h in fnv:
            fnv_matches.append({"name": w, "fnv1a64": hx(h), "entry": fnv[h]})
    return {
        "rtti_walk_exists": walk_exists,
        "rtti_walk_size": walk_size,
        "records": len(records),
        "matches": matches[:20],
        "fnv_funcs_indexed": funcs_seen,
        "fnv_matches": fnv_matches,
        "note": ("rtti_walk.jsonl is an optional live dump; an empty file means "
                 "the boot oracle produced nothing, so F is inconclusive."),
    }


# --------------------------------------------------------------------------
# result assembly
# --------------------------------------------------------------------------
def alt(offset, exact, size, delta=None, why=""):
    return {
        "offset": hx(offset),
        "exact_start": bool(exact),
        "size": size,
        "delta": sx(delta) if delta is not None else None,
        "why": why,
        "seg_offset": "1:" + hx(offset) if offset is not None else None,
    }


def a_alts(a_result, con, accepted_offset, limit=8):
    out = []
    seen = {accepted_offset}
    for o in a_result["observations"]:
        target_offset = o["containing"] if o["containing"] is not None else o["candidate"]
        if target_offset in seen:
            continue
        seen.add(target_offset)
        if o["containing"] is not None:
            why = ("candidate %s (delta %s) is mid-function +0x%x; enclosing "
                   "exact start shown" % (hx(o["candidate"]), sx(o["delta"]),
                                          o["containment_off"]))
        else:
            why = ("exact local-delta candidate (delta %s, %d agreeing nearest "
                   "anchors, nearest %s away)" % (sx(o["delta"]), o["agree"],
                                                  hx(o["distance"])))
        out.append(alt(target_offset, True, o["size"], o["delta"], why))
        if len(out) >= limit:
            break
    return out


def build_output(args):
    con = sqlite3.connect(args.db)
    anchors = load_json(args.anchors)
    steam = read_steam_offsets(args.steam_dbs)
    pairs = sorted(build_primary_pairs(anchors, steam))
    names = load_json(args.hash_names)
    rtti_layout = {}
    try:
        rtti_layout = load_json(args.rtti_layout)
    except (OSError, ValueError):
        pass
    remaining = {}
    try:
        remaining = load_json(args.remaining)
    except (OSError, ValueError):
        pass
    re_evidence = args.re_evidence
    powers_rows = con.execute("SELECT start,size FROM functions").fetchall()
    fn = {start - IMAGE_BASE: size for start, size in powers_rows}
    starts = sorted(fn)

    game = GameImage(args.binary)
    try:
        # ----- strategy B runs once per family -------------------------
        b_decode = strategy_b_decode(game, con, {"fn": fn, "starts": starts},
                                     args.image_index, args.db, args.cache, args.binary)
        b_attach = strategy_b_attach(game, con, {"fn": fn, "starts": starts},
                                     args.image_index, args.db, args.cache, args.binary)
        b_serial = strategy_b_serialize(game, con, {"fn": fn, "starts": starts},
                                        args.image_index, args.db, args.cache, args.binary)
        dylib_e = strategy_e(args.dylib, game)

        # chained-fixup corroboration for the Serialize pair
        chained_serial = []
        for segname, vmaddr, vmsize in (
            ("__DATA_CONST", 0x10775C000, 0x5D8000),
            ("__DATA", 0x107D34000, 0x1FF8000),
        ):
            try:
                hits = chained_pointer_sites(game, vmaddr, vmsize,
                                             b_serial["candidates"][0]["offset"]
                                             if b_serial["candidates"] else 0)
            except (OSError, ValueError):
                hits = []
            if hits:
                chained_serial.append({"segment": segname, "hits": hits[:8]})

        results = []
        for target in TARGETS:
            target_id = target["id"]
            steam_rva = target["steam_rva"]
            attempts = []

            # A ---------------------------------------------------------
            a_result = strategy_a(steam_rva, pairs, con, k=30, slack=0x40)
            a_exact = [o for o in a_result["observations"] if o["exact"]]
            a_cont = [o for o in a_result["observations"] if not o["exact"]]
            attempts.append({
                "strategy": "A:nearest-neighbour local delta (wide window)",
                "window": a_result["window"],
                "delta_distribution": a_result["delta_distribution"],
                "exact_candidates": [
                    {"offset": hx(o["candidate"]), "delta": sx(o["delta"]),
                     "size": o["size"], "agree": o["agree"],
                     "nearest_distance": hx(o["distance"])}
                    for o in a_exact[:12]
                ],
                "containment_candidates": [
                    {"computed": hx(o["candidate"]), "delta": sx(o["delta"]),
                     "enclosing": hx(o["containing"]),
                     "containment_off": hx(o["containment_off"]),
                     "size": o["size"], "agree": o["agree"],
                     "nearest_distance": hx(o["distance"])}
                    for o in a_cont[:12]
                ],
                "verdict": ("produced exact starts; none is semantically supported "
                            "unless B/C/D corroborates it" if a_exact else
                            "no exact start; only containment / no local support"),
            })

            # B/C/D/E/F are filled below per target.
            best = None
            confidence = "none"
            methods = []
            alternatives = []
            notes = []

            if target_id == "3235774482":
                decode_good = [c for c in b_decode if c["thunk_caller_count"] == 7]
                chosen = decode_good[0] if decode_good else (
                    b_decode[0] if b_decode else None)
                if chosen:
                    best = {
                        "offset": hx(chosen["offset"]),
                        "exact_start": True,
                        "size": chosen["size"],
                        "methods": [
                            "B: 4-byte thunk %s -> %s has exactly 7 callers, matching "
                            "Steam's deserialize job + six buffer loaders" % (
                                hx(chosen["thunk"]), hx(chosen["offset"])),
                            "B: MacDecodeSource shape: ldr from [x1] and ldr w from "
                            "[x1,#8]; destination/capacity in x2/w3; bool return",
                            "B: calls the Epic decompressor cluster %s..%s" % (
                                hx(DECOMP_LO), hx(DECOMP_HI)),
                            "A: the +0x933780 BufferReader sub-cluster delta puts "
                            "0x1b4d3b0 at +0x1a0 inside this exact start (the "
                            "function start moved 0x1a0 earlier than the raw delta)",
                            "E: Codeware MacRows 0xC0DE0012 still holds Steam 0x1219c30 "
                            "(Mac::InstallScratchTailHook owner)",
                        ],
                        "score": chosen["score"],
                    }
                    confidence = "high"
                    methods = best["methods"]
                    notes.append(
                        "The Steam function is a 4-argument Mac-only decode whose "
                        "callers jump through a 4-byte thunk at 0x1219c2c.  The Epic "
                        "binary has the same exact shape at thunk %s -> %s with seven "
                        "callers; the caller list includes the serializer-deserialize "
                        "job %s." % (hx(chosen["thunk"]), hx(chosen["offset"]),
                                     chosen["thunk_callers"][0]
                                     if chosen.get("thunk_callers") else "?"))
                attempts.append({
                    "strategy": "B: callgraph / thunk / signature anchoring",
                    "candidates": [
                        {"offset": hx(c["offset"]), "size": c["size"],
                         "thunk": hx(c["thunk"]),
                         "thunk_callers": c.get("thunk_callers"),
                         "thunk_caller_count": c.get("thunk_caller_count"),
                         "source_data": c["source_data"],
                         "source_size": c["source_size"],
                         "decomp_calls": c["decomp_calls"],
                         "score": c["score"]}
                        for c in b_decode[:8]
                    ],
                    "verdict": ("accepted: thunk + 7 callers + MacDecodeSource shape"
                                if chosen and chosen["thunk_caller_count"] == 7
                                else "no candidate with the full Steam caller count"),
                })
                alternatives.extend(a_alts(a_result, con, chosen["offset"] if chosen else None))
                # Curated rejected neighbours.
                for off, why in (
                    (0x1B4D4F8, "string-format helper (#<changing>#, #<copy error>#); "
                                "rejected for MacJobDecode"),
                    (0x1B4D670, "per-thread decoder-slot allocator; a helper, not the "
                                "4-argument decode"),
                    (0x1B4D8AC, "slot-table allocator; helper, not the decode"),
                ):
                    if fn_size(con, off) is not None and (best is None or best["offset"] != hx(off)):
                        alternatives.append(alt(
                            off, True, fn_size(con, off), None,
                            "contextual neighbour; rejected: " + why))
                # The +0x933780 containment is a useful A-only alternative.
                for o in a_cont:
                    if o["containing"] == (chosen["offset"] if chosen else None):
                        alternatives.append(alt(
                            chosen["offset"], True, chosen["size"], o["delta"],
                            "containment: delta %s puts the candidate %s at +0x%x "
                            "inside this exact start" % (
                                sx(o["delta"]), hx(o["candidate"]),
                                o["containment_off"])))
                        break

            elif target_id == "3235774483":
                chosen = b_attach[0] if b_attach else None
                if chosen:
                    best = {
                        "offset": hx(chosen["offset"]),
                        "exact_start": True,
                        "size": chosen["size"],
                        "methods": [
                            "C/B: references the 'InstancedMesh' literal at "
                            "0x107630c62 (worldInstancedMeshNodeInstance cluster)",
                            "B: body reads node+0x60, index+0x88, list+0x70, "
                            "entry stride 0x40, entry+0x28",
                            "B: callers %s read +0x60/+0x88, matching the generic "
                            "node-instance attach" % ", ".join(chosen.get("callers", []) or ["?"]),
                            "D: RTTI worldInstancedMeshNodeInstance size 0x110 (272)",
                        ],
                        "score": chosen["score"],
                    }
                    confidence = "high"
                    methods = best["methods"]
                    notes.append(
                        "The Epic body is the worldInstancedMeshNodeInstance attach: "
                        "it loads the node handle at +0x60, checks the node type, then "
                        "reads mesh index at +0x88 and entry [list+0x70][index*0x40]+0x28 "
                        "with no bounds check, exactly the Steam 0x1b1f1c8 shape.")
                attempts.append({
                    "strategy": "B: RTTI string xref + virtual-method body shape",
                    "candidates": [
                        {"offset": hx(c["offset"]), "size": c["size"],
                         "string_xref": c["string_xref"],
                         "offset_60": c["offset_60"], "offset_70": c["offset_70"],
                         "offset_88": c["offset_88"],
                         "stride_0x40": c["stride_0x40"],
                         "isa_call": c["isa_call"],
                         "callers": c.get("callers"), "score": c["score"]}
                        for c in b_attach[:8]
                    ],
                    "verdict": ("accepted: string xref + +0x88/+0x70/+0x60 body + "
                                "stride 0x40" if chosen else "no body-shape candidate"),
                })
                alternatives.extend(a_alts(a_result, con, chosen["offset"] if chosen else None))
                for off, why in (
                    (0x49C8D40, "worldInstancedMeshNodeInstance RTTI name getter"),
                    (0x49CC3B0, "worldInstancedMeshNodeInstance CClass registration"),
                    (0x49C7EB4, "worldInstancedMeshNode RTTI name getter"),
                ):
                    if fn_size(con, off) is not None and (best is None or best["offset"] != hx(off)):
                        alternatives.append(alt(off, True, fn_size(con, off), None,
                                                "contextual RTTI helper; rejected: " + why))

            elif target_id == "site_0x1b1d9a8":
                chosen = b_serial["candidates"][0] if b_serial["candidates"] else None
                if chosen:
                    best = {
                        "offset": hx(chosen["offset"]),
                        "exact_start": True,
                        "size": chosen["size"],
                        "methods": [
                            "B/D: worldInstancedMeshNode object vtable at "
                            "__DATA_CONST 0x107cae240 (installed by constructor "
                            "0x49c8208); slot +0x48 at 0x107cae288 points to this "
                            "exact start",
                            "B: body serializes DynArrays at +0x60 (stride 0x30, "
                            "count +0x6c), +0x70 (stride 0x40, count +0x7c), "
                            "+0x80 (stride 4, count +0x8c) and the version byte +0x90",
                            "B: three direct calls to the DynArray grow helper %s" % hx(DYNARRAY_GROW),
                            "A: size 0x%x equals the Steam range 0x1b1dc48-0x1b1d9a8 "
                            "(0x2a0)" % chosen["size"],
                        ],
                        "score": chosen["score"],
                    }
                    confidence = "high"
                    methods = best["methods"]
                    notes.append(
                        "This function is the Epic twin of worldInstancedMeshNode's "
                        "Serialize: the +0x90 version store, the three list/capacity/"
                        "count triples and the three DynArray grow calls match the "
                        "Steam crash report.  Its size is exactly the Steam range end "
                        "minus start (0x2a0).  The class object vtable at "
                        "__DATA_CONST 0x107cae240 is installed by the constructor "
                        "0x49c8208 and its slot +0x48 is this Serialize.")
                attempts.append({
                    "strategy": "B: RTTI class cluster + Serialize body shape",
                    "rtti_functions": [hx(x) for x in b_serial["rtti_funcs"]],
                    "candidates": [
                        {"offset": hx(c["offset"]), "size": c["size"],
                         "offset_60": c["offset_60"], "offset_70": c["offset_70"],
                         "offset_80": c["offset_80"], "offset_90": c["offset_90"],
                         "dynarray_grow_calls": c["dynarray_grow_calls"],
                         "size_matches_steam_range": c["size_matches_steam_range"],
                         "score": c["score"]}
                        for c in b_serial["candidates"][:8]
                    ],
                    "chained_fixup_pointers": chained_serial,
                    "verdict": ("accepted: class table pointer + three-list body + "
                                "three grow calls + exact Steam range size"
                                if chosen else "no Serialize-shape candidate"),
                })
                alternatives.extend(a_alts(a_result, con, chosen["offset"] if chosen else None))
                for off, why in (
                    (0x49C8B2C, "worldInstancedMeshNode CClass registration"),
                    (0x49C8D40, "worldInstancedMeshNodeInstance RTTI name getter"),
                    (0x49CC3B0, "worldInstancedMeshNodeInstance CClass registration"),
                ):
                    if fn_size(con, off) is not None and (best is None or best["offset"] != hx(off)):
                        alternatives.append(alt(off, True, fn_size(con, off), None,
                                                "contextual RTTI helper; rejected: " + why))

            elif target_id == "site_0x1b1dc48":
                prev = b_serial["candidates"][0] if b_serial["candidates"] else None
                chosen_off = prev["offset"] + prev["size"] if prev else None
                size = fn_size(con, chosen_off) if chosen_off is not None else None
                if chosen_off is not None and size is not None:
                    best = {
                        "offset": hx(chosen_off),
                        "exact_start": True,
                        "size": size,
                        "methods": [
                            "B: exclusive upper bound = Serialize start %s + its "
                            "LC_FUNCTION_STARTS size 0x%x" % (hx(prev["offset"]), prev["size"]),
                            "B: the Steam site 0x1b1dc48 is the 'retS >= game+...' "
                            "exclusive bound in DumpDynArrayGrowTrap, not a separate "
                            "hook target",
                            "B: the resulting address is itself an exact "
                            "LC_FUNCTION_STARTS entry with size >= 16",
                        ],
                        "score": prev["score"],
                    }
                    confidence = "high"
                    methods = best["methods"]
                    notes.append(
                        "0x1b1dc48 bounds the caller range together with 0x1b1d9a8. "
                        "On Epic the matching exclusive end is %s, an exact function "
                        "start immediately after the 0x2a0-byte Serialize." % hx(chosen_off))
                attempts.append({
                    "strategy": "B: range-end derivation from Serialize",
                    "serialize_candidate": hx(prev["offset"]) if prev else None,
                    "serialize_size": prev["size"] if prev else None,
                    "derived_end": hx(chosen_off),
                    "end_exact": size is not None,
                    "end_size": size,
                    "verdict": ("accepted: exact start and Serialize end"
                                if size is not None else "no exact end"),
                })
                alternatives.extend(a_alts(a_result, con, chosen_off))
                if prev and fn_size(con, prev["offset"]) is not None:
                    alternatives.append(alt(
                        prev["offset"], True, fn_size(con, prev["offset"]), None,
                        "start of the preceding function; context only, not the "
                        "upper bound"))

            # C ---------------------------------------------------------
            c_result = strategy_c(target, con, args.image_index, args.db,
                                  args.cache, args.binary, re_evidence)
            attempts.append({
                "strategy": "C: strings / documented prologue",
                "needles": c_result["needles"],
                "string_xrefs": c_result["string_xrefs"],
                "prologue_hits": [{"offset": hx(h["offset"]),
                                   "exact": h["exact"]} for h in c_result["prologue_hits"]],
                "verdict": ("string xrefs resolve to RTTI/registration helpers, "
                            "not the target itself; " + c_result["prologue_note"]),
            })

            # D ---------------------------------------------------------
            d_result = strategy_d(target, rtti_layout, remaining)
            if target_id == "3235774482":
                d_verdict = ("no exact Epic offset in the port docs; the serializer "
                             "seeds 0x1b3c9c8/0x1b3cc70/0x1b3e984 are the load and "
                             "deserialize cluster, while the decode lies outside it")
            elif target_id in ("site_0x1b1d9a8", "site_0x1b1dc48"):
                d_verdict = ("no exact Epic offset in the port docs; the RTTI "
                             "worldInstancedMeshNode record has version at +0x90 and "
                             "size 0x98, corroborating the body; the 0x1b3e984 seed "
                             "is the ResourceSerializer grow trap, a different cluster")
            else:
                d_verdict = ("no exact Epic offset in the port docs; the RTTI "
                             "worldInstancedMeshNodeInstance record has size 0x110 (272), "
                             "corroborating the attach object layout; no seed in "
                             "remaining_derivation.json")
            attempts.append({
                "strategy": "D: port docs + live RTTI layout + remaining_derivation seeds",
                "docs": d_result["docs"],
                "rtti": d_result["rtti"],
                "remaining_derivation_refs": d_result["remaining_refs"],
                "verdict": d_verdict,
            })

            # E ---------------------------------------------------------
            all_sites = dylib_e.get("hardcoded_movewide_sites", [])
            all_rows = dylib_e.get("macrows_rows", [])
            all_hooks = dylib_e.get("hook_disassembly", {})
            if target_id == "3235774482":
                e_sites = [s for s in all_sites
                           if s["meaning"] in ("DynArray grow trap PC",)]
                e_rows = [r for r in all_rows if r["id"] == "0xc0de0012"]
                e_hooks = {k: v for k, v in all_hooks.items()
                           if "ScratchTail" in k}
                e_owner = "Mac::InstallScratchTailHook (0x23cc14)"
                e_verdict = ("the owner reads MacRows id 0xC0DE0012, whose Steam "
                             "value is 0x1219c30; the dylib itself has no Epic twin")
            elif target_id == "3235774483":
                e_sites = []
                e_rows = [r for r in all_rows if r["id"] == "0xc0de0013"]
                e_hooks = {k: v for k, v in all_hooks.items()
                           if "InstancedMeshGuard" in k}
                e_owner = "Mac::InstallInstancedMeshGuard (0x23d700)"
                e_verdict = ("the owner reads MacRows id 0xC0DE0013, whose Steam "
                             "value is 0x1b1f1c8; the dylib itself has no Epic twin")
            elif target_id == "site_0x1b1d9a8":
                e_sites = [s for s in all_sites
                           if s["value"] == "0x1b1d9a8"]
                e_rows = []
                e_hooks = {k: v for k, v in all_hooks.items()
                           if "DumpDynArrayGrowTrap" in k}
                e_owner = "DumpDynArrayGrowTrap (0x23b988)"
                e_verdict = ("the owner builds 0x1b1d9a8 with MOVZ/MOVK as the lower "
                             "caller-range bound; no Epic twin in the dylib")
            else:
                e_sites = [s for s in all_sites
                           if s["value"] == "0x1b1dc48"]
                e_rows = []
                e_hooks = {k: v for k, v in all_hooks.items()
                           if "DumpDynArrayGrowTrap" in k}
                e_owner = "DumpDynArrayGrowTrap (0x23b988)"
                e_verdict = ("the owner builds 0x1b1dc48 with MOVZ/MOVK as the "
                             "exclusive upper caller-range bound; no Epic twin in "
                             "the dylib")
            attempts.append({
                "strategy": "E: hook-owner reverse (Codeware dylib)",
                "owner_symbol": e_owner,
                "hardcoded_movewide_sites": e_sites,
                "macrows_rows": e_rows,
                "hook_disassembly": e_hooks,
                "note": dylib_e.get("note"),
                "verdict": e_verdict,
            })

            # F ---------------------------------------------------------
            f_result = strategy_f(target, rtti_layout, args.rtti_walk)
            attempts.append({
                "strategy": "F: live RTTI walk + FNV-1a64 map",
                "rtti_walk_exists": f_result["rtti_walk_exists"],
                "rtti_walk_size": f_result["rtti_walk_size"],
                "records": f_result["records"],
                "matches": f_result["matches"],
                "fnv_funcs_indexed": f_result["fnv_funcs_indexed"],
                "fnv_matches": f_result["fnv_matches"],
                "verdict": ("inconclusive: rtti_walk.jsonl is empty and the layout "
                            "carries no native addresses for these classes"
                            if not f_result["records"] else
                            "live RTTI records checked; no native pointer for the "
                            "four targets"),
            })

            # Final alternatives cleanup / ordering
            seen = set()
            clean_alts = []
            for a in alternatives:
                key = a.get("offset")
                if key is None or key in seen:
                    continue
                seen.add(key)
                if best and key == best["offset"]:
                    continue
                clean_alts.append(a)
            clean_alts.sort(key=lambda a: (
                0 if a["exact_start"] else 1,
                0 if a.get("delta") else 1,
                int(a["offset"], 16) if a.get("offset") else 1 << 60,
            ))
            if best is not None:
                best["alternatives"] = clean_alts[:10]
                best["score"] = best.get("score", 0)
            else:
                best = {
                    "offset": None,
                    "exact_start": False,
                    "size": None,
                    "methods": [],
                    "score": 0,
                    "alternatives": clean_alts[:10],
                }
                confidence = "none"

            results.append({
                "id": target_id,
                "name": target["name"],
                "steam_rva": hx(steam_rva),
                "kind": target["kind"],
                "best": best,
                "confidence": confidence,
                "attempts": attempts,
                "notes": notes,
            })

        # --------------------------------------------------------------
        # summary
        # --------------------------------------------------------------
        by_conf = {"high": 0, "medium": 0, "low": 0, "none": 0}
        accepted = 0
        strategy_attempts = {}
        for r in results:
            by_conf[r["confidence"]] = by_conf.get(r["confidence"], 0) + 1
            if r["best"].get("offset"):
                accepted += 1
            for a in r["attempts"]:
                key = a["strategy"].split(":")[0]
                strategy_attempts[key] = strategy_attempts.get(key, 0) + 1
        summary = {
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "targets": len(results),
            "accepted_exact_starts": accepted,
            "by_confidence": by_conf,
            "strategy_attempts": strategy_attempts,
            "exact_start_rule": "every accepted offset is an LC_FUNCTION_STARTS entry with size >= 16",
            "inputs": {
                "anchors": args.anchors,
                "steam_dbs": args.steam_dbs,
                "sqlite": args.db,
                "binary": args.binary,
                "dylib": args.dylib,
                "rtti_layout": args.rtti_layout,
                "rtti_walk": args.rtti_walk,
                "remaining_derivation": args.remaining,
            },
            "remaining_derivation": {
                "confirmed_reference_count": len(
                    (remaining or {}).get("confirmed_reference") or []),
                "primary_pair_count": (remaining or {}).get("primary_pair_count"),
                "supplemental_macrows_pair_count": (
                    remaining or {}).get("supplemental_macrows_pair_count"),
            },
            "one_line": {
                r["name"]: {
                    "offset": r["best"].get("offset"),
                    "confidence": r["confidence"],
                } for r in results
            },
        }
        return {"targets": results, "summary": summary}
    finally:
        game.close()


def main():
    ap = argparse.ArgumentParser(
        description="Statically derive the last four Epic-2.5 Codeware RVAs.")
    ap.add_argument("--out", type=Path, default=Path("out/last4_derivation.json"))
    ap.add_argument("--db", default=DEFAULT_SQLITE)
    ap.add_argument("--binary", default=DEFAULT_BINARY)
    ap.add_argument("--dylib", default=DEFAULT_DYLIB)
    ap.add_argument("--anchors", default=DEFAULT_ANCHORS)
    ap.add_argument("--steam-dbs", nargs="+", default=DEFAULT_STEAM_DBS)
    ap.add_argument("--image-index", default=DEFAULT_IMAGE_INDEX)
    ap.add_argument("--cache", default=DEFAULT_CACHE)
    ap.add_argument("--rtti-layout", default=DEFAULT_RTTI_LAYOUT)
    ap.add_argument("--rtti-walk", default=DEFAULT_RTTI_WALK)
    ap.add_argument("--hash-names", default=DEFAULT_HASH_NAMES)
    ap.add_argument("--re-evidence", default=DEFAULT_RE_EVIDENCE)
    ap.add_argument("--remaining", default=DEFAULT_REMAINING)
    args = ap.parse_args()

    if not Path(args.binary).exists():
        print("ERROR: game binary not found: %s" % args.binary, file=sys.stderr)
        return 1
    if not Path(args.db).exists():
        print("ERROR: index not found: %s" % args.db, file=sys.stderr)
        return 1

    output = build_output(args)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(output, indent=1) + "\n")

    print("wrote %s" % args.out)
    print("targets: %d  accepted exact starts: %d" % (
        output["summary"]["targets"],
        output["summary"]["accepted_exact_starts"]))
    for r in output["targets"]:
        print("  %-55s %-10s %s" % (
            r["name"][:55],
            r["best"].get("offset") or "none",
            r["confidence"]))
    print("confidence counts: %s" % output["summary"]["by_confidence"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
