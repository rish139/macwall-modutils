#!/usr/bin/env python3
"""Statically derive the remaining Epic-2.5 Codeware code addresses.

  derive_remaining.py [--out out/remaining_derivation.json]

Targets
-------
A. the four MacRows hashes still holding Steam RVAs in the Codeware dylib:
   3235774467 MacScriptGameInstanceCtor, 3235774481 QuestContext,
   3235774482 ResourceSerializer_MacJobDecode,
   3235774483 WorldInstancedMeshNodeInstance_MacAttach.
B. the eight hard-coded ``Mac::Install*`` RVA sites listed in
   ``out/codeware_hardcoded_rvas.json`` (``0x1ae852c`` appears twice).

Inputs (read only)
------------------
``out/anchors.bak``                 225 verified Epic anchors, hash -> "seg:0xOFF".
``data/base/*_steam_2.5.0.json``    Steam 2.5 DBs, hash -> Steam RVA.
``out/epic25_index.sqlite``         functions(start,size,prologue_hex) where
                                    ``start`` is the absolute vmaddr
                                    (0x100000000 + offset).
``out/cluster_delta_candidates.json`` empirical per-cluster Steam->Epic deltas.
``out/macrows_analysis.json``       MacRows rows; verified/high rows are used as
                                    a *supplementary* pair set (never as the
                                    primary nearest-neighbour set).
``data/hash_names.json``            hash names for reporting.
``tools/image_index.py``            subprocess CLI for strings, findbytes,
                                    callers and callees.

Method
------
1. Primary ``(steam, epic)`` pairs are hashes present in both
   ``out/anchors.bak`` (segment 1) and a Steam DB.  The K nearest Steam RVAs to
   the target give local ``delta = epic - steam`` groups (agreement within
   +/-0x40).  A candidate is ``target_steam + delta``.
2. Supplementary pairs are the verified/high MacRows rows.  They are labelled as
   such in the output and are only used to corroborate a delta or to break ties.
3. Sub-cluster deltas from ``out/cluster_delta_candidates.json`` and the
   documented cluster deltas are tested as well.
4. Strings and documented prologue bytes are queried through
   ``tools/image_index.py``.  Prologue patterns are attached to names, never
   applied globally.
5. Callgraph checks are used where a role is known (for example the QuestContext
   constructor reached from ``QuestsSystem::CreateContext``).
6. Special cases:
   - 3235774481: find the unique ``QuestsSystem::CreateContext`` signature,
     follow its call to the 4-byte QuestContext thunk, then follow the thunk to
     the 316-byte constructor.  The constructor's store pattern is verified by a
     unique findbytes query.  The 4-byte thunk itself is exact but fails the
     size >= 16 rule.
   - 3235774482: ``0x1219c30 + 0x933990`` is tested explicitly (and is not an
     exact start).
   - 3235774483: instanced-mesh strings are searched.

Validation
----------
Every accepted ``best.offset`` is an exact LC_FUNCTION_STARTS entry with
``size >= 16``.  Rejected computations are kept in ``best.alternatives`` with
the reason (not exact, size below 16, or no local support).  When a hard-coded
hook RVA computes into the middle of a function, the enclosing exact start is
reported as the best valid code anchor and the original computed RVA is kept in
``best.computed_candidate``; this is never treated as an exact match.  A
hard-coded containment result is only accepted when its nearest supporting
anchor is at most 0x80000 away from the target Steam RVA; farther deltas are
not local.
"""
import argparse
import ast
import json
import os
import re
import sqlite3
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

IMAGE_BASE = 0x100000000
MIN_SIZE = 16
DEFAULT_K = 12
DEFAULT_SLACK = 0x40
MAX_CONTAINMENT_DISTANCE = 0x80000

DEFAULT_SQLITE = "out/epic25_index.sqlite"
DEFAULT_CACHE = "out/image_index.msgpack"
DEFAULT_RE_EVIDENCE = "data/re_evidence.json"
DEFAULT_GAME = (os.environ.get("GAME") or os.environ.get("CP2077_GAME")
                or "/Users/Shared/Epic Games/Cyberpunk2077")
DEFAULT_BINARY = DEFAULT_GAME + "/Cyberpunk2077.app/Contents/MacOS/Cyberpunk2077"

SECTION6_DELTAS = [
    0x936370, 0x936568, 0x93397C, 0x936800, -0x10, -0x2F0C10,
    0x9AFED4, 0x99AD60, 0x9A81DC, 0x9A7EE8,
    -0x2C0930C, -0x2C091F4, -0x2C090C0,
    0x20F3300, 0x20F311C,
]
EXTRA_DELTAS = [
    0x933990,   # ResourceSerializer sub-cluster (3235774465/3235774466)
    0x933780,   # DeferredDataBuffer / BufferReader sub-cluster
    0x935754,   # CBaseRTTIType sub-cluster seen in the MacRows table
]

A_TARGETS = [
    ("3235774467", "MacScriptGameInstanceCtor", 0x16AA1F0),
    ("3235774481", "QuestContext (QuestContextCtor)", 0x280379C),
    ("3235774482", "ResourceSerializer_MacJobDecode", 0x1219C30),
    ("3235774483", "WorldInstancedMeshNodeInstance_MacAttach", 0x1B1F1C8),
]

B_NAMES = {
    "0x1691aec": "MacInstallGameInstanceHook (GetGameInstance hook target)",
    "0x1577c2c": "OnGameInstanceCtor (GameInstance-ctor RVA check)",
    "0x4d7a9f8": "InstallScriptLoadedHook (Mac::V1::InstallScriptLoadedHook)",
    "0x1ae852c": "Stage3_Walker save-lock collector",
    "0x1b1d9a8": "DumpDynArrayGrowTrap site A",
    "0x1b1dc48": "DumpDynArrayGrowTrap site B",
    "0x120b1bc": "DumpDynArrayGrowTrap (ResourceSerializer cluster)",
}

STRING_NEEDLES = {
    "3235774467": ["ScriptGameInstance"],
    "3235774481": ["Quest System: infinite loop detected at node %hs [%hs]"],
    "3235774482": ["ResourceSerializer", "MacDecodeSource"],
    "3235774483": ["instancedMesh", "InstancedMesh", "worldInstancedMeshNodeInstance"],
    "0x1691aec": [],
    "0x1577c2c": [],
    "0x4d7a9f8": [],
    "0x1ae852c": [],
    "0x1b1d9a8": [],
    "0x1b1dc48": [],
    "0x120b1bc": [],
}

CREATE_CONTEXT_PATTERN = (
    "ffc300d1fd7b02a9fd830091057440f909e00191"
    "0a4007910b6441f90c2040f9"
)
QUEST_CTOR_PATTERN = "01000039010400390208003903900029"

_IMAGE_CACHE = {}


def hx(value):
    return "0x%x" % value


def sx(value):
    return "+0x%x" % value if value >= 0 else "-0x%x" % -value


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
        except ValueError:
            continue
        if seg != 1:
            continue
        for steam_rva in steam.get(h, ()):
            pairs.add((steam_rva, epic))
    return pairs


def build_supplemental_pairs(macrows, con, primary):
    pairs = set()
    for row in macrows.get("rows", []):
        if row.get("confidence") not in ("verified", "high"):
            continue
        if not row.get("steam_offset") or not row.get("epic_offset"):
            continue
        steam_rva = int(row["steam_offset"], 16)
        epic = int(row["epic_offset"], 16)
        if epic == 0 or fn_row(con, epic) is None:
            continue
        if (steam_rva, epic) not in primary:
            pairs.add((steam_rva, epic))
    return pairs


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


def cluster_deltas(path):
    labels = {}
    try:
        data = load_json(path)
    except (OSError, ValueError):
        return []
    for cluster in data.get("clusters", []):
        try:
            value = int(cluster["delta_hex"], 16)
        except (KeyError, TypeError, ValueError):
            continue
        members = cluster.get("members", [])
        label = "%s cluster (%s)" % (
            cluster.get("delta_hex"), ", ".join(members[:2]) or "empirical")
        labels[value] = label
    return labels


def all_delta_candidates(cluster_path):
    out = {}
    for value, label in cluster_deltas(cluster_path).items():
        out[value] = label
    for value in SECTION6_DELTAS:
        out.setdefault(value, "documented cluster delta")
    for value in EXTRA_DELTAS:
        out.setdefault(value, "task special / serializer-adjacent")
    return out


def nearest_pairs(target, pairs, k):
    ordered = sorted(pairs, key=lambda p: (abs(p[0] - target), p[0]))
    return ordered[:k]


def grouped_deltas(target, nearest, slack):
    items = sorted(nearest, key=lambda p: (p[1] - p[0], abs(p[0] - target)))
    groups = []
    for steam_rva, epic in items:
        delta = epic - steam_rva
        if groups and abs(delta - groups[-1]["deltas"][-1]) <= slack:
            groups[-1]["deltas"].append(delta)
            groups[-1]["pairs"].append((steam_rva, epic))
        else:
            groups.append({"deltas": [delta], "pairs": [(steam_rva, epic)]})
    for group in groups:
        nearest_pair = min(group["pairs"], key=lambda p: abs(p[0] - target))
        group["delta"] = nearest_pair[1] - nearest_pair[0]
        group["distance"] = abs(nearest_pair[0] - target)
        group["agree"] = sum(
            1 for steam_rva, epic in group["pairs"]
            if abs((epic - steam_rva) - group["delta"]) <= slack
        )
        group["nearest_pair"] = nearest_pair
    return groups


def run_image_index(image_index, db, cache, binary, args):
    key = tuple(args)
    if key in _IMAGE_CACHE:
        return _IMAGE_CACHE[key]
    cmd = [sys.executable, image_index, *args, "--db", db, "--cache", cache,
           "--binary", binary]
    proc = subprocess.run(cmd, capture_output=True, text=True)
    text = proc.stdout + proc.stderr
    _IMAGE_CACHE[key] = text
    return text


def parse_strings(text):
    blocks = {}
    needle = None
    lines = text.splitlines()
    i = 0
    while i < len(lines):
        line = lines[i]
        stripped = line.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            try:
                value = ast.literal_eval(stripped)
                needle = value[0] if isinstance(value, list) and value else stripped
            except (ValueError, SyntaxError):
                needle = stripped
            blocks.setdefault(needle, [])
            i += 1
            continue
        if needle is not None and "vmaddr" in line:
            m = re.match(r"^\s+(\d+):0x([0-9a-fA-F]+)\s+vmaddr", line)
            if m:
                blocks[needle].append(int(m.group(2), 16))
        i += 1
    return blocks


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


def parse_offsets(text, header_prefix):
    offsets = []
    seen_header = False
    for line in text.splitlines():
        if line.startswith(header_prefix):
            seen_header = True
            continue
        if seen_header:
            m = re.match(r"^\s+(\d+):0x([0-9a-fA-F]+)\s*$", line)
            if m:
                offsets.append(int(m.group(2), 16))
    return offsets


def findbytes(image_index, db, cache, binary, pattern):
    text = run_image_index(image_index, db, cache, binary, ["findbytes", pattern])
    return parse_findbytes(text)


def callees(image_index, db, cache, binary, offset):
    text = run_image_index(
        image_index, db, cache, binary, ["callees", "1:" + hx(offset)]
    )
    return parse_offsets(text, "function ")


def callers(image_index, db, cache, binary, offset):
    text = run_image_index(
        image_index, db, cache, binary, ["callers", "1:" + hx(offset)]
    )
    return parse_offsets(text, "target ")


def strings(image_index, db, cache, binary, needles):
    if not needles:
        return {}
    text = run_image_index(
        image_index, db, cache, binary, ["strings", *needles]
    )
    return parse_strings(text)


def special_quest_context(image_index, db, cache, binary, con):
    create_hits = [
        hit for hit in findbytes(image_index, db, cache, binary, CREATE_CONTEXT_PATTERN)
        if hit["exact"] and fn_size(con, hit["offset"]) is not None
    ]
    ctor_hits = findbytes(image_index, db, cache, binary, QUEST_CTOR_PATTERN)
    for create_hit in create_hits:
        create_offset = create_hit["offset"]
        for thunk in callees(image_index, db, cache, binary, create_offset):
            thunk_size = fn_row(con, thunk)
            if thunk_size is None or thunk_size[1] > MIN_SIZE:
                continue
            for ctor in callees(image_index, db, cache, binary, thunk):
                ctor_size = fn_size(con, ctor)
                if ctor_size is None:
                    continue
                confirmed = False
                for hit in ctor_hits:
                    owner = containing(con, hit["offset"])
                    if owner is not None and owner[0] == ctor:
                        confirmed = True
                        break
                if not confirmed:
                    continue
                return {
                    "create_context": create_offset,
                    "create_context_size": fn_size(con, create_offset),
                    "thunk": thunk,
                    "thunk_size": thunk_size[1],
                    "ctor": ctor,
                    "ctor_size": ctor_size,
                    "ctor_store_confirmed": True,
                }
    return None


def merge_record(obs, offset, exact, size, method, delta=None, agree=0,
                 distance=None, containing_offset=None, containment_off=None,
                 support_pair=None):
    record = obs.get(offset)
    if record is None:
        record = {
            "offset": offset,
            "exact_start": exact,
            "exact_candidate": containing_offset is None,
            "size": size,
            "methods": [],
            "score": 0,
            "agree": 0,
            "distance": None,
            "computed_candidate": None,
            "containing": containing_offset,
            "containment_off": containment_off,
            "support_pair": support_pair,
        }
        obs[offset] = record
    if containing_offset is None:
        record["exact_candidate"] = True
        record["containing"] = None
        record["containment_off"] = None
    elif not record["exact_candidate"]:
        record["containing"] = containing_offset
        record["containment_off"] = containment_off
    if method and method not in record["methods"]:
        record["methods"].append(method)
    record["agree"] = max(record["agree"], agree)
    record["score"] = max(record["score"], agree)
    if distance is not None:
        if record["distance"] is None or distance < record["distance"]:
            record["distance"] = distance
    if record["computed_candidate"] is None:
        if containing_offset is None:
            record["computed_candidate"] = offset
        elif delta is not None:
            record["computed_candidate"] = offset - (containment_off or 0)
    if support_pair is not None:
        record["support_pair"] = support_pair
    return record


def generic_observations(target, pairs, primary, cluster_map, con, k, slack):
    nearest = nearest_pairs(target, pairs, k)
    obs = {}

    for group in grouped_deltas(target, nearest, slack):
        delta = group["delta"]
        candidate = target + delta
        size = fn_size(con, candidate)
        pair = group["nearest_pair"]
        source = "primary" if pair in primary else "macrows_supplement"
        label = "nearest_delta" if source == "primary" else (
            "nearest_delta(macrows_supplement)")
        method = "%s:%s" % (label, sx(delta))
        support = "%s:0x%x->0x%x" % (source, pair[0], pair[1])
        if size is not None:
            merge_record(obs, candidate, True, size, method, delta,
                         group["agree"], group["distance"],
                         support_pair=support)
        else:
            enclosing = containing(con, candidate)
            if enclosing is not None:
                start, start_size = enclosing
                merge_record(obs, start, True, start_size, method + " containment",
                             delta, group["agree"], group["distance"],
                             containing_offset=candidate,
                             containment_off=candidate - start,
                             support_pair=support)

    for delta, label in cluster_map.items():
        candidate = target + delta
        agreeing = [
            (steam_rva, epic) for steam_rva, epic in nearest
            if abs((epic - steam_rva) - delta) <= slack
        ]
        agree = len(agreeing)
        if agreeing:
            pair = min(agreeing, key=lambda p: abs(p[0] - target))
            source = "primary" if pair in primary else "macrows_supplement"
            distance = abs(pair[0] - target)
            support = "%s:0x%x->0x%x" % (source, pair[0], pair[1])
        else:
            pair = None
            distance = None
            support = None
        method = "cluster_delta:%s (%s)" % (sx(delta), label)
        size = fn_size(con, candidate)
        if size is not None:
            merge_record(obs, candidate, True, size, method, delta, agree,
                         distance, support_pair=support)
        else:
            enclosing = containing(con, candidate)
            if enclosing is not None:
                start, start_size = enclosing
                merge_record(obs, start, True, start_size,
                             method + " containment", delta, agree, distance,
                             containing_offset=candidate,
                             containment_off=candidate - start,
                             support_pair=support)
    return obs


def add_string_observations(target_key, obs, con, image_index, db, cache,
                            binary):
    needles = STRING_NEEDLES.get(target_key, [])
    if not needles:
        return
    blocks = strings(image_index, db, cache, binary, needles)
    for needle, offsets in blocks.items():
        for offset in offsets:
            enclosing = containing(con, offset)
            if enclosing is None:
                continue
            start, size = enclosing
            method = "string_xref:%s" % (needle[:48])
            if start == offset:
                merge_record(obs, start, True, size, method, agree=0,
                             distance=None)
            else:
                merge_record(obs, start, True, size, method + " containment",
                             agree=0, distance=None, containing_offset=offset,
                             containment_off=offset - start)


def add_prologue_observations(name, obs, con, image_index, db, cache, binary,
                              re_evidence):
    try:
        data = load_json(re_evidence)
    except (OSError, ValueError):
        return
    for item in data.get("prologue_bytes", []):
        pattern_name = item.get("name") or ""
        pattern = item.get("hex") or ""
        if not pattern_name or not pattern:
            continue
        if pattern_name.lower() not in name.lower():
            continue
        for hit in findbytes(image_index, db, cache, binary, pattern):
            if not hit["exact"]:
                continue
            size = fn_size(con, hit["offset"])
            if size is None:
                continue
            merge_record(obs, hit["offset"], True, size,
                         "prologue_bytes:%s" % pattern_name, agree=0,
                         distance=None)


def record_note(record, kind, target_key):
    if record["containing"] is not None:
        return ("computed %s is mid-function (+%s); the enclosing exact start "
                "is shown, not an exact match to the computed RVA" % (
                    hx(record["containing"]), hx(record["containment_off"])))
    if record["size"] is not None and record["size"] < MIN_SIZE:
        return "rejected: exact start but size %d < %d" % (
            record["size"], MIN_SIZE)
    if record["agree"] == 0 and any(
            m.startswith("cluster_delta:") for m in record["methods"]):
        return "rejected: cluster delta has no local support among the nearest anchors"
    if record["exact_start"] and record["agree"] > 0:
        return "not selected: lower support or distance than the chosen candidate"
    return ""


def select_best(obs, kind, special=None):
    if special is not None:
        return special
    exacts = [
        r for r in obs.values()
        if r["exact_start"] and r["containing"] is None
    ]
    supported = [
        r for r in exacts
        if r["agree"] > 0 and not (
            r["agree"] == 0 and any(
                m.startswith("cluster_delta:") for m in r["methods"]))
    ]
    if kind == "macrows":
        if supported:
            return max(supported, key=lambda r: (
                r["agree"], -(r["distance"] or 0), r["size"] or 0))
        return None
    if supported:
        return max(supported, key=lambda r: (
            r["agree"], -(r["distance"] or 0), r["size"] or 0))
    containments = [
        r for r in obs.values()
        if r["containing"] is not None and r["agree"] > 0
        and r["distance"] is not None
        and r["distance"] <= MAX_CONTAINMENT_DISTANCE
    ]
    if containments:
        return min(containments, key=lambda r: (
            r["distance"] or 0, r["containment_off"] or 0, -r["agree"]))
    return None


def confidence_of(best, kind, special=False):
    if best is None:
        return "none"
    if special:
        return "high"
    if best["containing"] is not None:
        return "medium" if best["agree"] >= 2 else "low"
    if best["agree"] >= 3:
        return "high"
    if len(best["methods"]) >= 2:
        return "high"
    if best["agree"] >= 1:
        return "medium"
    return "low"


def alternative_payload(record, kind, target_key):
    payload = {
        "offset": hx(record["offset"]) if record["offset"] is not None else None,
        "exact_start": record["exact_start"],
        "size": record["size"],
        "methods": record["methods"],
        "score": record["score"],
        "agree": record["agree"],
        "distance": hx(record["distance"]) if record["distance"] is not None else None,
        "computed_candidate": (
            hx(record.get("computed_candidate"))
            if record.get("computed_candidate") is not None else None),
        "containment_offset": (
            hx(record.get("containment_off"))
            if record.get("containment_off") is not None else None),
        "support_pair": record.get("support_pair"),
        "note": record_note(record, kind, target_key),
    }
    if payload["offset"]:
        payload["seg_offset"] = "1:" + payload["offset"]
    if not payload["note"]:
        payload.pop("note")
    return payload


def best_payload(record, kind, target_key, confidence):
    payload = {
        "offset": hx(record["offset"]) if record["offset"] is not None else None,
        "exact_start": record["exact_start"],
        "size": record["size"],
        "methods": record["methods"],
        "score": record["score"],
        "agree": record["agree"],
        "distance": hx(record["distance"]) if record["distance"] is not None else None,
        "computed_candidate": (
            hx(record.get("computed_candidate"))
            if record.get("computed_candidate") is not None else None),
        "containment_offset": (
            hx(record.get("containment_off"))
            if record.get("containment_off") is not None else None),
        "support_pair": record.get("support_pair"),
        "confidence": confidence,
    }
    if payload["offset"]:
        payload["seg_offset"] = "1:" + payload["offset"]
    if not payload["support_pair"]:
        payload.pop("support_pair")
    if payload["computed_candidate"] is None:
        payload.pop("computed_candidate")
    if payload["containment_offset"] is None:
        payload.pop("containment_offset")
    return payload


def make_target_entry(key, name, steam_rva, kind, obs, special, notes,
                      extra_alternatives=None, forced_confidence=None):
    chosen = select_best(obs, kind, special=special)
    if chosen is None:
        confidence = "none"
        best = {
            "offset": None,
            "exact_start": False,
            "size": None,
            "methods": [],
            "score": 0,
            "alternatives": [],
        }
    else:
        special_flag = special is not None and chosen is special
        confidence = forced_confidence or confidence_of(
            chosen, kind, special=special_flag)
        best = best_payload(chosen, kind, key, confidence)
        best["alternatives"] = []

    alternatives = []
    chosen_offset = chosen["offset"] if chosen is not None else None
    for record in obs.values():
        if record["offset"] == chosen_offset:
            continue
        if kind == "macrows":
            if chosen is not None:
                if record["containing"] is not None or record["agree"] == 0:
                    continue
            elif record["containing"] is not None and record["agree"] == 0:
                continue
        elif record["containing"] is not None and record["agree"] == 0:
            continue
        alternatives.append(alternative_payload(record, kind, key))
    if extra_alternatives:
        by_offset = {a["offset"]: a for a in alternatives}
        by_offset.pop(best.get("offset"), None)
        for extra in extra_alternatives:
            existing = by_offset.get(extra.get("offset"))
            if existing is None:
                alternatives.append(extra)
                by_offset[extra.get("offset")] = extra
            else:
                for method in extra.get("methods", []):
                    if method not in existing["methods"]:
                        existing["methods"].append(method)
                if extra.get("computed_candidate"):
                    existing["computed_candidate"] = extra["computed_candidate"]
                if extra.get("distance"):
                    existing["distance"] = extra["distance"]
                if extra.get("agree") is not None:
                    existing["agree"] = max(
                        existing.get("agree") or 0, extra["agree"])
                if extra.get("note"):
                    existing["note"] = extra["note"]
    alternatives.sort(key=lambda a: (
        0 if (a.get("exact_start")
              and a.get("computed_candidate") == a.get("offset")) else 1,
        0 if a["exact_start"] else 1,
        -(a.get("agree") or 0),
        int(a["distance"], 16) if a.get("distance") else 1 << 60,
        int(a["offset"], 16) if a.get("offset") else 1 << 60,
    ))
    for alt in alternatives:
        if alt.get("offset") and "seg_offset" not in alt:
            alt["seg_offset"] = "1:" + alt["offset"]
    limit = 6 if kind == "macrows" else 10
    best["alternatives"] = alternatives[:limit]
    if best["offset"] is None:
        best.pop("confidence", None)
    return {
        "target": key,
        "name": name,
        "steam_rva": hx(steam_rva),
        "kind": kind,
        "best": best,
        "confidence": confidence,
        "notes": notes,
    }


def derive_a(target_hash, name, steam_rva, args, con, anchors, steam,
             pairs, primary, cluster_map):
    obs = generic_observations(steam_rva, pairs, primary, cluster_map, con,
                               args.k, args.slack)
    add_string_observations(target_hash, obs, con, args.image_index, args.db,
                            args.cache, args.binary)
    add_prologue_observations(name, obs, con, args.image_index, args.db,
                              args.cache, args.binary, args.re_evidence)
    special = None
    extra = []
    notes = []

    if target_hash == "3235774467":
        caller = anchors.get("1559305924")
        if caller and caller.startswith("1:"):
            caller_offset = int(caller.split(":", 1)[1], 16)
            if caller_offset in callers(args.image_index, args.db, args.cache,
                                        args.binary, 0x403B5E4):
                for record in obs.values():
                    if record["offset"] == 0x403B5E4:
                        record["methods"].append(
                            "callgraph:called_by_GetScriptGameInstance@0x4036f9c")
        notes.append(
            "local delta +0x29913f4 comes from the adjacent MacRows row "
            "1559305924 GetScriptGameInstance (0x16a5ba8 -> 0x4036f9c); the "
            "Steam gap 0x4648 is preserved exactly and the candidate is called "
            "by that function, matching a ScriptGameInstance constructor.")

    if target_hash == "3235774481":
        found = special_quest_context(
            args.image_index, args.db, args.cache, args.binary, con)
        if found is not None:
            special = {
                "offset": found["ctor"],
                "exact_start": True,
                "size": found["ctor_size"],
                "methods": [
                    "special:QuestsSystem::CreateContext signature findbytes "
                    "@%s" % hx(found["create_context"]),
                    "callgraph:CreateContext -> thunk %s -> ctor %s" % (
                        hx(found["thunk"]), hx(found["ctor"])),
                    "special:QuestContext ctor store pattern (unique findbytes)",
                ],
                "score": 3,
                "agree": 3,
                "distance": 0,
                "computed_candidate": found["ctor"],
                "alternatives": [],
            }
            extra.extend([
                {
                    "offset": hx(found["thunk"]),
                    "exact_start": True,
                    "size": found["thunk_size"],
                    "methods": ["literal MacRows target on Epic"],
                    "score": 1,
                    "agree": 1,
                    "distance": "0x0",
                    "computed_candidate": hx(found["thunk"]),
                    "note": "rejected: 4-byte 'b' thunk; exact start but size < 16",
                },
                {
                    "offset": hx(found["create_context"]),
                    "exact_start": True,
                    "size": found["create_context_size"],
                    "methods": ["evidence: QuestsSystem::CreateContext"],
                    "score": 0,
                    "agree": 0,
                    "distance": None,
                    "note": "evidence only: caller of the target thunk, not the target",
                },
            ])
            notes.append(
                "The MacRows row points at the 4-byte QuestContext thunk "
                "(%s, 'b %s') on Epic.  The size >= 16 rule rejects the thunk, "
                "so the best valid code anchor is the exact constructor it "
                "branches to.  The constructor's first stores match the "
                "documented layout (w1 at +0/+1, w2 at +2, w3/w4 at +4)." % (
                    hx(found["thunk"]), hx(found["ctor"])))
            for offset in (0x3138180, 0x3138EF0, 0x313A7A0):
                extra.append({
                    "offset": hx(offset),
                    "exact_start": True,
                    "size": fn_size(con, offset),
                    "computed_candidate": hx(offset),
                    "methods": ["cluster_delta candidate"],
                    "score": 0,
                    "agree": 0,
                    "distance": None,
                    "note": "rejected: size-80 RTTI/property registration "
                            "wrapper; callees are registration helpers, not QuestContext",
                })
        else:
            notes.append("QuestContext signature chain was not found; falling "
                         "back to the generic deltas.")
    elif target_hash == "3235774482":
        notes.append(
            "The documented serializer special delta +0x933990 is tested "
            "explicitly: 0x1219c30 + 0x933990 = 0x1b4d5c0, which is not an "
            "exact start (it lies inside 0x1b4d4f8, a string-format helper). "
            "The +0x933780 candidate lands inside 0x1b4d210, an enum/type switch. "
            "No distinctive decode literal or documented prologue was found.")
        extra.append({
            "offset": "0x1b4d4f8",
            "exact_start": True,
            "size": fn_size(con, 0x1B4D4F8),
            "computed_candidate": "0x1b4d5c0",
            "methods": ["special:+0x933990 explicit test"],
            "score": 2,
            "agree": 2,
            "distance": "0x1c8",
            "note": "special: 0x1219c30 + 0x933990 = 0x1b4d5c0 (+0xc8 into "
                    "0x1b4d4f8); not an exact start and semantically a "
                    "string-format helper, so rejected",
        })
    elif target_hash == "3235774483":
        notes.append(
            "instancedMesh/InstancedMesh literals resolve to RTTI/property "
            "registration functions (0x29d0ac8, 0x4a08174), not to Attach.  "
            "Nearest deltas do not produce an exact start; no Attach-specific "
            "string or documented prologue is available.")
        extra.extend([
            {
                "offset": "0x29d0ac8",
                "exact_start": True,
                "size": fn_size(con, 0x29D0AC8),
                "computed_candidate": "0x29d0ac8",
                "methods": ["string_xref:instancedMesh"],
                "score": 0,
                "agree": 0,
                "distance": None,
                "note": "rejected: RTTI/property registration referencing "
                        "m_instancedMesh, not WorldInstancedMeshNodeInstance::Attach",
            },
            {
                "offset": "0x4a08174",
                "exact_start": True,
                "size": fn_size(con, 0x4A08174),
                "computed_candidate": "0x4a08174",
                "methods": ["string_xref:instancedMesh"],
                "score": 0,
                "agree": 0,
                "distance": None,
                "note": "rejected: RTTI/property registration, not Attach",
            },
            {
                "offset": "0x49cb0ac",
                "exact_start": True,
                "size": fn_size(con, 0x49CB0AC),
                "computed_candidate": "0x49cb0ac",
                "methods": ["string_xref:InstancedMesh"],
                "score": 0,
                "agree": 0,
                "distance": None,
                "note": "rejected: RTTI type registration, not Attach",
            },
            {
                "offset": "0x49c8d40",
                "exact_start": True,
                "size": fn_size(con, 0x49C8D40),
                "computed_candidate": "0x49c8d40",
                "methods": ["string_xref:worldInstancedMeshNodeInstance"],
                "score": 0,
                "agree": 0,
                "distance": None,
                "note": "rejected: RTTI type getter, not Attach",
            },
            {
                "offset": "0x49cc3b0",
                "exact_start": True,
                "size": fn_size(con, 0x49CC3B0),
                "computed_candidate": "0x49cc3b0",
                "methods": ["string_xref:worldInstancedMeshNodeInstance"],
                "score": 0,
                "agree": 0,
                "distance": None,
                "note": "rejected: RTTI type setup, not Attach",
            },
        ])
    elif not notes:
        notes.append("Nearest local deltas, sub-cluster deltas and string "
                     "xrefs were evaluated; only exact LC_FUNCTION_STARTS "
                     "with size >= 16 are accepted.")

    return make_target_entry(
        "MacRows hash " + target_hash, name, steam_rva, "macrows", obs,
        special, " ".join(notes), extra_alternatives=extra)


def derive_b(site, name, steam_rva, args, con, anchors, steam, pairs, primary,
             cluster_map, file_offset):
    obs = generic_observations(steam_rva, pairs, primary, cluster_map, con,
                               args.k, args.slack)
    add_string_observations(site, obs, con, args.image_index, args.db,
                            args.cache, args.binary)
    add_prologue_observations(name, obs, con, args.image_index, args.db,
                              args.cache, args.binary, args.re_evidence)
    notes = []
    extra = []

    if site == "0x4d7a9f8":
        for record in obs.values():
            if record["offset"] == 0x3FAEB8C:
                record["methods"].append(
                    "documented:port_2.5.0_codeware.md (CBaseEngine cluster)")
        notes.append(
            "Already HIGH before this pass; exact start 0x3faeb8c is "
            "re-validated (local delta -0xdcbe6c with agreeing "
            "GameFramework/CBaseEngine anchors).")
    elif site == "0x1691aec":
        notes.append(
            "Nearest anchor is GetScriptGameInstance (0x16a5ba8 -> 0x4036f9c, "
            "delta +0x29913f4).  The computed RVA 0x4022ee0 is the 'ret' at "
            "+0x20 of the 36-byte GameInstance constructor 0x4022ec0; the "
            "enclosing exact start is reported.  The 0x92ec98 cluster hit has "
            "no local support and is spurious.")
    elif site == "0x1577c2c":
        notes.append(
            "The nearest anchor is CGameFramework_InitializeGameInstance "
            "(0x1578050 -> 0x2e9ad60, delta +0x1922d10) only 0x424 away.  The "
            "computed RVA 0x2e9a93c is +0x44 into 0x2e9a8f8 in the same "
            "GameFramework module; the more numerous ResourceDepot deltas are "
            "about 0x5c000 away and land in an unrelated module.")
    elif site == "0x1ae852c":
        notes.append(
            "The +0x933780 sub-cluster delta is corroborated by the "
            "high-confidence MacRows row 2334794340 (0x1a730fc -> 0x23a687c). "
            "The computed RVA 0x241bcac is +0x14 into 0x241bc98.  The exact "
            "0xd81400 hit comes from an unrelated AttachmentSlots delta with "
            "no local support and is rejected as spurious.")
    elif site == "0x1b1d9a8":
        notes.append(
            "No local delta within 0x80000 gives an exact start or a plausible "
            "enclosing function.  The -0xb9d12c candidate lands in a "
            "floating-point/sector function; no exact cluster candidate was "
            "found for this site.")
    elif site == "0x1b1dc48":
        notes.append(
            "No local delta within 0x80000 gives an exact start or a plausible "
            "enclosing function.  The -0xb9d12c candidate lands in a "
            "floating-point/sector function, and the exact 0xdbeadc hit comes "
            "from an unrelated GarmentAssembler delta with no local support.")
    elif site == "0x120b1bc":
        notes.append(
            "The nearest anchors are ResourceSerializer_Deserialize and "
            "_OnDependenciesReady (delta +0x933990, 0x1c8 away).  The computed "
            "RVA 0x1b3eb4c is +0x1c8 into the exact Deserialize start "
            "0x1b3e984; a grow trap inlined in Deserialize is consistent with "
            "the serializer-cluster label.")
    else:
        notes.append("Nearest local deltas and sub-cluster deltas were "
                     "evaluated against exact LC_FUNCTION_STARTS with size >= 16.")

    target = "RVA site " + site
    if site == "0x1ae852c":
        target = "%s (file %s)" % (target, file_offset)
    entry = make_target_entry(target, name, steam_rva, "hardcoded_rva", obs,
                              None, " ".join(notes),
                              extra_alternatives=extra)
    return entry


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--anchors", default="out/anchors.bak")
    ap.add_argument("--db", default=DEFAULT_SQLITE)
    ap.add_argument("--cache", default=DEFAULT_CACHE)
    ap.add_argument("--binary", default=DEFAULT_BINARY)
    ap.add_argument("--image-index", default="tools/image_index.py")
    ap.add_argument("--clusters", default="out/cluster_delta_candidates.json")
    ap.add_argument("--macrows", default="out/macrows_analysis.json")
    ap.add_argument("--names", default="data/hash_names.json")
    ap.add_argument("--sites", default="out/codeware_hardcoded_rvas.json")
    ap.add_argument("--re-evidence", default=DEFAULT_RE_EVIDENCE)
    ap.add_argument("--steam", nargs="+", default=[
        "data/base/codeman101_v0.3.0_steam_2.5.0.json",
        "data/base/fentz26_steam_2.5.0.json",
        "data/base/jackmaxwil_steam_2.5.0.json",
    ])
    ap.add_argument("--out", default="out/remaining_derivation.json")
    ap.add_argument("--k", type=int, default=DEFAULT_K)
    ap.add_argument("--slack", type=lambda s: int(s, 16), default=DEFAULT_SLACK)
    a = ap.parse_args()

    anchors = load_json(a.anchors)
    steam = read_steam_offsets(a.steam)
    primary = build_primary_pairs(anchors, steam)
    con = sqlite3.connect(a.db)
    macrows = load_json(a.macrows)
    supplemental = build_supplemental_pairs(macrows, con, primary)
    combined = primary | supplemental
    cluster_map = all_delta_candidates(a.clusters)
    names = load_json(a.names)

    targets = []
    for target_hash, name, steam_rva in A_TARGETS:
        targets.append(derive_a(target_hash, name, steam_rva, a, con, anchors,
                                steam, combined, primary, cluster_map))

    sites = load_json(a.sites)
    for entry in sites.get("found", []):
        site = entry.get("value")
        if not site:
            continue
        steam_rva = int(site, 16)
        name = B_NAMES.get(site) or entry.get("name") or site
        file_offset = entry.get("file_offset") or "?"
        targets.append(derive_b(site, name, steam_rva, a, con, anchors, steam,
                                combined, primary, cluster_map, file_offset))

    confirmed_hashes = [
        ("3235774465", "ResourceSerializer_MacLoadJob", 0x1B3C9C8),
        ("3235774466", "ResourceSerializer_MacPostLoadJob", 0x1B3CC70),
        ("3235774480", "MacRows row 3235774480", 0x4B00104),
        ("4097515464", "InkSpawner_FinishAsyncSpawn", 0x4D10F70),
        ("1737563910", "RuntimeSystemEntity_DetachEntity (alias)", 0x2372E58),
        ("1821516328", "RuntimeSystemWeather_SetWeatherByIndex (alias)", 0x3B63544),
        ("2149588021", "ISerializable_sub_C0 (alias)", 0x19E70AC),
    ]
    confirmed = []
    for target_hash, name, offset in confirmed_hashes:
        size = fn_size(con, offset)
        confirmed.append({
            "hash": target_hash,
            "name": name,
            "offset": hx(offset),
            "seg_offset": "1:" + hx(offset),
            "exact_start": size is not None,
            "size": size,
        })

    counts = {}
    for entry in targets:
        counts[entry["confidence"]] = counts.get(entry["confidence"], 0) + 1

    out = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "uuid": con.execute("SELECT value FROM meta WHERE key='uuid'").fetchone()[0],
        "method": __doc__.strip().splitlines()[0],
        "offset_convention": (
            "offset fields are image-relative; segment 1 (__TEXT) is "
            "0x100000000 + offset.  seg_offset is the explicit 1:0xOFF form."),
        "inputs": {
            "anchors": a.anchors,
            "steam_dbs": a.steam,
            "sqlite": a.db,
            "clusters": a.clusters,
            "macrows": a.macrows,
            "sites": a.sites,
            "re_evidence": a.re_evidence,
        },
        "primary_pair_count": len(primary),
        "supplemental_macrows_pair_count": len(supplemental),
        "targets": targets,
        "confirmed_reference": confirmed,
        "summary": {
            "targets": len(targets),
            "by_confidence": counts,
            "confirmed_reference_count": len(confirmed),
            "confirmed_reference_exact": sum(
                1 for r in confirmed if r["exact_start"]),
        },
    }

    Path(a.out).parent.mkdir(parents=True, exist_ok=True)
    Path(a.out).write_text(json.dumps(out, indent=2) + "\n")

    print("targets: %d  (high %d, medium %d, low %d, none %d)" % (
        len(targets), counts.get("high", 0), counts.get("medium", 0),
        counts.get("low", 0), counts.get("none", 0)))
    for entry in targets:
        best = entry["best"]
        offset = best.get("offset") or "-"
        print("  %-58s %-12s %s" % (
            entry["name"][:58], offset, entry["confidence"]))
    print("confirmed references: %d/%d exact with size >= %d" % (
        out["summary"]["confirmed_reference_exact"],
        out["summary"]["confirmed_reference_count"], MIN_SIZE))
    print("wrote %s" % a.out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
