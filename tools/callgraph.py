#!/usr/bin/env python3
"""Direct BL/B call-graph for an arm64 Mach-O.

  callgraph.py BINARY callers 1:0xOFFSET [1:0xOFFSET ...]
  callgraph.py BINARY callees 1:0xOFFSET

Offsets are image-relative to __TEXT (0x100000000). Prints function starts as 1:0xOFFSET.
"""
import struct, sys, bisect, subprocess

def segs(path):
    out=subprocess.run(["otool","-l",path],capture_output=True,text=True).stdout
    segs={};cur=None;inside=False
    for line in out.splitlines():
        s=line.strip()
        if s=="cmd LC_SEGMENT_64": inside=True;cur={};continue
        if inside:
            if s.startswith("segname "): cur["name"]=s.split()[1]
            elif s.startswith("vmaddr "): cur["vmaddr"]=int(s.split()[1],16)
            elif s.startswith("vmsize "): cur["vmsize"]=int(s.split()[1],16)
            elif s.startswith("fileoff "): cur["fileoff"]=int(s.split()[1],10)
            elif s.startswith("filesize "):
                cur["filesize"]=int(s.split()[1],10)
                if "name" in cur: segs[cur["name"]]=cur
                inside=False
    return segs

def starts(path):
    out=subprocess.run(["otool","-l",path],capture_output=True,text=True).stdout
    d=sz=None; lines=out.splitlines()
    for i,l in enumerate(lines):
        if l.strip()=="cmd LC_FUNCTION_STARTS":
            for j in range(i,i+6):
                if "dataoff" in lines[j]: d=int(lines[j].split()[1],10)
                if "datasize" in lines[j]: sz=int(lines[j].split()[1],10)
            break
    raw=open(path,'rb').read(); buf=raw[d:d+sz]; addr=0x100000000; i=0; res=[]
    while i<len(buf):
        v=0;sh=0
        while True:
            b=buf[i];i+=1;v|=(b&0x7f)<<sh;sh+=7
            if not b&0x80:break
        if v==0:break
        addr+=v;res.append(addr)
    return res

def sx(v,b): return v-(1<<b) if v&(1<<(b-1)) else v

def main():
    path=sys.argv[1]; mode=sys.argv[2]; targets=[int(x.split(":")[1],16)+0x100000000 for x in sys.argv[3:]]
    raw=open(path,'rb').read(); t=segs(path)["__TEXT"]; vm=t["vmaddr"]
    words=struct.unpack_from("<%dI"%(t["vmsize"]//4),raw,t["fileoff"])
    st=starts(path); st.sort()
    def fn(a):
        i=bisect.bisect_right(st,a)-1
        return st[i] if i>=0 else None
    def nextfn(a):
        i=bisect.bisect_right(st,a)
        return st[i] if i<len(st) else vm+t["vmsize"]
    if mode=="callers":
        found={}
        for i,w in enumerate(words):
            op=w&0xFC000000
            if op in (0x94000000,0x14000000):
                tgt=vm+i*4+(sx(w&0x3FFFFFF,26)<<2)
                if tgt in targets:
                    f=fn(vm+i*4)
                    found.setdefault(tgt,set()).add(f)
        for tg in targets:
            print(f"target 1:{tg-vm:#x} callers:")
            for f in sorted(found.get(tg,())):
                print(f"  1:{f-vm:#x}")
    else:
        for tg in targets:
            f=fn(tg); end=nextfn(f)
            print(f"function 1:{f-vm:#x} (end 1:{end-vm:#x}) callees:")
            seen=set()
            for a in range(f,end,4):
                w=words[(a-vm)//4]; op=w&0xFC000000
                if op in (0x94000000,0x14000000):
                    tgt=a+(sx(w&0x3FFFFFF,26)<<2)
                    if tgt not in seen:
                        seen.add(tgt); print(f"  1:{tgt-vm:#x}")
if __name__=="__main__": main()
