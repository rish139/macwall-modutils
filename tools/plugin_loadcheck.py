#!/usr/bin/env python3
"""plugin_loadcheck.py — Lane G: link/load preflight for macOS arm64 RED4ext plugins.

Catches the `dlopen`/symbol/ABI class of failure in under a second, without the game.

Two layers, **never** conflated
-------------------------------
layer 1 — static link resolution (authoritative, PASS/FAIL)
    * Mach-O arch must include arm64, minos sane, `codesign --verify --strict` must pass.
    * Every undefined non-weak symbol of the plugin must resolve from the images it will
      actually see at `dlopen` time:
        - symbols bound to a named library (`(from libSystem)`, `(from libc++)`, frameworks)
          are checked with `dlsym` in a child process that has exactly those libraries loaded;
        - flat-namespace symbols (`(dynamically looked up)`, i.e. `-undefined dynamic_lookup`)
          are looked up in the main executable, RED4ext.dylib and the plugins that loaded
          *before* this one in the real `red4ext/logs/` load order, then in the system
          libraries the plugin links.
    * A symbol that is only exported by an image loaded *later* is reported as such: it is
      not available at this plugin's `dlopen` and the plugin fails to load, exactly like
      `_tweakxl_rtti_async_id` does today.

layer 2 — real `dlopen` in a forked child with a timeout (informational, never a proxy)
    Loads loader -> earlier plugins -> plugin, reports `loaded` / `dlerror: <text>` /
    `crash: signal N` / `timeout`. This process has no engine, so a crash in a plugin's
    static initializer is expected and says nothing about the game. Engine globals
    (MacGameBase, RTTI pointers, ...) are **never** faked here: a wrong value would produce
    a crash that looks like a real defect. No plugin entry point (`Main`, `Supports`) is
    called either — there is no engine to hand it.

Exit status: 0 = layer 1 PASS for every plugin checked, 1 = layer 1 FAIL, 2 = usage/IO error.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
HOST_SRC = REPO / "tools" / "loader_probe" / "loader_host.c"

DEFAULT_GAME = (os.environ.get("GAME") or os.environ.get("CP2077_GAME")
                or "/Users/Shared/Epic Games/Cyberpunk2077")
GAME_DIR = Path(DEFAULT_GAME)
GAME_EXE = GAME_DIR / "Cyberpunk2077.app" / "Contents" / "MacOS" / "Cyberpunk2077"
RED4EXT = GAME_DIR / "red4ext" / "RED4ext.dylib"
PLUGINS_DIR = GAME_DIR / "red4ext" / "plugins"
LOGS_DIR = GAME_DIR / "red4ext" / "logs"

DEFAULT_DYLIBS = [
    REPO / "out" / "Codeware.working.dylib",
    REPO / "out" / "CET.working.dylib",
    REPO / "out" / "modsettings-build" / "mod_settings.dylib",
]

SYSTEM_LIB_SPECS = {
    "libSystem": ["libSystem.B.dylib", "/usr/lib/libSystem.B.dylib"],
    "libc++": ["libc++.1.dylib", "/usr/lib/libc++.1.dylib"],
    "libobjc": ["libobjc.A.dylib", "/usr/lib/libobjc.A.dylib"],
    "libsqlite3": ["libsqlite3.dylib", "/usr/lib/libsqlite3.dylib"],
    "libz": ["libz.1.dylib", "/usr/lib/libz.1.dylib"],
    "libbz2": ["libbz2.1.0.dylib", "/usr/lib/libbz2.1.0.dylib"],
}

# Symbols the dynamic linker itself provides. dlsym() cannot see them, so they must not be
# reported as unresolved (dyld_stub_binder is in every lazy-binding dylib).
DYLD_PROVIDED = {"dyld_stub_binder", "___dso_handle", "__mh_execute_header", "___dso_handle"}

# Local file-name conventions that differ from the display name RED4ext logs
# (e.g. CET's dylib is cyber_engine_tweaks.dylib).
SLOT_ALIASES = {
    "cet": "cyber_engine_tweaks",
    "modsettings": "mod_settings",
}

# Directories searched for a "who declares this symbol" hint. Bounded on purpose.
HINT_DIRS = ["porting", "upstream", "docs"]


def rel(p) -> str:
    try:
        p = Path(p).resolve()
        return str(p.relative_to(REPO))
    except Exception:
        return str(p)


def run(cmd, timeout=180, cwd=None):
    """Run a command, return (rc, stdout, stderr). rc is None on timeout."""
    try:
        cp = subprocess.run(
            [str(c) for c in cmd],
            capture_output=True,
            text=True,
            errors="replace",
            timeout=timeout,
            cwd=str(cwd) if cwd else None,
        )
        return cp.returncode, cp.stdout, cp.stderr
    except subprocess.TimeoutExpired as e:
        return None, (e.stdout or "") if isinstance(e.stdout, str) else "", "timeout"


def sha256_head(path, n=16):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()[:n]


# --------------------------------------------------------------------------------------
# Mach-O facts (lief for headers, nm for the symbol tables — lief 0.12.3 cannot read
# DYLD_EXPORTS_TRIE, which is what RED4ext.dylib and the game binary use)
# --------------------------------------------------------------------------------------
def macho_info(path):
    info = {"path": str(path), "exists": Path(path).is_file()}
    if not info["exists"]:
        info["error"] = "file not found"
        return info
    info["size"] = Path(path).stat().st_size
    try:
        import lief
        fat = lief.MachO.parse(str(path))
        slices = list(fat)
        info["slices"] = []
        for b in slices:
            bv = b.build_version if getattr(b, "has_build_version", False) else None
            info["slices"].append(
                {
                    "cpu_type": str(b.header.cpu_type).split(".")[-1],
                    "cpu_subtype": int(getattr(b.header, "cpu_subtype", 0)),
                    "file_type": str(b.header.file_type).split(".")[-1],
                    "minos": list(bv.minos) if bv else None,
                    "sdk": list(bv.sdk) if bv else None,
                    "platform": str(bv.platform).split(".")[-1] if bv else None,
                    "flags": int(b.header.flags),
                }
            )
        info["arm64"] = any(s["cpu_type"] == "ARM64" for s in info["slices"])
        arm = next((s for s in info["slices"] if s["cpu_type"] == "ARM64"), None)
        s = arm or (info["slices"][0] if info["slices"] else None)
        if s:
            info["file_type"] = s["file_type"]
            info["minos"] = s["minos"]
            info["sdk"] = s["sdk"]
            info["platform"] = s["platform"]
    except Exception as e:  # pragma: no cover - lief missing/broken
        info["error"] = f"lief: {e}"
        rc, out, _ = run(["file", "-b", path])
        if rc == 0:
            info["file"] = out.strip()
            info["arm64"] = "arm64" in out
    return info


_UNDEF_RE = re.compile(r"^\(undefined\)\s+(.*)$")


def nm_undefined(path):
    """Undefined symbols with binding kind, from `nm -m -arch arm64`.

    Returns list of {symbol, weak, binding} where binding is 'flat' for
    '(dynamically looked up)' and a library name for '(from libX)'.
    """
    rc, out, err = run(["nm", "-m", "-arch", "arm64", str(path)], timeout=300)
    if rc != 0:
        return None, f"nm failed rc={rc}: {err.strip()[:400]}"
    syms = []
    for line in out.splitlines():
        m = _UNDEF_RE.match(line.strip())
        if not m:
            continue
        toks = m.group(1).split()
        if not toks:
            continue
        # forms: "external _sym (from libX)" | "external _sym (dynamically looked up)"
        #        "weak external _sym (from libX)" | "external _sym"
        # The annotation may span several tokens ("(from libc++)"); everything from the
        # first token that opens a parenthesis belongs to it.
        open_i = next((i for i, t in enumerate(toks) if t.startswith("(")), len(toks))
        annotation = " ".join(toks[open_i:]) if open_i < len(toks) else ""
        head = toks[:open_i]
        if len(head) < 2:
            continue
        symbol = head[-1]
        attrs = head[:-1]
        binding = "flat"
        if annotation:
            inner = annotation.strip().lstrip("(").rstrip(")").strip()
            if inner.startswith("from "):
                binding = inner[5:].strip()
            elif inner == "dynamically looked up":
                binding = "flat"
            else:
                binding = f"?{inner}"
        weak = any("weak" in a for a in attrs)
        syms.append({"symbol": symbol, "weak": weak, "binding": binding})
    return syms, None


def nm_exports(path):
    rc, out, err = run(["nm", "-gU", "-arch", "arm64", str(path)], timeout=300)
    if rc != 0:
        return set(), f"nm failed rc={rc}: {err.strip()[:400]}"
    names = set()
    for line in out.splitlines():
        parts = line.split()
        if len(parts) >= 3 and re.fullmatch(r"[0-9a-fA-F]+", parts[0]):
            names.add(parts[2])
        elif len(parts) == 2 and parts[0] in ("U", "u"):
            continue
    return names, None


def otool_dylibs(path):
    rc, out, _ = run(["otool", "-L", str(path)])
    if rc != 0:
        return []
    deps = []
    for line in out.splitlines()[1:]:
        line = line.strip()
        if not line:
            continue
        name = line.split(" (compatibility")[0].strip()
        if name:
            deps.append(name)
    return deps


def codesign_info(path):
    rc, out, err = run(["codesign", "--verify", "--strict", str(path)], timeout=120)
    res = {"verify_rc": rc, "verify_stderr": (err or out).strip()[:2000], "valid": rc == 0}
    rc2, out2, err2 = run(["codesign", "-dv", str(path)], timeout=120)
    meta = {}
    for line in (out2 + err2).splitlines():
        if "=" in line:
            k, _, v = line.partition("=")
            meta[k.strip()] = v.strip()
    res["info"] = meta
    res["adhoc"] = "adhoc" in meta.get("Signature", "").lower()
    res["flags"] = meta.get("CodeDirectory", "")
    res["identifier"] = meta.get("Identifier")
    res["cdhash"] = meta.get("CDHash")
    if not res["valid"]:
        # distinguish "unsigned" from "signature broken by a patched page"
        rc3, o3, e3 = run(["codesign", "-dv", str(path)], timeout=120)
        if "code object is not signed at all" in (e3 + o3):
            res["reason"] = "not signed at all"
        else:
            res["reason"] = (err or "").strip()[:500] or "codesign --verify failed"
    return res


# --------------------------------------------------------------------------------------
# Real load order, from the RED4ext log
# --------------------------------------------------------------------------------------
def newest_log(logs_dir=LOGS_DIR):
    if not Path(logs_dir).is_dir():
        return None
    logs = sorted(Path(logs_dir).glob("red4ext-*.log"), key=lambda p: p.stat().st_mtime)
    return logs[-1] if logs else None


_LOADING_RE = re.compile(r"Loading plugin from '(.+?)'")
_LOADED_RE = re.compile(r"\[RED4ext\] (.+?) \(version: ")
_FAILED_RE = re.compile(r"Could not load plugin '(.+?)'\. Error: '(.*)'")


def parse_load_order(logpath):
    """Ordered plugin load attempts from a RED4ext log.

    Returns {"log": path, "entries": [{order,path,name,status,error}], "loaded_count": N}
    """
    out = {"log": str(logpath) if logpath else None, "entries": [], "loaded_count": None}
    if not logpath or not Path(logpath).is_file():
        out["error"] = "no log"
        return out
    pending = None
    entries = []
    for line in Path(logpath).read_text(errors="replace").splitlines():
        m = _LOADING_RE.search(line)
        if m:
            pending = m.group(1)
            continue
        if pending is None:
            continue
        m = _FAILED_RE.search(line)
        if m:
            entries.append({"path": pending, "name": m.group(1), "status": "failed", "error": m.group(2)})
            pending = None
            continue
        if " has been loaded" in line:
            m = _LOADED_RE.search(line)
            name = m.group(1) if m else Path(pending).parent.name
            entries.append({"path": pending, "name": name, "status": "loaded", "error": None})
            pending = None
            continue
    for i, e in enumerate(entries):
        e["order"] = i + 1
        e["exists"] = Path(e["path"]).is_file()
    m = re.search(r"(\d+) plugin\(s\) loaded", Path(logpath).read_text(errors="replace"))
    out["loaded_count"] = int(m.group(1)) if m else None
    out["entries"] = entries
    return out


# --------------------------------------------------------------------------------------
# Child-process probes (compiled once into out/loadcheck/bin/)
# --------------------------------------------------------------------------------------
def host_binary(outdir):
    src = HOST_SRC
    bindir = Path(outdir) / "bin"
    bindir.mkdir(parents=True, exist_ok=True)
    exe = bindir / "loader_host"
    if not src.is_file():
        return None, f"missing host source {src}"
    if exe.is_file() and exe.stat().st_mtime >= src.stat().st_mtime:
        return exe, None
    cc = shutil.which("clang") or shutil.which("cc")
    if not cc:
        return None, "no clang/cc to build the loader host"
    rc, out, err = run([cc, "-O1", "-Wall", "-o", str(exe), str(src)], timeout=180)
    if rc != 0:
        return None, f"host build failed rc={rc}: {(err or out).strip()[:800]}"
    return exe, None


def dlopen_probe(exe, images, flags, timeout):
    """One dlopen pass in a child process. Informational only."""
    if not exe:
        return {"outcome": "skipped", "detail": "no host binary"}
    cmd = [str(exe), "probe", flags] + [str(i) for i in images]
    t0 = time.time()
    try:
        cp = subprocess.run(cmd, capture_output=True, text=True, errors="replace", timeout=timeout)
        elapsed = round(time.time() - t0, 3)
        records = []
        for line in cp.stdout.splitlines():
            if line.startswith("#"):
                continue
            parts = line.split("\t")
            if len(parts) >= 4 and parts[0] == "R":
                records.append({"image": parts[1], "status": parts[2], "detail": parts[3]})
        if cp.returncode < 0:
            outcome = f"crash: signal {-cp.returncode}"
            detail = f"child died from signal {-cp.returncode}"
        elif cp.returncode == 3:
            err = next((r["detail"] for r in records if r["status"] == "DLERROR"), "")
            outcome = "dlerror"
            detail = err
        elif cp.returncode == 0:
            outcome = "loaded"
            detail = "all images dlopen()ed; no entry point called"
        else:
            outcome = f"exit-{cp.returncode}"
            detail = (cp.stderr or "").strip()[:500]
    except subprocess.TimeoutExpired as e:
        elapsed = round(time.time() - t0, 3)
        records = []
        out = e.stdout if isinstance(e.stdout, str) else (e.stdout or b"").decode("utf-8", "replace")
        for line in (out or "").splitlines():
            if line.startswith("#"):
                continue
            parts = line.split("\t")
            if len(parts) >= 4 and parts[0] == "R":
                records.append({"image": parts[1], "status": parts[2], "detail": parts[3]})
        outcome = "timeout"
        detail = f"killed after {timeout}s"
    return {
        "outcome": outcome,
        "detail": detail,
        "flags": flags,
        "images": [str(i) for i in images],
        "records": records,
        "elapsed_s": elapsed,
    }


def spec_candidates(libname, plugin_dir, plugins_dir):
    if libname in SYSTEM_LIB_SPECS:
        return SYSTEM_LIB_SPECS[libname]
    cands = []
    if libname.startswith("@rpath/") or libname.startswith("@loader_path/"):
        base = libname.split("/", 1)[1]
        cands += [str(Path(plugin_dir) / base), str(Path(plugins_dir) / base)]
        cands += [libname]
        return cands
    if libname.endswith(".dylib") or "/" in libname:
        cands.append(libname)
        if not libname.startswith("/"):
            cands.append(f"/usr/lib/{libname}")
        return cands
    cands += [
        f"/System/Library/Frameworks/{libname}.framework/{libname}",
        f"/System/Library/Frameworks/{libname}.framework/Versions/C/{libname}",
        f"/usr/lib/lib{libname}.dylib",
    ]
    return cands


def dlsym_check(exe, lib_groups, symbols, workdir, tag, timeout):
    """Ask a child process (with only the given libraries loaded) whether the OS provides
    each symbol. Returns ({symbol: bool}, meta)."""
    if not exe or not symbols:
        return {}, {"skipped": True}
    workdir = Path(workdir)
    workdir.mkdir(parents=True, exist_ok=True)
    libs_file = workdir / f"libs-{tag}.txt"
    syms_file = workdir / f"syms-{tag}.txt"
    libs_file.write_text("".join(f"{name}\t{'|'.join(specs)}\n" for name, specs in lib_groups.items()))
    syms_file.write_text("\n".join(sorted(symbols)) + "\n")
    cp = None
    try:
        cp = subprocess.run(
            [str(exe), "check", str(libs_file), str(syms_file)],
            capture_output=True, text=True, errors="replace", timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return {}, {"error": "dlsym check timed out"}
    found = {}
    libs = {}
    for line in cp.stdout.splitlines():
        parts = line.split("\t")
        if parts[0] == "L" and len(parts) >= 4:
            libs[parts[1]] = {"status": parts[2], "spec": parts[3]}
        elif parts[0] == "S" and len(parts) >= 3:
            found[parts[1]] = parts[2] == "FOUND"
    meta = {"rc": cp.returncode, "libs": libs, "stderr": (cp.stderr or "").strip()[:400]}
    if cp.returncode != 0:
        meta["error"] = f"host exit {cp.returncode}"
    return found, meta


# --------------------------------------------------------------------------------------
# Provider hints: who declares / defines a symbol we could not resolve
# --------------------------------------------------------------------------------------
def hidden_definitions(symbols, images):
    """Find images that define a symbol as a *local/hidden* symbol.

    A hidden definition (`t`/`d`/`s` in nm) is real code in that image but invisible to the
    dynamic linker, so it can never satisfy another image's undefined symbol. Useful when the
    same name is declared in a shared SDK header but every plugin is expected to compile its
    own copy.
    """
    out = {}
    if not symbols:
        return out
    want = set(symbols)
    for name, path in images:
        rc, o, _ = run(["nm", "-a", "-arch", "arm64", str(path)], timeout=300)
        if rc != 0:
            continue
        for line in o.splitlines():
            parts = line.split()
            if len(parts) >= 3 and parts[1] in ("t", "d", "s", "b") and parts[2] in want:
                bucket = out.setdefault(parts[2], [])
                if not any(b["image"] == name for b in bucket):
                    bucket.append({"image": name, "nm_type": parts[1]})
    return out

def provider_hints(symbols, timeout=20):
    """One bounded textual search for declarations/definitions of several symbols.

    Returns {symbol: [{"file","line","text"}]}. Purely a hint: it says where the name is
    declared in this checkout, not that the plugin should link there.
    """
    out = {}
    if not shutil.which("rg") or not symbols:
        return out
    dirs = [str(REPO / d) for d in HINT_DIRS if (REPO / d).is_dir()]
    if not dirs:
        return out
    bares = {}
    for sym in symbols:
        bare = sym[1:] if sym.startswith("_") else sym
        if len(bare) >= 6:
            bares[sym] = bare
    if not bares:
        return out
    cmd = ["rg", "-n", "--no-heading", "-F", "--max-columns", "300"]
    for bare in bares.values():
        cmd += ["-e", bare]
    cmd += dirs
    try:
        cp = subprocess.run(cmd, capture_output=True, text=True, errors="replace", timeout=timeout)
    except subprocess.TimeoutExpired:
        return {"__error__": "hint search timed out"}
    for line in (cp.stdout or "").splitlines():
        parts = line.split(":", 2)
        if len(parts) < 3:
            continue
        path, lineno, text = parts
        for sym, bare in bares.items():
            if bare in text:
                bucket = out.setdefault(sym, [])
                if len(bucket) < 4:
                    bucket.append({"file": rel(Path(path)),
                                   "line": int(lineno) if lineno.isdigit() else None,
                                   "text": text.strip()[:240]})
                break
    return out


# --------------------------------------------------------------------------------------
# Per-plugin analysis
# --------------------------------------------------------------------------------------
def derive_slot(plugin_path, order):
    """Which log slot does this file occupy?"""
    base = Path(plugin_path).name
    for e in order.get("entries", []):
        if Path(e["path"]).name == base:
            return e, False
    stem = Path(plugin_path).stem.split(".")[0]
    for e in order.get("entries", []):
        if Path(e["path"]).stem.split(".")[0] == stem:
            return e, True
    alias = SLOT_ALIASES.get(stem.lower())
    if alias:
        for e in order.get("entries", []):
            if Path(e["path"]).stem.split(".")[0].lower() == alias:
                return e, True
    return None, True


def analyze(plugin_path, args, export_cache):
    plugin_path = Path(plugin_path).resolve()
    res = {
        "plugin": rel(plugin_path),
        "plugin_path": str(plugin_path),
        "generated": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "checks": [],
        "undefined_summary": {},
        "unresolved": [],
        "layer1": {"verdict": "UNKNOWN"},
        "layer2": {},
        "notes": [],
    }
    if not plugin_path.is_file():
        res["error"] = "file not found"
        res["layer1"]["verdict"] = "FAIL"
        res["checks"].append({"name": "file", "status": "FAIL", "detail": "file not found"})
        return res
    res["sha256_head"] = sha256_head(plugin_path)

    # ---------- header checks ----------
    info = macho_info(plugin_path)
    res["macho"] = info
    if info.get("error") and "arm64" not in info:
        res["checks"].append({"name": "arch", "status": "FAIL", "detail": info["error"]})
    else:
        ok = bool(info.get("arm64"))
        res["checks"].append({
            "name": "arch",
            "status": "PASS" if ok else "FAIL",
            "detail": f"{info.get('file_type', '?')}, slices="
                      + ",".join(s["cpu_type"] for s in info.get("slices", []))
                      + ("" if ok else " — no arm64 slice, cannot load on this machine"),
        })

    game_info = export_cache.get("__gameinfo__")
    if game_info is None:
        game_info = macho_info(GAME_EXE)
        export_cache["__gameinfo__"] = game_info
    host_ver = platform.mac_ver()[0]
    host_t = tuple(int(x) for x in host_ver.split(".") if x.isdigit())
    host_t = (host_t + (0, 0, 0))[:3]
    pminos = tuple((tuple(info.get("minos") or []) + (0, 0, 0))[:3]) if info.get("minos") else ()
    gminos = tuple((tuple(game_info.get("minos") or []) + (0, 0, 0))[:3]) if game_info.get("minos") else ()
    minos_ok = True
    detail = f"plugin minos {'.'.join(map(str, pminos)) or '?'}"
    if gminos:
        detail += f" / game minos {'.'.join(map(str, gminos))}"
    detail += f" / host macOS {host_ver}"
    if pminos and host_t and pminos > host_t:
        minos_ok = False
        detail += " — plugin requires a newer OS than this machine"
    res["checks"].append({"name": "minos", "status": "PASS" if minos_ok else "FAIL", "detail": detail})
    if pminos and gminos and pminos > gminos:
        res["notes"].append(
            "plugin minos " + ".".join(map(str, pminos)) + " is higher than the game binary's "
            + ".".join(map(str, gminos)) + " (loads fine on a newer OS)"
        )

    cs = codesign_info(plugin_path)
    res["codesign"] = cs
    res["checks"].append({
        "name": "codesign",
        "status": "PASS" if cs["valid"] else "FAIL",
        "detail": ("adhoc" if cs["adhoc"] else "signed") + f", identifier={cs.get('identifier')}"
                  + ("" if cs["valid"] else f" — {cs.get('reason', 'verification failed')}"),
    })

    # ---------- load order ----------
    order = export_cache.get("__order__")
    if order is None:
        order = parse_load_order(args.log)
        export_cache["__order__"] = order
    res["load_order"] = {
        "log": rel(order["log"]) if order.get("log") else None,
        "entries": order.get("entries", []),
        "loaded_count": order.get("loaded_count"),
    }
    slot, inferred = derive_slot(plugin_path, order)
    res["slot"] = {
        "position": (slot or {}).get("order"),
        "name": (slot or {}).get("name"),
        "status": (slot or {}).get("status"),
        "error": (slot or {}).get("error"),
        "inferred": inferred,
    }
    if slot is None:
        res["notes"].append(
            "plugin does not appear in the RED4ext log; assuming it loads after every plugin "
            "currently in the log (inferred position, not an observed fact)"
        )
    elif inferred:
        res["notes"].append(
            f"matched to log slot #{slot['order']} ({Path(slot['path']).name}) by name stem, "
            "not by exact path — the file under test is a different build"
        )

    # ---------- image chain ----------
    chain_before, chain_after = [], []
    pos = (slot or {}).get("order")
    for e in order.get("entries", []):
        if Path(e["path"]).name == plugin_path.name:
            continue
        if slot is not None and e["order"] == slot["order"]:
            continue  # the slot this file replaces: it is neither before nor after itself
        if e["status"] != "loaded" or not e["exists"]:
            continue
        if pos is None or e["order"] < pos:
            chain_before.append(e)
        else:
            chain_after.append(e)
    images_before = []
    if Path(RED4EXT).is_file():
        images_before.append(("RED4ext.dylib", Path(RED4EXT)))
    images_before += [(Path(e["path"]).name, Path(e["path"])) for e in chain_before]
    images_after = [(Path(e["path"]).name, Path(e["path"])) for e in chain_after]
    res["images"] = {
        "before": [n for n, _ in images_before],
        "after_plugin": [n for n, _ in images_after],
        "main_executable": rel(GAME_EXE) if GAME_EXE.is_file() else None,
    }

    def exports(p):
        key = str(p)
        if key not in export_cache:
            export_cache[key] = nm_exports(p)
        return export_cache[key]

    # ---------- undefined symbols ----------
    syms, err = nm_undefined(plugin_path)
    if syms is None:
        res["checks"].append({"name": "undefined-symbols", "status": "FAIL", "detail": err})
        res["layer1"]["verdict"] = "FAIL"
        return res

    deps = otool_dylibs(plugin_path)
    res["dylibs"] = deps

    # Group A: two-level bindings to named libraries.
    two_level = {}
    for s in syms:
        if s["weak"] or s["binding"] == "flat":
            continue
        two_level.setdefault(s["binding"], set()).add(s["symbol"])
    lib_groups = {name: spec_candidates(name, plugin_path.parent, args.plugins_dir) for name in two_level}

    # Group B: flat-namespace symbols, grouped by where they might come from.
    flat = [s for s in syms if s["binding"] == "flat" and not s["weak"]]
    exe_exports = set()
    if GAME_EXE.is_file():
        exe_exports, _ = exports(GAME_EXE)
    flat_found_in = {}
    for name, path in images_before:
        ex, exerr = exports(path)
        for s in flat:
            if s["symbol"] in ex:
                flat_found_in.setdefault(s["symbol"], []).append({"image": name, "order": "before"})
    for name, path in images_after:
        ex, exerr = exports(path)
        for s in flat:
            if s["symbol"] in ex:
                flat_found_in.setdefault(s["symbol"], []).append({"image": name, "order": "after"})
    for s in flat:
        if s["symbol"] in exe_exports:
            flat_found_in.setdefault(s["symbol"], []).insert(0, {"image": "main-executable", "order": "before"})

    # Flat symbols nobody in the plugin chain provides may still be OS symbols (a flat
    # lookup searches the whole global scope, which includes the process's system libs).
    flat_left = [s["symbol"] for s in flat if not any(h["order"] == "before" for h in flat_found_in.get(s["symbol"], []))]
    sysspecs = {"libSystem": SYSTEM_LIB_SPECS["libSystem"]}
    for d in deps:
        nm = Path(d).name
        if nm.endswith(".dylib"):
            key = re.sub(r"^lib(.*?)(\.[\d.]+)?\.dylib$", r"lib\1", nm) or nm
            sysspecs.setdefault(key, spec_candidates(nm, plugin_path.parent, args.plugins_dir))
    flat_sys_found, flat_sys_meta = ({}, {"skipped": True})
    if flat_left and not args.skip_system_check:
        flat_sys_found, flat_sys_meta = dlsym_check(
            args._host, sysspecs, flat_left, args._workdir, "flat", args.timeout
        )

    two_level_found, two_level_meta = ({}, {"skipped": True})
    if two_level and not args.skip_system_check:
        all_syms = set().union(*two_level.values())
        two_level_found, two_level_meta = dlsym_check(
            args._host, lib_groups, all_syms, args._workdir, "twolevel", args.timeout
        )

    records = []
    unresolved = []
    for s in syms:
        rec = {"symbol": s["symbol"], "weak": s["weak"], "binding": s["binding"]}
        if s["weak"]:
            rec.update(status="weak-undefined", note="weak import: may bind to null; not a load failure")
        elif s["symbol"] in DYLD_PROVIDED:
            rec.update(status="dyld-provided",
                       note="supplied by dyld itself, not visible to dlsym()")
        elif s["binding"] != "flat":
            if args.skip_system_check or two_level_meta.get("skipped"):
                rec.update(status="unverified-system",
                           note=f"bound to {s['binding']} at link time; runtime existence not checked")
            elif two_level_found.get(s["symbol"]) is True:
                rec.update(status=f"system:{s['binding']}")
            elif two_level_found.get(s["symbol"]) is False:
                rec.update(status="UNRESOLVED",
                           note=f"bound to {s['binding']} but dlsym found no such symbol")
                unresolved.append(rec)
            else:
                rec.update(status="unverified-system", note="dlsym probe returned no answer")
        else:
            before = [h for h in flat_found_in.get(s["symbol"], []) if h["order"] == "before"]
            after = [h for h in flat_found_in.get(s["symbol"], []) if h["order"] == "after"]
            if before:
                rec.update(status=f"resolved:{before[0]['image']}", provider=before[0]["image"])
            elif flat_sys_found.get(s["symbol"]) is True:
                rec.update(status="resolved:system-library",
                           note="provided by an OS library the plugin links or that is already loaded")
            elif after:
                rec.update(
                    status="UNRESOLVED",
                    provider=after[0]["image"],
                    note=f"defined in {after[0]['image']}, which loads AFTER this plugin — "
                         "not in the flat namespace at dlopen time",
                )
                unresolved.append(rec)
            elif flat_sys_found.get(s["symbol"]) is False:
                rec.update(status="UNRESOLVED",
                           note="flat-namespace lookup: no image in the load chain and no linked "
                                "system library exports this symbol")
                unresolved.append(rec)
            else:
                rec.update(status="UNRESOLVED",
                           note="flat-namespace lookup: no image in the load chain exports this symbol "
                                "(system check skipped)")
                unresolved.append(rec)
        records.append(rec)

    flat_unresolved = [r for r in unresolved if r["binding"] == "flat"]
    if flat_unresolved:
        hidden_map = hidden_definitions(
            [r["symbol"] for r in flat_unresolved],
            images_before + images_after,
        )
        for rec in flat_unresolved:
            if hidden_map.get(rec["symbol"]):
                rec["defined_hidden_in"] = hidden_map[rec["symbol"]]
        if hidden_map:
            res["hidden_definition_note"] = (
                "some unresolved names exist in other images as *hidden* (local) symbols: they "
                "are compiled into those images but invisible to the dynamic linker, so they can "
                "never satisfy another plugin. The declaring plugin must compile its own copy."
            )
    if unresolved and args.hints:
        hint_map = provider_hints([r["symbol"] for r in unresolved])
        hint_note = hint_map.pop("__error__", None) if isinstance(hint_map, dict) else None
        for rec in unresolved:
            hits = hint_map.get(rec["symbol"])
            if hits:
                rec["declared_in"] = hits
            prefix = re.match(r"^_([a-z0-9]+)_", rec["symbol"])
            if prefix:
                rec["name_prefix"] = prefix.group(1)
        if hint_note:
            res["notes"].append(hint_note)
    for rec in unresolved:
        if rec.get("provider") and not rec.get("note"):
            rec["note"] = f"defined in {rec['provider']}, loaded later"

    counts = {}
    for rec in records:
        key = rec["status"].split(":")[0]
        counts[key] = counts.get(key, 0) + 1
    res["undefined_summary"] = {
        "total": len(records),
        "weak": sum(1 for r in records if r["weak"]),
        "by_status": counts,
        "system_probe": {k: v for k, v in two_level_meta.items() if k != "libs"},
        "system_libs": two_level_meta.get("libs", {}),
        "flat_system_probe": flat_sys_meta,
    }
    unresolved.sort(key=lambda r: r["symbol"])
    records.sort(key=lambda r: r["symbol"])
    res["unresolved"] = unresolved
    res["undefined"] = records
    status = "FAIL" if unresolved else "PASS"
    unverified = sum(1 for r in records if r["status"] == "unverified-system")
    res["checks"].append({
        "name": "undefined-symbols",
        "status": status,
        "detail": f"{len(records)} undefined ({sum(1 for r in records if r['weak'])} weak, "
                  f"{len([r for r in records if r['binding'] == 'flat'])} flat-namespace), "
                  f"{len(unresolved)} unresolved non-weak"
                  + (f", {unverified} NOT verified (system probe skipped)" if unverified else ""),
    })

    # ---------- layer 1 verdict ----------
    res["layer1"]["verdict"] = "FAIL" if any(c["status"] == "FAIL" for c in res["checks"]) else "PASS"
    res["layer1"]["checks"] = res["checks"]

    # ---------- layer 2: informational dlopen ----------
    if args.skip_dlopen:
        res["layer2"] = {"attempted": False, "reason": "disabled by --skip-dlopen"}
        return res
    probes = []
    for flags in args.flags:
        probes.append({
            "chain": "target-only",
            "images": [str(plugin_path)],
            **dlopen_probe(args._host, [plugin_path], flags, args.timeout),
        })
        chain = [p for _, p in images_before if Path(p).is_file()] + [plugin_path]
        probes.append({
            "chain": "loader-chain",
            "images": [str(p) for p in chain],
            **dlopen_probe(args._host, chain, flags, args.timeout),
        })
    res["layer2"] = {
        "attempted": True,
        "host": rel(args._host) if args._host else None,
        "engine_globals_faked": False,
        "entry_points_called": False,
        "note": "informational only: this child has no engine; a crash here is not a plugin defect",
        "probes": probes,
    }
    return res


# --------------------------------------------------------------------------------------
# Rendering
# --------------------------------------------------------------------------------------
def render(res, verbose=False):
    L = []
    L.append(f"plugin: {res['plugin']}")
    if res.get("sha256_head"):
        L.append(f"sha256[:16]: {res['sha256_head']}")
    l1 = res.get("layer1", {})
    L.append(f"LAYER 1 (authoritative, static): {l1.get('verdict')}")
    for c in res.get("checks", []):
        L.append(f"  {c['name']:<18} {c['status']:<5} {c['detail']}")
    if res.get("dylibs"):
        L.append(f"  {'dylibs':<18} {'-':<5} {', '.join(res['dylibs'])}")
    slot = res.get("slot", {})
    lo = res.get("load_order", {})
    L.append(f"  {'load order':<18} {'-':<5} log={lo.get('log')} slot=#{slot.get('position')} "
             f"({slot.get('name')}, {slot.get('status')})"
             + ("  [inferred]" if slot.get("inferred") else ""))
    imgs = res.get("images", {})
    if imgs:
        L.append(f"  {'images before':<18} {'-':<5} {', '.join(imgs.get('before', [])) or '(none)'}")
        L.append(f"  {'images after':<18} {'-':<5} {', '.join(imgs.get('after_plugin', [])) or '(none)'}")
    summ = res.get("undefined_summary") or {}
    if summ:
        L.append(f"  symbols: {summ.get('total')} undefined — " +
                 ", ".join(f"{k}={v}" for k, v in sorted(summ.get("by_status", {}).items())))
    if res.get("unresolved"):
        L.append("  UNRESOLVED non-weak symbols:")
        for r in res["unresolved"]:
            L.append(f"    - {r['symbol']}  [{r['binding']}]")
            if r.get("provider"):
                L.append(f"        defined in: {r['provider']}")
            if r.get("note"):
                L.append(f"        note: {r['note']}")
            for h in r.get("defined_hidden_in", []):
                L.append(f"        also defined HIDDEN in {h['image']} (nm type '{h['nm_type']}') "
                         "— hidden symbols cannot satisfy another image")
            if r.get("name_prefix"):
                L.append(f"        name prefix suggests provider: '{r['name_prefix']}_*'")
            for h in r.get("declared_in", []):
                L.append(f"        declared at: {h['file']}:{h['line']}  {h['text']}")
    flats = [r for r in res.get("undefined", []) if r["binding"] == "flat" and not r["weak"]]
    if flats:
        L.append("  flat-namespace symbols (resolved through the load chain at dlopen time):")
        for r in flats:
            where = r.get("provider") or r["status"]
            L.append(f"    {r['symbol']:<34} -> {where}")
    if verbose:
        L.append("  all undefined symbols:")
        for r in res.get("undefined", []):
            L.append(f"    {r['status']:<24} {r['symbol']}  ({r['binding']})")
    for n in res.get("notes", []):
        L.append(f"  note: {n}")

    l2 = res.get("layer2", {})
    if not l2.get("attempted"):
        L.append(f"LAYER 2 (informational, dlopen): skipped ({l2.get('reason')})")
    else:
        L.append("LAYER 2 (informational, real dlopen in a child process — never a FAIL signal):")
        for p in l2["probes"]:
            L.append(f"  {p['chain']:<12} flags={p['flags']:<5} -> {p['outcome']}  ({p['elapsed_s']}s)")
            if p["outcome"] != "loaded" and p.get("detail"):
                L.append(f"      {p['detail']}")
            for rec in p.get("records", []):
                if rec["status"] == "LOADED":
                    L.append(f"      loaded: {rec['image']}")
        L.append("  engine globals faked: no;   plugin entry points called: no")
    return "\n".join(L)


def main(argv=None):
    ap = argparse.ArgumentParser(
        description="Static link/load preflight for macOS arm64 RED4ext plugins (layer 1 = "
                    "authoritative, layer 2 dlopen = informational).",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="exit: 0 layer-1 PASS, 1 layer-1 FAIL, 2 usage/IO error",
    )
    ap.add_argument("--dylib", action="append", metavar="PATH",
                    help="plugin dylib to check (repeatable). Default: Codeware.working, "
                         "CET.working, modsettings-build/mod_settings")
    ap.add_argument("--plugins-dir", default=str(PLUGINS_DIR),
                    help=f"installed plugins directory (default: {PLUGINS_DIR})")
    ap.add_argument("--log", default=None,
                    help="RED4ext log to take the real load order from (default: newest)")
    ap.add_argument("--outdir", default=str(REPO / "out" / "loadcheck"),
                    help="where JSON/text artifacts go (default: out/loadcheck)")
    ap.add_argument("--timeout", type=float, default=10.0,
                    help="timeout in seconds for each dlopen probe child (default: 10)")
    ap.add_argument("--flags", default="0x9,0xa",
                    help="dlopen flag values to probe, comma separated (default 0x9,0xa: 0x9 is "
                         "the RTLD_LAZY|RTLD_GLOBAL value RED4ext actually passes, 0xa is RTLD_NOW)")
    ap.add_argument("--skip-dlopen", action="store_true", help="skip layer 2 entirely")
    ap.add_argument("--skip-system-check", action="store_true",
                    help="do not dlsym OS libraries (system-bound symbols become unverified)")
    ap.add_argument("--no-hints", dest="hints", action="store_false",
                    help="do not search the repo for declarations of unresolved symbols")
    ap.add_argument("--verbose", action="store_true", help="list every undefined symbol")
    ap.add_argument("--quiet", action="store_true", help="only write files, print the one-line verdict")
    args = ap.parse_args(argv)

    dylibs = [Path(d) for d in (args.dylib or [str(p) for p in DEFAULT_DYLIBS])]
    args.flags = [f.strip() for f in str(args.flags).split(",") if f.strip()]
    if args.log is None:
        lg = newest_log()
        args.log = str(lg) if lg else None
    outdir = Path(args.outdir)
    outdir.mkdir(parents=True, exist_ok=True)
    workdir = outdir / "work"
    args._workdir = workdir

    host, host_err = host_binary(outdir)
    args._host = host
    if host_err:
        print(f"warning: loader host unavailable ({host_err}); layer 2 will be skipped", file=sys.stderr)

    export_cache = {}
    results = []
    rc = 0
    for d in dylibs:
        r = analyze(d, args, export_cache)
        results.append(r)
        if r["layer1"]["verdict"] != "PASS":
            rc = 1
        stem = Path(d).stem
        jpath = outdir / f"{stem}.json"
        tpath = outdir / f"{stem}.txt"
        jpath.write_text(json.dumps(r, indent=2) + "\n")
        tpath.write_text(render(r, verbose=args.verbose) + "\n")
        if not args.quiet:
            print(render(r, verbose=args.verbose))
            print()

    summary = []
    for r in results:
        l2 = r.get("layer2", {})
        outcomes = ",".join(f"{p['chain']}@{p['flags']}={p['outcome']}" for p in l2.get("probes", [])) \
            if l2.get("attempted") else "skipped"
        summary.append(f"{r['plugin']}\tlayer1={r['layer1']['verdict']}\tlayer2={outcomes}")
    (outdir / "summary.txt").write_text("\n".join(summary) + "\n")
    if args.quiet:
        for s in summary:
            print(s)

    real_fail = any(r["layer1"]["verdict"] == "FAIL" and not r.get("error") for r in results)
    missing = [r for r in results if r.get("error")]
    if missing:
        print("error: " + "; ".join(f"{r['plugin']}: {r['error']}" for r in missing), file=sys.stderr)
        return 2
    return 0 if not real_fail else 1


if __name__ == "__main__":
    sys.exit(main())
