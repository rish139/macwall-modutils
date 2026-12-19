#!/usr/bin/env python3
"""macOS, plugin-less port of Input Loader (jackhumbert/cyberpunk2077-input-loader).

The upstream Input Loader is a Windows RED4ext plugin (`input_loader.dll`, PE32+): it
merges every `r6/input/*.xml` fragment into the game's vanilla input configs, writes the
result to `r6/cache/`, and drops an `input_loader.ini` that tells the engine to load those
files via:

    [Player/Input]
    InputContextFile = "cache/inputContexts.xml"
    InputMappingFile = "cache/inputUserMappings.xml"

That mechanism is platform-agnostic; only the .dll is Windows-only. This tool reproduces
the merge statically for the macOS (arm64) Epic build and writes the ini into
`engine/config/platform/mac/` (the macOS platform config dir) instead of `pc/`.

  input_loader_mac.py [--game DIR] [--install | --uninstall | --print]

Rules mirrored from upstream:
- base files stay vanilla: `r6/config/inputContexts.xml`, `r6/config/inputUserMappings.xml`
- mod fragments live in `r6/input/*.xml` (recursive)
- node routing: mapping/buttonGroup/pairedAxes/preset -> inputUserMappings
                 blend/context/hold/multitap/repeat/toggle/acceptedEvents -> inputContexts
- `append="true"` merges children into the existing node of the same (tag,name);
  otherwise the node replaces the existing one of the same (tag,name), or is appended.
- with no mod fragments, the vanilla files are copied byte-for-byte into `r6/cache/`.
"""
import argparse
import os
import shutil
import xml.etree.ElementTree as ET
from pathlib import Path

DEFAULT_GAME = (os.environ.get("GAME") or os.environ.get("CP2077_GAME")
                or "/Users/Shared/Epic Games/Cyberpunk2077")

MAPPING_TAGS = {"mapping", "buttonGroup", "pairedAxes", "preset"}
CONTEXT_TAGS = {"blend", "context", "hold", "multitap", "repeat", "toggle", "acceptedEvents"}
INI_NAME = "input_loader.ini"
INI_BODY = (
    "[Player/Input]\n"
    'InputContextFile = "cache/inputContexts.xml"\n'
    'InputMappingFile = "cache/inputUserMappings.xml"\n'
)


def merge_into(base_root, mod_root, allowed):
    index = {(el.tag, el.get("name")): el for el in base_root if el.tag in allowed}
    for el in list(mod_root):
        if el.tag not in allowed:
            continue
        append = el.get("append") == "true"
        key = (el.tag, el.get("name"))
        if append:
            if key in index and el.get("name") is not None:
                for child in list(el):
                    index[key].append(child)
            else:
                el.attrib.pop("append", None)
                base_root.append(el)
                index[key] = el
        else:
            el.attrib.pop("append", None)
            if key in index and el.get("name") is not None:
                base_root[list(base_root).index(index[key])] = el
                index[key] = el
            else:
                base_root.append(el)
                index[key] = el


def parse(path):
    return ET.parse(path).getroot()


def write(root, path):
    path.parent.mkdir(parents=True, exist_ok=True)
    ET.ElementTree(root).write(path, encoding="utf-8", xml_declaration=True)


def gather_inputs(game: Path):
    d = game / "r6" / "input"
    return sorted(d.rglob("*.xml")) if d.is_dir() else []


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--game", default=DEFAULT_GAME)
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--install", action="store_true", help="write r6/cache + mac ini (default)")
    g.add_argument("--print", dest="dry", action="store_true", help="show what would be written")
    g.add_argument("--uninstall", action="store_true", help="remove the mac ini + merged cache files")
    a = ap.parse_args()
    game = Path(a.game)
    cfg = game / "r6" / "config"
    cache = game / "r6" / "cache"
    ini = game / "engine" / "config" / "platform" / "mac" / INI_NAME

    base_ctx = cfg / "inputContexts.xml"
    base_map = cfg / "inputUserMappings.xml"
    if not base_ctx.is_file() or not base_map.is_file():
        print(f"FAIL: vanilla input configs not found under {cfg}")
        return 1

    if a.uninstall:
        for p in (cache / "inputContexts.xml", cache / "inputUserMappings.xml", ini):
            if p.exists():
                p.unlink()
                print(f"removed {p}")
        return 0

    inputs = gather_inputs(game)
    (game / "r6" / "input").mkdir(parents=True, exist_ok=True)
    print(f"mod input fragments: {len(inputs)}" + ("" if inputs else " (none -> vanilla copies)"))

    if a.dry:
        print(f"would write: {cache/'inputContexts.xml'}, {cache/'inputUserMappings.xml'}, {ini}")
        for p in inputs:
            print(f"  input: {p}")
        return 0

    cache.mkdir(parents=True, exist_ok=True)
    if not inputs:
        # Byte-for-byte vanilla copies: identical behaviour, comments preserved.
        shutil.copyfile(base_ctx, cache / "inputContexts.xml")
        shutil.copyfile(base_map, cache / "inputUserMappings.xml")
    else:
        ctx = parse(base_ctx)
        maps = parse(base_map)
        for f in inputs:
            try:
                bindings = parse(f)
            except ET.ParseError as e:
                print(f"WARN: skipping malformed {f}: {e}")
                continue
            if bindings.tag != "bindings":
                print(f"WARN: {f} root is <{bindings.tag}>, expected <bindings>; skipping")
                continue
            merge_into(maps, bindings, MAPPING_TAGS)
            merge_into(ctx, bindings, CONTEXT_TAGS)
        write(ctx, cache / "inputContexts.xml")
        write(maps, cache / "inputUserMappings.xml")

    ini.parent.mkdir(parents=True, exist_ok=True)
    ini.write_text(INI_BODY)
    print(f"wrote {cache/'inputContexts.xml'}")
    print(f"wrote {cache/'inputUserMappings.xml'}")
    print(f"wrote {ini}")
    print("NOTE: r6/config/*.xml must stay vanilla; put mod inputs in r6/input/.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
