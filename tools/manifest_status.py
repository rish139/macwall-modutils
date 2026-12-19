#!/usr/bin/env python3
"""Atomic manifest `status:` rewrites shared by macwall_admit.py and macwall_remove.py.

Both tools change exactly one entry's `status:` line in mods.yaml: admit sets
`staged` after a passing apply (an already `installed` entry stays `installed`),
remove sets `deferred` once the files are gone. The rewrite replaces only that
single line, verifies the manifest's id list and the new status before swapping,
and lands through a temp file + `os.replace` so an interrupted write cannot
truncate the manifest.
"""
from __future__ import annotations

import os
import re
from pathlib import Path

ENTRY_ID_RE = re.compile(r"^(\s*)-\s+id:\s*(.+?)\s*$")
STATUS_LINE_RE = re.compile(r"^(\s+)status:\s*(.+?)\s*$")


class Refusal(Exception):
    """A safety gate refused the edit; nothing was modified."""


def _unquote(value: str) -> str:
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        return value[1:-1]
    return value


def entry_starts(lines: list[str]) -> list[tuple[int, str]]:
    starts: list[tuple[int, str]] = []
    for i, raw in enumerate(lines):
        m = ENTRY_ID_RE.match(raw.rstrip())
        if m and len(m.group(1)) <= 2:
            starts.append((i, _unquote(m.group(2))))
    return starts


def entry_span(lines: list[str], mod_id: str) -> tuple[int, int]:
    """Line span `[start, end)` of the `- id: <mod_id>` entry, or raise Refusal."""
    starts = entry_starts(lines)
    for pos, (start, ident) in enumerate(starts):
        if ident != mod_id:
            continue
        if pos + 1 < len(starts):
            return start, starts[pos + 1][0]
        end = len(lines)
        for i in range(start + 1, len(lines)):
            raw = lines[i]
            if not raw.strip() or raw.lstrip().startswith("#"):
                continue
            if not raw[:1].isspace() and not raw.startswith("- "):
                end = i
                break
        return start, end
    raise Refusal("id %r is not in the manifest" % mod_id)


def entry_status(text: str, mod_id: str) -> str:
    lines = text.splitlines()
    start, end = entry_span(lines, mod_id)
    for raw in lines[start:end]:
        m = STATUS_LINE_RE.match(raw.rstrip())
        if m:
            return _unquote(m.group(2)).lower()
    raise Refusal("manifest entry %r has no status: line" % mod_id)


def rewrite_status(text: str, mod_id: str, new_status: str) -> str:
    """Return the manifest text with only that entry's `status:` line replaced."""
    lines = text.splitlines(keepends=True)
    bare = [ln.rstrip("\n") for ln in lines]
    start, end = entry_span(bare, mod_id)
    replaced = 0
    for i in range(start, end):
        m = STATUS_LINE_RE.match(bare[i])
        if m:
            lines[i] = "%sstatus: %s\n" % (m.group(1), new_status)
            replaced += 1
            break
    if replaced != 1:
        raise Refusal("manifest entry %r has no status: line to rewrite" % mod_id)
    new_text = "".join(lines)
    # Verify before the atomic replace: same ids, same order, new status.
    if [i for _, i in entry_starts(bare)] != [i for _, i in entry_starts(new_text.splitlines())]:
        raise Refusal("rewriting %r would change the manifest's id list" % mod_id)
    if entry_status(new_text, mod_id) != new_status.lower():
        raise Refusal("rewritten manifest did not yield status %r for %r" % (new_status, mod_id))
    return new_text


def write_atomic(path: Path, text: str) -> None:
    tmp = path.with_name(path.name + ".tmp")
    try:
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        if tmp.exists():
            tmp.unlink()
        raise
