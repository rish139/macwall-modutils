#!/usr/bin/env python3
"""Compare the struct layouts a plugin is compiled with against the layouts the game reports.

The RED4ext SDK headers describe engine types by hand, and their own layout asserts are off on macOS.
When one is wrong nothing fails: the plugin reads and writes the wrong bytes. That is how V went bald on
2026-12-22 (skinned components were 8 bytes off, so a colour name was written over the mesh path).

For every engine type in the SDK this compiles sizeof/offsetof with the same compiler the plugins use and
compares them with the RTTI dump of this game build. Nothing is run inside the game.

  layout_audit.py --sdk upstream/sdk-macos-fentz26 --source upstream/archivexl-fentz26/src
  layout_audit.py --sdk ... --all            every mismatch, not only types the source names

Exit code: 0 no field mismatch in a type the source names, 1 at least one, 2 the audit could not run.
A mismatch limited to a type's size is listed but does not fail: it matters only when the plugin creates the
type or derives from it. Not covered: fields the game does not reflect, raw offsets, function addresses.
The dump comes from a boot with RED4EXT_DUMP_RTTI=1 (red4ext/logs/rtti_layout_macos.json).
"""

import argparse
import concurrent.futures
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_LAYOUT = ROOT / "out/epic_rtti_layout.json"
NATIVES = "RED4ext/Scripting/Natives/"
PARTS = 6
MAX_ROUNDS = 8
KEYWORDS = set("""alignas and asm auto bool break case catch char class const continue default delete do double else enum
explicit export extern false float for friend goto if inline int long mutable namespace new not operator or private
protected public register return short signed sizeof static struct switch template this throw true try typedef typename
union unsigned using virtual void volatile while xor near far min max Handle""".split())
STRUCT = re.compile(r"struct\s+(?:__declspec\(align\(0x\w+\)\)\s+|alignas\(\w+\)\s+)?(\w+)[^;{]*\{\s*"
                    r'static constexpr const char\* NAME = "(\w+)"')
PREFIXES = re.compile(r"^(ent|gameui|game|world|quest|ink|mesh|appearance|anim|scn|vehicle|user|rend|red|res|work|AI|"
                      r"physics|audio|community)(?=[A-Z])")


class AuditError(Exception):
    pass


def load_layout(path):
    try:
        data = json.loads(Path(path).read_text())
    except OSError as error:
        raise AuditError(f"no RTTI layout at {path}: boot once with RED4EXT_DUMP_RTTI=1 and copy "
                         f"red4ext/logs/rtti_layout_macos.json there ({error.strerror})") from error
    return data["classes"], data.get("uuid", "?")


def collect(sdk, classes, dropped=()):
    """[(game name, header, C++ type, [(field, offset)])] for every SDK type the game also reports."""
    include = Path(sdk) / "include"
    generated = include / NATIVES / "Generated"
    if not generated.is_dir():
        raise AuditError(f"{sdk} has no {NATIVES}Generated")
    items = {}
    for header in sorted(generated.rglob("*.hpp")):
        rel = header.relative_to(include).as_posix()
        if rel in dropped:
            continue
        text = header.read_text(errors="replace")
        # A generated header may only forward to a hand-written one.
        forward = re.search(r"#include <(" + NATIVES + r"(?!Generated)[^>]+)>", text)
        if forward and (include / forward[1]).exists():
            text = (include / forward[1]).read_text(errors="replace") + "\n" + text
        for match in STRUCT.finditer(text):
            name = match[2]
            if name not in classes or name in items or name.startswith("Sample_"):
                continue
            body = text[match.end():text.find("\n};", match.end())]
            spaces = header.relative_to(generated).parts[:-1]
            fields = [(p["name"], p["offset"]) for p in classes[name]["props"]
                      if re.fullmatch(r"[A-Za-z_]\w*", p["name"]) and p["name"] not in KEYWORDS
                      and re.search(r"\b" + re.escape(p["name"]) + r"\s*;", body)]
            items[name] = (name, rel, "RED4ext::" + "".join(s + "::" for s in spaces) + match[1], fields)
            break
    return [items[k] for k in sorted(items)]


def probe_source(items, classes):
    lines = ["#include <cstddef>", "#include <cstdio>", "#include <RED4ext/RED4ext.hpp>"]
    lines += [f"#include <{item[1]}>" for item in items]
    lines += ["template<class T> concept Complete = requires { sizeof(T); };",
              "static void R(const char* c, const char* f, long a, long b)"
              '{ std::printf("%s\\t%s\\t%s\\t%ld\\t%ld\\n", a == b ? "OK" : "BAD", c, f, a, b); }']
    first = len(lines)
    for i, (name, _, _, fields) in enumerate(items):
        checks = f'R("{name}", "(size)", sizeof(T), {classes[name]["size"]});'
        checks += "".join(f' if constexpr (requires(T& t) {{ t.{f}; }}) R("{name}", "{f}", offsetof(T, {f}), {o});'
                          for f, o in fields)
        lines.append(f"template<class T> void f{i}() {{ if constexpr (Complete<T>) {{ {checks} }} }}")
    call = len(lines) + 1
    lines += ["int main() {"] + [f"f{i}<{item[2]}>();" for i, item in enumerate(items)] + ["}"]
    return "\n".join(lines) + "\n", first, call


def blamed_headers(stderr, items, first, call):
    """Headers behind compile errors: some generated ones do not compile by themselves."""
    found = set()
    for line in stderr.splitlines():
        for rel in re.findall(r"(" + NATIVES + r"Generated/\S+?\.hpp):\d+:\d+: (?:fatal error|error|note)", line):
            found.add(rel)
        match = re.match(r"\S*probe\.cpp:(\d+):\d+: (?:fatal )?error", line)
        if match:
            index = int(match[1]) - 1
            for base in (first, call):
                if 0 <= index - base < len(items):
                    found.add(items[index - base][1])
                    break
    return found


def compile_part(sdk, items, classes, defines, compiler):
    source, first, call = probe_source(items, classes)
    with tempfile.TemporaryDirectory(prefix="layout-audit-") as tmp:
        cpp, exe = Path(tmp) / "probe.cpp", Path(tmp) / "probe"
        cpp.write_text(source)
        run = subprocess.run(["nice", compiler, "-std=c++20", "-fms-extensions", "-fdeclspec", "-w",
                              "-Wno-invalid-offsetof", "-ferror-limit=0", *[f"-D{d}" for d in defines],
                              f"-I{Path(sdk) / 'include'}", str(cpp), "-o", str(exe)], capture_output=True, text=True)
        if run.returncode:
            return None, blamed_headers(run.stderr, items, first, call), run.stderr
        return subprocess.run([str(exe)], capture_output=True, text=True, check=True).stdout, set(), ""


def measure(sdk, classes, defines, compiler="/usr/bin/c++"):
    dropped, outputs = set(), {}
    for _ in range(MAX_ROUNDS):
        items = collect(sdk, classes, dropped)
        parts = [items[i::PARTS] for i in range(PARTS)]
        with concurrent.futures.ThreadPoolExecutor(PARTS) as pool:
            results = list(pool.map(lambda p: compile_part(sdk, p, classes, defines, compiler), parts))
        if all(r[0] is not None for r in results):
            rows = [line.split("\t") for r in results for line in r[0].splitlines()]
            return ([(r[1], r[2], int(r[3]), int(r[4]), r[0] == "OK") for r in rows], sorted(dropped), len(items))
        blamed = set().union(*(r[1] for r in results)) - dropped
        if not blamed:
            error = next(r[2] for r in results if r[0] is None)
            raise AuditError("the probe does not compile:\n" + "\n".join(error.splitlines()[:8]))
        dropped |= blamed
    raise AuditError(f"the probe still does not compile after {MAX_ROUNDS} rounds")


def strip_comments(text):
    return re.sub(r"//[^\n]*|/\*.*?\*/", "", text, flags=re.S)


def named_types(sources, names):
    """Game type -> how often the plugin source names it, by full or namespace-less name."""
    text = []
    for source in sources:
        root = Path(source)
        files = [root] if root.is_file() else [p for p in root.rglob("*") if p.suffix in
                                               (".cpp", ".hpp", ".h", ".mm", ".inc") and p.name != "pch.hpp"]
        text += [strip_comments(p.read_text(errors="replace")) for p in files]
    words = {}
    for word in re.findall(r"\b[A-Za-z_]\w+\b", "\n".join(text)):
        words[word] = words.get(word, 0) + 1
    out = {}
    for name in names:
        short = PREFIXES.sub("", name)
        count = words.get(name, 0) + (words.get(short, 0) if short != name and len(short) > 3 else 0)
        if count:
            out[name] = count
    return out


def audit(sdk, sources, layout=DEFAULT_LAYOUT, defines=("RED4EXT_GAME_VERSION_25",), compiler="/usr/bin/c++"):
    classes, uuid = load_layout(layout)
    rows, dropped, checked = measure(sdk, classes, defines, compiler)
    bad = {}
    for name, field, compiled, game, ok in rows:
        if not ok:
            bad.setdefault(name, []).append({"field": field, "compiled": compiled, "game": game})
    used = named_types(sources, set(bad)) if sources else {}
    result = {"schema": "macwall.layout_audit.v1", "sdk": str(sdk), "game_uuid": uuid, "defines": list(defines),
              "types_checked": checked, "values_checked": len(rows), "headers_skipped": dropped, "mismatches": []}
    for name, fields in sorted(bad.items()):
        result["mismatches"].append({"type": name, "named_in_source": used.get(name, 0), "fields": fields,
                                     "size_only": all(f["field"] == "(size)" for f in fields)})
    result["failing"] = [m["type"] for m in result["mismatches"] if m["named_in_source"] and not m["size_only"]]
    return result


def load_reviewed(path, uuid):
    """Hand-checked types. A review made against another game build does not count."""
    if not path or not Path(path).exists():
        return {}
    data = json.loads(Path(path).read_text())
    return data["types"] if data.get("game_uuid") == uuid else {}


def print_report(result, show_all, out=None):
    out = out or sys.stdout
    named = [m for m in result["mismatches"] if m["named_in_source"]]
    print(f"layout audit: {result['types_checked']} types, {result['values_checked']} values, "
          f"{len(result['mismatches'])} types differ, {len(named)} of them named in the source, "
          f"{len(result['headers_skipped'])} headers skipped (do not compile)", file=out)
    for m in result["mismatches"] if show_all else named:
        kind = "size only" if m["size_only"] else "FIELDS"
        print(f"  {kind:9} {m['type']} (named {m['named_in_source']}x)", file=out)
        for f in m["fields"][:12]:
            print(f"            {f['field']:32} compiled {f['compiled']:#x}  game {f['game']:#x}", file=out)
    print("result: " + (f"{len(result['failing'])} type(s) with wrong fields: " + ", ".join(result["failing"])
                        if result["failing"] else "no unreviewed wrong field in a type the source names"), file=out)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--sdk", required=True, help="RED4ext SDK root the plugin is built with")
    parser.add_argument("--source", action="append", default=[], help="plugin source folder or file (repeatable)")
    parser.add_argument("--layout", default=str(DEFAULT_LAYOUT), help="RTTI dump of the game build")
    parser.add_argument("--define", action="append", help="preprocessor define (default RED4EXT_GAME_VERSION_25)")
    parser.add_argument("--reviewed", default=str(ROOT / "data/layout_reviewed.json"),
                        help="types checked by hand, with reasons (default data/layout_reviewed.json; '' for none)")
    parser.add_argument("--all", action="store_true", help="list every mismatch, named or not")
    parser.add_argument("--json", metavar="PATH", help="also write the result as JSON")
    args = parser.parse_args(argv)
    try:
        result = audit(args.sdk, args.source, args.layout, args.define or ["RED4EXT_GAME_VERSION_25"])
    except AuditError as error:
        print(f"layout audit could not run: {error}", file=sys.stderr)
        return 2
    reviewed = load_reviewed(args.reviewed, result["game_uuid"])
    result["reviewed"] = {t: reviewed[t] for t in result["failing"] if t in reviewed}
    result["failing"] = [t for t in result["failing"] if t not in reviewed]
    if args.json:
        Path(args.json).write_text(json.dumps(result, indent=1) + "\n")
    print_report(result, args.all)
    for name, reason in result["reviewed"].items():
        print(f"  reviewed  {name}: {reason}")
    return 1 if result["failing"] else 0


if __name__ == "__main__":
    sys.exit(main())
