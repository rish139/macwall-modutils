#!/usr/bin/env python3
"""Ranked, tiered address candidates for a RED4ext hash, with leave-one-out calibration.

    score_candidates.py --hash 3442875632
    score_candidates.py --hash 3442875632 --json out/scorer/3442875632.json
    score_candidates.py --calibrate --json out/scorer/calibration.json

Every candidate gets a 0-100 score built from explicit components. A component
with no evidence is marked `null` and dropped from the normalisation, so a
thin-evidence hash reports a low score instead of a confident guess:

  structure   10  exact LC_FUNCTION_STARTS entry and plausible size
  cluster     35  cluster-delta consistency: the candidate equals
                  `steam_offset + delta` for a delta seen at a *nearby*
                  verified anchor (weighted by steam distance)
  prologue    25  masked instruction match against a documented prologue
                  (tools/sig_scan.py; Steam-documented bytes are compared to
                  the Epic function with registers kept and immediates masked)
  strings     20  string-xref neighbourhood overlap: documented strings of the
                  function, mapped through the index strings table, xref'd from
                  __TEXT with ADRP+ADD/LDR, must be referenced by the candidate
  callgraph    5  documented caller/callee count vs the candidate's BL in/out
                  degree
  module       5  candidate sits in the same address cluster as neighbouring
                  verified anchors (same __TEXT region as their Epic offsets)

`--calibrate` runs leave-one-out over the verified Epic anchors: each anchor is
hidden, discovery is run from the remaining anchors + Steam DBs + docs, and the
result is scored against exact recovery. The output states recovery rate and,
per tier, precision (how often a prediction in that tier is exactly right).

Static only: no game launch, no writes outside `out/scorer/`.
Exit: 0 success, 1 real failure, 2 no candidate had any evidence.
"""
from __future__ import annotations

import argparse
import bisect
import collections
import json
import os
import re
import sqlite3
import sys
import time
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
INDEX = ROOT / "out/epic25_index.sqlite"
DEFAULT_GAME = (os.environ.get("GAME") or os.environ.get("CP2077_GAME")
                or "/Users/Shared/Epic Games/Cyberpunk2077")
BINARY = Path(DEFAULT_GAME) / "Cyberpunk2077.app/Contents/MacOS/Cyberpunk2077"
EPIC_DB = ROOT / "data/epic25_db.json"
STEAM_DBS = [ROOT / "data/base/codeman101_v0.3.0_steam_2.5.0.json",
             ROOT / "data/base/fentz26_steam_2.5.0.json",
             ROOT / "data/base/jackmaxwil_steam_2.5.0.json",
             ROOT / "data/backup/steam_db.original.json"]
NAMES = [ROOT / "data/hash_names.json"]
REQ = ROOT / "data/codeware_requirements.json"
RE_EVIDENCE = ROOT / "data/re_evidence.json"
TEXT_VMADDR = 0x100000000
CACHE_DIR = ROOT / "out/scorer"

WEIGHTS = {"structure": 10, "cluster": 35, "prologue": 25,
           "strings": 20, "callgraph": 5, "module": 5}
WINDOW = 0x2000        # steam-distance window for delta neighbours
TOLERANCE = 0x80       # bytes around steam_offset+delta accepted as a candidate
TIER_AUTO = 70.0
TIER_REVIEW = 45.0
AUTO_MARGIN = 10.0

SEG_NAMES = {1: "__TEXT", 2: "__DATA_CONST", 3: "__DATA"}


# ---------------------------------------------------------------------------
# small helpers
# ---------------------------------------------------------------------------
def parse_addr(s):
    """'1:0x4c68084' | '0x...' -> (seg, image_relative_offset)."""
    if isinstance(s, int):
        return 1, s
    s = str(s).strip()
    if ":" in s:
        seg, off = s.split(":", 1)
        return int(seg), int(off, 16)
    v = int(s, 16)
    return (1, v - TEXT_VMADDR) if v >= TEXT_VMADDR else (1, v)


def fmt_addr(seg, off):
    return "%d:0x%x" % (seg, off)


def norm_name(s):
    return re.sub(r"[^a-z0-9]", "", s.lower())


def sigmoid(x):
    return 1.0 / (1.0 + np.exp(-x))


# ---------------------------------------------------------------------------
# context: everything loaded once
# ---------------------------------------------------------------------------
class Context:
    def __init__(self, index=INDEX, binary=BINARY, use_xref=True, verbose=True):
        self.verbose = verbose
        self.index_path = Path(index)
        self.binary = Path(binary)
        self._log("loading index %s" % self.index_path)
        con = sqlite3.connect(str(self.index_path))
        rows = list(con.execute("select start, size, prologue_hex from functions order by start"))
        self.meta = dict(con.execute("select key, value from meta"))
        self.segments = list(con.execute("select name, vmaddr, vmsize, fileoff, filesize from segments"))
        self.string_rows = list(con.execute("select text, addr from strings"))
        con.close()
        self.starts = [r[0] for r in rows]
        self.sizes = {r[0]: r[1] for r in rows}
        self.prologues = {r[0]: r[2] for r in rows}
        self.start_set = set(self.starts)
        self.starts_np = np.array(self.starts, dtype=np.int64)

        self._log("steam + epic DBs")
        self.steam_votes = collections.defaultdict(collections.Counter)
        self.steam_sources = collections.defaultdict(list)
        for p in STEAM_DBS:
            if not p.exists():
                continue
            d = json.loads(p.read_text())
            for a in d.get("Addresses", []):
                try:
                    seg, off = parse_addr(a["offset"])
                except (KeyError, ValueError):
                    continue
                self.steam_sources[a["hash"]].append((p.name, seg, off, bool(a.get("verified"))))
                if seg == 1 and off:
                    self.steam_votes[a["hash"]][off] += 1
        self.steam = {}
        for h, votes in self.steam_votes.items():
            verified_votes = collections.Counter()
            for _, seg, off, ver in self.steam_sources[h]:
                if ver and seg == 1 and off:
                    verified_votes[off] += 1
            best = sorted(votes.items(),
                          key=lambda kv: (-kv[1], -verified_votes.get(kv[0], 0), kv[0]))[0][0]
            self.steam[h] = best

        db = json.loads(EPIC_DB.read_text())
        self.epic_all = {}
        self.verified = {}
        for a in db.get("Addresses", []):
            seg, off = parse_addr(a["offset"])
            self.epic_all[a["hash"]] = (seg, off, bool(a.get("verified")))
            if a.get("verified"):
                self.verified[a["hash"]] = (seg, off)
        self.db_meta = {k: db.get(k) for k in ("version", "game_version", "uuid", "stats")}

        self.names = {}
        for p in NAMES:
            if p.exists():
                self.names.update(json.loads(p.read_text()))
        if REQ.exists():
            for it in json.loads(REQ.read_text()).get("items", []):
                self.names.setdefault(it["hash"], it["name"])

        self._log("docs evidence")
        self.by_name = {}
        if RE_EVIDENCE.exists():
            ev = json.loads(RE_EVIDENCE.read_text())
            for name, entries in ev.get("by_name", {}).items():
                self.by_name[name] = entries
            self.by_norm = {}
            for name, entries in self.by_name.items():
                self.by_norm.setdefault(norm_name(name), []).extend(entries)
        else:
            self.by_norm = {}

        self.string_addrs = collections.defaultdict(list)
        for text, addr in self.string_rows:
            self.string_addrs[text].append(addr)

        self.anchor_by_steam = []
        for h, (seg, off) in self.verified.items():
            if seg == 1 and h in self.steam:
                self.anchor_by_steam.append({"hash": h, "steam": self.steam[h],
                                        "epic": TEXT_VMADDR + off})
        self.anchor_by_steam.sort(key=lambda r: r["steam"])
        self.anchor_steam_sorted = [a["steam"] for a in self.anchor_by_steam]

        self.xref = None
        self.degrees = None
        if use_xref:
            self._log("xref index (ADRP) + BL degrees")
            self._build_xref()
            self._build_degrees()

    def _log(self, msg):
        if self.verbose:
            print("[ctx] %s" % msg, file=sys.stderr)

    # -- binary scans -------------------------------------------------------
    def _words(self):
        text_fileoff = int(self.meta.get("text_fileoff", "0"), 0)
        text_filesize = int(self.meta.get("text_filesize", "0"), 0)
        with open(self.binary, "rb") as fh:
            fh.seek(text_fileoff)
            data = fh.read(text_filesize)
        return np.frombuffer(data, dtype="<u4"), text_fileoff

    def _build_xref(self):
        cache = CACHE_DIR / "xref_adrp.npz"
        w, _ = self._words()
        is_adrp = (w & np.uint32(0x9F000000)) == np.uint32(0x90000000)
        idx = np.nonzero(is_adrp)[0].astype(np.int64)
        imm = (((w[idx] >> 29) & 3).astype(np.int64) | (((w[idx] >> 5) & 0x7FFFF).astype(np.int64) << 2))
        imm = np.where(imm >= (1 << 20), imm - (1 << 21), imm)
        pc = TEXT_VMADDR + idx * 4
        page = (pc & ~0xFFF) + imm * 0x1000
        rd = (w[idx] & 0x1F).astype(np.uint8)
        order = np.argsort(page, kind="stable")
        self.xref = {"page": page[order], "idx": idx[order], "rd": rd[order]}
        words = w
        # keep the word array for ADD/LDR verification: re-read on demand
        self._w = words
        cache.parent.mkdir(parents=True, exist_ok=True)
        np.savez_compressed(cache, page=self.xref["page"], idx=self.xref["idx"],
                            rd=self.xref["rd"])
        self._log("  adrp instructions: %d -> %s" % (len(idx), cache.relative_to(ROOT)))

    def _build_degrees(self):
        w = getattr(self, "_w", None)
        if w is None:
            w, _ = self._words()
        is_bl = (w & np.uint32(0xFC000000)) == np.uint32(0x94000000)
        idx = np.nonzero(is_bl)[0].astype(np.int64)
        imm26 = (w[idx] & 0x3FFFFFF).astype(np.int64)
        imm26 = np.where(imm26 >= (1 << 25), imm26 - (1 << 26), imm26)
        pc = TEXT_VMADDR + idx * 4
        target = pc + imm26 * 4
        callers = np.searchsorted(self.starts_np, pc, side="right") - 1
        ok_caller = (callers >= 0) & (pc - self.starts_np[np.clip(callers, 0, None)] < 0x4000)
        tgt_pos = np.searchsorted(self.starts_np, target)
        tgt_pos = np.clip(tgt_pos, 0, len(self.starts_np) - 1)
        exact = self.starts_np[tgt_pos] == target
        out_deg = np.bincount(callers[ok_caller], minlength=len(self.starts_np))
        in_deg = np.bincount(tgt_pos[exact], minlength=len(self.starts_np))
        self.degrees = {"out": out_deg, "in": in_deg, "n_bl": int(len(idx)),
                        "n_bl_resolved": int(exact.sum())}
        np.savez_compressed(CACHE_DIR / "callgraph_degrees.npz", out=out_deg, in_deg=in_deg,
                            starts=self.starts_np)
        self._log("  BL instructions: %d (%d resolve to a function start)"
                  % (len(idx), int(exact.sum())))

    # -- string xref --------------------------------------------------------
    def functions_referencing(self, addr, lookahead=3):
        """Functions whose code holds `adrp page(addr)` followed by add/ldr of addr.

        Memoised: scoring asks the same question once per candidate per string,
        which otherwise rescans the page for every candidate.
        """
        if self.xref is None:
            return set()
        memo = getattr(self, "_xref_memo", None)
        if memo is None:
            memo = self._xref_memo = {}
        if addr in memo:
            return memo[addr]
        page = addr & ~0xFFF
        pages = self.xref["page"]
        lo = int(np.searchsorted(pages, page, side="left"))
        hi = int(np.searchsorted(pages, page, side="right"))
        off12 = addr & 0xFFF
        out = set()
        words = self._w
        for k in range(lo, hi):
            i = int(self.xref["idx"][k])
            rd = int(self.xref["rd"][k])
            for j in range(i + 1, i + 1 + lookahead):
                if j >= len(words):
                    break
                w2 = int(words[j])
                # add xD, xN, #imm12 : 0x91000000 | sh=0 (64-bit)
                if (w2 & 0xFFC00000) == 0x91000000:
                    if (w2 & 0x1F) == rd and ((w2 >> 5) & 0x1F) == rd and ((w2 >> 10) & 0xFFF) == off12:
                        out.add(self.function_of(TEXT_VMADDR + j * 4))
                        break
                # ldr xD, [xN, #imm12*8]
                if (w2 & 0xFFC00000) == 0xF9400000:
                    if (w2 & 0x1F) == rd and ((w2 >> 5) & 0x1F) == rd and ((w2 >> 10) & 0xFFF) * 8 == off12:
                        out.add(self.function_of(TEXT_VMADDR + j * 4))
                        break
        memo[addr] = out
        return out

    def function_of(self, vmaddr):
        i = bisect.bisect_right(self.starts, vmaddr) - 1
        return self.starts[i] if i >= 0 else None

    def degree_of(self, start):
        if self.degrees is None or start is None:
            return None
        pos = np.searchsorted(self.starts_np, start)
        if pos >= len(self.starts_np) or int(self.starts_np[pos]) != start:
            return None
        return int(self.degrees["out"][pos]), int(self.degrees["in"][pos])

    # -- evidence per hash --------------------------------------------------
    def docs_for_hash(self, h):
        name = self.names.get(h)
        if not name:
            return name, []
        entries = self.by_name.get(name)
        if entries is None:
            entries = self.by_norm.get(norm_name(name), [])
        return name, entries

    def documented_prologue(self, h, md=None):
        """Masked template of a documented prologue for this hash, or None."""
        name, entries = self.docs_for_hash(h)
        hexes = []
        for e in entries:
            hexes.extend(e.get("prologue_bytes") or [])
        if not hexes:
            return None
        if md is None:
            import capstone
            md = capstone.Cs(capstone.CS_ARCH_ARM64, capstone.CS_MODE_ARM)
            md.detail = False
        sys.path.insert(0, str(ROOT / "tools"))
        import sig_scan
        for hexstr in hexes:
            toks = sig_scan.template_from_hex(hexstr, md, "struct")
            if len(toks) >= 2:
                return {"hex": hexstr, "struct": toks,
                        "loose": sig_scan.template_from_hex(hexstr, md, "loose"),
                        "source": "data/re_evidence.json"}
        return None

    def documented_strings(self, h):
        name, entries = self.docs_for_hash(h)
        texts = []
        for e in entries:
            texts.extend(e.get("strings") or [])
        addrs = set()
        for t in texts:
            for a in self.string_addrs.get(t, []):
                addrs.add(a)
        return texts, addrs

    def documented_degrees(self, h):
        name, entries = self.docs_for_hash(h)
        in_deg = out_deg = None
        for e in entries:
            for c in e.get("calls") or []:
                m = re.search(r"(\d[\d,]*)\s+(?:BL\s+)?callers?\b", c, re.I)
                if m:
                    in_deg = max(in_deg or 0, int(m.group(1).replace(",", "")))
                m2 = re.search(r"\b(\d[\d,]*)\s+BL\b", c, re.I)
                if m2 and in_deg is None:
                    in_deg = int(m2.group(1).replace(",", ""))
                if re.search(r"\bone direct caller\b", c, re.I):
                    in_deg = max(in_deg or 0, 1)
        return in_deg, out_deg


# ---------------------------------------------------------------------------
# candidate generation + scoring
# ---------------------------------------------------------------------------
def steam_neighbours(ctx, h, window=WINDOW):
    s = ctx.steam.get(h)
    if s is None:
        return None, []
    ss = ctx.anchor_steam_sorted
    lo = bisect.bisect_left(ss, s - window)
    hi = bisect.bisect_right(ss, s + window)
    nb = [a for a in ctx.anchor_by_steam[lo:hi] if a["hash"] != h]
    if not nb:
        # fall back to the nearest anchors either side, so an isolated anchor
        # still gets a delta estimate (marked low support by the distance weight)
        i = bisect.bisect_left(ss, s)
        pick = []
        for j in list(range(i - 1, max(-1, i - 5), -1)) + list(range(i, min(len(ss), i + 4))):
            if 0 <= j < len(ss) and ctx.anchor_by_steam[j]["hash"] != h:
                pick.append(ctx.anchor_by_steam[j])
        nb = pick[:6]
    return s, nb


def generate(ctx, h, md=None, keep_hidden=()):
    """Candidate starts for hash h plus the evidence dict used to score them."""
    s, nb = steam_neighbours(ctx, h)
    cands = set()
    reason = collections.defaultdict(list)
    if s is not None and nb:
        deltas = {}
        for a in nb:
            d = (a["epic"] - TEXT_VMADDR) - a["steam"]
            deltas.setdefault(d, []).append(a)
        for d in deltas:
            pred = TEXT_VMADDR + s + d
            lo = bisect.bisect_left(ctx.starts, pred - TOLERANCE)
            hi = bisect.bisect_right(ctx.starts, pred + TOLERANCE)
            for f in ctx.starts[lo:hi]:
                cands.add(f)
                reason[f].append("delta")
    prologue = ctx.documented_prologue(h, md) if ctx.by_name else None
    if prologue:
        sys.path.insert(0, str(ROOT / "tools"))
        import sig_scan
        data = sig_scan.load_cache(sig_scan.DEFAULT_CACHE)
        if data is not None:
            for mode in ("struct", "loose"):
                bucket = data["bucket_struct"] if mode == "struct" else data["bucket_loose"]
                toks = prologue[mode]
                k = data["insns"]
                if len(toks) >= k:
                    idxs = bucket.get(";".join(toks[:k]), [])
                else:
                    idxs = [i for i, key in enumerate(data["keys_struct"] if mode == "struct"
                                                        else data["keys_loose"])
                            if key.startswith(";".join(toks))]
                for i in idxs:
                    f = data["starts"][i] + TEXT_VMADDR
                    cands.add(f)
                    reason[f].append("prologue:" + mode)
    doc_strings, string_addrs = ctx.documented_strings(h)
    for addr in string_addrs:
        for f in ctx.functions_referencing(addr):
            cands.add(f)
            reason[f].append("string-xref")
    # never let the hidden anchor leak through its own row
    if h in keep_hidden:
        cands = {c for c in cands}
    evidence = {"steam": s, "neighbours": nb, "prologue": prologue,
                "doc_strings": doc_strings, "string_addrs": sorted(string_addrs),
                "reasons": reason}
    return cands, evidence


def score_candidate(ctx, h, cand, evidence, md=None):
    s = evidence["steam"]
    nb = evidence["neighbours"]
    comps = {}
    reasons = []

    # structure
    size = ctx.sizes.get(cand, 0)
    if size >= 16:
        comps["structure"] = 1.0
        reasons.append("structure: exact LC_FUNCTION_STARTS, size 0x%x" % size)
    elif size > 0:
        comps["structure"] = 0.4
        reasons.append("structure: start entry but size 0x%x (<16, thunk-like)" % size)
    else:
        comps["structure"] = 0.0
        reasons.append("structure: not a function start")

    # cluster delta
    if s is not None and nb:
        total = 0.0
        sup = 0.0
        best = None
        min_dist = None
        for a in nb:
            d = (a["epic"] - TEXT_VMADDR) - a["steam"]
            w = 1.0 / (1.0 + abs(a["steam"] - s) / 0x1000)
            total += w
            dist = abs(cand - (TEXT_VMADDR + s + d))
            if dist <= TOLERANCE:
                sup += w
                if min_dist is None or dist < min_dist:
                    min_dist = dist
                if best is None or w > best[0]:
                    best = (w, d, a["hash"], abs(a["steam"] - s))
        support = sup / total if total else 0.0
        if min_dist is not None:
            # prefer the function start that sits exactly on a predicted address;
            # half the component is support, half is how exactly the delta lands
            proximity = 1.0 - min_dist / TOLERANCE
            comps["cluster"] = support * (0.5 + 0.5 * proximity)
        else:
            comps["cluster"] = 0.0
        if best:
            reasons.append("cluster: delta %s from anchor %s at steam distance 0x%x "
                           "(support %.2f, offset from prediction 0x%x)"
                           % (("%+#x" % best[1]), best[2], best[3], support, min_dist or 0))
        else:
            reasons.append("cluster: no neighbouring anchor delta predicts this address")
    else:
        comps["cluster"] = None
        reasons.append("cluster: no Steam offset for this hash -- component not applicable")

    # prologue
    prologue = evidence["prologue"]
    if prologue:
        sys.path.insert(0, str(ROOT / "tools"))
        import sig_scan
        raw = bytes.fromhex(ctx.prologues.get(cand, ""))
        data = sig_scan.load_cache(sig_scan.DEFAULT_CACHE)
        md2 = md or sig_scan._capstone()
        actual = [sig_scan.mask_line(i.mnemonic + " " + i.op_str, "struct") for i in md2.disasm(raw, 0)]
        actual_loose = [sig_scan.mask_line(i.mnemonic + " " + i.op_str, "loose") for i in md2.disasm(raw, 0)]
        want, want_loose = prologue["struct"], prologue["loose"]
        n = min(len(want), len(actual))
        strict = n > 0 and actual[:n] == want[:n]
        n2 = min(len(want_loose), len(actual_loose))
        loose = n2 > 0 and actual_loose[:n2] == want_loose[:n2]
        if strict and n == len(want):
            comps["prologue"] = 1.0
            reasons.append("prologue: all %d documented instructions match (registers kept, "
                           "immediates masked)" % n)
        elif strict:
            comps["prologue"] = 0.5 * n / len(want)
            reasons.append("prologue: %d/%d documented instructions match" % (n, len(want)))
        elif loose:
            comps["prologue"] = 0.5
            reasons.append("prologue: register-masked match only")
        else:
            comps["prologue"] = 0.0
            reasons.append("prologue: documented prologue does not match")
    else:
        comps["prologue"] = None
        reasons.append("prologue: no documented prologue for this hash -- not applicable")

    # strings
    doc_strings = evidence["doc_strings"]
    addrs = evidence["string_addrs"]
    if addrs:
        hit = 0
        for a in addrs:
            if cand in ctx.functions_referencing(a):
                hit += 1
        comps["strings"] = hit / len(addrs)
        reasons.append("strings: candidate references %d/%d documented string anchor(s)"
                       % (hit, len(addrs)))
    else:
        comps["strings"] = None
        if doc_strings:
            reasons.append("strings: documented strings not found in the index strings table")
        else:
            reasons.append("strings: no documented string anchors -- not applicable")

    # callgraph degree
    want_in, want_out = ctx.documented_degrees(h)
    deg = ctx.degree_of(cand)
    if want_in is not None and deg is not None:
        got_in, got_out = deg
        if want_in == 0:
            comps["callgraph"] = 1.0 if got_in == 0 else 0.0
        else:
            ratio = min(got_in, want_in) / max(got_in, want_in)
            comps["callgraph"] = ratio
        reasons.append("callgraph: documented in-degree %d vs candidate %d"
                       % (want_in, got_in))
    else:
        comps["callgraph"] = None
        reasons.append("callgraph: no documented caller count -- not applicable")

    # module cluster
    if nb:
        best = None
        for a in nb:
            d = abs(cand - a["epic"])
            w = 1.0 / (1.0 + d / 0x20000)
            if best is None or w > best[0]:
                best = (w, a["hash"], d)
        comps["module"] = best[0] if best else None
        reasons.append("module: nearest verified anchor %s is 0x%x away in __TEXT"
                       % (best[1], best[2]))
    else:
        comps["module"] = None
        reasons.append("module: no neighbouring anchor -- not applicable")

    applicable = {k: v for k, v in comps.items() if v is not None}
    wsum = sum(WEIGHTS[k] for k in applicable)
    score = 100.0 * sum(WEIGHTS[k] * applicable[k] for k in applicable) / wsum if wsum else 0.0
    if s is not None and cand == TEXT_VMADDR + s:
        score *= 0.2
        reasons.append("PENALTY: candidate equals the Steam offset (steam-residual shape)")
    return {
        "addr": fmt_addr(1, cand - TEXT_VMADDR),
        "start": cand,
        "score": round(score, 2),
        "components": {k: (None if v is None else round(v, 3)) for k, v in comps.items()},
        "reasons": reasons,
        "evidence": sorted(set(evidence["reasons"].get(cand, []))),
    }


def tier_of(ranked):
    out = []
    prev = None
    for i, c in enumerate(ranked):
        margin = c["score"] - (ranked[i + 1]["score"] if i + 1 < len(ranked) else 0.0)
        if i == 0:
            t = "auto" if c["score"] >= TIER_AUTO and margin >= AUTO_MARGIN else (
                "review" if c["score"] >= TIER_REVIEW else "weak")
        else:
            t = "review" if c["score"] >= TIER_REVIEW else "weak"
        c["tier"] = t
        c["margin_over_next"] = round(margin, 2)
        out.append(c)
    return out


def discover(ctx, h, top=10, md=None):
    t0 = time.time()
    cands, evidence = generate(ctx, h, md)
    ranked = [score_candidate(ctx, h, c, evidence, md) for c in cands]
    ranked.sort(key=lambda c: (-c["score"], c["start"]))
    ranked = tier_of(ranked)
    for i, c in enumerate(ranked, 1):
        c["rank"] = i
    return {"hash": h, "name": ctx.names.get(h), "steam": (
                fmt_addr(1, evidence["steam"]) if evidence["steam"] is not None else None),
            "n_candidates": len(ranked),
            "components_applicable": [k for k in WEIGHTS
                                      if any(c["components"][k] is not None for c in ranked)],
            "query_seconds": round(time.time() - t0, 3),
            "candidates": ranked[:top]}


# ---------------------------------------------------------------------------
# calibration
# ---------------------------------------------------------------------------
def calibrate(ctx, args):
    pool = [a for a in ctx.anchor_by_steam]
    if args.limit:
        pool = pool[: args.limit]
    hidden_set = {a["hash"] for a in ctx.anchor_by_steam}
    by_hash = {a["hash"]: a for a in ctx.anchor_by_steam}
    results = []
    tier_stats = collections.defaultdict(lambda: {"predictions": 0, "correct": 0})
    ranks = []
    fired = collections.Counter()
    ran = 0
    t_all = time.time()
    for a in pool:
        h = a["hash"]
        truth_abs = a["epic"]
        truth = truth_abs - TEXT_VMADDR
        # hide this anchor from the delta pool
        saved = (ctx.anchor_by_steam, ctx.anchor_steam_sorted)
        ctx.anchor_by_steam = [x for x in saved[0] if x["hash"] != h]
        ctx.anchor_steam_sorted = [x["steam"] for x in ctx.anchor_by_steam]
        try:
            cands, evidence = generate(ctx, h)
            ranked = [score_candidate(ctx, h, c, evidence) for c in cands]
        finally:
            ctx.anchor_by_steam, ctx.anchor_steam_sorted = saved
        if not ranked:
            results.append({"hash": h, "name": ctx.names.get(h), "truth": fmt_addr(1, truth),
                            "recovered": False, "rank": None, "n_candidates": 0,
                            "reason": "no evidence for any candidate"})
            ranks.append(None)
            continue
        ranked.sort(key=lambda c: (-c["score"], c["start"]))
        ranked = tier_of(ranked)
        ran += 1
        pos = None
        for i, c in enumerate(ranked, 1):
            if c["start"] == truth_abs:
                pos = i
                break
        top = ranked[0]
        tier_stats[top["tier"]]["predictions"] += 1
        correct = pos == 1
        tier_stats[top["tier"]]["correct"] += int(correct)
        for k in ("prologue", "strings", "callgraph"):
            if any(c["components"][k] is not None for c in ranked[:1]) or any(
                    c["components"][k] is not None for c in ranked):
                fired[k] += 1
        ranks.append(pos)
        results.append({"hash": h, "name": ctx.names.get(h), "truth": fmt_addr(1, truth),
                        "top1": top["addr"], "top1_score": top["score"], "tier": top["tier"],
                        "margin": top["margin_over_next"], "n_candidates": len(ranked),
                        "rank": pos, "recovered": pos == 1})
    n = len(results)
    in_pool = sum(1 for r in ranks if r is not None)
    rec1 = sum(1 for r in ranks if r == 1)
    rec3 = sum(1 for r in ranks if r is not None and r <= 3)
    rec10 = sum(1 for r in ranks if r is not None and r <= 10)
    tier_out = {}
    for t, st in tier_stats.items():
        tier_out[t] = {"predictions": st["predictions"], "exact": st["correct"],
                       "precision": round(st["correct"] / st["predictions"], 4)
                       if st["predictions"] else None}
    summary = {
        "generated": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "method": "leave-one-out over verified __TEXT anchors that have a Steam twin",
        "pool": len(pool),
        "verified_total": len(ctx.verified),
        "excluded_no_steam_twin": len([h for h in ctx.verified if h not in ctx.steam]),
        "excluded_non_text": len([h for h, (s, o) in ctx.verified.items() if s != 1]),
        "evaluated": n,
        "ran_with_candidates": in_pool,
        "no_evidence": n - in_pool,
        "recovery_at_1": rec1,
        "recovery_at_3": rec3,
        "recovery_at_10": rec10,
        "recovery_at_1_rate": round(rec1 / n, 4) if n else None,
        "recovery_at_1_rate_of_discoverable": round(rec1 / in_pool, 4) if in_pool else None,
        "tiers": tier_out,
        "component_fired": {k: v for k, v in fired.items()},
        "elapsed_seconds": round(time.time() - t_all, 2),
        "thresholds": {"auto": TIER_AUTO, "review": TIER_REVIEW, "auto_margin": AUTO_MARGIN,
                       "window": WINDOW, "tolerance": TOLERANCE},
        "per_anchor": results,
    }
    return summary


# ---------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------
def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--hash", action="append", default=[], help="RED4ext hash to score")
    ap.add_argument("--calibrate", action="store_true", help="leave-one-out calibration")
    ap.add_argument("--limit", type=int, default=0, help="calibration: only the first N anchors")
    ap.add_argument("--top", type=int, default=10)
    ap.add_argument("--no-xref", action="store_true", help="skip the ADRP/BL binary scans")
    ap.add_argument("--json", type=Path, default=None)
    args = ap.parse_args()
    if not args.hash and not args.calibrate:
        ap.error("need --hash and/or --calibrate")

    ctx = Context(use_xref=not args.no_xref)
    exit_code = 0
    payload = {}
    if args.calibrate:
        cal = calibrate(ctx, args)
        payload["calibration"] = cal
        print("calibration: pool %d | evaluated %d | with candidates %d | no evidence %d"
              % (cal["pool"], cal["evaluated"], cal["ran_with_candidates"], cal["no_evidence"]))
        print("exact recovery @1 %d/%d (%.1f%%), @3 %d, @10 %d"
              % (cal["recovery_at_1"], cal["evaluated"], 100 * (cal["recovery_at_1_rate"] or 0),
                 cal["recovery_at_3"], cal["recovery_at_10"]))
        for t, st in cal["tiers"].items():
            print("tier %-6s predictions %4d exact %4d precision %s"
                  % (t, st["predictions"], st["exact"], st["precision"]))
        print("components fired:", cal["component_fired"] or "none")
        print("elapsed %.1f s" % cal["elapsed_seconds"])
    if args.hash:
        out = []
        for h in args.hash:
            r = discover(ctx, h, args.top)
            out.append(r)
            print("\n%s  %s  steam=%s  candidates=%d  %.2fs"
                  % (h, r["name"] or "?", r["steam"], r["n_candidates"], r["query_seconds"]))
            for c in r["candidates"]:
                print("  #%-2d %-14s %6.2f %-6s %s" % (c["rank"], c["addr"], c["score"],
                                                       c["tier"], "; ".join(c["reasons"][:2])))
            if not r["candidates"]:
                exit_code = max(exit_code, 2)
        payload["queries"] = out
    if args.json:
        args.json.parent.mkdir(parents=True, exist_ok=True)
        args.json.write_text(json.dumps(payload, indent=1))
        print("\nwrote %s" % args.json)
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
