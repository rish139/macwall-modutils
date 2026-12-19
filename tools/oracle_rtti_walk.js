'use strict';

// tools/oracle_rtti_walk.js - one-boot Frida RTTI/native-function oracle (Epic 2.5).
// FridaGadget loads this on_load: walks CRTTISystem classes -> funcs/staticFuncs
// (+ global funcs), resolves native handlers from the __DATA tables, and appends
// deduped JSONL to out/rtti_walk.jsonl via libc fopen/fputs/fflush. CNames stay
// 0x hashes (never resolved). Usage: config/launch_epic_rtti_oracle.sh [--watchdog N]

// config/launch_epic_rtti_oracle.sh substitutes __MACWALL_REPO__ with the repo path;
// standalone runs fall back to the cwd (run frida from the repo root).
var REPO = '__MACWALL_REPO__';
if (REPO === '__MACWALL_REPO__') REPO = '.';
var OUT_PATH = REPO + '/out/rtti_walk.jsonl';
var MAX_RECORDS = 200000;
var MAX_REG = 0xFFFFF;
var MAX_REG_CLASS = 0x40000;

// __TEXT vmaddr = 0x100000000. "3:" anchors are __DATA (vmaddr 0x107d34000),
// so their image-relative offsets need the +0x7d34000 segment delta.
var TEXT_VMADDR = 0x100000000;
var DATA_VMADDR = 0x107D34000;
var DATA_DELTA = DATA_VMADDR - TEXT_VMADDR; // 0x7d34000

var OFF = {
  CRTTISystem_Get: 0x19EA214,
  CClassFunction_ctor: 0x19D2038,
  CClassStaticFunction_ctor: 0x19D2110,
  CGlobalFunction_ctor: 0x19D2260,
  CNamePool_Get: 0x2DA66EC,
  CBaseFunction_InternalExecute: 0x19D07BC,
  handlerTable: 0x1CB2A10 + DATA_DELTA, // 0x99e6a10, stride 16, {u64 fn, u64 adj}
  opcodeTable: 0x1D32A10 + DATA_DELTA   // 0x9a66a10, stride 8, index = reg & 0xFF
};

var base = null;
var baseNum = 0;
var endNum = 0;
var handlerTableAbs = null;
var opcodeTableAbs = null;
var rtti = null;

var libc = null;
var fp = null;
var records = {};
var seen = {};
var recordCount = 0;
var capReached = false;
var getTypeFns = {};

var POLL_MS = 500;
var POLL_MAX_MS = 60000;
var funcCount = 0;
var beganWalk = false;
var firstWalkErr = null;
var walkErrCount = 0;

function noteError(e) {
  var s = String(e);
  walkErrCount++;
  if (!firstWalkErr) {
    firstWalkErr = s;
    console.log('[rtti] WALK_ERROR: ' + s);
  }
}

function flushWriter() {
  if (fp && libc) {
    try { libc.fflush(fp); } catch (e) {}
  }
}

function hex(v) {
  if (v === null || v === undefined) return null;
  try {
    if (typeof v === 'number') return '0x' + v.toString(16);
    var s = v.toString();
    if (/^0x/i.test(s)) return '0x' + s.slice(2).toLowerCase();
    var h = v.toString(16);
    if (!/^0x/i.test(h)) h = '0x' + h;
    return h.toLowerCase();
  } catch (e) {
    return null;
  }
}

function toNum(v) {
  if (v === null || v === undefined) return null;
  if (typeof v === 'number') return v;
  var h = hex(v);
  if (!h) return null;
  var n = parseInt(h, 16);
  return isFinite(n) ? n : null;
}

function readable(p, len) {
  if (p === null || p === undefined) return false;
  try { if (p.isNull()) return false; } catch (e) { return false; }
  if (len <= 0) return true;
  try { p.add(len - 1).readU8(); return true; } catch (e) { return false; }
}

function readPtrAt(p) {
  try { return p.readPointer(); } catch (e) { return null; }
}

function readU32At(p) {
  try { return p.readU32(); } catch (e) { return null; }
}

function readU64At(p) {
  try { return p.readU64(); } catch (e) { return null; }
}

function inModulePtr(p) {
  var n = toNum(p);
  return n !== null && n >= baseNum && n < endNum;
}

function findBase() {
  var b = null;
  try { if (typeof Module.findBaseAddress === 'function') b = Module.findBaseAddress('Cyberpunk2077'); } catch (e) {}
  if (!b) { try { if (typeof Module.getBaseAddress === 'function') b = Module.getBaseAddress('Cyberpunk2077'); } catch (e) {} }
  if (!b) {
    try {
      var mods = Process.enumerateModules();
      for (var i = 0; i < mods.length; i++) {
        if (/Cyberpunk2077/.test(mods[i].name)) { b = mods[i].base; break; }
      }
      if (!b && mods.length) b = mods[0].base;
    } catch (e) {}
  }
  return b;
}

function moduleSizeFor(b) {
  var size = 0x20000000;
  try {
    var m = null;
    if (typeof Process.findModuleByAddress === 'function') m = Process.findModuleByAddress(b);
    if (m && m.size) return m.size;
    var mods = Process.enumerateModules();
    for (var i = 0; i < mods.length; i++) {
      if (mods[i].base.toString() === b.toString()) { if (mods[i].size) size = mods[i].size; break; }
    }
  } catch (e) {}
  return size;
}

function imageEndFromMachO(b) {
  try {
    var magic = b.readU32();
    if (magic !== 0xFEEDFACF && magic !== 0xFEEDFACE) return null;
    var ncmds = b.add(0x10).readU32();
    if (ncmds <= 0 || ncmds > 4096) return null;
    var p = b.add(0x20);
    var end = 0;
    for (var i = 0; i < ncmds; i++) {
      var cmd = p.readU32();
      var cmdsize = p.add(4).readU32();
      if (cmdsize < 8 || cmdsize > 0x10000) return null;
      if (cmd === 0x19) {
        var va = toNum(p.add(0x18).readU64());
        var vs = toNum(p.add(0x20).readU64());
        if (va !== null && vs !== null) {
          var e = va + vs;
          if (e > end) end = e;
        }
      }
      p = p.add(cmdsize);
    }
    if (end > toNum(b) && end < toNum(b) + 0x40000000) return end;
  } catch (e) {}
  return null;
}

function findGlobalExport(name) {
  var tries = [
    function () { return Module.findGlobalExportByName(name); },
    function () { return Module.getGlobalExportByName(name); },
    function () { return Module.findExportByName(null, name); },
    function () { return Module.getExportByName(null, name); }
  ];
  for (var i = 0; i < tries.length; i++) {
    try {
      var p = tries[i]();
      if (p && !p.isNull()) return p;
    } catch (e) {}
  }
  return null;
}

function openWriter() {
  try {
    var fopenP = findGlobalExport('fopen');
    var fputsP = findGlobalExport('fputs');
    var fflushP = findGlobalExport('fflush');
    if (!fopenP || !fputsP || !fflushP) {
      console.log('[rtti] WARN libc writer unresolved: fopen=' + !!fopenP + ' fputs=' + !!fputsP + ' fflush=' + !!fflushP);
      return;
    }
    libc = {
      fopen: new NativeFunction(fopenP, 'pointer', ['pointer', 'pointer']),
      fputs: new NativeFunction(fputsP, 'int', ['pointer', 'pointer']),
      fflush: new NativeFunction(fflushP, 'int', ['pointer'])
    };
    var pathBuf = Memory.allocUtf8String(OUT_PATH);
    var modeBuf = Memory.allocUtf8String('a');
    var f = libc.fopen(pathBuf, modeBuf);
    if (f && !f.isNull()) {
      fp = f;
      console.log('[rtti] writer opened (append): ' + OUT_PATH);
    } else {
      console.log('[rtti] WARN fopen returned null: ' + OUT_PATH);
    }
  } catch (e) {
    console.log('[rtti] ERROR openWriter: ' + e);
  }
}

function persist(rec) {
  if (!fp || !libc) return;
  try {
    var line = Memory.allocUtf8String(JSON.stringify(rec) + '\n');
    libc.fputs(line, fp);
    libc.fflush(fp);
  } catch (e) {
    console.log('[rtti] ERROR persist: ' + e);
  }
}

function allocDyn() {
  var p = Memory.alloc(0x40);
  for (var i = 0; i < 0x40; i += 8) p.add(i).writeU64(0);
  return p;
}

function readDynAt(p) {
  try {
    var data = p.readPointer();
    var cap = p.add(8).readU32();
    var size = p.add(0xC).readU32();
    if (size > 200000) return null;
    if (size > cap) return null;
    if (size > 0 && !readable(data, 8)) return null;
    return { data: data, cap: cap, size: size };
  } catch (e) {
    return null;
  }
}

function getVtableFn(vptr, slot) {
  if (!vptr || vptr.isNull() || !inModulePtr(vptr)) return null;
  var fnp = readPtrAt(vptr.add(slot));
  if (!fnp || fnp.isNull() || !inModulePtr(fnp)) return null;
  return fnp;
}

function getTypeFn(vptr) {
  var key = vptr.toString();
  if (Object.prototype.hasOwnProperty.call(getTypeFns, key)) return getTypeFns[key];
  var f = null;
  var fnp = getVtableFn(vptr, 0x28);
  if (fnp) {
    try { f = new NativeFunction(fnp, 'int', ['pointer']); } catch (e) { f = null; }
  }
  getTypeFns[key] = f;
  return f;
}

function isClassType(t) {
  if (!readable(t, 0x78)) return false;
  var vptr = readPtrAt(t);
  if (!inModulePtr(vptr)) return false;
  var f = getTypeFn(vptr);
  if (f) {
    try {
      if (f(t) === 2) return true;
      return false;
    } catch (e) {}
  }
  var name = readU64At(t.add(0x18));
  var funcs = readDynAt(t.add(0x48));
  return name !== null && hex(name) !== '0x0' && funcs !== null;
}

function classesFromDyn(d, filter) {
  var out = [];
  var seenCls = {};
  if (!d || !d.data || d.size === 0) return out;
  var n = Math.min(d.size, 200000);
  for (var i = 0; i < n; i++) {
    var p = null;
    try { p = d.data.add(i * 8).readPointer(); } catch (e) { break; }
    if (!p || p.isNull()) continue;
    if (filter) {
      if (!isClassType(p)) continue;
    } else if (!readable(p, 0x78)) {
      continue;
    }
    var key = p.toString();
    if (seenCls[key]) continue;
    seenCls[key] = 1;
    out.push(p);
  }
  return out;
}

function callGetClasses(vptr) {
  var fnp = getVtableFn(vptr, 0x70);
  if (!fnp) return null;
  var out = allocDyn();
  var f = new NativeFunction(fnp, 'void', ['pointer', 'pointer', 'pointer', 'pointer', 'int']);
  f(rtti, NULL, out, NULL, 1);
  return readDynAt(out);
}

function collectNativeTypes(vptr) {
  var fnp = getVtableFn(vptr, 0x40);
  if (!fnp) return [];
  var out = allocDyn();
  var f = new NativeFunction(fnp, 'void', ['pointer', 'pointer']);
  f(rtti, out);
  return classesFromDyn(readDynAt(out), true);
}

function collectClasses(vptr) {
  var result = [];
  var seenCls = {};
  function addAll(arr) {
    for (var i = 0; i < arr.length; i++) {
      var key = arr[i].toString();
      if (seenCls[key]) continue;
      seenCls[key] = 1;
      result.push(arr[i]);
    }
  }

  try {
    var d = callGetClasses(vptr);
    if (d && d.size > 0) addAll(classesFromDyn(d, false));
  } catch (e) {
    console.log('[rtti] GetClasses failed: ' + e);
  }
  console.log('[rtti] GetClasses -> ' + result.length + ' classes');

  if (result.length === 0) {
    try {
      var typesDyn = readDynAt(rtti.add(0x10));
      if (typesDyn && typesDyn.size > 0) addAll(classesFromDyn(typesDyn, true));
      console.log('[rtti] rtti->types fallback -> ' + result.length + ' classes');
    } catch (e) {
      console.log('[rtti] rtti->types fallback failed: ' + e);
    }
  }

  if (result.length === 0) {
    try {
      addAll(collectNativeTypes(vptr));
      console.log('[rtti] GetNativeTypes fallback -> ' + result.length + ' classes');
    } catch (e) {
      console.log('[rtti] GetNativeTypes fallback failed: ' + e);
    }
  }

  return result;
}

function collectGlobals(vptr) {
  var out = [];
  var fnp = getVtableFn(vptr, 0x48);
  if (!fnp) return out;
  var dyn = allocDyn();
  var f = new NativeFunction(fnp, 'void', ['pointer', 'pointer']);
  f(rtti, dyn);
  var d = readDynAt(dyn);
  if (!d || !d.data || d.size === 0) return out;
  var n = Math.min(d.size, 50000);
  for (var i = 0; i < n; i++) {
    var p = null;
    try { p = d.data.add(i * 8).readPointer(); } catch (e) { break; }
    if (p && !p.isNull() && readable(p, 0xB0)) out.push(p);
  }
  return out;
}

function resolveHandler(regs, useClassTable) {
  var table = useClassTable ? handlerTableAbs : opcodeTableAbs;
  if (!table) return null;
  for (var i = 0; i < regs.length; i++) {
    var reg = regs[i];
    if (reg === null || reg === undefined) continue;
    if (reg < 0 || reg > MAX_REG) continue;
    try {
      var target;
      if (useClassTable) {
        if (reg > MAX_REG_CLASS) continue;
        target = table.add(reg * 16);
      } else {
        target = table.add((reg & 0xFF) * 8);
      }
      if (!readable(target, 8)) continue;
      var val = target.readU64();
      var n = toNum(val);
      if (n === null || n === 0) continue;
      if (n < baseNum || n >= endNum) continue;
      return { reg: reg, ptr: val };
    } catch (e) {}
  }
  return null;
}

function pickReg(kind, regClass, regGlobal) {
  var first = (kind === 'global') ? regGlobal : regClass;
  var second = (kind === 'global') ? regClass : regGlobal;
  if (first !== null && first !== undefined && first <= MAX_REG) return first;
  if (second !== null && second !== undefined && second <= MAX_REG) return second;
  return null;
}

function emitRecord(rec) {
  if (recordCount >= MAX_RECORDS) {
    capReached = true;
    return;
  }
  var key = rec.full_name + '|' + (rec.reg_index === null ? 'null' : rec.reg_index);
  if (Object.prototype.hasOwnProperty.call(seen, key)) return;
  seen[key] = 1;
  records[key] = rec;
  recordCount++;
  persist(rec);
  if (recordCount % 5000 === 0) console.log('[rtti] progress n=' + recordCount);
}

function processFunction(fnPtr, kind, clsPtr, classNameHex) {
  if (capReached) return;
  funcCount++;
  if (funcCount % 1000 === 0) {
    console.log('[rtti] progress funcs=' + funcCount + ' records=' + recordCount);
  }
  if (!readable(fnPtr, 0xB0)) return;

  var fullHex = hex(readU64At(fnPtr.add(0x08))) || '0x0';
  var shortHex = hex(readU64At(fnPtr.add(0x10))) || '0x0';
  var flags = readU32At(fnPtr.add(0xA8));
  var regClass = readU32At(fnPtr.add(0xF8));
  var regGlobal = readU32At(fnPtr.add(0xF0));
  var isNative = (flags !== null) && ((flags & 1) === 1);

  var outKind = kind;
  var reg = null;
  var nativeHex = null;

  if (!isNative) {
    outKind = 'scripted';
    reg = pickReg(kind, regClass, regGlobal);
  } else {
    var order = (kind === 'global') ? [regGlobal, regClass] : [regClass, regGlobal];
    var hit = resolveHandler(order, kind === 'class');
    if (hit) {
      reg = hit.reg;
      nativeHex = hex(hit.ptr);
    } else {
      reg = pickReg(kind, regClass, regGlobal);
    }
  }

  emitRecord({
    class_name_cname: classNameHex || '0x0',
    class_ptr: clsPtr ? hex(clsPtr) : '0x0',
    kind: outKind,
    full_name: fullHex,
    short_name: shortHex,
    reg_index: (reg === null ? null : reg),
    flags: (flags === null ? null : flags),
    native_ptr: nativeHex
  });
}

function walkFuncs(dyn, kind, clsPtr, classNameHex) {
  if (!dyn || !dyn.data || dyn.size === 0) return;
  var n = Math.min(dyn.size, 50000);
  for (var i = 0; i < n; i++) {
    if (capReached) return;
    var p = null;
    try { p = dyn.data.add(i * 8).readPointer(); } catch (e) { return; }
    if (!p || p.isNull()) continue;
    try {
      processFunction(p, kind, clsPtr, classNameHex);
    } catch (e) {
      noteError(e);
    }
  }
}

function processClass(cls) {
  if (!readable(cls, 0x78)) return;
  var classNameHex = hex(readU64At(cls.add(0x18))) || '0x0';
  walkFuncs(readDynAt(cls.add(0x48)), 'class', cls, classNameHex);
  walkFuncs(readDynAt(cls.add(0x58)), 'static', cls, classNameHex);
}

function printAnchor(name, rva, abs) {
  console.log('[rtti] ' + name + ' rva=0x' + rva.toString(16) + ' abs=' + (abs ? abs.toString() : '<null>'));
}

function resolveAnchors() {
  base = findBase();
  if (!base) throw new Error('Cyberpunk2077 base not found');
  baseNum = toNum(base);
  var modEnd = baseNum + moduleSizeFor(base);
  var machoEnd = imageEndFromMachO(base);
  endNum = (machoEnd && machoEnd > modEnd) ? machoEnd : modEnd;
  if (!endNum || endNum <= baseNum) endNum = baseNum + 0x20000000;
  var dataFloor = baseNum + OFF.opcodeTable + 0x500000; // include __DATA tail for vtable checks
  if (endNum < dataFloor) endNum = dataFloor;
  console.log('[rtti] base=' + base.toString() + ' end=' + ('0x' + endNum.toString(16)) +
    ' size=0x' + (endNum - baseNum).toString(16));

  printAnchor('CRTTISystem_Get', OFF.CRTTISystem_Get, base.add(OFF.CRTTISystem_Get));
  printAnchor('CClassFunction_ctor', OFF.CClassFunction_ctor, base.add(OFF.CClassFunction_ctor));
  printAnchor('CClassStaticFunction_ctor', OFF.CClassStaticFunction_ctor, base.add(OFF.CClassStaticFunction_ctor));
  printAnchor('CGlobalFunction_ctor', OFF.CGlobalFunction_ctor, base.add(OFF.CGlobalFunction_ctor));
  printAnchor('CNamePool_Get', OFF.CNamePool_Get, base.add(OFF.CNamePool_Get));
  printAnchor('CBaseFunction_InternalExecute', OFF.CBaseFunction_InternalExecute, base.add(OFF.CBaseFunction_InternalExecute));
  printAnchor('handlerTable', OFF.handlerTable, base.add(OFF.handlerTable));
  printAnchor('opcodeTable', OFF.opcodeTable, base.add(OFF.opcodeTable));

  handlerTableAbs = base.add(OFF.handlerTable);
  opcodeTableAbs = base.add(OFF.opcodeTable);
}

function getRtti() {
  var getFn = new NativeFunction(base.add(OFF.CRTTISystem_Get), 'pointer', []);
  var p = getFn();
  if (!p || p.isNull()) throw new Error('CRTTISystem::Get returned null');
  console.log('[rtti] CRTTISystem*=' + p.toString());
  return p;
}

function runWalkOnce(p) {
  if (beganWalk) return;
  beganWalk = true;
  rtti = p;
  console.log('[rtti] CRTTISystem*=' + p.toString());

  try {
    var vptr = readPtrAt(rtti);
    if (!vptr || vptr.isNull()) throw new Error('rtti vtable is null');
    console.log('[rtti] vtable=' + vptr.toString());

    var classes = collectClasses(vptr);
    for (var i = 0; i < classes.length; i++) {
      if (capReached) break;
      try {
        processClass(classes[i]);
      } catch (e) {
        noteError(e);
      }
    }
    console.log('[rtti] classes walked=' + classes.length + ' records=' + recordCount);

    if (!capReached) {
      var globals = collectGlobals(vptr);
      console.log('[rtti] globals=' + globals.length);
      for (var j = 0; j < globals.length; j++) {
        if (capReached) break;
        try {
          processFunction(globals[j], 'global', null, '0x0');
        } catch (e) {
          noteError(e);
        }
      }
    }
  } catch (e) {
    noteError(e);
  }

  flushWriter();
  if (walkErrCount > 0) {
    console.log('RTTI_WALK_PARTIAL ' + firstWalkErr + ' (errors=' + walkErrCount + ')');
  }
  console.log('[rtti] funcs walked=' + funcCount + ' records=' + recordCount);
  console.log('RTTI_WALK_DONE n=' + recordCount);
}

function schedule(fn, ms) {
  if (typeof setTimeout === 'function') { setTimeout(fn, ms); return true; }
  if (typeof Thread !== 'undefined' && typeof Thread.sleep === 'function') {
    try { Thread.sleep(ms / 1000); fn(); return true; } catch (e) {}
  }
  return false;
}

function pollForRtti(getFn) {
  var started = Date.now();
  var attempts = 0;

  function tick() {
    attempts++;
    var p = null;
    try {
      p = getFn();
    } catch (e) {
      p = null;
    }
    if (p && !p.isNull()) {
      console.log('[rtti] CRTTISystem ready after ' + (Date.now() - started) + 'ms (attempts=' + attempts + ')');
      try {
        runWalkOnce(p);
      } catch (e) {
        noteError(e);
        flushWriter();
        console.log('RTTI_WALK_PARTIAL ' + e);
        console.log('RTTI_WALK_DONE n=' + recordCount);
      }
      return;
    }
    if (Date.now() - started >= POLL_MAX_MS) {
      var msg = 'timeout: CRTTISystem::Get returned null after ' + POLL_MAX_MS + 'ms';
      console.log('[rtti] TIMEOUT ' + msg);
      flushWriter();
      console.log('RTTI_WALK_PARTIAL ' + msg);
      console.log('RTTI_WALK_DONE n=' + recordCount);
      return;
    }
    if (!schedule(tick, POLL_MS)) {
      var nomsg = 'no timer available to poll CRTTISystem::Get';
      console.log('[rtti] FATAL ' + nomsg);
      flushWriter();
      console.log('RTTI_WALK_PARTIAL ' + nomsg);
      console.log('RTTI_WALK_DONE n=' + recordCount);
    }
  }

  schedule(tick, POLL_MS);
}

console.log('RTTI_WALK_READY');

var getFn = null;
try {
  resolveAnchors();
  openWriter();
  getFn = new NativeFunction(base.add(OFF.CRTTISystem_Get), 'pointer', []);
} catch (e) {
  console.log('[rtti] FATAL init: ' + e);
}

if (base && getFn) {
  pollForRtti(getFn);
} else {
  flushWriter();
  console.log('RTTI_WALK_PARTIAL init failed');
  console.log('RTTI_WALK_DONE n=' + recordCount);
}

rpc.exports = {
  dump: function () {
    return JSON.stringify(Object.keys(records).map(function (k) { return records[k]; }));
  },
  count: function () {
    return recordCount;
  }
};
