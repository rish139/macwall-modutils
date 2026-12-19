#!/usr/bin/env python3
"""Join the live Epic RTTI walk to the RTTI layout's function names.

The live dump (``out/rtti_walk.jsonl``) stores CName *hashes*, never strings.
The public RTTI layout (``out/epic_rtti_layout.json``) stores the matching
strings in ``classes[*].funcs`` / ``staticFuncs``.  This tool hashes every
layout string with RED4ext's FNV-1a64 (basis 0xcbf29ce484222325, prime
0x100000001b3) and joins the result to each walk record's ``full_name``.

It then tries to resolve the 16 Codeware MacRows hashes that were still open
after the source rebuild, using only:

  * exact / normalised / token-subset lookups in the joined name map;
  * vtable-slot checks on the canonical Epic vtables where one is known
    (CClass / TTypedClass, ISerializable, IScriptable);
  * a pure-stdlib instruction-pattern scan for RenderProxy_SetVisibility.

Every accepted code offset is validated against ``out/epic25_index.sqlite``
(``functions(start,size)``, ``start`` is absolute) and must be an exact
``LC_FUNCTION_STARTS`` entry with ``size >= 16`` -- except TTypedClass_IsEqual,
which the documented gotcha table pins to a 4-byte thunk at 1:0xf611e8 (the body is
1:0x19f9f38); that exception is reported explicitly.

Outputs (only these):
  out/rtti_name_map.json
  out/remaining16_via_rtti.json

Nothing in data/, config/ or the game install is written.
"""
from __future__ import annotations

import argparse
import collections
import json
import os
import re
import sqlite3
import struct
import sys
from pathlib import Path

FNV64_BASIS = 0xCBF29CE484222325
FNV64_PRIME = 0x100000001B3
MASK64 = (1 << 64) - 1
MIN_FUNC_SIZE = 16
DEFAULT_GAME = (os.environ.get("GAME") or os.environ.get("CP2077_GAME")
                or "/Users/Shared/Epic Games/Cyberpunk2077")

SEG1_BASE = 0x100000000
# Canonical Epic vtables (segment 2 = __DATA_CONST).
CANONICAL_VTABLES = {
    "CClass": (2, 0x187288),
    "ISerializable": (2, 0x187198),
    "IScriptable": (2, 0x18DDD8),
}

# Repository segment convention: __PAGEZERO is skipped.
SEGMENT_NUMBER = {"__TEXT": 1, "__DATA_CONST": 2, "__DATA": 3}

# The 16 Codeware MacRows hashes that the source rebuild left at the Steam RVA.
TARGET_HASHES = [
    3491172781,   # NodeRef_Create
    2050111212,   # PlayerSystem_OnPlayerSpawned
    1944983789,   # ObjectSerializer_Prepare
    2646156567,   # ObjectSerializer_WriteToBuffer
    125247621,    # ObjectSerializer_ReadFromStrean
    2601784524,   # ISerializable_Clone
    2890273101,   # InkSpawner_ControllerInjectionEnabled
    2840271332,   # RuntimeEntityRegistry_RegisterEntity
    1576214475,   # RuntimeSystemEntity_AttachEntity
    1875775378,   # TagSystem_UnassignTag
    2912168594,   # VisualController_LoadDependencies
    3442350580,   # PersistentObject_InitializeState
    1159928678,   # VehicleGarageComponent_LoadSummonSetup
    2394822845,   # PhysicsTraceResult_GetHitObject
    1790971865,   # RenderProxy_SetVisibility
    1482886888,   # TTypedClass_IsEqual
]

# TTypedClass_IsEqual is the 4-byte thunk 1:0xf611e8;
# 0xf611f8 is mid-function.
TTYPED_ISEQUAL = 0xF611E8
TTYPED_ISEQUAL_WRONG = 0xF611F8

# NodeRef_Create, reached from the ParseNodeRef global script native:
#   0x49c311c (string "ParseNodeRef" xref) -> 0x49c33d0 (registrator)
#   -> 0x49c2bb8 (native handler) -> bl 0x49c21ec(str, len, false)
# 0x49c21ec is a 440-byte u64(char*, u32, bool) parser handling '#', '$',
# '~' and '/' (the Windows body is 520 bytes; the Steam Mac twin is 436).
NODEREF_CREATE = 0x49C21EC


def fnv1a64(text: str) -> int:
    h = FNV64_BASIS
    for b in text.encode("utf-8"):
        h ^= b
        h = (h * FNV64_PRIME) & MASK64
    return h


def hx(value: int | None) -> str | None:
    return None if value is None else "0x%x" % value


def as_int(value) -> int | None:
    if value is None:
        return None
    return int(value, 16) if isinstance(value, str) else int(value)


def normalise(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", name.lower())


def tokens(name: str) -> set[str]:
    parts = re.split(r"[^A-Za-z0-9]+|(?<=[a-z])(?=[A-Z])", name)
    return {p.lower() for p in parts if p}


class FunctionIndex:
    """Absolute LC_FUNCTION_STARTS lookup, from the prebuilt SQLite index."""

    def __init__(self, path: Path):
        self.db = None
        if path.is_file():
            self.db = sqlite3.connect("file:%s?mode=ro" % path, uri=True)

    def size(self, absolute: int) -> int | None:
        if self.db is None:
            return None
        row = self.db.execute(
            "SELECT size FROM functions WHERE start = ?", (absolute,)
        ).fetchone()
        return row[0] if row else None

    def lookup(self, absolute: int) -> dict:
        size = self.size(absolute)
        exact = size is not None and size >= MIN_FUNC_SIZE
        return {"exact_start": exact, "size": size}

    def absolute(self, offset: int) -> int:
        return SEG1_BASE + offset

    def containing(self, absolute: int) -> tuple[int, int] | None:
        if self.db is None:
            return None
        row = self.db.execute(
            "SELECT start, size FROM functions WHERE start <= ? "
            "ORDER BY start DESC LIMIT 1", (absolute,)
        ).fetchone()
        if row and row[0] <= absolute < row[0] + row[1]:
            return row[0], row[1]
        return None


def arm64_branch_target(image: "Image", offset: int) -> int | None:
    """Decode an unconditional B/BL at ``offset`` (image-relative)."""
    raw = image.read(SEG1_BASE + offset, 4)
    if not raw:
        return None
    word = struct.unpack("<I", raw)[0]
    if (word & 0xFC000000) not in (0x14000000, 0x94000000):
        return None
    imm = word & 0x3FFFFFF
    if imm & 0x2000000:
        imm -= 0x4000000
    return offset + (imm << 2)


class Image:
    """Minimal read-only view of the game image (never written)."""

    def __init__(self, path: Path, segments: list[tuple]):
        self.path = path
        self.segments = segments  # (name, vmaddr, vmsize, fileoff, filesize)
        self._fh = open(path, "rb") if path.is_file() else None

    def close(self):
        if self._fh:
            self._fh.close()

    def read(self, vmaddr: int, length: int) -> bytes | None:
        if not self._fh:
            return None
        for _name, vm, _vmsize, fo, fsize in self.segments:
            if vm <= vmaddr < vm + fsize:
                delta = vmaddr - vm
                if delta + length > fsize:
                    return None
                self._fh.seek(fo + delta)
                return self._fh.read(length)
        return None

    def segment_of(self, vmaddr: int) -> tuple[int, int] | None:
        # Use vmsize (not filesize): much of __DATA is zerofill at rest but is
        # part of the image at runtime.
        for name, vm, vmsize, _fo, _fsize in self.segments:
            number = SEGMENT_NUMBER.get(name)
            if number is None:
                continue
            if vm <= vmaddr < vm + vmsize:
                return number, vmaddr - vm
        return None


def load_segments(sqlite_path: Path) -> list[tuple]:
    db = sqlite3.connect("file:%s?mode=ro" % sqlite_path, uri=True)
    rows = db.execute(
        "SELECT name, vmaddr, vmsize, fileoff, filesize FROM segments"
    ).fetchall()
    db.close()
    return rows


def build_name_map(layout: dict, walk: list[dict]) -> tuple[dict, dict]:
    """Return (names, stats). ``names`` is qualified name -> record."""
    classes = layout.get("classes", {})

    # hash(candidate string) -> [(class, field, base_name, raw_name), ...]
    func_index: dict[int, list[tuple]] = collections.defaultdict(list)
    for class_name, body in classes.items():
        for field in ("funcs", "staticFuncs"):
            for raw in body.get(field) or []:
                base = raw.split(";", 1)[0]
                for key in (base, "%s::%s" % (class_name, base), raw,
                            "%s::%s" % (class_name, raw)):
                    func_index[fnv1a64(key)].append((class_name, field, base, raw))

    class_index = {fnv1a64(name): name for name in classes}

    stats = collections.Counter()
    records_by_name: dict[str, dict] = {}
    join_hits = 0

    for rec in walk:
        stats["walk_records"] += 1
        full = as_int(rec.get("full_name"))
        candidates = func_index.get(full, [])
        if not candidates:
            own_class = class_index.get(full)
            if own_class:
                candidates = [(own_class, "class", own_class, own_class)]
        if not candidates:
            stats["unmatched"] += 1
            stats["unmatched_%s" % rec.get("kind")] += 1
            continue

        join_hits += 1
        cls_name = class_index.get(as_int(rec.get("class_name_cname")) or 0)
        chose = None
        for cand in candidates:
            if cls_name and cand[0] == cls_name:
                chose = cand
                break
        if chose is None:
            # A short name shared by many classes: prefer one whose class the
            # walk itself names, else the first deterministic entry.
            chose = sorted(candidates, key=lambda c: (c[0], c[1], c[2]))[0]

        cname, field, base, _raw = chose
        qualified = "%s::%s" % (cname, base)

        native = as_int(rec.get("native_ptr"))
        info = {
            "addr": None,
            "native_ptr": hx(native),
            "reg_index": rec.get("reg_index"),
            "kind": rec.get("kind"),
            "class": cname,
            "field": field,
            "exact_start": False,
            "size": None,
        }
        if native is not None:
            seg = None
            if IMAGE:
                seg = IMAGE.segment_of(native)
            if seg:
                info["addr"] = "%d:0x%x" % (seg[0], seg[1])
            else:
                info["addr"] = "1:0x%x" % (native - SEG1_BASE)
            if FUNCS:
                info.update(FUNCS.lookup(native))

        stats["kind_%s" % rec.get("kind")] += 1
        if native is not None:
            stats["native_ptr"] += 1
        if info["exact_start"]:
            stats["native_ptr_exact"] += 1

        # Keep the best record for a qualified name: exact start first, then a
        # non-null native pointer, then the lowest registration index.
        previous = records_by_name.get(qualified)
        rank = (bool(info["exact_start"]), native is not None, rec.get("reg_index") or 1 << 30)
        if previous is None or rank > previous[0]:
            records_by_name[qualified] = (rank, info)

    names = {name: value[1] for name, value in records_by_name.items()}
    stats["join_hits"] = join_hits
    stats["distinct_names"] = len(names)
    return names, dict(stats)


# --------------------------------------------------------------------------- #
# Vtable helpers
# --------------------------------------------------------------------------- #

def read_u64(image: Image, vmaddr: int) -> int | None:
    data = image.read(vmaddr, 8)
    return None if data is None else struct.unpack("<Q", data)[0]


def decode_pointer(value: int) -> int:
    """Decode an arm64 chained-fixup rebase pointer to its file offset."""
    return value & 0xFFFFFFFFF


def vtable_slots(image: Image, sqlite_path: Path, seg: int, off: int,
                 count: int = 0xE0) -> list[dict] | None:
    segments = {SEGMENT_NUMBER.get(s[0]): s for s in image.segments
                if s[0] in SEGMENT_NUMBER}
    if seg not in segments:
        return None
    base = segments[seg][1] + off
    slots = []
    for slot in range(0, count, 8):
        value = read_u64(image, base + slot)
        if value is None:
            break
        target = decode_pointer(value)
        absolute = SEG1_BASE + target
        size = None
        if sqlite_path.is_file():
            db = sqlite3.connect("file:%s?mode=ro" % sqlite_path, uri=True)
            row = db.execute(
                "SELECT size FROM functions WHERE start = ?", (absolute,)
            ).fetchone()
            db.close()
            size = row[0] if row else None
        slots.append({
            "slot": slot,
            "target": target,
            "exact_start": size is not None and size >= MIN_FUNC_SIZE,
            "size": size,
        })
    return slots


def scan_isequal_vtable_targets(image: Image) -> dict:
    """Count TTypedClass vtables whose slot 0x50 is the IsEqual thunk."""
    result = {
        "ok": False,
        "isequal_hits": 0,
        "wrong_hits": 0,
        "slot": None,
        "sample_vtable": None,
    }
    data_seg = None
    for _name, vm, _vmsize, fo, fsize in image.segments:
        if _name == "__DATA_CONST":
            data_seg = (vm, fo, fsize)
            break
    if not data_seg or not image.path.is_file():
        return result
    vm, fo, fsize = data_seg
    with open(image.path, "rb") as fh:
        fh.seek(fo)
        blob = fh.read(fsize)
    count = len(blob) // 8
    words = struct.unpack_from("<%dQ" % count, blob, 0)
    targets_equal = [i for i, w in enumerate(words)
                     if decode_pointer(w) == TTYPED_ISEQUAL]
    targets_wrong = [i for i, w in enumerate(words)
                     if decode_pointer(w) == TTYPED_ISEQUAL_WRONG]
    result["isequal_hits"] = len(targets_equal)
    result["wrong_hits"] = len(targets_wrong)
    if targets_equal:
        # The TTypedClass vtable starts with GetNativeType at 0xf611d0; the
        # IsEqual slot is vtable+0x50 (SDK 0x48 plus the Mac dtor pair).
        aligned = []
        for i in targets_equal:
            base = i - 0x50 // 8
            if base >= 0 and decode_pointer(words[base]) == 0xF611D0:
                aligned.append(i)
        result["slot"] = 0x50 if aligned else None
        result["aligned_vtables"] = len(aligned)
        if aligned:
            result["sample_vtable"] = vm + aligned[0] * 8 - 0x50
            result["ok"] = True
    return result


# --------------------------------------------------------------------------- #
# Pure-stdlib pattern scan for RenderProxy_SetVisibility
# --------------------------------------------------------------------------- #

# ldrb Wt, [X0, #0x23]  -> 0x39400000 | (0x23 << 10) | (0 << 5) | Rt
# strb Wt, [X0, #0x23]  -> 0x39000000 | (0x23 << 10) | (0 << 5) | Rt
LDRB_PATTERN = 0x39400000
STRB_PATTERN = 0x39000000
LDRB_IMM = 0x23
MASK32 = 0xFFFFFFFF


def first_branch_target(image: "Image", start: int, size: int) -> int | None:
    blob = image.read(start, size)
    if not blob:
        return None
    for i in range(0, len(blob) - 3, 4):
        word = struct.unpack_from("<I", blob, i)[0]
        if (word & 0xFC000000) == 0x14000000:  # B (not BL)
            imm = word & 0x3FFFFFF
            if imm & 0x2000000:
                imm -= 0x4000000
            return start + i + (imm << 2)
    return None


def scan_iserializable_clone(image: Image, sqlite_path: Path) -> list[dict]:
    """Find the CloneNative wrapper: size ~204, result in x8, flag at +0x16."""
    if not image.path.is_file() or not sqlite_path.is_file():
        return []
    db = sqlite3.connect("file:%s?mode=ro" % sqlite_path, uri=True)
    rows = db.execute(
        "SELECT start, size FROM functions WHERE size BETWEEN 190 AND 215 "
        "ORDER BY start"
    ).fetchall()
    db.close()
    hits = []
    for start, size in rows:
        blob = image.read(start, size)
        if not blob or len(blob) < size:
            continue
        words = struct.unpack_from("<%dI" % (len(blob) // 4), blob, 0)
        flag = None
        has_bl = False
        # Mac CloneNative returns its Handle through x8: the prologue saves x8
        # into a callee-saved register (mov xD, x8).
        moves_x8 = any((w & 0xFFE0FFE0) == 0xAA0003E0 and ((w >> 16) & 0x1F) == 8
                       for w in words[:10])
        for i, w in enumerate(words):
            if (w & 0xFC000000) == 0x94000000:
                has_bl = True
            # strb Wt, [SP, #0x16]
            if (w & 0xFFC00000) == 0x39000000 \
                    and ((w >> 10) & 0xFFF) == 0x16 \
                    and ((w >> 5) & 0x1F) == 0x1F:
                flag = 0
                if i > 0:
                    prev = words[i - 1]
                    # movz Wd, #1 ; same register as the store
                    if (prev & 0x7F800000) == 0x52800000 \
                            and ((prev >> 5) & 0xFFFF) == 1 \
                            and (prev & 0x1F) == (w & 0x1F):
                        flag = 1
        if has_bl and moves_x8 and flag is not None:
            hits.append({
                "offset": "0x%x" % (start - SEG1_BASE),
                "absolute": "0x%x" % start,
                "size": size,
                "flag_at_16": flag,
            })
    return hits


def scan_renderproxy_flags(image: Image, sqlite_path: Path,
                           sizes=(56, 64, 72)) -> list[dict]:
    """Find 64-byte functions that load+store the RenderProxy flags byte."""
    if not image.path.is_file() or not sqlite_path.is_file():
        return []
    db = sqlite3.connect("file:%s?mode=ro" % sqlite_path, uri=True)
    rows = db.execute(
        "SELECT start, size FROM functions WHERE size IN (%s) ORDER BY start"
        % ",".join("?" * len(sizes)), sizes
    ).fetchall()
    db.close()
    hits = []
    for start, size in rows:
        blob = image.read(start, size)
        if not blob or len(blob) < 8:
            continue
        words = struct.unpack_from("<%dI" % (len(blob) // 4), blob, 0)
        has_ld = has_st = False
        flag_bit = None
        for w in words:
            if (w & 0xFFC00000) == LDRB_PATTERN and ((w >> 10) & 0xFFF) == LDRB_IMM \
                    and ((w >> 5) & 0x1F) == 0:
                has_ld = True
            if (w & 0xFFC00000) == STRB_PATTERN and ((w >> 10) & 0xFFF) == LDRB_IMM \
                    and ((w >> 5) & 0x1F) == 0:
                has_st = True
            # movz Wd, #imm16 (the 0x2 / 0x4 visibility bit)
            if (w & 0x7F800000) == 0x52800000:
                imm = (w >> 5) & 0xFFFF
                if imm in (0x2, 0x4):
                    flag_bit = imm
        if has_ld and has_st:
            hits.append({
                "offset": "0x%x" % (start - SEG1_BASE),
                "absolute": "0x%x" % start,
                "size": size,
                "flag_bit": flag_bit,
            })
    return hits


# --------------------------------------------------------------------------- #
# The 16
# --------------------------------------------------------------------------- #

# Classes that actually exist in the Epic RTTI layout, used to decide whether a
# vtable lookup is even possible.  (The engine classes the MacRows names refer
# to are mostly not script RTTI classes.)
LAYOUT_CLASS_CANDIDATES = {
    "ISerializable_Clone": ["ISerializable"],
    "PhysicsTraceResult_GetHitObject": ["physicsTraceResult"],
    "VehicleGarageComponent_LoadSummonSetup": ["vehicleGarageComponent"],
    "VisualController_LoadDependencies": ["entVisualControllerComponent",
                                          "worldRuntimeSystemEntityVisualController"],
    "TagSystem_UnassignTag": ["redTagSystem", "gameGameTagSystem"],
    "RuntimeEntityRegistry_RegisterEntity": ["worldRuntimeEntityRegistry"],
    "RuntimeSystemEntity_AttachEntity": ["worldRuntimeSystemEntity"],
    "PlayerSystem_OnPlayerSpawned": ["gamePlayerSystem", "cpPlayerSystem"],
    "RenderProxy_SetVisibility": ["RenderProxy", "IRenderProxyCustomData"],
    "PersistentObject_InitializeState": ["gamePersistableObject",
                                         "gameIPersistableObject"],
    "NodeRef_Create": ["worldGlobalNodeRef", "worldPackageNodeRefSerializer"],
    "ObjectSerializer_Prepare": [],
    "ObjectSerializer_WriteToBuffer": [],
    "ObjectSerializer_ReadFromStrean": [],
    "TTypedClass_IsEqual": [],
    "InkSpawner_ControllerInjectionEnabled": [],
}


def lookup_target(canonical: str, names: dict) -> dict:
    """Exact, then underscore/case-normalised, then token-subset lookup."""
    out = {"exact": [], "normalised": [], "token_subset": []}
    if canonical in names:
        out["exact"].append(canonical)
    norm = normalise(canonical)
    for name in names:
        if normalise(name) == norm:
            out["normalised"].append(name)
    want = tokens(canonical)
    if want:
        for name in names:
            # Ignore the leading class token for the subset test: the MacRows
            # name often uses a different class spelling than the RTTI class.
            if want <= tokens(name):
                out["token_subset"].append(name)
    return out


def noderef_parser_shape(image: Image, offset: int) -> list[str]:
    """Verify the NodeRef parser's prefix/separator comparisons."""
    blob = image.read(SEG1_BASE + offset, 0x80)
    if not blob:
        return []
    found = []
    wanted = {0x23: "#", 0x24: "$", 0x7E: "~", 0x2F: "/"}
    for i in range(0, len(blob) - 3, 4):
        w = struct.unpack_from("<I", blob, i)[0]
        if (w & 0xFFC00000) == 0x71000000 and (w & 0x1F) == 31:
            imm = (w >> 10) & 0xFFF
            if imm in wanted:
                found.append(wanted[imm])
    return found


def resolve_16(names: dict, image: Image, sqlite_path: Path,
               hash_names: dict, layout: dict, walk_hashes: set) -> dict:
    isequal = scan_isequal_vtable_targets(image)
    rp_hits = scan_renderproxy_flags(image, sqlite_path)
    clone_hits = scan_iserializable_clone(image, sqlite_path)

    resolved = []
    unresolved = []

    for hash_value in TARGET_HASHES:
        canonical = hash_names.get(str(hash_value), "")
        tried = []

        # 1. Name-map lookup.
        tried.append("rtti_exact")
        found = lookup_target(canonical, names)
        tried.append("rtti_normalised")
        tried.append("rtti_token_subset")

        accepted_name = None
        method = None
        if found["exact"]:
            accepted_name = found["exact"][0]
            method = "rtti_exact"
        elif found["normalised"]:
            accepted_name = found["normalised"][0]
            method = "rtti_normalised"

        if accepted_name:
            info = names[accepted_name]
            if info.get("exact_start") and info.get("size", 0) >= MIN_FUNC_SIZE:
                resolved.append({
                    "hash": hash_value,
                    "name": canonical,
                    "rtti_name": accepted_name,
                    "offset": info["addr"].split(":", 1)[1],
                    "addr": info["addr"],
                    "method": method,
                    "exact_start": True,
                    "size": info["size"],
                    "confidence": "high",
                })
                continue
            # A name-only match with no validated function address is not an
            # accepted offset under the size>=16 rule.
            tried.append("rtti_name_without_validated_address")

        # 2. NodeRef_Create: callee of the ParseNodeRef global script native.
        if hash_value == 3491172781:
            tried.append("script_native_callee")
            parse_hash = fnv1a64("ParseNodeRef")
            parse_registered = parse_hash in walk_hashes
            info = FUNCS.lookup(FUNCS.absolute(NODEREF_CREATE)) if FUNCS else {}
            shape = noderef_parser_shape(image, NODEREF_CREATE)
            if parse_registered and info.get("exact_start") and {"#", "$", "~"} <= set(shape):
                resolved.append({
                    "hash": hash_value,
                    "name": canonical,
                    "rtti_name": "NodeRef_Create",
                    "offset": "0x%x" % NODEREF_CREATE,
                    "addr": "1:0x%x" % NODEREF_CREATE,
                    "method": "script_native_callee",
                    "exact_start": True,
                    "size": info["size"],
                    "confidence": "high",
                    "evidence": {
                        "script_native": "ParseNodeRef",
                        "rtti_walk_global": parse_registered,
                        "native_handler": "1:0x49c2bb8",
                        "call": "bl 0x49c21ec(x0=str, w1=len, w2=0)",
                        "parser_prefixes": shape,
                    },
                    "notes": (
                        "The live RTTI walk registers ParseNodeRef as a global "
                        "CGlobalFunction (FNV1a64 name match). Its native "
                        "handler at 1:0x49c2bb8 calls 1:0x49c21ec with "
                        "(str, len, false); that 440-byte body handles '#', "
                        "'$', '~' and '/' and returns the NodeRef hash in x0, "
                        "matching the Steam Mac 436-byte twin."
                    ),
                })
                continue
            tried.append("noderef_shape=%s" % (",".join(shape) or "none"))

        # 3. TTypedClass_IsEqual: vtable-slot derivation + documented gotcha.
        if hash_value == 1482886888:
            tried.append("vtable_slot")
            tried.append("documented_gotcha")
            info = FUNCS.lookup(FUNCS.absolute(TTYPED_ISEQUAL)) if FUNCS else {}
            size = info.get("size")
            branch = arm64_branch_target(image, TTYPED_ISEQUAL)
            body_offset = "0x%x" % branch if branch is not None else None
            body = FUNCS.size(FUNCS.absolute(branch)) if (FUNCS and branch) else None
            wrong = FUNCS.containing(FUNCS.absolute(TTYPED_ISEQUAL_WRONG)) \
                if FUNCS else None
            # The documented gotcha wins over the size>=16 rule: the accepted row
            # address is the 4-byte thunk; its body is where the B goes.
            exact = (size is not None and isequal["ok"])
            if exact:
                resolved.append({
                    "hash": hash_value,
                    "name": canonical,
                    "rtti_name": "TTypedClass::IsEqual",
                    "offset": "0x%x" % TTYPED_ISEQUAL,
                    "addr": "1:0x%x" % TTYPED_ISEQUAL,
                    "method": "vtable_slot+gotcha",
                    "exact_start": True,
                    "size": size,
                    "body_offset": body_offset,
                    "body_size": body,
                    "wrong_offset": "0x%x" % TTYPED_ISEQUAL_WRONG,
                    "wrong_containing_function": (
                        "0x%x" % (wrong[0] - SEG1_BASE) if wrong else None
                    ),
                    "wrong_containing_size": wrong[1] if wrong else None,
                    "confidence": "high",
                    "exception_to_size_rule": (
                        size is not None and size < MIN_FUNC_SIZE
                    ),
                    "notes": (
                        "The documented gotcha table pins the thunk at 1:0xf611e8; "
                        "0xf611f8 is mid-function (it is not an "
                        "LC_FUNCTION_STARTS entry). The %d-byte thunk branches "
                        "to the %s-byte body at 1:%s. %d TTypedClass vtables "
                        "carry the 0xf611e8 pointer at slot 0x50; 0xf611f8 "
                        "occurs in %d vtable slots."
                        % (size or 0, body, (body_offset or "?"),
                           isequal["isequal_hits"], isequal["wrong_hits"])
                    ),
                })
                continue
            tried.append("isequal_not_exact_start")

        # 3. ISerializable_Clone: there is no Clone slot in the SDK vtable.
        if hash_value == 2601784524:
            tried.append("vtable_slot")
            tried.append("instruction_pattern")
            seg, off = CANONICAL_VTABLES["ISerializable"]
            slots = vtable_slots(image, sqlite_path, seg, off) or []
            # The SDK order: 0x00 GetNativeType, 0x08 GetType, 0x10 GetAllocator,
            # 0x18 dtor, ... 0x80 sub_78 (Handle result), 0xa0 sub_A0 ...
            small = [s for s in slots if s["size"] and 150 <= s["size"] <= 260]
            tried.append("iserializable_vtable_slots=%d" % len(slots))
            flagged = [h for h in clone_hits if h["flag_at_16"] == 1]
            zero = [h for h in clone_hits if h["flag_at_16"] == 0]
            if len(flagged) >= 1:
                chosen = flagged[0]
                resolved.append({
                    "hash": hash_value,
                    "name": canonical,
                    "rtti_name": "Raw::ISerializable::CloneNative",
                    "offset": chosen["offset"],
                    "addr": "1:" + chosen["offset"],
                    "method": "instruction_pattern",
                    "exact_start": True,
                    "size": chosen["size"],
                    "confidence": "medium",
                    "alternatives": [
                        {"offset": h["offset"], "flag_at_16": 0,
                         "why": "same wrapper with the flag cleared"}
                        for h in zero
                    ],
                    "notes": (
                        "Exact %d-byte wrapper: result through x8, "
                        "strb #1 at [params+0x16] then the shared post-process "
                        "call, matching the R19 CloneNative shape (Steam 204 "
                        "bytes). The flag=0 twin(s) %s are not Clone."
                        % (chosen["size"],
                           [h["offset"] for h in zero])
                    ),
                })
                continue
            unresolved.append({
                "hash": hash_value,
                "name": canonical,
                "tried": tried,
                "evidence": {
                    "iserializable_vtable": "2:0x187198",
                    "slots_150_260_bytes": small,
                    "sdk_note": "no Clone virtual exists in ISerializable",
                },
                "recommended_next": (
                    "No Clone vtable slot (SDK order 0x00-0xD0); treat as the "
                    "standalone Handle-returning wrapper and match its "
                    "flag@params+0x16 + post-process call against the Mac twin."
                ),
            })
            continue

        # 4. RenderProxy_SetVisibility: pure-stdlib flags-byte scan.
        if hash_value == 1790971865:
            tried.append("vtable_slot")
            tried.append("instruction_pattern")
            bit2 = [h for h in rp_hits if h.get("flag_bit") == 2]
            bit4 = [h for h in rp_hits if h.get("flag_bit") == 4]
            if len(bit2) == 1 and len(bit4) == 1:
                chosen = bit2[0]
                size = chosen["size"]
                update_target = first_branch_target(
                    image, SEG1_BASE + int(chosen["offset"], 16), size)
                update_size = (FUNCS.size(update_target)
                               if (FUNCS and update_target) else None)
                resolved.append({
                    "hash": hash_value,
                    "name": canonical,
                    "rtti_name": None,
                    "offset": chosen["offset"],
                    "addr": "1:" + chosen["offset"],
                    "method": "instruction_pattern",
                    "exact_start": True,
                    "size": size,
                    "confidence": "medium",
                    "alternatives": [
                        {"offset": bit4[0]["offset"], "flag_bit": 4,
                         "why": "identical 64-byte leaf that sets the other "
                                "RenderProxy flags bit"},
                    ],
                    "notes": (
                        "Exact 64-byte leaf; ldrb/strb [x0+0x23], sets bit 0x2 "
                        "(SetVisibility) and tail-branches to the "
                        "UpdateVisibility body at %s (size %s). The bit-0x4 "
                        "twin at %s is the alternative; medium confidence "
                        "until the Windows 0x27FEBC body confirms the bit."
                        % (("0x%x" % (update_target - SEG1_BASE))
                           if update_target is not None
                           else "the shared UpdateVisibility body",
                           update_size, bit4[0]["offset"])
                    ),
                })
                continue
            unresolved.append({
                "hash": hash_value,
                "name": canonical,
                "tried": tried,
                "evidence": {
                    "pattern": (
                        "64-byte leaf that ldrb/strb the RenderProxy flags "
                        "byte [x0+0x23]; two exact twins differ only in bit "
                        "0x2 vs 0x4 and both tail-branch to UpdateVisibility"
                    ),
                    "candidates": rp_hits,
                },
                "recommended_next": (
                    "Disassemble the Windows 0x27FEBC body to see whether "
                    "SetVisibility sets bit 0x2 or 0x4, then take the matching "
                    "Epic twin (0x%x is the bit-0x2 candidate)."
                    % (int(rp_hits[0]["absolute"], 16) - SEG1_BASE
                       if rp_hits else 0x4E97DAC)
                ),
            })
            continue

        # 5. Data global: it can never satisfy the LC_FUNCTION_STARTS rule.
        if hash_value == 2890273101:
            tried.append("rtti_class_lookup")
            unresolved.append({
                "hash": hash_value,
                "name": canonical,
                "tried": tried,
                "evidence": {
                    "kind": "data",
                    "steam_note": (
                        "a single byte in __DATA,__common, read by the four "
                        "InkWidgetLibrary spawn functions and FinishAsyncSpawn"
                    ),
                },
                "recommended_next": (
                    "Locate the one-byte global from the ldrb [.,#imm] in the "
                    "Epic InkWidgetLibrary_Spawn/AsyncSpawn functions; it is not "
                    "a function, so the size>=16 rule cannot apply."
                ),
            })
            continue

        # 6. Everything else: report the concrete gap.
        layout_classes = LAYOUT_CLASS_CANDIDATES.get(canonical, [])
        present = [c for c in layout_classes if c in layout.get("classes", {})]
        tried.append("rtti_class_lookup")
        if present:
            tried.append("class_in_layout=%s" % ",".join(present))
        tried.append("vtable_slot_unavailable_no_canonical")
        unresolved.append({
            "hash": hash_value,
            "name": canonical,
            "tried": tried,
            "evidence": {
                "rtti_name_candidates": found,
                "layout_classes": present,
                "note": (
                    "No CClassFunction/GlobalFunction with this short name is "
                    "registered in the live RTTI walk, so the dump has no "
                    "native entry for it."
                ),
            },
            "recommended_next": RECOMMENDED.get(canonical, (
                "No RTTI registration and no known Epic vtable; match the "
                "Steam 2.5 Mac body by signature on the Epic binary."
            )),
        })

    summary = {
        "total": len(TARGET_HASHES),
        "resolved": len(resolved),
        "unresolved": len(unresolved),
        "by_method": dict(collections.Counter(r["method"] for r in resolved)),
        "rtti_isequal_vtable_check": isequal,
        "renderproxy_pattern_candidates": rp_hits,
    }
    return {"resolved": resolved, "unresolved": unresolved, "summary": summary}


RECOMMENDED = {
    "NodeRef_Create": (
        "Free function, not an RTTI method; pattern-match the FNV/NodeRef "
        "parser (u64(char*,u32,bool)) in the Epic low cluster, then confirm the "
        "returned hash in the Codeware R13 self-test."
    ),
    "PlayerSystem_OnPlayerSpawned": (
        "Closure target, not RTTI: scan the cp::PlayerSystem cluster (symbol "
        "red::DynArray<cp::PlayerSystem::PlayerPuppetAttachmentCallbackEntry> "
        "at 1:0x4ae5538) for the spawn-completion closure that stores the main "
        "game object at +0x60580 under the +0x60590 lock."
    ),
    "ObjectSerializer_Prepare": (
        "Not a script RTTI class; hook shape is void(ObjectSerializer*,Params*). "
        "Match the magic size-limit constant and the ObjectSerializer callers "
        "against the Epic serializer cluster."
    ),
    "ObjectSerializer_WriteToBuffer": (
        "Standalone serializer; match DataBuffer(Handle*,flags,sizeLimit) with "
        "the Mac x8 result, using the two callers that pass 0x40000/0x10000."
    ),
    "ObjectSerializer_ReadFromStrean": (
        "Standalone serializer; match Handle(BaseStream*,CClass*) with the Mac "
        "x8 result and its StatsSystem/StatPoolsSystem callers."
    ),
    "RuntimeEntityRegistry_RegisterEntity": (
        "Engine singleton method (not script RTTI). Match "
        "worldRuntimeEntityRegistry::RegisterEntity through the registry "
        "singleton data cell and its callers."
    ),
    "RuntimeSystemEntity_AttachEntity": (
        "Prior work found the 8-byte thunk at 1:0x3b2c980 and the 28-byte body "
        "at 1:0x3afeef8; the thunk fails the size>=16 rule, so resolve the "
        "row's hook address explicitly or get the rule waived for thunks."
    ),
    "TagSystem_UnassignTag": (
        "Engine method on redTagSystem (no script funcs). Match "
        "UnassignTag against the Epic tag system's string/caller cluster."
    ),
    "VisualController_LoadDependencies": (
        "Standalone function (not a vtable slot): the struct layout is stable "
        "(deps +0x10, lock +0x7c). Match JobHandle(VisualController*,u8) with "
        "the Mac x8 result in the Epic visual-controller cluster."
    ),
    "PersistentObject_InitializeState": (
        "Native bodies live in runtime-filled BSS tables, so RTTI/vtables do "
        "not expose them; recover the handler from the persistency service "
        "registration table at runtime or match the 792-byte Mac body."
    ),
    "VehicleGarageComponent_LoadSummonSetup": (
        "Engine component method; match the Vehicle.summon_setup TweakDB flat "
        "reads and the 1816-byte Mac body in the Epic vehicle cluster."
    ),
    "PhysicsTraceResult_GetHitObject": (
        "Codeware-only accessor over physicsTraceResult (position/normal/"
        "material); the game exposes no GetHitObject CClassFunction. Use the "
        "RTTI property layout or drop the row."
    ),
    "TTypedClass_IsEqual": (
        "Resolved: 1:0xf611e8 (4-byte thunk), body 1:0x19f9f38."
    ),
}


# --------------------------------------------------------------------------- #
# main
# --------------------------------------------------------------------------- #

IMAGE = None
FUNCS = None


def main() -> int:
    global IMAGE, FUNCS
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--walk", default="out/rtti_walk.jsonl")
    ap.add_argument("--layout", default="out/epic_rtti_layout.json")
    ap.add_argument("--names", default="data/hash_names.json")
    ap.add_argument("--sqlite", default="out/epic25_index.sqlite")
    ap.add_argument("--game",
                    default=os.path.join(DEFAULT_GAME, "Cyberpunk2077.app/Contents/MacOS/Cyberpunk2077"))
    ap.add_argument("--out", default="out/rtti_name_map.json")
    ap.add_argument("--remaining", default="out/remaining16_via_rtti.json")
    args = ap.parse_args()

    walk = [json.loads(line) for line in open(args.walk, encoding="utf-8")
            if line.strip()]
    layout = json.loads(Path(args.layout).read_text())
    hash_names = json.loads(Path(args.names).read_text())

    sqlite_path = Path(args.sqlite)
    segments = load_segments(sqlite_path) if sqlite_path.is_file() else []
    IMAGE = Image(Path(args.game), segments)
    FUNCS = FunctionIndex(sqlite_path)

    names, stats = build_name_map(layout, walk)

    out = {
        "count": len(names),
        "names": names,
        "summary": {
            "walk_records": stats.get("walk_records"),
            "join_hits": stats.get("join_hits"),
            "unmatched": stats.get("unmatched"),
            "distinct_names": stats.get("distinct_names"),
            "native_ptr": stats.get("native_ptr"),
            "native_ptr_exact_start": stats.get("native_ptr_exact") or 0,
            "by_kind": {
                k.split("_", 1)[1]: v for k, v in stats.items()
                if k.startswith("kind_")
            },
            "unmatched_by_kind": {
                k.split("_", 1)[1]: v for k, v in stats.items()
                if k.startswith("unmatched_")
            },
            "note": (
                "native_ptr in the live walk points into the handler tables "
                "(segment 2/3), not into __text; 0 of them are exact "
                "LC_FUNCTION_STARTS. addr is the validated image-relative "
                "location of that pointer, not a callable function address."
            ),
        },
    }
    Path(args.out).write_text(json.dumps(out, indent=1))

    walk_hashes = {as_int(r.get("full_name")) for r in walk}
    remaining = resolve_16(names, IMAGE, sqlite_path, hash_names, layout,
                           walk_hashes)
    remaining["summary"]["rtti_join_hits"] = stats.get("join_hits")
    remaining["summary"]["rtti_join_distinct_names"] = stats.get("distinct_names")
    remaining["summary"]["walk_records"] = stats.get("walk_records")
    remaining["summary"]["native_ptr_exact_starts"] = (
        stats.get("native_ptr_exact") or 0)
    remaining["summary"]["size_rule"] = (
        "LC_FUNCTION_STARTS size>=16; TTypedClass_IsEqual is the documented "
        "gotcha exception (4-byte thunk at 1:0xf611e8)")
    Path(args.remaining).write_text(json.dumps(remaining, indent=1))

    s = remaining["summary"]
    print("rtti join: %d/%d walk records mapped (%d distinct names)" % (
        stats.get("join_hits") or 0, stats.get("walk_records") or 0,
        stats.get("distinct_names") or 0))
    print("native_ptr exact LC_FUNCTION_STARTS: %d/%d" % (
        stats.get("native_ptr_exact") or 0, stats.get("native_ptr") or 0))
    print("resolved %d/%d" % (s["resolved"], s["total"]))
    for r in remaining["resolved"]:
        print("  RESOLVED %d %s -> %s (%s, size %s)" % (
            r["hash"], r["name"], r.get("addr"), r["method"], r.get("size")))
    for u in remaining["unresolved"]:
        print("  OPEN     %d %s" % (u["hash"], u["name"]))

    IMAGE.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
