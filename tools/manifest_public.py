#!/usr/bin/env python3
"""Regenerate the tracked public `mods.yaml` from `private/mods.full.yaml`.

    python3 tools/manifest_public.py            # rewrite mods.yaml
    python3 tools/manifest_public.py --check    # verify, exit 1 on drift or leak

The full manifest is the local, real list. Entry blocks are copied text-level
(no YAML re-dump), so comments and formatting survive:
  - `local_only: true` entries are dropped from the public manifest;
  - a redacted entry declares `public_as: <public id>` and its block is taken
    verbatim from the CURRENT tracked mods.yaml;
  - every other entry is copied verbatim from the full manifest.
`--check` fails when the generated text differs from tracked mods.yaml, and
when any id, name or zip of a `public_as` or `local_only` entry appears
anywhere in the generated output.
"""

from __future__ import annotations

import argparse
import difflib
import os
import re
import sys
import tempfile
from pathlib import Path

ENTRY_START_RE = re.compile(r"^  - id:\s*(.*?)\s*$")


class ManifestError(Exception):
    """A manifest could not be parsed or regenerated safely."""


def _unquote(value: str) -> str:
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        if value[0] == '"':
            try:
                import json
                return str(json.loads(value))
            except Exception:
                return value[1:-1]
        return value[1:-1].replace("''", "'")
    if " #" in value:
        value = value.split(" #", 1)[0].rstrip()
    return value


def _field(block: str, key: str):
    m = re.search(r"^    " + re.escape(key) + r":\s*(.*?)\s*$", block, re.M)
    if not m:
        return None
    return _unquote(m.group(1))


class Entry:
    def __init__(self, ident: str, body: str, block: str):
        self.id = ident
        self.body = body
        self.local_only = (_field(block, "local_only") or "").lower() in {"true", "yes", "1"}
        self.public_as = _field(block, "public_as") or None
        self.name = _field(block, "name") or ""
        raw_zip = _field(block, "zip")
        self.zip = None if raw_zip in (None, "", "null", "~") else raw_zip


def split_manifest(text: str):
    """Return (prefix, [Entry]) preserving each entry block's exact text."""
    lines = text.splitlines(keepends=True)
    starts = [i for i, line in enumerate(lines) if ENTRY_START_RE.match(line.rstrip("\n"))]
    if not starts:
        raise ManifestError("no mod entries found")
    prefix = "".join(lines[: starts[0]])
    entries = []
    for k, start in enumerate(starts):
        end = starts[k + 1] if k + 1 < len(starts) else len(lines)
        block = "".join(lines[start:end])
        body = block.rstrip("\n")
        ident = _unquote(ENTRY_START_RE.match(lines[start].rstrip("\n")).group(1))
        entries.append(Entry(ident, body, body))
    return prefix, entries


def _public_block_map(public_text: str) -> dict[str, str]:
    _, entries = split_manifest(public_text)
    return {e.id: e.body for e in entries}


def leak_errors(entries: list[Entry], output: str) -> list[str]:
    errors = []
    for e in entries:
        if not (e.public_as or e.local_only):
            continue
        for label, value in (("id", e.id), ("name", e.name), ("zip", e.zip)):
            if value and value in output:
                errors.append(
                    "%s entry %s %r appears in the public output" % (e.id, label, value)
                )
    return errors


def generate(root) -> tuple[str, list[Entry]]:
    root = Path(root)
    full_path = root / "private" / "mods.full.yaml"
    public_path = root / "mods.yaml"
    if not full_path.is_file():
        raise ManifestError("missing full manifest: %s" % full_path)
    if not public_path.is_file():
        raise ManifestError("missing tracked manifest: %s" % public_path)
    full_text = full_path.read_text(encoding="utf-8")
    public_text = public_path.read_text(encoding="utf-8")
    prefix, entries = split_manifest(full_text)
    public_blocks = _public_block_map(public_text)
    blocks = []
    for e in entries:
        if e.local_only:
            continue
        if e.public_as:
            block = public_blocks.get(e.public_as)
            if block is None:
                raise ManifestError(
                    "entry %s declares public_as %s, not found in mods.yaml"
                    % (e.id, e.public_as)
                )
            blocks.append(block)
        else:
            blocks.append(e.body)
    if not blocks:
        raise ManifestError("full manifest has no public entries")
    output = prefix + "\n\n".join(blocks) + "\n"
    return output, entries


def check_root(root) -> tuple[bool, list[str]]:
    root = Path(root)
    try:
        output, entries = generate(root)
    except ManifestError as exc:
        return False, [str(exc)]
    errors = leak_errors(entries, output)
    try:
        current = (root / "mods.yaml").read_text(encoding="utf-8")
    except OSError as exc:
        return False, errors + ["cannot read mods.yaml: %s" % exc]
    if current != output:
        diff = list(
            difflib.unified_diff(
                current.splitlines(),
                output.splitlines(),
                fromfile="mods.yaml",
                tofile="generated",
                lineterm="",
            )
        )
        errors.append("mods.yaml differs from the generated public manifest")
        errors.extend(diff[:40])
    return (not errors), errors


def write_public(root) -> list[str]:
    root = Path(root)
    output, entries = generate(root)
    errors = leak_errors(entries, output)
    if errors:
        return errors
    target = root / "mods.yaml"
    fd, tmp = tempfile.mkstemp(prefix=".mods.yaml.", dir=str(root))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(output)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, target)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise
    return []


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(
        description="Regenerate public mods.yaml from the optional private full manifest."
    )
    ap.add_argument("--check", action="store_true",
                    help="verify mods.yaml matches the generated output; write nothing")
    ap.add_argument("--root", default=None,
                    help="repo root (default: parent of tools/)")
    args = ap.parse_args(argv)
    root = Path(args.root).resolve() if args.root else Path(__file__).resolve().parent.parent
    if args.check:
        ok, errors = check_root(root)
        for line in errors:
            print(line, file=sys.stderr)
        if ok:
            print("manifest_public: mods.yaml matches the generated public manifest")
            return 0
        return 1
    try:
        errors = write_public(root)
    except ManifestError as exc:
        print("manifest_public: %s" % exc, file=sys.stderr)
        return 1
    if errors:
        for line in errors:
            print(line, file=sys.stderr)
        return 1
    print("manifest_public: wrote mods.yaml")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
