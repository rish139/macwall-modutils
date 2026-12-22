#!/usr/bin/env python3
"""Git-style history of the game folder's mod-relevant state.

    python3 -I tools/macwall_state.py [--game DIR] [--state-dir DIR] init [-m MSG]
    python3 -I tools/macwall_state.py snapshot -m MSG [--tag TAG] [--quiet] [--allow-running]
    python3 -I tools/macwall_state.py status [--json] [--write-cache]
    python3 -I tools/macwall_state.py log [-n N] [--json]
    python3 -I tools/macwall_state.py show REV
    python3 -I tools/macwall_state.py diff [A [B]] [--stat] [-- PATH...]
    python3 -I tools/macwall_state.py tags
    python3 -I tools/macwall_state.py restore REV [--path P ...] [--dry-run] [--yes] [--allow-running]
    python3 -I tools/macwall_state.py gc
    python3 -I tools/macwall_state.py verify

What it is: a hidden bare git database whose work tree is the game folder. There is no
`.git` inside the game folder and nothing for the user to manage: every git call sets
GIT_DIR=<state> and GIT_WORK_TREE=<game> explicitly, disables hooks (the user has global
hooks), line-ending rewriting, fsmonitor and auto-gc, and commits under the fixed identity
`MacWall State <state@macwall.invalid>`. Exclusions come from `data/game_state.json` and
are rewritten to `<state>/info/exclude` on every run; everything else under the game folder
is tracked, root-level strays included on purpose so a later cleanup is restorable.

State dir default: `<repo>/.git/macwall-state.git` when `<repo>/.git` is a directory, else
`<repo>/out/state/state.git`; overridden by --state-dir or MACWALL_STATE_DIR. Game dir:
--game, else GAME / CP2077_GAME, else the Epic install (macwall_rules.DEFAULT_GAME).

Exit codes: 0 ok · 1 problem found (refused, lock held, git failure) · 2 usage ·
3 not initialised yet (snapshot and the other read commands print a one-line hint and exit
3; callers treat that as "skip").
"""
from __future__ import annotations

import argparse
import datetime
import fcntl
import json
import os
import re
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import macwall_rules as R  # noqa: E402

SCHEMA = "macwall.state.v1"
POLICY_PATH = os.path.join(R.REPO_ROOT, "data", "game_state.json")
EXIT_OK, EXIT_PROBLEM, EXIT_USAGE, EXIT_NOT_INIT = 0, 1, 2, 3
STATUS_FILES_CAP = 200
DEFAULT_GAME = R.DEFAULT_GAME

# Always excluded, whatever the policy says.
ALWAYS_EXCLUDE = ("**/.DS_Store", "**/._*", ".git", "**/.git")

IDENTITY_NAME = "MacWall State"
IDENTITY_EMAIL = "state@macwall.invalid"

# Every git call passes these explicitly: the user's global hooks must never run, line
# endings must never be rewritten, output paths must stay unquoted, no background gc.
GIT_CONFIG = [
    "-c", "core.hooksPath=/dev/null",
    "-c", "core.autocrlf=false",
    "-c", "core.safecrlf=false",
    "-c", "core.quotepath=off",
    "-c", "core.fsmonitor=false",
    "-c", "gc.auto=0",
    "-c", "core.untrackedCache=true",
    "-c", "core.excludesFile=/dev/null",
    "-c", "core.fileMode=true",
    "-c", "core.symlinks=true",
    "-c", "commit.gpgsign=false",
]

STRIP_ENV = (
    "GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_NAMESPACE", "GIT_COMMON_DIR",
    "GIT_CEILING_DIRECTORIES", "GIT_DISCOVERY_ACROSS_FILESYSTEM",
)


class UsageError(Exception):
    """Bad invocation (exit 2)."""


class NotInitialised(Exception):
    """State db not created yet (exit 3)."""


class Refusal(Exception):
    """Refused on purpose (exit 1)."""


class StateError(Exception):
    """Problem found (exit 1)."""


class GitError(StateError):
    """A git call failed."""


# ----------------------------------------------------------------------------- paths/env


def repo_default_state_dir(repo_root=None):
    repo = repo_root or R.REPO_ROOT
    if os.path.isdir(os.path.join(repo, ".git")):
        return os.path.join(repo, ".git", "macwall-state.git")
    return os.path.join(repo, "out", "state", "state.git")


def resolve_state_dir(arg=None, env=None):
    env = os.environ if env is None else env
    raw = arg or env.get("MACWALL_STATE_DIR")
    if raw:
        return os.path.abspath(os.path.expanduser(str(raw)))
    return repo_default_state_dir()


def resolve_game(arg=None, env=None):
    env = os.environ if env is None else env
    raw = arg or env.get("GAME") or env.get("CP2077_GAME") or DEFAULT_GAME
    return os.path.abspath(os.path.expanduser(str(raw)))


def game_running():
    """True while Cyberpunk2077 is up; MACWALL_STATE_GAME_RUNNING=1/0 overrides."""
    override = os.environ.get("MACWALL_STATE_GAME_RUNNING")
    if override is not None and override.strip() != "":
        return override.strip().lower() not in ("0", "false", "no", "off")
    try:
        proc = subprocess.run(["pgrep", "-x", "Cyberpunk2077"],
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    except OSError:
        return False
    return proc.returncode == 0


def human_size(num):
    value = float(num)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024.0 or unit == "TB":
            if unit == "B":
                return "%d %s" % (int(value), unit)
            return "%.2f %s" % (value, unit)
        value /= 1024.0
    return "%d B" % num


def dir_size(path):
    total = 0
    for root, _dirs, files in os.walk(path):
        for name in files:
            try:
                total += os.lstat(os.path.join(root, name)).st_size
            except OSError:
                pass
    return total


def fmt_time(ts):
    try:
        return datetime.datetime.fromtimestamp(int(ts)).astimezone().isoformat(timespec="seconds")
    except (TypeError, ValueError, OSError):
        return "-"


def validate_rel_path(raw):
    """Game-relative path for --path / pathspec; refuses absolute and '..' components."""
    text = str(raw)
    if not text.strip():
        raise UsageError("empty path")
    if text.startswith("/") or os.path.isabs(text):
        raise UsageError("refusing absolute path: %s" % text)
    parts = [c for c in text.split("/") if c not in ("", ".")]
    if any(c == ".." for c in parts):
        raise UsageError("refusing path with '..': %s" % text)
    if not parts:
        raise UsageError("refusing path that names nothing: %r" % raw)
    return "/".join(parts)


# ----------------------------------------------------------------------------- glob matcher


def _glob_to_regex(pattern):
    """Translate a game-relative glob to a regex fragment with real ** support."""
    out = []
    i, n = 0, len(pattern)
    while i < n:
        ch = pattern[i]
        if ch == "*":
            j = i
            while j < n and pattern[j] == "*":
                j += 1
            if j - i >= 2:
                if j < n and pattern[j] == "/":
                    out.append("(?:[^/]+/)*")
                    i = j + 1
                else:
                    out.append(".*")
                    i = j
            else:
                out.append("[^/]*")
                i = j
        elif ch == "?":
            out.append("[^/]")
            i += 1
        elif ch == "[":
            j = i + 1
            if j < n and pattern[j] in "!^":
                j += 1
            if j < n and pattern[j] == "]":
                j += 1
            while j < n and pattern[j] != "]":
                j += 1
            if j >= n:
                out.append(re.escape(ch))
                i += 1
            else:
                body = pattern[i + 1:j]
                if body.startswith("!"):
                    body = "^" + body[1:]
                out.append("[" + body + "]")
                i = j + 1
        else:
            out.append(re.escape(ch))
            i += 1
    return "".join(out)


class Matcher:
    """Policy globs: `*` stays inside a segment, `**` crosses segments, trailing `/` is a dir."""

    def __init__(self, patterns):
        self.rules = []
        for raw in patterns or []:
            pat = str(raw).strip()
            if not pat or pat.startswith("#"):
                continue
            is_dir = pat.endswith("/")
            body = pat.rstrip("/")
            while body.startswith("./"):
                body = body[2:]
            body = body.lstrip("/")
            if not body:
                continue
            rx = _glob_to_regex(body)
            self.rules.append((pat, is_dir, re.compile(rx), re.compile(rx + "/.*")))

    def match(self, rel_path):
        """True when a file path is excluded/selected by any pattern."""
        path = rel_path
        while path.startswith("./"):
            path = path[2:]
        path = path.lstrip("/")
        for _pat, is_dir, whole, below in self.rules:
            if whole.fullmatch(path):
                return True
            if is_dir and below.fullmatch(path):
                return True
        return False

    def matches_dir(self, rel_dir):
        """True when a directory itself (and so its whole subtree) is matched."""
        path = rel_dir.strip("/")
        for _pat, is_dir, whole, below in self.rules:
            if whole.fullmatch(path):
                return True
            if is_dir and below.fullmatch(path):
                return True
        return False


# ----------------------------------------------------------------------------- policy/context


def load_policy(path=None):
    target = path or POLICY_PATH
    try:
        with open(target, encoding="utf-8") as fh:
            data = json.load(fh)
    except OSError as exc:
        raise StateError("cannot read policy %s: %s" % (target, exc))
    except ValueError as exc:
        raise StateError("policy %s is not valid JSON: %s" % (target, exc))
    if not isinstance(data, dict):
        raise StateError("policy %s must be a JSON object" % target)
    for key in ("exclude", "expected", "root_expected"):
        value = data.get(key)
        if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
            raise StateError("policy %s: %r must be a list of strings" % (target, key))
    return data


class Context:
    def __init__(self, state, game, policy=None):
        self.state = state
        self.game = game
        self.policy = policy or load_policy()
        self.exclude = Matcher(list(self.policy["exclude"]) + list(ALWAYS_EXCLUDE))
        self.expected = Matcher(self.policy["expected"])
        self.root_expected = list(self.policy["root_expected"])


# ----------------------------------------------------------------------------- git plumbing


def base_env():
    env = dict(os.environ)
    for key in STRIP_ENV:
        env.pop(key, None)
    env["GIT_AUTHOR_NAME"] = IDENTITY_NAME
    env["GIT_AUTHOR_EMAIL"] = IDENTITY_EMAIL
    env["GIT_COMMITTER_NAME"] = IDENTITY_NAME
    env["GIT_COMMITTER_EMAIL"] = IDENTITY_EMAIL
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["LC_ALL"] = "C"
    return env


def git_env(ctx):
    env = base_env()
    env["GIT_DIR"] = ctx.state
    env["GIT_WORK_TREE"] = ctx.game
    return env


def git(ctx, args, check=True):
    """Run git against the state db with the game as work tree (never cd into the game)."""
    cmd = ["git"] + GIT_CONFIG + list(args)
    try:
        proc = subprocess.run(cmd, cwd=R.REPO_ROOT, env=git_env(ctx), text=True,
                              stdin=subprocess.DEVNULL, capture_output=True,
                              encoding="utf-8", errors="surrogateescape")
    except OSError as exc:
        raise GitError("cannot run git: %s" % exc)
    if check and proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip().splitlines()
        raise GitError("git %s failed (exit %d): %s"
                       % (args[0] if args else "?", proc.returncode,
                          detail[-1] if detail else "no output"))
    return proc


def initialised(ctx):
    if not os.path.isdir(ctx.state):
        return False
    if not os.path.isfile(os.path.join(ctx.state, "HEAD")):
        return False
    proc = git(ctx, ["rev-parse", "--verify", "--quiet", "HEAD"], check=False)
    return proc.returncode == 0


def require_initialised(ctx):
    if not initialised(ctx):
        raise NotInitialised(
            "macwall state not initialised: %s (run `python3 tools/macwall_state.py init`)"
            % ctx.state)


def write_exclude(ctx):
    """Write `<state>/info/exclude` from the policy (plus the always-excluded patterns)."""
    info = os.path.join(ctx.state, "info")
    os.makedirs(info, exist_ok=True)
    lines = ["# macwall state exclusions, generated from data/game_state.json; do not edit"]
    lines += list(ctx.policy["exclude"]) + list(ALWAYS_EXCLUDE)
    text = "\n".join(lines) + "\n"
    target = os.path.join(info, "exclude")
    try:
        with open(target, encoding="utf-8") as fh:
            if fh.read() == text:
                return
    except OSError:
        pass
    tmp = target + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(text)
    os.replace(tmp, target)


class StateLock:
    """Exclusive non-blocking flock on <state>/macwall-state.lock (released on process exit)."""

    def __init__(self, state):
        self.path = os.path.join(getattr(state, "state", state), "macwall-state.lock")
        self.fh = None

    def __enter__(self):
        os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
        self.fh = open(self.path, "a+", encoding="utf-8")
        try:
            fcntl.flock(self.fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            self.fh.close()
            self.fh = None
            raise StateError("another macwall_state command holds the lock (%s)" % self.path)
        self.fh.seek(0)
        self.fh.truncate()
        self.fh.write("%d\n" % os.getpid())
        self.fh.flush()
        return self

    def __exit__(self, exc_type, exc, tb):
        if self.fh is not None:
            try:
                fcntl.flock(self.fh.fileno(), fcntl.LOCK_UN)
            finally:
                self.fh.close()
                self.fh = None
        return False


def parse_name_status(output):
    """Parse `git diff --name-status -z --no-renames` output into [(path, A|M|D|T)]."""
    parts = output.split("\0")
    entries = []
    i = 0
    while i + 1 < len(parts):
        status = parts[i].strip()
        path = parts[i + 1]
        i += 2
        if not status or not path:
            continue
        entries.append((path, status[0]))
    return entries


def worktree_changes(ctx):
    """[(path, A|M|D)] of the work tree against HEAD, untracked files included."""
    out = git(ctx, ["status", "--porcelain=v1", "-z", "-uall", "--no-renames"]).stdout
    entries = []
    for rec in out.split("\0"):
        if not rec:
            continue
        xy = rec[:2]
        path = rec[3:]
        if xy == "??":
            change = "A"
        elif "D" in xy:
            change = "D"
        elif "A" in xy or "C" in xy:
            change = "A"
        else:
            change = "M"
        entries.append((path, change))
    entries.sort()
    return entries


def classify(ctx, entries):
    """[(path, change, expected|unexpected)] plus {"expected": n, "unexpected": n}."""
    classified = []
    counts = {"expected": 0, "unexpected": 0}
    for path, change in entries:
        cls = "expected" if ctx.expected.match(path) else "unexpected"
        counts[cls] += 1
        classified.append((path, change, cls))
    return classified, counts


def root_unexpected(ctx):
    expected = set(ctx.root_expected)
    found = []
    try:
        names = sorted(os.listdir(ctx.game))
    except OSError:
        return found
    for name in names:
        if name in expected:
            continue
        if ctx.exclude.match(name) or ctx.exclude.matches_dir(name):
            continue
        found.append(name)
    return found


def resolve_rev(ctx, rev):
    proc = git(ctx, ["rev-parse", "--verify", "--quiet", "%s^{commit}" % rev], check=False)
    if proc.returncode != 0:
        raise StateError("unknown revision: %s" % rev)
    return proc.stdout.strip()


def ls_tree(ctx, rev):
    out = git(ctx, ["ls-tree", "-r", "-z", "--name-only", rev]).stdout
    return [p for p in out.split("\0") if p]


def snapshot_locked(ctx, message, tag=None):
    """add -A + commit if anything changed. Caller holds the lock. Returns (hash|None, files)."""
    git(ctx, ["add", "-A", "--", ":/"])
    if git(ctx, ["diff", "--cached", "--quiet"], check=False).returncode == 0:
        return None, []
    files = parse_name_status(
        git(ctx, ["diff", "--cached", "--name-status", "-z", "--no-renames"]).stdout)
    git(ctx, ["commit", "-q", "-m", message])
    if tag:
        git(ctx, ["tag", "-f", tag, "HEAD"])
    return git(ctx, ["rev-parse", "--short", "HEAD"]).stdout.strip(), files


def walk_files(ctx):
    """Every file/symlink in the game folder inside tracked scope (excluded dirs pruned)."""
    found = []

    def walk(abs_dir, rel_dir):
        try:
            entries = sorted(os.scandir(abs_dir), key=lambda e: e.name)
        except OSError:
            return
        for entry in entries:
            rel = (rel_dir + "/" + entry.name) if rel_dir else entry.name
            try:
                if entry.is_symlink():
                    if not (ctx.exclude.match(rel) or ctx.exclude.matches_dir(rel)):
                        found.append(rel)
                    continue
                if entry.is_dir(follow_symlinks=False):
                    if ctx.exclude.matches_dir(rel):
                        continue
                    walk(entry.path, rel)
                else:
                    if not ctx.exclude.match(rel):
                        found.append(rel)
            except OSError:
                continue

    walk(ctx.game, "")
    return found


# ----------------------------------------------------------------------------- commands


def cmd_init(state, game, message=None):
    ctx = Context(state, game)
    if os.path.exists(state) and not os.path.isdir(state):
        raise StateError("state dir path is not a directory: %s" % state)
    os.makedirs(state, exist_ok=True)
    started = time.monotonic()
    with StateLock(state):
        if initialised(ctx):
            raise Refusal("already initialised: %s" % state)
        proc = subprocess.run(
            ["git"] + GIT_CONFIG + ["-c", "init.defaultBranch=main", "init", "--bare", "--quiet", state],
            cwd=R.REPO_ROOT, env=base_env(), text=True, stdin=subprocess.DEVNULL,
            capture_output=True, encoding="utf-8", errors="surrogateescape")
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or "").strip()
            raise GitError("git init failed (exit %d): %s" % (proc.returncode, detail))
        write_exclude(ctx)
        git(ctx, ["add", "-A", "--", ":/"])
        baseline_msg = message or "baseline"
        git(ctx, ["commit", "-q", "--allow-empty", "-m", baseline_msg])
        git(ctx, ["tag", "-f", "baseline", "HEAD"])
        head = git(ctx, ["rev-parse", "--short", "HEAD"]).stdout.strip()
        files = parse_name_status(
            git(ctx, ["diff-tree", "--root", "--no-commit-id", "--name-status", "-r", "-z",
                      "--no-renames", "HEAD"]).stdout)
    elapsed = time.monotonic() - started
    size = dir_size(state)
    print("initialised %s" % state)
    print("  game: %s" % game)
    print("  baseline: %s %r (%d file(s))" % (head, baseline_msg, len(files)))
    print("  tag: baseline")
    print("  elapsed: %.1f s · size: %s (%d bytes)" % (elapsed, human_size(size), size))
    return EXIT_OK


def cmd_snapshot(ctx, message, tag=None, quiet=False, allow_running=False):
    require_initialised(ctx)
    if not os.path.isdir(ctx.game):
        raise UsageError("game directory not found: %s" % ctx.game)
    if game_running() and not allow_running:
        print("warning: the game is running — state may be mid-write; snapshot taken anyway",
              file=sys.stderr)
    with StateLock(ctx):
        write_exclude(ctx)
        short, files = snapshot_locked(ctx, message, tag)
        if short is None:
            head = git(ctx, ["rev-parse", "--short", "HEAD"]).stdout.strip()
            if quiet:
                print(head)
            else:
                print("snapshot: no changes (HEAD %s)" % head)
            return EXIT_OK
    classified, counts = classify(ctx, files)
    if quiet:
        print(short)
        return EXIT_OK
    print("snapshot: %s" % short)
    print("  changed: %d file(s) (expected %d, unexpected %d)"
          % (len(files), counts["expected"], counts["unexpected"]))
    for path, change, cls in classified[:50]:
        print("  %s %s  [%s]" % (change, path, cls))
    if len(classified) > 50:
        print("  ... %d more" % (len(classified) - 50))
    if tag:
        print("  tag: %s" % tag)
    return EXIT_OK


def build_status(ctx):
    payload = {
        "schema": SCHEMA,
        "initialized": False,
        "state_dir": ctx.state,
        "game": ctx.game,
        "head": None,
        "head_message": None,
        "head_time": None,
        "commits": 0,
        "clean": True,
        "game_running": game_running(),
        "changes": {"expected": 0, "unexpected": 0, "files": [],
                    "root_unexpected": root_unexpected(ctx)},
    }
    if not initialised(ctx):
        return payload
    head = git(ctx, ["rev-parse", "HEAD"]).stdout.strip()
    meta = git(ctx, ["show", "-s", "--format=%s%x1f%ct", "HEAD"]).stdout
    subject, _sep, ctime = meta.rstrip("\n").partition("\x1f")
    commits = int(git(ctx, ["rev-list", "--count", "HEAD"]).stdout.strip() or 0)
    entries = worktree_changes(ctx)
    classified, counts = classify(ctx, entries)
    files = [{"path": path, "change": change, "class": cls}
             for path, change, cls in classified[:STATUS_FILES_CAP]]
    payload.update({
        "initialized": True,
        "head": head,
        "head_message": subject,
        "head_time": int(ctime) if ctime.strip().lstrip("-").isdigit() else None,
        "commits": commits,
        "clean": not entries,
        "changes": {
            "expected": counts["expected"],
            "unexpected": counts["unexpected"],
            "files": files,
            "root_unexpected": payload["changes"]["root_unexpected"],
        },
    })
    return payload


def render_status(payload):
    lines = ["macwall state: %s" % payload["state_dir"],
             "game: %s%s" % (payload["game"], "  (running)" if payload["game_running"] else "")]
    if not payload["initialized"]:
        lines.append("state: not initialised (run: python3 tools/macwall_state.py init)")
    else:
        lines.append('head: %s "%s" (%s, %d commit(s))'
                     % (payload["head"][:7], payload["head_message"],
                        fmt_time(payload["head_time"]), payload["commits"]))
        changes = payload["changes"]
        total = changes["expected"] + changes["unexpected"]
        if payload["clean"] and not total:
            lines.append("status: clean (worktree matches HEAD)")
        else:
            lines.append("changes: %d (expected %d, unexpected %d)"
                         % (total, changes["expected"], changes["unexpected"]))
            for item in changes["files"]:
                lines.append("  %s %s  [%s]" % (item["change"], item["path"], item["class"]))
            if total > len(changes["files"]):
                lines.append("  ... %d more" % (total - len(changes["files"])))
    if changes_root := payload["changes"]["root_unexpected"]:
        lines.append("unexpected root entries: %d" % len(changes_root))
        lines += ["  %s" % name for name in changes_root]
    return lines


def write_status_cache(payload, repo_root=None):
    cache_dir = os.path.join(repo_root or R.REPO_ROOT, "out", "state")
    os.makedirs(cache_dir, exist_ok=True)
    target = os.path.join(cache_dir, "status.json")
    fd, tmp = tempfile.mkstemp(prefix=".status-", suffix=".json", dir=cache_dir)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, target)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise
    return target


def cmd_status(ctx, as_json=False, write_cache=False, repo_root=None):
    if os.path.isdir(ctx.state):
        write_exclude(ctx)
    payload = build_status(ctx)
    if write_cache:
        write_status_cache(payload, repo_root)
    if as_json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print("\n".join(render_status(payload)))
    return EXIT_OK


def tag_map(ctx):
    out = git(ctx, ["for-each-ref", "--format=%(objectname)\x1f%(refname:short)",
                    "refs/tags"]).stdout
    mapping = {}
    for line in out.splitlines():
        if "\x1f" not in line:
            continue
        obj, name = line.split("\x1f", 1)
        mapping.setdefault(obj, []).append(name)
    return mapping


def cmd_log(ctx, limit=20, as_json=False):
    require_initialised(ctx)
    tags = tag_map(ctx)
    out = git(ctx, ["log", "-n", str(limit), "--format=%H%x1f%h%x1f%ct%x1f%s"]).stdout
    commits = []
    for line in out.splitlines():
        if not line.strip():
            continue
        parts = line.split("\x1f")
        if len(parts) < 4:
            continue
        full, short, ctime, subject = parts[0], parts[1], parts[2], "\x1f".join(parts[3:])
        commits.append({
            "hash": full,
            "short": short,
            "time": int(ctime) if ctime.lstrip("-").isdigit() else 0,
            "message": subject,
            "tags": sorted(tags.get(full, [])),
        })
    if as_json:
        print(json.dumps({"schema": SCHEMA, "commits": commits}, ensure_ascii=False, indent=2))
        return EXIT_OK
    if not commits:
        print("(no commits)")
        return EXIT_OK
    for item in commits:
        suffix = (" [%s]" % ", ".join(item["tags"])) if item["tags"] else ""
        print("%s %s %s%s" % (item["short"], fmt_time(item["time"]), item["message"], suffix))
    return EXIT_OK


def cmd_show(ctx, rev):
    require_initialised(ctx)
    full = resolve_rev(ctx, rev)
    meta = git(ctx, ["show", "-s", "--format=%ct%x1f%an <%ae>%x1f%s", full]).stdout
    ctime, author, subject = (meta.rstrip("\n").split("\x1f") + ["", "", ""])[:3]
    files = parse_name_status(
        git(ctx, ["diff-tree", "--root", "--no-commit-id", "--name-status", "-r", "-z",
                  "--no-renames", full]).stdout)
    classified, counts = classify(ctx, files)
    stat = git(ctx, ["diff-tree", "--root", "--no-commit-id", "-r", "--no-renames",
                     "--stat", full]).stdout.rstrip("\n")
    labels = [name for name in tag_map(ctx).get(full, [])]
    print("commit %s" % full)
    print("author: %s" % author)
    print("date:   %s" % fmt_time(ctime))
    if labels:
        print("tags:   %s" % ", ".join(sorted(labels)))
    print("")
    print("    %s" % subject)
    print("")
    if stat:
        print(stat)
        print("")
    print("classified: %d file(s) (expected %d, unexpected %d)"
          % (len(files), counts["expected"], counts["unexpected"]))
    for path, change, cls in classified[:100]:
        print("  %s %s  [%s]" % (change, path, cls))
    if len(classified) > 100:
        print("  ... %d more" % (len(classified) - 100))
    return EXIT_OK


def cmd_diff(ctx, revs, paths, stat=False):
    require_initialised(ctx)
    if len(revs) > 2:
        raise UsageError("diff takes at most two revisions; put paths after `--`")
    base = resolve_rev(ctx, revs[0]) if revs else resolve_rev(ctx, "HEAD")
    args = ["diff", "--no-color"]
    if stat:
        args.append("--stat")
    args.append(base)
    if len(revs) == 2:
        args.append(resolve_rev(ctx, revs[1]))
    if paths:
        clean = [validate_rel_path(p) for p in paths]
        args.append("--")
        args += [":(literal)%s" % p for p in clean]
    proc = git(ctx, args, check=False)
    if proc.returncode not in (0, 1):
        detail = (proc.stderr or proc.stdout or "").strip()
        raise GitError("git diff failed (exit %d): %s" % (proc.returncode, detail))
    sys.stdout.write(proc.stdout)
    return EXIT_OK


def cmd_tags(ctx):
    require_initialised(ctx)
    out = git(ctx, ["for-each-ref", "--format=%(refname:short)\x1f%(objectname:short)"
                    "\x1f%(creatordate:unix)\x1f%(subject)", "refs/tags"]).stdout
    rows = []
    for line in out.splitlines():
        if not line.strip():
            continue
        parts = line.split("\x1f")
        if len(parts) < 4:
            continue
        rows.append(parts[:4])
    if not rows:
        print("(no tags)")
        return EXIT_OK
    for name, short, ctime, subject in rows:
        stamp = fmt_time(int(ctime)) if ctime.lstrip("-").isdigit() else "-"
        print("%-12s %s %s %s" % (name, short, stamp, subject))
    return EXIT_OK


def prune_empty_dirs(game, start_dir):
    game_abs = os.path.abspath(game)
    cur = os.path.abspath(start_dir)
    while cur != game_abs and cur.startswith(game_abs + os.sep):
        try:
            if os.listdir(cur):
                break
            os.rmdir(cur)
        except OSError:
            break
        cur = os.path.dirname(cur)


def _clear_blocking_dir(target, rel):
    if os.path.islink(target):
        os.remove(target)
        return
    if os.listdir(target):
        raise StateError("cannot write %s: a non-empty directory is in the way" % rel)
    os.rmdir(target)


def _chunks(items, size):
    for start in range(0, len(items), size):
        yield items[start:start + size]


def restore_plan(ctx, rev, selected_paths):
    """Return (desired, writes, deletes, unchanged_count) for restoring rev."""
    def selected(path):
        if not selected_paths:
            return True
        return any(path == p or path.startswith(p + "/") for p in selected_paths)

    def keep(path):
        return (selected(path) and not ctx.exclude.match(path)
                and not ctx.exclude.matches_dir(path))

    desired = [p for p in ls_tree(ctx, rev) if keep(p)]
    desired_set = set(desired)
    present = [p for p in walk_files(ctx) if keep(p)]
    present_set = set(present)
    to_delete = sorted(present_set - desired_set)
    writes = {}
    diff_args = ["diff", "--name-status", "-z", "--no-renames", rev]
    if selected_paths:
        diff_args.append("--")
        diff_args += [":(literal)%s" % p for p in selected_paths]
    for path, status in parse_name_status(git(ctx, diff_args, check=False).stdout):
        if status in ("M", "T") and path in desired_set:
            writes[path] = "M"
    for path in desired:
        if path not in present_set:
            writes[path] = "A"
    to_write = sorted(writes.items())
    unchanged = len(desired) - len(to_write)
    return desired, to_write, to_delete, unchanged


def cmd_restore(ctx, rev_arg, paths=None, dry_run=False, yes=False, allow_running=False):
    require_initialised(ctx)
    full = resolve_rev(ctx, rev_arg)
    if game_running() and not allow_running:
        raise Refusal("the game is running (Cyberpunk2077 is up); close it or pass --allow-running")
    selected_paths = []
    for raw in paths or []:
        rel = validate_rel_path(raw)
        if ctx.exclude.match(rel) or ctx.exclude.matches_dir(rel):
            raise UsageError("refusing --path inside the exclude set: %s" % rel)
        if rel not in selected_paths:
            selected_paths.append(rel)

    desired, to_write, to_delete, unchanged = restore_plan(ctx, full, selected_paths)
    print("restore plan: %s (%s) -> %s" % (rev_arg, full[:7], ctx.game))
    if selected_paths:
        print("  selected paths: %s" % ", ".join(selected_paths))
    print("  write: %d file(s)" % len(to_write))
    for path, change in to_write[:100]:
        print("    %s %s" % (change, path))
    if len(to_write) > 100:
        print("    ... %d more" % (len(to_write) - 100))
    print("  delete: %d file(s)" % len(to_delete))
    for path in to_delete[:100]:
        print("    D %s" % path)
    if len(to_delete) > 100:
        print("    ... %d more" % (len(to_delete) - 100))
    print("  unchanged: %d file(s) in scope" % max(unchanged, 0))

    if dry_run:
        print("dry-run: nothing written, no snapshot, no commit")
        return EXIT_OK
    if not to_write and not to_delete:
        print("restore: already matches %s — nothing to do" % full[:7])
        return EXIT_OK
    if not yes:
        if not sys.stdin.isatty():
            raise Refusal("refusing to restore without --yes in a non-interactive shell")
        sys.stdout.write("apply this restore? [y/N] ")
        sys.stdout.flush()
        answer = (sys.stdin.readline() or "").strip().lower()
        if answer not in ("y", "yes"):
            print("aborted: nothing changed")
            return EXIT_PROBLEM

    with StateLock(ctx):
        write_exclude(ctx)
        pre_hash, _pre_files = snapshot_locked(ctx, "pre-restore %s" % rev_arg)
        for path, _change in to_write:
            target = os.path.join(ctx.game, path)
            if os.path.isdir(target) and not os.path.islink(target):
                _clear_blocking_dir(target, path)
        for chunk in _chunks([p for p, _ in to_write], 100):
            git(ctx, ["checkout", full, "--"] + [":(literal)%s" % p for p in chunk])
        for path in to_delete:
            target = os.path.join(ctx.game, path)
            if os.path.islink(target) or os.path.isfile(target):
                os.remove(target)
            prune_empty_dirs(ctx.game, os.path.dirname(target))
        git(ctx, ["add", "-A", "--", ":/"])
        post_hash = None
        if git(ctx, ["diff", "--cached", "--quiet"], check=False).returncode != 0:
            git(ctx, ["commit", "-q", "-m", "restore %s" % rev_arg])
            post_hash = git(ctx, ["rev-parse", "--short", "HEAD"]).stdout.strip()
        head = git(ctx, ["rev-parse", "--short", "HEAD"]).stdout.strip()

    print("restored %s" % full[:7])
    print("  written: %d · deleted: %d · unchanged: %d"
          % (len(to_write), len(to_delete), max(unchanged, 0)))
    print("  safety snapshot: %s"
          % (pre_hash if pre_hash else "none needed (worktree already matched HEAD)"))
    if post_hash:
        print("  commit: %s (restore %s)" % (post_hash, rev_arg))
    else:
        print("  commit: none (HEAD %s)" % head)
    return EXIT_OK


def cmd_gc(ctx):
    require_initialised(ctx)
    with StateLock(ctx):
        write_exclude(ctx)
        before = dir_size(ctx.state)
        started = time.monotonic()
        git(ctx, ["gc", "--quiet"])
        elapsed = time.monotonic() - started
        after = dir_size(ctx.state)
    print("gc: %s -> %s (%.1f s)" % (human_size(before), human_size(after), elapsed))
    return EXIT_OK


# ----------------------------------------------------------------------------- cli


def build_parser():
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--game", default=argparse.SUPPRESS,
                        help="game root (default: Epic install)")
    common.add_argument("--state-dir", default=argparse.SUPPRESS,
                        help="state database dir (default: <repo>/.git/macwall-state.git)")
    ap = argparse.ArgumentParser(
        prog="macwall_state.py",
        description="Git-style history of the game folder's mod-relevant state.")
    ap.add_argument("--game", default=None, help="game root (default: Epic install)")
    ap.add_argument("--state-dir", default=None,
                    help="state database dir (default: <repo>/.git/macwall-state.git)")
    sub = ap.add_subparsers(dest="cmd")

    p = sub.add_parser("init", parents=[common], help="create the state db and baseline commit")
    p.add_argument("-m", "--message", default=None, help="baseline commit message (default: baseline)")

    p = sub.add_parser("snapshot", parents=[common], help="commit the current game state")
    p.add_argument("-m", "--message", required=True, help="commit message")
    p.add_argument("--tag", default=None, help="also tag the new commit")
    p.add_argument("--quiet", action="store_true", help="print only the resulting short hash")
    p.add_argument("--allow-running", action="store_true",
                   help="do not warn that the game is running")

    p = sub.add_parser("status", parents=[common], help="worktree vs HEAD, classified")
    p.add_argument("--json", action="store_true", help="print the macwall.state.v1 JSON")
    p.add_argument("--write-cache", action="store_true",
                   help="also write out/state/status.json atomically")

    p = sub.add_parser("log", parents=[common], help="commit history")
    p.add_argument("-n", type=int, default=20, help="max commits (default 20)")
    p.add_argument("--json", action="store_true", help="print JSON")

    p = sub.add_parser("show", parents=[common], help="one commit: stat + classification")
    p.add_argument("rev", help="revision (hash, tag, HEAD~1 ...)")

    p = sub.add_parser("diff", parents=[common], help="diff two revisions, or HEAD vs worktree")
    p.add_argument("--stat", action="store_true", help="stat only")
    p.add_argument("revs", nargs="*", help="A [B]; paths go after `--`")

    sub.add_parser("tags", parents=[common], help="list tags")

    p = sub.add_parser("restore", parents=[common], help="restore files from a revision")
    p.add_argument("rev", help="revision to restore from")
    p.add_argument("--path", action="append", default=None, metavar="P",
                   help="limit to this game-relative path (repeatable)")
    p.add_argument("--dry-run", action="store_true", help="print the plan, change nothing")
    p.add_argument("--yes", action="store_true", help="apply without asking")
    p.add_argument("--allow-running", action="store_true", help="restore even while the game runs")

    sub.add_parser("gc", parents=[common], help="git gc of the state db (manual only)")
    sub.add_parser("verify", parents=[common],
                   help="vanilla manifest check (placeholder, phase 3)")
    return ap


def main(argv=None):
    raw = list(sys.argv[1:] if argv is None else argv)
    path_tail = []
    if "--" in raw:
        idx = raw.index("--")
        raw, path_tail = raw[:idx], raw[idx + 1:]
    parser = build_parser()
    args = parser.parse_args(raw)
    if not args.cmd:
        parser.print_usage(sys.stderr)
        return EXIT_USAGE
    if path_tail and args.cmd != "diff":
        print("error: unexpected arguments after `--`", file=sys.stderr)
        return EXIT_USAGE
    state = resolve_state_dir(args.state_dir)
    game = resolve_game(args.game)
    try:
        if args.cmd == "verify":
            print("vanilla manifest check not implemented yet (phase 3)")
            return EXIT_OK
        if args.cmd == "init":
            if not os.path.isdir(game):
                raise UsageError("game directory not found: %s" % game)
            return cmd_init(state, game, args.message)
        ctx = Context(state, game)
        if args.cmd == "status":
            return cmd_status(ctx, args.json, args.write_cache)
        if args.cmd == "snapshot":
            if not os.path.isdir(game):
                raise UsageError("game directory not found: %s" % game)
            return cmd_snapshot(ctx, args.message, args.tag, args.quiet, args.allow_running)
        if args.cmd == "log":
            return cmd_log(ctx, args.n, args.json)
        if args.cmd == "show":
            return cmd_show(ctx, args.rev)
        if args.cmd == "diff":
            return cmd_diff(ctx, args.revs, path_tail, args.stat)
        if args.cmd == "tags":
            return cmd_tags(ctx)
        if args.cmd == "restore":
            return cmd_restore(ctx, args.rev, args.path, args.dry_run, args.yes,
                               args.allow_running)
        if args.cmd == "gc":
            return cmd_gc(ctx)
    except UsageError as exc:
        print("error: %s" % exc, file=sys.stderr)
        return EXIT_USAGE
    except NotInitialised as exc:
        print(str(exc), file=sys.stderr)
        return EXIT_NOT_INIT
    except Refusal as exc:
        print("refused: %s" % exc, file=sys.stderr)
        return EXIT_PROBLEM
    except GitError as exc:
        print("error: %s" % exc, file=sys.stderr)
        return EXIT_PROBLEM
    except StateError as exc:
        print("error: %s" % exc, file=sys.stderr)
        return EXIT_PROBLEM
    except OSError as exc:
        print("error: %s" % exc, file=sys.stderr)
        return EXIT_PROBLEM
    parser.print_usage(sys.stderr)
    return EXIT_USAGE


if __name__ == "__main__":
    raise SystemExit(main())
