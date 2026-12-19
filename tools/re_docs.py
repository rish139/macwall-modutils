#!/usr/bin/env python3
"""Index upstream Steam-2.5 reverse-engineering docs as binary scan SIGNATURES.

  re_docs.py [--out data/re_evidence.json] [--prologue-out out/prologue_bytes.json]

Parses upstream/sdk-macos-fentz26/docs/re/*.md (incl. game25.md), the
jackmaxwil port_2.5.0_*/re docs, and both ADDRESS_AUDIT.md files. Every
0x.../segment:offset string is Steam evidence ONLY -- it must NEVER be copied
in as an Epic offset. Long bare hex runs become prologue byte signatures,
quoted strings become xref anchors, and the 111 codeware gate hashes are
cross-referenced against the extracted evidence. Stdlib only.
"""
import argparse
import json
import re
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FENTZ_RE = ROOT / "upstream/sdk-macos-fentz26/docs/re"
JACK_RE = ROOT / "upstream/sdk-macos-jackmaxwil/docs/re"
AUDITS = [
    ROOT / "upstream/sdk-macos-fentz26/docs/ADDRESS_AUDIT.md",
    ROOT / "upstream/sdk-macos-jackmaxwil/docs/ADDRESS_AUDIT.md",
]
JACK_DOCS = [
    "port_2.5.0_codeware.md", "port_2.5.0_codeware_vtables.md",
    "port_2.5.0_plugins2.md", "port_2.5.0_plugins.md", "port_2.5.0.md",
    "port_2.5.0_cet.md", "port_2.5.0_game_system_vtables.md",
    "reflection_layout.md", "jobs.md", "world.md", "resources.md",
    "core.md", "appearance.md", "charcustom.md", "gamesystem.md",
    "pass2.md", "rttireg.md", "tweakxl_layout.md", "archivexl_port.md",
]
NAME_HEADERS = {"name", "hash name", "hash/name", "name/hash", "hashname",
                "function", "symbol", "sdk name"}

OFFSET_RE = re.compile(r"(?:\d:)?0[xX][0-9a-fA-F]+")
HEX_RE = re.compile(r"[0-9a-fA-F]+")
TOKEN_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
COMMIT_CTX = re.compile(
    r"\b(?:commit|git show|history|upstream|codeware|redscript|version|"
    r"this hash is new|moved the hook)\b", re.I)
BYTE_CTX = re.compile(r"\b(?:prologue|bytes?|instruction|pattern|signature|first)\b", re.I)
CALL_RE = re.compile(
    r"\b\d[\d,]*\s+(?:BL\s+)?callers?\b|\bone direct caller\b|"
    r"\btail-?calls?\s+0[xX][0-9a-fA-F]+\b|\bcalls?\s+0[xX][0-9a-fA-F]+\b|"
    r"\b\d+\s+BL\b|\bBL callers?\b", re.I)
VT_RE = re.compile(
    r"vtable slot \d+|vtbl\[[^\]]+\]|slot \+0x[0-9a-fA-F]+|"
    r"vtable 0[xX][0-9a-fA-F]+|slot \d+", re.I)
REG_RE = re.compile(
    r"\bregIndex\b|\breg index\b|\bregistration index\b|"
    r"index at \+0x[0-9a-fA-F]+", re.I)
STR_RE = re.compile(
    r'"([^"]{2,120})"'
    r"|(?<![A-Za-z0-9_])'([^'`|\n]{2,120})'(?![A-Za-z0-9_])"
    r"|`([^`]{2,120})`")


def norm(s):
    return re.sub(r"[^a-z0-9]", "", s.lower())


def clean(s):
    return s.replace("`", "").replace("**", "").strip()


def resolve(p):
    return p if p.is_absolute() else ROOT / p


def plausible_anchor(s):
    s = s.strip()
    if not (3 <= len(s) <= 120) or "|" in s or "`" in s:
        return False
    if not re.search(r"[A-Za-z]", s):
        return False
    if "0x" in s or "0X" in s or "#0x" in s or ";" in s or "->" in s:
        return False
    if re.fullmatch(r"0?[xX]?[0-9a-fA-F]+|[\d.]+|\d+:0[xX][0-9a-fA-F]+", s):
        return False
    if "(" in s and ("*" in s or ")" in s and re.search(r"0x|,|&|\+", s)):
        return False
    if re.search(r"\b(?:mov|ldr|str|blr|adrp|stp|ldp|ret|cbz|sub|add)\b", s) \
            and re.search(r"\s|\[|,|\)|#", s):
        return False
    return True


def extract_offsets(line):
    out = []
    for m in OFFSET_RE.finditer(line):
        if m.group(0) not in out:
            out.append(m.group(0))
    return out


def extract_prologue(line):
    out = []
    for m in HEX_RE.finditer(line):
        h = m.group(0)
        pre = line[max(0, m.start() - 2):m.start()]
        if pre.endswith("0x") or pre.endswith("0X"):
            continue
        if re.search(r"[A-F]", h):
            continue
        if len(h) < 8 or len(h) % 2 or not re.search(r"[a-f]", h):
            continue
        if len(h) == 8 and (COMMIT_CTX.search(line) or not BYTE_CTX.search(line)):
            continue
        out.append(h)
    return out


def extract_strings(line):
    out = []
    for m in STR_RE.finditer(line):
        s = next((g for g in m.groups() if g is not None), None)
        if s and plausible_anchor(s):
            s = s.strip()
            if s not in out:
                out.append(s)
    return out


def matches(rx, line):
    return list(dict.fromkeys(m.group(0).strip() for m in rx.finditer(line)))


def split_row(line):
    s = line.strip()
    if not s.startswith("|"):
        return None
    return [c.strip() for c in s.strip("|").split("|")]


def is_sep(cells):
    return cells is not None and all(
        re.fullmatch(r":?-+:?", c.replace(" ", "")) for c in cells if c)


def table_name_values(lines):
    out = defaultdict(list)
    i, n = 0, len(lines)
    name_cols, in_table = [], False
    while i < n:
        row = split_row(lines[i])
        if row is None:
            in_table, name_cols = False, []
            i += 1
            continue
        nxt = split_row(lines[i + 1]) if i + 1 < n else None
        if is_sep(nxt):
            name_cols = [j for j, c in enumerate(row)
                         if clean(c).lower() in NAME_HEADERS]
            in_table = bool(name_cols)
            i += 2
            continue
        if in_table:
            for j in name_cols:
                if j < len(row):
                    v = clean(row[j])
                    if v:
                        out[i].append(v)
        i += 1
    return out


def detect_names(line, canonical, norm2canon):
    found = set()
    for t in TOKEN_RE.findall(line):
        if t in canonical:
            found.add(t)
        elif len(norm(t)) >= 6 and norm(t) in norm2canon:
            found.add(norm2canon[norm(t)])
    return found


def load_names():
    hn = json.loads((ROOT / "data/hash_names.json").read_text())
    req = json.loads((ROOT / "data/codeware_requirements.json").read_text())["items"]
    canonical = set(hn.values()) | {it["name"] for it in req}
    norm2canon = {}
    for c in canonical:
        norm2canon.setdefault(norm(c), c)
    return canonical, norm2canon, req


def doc_files():
    files = sorted(FENTZ_RE.glob("*.md")) \
        + [JACK_RE / n for n in JACK_DOCS] + AUDITS
    out, seen = [], set()
    for p in files:
        if p not in seen and p.exists():
            seen.add(p)
            out.append(p)
    return out


def build_entries(files, canonical, norm2canon):
    entries, prologue_index = [], []
    for path in files:
        rel = str(path.relative_to(ROOT))
        lines = path.read_text(errors="replace").splitlines()
        tn = table_name_values(lines)
        for i, line in enumerate(lines):
            names = detect_names(line, canonical, norm2canon)
            for v in tn.get(i, []):
                if re.search(r"[A-Za-z]", v) and "|" not in v and len(v) <= 100:
                    names.add(v)
                for c in detect_names(v, canonical, norm2canon):
                    names.add(c)
            if not names:
                continue
            entry = {
                "names": sorted(names),
                "name": sorted(names)[0],
                "steam_offsets": extract_offsets(line),
                "prologue_bytes": extract_prologue(line),
                "strings": extract_strings(line),
                "calls": matches(CALL_RE, line),
                "vtable_slots": matches(VT_RE, line),
                "regindex": matches(REG_RE, line),
                "source_file": rel,
                "line": i + 1,
                "raw": [line.strip()],
            }
            entries.append(entry)
            for h in entry["prologue_bytes"]:
                prologue_index.append({"hex": h, "name": entry["name"],
                                       "source": "%s:%d" % (rel, i + 1)})
    return entries, prologue_index


def gate_report(entries, req):
    gate_hashes = {it["hash"] for it in req}
    by_norm = defaultdict(list)
    hash_index = defaultdict(list)
    for e in entries:
        for n in e["names"]:
            by_norm[norm(n)].append(e)
        for h in set(re.findall(r"\b\d{6,}\b", e["raw"][0])) & gate_hashes:
            hash_index[h].append(e)

    gate_items = []
    for it in req:
        cands = by_norm.get(norm(it["name"]), []) + hash_index.get(it["hash"], [])
        seen, matched = set(), []
        for e in cands:
            if id(e) in seen:
                continue
            seen.add(id(e))
            matched.append(e)
        hp = any(e["prologue_bytes"] for e in matched)
        hs = any(e["strings"] for e in matched)
        ho = any(e["steam_offsets"] for e in matched)
        gate_items.append({
            "hash": it["hash"],
            "name": it["name"],
            "steam_offset": it.get("steam_offset", ""),
            "db_offset_unverified": it.get("db_offset_unverified", ""),
            "n_matched_entries": len(matched),
            "matched_entries": matched,
            "has_prologue_bytes": hp,
            "has_string_anchor": hs,
            "has_steam_offset": ho,
            "has_any_evidence": hp or hs or ho,
        })

    gate_coverage = {
        "total_gate_items": len(req),
        "has_prologue_bytes": sum(g["has_prologue_bytes"] for g in gate_items),
        "has_string_anchor": sum(g["has_string_anchor"] for g in gate_items),
        "has_steam_offset": sum(g["has_steam_offset"] for g in gate_items),
        "has_any_evidence": sum(g["has_any_evidence"] for g in gate_items),
        "with_matched_entries": sum(g["n_matched_entries"] > 0 for g in gate_items),
    }
    return gate_items, gate_coverage


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", type=Path, default=Path("data/re_evidence.json"))
    ap.add_argument("--prologue-out", type=Path,
                    default=Path("out/prologue_bytes.json"))
    a = ap.parse_args()

    canonical, norm2canon, req = load_names()
    files = doc_files()
    entries, prologue_index = build_entries(files, canonical, norm2canon)
    gate_items, gate_coverage = gate_report(entries, req)

    by_name = defaultdict(list)
    for e in entries:
        for n in e["names"]:
            by_name[n].append(e)

    seen_triples, re_prologue = set(), []
    for p in prologue_index:
        key = (p["hex"], p["name"], p["source"])
        if key not in seen_triples:
            seen_triples.add(key)
            re_prologue.append(p)

    flat, seen_hex = [], set()
    for p in prologue_index:
        if p["hex"] not in seen_hex:
            seen_hex.add(p["hex"])
            flat.append(p)

    evidence = {
        "docs_indexed": len(files),
        "docs": [str(p.relative_to(ROOT)) for p in files],
        "entries": entries,
        "by_name": dict(by_name),
        "prologue_bytes": re_prologue,
        "gate_items": gate_items,
        "gate_coverage": gate_coverage,
    }

    out = resolve(a.out)
    prologue_out = resolve(a.prologue_out)
    out.parent.mkdir(parents=True, exist_ok=True)
    prologue_out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(evidence, indent=2))
    prologue_out.write_text(json.dumps(flat, indent=2))

    print("docs parsed: %d | entries: %d | distinct prologue patterns: %d"
          % (len(files), len(entries), len({p["hex"] for p in prologue_index})))
    print("gate coverage (of %d): prologue_bytes=%d string_anchor=%d "
          "steam_offset=%d any_evidence=%d"
          % (gate_coverage["total_gate_items"],
             gate_coverage["has_prologue_bytes"],
             gate_coverage["has_string_anchor"],
             gate_coverage["has_steam_offset"],
             gate_coverage["has_any_evidence"]))
    print("wrote %s and %s" % (out, prologue_out))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
