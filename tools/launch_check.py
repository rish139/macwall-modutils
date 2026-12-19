#!/usr/bin/env python3
"""Launch the game, follow it to a named stage, and judge the run by stage reached.

Why this exists: the old harness killed the game after a fixed 60-70 s and
called rc=143 a PASS. With Dark Future installed, script loading alone takes
about 95 s, so every such PASS ended before the main menu. This check passes
only when the game actually reaches the stage asked for (default: the main
menu, proven by a new "LuaVM: initialization finished!" line from CET), with
no crash marker, no engine-watchdog timeout and the expected plugins loaded.

Stages, in order (each is recorded with seconds since launch):
  loader    RED4ext read the address DB
  plugins   RED4ext reports N plugin(s) loaded
  scripts   Codeware: "R30 script loader returned"  (script blob loaded)
  window    CET found the game window
  menu      CET: "LuaVM: initialization finished!"   (main-menu ready)

While the game is silent between "loader" and "scripts" for longer than
--sample-after seconds, the macOS `sample` tool records where the main thread
spends its time (out/launch-<tag>.sample-<n>.txt), so a slow or hung load
leaves evidence instead of a bare timeout.

Exit codes: 0 PASS, 1 FAIL, 2 harness error (game already running, bad args).
It never edits game files. It launches the game, so run it only on purpose.
"""

import argparse
import json
import os
import re
import signal
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))
import classify_boot  # noqa: E402

DEFAULT_GAME = (os.environ.get("GAME") or os.environ.get("CP2077_GAME")
                or "/Users/Shared/Epic Games/Cyberpunk2077")
GAME_PROC = "Cyberpunk2077.app/Contents/MacOS/Cyberpunk2077"

STAGES = ["loader", "plugins", "scripts", "window", "menu"]
STAGE_RES = {
    "loader": re.compile(r"\[RED4ext\.SDK\] Loaded \d+ address entries"),
    "scripts": re.compile(r"\[cw\] R30 script loader returned"),
    "window": re.compile(r"\[cet\] Window: game window found"),
}
LUA_READY = "LuaVM: initialization finished!"
FIRST_TICK_RE = re.compile(r"Large tick time detected ([0-9.]+)")
SERVICE_RE = re.compile(r"\[cw\] service OnLoad (\S+)")
# Markers that end a run as a failure the moment they appear.
FATAL_RES = [
    re.compile(r"EngineWatchdog timeout"),
    re.compile(r"\[crash\] signal="),
    re.compile(r"SIGBUS|SIGSEGV"),
    re.compile(r"Not loading plugin"),
]
# The engine watchdog fired at about 120 s of a blocked first tick on
# 2026-11-19; warn well before that.
TICK_WARN_S = 60.0


def game_running():
    return subprocess.run(["pgrep", "-f", GAME_PROC], capture_output=True).returncode == 0


def file_size(path):
    try:
        return os.path.getsize(path)
    except OSError:
        return 0


def read_from(path, offset):
    try:
        with open(path, "rb") as fh:
            fh.seek(offset)
            return fh.read().decode("utf-8", errors="replace")
    except OSError:
        return ""


def stop_game(proc, grace):
    """SIGTERM, then SIGKILL after `grace` seconds. Returns the exit code."""
    if proc.poll() is not None:
        return proc.returncode
    proc.send_signal(signal.SIGTERM)
    try:
        return proc.wait(timeout=grace)
    except subprocess.TimeoutExpired:
        proc.kill()
        return proc.wait()


def run(args):
    game = Path(args.game)
    launcher = game / ("launch_epic_test.sh" if args.vanilla else "launch_epic_modded.sh")
    if not launcher.is_file():
        print("launch_check: launcher missing: %s" % launcher, file=sys.stderr)
        return 2
    if game_running():
        print("launch_check: the game is already running; quit it first", file=sys.stderr)
        return 2
    target = args.until
    if target not in STAGES:
        print("launch_check: --until must be one of %s" % ", ".join(STAGES), file=sys.stderr)
        return 2

    out_dir = ROOT / "out"
    out_dir.mkdir(exist_ok=True)
    tag = re.sub(r"[^A-Za-z0-9._-]", "_", args.tag)
    log_path = out_dir / ("launch-%s.log" % tag)
    verdict_path = out_dir / ("launch-%s-verdict.json" % tag)
    lua_log = game / "red4ext" / "plugins" / "cyber_engine_tweaks" / "scripting.log"
    lua_offset = file_size(lua_log)
    loader_dir = game / "red4ext" / "logs"
    loader_log = None

    start = time.time()
    with open(log_path, "wb") as log_fh:
        proc = subprocess.Popen(
            ["/bin/bash", str(launcher)] + args.game_args,
            cwd=str(game),
            stdout=log_fh,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
    print("launch_check: pid %d, log %s, target stage '%s'" % (proc.pid, log_path, target))

    stages = {}
    fatal = None
    first_tick = None
    services = 0
    samples = []
    last_size = 0
    last_growth = start
    reached_at = None
    outcome = None

    while True:
        now = time.time()
        elapsed = now - start
        text = read_from(log_path, 0)
        size = len(text)
        if size != last_size:
            last_size = size
            last_growth = now

        for name, rx in STAGE_RES.items():
            if name not in stages and rx.search(text):
                stages[name] = round(elapsed, 1)
                print("  %6.1fs  stage %s" % (elapsed, name))
        # RED4ext writes its plugin count to its own log, not to stdout.
        if "plugins" not in stages:
            if loader_log is None:
                fresh = [p for p in loader_dir.glob("red4ext-*.log")
                         if p.stat().st_mtime >= start - 1]
                loader_log = max(fresh, key=lambda p: p.stat().st_mtime) if fresh else None
            if loader_log is not None and classify_boot.PLUGIN_COUNT_RE.search(read_from(loader_log, 0)):
                stages["plugins"] = round(elapsed, 1)
                print("  %6.1fs  stage plugins" % elapsed)
        if "menu" not in stages and LUA_READY in read_from(lua_log, lua_offset):
            stages["menu"] = round(elapsed, 1)
            print("  %6.1fs  stage menu" % elapsed)
        services = len(SERVICE_RE.findall(text))
        if first_tick is None:
            m = FIRST_TICK_RE.search(text)
            if m:
                first_tick = float(m.group(1))
        if fatal is None:
            for rx in FATAL_RES:
                m = rx.search(text)
                if m:
                    fatal = m.group(0)
                    print("  %6.1fs  FATAL marker: %s" % (elapsed, fatal))
                    break

        # Evidence for a slow or hung load: sample the game while it is silent
        # after the plugins loaded and before the script blob finished.
        silent = now - last_growth
        if (
            args.sample_after > 0
            and "loader" in stages
            and "scripts" not in stages
            and fatal is None
            and silent >= args.sample_after * (len(samples) + 1)
            and len(samples) < args.max_samples
            and proc.poll() is None
        ):
            sample_path = out_dir / ("launch-%s.sample-%d.txt" % (tag, len(samples) + 1))
            print("  %6.1fs  silent for %.0fs before scripts loaded: sampling -> %s"
                  % (elapsed, silent, sample_path.name))
            # Absolute path: a conda shim named `sample` can shadow the system tool.
            res = subprocess.run(
                ["/usr/bin/sample", str(proc.pid), str(args.sample_seconds), "-file", str(sample_path)],
                capture_output=True, text=True,
            )
            ok = res.returncode == 0 and sample_path.is_file()
            if not ok:
                print("  sample failed: %s" % (res.stderr.strip().splitlines() or ["?"])[-1])
            samples.append({"at_s": round(elapsed, 1), "silent_s": round(silent, 1),
                            "file": str(sample_path) if ok else None,
                            "error": None if ok else res.stderr.strip()[-300:]})

        if proc.poll() is not None:
            outcome = "exited"
            break
        if fatal is not None:
            outcome = "fatal"
            break
        if target in stages:
            if reached_at is None:
                reached_at = now
            if now - reached_at >= args.settle:
                outcome = "reached"
                break
        if elapsed >= args.deadline:
            outcome = "deadline"
            break
        time.sleep(1.0)

    rc = proc.returncode if proc.poll() is not None else stop_game(proc, args.grace)
    end_elapsed = round(time.time() - start, 1)
    if fatal is None:
        # A marker written while the game was being stopped still counts.
        text = read_from(log_path, 0)
        for rx in FATAL_RES:
            m = rx.search(text)
            if m:
                fatal = m.group(0)
                break

    cls_args = argparse.Namespace(
        tag=tag, rc=rc, game=str(game),
        log=str(loader_log) if loader_log else None, boot_log=str(log_path),
        ips_dir=os.path.expanduser("~/Library/Logs/DiagnosticReports"),
        expected_plugins=args.expected_plugins, require_plugin=args.require_plugin,
        boot_start=str(start), json_out=None,
    )
    cls = classify_boot.classify(cls_args)
    crit = {c["criterion"]: c for c in cls["criteria"]}

    criteria = [
        ("reached stage '%s'" % target, stages.get(target, "no"), target in stages),
        ("no fatal marker", fatal or "none", fatal is None),
        ("ended by this check, not by the game", outcome, outcome == "reached"),
    ]
    for name, c in crit.items():
        if name == "rc == 143":
            continue  # rc says how we stopped the game, not whether it worked
        criteria.append((name, c["value"], c["pass"]))
    passed = all(ok for _, _, ok in criteria)

    warnings = []
    if first_tick is not None and first_tick >= TICK_WARN_S:
        warnings.append("first tick took %.1f s; the engine watchdog fired at about 120 s "
                        "on 2026-11-19, so loading is close to being killed" % first_tick)
    if "plugins" in stages and "scripts" in stages:
        span = stages["scripts"] - stages["plugins"]
        if span >= TICK_WARN_S:
            warnings.append("script blob took %.0f s to load" % span)

    result = {
        "tag": tag,
        "mode": "vanilla" if args.vanilla else "modded",
        "target": target,
        "outcome": outcome,
        "rc": rc,
        "stages_s": stages,
        "first_tick_s": first_tick,
        "services_onload": services,
        "run_s": end_elapsed,
        "fatal_marker": fatal,
        "samples": samples,
        "plugins_loaded": cls["plugins_loaded"],
        "plugin_names": cls["plugin_names"],
        "attach_failures": cls["attach_failures"],
        "crash_markers": cls["crash_markers"],
        "ips_file": cls["ips_file"],
        "faulting_frames": cls["faulting_frames"],
        "log": str(log_path),
        "warnings": warnings,
        "criteria": [{"criterion": n, "value": v, "pass": ok} for n, v, ok in criteria],
        "verdict": "PASS" if passed else "FAIL",
    }
    verdict_path.write_text(json.dumps(result, indent=2, sort_keys=True) + "\n")

    print("=== launch check: %s (%s, target %s) ===" % (tag, result["mode"], target))
    print("outcome    : %s after %.1f s (rc %s)" % (outcome, end_elapsed, rc))
    for name in STAGES:
        print("  %-8s %s" % (name, "%6.1f s" % stages[name] if name in stages else "   --"))
    print("first tick : %s" % ("%.1f s" % first_tick if first_tick is not None else "--"))
    print("services   : %d OnLoad" % services)
    for w in warnings:
        print("WARNING    : %s" % w)
    for n, v, ok in criteria:
        print("%-44s %-14s %s" % (n, str(v)[:14], "PASS" if ok else "FAIL"))
    print("VERDICT: %s" % result["verdict"])
    print("verdict json: %s" % verdict_path)
    return 0 if passed else 1


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--tag", required=True, help="names out/launch-<tag>.log and its verdict")
    p.add_argument("--until", default="menu", help="stage to reach: %s (default menu)" % ", ".join(STAGES))
    p.add_argument("--vanilla", action="store_true", help="use launch_epic_test.sh (vanilla blob)")
    p.add_argument("--deadline", type=int, default=300, help="give up after this many seconds (default 300)")
    p.add_argument("--settle", type=int, default=10, help="keep running this long after the target stage (default 10)")
    p.add_argument("--grace", type=int, default=20, help="seconds between SIGTERM and SIGKILL (default 20)")
    p.add_argument("--sample-after", type=int, default=30,
                   help="sample the game after this many silent seconds before scripts load; 0 = never (default 30)")
    p.add_argument("--sample-seconds", type=int, default=5, help="length of each sample (default 5)")
    p.add_argument("--max-samples", type=int, default=3, help="most samples per run (default 3)")
    p.add_argument("--expected-plugins", type=int, default=6)
    p.add_argument("--require-plugin", action="append", default=None, metavar="NAME")
    p.add_argument("--game", default=DEFAULT_GAME)
    p.add_argument("game_args", nargs="*", help="extra game arguments after --")
    args = p.parse_args(argv)
    try:
        return run(args)
    except KeyboardInterrupt:
        subprocess.run(["pkill", "-f", GAME_PROC])
        return 2


if __name__ == "__main__":
    sys.exit(main())
