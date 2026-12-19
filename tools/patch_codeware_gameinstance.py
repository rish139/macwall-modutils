#!/usr/bin/env python3
"""Patch the hardcoded MacInstallGameInstanceHook RVA in a Codeware dylib.

  patch_codeware_gameinstance.py [--in out/Codeware.epic2.dylib]
                                 [--out out/Codeware.epic3.dylib]
                                 [--rva 0x4022ee0] [--dry-run]

The standard v0.3.0 Codeware builds the Steam 2.5 RVA 0x1691aec into x8 with a
64-bit MOVZ/MOVK pair at file offset 0x1f2ee0 (Red::MacInstallGameInstanceHook).
On Epic the equivalent address is derived from the verified GetScriptGameInstance
pair (Steam 0x16a5ba8 -> Epic 0x4036f9c, delta +0x29913f4). Only the imm16 fields
are rewritten; the destination register, sf/hw bits and opcode are preserved.
"""
import argparse
import shutil
import struct
from pathlib import Path

SITE = 0x1F2EE0
ORIGINAL = (0xD2835D88, 0xF2A02D28)


def encode(words, value):
    lo = value & 0xFFFF
    hi = (value >> 16) & 0xFFFF
    a = (words[0] & ~0x001FFFE0) | ((lo << 5) & 0x001FFFE0)
    b = (words[1] & ~0x001FFFE0) | ((hi << 5) & 0x001FFFE0)
    return a, b


def decode(words):
    lo = (words[0] >> 5) & 0xFFFF
    hi = (words[1] >> 5) & 0xFFFF
    return lo | (hi << 16)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--in", dest="src", type=Path, default=Path("out/Codeware.epic2.dylib"))
    ap.add_argument("--out", dest="dst", type=Path, default=Path("out/Codeware.epic3.dylib"))
    ap.add_argument("--rva", type=lambda x: int(x, 0), default=0x4022EE0)
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()

    data = bytearray(a.src.read_bytes())
    words = struct.unpack_from("<II", data, SITE)
    if words != ORIGINAL:
        print(f"FAIL: expected {tuple(hex(w) for w in ORIGINAL)} at {SITE:#x}, got {tuple(hex(w) for w in words)}")
        return 1
    new = encode(words, a.rva)
    print(f"site {SITE:#x}: {tuple(hex(w) for w in words)} ({decode(words):#x}) -> {tuple(hex(w) for w in new)} ({decode(new):#x})")
    if a.dry_run:
        print("dry-run: not written")
        return 0
    struct.pack_into("<II", data, SITE, *new)
    a.dst.write_bytes(data)
    check = struct.unpack_from("<II", a.dst.read_bytes(), SITE)
    print(f"wrote {a.dst} ({len(data)} bytes); verify {decode(check):#x}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
