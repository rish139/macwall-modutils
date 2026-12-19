#!/usr/bin/env python3
"""Anchor provenance classifier + method-independent holdout builder (Lane H).

Reads ONLY existing artifacts (the Epic DB, docs/ANCHORS.md, out/*.json derivation
reports, data/re_evidence.json) and answers one question per verified anchor:

    how was this offset actually derived, and can that be justified from the trail?

Outputs (both new files, nothing else is written):
  out/holdout/anchor_provenance.json   per-anchor class + confidence + file:line citations
  out/holdout/holdout_hashes.json      the anchors the method-independent holdout keeps

Classes (closed set):
  cluster_delta, string_xref, callgraph, symbol_export, rtti_vtable,
  manual_disasm, cache_script, unknown

The tool never derives or re-derives an address, never edits the DB, and never
treats "evidence exists for this name" as "this evidence is what produced the
value".  A claim is only *stated* when an artifact says so; otherwise it is
recorded as *available* (material that could have been used) or *corroboration*.

Usage:
  python3 tools/anchor_provenance.py                 # write both artifacts
  python3 tools/anchor_provenance.py --dry-run       # check only, print summary
  python3 tools/anchor_provenance.py --verbose       # per-anchor lines
Exit: 0 = all acceptance checks passed, 1 = a check failed, 2 = bad input.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

CLASSES = [
    "cluster_delta",
    "string_xref",
    "callgraph",
    "symbol_export",
    "rtti_vtable",
    "manual_disasm",
    "cache_script",
    "unknown",
]
# Classes that are NOT the scorer's dominant heuristic (cluster delta / nearest
# neighbour) and therefore may sit in an honest holdout.
INDEPENDENT = [
    "string_xref",
    "callgraph",
    "symbol_export",
    "rtti_vtable",
    "manual_disasm",
    "cache_script",
]
# Tie-break order when one anchor has several stated, non-cluster methods.
PRECEDENCE = [
    "manual_disasm",
    "rtti_vtable",
    "symbol_export",
    "string_xref",
    "callgraph",
    "cache_script",
    "unknown",
]
CONF_RANK = {"high": 3, "medium": 2, "low": 1, "none": 0}

# Ordered: cluster/layout-preservation language is checked FIRST and wins, because
# if the dominant heuristic could have produced the value the anchor is not an
# independent holdout item (conservative on purpose).
KEYWORDS = [
    ("cluster_delta", re.compile(
        r"cluster|\bdelta\b|nearest[ -]?neigh|nn_agree", re.I)),
    ("string_xref", re.compile(
        r"string[ -]?xref|xref|string anchor|\bstrings?\b|quoted literal|"
        r"\"[^\"]{3,}\"|'[^']{3,}'", re.I)),
    ("rtti_vtable", re.compile(
        r"\brtti\b|vtable|\bvtbl\b|vtable slot|regindex|native_ptr|handler table|"
        r"script[_ ]native|rtti walk", re.I)),
    ("symbol_export", re.compile(
        r"\bsymbol\b|symbols|exported|export_|\bnm\b|demangl|poolstorageproxy", re.I)),
    ("callgraph", re.compile(
        r"callgraph|call[- ]graph|caller|callee|callsite|call site|\bBL\b|\bcalls?\b|"
        r"callers", re.I)),
    ("manual_disasm", re.compile(
        r"disasm|instruction|prologue|opcode|\binsn\b|\bbytes\b|structural match|"
        r"signature|pattern|body (?:reads|has|is)|reads .*\+0x|cbz|ldr |adrp|"
        r"source[- ]guided|\bthunk\b|\bwrapper\b|native body|dtor tie", re.I)),
    ("cache_script", re.compile(
        r"\bcache\b|script cache|redscript|\.reds\b|native func", re.I)),
]

# Notes in docs/ANCHORS.md that explicitly say the value is not independently
# established.  They cap the classification confidence at "low".
# Layout-preservation language ("same image offset", "carried over from 2.3.1") is a
# cross-version assumption, not the scorer's cluster heuristic: it is recorded as an
# inherited flag (and hence excluded from the holdout) instead of a class.
LAYOUT_RE = re.compile(
    r"same[- ]image[- ]offset|layout[- ]preserv|carried over|unchanged from|inherited",
    re.I,
)
CAVEAT_RE = re.compile(
    r"TEMP:|not yet identified|hypothesis|indirectly|untested|unverified|"
    r"presumed|guess|assumed",
    re.I,
)


# ----------------------------------------------------------------------------- io
def rel(p: Path) -> str:
    try:
        return str(p.resolve().relative_to(ROOT))
    except ValueError:
        return str(p)


class Files:
    """Cached line access, so every citation can be verified against the file."""

    def __init__(self):
        self._lines: dict[str, list[str]] = {}

    def lines(self, path: str) -> list[str]:
        if path not in self._lines:
            p = ROOT / path
            try:
                self._lines[path] = p.read_text(encoding="utf-8", errors="replace").splitlines()
            except OSError:
                self._lines[path] = []
        return self._lines[path]

    def find_line(self, path: str, token: str) -> int | None:
        for i, line in enumerate(self.lines(path), 1):
            if token in line:
                return i
        return None

    def line_text(self, path: str, line: int) -> str:
        ls = self.lines(path)
        if 1 <= line <= len(ls):
            return ls[line - 1].strip()[:300]
        return ""


FILES = Files()


def norm_offset(o) -> str | None:
    """Normalise '1:0x4c68084', '0x4c68084', '0x1004C68084' to '1:0x4c68084'."""
    if o is None:
        return None
    s = str(o).strip().lower()
    if not s:
        return None
    seg = "1"
    m = re.match(r"^(\d):(.*)$", s)
    if m:
        seg, s = m.group(1), m.group(2)
    if not s.startswith("0x"):
        return None
    try:
        v = int(s, 16)
    except ValueError:
        return None
    if seg == "1" and v > 0x100000000:
        v -= 0x100000000
    return f"{seg}:0x{v:x}"


def classify_text(text: str) -> str | None:
    if not text:
        return None
    for cls, rx in KEYWORDS:
        if rx.search(text):
            return cls
    return None


def claim(source, line, quote, cls, strength="stated", confidence="medium",
          detail="", verifies="hash", applies=True, inherited=False, caveat=""):
    return {
        "source": source,
        "line": line,
        "quote": quote,
        "class": cls,
        "strength": strength,
        "confidence": confidence,
        "detail": detail,
        "verifies": verifies,
        "applies_to_db_value": bool(applies),
        "inherited_or_layout_assumption": bool(inherited),
        "caveat": caveat,
    }


# ------------------------------------------------------------------------- inputs
def load_json(path: Path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, json.JSONDecodeError) as exc:
        print(f"error: cannot read {path}: {exc}", file=sys.stderr)
        raise SystemExit(2)


def load_verified(db_path: Path) -> dict[str, str]:
    db = load_json(db_path)
    if not db or "Addresses" not in db:
        print(f"error: {db_path} is not an Epic DB", file=sys.stderr)
        raise SystemExit(2)
    out = {}
    for a in db["Addresses"]:
        if a.get("verified"):
            h = str(a["hash"])
            out[h] = norm_offset(a.get("offset")) or str(a.get("offset"))
    return out


def load_anchors_doc(path: Path) -> dict[str, dict]:
    """docs/ANCHORS.md row -> name / offset / notes / line number."""
    out = {}
    if not path.exists():
        return out
    for i, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        m = re.match(r"\|\s*(.*?)\s*\|\s*(\d+)\s*\|\s*`([^`]+)`\s*\|\s*(.*?)\s*\|\s*$", line)
        if not m:
            continue
        name, h, off, notes = m.groups()
        out[h] = {"name": "" if name in ("—", "-", "") else name,
                  "offset": norm_offset(off), "notes": notes,
                  "line": i, "raw": line.strip()}
    return out


def load_names(hash_names_path: Path) -> dict[str, str]:
    d = load_json(hash_names_path) or {}
    return {str(k): v for k, v in d.items() if isinstance(v, str)}


# ----------------------------------------------------------------------- adapters
def collect_claims(verified: dict[str, str], doc: dict[str, dict], names: dict[str, str]):
    """Return (claims_by_hash, source_stats).  Every adapter states what it read."""
    claims: dict[str, list[dict]] = defaultdict(list)
    stats: list[dict] = []

    def add(h, c):
        claims[h].append(c)

    def stat(path, kind, used, note):
        stats.append({"path": path, "kind": kind, "claims": used, "note": note})

    # --- 1. docs/ANCHORS.md notes -------------------------------------------------
    n = 0
    for h, row in doc.items():
        if h not in verified or not row["notes"]:
            continue
        txt = row["notes"]
        caveat = txt if CAVEAT_RE.search(txt) else ""
        cls = classify_text(txt)
        layout = bool(LAYOUT_RE.search(txt))
        if cls is not None or layout:
            add(h, claim("docs/ANCHORS.md", row["line"], row["raw"], cls,
                         confidence="medium",
                         detail="note names the method" if cls else
                                "note describes a layout-preservation assumption, not a method",
                         inherited=layout, caveat=caveat))
            n += 1
        elif caveat:
            add(h, claim("docs/ANCHORS.md", row["line"], row["raw"], None,
                         strength="corroboration", confidence="low",
                         detail="note records a caveat, not a method", caveat=caveat))
            n += 1
    stat("docs/ANCHORS.md", "notes", n,
         f"{sum(1 for r in doc.values() if r['notes'])} of {len(doc)} rows carry a note")

    # --- 2. out/c_proposals.json (first proposal pass, 40 items) ------------------
    p = ROOT / "out/c_proposals.json"
    d = load_json(p)
    n = 0
    if isinstance(d, list):
        for it in d:
            h = str(it.get("hash", ""))
            if h not in verified:
                continue
            line = FILES.find_line(rel(p), f'"{h}"')
            applies = norm_offset(it.get("offset")) == verified[h]
            method = str(it.get("method", ""))
            cls = {
                "cluster_delta": "cluster_delta",
                "memory_vault_exported_symbol": "symbol_export",
                "exported_symbol_unique": "symbol_export",
                "alias": None,
            }.get(method, classify_text(method))
            add(h, claim(rel(p), line, f'method="{method}"', cls,
                         confidence=str(it.get("confidence") or "low"),
                         detail=str(it.get("evidence", ""))[:200], applies=applies,
                         inherited=(method == "alias")))
            n += 1
    stat("out/c_proposals.json", "proposal pass 1", n,
         "M-method labels per 111-gate hash; alias rows are name copies, not discovery")

    # --- 3. out/c_proposals2.json (final proposal pass, 111 items) ---------------
    p = ROOT / "out/c_proposals2.json"
    d = load_json(p)
    n = 0
    if isinstance(d, dict):
        for it in d.get("items", []):
            h = str(it.get("hash", ""))
            if h not in verified:
                continue
            line = FILES.find_line(rel(p), f'"{h}"')
            applies = norm_offset(it.get("offset")) == verified[h]
            methods = [str(m) for m in (it.get("methods") or [])]
            inherited = "M1_existing_proposal" in methods
            if any(m in ("M2_cluster_delta", "M3_nn_local_delta") for m in methods):
                cls, detail = "cluster_delta", "cluster/nearest-neighbour delta"
            elif "M4_string_xref" in methods:
                cls, detail = "string_xref", "string xref"
            elif "M5_exported_symbol" in methods:
                cls, detail = "symbol_export", "exported-symbol match"
            else:
                cls, detail = None, "inherited proposal only"
            conf = str(it.get("confidence") or "low")
            if not applies:
                conf = "low"
                detail += " — proposal offset differs from the DB value"
            add(h, claim(rel(p), line, '"methods": ' + json.dumps(methods), cls,
                         confidence=conf, detail=detail, applies=applies,
                         inherited=inherited))
            n += 1
    stat("out/c_proposals2.json", "proposal pass 2", n,
         "only claims whose offset equals the DB value are treated as applying to it")

    # --- 4. out/extra_rows_*.json (hand-resolved rows) ---------------------------
    n = 0
    for p in sorted(ROOT.glob("out/extra_rows_*.json")):
        d = load_json(p)
        if not isinstance(d, dict):
            continue
        for it in d.get("resolved", []) or []:
            h = str(it.get("hash", ""))
            if h not in verified:
                continue
            line = FILES.find_line(rel(p), f'"{h}"')
            txt = " ".join(str(it.get(k, "")) for k in ("method", "evidence", "note"))
            cls = classify_text(txt)
            add(h, claim(rel(p), line, txt[:300], cls,
                         confidence=str(it.get("confidence") or "medium"),
                         detail="hand-resolved row report",
                         applies=norm_offset(it.get("offset")) == verified[h]))
            n += 1
    stat("out/extra_rows_*.json", "hand-resolved rows", n,
         "method prose per row; text is keyword-classified")

    # --- 5. out/remaining16_via_rtti.json ---------------------------------------
    p = ROOT / "out/remaining16_via_rtti.json"
    d = load_json(p)
    n = 0
    if isinstance(d, dict):
        for it in d.get("resolved", []) or []:
            h = str(it.get("hash", ""))
            if h not in verified:
                continue
            line = FILES.find_line(rel(p), f'"{h}"')
            m = str(it.get("method", ""))
            cls = {"script_native_callee": "rtti_vtable",
                   "instruction_pattern": "manual_disasm",
                   "vtable_slot+gotcha": "rtti_vtable"}.get(m, classify_text(m))
            add(h, claim(rel(p), line, f'method="{m}"', cls,
                         confidence=str(it.get("confidence") or "medium"),
                         detail=f"rtti_name={it.get('rtti_name')}",
                         applies=norm_offset(it.get("offset")) == verified[h]))
            n += 1
    stat("out/remaining16_via_rtti.json", "RTTI-handler walk", n,
         "script_native_callee = RTTI name -> handler -> callee")

    # --- 6. out/remaining_rows_derivation.json (A/B/C/D/E method prose) ----------
    p = ROOT / "out/remaining_rows_derivation.json"
    d = load_json(p)
    n = 0
    if isinstance(d, dict):
        for t in d.get("targets", []) or []:
            h = str(t.get("hash", ""))
            if h not in verified:
                continue
            line = FILES.find_line(rel(p), f'"{h}"')
            best = t.get("best") or {}
            methods = [str(m) for m in (best.get("methods") or [])]
            prefix = {"A": "cluster_delta", "B": "manual_disasm", "C": "string_xref",
                      "D": "manual_disasm", "E": None}
            classes = []
            inherited = False
            for m in methods:
                letter = m[:1]
                if letter in prefix:
                    if letter == "A":
                        classes.append("cluster_delta")
                        inherited = inherited or ("nearest" in m.lower())
                    elif letter == "E":
                        continue  # "plugin source still holds the Steam value": corroboration only
                    elif letter == "B":
                        classes.append(classify_text(m) or "manual_disasm")
                    else:
                        classes.append(prefix[letter])
            if "cluster_delta" in classes:
                cls = "cluster_delta"
            elif classes:
                cls = sorted(set(classes), key=PRECEDENCE.index)[0]
            else:
                cls = None
            applies = norm_offset(best.get("offset")) == verified[h]
            add(h, claim(rel(p), line, " | ".join(methods)[:300], cls,
                         strength="stated" if classes else "corroboration",
                         confidence="medium" if applies else "low",
                         detail=f"best.offset={best.get('offset')} exact_start={best.get('exact_start')}",
                         applies=applies, inherited=inherited))
            n += 1
    stat("out/remaining_rows_derivation.json", "derivation report (A-E prose)", n,
         "A=cluster delta, B=disasm/body, C=string xref, D=source doc, E=corroboration")

    # --- 7. out/codeware_rows_final.json + out/codeware-source-rows-epic.json ----
    n = 0
    for fname in ("out/codeware_rows_final.json", "out/codeware-source-rows-epic.json"):
        p = ROOT / fname
        d = load_json(p)
        if not isinstance(d, dict):
            continue
        for row in d.get("rows", []) or []:
            h = str(row.get("hash", ""))
            if h not in verified:
                continue
            src = str(row.get("source") or "")
            applies = norm_offset(row.get("epic_rva") if "epic_rva" in row else row.get("epic_offset")) == verified[h]
            cls = None
            inherited = False
            detail = f"row source={src!r}"
            if src == "anchors":
                inherited = True
                detail += " — value comes from the pre-existing anchor set; its own derivation is not recorded here"
            elif src in ("aliases",):
                inherited = True
            line = FILES.find_line(rel(p), f'"{h}"')
            add(h, claim(rel(p), line, f'"source": "{src}"', cls,
                         strength="corroboration",
                         confidence=str(row.get("confidence") or "low"),
                         detail=detail, applies=applies, inherited=inherited))
            n += 1
    stat("out/codeware_rows_final.json + codeware-source-rows-epic.json", "MacRows row chain", n,
         "'anchors' = inherited from the anchor set (no derivation recorded)")

    # --- 8. out/epic231_seed.json (offset carried over from the 2.3.1 DB) --------
    p = ROOT / "out/epic231_seed.json"
    d = load_json(p)
    n = 0
    if isinstance(d, dict):
        seed = {str(a["hash"]): norm_offset(a.get("offset")) for a in d.get("Addresses", [])}
        for h, off in seed.items():
            if h not in verified:
                continue
            line = FILES.find_line(rel(p), f'"{h}"')
            same = off == verified[h]
            add(h, claim(rel(p), line, f'"hash": "{h}", "offset": "{off}"', None,
                         strength="stated", confidence="high" if same else "low",
                         detail=("identical offset in the Epic %s seed DB — cross-version "
                                 "offset carry-over, not independent discovery"
                                 % (d.get("game_version") or "2.3.1")),
                         applies=same, inherited=True))
            n += 1
    stat("out/epic231_seed.json", "Epic 2.3.1 seed DB", n,
         "identical hash+offset in an older Epic DB = layout-preservation assumption")

    # --- 9. out/cluster_delta_candidates.json (available evidence) --------------
    p = ROOT / "out/cluster_delta_candidates.json"
    d = load_json(p)
    n = 0
    if isinstance(d, dict):
        for g in d.get("gate", []) or []:
            h = str(g.get("hash", ""))
            if h not in verified:
                continue
            hit = [c for c in (g.get("candidates") or [])
                   if norm_offset(c.get("offset")) == verified[h]]
            if not hit:
                continue
            line = FILES.find_line(rel(p), f'"{h}"')
            add(h, claim(rel(p), line, f'"hash": "{h}", delta={hit[0].get("delta")}',
                         "cluster_delta", strength="available", confidence="low",
                         detail="cluster-delta generator emitted this offset as a candidate"))
            n += 1
    stat("out/cluster_delta_candidates.json", "candidate generator", n,
         "candidates only (hypotheses_only=True); recorded as available evidence")

    # --- 10. out/epic_symbol_candidates.json (available evidence) ---------------
    p = ROOT / "out/epic_symbol_candidates.json"
    d = load_json(p)
    n = 0
    if isinstance(d, dict):
        for g in d.get("gate", []) or []:
            h = str(g.get("hash", ""))
            if h not in verified:
                continue
            hit = [c for c in (g.get("candidates") or [])
                   if norm_offset(c.get("seg_offset")) == verified[h]]
            if not hit:
                continue
            line = FILES.find_line(rel(p), f'"{h}"')
            sym = str(hit[0].get("symbol", ""))[:120]
            add(h, claim(rel(p), line, f'"symbol": "{sym}"', "symbol_export",
                         strength="available", confidence="low",
                         detail="an exported symbol starts at the verified offset; not proof "
                                "the symbol is the right function"))
            n += 1
    stat("out/epic_symbol_candidates.json", "symbol candidates", n,
         "exact symbol start at the verified offset (available evidence)")

    # --- 11. data/re_evidence.json (Steam-side docs, available evidence) --------
    p = ROOT / "data/re_evidence.json"
    d = load_json(p)
    n = 0
    if isinstance(d, dict):
        by_name = {}
        for e in d.get("entries", []) or []:
            for nm in [e.get("name")] + list(e.get("names") or []):
                if nm:
                    by_name.setdefault(nm, e)
        for h, row in doc.items():
            if h not in verified:
                continue
            nm = row["name"] or names.get(h)
            e = by_name.get(nm)
            if not e:
                continue
            kinds = [k for k in ("prologue_bytes", "strings", "calls", "vtable_slots")
                     if e.get(k)]
            if not kinds:
                continue
            line = FILES.find_line(rel(p), f'"name": "{nm}"')
            add(h, claim(rel(p), line, f'"name": "{nm}", kinds={kinds}', None,
                         strength="available", confidence="low",
                         detail="upstream Steam-side doc evidence exists for this name "
                                "(kinds: %s); nothing shows it was used" % ",".join(kinds),
                         verifies="name"))
            n += 1
    stat("data/re_evidence.json", "Steam-side doc evidence", n,
         "matched by name; 'available' only, never used to assign a class")

    # --- 12. out/full_steam_rva_audit.json (corroboration) ----------------------
    p = ROOT / "out/full_steam_rva_audit.json"
    d = load_json(p)
    n = 0
    if isinstance(d, dict):
        for hit in d.get("hits", []) or []:
            for epic in hit.get("epic") or []:
                h = str(epic.get("hash", ""))
                if h not in verified:
                    continue
                off = norm_offset(f"{epic.get('seg', 1)}:0x{int(epic.get('rva', 0)):x}")
                if off != verified[h]:
                    continue
                add(h, claim(rel(p), None,
                             f"{hit.get('file')}:{hit.get('line')} literal {hit.get('literal')}",
                             None, strength="corroboration", confidence="low",
                             detail="a Steam RVA literal in the plugin source names this hash; "
                                    "it corroborates the hash identity, not the derivation"))
                n += 1
    stat("out/full_steam_rva_audit.json", "Steam-literal audit", n,
         "corroboration only")

    # --- 13. narrative files: does the trail record a *different* offset? -------
    # Counter-evidence only: a line that names this anchor, carries a correction cue
    # ("real", "actual", "must be", "is not a", ...) and contains a hex offset that
    # is not the DB value.  Limited to lines that name the hash or the function name;
    # this is a warning, not a verdict.
    narrative = [ROOT / "docs/JOURNEY.md", ROOT / "docs/LESSONS.md",
                 ROOT / "docs/WINDOWS_TO_MACOS_PORTING.md"]
    narrative += sorted(ROOT.glob("out/*.md"))
    cue = re.compile(r"\breal\b|\bactual\b|corrected|must be|is not a|\bwrong\b|"
                     r"should be|instead of|rejected", re.I)
    hexes = re.compile(r"0x[0-9a-fA-F]{4,}")
    n = 0
    seen_files = []
    for p in narrative:
        rp = rel(p)
        if not p.exists() or rp == "docs/ANCHORS.md":
            continue
        seen_files.append(rp)
        lines = FILES.lines(rp)
        for h, off in verified.items():
            row = doc.get(h) or {}
            name = row.get("name") or names.get(h) or ""
            for i, line in enumerate(lines, 1):
                by_name = len(name) >= 5 and name in line
                if h not in line and not by_name:
                    continue
                if not cue.search(line):
                    continue
                others = sorted({norm_offset(t) for t in hexes.findall(line)} - {off, None})
                if not others:
                    continue
                add(h, claim(rp, i, line.strip()[:300], None, strength="contradiction",
                             confidence="low",
                             detail="the trail names another offset here: "
                                    + ", ".join(o for o in others if o)[:200],
                             verifies="hash" if h in line else "name"))
                n += 1
                break
    stat("narrative markdown (" + str(len(seen_files)) + " files)", "counter-evidence scan", n,
         "lines naming an anchor plus a different offset under a correction cue")

    return claims, stats


# --------------------------------------------------------------------- aggregate
def aggregate(verified, doc, names, claims):
    anchors = []
    for h, off in sorted(verified.items(), key=lambda kv: (kv[1] or "", kv[0])):
        row = doc.get(h) or {}
        cl = claims.get(h, [])
        name = row.get("name") or names.get(h) or ""
        stated = [c for c in cl if c["strength"] == "stated" and c["class"] and c["applies_to_db_value"]]
        stated_any = [c for c in cl if c["strength"] == "stated"]
        material = [c for c in cl if c["strength"] == "available"]
        available = [c for c in material if c["class"]]
        corrob = [c for c in cl if c["strength"] == "corroboration"]
        inherited = any(c["inherited_or_layout_assumption"] for c in cl
                        if c["strength"] in ("stated", "corroboration"))
        contra = [c for c in cl if c["strength"] == "contradiction"]
        caveats = [c["caveat"] for c in cl if c["caveat"]]
        mismatch = [c for c in cl if c["class"] and not c["applies_to_db_value"]]

        classes_stated = sorted({c["class"] for c in stated})
        subclass = ""
        cls = "unknown"
        if "cluster_delta" in classes_stated:
            cls = "cluster_delta"
            others = [c for c in classes_stated if c != "cluster_delta"]
            if others:
                subclass = "also_evidenced:" + ",".join(others)
        elif classes_stated:
            ranked = sorted(classes_stated, key=PRECEDENCE.index)
            cls = ranked[0]
            if len(classes_stated) > 1:
                subclass = "mixed:" + ",".join(ranked[1:])
        elif inherited:
            cls = "unknown"
            subclass = "inherited_no_method_recorded"
        elif material:
            cls = "unknown"
            subclass = "material_available_not_attributed"

        # confidence in the class label
        if cls == "unknown":
            conf = "low" if (material or inherited or corrob or mismatch) else "none"
            if not (material or inherited or corrob or stated_any):
                subclass = subclass or "no_material_evidence"
        else:
            same = [c for c in stated if c["class"] == cls]
            claim_conf = max(CONF_RANK[c["confidence"]] for c in same) if same else 0
            if len(same) >= 2 and claim_conf >= 3 and not inherited:
                conf = "high"
            elif claim_conf >= 3:
                conf = "high" if not inherited else "medium"
            elif claim_conf == 2:
                conf = "medium"
            else:
                conf = "low"   # the artifact itself rated its own claim low
            if inherited and cls != "cluster_delta":
                conf = "low"
                subclass = (subclass + ";" if subclass else "") + "method_paired_with_inherited_value"
            if mismatch and not same:
                conf = "low"
        if caveats:
            conf = "low" if CONF_RANK[conf] > 1 else conf
            subclass = (subclass + ";" if subclass else "") + "anchor_note_flags_uncertainty"
        if contra:
            conf = "low"
            subclass = (subclass + ";" if subclass else "") + "competing_offset_in_trail"

        eligible = (cls in INDEPENDENT and conf in ("high", "medium") and not inherited
                    and not contra)
        reason = ""
        if not eligible:
            if cls == "cluster_delta":
                reason = "dominant heuristic (cluster delta / nearest neighbour) — circular for calibration"
            elif cls == "unknown":
                reason = "derivation not recorded in the trail"
            elif inherited:
                reason = "value inherited (seed DB / anchor set / alias), not independently derived"
            elif contra:
                reason = ("the trail records a different offset for this hash/name - the DB "
                          "value may be stale; exclude until the conflict is resolved")
            elif conf == "low":
                reason = "classification confidence too low to rely on"

        anchors.append({
            "hash": h,
            "name": name,
            "offset": off,
            "class": cls,
            "subclass": subclass,
            "confidence": conf,
            "holdout_eligible": eligible,
            "holdout_exclusion_reason": reason,
            "classes_evidenced_stated": classes_stated,
            "classes_available": sorted({c["class"] for c in available}),
            "material_available": bool(material),
            "inherited_or_layout_assumption": inherited,
            "competing_offsets_in_trail": [
                {"source": c["source"], "line": c["line"], "detail": c["detail"]}
                for c in contra],
            "evidence": sorted(cl, key=lambda c: ({"stated": 0, "available": 1,
                                                   "corroboration": 2,
                                                   "contradiction": 3}[c["strength"]],
                                                  c["source"], c["line"] or 0)),
        })
    return anchors


# ------------------------------------------------------------------------- checks
def verify_citations(anchors):
    """Every cited file:line must exist and contain the token it claims to cite."""
    problems = []
    checked = 0
    for a in anchors:
        for c in a["evidence"]:
            if c["line"] is None:
                continue
            path = ROOT / c["source"]
            if not path.exists():
                problems.append(f"{a['hash']} {c['source']} does not exist")
                continue
            lines = FILES.lines(c["source"])
            if not (1 <= c["line"] <= len(lines)):
                problems.append(f"{a['hash']} {c['source']}:{c['line']} out of range")
                continue
            token = a["hash"] if c["verifies"] == "hash" else (a["name"] or "")
            text = lines[c["line"] - 1]
            if not token:
                problems.append(f"{a['hash']} {c['source']}:{c['line']} no token to verify")
                continue
            if token not in text:
                problems.append(f"{a['hash']} {c['source']}:{c['line']} does not contain {token!r}")
                continue
            checked += 1
    return checked, problems


def main(argv=None):
    ap = argparse.ArgumentParser(
        description="Classify the provenance of every verified Epic anchor from the "
                    "existing evidence trail and emit a method-independent holdout.")
    ap.add_argument("--db", default="data/epic25_db.json", help="Epic DB (default: %(default)s)")
    ap.add_argument("--anchors-doc", default="docs/ANCHORS.md",
                    help="anchor table with notes (default: %(default)s)")
    ap.add_argument("--hash-names", default="data/hash_names.json",
                    help="hash -> name map (default: %(default)s)")
    ap.add_argument("--out", default="out/holdout/anchor_provenance.json", help="provenance JSON")
    ap.add_argument("--holdout-out", default="out/holdout/holdout_hashes.json",
                    help="holdout JSON for Lane E (--holdout)")
    ap.add_argument("--dry-run", action="store_true", help="check and print, write nothing")
    ap.add_argument("--verbose", action="store_true", help="print one line per anchor")
    args = ap.parse_args(argv)

    verified = load_verified(ROOT / args.db)
    doc = load_anchors_doc(ROOT / args.anchors_doc)
    names = load_names(ROOT / args.hash_names)
    claims, source_stats = collect_claims(verified, doc, names)
    anchors = aggregate(verified, doc, names, claims)

    off_groups = defaultdict(list)
    for a in anchors:
        off_groups[a["offset"]].append(a["hash"])
    alias_groups = {o: sorted(h) for o, h in off_groups.items() if len(h) > 1}

    by_class = Counter(a["class"] for a in anchors)
    by_conf = Counter(a["confidence"] for a in anchors)
    holdout = [a for a in anchors if a["holdout_eligible"]]
    non_cluster = [a for a in anchors if a["class"] != "cluster_delta"]
    unknown = [a for a in anchors if a["class"] == "unknown"]
    with_evidence = [a for a in anchors if any(c["strength"] == "stated" for c in a["evidence"])]

    # ---------------------------------------------------------------- acceptance
    checks = []

    def check(cid, ok, detail):
        checks.append({"id": cid, "ok": bool(ok), "detail": detail})
        print(f"[{'PASS' if ok else 'FAIL'}] {cid}: {detail}")

    check("H1-anchor-coverage",
          len(anchors) == len(verified) and {a["hash"] for a in anchors} == set(verified),
          f"{len(anchors)} anchor rows for {len(verified)} verified DB hashes "
          f"({len(set(verified) - {a['hash'] for a in anchors})} missing, "
          f"{len({a['hash'] for a in anchors} - set(verified))} extra)")
    check("H2-class-domain",
          all(a["class"] in CLASSES for a in anchors),
          f"all classes within the 8-class domain {CLASSES}")
    check("H3-class-counts",
          sum(by_class.values()) == len(anchors),
          "class counts sum to %d: %s" % (len(anchors), dict(sorted(by_class.items()))))
    cited, problems = verify_citations(anchors)
    check("H4-citations-verify", not problems,
          f"{cited} citations re-read from disk and matched; {len(problems)} problem(s)"
          + ("" if not problems else " -> " + "; ".join(problems[:10])))
    hv = {a["hash"] for a in holdout}
    check("H5-holdout-subset",
          hv <= {a["hash"] for a in non_cluster} and len(hv) == len(holdout),
          f"{len(hv)} holdout hashes, all with class != cluster_delta, no duplicates")
    check("H6-holdout-integrity",
          all((not a["inherited_or_layout_assumption"]) and a["confidence"] in ("high", "medium")
              for a in holdout),
          "no holdout anchor is inherited/layout-presumed and every one is high/medium confidence")
    with_method = [a for a in anchors if a["classes_evidenced_stated"]]
    check("H7-stated-method",
          True,
          f"{len(with_method)}/{len(anchors)} anchors have an artifact that states a derivation "
          f"method; {len(with_evidence)}/{len(anchors)} have any stated provenance at all "
          f"(including 'inherited from the anchor set' / 'carried over from 2.3.1')")

    generated = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    provenance = {
        "generated": generated,
        "tool": "tools/anchor_provenance.py",
        "inputs": {
            "db": args.db,
            "anchors_doc": args.anchors_doc,
            "hash_names": args.hash_names,
        },
        "schema": {
            "class": CLASSES,
            "independent_classes": INDEPENDENT,
            "confidence": {
                "high": ">=2 independent artifacts state the same non-cluster class, no inherited flag",
                "medium": "one artifact states the method, offset agrees with the DB",
                "low": "the claim is paired with an inherited/layout assumption, a mismatching "
                       "offset, or a caveat in the anchor note",
                "none": "no material evidence found anywhere in the trail (class stays unknown)",
            },
            "strength": {
                "stated": "an artifact says this is how the value was derived",
                "available": "material exists that could have been used; nothing says it was",
                "corroboration": "supports identity, not derivation",
            },
            "applies_to_db_value": "false = the artifact's offset differs from the verified DB value",
            "line": "line number in the cited file (verified by acceptance check H4)",
        },
        "contradictions": [{
            "hash": a["hash"], "name": a["name"], "db_offset": a["offset"],
            "class": a["class"],
            "competing": a["competing_offsets_in_trail"],
        } for a in anchors if a["competing_offsets_in_trail"]],
        "totals": {
            "verified": len(anchors),
            "anchors_with_competing_offset": sum(1 for a in anchors if a["competing_offsets_in_trail"]),
            "anchors_with_stated_method": sum(1 for a in anchors if a["classes_evidenced_stated"]),
            "by_class": dict(sorted(by_class.items())),
            "by_confidence": dict(sorted(by_conf.items())),
            "stated_evidence": len(with_evidence),
            "unknown_share": round(len(unknown) / max(len(anchors), 1), 4),
            "holdout_eligible": len(holdout),
            "anchors_sharing_an_offset": sum(len(h) for h in alias_groups.values()),
            "alias_groups": alias_groups,
            "excluded_cluster_delta": by_class.get("cluster_delta", 0),
        },
        "sources_checked": source_stats + [
            {"path": "git log / git blame", "kind": "commit + blame",
             "claims": 0,
             "note": "read-only; 7 commits, generic subjects, data/anchors.json (225 of the 354 "
                     "hashes) blames to 3 commits that name no method — no per-anchor attribution"},
            {"path": "out/macrows_analysis.json", "kind": "table coverage", "claims": 0,
             "note": "MacRows table coverage (verified/low/high per row), not a derivation record"},
        ],
        "anchors": anchors,
    }
    holdout_doc = {
        "generated": generated,
        "tool": "tools/anchor_provenance.py",
        "definition": (
            "Anchors whose recorded derivation is NOT the scorer's dominant heuristic "
            "(cluster_delta / nearest-neighbour delta) and whose value is not inherited from a "
            "seed DB, an older anchor set or an alias. Class must be one of "
            + ",".join(INDEPENDENT) +
            " with classification confidence high or medium. Lane E should score these "
            "separately and label the result as holdout recovery."),
        "count": len(holdout),
        "counts_by_class": dict(sorted(Counter(a["class"] for a in holdout).items())),
        "counts_by_confidence": dict(sorted(Counter(a["confidence"] for a in holdout).items())),
        "excluded": {
            "cluster_delta": by_class.get("cluster_delta", 0),
            "unknown": by_class.get("unknown", 0),
            "other_non_eligible": len(anchors) - len(holdout) - by_class.get("cluster_delta", 0)
                                   - by_class.get("unknown", 0),
        },
        "warnings": [] if len(holdout) >= 60 and len(unknown) * 2 < len(anchors) else [
            "The trail does not record a derivation method for %d of %d anchors (%.1f%%); "
            "the strict holdout is only %d anchors and is biased towards the 111 Codeware gate "
            "hashes (the only set with per-hash method records). Treat holdout recovery as an "
            "indication, not a calibration." % (len(unknown), len(anchors),
                                                100.0 * len(unknown) / max(len(anchors), 1),
                                                len(holdout))],
        "recommended_holdout_instead": {
            "why": "a holdout must be derived by a method the scorer cannot replay; the "
                   "existing trail cannot prove that for most anchors",
            "how": [
                "1. Draw a deterministic sample (seeded, e.g. random.Random(25)) of 15 verified "
                "anchors that have a Steam RVA in the 3 Steam DBs and straddle distinct clusters.",
                "2. Re-derive each from scratch with an independent method only (string xref from "
                "the binary, or a documented prologue from data/re_evidence.json), before running "
                "the scorer, and record the method + file:line in a new file under out/holdout/.",
                "3. Freeze that file (hash list + method + evidence) and treat it as the holdout; "
                "do not re-tune the scorer against it more than once.",
                "4. Report recovery per class, and report the cluster-delta-only baseline on the "
                "same set, so recall of the shared heuristic is visible next to real discovery.",
            ],
            "candidate_pool": ("anchors with class unknown but material available "
                               "(a place to start re-deriving): %d"
                               % len([a for a in anchors if a["class"] == "unknown"
                                      and a["material_available"]])),
        },
        "loose_variant": {
            "note": "every anchor that is not cluster_delta, INCLUDING unknown ones. Only an "
                    "upper bound: 'unknown' is not the same as 'not cluster_delta'.",
            "count": len(non_cluster),
            "hash_list": sorted(a["hash"] for a in non_cluster),
        },
        "hash_list": sorted(a["hash"] for a in holdout),
        "hashes": [{
            "hash": a["hash"], "name": a["name"], "offset": a["offset"],
            "class": a["class"], "confidence": a["confidence"],
            "evidence": [{"source": c["source"], "line": c["line"], "quote": c["quote"][:160]}
                         for c in a["evidence"] if c["strength"] == "stated"][:3],
        } for a in holdout],
    }

    if args.verbose:
        for a in anchors:
            print(f"{a['hash']:>12s} {a['class']:<14s} {a['confidence']:<6s} "
                  f"{'HOLDOUT' if a['holdout_eligible'] else '       '} "
                  f"{a['offset']:<15s} {a['name'][:40]:<40s} {a['subclass'][:40]}")

    print("\nsources read:")
    for s in provenance["sources_checked"]:
        print(f"  {s['path']:<52s} {s['kind']:<30s} claims={s['claims']}")
    print("\nclass distribution:")
    for cls in CLASSES:
        print(f"  {cls:<14s} {by_class.get(cls, 0):>4d}")
    print(f"  {'TOTAL':<14s} {len(anchors):>4d}")
    print("\nconfidence distribution:", dict(sorted(by_conf.items())))
    print(f"anchors with a stated method    : {len(with_method)}/{len(anchors)} "
          f"({round(100*len(with_method)/max(len(anchors),1),1)}%)")
    print(f"anchors with stated provenance  : {len(with_evidence)}/{len(anchors)} "
          f"(includes 'inherited' / 'carried over from 2.3.1')")
    print(f"anchors with a competing offset : {provenance['totals']['anchors_with_competing_offset']}")
    print(f"unknown share                   : {provenance['totals']['unknown_share']:.1%}")
    print(f"holdout (strict)                : {len(holdout)}")
    print(f"not-cluster_delta (loose)       : {len(non_cluster)}")

    failed = [c for c in checks if not c["ok"]]
    provenance["acceptance_checks"] = checks

    if not args.dry_run:
        out_path = ROOT / args.out
        hold_path = ROOT / args.holdout_out
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(provenance, indent=1, sort_keys=False) + "\n", encoding="utf-8")
        hold_path.write_text(json.dumps(holdout_doc, indent=1, sort_keys=False) + "\n", encoding="utf-8")
        for p in (out_path, hold_path):
            try:
                json.loads(p.read_text(encoding="utf-8"))
                print(f"wrote {rel(p)} ({p.stat().st_size} bytes, re-parsed OK)")
            except (OSError, json.JSONDecodeError) as exc:
                check("H8-output-valid", False, f"{rel(p)} did not re-parse: {exc}")
                failed.append({"id": "H8-output-valid"})
        if not any(c["id"] == "H8-output-valid" for c in checks):
            check("H8-output-valid", True, "both output files re-parse as JSON")
            # H8 can only be evaluated after the write, so fold it into the artifact.
            provenance["acceptance_checks"] = checks
            out_path.write_text(json.dumps(provenance, indent=1) + "\n", encoding="utf-8")
            print(f"rewrote {rel(out_path)} ({out_path.stat().st_size} bytes, now carries all "
                  f"{len(checks)} checks)")

    print(f"\nacceptance: {len(checks) - len(failed)}/{len(checks)} checks passed")
    if failed:
        print("FAILED CHECKS:", ", ".join(c["id"] for c in failed))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
