#!/usr/bin/env python3
"""Tests for tools/manifest_public.py and the manifest resolver (stdlib unittest).

    python3 -I tools/test_manifest_public.py

All fixtures live in temp dirs and use fake names only.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import macwall_rules as R  # noqa: E402
import manifest_public as MP  # noqa: E402

MANIFEST_PUBLIC = os.path.join(HERE, "manifest_public.py")

FULL_TEXT = """version: 1
mods:
  - id: fake_alpha
    name: "Fake Alpha"
    version: "1.0"
    zip: "Fake Alpha-1-0.zip"
    batch: 1
    # keep this comment
    status: installed
    requires: {codeware: null, archivexl: null, tweakxl: null, cet: null}
    notes: >-
      Plain fake entry, line one.
      Line two stays verbatim.

  - id: fake_secret
    name: "Fake Secret Name"
    nexus: 999999
    version: "2.0"
    zip: "FakeSecret-999999-2-0.zip"
    batch: 2
    public_as: fake_public_01
    status: installed
    notes: >-
      Fake secret notes that never go public.

  - id: fake_local
    name: "Fake Local Only"
    version: "0.1"
    zip: null
    batch: separate
    local_only: true
    status: installed
    notes: >-
      Fake local-only note.

  - id: fake_beta
    name: "Fake Beta"
    version: "1.5"
    zip: "Fake Beta-1-5.zip"
    batch: 3
    status: installed
"""

PUBLIC_TEXT = """version: 1
mods:
  - id: fake_alpha
    name: "Fake Alpha"
    version: "1.0"
    zip: "Fake Alpha-1-0.zip"
    batch: 1
    # keep this comment
    status: installed
    requires: {codeware: null, archivexl: null, tweakxl: null, cet: null}
    notes: >-
      Plain fake entry, line one.
      Line two stays verbatim.

  - id: fake_public_01
    name: "Fake Public 01"
    version: "1.0.0"
    zip: "Fake Public 01.zip"
    batch: separate
    status: installed
    notes: >-
      Anonymized fake placeholder block.

  - id: fake_beta
    name: "Fake Beta"
    version: "1.5"
    zip: "Fake Beta-1-5.zip"
    batch: 3
    status: installed
"""


def make_repo(full_text: str = FULL_TEXT, public_text: str = PUBLIC_TEXT):
    td = tempfile.TemporaryDirectory(prefix="manifest-public-test-")
    root = Path(td.name)
    (root / "private").mkdir()
    (root / "private" / "mods.full.yaml").write_text(full_text, encoding="utf-8")
    (root / "mods.yaml").write_text(public_text, encoding="utf-8")
    return td, root


class ManifestPublicTests(unittest.TestCase):
    def test_generates_byte_identical_public_manifest(self):
        td, root = make_repo()
        self.addCleanup(td.cleanup)
        ok, errors = MP.check_root(root)
        self.assertTrue(ok, errors)
        output, _ = MP.generate(root)
        self.assertEqual(output, PUBLIC_TEXT)
        self.assertIn("# keep this comment", output)
        self.assertNotIn("fake_secret", output)
        self.assertNotIn("Fake Secret Name", output)
        self.assertNotIn("FakeSecret-999999-2-0.zip", output)
        self.assertNotIn("fake_local", output)
        self.assertNotIn("Fake Local Only", output)
        # the public_as block came verbatim from the tracked public manifest
        self.assertIn("Anonymized fake placeholder block.", output)

    def test_check_fails_on_drift(self):
        td, root = make_repo(public_text=PUBLIC_TEXT + "\n")
        self.addCleanup(td.cleanup)
        ok, errors = MP.check_root(root)
        self.assertFalse(ok)
        self.assertTrue(any("differs" in e for e in errors), errors)

    def test_check_fails_on_each_leaked_identifier(self):
        for field, value in [
            ("id", "fake_real_id"),
            ("name", "Fake Real Name"),
            ("zip", "FakeReal-7-1-0.zip"),
        ]:
            with self.subTest(field=field):
                full = FULL_TEXT
                if field == "id":
                    full = full.replace("  - id: fake_secret\n", "  - id: fake_real_id\n")
                elif field == "name":
                    full = full.replace('name: "Fake Secret Name"', 'name: "Fake Real Name"')
                else:
                    full = full.replace("FakeSecret-999999-2-0.zip", "FakeReal-7-1-0.zip")
                # put the leaked value into another public entry's copied notes
                full = full.replace("Line two stays verbatim.", "Line two mentions %s." % value)
                public = PUBLIC_TEXT.replace("Line two stays verbatim.", "Line two mentions %s." % value)
                td, root = make_repo(full_text=full, public_text=public)
                self.addCleanup(td.cleanup)
                ok, errors = MP.check_root(root)
                self.assertFalse(ok, "leaked %s should fail" % field)
                self.assertTrue(any("appears in the public output" in e for e in errors), errors)
                before = (root / "mods.yaml").read_text(encoding="utf-8")
                self.assertTrue(MP.write_public(root))
                self.assertEqual((root / "mods.yaml").read_text(encoding="utf-8"), before)

    def test_cli_check_and_write_with_root(self):
        td, root = make_repo(public_text=PUBLIC_TEXT.replace("Plain fake", "Drifted fake"))
        self.addCleanup(td.cleanup)
        check = subprocess.run(
            [sys.executable, "-I", MANIFEST_PUBLIC, "--root", str(root), "--check"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        self.assertEqual(check.returncode, 1, check.stdout + check.stderr)
        write = subprocess.run(
            [sys.executable, "-I", MANIFEST_PUBLIC, "--root", str(root)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        self.assertEqual(write.returncode, 0, write.stdout + write.stderr)
        self.assertEqual((root / "mods.yaml").read_text(encoding="utf-8"), PUBLIC_TEXT)
        again = subprocess.run(
            [sys.executable, "-I", MANIFEST_PUBLIC, "--root", str(root), "--check"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        self.assertEqual(again.returncode, 0, again.stdout + again.stderr)

    def test_python_resolver_prefers_private_full_manifest(self):
        td = tempfile.TemporaryDirectory(prefix="resolver-test-")
        self.addCleanup(td.cleanup)
        root = Path(td.name)
        (root / "mods.yaml").write_text("version: 1\nmods: []\n", encoding="utf-8")
        self.assertEqual(R.resolve_manifest(str(root)), os.path.join(str(root), "mods.yaml"))
        (root / "private").mkdir()
        (root / "private" / "mods.full.yaml").write_text("version: 1\nmods: []\n", encoding="utf-8")
        self.assertEqual(
            R.resolve_manifest(str(root)),
            os.path.join(str(root), "private", "mods.full.yaml"),
        )
        self.assertEqual(
            R.resolve_manifest(root),
            os.path.join(str(root), "private", "mods.full.yaml"),
        )

    def test_tools_default_to_full_manifest_and_config_overrides(self):
        td = tempfile.TemporaryDirectory(prefix="resolver-cli-test-")
        self.addCleanup(td.cleanup)
        root = Path(td.name)
        tools = root / "tools"
        tools.mkdir()
        for name in ("macwall_rules.py", "manifest_status.py",
                     "macwall_admit.py", "macwall_remove.py"):
            shutil.copyfile(os.path.join(HERE, name), tools / name)
        (root / "private").mkdir()
        (root / "private" / "mods.full.yaml").write_text(
            "version: 1\nmods:\n  - id: fake_private_mod\n    status: installed\n",
            encoding="utf-8",
        )
        (root / "mods.yaml").write_text(
            "version: 1\nmods:\n  - id: fake_public_mod\n    status: installed\n",
            encoding="utf-8",
        )
        game = root / "game"
        game.mkdir()
        run = lambda *args: subprocess.run(
            [sys.executable, "-I", str(tools / "macwall_admit.py"),
             "--game", str(game), *args],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        default = run("--list")
        self.assertEqual(default.returncode, 0, default.stdout + default.stderr)
        self.assertIn("fake_private_mod", default.stdout)
        self.assertNotIn("fake_public_mod", default.stdout)
        explicit = run("--config", str(root / "mods.yaml"), "--list")
        self.assertEqual(explicit.returncode, 0, explicit.stdout + explicit.stderr)
        self.assertIn("fake_public_mod", explicit.stdout)
        self.assertNotIn("fake_private_mod", explicit.stdout)
        probe = subprocess.run(
            [sys.executable, "-I", "-c",
             "import sys; sys.path.insert(0, %r); import macwall_remove as M; "
             "print(M.DEFAULT_CONFIG)" % str(tools)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        self.assertEqual(probe.returncode, 0, probe.stderr)
        self.assertEqual(Path(probe.stdout.strip()),
                         root / "private" / "mods.full.yaml")

if __name__ == "__main__":
    unittest.main(verbosity=2)
