#!/usr/bin/env python3
"""Explain the last game run: what broke, what never took effect, and what changed since the run before.

Reads what a run leaves behind (loader, plugin, CET and launch logs, hookstats.json) plus the installed mod
files, and prints findings with their evidence. It writes only its own record under out/run-reports/, never
the game folder, so it can run after every launch.

  run_report.py                       the newest run, compared with the previous report
  run_report.py --terminal FILE       add terminal output saved from a launch outside the console
  run_report.py --json                machine-readable
  run_report.py --brief               one line, as the console shows it after a launch

The full text of the newest report is kept in out/run-reports/latest.txt.

Findings have a level: BROKEN (evidence of a failure), CHECK (worth a look, may be harmless), INFO.
"Not seen in the log" is never reported as broken: much of a mod loads only when the game needs it.
Exit code: 0 nothing BROKEN, 1 something is, 2 no run to report on.
"""

import argparse
import datetime
import glob
import hashlib
import json
import os
import re
import struct
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_GAME = os.environ.get("GAME") or os.environ.get("CP2077_GAME") or "/Users/Shared/Epic Games/Cyberpunk2077"
SCHEMA = "macwall.run_report.v1"
LEVELS = ("BROKEN", "CHECK", "INFO")
# Lines that look alarming and are known to be harmless on this build.
BENIGN = [
    (r"WorldWidgetComponent limit patch is Windows-only", "a Windows-only patch, skipped on purpose"),
    (r"has hash collision with", "TweakDB name collision in the game's own data"),
    (r"QuestPhase: phase merging is disabled", None),  # reported by the mod audit with the phases it affects
]
# Model files the game's own entities name and no archive has ever contained (checked in the vanilla ep1 archives).
SHIPPED_WITHOUT = {
    0x69C27E54F79F26E7: "base\\characters\\main_npc\\demo_vicky\\a0_001_wa__right_demo_vicky_lights.mesh",
    0x088AAA4D29355878: "base\\characters\\player\\pma\\e3\\feet\\s1_001_pma_shoe__converse\\"
                        "s1_001_pma_shoe__converse_lights.mesh",
}
FNV_PRIME, FNV_BASIS, MASK = 0x100000001B3, 0xCBF29CE484222325, 0xFFFFFFFFFFFFFFFF


def fnv1a64(text):
    value = FNV_BASIS
    for byte in text.encode():
        value = ((value ^ byte) * FNV_PRIME) & MASK
    return value


def read(path):
    try:
        return Path(path).read_text(errors="replace")
    except OSError:
        return ""


def newest(pattern):
    files = glob.glob(str(pattern))
    return max(files, key=os.path.getmtime) if files else None


def finding(level, title, evidence=(), source="", hint=""):
    return {"level": level, "title": title, "evidence": [str(e)[:300] for e in evidence][:12], "source": source,
            "hint": hint}


# ---------------------------------------------------------------- symbols

class Symbols:
    """Names for game offsets from the address database, and for plugin offsets from their symbol tables."""

    def __init__(self, game, root=ROOT):
        self.game, self.rows, self.plugins = Path(game), [], {}
        try:
            names = json.loads(read(Path(root) / "data/hash_names.json") or "{}")
            rows = json.loads(read(self.game / "red4ext/bin/x64/cyberpunk2077_addresses.json") or "{}")
        except ValueError:
            names, rows = {}, {}
        self.names = names
        for row in rows.get("Addresses", []):
            segment, offset = row["offset"].split(":")
            if segment == "1" and row["hash"] in names:
                self.rows.append((int(offset, 16), names[row["hash"]]))
        self.rows.sort()

    def game_offset(self, offset, limit=0x4000):
        """The closest known function at or before an offset. A guess unless the distance is small."""
        best = None
        for start, name in self.rows:
            if start > offset:
                break
            best = (start, name)
        if best and offset - best[0] <= limit:
            return f"at {best[1]}" if offset == best[0] else f"after {best[1]}+{offset - best[0]:#x}"
        return ""

    def plugin_offset(self, dylib, offset):
        if dylib not in self.plugins:
            path = next(iter(self.game.glob(f"red4ext/**/{dylib}")), None)
            table = []
            if path:
                out = subprocess.run(["nm", "-n", "-defined-only", str(path)], capture_output=True, text=True).stdout
                for line in out.splitlines():
                    parts = line.split(" ", 2)
                    if len(parts) == 3 and parts[1] in "tT" and parts[0]:
                        table.append((int(parts[0], 16), parts[2]))
            self.plugins[dylib] = table
        best = None
        for start, name in self.plugins[dylib]:
            if start > offset:
                break
            best = (start, name)
        if not best:
            return ""
        demangled = subprocess.run(["c++filt", "-_", best[1]], capture_output=True, text=True).stdout.strip()
        return f"{demangled or best[1]}+{offset - best[0]:#x}"


# ---------------------------------------------------------------- crash

def crash_findings(text, symbols, source):
    out = []
    for block in re.split(r"(?=^\[crash\] signal=)", text, flags=re.M)[1:]:
        lines = [l for l in block.splitlines() if l.startswith("[crash]")]
        head = re.search(r"signal=(\d+) code=(-?\d+) addr=(0x[0-9a-f]+)", lines[0])
        if not head:
            continue
        signal, address = int(head[1]), int(head[3], 16)
        evidence = [lines[0]]
        for line in lines[1:]:
            frame = re.search(r"#(\d+) .*?0x[0-9a-f]+ (\S+?)\+(0x[0-9a-f]+)", line)
            if frame:
                module, offset = frame[2], int(frame[3], 16)
                name = (symbols.game_offset(offset) if module == "Cyberpunk2077"
                        else symbols.plugin_offset(module, offset) if module.endswith(".dylib") else "")
                evidence.append(f"#{frame[1]} {module}+{offset:#x} {name}".rstrip())
        modules = [re.search(r"^#\d+ (\S+?)\+", e)[1] for e in evidence[1:]]
        plugins = [m for m in modules if m.endswith(".dylib") and not m.startswith(("libsystem", "libdispatch"))]
        kind = {11: "bad memory access", 10: "bus error", 6: "abort", 5: "trap", 4: "illegal instruction"}.get(signal)
        hints = []
        if address < 0x10000:
            hints.append(f"a missing object: something read field {address:#x} of a null pointer")
        elif near := decode_values([address]):
            hints.append("the bad address is close to the hash of " + near[0]
                         + ": a name was used as a pointer, so a struct layout is probably wrong")
        registers = [int(v, 16) for v in re.findall(r"\bx\d+=(0x[0-9a-f]+)", "\n".join(lines))]
        if known := decode_values(registers):
            hints.append("registers hold the names " + ", ".join(known))
        hints.append("plugin code on the stack: " + ", ".join(dict.fromkeys(plugins)) if plugins else
                     "no plugin code on the stack: the fault is inside the game, which does not clear the plugins")
        out.append(finding("BROKEN", f"the game crashed: signal {signal} ({kind or 'unknown'}) at {address:#x}",
                           evidence, source, "; ".join(hints)))
    return out


COMMON_NAMES = ["default", "None", "empty_appearance_default", "random", "root", "Component"]


def decode_values(values):
    known = {fnv1a64(n): n for n in COMMON_NAMES}
    return [f'"{name}"' for h, name in known.items() if any(abs(h - v) < 0x10000 for v in values)]


# ---------------------------------------------------------------- recorder

def names_in(module_text, symbols):
    """'module+0xoffset' with the function it belongs to, where known."""
    module, _, offset = module_text.partition("+")
    try:
        offset = int(offset, 16)
    except ValueError:
        return module_text
    name = (symbols.game_offset(offset) if module == "Cyberpunk2077"
            else symbols.plugin_offset(module, offset) if module.endswith(".dylib")
            and not module.startswith(("libsystem", "libdispatch", "libobjc", "libc++")) else "")
    return f"{module_text} {name}".rstrip()


def recorder_findings(text, symbols, paths, hooked, source, crash_known):
    """What macwall_recorder wrote about a session. `paths` maps resource hashes to names, `hooked` names the
    plugins that hook the code which puts characters together."""
    out = []

    def resources(block):
        hashes = re.findall(r"^\S* ?resource (0x[0-9a-f]+) ago_ms=(-?\d+)", block, re.M)[:12]
        return [f"loading {paths.get(int(h, 16), h)} {ago} ms before" for h, ago in hashes]

    crash = re.search(r"^crash signal=(\d+) code=(-?\d+) addr=(0x[0-9a-f]+).*?(?=^crash end|\Z)", text, re.M | re.S)
    if crash and not crash_known:
        lines = ["[crash] signal=%s code=%s addr=%s" % crash.group(1, 2, 3)]
        lines += [f"[crash] #{n} 0x0 {where}" for n, where in re.findall(r"^frame #(\d+) (\S+)", crash[0], re.M)]
        lines += ["[crash] regs " + r for r in re.findall(r"^regs (.*)$", crash[0], re.M)]
        found = crash_findings("\n".join(lines), symbols, source)
        for item in found:
            item["evidence"] = item["evidence"][:9] + resources(crash[0])[:3]
        out += found
    for match in re.finditer(r"^\S+ freeze no_frame_for_ms=(\d+).*?picture=1$(.*?)(?=^\S+ freeze end|\Z)", text, re.M | re.S):
        over = re.search(r"freeze over after (\d+) ms", text[match.end():])
        main = re.search(r'^thread 0 "[^"]*" (.*)$', match[2], re.M)
        stack = [names_in(w, symbols) for w in (main[1].split() if main else [])][:9]
        seconds = int(over[1]) // 1000 if over else int(match[1]) // 1000
        out.append(finding("CHECK" if over else "BROKEN",
                           f"the game stopped drawing for {seconds} s" + ("" if over else " and never came back"),
                           ["main thread: " + s for s in stack] + resources(match[2])[:3], source,
                           "a long loading step can look like this" if over else
                           "the main thread's stack shows what it was waiting for; all threads are in the session file"))
    damage = {}
    for kind, component, appearance, path, entity in re.findall(
            r"damage kind=(\w+) component=(.*?) appearance=(.*?) path=(0x[0-9a-f]+) entity=(0x[0-9a-f]+)", text):
        if kind == "missing_file" and int(path, 16) in SHIPPED_WITHOUT:
            continue
        shown = paths.get(int(path, 16), path)
        owner = paths.get(int(entity, 16), entity)
        damage.setdefault(kind, []).append(f"{component}: appearance {appearance}, path {shown}, on {owner}")
    for kind, title, level, hint in (
            ("name_over_path", "part(s) had an appearance name written over the model path", "BROKEN",
             "they are invisible in game; a plugin writes this field at the wrong offset, run tools/layout_audit.py"),
            ("path_in_name", "part(s) had a file path where the appearance name belongs", "BROKEN",
             "a plugin writes this field at the wrong offset, run tools/layout_audit.py"),
            ("missing_file", "part(s) point to a model file that is in no archive", "CHECK",
             "they are invisible in game; a mod may be missing a file, or the game itself may")):
        if kind in damage:
            who = f"; hooked into this code: {', '.join(hooked)}" if hooked and level == "BROKEN" else ""
            out.append(finding(level, f"{len(damage[kind])} {title}", damage[kind], source, hint + who))
    for line in re.findall(r"^\S+ ((?:\w+ NOT ON|REFUSED).*)$", text, re.M):
        out.append(finding("CHECK", f"the recorder could not watch everything: {line}", (), source))
    if text and not crash and not re.search(r"state shutdown", text) and not any(
            "never came back" in f["title"] for f in out):
        out.append(finding("CHECK", "the session ended without the game's normal exit and without a crash", (), source,
                           "it was closed by force, or stopped in a way the recorder cannot see"))
    return out


def known_paths(game):
    """Resource names the installed .xl files and ArchiveXL's bundle spell out, by hash."""
    out = {}
    for folder in ("archive/Mac/mod", "red4ext/plugins/ArchiveXL/Bundle"):
        for xl in (Path(game) / folder).glob("*.xl"):
            for path in re.findall(r"[\w .#()+-]+(?:\\[\w .#()+-]+)+\.\w+", read(xl)):
                out[fnv1a64(path.strip(" -").lower())] = path.strip(" -").rsplit("\\", 1)[-1]
    return out


# ---------------------------------------------------------------- hooks

def hook_findings(stats, symbols, previous):
    out, hooks = [], {}
    for hook in stats.get("hooks", []):
        match = re.search(r"ILj(\d+)E", hook["name"])
        name = symbols.names.get(match[1], match[1]) if match else hook["name"].split(":", 1)[-1]
        key = f"{hook['owner']}:{name}"
        entry = hooks.setdefault(key, {"hits": 0, "installed": True, "target": hook.get("image_offset")})
        entry["hits"] += hook["hits"]
        entry["installed"] &= bool(hook["installed"])
    failed = [k for k, h in hooks.items() if not h["installed"]]
    if failed:
        out.append(finding("BROKEN", f"{len(failed)} hook(s) did not install", failed, "hookstats.json"))
    shared = {}
    for hook in stats.get("hooks", []):
        shared.setdefault(hook.get("image_offset"), set()).add(hook["owner"])
    shared = [f"{o} {symbols.game_offset(int(o, 16))}: {', '.join(sorted(w))}" for o, w in shared.items()
              if o and len(w) > 1]
    if shared:
        out.append(finding("INFO", f"{len(shared)} game function(s) are hooked by more than one plugin", shared,
                           "hookstats.json", "they chain; if one misbehaves, suspect the other too"))
    before = previous.get("hooks", {})
    stopped = [f"{k} ({before[k]['hits']} hits last run)" for k, h in hooks.items()
               if h["hits"] == 0 and before.get(k, {}).get("hits", 0) > 0]
    if stopped:
        out.append(finding("CHECK", f"{len(stopped)} hook(s) that fired last run never fired", stopped,
                           "hookstats.json", "normal if this run did not reach the same place in the game"))
    never = [k for k, h in hooks.items() if h["hits"] == 0 and f"{k}" not in " ".join(stopped)]
    if never:
        out.append(finding("INFO", f"{len(never)} hook(s) have not fired", never, "hookstats.json"))
    return out, hooks


# ---------------------------------------------------------------- plugins

def loaded_plugins(text):
    return re.findall(r"\] ([^\[\]]+?) \(version: ([\d.]+)[^\n]*has been loaded", text)


def plugin_findings(game, text, previous):
    """Installed plugins the loader never opened or never finished loading, and plugins that disappeared."""
    out, opened = [], {}
    chunks = re.split(r"Loading plugin from '([^']+)'", text)
    for path, after in zip(chunks[1::2], chunks[2::2]):
        opened[Path(path).name] = "has been loaded" in after
    installed = sorted(p.name for p in (Path(game) / "red4ext/plugins").glob("*/*.dylib"))
    absent = [f"{n}: " + ("opened, but it did not finish loading" if n in opened else "never opened by the loader")
              for n in installed if not opened.get(n)]
    if absent and opened:
        out.append(finding("BROKEN", f"{len(absent)} installed plugin(s) did not load", absent, "loader log",
                           "the features they provide are missing in this run"))
    now = {name for name, _ in loaded_plugins(text)}
    gone = sorted({p[0].split("] ")[-1] for p in previous.get("plugins", [])} - now)
    if gone:
        out.append(finding("CHECK", f"{len(gone)} plugin(s) loaded last run are gone", gone, "loader log",
                           "expected only if you removed them"))
    return out


def own_install_findings(game, root):
    """Compare our own installs that no mod zip describes with the copies kept here.

    `private/own-installs.json` (optional) is a list of {"name", "installed", "source"}: `installed` is relative to
    the game folder, `source` to this repository. A folder source is compared file by file and extra installed files
    (settings, logs) are ignored; a source ending in .sha256 holds the checksum of one installed file."""
    listing = Path(root) / "private/own-installs.json"
    if not listing.is_file():
        return []
    out, digest = [], lambda path: hashlib.sha256(path.read_bytes()).hexdigest()
    try:
        items = [(i["name"], Path(game) / i["installed"], Path(root) / i["source"])
                 for i in json.loads(read(listing))]
    except (ValueError, KeyError, TypeError) as error:
        return [finding("CHECK", "the list of our own installs cannot be read", [repr(error)], listing.name)]
    for name, installed, source in items:
        if source.suffix == ".sha256" and source.is_file():
            wanted = {installed: (read(source).split() or [""])[0]}
        else:
            wanted = {installed / f.relative_to(source): digest(f) for f in sorted(source.rglob("*"))
                      if f.is_file() and f.name not in (".DS_Store", ".placeholder")}
        if not wanted:
            out.append(finding("CHECK", f"{name}: the copy kept here is missing", [str(source)], listing.name))
            continue
        gone = [f"missing: {f}" for f in wanted if not f.is_file()]
        changed = [f"changed: {f}" for f, value in wanted.items() if f.is_file() and digest(f) != value]
        if gone:
            out.append(finding("BROKEN", f"{name}: {len(gone)} of {len(wanted)} installed file(s) missing",
                               gone + changed, listing.name, "install it again from the copy kept here"))
        elif changed:
            out.append(finding("CHECK", f"{name}: {len(changed)} installed file(s) differ from the copy kept here",
                               changed, listing.name, "expected only if you edited it; save the change here too"))
    return out


# ---------------------------------------------------------------- logs

def log_findings(name, text, levels, skip=()):
    groups = {}
    for line in text.splitlines():
        if not re.search(levels, line) or any(re.search(s, line) for s in skip):
            continue
        benign = next((why for pattern, why in BENIGN if re.search(pattern, line)), "")
        if benign is None or benign:
            continue
        shape = re.sub(r"0x[0-9a-f]+|\d+", "#", re.sub(r"^(\[[^\]]*\]\s*)+", "", line))
        groups.setdefault(shape, []).append(line.strip())
    return [finding("CHECK", f"{name}: {lines[0][:160]}" + (f" (x{len(lines)})" if len(lines) > 1 else ""),
                    lines[:3], name) for lines in groups.values()]


# ---------------------------------------------------------------- mods

def archive_hashes(path):
    """Resource hashes in one RDAR archive's index."""
    with open(path, "rb") as file:
        head = file.read(40)
        if head[:4] != b"RDAR":
            return set()
        file.seek(struct.unpack_from("<Q", head, 8)[0])
        count = struct.unpack_from("<III", file.read(28), 16)[0]
        table = file.read(56 * count)
    return {struct.unpack_from("<Q", table, i * 56)[0] for i in range(count)}


def xl_references(text):
    """Files an .xl needs, as {kind: [path]}. Understands the sections ArchiveXL 1.27 reads."""
    import yaml  # optional elsewhere in this repository; the caller handles its absence
    # ArchiveXL's parser accepts tabs before comments and values; PyYAML does not.
    data = yaml.safe_load(text.replace("\t", "    ")) or {}
    refs = {"quest phase": [], "patch": [], "streaming block": [], "factory": [], "journal": [], "localization": []}

    def strings(node):
        if isinstance(node, str):
            yield node
        elif isinstance(node, dict):
            for value in node.values():
                yield from strings(value)
        elif isinstance(node, list):
            for value in node:
                yield from strings(value)

    section = lambda key: data.get(key) if isinstance(data, dict) else None  # noqa: E731
    quest = section("quest")
    for phase in (quest.get("phases") or []) if isinstance(quest, dict) else []:
        if isinstance(phase, dict) and phase.get("path"):
            refs["quest phase"].append(phase["path"])
    resource = section("resource")
    if isinstance(resource, dict) and isinstance(resource.get("patch"), dict):
        refs["patch"] += [str(k) for k in resource["patch"]]
    streaming = section("streaming")
    if isinstance(streaming, dict):
        refs["streaming block"] += list(strings(streaming.get("blocks")))
    refs["factory"] += list(strings(section("factories")))
    refs["journal"] += list(strings(section("journal")))
    refs["localization"] += list(strings(section("localization")))
    return {k: [p for p in v if re.search(r"[\\/]", p) and re.search(r"\.\w+$", p)] for k, v in refs.items()}


def mod_findings(game, axl_log):
    out, mods = [], Path(game) / "archive/Mac/mod"
    archives = sorted(mods.glob("*.archive"))
    present, unreadable = set(), []
    for archive in [*archives, *(Path(game) / "red4ext/plugins/ArchiveXL/Bundle").glob("*.archive")]:
        try:
            present |= archive_hashes(archive)
        except (OSError, struct.error):
            unreadable.append(archive.name)
    if unreadable:
        out.append(finding("BROKEN", f"{len(unreadable)} mod archive(s) cannot be read", unreadable, "archive/Mac/mod"))
    phases_off = "QuestPhase: phase merging is disabled" in axl_log
    missing, not_loaded, phases, bad = [], [], {}, []
    for xl in sorted(mods.glob("*.xl")):
        if axl_log and f'Loading "{xl.name}"' not in axl_log:
            not_loaded.append(xl.name)
        try:
            refs = xl_references(read(xl))
        except ImportError:
            out.append(finding("INFO", "mod files were not checked: PyYAML is not installed"))
            break
        except Exception as error:  # an odd .xl is a finding, not a reason to stop
            bad.append(f"{xl.name}: {str(error).splitlines()[0]}")
            continue
        for kind, paths in refs.items():
            for path in dict.fromkeys(paths):
                if kind == "quest phase" and phases_off:
                    phases.setdefault(xl.name, []).append(path)
                if fnv1a64(path.lower().replace("/", "\\")) not in present:
                    missing.append((xl.name, kind, path))
    if bad:
        out.append(finding("CHECK", f"{len(bad)} .xl file(s) could not be checked by this tool", bad, "archive/Mac/mod",
                           "ArchiveXL may still read them; its own errors are listed separately"))
    if not_loaded:
        out.append(finding("BROKEN", f"ArchiveXL did not load {len(not_loaded)} installed .xl file(s)", not_loaded,
                           "ArchiveXL log"))
    if missing:
        vanilla = vanilla_hashes(game, {fnv1a64(p.lower().replace("/", "\\")) for _, _, p in missing})
        gone = [f"{x}: {k} {p}" for x, k, p in missing if fnv1a64(p.lower().replace("/", "\\")) not in vanilla]
        if gone:
            out.append(finding("CHECK", f"{len(gone)} file(s) that mods refer to are in no installed archive", gone,
                               "archive/Mac/mod", "that part of the mod cannot work; optional files are common here"))
    if phases:
        total = sum(len(v) for v in phases.values())
        out.append(finding("CHECK", f"{total} quest phase entries were not merged (ArchiveXL QuestPhase is off)",
                           [f"{k}: {len(v)}" for k, v in phases.items()], "ArchiveXL log",
                           "scenes in these phases should not play; not confirmed in play"))
    for match in re.finditer(r"^\[ERROR\] (.*)$", axl_log, re.M):
        out.append(finding("BROKEN", "ArchiveXL: " + match[1][:200], [match[0]], "ArchiveXL log"))
    return out


def vanilla_hashes(game, wanted):
    found = set()
    for folder in ("content", "ep1"):
        for archive in (Path(game) / "archive/Mac" / folder).glob("*.archive"):
            if wanted <= found:
                return found
            try:
                found |= wanted & archive_hashes(archive)
            except (OSError, struct.error):
                continue
    return found


# ---------------------------------------------------------------- report

def build(game, root=ROOT, terminal=None, previous=None):
    game, previous = Path(game), previous or {}
    loader = newest(game / "red4ext/logs/red4ext-*.log")
    if not loader:
        return None
    axl = read(newest(game / "red4ext/plugins/ArchiveXL/ArchiveXL-*.log") or "")
    tweak = read(newest(game / "red4ext/plugins/TweakXL/TweakXL-*.log") or "")
    cet = game / "red4ext/plugins/cyber_engine_tweaks"
    launch = newest(Path(root) / "out/macwall-launch-*.log")
    started = os.path.getmtime(loader)
    birth = getattr(os.stat(loader), "st_birthtime", started)
    if launch and abs(getattr(os.stat(launch), "st_birthtime", 0) - birth) > 120:
        launch = None  # the newest console launch log belongs to another run
    symbols, findings = Symbols(game, root), []
    texts = [(Path(p).name, read(p)) for p in (launch, terminal) if p]
    for name, text in texts:
        findings += crash_findings(text, symbols, name)
    try:
        stats = json.loads(read(game / "red4ext/logs/hookstats.json") or "{}")
    except ValueError:
        stats = {}
    hook_out, hooks = hook_findings(stats, symbols, previous)
    clean = any("the Shutdown game state was entered" in t for _, t in texts)
    if not texts:
        findings.append(finding("INFO", "no terminal output for this run, so a crash would not show here", (),
                                "", "launch from the console, or save the terminal output and pass --terminal"))
    elif not clean and not any(f["title"].startswith("the game crashed") for f in findings):
        findings.append(finding("CHECK", "the run did not end through the game's normal exit", (), texts[0][0],
                                "it was killed, froze, or is still running"))
    text = read(loader)
    failed = re.findall(r".*(?:could not be attached|Not loading plugin|\[(?:error|critical)\s*\]).*", text)
    if failed:
        findings.append(finding("BROKEN", f"the plugin loader reported {len(failed)} error(s)", failed,
                                Path(loader).name))
    session = newest(game / "red4ext/plugins/macwall_recorder/sessions/session-*.log")
    if session and abs(getattr(os.stat(session), "st_birthtime", 0) - birth) > 120:
        session = None
    if session:
        builds = {k for k, name in symbols.names.items() if name.startswith(("EntityBuilder_", "Entity_Reassemble"))}
        builds.add("1560690857")  # Entity_Reassemble
        hooked = sorted({h["owner"] for h in stats.get("hooks", []) if h["hits"] and h["owner"] != "MacWall Recorder"
                         and builds & set(re.findall(r"ILj(\d+)E", h["name"]))})
        seen_crash = any(f["title"].startswith("the game crashed") for f in findings)
        findings += recorder_findings(read(session), symbols, known_paths(game), hooked, Path(session).name, seen_crash)
        if not texts:  # the recording covers what the missing terminal output would have shown
            findings = [f for f in findings if not f["title"].startswith("no terminal output")]
    findings += plugin_findings(game, text, previous) + hook_out + mod_findings(game, axl)
    findings += own_install_findings(game, root)
    findings += log_findings("ArchiveXL", axl, r"^\[WARN\]")
    findings += log_findings("TweakXL", tweak, r"^\[(WARN|ERROR)\]")
    findings += log_findings("CET scripting", read(cet / "scripting.log"),
                             r"(?i)\b(error|failed|exception|attempt to|stack traceback|menu list controller not set)\b",
                             (r"(?i)\b0 errors\b",))
    seen = {f["title"] for f in previous.get("findings", [])}
    for item in findings:
        item["new"] = bool(previous) and item["title"] not in seen
    findings.sort(key=lambda f: (LEVELS.index(f["level"]), not f["new"]))
    now = {f["title"] for f in findings}
    return {"schema": SCHEMA, "run": Path(loader).stem, "uuid": stats.get("uuid"),
            "started": datetime.datetime.fromtimestamp(birth).isoformat(timespec="seconds"),
            "plugins": loaded_plugins(text),
            "findings": findings, "hooks": hooks,
            "resolved": [f["title"] for f in previous.get("findings", [])
                         if f["title"] not in now and f["level"] != "INFO"]}


def print_report(report, out=None):
    out = out or sys.stdout
    counts = {level: sum(f["level"] == level for f in report["findings"]) for level in LEVELS}
    print(f"run {report['run']} ({report['started']}): {len(report['plugins'])} plugins, "
          + ", ".join(f"{counts[level]} {level}" for level in LEVELS), file=out)
    for item in report["findings"]:
        print(f"\n[{item['level']}]{' NEW' if item['new'] else ''} {item['title']}", file=out)
        for line in item["evidence"]:
            print(f"    {line}", file=out)
        if item["hint"]:
            print(f"    -> {item['hint']}", file=out)
    if report["resolved"]:
        print("\nno longer seen since the previous report:", file=out)
        for title in report["resolved"]:
            print(f"    {title}", file=out)


def brief(report):
    """One line for the console. The first broken finding, or what there is to look at."""
    broken = [f for f in report["findings"] if f["level"] == "BROKEN"]
    fresh = [f for f in report["findings"] if f["level"] == "CHECK" and f["new"]]
    if broken:
        more = f" (+{len(broken) - 1} more)" if len(broken) > 1 else ""
        return f"last run: {broken[0]['title']}{more} · out/run-reports/latest.txt"
    if fresh:
        return f"last run: nothing broken, {len(fresh)} new to check · out/run-reports/latest.txt"
    return "last run: nothing broken, nothing new"


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--game", default=DEFAULT_GAME)
    parser.add_argument("--terminal", help="saved terminal output of a launch outside the console")
    parser.add_argument("--reports", default=str(ROOT / "out/run-reports"), help="where reports are kept")
    parser.add_argument("--json", action="store_true", help="print the report as JSON")
    parser.add_argument("--brief", action="store_true", help="print one line")
    parser.add_argument("--no-save", action="store_true", help="do not record this report")
    args = parser.parse_args(argv)
    reports, previous = Path(args.reports), {}
    loader = newest(Path(args.game) / "red4ext/logs/red4ext-*.log")
    for path in sorted(reports.glob("red4ext-*.json"), reverse=True):
        if not loader or path.stem < Path(loader).stem:
            try:
                previous = json.loads(read(path))
                break
            except ValueError:
                continue
    report = build(args.game, ROOT, args.terminal, previous)
    if not report:
        print("no run found: red4ext/logs has no loader log", file=sys.stderr)
        return 2
    if not args.no_save:
        reports.mkdir(parents=True, exist_ok=True)
        (reports / f"{report['run']}.json").write_text(json.dumps(report, indent=1) + "\n")
        with open(reports / "latest.txt", "w") as file:
            print_report(report, file)
    if args.brief:
        print(brief(report))
    elif args.json:
        print(json.dumps(report, indent=1))
    else:
        print_report(report)
    return 1 if any(f["level"] == "BROKEN" for f in report["findings"]) else 0


if __name__ == "__main__":
    sys.exit(main())
