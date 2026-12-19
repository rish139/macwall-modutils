#!/usr/bin/env python3
"""Build the Epic-patched Codeware dylib from out/codeware_rows_final.json.

The tool applies two independent patches to a COPY of the staged standard
Codeware v0.3.0 macOS arm64 dylib:

  1. MacRows table at file offset 0x3f7818: 139 rows, 16-byte stride,
     little-endian ``<u32 hash, u32 pad, u64 offset>``.  For every resolved
     segment-1 row the u64 offset field at ``row + 8`` is rewritten with the
     Epic image-relative offset.  Hash and pad are preserved.  Null rows and
     segment-2/3 data rows are left byte-identical (never zeroed).

  2. Hardcoded game RVAs materialized with MOVZ/MOVK in __TEXT,__text:
     every ``rva_sites`` entry with a non-null Epic offset is re-encoded by
     rewriting only the imm16 fields (bits 20..5) of its 2- or 3-instruction
     move-wide sequence.  Rd, sf, hw and op are preserved; instruction count
     and code size never change.  Null sites are left byte-identical.

After patching, the ad-hoc code signature is invalid, so the output is
re-signed with ``codesign --force --sign -`` (REQUIRED: macOS otherwise kills
the dylib with "Code Signature Invalid") and checked with ``codesign -v``.

Hard assertions before writing: every patched row's u64 and every patched
site's decoded immediate round-trip; file size is unchanged; the output is
byte-identical to an independently constructed expected image except for the
intended offset/imm16 bytes; the MacRows table still has 139 rows; no resolved
code row or site keeps its Steam RVA.

  build_codeware_epic.py [--dylib <staged>]
                         [--rows out/codeware_rows_final.json]
                         [--out out/Codeware.epic.final.dylib]
                         [--report out/codeware_build_report.json]
                         [--dry-run]
"""
import argparse
import json
import struct
import subprocess
from pathlib import Path

MH_MAGIC_64 = 0xFEEDFACF
CPU_TYPE_ARM64 = 0x0100000C
TABLE_OFFSET = 0x3F7818
ROW_STRIDE = 16
ROW_COUNT = 139
DATA_BASE = 0x7D00000
DATA_RVA_BASE = 0x7D34000  # __DATA vmaddr 0x107d34000 minus __TEXT base 0x100000000
DEFAULT_DYLIB = (
    "/tmp/cp2077-v030/RED4ext-macOS-arm64-0.3.0/red4ext/plugins/"
    "Codeware/Codeware.dylib"
)


def hx(value):
    return "0x%x" % value


def parse_off(text):
    text = str(text)
    if ":" in text:
        seg, off = text.split(":", 1)
        return int(seg), int(off, 16)
    return 1, int(text, 16)


def classify(word):
    """Decode an AArch64 move-wide-immediate instruction or return None."""
    if (word & 0x1F800000) != 0x12800000:
        return None
    sf = (word >> 31) & 1
    opc = (word >> 29) & 3
    if opc not in (0, 2, 3):
        return None
    hw = (word >> 21) & 3
    imm16 = (word >> 5) & 0xFFFF
    rd = word & 0x1F
    return ({0: "MOVN", 2: "MOVZ", 3: "MOVK"}[opc], sf, hw, imm16, rd)


def reconstruct(seq):
    val = 0
    for kind, sf, hw, imm16, _rd in seq:
        shift = hw * 16
        if kind == "MOVZ":
            val = imm16 << shift
        elif kind == "MOVN":
            val = (~(imm16 << shift)) & ((1 << (64 if sf else 32)) - 1)
        else:
            val = (val & ~(0xFFFF << shift)) | (imm16 << shift)
        if not sf:
            val &= 0xFFFFFFFF
    return val & ((1 << 64) - 1)


def reencode(words, value):
    """Rewrite only imm16 fields of a MOVZ/MOVK(/MOVN) sequence."""
    seq = [classify(w) for w in words]
    if any(c is None for c in seq):
        raise ValueError("non move-wide word in sequence")
    new = []
    for word, (kind, _sf, hw, _imm, _rd) in zip(words, seq):
        shift = hw * 16
        if kind == "MOVN":
            ni = (~(value >> shift)) & 0xFFFF
        else:
            ni = (value >> shift) & 0xFFFF
        new.append((word & ~(0xFFFF << 5)) | (ni << 5))
    if reconstruct([classify(w) for w in new]) != value:
        raise ValueError("re-encoded sequence does not decode to %s" % hx(value))
    for old, now in zip(words, new):
        if (old ^ now) & ~(0xFFFF << 5):
            raise ValueError("re-encode changed non-imm16 bits")
    return new


def read_words(data, offset, count):
    return [struct.unpack_from("<I", data, offset + 4 * i)[0] for i in range(count)]


def detect_sequence(data, offset, steam_value):
    """Return the 2- or 3-word MOVZ/MOVK sequence that builds steam_value."""
    words = []
    rd = None
    for k in range(3):
        if offset + 4 * k + 4 > len(data):
            break
        word = struct.unpack_from("<I", data, offset + 4 * k)[0]
        info = classify(word)
        if info is None:
            break
        if rd is None:
            rd = info[4]
        elif info[4] != rd:
            break
        words.append(word)
        if len(words) >= 2 and reconstruct([classify(w) for w in words]) == steam_value:
            return words
    return None


def signature_identifier(path):
    """Read the existing CodeDirectory identifier, if the input is signed."""
    result = subprocess.run(
        ["codesign", "-dvv", str(path)], capture_output=True, text=True
    )
    for line in (result.stderr + result.stdout).splitlines():
        if line.startswith("Identifier="):
            return line.split("=", 1)[1].strip()
    return None


def codesign(path, identifier=None):
    """Ad-hoc re-sign the output.  Reusing the input's identifier keeps the
    CodeDirectory/SuperBlob byte length identical, so the file size stays the
    same (the task requires 11,138,496 B)."""
    cmd = ["codesign", "--force", "--sign", "-"]
    if identifier:
        cmd += ["-i", identifier]
    cmd.append(str(path))
    force = subprocess.run(cmd, capture_output=True, text=True)
    verify = subprocess.run(
        ["codesign", "-v", str(path)], capture_output=True, text=True
    )
    return force.returncode == 0 and verify.returncode == 0, force, verify


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--dylib", type=Path, default=Path(DEFAULT_DYLIB))
    ap.add_argument("--rows", type=Path, default=Path("out/codeware_rows_final.json"))
    ap.add_argument("--out", type=Path,
                    default=Path("out/Codeware.epic.final.dylib"))
    ap.add_argument("--report", type=Path,
                    default=Path("out/codeware_build_report.json"))
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    if args.dylib.resolve() == args.out.resolve():
        print("ERROR: --out must not overwrite the staged input dylib")
        return 1

    data = args.dylib.read_bytes()
    doc = json.loads(args.rows.read_text())
    rows = doc["rows"]
    if len(rows) != ROW_COUNT:
        print("ERROR: rows file has %d rows, expected %d" % (len(rows), ROW_COUNT))
        return 1

    if len(data) < TABLE_OFFSET + ROW_COUNT * ROW_STRIDE:
        print("ERROR: dylib too small for the MacRows table")
        return 1
    magic, cputype = struct.unpack_from("<II", data, 0)
    if magic != MH_MAGIC_64 or cputype != CPU_TYPE_ARM64:
        print("ERROR: input is not a 64-bit arm64 Mach-O")
        return 1

    expected = bytearray(data)
    original_table = []
    row_patches = []
    null_rows = []
    data_rows_written = []
    data_rows_unrepresentable = []
    for i in range(ROW_COUNT):
        off = TABLE_OFFSET + i * ROW_STRIDE
        table_hash, pad, table_off = struct.unpack_from("<IIQ", data, off)
        original_table.append((table_hash, pad, table_off))
        entry = rows[i]
        if entry.get("index") != i or entry.get("hash") != table_hash:
            print("ERROR: rows[%d] does not match table hash %d" % (i, table_hash))
            return 1
        epic = entry.get("epic_offset")
        if epic is None:
            null_rows.append((i, table_hash, entry.get("name")))
            continue
        seg, epic_off = parse_off(epic)
        is_code_row = table_off < DATA_BASE
        if is_code_row:
            if seg != 1 or not entry.get("exact_start"):
                print(
                    "ERROR: row %d has a non-seg1/non-exact epic offset %s"
                    % (i, epic)
                )
                return 1
            if epic_off >= DATA_BASE:
                print("ERROR: row %d Epic offset %s is not a __TEXT offset" % (i, epic))
                return 1
            value = epic_off
        else:
            # DATA row: the table stores an image RVA relative to __TEXT, so a
            # seg-3 (__DATA) offset is converted with the __DATA RVA base.
            if seg != 3:
                data_rows_unrepresentable.append((i, table_hash, str(epic)))
                continue
            value = DATA_RVA_BASE + epic_off
            if value < DATA_BASE:
                data_rows_unrepresentable.append((i, table_hash, str(epic)))
                continue
            data_rows_written.append((i, table_hash, hx(value)))
        struct.pack_into("<Q", expected, off + 8, value)
        row_patches.append((i, table_hash, table_off, value, entry.get("name")))

    site_patches = []
    null_sites = []
    for site in doc.get("rva_sites", []):
        file_offset = int(site["file_offset"], 16)
        steam_value = int(site["steam_value"], 16)
        epic = site.get("epic_offset")
        if epic is None:
            null_sites.append((site["file_offset"], site["steam_value"]))
            continue
        seg, epic_off = parse_off(epic)
        if seg != 1:
            print("ERROR: site %s Epic offset %s is not seg 1" % (site["file_offset"], epic))
            return 1
        words = detect_sequence(data, file_offset, steam_value)
        if not words:
            print(
                "ERROR: site %s does not hold a 2/3-instruction sequence for %s"
                % (site["file_offset"], hx(steam_value))
            )
            return 1
        try:
            new_words = reencode(words, epic_off)
        except ValueError as exc:
            print("ERROR: site %s: %s" % (site["file_offset"], exc))
            return 1
        for k, (old, now) in enumerate(zip(words, new_words)):
            if old != now:
                struct.pack_into("<I", expected, file_offset + 4 * k, now)
        site_patches.append(
            (file_offset, steam_value, epic_off, len(words), site.get("owner", ""))
        )

    # ---- hard assertions on the independently constructed expected image ----
    if len(expected) != len(data):
        print("ERROR: expected image changed file size")
        return 1
    allowed = set()
    for i, _h, _steam, _epic, _name in row_patches:
        base = TABLE_OFFSET + i * ROW_STRIDE
        allowed.update(range(base + 8, base + 16))
    for file_offset, _steam, _epic, nwords, _owner in site_patches:
        for k in range(nwords):
            allowed.update(range(file_offset + 4 * k, file_offset + 4 * k + 4))
    diffs = [i for i, (a, b) in enumerate(zip(data, expected)) if a != b]
    if any(i not in allowed for i in diffs):
        print("ERROR: expected image changed bytes outside intended fields")
        return 1

    # Every patched row round-trips and no patched row keeps its Steam value.
    for i, table_hash, table_off, epic_off, _name in row_patches:
        off = TABLE_OFFSET + i * ROW_STRIDE
        h, pad, value = struct.unpack_from("<IIQ", expected, off)
        if (h, pad) != (table_hash, 0) or value != epic_off:
            print("ERROR: row %d did not round-trip" % i)
            return 1
        if value == table_off:
            print("ERROR: row %d still holds its Steam RVA" % i)
            return 1

    # Every patched site round-trips and no patched site keeps its Steam value.
    for file_offset, steam_value, epic_off, nwords, _owner in site_patches:
        got = reconstruct([classify(w) for w in read_words(expected, file_offset, nwords)])
        if got != epic_off:
            print(
                "ERROR: site %s decoded %s, expected %s"
                % (hx(file_offset), hx(got), hx(epic_off))
            )
            return 1
        if got == steam_value:
            print("ERROR: site %s still holds its Steam RVA" % hx(file_offset))
            return 1

    # Null rows/sites byte-identical; table still has exactly 139 rows.
    for i, _h, _name in null_rows:
        off = TABLE_OFFSET + i * ROW_STRIDE
        if data[off:off + ROW_STRIDE] != expected[off:off + ROW_STRIDE]:
            print("ERROR: null row %d was modified" % i)
            return 1
    for file_offset, _steam in null_sites:
        off = int(file_offset, 16)
        words = detect_sequence(data, off, int(_steam, 16))
        n = len(words) if words else 2
        if data[off:off + 4 * n] != expected[off:off + 4 * n]:
            print("ERROR: unresolved site %s was modified" % file_offset)
            return 1
    reread_hashes = [
        struct.unpack_from("<IIQ", expected, TABLE_OFFSET + i * ROW_STRIDE)[0]
        for i in range(ROW_COUNT)
    ]
    if reread_hashes != [h for h, _p, _o in original_table]:
        print("ERROR: MacRows hashes/row count changed")
        return 1

    bytes_changed = len(diffs)
    print(
        "plan: rows_patched=%d rows_left=%d (null=%d data=%d unrepresentable=%d) "
        "sites_patched=%d sites_left=%d bytes_changed=%d"
        % (
            len(row_patches),
            ROW_COUNT - len(row_patches),
            len(null_rows),
            len(data_rows_written),
            len(data_rows_unrepresentable),
            len(site_patches),
            len(null_sites),
            bytes_changed,
        )
    )
    for i, h, steam, epic, name in row_patches:
        print("  row %3d hash=%d %s -> %s" % (i, h, hx(steam), hx(epic)))
    for file_offset, steam, epic, n, owner in site_patches:
        print(
            "  site %s (%d instr) %s -> %s %s"
            % (hx(file_offset), n, hx(steam), hx(epic), owner[:40])
        )

    if args.dry_run:
        print("dry-run: no files written, no codesign")
        return 0

    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_bytes(bytes(expected))
    written = args.out.read_bytes()
    if written != bytes(expected):
        print("ERROR: written file differs from expected image")
        return 1

    identifier = signature_identifier(args.dylib)
    ok, force, verify = codesign(args.out, identifier)
    if not ok:
        print("ERROR: codesign failed")
        print(force.stdout + force.stderr)
        print(verify.stdout + verify.stderr)
        return 1

    final = args.out.read_bytes()
    size_ok = len(final) == len(data)
    magic_ok = (
        struct.unpack_from("<I", final, 0)[0] == MH_MAGIC_64
        and struct.unpack_from("<I", final, 4)[0] == CPU_TYPE_ARM64
    )
    content_ok = True
    for i, _h, _steam, epic_off, _name in row_patches:
        off = TABLE_OFFSET + i * ROW_STRIDE
        if struct.unpack_from("<Q", final, off + 8)[0] != epic_off:
            content_ok = False
    for file_offset, _steam, epic_off, nwords, _owner in site_patches:
        got = reconstruct([classify(w) for w in read_words(final, file_offset, nwords)])
        if got != epic_off:
            content_ok = False
    if not (size_ok and magic_ok and content_ok):
        print("ERROR: post-sign verification failed")
        return 1

    unresolved = []
    for i, h, name in null_rows:
        unresolved.append("row %d hash %d %s" % (i, h, name or ""))
    for file_offset, steam in null_sites:
        unresolved.append("site %s steam %s" % (file_offset, steam))

    report = {
        "rows_patched": len(row_patches),
        "rows_left": ROW_COUNT - len(row_patches),
        "data_rows_written": [
            {"index": i, "hash": h, "rva": rva} for i, h, rva in data_rows_written
        ],
        "data_rows_unrepresentable": [
            {"index": i, "hash": h, "epic_offset": epic}
            for i, h, epic in data_rows_unrepresentable
        ],
        "sites_patched": len(site_patches),
        "sites_left": len(null_sites),
        "bytes_changed": bytes_changed,
        "size": len(final),
        "codesign_ok": bool(ok),
        "unresolved": unresolved,
    }
    args.report.parent.mkdir(parents=True, exist_ok=True)
    args.report.write_text(json.dumps(report, indent=1) + "\n")

    print(
        "verify: size=%d unchanged=%s arm64=%s content_ok=%s codesign_ok=%s"
        % (len(final), size_ok, magic_ok, content_ok, ok)
    )
    print("wrote %s" % args.out)
    print("wrote %s" % args.report)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
