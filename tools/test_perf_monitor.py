#!/usr/bin/env python3
"""Tests for tools/perf_monitor.py (stdlib unittest, runnable with python3 -I).

    python3 -I tools/test_perf_monitor.py

The pure parts (residency fractions, MHz weighting, frequency-table decoding,
`ps -M` parsing, libproc thread / SMC fan decoding, pidfile classification,
JSONL round trip, `summarize_window`) run everywhere against synthetic fixtures.
The integration tests at the bottom
drive the real CLI (`probe`, a 3 s `record --interval 0.5`, status/refusal/stop
with a background recorder, stale pidfile replacement) on this Mac and are
skipped unless the host is macOS arm64. The recorder is the only process these
tests start or signal; the game is never touched. All files go to temp dirs.
"""

from __future__ import annotations

import ctypes
import json
import os
import platform
import struct
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import perf_monitor as PM  # noqa: E402

MONITOR = os.path.join(HERE, "perf_monitor.py")
IS_APPLE_SILICON_MAC = sys.platform == "darwin" and platform.machine() == "arm64"

GPU_STATES_ON = {"OFF": 50, "P1": 25, "P2": 15, "P3": 10}
GPU_STATES_HOT = {"OFF": 0, "P1": 40, "P2": 60, "P3": 0}


def make_sample(t, dt, *, power=0.7, states=None, active_mhz=None,
                util_device=12, temps=(50.0, None, 50.0, 10), thermal=0,
                throttle=None, game_pid=None, game_cpu=None, game_rss=None,
                ecpu=0.2, pcpu=0.05, fans=None):
    """A schema-conformant sample built through the module's own builder."""
    gpu = {
        "util_device": util_device,
        "util_renderer": util_device - 1 if util_device is not None else None,
        "util_tiler": util_device - 2 if util_device is not None else None,
        "pstate_residency": PM.residency_fractions(states) if states else None,
        "active_mhz": active_mhz,
        "power_w": power,
        "throttle": throttle,
    }
    temps_c = {"max": temps[0], "gpu_max": temps[1], "soc_max": temps[2], "n": temps[3]}
    cpu = {"clusters": {"ECPU": {"active_frac": ecpu}, "PCPU": {"active_frac": pcpu}}}
    game = {"pid": game_pid, "cpu_pct": game_cpu, "rss_mb": game_rss,
            "threads": None if game_pid is None else []}
    iso = PM._local_now_iso(t)
    return PM.build_sample(t, iso, dt, thermal_pressure=thermal, gpu=gpu,
                           temps_c=temps_c, cpu=cpu, game=game, fans=fans)


class ResidencyMathTests(unittest.TestCase):
    def test_fractions_sum_to_one(self):
        fractions = PM.residency_fractions({"OFF": 50, "P1": 30, "P2": 20})
        self.assertEqual(fractions, {"OFF": 0.5, "P1": 0.3, "P2": 0.2})
        self.assertAlmostEqual(sum(fractions.values()), 1.0, places=6)

    def test_rounding_still_sums_to_one(self):
        fractions = PM.residency_fractions({"OFF": 1, "P1": 1, "P2": 1})
        self.assertEqual(len(fractions), 3)
        self.assertAlmostEqual(sum(fractions.values()), 1.0, delta=1e-5)
        self.assertEqual(fractions["P1"], 0.333333)

    def test_negative_and_zero_ticks_are_ignored(self):
        fractions = PM.residency_fractions({"OFF": 10, "P1": 0, "P2": -5})
        self.assertEqual(fractions, {"OFF": 1.0, "P1": 0.0, "P2": 0.0})

    def test_no_total_gives_none(self):
        self.assertIsNone(PM.residency_fractions({}))
        self.assertIsNone(PM.residency_fractions(None))
        self.assertIsNone(PM.residency_fractions({"OFF": 0, "P1": 0}))


class MhzWeightingTests(unittest.TestCase):
    MAP = {"P1": 400.0, "P2": 800.0}

    def test_weighted_average_over_active_states(self):
        fractions = {"OFF": 0.5, "P1": 0.2, "P2": 0.3}
        self.assertAlmostEqual(PM.active_mhz(fractions, self.MAP), 0.2 * 400 + 0.3 * 800)

    def test_all_off_is_zero_not_none(self):
        self.assertEqual(PM.active_mhz({"OFF": 1.0, "P1": 0.0}, self.MAP), 0.0)

    def test_unknown_active_state_is_never_guessed(self):
        fractions = {"OFF": 0.5, "P1": 0.2, "P2": 0.2, "P9": 0.1}
        self.assertIsNone(PM.active_mhz(fractions, self.MAP))

    def test_zero_fraction_states_need_no_entry(self):
        fractions = {"OFF": 0.4, "P1": 0.6, "P9": 0.0}
        self.assertAlmostEqual(PM.active_mhz(fractions, self.MAP), 240.0)

    def test_no_map_or_no_fractions_gives_none(self):
        self.assertIsNone(PM.active_mhz(None, self.MAP))
        self.assertIsNone(PM.active_mhz({"P1": 1.0}, None))
        self.assertIsNone(PM.active_mhz({"P1": 1.0}, {}))


class FrequencyTableTests(unittest.TestCase):
    def test_decode_synthetic_blob(self):
        blob = struct.pack("<8I", 0, 400, 388_800_000, 637, 486_000_000, 659, 1_296_000_000, 896)
        self.assertEqual(PM.decode_voltage_states(blob), [388.8, 486.0, 1296.0])

    def test_decode_is_sorted_and_skips_zeros(self):
        blob = struct.pack("<6I", 1_296_000_000, 896, 0, 0, 486_000_000, 659)
        self.assertEqual(PM.decode_voltage_states(blob), [486.0, 1296.0])

    def test_decode_ignores_trailing_partial_pair_and_empty(self):
        blob = struct.pack("<2I", 388_800_000, 637) + b"\x01\x02\x03"
        self.assertEqual(PM.decode_voltage_states(blob), [388.8])
        self.assertEqual(PM.decode_voltage_states(b""), [])
        self.assertEqual(PM.decode_voltage_states(struct.pack("<2I", 0, 0)), [])

    def test_pstate_names_orders_numerically(self):
        names = ["OFF", "P10", "P2", "P1", "P15"]
        self.assertEqual(PM.pstate_names(names), ["P1", "P2", "P10", "P15"])

    def test_mapping_unambiguous_when_counts_match(self):
        states = ["OFF", "P1", "P2", "P3"]
        self.assertEqual(PM.map_pstate_frequencies(states, [600.0, 800.0, 1200.0]),
                         {"P1": 600.0, "P2": 800.0, "P3": 1200.0})

    def test_extra_states_map_first_n_and_unmapped_use_is_null(self):
        # M1 Max: P1..P15 vs 6 frequencies -> macmon convention P1..P6
        states = ["OFF"] + [f"P{i}" for i in range(1, 16)]
        freqs = [388.8, 486.0, 648.0, 777.6, 972.0, 1296.0]
        mapping = PM.map_pstate_frequencies(states, freqs)
        self.assertEqual(mapping, {"P1": 388.8, "P2": 486.0, "P3": 648.0,
                                   "P4": 777.6, "P5": 972.0, "P6": 1296.0})
        self.assertAlmostEqual(PM.active_mhz({"OFF": 0.5, "P6": 0.5}, mapping), 648.0)
        # any residency in an unmapped state withholds the number, never guesses
        self.assertIsNone(PM.active_mhz({"OFF": 0.5, "P6": 0.4, "P7": 0.1}, mapping))

    def test_fewer_states_than_frequencies_is_unmappable(self):
        self.assertIsNone(PM.map_pstate_frequencies(["OFF", "P1", "P2"],
                                                    [600.0, 800.0, 1200.0]))

    def test_mapping_needs_both_sides(self):
        self.assertIsNone(PM.map_pstate_frequencies(["OFF", "P1"], []))
        self.assertIsNone(PM.map_pstate_frequencies(["OFF"], [600.0]))

    def test_six_on_six_maps_ascending(self):
        states = ["OFF"] + [f"P{i}" for i in range(1, 7)]
        freqs = [388.8, 486.0, 648.0, 777.6, 972.0, 1296.0]
        mapping = PM.map_pstate_frequencies(states, freqs)
        self.assertEqual(mapping["P1"], 388.8)
        self.assertEqual(mapping["P6"], 1296.0)
        fractions = PM.residency_fractions({"OFF": 50, "P1": 25, "P6": 25})
        self.assertAlmostEqual(PM.active_mhz(fractions, mapping), 0.25 * 388.8 + 0.25 * 1296.0)


class ThreadDecoderTests(unittest.TestCase):
    @staticmethod
    def threadinfo_blob(user_ns, system_ns, cpu_usage, name):
        raw_name = name.encode("utf-8")[:64].ljust(64, b"\x00")
        return struct.pack("<QQ8i64s", user_ns, system_ns, cpu_usage,
                           0, 1, 0, 0, 31, 46, 63, raw_name)

    def test_parse_proc_threadinfo_synthetic_blob(self):
        blob = self.threadinfo_blob(1_500_000_000, 500_000_000, 42, "render")
        self.assertEqual(len(blob), PM.PROC_THREADINFO_SIZE)
        info = PM.parse_proc_threadinfo(blob)
        self.assertEqual(info, {
            "user_time": 1_500_000_000,
            "system_time": 500_000_000,
            "total_time": 2_000_000_000,
            "cpu_usage": 42,
            "name": "render",
        })

    def test_parse_proc_threadinfo_stops_name_at_nul(self):
        blob = self.threadinfo_blob(1, 2, 3, "main\u0000junk")
        info = PM.parse_proc_threadinfo(blob)
        self.assertEqual(info["name"], "main")
        self.assertEqual(PM.parse_proc_threadinfo(b"\x00" * 10), None)
        self.assertIsNone(PM.parse_proc_threadinfo(None))

    def test_thread_cpu_records_deltas_new_tids_and_pruning(self):
        previous = {101: 1_000_000_000, 102: 4_000_000_000, 999: 1}
        current = [
            (101, 1_500_000_000, "render"),
            (102, 4_000_000_000, "audio"),
            (103, 2_000_000_000, "new"),
        ]
        records, new_previous = PM.thread_cpu_records(previous, current, 1.0)
        by_tid = {row["tid"]: row for row in records}
        self.assertEqual(by_tid[101], {"name": "render", "cpu_pct": 50.0, "tid": 101})
        self.assertEqual(by_tid[102]["cpu_pct"], 0.0)
        self.assertEqual(by_tid[103], {"name": "new", "cpu_pct": 0.0, "tid": 103})
        self.assertEqual([row["tid"] for row in records], [101, 102, 103])
        self.assertEqual(new_previous, {101: 1_500_000_000, 102: 4_000_000_000,
                                        103: 2_000_000_000})
        self.assertNotIn(999, new_previous)

    def test_thread_cpu_records_clamps_and_limits_top_n(self):
        records, _ = PM.thread_cpu_records({1: 9}, [(1, 4, "backwards")], 1.0)
        self.assertEqual(records[0]["cpu_pct"], 0.0)
        records, _ = PM.thread_cpu_records({1: 0}, [(1, 5_000_000_000, "x")], 0.0)
        self.assertEqual(records[0]["cpu_pct"], 0.0)
        previous = {i: 0 for i in range(10)}
        current = [(i, i * 1_000_000_000, f"t{i}") for i in range(10)]
        records, new_previous = PM.thread_cpu_records(previous, current, 1.0,
                                                      limit=PM.THREAD_TOP_N)
        self.assertEqual(len(records), PM.THREAD_TOP_N)
        self.assertEqual([row["tid"] for row in records[:3]], [9, 8, 7])
        self.assertEqual(len(new_previous), 10)


class SmcFanDecoderTests(unittest.TestCase):
    def test_decode_smc_numeric_values(self):
        self.assertAlmostEqual(
            PM.decode_smc_numeric(struct.pack("<f", 42.5), "flt "), 42.5)
        self.assertEqual(PM.decode_smc_numeric(b"\x13\x88", "fpe2"), 1250.0)
        self.assertEqual(PM.decode_smc_numeric(b"\x02", "ui8 "), 2.0)
        self.assertEqual(PM.decode_smc_numeric(b"\x04\xd2", "ui16"), 1234.0)
        self.assertEqual(PM.decode_smc_numeric(b"\x00\x00\x04\xd2", "ui32"), 1234.0)
        self.assertIsNone(PM.decode_smc_numeric(b"\x13", "fpe2"))
        self.assertIsNone(PM.decode_smc_numeric(b"\x04", "ui16"))
        self.assertIsNone(PM.decode_smc_numeric(b"\x00\x00\x04", "ui32"))
        self.assertIsNone(PM.decode_smc_numeric(b"abc", "flt "))
        self.assertIsNone(PM.decode_smc_numeric(b"\x01\x02\x03\x04", "unknown"))

    def test_decode_fan_rpm_bounds_and_truncation(self):
        self.assertEqual(PM.decode_fan_rpm(struct.pack("<f", 5781.7), "flt "), 5781)
        self.assertEqual(PM.decode_fan_rpm(b"\x13\x88", "fpe2"), 1250)
        self.assertEqual(PM.decode_fan_rpm(struct.pack("<f", 0.0), "flt "), 0)
        self.assertIsNone(PM.decode_fan_rpm(struct.pack("<f", -1.0), "flt "))
        self.assertIsNone(PM.decode_fan_rpm(struct.pack("<f", 100001.0), "flt "))
        self.assertIsNone(PM.decode_fan_rpm(struct.pack("<f", float("nan")), "flt "))

    def test_smc_key_and_keydata_synthetic_bytes(self):
        self.assertEqual(PM.parse_smc_key("F0Ac"), 0x46304163)
        self.assertEqual(PM.parse_smc_key("FNum"), 0x464E756D)
        with self.assertRaises(ValueError):
            PM.parse_smc_key("Fan")
        with self.assertRaises(ValueError):
            PM.parse_smc_key("F\u00e4Ac")
        self.assertEqual(ctypes.sizeof(PM._SmcKeyData), 80)
        self.assertEqual(PM._SmcKeyData.key_info.offset, 28)
        self.assertEqual(PM._SmcKeyData.bytes.offset, 48)
        raw = bytearray(80)
        struct.pack_into("<I", raw, 0, PM.parse_smc_key("F0Ac"))
        struct.pack_into("<II", raw, 28, 4, 0x666C7420)
        struct.pack_into("<f", raw, 48, 5781.5)
        raw[40] = PM.SMC_RESULT_OK
        key_data = PM._SmcKeyData.from_buffer_copy(bytes(raw))
        self.assertEqual(key_data.key, 0x46304163)
        self.assertEqual(key_data.key_info.data_size, 4)
        self.assertEqual(key_data.key_info.data_type.to_bytes(4, "big"), b"flt ")
        self.assertEqual(int(key_data.result), PM.SMC_RESULT_OK)
        self.assertEqual(bytes(key_data.bytes[:4]), struct.pack("<f", 5781.5))


class CpuAndSensorTests(unittest.TestCase):
    def test_channel_selection(self):
        self.assertTrue(PM.channel_selected("GPU Stats", "GPU Performance States", "GPUPH"))
        self.assertFalse(PM.channel_selected("GPU Stats", "GPU Performance States", "BSTGPUPH"))
        self.assertTrue(PM.channel_selected("Energy Model", "", "GPU Energy"))
        self.assertTrue(PM.channel_selected("Energy Model", "", "CPU Energy"))
        self.assertFalse(PM.channel_selected("Energy Model", "", "GPU0"))
        self.assertTrue(PM.channel_selected("GPU Stats", "GPU Throttler Counters",
                                            "Throttle Counter HWPI "))
        self.assertTrue(PM.channel_selected("CPU Stats", "CPU Core Performance States", "ECPU000"))
        self.assertTrue(PM.channel_selected("CPU Stats", "CPU Core Performance States", "PCPU130"))
        self.assertFalse(PM.channel_selected("CPU Stats", "CPU Core Performance States", "PMP0"))

    def test_throttle_key_normalisation(self):
        self.assertEqual(PM.throttle_key("Throttle Counter HWPI "), "HWPI")
        self.assertEqual(PM.throttle_key("Throttle Counter Total"), "Total")
        self.assertEqual(PM.throttle_key("IVDM: Max Throttle Percent       "),
                         "IVDM: Max Throttle Percent")

    def test_cluster_of(self):
        self.assertEqual(PM.cluster_of("ECPU000"), "ECPU")
        self.assertEqual(PM.cluster_of("PCPU130"), "PCPU")
        self.assertIsNone(PM.cluster_of("GPUPH"))

    def test_core_active_fraction(self):
        self.assertAlmostEqual(PM.core_active_fraction({"IDLE": 0.6, "V0": 0.4}), 0.4)
        self.assertEqual(PM.core_active_fraction({"IDLE": 0.0, "V1": 1.0}), 1.0)
        self.assertEqual(PM.core_active_fraction({"OFF": 0.25, "V1": 0.75}), 0.75)
        self.assertIsNone(PM.core_active_fraction(None))

    def test_temp_classification(self):
        self.assertTrue(PM.is_gpu_sensor("GPU MTR Temp Sensor"))
        self.assertFalse(PM.is_gpu_sensor("PMU tdie8"))
        self.assertTrue(PM.is_soc_sensor("PMU tdie8"))
        self.assertTrue(PM.is_soc_sensor("PMU tdev3"))
        self.assertTrue(PM.is_soc_sensor("eACC CPU"))
        self.assertFalse(PM.is_soc_sensor("NAND CH0 temp"))
        self.assertFalse(PM.is_soc_sensor("gas gauge battery"))
        self.assertFalse(PM.is_soc_sensor("GPU MTR Temp Sensor"))

    def test_temp_plausible(self):
        self.assertFalse(PM.temp_plausible(9.9))
        self.assertTrue(PM.temp_plausible(10.0))
        self.assertTrue(PM.temp_plausible(85.5))
        self.assertTrue(PM.temp_plausible(150.0))
        self.assertFalse(PM.temp_plausible(150.1))
        self.assertFalse(PM.temp_plausible(float("nan")))
        self.assertFalse(PM.temp_plausible(None))
        self.assertFalse(PM.temp_plausible("warm"))

    def test_ticks_to_seconds_uses_timebase(self):
        # M1 timebase is 125/3: 24 MHz mach ticks.
        self.assertAlmostEqual(PM.ticks_to_seconds(24_000_000, 125, 3), 1.0, places=3)
        self.assertEqual(PM.ticks_to_seconds(1000, 0, 0), 0.0)
        self.assertEqual(PM.ticks_to_seconds(0, 125, 3), 0.0)

    def test_tick_rate_matches(self):
        self.assertTrue(PM.tick_rate_matches(24_000_000, 1.0))
        self.assertTrue(PM.tick_rate_matches(24_000_000 * 0.9, 1.0))
        self.assertFalse(PM.tick_rate_matches(24_000_000 * 1.5, 1.0))
        self.assertFalse(PM.tick_rate_matches(0, 1.0))
        self.assertTrue(PM.tick_rate_matches(0, 0.0))


PS_HEADER = ("USER         PID   TT   %CPU STAT PRI     STIME     UTIME COMMAND")
PS_FIXTURE = "\n".join([
    PS_HEADER,
    "player1234   861   ??    0.0 S    46T   0:46.68   4:37.70 "
    "/System/Library/CoreServices/Finder.app/Contents/MacOS/Finder",
    "             861         0.0 S    46T   0:31.56   0:16.72 ",
    "             861        90.9 R    31T   0:00.00   0:00.72 ",
    "             861         1.5 S    31T   0:00.01   0:00.07 helper thread name",
]) + "\n"


class PsThreadParserTests(unittest.TestCase):
    def test_parses_thread_rows_only(self):
        threads = PM.parse_ps_threads(PS_FIXTURE)
        self.assertEqual(len(threads), 3)
        self.assertEqual(threads[0], {"name": "", "cpu_pct": 90.9})
        self.assertEqual(threads[1], {"name": "helper thread name", "cpu_pct": 1.5})
        self.assertEqual(threads[2], {"name": "", "cpu_pct": 0.0})
        names = [row["name"] for row in threads]
        self.assertNotIn("Finder", " ".join(names))

    def test_sorted_by_cpu_descending(self):
        threads = PM.parse_ps_threads(PS_FIXTURE)
        cpus = [row["cpu_pct"] for row in threads]
        self.assertEqual(cpus, sorted(cpus, reverse=True))

    def test_five_digit_pid_does_not_break_rows(self):
        text = "\n".join([
            PS_HEADER,
            "player1234 39972   ??    0.6 S    31T   0:00.01   0:00.01 python3 -I -",
            "           39972        90.9 R    31T   0:00.00   0:00.71 ",
        ]) + "\n"
        threads = PM.parse_ps_threads(text)
        self.assertEqual(threads, [{"name": "", "cpu_pct": 90.9}])

    def test_empty_and_garbage(self):
        self.assertEqual(PM.parse_ps_threads(""), [])
        self.assertEqual(PM.parse_ps_threads("no header here\n1 2 3\n"), [])
        self.assertEqual(PM.parse_ps_threads(PS_HEADER + "\n"), [])


class PidfileTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = os.path.join(self.tmp.name, "recording.pid")

    def write(self, doc):
        with open(self.path, "w", encoding="utf-8") as fh:
            if isinstance(doc, str):
                fh.write(doc)
            else:
                json.dump(doc, fh)

    def test_missing(self):
        state = PM.pidfile_state(self.path)
        self.assertEqual(state["state"], "missing")

    def test_live_recorder(self):
        self.write({"pid": 4321, "out": "/tmp/x.jsonl", "started": "2026-01-01T00:00:00+00:00"})
        state = PM.pidfile_state(
            self.path, alive=lambda pid: pid == 4321,
            command=lambda pid: "python3 -I tools/perf_monitor.py record --interval 1.0")
        self.assertEqual(state["state"], "live")
        self.assertEqual(state["pid"], 4321)
        self.assertEqual(state["out"], "/tmp/x.jsonl")

    def test_stale_when_pid_dead(self):
        self.write({"pid": 4321, "out": "/tmp/x.jsonl"})
        state = PM.pidfile_state(self.path, alive=lambda pid: False, command=lambda pid: None)
        self.assertEqual(state["state"], "stale")
        self.assertIn("not running", state["reason"])

    def test_stale_when_pid_reused_by_another_command(self):
        self.write({"pid": 4321, "out": "/tmp/x.jsonl"})
        state = PM.pidfile_state(
            self.path, alive=lambda pid: True, command=lambda pid: "/usr/bin/someone-else")
        self.assertEqual(state["state"], "stale")
        self.assertIn("not a perf_monitor recorder", state["reason"])

    def test_unreadable_command_counts_as_live(self):
        self.write({"pid": 4321})
        state = PM.pidfile_state(self.path, alive=lambda pid: True, command=lambda pid: None)
        self.assertEqual(state["state"], "live")

    def test_invalid_json_is_stale(self):
        self.write("{not json")
        state = PM.pidfile_state(self.path, alive=lambda pid: True, command=lambda pid: None)
        self.assertEqual(state["state"], "stale")
        self.assertIn("not valid JSON", state["reason"])

    def test_missing_pid_key_is_stale(self):
        self.write({"out": "/tmp/x.jsonl"})
        self.assertEqual(PM.pidfile_state(self.path)["state"], "stale")

    def test_pid_one_is_never_live(self):
        self.write({"pid": 1})
        self.assertEqual(PM.pidfile_state(self.path)["state"], "stale")

    def test_remove_pidfile_only_when_ours(self):
        self.write({"pid": 4321})
        PM._remove_pidfile_if_ours(self.path, 9999)
        self.assertTrue(os.path.exists(self.path))
        PM._remove_pidfile_if_ours(self.path, 4321)
        self.assertFalse(os.path.exists(self.path))


class SchemaAndJsonlTests(unittest.TestCase):
    def test_build_sample_fills_every_key_with_null(self):
        sample = PM.build_sample(100.0, "2026-01-01T00:00:00.000+00:00", 1.0)
        self.assertEqual(PM.sample_schema_problems(sample), [])
        self.assertIsNone(sample["thermal_pressure"])
        for key in PM.GPU_KEYS:
            self.assertIsNone(sample["gpu"][key], msg=key)
        self.assertEqual(sample["temps_c"], {"max": None, "gpu_max": None, "soc_max": None, "n": 0})
        self.assertEqual(sample["cpu"]["clusters"]["ECPU"], {"active_frac": None})
        self.assertEqual(sample["cpu"]["clusters"]["PCPU"], {"active_frac": None})
        for key in PM.GAME_KEYS:
            self.assertIsNone(sample["game"][key], msg=key)
        self.assertEqual(sample["dt"], 1.0)

    def test_schema_problems_reports_missing(self):
        sample = make_sample(1.0, 0.5)
        self.assertEqual(PM.sample_schema_problems(sample), [])
        del sample["gpu"]["power_w"]
        del sample["game"]["threads"]
        problems = PM.sample_schema_problems(sample)
        self.assertIn("missing key: gpu.power_w", problems)
        self.assertIn("missing key: game.threads", problems)

    def test_jsonl_round_trip(self):
        samples = [
            make_sample(1000.25, 1.0, power=0.78, states=GPU_STATES_ON,
                        throttle={"Total": 2, "HWPI": 0}, thermal=1,
                        game_pid=4242, game_cpu=180.5, game_rss=8123.4),
            make_sample(1001.25, 1.0, power=0.0, states=None, active_mhz=None,
                        temps=(None, None, None, 0), util_device=None, thermal=None,
                        throttle=None, game_pid=None, game_cpu=None, game_rss=None),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "roundtrip.jsonl")
            with open(path, "w", encoding="utf-8") as fh:
                for sample in samples:
                    fh.write(PM.sample_to_line(sample) + "\n")
                fh.write("\n")
                fh.write("truncated garbage line\n")
            loaded, skipped = PM.load_samples(path)
        self.assertEqual(skipped, 1)
        self.assertEqual(loaded, samples)
        for sample in loaded:
            self.assertEqual(PM.sample_schema_problems(sample), [])
        self.assertTrue(all("\n" not in PM.sample_to_line(s) for s in samples))
        # every sample line must be JSON-serialisable with no NaN/inf
        json.dumps(samples, allow_nan=False)

    def test_failed_source_stays_null_in_sample(self):
        sample = make_sample(1.0, 1.0, power=None, states=None, temps=(None, None, None, 0),
                             util_device=None, thermal=None, throttle=None)
        self.assertIsNone(sample["gpu"]["power_w"])
        self.assertIsNone(sample["gpu"]["pstate_residency"])
        self.assertEqual(sample["temps_c"]["n"], 0)
        self.assertEqual(PM.sample_schema_problems(sample), [])

    def test_fans_schema_present_and_absent(self):
        sample = make_sample(1.0, 1.0)
        self.assertIsNone(sample["fans"])
        self.assertEqual(PM.sample_schema_problems(sample), [])
        sample = make_sample(1.0, 1.0, fans={"rpm": [1200, 1300], "max_rpm": [5000, None]})
        self.assertEqual(sample["fans"], {"rpm": [1200, 1300], "max_rpm": [5000, None]})
        self.assertEqual(PM.sample_schema_problems(sample), [])

    def test_fans_schema_reports_bad_shape(self):
        sample = make_sample(1.0, 1.0)
        del sample["fans"]
        self.assertIn("missing key: fans", PM.sample_schema_problems(sample))
        sample = make_sample(1.0, 1.0, fans={"rpm": [1200, 1300], "max_rpm": [5000]})
        self.assertIn("fans.rpm and fans.max_rpm differ in length",
                      PM.sample_schema_problems(sample))
        sample["fans"] = {"rpm": ["fast"], "max_rpm": [5000]}
        self.assertIn("fans.rpm contains a non-number", PM.sample_schema_problems(sample))
        sample["fans"] = {"rpm": [1000]}
        self.assertIn("missing key: fans.max_rpm", PM.sample_schema_problems(sample))
        sample["fans"] = "loud"
        self.assertIn("fans is not an object or null", PM.sample_schema_problems(sample))


class SummarizeTests(unittest.TestCase):
    def test_empty_input(self):
        summary = PM.summarize_window([], None, None)
        self.assertEqual(summary["samples"], 0)
        self.assertIsNone(summary["gpu_power_w"]["mean"])
        self.assertIsNone(summary["pstate_share"])
        self.assertIsNone(summary["active_mhz_mean"])
        self.assertIsNone(summary["fans"]["rpm_mean"])
        json.dumps(summary, allow_nan=False)

    def test_window_filter_inclusive_bounds(self):
        samples = [make_sample(float(t), 1.0, power=0.5) for t in range(100, 106)]
        summary = PM.summarize_window(samples, 102.0, 104.0)
        self.assertEqual(summary["samples"], 3)
        self.assertEqual(summary["start_epoch"], 102.0)
        self.assertEqual(summary["end_epoch"], 104.0)
        open_end = PM.summarize_window(samples, 104.0, None)
        self.assertEqual(open_end["samples"], 2)
        none_in = PM.summarize_window(samples, 500.0, 600.0)
        self.assertEqual(none_in["samples"], 0)

    def test_power_mean_and_max_skip_null(self):
        samples = [
            make_sample(1.0, 1.0, power=0.6),
            make_sample(2.0, 1.0, power=0.8),
            make_sample(3.0, 1.0, power=None, states=None),
            make_sample(4.0, 1.0, power=0.7),
        ]
        summary = PM.summarize_window(samples, None, None)
        self.assertEqual(summary["gpu_power_w"]["n"], 3)
        self.assertAlmostEqual(summary["gpu_power_w"]["mean"], 0.7, places=6)
        self.assertEqual(summary["gpu_power_w"]["max"], 0.8)

    def test_dt_weighting(self):
        samples = [
            make_sample(1.0, 3.0, power=0.3),
            make_sample(4.0, 1.0, power=0.7),
        ]
        summary = PM.summarize_window(samples, None, None)
        self.assertAlmostEqual(summary["gpu_power_w"]["mean"], (0.3 * 3 + 0.7 * 1) / 4.0, places=6)
        self.assertAlmostEqual(summary["duration_s"], 4.0)
        self.assertAlmostEqual(summary["dt_mean"], 2.0)

    def test_pstate_mix_is_share_of_active_time(self):
        samples = [
            make_sample(1.0, 1.0, states=GPU_STATES_ON),   # OFF 0.5, active 0.5
            make_sample(2.0, 1.0, states=GPU_STATES_HOT),  # OFF 0.0, active 1.0
        ]
        summary = PM.summarize_window(samples, None, None)
        # active time: 0.5 + 1.0 = 1.5; P1: 0.25 + 0.40 = 0.65; P2: 0.15 + 0.60 = 0.75
        self.assertAlmostEqual(summary["pstate_share"]["P1"], 0.65 / 1.5, places=5)
        self.assertAlmostEqual(summary["pstate_share"]["P2"], 0.75 / 1.5, places=5)
        self.assertEqual(summary["top_pstate"], "P2")
        self.assertAlmostEqual(summary["top_pstate_share"], 0.75 / 1.5, places=5)
        self.assertAlmostEqual(summary["gpu_active_share"], 1.5 / 2.0, places=5)
        self.assertAlmostEqual(summary["pstate_time_share"]["OFF"], 0.5 / 2.0, places=5)
        self.assertNotIn("OFF", summary["pstate_share"])
        self.assertAlmostEqual(sum(summary["pstate_share"].values()), 1.0, places=5)

    def test_all_off_gpu_has_no_active_mix(self):
        samples = [make_sample(1.0, 1.0, states={"OFF": 100})]
        summary = PM.summarize_window(samples, None, None)
        self.assertIsNone(summary["pstate_share"])
        self.assertIsNone(summary["top_pstate"])
        self.assertEqual(summary["gpu_active_share"], 0.0)

    def test_active_mhz_mean_weighted_by_active_time(self):
        samples = [
            make_sample(1.0, 1.0, states={"OFF": 50, "P1": 50}, active_mhz=400.0),
            make_sample(2.0, 1.0, states={"OFF": 0, "P1": 100}, active_mhz=800.0),
            make_sample(3.0, 1.0, states={"OFF": 100}, active_mhz=0.0),
        ]
        summary = PM.summarize_window(samples, None, None)
        # weights: 0.5 and 1.0; the all-OFF sample carries no active weight
        self.assertAlmostEqual(summary["active_mhz_mean"], (400 * 0.5 + 800 * 1.0) / 1.5, places=1)

    def test_active_mhz_null_when_no_sample_carries_it(self):
        samples = [make_sample(1.0, 1.0, states=GPU_STATES_ON, active_mhz=None)]
        summary = PM.summarize_window(samples, None, None)
        self.assertIsNone(summary["active_mhz_mean"])

    def test_temps_thermal_throttle_game_clusters(self):
        samples = [
            make_sample(1.0, 1.0, temps=(50.0, None, 50.0, 63), thermal=0,
                        throttle={"Total": 1, "HWPI": 0}, game_pid=100, game_cpu=10.0,
                        game_rss=1000.0, ecpu=0.2, pcpu=0.1),
            make_sample(2.0, 1.0, temps=(55.5, 40.0, 55.5, 63), thermal=2,
                        throttle={"Total": 2, "HWPI": 1}, game_pid=None, game_cpu=None,
                        game_rss=None, ecpu=0.4, pcpu=0.1),
            make_sample(3.0, 1.0, temps=(None, None, None, 0), thermal=2,
                        throttle=None, game_pid=100, game_cpu=30.0,
                        game_rss=1200.0, ecpu=None, pcpu=0.3),
        ]
        summary = PM.summarize_window(samples, None, None)
        self.assertEqual(summary["temps_c"], {"max": 55.5, "gpu_max": 40.0, "soc_max": 55.5})
        self.assertEqual(summary["thermal_pressure_max"], 2)
        self.assertEqual(summary["thermal_pressure_counts"], {"0": 1, "2": 2})
        self.assertEqual(summary["throttle_deltas"], {"Total": 3, "HWPI": 1})
        self.assertEqual(summary["game_cpu_pct"]["n"], 2)
        self.assertAlmostEqual(summary["game_cpu_pct"]["mean"], 20.0)
        self.assertEqual(summary["game_cpu_pct"]["max"], 30.0)
        self.assertEqual(summary["game_rss_mb_max"], 1200.0)
        self.assertAlmostEqual(summary["game_present_share"], 2.0 / 3.0, places=5)
        self.assertAlmostEqual(summary["cpu_cluster_active_frac"]["ECPU"], 0.3, places=5)
        # ECPU: (0.2 + 0.4) / 2 (third sample is null); PCPU: (0.1 + 0.1 + 0.3) / 3
        self.assertAlmostEqual(summary["cpu_cluster_active_frac"]["PCPU"], 0.5 / 3.0, places=5)

    def test_fans_mean_max_and_percent_of_max(self):
        samples = [
            make_sample(1.0, 1.0, fans={"rpm": [1000, 2000], "max_rpm": [5000, 4000]}),
            make_sample(2.0, 3.0, fans={"rpm": [2000], "max_rpm": [5000]}),
            make_sample(3.0, 1.0, fans=None),
        ]
        summary = PM.summarize_window(samples, None, None)
        fans = summary["fans"]
        # readings: 1000@1s (20%), 2000@1s (50%), 2000@3s (40%)
        self.assertEqual(fans["n"], 3)
        self.assertAlmostEqual(fans["rpm_mean"], (1000 + 2000 + 2000 * 3) / 5.0, places=4)
        self.assertEqual(fans["rpm_max"], 2000.0)
        self.assertAlmostEqual(fans["pct_of_max_mean"],
                               (20 * 1 + 50 * 1 + 40 * 3) / 5.0, places=4)
        self.assertEqual(fans["pct_of_max_max"], 50.0)
        json.dumps(summary, allow_nan=False)

    def test_output_is_json_serialisable(self):
        samples = [make_sample(1.0, 1.0, states=GPU_STATES_ON, throttle={"Total": 0})]
        summary = PM.summarize_window(samples, None, None)
        text = json.dumps(summary, allow_nan=False)
        self.assertEqual(json.loads(text), summary)


class IsoAndAtomicWriteTests(unittest.TestCase):
    def test_iso_round_trip(self):
        iso = PM._local_now_iso()
        epoch = PM._parse_iso_epoch(iso)
        self.assertAlmostEqual(epoch, time.time(), delta=5.0)
        self.assertAlmostEqual(PM._parse_iso_epoch("1970-01-01T00:00:00+00:00"), 0.0)
        self.assertAlmostEqual(PM._parse_iso_epoch("1970-01-01T00:00:00Z"), 0.0)

    def test_bad_iso_raises(self):
        with self.assertRaises(PM.PerfError):
            PM._parse_iso_epoch("yesterday")

    def test_write_atomic_replaces_and_leaves_no_temp(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "sub", "file.json")
            PM.write_atomic(path, b'{"a": 1}', mode=0o644)
            self.assertEqual(open(path, "rb").read(), b'{"a": 1}')
            PM.write_atomic(path, b'{"a": 2}')
            self.assertEqual(open(path, "rb").read(), b'{"a": 2}')
            leftovers = [n for n in os.listdir(os.path.dirname(path)) if n.startswith(".")]
            self.assertEqual(leftovers, [])

    def test_source_status_announces_once(self):
        import contextlib
        import io as _io
        status = PM.SourceStatus()
        err = _io.StringIO()
        with contextlib.redirect_stderr(err):
            status.fail("temps", "first reason")
            status.fail("temps", "second reason")
        self.assertEqual(err.getvalue().count("temps unavailable"), 1)
        self.assertIn("first reason", err.getvalue())
        self.assertEqual(status.reason("temps"), "second reason")
        status.ok("temps")
        self.assertTrue(status.is_ok("temps"))


# --------------------------------------------------------------------------- #
# integration: the real CLI on this Mac
# --------------------------------------------------------------------------- #

def run_cli(*args, timeout=60):
    return subprocess.run(
        [sys.executable, "-I", MONITOR, *args],
        capture_output=True, text=True, timeout=timeout)


@unittest.skipUnless(IS_APPLE_SILICON_MAC, "integration tests need macOS arm64")
class IntegrationTests(unittest.TestCase):
    def test_probe_reports_core_sources_and_one_sample(self):
        result = run_cli("probe", timeout=30)
        self.assertEqual(result.returncode, 0, msg=result.stderr + result.stdout)
        self.assertIn("thermal_pressure", result.stdout)
        self.assertIn("gpu_pstates", result.stdout)
        self.assertIn("gpu_energy", result.stdout)
        self.assertIn("cpu_energy", result.stdout)
        self.assertIn("sample:", result.stdout)
        sample = json.loads(result.stdout.split("sample:", 1)[1])
        self.assertEqual(PM.sample_schema_problems(sample), [])
        self.assertIsInstance(sample["thermal_pressure"], int)
        self.assertIsNotNone(sample["gpu"]["pstate_residency"])
        self.assertAlmostEqual(sum(sample["gpu"]["pstate_residency"].values()), 1.0, delta=0.01)
        self.assertIsInstance(sample["gpu"]["power_w"], float)
        self.assertGreaterEqual(sample["gpu"]["power_w"], 0.0)
        self.assertIsInstance(sample["gpu"]["throttle"], dict)
        self.assertGreater(sample["temps_c"]["n"], 0)
        self.assertIsInstance(sample["cpu"]["clusters"]["ECPU"]["active_frac"], float)
        self.assertIsInstance(sample["cpu"]["clusters"]["PCPU"]["active_frac"], float)
        self.assertIn("fans", result.stdout)
        self.assertIsNotNone(sample["fans"])
        self.assertGreaterEqual(len(sample["fans"]["rpm"]), 1)
        self.assertEqual(len(sample["fans"]["rpm"]), len(sample["fans"]["max_rpm"]))
        for value in sample["fans"]["rpm"]:
            self.assertIsInstance(value, int)
            self.assertGreaterEqual(value, 0)

    def test_record_three_seconds_at_half_second_interval(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = os.path.join(tmp, "rec.jsonl")
            pidfile = os.path.join(tmp, "recording.pid")
            result = run_cli("record", "--interval", "0.5", "--duration", "3",
                             "--out", out, "--pidfile", pidfile, timeout=60)
            self.assertEqual(result.returncode, 0, msg=result.stderr + result.stdout)
            self.assertFalse(os.path.exists(pidfile), "pidfile must be removed on exit")
            samples, skipped = PM.load_samples(out)
            self.assertEqual(skipped, 0)
            self.assertGreaterEqual(len(samples), 5)
            dts = [sample["dt"] for sample in samples]
            for dt in dts:
                self.assertAlmostEqual(dt, 0.5, delta=0.2)
                self.assertGreater(dt, 0.0)
            gpu_samples = 0
            for sample in samples:
                self.assertEqual(PM.sample_schema_problems(sample), [])
                self.assertIsInstance(sample["gpu"]["power_w"], float)
                self.assertGreaterEqual(sample["gpu"]["power_w"], 0.0)
                residency = sample["gpu"]["pstate_residency"]
                if residency is not None:
                    gpu_samples += 1
                    self.assertAlmostEqual(sum(residency.values()), 1.0, delta=0.01)
                self.assertIsInstance(sample["thermal_pressure"], int)
                self.assertIsInstance(sample["temps_c"]["n"], int)
                # timestamps agree with the local ISO string
                self.assertAlmostEqual(PM._parse_iso_epoch(sample["iso"]), sample["t"], delta=0.01)
            self.assertGreaterEqual(gpu_samples, len(samples) - 1)
            # strictly increasing timestamps
            times = [sample["t"] for sample in samples]
            self.assertEqual(times, sorted(times))
            self.assertEqual(len(set(times)), len(times))

            # summarize CLI over the same file, and its --json output
            summary = run_cli("summarize", out, "--json", timeout=30)
            self.assertEqual(summary.returncode, 0, msg=summary.stderr)
            doc = json.loads(summary.stdout)
            self.assertEqual(doc["samples"], len(samples))
            self.assertEqual(doc["gpu_power_w"]["n"], len(samples))
            self.assertIsInstance(doc["gpu_power_w"]["mean"], float)
            self.assertIsNotNone(doc["pstate_share"])
            self.assertAlmostEqual(sum(doc["pstate_share"].values()), 1.0, places=4)
            self.assertIn("fans", doc)
            self.assertIn("rpm_mean", doc["fans"])
            # window that excludes everything -> exit 1
            empty = run_cli("summarize", out, "--from", "2000-01-01T00:00:00",
                            "--to", "2000-01-02T00:00:00", timeout=30)
            self.assertEqual(empty.returncode, 1)
            # human readable output
            human = run_cli("summarize", out, timeout=30)
            self.assertEqual(human.returncode, 0, msg=human.stderr)
            self.assertIn("GPU power W:", human.stdout)
            self.assertIn("GPU P-state mix", human.stdout)

    def test_live_recorder_status_refusal_and_stop(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = os.path.join(tmp, "live.jsonl")
            pidfile = os.path.join(tmp, "recording.pid")
            other = os.path.join(tmp, "other.jsonl")
            proc = subprocess.Popen(
                [sys.executable, "-I", MONITOR, "record", "--interval", "0.5",
                 "--out", out, "--pidfile", pidfile],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            try:
                deadline = time.monotonic() + 10.0
                while time.monotonic() < deadline and not os.path.exists(pidfile):
                    if proc.poll() is not None:
                        break
                    time.sleep(0.1)
                self.assertTrue(os.path.exists(pidfile), "recorder did not write its pidfile")
                with open(pidfile, "r", encoding="utf-8") as fh:
                    doc = json.load(fh)
                self.assertEqual(doc["pid"], proc.pid)
                self.assertEqual(doc["out"], out)
                self.assertTrue(doc["started"])

                time.sleep(1.2)  # let one or two samples land
                status = run_cli("status", "--pidfile", pidfile, timeout=30)
                self.assertEqual(status.returncode, 0, msg=status.stderr)
                self.assertIn("running", status.stdout)
                self.assertIn(str(proc.pid), status.stdout)
                self.assertIn(out, status.stdout)
                self.assertNotIn("samples: 0", status.stdout)

                second = run_cli("record", "--duration", "1", "--out", other,
                                 "--pidfile", pidfile, timeout=30)
                self.assertEqual(second.returncode, 2, msg=second.stderr + second.stdout)
                self.assertIn("refused", second.stderr)
                self.assertFalse(os.path.exists(other))

                stop = run_cli("stop", "--pidfile", pidfile, timeout=30)
                self.assertEqual(stop.returncode, 0, msg=stop.stderr + stop.stdout)
                self.assertIn("stopped", stop.stdout)
                self.assertEqual(proc.wait(timeout=10), 0)
                self.assertFalse(os.path.exists(pidfile))
                samples, skipped = PM.load_samples(out)
                self.assertEqual(skipped, 0)
                self.assertGreaterEqual(len(samples), 2)

                after = run_cli("status", "--pidfile", pidfile, timeout=30)
                self.assertEqual(after.returncode, 1)
                self.assertIn("not running", after.stdout)
            finally:
                if proc.poll() is None:
                    proc.terminate()
                    try:
                        proc.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                for stream in (proc.stdout, proc.stderr):
                    if stream:
                        stream.close()

    def test_stale_pidfile_is_removed_and_record_proceeds(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = os.path.join(tmp, "rec.jsonl")
            pidfile = os.path.join(tmp, "recording.pid")
            with open(pidfile, "w", encoding="utf-8") as fh:
                # 999999 is beyond kern.maxproc, so this pid can never be alive
                json.dump({"pid": 999999, "out": "/tmp/gone.jsonl",
                           "started": "2000-01-01T00:00:00+00:00"}, fh)
            result = run_cli("record", "--interval", "0.5", "--duration", "1",
                             "--out", out, "--pidfile", pidfile, timeout=30)
            self.assertEqual(result.returncode, 0, msg=result.stderr + result.stdout)
            self.assertIn("stale pidfile", result.stderr)
            self.assertFalse(os.path.exists(pidfile))
            samples, skipped = PM.load_samples(out)
            self.assertEqual(skipped, 0)
            self.assertGreaterEqual(len(samples), 1)

    def test_stop_without_pidfile_is_an_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            pidfile = os.path.join(tmp, "missing.pid")
            stop = run_cli("stop", "--pidfile", pidfile, timeout=30)
            self.assertEqual(stop.returncode, 1)
            status = run_cli("status", "--pidfile", pidfile, timeout=30)
            self.assertEqual(status.returncode, 1)
            self.assertIn("not running", status.stdout)

    def test_summarize_missing_file_is_an_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = run_cli("summarize", os.path.join(tmp, "nope.jsonl"), timeout=30)
            self.assertEqual(result.returncode, 1)
            self.assertIn("not found", result.stderr)

    def test_find_game_pid_absent_for_bogus_name(self):
        bindings = PM.Bindings()
        self.assertIsNone(PM.find_game_pid("mw-definitely-not-running", bindings))
        self.assertEqual(bindings.timebase()[0] > 0, True)
        pid = os.getpid()
        thread_ids = PM._list_thread_ids(pid, bindings)
        self.assertGreaterEqual(len(thread_ids), 1)
        info = PM._read_proc_threadinfo(pid, thread_ids[0], bindings)
        self.assertEqual(set(info), {"user_time", "system_time", "total_time",
                                     "cpu_usage", "name"})
        self.assertGreaterEqual(info["total_time"], 0)
        sampler = PM.Sampler()
        sampler.bindings = bindings
        records, reason = sampler._libproc_game_threads(pid, 1.0)
        self.assertIsNone(reason)
        self.assertGreaterEqual(len(records), 1)
        self.assertEqual(set(records[0]), {"name", "cpu_pct", "tid"})


class PluginObserverCompatTests(unittest.TestCase):
    def test_both_live_schemas_accepted(self):
        self.assertTrue(PM.live_schema_supported("macwall.observer.live.v1"))
        self.assertTrue(PM.live_schema_supported("macwall.perf.live.v1"))
        self.assertFalse(PM.live_schema_supported("macwall.other.v1"))

    def test_plugin_files_new_first_old_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            game = Path(tmp) / "game"
            old = game / "red4ext/plugins/macwall_perf"
            new = game / "red4ext/plugins/macwall_observer"
            self.assertEqual(PM.plugin_dir(game), new)
            old.mkdir(parents=True)
            (old / "live.json").write_text("{}", encoding="utf-8")
            self.assertEqual(PM.plugin_dir(game), old)
            self.assertEqual(PM.plugin_file(game, "live.json"), old / "live.json")
            new.mkdir(parents=True)
            self.assertEqual(PM.plugin_dir(game), new)
            self.assertEqual(PM.plugin_file(game, "live.json"), old / "live.json")
            (new / "live.json").write_text("{}", encoding="utf-8")
            self.assertEqual(PM.plugin_file(game, "live.json"), new / "live.json")
            self.assertIsNone(PM.plugin_file(game, "profiles/missing.json"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
