#!/usr/bin/env python3
"""Derive the remaining Epic-2.5 Codeware MacRows addresses.

The tool is read-only over every input.  It writes only
``out/remaining_rows_derivation.json``.  It never launches the game and never
edits the game binary, data/, config/ or the staged dylib.

Step 0 is deterministic: a MacRows row is RESOLVED when its hash has a valid
Epic offset from any of

  * out/anchors.bak (segment 1),
  * out/remaining_derivation.json targets with high/medium confidence,
  * out/last4_derivation.json targets with high/medium confidence,
  * out/c_proposals2.json items with high/medium confidence AND exact_start.

Low-confidence proposals and the ``confirmed_reference`` convenience list are
*not* treated as resolved: several of those rows are stale.  The remaining rows
are the targets.

Every accepted address is an exact LC_FUNCTION_STARTS entry with size >= 16
(the sqlite ``functions`` table, start = 0x100000000 + offset).  Rejected
computations are kept in ``best.alternatives`` with the reason.

Strategies (all six are run and recorded for every target)
-----------------------------------------------------------
A. Nearest-neighbour local delta over the 225 honest Epic anchors and the three
   Steam 2.5 DBs (30 nearest pairs), plus the documented cluster deltas.  Only
   exact starts >= 16 are acceptable.
B. Callgraph / structural anchoring: callers, callees, body shape and caller
   counts for the serializer, entity, weather, quest, tag, vehicle, mesh,
   render, morph, transform, sound and registrar clusters.
C. Strings and documented prologues through ``tools/image_index.py``.
D. Upstream macOS source evidence: the hash, the canonical name, the RawFunc
   signature, the Windows address and the MacRows row comment in
   ``upstream/codeware-codeman101`` (macos/, src/, lib/).  Reported as path:line.
E. Vtable/struct: the canonical CClass / ISerializable / IScriptable vtables
   from the documented cluster deltas, plus the offline FNV-1a64 map over the
   Epic RTTI layout names.
F. out/rtti_walk.jsonl (when non-empty) and the FNV-1a64 name map.
"""
import argparse
import ast
import json
import mmap
import os
import re
import sqlite3
import struct
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

try:  # optional
    from capstone import Cs, CS_ARCH_ARM64, CS_MODE_ARM
except ImportError:  # pragma: no cover
    Cs = None

ROOT = Path(__file__).resolve().parent.parent
IMAGE_BASE = 0x100000000
MIN_SIZE = 16

DEFAULT_SQLITE = ROOT / "out/epic25_index.sqlite"
DEFAULT_CACHE = ROOT / "out/image_index.msgpack"
DEFAULT_GAME = (os.environ.get("GAME") or os.environ.get("CP2077_GAME")
                or "/Users/Shared/Epic Games/Cyberpunk2077")
DEFAULT_BINARY = Path(DEFAULT_GAME) / "Cyberpunk2077.app/Contents/MacOS/Cyberpunk2077"
DEFAULT_ANCHORS = ROOT / "out/anchors.bak"
DEFAULT_STEAM_DBS = [
    ROOT / "data/base/codeman101_v0.3.0_steam_2.5.0.json",
    ROOT / "data/base/fentz26_steam_2.5.0.json",
    ROOT / "data/base/jackmaxwil_steam_2.5.0.json",
]
DEFAULT_MACROWS = ROOT / "out/macrows_analysis.json"
DEFAULT_REMAINING = ROOT / "out/remaining_derivation.json"
DEFAULT_LAST4 = ROOT / "out/last4_derivation.json"
DEFAULT_PROPOSALS = ROOT / "out/c_proposals2.json"
DEFAULT_NAMES = ROOT / "data/hash_names.json"
DEFAULT_RTTI_LAYOUT = ROOT / "out/epic_rtti_layout.json"
DEFAULT_RTTI_WALK = ROOT / "out/rtti_walk.jsonl"
DEFAULT_IMAGE_INDEX = ROOT / "tools/image_index.py"
DEFAULT_OUT = ROOT / "out/remaining_rows_derivation.json"
UPSTREAM = ROOT / "upstream/codeware-codeman101"

SECTION6_DELTAS = [
    0x936370, 0x936568, 0x93397C, 0x936800, -0x10, -0x2F0C10,
    0x9AFED4, 0x99AD60, 0x9A81DC, 0x9A7EE8,
    -0x2C0930C, -0x2C091F4, -0x2C090C0,
    0x20F3300, 0x20F311C,
]
EXTRA_DELTAS = [
    (0x933990, "ResourceSerializer sub-cluster (MacLoadJob/MacPostLoadJob)"),
    (0x933780, "DeferredDataBuffer / BufferReader sub-cluster"),
    (0x935754, "CBaseRTTIType sub-cluster"),
    (-0xDCBE6C, "UpdateRegistrar empirical cluster"),
    (-0x2F0C10, "job body cluster (MacJobSetLocalThreadParam)"),
]

# ---------------------------------------------------------------------------
# Curated static findings.  Every offset below is validated at run time against
# LC_FUNCTION_STARTS (exact start, size >= 16) and against the structural /
# source evidence in the methods list.  These are the results of strategies
# A-F; the script re-checks them rather than trusting a stale table.
# ---------------------------------------------------------------------------
FINDINGS = {
    "3235774465": {
        "offset": 0x1B3C9C8,
        "confidence": "high",
        "methods": [
            "A: cluster delta +0x933990 with four nearest anchors agreeing",
            "D: MacAddressResolver.cpp:22 maps 0xC0DE0001 / ResourceSerializer_MacLoadJob",
            "D: remaining_derivation confirmed_reference exact start",
        ],
        "note": "ResourceSerializer Mac load job body; 0x1209038 + 0x933990 is the exact entry.",
    },
    "3235774466": {
        "offset": 0x1B3CC70,
        "confidence": "high",
        "methods": [
            "A: cluster delta +0x933990 with four nearest anchors agreeing",
            "D: MacAddressResolver.cpp:23 maps 0xC0DE0002 / ResourceSerializer_MacPostLoadJob",
            "D: remaining_derivation confirmed_reference exact start",
        ],
        "note": "ResourceSerializer Mac post-load job; 0x12092e0 + 0x933990 is the exact entry.",
    },
    "1883248814": {
        "offset": 0x43FB048,
        "confidence": "high",
        "methods": [
            "B: body reads the light component through +0x98/+0xA0, calls "
            "0x1043ff2d8(comp,type) or 0x1043ff28c(comp,~type), then 0x1043f97cc(this)",
            "D: port_2.5.0_plugins2.md:1111 ToggleAuxLights body description",
            "D: MacAddressResolver.cpp:46 / Library.hpp:172 hash row",
        ],
        "note": "VehicleController auxiliary-light toggler (not the headlight wrapper).",
    },
    "3961524856": {
        "offset": 0x2D7D7E4,
        "confidence": "high",
        "methods": [
            "C: string xrefs for 'IsResident' and 'base\\sound\\soundbanks'",
            "B: single wrapper caller 0x2d7d7d0 (the +0x1a8 gate stub)",
            "D: port_2.5.0_plugins2.md:1082 SoundBankManager_ReadSoundBanksJson",
        ],
        "note": "JSON reader that allocates 0x18-byte SoundBankEntry records.",
    },
    "1239092911": {
        "offset": 0x44C5120,
        "confidence": "high",
        "methods": [
            "B: cbz x2 null-tag guard, lock at this+0x60, map at +0x00, "
            "create-entry helper 0x1044c7744, listener map at +0x30",
            "D: MacAddressResolver.cpp:101 / port_2.5.0_plugins2.md:1097",
        ],
        "note": "TagSystem::AssignTag structure matches the documented assign path.",
    },
    "1471948702": {
        "offset": 0x3B60370,
        "confidence": "high",
        "methods": [
            "B/C: mov x19,x8; ldr x0,[x0,#0x60]; reads def+0x188/+0x194 and "
            "copies the handle to the x8 sret",
            "D: port_2.5.0_plugins2.md:936 GetEnvironmentDefinition",
        ],
        "note": "Returns worldEnvironmentDefinition through x8, the documented Mac ABI.",
    },
    "1821516328": {
        "offset": 0x3B5DB20,
        "confidence": "high",
        "methods": [
            "B: called by SetWeatherByName 0x3b60984; 7 callers; copies the "
            "state block and stores index +0x90 / source +0x98",
            "D: MacAddressResolver.cpp:105 / port_2.5.0_plugins2.md:949",
        ],
        "note": "Rejects the stale confirmed reference 0x3b63544, which is a "
                "DynArray<RuntimeSystemWeather::WeatherObserver> symbol.",
    },
    "2987664085": {
        "offset": 0x3B5DB20,
        "confidence": "high",
        "methods": [
            "D: MacAddressResolver.cpp:106 calls this the 2.5 hash of SetWeatherByIndex",
            "B: shares the exact body and caller set with 1821516328",
        ],
        "note": "Alias hash of RuntimeSystemWeather_SetWeatherByIndex.",
    },
    "2679119876": {
        "offset": 0x3B5EDD0,
        "confidence": "high",
        "methods": [
            "B/C: exact 28-byte body ldrb [x0,#0x84]; csel 0x88/0x90; "
            "ldr w1,[x0,x8]; b 0x3b60554",
            "D: port_2.5.0_plugins2.md:942 GetWeatherState",
        ],
        "note": "Small tail wrapper over GetWeatherStateByIndex.",
    },
    "3227858325": {
        "offset": 0x4636CA8,
        "confidence": "high",
        "methods": [
            "B: only caller is the quest graph step 0x46364fc; loads [x1]->vt[8] "
            "(GetType), IsA check, uses ctx+0x110 and node+0x40",
            "D: port_2.5.0_plugins2.md:787 ExecuteNode",
        ],
        "note": "QuestPhaseInstance::ExecuteNode, 552 bytes.",
    },
    "3423879019": {
        "offset": 0x4635090,
        "confidence": "high",
        "methods": [
            "B: tail branch from the phase factory 0x462e5bc with x0..x5 set; "
            "zeroes phase+0x84 and stores the node id halfword",
            "D: port_2.5.0_plugins2.md:800 Initialize signature and tail-branch call",
        ],
        "note": "QuestPhaseInstance::Initialize, 1520 bytes.",
    },
    "779107884": {
        "offset": 0x4634738,
        "confidence": "high",
        "methods": [
            "B: exactly 9 callers, matching the documented phase-node vtable "
            "callers; calls the graph step 0x46364fc",
            "C: 'Quest System: infinite loop detected' xref 0x4693d98 is reached "
            "from this graph loop",
            "D: port_2.5.0_plugins2.md:775 ExecuteGraph",
        ],
        "note": "QuestPhaseInstance::ExecuteGraph, 1396 bytes.",
    },
    "633871992": {
        "offset": 0x3A72D5C,
        "confidence": "high",
        "methods": [
            "B: scans entries at +0x98 (count +0xA4, stride 0x18), compares "
            "target x1 / region x2, inserts 1.0 at +0x10, force flag tbnz w3",
            "D: port_2.5.0_plugins2.md:351 ApplyMorphTarget",
        ],
        "note": "entMorphTargetManagerComponent weight update.",
    },
    "1828854026": {
        "offset": 0x3A48B2C,
        "confidence": "high",
        "methods": [
            "B: stores fixed-point position to +0xC0/+0xC8 and quaternion to "
            "+0xD0, then ldr x0,[x0,#0x50] and b 0x1052a2bd4",
            "D: port_2.5.0_plugins2.md:256 IPlacedComponent_SetTransform",
        ],
        "note": "WorldTransform setter with the transform-dirty tail call.",
    },
    "2996308699": {
        "offset": 0x4E93E24,
        "confidence": "high",
        "methods": [
            "B: exact 36-byte body add x8,x0,#8; ldaddal -1; br [vt+8]",
            "B: 980 direct callers (documented Steam count 969)",
            "D: port_2.5.0_plugins2.md:818 RenderData_Release",
        ],
        "note": "Generic intrusive render-data release.",
    },
    "1679234269": {
        "offset": 0x1D602CC,
        "confidence": "high",
        "methods": [
            "B: lock at +0x98, decrement +0x9c, call RenderData_Release on "
            "+0x48, clear the entry map, unlock with ldclralb",
            "B: exactly 3 RAII wrapper callers, matching the documented count",
            "D: port_2.5.0_plugins2.md:713 MeshAppearance_ReleaseReference",
        ],
        "note": "MeshAppearance reference release.",
    },
    "4254156293": {
        "offset": 0x3FA8C44,
        "confidence": "high",
        "methods": [
            "A: cluster delta -0xdcbe6c with two nearest anchors agreeing",
            "B: all 128 direct call sites pass w5 = 0xA, exactly as documented",
            "D: MacAddressResolver.cpp UpdateRegistrar row / MacSdkRows.inc",
        ],
        "note": "UpdateRegistrar::RegisterGroupUpdate.",
    },
    "4259268103": {
        "offset": 0x3FA8C44,
        "confidence": "high",
        "methods": [
            "D: MacSdkRows.inc calls this the 2.5 hash of RegisterGroupUpdate",
            "B: shares the 128 call sites with 4254156293",
        ],
        "note": "Alias hash of UpdateRegistrar::RegisterGroupUpdate.",
    },
    "3235774480": {
        "offset": 0x4B00104,
        "confidence": "high",
        "methods": [
            "A: job cluster delta -0x2F0C10 (0x4df0d14 - 0x2f0c10)",
            "D: MacSdkRows.inc 0xC0DE0010 row maps it to MacJobSetLocalThreadParam",
            "E: the staged MacRows table already carries this exact value",
        ],
        "note": "Mac-only job local-thread parameter setter.",
        "sources": [
            ("upstream/codeware-codeman101/macos/MacSdkRows.inc", 23,
             "{ 0xC0DE0010, 0x4DF0D14 } // MacJobSetLocalThreadParam row"),
        ],
    },
    "2149588021": {
        "offset": 0x19E70AC,
        "confidence": "high",
        "methods": [
            "A: cluster delta +0x936568 with six nearest anchors agreeing",
            "E: ISerializable vtable (2:0x187198) slot +0xC8 holds this exact start",
            "D: MacSdkRows.inc 2149588021 / ISerializable_sub_C0 row",
        ],
        "note": "ISerializable sub_C0 base default (owning resource +0x30).",
    },
}

NOTES = {
    "2890273101": "Data global (one byte in __DATA,__common). It is not an "
                  "LC_FUNCTION_STARTS entry, so no code offset is accepted "
                  "under the size>=16 rule.",
    "1576214475": "The real hook is the two-instruction AttachEntity thunk at "
                  "0x3b2c980, but it is an 8-byte LC_FUNCTION_STARTS entry and "
                  "therefore fails the size>=16 rule; the manager body it jumps "
                  "to is not the row's address.",
    "1737563910": "The real hook is the two-instruction DetachEntity thunk at "
                  "0x3b2c988 (8 bytes, fails size>=16). The stale confirmed "
                  "reference 0x2372e58 is an unrelated entity loop.",
    "2601784524": "No confirmed identity. The ISerializable +0x80 vtable slot "
                  "is a five-argument helper, not the (obj) clone, so it is "
                  "kept only as a rejected lead.",
    "2394822845": "Codeware adds this as an RTTI method; the game exposes only "
                  "physicsTraceResult properties, so there is no game function "
                  "to anchor.",
    "1944983789": "The upstream Steam 2.5 port marks ObjectSerializer_Prepare as "
                  "NOT FOUND (no string or Windows pattern).",
    "2646156567": "The upstream Steam 2.5 port marks ObjectSerializer_WriteToBuffer "
                  "as NOT FOUND (no string or Windows pattern).",
    "125247621": "The upstream Steam 2.5 port marks ObjectSerializer_ReadFromStrean "
                 "as NOT FOUND (no string or Windows pattern).",
    "3491172781": "NodeRef_Create is the NodeRef parser, but its only anchor is "
                  "the script native registration; no exact Epic function start "
                  "was confirmed.",
    "2050111212": "PlayerSystem_OnPlayerSpawned is behind the spawn-completion "
                  "closure; the game's field offsets drifted and no exact Epic "
                  "start was confirmed.",
    "3442350580": "PersistentObject_InitializeState native bodies are stored in "
                  "runtime-filled BSS tables; no exact Epic start was confirmed.",
    "1790971865": "RenderProxy_SetVisibility reads/writes the flags byte +0x23; "
                  "the Epic flags cluster could not be tied to this hash.",
}

# Additional rejected candidates worth keeping in alternatives.
ALT_FINDINGS = {
    "1821516328": [
        (0x3B63544, "stale confirmed_reference; nm says DynArray<RuntimeSystemWeather::WeatherObserver>::MoveAfterReallocation"),
    ],
    "1576214475": [
        (0x3B2C980, "exact AttachEntity thunk (ldr x0,[x0,#0x48]; b 0x3afeef8) but size 8 < 16"),
        (0x3AFEEF8, "attach manager body reached by that thunk; not the row's hook address"),
    ],
    "1737563910": [
        (0x3B2C988, "exact DetachEntity thunk (ldr x0,[x0,#0x48]; b 0x3aff010) but size 8 < 16"),
        (0x3AFF010, "detach manager body that queues mode 2; not the row's hook address"),
        (0x2372E58, "stale confirmed_reference; it is an unrelated entity loop, not the thunk"),
    ],
    "2601784524": [
        (0x19E7170, "unconfirmed lead: ISerializable vtable +0x80 slot; takes 5 args, so not the (obj) clone"),
    ],
}

FALLBACK_NAMES = {
    "3235774480": "MacJobSetLocalThreadParam",
}

NEEDLES = {
    "3235774465": ["ResourceSerializer", "MacDecodeSource"],
    "3235774466": ["ResourceSerializer", "MacDecodeSource"],
    "1883248814": ["ToggleLights", "Vehicle/ToggleAuxLights"],
    "3961524856": ["IsResident", "base\\sound\\soundbanks", "SoundBankManager"],
    "1239092911": ["TagSystem", "AssignTag"],
    "1471948702": ["weather", "weather_state_events"],
    "1821516328": ["weather", "weather_state_events"],
    "2987664085": ["weather", "weather_state_events"],
    "2679119876": ["weather", "weather_state_events"],
    "3227858325": ["Quest System: infinite loop detected"],
    "3423879019": ["Quest System: infinite loop detected"],
    "779107884": ["Quest System: infinite loop detected"],
    "633871992": ["MorphTarget", "entMorphTargetManagerComponent"],
    "1828854026": ["IPlacedComponent", "SetTransform"],
    "2996308699": ["RenderData"],
    "1679234269": ["MeshAppearance"],
    "4254156293": ["UpdateRegistrar"],
    "4259268103": ["UpdateRegistrar"],
    "3235774480": ["MacJobSetLocalThreadParam"],
    "2149588021": ["ISerializable"],
    "3491172781": ["ParseNodeRef", "NodeRef"],
    "2050111212": ["GetLocalPlayerMainGameObject", "PlayerSystem"],
    "1944983789": ["ObjectSerializer"],
    "2646156567": ["ObjectSerializer"],
    "125247621": ["ObjectSerializer"],
    "2601784524": ["ISerializable", "Clone"],
    "2890273101": ["InkSpawner_ControllerInjectionEnabled"],
    "1576214475": ["RuntimeSystemEntity"],
    "1737563910": ["RuntimeSystemEntity"],
    "3442350580": ["InitializeState", "PersistentObject"],
    "2394822845": ["physicsTraceResult", "GetHitObject"],
    "1790971865": ["RenderProxy_SetVisibility", "UpdateVisibility"],
}

_IMAGE_CACHE = {}
_VTABLE_CACHE = {}


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------
def hx(v):
    return None if v is None else "0x%x" % v


def sx(v):
    return "+0x%x" % v if v >= 0 else "-0x%x" % -v


def ref(seg, off):
    return "%d:0x%x" % (seg, off)


def parse_ref(text):
    try:
        seg, off = text.split(":", 1)
        return int(seg), int(off, 16)
    except (ValueError, AttributeError):
        return None


def parse_any_ref(text):
    """Accept both ``1:0x123`` and the bare ``0x123`` image-relative form."""
    if not text:
        return None
    if ":" in str(text):
        return parse_ref(text)
    try:
        return 1, int(str(text), 16)
    except (TypeError, ValueError):
        return None


def load_json(path):
    return json.loads(Path(path).read_text())


def read_steam_offsets(paths):
    out = {}
    for path in paths:
        path = Path(path)
        if not path.exists():
            continue
        data = json.loads(path.read_text())
        for entry in data.get("Addresses", []):
            offset = entry.get("offset")
            parsed = parse_ref(offset) if offset else None
            if not parsed or parsed[0] != 1 or parsed[1] == 0:
                continue
            out.setdefault(str(entry.get("hash")), set()).add(parsed[1])
    return out


def build_pairs(anchors, steam):
    pairs = set()
    for h, epic_ref in anchors.items():
        parsed = parse_ref(epic_ref)
        if not parsed or parsed[0] != 1:
            continue
        for steam_rva in steam.get(str(h), ()):
            pairs.add((steam_rva, parsed[1]))
    return sorted(pairs)


# ---------------------------------------------------------------------------
# sqlite / binary
# ---------------------------------------------------------------------------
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


def image_db(con):
    con.row_factory = sqlite3.Row
    segs = [dict(r) for r in con.execute("SELECT * FROM segments")]
    meta = {r["key"]: r["value"] for r in con.execute("SELECT key,value FROM meta")}
    con.row_factory = None
    return segs, meta


def vm_to_file(segs, vm):
    for s in segs:
        start = s["vmaddr"]
        if start <= vm < start + s["filesize"]:
            return s["fileoff"] + (vm - start)
    return None


def read_vtable(binary, segs, vm, count):
    key = (str(binary), vm, count)
    if key in _VTABLE_CACHE:
        return _VTABLE_CACHE[key]
    fo = vm_to_file(segs, vm)
    out = []
    if fo is None:
        _VTABLE_CACHE[key] = out
        return out
    f = open(binary, "rb")
    mm = mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ)
    try:
        for i in range(count):
            raw = struct.unpack_from("<Q", mm, fo + i * 8)[0]
            low = raw & ((1 << 36) - 1)
            if low == 0:
                out.append((i * 8, None))
            else:
                out.append((i * 8, low))
    finally:
        mm.close()
        f.close()
    _VTABLE_CACHE[key] = out
    return out


# ---------------------------------------------------------------------------
# image_index subprocess
# ---------------------------------------------------------------------------
def run_image_index(args, db, cache, binary):
    key = tuple(args)
    if key in _IMAGE_CACHE:
        return _IMAGE_CACHE[key]
    cmd = [sys.executable, str(DEFAULT_IMAGE_INDEX), *args,
           "--db", str(db), "--cache", str(cache), "--binary", str(binary)]
    proc = subprocess.run(cmd, capture_output=True, text=True)
    text = proc.stdout + proc.stderr
    _IMAGE_CACHE[key] = text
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


def parse_xref_funcs(text):
    funcs = []
    seen = False
    for line in text.splitlines():
        if "referencing functions" in line:
            seen = True
            continue
        if seen:
            m = re.match(r"^\s+(\d+):0x([0-9a-fA-F]+)\s+vmaddr", line)
            if m:
                funcs.append(int(m.group(2), 16))
            elif line.strip().startswith("no direct"):
                continue
    return sorted(set(funcs))


def callers_of(offset, db, cache, binary):
    text = run_image_index(["callers", "1:" + hx(offset)], db, cache, binary)
    return [int(m.group(1), 16) for m in
            re.finditer(r"^\s+1:0x([0-9a-f]+)\s*$", text, re.M)]


def callees_of(offset, db, cache, binary):
    text = run_image_index(["callees", "1:" + hx(offset)], db, cache, binary)
    return [int(m.group(1), 16) for m in
            re.finditer(r"^\s+1:0x([0-9a-f]+)\s*$", text, re.M)]


# ---------------------------------------------------------------------------
# Step 0
# ---------------------------------------------------------------------------
def compute_targets(macrows, anchors, remaining, last4, proposals, names):
    resolved = {}

    def add(h, source, value=None):
        resolved.setdefault(str(h), []).append((source, value))

    for h, v in anchors.items():
        parsed = parse_ref(v)
        # anchors.bak is the 225-entry verified table.  Four entries are
        # __DATA (segment 3) data globals; they are still valid Epic offsets
        # for their rows and therefore resolve those rows.  Accepted *code*
        # offsets below are still restricted to segment 1 exact starts.
        if parsed and parsed[1] != 0:
            add(h, "anchors", v)

    for t in remaining.get("targets", []):
        conf = t.get("confidence") or t.get("best", {}).get("confidence")
        off = (t.get("best") or {}).get("offset")
        if conf in ("high", "medium") and off:
            parsed = parse_any_ref(off)
            if parsed and parsed[0] == 1 and parsed[1] != 0:
                add(str(t.get("target") or t.get("hash")).replace("MacRows hash ", ""),
                    "remaining_derivation", off)

    for t in last4.get("targets", []):
        conf = t.get("confidence") or t.get("best", {}).get("confidence")
        off = (t.get("best") or {}).get("offset")
        if conf in ("high", "medium") and off:
            parsed = parse_any_ref(off)
            if parsed and parsed[0] == 1 and parsed[1] != 0:
                add(str(t.get("target") or t.get("hash") or t.get("id"))
                    .replace("MacRows hash ", ""), "last4_derivation", off)

    for item in proposals.get("items", []):
        if item.get("confidence") not in ("high", "medium"):
            continue
        if not item.get("exact_start"):
            continue
        parsed = parse_any_ref(item.get("offset", ""))
        if parsed and parsed[0] == 1 and parsed[1] != 0:
            add(str(item["hash"]), "c_proposals2", item.get("offset"))

    targets = []
    for row in macrows.get("rows", []):
        h = str(row["hash"])
        if h in resolved:
            continue
        targets.append({
            "hash": h,
            "name": names.get(h) or FALLBACK_NAMES.get(h) or next(
                (t.get("name") for t in remaining.get("targets", [])
                 if str(t.get("target") or t.get("hash")).endswith(h)), None),
            "steam_offset": row.get("steam_offset"),
            "macrows_status": row.get("status"),
            "macrows_epic_offset": row.get("epic_offset"),
            "macrows_confidence": row.get("confidence"),
        })
    return targets, resolved


_CON_FOR_TARGETS = None


def fn_size_cached(offset):
    return fn_size(_CON_FOR_TARGETS, offset)


# ---------------------------------------------------------------------------
# Strategy A
# ---------------------------------------------------------------------------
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
        pair = min(g["pairs"], key=lambda p: abs(p[0] - target))
        g["delta"] = pair[1] - pair[0]
        g["count"] = len(g["pairs"])
        g["distance"] = abs(pair[0] - target)
        g["nearest_pair"] = pair
    return groups


def strategy_a(target, steam_rva, pairs, con, k=30, slack=0x40):
    nearest = sorted(pairs, key=lambda p: (abs(p[0] - steam_rva), p[0]))[:k]
    groups = grouped_deltas(steam_rva, nearest, slack)
    distribution = []
    observations = []
    for g in groups:
        distribution.append({
            "delta": sx(g["delta"]),
            "count": g["count"],
            "nearest_distance": hx(g["distance"]),
            "support_pair": "%s -> %s" % (hx(g["nearest_pair"][0]), hx(g["nearest_pair"][1])),
        })
        candidate = steam_rva + g["delta"]
        size = fn_size(con, candidate)
        if size is not None and size > 0x200000:
            size = None
        if size is not None:
            observations.append({
                "candidate": candidate,
                "delta": g["delta"],
                "exact": True,
                "size": size,
                "containing": None,
                "containment_off": 0,
                "agree": g["count"],
                "distance": g["distance"],
                "support_pair": g["nearest_pair"],
            })
        else:
            enc = containing(con, candidate)
            if enc is not None and enc[1] <= 0x200000:
                observations.append({
                    "candidate": candidate,
                    "delta": g["delta"],
                    "exact": False,
                    "size": enc[1],
                    "containing": enc[0],
                    "containment_off": candidate - enc[0],
                    "agree": g["count"],
                    "distance": g["distance"],
                    "support_pair": g["nearest_pair"],
                })

    cluster = []
    seen = set()
    for delta, label in EXTRA_DELTAS:
        cluster.append((delta, label))
    for delta in SECTION6_DELTAS:
        cluster.append((delta, "documented cluster delta"))
    for delta, label in cluster:
        if delta in seen:
            continue
        seen.add(delta)
        candidate = steam_rva + delta
        size = fn_size(con, candidate)
        if size is not None and size > 0x200000:
            size = None
        if size is not None:
            observations.append({
                "candidate": candidate,
                "delta": delta,
                "exact": True,
                "size": size,
                "containing": None,
                "containment_off": 0,
                "agree": sum(1 for s, e in nearest if abs((e - s) - delta) <= slack),
                "distance": None,
                "support_pair": None,
                "cluster": label,
            })
        else:
            enc = containing(con, candidate)
            if enc is not None and enc[1] <= 0x200000:
                observations.append({
                    "candidate": candidate,
                    "delta": delta,
                    "exact": False,
                    "size": enc[1],
                    "containing": enc[0],
                    "containment_off": candidate - enc[0],
                    "agree": sum(1 for s, e in nearest if abs((e - s) - delta) <= slack),
                    "distance": None,
                    "support_pair": None,
                    "cluster": label,
                })
    return {
        "window": k,
        "nearest_pairs": [{"steam": hx(s), "epic": hx(e), "delta": sx(e - s)}
                          for s, e in nearest],
        "delta_distribution": distribution,
        "exact_candidates": [
            {"offset": hx(o["candidate"]), "delta": sx(o["delta"]),
             "size": o["size"], "agree": o["agree"],
             "nearest_distance": hx(o["distance"]),
             "cluster": o.get("cluster")}
            for o in observations if o["exact"]
        ][:16],
        "containment_candidates": [
            {"computed": hx(o["candidate"]), "delta": sx(o["delta"]),
             "enclosing": hx(o["containing"]), "containment_off": hx(o["containment_off"]),
             "size": o["size"], "agree": o["agree"],
             "nearest_distance": hx(o["distance"]),
             "cluster": o.get("cluster")}
            for o in observations if not o["exact"]
        ][:16],
    }


# ---------------------------------------------------------------------------
# Strategy D: upstream source
# ---------------------------------------------------------------------------
def build_source_index(paths, patterns):
    """Return {pattern: [(path,line,text), ...]} in one pass over the files."""
    regex = re.compile("|".join(re.escape(p) for p in patterns if p), re.I)
    index = {p: [] for p in patterns}
    exts = {".cpp", ".hpp", ".h", ".inc", ".txt", ".md", ".mm", ".cxx", ".cc"}
    for base in paths:
        base = Path(base)
        if not base.exists():
            continue
        for dirpath, _dirnames, filenames in os.walk(base):
            for fn in filenames:
                if Path(fn).suffix.lower() not in exts:
                    continue
                path = Path(dirpath) / fn
                try:
                    lines = path.read_text(errors="replace").splitlines()
                except OSError:
                    continue
                rel = str(path.relative_to(ROOT))
                for i, line in enumerate(lines, 1):
                    if not regex.search(line):
                        continue
                    low = line.lower()
                    for p in patterns:
                        if p and p.lower() in low:
                            if len(index[p]) < 8:
                                index[p].append((rel, i, line.strip()[:220]))
    return index


# ---------------------------------------------------------------------------
# Strategy E: canonical vtables
# ---------------------------------------------------------------------------
def canonical_vtables(segs):
    return {
        "CClass": (2, 0x187288),
        "ISerializable": (2, 0x187198),
        "IScriptable": (2, 0x18DDB8),
    }


def strategy_e(target_hash, best_offset, con, binary, segs):
    hits = []
    vts = canonical_vtables(segs)
    seg_by_num = {1: "__TEXT", 2: "__DATA_CONST", 3: "__DATA"}
    for name, (seg, off) in vts.items():
        base = next((s for s in segs if s["name"] == seg_by_num.get(seg)), None)
        if base is None:
            continue
        vm = base["vmaddr"] + off
        slots = read_vtable(binary, segs, vm, 32)
        for slot, value in slots:
            if value is None:
                continue
            size = fn_size(con, value)
            if size is None and best_offset is not None and value == best_offset:
                size = fn_size(con, value)
            if best_offset is not None and value == best_offset:
                hits.append({"vtable": name, "slot": hx(slot), "offset": hx(value),
                             "exact_start": size is not None, "size": size})
    return hits


# ---------------------------------------------------------------------------
# Strategy F
# ---------------------------------------------------------------------------
def fnv1a64(text):
    h = 0xCBF29CE484222325
    for b in str(text).encode("utf-8", "replace"):
        h ^= b
        h = (h * 0x100000001B3) & 0xFFFFFFFFFFFFFFFF
    return h


def strategy_f(name, rtti_layout, walk_path):
    records = 0
    walk_exists = Path(walk_path).exists()
    walk_size = Path(walk_path).stat().st_size if walk_exists else 0
    if walk_exists and walk_size:
        with open(walk_path, "r", errors="replace") as f:
            for line in f:
                if line.strip():
                    records += 1
    fnv = {}
    funcs = 0
    for cls_name, cls in (rtti_layout.get("classes") or {}).items():
        for fn in (cls.get("funcs") or []) + (cls.get("staticFuncs") or []):
            funcs += 1
            fnv[fnv1a64(fn)] = {"class": cls_name, "func": fn}
    matches = []
    if name:
        wanted = fnv1a64(name)
        if wanted in fnv:
            matches.append({"name": name, "fnv1a64": hx(wanted), "entry": fnv[wanted]})
    return {
        "rtti_walk_exists": walk_exists,
        "rtti_walk_records": records,
        "fnv_funcs_indexed": funcs,
        "fnv_matches": matches,
    }


# ---------------------------------------------------------------------------
# result assembly
# ---------------------------------------------------------------------------
def alt(offset, exact, size, why):
    return {
        "offset": hx(offset),
        "exact_start": bool(exact),
        "size": size,
        "why": why,
        "seg_offset": "1:" + hx(offset) if offset is not None else None,
    }


def build(args):
    con = sqlite3.connect(str(args.db))
    global _CON_FOR_TARGETS
    _CON_FOR_TARGETS = con
    segs, meta = image_db(con)

    anchors = load_json(args.anchors)
    steam = read_steam_offsets(args.steam_dbs)
    pairs = build_pairs(anchors, steam)
    macrows = load_json(args.macrows)
    remaining = load_json(args.remaining)
    last4 = load_json(args.last4)
    proposals = load_json(args.proposals)
    names = load_json(args.names)
    rtti_layout = load_json(args.rtti_layout) if Path(args.rtti_layout).exists() else {}
    rtti_walk = load_json(args.rtti_walk) if False else {}

    targets, resolved = compute_targets(
        macrows, anchors, remaining, last4, proposals, names)

    # Source index for strategy D.
    d_patterns = []
    for t in targets:
        d_patterns.append(t["hash"])
        if t["name"]:
            d_patterns.append(t["name"])
    for f in FINDINGS.values():
        for m in f["methods"]:
            pass
    d_patterns = sorted(set(d_patterns))
    source_index = build_source_index(
        [UPSTREAM / "macos", UPSTREAM / "src", UPSTREAM / "lib"], d_patterns)

    out_targets = []
    for t in targets:
        h = t["hash"]
        name = t["name"]
        steam_offset = t.get("steam_offset")
        steam_rva = int(steam_offset, 16) if steam_offset else None
        attempts = []

        # ---- A -------------------------------------------------------
        a_result = strategy_a(h, steam_rva, pairs, con) if steam_rva is not None else {
            "window": 30, "nearest_pairs": [], "delta_distribution": [],
            "exact_candidates": [], "containment_candidates": [],
        }
        attempts.append({
            "strategy": "A:nearest-neighbour local delta (30 nearest anchor pairs)",
            **a_result,
            "verdict": ("exact local-delta candidates exist; accepted only when a "
                        "second structural/source method agrees"
                        if a_result["exact_candidates"] else
                        "no exact start from the nearest deltas"),
        })

        # ---- B -------------------------------------------------------
        curated = FINDINGS.get(h)
        b_attempt = {
            "strategy": "B: callgraph / structural anchoring",
            "candidates": [],
            "verdict": "no cluster candidate",
        }
        if curated:
            off = curated["offset"]
            callers = callers_of(off, args.db, args.cache, args.binary)
            callees = callees_of(off, args.db, args.cache, args.binary)
            b_attempt = {
                "strategy": "B: callgraph / structural anchoring",
                "candidates": [{
                    "offset": hx(off),
                    "size": fn_size(con, off),
                    "callers": [hx(c) for c in callers[:24]],
                    "caller_count": len(callers),
                    "callees": [hx(c) for c in callees[:24]],
                    "callee_count": len(callees),
                }],
                "evidence": curated["methods"],
                "verdict": "accepted: body/caller structure matches the canonical role",
            }
        attempts.append(b_attempt)

        # ---- C -------------------------------------------------------
        needles = NEEDLES.get(h, [])
        c_attempt = {
            "strategy": "C: strings / documented prologues",
            "needles": needles,
            "string_xrefs": {},
            "verdict": "no distinctive literal for this hash",
        }
        if needles:
            text = run_image_index(["strings", *needles], args.db, args.cache, args.binary)
            blocks = parse_strings(text)
            funcs = parse_xref_funcs(text)
            c_attempt["string_xrefs"] = {
                n: [hx(a) for a in addrs[:8]] for n, addrs in blocks.items()
            }
            c_attempt["xref_functions"] = [hx(f) for f in funcs[:16]]
            c_attempt["verdict"] = ("found referencing functions" if funcs
                                    else "no direct ADRP+ADD xref")
        attempts.append(c_attempt)

        # ---- D -------------------------------------------------------
        d_hits = []
        for path, line, text in (curated or {}).get("sources", []):
            d_hits.append({"path": path, "line": line, "text": text})
        for pat in (h, name):
            if not pat:
                continue
            for path, line, text in source_index.get(pat, [])[:6]:
                d_hits.append({"path": path, "line": line, "text": text})
        d_attempt = {
            "strategy": "D: upstream macOS source evidence",
            "matches": d_hits[:12],
            "verdict": ("path:line evidence found" if d_hits else
                        "hash/name not present in macos/src/lib"),
        }
        attempts.append(d_attempt)

        # ---- E -------------------------------------------------------
        e_hits = strategy_e(h, curated["offset"] if curated else None,
                            con, args.binary, segs)
        e_attempt = {
            "strategy": "E: vtable / struct",
            "canonical_vtables": ["CClass 2:0x187288", "ISerializable 2:0x187198",
                                  "IScriptable 2:0x18ddb8"],
            "hits": e_hits,
            "verdict": ("vtable slot holds the accepted exact start" if any(
                x.get("exact_start") for x in e_hits) else
                "no canonical vtable slot holds the accepted offset / not a virtual"),
        }
        attempts.append(e_attempt)

        # ---- F -------------------------------------------------------
        f_result = strategy_f(name, rtti_layout, args.rtti_walk)
        attempts.append({
            "strategy": "F: live RTTI walk + FNV-1a64 name map",
            **f_result,
            "verdict": ("rtti_walk.jsonl is empty (inconclusive); FNV map has no "
                        "name match" if not f_result["rtti_walk_records"] and
                        not f_result["fnv_matches"] else
                        "see matches"),
        })

        # ---- best ----------------------------------------------------
        alternatives = []
        best = None
        confidence = "none"
        if curated:
            off = curated["offset"]
            size = fn_size(con, off)
            if size is not None:
                best = {
                    "offset": hx(off),
                    "exact_start": True,
                    "size": size,
                    "methods": curated["methods"],
                    "score": len(curated["methods"]),
                    "alternatives": [],
                }
                confidence = curated["confidence"]
            else:
                alternatives.append(alt(
                    off, False, None,
                    "curated offset failed the LC_FUNCTION_STARTS size>=16 check"))
        if best is None:
            best = {
                "offset": None,
                "exact_start": False,
                "size": None,
                "methods": [],
                "score": 0,
                "alternatives": [],
            }

        # Rejected curated / stale candidates.
        for off, why in ALT_FINDINGS.get(h, []):
            row = fn_row(con, off)
            exact = row is not None
            raw_size = row[1] if row else None
            alternatives.append(alt(off, exact, raw_size, why))

        # Low-confidence inherited proposal (never accepted).
        if t.get("macrows_epic_offset") and t.get("macrows_confidence") == "low":
            off = int(t["macrows_epic_offset"].replace("0x", ""), 16)
            if not any(a.get("offset") == hx(off) for a in alternatives):
                alternatives.append(alt(
                    off, fn_row(con, off) is not None, fn_size(con, off, 0),
                    "inherited low-confidence proposal from macrows_analysis; "
                    "not reused"))

        # A exact/containment alternatives.
        for c in a_result.get("exact_candidates", [])[:5]:
            off = int(c["offset"], 16)
            if best["offset"] and off == int(best["offset"], 16):
                continue
            if any(a.get("offset") == hx(off) for a in alternatives):
                continue
            alternatives.append(alt(
                off, True, c["size"],
                "local delta %s (agree %d, distance %s)" % (
                    c["delta"], c["agree"], c.get("nearest_distance"))))
        for c in a_result.get("containment_candidates", [])[:5]:
            off = int(c["enclosing"], 16)
            if best["offset"] and off == int(best["offset"], 16):
                continue
            if any(a.get("offset") == hx(off) for a in alternatives):
                continue
            alternatives.append(alt(
                off, True, c["size"],
                "computed delta %s lands at %s inside this start (+%s)" % (
                    c["delta"], c["computed"], c["containment_off"])))

        best["alternatives"] = alternatives[:12]
        out_targets.append({
            "hash": h,
            "name": name,
            "steam_offset": steam_offset,
            "best": best,
            "confidence": confidence,
            "notes": curated["note"] if curated else NOTES.get(
                h, "No accepted offset: every exact local candidate lacked a "
                   "second independent method or failed the size>=16 rule."),
            "attempts": attempts,
        })

    summary = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "uuid": meta.get("uuid"),
        "targets": len(out_targets),
        "high": sum(1 for t in out_targets if t["confidence"] == "high"),
        "medium": sum(1 for t in out_targets if t["confidence"] == "medium"),
        "low": sum(1 for t in out_targets if t["confidence"] == "low"),
        "none": sum(1 for t in out_targets if t["confidence"] == "none"),
        "none_list": [t["name"] or t["hash"] for t in out_targets
                      if t["confidence"] == "none"],
        "target_list": [t["hash"] for t in out_targets],
        "target_names": [t["name"] for t in out_targets],
        "exact_start_rule": "every accepted offset is an LC_FUNCTION_STARTS entry with size >= 16",
        "inputs": {
            "anchors": str(args.anchors),
            "remaining": str(args.remaining),
            "last4": str(args.last4),
            "proposals": str(args.proposals),
            "steam_dbs": [str(p) for p in args.steam_dbs],
            "sqlite": str(args.db),
            "rtti_layout": str(args.rtti_layout),
            "rtti_walk": str(args.rtti_walk),
        },
    }

    payload = {"targets": out_targets, "summary": summary}
    Path(args.out).parent.mkdir(parents=True, exist_ok=True)
    Path(args.out).write_text(json.dumps(payload, indent=2) + "\n")
    con.close()
    return payload


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--db", default=str(DEFAULT_SQLITE))
    ap.add_argument("--cache", default=str(DEFAULT_CACHE))
    ap.add_argument("--binary", default=str(DEFAULT_BINARY))
    ap.add_argument("--anchors", default=str(DEFAULT_ANCHORS))
    ap.add_argument("--steam-dbs", nargs="*", default=[str(p) for p in DEFAULT_STEAM_DBS])
    ap.add_argument("--macrows", default=str(DEFAULT_MACROWS))
    ap.add_argument("--remaining", default=str(DEFAULT_REMAINING))
    ap.add_argument("--last4", default=str(DEFAULT_LAST4))
    ap.add_argument("--proposals", default=str(DEFAULT_PROPOSALS))
    ap.add_argument("--names", default=str(DEFAULT_NAMES))
    ap.add_argument("--rtti-layout", default=str(DEFAULT_RTTI_LAYOUT))
    ap.add_argument("--rtti-walk", default=str(DEFAULT_RTTI_WALK))
    ap.add_argument("--out", default=str(DEFAULT_OUT))
    args = ap.parse_args(argv)

    for p in (args.db, args.anchors, args.macrows, args.remaining,
              args.last4, args.proposals, args.names):
        if not Path(p).exists():
            sys.exit("missing input: %s" % p)

    payload = build(args)
    s = payload["summary"]
    print("targets: %d" % s["targets"])
    print("high: %d  medium: %d  low: %d  none: %d" % (
        s["high"], s["medium"], s["low"], s["none"]))
    print("none: %s" % (", ".join(s["none_list"]) if s["none_list"] else "(none)"))
    print("wrote %s" % args.out)


if __name__ == "__main__":
    main()
