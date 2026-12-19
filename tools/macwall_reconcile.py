#!/usr/bin/env python3
"""Reconcile the staged macOS mod tree against data/compat_rules.json.

    python3 tools/macwall_reconcile.py [--game DIR] [--check|--apply] [--json PATH] [--report PATH]

--check (default) is read-only: exit 0 clean, 1 drift/violations, 2 usage.
--apply applies every matching open rule (evidence/expect-gated), then re-checks and exits 0
only if the tree is clean. Reports are written only for --apply (or when --json/--report is
passed explicitly), under out/macwall/ by default.

The tool never touches anything outside <game>/r6/tweaks, <game>/r6/scripts,
<game>/r6/input and <game>/archive/Mac/mod.
"""

from __future__ import annotations

import argparse
import datetime
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import macwall_rules as R  # noqa: E402

DEFAULT_GAME = (os.environ.get("GAME") or os.environ.get("CP2077_GAME")
                or "/Users/Shared/Epic Games/Cyberpunk2077")
DEFAULT_JSON = os.path.join(R.REPO_ROOT, "out", "macwall", "reconcile.json")
DEFAULT_REPORT = os.path.join(R.REPO_ROOT, "out", "macwall", "reconcile.report.md")

ALLOWED_PREFIXES = (
    "r6/tweaks/",
    "r6/scripts/",
    "r6/input/",
    "archive/Mac/mod/",
)


def _fmt_match(m):
    detail = m.get("detail")
    if isinstance(detail, dict):
        detail = ", ".join("%s=%s" % (k, v) for k, v in detail.items())
    return "%s %s:%s%s" % (m.get("rule"), m.get("file"), m.get("line"),
                           (" " + str(detail)) if detail else "")


def _scope(game, rule):
    """Files the rule scans (computed; the invariant's candidate set)."""
    return R.candidate_files(game, rule)


def _matches(game, rule):
    """Files the rule actually flags (computed; never hand-authored)."""
    seen = []
    for m in R.scan(game, rule):
        rel = m.get("file") or ""
        if rel and rel not in seen:
            seen.append(rel)
    return seen


def _write(path, text):
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(text)


def build_report(game, rules, before, applied, after, mode):
    now = datetime.datetime.now().astimezone().isoformat(timespec="seconds")
    lines = [
        "# macwall reconcile report",
        "",
        "- generated: %s" % now,
        "- mode: `%s`" % mode,
        "- game: `%s`" % game,
        "- result: **%s**" % ("CLEAN" if after["clean"] else "NOT CLEAN"),
        "",
        "## Rule applicability (computed)",
        "",
        "| rule | class | status | scope | matches |",
        "|---|---|---|---|---|",
    ]
    for rule in rules:
        scope = _scope(game, rule)
        matched = _matches(game, rule)
        shown = ", ".join("`%s`" % f for f in matched) if matched else "-"
        lines.append("| `%s` | %s | %s | %d | %s |"
                     % (rule.get("id"), rule.get("class"), rule.get("status"),
                        len(scope), shown))
    lines += ["", "## Before", "", "```text"]
    if before["drift"] or before["violations"]:
        lines += [_fmt_match(m) for m in before["drift"]]
        lines += ["VIOLATION " + _fmt_match(m) for m in before["violations"]]
    else:
        lines.append("clean")
    lines += ["```", ""]

    if applied is not None:
        lines += ["## Apply", "", "| rule | applied | changed | refused | reason |",
                  "|---|---|---|---|---|"]
        for a in applied:
            lines.append("| `%s` | %s | %s | %s | %s |"
                         % (a.get("rule"), a.get("applied"),
                            ", ".join("`%s`" % c for c in a.get("changed", [])) or "-",
                            a.get("refused"), a.get("reason") or "-"))
        lines += ["", "## After", "", "```text"]
        if after["drift"] or after["violations"]:
            lines += [_fmt_match(m) for m in after["drift"]]
            lines += ["VIOLATION " + _fmt_match(m) for m in after["violations"]]
        else:
            lines.append("clean")
        lines += ["```", ""]
    return "\n".join(lines)


def main(argv=None):
    ap = argparse.ArgumentParser(
        description="Check or apply evidence-gated compatibility rules to a staged game tree.")
    ap.add_argument("--game", default=DEFAULT_GAME, help="game root (default: Epic install)")
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true", help="read-only check (default)")
    mode.add_argument("--apply", action="store_true", help="apply open rules, then re-check")
    ap.add_argument("--json", default=None, help="JSON output path (default: %s)" % DEFAULT_JSON)
    ap.add_argument("--report", default=None,
                    help="markdown report path (default: %s)" % DEFAULT_REPORT)
    args = ap.parse_args(argv)

    apply_mode = bool(args.apply)
    explicit_output = args.json is not None or args.report is not None
    json_path = args.json or DEFAULT_JSON
    report_path = args.report or DEFAULT_REPORT

    game = os.path.abspath(args.game)
    if not os.path.isdir(game):
        print("error: game directory not found: %s" % game, file=sys.stderr)
        return 2

    try:
        rules = R.load_rules()["rules"]
    except (OSError, ValueError) as exc:
        print("error: cannot load compat rules: %s" % exc, file=sys.stderr)
        return 2

    before = R.check(game, rules)

    print("macwall reconcile (%s) game=%s" % ("apply" if apply_mode else "check", game))
    for rule in rules:
        scope = _scope(game, rule)
        matched = _matches(game, rule)
        print("applies_to %-42s status=%-8s scope=%d matches=%d%s"
              % (rule.get("id"), rule.get("status"), len(scope), len(matched),
                 (": " + ", ".join(matched)) if matched else ""))

    if before["drift"] or before["violations"]:
        print("\ndrift/violations:")
        for m in before["drift"]:
            print("  DRIFT " + _fmt_match(m))
        for m in before["violations"]:
            print("  VIOLATION " + _fmt_match(m))
    else:
        print("\nclean before apply")

    applied = None
    after = before
    if apply_mode:
        applied = []
        print("\napplying open rules:")
        for rule in rules:
            if rule.get("status") != "open":
                continue
            matches = R.scan(game, rule)
            if not matches:
                continue
            res = R.apply_rule(game, rule, matches)
            # Safety: never write outside the allowed tree, even if a rule is edited wrongly.
            for rel in res.get("changed", []):
                if not any(rel.startswith(p) for p in ALLOWED_PREFIXES):
                    print("  REFUSED %s: path outside allowed tree: %s" % (res["rule"], rel),
                          file=sys.stderr)
                    res.update(applied=0, changed=[], refused=True,
                               reason="path outside allowed tree: " + rel)
            applied.append(res)
            print("  %-42s applied=%d changed=%s refused=%s %s"
                  % (res["rule"], res["applied"], res["changed"], res["refused"],
                     res.get("reason") or ""))
        after = R.check(game, rules)
        print("\nafter apply: %s" % ("CLEAN" if after["clean"] else "NOT CLEAN"))
        for m in after["drift"]:
            print("  DRIFT " + _fmt_match(m))
        for m in after["violations"]:
            print("  VIOLATION " + _fmt_match(m))
    else:
        print("\nafter: %s" % ("CLEAN" if before["clean"] else "NOT CLEAN"))

    if apply_mode or explicit_output:
        payload = {
            "generated": datetime.datetime.now().astimezone().isoformat(timespec="seconds"),
            "mode": "apply" if apply_mode else "check",
            "game": game,
            "applies_to": {r.get("id"): {"scope": _scope(game, r), "matches": _matches(game, r)}
                           for r in rules},
            "before": before,
            "applied": applied,
            "after": after,
        }
        _write(json_path, json.dumps(payload, indent=1) + "\n")
        _write(report_path, build_report(game, rules, before, applied, after,
                                         "apply" if apply_mode else "check"))
        print("wrote %s" % json_path)
        print("wrote %s" % report_path)

    final = after if apply_mode else before
    return 0 if final["clean"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
