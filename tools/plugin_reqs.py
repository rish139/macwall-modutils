import struct, json
def constants(path):
    data=open(path,'rb').read()
    if struct.unpack_from('<I',data,0)[0]!=0xfeedfacf: return set()
    ncmds=struct.unpack_from('<I',data,16)[0]; off=32; out=set()
    def code(o,s):
        pend={}; has=set()
        for i in range(0,s-3,4):
            w=struct.unpack_from('<I',data,o+i)[0]; rd=w&31; imm=(w>>5)&0xFFFF; hw=(w>>21)&3; op=w&0x7F800000
            if op==0x52800000:
                if hw==0: pend[rd]=imm; has.add(rd); out.add(imm)
            elif op==0x72800000:
                if hw==1 and rd in has: out.add((pend[rd]|(imm<<16))&0xFFFFFFFF); has.discard(rd)
            elif op==0x12800000:
                if hw==0: out.add((~imm)&0xFFFFFFFF)
    def dta(o,s):
        for i in range(0,s-3,4): out.add(struct.unpack_from('<I',data,o+i)[0])
    for _ in range(ncmds):
        cmd,sz=struct.unpack_from('<II',data,off)
        if cmd==0x19:
            for k in range(struct.unpack_from('<I',data,off+64)[0]):
                so=off+72+k*80
                sec=data[so:so+16].split(b'\0')[0].decode('latin1'); seg=data[so+16:so+32].split(b'\0')[0].decode('latin1')
                size=struct.unpack_from('<Q',data,so+40)[0]; fo=struct.unpack_from('<I',data,so+48)[0]
                if size==0 or fo+size>len(data): continue
                if seg=='__TEXT' and sec=='__text': code(fo,size)
                elif (seg=='__TEXT' and sec in ('__const','__literal4')) or (seg=='__DATA_CONST' and sec=='__const') or (seg=='__DATA' and sec=='__data'): dta(fo,size)
        off+=sz
    return out
