#!/usr/bin/env python3
"""Compatibility-rule engine for the staged macOS mod set (stdlib only).

Checkers report, rules act, manifests declare. No per-mod branch lives here: every rule is
selected by its evidence/class and applied uniformly to the files its scan_globs match.

Public API (stable; imported by macwall_reconcile.py and macwall_admit.py):
    load_rules(path="data/compat_rules.json") -> dict
    scan(game_dir, rule) -> list[dict]
    apply_rule(game_dir, rule, matches, backup=False) -> dict
    check(game_dir, rules) -> {"clean", "drift", "violations"}

`scan` implements ** itself with os.walk + fnmatch-style translation; it does not rely on
pathlib.glob expanding recursive patterns.

Actionable classes (an open rule may rewrite files, expect-gated, atomic per file):
    yaml_property_alias  rename a YAML key (`action.rename_key_to`)
    yaml_flat_escape     mark a YAML node `$props: <props>` and wrap its value `<wrap>("...")`
    file_edit            replace every line matching `applies_when.regex` with one literal line
The remaining classes are check-only invariants and never mutate.
"""

from __future__ import annotations

import fnmatch
import json
import os
import re
import shutil
import sys
import tempfile

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_RULES = os.path.join(REPO_ROOT, "data", "compat_rules.json")


def resolve_manifest(root=REPO_ROOT):
    """Path to the manifest the tools read and edit by default.

    The tracked `mods.yaml` is the public, redacted manifest; when the optional
    local full manifest exists at `private/mods.full.yaml` it wins. Explicit
    `--config` arguments always override this default.
    """
    full = os.path.join(root, "private", "mods.full.yaml")
    if os.path.isfile(full):
        return full
    return os.path.join(root, "mods.yaml")


DEFAULT_CONFIG = resolve_manifest()
DEFAULT_GAME = (os.environ.get("GAME") or os.environ.get("CP2077_GAME")
                or "/Users/Shared/Epic Games/Cyberpunk2077")

SUPPORTED = {"yaml_property_alias", "yaml_flat_escape", "file_edit", "archive_pairing",
             "script_staging", "input_fragments", "deferred_absent"}
# Classes whose matches are drift an open rule can fix; every other class is a check-only invariant.
ACTIONABLE = {"yaml_property_alias", "yaml_flat_escape", "file_edit"}


def _resolve_rules_path(path):
    if os.path.isabs(path):
        return path
    if os.path.exists(path):
        return path
    return os.path.join(REPO_ROOT, path)


def load_rules(path="data/compat_rules.json"):
    """Load and shape the rules file. Returns the whole document ({"about", "rules"})."""
    with open(_resolve_rules_path(path), "r", encoding="utf-8") as fh:
        doc = json.load(fh)
    if not isinstance(doc, dict) or not isinstance(doc.get("rules"), list):
        raise ValueError("compat rules must be an object with a 'rules' list")
    return doc


# ----------------------------------------------------------------------------- globbing


def _glob_to_regex(pattern):
    """Translate a repo-relative glob where ** crosses '/', but * does not."""
    out = []
    i = 0
    n = len(pattern)
    while i < n:
        if pattern.startswith("**/", i):
            out.append("(?:.*/)?")
            i += 3
        elif pattern.startswith("**", i):
            out.append(".*")
            i += 2
        elif pattern[i] == "*":
            out.append("[^/]*")
            i += 1
        elif pattern[i] == "?":
            out.append("[^/]")
            i += 1
        else:
            out.append(re.escape(pattern[i]))
            i += 1
    return re.compile("^" + "".join(out) + "$")


def _walk_files(game_dir):
    for root, _dirs, files in os.walk(game_dir):
        for name in files:
            full = os.path.join(root, name)
            rel = os.path.relpath(full, game_dir).replace(os.sep, "/")
            yield rel, full


def iter_glob_files(game_dir, globs):
    """Yield (relpath, abspath) for every file matching any of the globs, stable-sorted."""
    if not globs:
        return []
    regexes = [_glob_to_regex(g.replace("\\", "/")) for g in globs]
    found = {}
    for rel, full in _walk_files(game_dir):
        if any(rx.match(rel) for rx in regexes):
            found[rel] = full
    return sorted(found.items())


def candidate_files(game_dir, rule):
    """The files this rule would look at, independent of whether an invariant is violated."""
    return [rel for rel, _ in iter_glob_files(game_dir, rule.get("scan_globs") or [])]


# ----------------------------------------------------------------------------- scanning


def _entry(rule, rel, line, detail):
    return {"rule": rule.get("id", "?"), "file": rel, "line": line, "detail": detail}


def _scan_yaml_key(game_dir, rule):
    key = (rule.get("applies_when") or {}).get("key")
    if not key:
        return [_entry(rule, "", 0, "SKIP:missing-applies_when.key")]
    rx = re.compile(r"^(\s*)" + re.escape(key) + r"\s*:")
    out = []
    for rel, full in iter_glob_files(game_dir, rule.get("scan_globs") or []):
        try:
            with open(full, "r", encoding="utf-8", errors="replace") as fh:
                for lineno, line in enumerate(fh, 1):
                    if rx.match(line):
                        out.append(_entry(rule, rel, lineno, {"key": key}))
        except OSError as exc:
            out.append(_entry(rule, rel, 0, f"SKIP:unreadable:{exc}"))
    return out


def _scan_archive_pairing(game_dir, rule):
    out = []
    for rel, full in iter_glob_files(game_dir, rule.get("scan_globs") or []):
        if not rel.endswith(".archive.xl"):
            continue
        base = full[:-3]  # strip '.xl'
        if not os.path.isfile(base):
            out.append(_entry(rule, rel, 0, "missing base " + rel[:-3]))
    return out


def _scan_script_staging(game_dir, rule):
    out = []
    dup = os.path.join(game_dir, "r6", "scripts", "zz_epic_tweakxl")
    if os.path.exists(dup):
        out.append(_entry(rule, "r6/scripts/zz_epic_tweakxl", 0, "duplicate staging dir present"))
    for rel, _full in iter_glob_files(game_dir, ["r6/**/*.reds"]):
        if not rel.startswith("r6/scripts/"):
            out.append(_entry(rule, rel, 0, ".reds outside r6/scripts"))
    return out


def _scan_input_fragments(game_dir, rule):
    fragments = iter_glob_files(game_dir, rule.get("scan_globs") or ["r6/input/**/*.xml"])
    if not fragments:
        return []
    outputs = ((rule.get("check") or {}).get("outputs")
               or ["r6/cache/inputContexts.xml", "r6/cache/inputUserMappings.xml",
                   "engine/config/platform/mac/input_loader.ini"])
    out = []
    out_mtime = {}
    for rel in outputs:
        full = os.path.join(game_dir, rel)
        out_mtime[rel] = os.path.getmtime(full) if os.path.isfile(full) else None
    for rel, full in fragments:
        fmtime = os.path.getmtime(full)
        stale = [o for o, mt in out_mtime.items() if mt is None or fmtime > mt]
        if stale:
            out.append(_entry(rule, rel, 0, "stale merge outputs: " + ", ".join(stale)))
    return out


def _scan_deferred_absent(game_dir, rule):
    root = os.path.join(game_dir, "archive", "Mac", "mod")
    out = []
    for name in rule.get("deferred_files") or []:
        rel = "archive/Mac/mod/" + name
        if os.path.exists(os.path.join(root, name)):
            out.append(_entry(rule, rel, 0, "deferred file present"))
    return out


def _split_eol(line):
    """Split a raw line into (body, eol); the eol is the file's own ("\\r\\n", "\\n" or "")."""
    if line.endswith("\r\n"):
        return line[:-2], "\r\n"
    if line.endswith("\n"):
        return line[:-1], "\n"
    return line, ""


def _read_lines(full):
    """Read a file keeping its original line endings (no universal-newline translation)."""
    with open(full, "r", encoding="utf-8", errors="replace", newline="") as fh:
        return fh.readlines()


def _key_line_rx(key):
    return re.compile(r"^([ \t]*)" + re.escape(key) + r"[ \t]*:[ \t]*(.*?)[ \t]*$")


def _props_line_rx(props):
    return re.compile(r"^([ \t]*)\$props[ \t]*:[ \t]*" + re.escape(props) + r"[ \t]*$")


def _escaped_value(value, wrap):
    """True when `value` is already `<wrap>("...")`, i.e. the escape was applied before."""
    return value.startswith(wrap + "(") and value.endswith(")")


def _flat_escape_action(rule):
    """((key, props, wrap), "") for a yaml_flat_escape rule, else (None, reason)."""
    spec = rule.get("action") or {}
    key = (rule.get("applies_when") or {}).get("key")
    props = spec.get("props")
    wrap = spec.get("wrap")
    if not key or not props or not wrap:
        return None, "SKIP:missing-applies_when.key-or-action.props/wrap"
    return (key, props, wrap), ""


def _file_edit_rx(rule):
    """(compiled applies_when.regex, "") for a file_edit rule, else (None, reason)."""
    pattern = (rule.get("applies_when") or {}).get("regex")
    if not pattern or (rule.get("action") or {}).get("replacement") is None:
        return None, "SKIP:missing-applies_when.regex-or-action.replacement"
    try:
        return re.compile(pattern), ""
    except re.error as exc:
        return None, "SKIP:bad-applies_when.regex:%s" % exc


def _scan_yaml_flat_escape(game_dir, rule):
    """Flag `key:` lines whose node still needs `$props: <props>` plus a `<wrap>("...")` value.

    A node is clean (no match) only when the value is already wrapped AND the line right above
    the key, at the same indent, is already `$props: <props>` - so a second scan finds nothing.
    """
    spec, reason = _flat_escape_action(rule)
    if reason:
        return [_entry(rule, "", 0, reason)]
    key, props, wrap = spec
    key_rx = _key_line_rx(key)
    props_rx = _props_line_rx(props)
    out = []
    for rel, full in iter_glob_files(game_dir, rule.get("scan_globs") or []):
        try:
            lines = _read_lines(full)
        except OSError as exc:
            out.append(_entry(rule, rel, 0, "SKIP:unreadable:%s" % exc))
            continue
        for idx, raw in enumerate(lines):
            m = key_rx.match(_split_eol(raw)[0])
            if not m:
                continue
            above = props_rx.match(_split_eol(lines[idx - 1])[0]) if idx else None
            if _escaped_value(m.group(2), wrap) and above and above.group(1) == m.group(1):
                continue
            out.append(_entry(rule, rel, idx + 1, {"key": key}))
    return out


def _scan_file_edit(game_dir, rule):
    """Flag lines still matching `applies_when.regex`; an already-replaced line never matches."""
    rx, reason = _file_edit_rx(rule)
    if reason:
        return [_entry(rule, "", 0, reason)]
    out = []
    for rel, full in iter_glob_files(game_dir, rule.get("scan_globs") or []):
        try:
            lines = _read_lines(full)
        except OSError as exc:
            out.append(_entry(rule, rel, 0, "SKIP:unreadable:%s" % exc))
            continue
        for idx, raw in enumerate(lines, 1):
            if rx.search(_split_eol(raw)[0]):
                out.append(_entry(rule, rel, idx, {"find": rx.pattern}))
    return out


_SCANNERS = {
    "yaml_property_alias": _scan_yaml_key,
    "yaml_flat_escape": _scan_yaml_flat_escape,
    "file_edit": _scan_file_edit,
    "archive_pairing": _scan_archive_pairing,
    "script_staging": _scan_script_staging,
    "input_fragments": _scan_input_fragments,
    "deferred_absent": _scan_deferred_absent,
}


def scan(game_dir, rule):
    """Return matches for one rule. Unknown classes never crash; they produce no fake PASS."""
    cls = rule.get("class")
    fn = _SCANNERS.get(cls)
    if fn is None:
        return [_entry(rule, "", 0, "SKIP:unsupported-class:" + str(cls))]
    return fn(game_dir, rule)


# ----------------------------------------------------------------------------- applying


def _atomic_write(path, text, backup):
    parent = os.path.dirname(path) or "."
    if backup:
        shutil.copy2(path, path + ".bak")
    fd, tmp = tempfile.mkstemp(prefix=".macwall-", dir=parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def _expect_refusal(rule, matches, verb="apply"):
    """Refusal reason when the rule's `expect.max_occurrences` guard is exceeded, else ''."""
    expect = rule.get("expect") or {}
    max_occ = expect.get("max_occurrences")
    if max_occ is not None and len(matches) > max_occ:
        return ("expect.max_occurrences=%s exceeded by %d matches; refusing to %s"
                % (max_occ, len(matches), verb))
    return ""


def _match_lines(matches):
    """Group the matched line numbers per file (a match without a line contributes none)."""
    per_file = {}
    for m in matches:
        rel = m.get("file")
        if not rel:
            continue
        per_file.setdefault(rel, [])
        if m.get("line"):
            per_file[rel].append(m["line"])
    return per_file


def _read_for_apply(game_dir, rel, result):
    """(lines, "") for a matched file, else (None, refusal reason); never writes."""
    full = os.path.join(game_dir, rel)
    if not os.path.isfile(full):
        result.update(refused=True, reason="file vanished since scan: " + rel)
        return None, result["reason"]
    try:
        return _read_lines(full), ""
    except OSError as exc:
        result.update(refused=True, reason="unreadable %s: %s" % (rel, exc))
        return None, result["reason"]


def _apply_yaml_property_alias(game_dir, rule, matches, backup, result):
    new_key = (rule.get("action") or {}).get("rename_key_to")
    kind = (rule.get("applies_when") or {}).get("kind")
    if kind != "yaml_key" or not new_key:
        result.update(refused=True,
                      reason="check-only rule (class=yaml_property_alias); no automatic action")
        return result
    reason = _expect_refusal(rule, matches, "rename")
    if reason:
        result.update(refused=True, reason=reason)
        return result

    old_key = (rule.get("applies_when") or {}).get("key")
    if not old_key:
        result.update(refused=True, reason="SKIP:missing-applies_when.key")
        return result

    rx = re.compile(r"^(\s*)" + re.escape(old_key) + r"(\s*:.*)$")
    per_file = _match_lines(matches)
    for rel in sorted(per_file):
        lines, reason = _read_for_apply(game_dir, rel, result)
        if lines is None:
            return result
        changed = 0
        wanted = {ln for ln in per_file[rel] if ln}
        for idx, line in enumerate(lines, 1):
            if wanted and idx not in wanted:
                continue
            new_line, n = rx.subn(lambda m: m.group(1) + new_key + m.group(2), line, count=1)
            if n:
                lines[idx - 1] = new_line
                changed += 1
        if changed:
            _atomic_write(os.path.join(game_dir, rel), "".join(lines), backup)
            result["applied"] += changed
            result["changed"].append(rel)

    if not result["applied"]:
        result["reason"] = "nothing to change (already clean)"
    return result


def _apply_yaml_flat_escape(game_dir, rule, matches, backup, result):
    """For each matched `key:` line add `$props: <props>` above it and wrap the value.

    Minimal and idempotent: only the matched line is rewritten (plus one inserted line), every
    other line keeps its bytes and each line keeps the file's own line ending.
    """
    spec, reason = _flat_escape_action(rule)
    if reason:
        result.update(refused=True, reason=reason)
        return result
    key, props, wrap = spec
    reason = _expect_refusal(rule, matches)
    if reason:
        result.update(refused=True, reason=reason)
        return result

    key_rx = _key_line_rx(key)
    props_rx = _props_line_rx(props)
    per_file = _match_lines(matches)
    for rel in sorted(per_file):
        lines, reason = _read_for_apply(game_dir, rel, result)
        if lines is None:
            return result
        wanted = {ln for ln in per_file[rel] if ln}
        out_lines = []
        changed = 0
        for idx, raw in enumerate(lines, 1):
            body, eol = _split_eol(raw)
            m = key_rx.match(body) if (not wanted or idx in wanted) else None
            if not m:
                out_lines.append(raw)
                continue
            indent, value = m.group(1), m.group(2)
            new_value = value if _escaped_value(value, wrap) else '%s("%s")' % (wrap, value)
            new_raw = indent + key + ": " + new_value + eol
            above = props_rx.match(_split_eol(out_lines[-1])[0]) if out_lines else None
            add_props = not (above and above.group(1) == indent)
            if add_props:
                out_lines.append(indent + "$props: " + props + (eol or "\n"))
            out_lines.append(new_raw)
            if add_props or new_raw != raw:
                changed += 1
        if changed:
            _atomic_write(os.path.join(game_dir, rel), "".join(out_lines), backup)
            result["applied"] += changed
            result["changed"].append(rel)

    if not result["applied"]:
        result["reason"] = "nothing to change (already clean)"
    return result


def _apply_file_edit(game_dir, rule, matches, backup, result):
    """Replace each matched whole line with `action.replacement`, keeping the line's own eol."""
    rx, reason = _file_edit_rx(rule)
    if reason:
        result.update(refused=True, reason=reason)
        return result
    replacement = (rule.get("action") or {}).get("replacement")
    reason = _expect_refusal(rule, matches)
    if reason:
        result.update(refused=True, reason=reason)
        return result

    per_file = _match_lines(matches)
    for rel in sorted(per_file):
        lines, reason = _read_for_apply(game_dir, rel, result)
        if lines is None:
            return result
        wanted = {ln for ln in per_file[rel] if ln}
        out_lines = []
        changed = 0
        for idx, raw in enumerate(lines, 1):
            body, eol = _split_eol(raw)
            if wanted and idx in wanted and body != replacement and rx.search(body):
                out_lines.append(replacement + eol)
                changed += 1
                continue
            out_lines.append(raw)
        if changed:
            _atomic_write(os.path.join(game_dir, rel), "".join(out_lines), backup)
            result["applied"] += changed
            result["changed"].append(rel)

    if not result["applied"]:
        result["reason"] = "nothing to change (already clean)"
    return result


_APPLIERS = {
    "yaml_property_alias": _apply_yaml_property_alias,
    "yaml_flat_escape": _apply_yaml_flat_escape,
    "file_edit": _apply_file_edit,
}


def apply_rule(game_dir, rule, matches, backup=False):
    """Apply one rule to its matches. Idempotent, expect-gated, atomic per file."""
    rid = rule.get("id", "?")
    result = {"rule": rid, "applied": 0, "changed": [], "refused": False, "reason": ""}
    if rule.get("status") != "open":
        result.update(refused=True, reason="rule is not open (status=%s)" % rule.get("status"))
        return result

    cls = rule.get("class")
    if cls not in SUPPORTED:
        result.update(refused=True, reason="SKIP:unsupported-class:" + str(cls))
        return result

    applier = _APPLIERS.get(cls)
    if applier is None:
        result.update(refused=True, reason="check-only rule (class=%s); no automatic action" % cls)
        return result
    return applier(game_dir, rule, list(matches or []), backup, result)


# ----------------------------------------------------------------------------- checking


def check(game_dir, rules):
    """Evaluate rules without mutating. Actionable matches are drift; invariant failures
    and unsupported classes are violations (never a fake PASS for a skipped class)."""
    drift = []
    violations = []
    for rule in rules:
        rid = rule.get("id", "?")
        if rule.get("status") == "declined":
            continue
        cls = rule.get("class")
        if cls not in SUPPORTED:
            violations.append({
                "rule": rid,
                "file": "",
                "line": 0,
                "detail": "SKIP:unsupported-class:" + str(cls),
            })
            continue
        found = scan(game_dir, rule)
        if cls in ACTIONABLE:
            for m in found:
                if str(m.get("detail", "")).startswith("SKIP:"):
                    violations.append(m)
                else:
                    drift.append(m)
        else:
            for m in found:
                if str(m.get("detail", "")).startswith("SKIP:"):
                    violations.append(m)
                else:
                    violations.append(dict(m, kind="invariant:" + str(cls)))
    return {"clean": not drift and not violations, "drift": drift, "violations": violations}


def unlock_hint():
    """Human-readable hint naming the actionable classes this engine implements."""
    return ("actionable: %s (expect.max_occurrences refusal; atomic per file)"
            % ", ".join(sorted(_APPLIERS)))


# ----------------------------------------------------------------------------- self-test


def run_self_test():
    """Temp-dir checks for the actionable transforms (never touches the repo or a game tree)."""
    checks = 0

    def check_that(cond, msg):
        nonlocal checks
        if not cond:
            raise AssertionError(msg)
        checks += 1

    flat_rule = {
        "id": "self-test.flat", "class": "yaml_flat_escape", "status": "open",
        "applies_when": {"kind": "yaml_key", "key": "attachmentSlot"},
        "action": {"kind": "flat_escape", "props": "AutoFlats", "wrap": "TweakDBID"},
        "scan_globs": ["r6/tweaks/**/*.yaml"],
        "expect": {"max_occurrences": 4},
    }
    edit_rule = {
        "id": "self-test.edit", "class": "file_edit", "status": "open",
        "applies_when": {"kind": "line_regex",
                         "regex": r"^[ \t]*Func\(\) -> Bool = false[ \t]*$"},
        "action": {"kind": "replace_line", "replacement": "  Func() -> Bool = true"},
        "scan_globs": ["r6/scripts/Mod/Config.reds"],
        "expect": {"max_occurrences": 1},
    }
    yaml_crlf = ("Node.A:\r\n"
                 "    conditions:\r\n"
                 "    -   !append\r\n"
                 "        $base: Prereqs.WeaponSlotHitPrereqCondition\r\n"
                 "        attachmentSlot: AttachmentSlots.WeaponLeft\r\n")
    yaml_fixed = ("Node.A:\r\n"
                  "    conditions:\r\n"
                  "    -   !append\r\n"
                  "        $base: Prereqs.WeaponSlotHitPrereqCondition\r\n"
                  "        $props: AutoFlats\r\n"
                  '        attachmentSlot: TweakDBID("AttachmentSlots.WeaponLeft")\r\n')
    reds_crlf = ("module Mod.Config\r\n"
                 "\r\n"
                 "class Cfg {\r\n"
                 "  // Replace false with true if you want to flip it\r\n"
                 "  Func() -> Bool = false\r\n"
                 "}\r\n")
    reds_fixed = reds_crlf.replace("  Func() -> Bool = false\r\n",
                                   "  Func() -> Bool = true\r\n")

    try:
        with tempfile.TemporaryDirectory(prefix="macwall-rules-selftest-") as td:
            tidy = os.path.join(td, "r6", "tweaks", "Mod", "Node.yaml")
            os.makedirs(os.path.dirname(tidy))
            reds = os.path.join(td, "r6", "scripts", "Mod", "Config.reds")
            os.makedirs(os.path.dirname(reds))
            for target, text in ((tidy, yaml_crlf), (reds, reds_crlf)):
                with open(target, "wb") as fh:
                    fh.write(text.encode("utf-8"))

            # 1. yaml_flat_escape: the bare node is flagged and rewritten in place
            found = scan(td, flat_rule)
            check_that(len(found) == 1 and found[0]["line"] == 5,
                       "flat escape: scan wrong: %r" % (found,))
            res = apply_rule(td, flat_rule, found)
            check_that(res["applied"] == 1 and res["changed"] == ["r6/tweaks/Mod/Node.yaml"],
                       "flat escape: apply wrong: %r" % (res,))
            with open(tidy, "rb") as fh:
                after = fh.read().decode("utf-8")
            check_that(after == yaml_fixed, "flat escape: transform wrong: %r" % (after,))
            check_that(after.count("\r\n") == yaml_crlf.count("\r\n") + 1,
                       "flat escape: CRLF endings not preserved")

            # 2. idempotency: nothing is flagged and a forced re-apply changes nothing
            check_that(scan(td, flat_rule) == [], "flat escape: escaped node still flagged")
            res = apply_rule(td, flat_rule, [dict(found[0], line=6)])
            check_that(res["applied"] == 0 and not res["refused"],
                       "flat escape: re-apply not idempotent: %r" % (res,))
            with open(tidy, "rb") as fh:
                check_that(fh.read().decode("utf-8") == after,
                           "flat escape: re-apply rewrote the file")

            # 3. the expect guard refuses before touching the file
            res = apply_rule(td, flat_rule, [dict(found[0], line=ln) for ln in (1, 2, 3, 4, 5)])
            check_that(res["refused"] and "max_occurrences=4" in res["reason"],
                       "expect guard: not refused: %r" % (res,))

            # 4. file_edit: one targeted replacement, comment untouched, CRLF kept
            found = scan(td, edit_rule)
            check_that(len(found) == 1 and found[0]["line"] == 5,
                       "file_edit: scan wrong: %r" % (found,))
            res = apply_rule(td, edit_rule, found)
            check_that(res["applied"] == 1 and res["changed"] == ["r6/scripts/Mod/Config.reds"],
                       "file_edit: apply wrong: %r" % (res,))
            with open(reds, "rb") as fh:
                after_reds = fh.read().decode("utf-8")
            check_that(after_reds == reds_fixed,
                       "file_edit: transform wrong: %r" % (after_reds,))
            check_that("// Replace false with true" in after_reds,
                       "file_edit: the comment line was touched")
            check_that(scan(td, edit_rule) == [], "file_edit: edited line still flagged")
            res = apply_rule(td, edit_rule, [dict(found[0], line=5)])
            check_that(res["applied"] == 0 and not res["refused"],
                       "file_edit: re-apply not idempotent: %r" % (res,))

            # 5. a non-open rule, an unknown class and a check-only class never mutate
            probe = [{"rule": "x", "file": "r6/tweaks/Mod/Node.yaml", "line": 6, "detail": {}}]
            for probe_rule, needle in (
                (dict(edit_rule, status="declined", expect={}), "not open"),
                (dict(flat_rule, **{"class": "nope"}), "unsupported-class"),
                ({"id": "self-test.check-only", "class": "deferred_absent", "status": "open",
                  "deferred_files": []}, "check-only rule"),
                (dict(edit_rule, applies_when={"kind": "line_regex"}), "missing-applies_when"),
            ):
                res = apply_rule(td, probe_rule, probe)
                check_that(res["refused"] and needle in res["reason"],
                           "%r: expected refusal %r, got %r"
                           % (probe_rule.get("class"), needle, res))
            with open(tidy, "rb") as fh:
                check_that(fh.read().decode("utf-8") == after, "a refused rule mutated the yaml")

            # 6. check(): both rules clean once applied; an actionable match is drift
            check_that(check(td, [flat_rule, edit_rule])["clean"],
                       "check: expected clean after both transforms")
            with open(tidy, "wb") as fh:
                fh.write(yaml_crlf.encode("utf-8"))
            res = check(td, [flat_rule, edit_rule])
            check_that(not res["clean"] and len(res["drift"]) == 1 and not res["violations"],
                       "check: actionable match not reported as drift: %r" % (res,))
    except AssertionError as exc:
        print("self-test failed: %s" % exc, file=sys.stderr)
        return 1
    print("self-test: %d checks passed (temp files only)" % checks)
    return 0


if __name__ == "__main__":
    import argparse

    ap = argparse.ArgumentParser(description="List/evaluate compat rules (read-only).")
    ap.add_argument("--game", default=DEFAULT_GAME)
    ap.add_argument("--rules", default="data/compat_rules.json")
    ap.add_argument("--json", action="store_true", help="emit the check result as JSON")
    ap.add_argument("--self-test", action="store_true",
                    help="run temp-dir self-checks and exit (never touches a game tree)")
    a = ap.parse_args()
    if a.self_test:
        raise SystemExit(run_self_test())
    doc = load_rules(a.rules)
    res = check(a.game, doc["rules"])
    if a.json:
        print(json.dumps(res, indent=1))
    else:
        for m in res["drift"]:
            print("DRIFT %s %s:%s %s" % (m["rule"], m["file"], m["line"], m["detail"]))
        for m in res["violations"]:
            print("VIOLATION %s %s:%s %s" % (m["rule"], m["file"], m["line"], m["detail"]))
        print("clean" if res["clean"] else "not clean")
    raise SystemExit(0 if res["clean"] else 1)
