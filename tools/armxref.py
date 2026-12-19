#!/usr/bin/env python3
"""Locate arm64 functions in a Mach-O by the unique C strings they reference.

  armxref.py BINARY "string one" "string two" ...

Finds each string in the file, decodes ADRP+ADD / ADRP+LDR literal references in
__TEXT,__text, maps each referring instruction to its function start (LC_FUNCTION_STARTS),
and prints function offset(s) as image-relative 1:0xOFFSET (the address DB convention).
"""
import struct, sys, bisect, subprocess

def read_segments(path):
    out = subprocess.run(["otool","-l",path],capture_output=True,text=True).stdout
    segs={}; cur=None; in_seg=False
    for line in out.splitlines():
        s=line.strip()
        if s=="cmd LC_SEGMENT_64": in_seg=True; cur={}; continue
        if in_seg:
            if s.startswith("segname "): cur["name"]=s.split()[1]
            elif s.startswith("vmaddr "): cur["vmaddr"]=int(s.split()[1],16)
            elif s.startswith("vmsize "): cur["vmsize"]=int(s.split()[1],16)
            elif s.startswith("fileoff "): cur["fileoff"]=int(s.split()[1],10)
            elif s.startswith("filesize "):
                cur["filesize"]=int(s.split()[1],10)
                if "name" in cur: segs[cur["name"]]=cur
                in_seg=False
    return segs

def function_starts(path):
    out=subprocess.run(["otool","-l",path],capture_output=True,text=True).stdout
    dataoff=size=None
    # LC_FUNCTION_STARTS: dataoff, datasize
    lines=out.splitlines()
    for i,l in enumerate(lines):
        if l.strip()=="cmd LC_FUNCTION_STARTS":
            for j in range(i,i+6):
                if "dataoff" in lines[j]:
                    dataoff=int(lines[j].split()[1],10)
                if "datasize" in lines[j]:
                    size=int(lines[j].split()[1],10)
            break
    if dataoff is None: return []
    raw=open(path,'rb').read()
    buf=raw[dataoff:dataoff+size]
    # uleb128 deltas from __TEXT vmaddr (0x100000000)
    starts=[]; addr=0x100000000; i=0
    while i < len(buf):
        v=0; shift=0
        while True:
            b=buf[i]; i+=1
            v |= (b & 0x7f) << shift; shift+=7
            if not (b & 0x80): break
        if v==0: break
        addr += v
        starts.append(addr)
    return starts

def sx(v,bits):
    return v-(1<<bits) if v & (1<<(bits-1)) else v

def adrp_target(pc,w):
    imm=((w>>5)&0x7FFFF)<<2 | ((w>>29)&3)
    return (pc & ~0xFFF) + (sx(imm,21)<<12)

def add_target(pc,adrp_w,add_w):
    imm12=(add_w>>10)&0xFFF
    shift=(add_w>>22)&3
    return adrp_target(pc,adrp_w) + (imm12<<(12*shift))

def main():
    path=sys.argv[1]; needles=sys.argv[2:]
    raw=open(path,'rb').read()
    segs=read_segments(path)
    t=segs["__TEXT"]; vm=t["vmaddr"]; size=t["vmsize"]; foff=t["fileoff"]
    words=struct.unpack_from("<%dI"%(size//4), raw, foff)
    starts=function_starts(path); starts.sort()
    def fn_of(a):
        i=bisect.bisect_right(starts,a)-1
        return starts[i] if i>=0 else None
    print(f"{path}\n  __TEXT {vm:#x} size {size:#x} starts {len(starts)}")
    for needle in needles:
        b=needle.encode()
        locs=[]; i=raw.find(b)
        while i!=-1 and len(locs)<4:
            locs.append(i); i=raw.find(b,i+1)
        if not locs:
            print(f"\n[{needle!r}] not found"); continue
        print(f"\n[{needle!r}] string file offsets {[hex(x) for x in locs]} vmaddrs {[hex(vm+x) for x in locs]}")
        targets={vm+x for x in locs}
        hits=set()
        for idx in range(len(words)-1):
            pc=vm+idx*4; w=words[idx]
            if (w & 0x9F000000)!=0x90000000: continue  # ADRP
            nw=words[idx+1]
            if (nw & 0x7F800000) in (0x11000000,0x51000000):  # ADD/SUB (imm)
                if ((nw>>5)&0x1F)!= (w&0x1F): continue
                if add_target(pc,w,nw) in targets:
                    hits.add(fn_of(pc))
            elif (nw & 0xFFC00000)==0xF9400000:  # LDR (unsigned offset) from data slot
                imm=((nw>>10)&0xFFF)<<3
                slot=adrp_target(pc,w)+imm
                so=slot-vm
                if 0 <= so < len(raw)-8:
                    val=struct.unpack_from("<Q",raw,so)[0]
                    if val in targets:
                        hits.add(fn_of(pc))
        hits.discard(None)
        if not hits:
            print("  no direct ADRP refs found")
        for h in sorted(hits):
            print(f"  function 1:{h-vm:#x}  vmaddr {h:#x}")

if __name__=="__main__":
    main()
