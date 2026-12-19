'use strict';

// oracle_resolver.js - RED4ext_ResolveAddress oracle for FridaGadget / `frida -l`.
// Logs "RESOLVE ..." lines; rpc.exports.dump() returns JSON, clear() resets.

let records = {};

function hashHex(n) {
  return '0x' + ('00000000' + (n >>> 0).toString(16)).slice(-8);
}

function moduleNameFor(addr) {
  if (!addr) return null;
  try { const m = Process.findModuleByAddress(addr); if (m) return m.name; } catch (e) {}
  try { const m = Process.getModuleByAddress(addr); if (m) return m.name; } catch (e) {}
  return null;
}

function callerInfo(addr) {
  let symbol = null, module = null;
  if (addr) {
    try {
      const s = DebugSymbol.fromAddress(addr);
      if (s) {
        symbol = s.name || null;
        module = s.moduleName || null;
      }
    } catch (e) {}
    if (!module) module = moduleNameFor(addr);
    if (!symbol) symbol = addr.toString();
  }
  return { symbol: symbol || '<unknown>', module: module || '<unknown>' };
}

function lookup(moduleName, exportName) {
  let a = null;
  try { a = Module.findExportByName(moduleName, exportName); } catch (e) {}
  if (!a && moduleName === null) {
    try {
      if (typeof Module.findGlobalExportByName === 'function')
        a = Module.findGlobalExportByName(exportName);
    } catch (e) {}
  }
  return a;
}

function findResolver() {
  const names = ['RED4ext_ResolveAddress', '_RED4ext_ResolveAddress'];
  for (const n of names) {
    const a = lookup(null, n);
    if (a) return a;
  }
  let mods = [];
  try { mods = Process.enumerateModules().filter(m => /red4ext/i.test(m.name)); } catch (e) {}
  for (const m of mods) {
    for (const n of names) {
      const a = lookup(m.name, n);
      if (a) return a;
    }
    try {
      const exps = (typeof m.enumerateExports === 'function')
        ? m.enumerateExports() : Module.enumerateExports(m.name);
      const hit = exps.find(e => /_?RED4ext_ResolveAddress$/.test(e.name));
      if (hit) return hit.address;
    } catch (e) {}
  }
  return null;
}

const resolver = findResolver();

if (!resolver) {
  console.log('[oracle_resolver] ERROR: RED4ext_ResolveAddress export not found - no hooks installed.');
} else {
  console.log('[oracle_resolver] attached to ' + resolver);
  Interceptor.attach(resolver, {
    onEnter: function (args) {
      this.hash = args[0].toUInt32();
      this.ra = this.returnAddress || (this.context && this.context.lr) || null;
      const info = callerInfo(this.ra);
      this.callerSymbol = info.symbol;
      this.callerModule = info.module;
    },
    onLeave: function (retval) {
      const key = hashHex(this.hash);
      if (Object.prototype.hasOwnProperty.call(records, key)) return;
      const result = retval.toString();
      records[key] = {
        hash: this.hash,
        hash_hex: key,
        caller_symbol: this.callerSymbol,
        caller_module: this.callerModule,
        caller_address: this.ra ? this.ra.toString() : '<unknown>',
        result: result
      };
      console.log('RESOLVE hash=' + key + ' caller=' + this.callerSymbol +
        ' module=' + this.callerModule + ' result=' + result);
    }
  });
}

rpc.exports = {
  dump: function () { return JSON.stringify(records); },
  clear: function () { records = {}; return true; }
};
