#!/usr/bin/env python3
"""Patch hardcoded Steam-2.5 game RVAs in a Codeware macOS arm64 dylib.

The v1 MacRows patch (``patch_codeware_macrows.py``) rewrote the 139-row
hash->RVA table.  Codeware's ``Mac::`` install hooks additionally materialize a
few private game RVAs directly in code with 64-bit MOVZ/MOVK (and MOVZ/MOVK/
MOVK) sequences, then compute ``MacGameBase() + rva``.  Those steam offsets are
wrong on the Epic binary; the boot-failing example is the MOVZ/MOVK pair at file
offset 0x1f2ee0 (0x1691aec, Red::MacInstallGameInstanceHook).

This tool re-derives every move-wide-immediate sequence in __TEXT,__text (and
__TEXT,__const) with stdlib ``struct``, reconstructing 64-bit immediates per
register and detecting ADRP+ADD pairs.  It reads the analysis plan
``out/codeware_hardcoded_rvas.json`` (produced by the task-1/2/3 analysis), and
for each found site with a high/medium Epic offset re-encodes that offset into
the SAME MOVZ/MOVK instruction words, replacing ONLY the imm16 fields (bits
20..5).  Destination register, 64/32-bit variant, hw and op fields are
preserved; instruction length and code size never change.  It writes a COPY to
--out, re-reads it and verifies the new immediates decode to the intended Epic
offsets, and confirms the v1 MacRows table is byte-identical (regression).

  patch_codeware_rvas.py [--dylib out/Codeware.epic.dylib]
                         [--out out/Codeware.epic2.dylib]
                         [--plan out/codeware_hardcoded_rvas.json] [--dry-run]
"""
import argparse
import json
import shutil
import struct
from pathlib import Path

MH_MAGIC_64 = 0xFEEDFACF
LC_SEGMENT_64 = 0x19
SECTION_CMD = 80
TABLE_HINT = 0x3F7818
TABLE_ROWS = 139
ROW_STRIDE = 16
PATCHABLE = {"high", "medium"}


def hx(value):
    return "0x%x" % value


def macho_sections(data):
    if struct.unpack_from("<I", data, 0)[0] != MH_MAGIC_64:
        return []
    ncmds = struct.unpack_from("<I", data, 16)[0]
    sections = []
    off = 32
    for _ in range(ncmds):
        cmd, cmdsize = struct.unpack_from("<II", data, off)
        if cmd == LC_SEGMENT_64:
            segname = data[off + 8:off + 24].split(b"\0", 1)[0].decode()
            nsects = struct.unpack_from("<I", data, off + 64)[0]
            so = off + 72
            for _ in range(nsects):
                sectname = data[so:so + 16].split(b"\0", 1)[0].decode()
                size = struct.unpack_from("<Q", data, so + 40)[0]
                fileoff = struct.unpack_from("<I", data, so + 48)[0]
                sections.append((segname, sectname, fileoff, size))
                so += SECTION_CMD
        off += cmdsize
    return sections


def classify(word):
    if (word & 0x1F800000) == 0x12800000:
        sf = (word >> 31) & 1
        opc = (word >> 29) & 3
        hw = (word >> 21) & 3
        imm16 = (word >> 5) & 0xFFFF
        rd = word & 0x1F
        kind = {0: "MOVN", 2: "MOVZ", 3: "MOVK"}.get(opc)
        if kind:
            return (kind, sf, hw, imm16, rd)
    return None


def reconstruct(seq):
    val = 0
    for kind, sf, hw, imm16, rd in seq:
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


def decode_sites(data, off, size):
    end = off + size
    words = [struct.unpack_from("<I", data, o)[0] for o in range(off, end - 3, 4)]
    n = len(words)
    runs = []
    cur = None
    for i, w in enumerate(words):
        c = classify(w)
        if c:
            if cur and cur["rd"] == c[4]:
                cur["seq"].append((i, c))
            else:
                if cur:
                    runs.append(cur)
                cur = {"rd": c[4], "seq": [(i, c)]}
        else:
            if cur:
                runs.append(cur)
                cur = None
    if cur:
        runs.append(cur)
    sites = []
    for r in runs:
        seq = [c for _, c in r["seq"]]
        first_i = r["seq"][0][0]
        fileoff = off + first_i * 4
        raw = [words[i] for i, c in r["seq"]]
        sites.append({"off": fileoff, "rd": r["rd"], "n": len(seq),
                      "words": raw, "value": reconstruct(seq),
                      "is64": all(c[1] == 1 for c in seq)})
    adrp_add = 0
    for i in range(n - 1):
        w0, w1 = words[i], words[i + 1]
        if (w0 & 0x9F000000) == 0x90000000 and (w1 & 0x7F800000) == 0x11000000:
            if (w0 & 0x1F) == ((w1 >> 5) & 0x1F):
                adrp_add += 1
    return sites, adrp_add, len(words)


def reencode(words, value):
    seq = [classify(w) for w in words]
    if any(c is None for c in seq):
        raise ValueError("non move-wide word in sequence")
    new = []
    for w, c in zip(words, seq):
        kind, sf, hw, imm16, rd = c
        shift = hw * 16
        if kind == "MOVN":
            ni = (~(value >> shift)) & 0xFFFF
        else:
            ni = (value >> shift) & 0xFFFF
        new.append((w & ~(0xFFFF << 5)) | (ni << 5))
    if reconstruct([classify(w) for w in new]) != value:
        raise ValueError("re-encoded sequence does not decode to 0x%x" % value)
    for old, now in zip(words, new):
        if (old ^ now) & ~(0xFFFF << 5):
            raise ValueError("re-encode changed non-imm16 bits")
    return new


def read_words(data, off, n):
    return [struct.unpack_from("<I", data, off + 4 * i)[0] for i in range(n)]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dylib", type=Path, default=Path("out/Codeware.epic.dylib"))
    ap.add_argument("--out", type=Path, default=Path("out/Codeware.epic2.dylib"))
    ap.add_argument("--plan", type=Path, default=Path("out/codeware_hardcoded_rvas.json"))
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()

    data = a.dylib.read_bytes()
    plan = json.loads(a.plan.read_text())
    sections = macho_sections(data)
    text = [s for s in sections if s[:2] == ("__TEXT", "__text")]
    const = [s for s in sections if s[:2] == ("__TEXT", "__const")]
    if not text:
        print("ERROR: __TEXT,__text not found")
        return 1
    text_off, text_size = text[0][2], text[0][3]

    derived, adrp_add, nwords = decode_sites(data, text_off, text_size)
    by_off = {s["off"]: s for s in derived}
    const_stats = decode_sites(data, const[0][2], const[0][3]) if const else (None, 0, 0)

    writes = []
    plan_rows = []
    for e in plan["found"]:
        off = int(e["file_offset"], 16)
        want_words = [int(w, 16) for w in e["words"]]
        want_value = int(e["value"], 16)
        site = by_off.get(off)
        if site is None:
            print("ERROR: plan site %s not re-derived from dylib" % e["file_offset"])
            return 1
        actual = read_words(data, off, len(want_words))
        if actual != want_words or reconstruct([classify(w) for w in actual]) != want_value:
            print("ERROR: plan site %s words/value mismatch on re-derive" % e["file_offset"])
            return 1
        epic = e.get("epic_offset")
        patch = e["confidence"] in PATCHABLE and epic is not None
        if patch:
            epic = int(epic, 16)
            new_words = reencode(actual, epic)
            for i, (old, now) in enumerate(zip(actual, new_words)):
                if old != now:
                    writes.append((off + 4 * i, now))
            plan_rows.append((e["file_offset"], e["value"], hx(epic),
                              e["confidence"], len(want_words), len(new_words)))
        else:
            plan_rows.append((e["file_offset"], e["value"], epic,
                              e["confidence"], len(want_words), 0))

    changed_words = sum(1 for _, _, _, _, _, nw in plan_rows for _ in range(nw))
    changed_bytes = len(writes) * 4

    print("re-derived __TEXT,__text: %d words, %d move-wide runs, %d ADRP+ADD pairs" %
          (nwords, len(derived), adrp_add))
    print("re-derived __TEXT,__const: %d ADRP+ADD pairs" % const_stats[1])
    print("plan sites=%d  patchable=%d  instructions_to_patch=%d  imm16_word_writes=%d" %
          (len(plan["found"]), len([r for r in plan_rows if r[5]]),
           sum(r[4] for r in plan_rows if r[5]), len(writes)))
    for off, val, epic, conf, ni, nw in plan_rows:
        print("  %s rva=%s -> epic=%s conf=%s instrs=%d %s" %
              (off, val, epic, conf, ni, "PATCH" if nw else "skip"))

    if a.dry_run:
        print("dry-run: %d imm16 word writes (%d instruction words); no files written" %
              (len(writes), changed_words))
        return 0

    a.out.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(a.dylib, a.out)
    with a.out.open("r+b") as fh:
        for off, word in writes:
            fh.seek(off)
            fh.write(struct.pack("<I", word))
    out = a.out.read_bytes()

    ok = True
    if len(out) != len(data):
        ok = False
    diffs = [i for i, (x, y) in enumerate(zip(data, out)) if x != y]
    allowed = set()
    for off, _ in writes:
        for k in range(4):
            allowed.add(off + k)
    if any(i not in allowed for i in diffs):
        ok = False
    reread_ok = True
    for e in plan["found"]:
        if e["confidence"] in PATCHABLE and e.get("epic_offset") is not None:
            off = int(e["file_offset"], 16)
            n = len(e["words"])
            got = reconstruct([classify(w) for w in read_words(out, off, n)])
            if got != int(e["epic_offset"], 16):
                reread_ok = False
    unpatched_ok = True
    for e in plan["found"]:
        if not (e["confidence"] in PATCHABLE and e.get("epic_offset") is not None):
            off = int(e["file_offset"], 16)
            n = len(e["words"])
            if read_words(out, off, n) != read_words(data, off, n):
                unpatched_ok = False
    macrows_ok = True
    if const:
        cs, csz = const[0][2], const[0][3]
        if data[cs:cs + csz] != out[cs:cs + csz]:
            macrows_ok = False
    table_ok = data[TABLE_HINT:TABLE_HINT + TABLE_ROWS * ROW_STRIDE] == \
        out[TABLE_HINT:TABLE_HINT + TABLE_ROWS * ROW_STRIDE]
    valid = ok and reread_ok and unpatched_ok and macrows_ok and table_ok

    print("verify: same_size=%s diff_words=%d diff_bytes=%d diffs_in_imm16_words=%s" %
          (len(out) == len(data), len(writes), len(diffs), ok))
    print("verify: reread_epic_offsets_ok=%s unpatched_sites_unchanged=%s "
          "const_regression_ok=%s macrows_table_unchanged=%s" %
          (reread_ok, unpatched_ok, macrows_ok, table_ok))
    print("valid=%s wrote %s (%d bytes)" % (valid, a.out, len(out)))
    return 0 if valid else 1


if __name__ == "__main__":
    raise SystemExit(main())
