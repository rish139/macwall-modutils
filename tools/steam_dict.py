#!/usr/bin/env python3
"""Build the Steam 2.5 value dictionary: out/steam_values.json.

  steam_dict.py [--out PATH] [--no-docs] [--no-source] [--no-nm] [--check]
                [--seed N] [--spot N] [-q]

What it unions:

  db      the 3 data/base/*.json Steam DBs plus data/backup/steam_db.original.json
          (a `verified: true` value beats an unverified one; `0x0` = unknown)
  docs    tools/re_docs.py evidence (data/re_evidence.json): names, and
          *corroboration* of a DB value -- never a brand new Steam key
  source  Steam RVA literals in out/codeware-src*/macos/**, out/cet-src/** and
          upstream/**: a literal counts only when the nearest Steam/Epic marker
          on its own line is "Steam"; tagged `source-comment` / `source-code`
          (plus `source-if0` inside an `#if 0` block)
  nm      names from the Epic binary index `symbols` table at each verified Epic
          anchor (`name_nm`, a cross-check only)

Precision rules (a false "steam-residual" verdict in lane C costs a boot, so
recall is traded away deliberately):

  * every candidate is normalised to an image-relative __TEXT RVA; segment 2/3
    keys and page-0 noise are dropped
  * a candidate equal to a *verified* Epic anchor offset is dropped as an Epic
    address, and the drop is reported under stats.source_rejected
  * doc evidence is accepted only when the value already has DB support for the
    same hash, or when the doc row is a clean two-offset pair with the Epic DB
    value for that hash; every rejected doc value is still listed under
    `doc_unconfirmed` so nothing is lost silently
  * conflicted hashes/values are resolved by votes (then verified, then DB
    priority) but both sides are kept in the artifact and reported

Exit codes: 0 ok, 1 real failure (bad input, empty dictionary, failed check).
"""
from __future__ import annotations

import argparse
import collections
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import steamdict as sd  # noqa: E402

SCHEMA = 1

SOURCE_TREES = [
    ("out/codeware-src*/macos", "codeware"),
    ("out/cet-src", "cet"),
    ("upstream", "upstream"),
]
SOURCE_EXT = {".hpp", ".h", ".hh", ".hxx", ".cpp", ".cc", ".cxx", ".c", ".inc",
              ".ipp", ".ixx", ".mm", ".m"}
MAX_FILE_BYTES = 4 * 1024 * 1024

HEX_RE = re.compile(r"(?<![\w.])0x([0-9a-fA-F]{4,16})(?![\w])")
DEC_RE = re.compile(r"(?<![\w.])(\d{5,10})(?![\w])")
STEAM_MARK_RE = re.compile(r"steam|valve", re.I)
EPIC_MARK_RE = re.compile(r"epic", re.I)
NEAREST_MAX = 160
DB_PRIORITY = {tag: i for i, (tag, _) in enumerate(sd.STEAM_DBS)}


# --------------------------------------------------------------------------- #
# accumulator
# --------------------------------------------------------------------------- #
class Acc:
    """Collect observations, then resolve the primary hash / primary offset."""

    def __init__(self):
        self.key_hashes = collections.defaultdict(dict)   # key -> hash -> slot
        self.key_sources = collections.defaultdict(set)   # key -> tags
        self.key_names = collections.defaultdict(dict)    # key -> {name: votes}
        self.key_kinds = collections.defaultdict(set)     # key -> kinds
        self.name_votes = collections.defaultdict(dict)   # hash -> {name: votes}
        self.class_keys = collections.defaultdict(set)    # class -> keys

    def add(self, key, hash=None, *, source, verified=False, name=None,
            klass=None, kind=None):
        if key is None or source is None:
            return
        self.key_sources[key].add(source)
        if kind:
            self.key_kinds[key].add(kind)
        if klass:
            self.class_keys[klass].add(key)
        if hash is not None:
            slot = self.key_hashes[key].setdefault(
                hash, {"counts": 0, "verified": False, "sources": set()})
            slot["counts"] += 1
            slot["verified"] = slot["verified"] or bool(verified)
            slot["sources"].add(source)
        if name:
            self.key_names[key][name] = self.key_names[key].get(name, 0) + 1
            if hash is not None:
                self.name_votes[hash][name] = self.name_votes[hash].get(name, 0) + 1

    @staticmethod
    def _slot_rank(slot):
        # DB evidence always outranks doc/source evidence: a value in a Steam DB
        # is authoritative, a doc mention is a hint (docs mix Steam and Epic
        # offsets in the same row).  Then votes, then verified, then DB priority.
        db = [DB_PRIORITY[s] for s in slot["sources"] if s in DB_PRIORITY]
        return (0 if db else 1, -slot["counts"], -int(slot["verified"]),
                min(db, default=99))

    def primary_hash(self, key):
        cands = self.key_hashes.get(key) or {}
        if not cands:
            return None
        return sorted(cands.items(),
                      key=lambda kv: self._slot_rank(kv[1]) + (kv[0],))[0][0]

    def ordered_hashes(self, key):
        cands = self.key_hashes.get(key) or {}
        return [h for h, _ in sorted(cands.items(),
                                     key=lambda kv: self._slot_rank(kv[1]) + (kv[0],))]

    def primary_offset(self, hash):
        supports = []
        for key, cands in self.key_hashes.items():
            slot = cands.get(hash)
            if slot:
                supports.append((self._slot_rank(slot), key))
        if not supports:
            return None, 0
        supports.sort()
        return supports[0][1], len(supports)


# --------------------------------------------------------------------------- #
# 1. Steam DBs
# --------------------------------------------------------------------------- #
def collect_dbs(acc, stats):
    for tag, path in sd.STEAM_DBS:
        if not path.exists():
            stats["missing_inputs"].append(str(path))
            continue
        rows = sd.read_json(path).get("Addresses", [])
        usable = dropped = verified = 0
        distinct = set()
        for row in rows:
            key = sd.norm_value(row.get("offset"))
            h = sd.norm_hash(row.get("hash"))
            if key is None or h is None:
                dropped += 1
                continue
            usable += 1
            distinct.add(key)
            if row.get("verified") is True:
                verified += 1
            acc.add(key, h, source=tag, verified=row.get("verified") is True,
                    name=row.get("name"), klass="db")
        stats["inputs"][tag] = {
            "path": str(path.relative_to(sd.ROOT)),
            "entries": len(rows),
            "usable": usable,
            "dropped": dropped,
            "distinct_offsets": len(distinct),
            "verified": verified,
        }


# --------------------------------------------------------------------------- #
# 2. re_docs evidence
# --------------------------------------------------------------------------- #
def collect_docs(acc, stats, *, epic_by_hash, verified_keys, db_hash_for_value,
                 names_map, hash_pool):
    path = sd.RE_EVIDENCE
    if not path.exists():
        stats["missing_inputs"].append(str(path))
        return
    ev = sd.read_json(path)
    name_to_hash = {}
    for h, n in names_map.items():
        name_to_hash.setdefault(n, h)
    corroborated = paired = rejected = 0
    for entry in ev.get("entries", []):
        raw = " ".join(entry.get("raw") or [])
        keys = []
        for off in entry.get("steam_offsets") or []:
            key = sd.norm_value(off)
            if key is not None and key not in keys:
                keys.append(key)
        if not keys:
            continue
        hs = [d for d in dict.fromkeys(DEC_RE.findall(raw)) if d in hash_pool]
        name = (entry.get("name") or "").strip() or None
        doc_tag = "doc:" + Path(entry.get("source_file", "?")).name

        hash = name_to_hash.get(name) if name else None
        if hash is None and len(hs) == 1:
            hash = hs[0]

        if name and hash:
            acc.name_votes[hash][name] = acc.name_votes[hash].get(name, 0) + 1

        accepted = False
        for key in keys:
            if key in verified_keys:
                rejected += 1
                stats["source_rejected"].append(
                    {"value": key, "file": entry.get("source_file"),
                     "line": entry.get("line"),
                     "why": "doc offset equals a verified Epic anchor"})
                continue
            if hash is not None:
                if db_hash_for_value.get(key) == hash:
                    acc.add(key, hash, source=doc_tag, name=name, klass="docs",
                            kind="doc-corroborated")
                    corroborated += 1
                    accepted = True
                    continue
                epic_off = epic_by_hash.get(hash)
                other = db_hash_for_value.get(key)
                if (epic_off in keys and len(keys) == 2 and key != epic_off
                        and (other is None or other == hash)):
                    acc.add(key, hash, source=doc_tag, name=name, klass="docs",
                            kind="doc-paired-row")
                    paired += 1
                    accepted = True
                    continue
            stats["doc_unconfirmed"].setdefault(key, [])
            if hash and hash not in stats["doc_unconfirmed"][key]:
                stats["doc_unconfirmed"][key].append(hash)
            rejected += 1
        if not accepted and hash:
            stats["doc_unconfirmed"].setdefault(keys[0], [])
            if hash not in stats["doc_unconfirmed"][keys[0]]:
                stats["doc_unconfirmed"][keys[0]].append(hash)
    stats["inputs"]["doc:re_evidence"] = {
        "path": str(path.relative_to(sd.ROOT)),
        "entries": len(ev.get("entries", [])),
        "docs_indexed": ev.get("docs_indexed"),
        "values_corroborated": corroborated,
        "values_paired_row": paired,
        "offsets_rejected": rejected,
    }


# --------------------------------------------------------------------------- #
# 3. Steam literals in source trees
# --------------------------------------------------------------------------- #
def iter_source_files(stats):
    files = []
    for pattern, origin in SOURCE_TREES:
        for root in sorted(sd.ROOT.glob(pattern)):
            if not root.is_dir():
                continue
            for f in sorted(root.rglob("*")):
                if not f.is_file() or f.suffix.lower() not in SOURCE_EXT:
                    continue
                try:
                    if f.stat().st_size > MAX_FILE_BYTES:
                        stats["source_skipped_big_files"] += 1
                        continue
                except OSError:
                    continue
                files.append((f, origin))
    return files


def scan_file(text):
    """Return [(lineno, col, literal, in_comment, in_if0, line)] for one file."""
    state = "code"          # code | line | block | str | chr
    span = 0
    if0 = 0
    found = []
    for lineno, line in enumerate(text.splitlines(), 1):
        if re.match(r"\s*#\s*if\s+0\b", line):
            if0 += 1
        comments = []
        i, n = 0, len(line)
        while i < n:
            two = line[i:i + 2]
            ch = line[i]
            if state == "code":
                if two == "//":
                    comments.append((i, n))
                    i = n
                    continue
                if two == "/*":
                    state, span = "block", i
                    i += 2
                    continue
                if ch in "\"'":
                    state = "str" if ch == '"' else "chr"
                i += 1
                continue
            if state == "block":
                j = line.find("*/", i)
                if j == -1:
                    comments.append((span, n))
                    i = n
                    continue
                comments.append((span, j + 2))
                state = "code"
                i = j + 2
                continue
            if state in ("str", "chr"):
                if ch == "\\":
                    i += 2
                    continue
                if (ch == '"' and state == "str") or (ch == "'" and state == "chr"):
                    state = "code"
                i += 1
                continue
            i += 1
        for m in HEX_RE.finditer(line):
            in_comment = any(a <= m.start() < b for a, b in comments)
            found.append((lineno, m.start(), "0x" + m.group(1), in_comment,
                          if0 > 0, line))
        if re.match(r"\s*#\s*endif\b", line) and if0:
            if0 -= 1
    return found


def nearest_marker(line, pos):
    """('steam'|'epic'|None, distance) -- nearest Steam/Epic marker on the line."""
    best = []
    for rx, tag in ((STEAM_MARK_RE, "steam"), (EPIC_MARK_RE, "epic")):
        for m in rx.finditer(line):
            best.append((abs(m.start() - pos), tag))
    if not best:
        return None, None
    best.sort()
    if len(best) > 1 and best[0][0] == best[1][0]:
        return None, best[0][0]                 # tie: refuse to guess
    if best[0][0] > NEAREST_MAX:
        return None, best[0][0]
    return best[0][1], best[0][0]


def collect_sources(acc, stats, *, verified_keys, verified_by_hash):
    files = iter_source_files(stats)
    stats["source_files_scanned"] = len(files)
    accepted = rejected_epic = rejected_unmarked = 0
    examples = []
    for path, origin in files:
        try:
            text = path.read_text(errors="replace")
        except OSError:
            continue
        rel = str(path.relative_to(sd.ROOT))
        for lineno, col, literal, in_comment, in_if0, line in scan_file(text):
            marker, _dist = nearest_marker(line, col)
            if marker != "steam":
                if marker is None:
                    rejected_unmarked += 1
                continue
            key = sd.norm_value(literal)
            if key is None:
                continue
            if key in verified_keys:
                rejected_epic += 1
                stats["source_rejected"].append(
                    {"value": key, "file": rel, "line": lineno,
                     "why": "equals a verified Epic anchor offset"})
                continue
            kind = "source-comment" if in_comment else "source-code"
            tag = "%s:%s:%d" % (kind, rel, lineno)
            acc.add(key, None, source=tag, klass="source", kind=kind,
                    name=verified_by_hash.get(key))
            if in_if0:
                acc.key_kinds[key].add("source-if0")
            accepted += 1
            if len(examples) < 40:
                examples.append({"value": key, "file": rel, "line": lineno,
                                 "kind": kind, "if0": in_if0,
                                 "text": line.strip()[:200]})
    stats["inputs"]["source_trees"] = {
        "roots": [p for p, _ in SOURCE_TREES],
        "files_scanned": len(files),
        "literals_accepted": accepted,
        "literals_skipped_epic_marked": rejected_epic,
        "literals_skipped_no_steam_marker": rejected_unmarked,
        "values_with_name": len([k for k in acc.key_names if k]),
        "examples": examples,
    }


# --------------------------------------------------------------------------- #
# 4. nm names at the verified Epic anchors
# --------------------------------------------------------------------------- #
def collect_nm(stats, hashes):
    import sqlite3
    import subprocess

    db = sd.ROOT / "out/epic25_index.sqlite"
    if not db.exists():
        stats["missing_inputs"].append(str(db))
        return {}
    verified, _ = sd._epic_maps()
    wanted = []
    for h in hashes:
        rva = sd.value_int(verified.get(h))
        if rva is not None:
            wanted.append((h, sd.TEXT_BASE + rva))
    rows = {}
    if wanted:
        con = sqlite3.connect("file:%s?mode=ro" % db, uri=True)
        try:
            for h, addr in wanted:
                r = con.execute("select name from symbols where addr = ?",
                                (addr,)).fetchone()
                if r:
                    rows[h] = r[0]
        finally:
            con.close()
    mangled = list(rows.values())
    if mangled:
        try:
            out = subprocess.run(["c++filt"], input="\n".join(mangled),
                                 capture_output=True, text=True, timeout=60)
            if out.returncode == 0:
                demangled = out.stdout.splitlines()
                if len(demangled) == len(mangled):
                    rows = {h: demangled[i] for i, h in enumerate(rows)}
        except (OSError, subprocess.SubprocessError):
            pass
    stats["inputs"]["nm_symbols"] = {
        "source": "out/epic25_index.sqlite `symbols` (nm -m of the Epic binary)",
        "verified_epic_anchors": len(verified),
        "symbol_hits": len(rows),
    }
    return rows


# --------------------------------------------------------------------------- #
# build
# --------------------------------------------------------------------------- #
def build(*, use_docs=True, use_source=True, use_nm=True):
    stats = {
        "inputs": {},
        "missing_inputs": [],
        "source_rejected": [],
        "source_skipped_big_files": 0,
        "source_files_scanned": 0,
        "doc_unconfirmed": {},
    }
    acc = Acc()

    # 1. DBs
    collect_dbs(acc, stats)

    # names
    names_map = {}
    if sd.HASH_NAMES.exists():
        for h, n in sd.read_json(sd.HASH_NAMES).items():
            hh = sd.norm_hash(h)
            if hh and isinstance(n, str) and n.strip():
                names_map[hh] = n.strip()
        stats["inputs"]["hash_names"] = {
            "path": str(sd.HASH_NAMES.relative_to(sd.ROOT)),
            "names": len(names_map)}
    else:
        stats["missing_inputs"].append(str(sd.HASH_NAMES))

    verified_epic, epic_all = sd._epic_maps()
    epic_by_hash = {h: keys[0] for h, keys in epic_all.items() if keys}
    verified_keys = set(verified_epic.values())
    verified_by_hash = {key: h for h, key in verified_epic.items()}
    db_hash_for_value = {}
    for key, cands in acc.key_hashes.items():
        if len(cands) == 1:
            db_hash_for_value[key] = next(iter(cands))
    hash_pool = set(names_map) | set(epic_all) | {
        h for cands in acc.key_hashes.values() for h in cands}

    # 2. docs
    if use_docs:
        collect_docs(acc, stats, epic_by_hash=epic_by_hash,
                     verified_keys=verified_keys,
                     db_hash_for_value=db_hash_for_value,
                     names_map=names_map, hash_pool=hash_pool)

    # 3. source literals
    if use_source:
        collect_sources(acc, stats, verified_keys=verified_keys,
                        verified_by_hash=verified_by_hash)

    # ---- resolve -----------------------------------------------------------
    values = {}
    by_hash = {}
    for key in sorted(acc.key_sources):
        cands = acc.key_hashes.get(key) or {}
        primary = acc.primary_hash(key)
        hashes = acc.ordered_hashes(key)
        names = acc.key_names.get(key) or {}
        name = names_map.get(primary) if primary else None
        if not name and names:
            name = sorted(names.items(), key=lambda kv: (-kv[1], kv[0]))[0][0]
        values[key] = {
            "hash": primary,
            "name": name,
            "sources": sorted(acc.key_sources[key]),
            "hashes": hashes,
            "verified": any(s["verified"] for s in cands.values()),
            "conflict": len(hashes) > 1,
        }
        for h in hashes:
            row = by_hash.setdefault(h, {"steam": None, "name": None,
                                         "all": [], "conflict": False,
                                         "verified": False, "kinds": []})
            row["all"].append(key)
            if h == primary:
                row["verified"] = row["verified"] or values[key]["verified"]
            for kind in acc.key_kinds.get(key) or ():
                if kind not in row["kinds"]:
                    row["kinds"].append(kind)

    names_out = {}
    for h in sorted(set(by_hash) | set(names_map)):
        entry = {}
        if h in names_map:
            entry = {"name": names_map[h], "origin": "hash_names"}
        else:
            votes = acc.name_votes.get(h) or {}
            if votes:
                entry = {"name": sorted(votes.items(),
                                        key=lambda kv: (-kv[1], kv[0]))[0][0],
                         "origin": "doc"}
        if entry:
            names_out[h] = entry

    # 4. nm cross-check
    if use_nm:
        nm_names = collect_nm(stats, list(by_hash))
        agree = disagree = 0
        for h, nm in sorted(nm_names.items()):
            names_out.setdefault(h, {})["name_nm"] = nm
            if h in by_hash:
                by_hash[h]["name_nm"] = nm
            base = (names_out[h].get("name") or "").lower()
            if base:
                if base in nm.lower() or nm.lower().startswith(base):
                    agree += 1
                else:
                    disagree += 1
        stats["inputs"]["nm_symbols"].update(
            {"name_agreements": agree, "name_disagreements": disagree})

    for h, row in by_hash.items():
        if not row["name"]:
            row["name"] = (names_out.get(h) or {}).get("name")
        row["all"].sort(key=lambda k: (acc._slot_rank(
            acc.key_hashes.get(k, {}).get(h, {"counts": 0, "verified": False,
                                              "sources": set()})), k))
        row["kinds"].sort()
    for key, row in values.items():
        if not row["hash"]:
            kinds = sorted(acc.key_kinds.get(key) or [])
            row["kinds"] = kinds

    # ---- conflicts ---------------------------------------------------------
    conflicts = {"multi_hash_values": [], "multi_offset_hashes": [],
                 "steam_equals_epic": []}
    for h, row in sorted(by_hash.items()):
        primary, support = acc.primary_offset(h)
        row["steam"] = primary
        row["support"] = support
        row["conflict"] = len(row["all"]) > 1
        if row["conflict"]:
            conflicts["multi_offset_hashes"].append({
                "hash": h, "name": row["name"], "primary": primary,
                "offsets": row["all"],
                "votes": {k: sorted(acc.key_hashes[k][h]["sources"])
                          for k in row["all"] if h in acc.key_hashes.get(k, {})},
            })
    for key, row in sorted(values.items()):
        if row["conflict"]:
            conflicts["multi_hash_values"].append({
                "value": key, "primary": row["hash"], "hashes": row["hashes"],
                "votes": {h: sorted(acc.key_hashes[key][h]["sources"])
                          for h in row["hashes"]},
            })
    epic_rows = collections.defaultdict(set)   # key -> {(hash, verified)}
    for h, keys in epic_all.items():
        for key in keys:
            epic_rows[key].add((h, h in verified_epic))
    epic_summary = {"same_hash": 0, "same_hash_verified": 0, "other_hash": 0}
    for key in sorted(values):
        rows = epic_rows.get(key)
        if not rows:
            continue
        dict_hash = values[key]["hash"]
        hashes_here = sorted(h for h, _ in rows)
        if dict_hash in hashes_here:
            verified_here = any(v for h, v in rows if h == dict_hash)
            epic_summary["same_hash"] += 1
            epic_summary["same_hash_verified"] += int(verified_here)
            relation = "same-hash"
        else:
            epic_summary["other_hash"] += 1
            relation = "other-hash"
        conflicts["steam_equals_epic"].append({
            "value": key, "hash": dict_hash, "relation": relation,
            "epic_hashes": hashes_here,
            "epic_verified": any(v for _, v in rows)})

    db_keys = set()
    for key, cands in acc.key_hashes.items():
        for slot in cands.values():
            if any(s.startswith("db:") for s in slot["sources"]):
                db_keys.add(key)
    source_counts = {
        "db": len(db_keys),
        "docs": len(acc.class_keys.get("docs", ())),
        "source": len(acc.class_keys.get("source", ())),
    }
    kind_counts = collections.Counter()
    for kinds in acc.key_kinds.values():
        kind_counts.update(kinds)

    data = {
        "generated": datetime.now(timezone.utc).replace(
            microsecond=0).isoformat().replace("+00:00", "Z"),
        "schema": SCHEMA,
        "lane": "A",
        "builder": "tools/steam_dict.py",
        "library": "tools/steamdict.py",
        "address_convention": "keys are image-relative __TEXT RVAs `0xOFF`; "
                              "absolute = 0x100000000 + OFF",
        "source_counts": source_counts,
        "stats": {
            "values": len(values),
            "hashes": len(by_hash),
            "named_hashes": len(names_out),
            "conflicted_values": len(conflicts["multi_hash_values"]),
            "conflicted_hashes": len(conflicts["multi_offset_hashes"]),
            "steam_values_that_are_also_epic_offsets":
                len(conflicts["steam_equals_epic"]),
            "values_without_hash": sum(1 for v in values.values() if not v["hash"]),
            "kinds": dict(sorted(kind_counts.items())),
            "inputs": stats["inputs"],
            "missing_inputs": stats["missing_inputs"],
            "source_files_scanned": stats["source_files_scanned"],
            "source_skipped_big_files": stats["source_skipped_big_files"],
            "source_rejected": stats["source_rejected"][:20],
            "doc_unconfirmed_values": len(
                [k for k in stats["doc_unconfirmed"] if k not in values]),
        },
        "values": values,
        "by_hash": by_hash,
        "names": names_out,
        "conflicts": dict(conflicts, steam_equals_epic_summary=epic_summary),
        "doc_unconfirmed": {k: v for k, v in sorted(stats["doc_unconfirmed"].items())
                            if k not in values},
    }
    return data


# --------------------------------------------------------------------------- #
# acceptance check
# --------------------------------------------------------------------------- #
REQUIRED_VALUES = ["0x37d60cc", "0x1113e44"]
SPOT_CHECK_N = 10


def run_checks(data, *, seed=1337, spot=SPOT_CHECK_N):
    import random

    d = sd.SteamDict(data)
    lines = []
    failures = []

    def emit(ok, text):
        lines.append(("[PASS] " if ok else "[FAIL] ") + text)
        if not ok:
            failures.append(text)

    def info(text):
        lines.append("[INFO] " + text)

    # 1. required values
    for raw in REQUIRED_VALUES:
        key = sd.norm_value(raw)
        row = d.values.get(key)
        ok = row is not None
        emit(ok, "dictionary contains %s%s" % (
            raw, ("  -> hash=%s name=%s sources=%s"
                  % (row["hash"], row["name"], ",".join(row["sources"])))
            if row else "  -> MISSING"))

    # 2. coverage of the 3 Steam DBs
    offsets = {}
    rows_total = dropped_total = 0
    for tag, path in sd.STEAM_DBS:
        if tag == "db:backup-original":
            continue
        for r in sd.read_json(path).get("Addresses", []):
            rows_total += 1
            key = sd.norm_value(r.get("offset"))
            if key is None:
                dropped_total += 1
                continue
            offsets.setdefault(key, []).append((tag, sd.norm_hash(r.get("hash"))))
    covered = sum(1 for k in offsets if k in d.values)
    pct = 100.0 * covered / len(offsets) if offsets else 0.0
    emit(pct >= 95.0,
         "coverage of the 3 Steam DBs: %d/%d distinct offsets = %.2f%% (need >= 95%%)"
         % (covered, len(offsets), pct))
    info("%d rows in the 3 DBs, %d dropped as null or non-__TEXT" %
         (rows_total, dropped_total))

    # 3. random spot check
    rng = random.Random(seed)
    pool = [(tag, key, h) for key, hs in offsets.items() for tag, h in hs]
    sample = rng.sample(pool, min(spot, len(pool)))
    info("spot check seed=%d on %d random (db, value, hash) rows from the 3 DBs"
         % (seed, len(sample)))
    mismatch = 0
    primary_mismatch = []
    for tag, key, h in sample:
        row = d.values.get(key)
        got = row.get("hashes") if row else None
        ok = bool(row) and h in got
        if not ok:
            mismatch += 1
        if d.steam_for_hash(h) != key:
            primary_mismatch.append((tag, h, key, d.steam_for_hash(h)))
        emit(ok, "spot %s <- %s hash %s resolves to %s" % (
            key, tag, h, ("%s" % got) if row else "NO ENTRY"))
    if primary_mismatch:
        info("%d of the sampled hashes have a different *primary* offset than the "
             "sampled DB row (conflicts, see below): %s"
             % (len(primary_mismatch),
                "; ".join("%s: %s vs primary %s" % (h, key, p)
                          for _, h, key, p in primary_mismatch)))

    # 4. conflicts (informational)
    mh = d.conflicts.get("multi_hash_values") or []
    mo = d.conflicts.get("multi_offset_hashes") or []
    se = d.conflicts.get("steam_equals_epic") or []
    info("values claimed by more than one hash: %d" % len(mh))
    for c in mh:
        lines.append("       %s primary=%s (%s) also=%s" % (
            c["value"], c["primary"], ", ".join(c["votes"].get(c["primary"], [])),
            ", ".join("%s [%s]" % (h, ", ".join(c["votes"].get(h, [])))
                      for h in c["hashes"] if h != c["primary"])))
    info("hashes with more than one Steam offset: %d" % len(mo))
    for c in mo:
        lines.append("       hash %s %s primary=%s all=%s" % (
            c["hash"], c["name"] or "-", c["primary"], ",".join(c["offsets"])))
    summ = d.conflicts.get("steam_equals_epic_summary") or {}
    info("dictionary values that are also Epic DB offsets: %d "
         "(same hash %d, same hash and verified %d, other hash %d)"
         % (len(se), summ.get("same_hash", 0), summ.get("same_hash_verified", 0),
            summ.get("other_hash", 0)))
    for c in se[:10]:
        lines.append("       %s (dictionary hash %s, epic row hash %s, %s)"
                     % (c["value"], c["hash"], ",".join(c["epic_hashes"]),
                        c["relation"]))
    info("values=%d hashes=%d named=%d doc_unconfirmed=%d"
         % (len(d.values), len(d.by_hash), len(d.names), len(d.doc_unconfirmed)))
    return lines, failures, {
        "coverage_pct": pct, "covered": covered, "distinct": len(offsets),
        "spot_mismatch": mismatch,
    }


# --------------------------------------------------------------------------- #
# main
# --------------------------------------------------------------------------- #
def main(argv=None):
    ap = argparse.ArgumentParser(
        description="Build out/steam_values.json: the union of every known Steam "
                    "2.5 address value (4 Steam DBs, re_docs evidence, source "
                    "literals) with the names that can be attached to each hash.")
    ap.add_argument("--out", default=str(sd.ARTIFACT),
                    help="artifact path (default: out/steam_values.json)")
    ap.add_argument("--no-docs", action="store_true",
                    help="skip the data/re_evidence.json evidence")
    ap.add_argument("--no-source", action="store_true",
                    help="skip the source-tree literal scan")
    ap.add_argument("--no-nm", action="store_true",
                    help="skip the nm symbol name cross-check")
    ap.add_argument("--check", action="store_true",
                    help="run the lane-A acceptance checks after writing")
    ap.add_argument("--check-only", action="store_true",
                    help="run the acceptance checks against an existing artifact")
    ap.add_argument("--seed", type=int, default=1337, help="spot-check RNG seed")
    ap.add_argument("--spot", type=int, default=SPOT_CHECK_N,
                    help="spot-check sample size")
    ap.add_argument("-q", "--quiet", action="store_true")
    args = ap.parse_args(argv)

    if args.check_only:
        try:
            data = sd.read_json(args.out)
        except (OSError, ValueError) as exc:
            print("error: cannot read %s: %s" % (args.out, exc), file=sys.stderr)
            return 1
    else:
        data = build(use_docs=not args.no_docs, use_source=not args.no_source,
                     use_nm=not args.no_nm)
        if not data["values"]:
            print("error: empty dictionary -- refusing to write", file=sys.stderr)
            return 1
        path = sd.dump(data, args.out)
        if not args.quiet:
            s = data["stats"]
            print("wrote %s" % path)
            print("  values=%d hashes=%d named=%d source_counts=%s"
                  % (s["values"], s["hashes"], s["named_hashes"],
                     json.dumps(data["source_counts"], sort_keys=True)))
            print("  conflicted values=%d hashes=%d steam==epic=%d doc_unconfirmed=%d"
                  % (s["conflicted_values"], s["conflicted_hashes"],
                     s["steam_values_that_are_also_epic_offsets"],
                     s["doc_unconfirmed_values"]))

    if args.check:
        lines, failures, _summary = run_checks(data, seed=args.seed, spot=args.spot)
        print("\n".join(lines))
        print("ACCEPTANCE: %s" % ("PASS" if not failures else "FAIL"))
        return 0 if not failures else 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
