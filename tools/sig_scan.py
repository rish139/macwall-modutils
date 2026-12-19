#!/usr/bin/env python3
"""Masked ARM64 prologue signature scan over the Epic 2.5.0 binary index.

Give a template as documented prologue hex bytes (e.g. `out/prologue_bytes.json`
or a `Prologue[] = {0xD10203FF, ...}` guard in a plugin's MacAddresses.hpp),
as assembly (one instruction per line, or ';'-separated), or as uint32 words.

Masking has two modes, and both matter:

  struct  (default) registers are kept, immediates are masked to `I`.
          `stp x29, x30, [sp, #-0x40]!` then matches
          `stp x29, x30, [sp, #-0x30]!` but not `stp x26, x25, [sp, #-0x30]!`.
          This is the discriminative mode: measured over the Epic 2.5.0 image,
          the first four instructions of a function take 10,244 `loose`
          shapes but far more `struct` shapes.
  loose   registers and immediates are both masked (`R` / `I`), for the case
          where a rebuild changed register allocation.

Sub-commands:

  build                     index the first K masked instructions of every
                            LC_FUNCTION_STARTS entry (K=4, the bytes the index
                            stores) and report the sweep time.
  find --template ...       list functions whose first N instructions match.
  documented [--json PATH]  match every documented prologue found on disk.

The scan is static: it reads `out/epic25_index.sqlite` and the Mach-O; it never
launches the game and never writes outside `out/scorer/`.

Exit status: 0 on success, 1 on a real failure (missing index/binary, empty
template), 2 when a `find` produced no match (query answered, nothing found).
"""
from __future__ import annotations

import argparse
import gzip
import json
import os
import pickle
import re
import sqlite3
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_INDEX = ROOT / "out/epic25_index.sqlite"
DEFAULT_GAME = (os.environ.get("GAME") or os.environ.get("CP2077_GAME")
                or "/Users/Shared/Epic Games/Cyberpunk2077")
DEFAULT_BINARY = Path(DEFAULT_GAME) / "Cyberpunk2077.app/Contents/MacOS/Cyberpunk2077"
DEFAULT_CACHE = ROOT / "out/scorer/sig_index.pkl.gz"
TEXT_VMADDR = 0x100000000

REG_RE = re.compile(r"\b(?:[wx](?:\d{1,2}|zr)|[bhsdqdv]\d{1,2}|sp|fp|lr|nzcv)\b")
HEX_IMM_RE = re.compile(r"#?-?0x[0-9a-fA-F]+")
DEC_IMM_RE = re.compile(r"#-?\d+\b")
BARE_HEX_RE = re.compile(r"(?<![\w#])-?0x[0-9a-fA-F]+\b")
BARE_DEC_RE = re.compile(r"(?<![\w#])-?\d+\b")


def mask_operands(op_str: str, mode: str = "struct") -> str:
    s = op_str.strip()
    if mode == "loose":
        s = REG_RE.sub("R", s)
    s = HEX_IMM_RE.sub("I", s)
    s = DEC_IMM_RE.sub("I", s)
    s = BARE_HEX_RE.sub("I", s)
    s = BARE_DEC_RE.sub("I", s)
    s = re.sub(r"\s*,\s*", ", ", s)
    s = re.sub(r"\s+", " ", s)
    return s.strip()


def mask_line(line: str, mode: str = "struct") -> str:
    line = line.strip()
    if not line:
        return ""
    parts = line.split(None, 1)
    mnem = parts[0].lower()
    ops = mask_operands(parts[1], mode) if len(parts) > 1 else ""
    return (mnem + (" " + ops if ops else "")).strip()


def template_from_asm(text: str, mode: str = "struct") -> list[str]:
    toks = []
    for raw in re.split(r"[;\n]", text):
        t = mask_line(raw, mode)
        if t and not t.startswith("//"):
            toks.append(t)
    return toks


def _capstone():
    import capstone

    md = capstone.Cs(capstone.CS_ARCH_ARM64, capstone.CS_MODE_ARM)
    md.detail = False
    return md


def template_from_hex(hexstr: str, md=None, mode: str = "struct") -> list[str]:
    md = md or _capstone()
    raw = bytes.fromhex(re.sub(r"[^0-9a-fA-F]", "", hexstr))
    return [mask_line(i.mnemonic + " " + i.op_str, mode) for i in md.disasm(raw, 0)]


def template_from_words(words, md=None, mode: str = "struct") -> list[str]:
    md = md or _capstone()
    raw = b"".join(int(w).to_bytes(4, "little") for w in words)
    return template_from_hex(raw.hex(), md, mode)


# ---------------------------------------------------------------------------
# index data
# ---------------------------------------------------------------------------
def load_meta(index_path: Path) -> dict:
    con = sqlite3.connect(str(index_path))
    meta = dict(con.execute("select key, value from meta"))
    con.close()
    return meta


def load_functions(index_path: Path):
    con = sqlite3.connect(str(index_path))
    rows = list(con.execute("select start, size, prologue_hex from functions order by start"))
    con.close()
    if not rows:
        raise SystemExit("no rows in %s.functions" % index_path)
    return [r[0] - TEXT_VMADDR for r in rows], [r[1] for r in rows], [r[2] for r in rows]


def function_keys(starts, prologues, k: int, md):
    """Masked key of the first <=k instructions, for both mask modes."""
    struct, loose = [], []
    for hexs in prologues:
        raw = bytes.fromhex(hexs or "")
        ts, tl = [], []
        for n, insn in enumerate(md.disasm(raw, 0)):
            if n >= k:
                break
            text = insn.mnemonic + " " + insn.op_str
            ts.append(mask_line(text, "struct"))
            tl.append(mask_line(text, "loose"))
        struct.append(";".join(ts))
        loose.append(";".join(tl))
    return struct, loose


def bucket(keys):
    out = {}
    for i, key in enumerate(keys):
        out.setdefault(key, []).append(i)
    return out


# ---------------------------------------------------------------------------
# binary access for templates longer than the indexed prefix
# ---------------------------------------------------------------------------
class Text:
    def __init__(self, path: Path, meta):
        self.text_fileoff = int(meta.get("text_fileoff", "0"), 0)
        self.text_filesize = int(meta.get("text_filesize", "0"), 0)
        self._fh = open(path, "rb")

    def read(self, rva: int, n: int) -> bytes:
        if rva < 0 or rva >= self.text_filesize:
            return b""
        self._fh.seek(self.text_fileoff + rva)
        return self._fh.read(n)

    def close(self):
        self._fh.close()


def verify_beyond_prefix(text: Text, rva: int, template, already: int, md, mode: str) -> int:
    need = len(template)
    if need <= already:
        return already
    raw = text.read(rva, 4 * need)
    matched = 0
    for insn in md.disasm(raw, TEXT_VMADDR + rva):
        if matched >= need:
            break
        if mask_line(insn.mnemonic + " " + insn.op_str, mode) != template[matched]:
            break
        matched += 1
    return matched


# ---------------------------------------------------------------------------
# matching
# ---------------------------------------------------------------------------
def load_cache(cache: Path):
    if not cache.exists():
        return None
    with gzip.open(cache, "rb") as fh:
        return pickle.load(fh)


def match(args, template, mode="struct"):
    data = load_cache(args.cache)
    if data is None:
        print("no signature cache at %s -- run `build` first" % args.cache, file=sys.stderr)
        return None, None
    keys = data["keys_struct"] if mode == "struct" else data["keys_loose"]
    bucket_map = data["bucket_struct"] if mode == "struct" else data["bucket_loose"]
    starts = data["starts"]
    k = data["insns"]
    md = _capstone()
    if len(template) >= k:
        idxs = bucket_map.get(";".join(template[:k]), [])
    else:
        prefix = ";".join(template)
        idxs = [i for i, key in enumerate(keys) if key.startswith(prefix)]
    hits = []
    text = Text(args.binary, data["meta"])
    try:
        for i in idxs:
            rva = starts[i]
            if len(template) > k:
                if verify_beyond_prefix(text, rva, template, k, md, mode) < len(template):
                    continue
            hits.append(rva)
    finally:
        text.close()
    return hits, {"n_prefix_candidates": len(idxs), "template": template}


# ---------------------------------------------------------------------------
# documented prologues on disk
# ---------------------------------------------------------------------------
def documented_templates(mode="struct"):
    md = _capstone()
    out, seen = [], set()
    for p in (ROOT / "out/prologue_bytes.json",):
        if p.exists():
            for e in json.loads(p.read_text()):
                key = (e.get("name"), e.get("hex"))
                if key in seen:
                    continue
                seen.add(key)
                toks = template_from_hex(e["hex"], md, mode)
                if toks:
                    out.append({"name": e.get("name", "?"), "hex": e["hex"],
                                "source": e.get("source", str(p)), "template": toks})
    guard = re.compile(r"Prologue(?:\w*)\s*\[\s*\]\s*=\s*\{([^}]*)\}")
    name_re = re.compile(r"constexpr\s+uintptr_t\s+(\w+)\s*=\s*(0x[0-9a-fA-F]+)")
    for base in (ROOT / "out", ROOT / "upstream"):
        for p in sorted(base.rglob("*.hpp")):
            try:
                txt = p.read_text(errors="replace")
            except OSError:
                continue
            for m in guard.finditer(txt):
                words = re.findall(r"0x[0-9a-fA-F]{8}", m.group(1))
                if not words:
                    continue
                ctx = txt[max(0, m.start() - 1200):m.start()]
                nm = name_re.findall(ctx)
                name = nm[-1][0] if nm else p.stem + ":guard"
                claim = nm[-1][1] if nm else None
                toks = template_from_words([int(w, 16) for w in words], md, mode)
                if not toks:
                    continue
                key = (name, tuple(toks))
                if key in seen:
                    continue
                seen.add(key)
                out.append({"name": name, "hex": "".join(w[2:].zfill(8) for w in words),
                            "source": str(p.relative_to(ROOT)), "epic_claim": claim,
                            "template": toks})
    return out


def claimed_rva(claim: str):
    if not claim:
        return None
    v = int(claim, 16)
    return v - TEXT_VMADDR if v >= TEXT_VMADDR else v


# ---------------------------------------------------------------------------
# commands
# ---------------------------------------------------------------------------
def cmd_build(args) -> int:
    t0 = time.time()
    starts, sizes, prologues = load_functions(args.index)
    t_read = time.time() - t0
    md = _capstone()
    t1 = time.time()
    ks, kl = function_keys(starts, prologues, args.insns, md)
    t_scan = time.time() - t1
    bs, bl = bucket(ks), bucket(kl)
    cache = args.cache
    cache.parent.mkdir(parents=True, exist_ok=True)
    t2 = time.time()
    with gzip.open(cache, "wb", compresslevel=3) as fh:
        pickle.dump({"starts": starts, "sizes": sizes, "insns": args.insns,
                     "keys_struct": ks, "keys_loose": kl,
                     "bucket_struct": bs, "bucket_loose": bl,
                     "meta": load_meta(args.index),
                     "built": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                     "scan_seconds": round(t_scan, 3)}, fh,
                    protocol=pickle.HIGHEST_PROTOCOL)
    t_write = time.time() - t2
    print("functions           : %d" % len(starts))
    print("distinct shapes     : struct %d | loose %d (first %d masked instructions)"
          % (len(bs), len(bl), args.insns))
    print("load index          : %.2f s" % t_read)
    print("masked sweep        : %.2f s  <-- full sweep of %d functions" % (t_scan, len(starts)))
    print("write cache         : %.2f s -> %s (%.1f MB)"
          % (t_write, cache, cache.stat().st_size / 1e6))
    print("total wall          : %.2f s" % (time.time() - t0))
    print("sweep target <30 s  : %s" % ("PASS" if t_scan < 30.0 else "FAIL"))
    return 0 if t_scan < 30.0 else 1


def cmd_find(args) -> int:
    md = _capstone()
    mode = args.mask
    if args.template_hex:
        template = template_from_hex(args.template_hex, md, mode)
    elif args.words:
        template = template_from_words([int(w, 0) for w in args.words], md, mode)
    elif args.template_asm:
        template = template_from_asm(args.template_asm, mode)
    else:
        print("need --template-asm, --template-hex or --words", file=sys.stderr)
        return 1
    if not template:
        print("template decoded to zero instructions", file=sys.stderr)
        return 1
    print("template (%d masked insns, mask=%s): %s" % (len(template), mode, " ; ".join(template)))
    t0 = time.time()
    hits, stats = match(args, template, mode)
    if hits is None:
        return 1
    print("prefix candidates   : %d" % stats["n_prefix_candidates"])
    print("full matches        : %d" % len(hits))
    print("query wall          : %.2f s" % (time.time() - t0))
    for rva in hits[: args.limit]:
        print("  1:0x%x" % rva)
    if len(hits) > args.limit:
        print("  ... %d more" % (len(hits) - args.limit))
    return 0 if hits else 2


def cmd_documented(args) -> int:
    docs = documented_templates(args.mask)
    if not docs:
        print("no documented prologues found on disk", file=sys.stderr)
        return 1
    report, t0 = [], time.time()
    for d in docs:
        hits, _ = match(args, d["template"], args.mask)
        if hits is None:
            return 1
        rva = claimed_rva(d.get("epic_claim"))
        rec = {"name": d["name"], "source": d["source"],
               "template": " ; ".join(d["template"]),
               "matches": ["1:0x%x" % h for h in hits],
               "n_matches": len(hits),
               "epic_claim": d.get("epic_claim"),
               "claim_matched": (rva in hits) if rva is not None else None}
        report.append(rec)
        status = "no-match"
        if rec["claim_matched"] is True:
            status = "claim-confirmed"
        elif rec["claim_matched"] is False:
            status = "CLAIM-NOT-MATCHED"
        elif hits:
            status = "matches=%d" % len(hits)
        print("%-38s %-18s %s" % (d["name"][:38], status, " ".join(rec["matches"][:3])))
    print("documented prologues: %d | query wall %.2f s" % (len(docs), time.time() - t0))
    if args.json:
        args.json.parent.mkdir(parents=True, exist_ok=True)
        args.json.write_text(json.dumps(
            {"generated": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
             "mask": args.mask, "results": report}, indent=1))
        print("wrote %s" % args.json)
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--index", type=Path, default=DEFAULT_INDEX)
    ap.add_argument("--binary", type=Path, default=DEFAULT_BINARY)
    ap.add_argument("--cache", type=Path, default=DEFAULT_CACHE)
    ap.add_argument("--mask", choices=("struct", "loose"), default="struct")
    sub = ap.add_subparsers(dest="cmd", required=True)

    b = sub.add_parser("build", help="index masked prologues of every function")
    b.add_argument("--insns", type=int, default=4, help="instructions per template (<=4)")

    f = sub.add_parser("find", help="match a masked template")
    f.add_argument("--template-asm", default="")
    f.add_argument("--template-hex", default="")
    f.add_argument("--words", nargs="*", default=None,
                   help="documented prologue as uint32 words, e.g. 0xD10203FF")
    f.add_argument("--limit", type=int, default=20)

    d = sub.add_parser("documented", help="match every documented prologue on disk")
    d.add_argument("--json", type=Path, default=ROOT / "out/scorer/documented_sigs.json")

    a = ap.parse_args()
    if not a.index.exists():
        print("missing index: %s" % a.index, file=sys.stderr)
        return 1
    if a.cmd in ("build", "find", "documented") and not a.binary.exists():
        print("missing binary: %s" % a.binary, file=sys.stderr)
        return 1
    if a.cmd == "build":
        return cmd_build(a)
    if a.cmd == "find":
        return cmd_find(a)
    if a.cmd == "documented":
        return cmd_documented(a)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
