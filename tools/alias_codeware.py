#!/usr/bin/env python3
"""Alias standard-Codeware hashes to known Epic anchors by name or Steam offset.

A build rename changes the hash, not the function. If a required hash has the same
name or the same Steam 2.5 offset as an already-anchored hash, reuse that anchor.
Only unambiguous (single distinct Epic offset) aliases are emitted.
"""
import json, sys
from collections import defaultdict
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent))

def main():
    anchors = json.loads(Path("data/anchors.json").read_text())
    names = json.loads(Path("data/hash_names.json").read_text())
    req = json.loads(Path("data/codeware_requirements.json").read_text())["items"]
    steam = {}
    for p in ["data/base/jackmaxwil_steam_2.5.0.json", "data/base/fentz26_steam_2.5.0.json",
              "data/base/codeman101_v0.3.0_steam_2.5.0.json"]:
        try:
            for e in json.loads(Path(p).read_text())["Addresses"]:
                if e.get("offset") and not e["offset"].endswith("0x0"):
                    steam.setdefault(e["hash"], e["offset"])
        except FileNotFoundError:
            pass
    name_to = defaultdict(set)
    steam_to = defaultdict(set)
    for h, off in anchors.items():
        n = names.get(h)
        if n: name_to[n].add(off)
        s = steam.get(h)
        if s: steam_to[s].add(off)
    aliases, unresolved = {}, []
    for it in req:
        h, n, s = it["hash"], it["name"], it["steam_offset"]
        off = None; why = None
        if n and len(name_to.get(n, ())) == 1:
            off = next(iter(name_to[n])); why = "same name as an anchored hash"
        elif s and len(steam_to.get(s, ())) == 1:
            off = next(iter(steam_to[s])); why = "same Steam 2.5 offset as an anchored hash"
        if off:
            aliases[h] = {"offset": off, "why": why, "name": n}
        else:
            unresolved.append(it)
    Path("out").mkdir(exist_ok=True)
    Path("out/codeware_aliases.json").write_text(json.dumps(aliases, indent=1, sort_keys=True))
    print(f"aliases: {len(aliases)}  remaining: {len(unresolved)}")
    for h, v in sorted(aliases.items()):
        print(f"  {v['name'] or h:44s} {h:12s} -> {v['offset']:12s}  ({v['why']})")
    print("\nremaining:")
    for it in unresolved:
        print(f"  {it['priority']:14s} {it['name'] or it['hash']:44s} {it['hash']:12s} steam {it['steam_offset'] or '—'}")
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
