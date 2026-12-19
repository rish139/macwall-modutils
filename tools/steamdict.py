#!/usr/bin/env python3
"""Steam 2.5 value dictionary -- library for lanes B/C/D/F.

Reads the artifact `out/steam_values.json` (built by `tools/steam_dict.py`) and
answers the questions a port tool needs:

  load()                    -- the dictionary (falls back to the 4 Steam DBs if
                               the artifact is absent, so consumers never break)
  is_steam_value(addr)      -- "this address is a known Steam 2.5 RVA"
  steam_for_hash(h)         -- Steam RVA for an address hash (primary value)
  epic_for_hash(h)          -- Epic 2.5.0 RVA from data/epic25_db.json
                               (verified entries only, read live: the DB is the
                               ground truth, never duplicated into the artifact)
  name_for_hash(h)          -- best known name for a hash
  sources_for_value(addr)   -- provenance tags for one Steam RVA

Address convention: `seg:0xOFF`.
`1:` = __TEXT (image relative, absolute vmaddr = 0x100000000 + OFF),
`2:` = __DATA_CONST (base 0x10775c000), `3:` = __DATA (base 0x107d34000).
Accept `0x...` with or without a `seg:` prefix, upper or lower case, or an
absolute vmaddr; normalise to lower-case hex.  Steam DBs only ever carry
image-relative __TEXT RVAs, so the dictionary keys are `0xOFF`.

stdlib only.  No writes outside `out/`.
"""
from __future__ import annotations

import json
import re
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

ARTIFACT = ROOT / "out/steam_values.json"
EPIC_DB = ROOT / "data/epic25_db.json"
HASH_NAMES = ROOT / "data/hash_names.json"
RE_EVIDENCE = ROOT / "data/re_evidence.json"

# (tag, path).  Order is the tie-break priority when the DBs disagree.
# Measured (tools/steam_dict.py --check reports it): rows whose offset another DB
# attributes to a different hash, and where this DB is the *only* claimant of its
# hash -- jackmaxwil 23/23, codeman101 2/15, fentz26 0/12, backup 0/13.  So
# jackmaxwil goes last: some of its rows are Epic 2.5.0 offsets, not Steam ones.
STEAM_DBS = [
    ("db:codeman101", ROOT / "data/base/codeman101_v0.3.0_steam_2.5.0.json"),
    ("db:fentz26", ROOT / "data/base/fentz26_steam_2.5.0.json"),
    ("db:backup-original", ROOT / "data/backup/steam_db.original.json"),
    ("db:jackmaxwil", ROOT / "data/base/jackmaxwil_steam_2.5.0.json"),
]
BASE_DBS_3 = [t for t, _ in STEAM_DBS if t != "db:backup-original"]

SEG_BASES = {1: 0x100000000, 2: 0x10775C000, 3: 0x107D34000}
TEXT_BASE = 0x100000000
TEXT_VMSIZE = 0x775C000  # 125,157,376 == __TEXT filesize, see the binary index

_SEG_RE = re.compile(r"^([0-9]+)\s*:\s*0x([0-9a-f]+)$")


# --------------------------------------------------------------------------- #
# address / hash normalisation
# --------------------------------------------------------------------------- #
def norm_value(raw, *, min_rva=0x1000):
    """Normalise one address to a dictionary key, or None if it is not a
    usable __TEXT RVA.  `min_rva` drops page-0 / struct-offset noise."""
    if raw is None:
        return None
    if isinstance(raw, int):
        seg, value = 1, raw
    else:
        s = str(raw).strip().lower().replace("_", "")
        if not s:
            return None
        m = _SEG_RE.match(s)
        if m:
            seg, value = int(m.group(1)), int(m.group(2), 16)
        elif s.startswith("0x"):
            seg, value = 1, int(s, 16)
        else:
            try:
                seg, value = 1, int(s)  # bare decimal (hand-edited notes)
            except ValueError:
                return None
    if seg not in SEG_BASES:
        return None
    if seg == 1 and value >= SEG_BASES[2]:
        # an absolute __DATA_CONST / __DATA vmaddr that lost its segment prefix
        seg = 3 if value >= SEG_BASES[3] else 2
    if seg == 1:
        if value >= TEXT_BASE:  # absolute __TEXT vmaddr given
            value -= TEXT_BASE
        if value < min_rva or value >= TEXT_VMSIZE:
            return None
        return "0x%x" % value
    base = SEG_BASES[seg]
    off = value - base if value >= base else value
    if off <= 0:
        return None
    return "%d:0x%x" % (seg, off)


def norm_hash(raw):
    """Normalise an address hash to a decimal string (the DB format)."""
    if raw is None:
        return None
    s = str(raw).strip().lower().replace("_", "")
    if not s:
        return None
    try:
        value = int(s, 16) if s.startswith("0x") else int(s, 10)
    except ValueError:
        return None
    if value <= 0 or value > 0xFFFFFFFF:
        return None
    return str(value)


def value_int(key):
    """Numeric RVA for a normalised __TEXT key (`0x...`), else None."""
    if not key or not key.startswith("0x"):
        return None
    return int(key, 16)


# --------------------------------------------------------------------------- #
# Epic DB (live read: ground truth)
# --------------------------------------------------------------------------- #
_epic_lock = threading.Lock()
_epic_cache = {"mtime": None, "verified": {}, "all": {}}


def _epic_maps():
    with _epic_lock:
        try:
            mtime = EPIC_DB.stat().st_mtime
        except OSError:
            return {}, {}
        if _epic_cache["mtime"] != mtime:
            verified, every = {}, {}
            try:
                data = json.loads(EPIC_DB.read_text())
            except (OSError, ValueError):
                return {}, {}
            for row in data.get("Addresses", []):
                key = norm_value(row.get("offset"))
                h = norm_hash(row.get("hash"))
                if key is None or h is None:
                    continue
                every.setdefault(h, []).append(key)
                if row.get("verified") is True:
                    verified[h] = key
            _epic_cache.update(mtime=mtime, verified=verified, all=every)
        return _epic_cache["verified"], _epic_cache["all"]


def epic_for_hash(h, verified_only=True):
    """Epic 2.5.0 RVA for hash `h`, read live from data/epic25_db.json."""
    h = norm_hash(h)
    if h is None:
        return None
    verified, every = _epic_maps()
    if verified_only:
        return verified.get(h)
    return (every.get(h) or [None])[0]


def epic_unverified_offsets():
    """Every __TEXT key the Epic DB mentions, verified or not."""
    verified, every = _epic_maps()
    out = set()
    for keys in every.values():
        out.update(k for k in keys if k)
    return out


def verified_epic_offsets():
    """__TEXT keys of the verified Epic anchors."""
    verified, _ = _epic_maps()
    return set(verified.values())


# --------------------------------------------------------------------------- #
# dictionary object
# --------------------------------------------------------------------------- #
class SteamDict:
    """Immutable view over the Steam value dictionary."""

    def __init__(self, data, *, fallback=False, path=None):
        self.data = data or {}
        self.path = path
        self.fallback = fallback
        self.generated = self.data.get("generated")
        self.values = self.data.get("values") or {}
        self.by_hash = self.data.get("by_hash") or {}
        self.names = self.data.get("names") or {}
        self.conflicts = self.data.get("conflicts") or {}
        self.stats = self.data.get("stats") or {}
        self.source_counts = self.data.get("source_counts") or {}
        self.doc_unconfirmed = self.data.get("doc_unconfirmed") or {}

    # -- value side ---------------------------------------------------------
    def hash_for_value(self, addr):
        key = norm_value(addr)
        if key is None:
            return None
        row = self.values.get(key)
        return row.get("hash") if row else None

    def hashes_for_value(self, addr):
        key = norm_value(addr)
        if key is None:
            return []
        row = self.values.get(key)
        return list(row.get("hashes") or ([row["hash"]] if row.get("hash") else [])) if row else []

    def is_steam_value(self, addr):
        """True if `addr` is a known Steam 2.5 __TEXT RVA."""
        key = norm_value(addr)
        return key is not None and key in self.values

    def sources_for_value(self, addr):
        key = norm_value(addr)
        if key is None:
            return []
        row = self.values.get(key)
        return list(row.get("sources") or []) if row else []

    def entry_for_value(self, addr):
        key = norm_value(addr)
        return None if key is None else self.values.get(key)

    # -- residual triage ----------------------------------------------------
    def epic_agrees(self, addr):
        """True when the Epic DB's *verified* offset for this value's hash is the
        same address.  A hit then means "layout preserved", not "Steam left in
        a table" -- 450 of the dictionary values are in this situation in the
        unverified part of data/epic25_db.json, so callers must not treat a bare
        is_steam_value() hit as a defect."""
        row = self.entry_for_value(addr)
        if not row or not row.get("hash"):
            return False
        return epic_for_hash(row["hash"]) == norm_value(addr)

    def epic_differs(self, addr):
        """True when the hash of this Steam value has a *different* verified Epic
        offset: the strong "this row still points at the Steam build" signal."""
        row = self.entry_for_value(addr)
        if not row or not row.get("hash"):
            return False
        epic = epic_for_hash(row["hash"])
        return epic is not None and epic != norm_value(addr)

    def residual_risk(self, addr):
        """One word for a baked address:

        unknown    -- not a known Steam value
        unchanged  -- Steam value, and the Epic DB verifies the same address
        residual   -- Steam value for a hash whose verified Epic offset differs
        no-anchor  -- Steam value, but the hash has no verified Epic offset
        """
        key = norm_value(addr)
        if key is None or key not in self.values:
            return "unknown"
        row = self.values[key]
        epic = epic_for_hash(row.get("hash")) if row.get("hash") else None
        if epic is None:
            return "no-anchor"
        return "unchanged" if epic == key else "residual"

    # -- hash side ----------------------------------------------------------
    def steam_for_hash(self, h):
        """Primary Steam RVA for a hash (string `0x...`) or None."""
        h = norm_hash(h)
        if h is None:
            return None
        row = self.by_hash.get(h)
        return row.get("steam") if row else None

    def steam_offsets_for_hash(self, h):
        """Every Steam RVA any source attributes to `h` (primary first)."""
        h = norm_hash(h)
        if h is None:
            return []
        row = self.by_hash.get(h)
        if not row:
            return []
        out = []
        if row.get("steam"):
            out.append(row["steam"])
        for key in row.get("all") or []:
            if key not in out:
                out.append(key)
        return out

    def epic_for_hash(self, h, verified_only=True):
        """Epic 2.5.0 RVA for `h`, read live from data/epic25_db.json."""
        return epic_for_hash(h, verified_only=verified_only)

    def name_for_hash(self, h):
        h = norm_hash(h)
        if h is None:
            return None
        row = self.by_hash.get(h)
        if row and row.get("name"):
            return row["name"]
        name = self.names.get(h)
        if isinstance(name, dict):
            return name.get("name")
        return name if isinstance(name, str) else None

    def has_hash(self, h):
        h = norm_hash(h)
        return h is not None and (h in self.by_hash or h in self.names)

    def row_for_hash(self, h):
        h = norm_hash(h)
        return None if h is None else self.by_hash.get(h)

    # -- misc ---------------------------------------------------------------
    def is_conflicted_hash(self, h):
        h = norm_hash(h)
        row = self.by_hash.get(h) if h else None
        return bool(row and row.get("conflict"))

    def __len__(self):
        return len(self.values)

    def __repr__(self):
        return ("SteamDict(values=%d, hashes=%d, generated=%s, fallback=%s)"
                % (len(self.values), len(self.by_hash), self.generated, self.fallback))


# --------------------------------------------------------------------------- #
# loading
# --------------------------------------------------------------------------- #
_lock = threading.Lock()
_cache = {}


def load(path=None, *, allow_fallback=True):
    """Load the dictionary.

    * artifact present -> parsed artifact (cached per mtime)
    * artifact absent and `allow_fallback` -> minimal dictionary built from the
      4 Steam DBs only, so lanes B/C/F keep working before lane A ever runs.
      The returned object has `.fallback is True` and `sources_for_value()`
      only reports `db:*` tags.
    """
    p = Path(path) if path else ARTIFACT
    try:
        mtime = p.stat().st_mtime
    except OSError:
        if not allow_fallback:
            raise FileNotFoundError(str(p))
        with _lock:
            cached = _cache.get(("fallback", str(p)))
            if cached is None:
                cached = SteamDict(_fallback_data(), fallback=True, path=None)
                _cache[("fallback", str(p))] = cached
            return cached
    key = ("file", str(p))
    with _lock:
        cached = _cache.get(key)
        if cached is not None and cached.generated is not None and _mtime_of(p) == mtime:
            return cached
    data = json.loads(p.read_text())
    obj = SteamDict(data, fallback=False, path=str(p))
    with _lock:
        _cache[key] = obj
    return obj


def _mtime_of(p):
    try:
        return Path(p).stat().st_mtime
    except OSError:
        return None


def _fallback_data():
    """DB-only dictionary: what `load()` degrades to before lane A runs."""
    values, by_hash = {}, {}
    for tag, path in STEAM_DBS:
        try:
            rows = json.loads(path.read_text()).get("Addresses", [])
        except (OSError, ValueError):
            continue
        for row in rows:
            key = norm_value(row.get("offset"))
            h = norm_hash(row.get("hash"))
            if key is None or h is None:
                continue
            verified = row.get("verified") is True
            slot = values.setdefault(key, {"hash": h, "name": None, "sources": [],
                                           "hashes": [h], "verified": verified})
            if h not in slot["hashes"]:
                slot["hashes"].append(h)
            slot["sources"].append(tag)
            slot["verified"] = slot["verified"] or verified
            tgt = by_hash.setdefault(h, {"steam": key, "name": None, "all": [], "conflict": False})
            if key not in tgt["all"]:
                tgt["all"].append(key)
    return {"generated": None, "fallback": True, "source_counts": {"db": len(values)},
            "values": values, "by_hash": by_hash}


# --------------------------------------------------------------------------- #
# small helpers shared with the builder
# --------------------------------------------------------------------------- #
def read_json(path):
    return json.loads(Path(path).read_text())


def dump(data, path):
    """Write the artifact deterministically (sorted keys, trailing newline)."""
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(data, indent=1, sort_keys=True) + "\n")
    return p


if __name__ == "__main__":  # tiny self-check, not the builder
    d = load(allow_fallback=False)
    print(d)
    for probe in (0x37D60CC, "1:0x37d60cc", "0x1037D60CC"):
        print(probe, "->", norm_value(probe), d.is_steam_value(probe),
              d.hash_for_value(probe), d.sources_for_value(probe))
