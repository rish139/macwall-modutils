#!/usr/bin/env python3
"""Remove one previously admitted mod from the game tree (next boot).

    python3 tools/macwall_remove.py --config mods.yaml --id equipment_ex \
        --game "/Users/Shared/Epic Games/Cyberpunk2077"
    python3 tools/macwall_remove.py --id equipment_ex --dry-run
    python3 tools/macwall_remove.py --self-test   # temp-dir checks, never touches mods.yaml

What it does, in order:

  1. manifest — the id must exist and its status must be `installed` or `staged`
     (a deferred entry has nothing loaded to remove)
  2. report — `out/macwall/admit-<id>.report.md` must exist; its `### Atomic staging`
     block is the authoritative list of destinations admit actually wrote
  3. safety gates (before anything is deleted) — every destination must stay inside
     the game dir, and a destination that is a directory holding files outside the
     removal list is refused
  4. `--dry-run` lists what would go and touches nothing (no snapshot, no report)
  5. `scripts/snapshot.sh` of the removal scope — by default only the recorded
     destinations plus the mod dirs that will be pruned; `--full-snapshot` forces the
     whole game-side tree (the slow 1.3 GB snapshot)
  6. delete the recorded files (missing ones are warned and skipped, never silently) →
     prune now-empty parent dirs below known mod roots, never shared dirs like
     `r6/scripts` itself
  7. script cache — when the removal set holds anything under `r6/scripts/` the compiled
     cache `r6/cache/modded/final.redscripts` is rebuilt with the game's `scc`
     (`engine/tools/scc -compile r6/scripts -outputCacheFile
     r6/cache/modded/final.redscripts.new`, then an atomic `os.replace`): the game loads
     the blob, so a script mod stays active until the cache is recompiled. Archive/tweak
     only removals skip this step
  8. only after a successful recompile (when one was needed): atomically rewrite the
     manifest entry's status to `deferred` (temp + rename) and write
     `out/macwall/remove-<id>.report.md`

Exit codes: 0 removed, 1 a file could not be removed (manifest left untouched),
2 refused (unknown id, nothing loaded, no admit report, unsafe destination),
4 the script cache recompile failed after the files were already deleted — the manifest
status is left untouched and the report describes the inconsistent state with the manual
recovery command (re-run this command once the compile problem is fixed: the recorded
script paths trigger the recompile again and the status flip then lands).

It never launches the game and never touches a framework install.
"""
from __future__ import annotations

import argparse
import datetime
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import macwall_rules as R  # noqa: E402
from manifest_status import (  # noqa: E402
    Refusal,
    entry_status,
    rewrite_status,
    write_atomic,
)

REPO = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG = Path(R.DEFAULT_CONFIG)
DEFAULT_GAME = (os.environ.get("GAME") or os.environ.get("CP2077_GAME")
                or "/Users/Shared/Epic Games/Cyberpunk2077")
REMOVABLE_STATUS = {"installed", "staged"}
NEW_STATUS = "deferred"

# Directories that are never pruned even when a removal leaves them empty: shared
# trees that hold other mods' files or engine state. Pruning stops at the first of
# these (a mod tree like `r6/scripts/<ModTree>` inside them is fair game).
SHARED_ROOTS = {
    "r6",
    "r6/scripts",
    "r6/tweaks",
    "r6/input",
    "r6/cache",
    "r6/config",
    "archive",
    "archive/Mac",
    "archive/Mac/mod",
    "red4ext",
    "red4ext/plugins",
    "red4ext/plugins/cyber_engine_tweaks",
    "red4ext/plugins/cyber_engine_tweaks/mods",
    "bin",
    "engine",
}

# The compiled script cache the game actually loads: any mod shipping `r6/scripts/**`
# stays active until this blob is rebuilt (macwall_admit compiles on the way in).
SCRIPT_ROOT = "r6/scripts"
CACHE_REL = "r6/cache/modded/final.redscripts"
CACHE_TMP_REL = CACHE_REL + ".new"
SCC_OK_TEXT = "Output successfully saved"
SCC_TIMEOUT = 1800
EXIT_REMOVE_FAILED = 1
EXIT_COMPILE_FAILED = 4
SCC_COMMAND = [
    "engine/tools/scc", "-compile", SCRIPT_ROOT, "-outputCacheFile", CACHE_TMP_REL,
]


# Game-state history tool (tools/macwall_state.py); set MACWALL_STATE=off to skip the wiring.
STATE_TOOL = os.path.join(HERE, "macwall_state.py")
STAGED_HEAD_RE = re.compile(r"^staged\s+(\d+)\s+file\(s\):$")


# ------------------------------------------------------------------ helpers


def _sanitize(value: str) -> str:
    """Same id→filename rule as tools/macwall_admit.py (`_sanitize`)."""
    return re.sub(r"[^A-Za-z0-9_.-]+", "-", str(value)).strip("-") or "mod"


def report_path(repo_root, prefix: str, mod_id: str) -> Path:
    return Path(repo_root) / "out" / "macwall" / ("%s-%s.report.md" % (prefix, _sanitize(mod_id)))


def parse_staged_dests(text: str) -> list[str]:
    """Destination list recorded by macwall_admit.py in `### Atomic staging`.

    The report prints `staged N file(s):` followed by one destination per line; a
    `member -> dest` mapping line (the shape `--plan` prints) is also accepted and
    reduced to its destination.
    """
    dests: list[str] = []
    in_list = False
    for raw in text.splitlines():
        line = raw.strip()
        if not in_list:
            if STAGED_HEAD_RE.match(line):
                in_list = True
            continue
        if not line or line.startswith("```"):
            break
        if " -> " in line:
            line = line.split(" -> ", 1)[1].strip()
        if line:
            dests.append(line)
    return dests


# ------------------------------------------------------------ safety gates


def resolve_dest(game: str, dest: str) -> str:
    """Absolute path for a recorded destination, or raise Refusal.

    Every destination must be a relative path that stays inside the game dir:
    no absolute paths, no `..`, no drive/backslash tricks, no symlink escape.
    """
    raw = dest.strip()
    if not raw:
        raise Refusal("empty destination in the admit report")
    if os.path.isabs(raw) or raw.startswith("/") or "\\" in raw or ":" in raw:
        raise Refusal("destination %r is not a relative game path" % dest)
    norm = os.path.normpath(raw)
    if norm in (".", "") or norm.startswith(".."):
        raise Refusal("destination %r escapes the game dir" % dest)
    game_abs = os.path.realpath(game)
    full = os.path.realpath(os.path.join(game_abs, norm))
    if full == game_abs or not full.startswith(game_abs + os.sep):
        raise Refusal("destination %r resolves outside the game dir" % dest)
    return full


def check_dests(game: str, dests: list[str]) -> None:
    """Refuse before deleting anything: unsafe paths, or a directory destination
    that holds files outside the removal list (we would orphan them)."""
    wanted = {os.path.realpath(os.path.join(os.path.realpath(game), os.path.normpath(d)))
              for d in dests}
    for dest in dests:
        full = resolve_dest(game, dest)
        if not os.path.isdir(full):
            continue
        for root, _dirs, files in os.walk(full):
            for name in files:
                inner = os.path.realpath(os.path.join(root, name))
                if inner not in wanted:
                    rel = os.path.relpath(inner, os.path.realpath(game))
                    raise Refusal(
                        "destination %r is a directory holding a file outside the removal "
                        "list (%s); refusing rather than orphaning it" % (dest, rel)
                    )


# --------------------------------------------------------------- removal


def prune_candidates(rel_files: list[str]) -> set[str]:
    """Parents of `rel_files` that a removal may empty, including nested ones.

    Stops at SHARED_ROOTS: a mod tree like `r6/scripts/<ModTree>` is fair game,
    `r6/scripts` itself (and every other shared root) never is.
    """
    candidates: set[str] = set()
    for rel in rel_files:
        parent = os.path.dirname(os.path.normpath(rel)).replace(os.sep, "/")
        while parent and parent != "." and parent not in SHARED_ROOTS:
            candidates.add(parent)
            parent = os.path.dirname(parent).replace(os.sep, "/")
    return candidates


def prune_empty_dirs(game: str, rel_files: list[str], pruned: list[str]) -> None:
    """Remove now-empty parents of removed files, stopping at shared roots."""
    game_abs = os.path.realpath(game)
    # deepest first: a nested tree only becomes empty once its children are gone
    for parent in sorted(prune_candidates(rel_files), key=lambda d: d.count("/"), reverse=True):
        full = os.path.join(game_abs, parent)
        if not os.path.isdir(full):
            continue
        try:
            os.rmdir(full)  # fails unless empty
        except OSError:
            continue
        pruned.append(parent)


def snapshot_scope(dests: list[str]) -> list[str]:
    """Game-relative paths the default (targeted) snapshot must capture.

    The recorded destinations plus the mod dirs the removal will prune, with any
    destination already covered by a listed parent dir dropped (a directory entry is
    archived recursively, so listing both would duplicate entries).
    """
    rel = [os.path.normpath(d).replace(os.sep, "/") for d in dests]
    dirs = prune_candidates(rel)
    return [p for p in sorted(set(rel) | dirs)
            if not any(p.startswith(d + "/") for d in dirs)]


def _default_snapshot(repo_root, paths=None) -> tuple[int, str]:
    """Run scripts/snapshot.sh (same first step as admit) in the repo root.

    With `paths` (game-relative) only those are snapshotted, via a temp list file
    handed to `snapshot.sh --paths-file`; `None` is the full-tree snapshot.
    """
    script = os.path.join(str(repo_root), "scripts", "snapshot.sh")
    if not os.path.isfile(script):
        return 0, "snapshot: scripts/snapshot.sh not present — skipped"
    cmd = ["bash", script]
    list_path = None
    try:
        if paths is not None:
            fd, list_path = tempfile.mkstemp(prefix="macwall-snapshot-paths-", suffix=".txt")
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write("\n".join(paths) + "\n")
            cmd += ["--paths-file", list_path]
        proc = subprocess.run(
            cmd, cwd=str(repo_root), stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, text=True,
        )
    finally:
        if list_path and os.path.exists(list_path):
            os.unlink(list_path)
    return proc.returncode, (proc.stdout or "").strip()


def _state_disabled() -> bool:
    return os.environ.get("MACWALL_STATE", "").strip().lower() == "off"


def _utc_stamp() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def state_snapshot(game, message, tag, tool=None) -> tuple[str, str | None]:
    """Best-effort `macwall_state snapshot` for the remove report.

    Returns (value, warning): `value` is the short hash, "skipped (not initialised)",
    "skipped (MACWALL_STATE=off)" or "error: ..."; `warning` is one line or None.
    Never raises: state history must never break or change a removal.
    """
    if _state_disabled():
        return "skipped (MACWALL_STATE=off)", None
    tool = tool or STATE_TOOL
    if not os.path.isfile(tool):
        return "skipped (tool not present)", None
    cmd = [sys.executable, tool, "snapshot", "-m", message, "--tag", tag,
           "--game", game, "--quiet"]
    try:
        proc = subprocess.run(cmd, cwd=str(REPO), text=True, capture_output=True, timeout=600)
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


def state_report_lines(value_before, value_after, mod_id, result) -> list[str]:
    return ["### State history", "",
            "- state: %s (before remove %s)" % (value_before, mod_id),
            "- state: %s (after remove %s: %s)" % (value_after, mod_id, result),
            ""]

def _default_compile(game: str) -> tuple[int, str]:
    """Recompile `r6/cache/modded/final.redscripts` with the game's bundled scc.

    Writes `final.redscripts.new` and swaps it in atomically only on success, so the
    game's current blob survives a failed compile untouched. Success is the same gate
    macwall_admit uses: exit 0 plus scc's `Output successfully saved` line.
    """
    exe = os.path.join(os.path.realpath(game), SCC_COMMAND[0])
    if not os.path.isfile(exe):
        return 127, "scc not found: %s" % exe
    cmd = [exe] + SCC_COMMAND[1:]
    try:
        proc = subprocess.run(
            cmd, cwd=os.path.realpath(game), stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, text=True, timeout=SCC_TIMEOUT,
        )
    except subprocess.TimeoutExpired:
        return 124, "scc timed out after %d s" % SCC_TIMEOUT
    output = (proc.stdout or "").strip()
    if proc.returncode != 0 or SCC_OK_TEXT not in output:
        return (proc.returncode or 1), output
    tmp = os.path.join(os.path.realpath(game), CACHE_TMP_REL)
    if not os.path.isfile(tmp):
        return 1, output + "\nscc reported success but %s is missing" % CACHE_TMP_REL
    os.replace(tmp, os.path.join(os.path.realpath(game), CACHE_REL))
    return 0, output


def _default_state_snapshot(game, message, tag) -> tuple[str, str | None]:
    return state_snapshot(game, message, tag)


def run_remove(
    mod_id: str,
    config_path,
    game,
    repo_root=None,
    dry_run: bool = False,
    full_snapshot: bool = False,
    snapshot=None,
    compile_cache=None,
    state_snapshot=None,
) -> tuple[int, list[str], list[str]]:
    """Perform (or dry-run) one removal.

    Returns `(exit_code, report_lines, stdout_lines)`. `report_lines` is the full
    report markdown (also printed on `--dry-run`). `snapshot(repo_root, paths)` and
    `compile_cache(game)` are the seams the self-test stubs; `paths is None` on the
    snapshot seam means the full-tree snapshot.
    """
    repo_root = Path(repo_root) if repo_root else REPO
    config_path = Path(config_path)
    game = str(game)

    if not config_path.is_file():
        raise Refusal("manifest not found: %s" % config_path)
    original = config_path.read_text(encoding="utf-8")
    status = entry_status(original, mod_id)
    if status not in REMOVABLE_STATUS:
        raise Refusal(
            "entry %r is %s — nothing loaded to remove (only installed/staged can be removed)"
            % (mod_id, status)
        )

    admit_report = report_path(repo_root, "admit", mod_id)
    if not admit_report.is_file():
        raise Refusal(
            "no admit report at %s — nothing recorded as staged for %r"
            % (admit_report, mod_id)
        )
    dests = parse_staged_dests(admit_report.read_text(encoding="utf-8"))
    if not dests:
        raise Refusal("admit report %s records no staged destinations" % admit_report)

    check_dests(game, dests)

    removed: list[str] = []
    skipped: list[str] = []
    failed: list[tuple[str, str]] = []
    pruned: list[str] = []
    snapshot_lines: list[str] = []
    snapshot_rc = 0
    # `None` scope = the full-tree snapshot; otherwise only the paths the removal touches
    scope = None if full_snapshot else snapshot_scope(dests)
    # Anything under r6/scripts leaves the compiled cache stale until it is recompiled.
    script_removal = any(
        os.path.normpath(d).replace(os.sep, "/").startswith(SCRIPT_ROOT + "/") for d in dests
    )
    compile_rc = None  # None = no recompile was needed
    compile_lines: list[str] = []

    state_stamp = _utc_stamp()
    state_before = "skipped (dry-run)"
    state_after = "skipped (dry-run)"
    state_warnings: list[str] = []

    def state_call(message, tag):
        if _state_disabled():
            return "skipped (MACWALL_STATE=off)", None
        return (state_snapshot or _default_state_snapshot)(game, message, tag)
    if dry_run:
        for dest in dests:
            full = resolve_dest(game, dest)
            if os.path.exists(full):
                removed.append(os.path.normpath(dest).replace(os.sep, "/"))
            else:
                skipped.append(os.path.normpath(dest).replace(os.sep, "/"))
    else:
        state_before, state_warn = state_call(
            "before remove %s" % mod_id,
            "before-remove-%s-%s" % (_sanitize(mod_id), state_stamp))
        if state_warn:
            state_warnings.append(state_warn)
        snapshot_rc, snapshot_out = (snapshot or _default_snapshot)(repo_root, scope)
        snapshot_lines = (snapshot_out or "").splitlines()
        if snapshot_rc != 0:
            raise Refusal(
                "scripts/snapshot.sh failed (exit %d) — refusing to remove anything unsnapshotted"
                % snapshot_rc
            )
        for dest in dests:
            full = resolve_dest(game, dest)
            rel = os.path.normpath(dest).replace(os.sep, "/")
            if not os.path.lexists(full) or os.path.isdir(full):
                skipped.append(rel)
                continue
            try:
                os.remove(full)
            except OSError as exc:
                failed.append((rel, str(exc)))
                continue
            removed.append(rel)
        prune_empty_dirs(game, removed, pruned)
        if script_removal and not failed:
            compile_rc, compile_out = (compile_cache or _default_compile)(game)
            compile_lines = (compile_out or "").splitlines()
        # The status flip is the last step: it only lands once the cache is rebuilt.
        if not failed and compile_rc in (None, 0) and (removed or compile_rc == 0):
            write_atomic(config_path, rewrite_status(original, mod_id, NEW_STATUS))

    now = datetime.datetime.now().astimezone().isoformat(timespec="seconds")
    compile_ok = compile_rc in (None, 0)
    compiler_ran = compile_rc == 0
    # The status flip (and with it "removed from the next boot") waits for the recompile:
    # a stale cache would keep a script mod loaded no matter what the manifest says.
    flipped = not failed and compile_ok and bool(removed or compiler_ran)
    ok = not failed and compile_ok
    mode = "dry-run" if dry_run else "apply"
    result = "PASS" if ok else "FAIL"
    if not dry_run:
        state_after, state_warn = state_call(
            "after remove %s: %s" % (mod_id, result),
            "after-remove-%s-%s" % (_sanitize(mod_id), state_stamp))
        if state_warn:
            state_warnings.append(state_warn)
    lines: list[str] = [
        "# macwall remove: %s" % mod_id,
        "",
        "- generated: %s" % now,
        "- game: `%s`" % game,
        "- config: `%s`" % config_path,
        "- mode: %s" % mode,
        "- recorded: %d file(s) from %s" % (len(dests), admit_report.name),
        "- removed: %d · skipped: %d · failed: %d · pruned %d dir(s)"
        % (len(removed), len(skipped), len(failed), len(pruned)),
    ]
    if dry_run:
        lines.append("- manifest: unchanged (dry-run)")
    elif failed:
        lines.append("- manifest: unchanged (file removal failed)")
    elif not compile_ok:
        lines.append("- manifest: unchanged — the script cache recompile failed, see below")
    elif flipped:
        lines.append("- manifest: %s status %s → %s (atomic temp+rename)" % (mod_id, status, NEW_STATUS))
    else:
        lines.append("- manifest: unchanged")
    lines.append("")
    lines += ["### Snapshot", ""]
    if dry_run:
        lines += ["- skipped: dry-run touches nothing", ""]
    else:
        if scope is None:
            lines += ["- scope: full tree (`--full-snapshot`)"]
        else:
            lines += ["- scope: targeted (%d path(s))" % len(scope)]
            lines += ["  - `%s`" % rel for rel in scope]
        lines += [
            "- command: `%s`" % ("bash scripts/snapshot.sh"
                                 + (" --paths-file <temp list>" if scope is not None else "")),
            "- exit: %d" % snapshot_rc,
            "- gate: **%s**" % ("PASS" if snapshot_rc == 0 else "FAIL"),
            "",
            "```text",
            *([snapshot_lines[-1]] if snapshot_lines else ["(no output)"]),
            "```",
            "",
        ]
    lines += ["### Removed files", ""]
    lines += ["- `%s`" % rel for rel in removed] or ["- (none)"]
    lines.append("")
    if skipped:
        lines += ["### Skipped (not on disk)", ""]
        lines += ["- `%s`" % rel for rel in skipped]
        lines.append("")
    if failed:
        lines += ["### Failed", ""]
        lines += ["- `%s` — %s" % (rel, why) for rel, why in failed]
        lines += ["", "Manifest left untouched: the mod is still loaded.", ""]
    if pruned:
        lines += ["### Pruned empty directories", ""]
        lines += ["- `%s`" % rel for rel in pruned]
        lines.append("")
    lines += ["### Script cache recompile (scc)", ""]
    if dry_run:
        lines += ["- skipped: dry-run touches nothing"]
        if script_removal:
            lines += ["- note: the removal set holds `%s` paths, so a real run would recompile `%s`"
                      % (SCRIPT_ROOT, CACHE_REL)]
        lines.append("")
    elif not script_removal:
        lines += ["- skipped: no `%s/` path in the removal set "
                  "(archive/tweak-only removal)" % SCRIPT_ROOT, ""]
    elif failed:
        lines += ["- skipped: file removal failed, manifest and cache left untouched", ""]
    else:
        lines += [
            "- command: `%s`" % " ".join(SCC_COMMAND),
            "- exit: %d" % compile_rc,
            "- gate: **%s**" % ("PASS" if compile_ok else "FAIL"),
            "- blob: `%s` ← `%s` (atomic replace)" % (CACHE_REL, CACHE_TMP_REL),
            "",
            "```text",
            *(compile_lines or ["(no output)"]),
            "```",
            "",
        ]
    if not dry_run and not compile_ok:
        lines += [
            "## Inconsistent state — the script cache is still stale",
            "",
            "- the recorded files are **deleted from disk**, but `%s` was not rebuilt and "
            "still carries the mod, so the game keeps loading it" % CACHE_REL,
            "- the manifest status was **not** flipped: %s is still `%s`" % (mod_id, status),
            "- scc exited %s; fix the compile problem, then run:" % compile_rc,
            "",
            "```bash",
            'cd "%s"' % game,
            " ".join(SCC_COMMAND),
            "mv %s %s" % (CACHE_TMP_REL, CACHE_REL),
            "```",
            "",
            "Then re-run this command: the recorded `%s/` destinations still trigger the "
            "recompile and the status flip lands." % SCRIPT_ROOT,
            "",
        ]
    if not dry_run:
        lines += state_report_lines(state_before, state_after, mod_id, result)
    lines += ["## Result", "", "- **%s**" % result, ""]

    out = ["%s %s (%s)" % (mode, mod_id, result)]
    if state_warnings:
        out = state_warnings + out
    if dry_run:
        out.append("  would remove %d · missing %d" % (len(removed), len(skipped)))
        for rel in removed:
            out.append("  - %s" % rel)
        for rel in skipped:
            out.append("  missing (skipped): %s" % rel)
        out.append("dry-run: nothing was deleted, no snapshot, no report written")
    else:
        out.append("  removed %d · skipped %d · failed %d · pruned %d dir(s)"
                   % (len(removed), len(skipped), len(failed), len(pruned)))
        for rel in removed:
            out.append("  - %s" % rel)
        for rel in skipped:
            out.append("  skipped (missing): %s" % rel)
        for rel, why in failed:
            out.append("  failed: %s (%s)" % (rel, why))
        if ok:
            if script_removal:
                out.append("recompiled %s (scc exit 0)" % CACHE_REL)
            out.append("wrote %s" % report_path(repo_root, "remove", mod_id))
            if flipped:
                out.append("next: start the game (the mod is no longer loaded)")
                out.append("      python3 tools/macwall_admit.py --apply %s   # to load it again"
                           % mod_id)
        elif failed:
            out.append("manifest left unchanged (the mod is still loaded)")
        else:
            out.append("script cache recompile failed (scc exit %s) — files deleted, cache stale"
                       % compile_rc)
            out.append("manifest left unchanged (%s is still %s)" % (mod_id, status))
            out.append("manual recovery: see %s" % report_path(repo_root, "remove", mod_id))
        # dry-run touches nothing, so the report is only written for a real run
        write_atomic(report_path(repo_root, "remove", mod_id), "\n".join(lines))

    if ok:
        return 0, lines, out
    return (EXIT_COMPILE_FAILED if failed == [] else EXIT_REMOVE_FAILED), lines, out


# --------------------------------------------------------------- self-test


def run_self_test() -> int:
    """Temp-dir checks for every refusal path, dry-run and the atomic rewrite.

    Never touches the real mods.yaml, the real out/ or a real game install.
    """
    checks = 0
    # The state-history wiring is skipped for the pre-existing temp-dir checks so they can
    # never touch the real state dir; check 23/24 exercise it with temp dirs and seams.
    env_keys = ("MACWALL_STATE", "MACWALL_STATE_DIR", "MACWALL_STATE_GAME_RUNNING")
    saved_env = {k: os.environ.get(k) for k in env_keys}

    def restore_env():
        for key, old in saved_env.items():
            if old is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = old

    os.environ["MACWALL_STATE"] = "off"
    os.environ["MACWALL_STATE_GAME_RUNNING"] = "0"
    os.environ.pop("MACWALL_STATE_DIR", None)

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
        "# test manifest\n"
        "version: 1\n"
        "mods:\n"
        "  - id: loaded_mod\n"
        "    name: \"Loaded Mod\"\n"
        "    version: \"1.0.0\"\n"
        "    status: installed\n"
        "    requires: {}\n"
        "    notes: \"kept comment\"\n"
        "  - id: staged_mod\n"
        "    name: \"Staged Mod\"\n"
        "    version: \"2.0.0\"\n"
        "    status: staged\n"
        "  - id: idle_mod\n"
        "    name: \"Idle Mod\"\n"
        "    version: \"3.0.0\"\n"
        "    status: deferred\n"
        "  - id: archive_mod\n"
        "    name: \"Archive Mod\"\n"
        "    version: \"4.0.0\"\n"
        "    status: staged\n"
        "  - id: fail_mod\n"
        "    name: \"Fail Mod\"\n"
        "    version: \"5.0.0\"\n"
        "    status: staged\n"
    )
    admit_text = (
        "# macwall admit: loaded_mod\n"
        "\n"
        "### Snapshot\n"
        "\n"
        "```text\n"
        "snapshot: /tmp/x.tar.gz\n"
        "```\n"
        "\n"
        "### Atomic staging\n"
        "\n"
        "```text\n"
        "staged 3 file(s):\n"
        "r6/scripts/LoadedMod/core.reds\n"
        "r6/scripts/LoadedMod/nested/helper.reds\n"
        "r6/input/LoadedMod.xml\n"
        "```\n"
        "\n"
        "## Result\n"
        "\n"
        "- **PASS**\n"
    )
    fixture_report = (
        "### Atomic staging\n\n```text\n"
        "staged 2 file(s):\n"
        "archive/Mac/mod/Thing.archive -> archive/Mac/mod/Thing.archive\n"
        "r6/scripts/Thing.reds\n"
        "```\n"
    )

    try:
        with tempfile.TemporaryDirectory(prefix="macwall-remove-selftest-") as td:
            root = Path(td)
            config = root / "mods.yaml"
            config.write_text(manifest_text, encoding="utf-8")
            game = root / "game"
            for rel in ("r6/scripts/LoadedMod/core.reds",
                        "r6/scripts/LoadedMod/nested/helper.reds",
                        "r6/input/LoadedMod.xml"):
                p = game / rel
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text("x", encoding="utf-8")
            (game / "r6/scripts/OtherMod").mkdir(parents=True, exist_ok=True)
            (game / "r6/scripts/OtherMod/keep.reds").write_text("x", encoding="utf-8")
            out_dir = root / "out/macwall"
            out_dir.mkdir(parents=True, exist_ok=True)
            (out_dir / "admit-loaded_mod.report.md").write_text(admit_text, encoding="utf-8")

            # 1. report parser: `staged N file(s):` list and `member -> dest` lines
            dests = parse_staged_dests(admit_text)
            check(dests == [
                "r6/scripts/LoadedMod/core.reds",
                "r6/scripts/LoadedMod/nested/helper.reds",
                "r6/input/LoadedMod.xml",
            ], "parser: admit report dests wrong: %r" % (dests,))
            check(parse_staged_dests(fixture_report) == [
                "archive/Mac/mod/Thing.archive", "r6/scripts/Thing.reds",
            ], "parser: member -> dest mapping not reduced")

            # 2. unknown id refused
            expect_refusal(lambda: entry_status(manifest_text, "ghost_mod"),
                           "not in the manifest", "unknown id")
            expect_refusal(
                lambda: run_remove("ghost_mod", config, game, root, dry_run=True),
                "not in the manifest", "unknown id via run_remove")

            # 3. not-loaded entry refused (nothing to remove)
            expect_refusal(lambda: run_remove("idle_mod", config, game, root, dry_run=True),
                           "nothing loaded to remove", "deferred entry")

            # 4. missing admit report refused
            (root / "mods.yaml").write_text(
                manifest_text.replace("status: installed", "status: installed"),
                encoding="utf-8")
            expect_refusal(
                lambda: run_remove("staged_mod", config, game, root, dry_run=True),
                "no admit report", "missing admit report")

            # 5. report with no staged list refused
            (out_dir / "admit-staged_mod.report.md").write_text(
                "# macwall admit: staged_mod\n\n## Refused\n\n- no zip\n", encoding="utf-8")
            expect_refusal(lambda: run_remove("staged_mod", config, game, root, dry_run=True),
                           "records no staged destinations", "empty report")

            # 6. destination escaping the game dir refused
            (out_dir / "admit-staged_mod.report.md").write_text(
                "```text\nstaged 1 file(s):\n../outside.reds\n```\n", encoding="utf-8")
            expect_refusal(lambda: run_remove("staged_mod", config, game, root, dry_run=True),
                           "escapes the game dir", "path traversal")
            (out_dir / "admit-staged_mod.report.md").write_text(
                "```text\nstaged 1 file(s):\n/abs/outside.reds\n```\n", encoding="utf-8")
            expect_refusal(lambda: run_remove("staged_mod", config, game, root, dry_run=True),
                           "not a relative game path", "absolute path")

            # 7. directory destination holding an unlisted file refused
            (out_dir / "admit-staged_mod.report.md").write_text(
                "```text\nstaged 1 file(s):\nr6/scripts/Shared\n```\n", encoding="utf-8")
            shared = root / "game/r6/scripts/Shared"
            shared.mkdir(parents=True, exist_ok=True)
            (shared / "stranger.reds").write_text("x", encoding="utf-8")
            expect_refusal(lambda: run_remove("staged_mod", config, game, root, dry_run=True),
                           "outside the removal list", "directory destination")

            # 8. dry-run lists what would go and touches nothing
            before = config.read_bytes()
            snapshot_calls = []
            scopes = []

            def spy_snapshot(repo, paths):
                snapshot_calls.append(1)
                scopes.append(paths)
                return 0, "snapshot: stub"

            def spy_compile(g):
                compile_calls.append(1)
                return 0, "Output successfully saved to r6/cache/modded/final.redscripts.new"

            compile_calls = []

            rc, report, out = run_remove("loaded_mod", config, game, root,
                                         dry_run=True, snapshot=spy_snapshot)
            check(rc == 0, "dry-run: expected exit 0")
            check(snapshot_calls == [], "dry-run: must not snapshot")
            check((game / "r6/scripts/LoadedMod/core.reds").is_file(),
                  "dry-run: deleted a file")
            check(config.read_bytes() == before, "dry-run: manifest changed")
            check(not (out_dir / "remove-loaded_mod.report.md").exists(),
                  "dry-run: wrote a report")
            text = "\n".join(out)
            check("dry-run loaded_mod (PASS)" in text, "dry-run: summary missing: %r" % (text,))
            check("r6/scripts/LoadedMod/core.reds" in text, "dry-run: file list missing")
            check("would remove 3" in text, "dry-run: count wrong: %r" % (text,))

            # 9. apply: snapshot first, delete, prune mod tree, keep shared dirs
            rc, report, out = run_remove("loaded_mod", config, game, root,
                                         dry_run=False, snapshot=spy_snapshot,
                                         compile_cache=spy_compile)
            check(snapshot_calls == [1], "apply: snapshot must run once before deleting")
            check(rc == 0, "apply: expected exit 0: %r" % (out,))
            check(scopes == [["r6/input/LoadedMod.xml", "r6/scripts/LoadedMod"]],
                  "apply: targeted snapshot scope wrong: %r" % (scopes,))
            check(compile_calls == [1],
                  "apply: a r6/scripts removal must recompile the script cache once")
            check(not (game / "r6/scripts/LoadedMod/core.reds").exists(), "apply: core.reds left")
            check(not (game / "r6/scripts/LoadedMod").exists(),
                  "apply: emptied mod tree not pruned")
            check(not (game / "r6/input/LoadedMod.xml").exists(), "apply: input xml left")
            check((game / "r6/scripts").is_dir(), "apply: shared r6/scripts pruned")
            check((game / "r6/scripts/OtherMod/keep.reds").is_file(),
                  "apply: other mod's file touched")
            check((game / "r6/input").is_dir(), "apply: shared r6/input pruned")
            after = config.read_text(encoding="utf-8")
            check(entry_status(after, "loaded_mod") == "deferred",
                  "apply: manifest status not rewritten")
            check(entry_status(after, "staged_mod") == "staged", "apply: neighbour entry changed")
            check("notes: \"kept comment\"" in after, "apply: notes/formatting lost")
            check("# test manifest" in after, "apply: header comment lost")
            check(not (config.parent / "mods.yaml.tmp").exists(), "apply: tmp left behind")
            rep = report_path(root, "remove", "loaded_mod")
            check(rep.is_file(), "apply: remove report missing")
            rtext = rep.read_text(encoding="utf-8")
            check("### Removed files" in rtext and "## Result" in rtext and "**PASS**" in rtext,
                  "apply: report shape wrong")
            check("- manifest: loaded_mod status installed → deferred" in rtext,
                  "apply: report manifest line missing")
            check("LoadedMod" in "\n".join(report), "apply: report lost the file list")

            # 10. second run refuses: the entry is deferred now
            expect_refusal(lambda: run_remove("loaded_mod", config, game, root, dry_run=True),
                           "nothing loaded to remove", "already removed")

            # 11. missing destination is skipped loudly, not silently, still succeeds
            (out_dir / "admit-staged_mod.report.md").write_text(
                "```text\nstaged 2 file(s):\nr6/scripts/StagedMod/a.reds\n"
                "r6/scripts/StagedMod/gone.reds\n```\n", encoding="utf-8")
            staged_file = game / "r6/scripts/StagedMod/a.reds"
            staged_file.parent.mkdir(parents=True, exist_ok=True)
            staged_file.write_text("x", encoding="utf-8")
            rc, report, out = run_remove("staged_mod", config, game, root,
                                         dry_run=False, snapshot=lambda repo, paths: (0, "stub"),
                                         compile_cache=lambda g: (0, SCC_OK_TEXT))
            check(rc == 0, "missing file: expected exit 0")
            joined = "\n".join(out)
            check("skipped (missing): r6/scripts/StagedMod/gone.reds" in joined,
                  "missing file: skip not reported: %r" % (joined,))
            check(any("Skipped (not on disk)" in line for line in report),
                  "missing file: report section missing")
            check(entry_status(config.read_text(encoding="utf-8"), "staged_mod") == "deferred",
                  "missing file: manifest not rewritten")

            # 12. failed snapshot refuses and deletes nothing
            (out_dir / "admit-idle_mod.report.md").write_text(
                "```text\nstaged 1 file(s):\nr6/scripts/Idle/a.reds\n```\n", encoding="utf-8")
            idle = game / "r6/scripts/Idle/a.reds"
            idle.parent.mkdir(parents=True, exist_ok=True)
            idle.write_text("x", encoding="utf-8")
            (root / "mods.yaml").write_text(
                manifest_text.replace("status: deferred", "status: installed", 1),
                encoding="utf-8")
            # idle_mod is still deferred in this text → rewrite the third entry to installed
            fixed = config.read_text(encoding="utf-8")
            fixed = fixed.replace("  - id: idle_mod\n    name: \"Idle Mod\"\n"
                                  "    version: \"3.0.0\"\n    status: deferred",
                                  "  - id: idle_mod\n    name: \"Idle Mod\"\n"
                                  "    version: \"3.0.0\"\n    status: installed")
            config.write_text(fixed, encoding="utf-8")
            expect_refusal(
                lambda: run_remove("idle_mod", config, game, root, dry_run=False,
                                   snapshot=lambda repo, paths: (1, "snapshot failed")),
                "snapshot.sh failed", "snapshot failure")
            check(idle.is_file(), "snapshot failure: file deleted anyway")
            check(entry_status(config.read_text(encoding="utf-8"), "idle_mod") == "installed",
                  "snapshot failure: manifest changed anyway")

            # 13. rewrite_status refuses an entry with no status line
            expect_refusal(lambda: rewrite_status("mods:\n  - id: x\n    name: \"X\"\n", "x", "deferred"),
                           "no status: line", "entry without status")
            # 14. rewrite_status leaves other entries byte-identical
            rewritten = rewrite_status(manifest_text, "staged_mod", "deferred")
            check("  - id: staged_mod\n    name: \"Staged Mod\"\n"
                  "    version: \"2.0.0\"\n    status: deferred\n" in rewritten,
                  "rewrite: wrong entry shape")
            check(manifest_text.count("status: ") == rewritten.count("status: "),
                  "rewrite: status line count changed")

            # 15. snapshot_scope: recorded dests + the mod dirs the removal will prune
            scoped = snapshot_scope(["r6/scripts/Mod/a.reds", "r6/tweaks/a.yaml"])
            check(scoped == ["r6/scripts/Mod", "r6/tweaks/a.yaml"],
                  "scope: expected the mod dir + the tweak, got %r" % (scoped,))
            check(snapshot_scope(["archive/Mac/mod/Thing.archive"]) ==
                  ["archive/Mac/mod/Thing.archive"],
                  "scope: archive-only removal must scope to its own destination")

            # 16. --full-snapshot passes the full-tree scope (None)
            scopes.clear()
            compile_calls.clear()
            full_rc, full_report, full_out = run_remove(
                "idle_mod", config, game, root, dry_run=False, full_snapshot=True,
                snapshot=spy_snapshot, compile_cache=spy_compile)
            check(full_rc == 0, "--full-snapshot: expected exit 0: %r" % (full_out,))
            check(scopes == [None], "--full-snapshot: snapshot scope must be the full tree")
            check(compile_calls == [1], "--full-snapshot: script removal still recompiles")
            check(entry_status(config.read_text(encoding="utf-8"), "idle_mod") == "deferred",
                  "--full-snapshot: manifest status not rewritten")

            # 17. archive-only removal: no recompile, scope is the archive destination
            (out_dir / "admit-archive_mod.report.md").write_text(
                "```text\nstaged 1 file(s):\narchive/Mac/mod/Thing.archive\n```\n",
                encoding="utf-8")
            thing = game / "archive/Mac/mod/Thing.archive"
            thing.parent.mkdir(parents=True, exist_ok=True)
            thing.write_text("x", encoding="utf-8")
            scopes.clear()
            compile_calls.clear()
            arch_rc, arch_report, arch_out = run_remove(
                "archive_mod", config, game, root, dry_run=False,
                snapshot=spy_snapshot, compile_cache=spy_compile)
            check(arch_rc == 0, "archive-only: expected exit 0: %r" % (arch_out,))
            check(compile_calls == [], "archive-only: must not recompile the script cache")
            check(scopes == [["archive/Mac/mod/Thing.archive"]],
                  "archive-only: scope wrong: %r" % (scopes,))
            check(not thing.exists(), "archive-only: file not deleted")
            check(entry_status(config.read_text(encoding="utf-8"), "archive_mod") == "deferred",
                  "archive-only: manifest status not rewritten")
            check("no `r6/scripts/` path in the removal set" in "\n".join(arch_report),
                  "archive-only: report must say the recompile was skipped")

            # 18. compile failure: status untouched, exit 4, recovery command in the report
            (out_dir / "admit-fail_mod.report.md").write_text(
                "```text\nstaged 1 file(s):\nr6/scripts/FailMod/keep.reds\n```\n",
                encoding="utf-8")
            fail_file = game / "r6/scripts/FailMod/keep.reds"
            fail_file.parent.mkdir(parents=True, exist_ok=True)
            fail_file.write_text("x", encoding="utf-8")
            fail_rc, fail_report, fail_out = run_remove(
                "fail_mod", config, game, root, dry_run=False,
                snapshot=spy_snapshot, compile_cache=lambda g: (1, "scc: boom"))
            check(fail_rc == EXIT_COMPILE_FAILED,
                  "compile failure: expected exit %d, got %d" % (EXIT_COMPILE_FAILED, fail_rc))
            check(not fail_file.exists(), "compile failure: the file should still be gone")
            check(entry_status(config.read_text(encoding="utf-8"), "fail_mod") == "staged",
                  "compile failure: manifest status must stay untouched")
            ftext = "\n".join(fail_report)
            check("## Inconsistent state" in ftext, "compile failure: report has no state section")
            check(CACHE_REL in ftext and SCRIPT_ROOT in ftext,
                  "compile failure: report must name the stale cache")
            check(" ".join(SCC_COMMAND) in ftext and "mv %s %s" % (CACHE_TMP_REL, CACHE_REL) in ftext,
                  "compile failure: report must carry the manual recovery command")
            check("script cache recompile failed" in "\n".join(fail_out),
                  "compile failure: stdout summary missing: %r" % (fail_out,))

            # 19. re-running after the compile is fixed lands the status flip
            compile_calls.clear()
            retry_rc, retry_report, retry_out = run_remove(
                "fail_mod", config, game, root, dry_run=False,
                snapshot=spy_snapshot, compile_cache=spy_compile)
            check(retry_rc == 0, "compile retry: expected exit 0: %r" % (retry_out,))
            check(compile_calls == [1], "compile retry: the recorded r6/scripts path must recompile")
            check(entry_status(config.read_text(encoding="utf-8"), "fail_mod") == "deferred",
                  "compile retry: manifest status not rewritten")
            check("removed 0" in "\n".join(retry_out),
                  "compile retry: nothing was on disk to delete: %r" % (retry_out,))

            # 20. snapshot.sh targeted mode captures exactly the listed paths
            snapshot_sh = REPO / "scripts" / "snapshot.sh"
            if snapshot_sh.is_file():
                snap_game = root / "snap_game"
                for rel in ("r6/scripts/ModA/a.reds", "r6/scripts/ModA/nested/b.reds",
                            "r6/scripts/Other/keep.reds", "r6/input/ModA.xml",
                            "r6/tweaks/mod.yaml"):
                    sp = snap_game / rel
                    sp.parent.mkdir(parents=True, exist_ok=True)
                    sp.write_text("x", encoding="utf-8")
                snap_env = dict(os.environ, GAME=str(snap_game))

                def run_snapshot(out_dir, *args):
                    return subprocess.run(
                        ["bash", str(snapshot_sh), str(out_dir)] + list(args),
                        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                        env=snap_env)

                def archive_names(out_dir):
                    archives = sorted(out_dir.glob("cp2077-epic-working-*.tar.gz"))
                    check(len(archives) == 1,
                          "snapshot: expected one archive in %s, got %r" % (out_dir, archives))
                    listing = subprocess.run(["tar", "-tzf", str(archives[0])],
                                             stdout=subprocess.PIPE, text=True)
                    check(listing.returncode == 0, "snapshot: archive not readable")
                    return archives[0], {n.rstrip("/") for n in listing.stdout.splitlines() if n.strip()}

                path_list = root / "snapshot-paths.txt"
                path_list.write_text("r6/scripts/ModA\nr6/input/ModA.xml\nr6/scripts/Gone/x.reds\n",
                                     encoding="utf-8")
                targeted_out = root / "snap-targeted"
                proc = run_snapshot(targeted_out, "--paths-file", str(path_list))
                check(proc.returncode == 0,
                      "targeted snapshot failed: %r" % (proc.stdout,))
                targeted_archive, names = archive_names(targeted_out)
                check(targeted_archive.name.startswith("cp2077-epic-working-"),
                      "targeted snapshot naming changed: %s" % targeted_archive.name)
                check(names == {"r6/scripts/ModA", "r6/scripts/ModA/a.reds",
                                "r6/scripts/ModA/nested", "r6/scripts/ModA/nested/b.reds",
                                "r6/input/ModA.xml", "SNAPSHOT_MANIFEST.txt"},
                      "targeted snapshot captured the wrong set: %r" % (names,))
                check("r6/scripts/Other/keep.reds" not in names and "r6/tweaks/mod.yaml" not in names,
                      "targeted snapshot leaked paths outside the list")
                manifest = subprocess.run(
                    ["tar", "-xzOf", str(targeted_archive), "SNAPSHOT_MANIFEST.txt"],
                    stdout=subprocess.PIPE, text=True).stdout
                check("captured: 2" in manifest and "missing: 1" in manifest
                      and "missing-path: r6/scripts/Gone/x.reds" in manifest,
                      "targeted snapshot manifest wrong: %r" % (manifest,))

                # 21. snapshot.sh with no path flags is unchanged: the standard item list
                full_out_dir = root / "snap-full"
                proc = run_snapshot(full_out_dir)
                check(proc.returncode == 0, "full snapshot failed: %r" % (proc.stdout,))
                _full_archive, full_names = archive_names(full_out_dir)
                check({"r6/scripts/ModA/a.reds", "r6/scripts/Other/keep.reds",
                       "r6/tweaks/mod.yaml", "r6/input/ModA.xml"} <= full_names,
                      "full snapshot lost the standard items: %r" % (full_names,))
                check("SNAPSHOT_MANIFEST.txt" not in full_names,
                      "full snapshot must behave exactly as before (no manifest)")

                # 22. snapshot.sh refuses an unsafe targeted path
                proc = run_snapshot(root / "snap-unsafe", "--path", "../escape")
                check(proc.returncode != 0 and "refused unsafe path" in proc.stdout,
                      "snapshot: unsafe path not refused: %r" % (proc.stdout,))
            # 23. state-history wiring: before/after snapshots recorded, failures only warn
            with tempfile.TemporaryDirectory(prefix="macwall-remove-selftest-state-") as st_td:
                st_root = Path(st_td)
                st_cfg = st_root / "mods.yaml"
                manifest_stub = (
                    "version: 1\n"
                    "mods:\n"
                    "  - id: wired_mod\n"
                    "    name: \"Wired\"\n"
                    "    status: installed\n"
                )
                st_cfg.write_text(manifest_stub, encoding="utf-8")
                st_game = st_root / "game"
                wired_file = st_game / "r6/scripts/Wired/a.reds"
                wired_file.parent.mkdir(parents=True, exist_ok=True)
                wired_file.write_text("x", encoding="utf-8")
                (st_root / "out/macwall").mkdir(parents=True, exist_ok=True)
                (st_root / "out/macwall/admit-wired_mod.report.md").write_text(
                    "```text\nstaged 1 file(s):\nr6/scripts/Wired/a.reds\n```\n",
                    encoding="utf-8")

                # MACWALL_STATE=off skips entirely (no seam call, no subprocess)
                calls = []

                def off_seam(g, m, t):
                    calls.append((m, t))
                    return "should-not-run", None

                os.environ["MACWALL_STATE"] = "off"
                value, warn = state_snapshot(st_game, "before remove x", "before-remove-x-1",
                                             tool="/nonexistent/tool")
                check(value == "skipped (MACWALL_STATE=off)" and warn is None,
                      "state off: expected clean skip, got %r / %r" % (value, warn))
                off_rc, off_rep, _off_out = run_remove(
                    "wired_mod", st_cfg, st_game, st_root, dry_run=False,
                    snapshot=lambda repo, paths: (0, "stub"),
                    compile_cache=lambda g: (0, SCC_OK_TEXT), state_snapshot=off_seam)
                check(off_rc == 0 and calls == [],
                      "state off: wiring still called the seam: %r" % (calls,))
                check("- state: skipped (MACWALL_STATE=off) (before remove wired_mod)"
                      in "\n".join(off_rep),
                      "state off: report has no skipped state line")

                # enabled: before/after tagged snapshots land in the report
                st_cfg.write_text(manifest_stub, encoding="utf-8")
                wired_file.parent.mkdir(parents=True, exist_ok=True)
                wired_file.write_text("x", encoding="utf-8")
                os.environ.pop("MACWALL_STATE", None)
                calls.clear()

                def seam(g, m, t):
                    calls.append((m, t))
                    return "abc1234", None

                on_rc, on_rep, _on_out = run_remove(
                    "wired_mod", st_cfg, st_game, st_root, dry_run=False,
                    snapshot=lambda repo, paths: (0, "stub"),
                    compile_cache=lambda g: (0, SCC_OK_TEXT), state_snapshot=seam)
                os.environ["MACWALL_STATE"] = "off"
                check(on_rc == 0, "state wiring: remove result changed: %r" % (on_rc,))
                check(len(calls) == 2, "state wiring: expected 2 seam calls: %r" % (calls,))
                check(calls[0][0] == "before remove wired_mod" and
                      calls[0][1].startswith("before-remove-wired_mod-"),
                      "state wiring: before call wrong: %r" % (calls[0],))
                check(calls[1][0] == "after remove wired_mod: PASS" and
                      calls[1][1].startswith("after-remove-wired_mod-"),
                      "state wiring: after call wrong: %r" % (calls[1],))
                check(calls[0][1].split("wired_mod-")[-1] == calls[1][1].split("wired_mod-")[-1],
                      "state wiring: before/after stamps differ: %r" % (calls,))
                on_text = "\n".join(on_rep)
                check("- state: abc1234 (before remove wired_mod)" in on_text and
                      "- state: abc1234 (after remove wired_mod: PASS)" in on_text,
                      "state wiring: report state lines missing: %r" % (on_rep,))

                # a state failure is a warning line only and never changes the result
                st_cfg.write_text(manifest_stub, encoding="utf-8")
                wired_file.parent.mkdir(parents=True, exist_ok=True)
                wired_file.write_text("x", encoding="utf-8")
                os.environ.pop("MACWALL_STATE", None)
                fail_rc, fail_rep, fail_out = run_remove(
                    "wired_mod", st_cfg, st_game, st_root, dry_run=False,
                    snapshot=lambda repo, paths: (0, "stub"),
                    compile_cache=lambda g: (0, SCC_OK_TEXT),
                    state_snapshot=lambda g, m, t: ("error: boom",
                                                    "warning: state snapshot failed (exit 7): boom"))
                os.environ["MACWALL_STATE"] = "off"
                check(fail_rc == 0, "state failure changed the remove result: %r" % (fail_rc,))
                check("warning: state snapshot failed" in "\n".join(fail_out),
                      "state failure: warning line not printed: %r" % (fail_out,))
                check("- state: error: boom (before remove wired_mod)" in "\n".join(fail_rep),
                      "state failure: error text missing from the report")
                check(entry_status(st_cfg.read_text(encoding="utf-8"), "wired_mod") == "deferred",
                      "state failure: manifest rewrite result changed")

                # 24. default helper: uninitialised state dir -> skipped, nothing created
                os.environ.pop("MACWALL_STATE", None)
                missing_state = st_root / "no-state" / "state.git"
                os.environ["MACWALL_STATE_DIR"] = str(missing_state)
                value, warn = state_snapshot(st_game, "before remove x", "before-remove-x-1")
                check(value == "skipped (not initialised)" and warn is None,
                      "state uninitialised: expected skipped, got %r / %r" % (value, warn))
                check(not missing_state.exists(),
                      "state wiring created the state dir without init")
                os.environ.pop("MACWALL_STATE_DIR", None)
                os.environ["MACWALL_STATE"] = "off"
    except AssertionError as exc:
        restore_env()
        print("self-test failed: %s" % exc, file=sys.stderr)
        return 1
    restore_env()
    print("self-test: %d checks passed (temp files only)" % checks)
    return 0


# ------------------------------------------------------------------- cli


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(
        description="Remove a previously admitted mod from the game tree (next boot).",
    )
    ap.add_argument("--config", default=str(DEFAULT_CONFIG), help="manifest to edit (default: private/mods.full.yaml if present, else mods.yaml)")
    ap.add_argument("--id", default=None, help="manifest id to remove")
    ap.add_argument("--game", default=DEFAULT_GAME, help="game install dir (default %s)" % DEFAULT_GAME)
    ap.add_argument("--dry-run", action="store_true", help="list what would go and touch nothing")
    ap.add_argument("--full-snapshot", action="store_true",
                    help="snapshot the whole game-side tree (slow, ~1.3 GB) instead of only the "
                         "paths the removal touches")
    ap.add_argument("--self-test", action="store_true", help="run temp-dir self-checks and exit")
    args = ap.parse_args(argv)
    if args.self_test:
        return run_self_test()
    if not args.id:
        ap.error("--id is required")
    try:
        rc, report, out = run_remove(args.id.strip(), args.config, args.game,
                                     dry_run=args.dry_run, full_snapshot=args.full_snapshot)
    except Refusal as exc:
        print("refused: %s" % exc, file=sys.stderr)
        return 2
    except OSError as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 2
    print("\n".join(out))
    return rc


if __name__ == "__main__":
    sys.exit(main())
