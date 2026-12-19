'use strict';

// oracle_ctors_file.js - spawn-time Frida script: frida -f <game> -l this.js -q -t 100
// Hooks REDengine function-class ctors (Epic 2.5.0) and appends one deduped JSON
// line per registration straight to ctor_dump2.jsonl via libc fopen("a")/fputs/
// fflush. Offsets are __TEXT-relative (vmaddr 0x100000000); base is resolved at
// runtime (ASLR-slid). rpc.exports.dump()/count() expose the in-memory copy.

// Relative to the shell you run frida from (run from the repo root); the child
// process inherits that cwd.
const OUT = 'out/ctor_dump2.jsonl';

const OFF = {
  CClassFunction_ctor: 0x19d2038,
  CClassStaticFunction_ctor: 0x19d2110,
  CGlobalFunction_ctor: 0x19d2260,
  CNamePool_Get: 0x2da66ec
};

const CTORS = [
  { type: 'CClassFunction', off: OFF.CClassFunction_ctor, regIndex: 0xF8 },
  { type: 'CClassStaticFunction', off: OFF.CClassStaticFunction_ctor, regIndex: 0xF8 },
  { type: 'CGlobalFunction', off: OFF.CGlobalFunction_ctor, regIndex: 0xF0 }
];

const records = {};
let recordCount = 0;
let cnameGet = null;
let libc = null;
let pathBuf = null;
let modeBuf = null;
let fp = null;

function hx(v) {
  if (v === null || v === undefined) return '0x0';
  return '0x' + v.toString(16);
}

function resolveGlobal(name) {
  let p = null;
  const tries = [
    function () { return Module.getGlobalExportByName(name); },
    function () { return Module.findGlobalExportByName(name); },
    function () { return Module.getExportByName(null, name); },
    function () { return Module.findExportByName(null, name); }
  ];
  for (let i = 0; i < tries.length; i++) {
    try {
      const q = tries[i]();
      if (q && !q.isNull()) { p = q; break; }
    } catch (e) {}
  }
  if (!p) {
    try {
      const mods = Process.enumerateModules();
      for (let i = 0; i < mods.length; i++) {
        let q = null;
        try { if (mods[i].getExportByName) q = mods[i].getExportByName(name); } catch (e) {}
        if (!q) { try { if (mods[i].findExportByName) q = mods[i].findExportByName(name); } catch (e) {} }
        if (q && !q.isNull()) { p = q; break; }
      }
    } catch (e) {}
  }
  return p;
}

function setupWriter() {
  if (libc && pathBuf && modeBuf) return;
  try {
    const fopen = resolveGlobal('fopen');
    const fputs = resolveGlobal('fputs');
    const fflush = resolveGlobal('fflush');
    if (fopen && fputs && fflush) {
      libc = {
        fopen: new NativeFunction(fopen, 'pointer', ['pointer', 'pointer']),
        fputs: new NativeFunction(fputs, 'int', ['pointer', 'pointer']),
        fflush: new NativeFunction(fflush, 'int', ['pointer'])
      };
      pathBuf = Memory.allocUtf8String(OUT);
      modeBuf = Memory.allocUtf8String('a');
      console.log('[oracle] libc writer resolved (fopen/fputs/fflush)');
    } else {
      console.log('[oracle] WARN: libc writer unresolved (' + !!fopen + '/' + !!fputs + '/' + !!fflush + ')');
    }
  } catch (e) {
    console.log('[oracle] ERROR: setupWriter: ' + e);
  }
}

function ensureWriter() {
  if (fp && !fp.isNull()) return true;
  try {
    if (!libc || !pathBuf || !modeBuf) setupWriter();
    if (!libc || !pathBuf || !modeBuf) return false;
    const f = libc.fopen(pathBuf, modeBuf);
    if (f && !f.isNull()) {
      fp = f;
      console.log('[oracle] file opened for append: ' + OUT);
      return true;
    }
    console.log('[oracle] WARN: fopen returned null');
  } catch (e) {
    console.log('[oracle] ERROR: ensureWriter: ' + e);
  }
  return false;
}

function persist(rec) {
  try {
    if (!ensureWriter()) return;
    const lineBuf = Memory.allocUtf8String(JSON.stringify(rec) + '\n');
    libc.fputs(lineBuf, fp);
    libc.fflush(fp);
  } catch (e) {
    console.log('[oracle] ERROR: persist: ' + e);
  }
}

function readCapped(p) {
  if (p === null || p === undefined || (p.isNull && p.isNull())) return null;
  try {
    let s = null;
    try { s = Memory.readCString(p, 256); } catch (e) {}
    if (!s) { try { s = Memory.readUtf8String(p, 256); } catch (e) {} }
    if (!s || s.length === 0) return null;
    if (!/^[\x20-\x7e]+$/.test(s)) return null;
    return s;
  } catch (e) {
    return null;
  }
}

function cnameToString(hash) {
  const fallback = hx(hash);
  if (!cnameGet) return fallback;
  let s = null;
  try { s = readCapped(cnameGet(hash)); } catch (e) {}
  if (!s) {
    try {
      const buf = Memory.alloc(8);
      Memory.writePointer(buf, hash);
      s = readCapped(cnameGet(buf));
    } catch (e) {}
  }
  return s || fallback;
}

function callerSymbol(addr) {
  if (!addr) return '<unknown>';
  try {
    const s = DebugSymbol.fromAddress(addr);
    if (s && s.name) return s.name;
  } catch (e) {}
  return addr.toString();
}

function makeHook(spec) {
  return {
    onEnter: function (args) {
      try {
        this.thisPtr = args[0];
        this.fullName = cnameToString(args[2]);
        this.shortName = cnameToString(args[3]);
        this.nativePtr = args[4];
        this.nativePtr2 = args[5];
        this.flags = args[6].toUInt32();
        this.ra = this.returnAddress || (this.context && this.context.lr) || null;
        this.callerSymbol = callerSymbol(this.ra);
      } catch (e) {
        this.setupError = String(e);
      }
    },
    onLeave: function (retval) {
      try {
        let regIndex = null;
        if (this.thisPtr && !this.thisPtr.isNull()) {
          try { regIndex = Memory.readU32(this.thisPtr.add(spec.regIndex)); }
          catch (e) { regIndex = null; }
        }
        const rec = {
          ctor_type: spec.type,
          this_ptr: hx(this.thisPtr),
          full_name: this.fullName || '<unknown>',
          short_name: this.shortName || '<unknown>',
          native_ptr: hx(this.nativePtr),
          native_ptr2: hx(this.nativePtr2),
          flags: (this.flags === undefined) ? null : this.flags,
          reg_index: regIndex,
          caller_symbol: this.callerSymbol || '<unknown>'
        };
        const key = [rec.ctor_type, rec.this_ptr, rec.full_name, rec.short_name,
                     rec.native_ptr, rec.native_ptr2, rec.flags, rec.reg_index,
                     rec.caller_symbol].join('|');
        if (Object.prototype.hasOwnProperty.call(records, key)) return;
        records[key] = rec;
        recordCount++;
        persist(rec);
        if (recordCount % 500 === 0) console.log('[oracle] records=' + recordCount);
      } catch (e) {
        console.log('[oracle] ERROR in onLeave (' + spec.type + '): ' + e);
      }
    }
  };
}

function findBase() {
  let base = null;
  try { if (typeof Module.getBaseAddress === 'function') base = Module.getBaseAddress('Cyberpunk2077'); } catch (e) {}
  if (!base) { try { if (typeof Module.findBaseAddress === 'function') base = Module.findBaseAddress('Cyberpunk2077'); } catch (e) {} }
  if (!base) {
    try {
      const mods = Process.enumerateModules();
      for (let i = 0; i < mods.length; i++) {
        if (mods[i].name === 'Cyberpunk2077' || /Cyberpunk2077/.test(mods[i].name)) { base = mods[i].base; break; }
      }
      if (!base && mods.length) base = mods[0].base;
    } catch (e) {}
  }
  return base;
}

try {
  const base = findBase();
  console.log('[oracle] base = ' + (base ? base.toString() : '<null>'));
  setupWriter();
  ensureWriter();

  if (!base) {
    console.log('[oracle] ERROR: main binary base is null - skipping all attaches.');
  } else {
    const abs = {};
    for (const name of Object.keys(OFF)) {
      try {
        const a = base.add(OFF[name]);
        if (!a || a.isNull()) throw new Error('resolved to null');
        abs[name] = a;
        console.log('[oracle] ' + name + ' = ' + a.toString());
      } catch (e) {
        abs[name] = null;
        console.log('[oracle] ERROR: cannot resolve ' + name + ' (offset ' + hx(OFF[name]) + '): ' + e);
      }
    }

    if (abs.CNamePool_Get) {
      try {
        cnameGet = new NativeFunction(abs.CNamePool_Get, 'pointer', ['pointer']);
        console.log('[oracle] CNamePool_Get NativeFunction ready @ ' + abs.CNamePool_Get.toString());
      } catch (e) {
        cnameGet = null;
        console.log('[oracle] ERROR: CNamePool_Get NativeFunction failed: ' + e);
      }
    } else {
      console.log('[oracle] ERROR: CNamePool_Get unresolved - CName hashes fall back to hex.');
    }

    for (const spec of CTORS) {
      const addr = abs[spec.type + '_ctor'];
      if (!addr) {
        console.log('[oracle] ERROR: skipping ' + spec.type + ' attach (address unresolved).');
        continue;
      }
      try {
        Interceptor.attach(addr, makeHook(spec));
        console.log('[oracle] attached ' + spec.type + ' ctor @ ' + addr.toString());
      } catch (e) {
        console.log('[oracle] ERROR: attach failed for ' + spec.type + ': ' + e);
      }
    }
  }
} catch (e) {
  console.log('[oracle] FATAL setup error: ' + e);
}

console.log('CTOR_ORACLE_READY');

rpc.exports = {
  dump: function () {
    return JSON.stringify(Object.keys(records).map(function (k) { return records[k]; }));
  },
  count: function () { return Object.keys(records).length; }
};
