#!/usr/bin/env python3
"""Temp-dir checks for tools/macwall_state.py.

    python3 -I tools/test_macwall_state.py

Every check runs against a throwaway fake game tree and a throwaway state database under
a temp dir. The real game folder is never touched, the real state dir is never created and
the user's global git config is never read (the test writes its own throwaway global config
with hostile hooks and identity so the overrides can be proven).
"""
from __future__ import annotations

import fcntl
import json
import os
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import macwall_state as S  # noqa: E402

TOOL = os.path.join(HERE, "macwall_state.py")
REPO = os.path.dirname(HERE)
SCHEMA_KEYS = {"schema", "initialized", "state_dir", "game", "head", "head_message",
               "head_time", "commits", "clean", "game_running", "changes"}
CHANGE_KEYS = {"expected", "unexpected", "files", "root_unexpected"}

checks = 0


def check(cond, msg):
    global checks
    if not cond:
        raise AssertionError(msg)
    checks += 1


def write(path, data, mode=None):
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(data, bytes):
        p.write_bytes(data)
    else:
        p.write_text(data, encoding="utf-8")
    if mode is not None:
        os.chmod(p, mode)
    return p


def make_env(home, gitconfig, state_dir, game=None, **extra):
    """Clean env for the tool: temp HOME, throwaway global gitconfig, explicit state dir."""
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin:/usr/sbin:/sbin"),
        "HOME": str(home),
        "GIT_CONFIG_GLOBAL": str(gitconfig),
        "GIT_CONFIG_NOSYSTEM": "1",
        "MACWALL_STATE_DIR": str(state_dir),
        "MACWALL_STATE_GAME_RUNNING": "0",
        "LC_ALL": "en_US.UTF-8",
        "LANG": "en_US.UTF-8",
    }
    if game is not None:
        env["GAME"] = str(game)
    env.update({k: str(v) for k, v in extra.items()})
    return env


def run_tool(args, env, stdin=None):
    return subprocess.run([sys.executable, "-I", TOOL] + list(args), env=env,
                          stdin=stdin if stdin is not None else subprocess.DEVNULL,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)


def inspect_git(state, args, home):
    """Read-only git against the state db, isolated from any real user config."""
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(home),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_DIR": str(state),
        "LC_ALL": "C",
    }
    return subprocess.run(["git"] + list(args), env=env, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, text=True)


def status_json(env):
    proc = run_tool(["status", "--json"], env)
    check(proc.returncode == 0, "status --json exit %d: %s" % (proc.returncode, proc.stderr))
    payload = json.loads(proc.stdout)
    check(set(payload) == SCHEMA_KEYS, "status schema keys changed: %r" % sorted(payload))
    check(set(payload["changes"]) == CHANGE_KEYS,
          "changes keys changed: %r" % sorted(payload["changes"]))
    check(payload["schema"] == "macwall.state.v1", "schema string wrong")
    return payload


def build_fake_game(game):
    game = Path(game)
    write(game / "Cyberpunk2077.app/Contents/Info.plist", "bundle\n")
    write(game / "archive/Mac/content/vanilla.bin", b"VANILLA" * 100)
    write(game / "archive/Mac/ep1/ep1.bin", b"EP1" * 100)
    write(game / "archive/Mac/mod/ModA.archive", b"ARCHIVE")
    write(game / "engine/config/platform/mac/input_loader.ini", "ini v1\n")
    write(game / "r6/cache/inputContexts.xml", "<ctx v1/>\n")
    write(game / "r6/cache/final.redscripts.ts", "16\n")
    write(game / "r6/cache/modded/final.redscripts", b"BLOB1")
    write(game / "r6/logs/redscript_rCURRENT.log", "log\n")
    write(game / "r6/scripts/ModA/core.reds", "module Core\n")
    write(game / "r6/scripts/ModA/helper with space.reds", "module Space\n")
    write(game / "r6/scripts/ModA/\u00fc\u00f1\u00ef\u00e7\u00f8d\u00e9.reds", "module Uni\n")
    write(game / "r6/scripts/ModA/tool.sh", "#!/bin/sh\necho hi\n", mode=0o755)
    (game / "r6/scripts/links").mkdir(parents=True, exist_ok=True)
    os.symlink("../ModA/core.reds", game / "r6/scripts/links/link.reds")
    write(game / "r6/CrashReport_test.txt", "crash\n")
    write(game / "r6/.DS_Store", b"ds")
    write(game / "red4ext/logs/red4ext.log", "log\n")
    write(game / "red4ext/plugins/Codeware/Persistent/ScriptableServiceContainer.dat", b"DAT")
    write(game / "red4ext/plugins/cyber_engine_tweaks/persistent.json", "{}\n")
    write(game / "red4ext/plugins/cyber_engine_tweaks/mods/CustomQuickslots/settings_2.0.json",
          '{"a": 1}\n')
    write(game / "red4ext/plugins/cyber_engine_tweaks/mods/UnifiedModSettings/db.sqlite3",
          b"SQLITE")
    write(game / "red4ext/plugins/macwall_perf/live.json", "{}")
    write(game / "red4ext/plugins/macwall_perf/live-123.jsonl", "{}\n")
    write(game / "red4ext/plugins/macwall_perf/profiles/p1.json", "{}")
    write(game / "red4ext/plugins/mod_settings/user.ini", "[x]\n")
    write(game / "launch_epic_modded.sh", "#!/bin/sh\n", mode=0o755)
    write(game / "launch_epic_test.sh", "#!/bin/sh\n", mode=0o755)
    write(game / ".DS_Store", b"root ds")
    # Root strays: tracked on purpose, reported as unexpected root entries.
    write(game / "stray_agent_notes.md", "notes\n")
    write(game / "helper_script.sh", "#!/bin/sh\n", mode=0o755)
    return game


def write_hostile_global_config(home, hookdir):
    hookmarker = Path(home) / "HOOK_RAN"
    for name in ("pre-commit", "commit-msg", "post-commit", "post-checkout",
                 "post-merge", "reference-transaction", "pre-push"):
        write(Path(hookdir) / name,
              "#!/bin/sh\necho %s >> '%s'\nexit 1\n" % (name, hookmarker), mode=0o755)
    cfg = Path(home) / "hostile.gitconfig"
    cfg.write_text(
        "[user]\n"
        "\tname = Real Person\n"
        "\temail = real.person@example.com\n"
        "[core]\n"
        "\thooksPath = %s\n"
        "\tautocrlf = true\n"
        "\tquotepath = true\n"
        "[commit]\n"
        "\tgpgsign = true\n"
        "[init]\n"
        "\tdefaultBranch = master\n" % hookdir, encoding="utf-8")
    return cfg, hookmarker


def test_matcher_and_policy():
    policy = S.load_policy()
    for key in ("about", "exclude", "expected", "root_expected"):
        check(key in policy, "policy missing key %r" % key)
    check("phase 3" in policy["about"], "policy about has no phase-3 TODO note")
    exc = S.Matcher(policy["exclude"] + list(S.ALWAYS_EXCLUDE))
    exp = S.Matcher(policy["expected"])

    # ** crosses directories, * does not
    logs = S.Matcher(["**/*.log"])
    check(logs.match("a.log"), "**/*.log must match a root-level log")
    check(logs.match("r6/logs/x.log"), "**/*.log must match a nested log")
    check(logs.match("red4ext/plugins/TweakXL/TweakXL-2026.log"), "**/*.log deep")
    check(not logs.match("a.log.txt"), "**/*.log must not match a.log.txt")
    star = S.Matcher(["r6/*.reds"])
    check(star.match("r6/a.reds"), "single * must match inside a segment")
    check(not star.match("r6/a/b.reds"), "single * must not cross '/'")
    q = S.Matcher(["a?c.txt"])
    check(q.match("abc.txt") and not q.match("a/c.txt"), "? must match one non-slash char")

    check(exc.match("archive/Mac/content/vanilla.bin"), "excluded vanilla archive missed")
    check(exc.matches_dir("archive/Mac/content"), "excluded vanilla dir missed")
    check(not exc.match("archive/Mac/contentish/x"), "dir prefix over-matched")
    check(exc.match("red4ext/plugins/cyber_engine_tweaks/mods/UnifiedModSettings/db.sqlite3"),
          "**/db.sqlite3 missed")
    check(exc.match("r6/CrashReport_test.txt") and exc.match("CrashReport.log"),
          "**/CrashReport* missed")
    check(exc.match(".DS_Store") and exc.match("r6/.DS_Store"), "**/.DS_Store missed")
    check(exc.match("r6/scripts/._core.reds"), "**/._* missed")
    check(exc.match("red4ext/plugins/macwall_perf/live-999.jsonl"), "live-*.jsonl missed")
    check(exc.match("red4ext/plugins/macwall_perf/profiles/p1.json"), "profiles dir missed")
    check(not exc.match("r6/scripts/ModA/core.reds"), "a mod script must not be excluded")
    check(not exc.match("stray_agent_notes.md"), "root strays must stay tracked")
    check(not exc.match(".gitignore"), ".gitignore is not excluded")

    mods_json = S.Matcher(["red4ext/plugins/cyber_engine_tweaks/mods/**/*.json"])
    check(mods_json.match("red4ext/plugins/cyber_engine_tweaks/mods/A.json"), "**/ zero-dir miss")
    check(mods_json.match("red4ext/plugins/cyber_engine_tweaks/mods/A/settings.json"),
          "**/ nested miss")
    check(exp.match("r6/cache/modded/final.redscripts"), "expected r6/cache/modded missed")
    check(exp.match("red4ext/plugins/cyber_engine_tweaks/mods/X/settings.lua"),
          "expected settings*.lua missed")
    check(exp.match("red4ext/plugins/Codeware/Persistent/ScriptableServiceContainer.dat"),
          "expected Codeware persistent missed")
    check(not exp.match("r6/scripts/ModA/core.reds"), "a mod script must classify unexpected")
    check(not exp.match("stray_agent_notes.md"), "a root stray must classify unexpected")

    # argparse: --game/--state-dir work both before and after the subcommand
    parser = S.build_parser()
    before = parser.parse_args(["--state-dir", "/A", "--game", "/G", "status"])
    check(before.state_dir == "/A" and before.game == "/G",
          "options before the subcommand were dropped: %r %r" % (before.state_dir, before.game))
    after = parser.parse_args(["status", "--state-dir", "/B", "--game", "/H"])
    check(after.state_dir == "/B" and after.game == "/H",
          "options after the subcommand were dropped: %r %r" % (after.state_dir, after.game))

    # state-dir resolution rules
    with tempfile.TemporaryDirectory(prefix="macwall-state-paths-") as td:
        repo_with_git = Path(td) / "repo1"
        (repo_with_git / ".git").mkdir(parents=True)
        check(S.repo_default_state_dir(str(repo_with_git)) ==
              str(repo_with_git / ".git" / "macwall-state.git"),
              "default state dir with .git dir wrong")
        repo_plain = Path(td) / "repo2"
        repo_plain.mkdir()
        check(S.repo_default_state_dir(str(repo_plain)) ==
              str(repo_plain / "out" / "state" / "state.git"),
              "default state dir without .git wrong")
        check(S.resolve_state_dir(None, {"MACWALL_STATE_DIR": "/x/y"}) == "/x/y",
              "MACWALL_STATE_DIR override ignored")
        check(S.resolve_state_dir("/a/b", {"MACWALL_STATE_DIR": "/x/y"}) == "/a/b",
              "--state-dir must beat the env")
        check(S.resolve_game("/g", {"GAME": "/other"}) == "/g", "--game must win")
        check(S.resolve_game(None, {"GAME": "/g1", "CP2077_GAME": "/g2"}) == "/g1", "GAME env")
        check(S.resolve_game(None, {"CP2077_GAME": "/g2"}) == "/g2", "CP2077_GAME env")

    # game-running override
    old = os.environ.get("MACWALL_STATE_GAME_RUNNING")
    try:
        os.environ["MACWALL_STATE_GAME_RUNNING"] = "1"
        check(S.game_running() is True, "override 1 must read as running")
        os.environ["MACWALL_STATE_GAME_RUNNING"] = "0"
        check(S.game_running() is False, "override 0 must read as not running")
    finally:
        if old is None:
            os.environ.pop("MACWALL_STATE_GAME_RUNNING", None)
        else:
            os.environ["MACWALL_STATE_GAME_RUNNING"] = old

    # status cache payload writer (temp repo root, never the real out/)
    with tempfile.TemporaryDirectory(prefix="macwall-state-cache-") as td:
        payload = {"schema": S.SCHEMA, "initialized": False, "note": "\u00e9"}
        target = S.write_status_cache(payload, td)
        check(os.path.isfile(target), "status cache file not written")
        check(json.loads(Path(target).read_text(encoding="utf-8")) == payload,
              "status cache JSON wrong")
        leftovers = [n for n in os.listdir(os.path.dirname(target)) if n.startswith(".status-")]
        check(leftovers == [], "status cache left a temp file: %r" % leftovers)


def test_tool_suite():
    with tempfile.TemporaryDirectory(prefix="macwall-state-test-") as td:
        root = Path(td)
        home = root / "home"
        home.mkdir()
        hookdir = root / "hooks"
        hookdir.mkdir()
        gitconfig, hookmarker = write_hostile_global_config(home, hookdir)
        game = build_fake_game(root / "game dir with space")
        state = root / "state dir" / "state.git"
        env = make_env(home, gitconfig, state, game=game)

        # --- not initialised ---------------------------------------------------
        payload = status_json(env)
        check(payload["initialized"] is False and payload["head"] is None,
              "uninitialised status must report initialized false / head null")
        check(payload["clean"] is True and payload["commits"] == 0,
              "uninitialised status clean/commits wrong")
        check(payload["state_dir"] == str(state) and payload["game"] == str(game),
              "status paths wrong: %r %r" % (payload["state_dir"], payload["game"]))
        check(payload["game_running"] is False, "game_running must be false under override 0")
        check(payload["changes"]["root_unexpected"] == ["helper_script.sh",
                                                        "stray_agent_notes.md"],
              "root_unexpected wrong: %r" % payload["changes"]["root_unexpected"])
        proc = run_tool(["snapshot", "-m", "nope"], env)
        check(proc.returncode == 3, "snapshot uninitialised must exit 3, got %d" % proc.returncode)
        check(len(proc.stderr.strip().splitlines()) == 1 and "not initialised" in proc.stderr,
              "snapshot uninitialised hint wrong: %r" % proc.stderr)
        check(not state.exists(), "snapshot must not create the state dir")
        check(run_tool(["log"], env).returncode == 3, "log uninitialised must exit 3")
        proc = run_tool(["verify"], env)
        check(proc.returncode == 0 and
              proc.stdout.strip() == "vanilla manifest check not implemented yet (phase 3)",
              "verify placeholder wrong: %r" % proc.stdout)

        # --- init ---------------------------------------------------------------
        proc = run_tool(["init"], env)
        check(proc.returncode == 0, "init failed: %s%s" % (proc.stdout, proc.stderr))
        check("baseline" in proc.stdout and "elapsed:" in proc.stdout and "size:" in proc.stdout,
              "init summary missing fields: %r" % proc.stdout)
        check(state.is_dir() and (state / "HEAD").is_file(), "state db not a git dir")
        check(not (game / ".git").exists(), "init created .git inside the game dir")
        check(not hookmarker.exists(), "a global hook ran during init")
        exclude_text = (state / "info" / "exclude").read_text(encoding="utf-8")
        check("archive/Mac/content/" in exclude_text and "**/*.log" in exclude_text,
              "info/exclude not written from the policy")
        tracked = inspect_git(state, ["ls-files", "-z"], home).stdout.split("\0")
        tracked = sorted(p for p in tracked if p)
        for present in ("r6/scripts/ModA/core.reds", "r6/scripts/ModA/helper with space.reds",
                        "r6/scripts/ModA/\u00fc\u00f1\u00ef\u00e7\u00f8d\u00e9.reds",
                        "r6/scripts/links/link.reds", "stray_agent_notes.md",
                        "helper_script.sh", "launch_epic_modded.sh",
                        "r6/cache/modded/final.redscripts"):
            check(present in tracked, "tracked set misses %r" % present)
        for absent in ("archive/Mac/content/vanilla.bin", "archive/Mac/ep1/ep1.bin",
                       "r6/logs/redscript_rCURRENT.log", "red4ext/logs/red4ext.log",
                       "r6/CrashReport_test.txt", "r6/.DS_Store", ".DS_Store",
                       "red4ext/plugins/macwall_perf/live.json",
                       "red4ext/plugins/macwall_perf/live-123.jsonl",
                       "red4ext/plugins/macwall_perf/profiles/p1.json",
                       "red4ext/plugins/cyber_engine_tweaks/mods/UnifiedModSettings/db.sqlite3"):
            check(absent not in tracked, "excluded path was tracked: %r" % absent)
        ident = inspect_git(state, ["log", "-1", "--format=%an|%ae|%cn|%ce|%s"], home).stdout
        check(ident.strip() ==
              "MacWall State|state@macwall.invalid|MacWall State|state@macwall.invalid|baseline",
              "commit identity/message wrong: %r" % ident)
        tags = inspect_git(state, ["tag", "-l"], home).stdout.split()
        check(tags == ["baseline"], "baseline tag missing: %r" % tags)
        proc = run_tool(["init"], env)
        check(proc.returncode == 1 and "already initialised" in proc.stderr,
              "second init must refuse: %r %r" % (proc.returncode, proc.stderr))

        # --- status after init ---------------------------------------------------
        payload = status_json(env)
        check(payload["initialized"] is True and payload["clean"] is True,
              "status after init must be clean")
        check(payload["commits"] == 1 and payload["head_message"] == "baseline",
              "status head info wrong: %r" % payload["head_message"])
        check(isinstance(payload["head"], str) and len(payload["head"]) == 40,
              "status head must be the full hash")
        check(isinstance(payload["head_time"], int), "head_time must be an int")
        check(payload["changes"] == {"expected": 0, "unexpected": 0, "files": [],
                                     "root_unexpected": ["helper_script.sh",
                                                         "stray_agent_notes.md"]},
              "clean status changes wrong: %r" % payload["changes"])

        # --- snapshot no-op when clean -------------------------------------------
        proc = run_tool(["snapshot", "-m", "noop"], env)
        check(proc.returncode == 0 and "no changes" in proc.stdout,
              "clean snapshot must be a no-op: %r %r" % (proc.stdout, proc.stderr))
        check(inspect_git(state, ["rev-list", "--count", "HEAD"], home).stdout.strip() == "1",
              "no-op snapshot created a commit")
        proc = run_tool(["snapshot", "-m", "noop", "--quiet"], env)
        check(proc.returncode == 0 and len(proc.stdout.strip()) == 7,
              "quiet no-op snapshot must print the head short hash: %r" % proc.stdout)
        check(not hookmarker.exists(), "a global hook ran during snapshot")

        # --- change detection + classification ------------------------------------
        write(game / "r6/cache/modded/final.redscripts", b"BLOB2")
        write(game / "red4ext/plugins/cyber_engine_tweaks/mods/CustomQuickslots/slots_2.0.json",
              "[1]\n")
        write(game / "r6/scripts/ModA/core.reds", "module Core -- edited\n")
        write(game / "r6/scripts/ModA/new.reds", "module New\n")
        (game / "r6/scripts/ModA/helper with space.reds").unlink()
        payload = status_json(env)
        check(payload["clean"] is False, "dirty worktree reported clean")
        got = {item["path"]: (item["change"], item["class"])
               for item in payload["changes"]["files"]}
        check(got == {
            "r6/cache/modded/final.redscripts": ("M", "expected"),
            "red4ext/plugins/cyber_engine_tweaks/mods/CustomQuickslots/slots_2.0.json":
                ("A", "expected"),
            "r6/scripts/ModA/core.reds": ("M", "unexpected"),
            "r6/scripts/ModA/new.reds": ("A", "unexpected"),
            "r6/scripts/ModA/helper with space.reds": ("D", "unexpected"),
        }, "change detection/classification wrong: %r" % got)
        check(payload["changes"]["expected"] == 2 and payload["changes"]["unexpected"] == 3,
              "classification counts wrong")
        human = run_tool(["status"], env).stdout
        check("expected 2, unexpected 3" in human and
              "unexpected root entries: 2" in human, "human status wrong: %r" % human)

        proc = run_tool(["snapshot", "-m", "mix", "--tag", "mix1"], env)
        check(proc.returncode == 0, "snapshot mix failed: %s%s" % (proc.stdout, proc.stderr))
        mix_short = proc.stdout.splitlines()[0].split(":")[1].strip()
        check(len(mix_short) == 7, "snapshot did not print a short hash: %r" % proc.stdout)
        check("expected 2, unexpected 3" in proc.stdout and "mix1" in proc.stdout,
              "snapshot summary wrong: %r" % proc.stdout)
        check(inspect_git(state, ["rev-list", "--count", "HEAD"], home).stdout.strip() == "2",
              "snapshot did not create exactly one commit")
        check(not hookmarker.exists(), "a global hook ran during snapshot commit")
        mix_full = inspect_git(state, ["rev-parse", "mix1"], home).stdout.strip()
        baseline_full = inspect_git(state, ["rev-parse", "baseline"], home).stdout.strip()

        # --- log / show / diff / tags ---------------------------------------------
        log_json = json.loads(run_tool(["log", "--json"], env).stdout)
        check(log_json["schema"] == S.SCHEMA, "log json schema wrong")
        check(len(log_json["commits"]) == 2 and log_json["commits"][0]["message"] == "mix",
              "log --json order/content wrong: %r" % log_json)
        check(log_json["commits"][0]["hash"] == mix_full and
              log_json["commits"][0]["tags"] == ["mix1"], "log --json tags/hash wrong")
        check(log_json["commits"][1]["tags"] == ["baseline"], "baseline tag not on log entry")
        log_human = run_tool(["log", "-n", "1"], env).stdout
        check("mix" in log_human and "[mix1]" in log_human and "baseline" not in log_human,
              "log -n 1 wrong: %r" % log_human)

        show = run_tool(["show", "mix1"], env)
        check(show.returncode == 0, "show failed: %s" % show.stderr)
        for needle in ("commit " + mix_full, "MacWall State <state@macwall.invalid>",
                       "tags:   mix1", "classified: 5 file(s) (expected 2, unexpected 3)",
                       "r6/scripts/ModA/new.reds", "files changed"):
            check(needle in show.stdout, "show output misses %r: %r" % (needle, show.stdout))
        show_base = run_tool(["show", "baseline"], env).stdout
        check("tags:   baseline" in show_base and "A r6/scripts/ModA/tool.sh  [unexpected]"
              in show_base, "show baseline wrong")

        tags_out = run_tool(["tags"], env).stdout
        check("baseline" in tags_out and "mix1" in tags_out, "tags list wrong: %r" % tags_out)

        # diff default = HEAD vs worktree
        write(game / "r6/scripts/ModA/core.reds", "module Core -- worktree edit\n")
        diff_stat = run_tool(["diff", "--stat"], env)
        check(diff_stat.returncode == 0 and "core.reds" in diff_stat.stdout,
              "diff --stat worktree wrong: %r" % diff_stat.stdout)
        diff_full = run_tool(["diff"], env).stdout
        check("+module Core -- worktree edit" in diff_full,
              "diff content wrong: %r" % diff_full)
        diff_paths = run_tool(["diff", "--", "r6/scripts/ModA/new.reds"], env).stdout
        check(diff_paths.strip() == "", "diff path filter should show nothing: %r" % diff_paths)
        check("core.reds" in run_tool(["diff", "--", "r6/scripts/ModA/core.reds"], env).stdout,
              "diff -- path missing the change")
        diff_revs = run_tool(["diff", "baseline", "mix1", "--stat"], env).stdout
        check("5 files changed" in diff_revs, "diff A B --stat wrong: %r" % diff_revs)
        diff_rev_path = run_tool(["diff", "baseline", "mix1", "--",
                                  "r6/scripts/ModA/core.reds"], env).stdout
        check("edited" in diff_rev_path and "new.reds" not in diff_rev_path,
              "diff A B -- path wrong: %r" % diff_rev_path)
        proc = run_tool(["diff", "--stat", "--", "../escape"], env)
        check(proc.returncode == 2, "diff must reject traversal paths")

        # --- restore: dry-run, refusals, one file --------------------------------
        # clean the worktree edit so HEAD == mix1; keep a known dirty state for restore
        write(game / "r6/scripts/ModA/core.reds", "module Core -- dirty\n")
        write(game / "r6/scripts/ModA/extra.reds", "module Extra\n")
        write(game / "r6/scripts/NewMod/should_go.reds", "module NewMod\n")
        commits_before = inspect_git(state, ["rev-list", "--count", "HEAD"], home).stdout.strip()

        dry = run_tool(["restore", "mix1", "--dry-run", "--yes"], env)
        check(dry.returncode == 0, "restore --dry-run failed: %s" % dry.stderr)
        check("write:" in dry.stdout and "delete:" in dry.stdout and
              "dry-run" in dry.stdout, "dry-run plan wrong: %r" % dry.stdout)
        check(inspect_git(state, ["rev-list", "--count", "HEAD"], home).stdout.strip() ==
              commits_before, "dry-run created a commit")
        check((game / "r6/scripts/ModA/core.reds").read_text(encoding="utf-8") ==
              "module Core -- dirty\n", "dry-run touched a file")
        check((game / "r6/scripts/ModA/extra.reds").exists(), "dry-run deleted a file")

        running_env = make_env(home, gitconfig, state, game=game,
                               MACWALL_STATE_GAME_RUNNING="1")
        proc = run_tool(["restore", "mix1", "--yes"], running_env)
        check(proc.returncode == 1 and "game is running" in proc.stderr,
              "restore while running must refuse: %r %r" % (proc.returncode, proc.stderr))
        check((game / "r6/scripts/ModA/extra.reds").exists(),
              "refused restore changed files")
        proc = run_tool(["snapshot", "-m", "while running"], running_env)
        check(proc.returncode == 0 and "warning" in proc.stderr,
              "snapshot while running must warn and still work: %r %r"
              % (proc.returncode, proc.stderr))
        proc = run_tool(["snapshot", "-m", "while running quiet", "--quiet",
                         "--allow-running"], running_env)
        check(proc.returncode == 0 and "warning" not in proc.stderr,
              "--allow-running must silence the warning")
        after_running = inspect_git(state, ["rev-list", "--count", "HEAD"], home).stdout.strip()
        check(after_running == str(int(commits_before) + 1),
              "running-window snapshot must create exactly one commit: %s -> %s"
              % (commits_before, after_running))
        commits_before = after_running

        proc = run_tool(["restore", "mix1"], env)
        check(proc.returncode == 1 and "without --yes" in proc.stderr,
              "non-interactive restore without --yes must refuse: %r" % proc.stderr)
        check((game / "r6/scripts/ModA/extra.reds").exists(), "refused restore deleted a file")

        for bad in ("../escape", "/etc/passwd", "r6/../../escape",
                    "archive/Mac/content", "archive/Mac/content/vanilla.bin", "r6/logs",
                    "red4ext/plugins/macwall_perf/live.json"):
            proc = run_tool(["restore", "baseline", "--yes", "--path", bad], env)
            check(proc.returncode == 2,
                  "restore --path %r must be rejected with exit 2, got %d (%s)"
                  % (bad, proc.returncode, proc.stderr))
        check((game / "r6/scripts/ModA/extra.reds").exists(),
              "rejected restore path touched files")

        # restore one file from mix1: core.reds goes back to the mix1 content
        proc = run_tool(["restore", "mix1", "--yes", "--path", "r6/scripts/ModA/core.reds"], env)
        check(proc.returncode == 0, "single-file restore failed: %s%s" % (proc.stdout, proc.stderr))
        check((game / "r6/scripts/ModA/core.reds").read_text(encoding="utf-8") ==
              "module Core -- edited\n",
              "single-file restore did not bring back mix1 content: %r"
              % (game / "r6/scripts/ModA/core.reds").read_text(encoding="utf-8"))
        check((game / "r6/scripts/ModA/extra.reds").exists(),
              "single-file restore touched a file outside --path")
        count_after_single = inspect_git(state, ["rev-list", "--count", "HEAD"], home).stdout.strip()
        check(int(count_after_single) == int(commits_before) + 1,
              "single-file restore must add exactly one commit: %s -> %s"
              % (commits_before, count_after_single))
        top_msg = inspect_git(state, ["log", "-1", "--format=%s"], home).stdout.strip()
        check(top_msg == "restore mix1", "restore commit message wrong: %r" % top_msg)
        all_hashes = inspect_git(state, ["rev-list", "--all"], home).stdout.split()
        check(baseline_full in all_hashes and mix_full in all_hashes,
              "restore rewrote history: original commits gone")

        # --- restore a deletion (re-creates) --------------------------------------
        check(not (game / "r6/scripts/ModA/helper with space.reds").exists(),
              "helper should be deleted at HEAD before the re-create check")
        proc = run_tool(["restore", "baseline", "--yes", "--path",
                         "r6/scripts/ModA/helper with space.reds"], env)
        check(proc.returncode == 0, "restore deletion failed: %s%s" % (proc.stdout, proc.stderr))
        restored = game / "r6/scripts/ModA/helper with space.reds"
        check(restored.is_file() and restored.read_text(encoding="utf-8") == "module Space\n",
              "deleted file not re-created with baseline content")

        # --- whole-tree restore: symlink, exec bit, unicode, excluded untouched ----
        # commit a "chaos" state, then restore baseline over it
        (game / "r6/scripts/ModA/\u00fc\u00f1\u00ef\u00e7\u00f8d\u00e9.reds").unlink()
        write(game / "r6/scripts/ModA/added file.reds", "module Added\n")
        os.chmod(game / "r6/scripts/ModA/tool.sh", 0o644)
        (game / "r6/scripts/links/link.reds").unlink()
        write(game / "r6/scripts/links/link.reds", "not a symlink\n")
        write(game / "r6/scripts/ModA/core.reds", "module Core -- chaos\n")
        # excluded files: delete / modify them; restore must never touch them
        (game / "r6/logs/redscript_rCURRENT.log").unlink()
        write(game / "archive/Mac/content/vanilla.bin", b"PLAYER PATCHED VANILLA")
        write(game / "red4ext/plugins/macwall_perf/live.json", '{"running": true}')
        write(game / ".DS_Store", b"ds changed")
        proc = run_tool(["snapshot", "-m", "chaos"], env)
        check(proc.returncode == 0, "chaos snapshot failed: %s" % proc.stderr)
        chaos_count = inspect_git(state, ["rev-list", "--count", "HEAD"], home).stdout.strip()

        proc = run_tool(["restore", "baseline", "--yes"], env)
        check(proc.returncode == 0, "whole-tree restore failed: %s%s" % (proc.stdout, proc.stderr))
        check((game / "r6/scripts/ModA/core.reds").read_text(encoding="utf-8") == "module Core\n",
              "whole-tree restore did not restore core.reds")
        check((game / "r6/scripts/ModA/\u00fc\u00f1\u00ef\u00e7\u00f8d\u00e9.reds").is_file(),
              "whole-tree restore did not re-create the unicode file")
        check(not (game / "r6/scripts/ModA/added file.reds").exists(),
              "whole-tree restore did not remove the added file")
        check((game / "r6/scripts/ModA/helper with space.reds").is_file(),
              "whole-tree restore lost the spaced file")
        mode = stat.S_IMODE(os.lstat(game / "r6/scripts/ModA/tool.sh").st_mode)
        check(mode & 0o111, "whole-tree restore lost the executable bit: %o" % mode)
        link = game / "r6/scripts/links/link.reds"
        check(os.path.islink(link) and os.readlink(link) == "../ModA/core.reds",
              "whole-tree restore did not restore the symlink: %r" % os.readlink(link))
        # excluded files are never touched
        check(not (game / "r6/logs/redscript_rCURRENT.log").exists(),
              "restore re-created an excluded log")
        check((game / "archive/Mac/content/vanilla.bin").read_bytes() == b"PLAYER PATCHED VANILLA",
              "restore touched the excluded vanilla archive")
        check((game / "red4ext/plugins/macwall_perf/live.json").read_text(encoding="utf-8")
              == '{"running": true}', "restore touched an excluded live file")
        check((game / ".DS_Store").read_bytes() == b"ds changed",
              "restore touched .DS_Store")
        whole_count = inspect_git(state, ["rev-list", "--count", "HEAD"], home).stdout.strip()
        check(whole_count == str(int(chaos_count) + 1),
              "whole-tree restore must add exactly one commit: %s -> %s"
              % (chaos_count, whole_count))
        check(inspect_git(state, ["log", "-1", "--format=%s"], home).stdout.strip() ==
              "restore baseline", "whole-tree restore commit message wrong")
        all_hashes = inspect_git(state, ["rev-list", "--all"], home).stdout.split()
        check(baseline_full in all_hashes and mix_full in all_hashes,
              "whole-tree restore rewrote history")
        check(inspect_git(state, ["rev-parse", "baseline"], home).stdout.strip() == baseline_full,
              "baseline tag moved")
        check(not (game / ".git").exists(), "restore created .git inside the game dir")

        # --- safety snapshot captures uncommitted work before restoring -----------
        write(game / "stray_agent_notes.md", "uncommitted stray edit\n")
        pre_count = inspect_git(state, ["rev-list", "--count", "HEAD"], home).stdout.strip()
        proc = run_tool(["restore", "baseline", "--yes", "--allow-running"], running_env)
        check(proc.returncode == 0, "restore with --allow-running failed: %s" % proc.stderr)
        messages = inspect_git(state, ["log", "-3", "--format=%s"], home).stdout.splitlines()
        check("pre-restore baseline" in messages,
              "safety snapshot commit missing: %r" % messages)
        pre_hash = inspect_git(state, ["log", "-1", "--format=%h", "--grep",
                                       "^pre-restore baseline$"], home).stdout.strip()
        recovered = inspect_git(state, ["show", "%s:stray_agent_notes.md" % pre_hash],
                                home).stdout
        check(recovered == "uncommitted stray edit\n",
              "safety snapshot did not capture the uncommitted edit: %r" % recovered)
        post_count = inspect_git(state, ["rev-list", "--count", "HEAD"], home).stdout.strip()
        check(int(post_count) >= int(pre_count) + 1,
              "restore after uncommitted change did not commit")

        # --- already matching restore is a no-op ----------------------------------
        head_count = inspect_git(state, ["rev-list", "--count", "HEAD"], home).stdout.strip()
        proc = run_tool(["restore", "HEAD", "--yes"], env)
        check(proc.returncode == 0 and "nothing to do" in proc.stdout,
              "restore of matching tree should be a no-op: %r" % proc.stdout)
        check(inspect_git(state, ["rev-list", "--count", "HEAD"], home).stdout.strip() ==
              head_count, "no-op restore created a commit")

        # --- lock contention -------------------------------------------------------
        hold = open(state / "macwall-state.lock", "a+")
        try:
            fcntl.flock(hold.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            write(game / "r6/scripts/ModA/locked.reds", "module Locked\n")
            proc = run_tool(["snapshot", "-m", "locked"], env)
            check(proc.returncode == 1 and "lock" in proc.stderr,
                  "lock contention must exit 1 with a lock message: %r %r"
                  % (proc.returncode, proc.stderr))
            check(inspect_git(state, ["rev-list", "--count", "HEAD"], home).stdout.strip() ==
                  head_count, "locked snapshot created a commit")
            proc = run_tool(["restore", "baseline", "--yes"], env)
            check(proc.returncode == 1 and "lock" in proc.stderr,
                  "locked restore must exit 1: %r %r" % (proc.returncode, proc.stderr))
        finally:
            fcntl.flock(hold.fileno(), fcntl.LOCK_UN)
            hold.close()
        proc = run_tool(["snapshot", "-m", "unlocked"], env)
        check(proc.returncode == 0, "snapshot after lock release failed: %s" % proc.stderr)

        # --- gc ---------------------------------------------------------------------
        proc = run_tool(["gc"], env)
        check(proc.returncode == 0 and "gc:" in proc.stdout,
              "gc failed: %r %r" % (proc.stdout, proc.stderr))

        # --- empty game dir + custom baseline message -------------------------------
        empty_game = root / "empty game"
        empty_game.mkdir()
        empty_state = root / "empty-state" / "state.git"
        empty_env = make_env(home, gitconfig, empty_state, game=empty_game)
        proc = run_tool(["init", "-m", "custom baseline"], empty_env)
        check(proc.returncode == 0, "init on an empty game dir failed: %s" % proc.stderr)
        check(inspect_git(empty_state, ["log", "-1", "--format=%s"], home).stdout.strip() ==
              "custom baseline", "init -m message not used")
        check(inspect_git(empty_state, ["tag", "-l"], home).stdout.split() == ["baseline"],
              "init -m must still tag baseline")
        proc = run_tool(["snapshot", "-m", "still empty"], empty_env)
        check(proc.returncode == 0 and "no changes" in proc.stdout,
              "empty snapshot must be a no-op: %r" % proc.stdout)

        # --- status files cap at 200 --------------------------------------------------
        bulk_game = root / "bulk game"
        bulk_game.mkdir()
        bulk_state = root / "bulk-state" / "state.git"
        bulk_env = make_env(home, gitconfig, bulk_state, game=bulk_game)
        check(run_tool(["init"], bulk_env).returncode == 0, "bulk init failed")
        for i in range(210):
            write(bulk_game / ("r6/scripts/bulk/f%03d.reds" % i), "x\n")
        payload = status_json(bulk_env)
        check(payload["changes"]["unexpected"] == 210 and
              len(payload["changes"]["files"]) == 200,
              "status cap wrong: %d / %d" % (payload["changes"]["unexpected"],
                                             len(payload["changes"]["files"])))
        check(payload["changes"]["root_unexpected"] == [], "bulk root_unexpected wrong")


def main():
    test_matcher_and_policy()
    test_tool_suite()
    print("test_macwall_state: %d checks passed (temp files only)" % checks)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except AssertionError as exc:
        print("test_macwall_state FAILED: %s" % exc, file=sys.stderr)
        raise SystemExit(1)
