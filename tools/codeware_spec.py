#!/usr/bin/env python3
"""Derive a hook/data spec for the standard Codeware dylib from its unstripped symbols.

  codeware_spec.py [--dylib PATH] [--requirements data/codeware_requirements.json]
                   [--db data/epic25_db.json] [--names data/hash_names.json]
                   [--out data/codeware_spec.json]

Runs `nm -m <dylib> | c++filt` and parses the demangled symbols. Emits:
  data/codeware_spec.json     per-hash signatures/services/sample symbols, gate cross-ref
  out/spec_absent_hashes.json constants absent from the Epic DB (pass the loader gate
                              but resolve to address 0 at runtime)
"""
import argparse
import json
import re
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from plugin_reqs import constants  # noqa: E402

DEFAULT_DYLIB = "/tmp/cp2077-v030/RED4ext-macOS-arm64-0.3.0/red4ext/plugins/Codeware/Codeware.dylib"
ABSENT_OUT = Path("out/spec_absent_hashes.json")

RAWFUNC_START = re.compile(r"RawFunc<(\d+)[uU]?[lL]{0,2},\s*")
HASH_TOKEN = re.compile(r"\b(\d+)[uU][lL]{0,2}\b")
SERVICE_CTX = re.compile(
    r"\b(?:App::[A-Za-z_][A-Za-z0-9_:]*|[A-Za-z_][A-Za-z0-9_]*Service[A-Za-z0-9_]*)\b"
)
FUNC_PTR = re.compile(r"\(\*\)\s*\(")


def demangle(dylib):
    nm = subprocess.run(["nm", "-m", dylib], capture_output=True, text=True)
    dem = subprocess.run(["c++filt"], input=nm.stdout, capture_output=True, text=True)
    return dem.stdout.splitlines()


def extract_signature(line, start):
    depth = 1
    i = start
    n = len(line)
    while i < n and depth:
        c = line[i]
        if c == "<":
            depth += 1
        elif c == ">":
            depth -= 1
        i += 1
    return line[start:i - 1].strip()


def collect_spec(lines, max_samples=8):
    seen = set()
    samples = {}
    sig_map = {}
    for line in lines:
        toks = set(HASH_TOKEN.findall(line))
        seen.update(toks)
        for h in toks:
            bucket = samples.setdefault(h, [])
            if len(bucket) < max_samples and line not in bucket:
                bucket.append(line)
        for m in RAWFUNC_START.finditer(line):
            sig_map.setdefault(m.group(1), set()).add(extract_signature(line, m.end()))
    hashes = {}
    for h, sigs in sig_map.items():
        syms = samples.get(h, [])[:max_samples]
        services = sorted({s for ln in syms for s in SERVICE_CTX.findall(ln)})
        hashes[h] = {"signatures": sorted(sigs), "services": services, "symbols": syms}
    return hashes, seen


def build_gate(items, hashes, seen):
    gate_items = []
    for it in items:
        h = it["hash"]
        sigs = hashes.get(h, {}).get("signatures", [])
        kind = "function_hook" if any(FUNC_PTR.search(s) for s in sigs) else "data_global"
        gate_items.append({
            "hash": h,
            "name": it.get("name", ""),
            "kind": kind,
            "spec_signatures": sigs,
            "in_symbols": h in seen,
        })
    return gate_items


def analyze_constants(dylib, addresses):
    consts = {str(c) for c in constants(dylib)}
    db_keys = {e["hash"] for e in addresses}
    unverified = {e["hash"] for e in addresses if not e.get("verified")}
    absent = sorted(consts - db_keys, key=int)
    return absent, len(consts & unverified)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dylib", default=DEFAULT_DYLIB)
    ap.add_argument("--requirements", type=Path, default=Path("data/codeware_requirements.json"))
    ap.add_argument("--db", type=Path, default=Path("data/epic25_db.json"))
    ap.add_argument("--names", type=Path, default=Path("data/hash_names.json"))
    ap.add_argument("--out", type=Path, default=Path("data/codeware_spec.json"))
    a = ap.parse_args()

    requirements = json.loads(a.requirements.read_text())["items"]
    addresses = json.loads(a.db.read_text())["Addresses"]
    names = json.loads(a.names.read_text())

    lines = demangle(a.dylib)
    hashes, seen = collect_spec(lines)
    gate_items = build_gate(requirements, hashes, seen)
    absent, present_unverified = analyze_constants(a.dylib, addresses)

    spec = {
        "source": a.dylib,
        "total_symbols": len(lines),
        "hashes": hashes,
        "gate_items": gate_items,
        "constants_analysis": {
            "absent_but_needed": len(absent),
            "present_unverified": present_unverified,
        },
    }
    a.out.parent.mkdir(parents=True, exist_ok=True)
    a.out.write_text(json.dumps(spec, indent=1))

    absent_doc = {
        "count": len(absent),
        "hashes": absent,
        "names": {h: names[h] for h in absent if h in names},
    }
    ABSENT_OUT.parent.mkdir(parents=True, exist_ok=True)
    ABSENT_OUT.write_text(json.dumps(absent_doc, indent=1))

    have_spec = sum(1 for g in gate_items if g["spec_signatures"])
    in_symbols = sum(1 for g in gate_items if g["in_symbols"])
    func_hooks = sum(1 for g in gate_items if g["kind"] == "function_hook")
    data_globals = sum(1 for g in gate_items if g["kind"] == "data_global")
    print(f"total nm symbol lines: {len(lines)}")
    print(f"total nm hashes parsed: {len(hashes)}")
    print(f"gate items: {len(gate_items)} (in symbols: {in_symbols}, with spec: {have_spec})")
    print(f"function_hook: {func_hooks}, data_global: {data_globals}")
    print(f"absent_but_needed: {len(absent)}, present_unverified: {present_unverified}")
    print(f"wrote {a.out} and {ABSENT_OUT}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
