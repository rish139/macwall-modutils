#!/usr/bin/env python3
"""Classify a Cyberpunk 2077 boot test from RED4ext logs and macOS .ips crashes.

Reads the newest <game>/red4ext/logs/red4ext-*.log, the matching
out/boot-<tag>.log, and the newest DiagnosticReports/*.ips created after the
boot started. Parses rc, loaded plugins, hook-attach failures, crash markers,
and the two-line .ips JSON (header line + payload line).

PASS (D criteria) requires all of:
  rc == 143 (watchdog kill)
  plugin(s) loaded >= --expected-plugins (default 6, the project contract)
  "could not be attached" failures == 0
  no fatal log markers
  no fatal exception in the crash report
  every --require-plugin NAME is present (case-insensitive substring)

Writes out/boot-<tag>-verdict.json and exits 0 on PASS, 1 otherwise.
Read-only with respect to the game directory.
"""

import argparse
import glob
import json
import os
import re
import sys
from datetime import datetime
from pathlib import Path

DEFAULT_GAME = (os.environ.get("GAME") or os.environ.get("CP2077_GAME")
                or "/Users/Shared/Epic Games/Cyberpunk2077")
ROOT = Path(__file__).resolve().parent.parent

CRASH_MARKERS = [
    "Not loading plugin",
    "Bootstrap std::exception",
    "Failed to hook address id",
    "LoadGatheredResources",
    "assert",
    "terminate called",
    "std::terminate",
    "SIGTRAP",
    "SIGBUS",
    "[crash] signal",
    "exiting now (_exit)",
]

PLUGIN_COUNT_RE = re.compile(r"(\d+)\s+plugin(?:s|\(s\))?\s+loaded", re.IGNORECASE)
PLUGIN_NAME_RE = re.compile(r"\[RED4ext\]\s+(.+?) \(version:.*\) has been loaded")
ATTACH_RE = re.compile(
    r"requested by '([^']+)' at (0x[0-9a-fA-F]+) could not be attached"
)
DETOUR_CODE_RE = re.compile(r"Detour error code:\s*(-?\d+)")


def read_text(path):
    if not path:
        return ""
    try:
        return Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def newest(paths):
    paths = [p for p in paths if p]
    if not paths:
        return None
    return max(paths, key=lambda p: os.path.getmtime(p))


def file_start_time(path):
    """Prefer macOS birthtime so a crash report written mid-run is not excluded."""
    st = os.stat(path)
    return getattr(st, "st_birthtime", st.st_mtime)


def parse_start(value):
    if not value:
        return None
    try:
        return float(value)
    except ValueError:
        pass
    text = value.strip().replace("Z", "+00:00")
    try:
        return datetime.fromisoformat(text).timestamp()
    except ValueError:
        return None


def load_ips(path):
    """Parse a two-line .ips: line 1 header, remaining lines payload JSON."""
    out = {"file": str(path), "header": {}, "payload": {}, "error": None}
    try:
        lines = Path(path).read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError as exc:
        out["error"] = "read: %s" % exc
        return out
    if len(lines) < 2:
        out["error"] = "not a two-line ips file"
        return out
    try:
        out["header"] = json.loads(lines[0])
    except json.JSONDecodeError as exc:
        out["error"] = "header json: %s" % exc
        return out
    try:
        out["payload"] = json.loads("\n".join(lines[1:]))
    except json.JSONDecodeError as exc:
        out["error"] = "payload json: %s" % exc
    return out


def ips_summary(ips):
    payload = ips.get("payload") or {}
    exc = payload.get("exception") or {}
    term = payload.get("termination") or {}
    tid = payload.get("faultingThread")
    threads = payload.get("threads") or []
    images = payload.get("usedImages") or []

    frames = []
    thread = threads[tid] if isinstance(tid, int) and 0 <= tid < len(threads) else {}
    for frame in (thread.get("frames") or [])[:8]:
        idx = frame.get("imageIndex")
        image = images[idx] if isinstance(idx, int) and 0 <= idx < len(images) else {}
        frames.append(
            {
                "image": image.get("name") or image.get("path") or "?",
                "image_path": image.get("path"),
                "image_offset": frame.get("imageOffset"),
                "symbol": frame.get("symbol"),
                "symbol_location": frame.get("symbolLocation"),
            }
        )

    return {
        "exception_type": exc.get("type"),
        "exception_signal": exc.get("signal"),
        "exception_subtype": exc.get("subtype"),
        "exception_codes": exc.get("codes"),
        "termination_namespace": term.get("namespace"),
        "termination_indicator": term.get("indicator"),
        "termination_code": term.get("code"),
        "faulting_thread": tid,
        "faulting_frames": frames,
    }


def classify(args):
    game = args.game
    loader_log = args.log or newest(
        glob.glob(os.path.join(game, "red4ext", "logs", "red4ext-*.log"))
    )
    if args.boot_log:
        boot_log = args.boot_log
    else:
        boot_log = str(ROOT / "out" / ("boot-%s.log" % args.tag))
    boot_log = boot_log if os.path.isfile(boot_log) else None

    loader_text = read_text(loader_log)
    boot_text = read_text(boot_log)
    combined = loader_text + "\n" + boot_text

    names = []
    for line in combined.splitlines():
        m = PLUGIN_NAME_RE.search(line)
        if m:
            name = m.group(1).strip()
            if name and name not in names:
                names.append(name)

    count_match = PLUGIN_COUNT_RE.search(combined)
    if count_match:
        plugins_loaded = int(count_match.group(1))
    else:
        plugins_loaded = len(names)

    attach_failures = []
    for line in combined.splitlines():
        m = ATTACH_RE.search(line)
        if not m:
            continue
        code = DETOUR_CODE_RE.search(line)
        attach_failures.append(
            {
                "plugin": m.group(1),
                "address": m.group(2),
                "detour_error": int(code.group(1)) if code else None,
            }
        )

    marker_counts = {marker: combined.count(marker) for marker in CRASH_MARKERS}
    markers_present = {k: v for k, v in marker_counts.items() if v}

    # Boot start: explicit arg > out/boot-<tag>.log mtime > newest loader log mtime.
    boot_start = parse_start(args.boot_start)
    if boot_start is None:
        if boot_log and os.path.isfile(boot_log):
            boot_start = file_start_time(boot_log)
        elif loader_log and os.path.isfile(loader_log):
            boot_start = file_start_time(loader_log)
        else:
            boot_start = 0.0

    ips_candidates = [
        p
        for p in glob.glob(os.path.join(args.ips_dir, "*.ips"))
        if os.path.getmtime(p) >= boot_start
        # plugin_loadcheck's forked layer-2 probe is expected to die without
        # an engine; its DiagnosticReport is not a game crash.
        and not os.path.basename(p).startswith("loader_host")
    ]
    ips_path = newest(ips_candidates)
    ips = load_ips(ips_path) if ips_path else None
    summary = ips_summary(ips) if ips else ips_summary({})

    fatal_exception = bool(
        summary["exception_type"]
        or (summary["termination_namespace"] or "").upper() == "CODESIGNING"
    )

    expected = getattr(args, "expected_plugins", 6)
    required = getattr(args, "require_plugin", None) or []
    criteria = [
        ("rc == 143", args.rc, args.rc == 143),
        ("plugin(s) loaded >= %d" % expected, plugins_loaded, plugins_loaded >= expected),
        ("attach failures == 0", len(attach_failures), len(attach_failures) == 0),
        ("no crash markers", sum(markers_present.values()), not markers_present),
        ("no fatal exception", 1 if fatal_exception else 0, not fatal_exception),
    ]
    lowered_names = [n.lower() for n in names]
    for req in required:
        present = any(req.lower() in n for n in lowered_names)
        criteria.append(("plugin present: %s" % req, "yes" if present else "no", present))
    passed = all(ok for _, _, ok in criteria)

    result = {
        "tag": args.tag,
        "rc": args.rc,
        "game": game,
        "loader_log": loader_log,
        "boot_log": boot_log,
        "boot_start": boot_start,
        "ips_file": ips_path,
        "ips_parse_error": ips.get("error") if ips else None,
        "plugins_loaded": plugins_loaded,
        "plugin_names": names,
        "attach_failures_count": len(attach_failures),
        "attach_failures": attach_failures,
        "crash_marker_counts": marker_counts,
        "crash_markers": markers_present,
        "exception": {
            "type": summary["exception_type"],
            "signal": summary["exception_signal"],
            "subtype": summary["exception_subtype"],
            "codes": summary["exception_codes"],
        },
        "termination": {
            "namespace": summary["termination_namespace"],
            "indicator": summary["termination_indicator"],
            "code": summary["termination_code"],
        },
        "faulting_thread": summary["faulting_thread"],
        "faulting_frames": summary["faulting_frames"],
        "criteria": [
            {"criterion": name, "value": value, "pass": ok}
            for name, value, ok in criteria
        ],
        "verdict": "PASS" if passed else "FAIL",
        "pass": passed,
    }
    return result


def print_report(result):
    print("=== boot classification: tag=%s rc=%s ===" % (result["tag"], result["rc"]))
    print("loader log : %s" % (result["loader_log"] or "(none)"))
    print("boot log   : %s" % (result["boot_log"] or "(none)"))
    print("ips        : %s" % (result["ips_file"] or "(none after boot start)"))
    if result["ips_parse_error"]:
        print("ips error  : %s" % result["ips_parse_error"])

    print("plugins    : %d %s" % (result["plugins_loaded"], result["plugin_names"]))
    if result["attach_failures"]:
        addrs = ", ".join(
            "%s@%s" % (f["plugin"], f["address"]) for f in result["attach_failures"]
        )
        print("attach fail: %d %s" % (result["attach_failures_count"], addrs))
    else:
        print("attach fail: 0")

    exc = result["exception"]
    term = result["termination"]
    print(
        "exception  : type=%s signal=%s"
        % (exc["type"] or "-", exc["signal"] or "-")
    )
    print(
        "termination: namespace=%s indicator=%s"
        % (term["namespace"] or "-", term["indicator"] or "-")
    )
    if result["faulting_frames"]:
        print("faulting frames (top %d):" % len(result["faulting_frames"]))
        for i, frame in enumerate(result["faulting_frames"], 1):
            print(
                "  %d. %s +0x%x %s"
                % (
                    i,
                    frame["image"],
                    frame["image_offset"] or 0,
                    frame["symbol"] or "(no symbol)",
                )
            )

    print("%-24s %-12s %s" % ("criterion", "value", "status"))
    for item in result["criteria"]:
        print(
            "%-24s %-12s %s"
            % (item["criterion"], item["value"], "PASS" if item["pass"] else "FAIL")
        )
    print("VERDICT: %s" % result["verdict"])


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Classify a CP2077 boot from RED4ext logs and .ips crashes."
    )
    parser.add_argument("--tag", required=True, help="boot tag (out/boot-<tag>.log)")
    parser.add_argument("--rc", required=True, type=int, help="game exit code")
    parser.add_argument(
        "--game",
        default=DEFAULT_GAME,
        help="game directory (default: $GAME / $CP2077_GAME or %s)" % DEFAULT_GAME,
    )
    parser.add_argument("--log", help="explicit RED4ext loader log")
    parser.add_argument("--boot-log", help="explicit out/boot-<tag>.log")
    parser.add_argument(
        "--ips-dir",
        default=os.path.expanduser("~/Library/Logs/DiagnosticReports"),
        help="DiagnosticReports directory",
    )
    parser.add_argument(
        "--expected-plugins",
        type=int,
        default=6,
        help="minimum loaded plugins for PASS (default: 6, the full mod set)",
    )
    parser.add_argument(
        "--require-plugin",
        action="append",
        default=None,
        metavar="NAME",
        help="require a loaded plugin whose name contains NAME (repeatable)",
    )
    parser.add_argument(
        "--boot-start",
        help="boot start time (epoch seconds or ISO 8601); default: boot log mtime",
    )
    parser.add_argument(
        "--json-out", help="verdict JSON path (default: out/boot-<tag>-verdict.json)"
    )
    args = parser.parse_args(argv)

    result = classify(args)
    print_report(result)

    out_path = args.json_out or str(
        ROOT / "out" / ("boot-%s-verdict.json" % args.tag.replace("/", "_"))
    )
    os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
    with open(out_path, "w", encoding="utf-8") as fh:
        json.dump(result, fh, indent=2, sort_keys=True)
        fh.write("\n")
    print("verdict json: %s" % out_path)

    return 0 if result["pass"] else 1


if __name__ == "__main__":
    sys.exit(main())
