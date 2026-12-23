#!/usr/bin/env python3
"""Tests for tools/run_report.py: python3 tools/test_run_report.py (temp files only, no game needed)."""

import io
import json
import os
import struct
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import run_report as RR  # noqa: E402

# A real trace (2026-12-22): a null object read inside the game, no plugin on the stack.
REAL_CRASH = """[mw] alive t=41s hits=320
[crash] signal=11 code=2 addr=0x150 tid=57859
[crash] #0 pc=0x10997d208 Cyberpunk2077+0x4fed208
[crash] #1 lr=0x109ab39a8 Cyberpunk2077+0x51239a8
[crash] #8 0x18ef0cce4 libsystem_pthread.dylib+0x6ce4
[crash] regs x0=0x0 x1=0xffffffff x2=0xffffffff x3=0x1
[crash] exiting now (_exit), no crash report
"""


def rdar(paths):
    entries = b"".join(struct.pack("<Q48x", RR.fnv1a64(p)) for p in paths)
    return (b"RDAR" + struct.pack("<I", 12) + struct.pack("<Q", 40) + b"\0" * 24
            + b"\0" * 16 + struct.pack("<III", len(paths), 0, 0) + entries)


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root, self.game = Path(self.tmp.name) / "repo", Path(self.tmp.name) / "game"
        self.write(self.root / "data/hash_names.json", json.dumps({"11": "Known_Function"}))
        self.write(self.game / "red4ext/bin/x64/cyberpunk2077_addresses.json",
                   json.dumps({"Addresses": [{"hash": "11", "offset": "1:0x4fed000"}]}))
        self.write(self.game / "red4ext/logs/red4ext-2026-12-22-23-57-24.log",
                   "[x] [RED4ext] ArchiveXL (version: 1.27.4, author(s): psiberx) has been loaded\n")
        self.write(self.game / "archive/Mac/content/base.archive", rdar(["base\\vanilla.json"]))

    def tearDown(self):
        self.tmp.cleanup()

    def write(self, path, data):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data if isinstance(data, bytes) else data.encode())
        return path

    def axl(self, text):
        self.write(self.game / "red4ext/plugins/ArchiveXL/ArchiveXL-2026-12-22-23-57-24.log", text)

    def stats(self, *hooks):
        self.write(self.game / "red4ext/logs/hookstats.json", json.dumps({"uuid": "U", "hooks": [
            {"name": f"{o}:_Z7RawFuncILj{h}E", "owner": o, "image_offset": off, "installed": ok, "hits": hits}
            for o, h, off, ok, hits in hooks]}))

    def build(self, terminal=None, previous=None):
        path = self.write(self.root / "terminal.txt", terminal) if terminal is not None else None
        return RR.build(self.game, self.root, path, previous)

    def titles(self, report, level):
        return [f["title"] for f in report["findings"] if f["level"] == level]


class Crash(Base):
    def test_real_trace(self):
        report = self.build(REAL_CRASH)
        crash = next(f for f in report["findings"] if "crashed" in f["title"])
        self.assertEqual(crash["level"], "BROKEN")
        self.assertIn("field 0x150 of a null pointer", crash["hint"])
        self.assertIn("no plugin code on the stack", crash["hint"])
        self.assertTrue(any("after Known_Function+0x208" in e for e in crash["evidence"]))

    def test_name_used_as_pointer(self):
        # The save-load crash of 2026-12-19: "default" read as a pointer.
        text = "[crash] signal=11 code=1 addr=0xebada51689fcd6fe tid=1\n[crash] #0 pc=0x1 ArchiveXL.dylib+0x10\n"
        crash = next(f for f in self.build(text)["findings"] if "crashed" in f["title"])
        self.assertIn("plugin code on the stack: ArchiveXL.dylib", crash["hint"])
        text = f"[crash] signal=11 code=1 addr={RR.fnv1a64('default') + 0x20:#x} tid=1\n"
        crash = next(f for f in self.build(text)["findings"] if "crashed" in f["title"])
        self.assertIn("struct layout is probably wrong", crash["hint"])

    def test_two_crashes_are_two_findings(self):
        self.assertEqual(sum("crashed" in f["title"] for f in self.build(REAL_CRASH * 2)["findings"]), 2)

    def test_exit_state(self):
        ended = lambda r: any("normal exit" in f["title"] for f in r["findings"])  # noqa: E731
        self.assertFalse(ended(self.build("[CW] R27 the Shutdown game state was entered\n")))
        self.assertTrue(ended(self.build("[mw] alive\n")))
        self.assertFalse(ended(self.build(REAL_CRASH)))  # the crash already explains it
        self.assertTrue(any("no terminal output" in t for t in self.titles(self.build(), "INFO")))


class Hooks(Base):
    def test_failed_shared_and_stopped(self):
        self.stats(("A", 11, "0x4fed000", True, 5), ("B", 11, "0x4fed000", True, 2), ("A", 12, "0x10", False, 0))
        report = self.build()
        self.assertIn("1 hook(s) did not install", self.titles(report, "BROKEN"))
        shared = next(f for f in report["findings"] if "more than one plugin" in f["title"])
        self.assertIn("at Known_Function: A, B", shared["evidence"][0])
        self.stats(("A", 11, "0x4fed000", True, 0))
        later = self.build(previous=report)
        self.assertIn("1 hook(s) that fired last run never fired", self.titles(later, "CHECK"))


class Plugins(Base):
    def loader(self, text):
        self.write(self.game / "red4ext/logs/red4ext-2026-12-22-23-57-24.log", text)

    def test_installed_but_not_loaded_and_gone(self):
        for name in ("A", "B", "C"):
            self.write(self.game / f"red4ext/plugins/{name}/{name}.dylib", "x")
        line = "[t] [info] [1] [RED4ext] Loading plugin from '/g/%s/%s.dylib'...\n"
        done = "[t] [info] [1] [RED4ext] Plug %s (version: 1.0.0, author(s): x) has been loaded\n"
        self.loader(line % ("A", "A") + done % "A" + line % ("B", "B"))
        report = self.build(previous={"plugins": [["Plug A", "1.0.0"], ["Plug C", "1.0.0"]], "findings": []})
        found = next(f for f in report["findings"] if "did not load" in f["title"])
        self.assertEqual(found["level"], "BROKEN")
        self.assertEqual(found["evidence"], ["B.dylib: opened, but it did not finish loading",
                                             "C.dylib: never opened by the loader"])
        self.assertEqual(next(f for f in report["findings"] if "are gone" in f["title"])["evidence"], ["Plug C"])
        self.assertEqual(report["plugins"], [("Plug A", "1.0.0")])


class Mods(Base):
    def test_missing_vanilla_and_present(self):
        self.write(self.game / "archive/Mac/mod/a.archive", rdar(["mod\\have.journal"]))
        self.write(self.game / "archive/Mac/mod/a.archive.xl",
                   "journal:\n  - mod\\have.journal\n  - base\\vanilla.json\n  - mod\\gone.journal\n")
        self.axl('[INFO] Loading "a.archive.xl"...\n')
        report = self.build()
        found = next(f for f in report["findings"] if "in no installed archive" in f["title"])
        self.assertEqual(found["evidence"], ["a.archive.xl: journal mod\\gone.journal"])
        self.assertEqual(self.titles(report, "BROKEN"), [])

    def test_tabs_are_not_an_error(self):
        self.write(self.game / "archive/Mac/mod/t.xl", "streaming:\n  blocks:\n    - base\\vanilla.json #x\t1.0\t2.0\n"
                                                       "factories: []\t# note\n")
        self.axl('[INFO] Loading "t.xl"...\n')
        report = self.build()
        self.assertEqual(self.titles(report, "BROKEN") + self.titles(report, "CHECK"), [])

    def test_unloaded_xl_and_broken_archive(self):
        self.write(self.game / "archive/Mac/mod/n.xl", "journal: []\n")
        self.write(self.game / "archive/Mac/mod/cut.archive", rdar(["a\\b.c"])[:60])
        self.axl("[INFO] All archive extensions loaded.\n[ERROR] [DynamicMesh] Material \"x\" is not defined\n")
        broken = self.titles(self.build(), "BROKEN")
        self.assertIn("ArchiveXL did not load 1 installed .xl file(s)", broken)
        self.assertIn("1 mod archive(s) cannot be read", broken)
        self.assertTrue(any("is not defined" in t for t in broken))

    def test_quest_phases_are_not_called_broken(self):
        self.write(self.game / "archive/Mac/mod/q.xl", "quest:\n  phases:\n    - path: base\\vanilla.json\n      parent: p\n")
        self.axl('[INFO] Loading "q.xl"...\n[WARN] QuestPhase: phase merging is disabled on this build\n')
        report = self.build()
        self.assertEqual(self.titles(report, "BROKEN"), [])
        self.assertEqual(self.titles(report, "CHECK"),
                         ["1 quest phase entries were not merged (ArchiveXL QuestPhase is off)"])


class Report(Base):
    def test_logs_group_and_ignore_benign(self):
        self.axl("[WARN] WorldWidgetComponent limit patch is Windows-only; skipping on macOS.\n"
                 "[WARN] Mesh 12 is odd\n[WARN] Mesh 13 is odd\n")
        checks = self.titles(self.build(), "CHECK")
        self.assertEqual(checks, ["ArchiveXL: [WARN] Mesh 12 is odd (x2)"])

    def test_cet_zero_errors_is_fine(self):
        self.write(self.game / "red4ext/plugins/cyber_engine_tweaks/scripting.log",
                   "[t] [1] bridge ready (0 invisible, 0 errors)\n[t] [1] init.lua:5: attempt to index a nil value\n")
        self.assertEqual(len(self.titles(self.build(), "CHECK")), 1)

    def test_new_and_resolved(self):
        self.axl("[WARN] first\n")
        first = self.build()
        self.axl("[WARN] second\n")
        second = self.build(previous=first)
        self.assertTrue(next(f for f in second["findings"] if "second" in f["title"])["new"])
        self.assertEqual(second["resolved"], ["ArchiveXL: [WARN] first"])

    def test_cli(self):
        reports = Path(self.tmp.name) / "reports"
        old, sys.stdout = sys.stdout, io.StringIO()
        try:
            self.assertEqual(RR.main(["--game", str(self.game), "--reports", str(reports)]), 0)
            self.assertEqual(RR.main(["--game", str(self.root), "--reports", str(reports)]), 2)
            self.assertIn("1 plugins", sys.stdout.getvalue())
        finally:
            sys.stdout = old
        self.assertIn("1 plugins", (reports / "latest.txt").read_text())
        self.assertEqual([p.name for p in reports.glob("*.json")], ["red4ext-2026-12-22-23-57-24.json"])

    def test_brief_names_what_broke(self):
        self.axl("[WARN] odd\n")
        first = self.build()
        self.assertEqual(RR.brief(first), "last run: nothing broken, nothing new")
        self.axl("[WARN] odd\n[WARN] other\n")
        self.assertIn("1 new to check", RR.brief(self.build(previous=first)))
        self.assertIn("the game crashed: signal 11", RR.brief(self.build(REAL_CRASH)))

    def test_launch_log_of_another_run_is_ignored(self):
        path = self.write(self.root / "out/macwall-launch-1.log", REAL_CRASH)
        self.assertTrue(any("crashed" in f["title"] for f in self.build()["findings"]))
        os.utime(path, (time.time() - 9000,) * 2)  # moves the birth time back on APFS
        self.assertFalse(any("crashed" in f["title"] for f in self.build()["findings"]))


if __name__ == "__main__":
    unittest.main(verbosity=1)
