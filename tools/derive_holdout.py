#!/usr/bin/env python3
"""Lane I - blind, from-scratch re-derivation of a holdout for an address scorer.

Why this tool exists
--------------------
`tools/anchor_provenance.py` showed that only 24 of the 354 verified Epic anchors
have a *stated, non-cluster* derivation method, so a scorer calibrated against them is
calibrating against the Codeware gate, not against reality. Its recommendation: draw a
deterministic sample of `unknown` anchors and re-derive them from scratch, by hand (here:
by one independent method), before the scorer ever sees them.

What makes this holdout honest
------------------------------
1.  The candidate pool is *not* chosen by us: it is `out/holdout/anchor_provenance.json`
    -> anchors with class == "unknown" and material_available == True (51 of them), further
    restricted to anchors that still carry a Steam RVA in data/base/*.json (all 51 do).
2.  The sample is seeded (`random.Random(25)`), and the rule that picks it is written down
    below, before any address is derived.
3.  **The derivation code path never sees the Epic offset of a selected anchor.**
    `select` and `derive` load `data/epic25_db.json` through `load_db_masked()`, which keeps
    only `hash` and `verified` and drops `offset` entirely. Only the `compare` subcommand
    loads the real values, and it refuses to run before a derivation block is frozen.
4.  One method per anchor, fixed *before* derivation by a material rule (see
    `METHOD_RULE`). No method shopping: if the pre-registered method does not yield a single
    unambiguous answer, the anchor is recorded as `failed` with the reason. Nothing is snapped
    to a containing function, nothing is substituted.
5.  `cluster_delta` is not implemented in this file at all - it is the heuristic under test.
6.  Blocks are frozen by sha256: `derive` refuses to run twice, `compare` verifies that the
    selection and derivation blocks are byte-identical to what was frozen.

Usage
-----
    python3 tools/derive_holdout.py select      [--out out/holdout/derived_anchors.json]
    python3 tools/derive_holdout.py derive      [--dry-run] [--out ...]
    python3 tools/derive_holdout.py compare     [--out ...]
    python3 tools/derive_holdout.py self-check  [--out ...]
    python3 tools/derive_holdout.py probe --name MeshAppearance_ReleaseReference
                                                # positive/negative control on a NON-holdout anchor

`probe` is for validating the machinery against anchors that are not in the holdout.
"""
import argparse
import glob
import hashlib
import json
import os
import random
import re
import sqlite3
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_OUT = os.path.join(ROOT, "out", "holdout", "derived_anchors.json")
DB = os.path.join(ROOT, "data", "epic25_db.json")
PROV = os.path.join(ROOT, "out", "holdout", "anchor_provenance.json")
RE_EVIDENCE = os.path.join(ROOT, "data", "re_evidence.json")
INDEX = os.path.join(ROOT, "out", "epic25_index.sqlite")
STEAM_DBS = sorted(glob.glob(os.path.join(ROOT, "data", "base", "*.json")))
DEFAULT_GAME = (os.environ.get("GAME") or os.environ.get("CP2077_GAME")
                or "/Users/Shared/Epic Games/Cyberpunk2077")
BINARY = os.path.join(DEFAULT_GAME, "Cyberpunk2077.app", "Contents", "MacOS", "Cyberpunk2077")

# ------------------------------------------------------------------ frozen parameters
SEED = 25                # Lane H suggested random.Random(25); fixed before selection
SAMPLE_N = 15
MAX_PER_PREFIX = 2       # diversity guard: at most 2 anchors sharing a name prefix
MIN_FSIZE = 16           # "an exact LC_FUNCTION_STARTS entry with size >= 16"

# The method rule. Fixed *before* any derivation, applied by `choose_method()`.
METHOD_RULE = {
    "string_xref": ("data/re_evidence.json documents at least one literal string for this "
                    "anchor name (kind 'strings'); the string is located in the Epic binary "
                    "and its ADRP+ADD / ADRP+LDR referrers are resolved to LC_FUNCTION_STARTS "
                    "entries"),
    "symbol_export": ("no documented string exists for this anchor name; instead the index "
                      "`symbols` table (nm -m) is searched for a unique Itanium-mangled symbol "
                      "whose nested-name components end with the anchor name"),
}
ALLOWED_METHODS = ("string_xref", "symbol_export")
FORBIDDEN_METHODS = ("cluster_delta",)   # the heuristic under test; not implemented here


# ------------------------------------------------------------------ helpers
def sha256_block(obj):
    """Stable hash of a JSON block: sorted keys, no whitespace ambiguity."""
    return hashlib.sha256(json.dumps(obj, sort_keys=True, separators=(",", ":"),
                                     ensure_ascii=False).encode("utf-8")).hexdigest()


def norm_offset(s):
    if not s:
        return None
    s = str(s).strip()
    if re.fullmatch(r"0x[0-9a-fA-F]+", s):
        v = int(s, 16)
        if v >= 0x100000000:
            return "1:0x%x" % (v - 0x100000000)
        return "1:0x%x" % v
    m = re.fullmatch(r"(\d+):0x([0-9a-fA-F]+)", s)
    if m:
        return "%s:0x%x" % (m.group(1), int(m.group(2), 16))
    return None


def load_db_masked():
    """Epic DB **membership only**: hash -> verified bool. The offset is deliberately dropped
    here so that `select` and `derive` cannot read (or leak) the answer they are testing."""
    with open(DB) as f:
        d = json.load(f)
    masked = {}
    for row in d.get("Addresses", []):
        masked[str(row["hash"])] = bool(row.get("verified"))
    return masked, d.get("game_version", "")


def load_pool():
    """The 51-anchor candidate pool, exactly as Lane H defined it:
    class == 'unknown' AND material_available, plus a Steam RVA in data/base/*.json."""
    with open(PROV) as f:
        prov = json.load(f)
    steam = {}
    for p in STEAM_DBS:
        with open(p) as f:
            d = json.load(f)
        for row in d.get("Addresses", []):
            steam.setdefault(str(row["hash"]), []).append(
                {"source": os.path.relpath(p, ROOT), "offset": norm_offset(row.get("offset")),
                 "verified": bool(row.get("verified"))})
    masked, _ = load_db_masked()
    pool = []
    for a in prov["anchors"]:
        h = str(a["hash"])
        # NOTE: a["offset"] (the Epic answer) is never read here.
        if a["class"] != "unknown" or not a.get("material_available"):
            continue
        if h not in steam:
            continue
        if not masked.get(h):
            continue
        hit = sorted(steam[h], key=lambda r: (not r["verified"], r["source"]))
        pool.append({"hash": h, "name": a.get("name") or "",
                     "steam": hit[0]["offset"], "steam_all": hit,
                     "subclass": a.get("subclass", "")})
    pool.sort(key=lambda r: r["hash"])
    return pool


def steam_page(x):
    o = norm_offset(x)
    return None if o is None else int(o.split("0x")[1], 16) >> 12


def sample(pool):
    """Deterministic seeded sample. Rule, fixed before derivation:
      * shuffle `random.Random(SEED)` over the pool sorted by hash;
      * accept if the name prefix (text before the first '_') is used < MAX_PER_PREFIX times
        and the Steam RVA lies on a page not already taken (so no two selected anchors can be
        the same function/alias);
      * stop at SAMPLE_N. If the caps cannot be met, relax MAX_PER_PREFIX and record it."""
    rng = random.Random(SEED)
    order = [dict(a) for a in pool]
    rng.shuffle(order)
    caps = [MAX_PER_PREFIX, MAX_PER_PREFIX + 1, 10 ** 6]
    chosen, used_cap = [], None
    for cap in caps:
        chosen = []
        per_prefix, pages = {}, set()
        for a in order:
            prefix = a["name"].split("_")[0] if a["name"] else a["hash"]
            if per_prefix.get(prefix, 0) >= cap:
                continue
            pg = steam_page(a["steam"])
            if pg is not None and pg in pages:
                continue
            per_prefix[prefix] = per_prefix.get(prefix, 0) + 1
            if pg is not None:
                pages.add(pg)
            chosen.append(a)
            if len(chosen) == SAMPLE_N:
                break
        used_cap = cap
        if len(chosen) == SAMPLE_N:
            break
    return chosen, {"seed": SEED, "n": SAMPLE_N, "max_per_prefix": used_cap,
                    "shuffle_order": "hash-sorted pool, shuffled by random.Random(seed)",
                    "steam_page_unique": True,
                    "relaxed_from": MAX_PER_PREFIX if used_cap != MAX_PER_PREFIX else None}


# ------------------------------------------------------------------ binary/xref machinery
class Image:
    """__TEXT word scan: every ADRP+ADD and ADRP+LDR pair, plus function starts."""

    def __init__(self):
        import numpy as np
        self.np = np
        self.t0 = time.time()
        self.con = sqlite3.connect(INDEX)
        seg = dict((r[0], r[1:]) for r in self.con.execute(
            "select name,vmaddr,vmsize,fileoff,filesize from segments"))
        self.text_vm, self.text_size, _, _ = seg["__TEXT"]
        with open(BINARY, "rb") as f:
            raw = f.read(self.text_size)
        self.raw = raw
        w = np.frombuffer(raw, dtype="<u4").astype(np.uint64)
        adrp = (w & np.uint64(0x9F000000)) == np.uint64(0x90000000)
        idx = np.nonzero(adrp)[0]
        idx = idx[idx + 1 < len(w)]
        wa, nb = w[idx], w[idx + 1]
        imm = (((wa >> np.uint64(5)) & np.uint64(0x7FFFF)) << np.uint64(2)) | \
              ((wa >> np.uint64(29)) & np.uint64(3))
        imm = imm.astype(np.int64)
        imm = np.where(imm >= (1 << 20), imm - (1 << 21), imm)
        self.pc = idx.astype(np.int64) * 4 + self.text_vm
        pages = (self.pc & ~np.int64(0xFFF)) + (imm << 12)
        same_rd = (wa & np.uint64(0x1F)) == (nb & np.uint64(0x1F))
        add_like = ((nb & np.uint64(0x7F800000)) == np.uint64(0x11000000)) | \
                   ((nb & np.uint64(0x7F800000)) == np.uint64(0x51000000))
        self.add_sel = add_like & same_rd
        self.add_t = pages + (((nb >> np.uint64(10)) & np.uint64(0xFFF)).astype(np.int64) <<
                              (((nb >> np.uint64(22)) & np.uint64(3)).astype(np.int64) * 12))
        ldr_like = (nb & np.uint64(0xFFC00000)) == np.uint64(0xF9400000)
        ldr_sel = ldr_like & same_rd
        slot = pages + (((nb >> np.uint64(10)) & np.uint64(0xFFF)).astype(np.int64) << 3)
        # resolve ADRP+LDR data slots to the pointer they load (literal string pointer)
        self.ldr = {}
        for s, p in zip(slot[ldr_sel].tolist(), self.pc[ldr_sel].tolist()):
            o = s - self.text_vm
            if 0 <= o < len(raw) - 8:
                self.ldr.setdefault(int.from_bytes(raw[o:o + 8], "little"), []).append(p)
        rows = self.con.execute("select start,size from functions order by start").fetchall()
        self.starts = np.array([r[0] for r in rows], dtype=np.int64)
        self.sizes = np.array([r[1] for r in rows], dtype=np.int64)
        self.fmap = dict(zip(self.starts.tolist(), self.sizes.tolist()))
        self.build_s = time.time() - self.t0

    def string_addrs(self, text):
        return [int(r[0]) for r in self.con.execute(
            "select addr from strings where text=?", (text,))]

    def xrefs(self, target):
        """Instruction pcs that materialise `target` via ADRP+ADD or ADRP+LDR."""
        pcs = list(self.pc[self.add_sel & (self.add_t == target)])
        pcs += self.ldr.get(target, [])
        return sorted({int(p) for p in pcs})

    def fn_of(self, pc):
        """LC_FUNCTION_STARTS entry containing `pc`."""
        i = int(self.np.searchsorted(self.starts, pc, side="right")) - 1
        if i < 0:
            return None, None
        return int(self.starts[i]), int(self.sizes[i])

    # -- symbol method (minimal Itanium nested-name parser; c++filt on this host does not
    #    demangle, and no cxxfilt module is installed, so we parse the prefix we need)
    def symbol_index(self):
        if getattr(self, "_sym", None) is not None:
            return self._sym
        idx = {}
        for name, addr in self.con.execute("select name,addr from symbols"):
            comps = parse_itanium_components(name)
            if comps:
                idx.setdefault(comps, []).append(int(addr))
        self._sym = idx
        return idx


def parse_itanium_components(name):
    """'_ZN3job8JobQueue7SyncWaitEv' -> ('job','JobQueue','SyncWait').
    Returns () unless the symbol is a plain nested-name function symbol."""
    s = name
    if s.startswith("__"):
        s = s[1:]                     # the Mach-O leading underscore
    if not s.startswith("_ZN"):
        return ()
    i, comps = 3, []
    while i < len(s):
        if s[i] == "E":
            return tuple(comps)
        j = i
        while j < len(s) and s[j].isdigit():
            j += 1
        if j == i:
            return ()
        n = int(s[i:j])
        comp = s[j:j + n]
        if len(comp) != n or not comp:
            return ()
        comps.append(comp)
        i = j + n
    return ()


# ------------------------------------------------------------------ derivation methods
def documented_strings(name):
    """Literals that data/re_evidence.json (upstream RE docs) attributes to this anchor."""
    with open(RE_EVIDENCE) as f:
        re_ev = json.load(f)
    out = {}
    for e in re_ev.get("by_name", {}).get(name, []):
        for s in e.get("strings") or []:
            out.setdefault(s, []).append("%s:%s" % (e.get("source_file"), e.get("line")))
    return out


def choose_method(name):
    docs = documented_strings(name)
    if docs:
        return "string_xref", "documented strings: " + json.dumps(sorted(docs)), sorted(docs)
    return "symbol_export", "no documented string for this name in data/re_evidence.json", []


def derive_string_xref(img, name, doc_strings):
    """One method: documented string -> xrefs -> LC_FUNCTION_STARTS. All-or-nothing."""
    present, absent = [], []
    per = []
    for s in doc_strings:
        addrs = img.string_addrs(s)
        if not addrs:
            absent.append(s)
            continue
        fns = set()
        xr = []
        for a in addrs:
            for pc in img.xrefs(a):
                st, sz = img.fn_of(pc)
                if st is not None:
                    fns.add(st)
                xr.append({"string_addr": "1:0x%x" % (a - img.text_vm),
                           "pc": "1:0x%x" % (pc - img.text_vm),
                           "function": None if st is None else "1:0x%x" % (st - img.text_vm)})
        present.append(s)
        per.append({"string": s, "occurrences": len(addrs), "xrefs": xr,
                    "referring_functions": sorted("1:0x%x" % (f - img.text_vm) for f in fns)})
    evidence = {"method": "string_xref", "strings_documented": doc_strings,
                "strings_present_in_build": present, "strings_absent_from_build": absent,
                "per_string": per}
    if not present:
        return None, "failed", ("none of the documented strings for '%s' exists in the Epic "
                                "build (%s) - the method cannot be applied"
                                % (name, ", ".join(repr(s) for s in absent))), evidence
    inter = None
    for p in per:
        fns = {int(x.split("0x")[1], 16) for x in p["referring_functions"]}   # image-relative
        inter = fns if inter is None else (inter & fns)
    evidence["intersection"] = sorted("1:0x%x" % f for f in inter)
    if len(inter) == 0:
        return None, "failed", ("no single function references all documented strings that "
                                "exist in the build; per-string referring functions: %s"
                                % json.dumps({p["string"]: p["referring_functions"]
                                              for p in per})), evidence
    if len(inter) > 1:
        return None, "failed", ("ambiguous: %d functions reference the documented strings: %s"
                                % (len(inter), ", ".join("1:0x%x" % f for f in sorted(inter)))), evidence
    cand = sorted(inter)[0]                       # image-relative, __TEXT
    evidence["candidate"] = "1:0x%x" % cand
    return cand, "derived", "", evidence


def derive_symbol_export(img, name):
    """One method: unique exported symbol whose nested-name components end with the anchor
    name ('job::JobQueue::SyncWait' -> 'JobQueue_SyncWait')."""
    idx = img.symbol_index()
    parts = tuple(name.split("_"))
    hits = []
    for comps, addrs in idx.items():
        if len(comps) >= len(parts) and tuple(comps[-len(parts):]) == parts:
            for a in addrs:
                hits.append({"symbol": "_Z" + "N" + "".join("%d%s" % (len(c), c) for c in comps)
                             + "E", "components": list(comps), "addr": "1:0x%x" % (a - img.text_vm)})
    hits.sort(key=lambda r: (r["addr"], r["symbol"]))
    evidence = {"method": "symbol_export", "name_parts": list(parts),
                "matching_symbols": hits[:20], "n_matching_symbols": len(hits)}
    uniq = sorted({int(h["addr"].split("0x")[1], 16) for h in hits})   # image-relative
    if not hits:
        return None, "failed", ("no exported symbol's nested-name components end with %s"
                                % "_".join(parts)), evidence
    if len(uniq) > 1:
        return None, "failed", ("ambiguous: %d distinct symbol addresses match %s"
                                % (len(uniq), "_".join(parts))), evidence
    cand = uniq[0]
    evidence["candidate"] = "1:0x%x" % cand
    return cand, "derived", "", evidence


# ------------------------------------------------------------------ subcommands
def pp(checks, name, ok, detail):
    checks.append({"check": name, "status": "PASS" if ok else "FAIL", "detail": detail})
    print("[%s] %s: %s" % ("PASS" if ok else "FAIL", name, detail))
    return ok


def cmd_select(args):
    pool = load_pool()
    chosen, rule = sample(pool)
    masked, game_version = load_db_masked()
    sel = {"pool": {"definition": ("class == 'unknown' AND material_available in "
                                   "out/holdout/anchor_provenance.json, has a Steam RVA in "
                                   "data/base/*.json, verified in data/epic25_db.json"),
                    "size": len(pool)},
           "rule": rule,
           "anchors": [{"hash": a["hash"], "name": a["name"], "steam_rva": a["steam"],
                        "steam_rvas_all": a["steam_all"],
                        "provenance_subclass": a["subclass"]} for a in chosen]}
    checks = []
    ok = True
    ok &= pp(checks, "D1-pool", len(pool) == 51,
             "%d candidate anchors (Lane H reports 51)" % len(pool))
    ok &= pp(checks, "D2-selection", len(sel["anchors"]) == SAMPLE_N and
             len({a["hash"] for a in sel["anchors"]}) == SAMPLE_N,
             "%d unique hashes selected with seed %d" % (len(sel["anchors"]), SEED))
    pages = [steam_page(a["steam_rva"]) for a in sel["anchors"]]
    ok &= pp(checks, "D3-distinct", len(set(pages)) == len(pages),
             "all %d selected anchors occupy distinct Steam 4 KiB pages" % len(pages))
    keys = set().union(*[set(a) for a in sel["anchors"]])
    ok &= pp(checks, "D4-no-epic-offset",
             keys == {"hash", "name", "steam_rva", "steam_rvas_all", "provenance_subclass"},
             "selection rows carry exactly %s - no Epic offset field; DB loaded offset-masked"
             % sorted(keys))
    ok &= pp(checks, "D5-pool-membership", all(a["hash"] in {p["hash"] for p in pool}
                                               for a in sel["anchors"]),
             "every selected hash is a member of the 51-anchor pool")

    doc = {"schema": "lane-i-holdout/1", "generated": now(), "tool": "tools/derive_holdout.py",
           "game_version": game_version,
           "protocol": [
               "1. seeded selection from Lane H's 51-anchor pool, frozen before derivation",
               "2. one pre-registered independent method per anchor, no DB offset visible",
               "3. derivation block frozen by sha256",
               "4. comparison against data/epic25_db.json only after the freeze",
           ],
           "masked_db_note": ("`select` and `derive` load data/epic25_db.json with offsets "
                              "dropped (hash + verified only): the derivation path cannot see "
                              "the value it is testing. `cluster_delta` is not implemented."),
           "selection": sel,
           "selection_sha256": sha256_block(sel),
           "derivations": None,
           "derivations_sha256": None,
           "comparison": None}
    if args.dry_run:
        print(json.dumps(sel["anchors"], indent=1))
        print("dry-run: nothing written")
        return 0 if ok else 1
    if os.path.exists(args.out):
        print("refusing to overwrite frozen selection: %s (delete it yourself if you really "
              "mean to re-draw)" % args.out, file=sys.stderr)
        return 2
    write_json(args.out, doc)
    print("wrote %s (%d bytes)" % (args.out, os.path.getsize(args.out)))
    return 0 if ok else 1


def cmd_derive(args):
    doc = read_json(args.out)
    if doc.get("derivations") is not None and not args.dry_run:
        print("derivations already frozen in %s (sha256 %s); refusing to re-derive"
              % (args.out, doc.get("derivations_sha256")), file=sys.stderr)
        return 2
    if doc.get("selection_sha256") != sha256_block(doc["selection"]):
        print("selection block does not match its frozen sha256", file=sys.stderr)
        return 3
    img = Image()
    print("index/binary scanned in %.2fs (%d functions, %d ldr slots)"
          % (img.build_s, len(img.starts), sum(len(v) for v in img.ldr.values())))
    rows = []
    for a in doc["selection"]["anchors"]:
        method, why, doc_strings = choose_method(a["name"])
        assert method in ALLOWED_METHODS and method not in FORBIDDEN_METHODS
        if method == "string_xref":
            cand, status, reason, ev = derive_string_xref(img, a["name"], doc_strings)
        else:
            cand, status, reason, ev = derive_symbol_export(img, a["name"])
        ev["method_chosen_because"] = why
        row = {"hash": a["hash"], "name": a["name"], "method": method, "status": status,
               "derived_offset": None, "exact_function_start": False, "function_size": None,
               "failure_reason": reason or "", "evidence": ev}
        if status == "derived":
            size = img.fmap.get(cand + img.text_vm)     # LC_FUNCTION_STARTS lookup, absolute
            row["derived_offset"] = "1:0x%x" % cand
            row["exact_function_start"] = size is not None
            row["function_size"] = size
            if size is None or size < MIN_FSIZE:
                # the referenced address is not an LC_FUNCTION_STARTS entry with size >= 16
                row["status"] = "failed"
                row["failure_reason"] = ("derived address %s is not an exact "
                                         "LC_FUNCTION_STARTS entry with size >= %d"
                                         % (row["derived_offset"], MIN_FSIZE))
                row["derived_offset"] = None
        rows.append(row)
        print("  %-11s %-42s %-12s %s%s" % (a["hash"], a["name"][:42], method, row["status"],
                                            " " + (row["derived_offset"] or row["failure_reason"][:70])))
    deriv = {"rule": METHOD_RULE, "min_function_size": MIN_FSIZE, "anchors": rows}
    checks = []
    ok = True
    ok &= pp(checks, "D6-one-method-per-anchor",
             all(r["method"] in ALLOWED_METHODS for r in rows) and len(rows) == SAMPLE_N,
             "%d/%d derivations use exactly one pre-registered method from %s"
             % (len(rows), SAMPLE_N, list(ALLOWED_METHODS)))
    ok &= pp(checks, "D7-no-cluster-delta",
             not any(r["method"] in FORBIDDEN_METHODS for r in rows),
             "cluster_delta is not implemented or used anywhere in this tool")
    ok &= pp(checks, "D8-status-domain",
             all(r["status"] in ("derived", "failed") for r in rows),
             "%d derived, %d failed"
             % (sum(r["status"] == "derived" for r in rows),
                sum(r["status"] == "failed" for r in rows)))
    ok &= pp(checks, "D9-derived-are-function-starts",
             all((not r["derived_offset"]) or (r["exact_function_start"] and
                                               (r["function_size"] or 0) >= MIN_FSIZE)
                 for r in rows),
             "every derived offset is an exact LC_FUNCTION_STARTS entry with size >= 16")
    deriv["checks"] = checks
    if args.dry_run:
        print("dry-run: nothing written")
        return 0 if ok else 1
    doc["derivations"] = deriv
    doc["derivations_sha256"] = sha256_block(deriv)
    write_json(args.out, doc)
    print("froze derivations, sha256 %s" % doc["derivations_sha256"])
    return 0 if ok else 1


def cmd_compare(args):
    doc = read_json(args.out)
    if doc.get("derivations") is None:
        print("no frozen derivation block in %s; run `derive` first" % args.out, file=sys.stderr)
        return 2
    if doc.get("comparison") is not None:
        print("comparison already present", file=sys.stderr)
        return 2
    checks = []
    ok = True
    ok &= pp(checks, "D10-selection-unchanged",
             doc["selection_sha256"] == sha256_block(doc["selection"]),
             "selection still matches frozen sha256 %s" % doc["selection_sha256"][:16])
    ok &= pp(checks, "D11-derivations-unchanged",
             doc["derivations_sha256"] == sha256_block(doc["derivations"]),
             "derivation block still matches frozen sha256 %s" % doc["derivations_sha256"][:16])
    with open(DB) as f:
        db = json.load(f)
    byhash = {str(r["hash"]): r for r in db.get("Addresses", [])}
    rows = []
    for r in doc["derivations"]["anchors"]:
        d = byhash.get(r["hash"])
        db_off = norm_offset(d.get("offset")) if d else None
        agree = None
        if r["derived_offset"] and db_off:
            agree = r["derived_offset"].lower() == db_off.lower()
        rows.append({"hash": r["hash"], "name": r["name"], "method": r["method"],
                     "status": r["status"], "derived": r["derived_offset"],
                     "db_offset": db_off, "db_verified": bool(d.get("verified")) if d else None,
                     "agree": agree})
        print("  %-11s %-40s %-18s db %-16s %s" %
              (r["hash"], r["name"][:40], (r["derived_offset"] or r["status"]),
               db_off, {True: "AGREE", False: "DISAGREE", None: "-"}[agree]))
    n_der = sum(1 for r in rows if r["status"] == "derived")
    n_agree = sum(1 for r in rows if r["agree"] is True)
    n_disagree = sum(1 for r in rows if r["agree"] is False)
    n_fail = sum(1 for r in rows if r["status"] == "failed")
    comp = {"rows": rows,
            "counts": {"selected": len(rows), "derived": n_der, "failed": n_fail,
                       "agreed_with_db": n_agree, "disagreed_with_db": n_disagree,
                       "not_comparable": len(rows) - n_agree - n_disagree},
            "checks": checks,
            "baselines_not_computed": [
                "cluster-delta-only baseline (Lane H step 4): not computed here - cluster_delta "
                "is the heuristic under test and this lane deliberately does not implement it; "
                "Lane E computes it on this same frozen set",
            ]}
    doc["comparison"] = comp
    write_json(args.out, doc)
    print("\n%d selected / %d derived / %d failed / %d agreed / %d disagreed"
          % (len(rows), n_der, n_fail, n_agree, n_disagree))
    print("wrote comparison block")
    return 0 if ok else 1


def cmd_probe(args):
    """Control experiment on a NON-holdout anchor: run the same machinery and report what the
    method alone says. Used to validate the tool (see the lane report); it never touches the
    holdout file and never writes anything."""
    img = Image()
    method, why, doc_strings = choose_method(args.name)
    print("method:", method, "-", why)
    if method == "string_xref":
        cand, status, reason, ev = derive_string_xref(img, args.name, doc_strings)
    else:
        cand, status, reason, ev = derive_symbol_export(img, args.name)
    ev.pop("method_chosen_because", None)
    print(json.dumps(ev, indent=1)[:4000])
    print("status:", status, "candidate:", None if cand is None else "1:0x%x" % cand,
          "is_function_start:", img.fmap.get((cand or 0) + img.text_vm), reason)
    return 0 if status == "derived" else 1


def cmd_self_check(args):
    checks = []
    ok = True
    doc = read_json(args.out)
    ok &= pp(checks, "D12-json-valid", True, "re-parsed %s" % args.out)
    ok &= pp(checks, "D13-order", doc.get("selection") is not None and
             (doc.get("derivations") is None or doc.get("derivations_sha256") ==
              sha256_block(doc["derivations"])),
             "selection first; derivation block, if present, matches its frozen hash")
    ok &= pp(checks, "D14-comparison-last",
             doc.get("comparison") is None or doc.get("derivations") is not None,
             "a comparison block only exists on top of a frozen derivation block")
    keys = set().union(*[set(a) for a in doc["selection"]["anchors"]])
    ok &= pp(checks, "D15-selection-has-no-epic-offset",
             keys == {"hash", "name", "steam_rva", "steam_rvas_all", "provenance_subclass"},
             "selection rows carry exactly %s - no Epic offset field" % sorted(keys))
    if doc.get("comparison"):
        c = doc["comparison"]["counts"]
        ok &= pp(checks, "D16-counts-consistent",
                 c["derived"] + c["failed"] == c["selected"] and
                 c["agreed_with_db"] + c["disagreed_with_db"] + c["not_comparable"] == c["selected"],
                 "derived %d + failed %d = selected %d; agree %d + disagree %d + n/a %d = %d"
                 % (c["derived"], c["failed"], c["selected"], c["agreed_with_db"],
                    c["disagreed_with_db"], c["not_comparable"], c["selected"]))
    print("\nacceptance: %d/%d checks passed" % (sum(c["status"] == "PASS" for c in checks),
                                                 len(checks)))
    return 0 if ok else 1


# ------------------------------------------------------------------ io
def now():
    return time.strftime("%Y-%m-%dT%H:%M:%S%z")


def read_json(p):
    with open(p) as f:
        return json.load(f)


def write_json(p, obj):
    os.makedirs(os.path.dirname(p), exist_ok=True)
    tmp = p + ".tmp"
    with open(tmp, "w") as f:
        json.dump(obj, f, indent=2, sort_keys=False)
        f.write("\n")
    os.replace(tmp, p)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0],
                                epilog="subcommands: select, derive, compare, self-check, probe")
    ap.add_argument("cmd", choices=["select", "derive", "compare", "self-check", "probe"])
    ap.add_argument("--out", default=DEFAULT_OUT)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--name", default=None, help="probe: anchor name to run the method on")
    args = ap.parse_args(argv)
    if args.cmd == "probe":
        if not args.name:
            ap.error("probe needs --name")
        return cmd_probe(args)
    return {"select": cmd_select, "derive": cmd_derive, "compare": cmd_compare,
            "self-check": cmd_self_check}[args.cmd](args)


if __name__ == "__main__":
    sys.exit(main())
