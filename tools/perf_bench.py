#!/usr/bin/env python3
"""Perf state, benchmark runs and settings presets for the Cyberpunk 2077 Mac install.

    python3 tools/perf_bench.py state [--json]
    python3 tools/perf_bench.py runs
    python3 tools/perf_bench.py compare <runA> <runB>
    python3 tools/perf_bench.py presets
    python3 tools/perf_bench.py diff <preset>
    python3 tools/perf_bench.py apply <preset> [--dry-run] [--yes]
    python3 tools/perf_bench.py rollback [--file F]
    python3 tools/perf_bench.py backups

Global options (accepted before or after the subcommand):

    --game DIR        game install (default $GAME, $CP2077_GAME, then
                      /Users/Shared/Epic Games/Cyberpunk2077)
    --settings PATH   UserSettings.json (default ~/Library/Application Support/
                      CD Projekt Red/Cyberpunk 2077/UserSettings.json)
    --bench-dir DIR   benchmarkResults dir (default: sibling `benchmarkResults`
                      next to the resolved --settings file)
    --backups DIR     backup dir (default <repo>/out/perf/backups)
    --state-out PATH  state file (default <repo>/out/perf/state.json)
    --options PATH    shipped options.json (default
                      <game>/r6/config/settings/platform/mac/options.json)

`state` writes the shared contract file out/perf/state.json (schema
`macwall.perf.state.v1`) atomically and prints a one-line summary (`--json`
prints the document instead). The TUI only reads that file; it never parses the
game's files itself.

`runs` parses benchmarkResults/<id>/{summary.json,frames.csv}. With frame
generation on, frames.csv rows are REAL frames while summary frameNumber counts
displayed frames, so every run reports both, plus real frame-time percentiles.
`fit` is a least-squares line real_ms_p50 = fixed + k * render MPx over runs with
frame generation off, DRS off, VSync off (a capped run hides the render cost)
and a known fixed render scale (MetalFX Quality 0.67, Balanced 0.58,
Performance 0.5, Ultra Performance 0.33, or native 1.0); it is null when fewer
than three runs qualify. MetalFX quality indexes are named per game version:
before 2.5 the list had no "Ultra Performance", so index 4 meant Dynamic.

`apply` and `rollback` never touch a running game's settings: they refuse (exit 2)
while Cyberpunk2077 is up. `apply` validates the whole preset first (every option
present in the user file, types matching, shipped value lists agreeing with the
user file's own list for list options) and refuses an invalid preset (exit 2).
Without --yes it prints the diff and wants `yes` typed on a tty; a non-tty stdin
is refused unless --yes is given, so the TUI can confirm once and pass --yes.

UserSettings.json is edited by textual patching, not by re-serialising the parsed
document. `json.dumps(json.loads(text), indent=4, ensure_ascii=False)` does NOT
reproduce the game's file byte for byte: the game writes floats such as
-1.1175870895385743e-8 where Python's repr picks -1.1175870895385742e-08, so a
full dump would rewrite untouched values. Instead a minimal scanner locates the
exact `"value"`/`"index"` value spans for the options being changed and splices
only those; key order, indentation, every other byte and the trailing-newline
state stay exactly as the game wrote them. List-typed options ("string_list",
"int_list", "name_list") get both `value` and `index`, the index coming from the
shipped options.json value list; if the user entry carries its own `values` list
and it disagrees with the shipped list at that index the preset is invalid.

Before writing, the whole file is backed up to
out/perf/backups/UserSettings-<YYYYmmdd-HHMMSS>.json (copy2, mtime kept; newest 30
kept). Writes are atomic (temp in the same dir, fsync, os.replace, original mode
preserved). After writing, every target is re-read and verified; on mismatch the
backup is restored and the tool exits 1. `rollback` refuses while the game runs,
first backs up the current file (so a rollback is itself reversible, meaning
repeated rollbacks toggle between the newest two distinct backups; use
`--file F` to restore a specific backup), then restores the newest backup whose
bytes differ from the current file and verifies the restored bytes. Both
rewrite the state file afterwards, so the TUI sees the change on reload.

Exit codes: 0 ok, 1 error, 2 refused (game running, invalid preset, no
confirmation, or declined prompt). Nothing here prints account ids or tokens;
only the watched graphics/display options and benchmark summary fields are shown.

Role: this tool (and the TUI PERF page) applies settings presets and reads the game's own
benchmark runs. The fps gain measured on this Mac came from the Stage 0 presets, not from the
MacWall Observer plugin (porting/macwall_observer), which is an observer that only measures and logs.
Two future directions are kept open and undecided: an optimizer mode in the plugin, or a
separate optimizer plugin built on what it measures.
"""

from __future__ import annotations

import argparse
import csv
import datetime
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = os.path.dirname(os.path.abspath(__file__))
REPO_ROOT = os.path.dirname(HERE)

DEFAULT_GAME = (os.environ.get("GAME") or os.environ.get("CP2077_GAME")
                or "/Users/Shared/Epic Games/Cyberpunk2077")
DEFAULT_SETTINGS = os.path.join(
    os.path.expanduser("~"),
    "Library", "Application Support", "CD Projekt Red", "Cyberpunk 2077",
    "UserSettings.json",
)
PRESETS_FILE = os.path.join(REPO_ROOT, "data", "perf_presets.json")
DEFAULT_BACKUPS = os.path.join(REPO_ROOT, "out", "perf", "backups")
DEFAULT_STATE_OUT = os.path.join(REPO_ROOT, "out", "perf", "state.json")
OPTIONS_REL = os.path.join("r6", "config", "settings", "platform", "mac", "options.json")
DEFAULT_MONITOR_DIR = os.path.join(REPO_ROOT, "out", "perf", "monitor")
# GPU clock of the top P-state on this machine class; a run "held the top clock"
# for the share of GPU-active time spent there (monitor `pstate_share`).
TOP_PSTATE_FALLBACK = "P6"

STATE_SCHEMA = "macwall.perf.state.v1"
PRESETS_SCHEMA = "macwall.perf.presets.v1"

# The observer plugin lives in the new folder; old installs/data stay readable.
PLUGIN_DIR_RELS = ("red4ext/plugins/macwall_observer", "red4ext/plugins/macwall_perf")
LIVE_SCHEMAS = ("macwall.observer.live.v1", "macwall.perf.live.v1")


def plugin_dir(game_dir):
    """Plugin folder under game_dir: the observer folder, else old perf folder, else new."""
    root = Path(game_dir)
    for rel in PLUGIN_DIR_RELS:
        candidate = root / rel
        if candidate.is_dir():
            return candidate
    return root / PLUGIN_DIR_RELS[0]


def plugin_file(game_dir, name):
    """Path to a plugin file in the new folder first, falling back to the old folder."""
    root = Path(game_dir)
    for rel in PLUGIN_DIR_RELS:
        candidate = root / rel / name
        if candidate.is_file():
            return candidate
    return None


def live_schema_supported(schema):
    """True for both the observer and the legacy perf live.json schema strings."""
    return schema in LIVE_SCHEMAS

MAX_BACKUPS = 30          # kept on disk
STATE_BACKUPS_LISTED = 20  # listed in state.json

GAME_PROCESS = "Cyberpunk2077"

# Shipped quality lists for the upscaler options (verified against the game's
# options.json). Frame-generation summaries carry an int index into these; an
# index outside the list maps to null rather than a guess.
QUALITY_LISTS = {
    "MetalFX": ["Auto", "Quality", "Balanced", "Performance", "Ultra Performance", "Dynamic"],
    "FSR2": ["Auto", "Quality", "Balanced", "Performance", "Dynamic"],
    "FSR3": ["Auto", "NativeAA", "Quality", "Balanced", "Performance", "Dynamic"],
}
# Before 2.5 the MetalFX list had no "Ultra Performance": index 4 was Dynamic
# (the 2.3 benchmark runs with MFXQuality 4 are exactly the DRS-on ones, and
# UserSettings.json files written by 2.3 still carry this 5-entry list).
QUALITY_LISTS_PRE_2_5 = {
    "MetalFX": ["Auto", "Quality", "Balanced", "Performance", "Dynamic"],
}

# Render scale for the fit: known only for fixed MetalFX qualities and native.
RENDER_SCALE = {
    "Quality": 0.67,
    "Balanced": 0.58,
    "Performance": 0.5,
    "Ultra Performance": 0.33,
}

LIST_TYPES = ("string_list", "int_list", "name_list")

BACKUP_RE = re.compile(r"^UserSettings-(\d{8})-(\d{6})(?:-(\d+))?\.json$")
RUN_ID_RE = re.compile(r"^benchmark_(\d{4})-(\d{2})-(\d{2})_(\d{2})-(\d{2})-(\d{2})$")


class PerfError(Exception):
    """A plain failure: printed as an error, exit 1."""


class Refusal(Exception):
    """A deliberate refusal: printed as a refusal, exit 2."""


# --------------------------------------------------------------------------- #
# small helpers
# --------------------------------------------------------------------------- #

def _abs(path: str) -> str:
    return os.path.abspath(os.path.expanduser(path))


def _display_path(path) -> str:
    """Repo-relative posix path when inside the repo, absolute otherwise."""
    p = os.path.abspath(str(path))
    try:
        rel = os.path.relpath(p, REPO_ROOT)
    except ValueError:
        return p
    if rel == os.pardir or rel.startswith(os.pardir + os.sep):
        return p
    return rel.replace(os.sep, "/")


def _local_now_iso() -> str:
    return datetime.datetime.now().astimezone().isoformat(timespec="seconds")


def _values_equal(a, b) -> bool:
    """Type-aware equality: True is not 1 and 5 is not 5.0."""
    if isinstance(a, bool) or isinstance(b, bool):
        return isinstance(a, bool) and isinstance(b, bool) and a == b
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return type(a) is type(b) and a == b
    return type(a) is type(b) and a == b


def _json_literal(value) -> str:
    return json.dumps(value, ensure_ascii=False)


def _fmt_num(value, digits=2) -> str:
    if value is None:
        return "-"
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, int):
        return str(value)
    return f"{value:.{digits}f}"


def _fmt_val(value) -> str:
    if value is None:
        return "-"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float):
        return repr(value)
    if isinstance(value, str):
        return value if value != "" else '""'
    return str(value)


def _print_table(headers, rows, aligns=None) -> None:
    """Left/right aligned plain text table (no borders, script friendly)."""
    aligns = aligns or ["l"] * len(headers)
    widths = [len(str(h)) for h in headers]
    for row in rows:
        for i, cell in enumerate(row):
            widths[i] = max(widths[i], len(str(cell)))

    def line(cells):
        out = []
        for i, cell in enumerate(cells):
            s = str(cell)
            out.append(s.rjust(widths[i]) if aligns[i] == "r" else s.ljust(widths[i]))
        return "  ".join(out).rstrip()

    print(line(headers))
    print(line(["-" * w for w in widths]))
    for row in rows:
        print(line(row))


def write_atomic(path, data: bytes, mode=None) -> None:
    """Write bytes via a temp file in the same dir, fsync, then os.replace."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix="." + path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        if mode is not None:
            os.chmod(tmp, mode)
        elif path.exists():
            os.chmod(tmp, os.stat(path).st_mode & 0o7777)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    try:
        dir_fd = os.open(str(path.parent), os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    except OSError:
        pass


# --------------------------------------------------------------------------- #
# minimal textual patch of UserSettings.json
# --------------------------------------------------------------------------- #

_JSON_WS = " \t\r\n"
_NUMBER_RE = re.compile(r"-?(?:0|[1-9]\d*)(?:\.\d+)?(?:[eE][-+]?\d+)?")


class _ScanError(ValueError):
    pass


def scan_json_spans(text: str) -> dict:
    """Map every JSON path to the raw text span of its scalar value.

    `text` must already be valid JSON (callers parse it with json.loads first);
    this scanner only walks the grammar to find offsets, so patching never needs
    to re-serialise the document. Paths are tuples of object keys and array
    indexes; container values (objects/arrays) get no entry of their own.
    """
    spans = {}
    n = len(text)

    def skip_ws(i):
        while i < n and text[i] in _JSON_WS:
            i += 1
        return i

    def scan_string(i):
        i += 1
        while i < n:
            c = text[i]
            if c == "\\":
                i += 2
                continue
            if c == '"':
                return i + 1
            i += 1
        raise _ScanError("unterminated string")

    def scan_value(i, path):
        i = skip_ws(i)
        if i >= n:
            raise _ScanError("unexpected end of JSON")
        c = text[i]
        if c == "{":
            i = skip_ws(i + 1)
            if i < n and text[i] == "}":
                return i + 1
            while True:
                i = skip_ws(i)
                if i >= n or text[i] != '"':
                    raise _ScanError(f"expected object key at offset {i}")
                key_end = scan_string(i)
                try:
                    key = json.loads(text[i:key_end])
                except json.JSONDecodeError as exc:
                    raise _ScanError(f"bad object key at offset {i}: {exc}") from exc
                i = skip_ws(key_end)
                if i >= n or text[i] != ":":
                    raise _ScanError(f"expected ':' at offset {i}")
                i = scan_value(i + 1, path + (key,))
                i = skip_ws(i)
                if i >= n:
                    raise _ScanError("unterminated object")
                if text[i] == ",":
                    i += 1
                    continue
                if text[i] == "}":
                    return i + 1
                raise _ScanError(f"expected ',' or '}}' at offset {i}")
        if c == "[":
            i = skip_ws(i + 1)
            if i < n and text[i] == "]":
                return i + 1
            index = 0
            while True:
                i = scan_value(i, path + (index,))
                index += 1
                i = skip_ws(i)
                if i >= n:
                    raise _ScanError("unterminated array")
                if text[i] == ",":
                    i += 1
                    continue
                if text[i] == "]":
                    return i + 1
                raise _ScanError(f"expected ',' or ']' at offset {i}")
        if c == '"':
            end = scan_string(i)
            spans[path] = (i, end)
            return end
        for literal in ("true", "false", "null"):
            if text.startswith(literal, i):
                end = i + len(literal)
                spans[path] = (i, end)
                return end
        match = _NUMBER_RE.match(text, i)
        if match and match.end() > i:
            spans[path] = (i, match.end())
            return match.end()
        raise _ScanError(f"unexpected character {c!r} at offset {i}")

    end = skip_ws(scan_value(skip_ws(0), ()))
    if end != n:
        raise _ScanError("trailing data after JSON document")
    return spans


def patch_text(text: str, edits) -> str:
    """Splice scalar values into `text`; edits are (path, new_literal) pairs."""
    try:
        spans = scan_json_spans(text)
    except _ScanError as exc:
        raise PerfError(f"cannot scan UserSettings text: {exc}") from exc
    splices = []
    for path, literal in edits:
        span = spans.get(path)
        if span is None:
            raise PerfError(f"cannot patch {'.'.join(str(p) for p in path)}: no scalar value at that path")
        splices.append((span[0], span[1], literal, path))
    splices.sort(key=lambda s: s[0], reverse=True)
    out = text
    previous_start = None
    for start, end, literal, path in splices:
        if previous_start is not None and end > previous_start:
            raise PerfError(f"overlapping patch at {'.'.join(str(p) for p in path)}")
        out = out[:start] + literal + out[end:]
        previous_start = start
    return out


# --------------------------------------------------------------------------- #
# UserSettings.json model
# --------------------------------------------------------------------------- #

class UserSettings:
    """A parsed UserSettings.json plus its raw text for textual patching."""

    def __init__(self, path):
        self.path = Path(path)
        try:
            self.raw = self.path.read_bytes()
        except OSError as exc:
            raise PerfError(f"cannot read {self.path}: {exc}") from exc
        try:
            self.text = self.raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise PerfError(f"{self.path} is not UTF-8: {exc}") from exc
        try:
            self.doc = json.loads(self.text)
        except json.JSONDecodeError as exc:
            raise PerfError(f"{self.path} is not valid JSON: {exc}") from exc
        if not isinstance(self.doc, dict) or not isinstance(self.doc.get("data"), list):
            raise PerfError(f"{self.path} is not a UserSettings document (no data array)")
        self._spans = None

    @property
    def spans(self):
        if self._spans is None:
            try:
                self._spans = scan_json_spans(self.text)
            except _ScanError as exc:
                raise PerfError(f"cannot scan {self.path}: {exc}") from exc
        return self._spans

    def locate(self, group: str, name: str):
        """Return (data_index, option_index, entry) or None."""
        for gi, grp in enumerate(self.doc.get("data") or []):
            if not isinstance(grp, dict) or grp.get("group_name") != group:
                continue
            options = grp.get("options")
            if not isinstance(options, list):
                continue
            for oi, opt in enumerate(options):
                if isinstance(opt, dict) and opt.get("name") == name:
                    return gi, oi, opt
        return None

    def value(self, group: str, name: str):
        """(found, value) for the option's `value` key."""
        loc = self.locate(group, name)
        if loc is None:
            return False, None
        entry = loc[2]
        if "value" not in entry:
            return False, None
        return True, entry["value"]


# --------------------------------------------------------------------------- #
# shipped options.json (value lists)
# --------------------------------------------------------------------------- #

class ShippedOptions:
    """Lazy lookup of an option's shipped `values` list from options.json."""

    def __init__(self, path):
        self.path = Path(path)
        self._loaded = False
        self._reason = None
        self._by_key = {}
        self._by_name = {}

    def _walk(self, node, group):
        if isinstance(node, dict):
            grp = node.get("group_name", group)
            if isinstance(node.get("name"), str) and isinstance(node.get("values"), list):
                self._by_key.setdefault((grp, node["name"]), node["values"])
                self._by_name.setdefault(node["name"], []).append(node["values"])
            for value in node.values():
                self._walk(value, grp)
        elif isinstance(node, list):
            for value in node:
                self._walk(value, group)

    def _load(self):
        self._loaded = True
        if not self.path.is_file():
            self._reason = f"shipped options.json not found: {self.path}"
            return
        try:
            doc = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            self._reason = f"shipped options.json unreadable: {exc}"
            return
        self._walk(doc, None)

    def values(self, group: str, name: str):
        """Return (values, reason). Exactly one of them is None."""
        if not self._loaded:
            self._load()
        if self._reason:
            return None, self._reason
        values = self._by_key.get((group, name))
        if values is None:
            candidates = self._by_name.get(name) or []
            # Same name in several groups: only a group match is authoritative.
            if len(candidates) == 1:
                values = candidates[0]
        if values is None:
            return None, f"shipped options.json has no value list for {group}/{name}"
        return values, None


# --------------------------------------------------------------------------- #
# presets
# --------------------------------------------------------------------------- #

def load_presets(path=None) -> dict:
    path = Path(path or PRESETS_FILE)
    if not path.is_file():
        raise PerfError(f"preset file not found: {path}")
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise PerfError(f"{path}: cannot read presets: {exc}") from exc
    if not isinstance(doc, dict) or doc.get("schema") != PRESETS_SCHEMA:
        raise PerfError(f"{path}: expected schema {PRESETS_SCHEMA!r}, got {doc.get('schema') if isinstance(doc, dict) else type(doc).__name__!r}")
    watched = doc.get("watched")
    if not isinstance(watched, list) or not all(
            isinstance(w, list) and len(w) == 2 and all(isinstance(x, str) for x in w)
            for w in watched):
        raise PerfError(f"{path}: `watched` must be a list of [group, name] pairs")
    presets = doc.get("presets")
    if not isinstance(presets, list) or not presets:
        raise PerfError(f"{path}: `presets` must be a non-empty list")
    seen = set()
    for preset in presets:
        if not isinstance(preset, dict):
            raise PerfError(f"{path}: preset entries must be objects")
        pid = preset.get("id")
        if not isinstance(pid, str) or not pid:
            raise PerfError(f"{path}: preset without an id")
        if pid in seen:
            raise PerfError(f"{path}: duplicate preset id {pid!r}")
        seen.add(pid)
        for key in ("label", "description"):
            if not isinstance(preset.get(key), str):
                raise PerfError(f"{path}: preset {pid!r} needs a string {key!r}")
        changes = preset.get("changes")
        if not isinstance(changes, list):
            raise PerfError(f"{path}: preset {pid!r} needs a changes list")
        keys = set()
        for change in changes:
            if not isinstance(change, dict) or not all(k in change for k in ("group", "name", "to")):
                raise PerfError(f"{path}: preset {pid!r} has a change without group/name/to")
            if not isinstance(change["group"], str) or not isinstance(change["name"], str):
                raise PerfError(f"{path}: preset {pid!r} has a non-string group/name")
            key = (change["group"], change["name"])
            if key in keys:
                raise PerfError(f"{path}: preset {pid!r} changes {key[0]}/{key[1]} twice")
            keys.add(key)
    return doc


def find_preset(presets_doc, preset_id: str) -> dict:
    for preset in presets_doc["presets"]:
        if preset["id"] == preset_id:
            return preset
    known = ", ".join(p["id"] for p in presets_doc["presets"])
    raise PerfError(f"unknown preset: {preset_id} (known: {known})")


# --------------------------------------------------------------------------- #
# preset validation / analysis
# --------------------------------------------------------------------------- #

def analyze_preset(preset, settings, settings_path, shipped):
    """Work out what each change would do and whether the preset is applicable.

    Returns (entries, valid, reason). Each entry is a dict with group, name, to,
    current, index (the target index for list options, else None), typ,
    data_index, option_index, problem. `problem` is None when the change can be
    applied; `reason` is the first problem in change order.
    """
    entries = []
    reason = None
    missing_file = f"UserSettings.json not found: {settings_path}"
    for change in preset["changes"]:
        group, name, to = change["group"], change["name"], change["to"]
        entry = {
            "group": group, "name": name, "to": to, "current": None,
            "index": None, "typ": None, "data_index": None, "option_index": None,
            "problem": None,
        }
        entries.append(entry)
        problem = None
        if settings is None:
            problem = missing_file
        else:
            loc = settings.locate(group, name)
            if loc is None:
                problem = f"option missing from UserSettings.json: {group}/{name}"
            else:
                gi, oi, opt = loc
                entry["data_index"], entry["option_index"] = gi, oi
                typ = opt.get("type")
                entry["typ"] = typ
                if "value" not in opt:
                    problem = f"option {group}/{name} has no value field in UserSettings.json"
                else:
                    entry["current"] = opt["value"]
                    problem, index = _check_change(group, name, to, typ, opt, shipped)
                    entry["index"] = index
        if problem is not None:
            entry["problem"] = problem
            if reason is None:
                reason = problem
    return entries, reason is None, reason


def _check_change(group, name, to, typ, opt, shipped):
    """Validate one change against the user entry and the shipped options.

    Returns (problem, index); problem is None when the change is applicable.
    """
    label = f"{group}/{name}"
    if typ == "bool":
        if not isinstance(to, bool):
            return f"type mismatch for {label}: expected bool, got {_json_literal(to)}", None
        return None, None
    if typ == "int":
        if isinstance(to, bool) or not isinstance(to, int):
            return f"type mismatch for {label}: expected int, got {_json_literal(to)}", None
        return None, None
    if typ == "float":
        if isinstance(to, bool) or not isinstance(to, (int, float)):
            return f"type mismatch for {label}: expected float, got {_json_literal(to)}", None
        return None, None
    if typ not in LIST_TYPES:
        return f"unsupported option type for {label}: {typ!r}", None

    element_type = int if typ == "int_list" else str
    if not isinstance(to, element_type) or (element_type is int and isinstance(to, bool)):
        return f"type mismatch for {label}: expected {typ}, got {_json_literal(to)}", None

    shipped_values, shipped_reason = shipped.values(group, name)
    if shipped_values is None:
        return shipped_reason, None
    index = None
    for i, candidate in enumerate(shipped_values):
        if _values_equal(candidate, to):
            index = i
            break
    if index is None:
        return (f"target value {_json_literal(to)} is not in the shipped value list for {label}", None)

    user_values = opt.get("values")
    if isinstance(user_values, list):
        if index >= len(user_values) or not _values_equal(user_values[index], to):
            return f"user file lists differ from shipped options for {label}", index

    if "index" not in opt:
        return f"option {label} has no index field in UserSettings.json", index
    return None, index


def plan_edits(entries) -> list:
    """Build the (path, literal) splices for every applicable change."""
    edits = []
    for entry in entries:
        if entry["problem"] is not None:
            continue
        gi, oi = entry["data_index"], entry["option_index"]
        if gi is None or oi is None:
            raise PerfError(f"internal error: no location for {entry['group']}/{entry['name']}")
        edits.append((("data", gi, "options", oi, "value"), _json_literal(entry["to"])))
        if entry["index"] is not None:
            edits.append((("data", gi, "options", oi, "index"), str(int(entry["index"]))))
    return edits


def pending_entries(entries) -> list:
    return [e for e in entries if not _values_equal(e["current"], e["to"])]


# --------------------------------------------------------------------------- #
# backups
# --------------------------------------------------------------------------- #

def _backup_sort_key(path: Path):
    match = BACKUP_RE.match(path.name)
    if match:
        suffix = int(match.group(3) or 0)
        return (match.group(1), match.group(2), suffix)
    return ("", "", 0)


def backup_time_iso(path: Path) -> str:
    match = BACKUP_RE.match(path.name)
    if match:
        ymd, hms = match.group(1), match.group(2)
        return (f"{ymd[0:4]}-{ymd[4:6]}-{ymd[6:8]}T"
                f"{hms[0:2]}:{hms[2:4]}:{hms[4:6]}")
    try:
        stamp = path.stat().st_mtime
    except OSError:
        return ""
    return datetime.datetime.fromtimestamp(stamp).astimezone().isoformat(timespec="seconds")


def list_backups(backups_dir) -> list:
    """Backup files newest first (by the timestamp in the file name)."""
    directory = Path(backups_dir)
    if not directory.is_dir():
        return []
    files = [p for p in directory.iterdir() if p.is_file() and BACKUP_RE.match(p.name)]
    files.sort(key=_backup_sort_key, reverse=True)
    return files


def prune_backups(backups_dir, keep=MAX_BACKUPS) -> list:
    removed = []
    for old in list_backups(backups_dir)[keep:]:
        try:
            old.unlink()
            removed.append(old)
        except OSError:
            pass
    return removed


def create_backup(settings_path, backups_dir) -> Path:
    """copy2 the settings file into the backup dir, keeping its mtime, then prune."""
    src = Path(settings_path)
    directory = Path(backups_dir)
    directory.mkdir(parents=True, exist_ok=True)
    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    candidate = directory / f"UserSettings-{stamp}.json"
    counter = 0
    while candidate.exists():
        counter += 1
        candidate = directory / f"UserSettings-{stamp}-{counter}.json"
    shutil.copy2(src, candidate)
    prune_backups(directory)
    return candidate


def backups_state(backups_dir) -> list:
    out = []
    for path in list_backups(backups_dir)[:STATE_BACKUPS_LISTED]:
        try:
            size = path.stat().st_size
        except OSError:
            size = 0
        out.append({
            "file": _display_path(path),
            "time": backup_time_iso(path),
            "bytes": size,
        })
    return out


# --------------------------------------------------------------------------- #
# game running check
# --------------------------------------------------------------------------- #

def game_running() -> bool:
    """True while Cyberpunk2077 is up.

    MWOBS_FAKE_RUNNING overrides the check (1/true/yes/on -> running,
    0/false/no/off -> not running) so tests never depend on the real process.
    """
    fake = os.environ.get("MWOBS_FAKE_RUNNING")
    if fake is not None and fake.strip() != "":
        return fake.strip().lower() in ("1", "true", "yes", "on")
    try:
        probe = subprocess.run(
            ["pgrep", "-x", GAME_PROCESS],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False,
        )
    except OSError:
        return False
    return probe.returncode == 0


# --------------------------------------------------------------------------- #
# benchmark runs
# --------------------------------------------------------------------------- #

def _parse_run_time(run_id: str):
    match = RUN_ID_RE.match(run_id)
    if not match:
        return None
    y, mo, d, h, mi, s = match.groups()
    return f"{y}-{mo}-{d}T{h}:{mi}:{s}"


def _percentile(sorted_values, pct):
    if not sorted_values:
        return None
    if len(sorted_values) == 1:
        return sorted_values[0]
    rank = (pct / 100.0) * (len(sorted_values) - 1)
    low = int(rank)
    high = min(low + 1, len(sorted_values) - 1)
    frac = rank - low
    return sorted_values[low] + (sorted_values[high] - sorted_values[low]) * frac


def _version_before_2_5(version) -> bool:
    """True for a parseable game version older than 2.5 (e.g. "2.3", "2.21")."""
    if not isinstance(version, str):
        return False
    match = re.match(r"^(\d+)\.(\d+)", version.strip())
    if not match:
        return False
    major, minor = int(match.group(1)), int(match.group(2))
    # "2.21" is 2.2.1, so compare the first minor digit only.
    minor_digit = int(str(minor)[0])
    return (major, minor_digit) < (2, 5)


def _quality_name(upscaler, index, game_version=None):
    names = QUALITY_LISTS.get(upscaler)
    if _version_before_2_5(game_version):
        names = QUALITY_LISTS_PRE_2_5.get(upscaler, names)
    if not names or isinstance(index, bool) or not isinstance(index, int):
        return None
    if index < 0 or index >= len(names):
        return None
    return names[index]


def _read_frames(frames_path: Path):
    """Read frames.csv: real frame times, memory peaks, real frame count."""
    stats = {"rows": 0, "times": [], "gpu_max": None, "cpu_max": None}
    if not frames_path.is_file():
        return stats
    try:
        handle = frames_path.open("r", encoding="utf-8", newline="")
    except OSError:
        return stats
    with handle:
        reader = csv.reader(handle)
        try:
            header = next(reader)
        except StopIteration:
            return stats
        names = [h.strip() for h in header]
        try:
            i_time = names.index("Frame time (ms)")
        except ValueError:
            i_time = None
        try:
            i_cpu = names.index("CPU memory (MB)")
        except ValueError:
            i_cpu = None
        try:
            i_gpu = names.index("GPU memory (MB)")
        except ValueError:
            i_gpu = None
        need = max([i for i in (i_time, i_cpu, i_gpu) if i is not None], default=-1)

        def cell(row, index):
            if index is None or index >= len(row):
                return None
            try:
                return float(row[index])
            except (TypeError, ValueError):
                return None

        for row in reader:
            if not row or all(not c.strip() for c in row):
                continue
            stats["rows"] += 1
            if len(row) <= need:
                continue
            t = cell(row, i_time)
            if t is not None and t > 0:
                stats["times"].append(t)
            cpu = cell(row, i_cpu)
            if cpu is not None:
                stats["cpu_max"] = cpu if stats["cpu_max"] is None else max(stats["cpu_max"], cpu)
            gpu = cell(row, i_gpu)
            if gpu is not None:
                stats["gpu_max"] = gpu if stats["gpu_max"] is None else max(stats["gpu_max"], gpu)
    return stats


def parse_run(run_dir: Path):
    """Parse one benchmark run directory into the contract run dict (or None)."""
    summary_path = run_dir / "summary.json"
    if not summary_path.is_file():
        return None
    try:
        summary = json.loads(summary_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise PerfError(f"{summary_path}: unreadable benchmark summary: {exc}") from exc
    data = summary.get("Data") if isinstance(summary, dict) else None
    if not isinstance(data, dict):
        raise PerfError(f"{summary_path}: no Data object")

    run_id = run_dir.name
    frames = _read_frames(run_dir / "frames.csv")

    if data.get("MFXEnabled") is True:
        upscaler, quality_index = "MetalFX", data.get("MFXQuality")
    elif data.get("FSR2Enabled") is True:
        upscaler, quality_index = "FSR2", data.get("FSR2Quality")
    elif data.get("FSR3Enabled") is True:
        upscaler, quality_index = "FSR3", data.get("FSR3Quality")
    else:
        upscaler, quality_index = "Off", None

    if data.get("MFXFrameGenEnabled") is True:
        frame_gen = "MetalFX"
    elif data.get("FSR3FrameGenEnabled") is True:
        frame_gen = "FSR3"
    else:
        frame_gen = "Off"

    if data.get("DRSEnabled") is True:
        drs_min = data.get("DRSMinimalResolutionPercentage")
        drs_max = data.get("DRSMaximalResolutionPercentage")
        drs_target = data.get("DRSTargetFPS")
        if all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in (drs_min, drs_max, drs_target)):
            drs = f"{int(drs_min)}-{int(drs_max)}@{int(drs_target)}"
        else:
            drs = "on"
    else:
        drs = "off"

    width, height = data.get("renderWidth"), data.get("renderHeight")
    output = (f"{int(width)}x{int(height)}"
              if isinstance(width, (int, float)) and isinstance(height, (int, float)) else None)

    times = sorted(frames["times"])
    real_frames = frames["rows"]
    displayed_frames = data.get("frameNumber")
    if not isinstance(displayed_frames, (int, float)) or isinstance(displayed_frames, bool):
        displayed_frames = real_frames
    displayed_frames = int(displayed_frames)

    def _num(key):
        value = data.get(key)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return round(float(value), 3)
        return None

    real_ms_p50 = _percentile(times, 50)
    real_ms_p95 = _percentile(times, 95)
    real_ms_p99 = _percentile(times, 99)
    real_fps = (1000.0 / (sum(times) / len(times))) if times else None

    run_time = _parse_run_time(run_id)
    if run_time is None:
        try:
            mtime = summary_path.stat().st_mtime
            run_time = datetime.datetime.fromtimestamp(mtime).astimezone().isoformat(timespec="seconds")
        except OSError:
            run_time = None

    return {
        "id": run_id,
        "time": run_time,
        "game_version": data.get("gameVersion") if isinstance(data.get("gameVersion"), str) else None,
        "output": output,
        "upscaler": upscaler,
        "upscaler_quality": _quality_name(upscaler, quality_index, data.get("gameVersion")),
        "frame_gen": frame_gen,
        "drs": drs,
        "vsync": bool(data.get("verticalSync") is True),
        "avg_fps": _num("averageFps"),
        "min_fps": _num("minFps"),
        "max_fps": _num("maxFps"),
        "real_frames": real_frames,
        "displayed_frames": displayed_frames,
        "real_ms_p50": round(real_ms_p50, 3) if real_ms_p50 is not None else None,
        "real_ms_p95": round(real_ms_p95, 3) if real_ms_p95 is not None else None,
        "real_ms_p99": round(real_ms_p99, 3) if real_ms_p99 is not None else None,
        "real_fps": round(real_fps, 3) if real_fps is not None else None,
        "gpu_mb_max": round(frames["gpu_max"], 1) if frames["gpu_max"] is not None else None,
        "cpu_mb_max": round(frames["cpu_max"], 1) if frames["cpu_max"] is not None else None,
    }


def parse_runs(bench_dir, monitor_dir=None) -> list:
    """All benchmark runs under bench_dir, newest first.

    With monitor_dir, each run also carries `monitor`: the GPU clock, power,
    temperature and thermal-pressure summary of the perf_monitor samples that
    fall inside the run's window (None when no recording covers it).
    """
    directory = Path(bench_dir)
    if not directory.is_dir():
        return []
    samples = load_monitor_samples(monitor_dir) if monitor_dir else []
    runs = []
    for child in sorted(directory.iterdir()):
        if not child.is_dir():
            continue
        run = parse_run(child)
        if run is not None:
            run["monitor"] = monitor_for_run(samples, _run_window_epochs(child, run["id"]))
            runs.append(run)
    runs.sort(key=lambda r: r["id"], reverse=True)
    return runs


def _run_scale_mpx(run):
    """Render megapixels for the fit, or None when the scale is unknown."""
    output = run.get("output")
    if not output or "x" not in output:
        return None
    try:
        width, height = (int(v) for v in output.split("x", 1))
    except ValueError:
        return None
    if run["upscaler"] == "Off":
        scale = 1.0
    elif run["upscaler"] == "MetalFX" and run.get("upscaler_quality") in RENDER_SCALE:
        scale = RENDER_SCALE[run["upscaler_quality"]]
    else:
        return None
    return (width * height) * (scale * scale) / 1e6


# --------------------------------------------------------------------------- #
# monitor join (tools/perf_monitor.py recordings -> per-run telemetry)
# --------------------------------------------------------------------------- #

_PERF_MONITOR = None


def _perf_monitor_module():
    """Load tools/perf_monitor.py by path (python3 -I drops the script dir)."""
    global _PERF_MONITOR
    if _PERF_MONITOR is None:
        path = os.path.join(HERE, "perf_monitor.py")
        spec = importlib.util.spec_from_file_location("macwall_observer_monitor", path)
        if spec is None or spec.loader is None:
            raise PerfError(f"cannot load {path}")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        _PERF_MONITOR = module
    return _PERF_MONITOR


def load_monitor_samples(monitor_dir) -> list:
    """Every sample from monitor-*.jsonl recordings in monitor_dir, time-sorted."""
    directory = Path(monitor_dir)
    if not directory.is_dir():
        return []
    files = sorted(p for p in directory.iterdir()
                   if p.is_file() and p.name.startswith("monitor-") and p.suffix == ".jsonl")
    if not files:
        return []
    module = _perf_monitor_module()
    samples = []
    for path in files:
        try:
            loaded, _skipped = module.load_samples(path)
        except OSError:
            continue
        samples.extend(loaded)
    samples.sort(key=lambda s: s["t"])
    return samples


def _run_window_epochs(run_dir: Path, run_id: str):
    """(start, end) epoch seconds of a benchmark run, or None.

    The run directory name is the start (local time, second resolution); the
    game writes summary.json when the run ends, so its mtime is the end.
    """
    match = RUN_ID_RE.match(run_id)
    if not match:
        return None
    y, mo, d, h, mi, s = (int(v) for v in match.groups())
    start = datetime.datetime(y, mo, d, h, mi, s).astimezone().timestamp()
    try:
        end = (run_dir / "summary.json").stat().st_mtime
    except OSError:
        return None
    if end <= start:
        return None
    return start, end


def monitor_for_run(samples, window) -> dict | None:
    """Compact telemetry for one run window, or None when nothing covers it."""
    if not samples or window is None:
        return None
    start, end = window
    summary = _perf_monitor_module().summarize_window(samples, start, end)
    if not summary.get("samples"):
        return None
    # A recording that started late or stopped early covers only part of the run.
    covered = summary.get("duration_s") or 0.0
    share = covered / (end - start) if end > start else 0.0
    pstates = summary.get("pstate_share") or {}
    throttle = summary.get("throttle_deltas") or {}
    temps = summary.get("temps_c") or {}
    power = summary.get("gpu_power_w") or {}
    game = summary.get("game_cpu_pct") or {}
    return {
        "samples": summary["samples"],
        "coverage": round(min(share, 1.0), 3),
        "gpu_w_mean": power.get("mean"),
        "gpu_w_max": power.get("max"),
        "active_mhz_mean": summary.get("active_mhz_mean"),
        "top_pstate": summary.get("top_pstate"),
        "top_clock_share": pstates.get(TOP_PSTATE_FALLBACK),
        "soc_temp_max": temps.get("soc_max") if temps.get("soc_max") is not None else temps.get("max"),
        "thermal_pressure_max": summary.get("thermal_pressure_max"),
        "throttle_total": throttle.get("Total"),
        "game_cpu_mean": game.get("mean"),
    }


def compute_fit(runs):
    """Least squares of real_ms_p50 ~ fixed + k * render MPx over eligible runs."""
    points = []
    versions = set()
    for run in runs:
        if run.get("frame_gen") != "Off" or run.get("drs") != "off":
            continue
        # VSync quantises frame times to display intervals, so a capped run
        # says nothing about the render cost behind it.
        if run.get("vsync"):
            continue
        if run.get("real_ms_p50") is None:
            continue
        mpx = _run_scale_mpx(run)
        if mpx is None:
            continue
        points.append((mpx, run["real_ms_p50"]))
        versions.add(run.get("game_version") or "?")
    n = len(points)
    if n < 3:
        return None
    mean_x = sum(p[0] for p in points) / n
    mean_y = sum(p[1] for p in points) / n
    denom = sum((p[0] - mean_x) ** 2 for p in points)
    if denom == 0:
        return None
    k = sum((p[0] - mean_x) * (p[1] - mean_y) for p in points) / denom
    fixed = mean_y - k * mean_x
    return {
        "fixed_ms": round(fixed, 3),
        "ms_per_render_mpx": round(k, 3),
        "n": n,
        "note": (f"least squares of real p50 ms over {n} runs: fixed + k x render MPx "
                 "(frame gen off, DRS off, vsync off, fixed MetalFX scale or native; "
                 f"game versions {', '.join(sorted(versions))})"),
    }


# --------------------------------------------------------------------------- #
# context / state
# --------------------------------------------------------------------------- #

class Context:
    """Resolved paths plus lazily loaded presets, shipped options and settings."""

    def __init__(self, args):
        self.game_dir = _abs(args.game or DEFAULT_GAME)
        self.settings_path = Path(_abs(args.settings or DEFAULT_SETTINGS))
        bench = args.bench_dir or os.path.join(str(self.settings_path.parent), "benchmarkResults")
        self.bench_dir = Path(_abs(bench))
        self.backups_dir = Path(_abs(args.backups or DEFAULT_BACKUPS))
        self.state_out = Path(_abs(args.state_out or DEFAULT_STATE_OUT))
        self.options_path = Path(_abs(args.options or os.path.join(self.game_dir, OPTIONS_REL)))
        self.monitor_dir = Path(_abs(getattr(args, "monitor_dir", None) or DEFAULT_MONITOR_DIR))
        self.presets_doc = load_presets()
        self.shipped = ShippedOptions(self.options_path)

    def settings(self):
        """UserSettings object, or None when the file does not exist."""
        if not self.settings_path.is_file():
            if self.settings_path.exists():
                raise PerfError(f"{self.settings_path} is not a regular file")
            return None
        return UserSettings(self.settings_path)

    def current_watched(self, settings):
        """Watched keys in preset-file order: [{group, name, value}]."""
        out = []
        for group, name in self.presets_doc["watched"]:
            found, value = settings.value(group, name) if settings is not None else (False, None)
            out.append({"group": group, "name": name, "value": value if found else None})
        return out

    def preset_states(self, settings):
        """Per-preset contract entries (changes with from/to, pending, validity)."""
        for preset in self.presets_doc["presets"]:
            entries, valid, reason = analyze_preset(preset, settings, self.settings_path, self.shipped)
            yield preset, entries, pending_entries(entries), valid, reason


def build_state(ctx: Context) -> dict:
    settings = ctx.settings()
    running = game_running()
    presets_state = []
    active = None
    for preset, entries, pending, valid, reason in ctx.preset_states(settings):
        changes = [
            {"group": e["group"], "name": e["name"], "from": e["current"], "to": e["to"]}
            for e in entries
        ]
        presets_state.append({
            "id": preset["id"],
            "label": preset["label"],
            "description": preset["description"],
            "changes": changes,
            "pending": len(pending),
            "valid": bool(valid),
            "invalid_reason": None if valid else (reason or "preset is not applicable"),
        })
        if active is None and valid and not pending:
            active = preset["id"]
    runs = parse_runs(ctx.bench_dir, ctx.monitor_dir)
    return {
        "schema": STATE_SCHEMA,
        "generated": _local_now_iso(),
        "game_dir": ctx.game_dir,
        "settings_path": str(ctx.settings_path),
        "settings_found": settings is not None,
        "game_running": running,
        "current": ctx.current_watched(settings),
        "presets": presets_state,
        "active_preset": active,
        "backups": backups_state(ctx.backups_dir),
        "runs": runs,
        "fit": compute_fit(runs),
    }


# --------------------------------------------------------------------------- #
# commands: state / runs / compare
# --------------------------------------------------------------------------- #

def cmd_state(args, ctx: Context) -> int:
    state = build_state(ctx)
    payload = json.dumps(state, indent=2, ensure_ascii=False) + "\n"
    write_atomic(ctx.state_out, payload.encode("utf-8"))
    if args.json:
        sys.stdout.write(payload)
        return 0
    pending_bits = ", ".join(f"{p['id']} pending {p['pending']}" + ("" if p["valid"] else " (invalid)")
                             for p in state["presets"])
    fit = state["fit"]
    fit_bit = f"fit n={fit['n']}" if fit else "fit unavailable"
    print(f"state: settings={'ok' if state['settings_found'] else 'missing'} "
          f"game={'running' if state['game_running'] else 'idle'} "
          f"presets=[{pending_bits}] "
          f"active={state['active_preset'] or 'none'} "
          f"backups={len(state['backups'])} runs={len(state['runs'])} {fit_bit} "
          f"-> {_display_path(ctx.state_out)}")
    return 0


def refresh_state(ctx: Context) -> None:
    """Rewrite the state file after a settings change so readers (the TUI) see it.

    A failure here never undoes the change that already succeeded: it is
    reported, and `state` can be rerun by hand.
    """
    try:
        state = build_state(ctx)
        payload = json.dumps(state, indent=2, ensure_ascii=False) + "\n"
        write_atomic(ctx.state_out, payload.encode("utf-8"))
        print(f"state refreshed -> {_display_path(ctx.state_out)}")
    except (PerfError, OSError) as exc:
        sys.stderr.write(f"perf_bench: warning: state refresh failed ({exc}); run `state` again\n")


def _upscaler_label(run) -> str:
    quality = run.get("upscaler_quality")
    return f"{run['upscaler']}/{quality}" if quality else run["upscaler"]


def _fit_line(fit) -> str:
    if not fit:
        return "fit: unavailable (needs at least 3 runs with frame gen off, DRS off and a known scale)"
    return (f"fit: real p50 = {fit['fixed_ms']:.2f} ms + {fit['ms_per_render_mpx']:.2f} ms/MPx "
            f"x render MPx (n={fit['n']})")


def cmd_runs(args, ctx: Context) -> int:
    runs = parse_runs(ctx.bench_dir, ctx.monitor_dir)
    if not runs:
        print(f"no benchmark runs under {ctx.bench_dir}")
        return 0
    headers = ["time", "ver", "output", "upscaler", "fg", "drs", "vsync",
               "avg fps", "min fps", "p50 ms", "p99 ms", "real fps", "disp/real"]
    aligns = ["l", "l", "l", "l", "l", "l", "l", "r", "r", "r", "r", "r", "r"]
    rows = []
    for run in runs:
        ratio = (run["displayed_frames"] / run["real_frames"]) if run["real_frames"] else None
        rows.append([
            (run["time"] or "-").replace("T", " "),
            run["game_version"] or "-",
            run["output"] or "-",
            _upscaler_label(run),
            run["frame_gen"],
            run["drs"],
            _fmt_num(run["vsync"]),
            _fmt_num(run["avg_fps"], 2),
            _fmt_num(run["min_fps"], 2),
            _fmt_num(run["real_ms_p50"], 2),
            _fmt_num(run["real_ms_p99"], 2),
            _fmt_num(run["real_fps"], 2),
            f"{ratio:.2f}x" if ratio else "-",
        ])
    _print_table(headers, rows, aligns)
    monitored = [run for run in runs if run.get("monitor")]
    if monitored:
        print()
        print("telemetry (perf_monitor samples inside each run):")
        mrows = []
        for run in monitored:
            mon = run["monitor"]
            mrows.append([
                (run["time"] or "-").replace("T", " "),
                _fmt_num(run["avg_fps"], 2),
                _fmt_num(mon["gpu_w_mean"], 1),
                _fmt_num(mon["active_mhz_mean"], 0),
                f"{mon['top_clock_share'] * 100:.0f}%" if mon["top_clock_share"] is not None else "-",
                _fmt_num(mon["soc_temp_max"], 1),
                _fmt_num(mon["thermal_pressure_max"]),
                _fmt_num(mon["throttle_total"]),
                _fmt_num(mon["game_cpu_mean"], 0),
                f"{mon['coverage'] * 100:.0f}%",
            ])
        _print_table(["time", "avg fps", "GPU W", "GPU MHz", "@1296", "die C", "therm",
                      "throttle", "game CPU%", "covered"], mrows,
                     ["l", "r", "r", "r", "r", "r", "r", "r", "r", "r"])
    print()
    print(_fit_line(compute_fit(runs)))
    return 0


def _resolve_run(runs, needle: str) -> dict:
    for run in runs:
        if run["id"] == needle:
            return run
    matches = [run for run in runs if run["id"].startswith(needle) or needle in run["id"]]
    if len(matches) == 1:
        return matches[0]
    if not matches:
        raise PerfError(f"no benchmark run matches {needle!r}")
    names = ", ".join(r["id"] for r in matches)
    raise PerfError(f"benchmark run {needle!r} is ambiguous: {names}")


def _delta(a, b):
    """(absolute delta, percent delta) or (None, None) when not computable."""
    if a is None or b is None:
        return None, None
    diff = b - a
    pct = (diff / a * 100.0) if a not in (0, 0.0) else None
    return diff, pct


def cmd_compare(args, ctx: Context) -> int:
    runs = parse_runs(ctx.bench_dir)
    run_a = _resolve_run(runs, args.run_a)
    run_b = _resolve_run(runs, args.run_b)
    print(f"A: {run_a['id']}  ({(run_a['time'] or '-').replace('T', ' ')})")
    print(f"B: {run_b['id']}  ({(run_b['time'] or '-').replace('T', ' ')})")
    print()
    rows = []

    def text_row(label, key):
        rows.append([label, _fmt_val(run_a.get(key)), _fmt_val(run_b.get(key)), "", ""])

    def num_row(label, key, digits=2):
        a, b = run_a.get(key), run_b.get(key)
        diff, pct = _delta(a, b)
        if isinstance(a, int) and isinstance(b, int):
            diff_s = f"{diff:+d}" if diff is not None else "-"
        else:
            diff_s = f"{diff:+.{digits}f}" if diff is not None else "-"
        pct_s = f"{pct:+.1f}%" if pct is not None else "-"
        rows.append([label, _fmt_num(a, digits), _fmt_num(b, digits), diff_s, pct_s])

    text_row("game_version", "game_version")
    text_row("output", "output")
    rows.append(["upscaler", _upscaler_label(run_a), _upscaler_label(run_b), "", ""])
    text_row("frame_gen", "frame_gen")
    text_row("drs", "drs")
    text_row("vsync", "vsync")
    num_row("avg_fps", "avg_fps")
    num_row("min_fps", "min_fps")
    num_row("max_fps", "max_fps")
    num_row("real_frames", "real_frames", 0)
    num_row("displayed_frames", "displayed_frames", 0)
    ratio_a = (run_a["displayed_frames"] / run_a["real_frames"]) if run_a["real_frames"] else None
    ratio_b = (run_b["displayed_frames"] / run_b["real_frames"]) if run_b["real_frames"] else None
    diff, pct = _delta(ratio_a, ratio_b)
    rows.append([
        "disp/real",
        f"{ratio_a:.2f}x" if ratio_a else "-",
        f"{ratio_b:.2f}x" if ratio_b else "-",
        f"{diff:+.2f}x" if diff is not None else "-",
        f"{pct:+.1f}%" if pct is not None else "-",
    ])
    num_row("real_ms_p50", "real_ms_p50")
    num_row("real_ms_p95", "real_ms_p95")
    num_row("real_ms_p99", "real_ms_p99")
    num_row("real_fps", "real_fps")
    num_row("gpu_mb_max", "gpu_mb_max", 1)
    num_row("cpu_mb_max", "cpu_mb_max", 1)
    _print_table(["metric", "A", "B", "delta", "delta %"], rows, ["l", "r", "r", "r", "r"])

    print()
    data_a = _summary_data(ctx.bench_dir / run_a["id"]) or {}
    data_b = _summary_data(ctx.bench_dir / run_b["id"]) or {}
    keys = sorted(set(data_a) | set(data_b))
    diff_rows = []
    for key in keys:
        va, vb = data_a.get(key), data_b.get(key)
        if not _values_equal(va, vb):
            diff_rows.append([key, _fmt_val(va), _fmt_val(vb)])
    print("settings diff (summary.json Data keys that differ):")
    if diff_rows:
        _print_table(["key", "A", "B"], diff_rows)
    else:
        print("  none (all summary.json Data keys identical)")
    return 0


def _summary_data(run_dir: Path):
    path = run_dir / "summary.json"
    if not path.is_file():
        return None
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    data = doc.get("Data") if isinstance(doc, dict) else None
    return data if isinstance(data, dict) else None


# --------------------------------------------------------------------------- #
# commands: presets / diff / apply / rollback / backups
# --------------------------------------------------------------------------- #

def cmd_presets(args, ctx: Context) -> int:
    settings = ctx.settings()
    rows = []
    for preset, entries, pending, valid, reason in ctx.preset_states(settings):
        rows.append([
            preset["id"],
            preset["label"],
            f"{len(pending)}/{len(entries)}",
            "yes" if valid else "no",
            "" if valid else (reason or "not applicable"),
        ])
    _print_table(["id", "label", "pending", "valid", "reason"], rows, ["l", "l", "r", "l", "l"])
    if settings is None:
        print(f"\nUserSettings.json not found: {ctx.settings_path}")
    return 0


def _print_diff_table(entries) -> None:
    rows = []
    for entry in entries:
        if entry["problem"] is not None:
            state = f"INVALID: {entry['problem']}"
        elif _values_equal(entry["current"], entry["to"]):
            state = "unchanged"
        elif entry["index"] is not None:
            state = f"set value + index {entry['index']}"
        else:
            state = "set value"
        rows.append([
            entry["group"],
            entry["name"],
            _fmt_val(entry["current"]),
            _fmt_val(entry["to"]),
            state,
        ])
    _print_table(["group", "name", "current", "target", "action"], rows, ["l", "l", "l", "l", "l"])


def cmd_diff(args, ctx: Context) -> int:
    preset = find_preset(ctx.presets_doc, args.preset)
    settings = ctx.settings()
    entries, valid, reason = analyze_preset(preset, settings, ctx.settings_path, ctx.shipped)
    print(f"preset: {preset['id']}  ({preset['label']})")
    print(f"        {preset['description']}")
    print()
    _print_diff_table(entries)
    print()
    pending = pending_entries(entries)
    if valid:
        print(f"valid: yes; {len(pending)} of {len(entries)} change(s) pending")
    else:
        print(f"valid: no; {reason}")
    return 0


def verify_applied(settings_path, expected) -> list:
    """Re-read the written file and confirm every target landed.

    `expected` is a list of dicts with group, name, to, index (index None for
    scalar options). Returns human-readable mismatch lines; empty means good.
    """
    problems = []
    try:
        settings = UserSettings(settings_path)
    except PerfError as exc:
        return [f"cannot re-read {settings_path}: {exc}"]
    for item in expected:
        label = f"{item['group']}/{item['name']}"
        loc = settings.locate(item["group"], item["name"])
        if loc is None:
            problems.append(f"{label}: option vanished after write")
            continue
        entry = loc[2]
        if "value" not in entry or not _values_equal(entry.get("value"), item["to"]):
            problems.append(f"{label}: value is {_fmt_val(entry.get('value'))}, expected {_fmt_val(item['to'])}")
        if item.get("index") is not None:
            index = entry.get("index")
            if not _values_equal(index, item["index"]):
                problems.append(f"{label}: index is {_fmt_val(index)}, expected {item['index']}")
    return problems


def _expected_targets(entries) -> list:
    return [
        {"group": e["group"], "name": e["name"], "to": e["to"], "index": e["index"]}
        for e in entries if e["problem"] is None
    ]


def cmd_apply(args, ctx: Context) -> int:
    preset = find_preset(ctx.presets_doc, args.preset)
    if game_running():
        raise Refusal(f"{GAME_PROCESS} is running; close the game before changing UserSettings.json")
    settings = ctx.settings()
    entries, valid, reason = analyze_preset(preset, settings, ctx.settings_path, ctx.shipped)
    print(f"preset: {preset['id']}  ({preset['label']})")
    print(f"        {preset['description']}")
    print()
    _print_diff_table(entries)
    print()
    if settings is None:
        raise PerfError(f"UserSettings.json not found: {ctx.settings_path}")
    if not valid:
        raise Refusal(f"preset {preset['id']} is invalid: {reason}")
    pending = [e for e in entries if e["problem"] is None and not _values_equal(e["current"], e["to"])]
    if not pending:
        print(f"already at {preset['id']}: nothing to do")
        return 0
    if args.dry_run:
        print(f"dry run: would write {len(pending)} change(s) to {ctx.settings_path}; nothing written")
        return 0
    if not args.yes:
        if not sys.stdin.isatty():
            raise Refusal("stdin is not a tty; pass --yes to apply (the TUI confirms first)")
        sys.stdout.write(f'Type "yes" to write these {len(pending)} change(s) to {ctx.settings_path}: ')
        sys.stdout.flush()
        answer = sys.stdin.readline()
        if answer.strip() != "yes":
            raise Refusal("aborted; UserSettings.json left untouched")

    edits = plan_edits(pending)
    new_text = patch_text(settings.text, edits)
    original_bytes = settings.raw
    original_mode = os.stat(ctx.settings_path).st_mode & 0o7777

    backup_path = create_backup(ctx.settings_path, ctx.backups_dir)
    print(f"backup: {_display_path(backup_path)}")
    write_atomic(ctx.settings_path, new_text.encode("utf-8"), mode=original_mode)

    expected = _expected_targets(pending)
    problems = verify_applied(ctx.settings_path, expected)
    if problems:
        sys.stderr.write("perf_bench: error: verification failed after write:\n")
        for problem in problems:
            sys.stderr.write(f"  {problem}\n")
        try:
            write_atomic(ctx.settings_path, original_bytes, mode=original_mode)
            sys.stderr.write(f"perf_bench: restored {ctx.settings_path} from backup {_display_path(backup_path)}\n")
        except OSError as exc:
            sys.stderr.write(f"perf_bench: error: could not restore backup: {exc}\n")
        return 1
    print(f"applied {preset['id']}: {len(pending)} change(s) written and verified "
          f"({ctx.settings_path})")
    refresh_state(ctx)
    return 0


def cmd_rollback(args, ctx: Context) -> int:
    if game_running():
        raise Refusal(f"{GAME_PROCESS} is running; close the game before changing UserSettings.json")
    settings_path = ctx.settings_path
    current_bytes = None
    current_mode = None
    if settings_path.is_file():
        current_bytes = settings_path.read_bytes()
        current_mode = os.stat(settings_path).st_mode & 0o7777
    elif settings_path.exists():
        raise PerfError(f"{settings_path} is not a regular file")

    chosen = None
    target_bytes = None
    if args.file:
        chosen = Path(_abs(args.file))
        if not chosen.is_file():
            raise PerfError(f"backup file not found: {chosen}")
        target_bytes = chosen.read_bytes()
    else:
        for candidate in list_backups(ctx.backups_dir):
            try:
                blob = candidate.read_bytes()
            except OSError as exc:
                raise PerfError(f"cannot read backup {candidate}: {exc}") from exc
            if current_bytes is None or blob != current_bytes:
                chosen = candidate
                target_bytes = blob
                break
        if chosen is None:
            raise PerfError(f"no backup differs from {settings_path} (nothing to roll back to)")

    if current_bytes is None:
        # Settings file missing: take the mode from the backup we restore.
        current_mode = os.stat(chosen).st_mode & 0o7777
        print(f"rollback: {settings_path} was missing; restoring {_display_path(chosen)}")
    else:
        print(f"rollback: restoring {_display_path(chosen)} over {settings_path}")
    pre_rollback_backup = None
    if current_bytes is not None:
        pre_rollback_backup = create_backup(settings_path, ctx.backups_dir)
        print(f"backup: {_display_path(pre_rollback_backup)} (current file saved before rollback)")
    write_atomic(settings_path, target_bytes, mode=current_mode)
    after = settings_path.read_bytes() if settings_path.is_file() else b""
    if after != target_bytes:
        sys.stderr.write("perf_bench: error: restored bytes do not match the backup\n")
        if pre_rollback_backup is not None and current_bytes is not None:
            try:
                write_atomic(settings_path, current_bytes, mode=current_mode)
                sys.stderr.write(f"perf_bench: restored pre-rollback state from {_display_path(pre_rollback_backup)}\n")
            except OSError as exc:
                sys.stderr.write(f"perf_bench: error: could not restore pre-rollback state: {exc}\n")
        return 1
    print(f"restored {len(after)} bytes and verified they match {_display_path(chosen)}")
    refresh_state(ctx)
    return 0


def cmd_backups(args, ctx: Context) -> int:
    files = list_backups(ctx.backups_dir)
    if not files:
        print(f"no backups in {_display_path(ctx.backups_dir)}")
        return 0
    rows = []
    for path in files:
        try:
            size = path.stat().st_size
        except OSError:
            size = 0
        rows.append([_display_path(path), backup_time_iso(path), str(size)])
    _print_table(["file", "time", "bytes"], rows, ["l", "l", "r"])
    print(f"\n{len(files)} backup(s) in {_display_path(ctx.backups_dir)} (kept: newest {MAX_BACKUPS})")
    return 0


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #

def _add_global_options(parser, suppress_defaults=False):
    def default(value):
        return argparse.SUPPRESS if suppress_defaults else value

    parser.add_argument("--game", metavar="DIR", default=default(None),
                        help="game install (default $GAME/$CP2077_GAME, then %s)" % DEFAULT_GAME)
    parser.add_argument("--settings", metavar="PATH", default=default(None),
                        help="UserSettings.json (default %s)" % DEFAULT_SETTINGS)
    parser.add_argument("--bench-dir", dest="bench_dir", metavar="DIR", default=default(None),
                        help="benchmarkResults dir (default: sibling of the settings file)")
    parser.add_argument("--backups", metavar="DIR", default=default(None),
                        help="backup dir (default %s)" % DEFAULT_BACKUPS)
    parser.add_argument("--state-out", dest="state_out", metavar="PATH", default=default(None),
                        help="state file (default %s)" % DEFAULT_STATE_OUT)
    parser.add_argument("--options", metavar="PATH", default=default(None),
                        help="shipped options.json (default <game>/%s)" % OPTIONS_REL)
    parser.add_argument("--monitor-dir", dest="monitor_dir", metavar="DIR", default=default(None),
                        help="perf_monitor recordings (default %s)" % DEFAULT_MONITOR_DIR)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="perf_bench.py",
        description="Perf state, benchmark runs and settings presets for Cyberpunk 2077 on macOS.",
    )
    _add_global_options(parser)
    sub = parser.add_subparsers(dest="command", metavar="COMMAND")
    sub.required = True

    def add(name, help_text):
        common = argparse.ArgumentParser(add_help=False)
        _add_global_options(common, suppress_defaults=True)
        return sub.add_parser(name, parents=[common], help=help_text, description=help_text)

    p_state = add("state", "Build the contract state, write out/perf/state.json and print a summary.")
    p_state.add_argument("--json", action="store_true", help="print the state JSON instead of a summary")
    p_state.set_defaults(func=cmd_state)

    p_runs = add("runs", "Table of benchmark runs (newest first) plus the fit line.")
    p_runs.set_defaults(func=cmd_runs)

    p_compare = add("compare", "Side-by-side comparison of two runs with deltas and a settings diff.")
    p_compare.add_argument("run_a", metavar="RUN_A", help="run id (or unique substring)")
    p_compare.add_argument("run_b", metavar="RUN_B", help="run id (or unique substring)")
    p_compare.set_defaults(func=cmd_compare)

    p_presets = add("presets", "List presets with pending change counts and validity.")
    p_presets.set_defaults(func=cmd_presets)

    p_diff = add("diff", "Per-change table current -> target for one preset.")
    p_diff.add_argument("preset", metavar="PRESET", help="preset id")
    p_diff.set_defaults(func=cmd_diff)

    p_apply = add("apply", "Apply one preset to UserSettings.json (backup, atomic write, verify).")
    p_apply.add_argument("preset", metavar="PRESET", help="preset id")
    p_apply.add_argument("--dry-run", dest="dry_run", action="store_true",
                         help="print the diff and exit without writing anything")
    p_apply.add_argument("--yes", action="store_true",
                         help="skip the interactive yes prompt (required when stdin is not a tty)")
    p_apply.set_defaults(func=cmd_apply)

    p_rollback = add("rollback", "Restore a backup, saving the current file first so it is reversible.")
    p_rollback.add_argument("--file", metavar="F", default=None,
                            help="restore this backup file instead of the newest one that differs")
    p_rollback.set_defaults(func=cmd_rollback)

    p_backups = add("backups", "List UserSettings backups.")
    p_backups.set_defaults(func=cmd_backups)

    return parser


def main(argv=None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        ctx = Context(args)
        return args.func(args, ctx)
    except Refusal as exc:
        sys.stderr.write(f"perf_bench: refused: {exc}\n")
        return 2
    except PerfError as exc:
        sys.stderr.write(f"perf_bench: error: {exc}\n")
        return 1
    except KeyboardInterrupt:
        sys.stderr.write("perf_bench: interrupted\n")
        return 1


if __name__ == "__main__":
    sys.exit(main())
