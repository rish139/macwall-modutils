'use strict';

// oracle_ctors.js - Frida script: hook REDengine function-class ctors (Epic 2.5.0).
// Load via `frida -l tools/oracle_ctors.js -n Cyberpunk2077` or FridaGadget.
// Offsets are __TEXT-relative (vmaddr 0x100000000); CName = 64-bit hash.
// Logs "CTOR {json}" lines; rpc.exports.dump() -> JSON, count() -> number.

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
let cnameGet = null;

function hx(v) {
  if (v === null || v === undefined) return '0x0';
  return '0x' + v.toString(16);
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
        console.log('CTOR ' + JSON.stringify(rec));
      } catch (e) {
        console.log('[oracle_ctors] ERROR in onLeave (' + spec.type + '): ' + e);
      }
    }
  };
}

try {
  let base = null;
  try {
    if (typeof Module.findBaseAddress === 'function')
      base = Module.findBaseAddress('Cyberpunk2077');
    else if (typeof Module.getBaseAddress === 'function')
      base = Module.getBaseAddress('Cyberpunk2077');
  } catch (e) {}
  if (!base) {
    try {
      const mods = Process.enumerateModules();
      if (mods.length > 0) base = mods[0].base;
    } catch (e) {}
  }
  console.log('[oracle_ctors] base = ' + (base ? base.toString() : '<null>'));

  if (!base) {
    console.log('[oracle_ctors] ERROR: main binary base is null - skipping all attaches.');
  } else {
    const abs = {};
    for (const name of Object.keys(OFF)) {
      try {
        const a = base.add(OFF[name]);
        if (!a || a.isNull()) throw new Error('resolved to null');
        abs[name] = a;
        console.log('[oracle_ctors] ' + name + ' = ' + a.toString());
      } catch (e) {
        abs[name] = null;
        console.log('[oracle_ctors] ERROR: cannot resolve ' + name +
                    ' (offset ' + hx(OFF[name]) + '): ' + e);
      }
    }

    if (abs.CNamePool_Get) {
      try {
        cnameGet = new NativeFunction(abs.CNamePool_Get, 'pointer', ['pointer']);
        console.log('[oracle_ctors] CNamePool_Get NativeFunction ready @ ' + abs.CNamePool_Get.toString());
      } catch (e) {
        cnameGet = null;
        console.log('[oracle_ctors] ERROR: CNamePool_Get NativeFunction failed: ' + e +
                    ' - CName hashes fall back to hex.');
      }
    } else {
      console.log('[oracle_ctors] ERROR: CNamePool_Get unresolved - CName hashes fall back to hex.');
    }

    for (const spec of CTORS) {
      const addr = abs[spec.type + '_ctor'];
      if (!addr) {
        console.log('[oracle_ctors] ERROR: skipping ' + spec.type + ' attach (address unresolved).');
        continue;
      }
      try {
        Interceptor.attach(addr, makeHook(spec));
        console.log('[oracle_ctors] attached ' + spec.type + ' ctor @ ' + addr.toString());
      } catch (e) {
        console.log('[oracle_ctors] ERROR: attach failed for ' + spec.type + ': ' + e);
      }
    }
  }
} catch (e) {
  console.log('[oracle_ctors] FATAL setup error: ' + e);
}

rpc.exports = {
  dump: function () {
    return JSON.stringify(Object.keys(records).map(function (k) { return records[k]; }));
  },
  count: function () { return Object.keys(records).length; }
};
