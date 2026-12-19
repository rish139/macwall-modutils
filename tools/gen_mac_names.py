#!/usr/bin/env python3
"""Generate Codeware's Data/MacNames.txt from the installed mod archives.

On macOS the game does not put CName strings that come from resource files into the name pool, so
CName::ToString() returns no text for them. Codeware's "Item:Controller" spawn syntax needs that text
to split off the controller class; for names baked into widget libraries (Virtual Atelier's grid
templates, e.g. "AtelierStoreItem:VirtualAtelier.UI.AtelierStoresListItemController") the split never
happened and the grids stayed empty. The Mac Codeware build registers every name listed in
<game>/red4ext/plugins/Codeware/Data/MacNames.txt with the name pool before the first spawn
(WidgetSpawningService.cpp, EnsureMacNames).

This tool unpacks each .archive (RDAR container, Oodle Kraken segments) and collects every string of
the form  Item:Qualified.Class  whose class is declared by an installed script. Decompression needs a Kraken library
exporting Kraken_Decompress, e.g. the libkraken.dylib that ships inside NightCity Console.app.

  tools/gen_mac_names.py --kraken /path/libkraken.dylib [--game DIR] [--out FILE] [ARCHIVE ...]

With no archives given it scans <game>/archive/Mac/mod/*.archive. Default output:
porting/codeware/MacNames.txt (install it as <game>/red4ext/plugins/Codeware/Data/MacNames.txt).
"""
from __future__ import annotations

import argparse
import ctypes
import os
import re
import struct
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_GAME = (os.environ.get("GAME") or os.environ.get("CP2077_GAME")
                or "/Users/Shared/Epic Games/Cyberpunk2077")
GAME = Path(DEFAULT_GAME)
DEFAULT_KRAKEN = Path("/Applications/NightCity Console.app/Contents/Resources/nctool/libkraken.dylib")
DEFAULT_EXTRA_NAMES = ROOT / "porting/codeware/MacExtraNames.txt"

# Type-reference prefixes that also look like "a:b" inside CR2W buffers; never spawn names.
TYPE_PREFIXES = {"array", "handle", "whandle", "wref", "rRef", "raRef", "script_ref", "curveData",
                 "multiChannelCurve", "static"}
NAME_RE = re.compile(r"[A-Za-z0-9_]+:[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*")


def load_kraken(path: Path):
    lib = ctypes.CDLL(str(path))
    fn = lib.Kraken_Decompress
    fn.argtypes = [ctypes.c_char_p, ctypes.c_size_t, ctypes.c_char_p, ctypes.c_size_t]
    fn.restype = ctypes.c_int
    return fn


def archive_buffers(path: Path, decompress):
    data = path.read_bytes()
    if data[:4] != b"RDAR":
        raise ValueError(f"{path}: not an RDAR archive")
    _ver, index_pos, _index_size = struct.unpack_from("<IQI", data, 4)
    o = index_pos
    _ft_off, _ft_size, _crc, n_files, n_segs, _n_deps = struct.unpack_from("<IIQIII", data, o)
    o += 28
    files = []
    for _ in range(n_files):
        h, _ts, _ninl, s0, s1, _d0, _d1 = struct.unpack_from("<QQIIIII", data, o)
        o += 56
        files.append((h, s0, s1))
    segs = []
    for _ in range(n_segs):
        segs.append(struct.unpack_from("<QII", data, o))
        o += 16

    def segment(i: int) -> bytes:
        off, zsize, size = segs[i]
        raw = data[off:off + zsize]
        if zsize == size:
            return raw
        if raw[:4] != b"KARK":
            raise ValueError(f"{path}: segment {i} is neither stored nor KARK")
        usize = struct.unpack_from("<I", raw, 4)[0]
        out = ctypes.create_string_buffer(usize + 64)
        n = decompress(raw[8:], len(raw) - 8, out, usize)
        if n != usize:
            raise ValueError(f"{path}: segment {i} decompressed to {n}, expected {usize}")
        return out.raw[:usize]

    for h, s0, s1 in files:
        yield h, b"".join(segment(i) for i in range(s0, s1))


def script_classes(scripts: Path) -> set[str]:
    """Unqualified names of every class declared in the installed redscript sources."""
    decl = re.compile(r"\bclass\s+([A-Za-z_][A-Za-z0-9_]*)")
    classes = set()
    for reds in scripts.rglob("*.reds"):
        try:
            classes.update(decl.findall(reds.read_text(errors="replace")))
        except OSError:
            continue
    return classes


def read_extra_names(path: Path) -> list[str]:
    """Names from the tracked extra-names file (# comments/blank lines ignored, first order kept)."""
    names: list[str] = []
    seen: set[str] = set()
    for raw in path.read_text(encoding="utf-8").splitlines():
        name = raw.strip()
        if not name or name.startswith("#"):
            continue
        if any(ch.isspace() for ch in name):
            raise ValueError(f"{path}: invalid CName {name!r}")
        if name not in seen:
            seen.add(name)
            names.append(name)
    return names


def names_in(buf: bytes, classes: set[str]) -> set[str]:
    found = set()
    for m in re.finditer(rb"[\x20-\x7e]{3,}", buf):
        text = m.group().decode()
        if not NAME_RE.fullmatch(text):
            continue
        item, _, ctrl = text.partition(":")
        if item in TYPE_PREFIXES:
            continue
        # The controller part must name a class some installed script declares: drops the random "a:b.c"
        # byte runs that texture / mesh buffers produce.
        if "." not in ctrl or ctrl.rsplit(".", 1)[-1] not in classes:
            continue
        found.add(text)
    return found


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--kraken", type=Path, default=DEFAULT_KRAKEN)
    ap.add_argument("--game", type=Path, default=GAME)
    ap.add_argument("--out", type=Path, default=ROOT / "porting/codeware/MacNames.txt")
    ap.add_argument("--extra-names", type=Path, default=DEFAULT_EXTRA_NAMES,
                    help="tracked extra CName file appended to the generated list")
    ap.add_argument("archives", nargs="*", type=Path)
    args = ap.parse_args()

    if not args.kraken.is_file():
        print(f"gen_mac_names: Kraken library not found: {args.kraken}", file=sys.stderr)
        return 2
    if not args.extra_names.is_file():
        print(f"gen_mac_names: extra names file not found: {args.extra_names}", file=sys.stderr)
        return 2
    extra_names = read_extra_names(args.extra_names)
    decompress = load_kraken(args.kraken)
    classes = script_classes(args.game / "r6/scripts")
    archives = args.archives or sorted((args.game / "archive/Mac/mod").glob("*.archive"))

    by_archive: dict[str, set[str]] = {}
    failures = 0
    for arc in archives:
        try:
            names = set()
            for _h, buf in archive_buffers(arc, decompress):
                names |= names_in(buf, classes)
        except Exception as exc:  # report and continue: one odd archive must not block the rest
            print(f"gen_mac_names: skipped {arc.name}: {exc}", file=sys.stderr)
            failures += 1
            continue
        if names:
            by_archive[arc.name] = names

    lines = ["# Codeware (macOS): resource-baked CNames registered with the name pool before resources load / first spawn.",
             "# Generated by tools/gen_mac_names.py; install as red4ext/plugins/Codeware/Data/MacNames.txt."]
    seen = set()
    for arc in sorted(by_archive):
        lines.append(f"# {arc}")
        for name in sorted(by_archive[arc]):
            for entry in (name, name.split(":", 1)[1]):
                if entry not in seen:
                    seen.add(entry)
                    lines.append(entry)
    if extra_names:
        try:
            extra_label = args.extra_names.resolve().relative_to(ROOT).as_posix()
        except ValueError:
            extra_label = args.extra_names.name
        lines.append(f"# extra names: {extra_label} ({len(extra_names)} name(s))")
        for name in extra_names:
            if name not in seen:
                seen.add(name)
                lines.append(name)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text("\n".join(lines) + "\n")
    print(f"gen_mac_names: {len(archives)} archive(s), {len(by_archive)} with names, "
          f"{len(extra_names)} extra, {len(seen)} name(s), {failures} skipped -> {args.out}")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
