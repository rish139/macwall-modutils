#!/usr/bin/env python3
"""Tests for tools/layout_audit.py: python3 tools/test_layout_audit.py (compiles a tiny fake SDK)."""

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import layout_audit as LA  # noqa: E402

TYPE = """#pragma once
#include <cstdint>
namespace RED4ext { namespace ent {
struct %s
{
    static constexpr const char* NAME = "ent%s";
    static constexpr const char* ALIAS = NAME;
%s
};
} }
"""


class Audit(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.natives = self.dir / "sdk/include" / LA.NATIVES / "Generated/ent"
        self.natives.mkdir(parents=True)
        (self.dir / "sdk/include/RED4ext/RED4ext.hpp").write_text("#pragma once\n#include <cstdint>\n")
        self.header("Good", "    uint64_t mesh; // 0\n    uint64_t name; // 8")
        self.header("Shifted", "    uint64_t mesh; // 0\n    uint64_t meshAppearance; // 8")
        self.header("Tail", "    uint64_t mesh; // 0")
        prop = lambda n, o: {"name": n, "offset": o, "type": "x", "flags": 0}  # noqa: E731
        self.layout = self.dir / "layout.json"
        self.layout.write_text(json.dumps({"uuid": "U", "classes": {
            "entGood": {"size": 16, "props": [prop("mesh", 0), prop("name", 8)]},
            "entShifted": {"size": 24, "props": [prop("mesh", 8), prop("meshAppearance", 16)]},
            "entTail": {"size": 32, "props": [prop("mesh", 0)]},
            "entBroken": {"size": 8, "props": []}}}))
        self.source = self.dir / "plugin.cpp"
        self.source.write_text("void f(ent::Shifted* a, ent::Tail* b); // ent::Good only in a comment\n")

    def tearDown(self):
        self.tmp.cleanup()

    def header(self, name, body):
        (self.natives / f"{name}.hpp").write_text(TYPE % (name, name, body))

    def run_audit(self):
        return LA.audit(self.dir / "sdk", [self.source], self.layout, ())

    def test_shifted_field_fails_and_size_only_does_not(self):
        result = self.run_audit()
        self.assertEqual(result["failing"], ["entShifted"])
        kinds = {m["type"]: m["size_only"] for m in result["mismatches"]}
        self.assertEqual(kinds, {"entShifted": False, "entTail": True})
        fields = {f["field"]: (f["compiled"], f["game"]) for f in result["mismatches"][0]["fields"]}
        self.assertEqual(fields["meshAppearance"], (8, 16))

    def test_header_that_does_not_compile_is_dropped_not_hidden(self):
        self.header("Broken", "    NoSuchType value;")
        result = self.run_audit()
        self.assertEqual([Path(h).name for h in result["headers_skipped"]], ["Broken.hpp"])
        self.assertEqual(result["failing"], ["entShifted"])

    def test_cli_and_reviewed_list(self):
        base = ["--sdk", str(self.dir / "sdk"), "--source", str(self.source), "--layout", str(self.layout)]
        self.assertEqual(LA.main(base + ["--reviewed", ""]), 1)
        reviewed = self.dir / "reviewed.json"
        reviewed.write_text(json.dumps({"game_uuid": "U", "types": {"entShifted": "guarded"}}))
        self.assertEqual(LA.main(base + ["--reviewed", str(reviewed)]), 0)
        reviewed.write_text(json.dumps({"game_uuid": "OTHER", "types": {"entShifted": "guarded"}}))
        self.assertEqual(LA.main(base + ["--reviewed", str(reviewed)]), 1)
        self.assertEqual(LA.main(["--sdk", str(self.dir), "--layout", str(self.dir / "none.json")]), 2)


if __name__ == "__main__":
    unittest.main(verbosity=1)
