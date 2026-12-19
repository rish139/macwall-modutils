#!/usr/bin/env python3
"""Self-contained binary index for the Epic 2.5 Cyberpunk 2077 arm64 Mach-O.

  image_index.py build [--binary PATH] [--out out/epic25_index.sqlite]
  image_index.py info
  image_index.py strings "needle" ["needle2" ...]
  image_index.py callers 1:0xOFFSET [1:0xOFFSET ...]
  image_index.py callees 1:0xOFFSET
  image_index.py funcstart 1:0xOFFSET
  image_index.py findbytes HEXBYTES
  image_index.py anchors

SQLite stores absolute vmaddrs. Every printed offset uses the project convention
`seg:0xOFF`: seg 1 = __TEXT (base 0x100000000), 2 = __DATA_CONST, 3 = __DATA,
with OFF added to that segment's vmaddr. A "code anchor" is valid only when its
address is an exact LC_FUNCTION_STARTS entry, so findbytes/anchors/funcstart all
report exactness against that set. Function starts are ULEB128 deltas from the
__TEXT vmaddr; BL/B and ADRP+ADD/ADRP+LDR decoding mirrors tools/armxref.py and
tools/callgraph.py. The __TEXT 32-bit word array and the function starts are
cached in out/image_index.msgpack; queries mmap the binary for a zero-copy numpy
view so no 164 MB re-read/parse is needed on repeat runs.
"""
import argparse
import json
import mmap
import os
import re
import sqlite3
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import msgpack
import numpy as np

try:
    import capstone as _capstone
except ImportError:
    _capstone = None

U = np.uint32
DEFAULT_GAME = (os.environ.get("GAME") or os.environ.get("CP2077_GAME")
                or "/Users/Shared/Epic Games/Cyberpunk2077")
DEFAULT_BINARY = os.path.join(DEFAULT_GAME, "Cyberpunk2077.app", "Contents", "MacOS", "Cyberpunk2077")
DEFAULT_DB = "out/epic25_index.sqlite"
DEFAULT_CACHE = "out/image_index.msgpack"
DEFAULT_ANCHORS = "data/anchors.json"
SEG_NAMES = {1: "__TEXT", 2: "__DATA_CONST", 3: "__DATA"}


def macho_info(path):
    out = subprocess.run(["otool", "-l", path], capture_output=True, text=True).stdout
    lines = out.splitlines()
    segs = []
    uuid = None
    fs = None
    cur = None
    inside = False
    for i, line in enumerate(lines):
        s = line.strip()
        if s == "cmd LC_SEGMENT_64":
            inside = True
            cur = {}
            continue
        if inside:
            if s.startswith("segname "):
                cur["name"] = s.split()[1]
            elif s.startswith("vmaddr "):
                cur["vmaddr"] = int(s.split()[1], 16)
            elif s.startswith("vmsize "):
                cur["vmsize"] = int(s.split()[1], 16)
            elif s.startswith("fileoff "):
                cur["fileoff"] = int(s.split()[1], 10)
            elif s.startswith("filesize "):
                cur["filesize"] = int(s.split()[1], 10)
                if "name" in cur:
                    segs.append(cur)
                inside = False
                cur = None
                continue
        if s == "cmd LC_UUID":
            for j in range(i, i + 4):
                if lines[j].strip().startswith("uuid "):
                    uuid = lines[j].strip().split()[1]
        if s == "cmd LC_FUNCTION_STARTS":
            d = sz = None
            for j in range(i, i + 6):
                if "dataoff" in lines[j]:
                    d = int(lines[j].split()[1], 10)
                if "datasize" in lines[j]:
                    sz = int(lines[j].split()[1], 10)
            fs = (d, sz)
    return segs, uuid, fs


def decode_starts(mm, dataoff, size, base):
    buf = mm[dataoff:dataoff + size]
    addr = base
    i = 0
    n = len(buf)
    res = []
    while i < n:
        v = 0
        sh = 0
        while True:
            b = buf[i]
            i += 1
            v |= (b & 0x7F) << sh
            sh += 7
            if not (b & 0x80):
                break
        if v == 0:
            break
        addr += v
        res.append(addr)
    return res


def cmd_build(a):
    t0 = time.time()
    if not os.path.exists(a.binary):
        sys.exit(f"binary not found: {a.binary}")
    fsize = os.path.getsize(a.binary)
    segs, uuid, fs = macho_info(a.binary)
    if fs is None or fs[0] is None:
        sys.exit("LC_FUNCTION_STARTS not found")
    seg_by_name = {s["name"]: s for s in segs}
    text = seg_by_name["__TEXT"]
    vm, fo, fsz, vmsz = text["vmaddr"], text["fileoff"], text["filesize"], text["vmsize"]

    f = open(a.binary, "rb")
    mm = mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ)
    nwords = fsz // 4
    words = np.frombuffer(mm, dtype="<u4", count=nwords, offset=fo)
    tb = np.frombuffer(mm, dtype=np.uint8, count=fsz, offset=fo)
    starts = sorted(decode_starts(mm, fs[0], fs[1], vm))
    end = vm + vmsz

    Path(a.out).parent.mkdir(parents=True, exist_ok=True)
    if os.path.exists(a.out):
        os.remove(a.out)
    con = sqlite3.connect(a.out)
    con.execute("PRAGMA journal_mode=OFF")
    con.execute("PRAGMA synchronous=OFF")
    cur = con.cursor()
    cur.execute("CREATE TABLE segments(name TEXT, vmaddr INTEGER, vmsize INTEGER, fileoff INTEGER, filesize INTEGER)")
    cur.execute("CREATE TABLE functions(start INTEGER, size INTEGER, prologue_hex TEXT)")
    cur.execute("CREATE TABLE strings(text TEXT, addr INTEGER)")
    cur.execute("CREATE TABLE symbols(name TEXT, addr INTEGER)")
    cur.execute("CREATE TABLE anchors(hash TEXT, seg INTEGER, offset INTEGER)")
    cur.execute("CREATE TABLE meta(key TEXT, value TEXT)")

    cur.executemany("INSERT INTO segments VALUES (?,?,?,?,?)",
                    [(s["name"], s["vmaddr"], s["vmsize"], s["fileoff"], s["filesize"]) for s in segs])

    def func_rows():
        for i, st in enumerate(starts):
            nxt = starts[i + 1] if i + 1 < len(starts) else end
            size = nxt - st
            foff = st - vm + fo
            n = min(32, size)
            yield (st, size, bytes(mm[foff:foff + n]).hex())

    cur.executemany("INSERT INTO functions VALUES (?,?,?)", func_rows())

    p = (tb >= 0x20) & (tb <= 0x7E)
    run_start = p & ~np.concatenate(([False], p[:-1]))
    run_last = p & ~np.concatenate((p[1:], [False]))
    sv = np.nonzero(run_start)[0]
    ev = np.nonzero(run_last)[0] + 1
    keep = (ev - sv >= 4) & (ev < fsz)
    sv, ev = sv[keep], ev[keep]
    term = tb[ev] == 0
    sv, ev = sv[term], ev[term]

    def str_rows():
        for s, e in zip(sv, ev):
            yield (bytes(tb[s:e]).decode("ascii", "replace"), int(vm + s))

    cur.executemany("INSERT INTO strings VALUES (?,?)", str_rows())
    nstrings = int(len(sv))

    nsyms = 0
    sym_note = "empty"
    try:
        r = subprocess.run(["nm", "-m", a.binary], capture_output=True, text=True)
        if r.returncode == 0 and r.stdout:
            syms = [(l.split()[-1], int(l.split()[0], 16))
                    for l in r.stdout.splitlines() if re.match(r"^[0-9a-fA-F]{16}\b", l)]
            if syms:
                cur.executemany("INSERT INTO symbols VALUES (?,?)", syms)
                nsyms = len(syms)
                sym_note = f"nm -m: {nsyms} defined symbols"
    except Exception as e:
        sym_note = f"empty: nm -m failed ({e})"

    anchors = json.loads(Path(a.anchors).read_text())
    cur.executemany("INSERT INTO anchors VALUES (?,?,?)",
                    [(h, int(v.split(":")[0]), int(v.split(":")[1], 16)) for h, v in anchors.items()])

    metas = [
        ("uuid", uuid or ""),
        ("binary", a.binary),
        ("size", str(fsize)),
        ("build_time", datetime.now(timezone.utc).isoformat()),
        ("function_count", str(len(starts))),
        ("string_count", str(nstrings)),
        ("symbol_count", str(nsyms)),
        ("anchor_count", str(len(anchors))),
        ("text_vmaddr", hex(vm)),
        ("text_vmsize", hex(vmsz)),
        ("text_fileoff", str(fo)),
        ("text_filesize", str(fsz)),
        ("symbols_note", sym_note),
        ("capstone", _capstone.__version__ if _capstone else "unavailable"),
    ]
    cur.executemany("INSERT INTO meta VALUES (?,?)", metas)
    cur.execute("CREATE INDEX functions_start ON functions(start)")
    con.commit()

    hdr = {
        "uuid": uuid,
        "binary_size": fsize,
        "segments": segs,
        "starts": starts,
        "text": {"vmaddr": vm, "vmsize": vmsz, "fileoff": fo, "filesize": fsz, "nwords": nwords},
    }
    Path(a.cache).parent.mkdir(parents=True, exist_ok=True)
    with open(a.cache, "wb") as cf:
        cf.write(msgpack.packb(hdr, use_bin_type=True))
        cf.write(msgpack.packb(words.tobytes(), use_bin_type=True))

    db_size = os.path.getsize(a.out)
    cache_size = os.path.getsize(a.cache)
    con.close()
    del words, tb
    mm.close()
    f.close()
    print(f"build {a.out}: segments={len(segs)} functions={len(starts)} "
          f"strings={nstrings} symbols={nsyms} anchors={len(anchors)} uuid={uuid}")
    print(f"cache {a.cache} ({cache_size/1e6:.1f} MB)  db {a.out} ({db_size/1e6:.1f} MB)  "
          f"{time.time()-t0:.1f}s")


class Index:
    def __init__(self, db, cache, binary):
        self.db = db
        self.cache = cache
        self.binary = binary
        if not os.path.exists(db):
            sys.exit(f"index not found: {db} (run build first)")
        self.con = sqlite3.connect(db)
        self._load()

    def _cache_header(self):
        if not os.path.exists(self.cache):
            return None
        try:
            with open(self.cache, "rb") as cf:
                return msgpack.Unpacker(cf, raw=False, read_size=65536).unpack()
        except Exception:
            return None

    def _load(self):
        self.meta = dict(self.con.execute("SELECT key,value FROM meta"))
        db_segs = [dict(zip(("name", "vmaddr", "vmsize", "fileoff", "filesize"), r))
                   for r in self.con.execute("SELECT name,vmaddr,vmsize,fileoff,filesize FROM segments")]
        hdr = self._cache_header()
        if hdr and hdr.get("uuid") == self.meta.get("uuid"):
            self.segments = hdr["segments"]
            self.starts = np.asarray(hdr["starts"], dtype=np.int64)
            self.text = hdr["text"]
            self.cache_src = "msgpack"
        else:
            self.segments = db_segs
            self.starts = np.asarray(
                [r[0] for r in self.con.execute("SELECT start FROM functions ORDER BY start")],
                dtype=np.int64)
            t = {s["name"]: s for s in db_segs}["__TEXT"]
            self.text = {"vmaddr": t["vmaddr"], "vmsize": t["vmsize"],
                         "fileoff": t["fileoff"], "filesize": t["filesize"],
                         "nwords": t["filesize"] // 4}
            self.cache_src = "sqlite"
        self.nwords = self.text["nwords"]
        self.vm = self.text["vmaddr"]
        self.segbase = {n: self._segvm(name) for n, name in SEG_NAMES.items()}
        self.mm = None
        self.words = self.tb = self.fb = None

    def _map(self):
        if self.mm is None:
            if not os.path.exists(self.binary):
                sys.exit(f"binary not found: {self.binary}")
            self._f = open(self.binary, "rb")
            self.mm = mmap.mmap(self._f.fileno(), 0, access=mmap.ACCESS_READ)
            fo, fsz = self.text["fileoff"], self.text["filesize"]
            self.words = np.frombuffer(self.mm, dtype="<u4", count=self.nwords, offset=fo)
            self.tb = np.frombuffer(self.mm, dtype=np.uint8, count=fsz, offset=fo)
            self.fb = np.frombuffer(self.mm, dtype=np.uint8)
        return self.mm

    def _segvm(self, name):
        for s in self.segments:
            if s["name"] == name:
                return s["vmaddr"]
        return None

    def _seg(self, name):
        for s in self.segments:
            if s["name"] == name:
                return s
        return None

    def is_exact(self, a):
        i = np.searchsorted(self.starts, a)
        return int(i) < len(self.starts) and int(self.starts[i]) == int(a)

    def fn_of(self, a):
        i = int(np.searchsorted(self.starts, a, side="right")) - 1
        return int(self.starts[i]) if i >= 0 else None

    def nextfn(self, a):
        i = int(np.searchsorted(self.starts, a, side="right"))
        return int(self.starts[i]) if i < len(self.starts) else self.vm + self.text["vmsize"]

    def fmt(self, a):
        for num, name in SEG_NAMES.items():
            base = self.segbase.get(num)
            s = self._seg(name)
            if base is not None and s is not None and base <= a < base + s["vmsize"]:
                return f"{num}:0x{a - base:x}"
        return f"1:0x{a - self.vm:x}"

    def parse(self, s):
        seg, off = s.split(":")
        base = self.segbase.get(int(seg))
        if base is None:
            sys.exit(f"unknown segment {seg!r}; expected 1, 2 or 3")
        return base + int(off, 16)

    def _member(self, arr, targets):
        j = np.searchsorted(targets, arr)
        j = np.minimum(j, len(targets) - 1)
        return targets[j] == arr

    def xrefs(self, needles_vaddrs):
        self._map()
        w0 = self.words[:-1]
        w1 = self.words[1:]
        adrp = (w0 & U(0x9F000000)) == U(0x90000000)
        cand = np.nonzero(adrp)[0].astype(np.int64)
        if cand.size == 0:
            return set()
        a0 = w0[cand].astype(np.int64)
        a1 = w1[cand].astype(np.int64)
        pc = self.vm + cand * 4
        imm = (((a0 >> 5) & 0x7FFFF) << 2) | ((a0 >> 29) & 3)
        imm_sx = np.where(imm & (1 << 20), imm - (1 << 21), imm)
        page = (pc & ~0xFFF) + (imm_sx << 12)
        ts = np.sort(np.asarray(needles_vaddrs, dtype=np.int64))
        hits = set()

        addm = ((a1 & 0x7F800000) == 0x11000000) | ((a1 & 0x7F800000) == 0x51000000)
        regok = ((a1 >> 5) & 0x1F) == (a0 & 0x1F)
        am = addm & regok
        if am.any():
            imm12 = (a1[am] >> 10) & 0xFFF
            shift = (a1[am] >> 22) & 3
            off = np.left_shift(imm12, (shift * 12).astype(np.int64))
            t = page[am] + off
            good = self._member(t, ts)
            for p in pc[am][good]:
                st = self.fn_of(int(p))
                if st is not None:
                    hits.add(st)

        lm = (a1 & 0xFFC00000) == 0xF9400000
        if lm.any():
            immL = ((a1[lm] >> 10) & 0xFFF) << 3
            slot = page[lm] + immL
            so = slot - self.vm + self.text["fileoff"]
            ok = (so >= 0) & (so + 8 <= len(self.fb))
            slot, so, pcl = slot[ok], so[ok].astype(np.int64), pc[lm][ok]
            val = np.zeros(len(so), dtype=np.uint64)
            for k in range(8):
                val |= self.fb[so + k].astype(np.uint64) << (8 * k)
            good = self._member(val.astype(np.int64), ts)
            for p in pcl[good]:
                st = self.fn_of(int(p))
                if st is not None:
                    hits.add(st)
        return hits

    def bl_targets(self):
        self._map()
        w = self.words
        op = w & U(0xFC000000)
        mask = (op == U(0x94000000)) | (op == U(0x14000000))
        i = np.nonzero(mask)[0].astype(np.int64)
        pc = self.vm + i * 4
        imm = (w[i] & U(0x3FFFFFF)).astype(np.int64)
        simm = np.where(imm & (1 << 25), imm - (1 << 26), imm)
        return pc, pc + (simm << 2)


def cmd_info(idx, a):
    print(f"index {idx.db}  (cache source: {idx.cache_src})")
    print("segments:")
    for s in idx.segments:
        print(f"  {s['name']:<14} vmaddr {s['vmaddr']:#x} vmsize {s['vmsize']:#x} "
              f"fileoff {s['fileoff']} filesize {s['filesize']}")
    print("row counts:")
    for tbl in ("segments", "functions", "strings", "symbols", "anchors", "meta"):
        n = idx.con.execute(f"SELECT count(*) FROM {tbl}").fetchone()[0]
        print(f"  {tbl:<12} {n}")
    print("meta:")
    for k, v in idx.con.execute("SELECT key,value FROM meta"):
        print(f"  {k:<16} {v}")


def cmd_strings(idx, a):
    idx._map()
    fo, fsz = idx.text["fileoff"], idx.text["filesize"]
    for needle in a.needles:
        b = needle.encode()
        offs = []
        i = idx.mm.find(b, fo, fo + fsz)
        while i != -1:
            offs.append(i)
            i = idx.mm.find(b, i + 1, fo + fsz)
        print(f"[{needle!r}]")
        if not offs:
            print("  not found in __TEXT")
            continue
        vaddrs = [idx.vm + (x - fo) for x in offs]
        show = offs[:64]
        print(f"  file offsets ({len(offs)}): " + " ".join(hex(x) for x in show)
              + (f" ... +{len(offs)-64} more" if len(offs) > 64 else ""))
        print("  vmaddrs: " + " ".join(f"{v:#x}" for v in vaddrs[:64]))
        fns = idx.xrefs(vaddrs)
        if fns:
            print("  referencing functions (ADRP+ADD / ADRP+LDR):")
            for st in sorted(fns):
                print(f"    {idx.fmt(st)}  vmaddr {st:#x}")
        else:
            print("  no direct ADRP refs found")


def cmd_callers(idx, a):
    targets = [idx.parse(s) for s in a.offsets]
    pc, tgt = idx.bl_targets()
    for t in targets:
        sel = pc[tgt == t]
        fns = sorted({f for f in (idx.fn_of(int(p)) for p in sel) if f is not None})
        print(f"target {idx.fmt(t)} callers ({len(fns)}):")
        for st in fns:
            print(f"  {idx.fmt(st)}")


def cmd_callees(idx, a):
    idx._map()
    t = idx.parse(a.offset)
    f, end = idx.fn_of(t), idx.nextfn(t)
    lo, hi = (f - idx.vm) // 4, (end - idx.vm) // 4
    seg = idx.words[lo:hi].astype(np.int64)
    pcs = f + np.arange(len(seg), dtype=np.int64) * 4
    op = seg & 0xFC000000
    mask = (op == 0x94000000) | (op == 0x14000000)
    i = np.nonzero(mask)[0]
    imm = seg[i] & 0x3FFFFFF
    simm = np.where(imm & (1 << 25), imm - (1 << 26), imm)
    tgts = pcs[i] + (simm << 2)
    seen, seen_set = [], set()
    for tg in tgts:
        tg = int(tg)
        if tg not in seen_set:
            seen_set.add(tg)
            seen.append(tg)
    print(f"function {idx.fmt(f)} (end {idx.fmt(end)}) callees ({len(seen)}):")
    for tg in seen:
        print(f"  {idx.fmt(tg)}")


def cmd_funcstart(idx, a):
    for s in a.offsets:
        addr = idx.parse(s)
        st = idx.fn_of(addr)
        ex = idx.is_exact(addr)
        print(f"{s}  vmaddr {addr:#x}  -> containing {idx.fmt(st)}  "
              f"EXACT={'YES' if ex else 'NO'}  +0x{addr - st:x}")


def cmd_findbytes(idx, a):
    idx._map()
    pat = bytes.fromhex(a.hexbytes.strip().replace(" ", ""))
    n = len(pat)
    if n == 0:
        sys.exit("empty hex pattern")
    pa = np.frombuffer(pat, dtype=np.uint8)
    tb = idx.tb
    cand = np.nonzero(tb == pa[0])[0]
    cand = cand[cand <= len(tb) - n]
    for k in range(1, n):
        cand = cand[tb[cand + k] == pa[k]]
    print(f"pattern {a.hexbytes} ({n} bytes): {len(cand)} occurrences in __TEXT")
    exact = 0
    for i in cand:
        addr = idx.vm + int(i)
        st = idx.fn_of(addr)
        ex = idx.is_exact(addr)
        exact += int(ex)
        print(f"  {idx.fmt(addr)}  vmaddr {addr:#x}  containing {idx.fmt(st)}  "
              f"+0x{addr - st:x}  EXACT={'YES' if ex else 'NO'}")
    print(f"  exact LC_FUNCTION_STARTS: {exact}/{len(cand)}")


def cmd_anchors(idx, a):
    data = json.loads(Path(a.anchors).read_text())
    exact = 0
    not_exact = []
    for h, v in data.items():
        seg, off = v.split(":")
        seg, off = int(seg), int(off, 16)
        if seg != 1:
            not_exact.append((h, v, f"data (seg {seg}), not a code anchor"))
        else:
            addr = idx.vm + off
            if idx.is_exact(addr):
                exact += 1
            else:
                st = idx.fn_of(addr)
                not_exact.append((h, v, f"seg-1 but NOT a function start "
                                         f"(containing {idx.fmt(st)} +0x{addr-st:x})"))
    print(f"anchors: {len(data)} loaded; exact LC_FUNCTION_STARTS (segment 1 only): {exact}/{len(data)}")
    print(f"NOT exact: {len(not_exact)}")
    for h, v, why in sorted(not_exact, key=lambda r: (r[1].split(":")[0], int(r[1].split(":")[1], 16))):
        print(f"  {h}  {v}  {why}")


def add_common(sp):
    sp.add_argument("--db", default=DEFAULT_DB)
    sp.add_argument("--cache", default=DEFAULT_CACHE)
    sp.add_argument("--binary", default=DEFAULT_BINARY)


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("build", help="one-time index build")
    p.add_argument("--binary", default=DEFAULT_BINARY)
    p.add_argument("--out", default=DEFAULT_DB)
    p.add_argument("--cache", default=DEFAULT_CACHE)
    p.add_argument("--anchors", default=DEFAULT_ANCHORS)

    p = sub.add_parser("info", help="segments, row counts, meta")
    add_common(p)

    p = sub.add_parser("strings", help="C-string -> ADRP referencing functions")
    add_common(p)
    p.add_argument("needles", nargs="+")

    p = sub.add_parser("callers", help="direct BL/B callers")
    add_common(p)
    p.add_argument("offsets", nargs="+")

    p = sub.add_parser("callees", help="direct BL/B callees")
    add_common(p)
    p.add_argument("offset")

    p = sub.add_parser("funcstart", help="snap to containing function start")
    add_common(p)
    p.add_argument("offsets", nargs="+")

    p = sub.add_parser("findbytes", help="YARA-equivalent byte-pattern search")
    add_common(p)
    p.add_argument("hexbytes")

    p = sub.add_parser("anchors", help="validate 225 anchors against function starts")
    add_common(p)
    p.add_argument("--anchors", default=DEFAULT_ANCHORS)

    a = ap.parse_args()
    if a.cmd == "build":
        cmd_build(a)
        return
    idx = Index(a.db, a.cache, a.binary)
    if a.cmd == "info":
        cmd_info(idx, a)
    elif a.cmd == "strings":
        cmd_strings(idx, a)
    elif a.cmd == "callers":
        cmd_callers(idx, a)
    elif a.cmd == "callees":
        cmd_callees(idx, a)
    elif a.cmd == "funcstart":
        cmd_funcstart(idx, a)
    elif a.cmd == "findbytes":
        cmd_findbytes(idx, a)
    elif a.cmd == "anchors":
        cmd_anchors(idx, a)


if __name__ == "__main__":
    main()
