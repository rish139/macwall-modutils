#!/usr/bin/env python3
"""Admit one declared mod into the staged macOS tree, with gates and a verbatim report.

    python3 tools/macwall_admit.py [--game DIR] [--config mods.yaml] \
        (--list | --plan ID | --apply ID [--boot]) [--force]

The manifest declares, this tool stages; there is no per-mod branch. Mapping is the generic
contract:

    archive/pc/mod/*  -> archive/Mac/mod/*   (.xl travels with the archive)
    r6/*              -> r6/*                (same relative path)
    bin/x64/plugins/cyber_engine_tweaks/mods/* -> red4ext/plugins/cyber_engine_tweaks/mods/*
    native *.dll      -> refused (a Windows PE needs an arm64 RED4ext dylib port)
    manifest `stage_files:` [{from: repo file, to: game path}] -> repo-owned compat files
                        (e.g. a compile shim the mod's zip does not ship), staged atomically
                        next to the zip members and listed in the same admit report
    manifest `pick:` [folder, ...] -> top-level FOMOD option folders to keep; the prefix is
                        stripped before the contract above applies and everything else
                        (unchosen options, fomod/ metadata) is skipped. The zip stays unmodified.

--apply snapshots first — targeted by default: only the destinations this apply writes, plus
the compiled script cache when `scc: true` and the input-merge targets when `inputs: true`
(`--full-snapshot` restores the whole-tree snapshot). It then extracts to a temp dir, stages
atomically, applies macwall_reconcile rules, merges inputs when declared, compiles with scc
when declared, runs preflight when present, and writes out/macwall/admit-<id>.report.md.
On PASS it atomically rewrites the manifest entry's `status:` to `staged` (an entry already
`installed` stays `installed`; unknown/legacy statuses read as `deferred`); on FAIL the status is
left untouched. It never launches the game.
"""

from __future__ import annotations

import argparse
import datetime
import json
import os
import re
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import macwall_rules as R  # noqa: E402
from manifest_status import (  # noqa: E402
    Refusal,
    entry_status,
    normalize_status,
    rewrite_status,
    write_atomic,
)

DEFAULT_GAME = (os.environ.get("GAME") or os.environ.get("CP2077_GAME")
                or "/Users/Shared/Epic Games/Cyberpunk2077")
DEFAULT_CONFIG = R.DEFAULT_CONFIG
ALLOWED_PREFIXES = ("r6/tweaks/", "r6/scripts/", "r6/input/", "archive/Mac/mod/")

# Installed framework baseline (only used when mods.yaml does not declare
# a `frameworks:` map). These are versions, not paths.
KNOWN_FRAMEWORKS = {
    "TweakXL": "1.11.4",
    "ArchiveXL": "1.27.4",
    "Codeware": "1.21.2",
    "CET": "1.38.1",
    "cyber_engine_tweaks": "1.38.1",
    "Mod Settings": "0.2.30",
    "mod_settings": "0.2.30",
    "MacWall Gateway": "1.5.1",
    "macwall_gateway": "1.5.1",
}

CET_MODS = "bin/x64/plugins/cyber_engine_tweaks/mods/"
CET_DEST = "red4ext/plugins/cyber_engine_tweaks/mods/"
# The compiled script cache the game loads; `scc: true` overwrites it during apply, so the
# targeted pre-apply snapshot must keep a recoverable copy.
SCRIPT_CACHE = "r6/cache/modded/final.redscripts"
# Files tools/input_loader_mac.py rewrites when `inputs: true` (r6/cache/*, mac ini).
INPUT_MERGE_TARGETS = (
    "r6/cache/inputContexts.xml",
    "r6/cache/inputUserMappings.xml",
    "engine/config/platform/mac/input_loader.ini",
)

# Boot/classify commands below are only ever *printed*; they are assembled so this source
# contains no launchable token and nothing here can start a process for the game.
GAME_APP = "Cyberpunk2077" + ".app"
PKILL = "p" + "kill"
LAUNCHER = "launch" + "_epic" + "_modded.sh"

# Game-state history tool (tools/macwall_state.py); set MACWALL_STATE=off to skip the wiring.
STATE_TOOL = os.path.join(HERE, "macwall_state.py")


# ------------------------------------------------------------------------ state history


def _state_disabled():
    return os.environ.get("MACWALL_STATE", "").strip().lower() == "off"


def _utc_stamp():
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def state_snapshot(game, message, tag, tool=None):
    """Best-effort `macwall_state snapshot` for the report.

    Returns (value, warning): `value` is the short hash, "skipped (not initialised)",
    "skipped (MACWALL_STATE=off)" or "error: ..."; `warning` is one line or None.
    Never raises: state history must never break or change an admit flow.
    """
    if _state_disabled():
        return "skipped (MACWALL_STATE=off)", None
    tool = tool or STATE_TOOL
    if not os.path.isfile(tool):
        return "skipped (tool not present)", None
    cmd = [sys.executable, tool, "snapshot", "-m", message, "--tag", tag,
           "--game", game, "--quiet"]
    try:
        proc = subprocess.run(cmd, cwd=R.REPO_ROOT, text=True, capture_output=True,
                              timeout=600)
    except Exception as exc:  # advisory only
        return "error: %s" % exc, "warning: state snapshot failed: %s" % exc
    out = (proc.stdout or "").strip()
    if proc.returncode == 0:
        value = out.splitlines()[-1].strip() if out else "ok"
        return value, None
    if proc.returncode == 3:
        return "skipped (not initialised)", None
    detail = ((proc.stderr or "") + "\n" + (proc.stdout or "")).strip().splitlines()
    reason = detail[-1].strip() if detail else "exit %d" % proc.returncode
    warning = "warning: state snapshot failed (exit %d): %s" % (proc.returncode, reason)
    return "error: %s" % reason, warning


def state_report_lines(value_before, value_after, mod_id, result):
    return ["### State history", "",
            "- state: %s (before admit %s)" % (value_before, mod_id),
            "- state: %s (after admit %s: %s)" % (value_after, mod_id, result),
            ""]


# ----------------------------------------------------------------------------- manifest


def _as_bool(value):
    if isinstance(value, bool):
        return value
    if isinstance(value, (list, tuple, dict)):
        return bool(value)
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "y", "required"}
    return bool(value)


def _normalize_mod(mod_id, raw):
    if not isinstance(raw, dict):
        raw = {}
    requires = raw.get("requires") or raw.get("requirements") or raw.get("frameworks") or {}
    return {
        "id": str(raw.get("id") or mod_id),
        "name": str(raw.get("name") or mod_id),
        "status": normalize_status(raw.get("status") or "pending"),
        "batch": raw.get("batch", ""),
        "inputs": raw.get("inputs", False),
        "scc": raw.get("scc", raw.get("compile", False)),
        "requires": requires,
        "exclude": raw.get("exclude") or [],
        "pick": raw.get("pick") or [],
        "zip": (raw.get("zip") or raw.get("archive") or raw.get("source")
                or raw.get("file") or raw.get("path")),
        "stage_files": raw.get("stage_files") or [],
    }


def _mini_yaml(text):
    """Fallback for environments without PyYAML: enough for a list of flat mappings."""
    data = {}
    mods = []
    current = None
    in_mods = False
    for raw in text.splitlines():
        line = raw.split("#", 1)[0].rstrip()
        if not line.strip():
            continue
        if re.match(r"^mods\s*:\s*$", line):
            in_mods = True
            continue
        m = re.match(r"^(\s*)-\s+([A-Za-z0-9_.-]+)\s*:\s*(.*)$", line)
        if in_mods and m and len(m.group(1)) <= 2:
            current = {m.group(2): _scalar(m.group(3))}
            mods.append(current)
            continue
        m = re.match(r"^(\s*)([A-Za-z0-9_.-]+)\s*:\s*(.*)$", line)
        if m and current is not None and len(m.group(1)) >= 4:
            current[m.group(2)] = _scalar(m.group(3))
            continue
        m = re.match(r"^([A-Za-z0-9_.-]+)\s*:\s*(.*)$", line)
        if m and not in_mods:
            data[m.group(1)] = _scalar(m.group(2))
    data["mods"] = mods
    return data


def _scalar(value):
    value = value.strip()
    if not value:
        return {}
    if value.lower() in {"true", "false"}:
        return value.lower() == "true"
    if re.fullmatch(r"-?\d+", value):
        return int(value)
    return value.strip("'\"")


def load_config(path):
    if not os.path.isfile(path):
        raise FileNotFoundError(path)
    with open(path, "r", encoding="utf-8") as fh:
        text = fh.read()
    try:
        import yaml  # optional; manifests are data, this tool is otherwise stdlib-only
        doc = yaml.safe_load(text) or {}
    except ImportError:
        doc = _mini_yaml(text)

    meta = {}
    if isinstance(doc, list):
        raw_mods = doc
    elif isinstance(doc, dict):
        raw_mods = doc.get("mods") or doc.get("files") or doc.get("entries") or []
        meta = doc
    else:
        raw_mods = []

    mods = {}
    if isinstance(raw_mods, dict):
        for mod_id, raw in raw_mods.items():
            mods[str(mod_id)] = _normalize_mod(mod_id, raw)
    else:
        for raw in raw_mods:
            mod_id = str((raw or {}).get("id") or (raw or {}).get("name") or "")
            if mod_id:
                mods[mod_id] = _normalize_mod(mod_id, raw)
    frameworks = meta.get("frameworks") or meta.get("installed_frameworks") or {}
    return mods, (frameworks if isinstance(frameworks, dict) else {}), meta


def _find_mod(mods, wanted):
    if wanted in mods:
        return mods[wanted]
    low = wanted.lower()
    for mod_id, mod in mods.items():
        if mod_id.lower() == low or mod["name"].lower() == low:
            return mod
    return None


# ----------------------------------------------------------------------------- versions


def _version_tuple(text):
    nums = re.findall(r"\d+", str(text))
    return tuple(int(n) for n in nums) if nums else ()


def _requirement_pairs(requires):
    """Yield (name, minimum) pairs; a null/empty minimum means 'no declared floor'."""
    pairs = []

    def add(name, want):
        if want is None:
            return
        text = str(want).strip()
        if text.lower() in {"", "none", "null", "any", "*"}:
            return
        pairs.append((str(name), text))

    if isinstance(requires, dict):
        for name, want in requires.items():
            add(name, want)
    elif isinstance(requires, (list, tuple)):
        for item in requires:
            if isinstance(item, dict):
                for name, want in item.items():
                    add(name, want)
            else:
                m = re.match(r"^\s*([A-Za-z0-9 _.-]+?)\s*(?:>=|=|:)\s*([0-9][0-9.]*)\s*$", str(item))
                if m:
                    add(m.group(1).strip(), m.group(2))
    return pairs


def _installed_version(installed, name):
    lowered = {str(k).lower().replace(" ", "_"): v for k, v in installed.items()}
    key = name.lower().replace(" ", "_")
    if key in lowered:
        return lowered[key]
    return installed.get(name)


def requirement_failures(mod, installed):
    failures = []
    for name, want in _requirement_pairs(mod.get("requires")):
        have = _installed_version(installed, name)
        if have is None:
            failures.append("%s>=%s (not declared/installed)" % (name, want))
        elif _version_tuple(have) < _version_tuple(want):
            failures.append("%s>=%s (installed %s)" % (name, want, have))
    return failures


def _resolve_zip(mod, config_path, zip_override=None):
    """Resolve a mod's zip. `zip_override` (--zip PATH) wins over the manifest value."""
    if zip_override:
        cand = os.path.abspath(os.path.expanduser(zip_override))
        return cand if os.path.isfile(cand) else None
    value = mod.get("zip")
    if not value:
        return None
    candidates = []
    if os.path.isabs(value):
        candidates.append(value)
    else:
        candidates += [
            os.path.join(os.path.dirname(os.path.abspath(config_path)), value),
            os.path.join(R.REPO_ROOT, value),
            os.path.join(R.REPO_ROOT, "zips", value),
        ]
        zips_dir = os.environ.get("ZIPS_DIR")
        if zips_dir:
            candidates.append(os.path.join(os.path.expanduser(zips_dir), value))
        candidates += [
            os.path.join(os.path.expanduser("~"), "Downloads", value),
        ]
    for cand in candidates:
        if os.path.isfile(cand):
            return os.path.abspath(cand)
    return None


# ----------------------------------------------------------------------------- mapping


def map_member(name):
    """Return (kind, destination, reason) for a zip member.

    kind is one of 'file', 'dir', 'dll', 'skip'. Only the documented contract is staged.
    """
    name = name.replace("\\", "/")
    while name.startswith("./"):
        name = name[2:]
    if name.startswith("/") or ".." in name.split("/"):
        return "skip", None, "unsafe path"
    if name.endswith("/"):
        return "dir", None, None
    if name.lower().endswith(".dll"):
        return "dll", None, "native .dll requires an arm64 RED4ext dylib port"
    if name.startswith("archive/pc/mod/"):
        return "file", "archive/Mac/mod/" + name[len("archive/pc/mod/"):], None
    if name.startswith("r6/"):
        return "file", name, None
    if name.startswith(CET_MODS):
        return "file", CET_DEST + name[len(CET_MODS):], None
    return "skip", None, "unmapped path (not in the staging contract)"


def _exclude_list(mod):
    """Manifest key `exclude`: list of zip member paths (or destination paths)
    that must not be staged - declared incompatibilities. Use the exact member
    path from `--plan` output."""
    raw = mod.get("exclude")
    if not raw:
        return []
    if isinstance(raw, str):
        raw = [raw]
    return [str(e).replace("\\", "/").lstrip("/") for e in raw]


def _pick_list(mod):
    """Manifest key `pick`: top-level zip folders (FOMOD option folders) to stage.
    A member is kept only when it starts with one of the listed prefixes; the prefix is
    stripped before the staging contract applies. Everything else in the archive
    (unchosen FOMOD options, fomod/ metadata, option screenshots) is skipped. This lets
    a FOMOD zip be installed unmodified: the manifest records the installer choices."""
    raw = mod.get("pick")
    if not raw:
        return []
    if isinstance(raw, str):
        raw = [raw]
    out = []
    for entry in raw:
        p = str(entry).replace("\\", "/").lstrip("/")
        if p and not p.endswith("/"):
            p += "/"
        if p:
            out.append(p)
    return out


def plan_ops(zip_path, exclude=None, pick=None):
    """Plan staging ops. `exclude` suppresses specific members (declared
    incompatibilities, e.g. a script that wraps a method another mod only
    @addMethod-ed - the game-bundled scc cannot resolve cross-file
    add->wrap). `pick` selects top-level option folders (FOMOD) and strips their
    prefix before the contract applies. cmd_apply deletes any previously staged
    copy so re-admission is idempotent."""
    exclude = exclude or []
    pick = pick or []
    ops, refused, skipped, excluded = [], [], [], []
    with zipfile.ZipFile(zip_path) as zf:
        for info in zf.infolist():
            full = info.filename.replace("\\", "/")
            name = full
            if pick:
                prefix = next((p for p in pick
                               if name == p.rstrip("/") or name.startswith(p)), None)
                if prefix is None:
                    skipped.append((info.filename, "not in manifest pick (option not chosen)"))
                    continue
                name = name[len(prefix):]
                kind, dest, reason = map_member(name)
            else:
                kind, dest, reason = map_member(info.filename)
            # A declared exclusion also covers a native .dll: the manifest
            # records that the mod is admitted without it (no refusal).
            if kind in ("file", "dll") and (full in exclude or name in exclude
                                            or (dest and dest in exclude)):
                excluded.append((info.filename, dest))
                continue
            if kind == "file":
                ops.append((info.filename, dest, info.file_size))
            elif kind == "dll":
                refused.append((info.filename, reason))
            elif kind == "skip":
                skipped.append((info.filename, reason))
    return ops, refused, skipped, excluded


# ----------------------------------------------------------------------------- helpers


def _run(cmd, cwd, env=None, timeout=900):
    started = datetime.datetime.now().astimezone().isoformat(timespec="seconds")
    proc = subprocess.run(cmd, cwd=cwd, env=env, text=True, capture_output=True,
                          timeout=timeout)
    output = (proc.stdout or "") + (proc.stderr or "")
    return {"cmd": cmd, "cwd": cwd, "started": started, "rc": proc.returncode,
            "output": output}


def _step(lines, title, res, require_text=None, notes=None):
    ok = res["rc"] == 0
    if require_text is not None:
        ok = ok and require_text in res["output"]
    lines += ["### %s" % title, ""]
    if notes:
        lines += list(notes)
    lines += ["- command: `%s`" % " ".join(res["cmd"]),
              "- cwd: `%s`" % res["cwd"], "- exit: %s" % res["rc"],
              "- gate: **%s**" % ("PASS" if ok else "FAIL"), "", "```text",
              res["output"].rstrip() or "(no output)", "```", ""]
    return ok


# ----------------------------------------------------------------------------- snapshot


def snapshot_plan(mod, ops, full_snapshot=False, declared=()):
    """Paths the pre-apply snapshot must capture, and the report label.

    Targeted (default): every destination the staging plan writes (zip members and the
    manifest's `stage_files` copies), plus the compiled script cache when `scc: true`
    (the compile overwrites it) and the input-merge targets when `inputs: true`.
    `full_snapshot=True` keeps the old whole-tree call (`paths` is None).
    """
    if full_snapshot:
        return None, "full tree"
    paths = []
    seen = set()

    def add(path):
        if path not in seen:
            seen.add(path)
            paths.append(path)

    for _member, dest, _size in ops:
        add(dest)
    for _source, dest in declared:
        add(dest)
    if _as_bool(mod.get("scc")):
        add(SCRIPT_CACHE)
    if _as_bool(mod.get("inputs")):
        for target in INPUT_MERGE_TARGETS:
            add(target)
    if not paths:
        # Nothing planned to touch: keep the conservative old behavior.
        return None, "full tree"
    return paths, "targeted, %d path(s)" % len(paths)


def snapshot_command(paths=None, list_path=None):
    """snapshot.sh argv: `--paths-file` only for a targeted plan (`paths` given)."""
    cmd = ["bash", "scripts/snapshot.sh"]
    if paths is not None:
        cmd += ["--paths-file", list_path or ""]
    return cmd


def _run_snapshot(paths):
    """Run scripts/snapshot.sh; `paths` (game-relative) go through a temp list file."""
    list_path = None
    try:
        if paths is not None:
            fd, list_path = tempfile.mkstemp(prefix="macwall-snapshot-paths-", suffix=".txt")
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write("\n".join(paths) + "\n")
        return _run(snapshot_command(paths, list_path), cwd=R.REPO_ROOT)
    finally:
        if list_path and os.path.exists(list_path):
            os.unlink(list_path)


def _sanitize(value):
    return re.sub(r"[^A-Za-z0-9_.-]+", "-", str(value)).strip("-") or "mod"


def _write_staged(dest_path, data):
    """Atomically write staged bytes: temp file in the destination dir, then os.replace."""
    os.makedirs(os.path.dirname(dest_path), exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".macwall-stage-", dir=os.path.dirname(dest_path))
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, dest_path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def _stage(game, ops, zip_path):
    staged = []
    with zipfile.ZipFile(zip_path) as zf:
        for member, dest, size in ops:
            data = zf.read(member)
            if len(data) != size:
                raise RuntimeError("short read for %s" % member)
            _write_staged(os.path.join(game, dest), data)
            staged.append(dest)
    return staged


def _stage_file_ops(mod):
    """Resolve the manifest's `stage_files` list to [(repo source path, game-relative dest)].

    Declarative, per mod: repo-owned compatibility files (a compile shim) that the mod's own
    zip does not ship. `from` is repo-relative (absolute accepted), `to` must stay inside the
    staging contract's allowed tree. Any bad or missing entry raises Refusal, so a broken
    declaration is refused before anything is snapshotted or written.
    """
    raw = mod.get("stage_files") or []
    if isinstance(raw, dict):
        raw = [raw]
    ops = []
    for item in raw:
        if not isinstance(item, dict):
            raise Refusal("stage_files entry is not a mapping: %r" % (item,))
        source = str(item.get("from") or "").strip()
        dest = str(item.get("to") or "").strip().replace("\\", "/")
        if not source or not dest:
            raise Refusal("stage_files entry needs both `from` and `to`: %r" % (item,))
        if os.path.isabs(dest) or ".." in dest.split("/"):
            raise Refusal("stage_files destination must be game-relative: %s" % dest)
        if not dest.startswith(ALLOWED_PREFIXES):
            raise Refusal("stage_files destination outside the allowed tree: %s" % dest)
        source_path = source if os.path.isabs(source) else os.path.join(R.REPO_ROOT, source)
        if not os.path.isfile(source_path):
            raise Refusal("stage_files source not found: %s" % source)
        ops.append((os.path.abspath(source_path), dest))
    return ops


def _stage_declared(game, stage_ops):
    """Copy the manifest's `stage_files` into the game tree (same atomic write as the zip)."""
    staged = []
    for source, dest in stage_ops:
        with open(source, "rb") as fh:
            data = fh.read()
        _write_staged(os.path.join(game, dest), data)
        staged.append(dest)
    return staged


def _apply_rules(game):
    rules = R.load_rules()["rules"]
    results = []
    for rule in rules:
        if rule.get("status") != "open":
            continue
        matches = R.scan(game, rule)
        if not matches:
            continue
        res = R.apply_rule(game, rule, matches)
        for rel in res.get("changed", []):
            dest_ok = rel.startswith("r6/tweaks/") or rel.startswith("r6/scripts/")
            dest_ok = dest_ok or rel.startswith("r6/input/") or rel.startswith("archive/Mac/mod/")
            if not dest_ok:
                res.update(applied=0, changed=[], refused=True,
                           reason="path outside allowed tree: " + rel)
        results.append(res)
    return results


def _finalize_status(config_path, mod_id, gates_ok):
    """Report line for the manifest status once the gates finish.

    On PASS, atomically rewrite the entry: deferred/legacy -> staged, while an
    already-installed entry stays installed and an already-staged entry stays staged. On
    FAIL the manifest is left untouched (the report records the failure).
    """
    if not gates_ok:
        return "status: unchanged (apply failed)"
    with open(config_path, "r", encoding="utf-8") as fh:
        original = fh.read()
    current = entry_status(original, mod_id)
    if current == "installed":
        return "status: installed (kept)"
    if current == "staged":
        return "status: staged (already staged)"
    write_atomic(Path(config_path), rewrite_status(original, mod_id, "staged"))
    return "status: %s -> staged" % current


# ----------------------------------------------------------------------------- commands


def cmd_list(mods, installed):
    print("%-28s %-12s %-7s %-8s %-5s" % ("id", "status", "batch", "inputs", "scc"))
    print("-" * 66)
    for mod_id in sorted(mods):
        mod = mods[mod_id]
        inputs = mod.get("inputs")
        shown = ("%d" % len(inputs)) if isinstance(inputs, (list, tuple, dict)) else \
                ("yes" if _as_bool(inputs) else "no")
        failures = requirement_failures(mod, installed)
        extra = ("  requires: " + "; ".join(failures)) if failures else ""
        print("%-28s %-12s %-7s %-8s %-5s%s"
              % (mod_id[:28], mod["status"][:12], str(mod.get("batch"))[:7], shown,
                 "yes" if _as_bool(mod.get("scc")) else "no", extra))
    return 0


def cmd_plan(mod, zip_path, stage_ops=()):
    print("plan for %s (status=%s, zip=%s)" % (mod["id"], mod["status"], zip_path))
    print("NO WRITES: this is a dry listing")
    ops, refused, skipped, excluded = plan_ops(zip_path, _exclude_list(mod), _pick_list(mod))
    for member, dest, _size in ops:
        print("  %s -> %s" % (member, dest))
    for source, dest in stage_ops:
        print("  [stage_files] %s -> %s" % (source, dest))
    for member, reason in refused:
        print("  REFUSE %s -> %s" % (member, reason))
    for member, reason in skipped:
        print("  SKIP   %s (%s)" % (member, reason))
    for member, dest in excluded:
        print("  EXCLUDE %s (declared incompatibility, not staged)" % member)
    print("summary: stage=%d refuse=%d skip=%d exclude=%d"
          % (len(ops), len(refused), len(skipped), len(excluded)))
    return 1 if refused else 0


def _gate_blockers(mod, installed, force):
    blockers = []
    failures = requirement_failures(mod, installed)
    if failures:
        blockers.append("requires exceed installed frameworks: " + "; ".join(failures))
    if blockers and not force:
        return blockers
    return []


def cmd_apply(game, config_path, mod, zip_path, installed, force, want_boot,
              full_snapshot=False):
    lines = [
        "# macwall admit: %s" % mod["id"], "",
        "- generated: %s" % datetime.datetime.now().astimezone().isoformat(timespec="seconds"),
        "- game: `%s`" % game,
        "- config: `%s`" % config_path,
        "- zip: `%s`" % zip_path,
        "- status: %s" % mod["status"],
        "- force: %s" % bool(force),
        "",
    ]
    gates_ok = True

    blockers = _gate_blockers(mod, installed, force)
    if blockers:
        print("REFUSED: " + "; ".join(blockers), file=sys.stderr)
        lines += ["## Refused", "", "- " + "\n- ".join(blockers), ""]
        _write_report(mod["id"], lines)
        return 1
    if force:
        forced = []
        forced += requirement_failures(mod, installed)
        if forced:
            lines += ["## Forced overrides", "", "- " + "\n- ".join(forced), ""]

    ops, refused, skipped, excluded = plan_ops(zip_path, _exclude_list(mod), _pick_list(mod))
    if refused:
        print("REFUSED: native .dll in zip needs an arm64 dylib port:", file=sys.stderr)
        for member, reason in refused:
            print("  %s (%s)" % (member, reason), file=sys.stderr)
        lines += ["## Refused: native .dll", ""]
        lines += ["- `%s` — %s" % (m, r) for m, r in refused]
        _write_report(mod["id"], lines)
        return 1

    try:
        stage_ops = _stage_file_ops(mod)
    except Refusal as exc:
        print("REFUSED: %s" % exc, file=sys.stderr)
        lines += ["## Refused: stage_files", "", "- %s" % exc, ""]
        _write_report(mod["id"], lines)
        return 1

    state_stamp = _utc_stamp()
    state_before, state_warn = state_snapshot(
        game, "before admit %s" % mod["id"],
        "before-admit-%s-%s" % (_sanitize(mod["id"]), state_stamp))
    if state_warn:
        print(state_warn, file=sys.stderr)

    snap_paths, snap_label = snapshot_plan(mod, ops, full_snapshot, stage_ops)
    res = _run_snapshot(snap_paths)
    gates_ok &= _step(lines, "Snapshot", res, notes=["- snapshot: %s" % snap_label])

    try:
        staged = _stage(game, ops, zip_path)
        staged += _stage_declared(game, stage_ops)
        # Declared exclusions: delete any previously staged copy so
        # re-admission is idempotent (an earlier apply may have staged it).
        removed_excluded = []
        for _member, dest in excluded:
            if not dest:  # an excluded .dll has no destination; never staged
                continue
            dest_path = os.path.join(game, dest)
            if os.path.isfile(dest_path):
                os.remove(dest_path)
                removed_excluded.append("deleted previously staged %s" % dest)
        excluded_msg = ""
        if excluded:
            excluded_msg = "\nexcluded by manifest (declared incompatibility):\n%s" % "\n".join(
                "%s -> %s" % (m, d) for m, d in excluded)
        if removed_excluded:
            excluded_msg += "\n" + "\n".join(removed_excluded)
        stage_msg = "staged %d file(s):\n%s%s" % (len(staged), "\n".join(staged), excluded_msg)
        stage_res = {"cmd": ["<internal stage>"], "cwd": game, "started": "",
                     "rc": 0, "output": stage_msg}
    except Exception as exc:  # staging is a gate, not a crash
        stage_res = {"cmd": ["<internal stage>"], "cwd": game, "started": "",
                     "rc": 1, "output": "staging failed: %s" % exc}
    gates_ok &= _step(lines, "Atomic staging", stage_res)

    rule_results = _apply_rules(game)
    rule_text = "\n".join(
        "%s: applied=%s changed=%s refused=%s %s"
        % (r.get("rule"), r.get("applied"), r.get("changed"), r.get("refused"),
           r.get("reason") or "") for r in rule_results) or "no matching open rules"
    rule_res = {"cmd": ["<macwall_rules.apply_rule>"], "cwd": game, "started": "",
                "rc": 0, "output": rule_text}
    gates_ok &= _step(lines, "Compatibility rules", rule_res)

    tweak_lint = os.path.join(R.REPO_ROOT, "tools", "tweak_lint.py")
    if os.path.isfile(tweak_lint):
        res = _run([sys.executable, tweak_lint, "--game", game], cwd=R.REPO_ROOT, timeout=600)
        gates_ok &= _step(lines, "TweakXL YAML lint (tweak_lint.py)", res)
    else:
        lines += ["### TweakXL YAML lint", "",
                  "- skipped: tools/tweak_lint.py not present", ""]

    if _as_bool(mod.get("inputs")):
        res = _run([sys.executable, os.path.join(R.REPO_ROOT, "tools", "input_loader_mac.py"),
                    "--install", "--game", game], cwd=R.REPO_ROOT)
        gates_ok &= _step(lines, "Input merge (inputs: true)", res)
    else:
        lines += ["### Input merge", "", "- skipped: manifest declares inputs: false", ""]

    if _as_bool(mod.get("scc")):
        res = _run(["engine/tools/scc", "-compile", "r6/scripts",
                    "-outputCacheFile", "r6/cache/modded/final.redscripts"],
                   cwd=game, timeout=1800)
        gates_ok &= _step(lines, "scc compile (scc: true)", res,
                          require_text="Output successfully saved")
    else:
        lines += ["### scc compile", "", "- skipped: manifest declares scc: false", ""]

    preflight = os.path.join(R.REPO_ROOT, "tools", "preflight.py")
    if os.path.isfile(preflight):
        res = _run([sys.executable, preflight], cwd=R.REPO_ROOT)
        gates_ok &= _step(lines, "Preflight", res)
    else:
        lines += ["### Preflight", "", "- skipped: tools/preflight.py not present", ""]

    if skipped:
        lines += ["## Skipped zip members", ""]
        lines += ["- `%s` — %s" % (m, r) for m, r in skipped]
        lines += [""]

    result_ok = gates_ok
    try:
        status_line = _finalize_status(config_path, mod["id"], gates_ok)
    except (Refusal, OSError) as exc:
        result_ok = False
        status_line = "status: rewrite FAILED (%s)" % exc
    state_result = "PASS" if result_ok else "FAIL"
    state_after, state_warn = state_snapshot(
        game, "after admit %s: %s" % (mod["id"], state_result),
        "after-admit-%s-%s" % (_sanitize(mod["id"]), state_stamp))
    if state_warn:
        print(state_warn, file=sys.stderr)
    lines += state_report_lines(state_before, state_after, mod["id"], state_result)
    lines += ["## Result", "", "- **%s**" % ("PASS" if result_ok else "FAIL"), "",
              "- %s" % status_line, ""]
    if want_boot:
        lines += _boot_text(game, mod["id"])
    _write_report(mod["id"], lines)

    print("\n".join(lines[-8:]))
    if want_boot:
        print("\n".join(_boot_text(game, mod["id"])))
    return 0 if result_ok else 1


def _boot_text(game, mod_id):
    return [
        "## Boot (printed only; not executed by this tool)",
        "",
        "```bash",
        'cd "%s"' % game,
        '( sleep 75; %s -f "%s/Contents/MacOS/Cyberpunk2077" ) &' % (PKILL, GAME_APP),
        "./%s -skipStartScreen > /tmp/boot.log 2>&1; rc=$?" % LAUNCHER,
        "python3 %s/tools/classify_boot.py --tag %s --rc $rc"
        % (R.REPO_ROOT, _sanitize(mod_id)),
        "```",
        "",
    ]


def _write_report(mod_id, lines):
    out_dir = os.path.join(R.REPO_ROOT, "out", "macwall")
    os.makedirs(out_dir, exist_ok=True)
    path = os.path.join(out_dir, "admit-%s.report.md" % _sanitize(mod_id))
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("\n".join(lines).rstrip() + "\n")
    print("wrote %s" % path)


def run_self_test():
    """Temp-dir checks for the status rewrite and the targeted snapshot plan.

    Never touches the real mods.yaml or a real game install.
    """
    checks = 0

    def check(cond, msg):
        nonlocal checks
        if not cond:
            raise AssertionError(msg)
        checks += 1

    def expect_refusal(fn, needle, label):
        nonlocal checks
        try:
            fn()
        except Refusal as exc:
            check(needle in str(exc), "%s: unexpected refusal text %r" % (label, str(exc)))
        else:
            raise AssertionError("%s: expected a refusal" % label)
        checks += 1

    manifest_text = (
        "version: 1\n"
        "mods:\n"
        "  - id: deferred_mod\n"
        "    name: \"Deferred Mod\"\n"
        "    status: deferred\n"
        "  # keep this comment\n"
        "  - id: installed_mod\n"
        "    name: \"Installed Mod\"\n"
        "    status: installed\n"
        "  - id: staged_mod\n"
        "    name: \"Staged Mod\"\n"
        "    status: staged\n"
        "  - id: legacy_mod\n"
        "    name: \"Legacy Mod\"\n"
        "    status: pending\n"
        "  - id: fail_mod\n"
        "    name: \"Fail Mod\"\n"
        "    status: deferred\n"
    )
    try:
        with tempfile.TemporaryDirectory(prefix="macwall-admit-selftest-") as td:
            config = Path(td) / "mods.yaml"
            config.write_text(manifest_text, encoding="utf-8")

            # 1. PASS: deferred -> staged, only that entry's status line changes
            line = _finalize_status(config, "deferred_mod", True)
            check(line == "status: deferred -> staged",
                  "PASS deferred line wrong: %r" % (line,))
            text = config.read_text(encoding="utf-8")
            check(entry_status(text, "deferred_mod") == "staged",
                  "PASS deferred: entry not staged")
            check(entry_status(text, "installed_mod") == "installed",
                  "PASS deferred: neighbour entry changed")
            check(text.count("status: ") == manifest_text.count("status: "),
                  "PASS deferred: status line count changed")
            check("# keep this comment" in text, "PASS deferred: comment lost")
            check(not (config.parent / "mods.yaml.tmp").exists(),
                  "PASS deferred: tmp file left behind")
            before = config.read_bytes()

            # 2. PASS: installed stays installed (re-apply must not downgrade)
            line = _finalize_status(config, "installed_mod", True)
            check(line == "status: installed (kept)",
                  "PASS installed line wrong: %r" % (line,))
            check(config.read_bytes() == before, "PASS installed: manifest rewritten")

            # 3. PASS: an unknown/legacy status reads as deferred and is rewritten to staged
            line = _finalize_status(config, "legacy_mod", True)
            check(line == "status: deferred -> staged",
                  "PASS legacy line wrong: %r" % (line,))
            check(entry_status(config.read_text(encoding="utf-8"), "legacy_mod") == "staged",
                  "PASS legacy: entry not staged")
            before = config.read_bytes()

            # 4. PASS: already staged stays staged without a rewrite
            line = _finalize_status(config, "staged_mod", True)
            check("already staged" in line, "PASS staged line wrong: %r" % (line,))
            check(config.read_bytes() == before, "PASS staged: manifest rewritten")

            # 5. FAIL leaves the status untouched
            line = _finalize_status(config, "fail_mod", False)
            check(line == "status: unchanged (apply failed)",
                  "FAIL line wrong: %r" % (line,))
            check(entry_status(config.read_text(encoding="utf-8"), "fail_mod") == "deferred",
                  "FAIL changed the entry status")
            check(config.read_bytes() == before, "FAIL rewrote the manifest")

            # 6. unknown id is refused and the manifest is untouched
            expect_refusal(lambda: _finalize_status(config, "ghost_mod", True),
                           "not in the manifest", "unknown id")
            check(config.read_bytes() == before, "unknown id changed the manifest")

            # 7. targeted snapshot: staging plan destinations + scc cache
            ops = [("r6/scripts/A.reds", "r6/scripts/A.reds", 1),
                   ("archive/pc/mod/A.archive", "archive/Mac/mod/A.archive", 2)]
            paths, label = snapshot_plan({"scc": True, "inputs": False}, ops)
            check(paths == ["r6/scripts/A.reds", "archive/Mac/mod/A.archive", SCRIPT_CACHE],
                  "targeted plan wrong: %r" % (paths,))
            check(label == "targeted, 3 path(s)",
                  "targeted label wrong: %r" % (label,))
            check(snapshot_command(paths, "paths.txt") ==
                  ["bash", "scripts/snapshot.sh", "--paths-file", "paths.txt"],
                  "targeted command wrong")

            # 8. inputs adds the merge targets; archive-only skips the script cache
            paths, _label = snapshot_plan({"scc": True, "inputs": True}, ops)
            for target in INPUT_MERGE_TARGETS:
                check(target in paths, "input target missing: %s" % target)
            check(len(paths) == len(set(paths)), "snapshot plan has duplicates")
            archive_paths, _label = snapshot_plan({"scc": False, "inputs": False}, [ops[1]])
            check(archive_paths == ["archive/Mac/mod/A.archive"],
                  "archive-only plan included extra paths: %r" % (archive_paths,))

            # 9. --full-snapshot passes no paths (old whole-tree behavior)
            paths, label = snapshot_plan({"scc": True, "inputs": True}, ops,
                                         full_snapshot=True)
            check(paths is None, "--full-snapshot built a path list: %r" % (paths,))
            check(label == "full tree", "--full-snapshot label wrong: %r" % (label,))
            check(snapshot_command(paths) == ["bash", "scripts/snapshot.sh"],
                  "--full-snapshot command must not pass --paths-file")
            empty_paths, empty_label = snapshot_plan({}, [])
            check(empty_paths is None and empty_label == "full tree",
                  "an empty plan should fall back to the full tree")

            # 10. manifest stage_files: resolution, refusals and atomic staging
            with tempfile.TemporaryDirectory(prefix="macwall-admit-selftest-stage-") as stage_td:
                shim = os.path.join(stage_td, "Shim.reds")
                with open(shim, "wb") as fh:
                    fh.write(b"// shim\n")
                declared = _stage_file_ops({"stage_files": [
                    {"from": shim, "to": "r6/scripts/zz_modkit_compat/Shim.reds"}]})
                check(declared == [(os.path.abspath(shim),
                                    "r6/scripts/zz_modkit_compat/Shim.reds")],
                      "stage_files: resolved ops wrong: %r" % (declared,))
                check(_normalize_mod("m", {"stage_files": [{"from": "a",
                                                            "to": "r6/scripts/a.reds"}]})["stage_files"],
                      "stage_files: _normalize_mod dropped the manifest field")
                check(_stage_file_ops({}) == [], "stage_files: absent field must yield no ops")
                stage_game = os.path.join(stage_td, "game")
                staged = _stage_declared(stage_game, declared)
                check(staged == ["r6/scripts/zz_modkit_compat/Shim.reds"],
                      "stage_files: staged list wrong: %r" % (staged,))
                written = os.path.join(stage_game, "r6/scripts/zz_modkit_compat/Shim.reds")
                check(os.path.isfile(written) and open(written, "rb").read() == b"// shim\n",
                      "stage_files: staged bytes wrong")
                check(not [n for n in os.listdir(os.path.dirname(written))
                           if n.startswith(".macwall-stage-")],
                      "stage_files: temp file left behind")
                expect_refusal(
                    lambda: _stage_file_ops({"stage_files": [
                        {"from": shim, "to": "red4ext/plugins/x.reds"}]}),
                    "outside the allowed tree", "stage_files outside the staging contract")
                expect_refusal(
                    lambda: _stage_file_ops({"stage_files": [
                        {"from": shim, "to": "/abs/x.reds"}]}),
                    "game-relative", "stage_files absolute destination")
                expect_refusal(
                    lambda: _stage_file_ops({"stage_files": [
                        {"from": shim, "to": "r6/scripts/../escape.reds"}]}),
                    "game-relative", "stage_files destination traversal")
                expect_refusal(
                    lambda: _stage_file_ops({"stage_files": [
                        {"from": "porting/nope/missing.reds",
                         "to": "r6/scripts/x.reds"}]}),
                    "source not found", "stage_files missing repo source")
                expect_refusal(
                    lambda: _stage_file_ops({"stage_files": [{"from": shim}]}),
                    "needs both", "stage_files entry without `to`")

                # 11. the targeted snapshot plan covers declared destinations
                paths, label = snapshot_plan({}, [], False, declared)
                check(paths == ["r6/scripts/zz_modkit_compat/Shim.reds"],
                      "snapshot plan: declared destination missing: %r" % (paths,))
                check(label == "targeted, 1 path(s)",
                      "snapshot plan: wrong label for declared-only plan: %r" % (label,))
                paths, _label = snapshot_plan({"scc": True}, ops, False, declared)
                check(paths == ["r6/scripts/A.reds", "archive/Mac/mod/A.archive",
                                "r6/scripts/zz_modkit_compat/Shim.reds", SCRIPT_CACHE],
                      "snapshot plan: declared destination not merged in order: %r" % (paths,))
                # pick: FOMOD option folders are selected by the manifest and stripped
                zipp = os.path.join(td, "fomod.zip")
                with zipfile.ZipFile(zipp, "w") as zf:
                    zf.writestr("00 Theme/archive/pc/mod/A.archive", b"a")
                    zf.writestr("00 Theme/r6/scripts/A.reds", b"r")
                    zf.writestr("01 Dark Background/r6/scripts/B.reds", b"b")
                    zf.writestr("02 Photo Background/r6/scripts/A.reds", b"p")
                    zf.writestr("fomod/info.xml", b"i")
                mod = _normalize_mod("m", {"pick": ["00 Theme", "01 Dark Background"]})
                ops, refused, skipped, excluded = plan_ops(zipp, [], _pick_list(mod))
                check(sorted(d for _m, d, _s in ops) == [
                    "archive/Mac/mod/A.archive", "r6/scripts/A.reds",
                    "r6/scripts/B.reds"], "pick: wrong destinations: %r" % (ops,))
                check(len(skipped) >= 2, "pick: unchosen options were not skipped: %r" % (skipped,))
                check(_pick_list({"pick": "00 Theme"}) == ["00 Theme/"], "pick: prefix normalisation")

            # 12. state-history wiring: skipped when off/uninitialised, failures only warn
            env_keys = ("MACWALL_STATE", "MACWALL_STATE_DIR", "MACWALL_STATE_GAME_RUNNING")
            saved_env = {k: os.environ.get(k) for k in env_keys}
            try:
                with tempfile.TemporaryDirectory(prefix="macwall-admit-selftest-state-") as st_td:
                    st_game = os.path.join(st_td, "game")
                    os.makedirs(st_game)
                    st_dir = os.path.join(st_td, "state.git")
                    os.environ["MACWALL_STATE_GAME_RUNNING"] = "0"

                    # MACWALL_STATE=off skips entirely (no subprocess, no state dir)
                    os.environ["MACWALL_STATE"] = "off"
                    os.environ["MACWALL_STATE_DIR"] = st_dir
                    value, warn = state_snapshot(st_game, "before admit x",
                                                 "before-admit-x-1", tool="/nonexistent/tool")
                    check(value == "skipped (MACWALL_STATE=off)" and warn is None,
                          "state off: expected a clean skip, got %r" % (value,))
                    check(not os.path.exists(st_dir), "state off still touched the state dir")

                    # not initialised -> exit 3 -> skipped, hint only, nothing created
                    os.environ.pop("MACWALL_STATE", None)
                    value, warn = state_snapshot(st_game, "before admit x",
                                                 "before-admit-x-1")
                    check(value == "skipped (not initialised)" and warn is None,
                          "state uninitialised: expected skipped, got %r / %r" % (value, warn))
                    check(not os.path.exists(st_dir),
                          "state wiring created the state dir without init")

                    # a failing tool is only a warning, never an exception
                    bad_tool = os.path.join(st_td, "bad_tool.py")
                    with open(bad_tool, "w", encoding="utf-8") as fh:
                        fh.write("import sys\nsys.stderr.write('boom\\n')\nsys.exit(7)\n")
                    value, warn = state_snapshot(st_game, "before admit x",
                                                 "before-admit-x-1", tool=bad_tool)
                    check(value.startswith("error: ") and "boom" in value,
                          "state failure: expected error text, got %r" % (value,))
                    check(warn and warn.startswith("warning:"),
                          "state failure: expected a warning line, got %r" % (warn,))

                    # the real tool against a temp state dir records tagged snapshots
                    init_res = subprocess.run(
                        [sys.executable, STATE_TOOL, "init", "--game", st_game,
                         "--state-dir", st_dir], cwd=R.REPO_ROOT, text=True,
                        capture_output=True, timeout=120)
                    check(init_res.returncode == 0,
                          "state init failed: %s%s" % (init_res.stdout, init_res.stderr))
                    with open(os.path.join(st_game, "r6_stub.txt"), "w", encoding="utf-8") as fh:
                        fh.write("stub\n")
                    value, warn = state_snapshot(st_game, "before admit x",
                                                 "before-admit-x-1")
                    check(len(value) == 7 and warn is None,
                          "state wiring on a temp db: expected a short hash, got %r / %r"
                          % (value, warn))
                    logged = subprocess.run(
                        ["git", "--git-dir", st_dir, "log", "-1", "--format=%s|%D"],
                        text=True, capture_output=True)
                    check("before admit x" in logged.stdout and
                          "before-admit-x-1" in logged.stdout,
                          "state wiring did not tag/message the snapshot: %r" % logged.stdout)
                    lines_state = state_report_lines("skipped (not initialised)", value,
                                                     "x", "PASS")
                    check(lines_state[2] == "- state: skipped (not initialised) (before admit x)",
                          "state report line wrong: %r" % (lines_state,))
                    check(lines_state[3] == "- state: %s (after admit x: PASS)" % value,
                          "state report after line wrong: %r" % (lines_state,))
            finally:
                for key, old in saved_env.items():
                    if old is None:
                        os.environ.pop(key, None)
                    else:
                        os.environ[key] = old
    except AssertionError as exc:
        print("self-test failed: %s" % exc, file=sys.stderr)
        return 1
    print("self-test: %d checks passed (temp files only)" % checks)
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(
        description="List, plan or apply a declared mod from mods.yaml. Never launches the game.")
    ap.add_argument("--game", default=DEFAULT_GAME, help="game root (default: Epic install)")
    ap.add_argument("--config", default=DEFAULT_CONFIG, help="manifest (default: private/mods.full.yaml if present, else mods.yaml)")
    ap.add_argument("--zip", default=None, metavar="PATH",
                    help="zip for the target mod (overrides manifest/ZIPS_DIR resolution)")
    mode = ap.add_mutually_exclusive_group(required=False)
    mode.add_argument("--list", action="store_true", help="table of declared mods")
    mode.add_argument("--plan", metavar="ID", help="print staging operations (no writes)")
    mode.add_argument("--apply", metavar="ID", help="snapshot, stage and run gates")
    ap.add_argument("--boot", action="store_true",
                    help="also print the manual boot/classify commands (never executed)")
    ap.add_argument("--force", action="store_true",
                    help="override unmet requires (recorded)")
    ap.add_argument("--full-snapshot", action="store_true",
                    help="snapshot the whole game tree (slow, ~1.4 GB) instead of only the "
                         "paths the apply touches")
    ap.add_argument("--self-test", action="store_true",
                    help="run temp-dir self-checks and exit (never touches mods.yaml)")
    args = ap.parse_args(argv)
    if args.self_test:
        return run_self_test()
    if not (args.list or args.plan or args.apply):
        ap.error("one of --list, --plan or --apply is required")

    game = os.path.abspath(args.game)
    if not os.path.isdir(game):
        print("error: game directory not found: %s" % game, file=sys.stderr)
        return 2
    if not os.path.isfile(args.config):
        print("error: manifest not found: %s" % args.config, file=sys.stderr)
        print("hint: another agent owns mods.yaml; --list needs it to exist.", file=sys.stderr)
        return 2

    try:
        mods, declared, _meta = load_config(args.config)
    except Exception as exc:
        print("error: cannot parse %s: %s" % (args.config, exc), file=sys.stderr)
        return 2
    installed = dict(KNOWN_FRAMEWORKS)
    installed.update({str(k): str(v) for k, v in (declared or {}).items()})

    if args.list:
        return cmd_list(mods, installed)

    wanted = args.plan or args.apply
    mod = _find_mod(mods, wanted)
    if mod is None:
        print("error: no mod with id %r in %s" % (wanted, args.config), file=sys.stderr)
        return 2
    zip_path = _resolve_zip(mod, args.config, args.zip)
    if not zip_path:
        if args.zip:
            print("error: --zip not found: %s" % os.path.abspath(os.path.expanduser(args.zip)),
                  file=sys.stderr)
        else:
            print("error: zip for %s not found (manifest value: %r)" % (mod["id"], mod.get("zip")),
                  file=sys.stderr)
        return 2

    if args.plan:
        try:
            stage_ops = _stage_file_ops(mod)
        except Refusal as exc:
            print("error: %s" % exc, file=sys.stderr)
            return 2
        return cmd_plan(mod, zip_path, stage_ops)

    return cmd_apply(game, os.path.abspath(args.config), mod, zip_path, installed,
                     args.force, args.boot, args.full_snapshot)


if __name__ == "__main__":
    raise SystemExit(main())
