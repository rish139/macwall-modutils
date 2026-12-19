#!/usr/bin/env python3
"""Orchestrate the existing static preflight tools and aggregate their real exit codes.

Stages
  per dylib : triage, lint, hook_preflight, loadcheck, golden
  global    : gen_tables --compare, db_fix dry run

Each stage is a subprocess run with cwd=repo root. Its stdout+stderr goes to
out/infra/preflight/<stage>.log and its exit code is mapped 0 -> PASS,
non-zero -> FAIL. Anything that cannot run is SKIP:<reason>, never PASS.
No check is re-implemented here. The game is never launched and db_fix is
never given --apply.

Exit: 0 no FAIL, 1 any FAIL (or any SKIP with --strict), 2 usage.
"""
from __future__ import annotations

import argparse
import json
import os
import shlex
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TOOLS = ROOT / "tools"
INFRA = ROOT / "out" / "infra"
LOG_DIR = INFRA / "preflight"
GOLDEN_DIR = ROOT / "out" / "golden"
DEFAULT_DB = "data/epic25_db.json"
DEFAULT_JSON = INFRA / "preflight.json"
DEFAULT_TIMEOUT = 300

PER_DYLIB_STAGES = ("triage", "lint", "hook_preflight", "loadcheck", "golden")
TOOL_FOR = {
    "triage": "plugin_triage.py",
    "lint": "table_lint.py",
    "hook_preflight": "hook_preflight.py",
    "loadcheck": "plugin_loadcheck.py",
    "golden": "golden_oracle.py",
    "gen_tables": "gen_tables.py",
    "db_fix": "db_fix.py",
}


def positive_int(value: str) -> int:
    try:
        n = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError("expected an integer")
    if n <= 0:
        raise argparse.ArgumentTypeError("must be > 0")
    return n


def resolve(path) -> Path:
    p = Path(path).expanduser()
    return p if p.is_absolute() else (ROOT / p)


def rel(path: Path) -> str:
    try:
        return str(path.resolve().relative_to(ROOT))
    except (ValueError, OSError):
        return str(path)


def dylib_stem(path: Path) -> str:
    name = path.name
    return name[: -len(".dylib")] if name.endswith(".dylib") else path.stem


def tail_detail(path: Path, limit: int = 120) -> str:
    try:
        with path.open("rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            fh.seek(max(0, size - 4096))
            data = fh.read().decode("utf-8", "replace")
    except OSError:
        return ""
    lines = [line.strip() for line in data.splitlines() if line.strip()]
    if not lines:
        return ""
    text = lines[-1]
    return text if len(text) <= limit else text[: limit - 3] + "..."


def write_skip_log(log_path: Path, reason: str, command: list[str]) -> None:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log_path.write_text(
        "$ %s\n\nSKIP:%s\n" % (" ".join(shlex.quote(c) for c in command), reason),
        encoding="utf-8",
    )


def run_stage(
    stage: str,
    target: str,
    tool: Path,
    tool_args: list[str],
    log_path: Path,
    timeout: int,
    skip_reason: str | None = None,
) -> dict:
    command = [sys.executable, str(tool)] + tool_args
    record = {
        "stage": stage,
        "target": target,
        "status": "",
        "exit_code": None,
        "command": command,
        "log": rel(log_path),
        "detail": "",
    }
    if skip_reason is not None:
        write_skip_log(log_path, skip_reason, command)
        record.update(status="SKIP:" + skip_reason, detail=skip_reason)
        return record
    if not tool.is_file():
        write_skip_log(log_path, "missing-tool", command)
        record.update(status="SKIP:missing-tool", detail="tool not found: %s" % rel(tool))
        return record

    log_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        with log_path.open("w", encoding="utf-8") as fh:
            fh.write("$ %s\n\n" % " ".join(shlex.quote(c) for c in command))
            fh.flush()
            proc = subprocess.run(
                command,
                cwd=str(ROOT),
                stdout=fh,
                stderr=subprocess.STDOUT,
                timeout=timeout,
            )
        code = proc.returncode
        if code == 0:
            record.update(status="PASS", exit_code=0, detail="exit=0")
        else:
            record.update(
                status="FAIL",
                exit_code=code,
                detail="exit=%d: %s" % (code, tail_detail(log_path)),
            )
        return record
    except subprocess.TimeoutExpired:
        with log_path.open("a", encoding="utf-8") as fh:
            fh.write("\npreflight: timeout after %ss; child killed\n" % timeout)
        record.update(status="SKIP:timeout", detail="timeout after %ss" % timeout)
        return record
    except OSError as exc:
        record.update(status="SKIP:error", detail="could not run tool: %s" % exc)
        return record


def game_binary(game: Path) -> Path:
    return game / "Cyberpunk2077.app" / "Contents" / "MacOS" / "Cyberpunk2077"


def game_plugins(game: Path) -> Path:
    return game / "red4ext" / "plugins"


def per_dylib_records(args, dylibs: list[Path]) -> list[dict]:
    records = []
    db_path = resolve(args.db)
    game = resolve(args.game) if args.game else None
    binary = game_binary(game) if game else None
    plugins = game_plugins(game) if game else None
    for dylib in dylibs:
        target_path = resolve(dylib)
        target = target_path.name
        stem = dylib_stem(target_path)
        golden_path = GOLDEN_DIR / (stem + ".json")
        for stage in PER_DYLIB_STAGES:
            tool = TOOLS / TOOL_FOR[stage]
            log_name = "%s.log" % stage if len(dylibs) == 1 else "%s.%s.log" % (stage, stem)
            log_path = LOG_DIR / log_name
            skip = None
            if not target_path.is_file():
                skip = "missing-dylib"
            elif not tool.is_file():
                skip = "missing-tool"
            elif stage != "loadcheck" and not db_path.is_file():
                skip = "missing-db"
            elif stage == "golden" and not golden_path.is_file():
                skip = "no-golden"

            if stage == "triage":
                tool_args = [str(target_path), "--db", str(db_path), "--no-write"]
            elif stage == "lint":
                tool_args = ["--dylib", str(target_path), "--db", str(db_path)]
            elif stage == "hook_preflight":
                tool_args = [
                    "--dylib",
                    str(target_path),
                    "--db",
                    str(db_path),
                    "--json",
                    str(LOG_DIR / ("hook_preflight.%s.json" % stem)),
                ]
                if binary and binary.is_file():
                    tool_args += ["--binary", str(binary)]
            elif stage == "loadcheck":
                tool_args = [
                    "--dylib",
                    str(target_path),
                    "--outdir",
                    str(LOG_DIR / "loadcheck"),
                ]
                if plugins and plugins.is_dir():
                    tool_args += ["--plugins-dir", str(plugins)]
            else:
                tool_args = [
                    "--check",
                    str(target_path),
                    "--against",
                    str(golden_path),
                    "--db",
                    str(db_path),
                ]
                if binary and binary.is_file():
                    tool_args += ["--binary", str(binary)]
            records.append(
                run_stage(stage, target, tool, tool_args, log_path, args.timeout, skip)
            )
    return records


def global_records(args) -> list[dict]:
    records = []
    db_path = resolve(args.db)
    gen_tool = TOOLS / TOOL_FOR["gen_tables"]
    gen_args = ["--only", "all", "--emit", "json", "--db", str(db_path),
                "--strict-compare", "--dry-run"]
    if args.compare_tables:
        reference = resolve(args.compare_tables)
        gen_args += ["--compare", str(reference)]
        target = reference.name
        skip = None
        if not gen_tool.is_file():
            skip = "missing-tool"
        elif not reference.is_file():
            skip = "missing-table-reference"
        elif not db_path.is_file():
            skip = "missing-db"
    else:
        target = "-"
        skip = "no-table-reference" if gen_tool.is_file() else "missing-tool"
    records.append(
        run_stage(
            "gen_tables",
            target,
            gen_tool,
            gen_args,
            LOG_DIR / "gen_tables.log",
            args.timeout,
            skip,
        )
    )

    db_tool = TOOLS / TOOL_FOR["db_fix"]
    skip = None if db_path.is_file() else "missing-db"
    records.append(
        run_stage(
            "db_fix",
            str(Path(args.db)),
            db_tool,
            ["--db", str(db_path)],
            LOG_DIR / "db_fix.log",
            args.timeout,
            skip,
        )
    )
    return records


def print_table(records: list[dict]) -> None:
    header = ("STATUS", "stage", "target", "detail")
    rows = [(r["status"], r["stage"], r["target"], r["detail"]) for r in records]
    widths = [len(header[i]) for i in range(3)]
    for row in rows:
        for i in range(3):
            widths[i] = max(widths[i], len(row[i]))
    print("%-*s  %-*s  %-*s  (%s)" % (
        widths[0], header[0], widths[1], header[1], widths[2], header[2], header[3]))
    for status, stage, target, detail in rows:
        print("%-*s  %-*s  %-*s  (%s)" % (
            widths[0], status, widths[1], stage, widths[2], target, detail))


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        prog="preflight.py",
        description="Orchestrate the existing static preflight tools as subprocesses and "
                    "aggregate their real exit codes. No check is re-implemented. The game "
                    "is never launched; db_fix runs as a dry run only.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "stages:\n"
            "  per dylib : triage, lint, hook_preflight, loadcheck, golden\n"
            "  global    : gen_tables --compare, db_fix (dry run)\n"
            "\n"
            "exit: 0 no FAIL, 1 any FAIL (or any SKIP with --strict), 2 usage\n"
        ),
    )
    parser.add_argument("--dylib", action="append", default=[], metavar="PATH",
                        help="plugin dylib to check (repeatable)")
    parser.add_argument("--db", default=DEFAULT_DB, metavar="PATH",
                        help="Epic address DB (default: %s)" % DEFAULT_DB)
    parser.add_argument("--game", default=None, metavar="DIR",
                        help="game install directory, used to locate the binary and plugins")
    parser.add_argument("--compare-tables", default=None, metavar="PATH",
                        help="known-good table for gen_tables --compare")
    parser.add_argument("--json", default=str(DEFAULT_JSON), metavar="PATH",
                        help="write the machine-readable report here (default: %s)"
                             % rel(DEFAULT_JSON))
    parser.add_argument("--timeout", type=positive_int, default=DEFAULT_TIMEOUT, metavar="SEC",
                        help="per-stage timeout in seconds (default: %d)" % DEFAULT_TIMEOUT)
    parser.add_argument("--strict", action="store_true",
                        help="treat any SKIP as a failure")
    parser.add_argument("--quiet", action="store_true",
                        help="only print the summary line")
    args = parser.parse_args(argv)

    dylibs = [Path(p) for p in args.dylib]
    records = []
    if dylibs:
        records += per_dylib_records(args, dylibs)
    else:
        for stage in PER_DYLIB_STAGES:
            tool = TOOLS / TOOL_FOR[stage]
            records.append(
                run_stage(
                    stage,
                    "-",
                    tool,
                    [],
                    LOG_DIR / ("%s.log" % stage),
                    args.timeout,
                    "no-dylib",
                )
            )
    records += global_records(args)

    counts = {"PASS": 0, "FAIL": 0, "SKIP": 0}
    for record in records:
        if record["status"] == "PASS":
            counts["PASS"] += 1
            record["verdict"] = "PASS"
        elif record["status"] == "FAIL":
            counts["FAIL"] += 1
            record["verdict"] = "FAIL"
        else:
            counts["SKIP"] += 1
            record["verdict"] = "SKIP"

    any_fail = counts["FAIL"] > 0
    any_skip = counts["SKIP"] > 0
    exit_code = 1 if (any_fail or (args.strict and any_skip)) else 0
    verdict = "FAIL" if exit_code else "PASS"

    if not args.quiet:
        print_table(records)
    print(
        "summary: PASS=%d FAIL=%d SKIP=%d%s verdict=%s exit=%d"
        % (counts["PASS"], counts["FAIL"], counts["SKIP"],
           " strict" if args.strict else "", verdict, exit_code)
    )

    payload = {
        "generated": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "repo": str(ROOT),
        "dylibs": [str(d) for d in dylibs],
        "db": args.db,
        "compare_tables": args.compare_tables,
        "timeout": args.timeout,
        "strict": bool(args.strict),
        "stages": records,
        "summary": {
            "PASS": counts["PASS"],
            "FAIL": counts["FAIL"],
            "SKIP": counts["SKIP"],
            "verdict": verdict,
            "exit_code": exit_code,
        },
    }
    json_path = resolve(args.json)
    try:
        json_path.parent.mkdir(parents=True, exist_ok=True)
        json_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    except OSError as exc:
        print("preflight: cannot write %s: %s" % (json_path, exc), file=sys.stderr)
        return 2
    if not args.quiet:
        print("json: %s" % rel(json_path))
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
