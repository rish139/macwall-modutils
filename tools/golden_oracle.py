#!/usr/bin/env python3
"""golden_oracle.py -- freeze and re-check the addresses a plugin dylib bakes.

WHAT THIS IS (read before trusting a green run)

  This is a REGRESSION oracle.  A golden file records, for one specific plugin
  build, the (hash -> target) pairs that build bakes, plus the first 16 bytes and
  a register/immediate-masked instruction form of the game code each target
  pointed at on the game build that was on disk when the golden was frozen.

  A later `--check` answers exactly two questions:

    1. does this candidate dylib still bake the SAME VALUE as the artifact that
       booted?                                   -> FAIL:target-changed
    2. is the game code at that value still the SAME SHAPE as when it booted?
                                                 -> FAIL:signature-mismatch

  It does NOT prove correctness.  A value that is wrong but works passes, by
  design: the oracle compares against the artifact, not against the game's
  meaning.  A wrong-but-working hook target was observed to boot fine, so
  "matches the golden" means "same as the build that booted", nothing more.
  Lane F found 0/217 and 0/157 hook targets with any documented prologue
  evidence; this tool is the substitute for that missing ground truth, and it
  must never be described as one.

WHAT IS COMPARED

  target      the image-relative number the dylib bakes, resolved to seg:0xOFF
              through the segment table of out/epic25_index.sqlite.  Baked
              values are image-base-relative for EVERY segment (a __DATA row is
              0x7d34000 + off, not a __TEXT RVA), so resolution is by segment
              range, not by a __TEXT-only bound.
  signature   first 16 bytes at the target in the game image, reduced to a
              masked instruction form (registers -> r, immediates -> #i / #0,
              memory operands -> their shape).  Only the masked form fails a
              check; bytes that differ while the masked form matches are
              reported as INFO:bytes-differ, because register allocation drifting
              between builds is expected and is not a regression.

  Exit code is non-zero iff any FAIL is reported.

USAGE

  golden_oracle.py --freeze out/Codeware.working.dylib --name Codeware.working
  golden_oracle.py --check out/modsettings-build/mod_settings.dylib \\
                   --against out/golden/Codeware.working.json

  --freeze   discover every (hash -> target) pair the dylib bakes (all row-table
             shapes, plus movz/movk code literals), validate each target against
             the index (segment, exact LC_FUNCTION_STARTS entry, size, thunk),
             and write out/golden/<name>.json.
  --check    compare a candidate dylib against a golden file; see categories
             below.
  --json     also write the machine-readable report.

CHECK CATEGORIES

  FAIL:target-changed      hash in both files, different baked target
                           (also fires when a target becomes 0 / disappears)
  FAIL:signature-mismatch  same target, different masked instruction form
                           (usually a different game build)
  INFO:new-hash            hash only in the candidate (new work, not a failure)
  WARN:missing-hash        hash only in the golden (hook dropped)
  INFO:target-added        golden had target 0, candidate bakes a target
  INFO:bytes-differ        same target, same masked form, different raw bytes
  INFO:data-bytes-differ   same __DATA/__DATA_CONST target, raw bytes differ
  INFO:no-file-bytes       target has no bytes in the file image (zero-fill)

  Hashes whose table row holds value 0 are kept in a separate `null_instances`
  counter and never counted as a mismatch on their own.

Conventions: `seg:0xOFF`, 1=__TEXT, 2=__DATA_CONST, 3=__DATA.  Row-table discovery reuses the primitives of
tools/table_lint.py (lane C) read-only; the golden file itself is frozen text,
so a later discovery change cannot silently move a frozen value.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
import struct
import sys
from datetime import datetime, timezone
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))

try:
    import capstone
except ImportError:  # pragma: no cover
    capstone = None
try:
    import table_lint as L  # lane C primitives: lief layout, movz/movk scan, thunk rule
except ImportError as exc:  # pragma: no cover
    raise SystemExit("golden_oracle needs tools/table_lint.py (lane C): %s" % exc)

GAME_BASE = 0x100000000
SEG_ID = {"__TEXT": 1, "__DATA_CONST": 2, "__DATA": 3, "__LINKEDIT": 4}
DEFAULT_INDEX = ROOT / "out/epic25_index.sqlite"
DEFAULT_DB = ROOT / "data/epic25_db.json"
DEFAULT_STEAM_DICT = ROOT / "out/steam_values.json"
DEFAULT_OUTDIR = ROOT / "out/golden"
SCHEMA = 1
SIG_BYTES = 16

SEMANTICS = ("REGRESSION oracle: the golden file is the value the artifact that booted bakes, "
             "plus the code it pointed at. Matching it does NOT prove the value is correct -- "
             "a wrong-but-working value passes, by design.")

# section name prefixes worth scanning for {hash, value} row tables
MIN_HASH = 0x10000
DATA_SECTION_PREFIXES = ("__const", "__data", "__bss", "__common", "__cstring",
                         "__oslogstring", "__ustring", "__objc_const", "__cfstring")

# shape name -> (stride, hash_offset, value_offset, value_width, zero_check)
SHAPES = {
    "u32hash+pad+u64": (16, 0, 8, 8),
    "u32hash+u64": (12, 0, 4, 8),
    "u32hash+u32": (8, 0, 4, 4),
}


def hx(v):
    return "0x%x" % v


def sha256_file(path, chunk=1 << 20):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(chunk), b""):
            h.update(block)
    return h.hexdigest()


# ------------------------------------------------------------------------ index

class GameIndex:
    """Read-only view of out/epic25_index.sqlite plus the game image bytes."""

    def __init__(self, index_path: Path, binary: Path | None = None):
        self.path = Path(index_path)
        self.con = sqlite3.connect("file:%s?mode=ro" % self.path, uri=True)
        self.segments = []
        for name, vmaddr, vmsize, fileoff, filesize in self.con.execute(
                "select name,vmaddr,vmsize,fileoff,filesize from segments"):
            if name == "__PAGEZERO":
                continue
            self.segments.append({"name": name, "rel": vmaddr - GAME_BASE,
                                  "size": vmsize, "fileoff": fileoff,
                                  "filesize": filesize})
        self.segments.sort(key=lambda s: s["rel"])
        self.meta = dict(self.con.execute("select key,value from meta").fetchall())
        self.binary = Path(binary or self.meta.get("binary", ""))
        self._fh = None
        self._func_cache = {}
        self._sig_cache = {}

    def close(self):
        if self._fh is not None:
            self._fh.close()
        self.con.close()

    def resolve(self, value):
        """Baked image-relative value -> (segment dict, offset in segment)."""
        for seg in self.segments:
            if seg["rel"] <= value < seg["rel"] + seg["size"]:
                return seg, value - seg["rel"]
        return None, None

    def addr(self, value):
        seg, off = self.resolve(value)
        if seg is None:
            return None, None
        return "%d:0x%x" % (SEG_ID.get(seg["name"], 0), off), seg

    def func(self, value):
        """(size, prologue_hex) if `value` is an exact LC_FUNCTION_STARTS entry."""
        v = int(value)
        if v in self._func_cache:
            return self._func_cache[v]
        row = self.con.execute(
            "select size, prologue_hex from functions where start=?", (GAME_BASE + v,)).fetchone()
        self._func_cache[v] = row
        return row

    def bytes_at(self, seg, off, n=SIG_BYTES):
        if off < 0 or off >= seg["filesize"]:
            return None
        want = min(n, seg["filesize"] - off)
        if want <= 0:
            return None
        if self._fh is None:
            self._fh = open(self.binary, "rb")
        self._fh.seek(seg["fileoff"] + off)
        raw = self._fh.read(want)
        return raw or None


def mask_insn(insn):
    """Register/immediate-masked form: opcode + operand shapes only."""
    parts = []
    for op in insn.operands:
        t = op.type
        if t == capstone.arm64.ARM64_OP_REG:
            parts.append("r")
        elif t == capstone.arm64.ARM64_OP_IMM:
            parts.append("#0" if op.imm == 0 else "#i")
        elif t == capstone.arm64.ARM64_OP_MEM:
            m = op.mem
            s = "[r"
            if m.index:
                s += "+r"
            if m.disp:
                s += "+d"
            s += "]"
            if op.access & 3 == 3:  # read+write addressing mode (writeback/pre-index)
                s += "!"
            parts.append(s)
        elif t == capstone.arm64.ARM64_OP_FP:
            parts.append("fp")
        elif t == capstone.arm64.ARM64_OP_CIMM:
            parts.append("#c")
        else:
            parts.append("t%d" % t)
    return insn.mnemonic + (" " + ", ".join(parts) if parts else "")


_MD = None


def masked_form(raw: bytes):
    global _MD
    if capstone is None:
        return None
    if _MD is None:
        _MD = capstone.Cs(capstone.CS_ARCH_ARM64, capstone.CS_MODE_ARM)
        _MD.detail = True
    return [mask_insn(i) for i in _MD.disasm(raw, 0)]


def describe_target(idx: GameIndex, value):
    """Segment resolution + LC_FUNCTION_STARTS validation + frozen signature."""
    if value == 0:
        return {"addr": None, "segment": None, "status": "null", "size": None, "signature": None}
    addr, seg = idx.addr(value)
    if seg is None:
        return {"addr": None, "segment": None, "status": "bad-segment", "size": None,
                "signature": None}
    rec = {"addr": addr, "segment": seg["name"], "status": "data", "size": None,
           "signature": None}
    if seg["name"] == "__TEXT":
        f = idx.func(value)
        if f is None:
            rec["status"] = "not-function-start"
        else:
            size, prologue = f
            rec["size"] = size
            if size >= 16:
                rec["status"] = "function"
            elif L.thunk_like(prologue, size):
                rec["status"] = "thunk"
            else:
                rec["status"] = "short-non-thunk"
    seg, off = idx.resolve(value)
    raw = idx.bytes_at(seg, off)
    if raw is None:
        rec["signature"] = {"bytes16": None, "masked": None, "file_backed": False}
    else:
        rec["signature"] = {
            "bytes16": raw.hex(),
            "masked": masked_form(raw) if seg["name"] == "__TEXT" else None,
            "file_backed": True,
        }
    return rec


# -------------------------------------------------------------------- discovery

def _lane_u32(rows, off):
    """Column `off` of an (n, stride) uint8 row view, as (n,) uint32."""
    return np.ascontiguousarray(rows[:, off:off + 4]).view(np.uint32).reshape(-1)


def _lane_u64(rows, off):
    return np.ascontiguousarray(rows[:, off:off + 8]).view(np.uint64).reshape(-1)


def _runs(mask, min_rows):
    """Yield (start_index, length) for runs of True in `mask`."""
    out = []
    n = len(mask)
    i = 0
    while i < n:
        if mask[i]:
            j = i
            while j < n and mask[j]:
                j += 1
            if j - i >= min_rows:
                out.append((i, j - i))
            i = j
        else:
            i += 1
    return out


def scan_tables(data: bytes, sections, known: set, known_arr, min_rows: int):
    """Every row-table shape: contiguous {hash, value} runs in const/data sections.

    Shapes: 16-byte {u32 hash, u32 zero, u64 value} (the RED4ext/SDK idiom),
    12-byte {u32 hash, u64 value} and 8-byte {u32 hash, u32 value}.  A run is
    accepted when every row carries a plausible hash (known universe or the
    plugin-private 0xC0DE0000 band), it contains at least one real known hash,
    and the values are not all zero (that last rule is what stops a 16-byte table
    from being re-read as an 8-byte table whose "values" are the zero pad).
    """
    runs = []
    for sec in sections:
        if not any(sec["name"].startswith(p) for p in DATA_SECTION_PREFIXES):
            continue
        if sec["off"] <= 0 or sec["size"] < min_rows * 8:
            continue
        buf = data[sec["off"]:min(sec["off"] + sec["size"], len(data))]
        for shape, (stride, hoff, voff, vwidth) in SHAPES.items():
            for phase in range(stride):
                n = (len(buf) - phase) // stride
                if n < min_rows:
                    continue
                lanes = np.frombuffer(buf, dtype=np.uint8,
                                      count=n * stride, offset=phase).reshape(n, stride)
                hs = _lane_u32(lanes, hoff)
                vals = (_lane_u64(lanes, voff) if vwidth == 8 else _lane_u32(lanes, voff))
                # a real RED4ext hash is a full 32-bit value; tiny integers that
                # happen to be in data/hash_names.json are not rows (this drop
                # killed a 5-row false run of "hashes" 2,5,7,... in __DATA)
                ok = hs >= MIN_HASH
                if shape == "u32hash+pad+u64":
                    ok &= _lane_u32(lanes, 4) == 0
                known_mask = np.isin(hs, known_arr)
                c0de = (hs & 0xFFFF0000) == 0xC0DE0000
                ok &= known_mask | c0de
                for start, length in _runs(ok, min_rows):
                    sl = slice(start, start + length)
                    h_sl, v_sl, k_sl = hs[sl], vals[sl], known_mask[sl]
                    if not k_sl.any():
                        continue
                    nz = int((v_sl != 0).sum())
                    if nz == 0:
                        continue
                    if shape != "u32hash+pad+u64" and nz * 2 < length:
                        continue
                    runs.append({"shape": shape, "stride": stride,
                                 "fileoff": sec["off"] + phase + start * stride,
                                 "rows": length, "section": "%s,%s" % (sec["seg"], sec["name"]),
                                 "hashes": [int(h) for h in h_sl],
                                 "values": [int(v) for v in v_sl],
                                 "nonzero": nz})
    # prefer the widest shape / longest run where two shapes see the same bytes
    runs.sort(key=lambda r: (-r["stride"], -r["rows"], r["fileoff"]))
    kept = []
    for r in runs:
        a, b = r["fileoff"], r["fileoff"] + r["rows"] * r["stride"]
        overlap = False
        for k in kept:
            ka, kb = k["fileoff"], k["fileoff"] + k["rows"] * k["stride"]
            if not (b <= ka or a >= kb):
                overlap = True
                break
        if overlap:
            continue
        kept.append(r)
    kept.sort(key=lambda r: r["fileoff"])
    return kept


def discover(dylib_path: Path, known: set, epic, steam, min_rows: int, do_code=True):
    """Every (hash -> target) pair the dylib bakes, with provenance."""
    binary, segs, sections = L.dylib_layout(Path(dylib_path))
    data = Path(dylib_path).read_bytes()
    known_arr = np.array(sorted(known), dtype=np.uint32)
    tables = scan_tables(data, sections, known, known_arr, min_rows)
    rows = []
    for t in tables:
        src = "table:%s@%s" % (t["section"], hx(t["fileoff"]))
        for h, v in zip(t["hashes"], t["values"]):
            rows.append({"hash": h, "value": v, "source": src,
                         "shape": t["shape"], "fileoff": t["fileoff"]})
    code_info = {"pairs": 0, "literals": 0}
    if do_code:
        md = capstone.Cs(capstone.CS_ARCH_ARM64, capstone.CS_MODE_ARM) if capstone else None
        if md is not None:
            md.detail = True
        lits, total = L.scan_code_literals(data, sections, md, steam, epic)
        code_info["pairs"] = total
        code_info["literals"] = len(lits)
        for lit in lits:
            val = lit["value"]
            hashes = list(epic.by_rel.get(val, []))
            src = "code:movz-movk@%s" % hx(lit["fileoff"])
            if not hashes:
                hashes = list(steam.by_rel.get(val, []))
                src += ":steam-value"
            for h in hashes:
                rows.append({"hash": int(h), "value": val, "source": src,
                             "shape": "code", "fileoff": lit["fileoff"]})
    return {"tables": tables, "rows": rows, "code": code_info,
            "binary": binary, "sections": sections, "dylib_size": len(data)}


def group_rows(rows):
    """Dedupe by hash but keep instance counts and per-target provenance."""
    entries = {}
    for r in rows:
        ent = entries.setdefault(r["hash"], {"targets": {}, "null_instances": 0,
                                             "total_instances": 0})
        ent["total_instances"] += 1
        if r["value"] == 0:
            ent["null_instances"] += 1
            continue
        tgt = ent["targets"].setdefault(int(r["value"]),
                                        {"instances": 0, "sources": [], "shapes": []})
        tgt["instances"] += 1
        if r["source"] not in tgt["sources"]:
            tgt["sources"].append(r["source"])
        if r["shape"] not in tgt["shapes"]:
            tgt["shapes"].append(r["shape"])
    return entries


# ----------------------------------------------------------------------- freeze

def freeze(dylib, name, args, out=sys.stdout):
    idx = GameIndex(args.index, args.binary)
    epic = L.EpicDB(Path(args.db))
    steam = L.load_steam(Path(args.steam_dict), ROOT / "data/base")
    known = L.load_known_hashes([])
    disc = discover(Path(dylib), known, epic, steam, args.min_rows, do_code=not args.no_code)
    entries = group_rows(disc["rows"])

    hashes = {}
    status_counts = {}
    conflicts = 0
    pairs = 0
    for h in sorted(entries):
        ent = entries[h]
        out_ent = {"total_instances": ent["total_instances"],
                   "null_instances": ent["null_instances"], "targets": {}}
        if len(ent["targets"]) > 1:
            conflicts += 1
        for value in sorted(ent["targets"]):
            tgt = ent["targets"][value]
            rec = describe_target(idx, value)
            rec.update({"instances": tgt["instances"],
                        "sources": tgt["sources"][:8],
                        "shapes": tgt["shapes"]})
            out_ent["targets"][str(value)] = rec
            pairs += 1
            status_counts[rec["status"]] = status_counts.get(rec["status"], 0) + 1
        hashes[h] = out_ent

    golden = {
        "schema": SCHEMA,
        "tool": "golden_oracle.py",
        "kind": "regression-golden",
        "semantics": SEMANTICS,
        "generated": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "name": name,
        "dylib": {"path": str(dylib), "sha256": sha256_file(Path(dylib)),
                  "size": disc["dylib_size"],
                  "code_literal_pairs_scanned": disc["code"]["pairs"],
                  "code_literals_attributed": disc["code"]["literals"]},
        "game": {"index": str(args.index), "binary": str(idx.binary),
                 "uuid": idx.meta.get("uuid", epic.uuid),
                 "function_count": int(idx.meta.get("function_count", 0)),
                 "db_version": epic.version},
        "discovery": {"min_rows": args.min_rows,
                      "tables": [{"shape": t["shape"], "section": t["section"],
                                  "fileoff": t["fileoff"], "rows": t["rows"]}
                                 for t in disc["tables"]],
                      "rows": len(disc["rows"])},
        "counts": {"hashes": len(hashes), "pairs": pairs,
                   "instances": sum(e["total_instances"] for e in entries.values()),
                   "null_rows": sum(e["null_instances"] for e in entries.values()),
                   "conflicting_hashes": conflicts,
                   "by_status": status_counts},
        "hashes": hashes,
    }
    outdir = Path(args.out)
    outdir.mkdir(parents=True, exist_ok=True)
    path = outdir / ("%s.json" % name)
    path.write_text(json.dumps(golden, indent=1, sort_keys=False) + "\n")

    print("golden_oracle --freeze %s --name %s" % (dylib, name), file=out)
    print("  semantics       : %s" % SEMANTICS, file=out)
    print("  dylib           : %s  sha256 %s  %d bytes"
          % (Path(dylib).name, golden["dylib"]["sha256"][:16], disc["dylib_size"]), file=out)
    print("  game image      : %s  uuid %s  %s functions"
          % (Path(str(idx.binary)).name, golden["game"]["uuid"],
             golden["game"]["function_count"]), file=out)
    print("  table shapes    : %s"
          % (", ".join(sorted({t["shape"] for t in disc["tables"]})) or "none"), file=out)
    print("  tables scanned  : %d runs, %d rows (16-byte, 12-byte and 8-byte shapes)"
          % (len(disc["tables"]), len(disc["rows"])), file=out)
    print("  code literals   : %d movz/movk pairs, %d matching a known address value"
          % (disc["code"]["pairs"], disc["code"]["literals"]), file=out)
    print("  frozen          : %d hashes, %d distinct (hash,target) pairs, %d row instances "
          "(duplicate table copies collapsed)" % (len(hashes), pairs, golden["counts"]["instances"]),
          file=out)
    print("  target status   : %s" % (", ".join("%s=%d" % kv for kv in sorted(status_counts.items()))
                                      or "none"), file=out)
    print("  null targets    : %d hashes hold only value 0 (%d rows) -- reported separately, "
          "never as a mismatch" % (sum(1 for e in entries.values() if not e["targets"]),
                                   golden["counts"]["null_rows"]), file=out)
    if conflicts:
        print("  CONFLICT        : %d hashes bake more than one distinct target" % conflicts,
              file=out)
        for h in sorted(entries):
            if len(entries[h]["targets"]) > 1:
                print("    %d: %s" % (h, ", ".join(sorted(
                    idx.addr(v)[0] or hx(v) for v in entries[h]["targets"]))), file=out)

    bad = [(h, v, r) for h in hashes for v, r in
           ((int(k), rec) for k, rec in hashes[h]["targets"].items())
           if r["status"] in ("not-function-start", "short-non-thunk", "bad-segment")]
    if bad:
        print("  frozen but NOT a valid hook target (%d pairs). Recorded, not endorsed:"
              % len(bad), file=out)
        for h, v, r in bad[:args.limit]:
            f = idx.func(v)
            print("    %-11d %-14s status=%s%s" % (h, r["addr"] or hx(v), r["status"],
                                                   "" if f is None else " (inside function of %d bytes)"
                                                   % f[0]), file=out)
        if len(bad) > args.limit:
            print("    ... (%d more)" % (len(bad) - args.limit), file=out)
    data_targets = [(h, r) for h in hashes for r in hashes[h]["targets"].values()
                    if r["status"] == "data"]
    if data_targets:
        print("  data targets    : %d pairs resolve into __DATA/__DATA_CONST (image-base-relative,"
              " not function starts)" % len(data_targets), file=out)
    print("  wrote           : %s" % path, file=out)
    if args.json:
        Path(args.json).parent.mkdir(parents=True, exist_ok=True)
        Path(args.json).write_text(json.dumps(golden, indent=1) + "\n")
        print("  wrote           : %s" % args.json, file=out)
    return 0


# ------------------------------------------------------------------------ check

def check(candidate, golden_path, args, out=sys.stdout):
    golden = json.loads(Path(golden_path).read_text())
    if golden.get("kind") != "regression-golden":
        raise SystemExit("%s is not a golden_oracle golden file" % golden_path)
    idx = GameIndex(args.index, args.binary)
    epic = L.EpicDB(Path(args.db))
    steam = L.load_steam(Path(args.steam_dict), ROOT / "data/base")
    known = L.load_known_hashes([])
    disc = discover(Path(candidate), known, epic, steam, args.min_rows, do_code=not args.no_code)
    cand = group_rows(disc["rows"])

    ghashes = golden["hashes"]
    gkeys = {int(h) for h in ghashes}
    ckeys = {int(h) for h in cand}

    fails, infos, warns = [], [], []
    agree = 0
    bytes_differ = 0
    null_agree = 0
    sig_checked = 0

    for h in sorted(gkeys & ckeys):
        gent, cent = ghashes[str(h)], cand[h]
        gvals = {int(k): v for k, v in gent["targets"].items()}
        cvals = {int(k): v for k, v in cent["targets"].items()}
        if not gvals and not cvals:
            null_agree += 1
            agree += 1
            continue
        if set(gvals) != set(cvals):
            if gvals and not cvals:
                fails.append(("FAIL:target-changed", h,
                              "golden %s -> candidate value 0 (target lost)"
                              % ",".join(sorted(r["addr"] or hx(v) for v, r in gvals.items()))))
            elif cvals and not gvals:
                infos.append(("INFO:target-added", h,
                              "golden value 0 -> candidate %s"
                              % ",".join(sorted(idx.addr(v)[0] or hx(v) for v in cvals))))
            else:
                fails.append(("FAIL:target-changed", h,
                              "golden %s -> candidate %s"
                              % (",".join(sorted(r["addr"] or hx(v) for v, r in gvals.items())),
                                 ",".join(sorted(idx.addr(v)[0] or hx(v) for v in cvals)))))
            continue
        changed = False
        for v in sorted(gvals):
            grec = gvals[v]
            fresh = describe_target(idx, v)
            sig_g = grec.get("signature") or {}
            sig_c = fresh.get("signature") or {}
            if not sig_g.get("file_backed") or not sig_c.get("file_backed"):
                if not changed:
                    infos.append(("INFO:no-file-bytes", h,
                                  "%s has no bytes in the file image (zero-fill); "
                                  "target compared, signature not" % (grec["addr"] or hx(v))))
                continue
            sig_checked += 1
            if sig_g.get("masked") is not None:
                if sig_g["masked"] != sig_c.get("masked"):
                    changed = True
                    k = next((i for i, (a, b) in enumerate(zip(sig_g["masked"],
                                                               sig_c.get("masked") or []))
                              if a != b), None)
                    detail = ("masked form differs"
                              if k is None else
                              "instruction %d: golden '%s' vs now '%s'"
                              % (k, sig_g["masked"][k], (sig_c.get("masked") or ["<none>"])[k]))
                    fails.append(("FAIL:signature-mismatch", h,
                                  "%s %s [golden bytes %s now %s]"
                                  % (fresh.get("addr"), detail, sig_g.get("bytes16"),
                                     sig_c.get("bytes16"))))
                elif sig_g["bytes16"] != sig_c.get("bytes16"):
                    bytes_differ += 1
            else:
                if sig_g.get("bytes16") != sig_c.get("bytes16"):
                    bytes_differ += 1
                    infos.append(("INFO:data-bytes-differ", h,
                                  "%s golden %s now %s" % (fresh.get("addr"),
                                                           sig_g.get("bytes16"),
                                                           sig_c.get("bytes16"))))
        if not changed:
            agree += 1

    for h in sorted(ckeys - gkeys):
        cent = cand[h]
        vals = sorted(idx.addr(v)[0] or hx(v) for v in cent["targets"]) or ["value 0"]
        infos.append(("INFO:new-hash", h, ", ".join(vals)))
    for h in sorted(gkeys - ckeys):
        gent = ghashes[str(h)]
        vals = sorted(r["addr"] or hx(int(v)) for v, r in gent["targets"].items()) or ["value 0"]
        warns.append(("WARN:missing-hash", h, ", ".join(vals)))

    n_fail_changed = sum(1 for f in fails if f[0] == "FAIL:target-changed")
    n_fail_sig = sum(1 for f in fails if f[0] == "FAIL:signature-mismatch")
    new_hashes = len(ckeys - gkeys)
    missing = len(gkeys - ckeys)

    print("golden_oracle --check %s --against %s" % (candidate, golden_path), file=out)
    print("  semantics       : %s" % SEMANTICS, file=out)
    print("  golden          : %s frozen %s  dylib sha256 %s  game uuid %s"
          % (golden.get("name"), golden.get("generated"),
             (golden.get("dylib") or {}).get("sha256", "")[:16],
             (golden.get("game") or {}).get("uuid")), file=out)
    print("  candidate       : %s  sha256 %s  %d bytes"
          % (Path(candidate).name, sha256_file(Path(candidate))[:16], disc["dylib_size"]),
          file=out)
    now_uuid = idx.meta.get("uuid")
    if now_uuid and golden.get("game", {}).get("uuid") and now_uuid != golden["game"]["uuid"]:
        print("  WARN            : game image uuid differs from the golden's (%s) -- a "
              "signature mismatch below may just mean a different game build" % now_uuid, file=out)
    same_dylib = sha256_file(Path(candidate)) == (golden.get("dylib") or {}).get("sha256")
    print("  candidate dylib : %s the frozen artifact"
          % ("IS" if same_dylib else "is NOT"), file=out)
    print("  hashes          : golden %d, candidate %d, shared %d"
          % (len(gkeys), len(ckeys), len(gkeys & ckeys)), file=out)
    print("  shared result   : agree %d (of which both-null %d), disagree %d, "
          "signatures compared %d" % (agree, null_agree, len(gkeys & ckeys) - agree, sig_checked),
          file=out)

    def emit(items, label):
        if not items:
            return
        print("", file=out)
        print("%-24s %-11s %s" % (label.upper(), "HASH", "DETAIL"), file=out)
        print("-" * 78, file=out)
        for i, (cat, h, detail) in enumerate(items):
            if i >= args.limit:
                print("  ... (%d more)" % (len(items) - args.limit), file=out)
                break
            print("%-24s %-11d %s" % (cat, h, detail), file=out)

    emit(fails, "fails")
    emit(infos, "info")
    emit(warns, "warn")
    print("", file=out)
    print("summary: shared=%d agree=%d FAIL:target-changed=%d FAIL:signature-mismatch=%d "
          "INFO:new-hash=%d WARN:missing-hash=%d INFO:bytes-differ=%d"
          % (len(gkeys & ckeys), agree, n_fail_changed, n_fail_sig, new_hashes, missing,
             bytes_differ), file=out)
    verdict = "PASS" if not fails else "FAIL"
    print("verdict: %s -- %s" % (verdict, "no baked value drifted from the golden artifact"
                                 if not fails else
                                 "%d value(s) drifted from the golden artifact (%d target, %d signature)"
                                 % (len(fails), n_fail_changed, n_fail_sig)), file=out)
    if args.json:
        rep = {"kind": "check", "golden": str(golden_path), "candidate": str(candidate),
               "candidate_sha256": sha256_file(Path(candidate)),
               "golden_sha256": (golden.get("dylib") or {}).get("sha256"),
               "same_dylib": same_dylib, "verdict": verdict,
               "counts": {"golden_hashes": len(gkeys), "candidate_hashes": len(ckeys),
                          "shared": len(gkeys & ckeys), "agree": agree,
                          "both_null": null_agree,
                          "fail_target_changed": n_fail_changed,
                          "fail_signature_mismatch": n_fail_sig,
                          "info_new_hash": new_hashes, "warn_missing_hash": missing,
                          "info_bytes_differ": bytes_differ},
               "findings": [{"category": c, "hash": h, "detail": d} for c, h, d in
                            fails + infos + warns]}
        Path(args.json).parent.mkdir(parents=True, exist_ok=True)
        Path(args.json).write_text(json.dumps(rep, indent=1) + "\n")
        print("wrote %s" % args.json, file=out)
    return 0 if not fails else 1


# ------------------------------------------------------------------------- main

def main(argv=None):
    ap = argparse.ArgumentParser(
        description="Freeze / re-check the addresses a Cyberpunk 2077 macOS plugin dylib bakes.",
        epilog=SEMANTICS, formatter_class=argparse.RawDescriptionHelpFormatter)
    mode = ap.add_mutually_exclusive_group(required=True)
    mode.add_argument("--freeze", metavar="DYLIB", help="freeze a golden file from this dylib")
    mode.add_argument("--check", metavar="DYLIB", help="check this dylib against --against")
    ap.add_argument("--name", help="golden name (--freeze); writes out/golden/<name>.json")
    ap.add_argument("--against", help="golden JSON to check against (--check)")
    ap.add_argument("--out", default=str(DEFAULT_OUTDIR), help="golden output dir (default out/golden)")
    ap.add_argument("--json", help="also write the machine-readable report here")
    ap.add_argument("--index", default=str(DEFAULT_INDEX), help="out/epic25_index.sqlite")
    ap.add_argument("--db", default=str(DEFAULT_DB), help="data/epic25_db.json (hash universe)")
    ap.add_argument("--steam-dict", default=str(DEFAULT_STEAM_DICT),
                    help="out/steam_values.json (Steam value -> hash, for code literals)")
    ap.add_argument("--binary", default=None, help="game image (default: from the index meta table)")
    ap.add_argument("--min-rows", type=int, default=4,
                    help="minimum rows for a discovered table (default 4)")
    ap.add_argument("--no-code", action="store_true", help="skip movz/movk code-literal discovery")
    ap.add_argument("--limit", type=int, default=60, help="max lines listed per category (default 60)")
    args = ap.parse_args(argv)

    if args.freeze:
        if not args.name:
            ap.error("--freeze needs --name")
        return freeze(args.freeze, args.name, args)
    if not args.against:
        ap.error("--check needs --against GOLDEN.json")
    return check(args.check, args.against, args)


if __name__ == "__main__":
    sys.exit(main())
