#!/usr/bin/env python3
"""Tests for tools/perf_bench.py (stdlib unittest, runnable with python3 -I).

    python3 -I tools/test_perf_bench.py

Everything runs against synthetic fixtures in temp dirs: a small
UserSettings.json (4-space indent, game-style float literals, a MetalFX entry
whose `values` list can be made stale), a small shipped options.json and a few
benchmark run directories. The real UserSettings.json is never written: apply
and rollback only ever see `--settings`/`--backups` pointing into the temp dir.
"""

from __future__ import annotations

import contextlib
import datetime
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import perf_bench as PB  # noqa: E402

PERF_BENCH = os.path.join(HERE, "perf_bench.py")
PRESETS_PATH = os.path.join(os.path.dirname(HERE), "data", "perf_presets.json")
REAL_SETTINGS = os.path.join(
    os.path.expanduser("~"),
    "Library", "Application Support", "CD Projekt Red", "Cyberpunk 2077",
    "UserSettings.json",
)

ODD_FLOAT_TEXT = "-1.1175870895385743e-8"  # the game writes this; Python repr gives ...42e-08

METALFX_VALUES = ["Auto", "Quality", "Balanced", "Performance", "Ultra Performance", "Dynamic"]
METALFX_STALE = ["Auto", "Quality", "Balanced", "Ultra Performance", "Dynamic"]

SHIPPED_VALUES = {
    "/graphics/presets": {
        "ResolutionScaling": ["Off", "FSR2", "MetalFX"],
        "MetalFX": METALFX_VALUES,
        "FrameGeneration": ["Off", "FSR3", "MetalFX"],
        "TextureQuality": ["Low", "Medium", "High"],
    },
    "/graphics/advanced": {
        "VolumetricFogResolution": ["Low", "Medium", "High", "Ultra"],
        "VolumetricCloudsQuality": ["Off", "Medium", "High", "Ultra"],
        "DistantShadowsResolution": ["Low", "High"],
        "CascadedShadowsResolution": ["Low", "Medium", "High"],
        "CascadedShadowsRange": ["Low", "Medium", "High"],
        "LocalShadowsQuality": ["Off", "Low", "Medium", "High"],
        "ShadowMeshQuality": ["Low", "Medium", "High"],
        "AmbientOcclusion": ["Off", "Low", "Medium", "High"],
        "GlobaIlluminationRange": ["High", "Ultra"],
        "ScreenSpaceReflectionsQuality": ["Off", "Low", "Medium", "High", "Ultra", "Insane"],
        "SubsurfaceScatteringQuality": ["Low", "Medium", "High"],
        "LODPreset": ["Low", "Medium", "High"],
        "MaxDynamicDecals": ["Low", "Medium", "High", "Ultra"],
        "MirrorQuality": ["Low", "Medium", "High"],
    },
    "/gameplay/performance": {"CrowdDensity": ["Low", "Medium", "High"]},
    "/graphics/performance": {"CrowdDensity": ["Low", "Medium", "High"]},
}


def _list_opt(name, value, values, typ="string_list", dynamic=False, index=None):
    if dynamic:
        return {"name": name, "type": typ, "is_dynamic": True, "value": value, "index": index or 0}
    idx = values.index(value) if index is None else index
    return {
        "name": name, "type": typ, "is_dynamic": False, "value": value,
        "index": idx, "default_index": 0, "values": list(values),
    }


def _bool_opt(name, value):
    return {"name": name, "type": "bool", "value": value, "default_value": value}


def _int_opt(name, value):
    return {"name": name, "type": "int", "value": value, "default_value": value,
            "min_value": 10, "max_value": 240, "step_value": 1}


def _float_opt(name, value):
    return {"name": name, "type": "float", "value": value, "default_value": value,
            "min_value": 0.0, "max_value": 1.0, "step_value": 0.0500000007}


def build_settings_doc(stale_metalfx=False, drop=()):
    """Small game-shaped UserSettings document (dict form, before json.dumps)."""
    metalfx_values = METALFX_STALE if stale_metalfx else METALFX_VALUES
    groups = [
        ("/controls/fppcameramouse", [
            _float_opt("FPP_MouseX", 5.0),
            _bool_opt("FPP_MouseInvertX", False),
        ]),
        ("/graphics/presets", [
            _list_opt("QuickPresets", "Custom", [], dynamic=True, index=0),
            _float_opt("FSR2_Sharpness", 0.5),
            _float_opt("MetalFX_Sharpness", 0.8500000238),
            _bool_opt("FSR3_FrameGeneration", True),
            _bool_opt("MetalFX_FrameGeneration", False),
            _bool_opt("DynamicResolutionScaling", True),
            _int_opt("DRS_TargetFPS", 60),
            _int_opt("DRS_MinResolution", 63),
            _int_opt("DRS_MaxResolution", 77),
            _list_opt("FrameGeneration", "FSR3", [], dynamic=True, index=1),
            _list_opt("ResolutionScaling", "MetalFX",
                      SHIPPED_VALUES["/graphics/presets"]["ResolutionScaling"]),
            _list_opt("FSR2", "Auto", ["Auto", "Quality", "Balanced", "Performance", "Dynamic"]),
            _list_opt("MetalFX", "Dynamic", metalfx_values, index=4 if metalfx_values is METALFX_VALUES else None),
            _list_opt("FSR3", "Auto", ["Auto", "NativeAA", "Quality", "Balanced", "Performance", "Dynamic"]),
            _list_opt("TextureQuality", "Medium", SHIPPED_VALUES["/graphics/presets"]["TextureQuality"]),
        ]),
        ("/graphics/advanced", [
            _list_opt("Anisotropy", 8, [1, 4, 8, 16], typ="int_list"),
            _bool_opt("FacialTangentUpdates", True),
            _list_opt("AntiAliasing", "", [], dynamic=True, index=-1),
            _list_opt("ShadowMeshQuality", "Medium",
                      SHIPPED_VALUES["/graphics/advanced"]["ShadowMeshQuality"]),
            _list_opt("LocalShadowsQuality", "Medium",
                      SHIPPED_VALUES["/graphics/advanced"]["LocalShadowsQuality"]),
            _list_opt("CascadedShadowsRange", "Medium",
                      SHIPPED_VALUES["/graphics/advanced"]["CascadedShadowsRange"]),
            _list_opt("CascadedShadowsResolution", "Medium",
                      SHIPPED_VALUES["/graphics/advanced"]["CascadedShadowsResolution"]),
            _list_opt("DistantShadowsResolution", "High",
                      SHIPPED_VALUES["/graphics/advanced"]["DistantShadowsResolution"]),
            _list_opt("VolumetricFogResolution", "High",
                      SHIPPED_VALUES["/graphics/advanced"]["VolumetricFogResolution"]),
            _list_opt("VolumetricCloudsQuality", "Medium",
                      SHIPPED_VALUES["/graphics/advanced"]["VolumetricCloudsQuality"]),
            _list_opt("MaxDynamicDecals", "Medium",
                      SHIPPED_VALUES["/graphics/advanced"]["MaxDynamicDecals"]),
            _list_opt("ScreenSpaceReflectionsQuality", "Low",
                      SHIPPED_VALUES["/graphics/advanced"]["ScreenSpaceReflectionsQuality"]),
            _list_opt("SubsurfaceScatteringQuality", "Medium",
                      SHIPPED_VALUES["/graphics/advanced"]["SubsurfaceScatteringQuality"]),
            _list_opt("AmbientOcclusion", "High",
                      SHIPPED_VALUES["/graphics/advanced"]["AmbientOcclusion"]),
            _list_opt("GlobaIlluminationRange", "High",
                      SHIPPED_VALUES["/graphics/advanced"]["GlobaIlluminationRange"]),
            _list_opt("MirrorQuality", "Medium",
                      SHIPPED_VALUES["/graphics/advanced"]["MirrorQuality"]),
            _list_opt("LODPreset", "Medium",
                      SHIPPED_VALUES["/graphics/advanced"]["LODPreset"]),
            _bool_opt("ContactShadows", True),
        ]),
        ("/video/display", [
            _int_opt("OutputMonitor", 1),
            _list_opt("VSync", "120", [], dynamic=True, index=1),
            _bool_opt("MaximumFPS_OnOff", False),
            _int_opt("MaximumFPS_Value", 120),
            _list_opt("WindowMode", "Fullscreen", [], dynamic=True, index=1),
            _list_opt("Resolution", "2238x1398", [], dynamic=True, index=73),
            _float_opt("PaperWhiteLevel", "ODD_FLOAT"),  # replaced with a hand-written literal
            _float_opt("Saturation", 0.0),
        ]),
        ("/gameplay/performance", [
            _bool_opt("SlowHDD", False),
            _list_opt("CrowdDensity", "Medium",
                      SHIPPED_VALUES["/gameplay/performance"]["CrowdDensity"], typ="name_list"),
            _list_opt("HDDMode", "Auto", ["Off", "On", "Auto"], typ="name_list"),
        ]),
        ("/graphics/performance", [
            _list_opt("CrowdDensity", "Medium",
                      SHIPPED_VALUES["/graphics/performance"]["CrowdDensity"], typ="name_list"),
        ]),
    ]
    data = []
    for group_name, options in groups:
        kept = [o for o in options if (group_name, o["name"]) not in drop]
        data.append({"group_name": group_name, "options": kept})
    return {"version": 152, "data": data}


def build_settings_text(stale_metalfx=False, drop=(), trailing_newline=False):
    """The fixture UserSettings.json text, byte-shaped like the game writes it."""
    doc = build_settings_doc(stale_metalfx=stale_metalfx, drop=drop)
    text = json.dumps(doc, indent=4, ensure_ascii=False)
    text = text.replace('"ODD_FLOAT"', ODD_FLOAT_TEXT)
    if trailing_newline:
        text += "\n"
    return text


def build_options_doc():
    groups = []
    for group_name, options in SHIPPED_VALUES.items():
        entries = []
        for name, values in options.items():
            typ = "name_list" if name == "CrowdDensity" else "string_list"
            entries.append({"name": name, "type": typ, "is_dynamic": False, "values": list(values)})
        groups.append({"group_name": group_name, "options": entries})
    # Dynamic options the game ships without a values list.
    groups.append({"group_name": "/video/display", "options": [
        {"name": "Resolution", "type": "string_list", "is_dynamic": True},
        {"name": "VSync", "type": "string_list", "is_dynamic": True},
        {"name": "WindowMode", "type": "string_list", "is_dynamic": True},
    ]})
    return {"version": 152, "groups": [], "options": groups}


def write_run(bench_dir, run_id, *, mfx=False, mfx_quality=0, mfx_fg=False, fsr2=False,
              fsr2_quality=0, fsr3_fg=False, drs=False, vsync=False,
              width=1920, height=1080, frame_times=(10.0, 10.0), frame_number=None,
              drop_fg_keys=False, game_version="2.5"):
    run_dir = Path(bench_dir) / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    data = {
        "gameVersion": game_version,
        "renderWidth": width,
        "renderHeight": height,
        "averageFps": 1000.0 / (sum(frame_times) / len(frame_times)),
        "minFps": 1.0,
        "maxFps": 999.0,
        "frameNumber": len(frame_times) if frame_number is None else frame_number,
        "MFXEnabled": mfx,
        "MFXQuality": mfx_quality,
        "FSR2Enabled": fsr2,
        "FSR2Quality": fsr2_quality,
        "FSR3Enabled": False,
        "DRSEnabled": drs,
        "DRSTargetFPS": 60,
        "DRSMinimalResolutionPercentage": 50,
        "DRSMaximalResolutionPercentage": 65,
        "verticalSync": vsync,
        "time": sum(frame_times) / 1000.0,
    }
    if not drop_fg_keys:
        data["MFXFrameGenEnabled"] = mfx_fg
        data["FSR3FrameGenEnabled"] = fsr3_fg
    (run_dir / "summary.json").write_text(
        json.dumps({"RootType": "worldBenchmarkSummary", "Data": data}, indent=4),
        encoding="utf-8",
    )
    lines = ["Frame index, Frame time (ms), FSR3 Frame Generation (ms), CPU memory (MB), GPU memory (MB)"]
    for i, ms in enumerate(frame_times):
        lines.append(f"{i}, {ms}, {ms}, {1000 + i}, {2000 + i}")
    (run_dir / "frames.csv").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return run_dir


class PerfBenchCase(unittest.TestCase):
    """Temp-dir fixture with settings, options, bench dir, backups and state out."""

    maxDiff = None

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="perf-bench-test-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.settings = os.path.join(self.tmp, "UserSettings.json")
        self.options = os.path.join(self.tmp, "options.json")
        self.backups = os.path.join(self.tmp, "backups")
        self.bench = os.path.join(self.tmp, "benchmarkResults")
        self.state_out = os.path.join(self.tmp, "out", "state.json")
        self.monitor = os.path.join(self.tmp, "monitor")
        self.write_settings(build_settings_text())
        self.write_options(build_options_doc())
        os.makedirs(self.bench, exist_ok=True)

    def write_settings(self, text, path=None, mode=0o600):
        path = path or self.settings
        with open(path, "w", encoding="utf-8", newline="") as fh:
            fh.write(text)
        os.chmod(path, mode)

    def read_settings(self):
        with open(self.settings, "r", encoding="utf-8", newline="") as fh:
            return fh.read()

    def write_options(self, doc, path=None):
        path = path or self.options
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(doc, fh, indent=4)

    def cli_env(self, **extra):
        env = dict(os.environ)
        env["MWOBS_FAKE_RUNNING"] = "0"
        env.update({k: str(v) for k, v in extra.items()})
        return env

    def global_args(self):
        return ["--settings", self.settings, "--options", self.options,
                "--bench-dir", self.bench, "--backups", self.backups,
                "--state-out", self.state_out, "--monitor-dir", self.monitor]

    def run_cli(self, *args, env=None, stdin=subprocess.DEVNULL):
        cmd = [sys.executable, "-I", PERF_BENCH, *args, *self.global_args()]
        return subprocess.run(cmd, capture_output=True, text=True, env=env or self.cli_env(),
                              stdin=stdin, timeout=60)

    def run_inproc_capture(self, *args, env=None):
        """main() as the CLI calls it, with stdout/stderr captured."""
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = self.run_inproc(*args, env=env)
        return code, out.getvalue(), err.getvalue()

    def run_inproc(self, *args, env=None):
        argv = [*args, *self.global_args()]
        with mock.patch.dict(os.environ, env or {"MWOBS_FAKE_RUNNING": "0"}):
            return PB.main(argv)
    def backup_files(self):
        d = Path(self.backups)
        if not d.is_dir():
            return []
        return sorted(p.name for p in d.iterdir() if p.is_file())

    def find_option(self, group, name, path=None):
        doc = json.loads(Path(path or self.settings).read_text(encoding="utf-8"))
        for grp in doc["data"]:
            if grp["group_name"] != group:
                continue
            for opt in grp["options"]:
                if opt["name"] == name:
                    return opt
        raise AssertionError(f"option {group}/{name} not found")


class RoundTripTests(PerfBenchCase):
    def test_full_redump_would_not_be_byte_identical(self):
        text = build_settings_text()
        redump = json.dumps(json.loads(text), indent=4, ensure_ascii=False)
        self.assertNotEqual(redump, text)  # the odd float is why we patch textually
        self.assertIn(ODD_FLOAT_TEXT, text)

    def test_noop_patch_is_byte_identical(self):
        text = build_settings_text()
        self.assertEqual(PB.patch_text(text, []), text)
        self.assertEqual(PB.patch_text(text, []).encode("utf-8"), text.encode("utf-8"))

    def test_noop_patch_real_file_if_present(self):
        if not os.path.isfile(REAL_SETTINGS):
            self.skipTest("real UserSettings.json not present")
        with open(REAL_SETTINGS, "r", encoding="utf-8", newline="") as fh:
            text = fh.read()
        self.assertEqual(PB.patch_text(text, []), text)

    def test_single_patch_touches_only_that_span(self):
        text = build_settings_text()
        settings = PB.UserSettings(self.settings)
        gi, oi, _ = settings.locate("/graphics/presets", "MetalFX_FrameGeneration")
        patched = PB.patch_text(
            text, [(("data", gi, "options", oi, "value"), "true")])
        before = text.splitlines()
        after = patched.splitlines()
        self.assertEqual(len(before), len(after))
        changed = [i for i, (a, b) in enumerate(zip(before, after)) if a != b]
        self.assertEqual(len(changed), 1)
        self.assertEqual(after[changed[0]].strip(), '"value": true,')
        self.assertIn(ODD_FLOAT_TEXT, patched)
        self.assertEqual(PB.UserSettings(self.settings).value("/video/display", "PaperWhiteLevel"),
                         (True, float(ODD_FLOAT_TEXT)))
        self.assertFalse(text.endswith("\n"))
        self.assertFalse(patched.endswith("\n"))

    def test_scanner_spans_match_parsed_document(self):
        text = build_settings_text()
        spans = PB.scan_json_spans(text)
        doc = json.loads(text)
        for gi, grp in enumerate(doc["data"]):
            for oi, opt in enumerate(grp["options"]):
                path = ("data", gi, "options", oi, "value")
                start, end = spans[path]
                value = json.loads(text[start:end])
                self.assertTrue(PB._values_equal(value, opt["value"]) or value == float(ODD_FLOAT_TEXT))


class ValidationTests(PerfBenchCase):
    def stale_env(self):
        self.write_settings(build_settings_text(stale_metalfx=True))

    def test_stale_user_list_makes_preset_invalid(self):
        self.stale_env()
        result = self.run_cli("apply", "stage0-balanced", "--yes")
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("user file lists differ from shipped options for /graphics/presets/MetalFX",
                      result.stderr)
        self.assertEqual(self.read_settings(), build_settings_text(stale_metalfx=True))
        self.assertEqual(self.backup_files(), [])

        state = self.run_cli("state", "--json")
        self.assertEqual(state.returncode, 0, state.stderr)
        doc = json.loads(state.stdout)
        for preset in doc["presets"]:
            self.assertFalse(preset["valid"])
            self.assertIn("user file lists differ from shipped options for /graphics/presets/MetalFX",
                          preset["invalid_reason"])
        self.assertIsNone(doc["active_preset"])

    def test_missing_user_option_makes_preset_invalid(self):
        self.write_settings(build_settings_text(drop={("/graphics/advanced", "VolumetricFogResolution")}))
        result = self.run_cli("apply", "stage0-balanced", "--yes")
        self.assertEqual(result.returncode, 2)
        self.assertIn("option missing from UserSettings.json: /graphics/advanced/VolumetricFogResolution",
                      result.stderr)

    def test_missing_user_list_entry_is_invalid(self):
        # User list is shorter than the shipped one, so the target index has no element.
        doc = build_settings_doc()
        for grp in doc["data"]:
            if grp["group_name"] == "/graphics/presets":
                for opt in grp["options"]:
                    if opt["name"] == "MetalFX":
                        opt["values"] = ["Auto"]
        self.write_settings(json.dumps(doc, indent=4, ensure_ascii=False) + "\n")
        result = self.run_cli("apply", "stage0-balanced", "--yes")
        self.assertEqual(result.returncode, 2)
        self.assertIn("user file lists differ from shipped options for /graphics/presets/MetalFX",
                      result.stderr)

    def test_type_mismatch_is_invalid(self):
        presets = PB.load_presets(PRESETS_PATH)
        settings = PB.UserSettings(self.settings)
        shipped = PB.ShippedOptions(self.options)
        preset = {"id": "bad", "label": "bad", "description": "bad", "changes": [
            {"group": "/graphics/presets", "name": "MetalFX_FrameGeneration", "to": "true"},
            {"group": "/graphics/presets", "name": "DRS_TargetFPS", "to": 61.5},
            {"group": "/graphics/advanced", "name": "AmbientOcclusion", "to": "Ultra"},
        ]}
        entries, valid, reason = PB.analyze_preset(preset, settings, self.settings, shipped)
        self.assertFalse(valid)
        self.assertEqual(reason, "type mismatch for /graphics/presets/MetalFX_FrameGeneration: "
                                 "expected bool, got \"true\"")
        self.assertTrue(entries[1]["problem"].startswith("type mismatch for /graphics/presets/DRS_TargetFPS"))
        self.assertEqual(entries[2]["problem"],
                         "target value \"Ultra\" is not in the shipped value list for /graphics/advanced/AmbientOcclusion")
        self.assertIsNotNone(presets)

    def test_missing_shipped_options_marks_list_preset_invalid(self):
        os.unlink(self.options)
        result = self.run_cli("apply", "stage0-balanced", "--yes")
        self.assertEqual(result.returncode, 2)
        self.assertIn("shipped options.json not found", result.stderr)

    def test_unknown_preset_is_an_error(self):
        result = self.run_cli("diff", "no-such-preset")
        self.assertEqual(result.returncode, 1)
        self.assertIn("unknown preset", result.stderr)


class ApplyTests(PerfBenchCase):
    def test_apply_sets_value_and_index(self):
        original_text = self.read_settings()
        original_stat = os.stat(self.settings)
        result = self.run_cli("apply", "stage0-balanced", "--yes")
        self.assertEqual(result.returncode, 0, result.stderr)
        new_text = self.read_settings()

        # values + indices
        self.assertEqual(self.find_option("/graphics/presets", "MetalFX")["value"], "Performance")
        self.assertEqual(self.find_option("/graphics/presets", "MetalFX")["index"], 3)
        self.assertEqual(self.find_option("/graphics/presets", "ResolutionScaling")["value"], "MetalFX")
        self.assertEqual(self.find_option("/graphics/presets", "ResolutionScaling")["index"], 2)
        frame_gen = self.find_option("/graphics/presets", "FrameGeneration")
        self.assertEqual(frame_gen["value"], "MetalFX")
        self.assertEqual(frame_gen["index"], 2)  # shipped list, user entry had no values
        self.assertIs(self.find_option("/graphics/presets", "MetalFX_FrameGeneration")["value"], True)
        self.assertIs(self.find_option("/graphics/presets", "FSR3_FrameGeneration")["value"], False)
        self.assertIs(self.find_option("/graphics/presets", "DynamicResolutionScaling")["value"], False)
        self.assertEqual(self.find_option("/graphics/advanced", "VolumetricFogResolution")["value"], "Medium")
        self.assertEqual(self.find_option("/graphics/advanced", "VolumetricFogResolution")["index"], 1)
        self.assertEqual(self.find_option("/graphics/advanced", "DistantShadowsResolution")["index"], 0)
        self.assertEqual(self.find_option("/graphics/advanced", "AmbientOcclusion")["value"], "Medium")
        self.assertEqual(self.find_option("/graphics/advanced", "AmbientOcclusion")["index"], 2)
        self.assertIs(self.find_option("/graphics/advanced", "ContactShadows")["value"], False)

        # textual patch only: same line count, only value/index lines changed,
        # floats and unrelated groups byte-identical, no trailing newline added
        before, after = original_text.splitlines(), new_text.splitlines()
        self.assertEqual(len(before), len(after))
        changed = [b for a, b in zip(before, after) if a != b]
        self.assertEqual(len(changed), 14)  # 9 pending changes: 5 scalars + 4 value/index pairs... see below
        for line in changed:
            self.assertRegex(line.strip(), r'^"(value|index)": [^,]+(,)?$')
        self.assertIn(ODD_FLOAT_TEXT, new_text)
        self.assertIn('"value": 0.8500000238', new_text)
        self.assertFalse(new_text.endswith("\n"))
        self.assertEqual(json.loads(new_text)["version"], 152)
        self.assertIs(self.find_option("/controls/fppcameramouse", "FPP_MouseInvertX")["value"], False)

        # mode preserved
        self.assertEqual(os.stat(self.settings).st_mode & 0o7777, original_stat.st_mode & 0o7777)

        # backup created with the original bytes and the original mtime (copy2)
        backups = self.backup_files()
        self.assertEqual(len(backups), 1)
        self.assertRegex(backups[0], r"^UserSettings-\d{8}-\d{6}\.json$")
        backup_path = os.path.join(self.backups, backups[0])
        with open(backup_path, "r", encoding="utf-8", newline="") as fh:
            self.assertEqual(fh.read(), original_text)
        self.assertEqual(int(os.stat(backup_path).st_mtime), int(original_stat.st_mtime))

    def test_apply_is_idempotent_second_time(self):
        self.assertEqual(self.run_cli("apply", "stage0-balanced", "--yes").returncode, 0)
        applied_text = self.read_settings()
        second = self.run_cli("apply", "stage0-balanced", "--yes")
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertIn("already at stage0-balanced", second.stdout)
        self.assertEqual(self.read_settings(), applied_text)
        self.assertEqual(len(self.backup_files()), 1)

    def test_dry_run_writes_nothing(self):
        original = self.read_settings()
        result = self.run_cli("apply", "stage0-max", "--dry-run")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("dry run", result.stdout)
        self.assertEqual(self.read_settings(), original)
        self.assertEqual(self.backup_files(), [])

    def test_refuses_without_yes_when_stdin_is_not_a_tty(self):
        original = self.read_settings()
        result = self.run_cli("apply", "stage0-balanced")
        self.assertEqual(result.returncode, 2)
        self.assertIn("stdin is not a tty", result.stderr)
        self.assertEqual(self.read_settings(), original)
        self.assertEqual(self.backup_files(), [])

    def test_refuses_declined_prompt_when_stdin_is_a_tty(self):
        original = self.read_settings()
        argv = ["apply", "stage0-balanced", *self.global_args()]
        argv = ["apply", "stage0-balanced", *self.global_args()]
        r_fd, w_fd = os.pipe()
        with os.fdopen(w_fd, "w") as writer, os.fdopen(r_fd, "r") as reader:
            writer.write("no\n")
            writer.flush()
            with mock.patch.dict(os.environ, {"MWOBS_FAKE_RUNNING": "0"}), \
                    mock.patch.object(sys, "stdin", reader), \
                    mock.patch.object(sys.stdin, "isatty", lambda: True), \
                    contextlib.redirect_stdout(io.StringIO()), \
                    contextlib.redirect_stderr(io.StringIO()):
                code = PB.main(argv)
        self.assertEqual(code, 2)
        self.assertEqual(self.read_settings(), original)
        self.assertEqual(self.backup_files(), [])

    def test_game_running_refuses_apply_and_rollback(self):
        original = self.read_settings()
        env = self.cli_env(MWOBS_FAKE_RUNNING="1")
        apply_result = self.run_cli("apply", "stage0-balanced", "--yes", env=env)
        self.assertEqual(apply_result.returncode, 2)
        self.assertIn("Cyberpunk2077 is running", apply_result.stderr)
        self.assertEqual(self.read_settings(), original)
        self.assertEqual(self.backup_files(), [])
        rollback_result = self.run_cli("rollback", env=env)
        self.assertEqual(rollback_result.returncode, 2)
        self.assertIn("Cyberpunk2077 is running", rollback_result.stderr)
        state = json.loads(self.run_cli("state", "--json", env=env).stdout)
        self.assertIs(state["game_running"], True)

    def test_backup_pruning_keeps_newest_thirty(self):
        original = self.read_settings()
        os.makedirs(self.backups, exist_ok=True)
        for i in range(35):
            stamp = f"UserSettings-20260101-0000{i:02d}.json"
            Path(self.backups, stamp).write_text(f"old backup {i}", encoding="utf-8")
        result = self.run_cli("apply", "stage0-balanced", "--yes")
        self.assertEqual(result.returncode, 0, result.stderr)
        kept = self.backup_files()
        self.assertEqual(len(kept), 30)
        # the oldest six old backups are gone, the new one plus newest 29 old ones stay
        for i in range(6):
            self.assertNotIn(f"UserSettings-20260101-0000{i:02d}.json", kept)
        for i in range(6, 35):
            self.assertIn(f"UserSettings-20260101-0000{i:02d}.json", kept)
        new_backups = [name for name in kept if not name.startswith("UserSettings-20260101-")]
        self.assertEqual(len(new_backups), 1)
        with open(os.path.join(self.backups, new_backups[0]), "r", encoding="utf-8", newline="") as fh:
            self.assertEqual(fh.read(), original)

    def test_verify_mismatch_restores_backup_and_exits_1(self):
        original = self.read_settings()
        real_verify = PB.verify_applied
        calls = []

        def fake_verify(path, expected):
            calls.append(expected)
            return ["forced mismatch for test"]

        with mock.patch.object(PB, "verify_applied", fake_verify):
            code, _out, _err = self.run_inproc_capture("apply", "stage0-balanced", "--yes")
        self.assertEqual(code, 1)
        self.assertEqual(len(calls), 1)
        self.assertEqual(self.read_settings(), original)
        self.assertEqual(len(self.backup_files()), 1)
        self.assertIs(real_verify, PB.verify_applied)

    def test_verify_mismatch_message_names_the_restore(self):
        original = self.read_settings()
        with mock.patch.object(PB, "verify_applied",
                               lambda path, expected: ["/graphics/presets/MetalFX: value is Dynamic, expected Performance"]):
            code, out, err = self.run_inproc_capture("apply", "stage0-balanced", "--yes")
        self.assertEqual(code, 1)
        self.assertIn("verification failed", err)
        self.assertIn("/graphics/presets/MetalFX: value is Dynamic, expected Performance", err)
        self.assertIn("restored", err)
        self.assertEqual(self.read_settings(), original)


class RollbackTests(PerfBenchCase):
    def apply_balanced(self):
        result = self.run_cli("apply", "stage0-balanced", "--yes")
        self.assertEqual(result.returncode, 0, result.stderr)
        return self.read_settings()

    def test_rollback_restores_previous_bytes_and_is_reversible(self):
        original = self.read_settings()
        applied = self.apply_balanced()
        self.assertNotEqual(applied, original)

        first = self.run_cli("rollback")
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertEqual(self.read_settings(), original)
        self.assertEqual(len(self.backup_files()), 2)

        # rollback saved the applied file first, so rolling back again returns to it
        second = self.run_cli("rollback")
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertEqual(self.read_settings(), applied)

    def test_rollback_skips_backups_equal_to_current(self):
        original = self.read_settings()
        self.apply_balanced()
        # A backup identical to the current file must not be chosen.
        stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime(time.time() + 5))
        shutil.copy2(self.settings, os.path.join(self.backups, f"UserSettings-{stamp}.json"))
        result = self.run_cli("rollback")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.read_settings(), original)

    def test_rollback_file_restores_named_backup(self):
        original = self.read_settings()
        applied = self.apply_balanced()
        backups = self.backup_files()
        self.assertEqual(len(backups), 1)
        backup_path = os.path.join(self.backups, backups[0])
        result = self.run_cli("rollback", "--file", backup_path)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.read_settings(), original)
        # and the applied state is still reachable from the backup rollback made
        applied_backup = [b for b in self.backup_files() if b != backups[0]]
        self.assertEqual(len(applied_backup), 1)
        self.assertEqual(Path(self.backups, applied_backup[0]).read_text(encoding="utf-8"), applied)

    def test_rollback_file_missing_is_an_error(self):
        result = self.run_cli("rollback", "--file", os.path.join(self.tmp, "nope.json"))
        self.assertEqual(result.returncode, 1)
        self.assertIn("backup file not found", result.stderr)

    def test_rollback_without_backups_is_an_error(self):
        result = self.run_cli("rollback")
        self.assertEqual(result.returncode, 1)
        self.assertIn("no backup differs", result.stderr)

    def test_rollback_when_settings_missing_restores_newest(self):
        original = self.read_settings()
        os.makedirs(self.backups, exist_ok=True)
        shutil.copy2(self.settings, os.path.join(self.backups, "UserSettings-20260101-010101.json"))
        os.unlink(self.settings)
        result = self.run_cli("rollback")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.read_settings(), original)


class StateTests(PerfBenchCase):
    STATE_KEYS = {
        "schema", "generated", "game_dir", "settings_path", "settings_found",
        "game_running", "current", "presets", "active_preset", "backups", "runs", "fit",
    }
    PRESET_KEYS = {"id", "label", "description", "changes", "pending", "valid", "invalid_reason"}
    RUN_KEYS = {
        "id", "time", "game_version", "output", "upscaler", "upscaler_quality",
        "frame_gen", "drs", "vsync", "avg_fps", "min_fps", "max_fps",
        "real_frames", "displayed_frames", "real_ms_p50", "real_ms_p95", "real_ms_p99",
        "real_fps", "gpu_mb_max", "cpu_mb_max", "monitor",
    }

    def test_state_json_schema_and_file(self):
        write_run(self.bench, "benchmark_2026-01-01_10-00-00", mfx=True, mfx_quality=3,
                  frame_times=(10.0, 12.0), vsync=True)
        result = self.run_cli("state", "--json")
        self.assertEqual(result.returncode, 0, result.stderr)
        state = json.loads(result.stdout)
        self.assertEqual(set(state), self.STATE_KEYS)
        self.assertEqual(state["schema"], "macwall.perf.state.v1")
        self.assertRegex(state["generated"], r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}[+-]\d{2}:\d{2}$")
        self.assertEqual(state["settings_path"], os.path.abspath(self.settings))
        self.assertIs(state["settings_found"], True)
        self.assertIs(state["game_running"], False)
        self.assertTrue(os.path.isabs(state["game_dir"]))
        for entry in state["current"]:
            self.assertEqual(set(entry), {"group", "name", "value"})
        watched = json.loads(Path(PRESETS_PATH).read_text(encoding="utf-8"))["watched"]
        self.assertEqual([(e["group"], e["name"]) for e in state["current"]],
                         [(g, n) for g, n in watched])
        current = {(e["group"], e["name"]): e["value"] for e in state["current"]}
        self.assertIs(current[("/graphics/presets", "MetalFX_FrameGeneration")], False)
        self.assertEqual(current[("/video/display", "Resolution")], "2238x1398")
        for preset in state["presets"]:
            self.assertEqual(set(preset), self.PRESET_KEYS)
            for change in preset["changes"]:
                self.assertEqual(set(change), {"group", "name", "from", "to"})
            self.assertEqual(preset["pending"],
                             sum(1 for c in preset["changes"] if c["from"] != c["to"]))
        self.assertIsNone(state["active_preset"])
        self.assertEqual(state["backups"], [])
        run = state["runs"][0]
        self.assertEqual(set(run), self.RUN_KEYS)
        self.assertEqual(run["upscaler"], "MetalFX")
        self.assertEqual(run["upscaler_quality"], "Performance")
        self.assertIs(run["vsync"], True)
        self.assertIsNone(state["fit"])  # only one eligible run

        # the file on disk matches stdout and is written atomically
        on_disk = json.loads(Path(self.state_out).read_text(encoding="utf-8"))
        self.assertEqual(on_disk, state)
        self.assertFalse(any(p.name.endswith(".tmp")
                             for p in Path(self.state_out).parent.iterdir()))

    def test_apply_and_rollback_refresh_the_state_file(self):
        # The TUI reloads state.json after these jobs, so they must rewrite it.
        result = self.run_cli("apply", "stage0-balanced", "--yes")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("state refreshed", result.stdout)
        state = json.loads(Path(self.state_out).read_text(encoding="utf-8"))
        self.assertEqual(state["active_preset"], "stage0-balanced")
        self.assertEqual(len(state["backups"]), 1)

        result = self.run_cli("rollback")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("state refreshed", result.stdout)
        state = json.loads(Path(self.state_out).read_text(encoding="utf-8"))
        self.assertIsNone(state["active_preset"])
        self.assertEqual(len(state["backups"]), 2)

    def test_active_preset_after_apply(self):
        self.assertEqual(self.run_cli("apply", "stage0-balanced", "--yes").returncode, 0)
        result = self.run_cli("state", "--json")
        self.assertEqual(result.returncode, 0, result.stderr)
        state = json.loads(result.stdout)
        self.assertEqual(state["active_preset"], "stage0-balanced")
        by_id = {p["id"]: p for p in state["presets"]}
        self.assertEqual(by_id["stage0-balanced"]["pending"], 0)
        self.assertIs(by_id["stage0-balanced"]["valid"], True)
        self.assertIsNone(by_id["stage0-balanced"]["invalid_reason"])
        self.assertGreater(by_id["stage0-max"]["pending"], 0)
        self.assertEqual(len(state["backups"]), 1)
        self.assertTrue(state["backups"][0]["file"].endswith(".json"))
        self.assertEqual(set(state["backups"][0]), {"file", "time", "bytes"})
        self.assertGreater(state["backups"][0]["bytes"], 0)

    def test_state_summary_line(self):
        result = self.run_cli("state")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(result.stdout.strip().splitlines()), 1)
        self.assertIn("presets=[stage0-balanced pending", result.stdout)
        self.assertIn("fit unavailable", result.stdout)

    def test_state_with_missing_settings(self):
        os.unlink(self.settings)
        result = self.run_cli("state", "--json")
        self.assertEqual(result.returncode, 0, result.stderr)
        state = json.loads(result.stdout)
        self.assertIs(state["settings_found"], False)
        self.assertTrue(all(e["value"] is None for e in state["current"]))
        for preset in state["presets"]:
            self.assertIs(preset["valid"], False)
            self.assertIn("UserSettings.json not found", preset["invalid_reason"])
        presets_cmd = self.run_cli("presets")
        self.assertEqual(presets_cmd.returncode, 0)
        self.assertIn("UserSettings.json not found", presets_cmd.stdout)


class RunsTests(PerfBenchCase):
    def test_runs_parse_real_vs_displayed_frames(self):
        write_run(self.bench, "benchmark_2026-01-01_10-00-00",
                  mfx=True, mfx_quality=3, frame_times=(20.0, 20.0, 20.0, 20.0),
                  frame_number=4, vsync=True, drop_fg_keys=True)  # older run, no FG keys
        write_run(self.bench, "benchmark_2026-01-02_10-00-00",
                  fsr2=True, fsr2_quality=1, fsr3_fg=True,
                  frame_times=(30.0, 30.0, 30.0), frame_number=6)
        write_run(self.bench, "benchmark_2026-01-03_10-00-00",
                  mfx=True, mfx_quality=5, mfx_fg=True,
                  frame_times=(40.0, 40.0), frame_number=4)
        result = self.run_cli("runs")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("fit: unavailable", result.stdout)

        state = json.loads(self.run_cli("state", "--json").stdout)
        runs = {r["id"]: r for r in state["runs"]}
        self.assertEqual(list(runs), ["benchmark_2026-01-03_10-00-00",
                                      "benchmark_2026-01-02_10-00-00",
                                      "benchmark_2026-01-01_10-00-00"])  # newest first

        old = runs["benchmark_2026-01-01_10-00-00"]
        self.assertEqual(old["upscaler"], "MetalFX")
        self.assertEqual(old["upscaler_quality"], "Performance")
        self.assertEqual(old["frame_gen"], "Off")           # absent FG key -> Off
        self.assertEqual(old["real_frames"], 4)
        self.assertEqual(old["displayed_frames"], 4)
        self.assertIs(old["vsync"], True)
        self.assertEqual(old["real_ms_p50"], 20.0)
        self.assertEqual(old["real_fps"], 50.0)
        self.assertEqual(old["drs"], "off")
        self.assertEqual(old["output"], "1920x1080")
        self.assertEqual(old["time"], "2026-01-01T10:00:00")
        self.assertEqual(old["gpu_mb_max"], 2003.0)
        self.assertEqual(old["cpu_mb_max"], 1003.0)

        fsr2 = runs["benchmark_2026-01-02_10-00-00"]
        self.assertEqual(fsr2["upscaler"], "FSR2")
        self.assertEqual(fsr2["upscaler_quality"], "Quality")
        self.assertEqual(fsr2["frame_gen"], "FSR3")
        self.assertEqual(fsr2["real_frames"], 3)
        self.assertEqual(fsr2["displayed_frames"], 6)       # summary counts displayed frames
        self.assertIs(fsr2["vsync"], False)

        mfx_fg = runs["benchmark_2026-01-03_10-00-00"]
        self.assertEqual(mfx_fg["upscaler"], "MetalFX")
        self.assertEqual(mfx_fg["upscaler_quality"], "Dynamic")
        self.assertEqual(mfx_fg["frame_gen"], "MetalFX")
        self.assertEqual((mfx_fg["real_frames"], mfx_fg["displayed_frames"]), (2, 4))
        self.assertIs(mfx_fg["vsync"], False)

        self.assertIn("2.00x", result.stdout)  # displayed/real ratio in the table

    def test_drs_and_fit_rules(self):
        # Three eligible runs: fixed scale known, frame gen off, DRS off.
        write_run(self.bench, "benchmark_2026-02-01_10-00-00",
                  width=1920, height=1080, frame_times=(10.0, 10.0))
        write_run(self.bench, "benchmark_2026-02-02_10-00-00",
                  width=3840, height=2160, frame_times=(30.0, 30.0))
        write_run(self.bench, "benchmark_2026-02-03_10-00-00",
                  mfx=True, mfx_quality=3, width=3840, height=2160, frame_times=(15.0, 15.0))
        # Ineligible: DRS on, MetalFX Auto, FSR2, frame gen on.
        write_run(self.bench, "benchmark_2026-02-04_10-00-00", drs=True, frame_times=(1.0, 1.0))
        write_run(self.bench, "benchmark_2026-02-05_10-00-00",
                  mfx=True, mfx_quality=0, frame_times=(2.0, 2.0))
        write_run(self.bench, "benchmark_2026-02-06_10-00-00", fsr2=True, frame_times=(3.0, 3.0))
        write_run(self.bench, "benchmark_2026-02-07_10-00-00", mfx_fg=True, frame_times=(4.0, 4.0))

        state = json.loads(self.run_cli("state", "--json").stdout)
        runs = {r["id"]: r for r in state["runs"]}
        self.assertEqual(runs["benchmark_2026-02-04_10-00-00"]["drs"], "50-65@60")

        fit = state["fit"]
        self.assertIsNotNone(fit)
        self.assertEqual(set(fit), {"fixed_ms", "ms_per_render_mpx", "n", "note"})
        self.assertEqual(fit["n"], 3)
        xs = [1920 * 1080 * 1.0 / 1e6,
              3840 * 2160 * 1.0 / 1e6,
              3840 * 2160 * 0.5 * 0.5 / 1e6]
        ys = [10.0, 30.0, 15.0]
        mx, my = sum(xs) / 3, sum(ys) / 3
        k = sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / sum((x - mx) ** 2 for x in xs)
        fixed = my - k * mx
        self.assertAlmostEqual(fit["ms_per_render_mpx"], k, places=2)
        self.assertAlmostEqual(fit["fixed_ms"], fixed, places=2)
        self.assertIn("least squares", fit["note"])

        runs_out = self.run_cli("runs")
        self.assertIn("fit: real p50 =", runs_out.stdout)
        self.assertIn("(n=3)", runs_out.stdout)

    def test_fit_excludes_vsync_runs_and_names_versions(self):
        write_run(self.bench, "benchmark_2026-04-01_10-00-00", width=1920, height=1080,
                  frame_times=(10.0, 10.0))
        write_run(self.bench, "benchmark_2026-04-02_10-00-00", width=3840, height=2160,
                  frame_times=(30.0, 30.0), game_version="2.3")
        write_run(self.bench, "benchmark_2026-04-03_10-00-00", mfx=True, mfx_quality=3,
                  width=3840, height=2160, frame_times=(15.0, 15.0))
        # A vsync-capped run would bend the line; it must not count.
        write_run(self.bench, "benchmark_2026-04-04_10-00-00", width=1280, height=720,
                  frame_times=(16.7, 16.7), vsync=True)
        state = json.loads(self.run_cli("state", "--json").stdout)
        self.assertEqual(state["fit"]["n"], 3)
        self.assertIn("vsync off", state["fit"]["note"])
        self.assertIn("game versions 2.3, 2.5", state["fit"]["note"])

    def test_metalfx_quality_names_follow_game_version(self):
        # 2.3 had no "Ultra Performance": index 4 was Dynamic there.
        write_run(self.bench, "benchmark_2026-05-01_10-00-00", mfx=True, mfx_quality=4,
                  game_version="2.3")
        write_run(self.bench, "benchmark_2026-05-02_10-00-00", mfx=True, mfx_quality=4,
                  game_version="2.5")
        write_run(self.bench, "benchmark_2026-05-03_10-00-00", mfx=True, mfx_quality=3,
                  game_version="2.3")
        write_run(self.bench, "benchmark_2026-05-04_10-00-00", mfx=True, mfx_quality=4,
                  game_version="2.51")
        state = json.loads(self.run_cli("state", "--json").stdout)
        runs = {r["id"]: r for r in state["runs"]}
        self.assertEqual(runs["benchmark_2026-05-01_10-00-00"]["upscaler_quality"], "Dynamic")
        self.assertEqual(runs["benchmark_2026-05-02_10-00-00"]["upscaler_quality"], "Ultra Performance")
        self.assertEqual(runs["benchmark_2026-05-03_10-00-00"]["upscaler_quality"], "Performance")
        self.assertEqual(runs["benchmark_2026-05-04_10-00-00"]["upscaler_quality"], "Ultra Performance")

    def test_version_before_2_5(self):
        for version, expected in (("2.3", True), ("2.21", True), ("2.12", True), ("2.0", True),
                                  ("2.5", False), ("2.51", False), ("3.0", False),
                                  ("", False), (None, False), ("x", False)):
            self.assertIs(PB._version_before_2_5(version), expected, version)

    def test_monitor_samples_join_the_run_window(self):
        run_id = "benchmark_2026-06-01_12-00-00"
        write_run(self.bench, run_id, mfx=True, mfx_quality=3, mfx_fg=True,
                  frame_times=(20.0, 20.0), frame_number=4)
        start = datetime.datetime(2026, 6, 1, 12, 0, 0).astimezone().timestamp()
        end = start + 90.0
        os.utime(Path(self.bench) / run_id / "summary.json", (end, end))
        os.makedirs(self.monitor)

        def sample(t, watts, p6, temp, pressure, throttle):
            return {"t": t, "iso": "x", "dt": 1.0, "thermal_pressure": pressure,
                    "gpu": {"util_device": 99, "util_renderer": 99, "util_tiler": 50,
                            "pstate_residency": {"OFF": 0.0, "P5": 1.0 - p6, "P6": p6},
                            "active_mhz": None, "power_w": watts,
                            "throttle": {"Total": throttle}},
                    "temps_c": {"max": temp, "gpu_max": None, "soc_max": temp, "n": 3},
                    "cpu": {"clusters": {}},
                    "game": {"pid": 7, "cpu_pct": 300.0, "rss_mb": 1.0, "threads": []}}

        lines = [sample(start - 30, 99.0, 0.0, 99.0, 3, 50)]        # before the run: ignored
        lines += [sample(start + i, 30.0, 0.75, 80.0 + i * 0.1, 1, 2) for i in range(1, 61)]
        lines += [sample(end + 30, 99.0, 0.0, 99.0, 3, 50)]         # after the run: ignored
        with open(os.path.join(self.monitor, "monitor-20260601-115900.jsonl"), "w") as fh:
            for line in lines:
                fh.write(json.dumps(line) + "\n")
        # a run no recording covers stays null
        write_run(self.bench, "benchmark_2026-06-02_12-00-00", frame_times=(10.0, 10.0))

        state = json.loads(self.run_cli("state", "--json").stdout)
        runs = {r["id"]: r for r in state["runs"]}
        mon = runs[run_id]["monitor"]
        self.assertIsNotNone(mon)
        self.assertEqual(mon["samples"], 60)
        self.assertAlmostEqual(mon["gpu_w_mean"], 30.0, places=1)
        self.assertAlmostEqual(mon["top_clock_share"], 0.75, places=2)
        self.assertEqual(mon["thermal_pressure_max"], 1)
        self.assertAlmostEqual(mon["soc_temp_max"], 86.0, places=1)
        self.assertLess(mon["soc_temp_max"], 99.0, "samples outside the window leaked in")
        self.assertGreater(mon["coverage"], 0.6)
        self.assertIsNone(runs["benchmark_2026-06-02_12-00-00"]["monitor"])
        out = self.run_cli("runs").stdout
        self.assertIn("telemetry (perf_monitor samples inside each run):", out)
        self.assertIn("@1296", out)

    def test_fit_null_below_three_runs(self):
        write_run(self.bench, "benchmark_2026-03-01_10-00-00", frame_times=(10.0, 10.0))
        write_run(self.bench, "benchmark_2026-03-02_10-00-00", frame_times=(12.0, 12.0))
        state = json.loads(self.run_cli("state", "--json").stdout)
        self.assertIsNone(state["fit"])
        self.assertEqual(len(state["runs"]), 2)
        self.assertIn("fit: unavailable", self.run_cli("runs").stdout)

    def test_runs_on_empty_bench_dir(self):
        result = self.run_cli("runs")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("no benchmark runs", result.stdout)

    def test_compare_deltas_and_settings_diff(self):
        write_run(self.bench, "benchmark_2026-04-01_10-00-00",
                  width=1920, height=1080, frame_times=(20.0, 20.0), vsync=True)
        write_run(self.bench, "benchmark_2026-04-02_10-00-00",
                  width=1920, height=1080, frame_times=(10.0, 10.0), vsync=False,
                  mfx=True, mfx_quality=3)
        result = self.run_cli("compare", "2026-04-01", "04-02")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("real_ms_p50", result.stdout)
        self.assertIn("-50.0%", result.stdout)   # 20ms -> 10ms is -50%
        self.assertIn("+50.00", result.stdout)   # real fps 50 -> 100
        self.assertIn("verticalSync", result.stdout)
        self.assertIn("MFXEnabled", result.stdout)

        missing = self.run_cli("compare", "2026-04-01", "nope")
        self.assertEqual(missing.returncode, 1)
        self.assertIn("no benchmark run matches", missing.stderr)


class PresetsCommandTests(PerfBenchCase):
    def test_presets_and_diff_output(self):
        result = self.run_cli("presets")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("stage0-balanced", result.stdout)
        self.assertIn("stage0-max", result.stdout)
        self.assertIn("yes", result.stdout)

        diff = self.run_cli("diff", "stage0-balanced")
        self.assertEqual(diff.returncode, 0, diff.stderr)
        self.assertIn("/graphics/presets", diff.stdout)
        self.assertIn("Performance", diff.stdout)
        self.assertIn("valid: yes; 9 of 10 change(s) pending", diff.stdout)

    def test_presets_file_matches_spec(self):
        doc = PB.load_presets(PRESETS_PATH)
        self.assertEqual(doc["schema"], "macwall.perf.presets.v1")
        self.assertEqual([p["id"] for p in doc["presets"]], ["stage0-balanced", "stage0-max"])
        self.assertEqual(doc["presets"][0]["label"], "Stage 0 · balanced")
        self.assertEqual(doc["presets"][1]["label"], "Stage 0 · max fps")
        watched = {(g, n) for g, n in doc["watched"]}
        self.assertIn(("/graphics/advanced", "GlobaIlluminationRange"), watched)
        self.assertIn(("/gameplay/performance", "CrowdDensity"), watched)
        self.assertIn(("/graphics/performance", "CrowdDensity"), watched)
        balanced = {(c["group"], c["name"]): c["to"] for c in doc["presets"][0]["changes"]}
        self.assertEqual(len(balanced), 10)
        self.assertEqual(balanced[("/graphics/presets", "MetalFX")], "Performance")
        self.assertEqual(balanced[("/graphics/presets", "FrameGeneration")], "MetalFX")
        self.assertIs(balanced[("/graphics/presets", "MetalFX_FrameGeneration")], True)
        self.assertIs(balanced[("/graphics/presets", "FSR3_FrameGeneration")], False)
        self.assertIs(balanced[("/graphics/presets", "DynamicResolutionScaling")], False)
        maximum = {(c["group"], c["name"]): c["to"] for c in doc["presets"][1]["changes"]}
        self.assertEqual(len(maximum), 16)
        for key, value in balanced.items():
            if key not in (("/graphics/advanced", "VolumetricFogResolution"),
                           ("/graphics/advanced", "AmbientOcclusion")):
                self.assertEqual(maximum[key], value, key)
        self.assertEqual(maximum[("/graphics/advanced", "VolumetricFogResolution")], "Low")
        self.assertEqual(maximum[("/graphics/advanced", "AmbientOcclusion")], "Low")
        self.assertEqual(maximum[("/gameplay/performance", "CrowdDensity")], "Low")
        self.assertEqual(maximum[("/graphics/performance", "CrowdDensity")], "Low")


class PluginObserverCompatTests(unittest.TestCase):
    def test_both_live_schemas_accepted(self):
        self.assertTrue(PB.live_schema_supported("macwall.observer.live.v1"))
        self.assertTrue(PB.live_schema_supported("macwall.perf.live.v1"))
        self.assertFalse(PB.live_schema_supported("macwall.other.v1"))

    def test_plugin_files_new_first_old_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            game = Path(tmp) / "game"
            old = game / "red4ext/plugins/macwall_perf"
            new = game / "red4ext/plugins/macwall_observer"
            self.assertEqual(PB.plugin_dir(game), new)
            old.mkdir(parents=True)
            (old / "live.json").write_text("{}", encoding="utf-8")
            self.assertEqual(PB.plugin_dir(game), old)
            self.assertEqual(PB.plugin_file(game, "live.json"), old / "live.json")
            new.mkdir(parents=True)
            self.assertEqual(PB.plugin_dir(game), new)
            # A new folder without the file falls back to old data.
            self.assertEqual(PB.plugin_file(game, "live.json"), old / "live.json")
            (new / "live.json").write_text("{}", encoding="utf-8")
            self.assertEqual(PB.plugin_file(game, "live.json"), new / "live.json")
            self.assertIsNone(PB.plugin_file(game, "profiles/missing.json"))


class BackupsCommandTests(PerfBenchCase):
    def test_backups_listing(self):
        empty = self.run_cli("backups")
        self.assertEqual(empty.returncode, 0)
        self.assertIn("no backups", empty.stdout)
        self.assertEqual(self.run_cli("apply", "stage0-balanced", "--yes").returncode, 0)
        listed = self.run_cli("backups")
        self.assertEqual(listed.returncode, 0)
        self.assertIn("UserSettings-", listed.stdout)
        self.assertIn("1 backup(s)", listed.stdout)

    def test_create_backup_unique_names_and_sorting(self):
        paths = [PB.create_backup(self.settings, self.backups) for _ in range(3)]
        names = [p.name for p in paths]
        self.assertEqual(len(set(names)), 3)
        listed = PB.list_backups(self.backups)
        self.assertEqual(len(listed), 3)
        stamps = [PB.backup_time_iso(p) for p in listed]
        self.assertEqual(stamps, sorted(stamps, reverse=True))


if __name__ == "__main__":
    unittest.main(verbosity=2)
