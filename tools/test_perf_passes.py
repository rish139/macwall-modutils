#!/usr/bin/env python3
"""Tests for tools/perf_passes.py (stdlib unittest, runnable with python3 -I).

    python3 -I tools/test_perf_passes.py

Everything runs against synthetic profiles written into temp dirs; no profile from a
running game is needed. The synthetic frames use a 1920x1080 output with a mix of
render (full-res colour + depth, a 1024x1024 shadow depth map, one 4x MSAA pass),
compute and unknown-format attachments so the fingerprint grouping, share math,
census and byte estimates can be checked against hand-computed numbers.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import perf_passes as PP  # noqa: E402

PERF_PASSES = os.path.join(HERE, "perf_passes.py")
GAME_UUID = "C2BDBD51-5F20-3C93-BBC2-8A0A3C7D36D6"
OUT_W, OUT_H = 1920, 1080


def att(slot, fmt, w, h, sc=1, load="dont_care", store="store", fmt_id=None):
    attachment = {
        "slot": slot,
        "pixel_format": fmt,
        "width": w,
        "height": h,
        "sample_count": sc,
        "load_action": load,
        "store_action": store,
        "texture_hash": "0000000000000000",
    }
    if fmt_id is not None:
        attachment["pixel_format_id"] = fmt_id
    return attachment


def enc(kind, index, pipelines=(), draws=0, dispatches=0, gpu_ms=None, attachments=(), label="", cb_index=0):
    return {
        "index": index,
        "cb_index": cb_index,
        "cb_label": "",
        "type": kind,
        "label": label,
        "pipelines": list(pipelines),
        "pipeline_sets": len(pipelines),
        "draws": draws,
        "dispatches": dispatches,
        "attachments": list(attachments),
        "gpu_start_ms": 0.0 if gpu_ms is not None else None,
        "gpu_end_ms": gpu_ms if gpu_ms is not None else None,
        "gpu_ms": gpu_ms,
    }


def gbuffer(gpu_ms):
    return enc(
        "render", 0, pipelines=["1000", "1001"], draws=50, gpu_ms=gpu_ms, label="GBuffer",
        attachments=[
            att("color0", "BGRA8Unorm", OUT_W, OUT_H, load="clear", store="store", fmt_id=80),
            att("color1", "RGBA16Float", OUT_W, OUT_H, load="dont_care", store="store", fmt_id=115),
            att("depth", "Depth32Float", OUT_W, OUT_H, load="clear", store="store", fmt_id=252),
        ],
    )


def post(gpu_ms):
    return enc(
        "render", 1, pipelines=["2000"], draws=1, gpu_ms=gpu_ms, label="Post",
        attachments=[att("color0", "RGB10A2Unorm", OUT_W, OUT_H, load="load", store="store", fmt_id=90)],
    )


def ssao(gpu_ms):
    return enc("compute", 2, pipelines=["3000"], dispatches=2, gpu_ms=gpu_ms, label="SSAO")


def shadow(gpu_ms):
    return enc(
        "render", 3, pipelines=["5000"], draws=10, gpu_ms=gpu_ms, label="Shadow",
        attachments=[att("depth", "Depth32Float", 1024, 1024, load="clear", store="store", fmt_id=252)],
    )


def msaa(gpu_ms):
    return enc(
        "render", 4, pipelines=["4000"], draws=5, gpu_ms=gpu_ms, label="MSAA",
        attachments=[att("color0", "RGBA8Unorm", OUT_W, OUT_H, sc=4, load="dont_care",
                         store="store_and_multisample_resolve", fmt_id=70)],
    )


def three_frame_profile(counter_mode="stage-boundary"):
    frames = [
        {"index": 0, "present_interval_ms": 16.0, "gpu_busy_ms": 12.0,
         "encoders": [gbuffer(4.0), post(1.0), ssao(2.0), shadow(0.8), msaa(0.5)]},
        {"index": 1, "present_interval_ms": 17.0, "gpu_busy_ms": 14.0,
         "encoders": [gbuffer(6.0), post(1.0), ssao(2.0), shadow(0.8)]},
        {"index": 2, "present_interval_ms": 18.0, "gpu_busy_ms": 13.0,
         "encoders": [gbuffer(5.0), post(2.0), ssao(4.0), shadow(0.8)]},
    ]
    return {
        "schema": PP.PROFILE_SCHEMA,
        "game_uuid": GAME_UUID,
        "counter_mode": counter_mode,
        "calibration": {"cpu_start": 1, "gpu_start": 2, "timebase_numer": 1, "timebase_denom": 1},
        "notes": ["synthetic"],
        "frames": frames,
    }


def cb_only_profile():
    profile = three_frame_profile(counter_mode="cb-only")
    for frame in profile["frames"]:
        for encoder in frame["encoders"]:
            encoder["gpu_start_ms"] = None
            encoder["gpu_end_ms"] = None
            encoder["gpu_ms"] = None
    return profile


class FingerprintTests(unittest.TestCase):
    def test_groups_by_type_attachments_and_first_pipeline(self):
        a = gbuffer(4.0)
        b = gbuffer(6.0)
        b["pipelines"] = ["1000", "9999"]  # same first pipeline, different second
        self.assertEqual(PP.encoder_fingerprint(a), PP.encoder_fingerprint(b))

        c = gbuffer(4.0)
        c["pipelines"] = ["7777", "1001"]  # different first pipeline
        self.assertNotEqual(PP.encoder_fingerprint(a), PP.encoder_fingerprint(c))

        d = gbuffer(4.0)
        d["attachments"] = d["attachments"][:2]  # no depth attachment
        self.assertNotEqual(PP.encoder_fingerprint(a), PP.encoder_fingerprint(d))

        compute = ssao(2.0)
        self.assertNotEqual(PP.encoder_fingerprint(a), PP.encoder_fingerprint(compute))

    def test_label_is_human_readable(self):
        label = PP.fingerprint_label(PP.encoder_fingerprint(gbuffer(4.0)))
        self.assertIn("render", label)
        self.assertIn("color0:BGRA8Unorm 1920x1080x1", label)
        self.assertIn("pso:1000", label)
        compute_label = PP.fingerprint_label(PP.encoder_fingerprint(ssao(2.0)))
        self.assertEqual(compute_label, "compute | pso:3000")

    def test_no_pipelines_yields_dash(self):
        encoder = enc("blit", 0, gpu_ms=0.1)
        self.assertEqual(PP.fingerprint_label(PP.encoder_fingerprint(encoder)), "blit | pso:-")


class SummarizeTests(unittest.TestCase):
    def setUp(self):
        self.profile = three_frame_profile()
        self.summary = PP.summarize(self.profile, top=25)

    def group(self, pipeline):
        for row in self.summary["groups"]:
            if row["first_pipeline"] == pipeline:
                return row
        self.fail(f"group with first pipeline {pipeline!r} not found")

    def test_frames_and_totals(self):
        summary = self.summary
        self.assertEqual(summary["schema"], PP.SUMMARY_SCHEMA)
        self.assertEqual(summary["frames"], 3)
        self.assertEqual(summary["counter_mode"], "stage-boundary")
        self.assertTrue(summary["timing"]["encoder_timings"])
        self.assertEqual(summary["timing"]["encoders"], 13)
        totals = summary["totals"]
        self.assertAlmostEqual(totals["mean_present_interval_ms"], 17.0, places=3)
        self.assertAlmostEqual(totals["observed_fps"], 58.82, delta=0.02)
        self.assertAlmostEqual(totals["mean_gpu_busy_ms"], 13.0, places=3)
        # (8.3 + 9.8 + 11.8) / 3
        self.assertAlmostEqual(totals["mean_encoder_ms_sum"], 9.967, places=3)
        self.assertAlmostEqual(totals["mean_encoders_per_frame"], 4.33, places=2)
        self.assertAlmostEqual(totals["mean_draws_per_frame"], 62.67, places=2)
        self.assertAlmostEqual(totals["mean_dispatches_per_frame"], 2.0, places=2)
        self.assertEqual([f["index"] for f in summary["per_frame"]], [0, 1, 2])
        self.assertAlmostEqual(summary["per_frame"][0]["encoder_ms_sum"], 8.3, places=3)

    def test_group_ordering_and_metrics(self):
        rows = self.summary["groups"]
        self.assertEqual(self.summary["group_count"], 5)
        self.assertEqual([r["first_pipeline"] for r in rows], ["1000", "3000", "2000", "5000", "4000"])

        gbuffer_row = self.group("1000")
        self.assertEqual(gbuffer_row["type"], "render")
        self.assertEqual(gbuffer_row["instances"], 3)
        self.assertAlmostEqual(gbuffer_row["instances_per_frame"], 1.0, places=3)
        self.assertAlmostEqual(gbuffer_row["mean_gpu_ms_per_frame"], 5.0, places=3)
        self.assertAlmostEqual(gbuffer_row["share_of_frame"], 5.0 / 13.0, places=4)
        self.assertAlmostEqual(gbuffer_row["mean_draws_per_frame"], 50.0, places=2)
        self.assertAlmostEqual(gbuffer_row["mean_dispatches_per_frame"], 0.0, places=2)
        self.assertEqual([a["slot"] for a in gbuffer_row["attachments"]], ["color0", "color1", "depth"])

        ssao_row = self.group("3000")
        self.assertEqual(ssao_row["type"], "compute")
        self.assertAlmostEqual(ssao_row["mean_gpu_ms_per_frame"], 2.667, places=3)
        self.assertAlmostEqual(ssao_row["share_of_frame"], (8.0 / 3.0) / 13.0, places=4)
        self.assertAlmostEqual(ssao_row["mean_dispatches_per_frame"], 2.0, places=2)

        post_row = self.group("2000")
        self.assertAlmostEqual(post_row["mean_gpu_ms_per_frame"], 1.333, places=3)
        self.assertAlmostEqual(post_row["share_of_frame"], (4.0 / 3.0) / 13.0, places=4)

        shadow_row = self.group("5000")
        self.assertAlmostEqual(shadow_row["mean_gpu_ms_per_frame"], 0.8, places=3)
        self.assertAlmostEqual(shadow_row["mean_draws_per_frame"], 10.0, places=2)

        msaa_row = self.group("4000")
        self.assertEqual(msaa_row["instances"], 1)
        self.assertAlmostEqual(msaa_row["instances_per_frame"], 0.333, places=3)
        self.assertAlmostEqual(msaa_row["mean_gpu_ms_per_frame"], 0.167, places=3)
        self.assertAlmostEqual(msaa_row["share_of_frame"], (0.5 / 3.0) / 13.0, places=4)
        self.assertAlmostEqual(msaa_row["mean_draws_per_frame"], 1.67, places=2)

    def test_top_limits_groups_but_keeps_count(self):
        summary = PP.summarize(self.profile, top=1)
        self.assertEqual(len(summary["groups"]), 1)
        self.assertEqual(summary["group_count"], 5)
        self.assertEqual(summary["groups"][0]["first_pipeline"], "1000")
        self.assertEqual(summary["top"], 1)

        all_summary = PP.summarize(self.profile, top=0)
        self.assertEqual(len(all_summary["groups"]), 5)
        self.assertIsNone(all_summary["top"])

    def test_census_counts_actions_msaa_and_full_res_stores(self):
        census = self.summary["census"]
        self.assertEqual(census["attachments_seen"], 16)
        self.assertAlmostEqual(census["attachments_per_frame"], 5.33, places=2)
        self.assertEqual(census["load_actions"], {"clear": 9, "load": 3, "dont_care": 4})
        self.assertEqual(census["store_actions"], {"store": 15, "store_and_multisample_resolve": 1})
        self.assertAlmostEqual(census["load_actions_per_frame"]["load"], 1.0, places=2)
        self.assertAlmostEqual(census["load_actions_per_frame"]["clear"], 3.0, places=2)
        self.assertAlmostEqual(census["store_actions_per_frame"]["store"], 5.0, places=2)

        self.assertEqual(census["msaa_attachments"], 1)
        self.assertEqual(census["msaa_stored"], 1)
        self.assertAlmostEqual(census["msaa_attachments_per_frame"], 0.33, places=2)
        self.assertAlmostEqual(census["msaa_stored_per_frame"], 0.33, places=2)

        # 5 in frame 0 (GBuffer colour0/colour1/depth, Post colour0, MSAA colour0), 4 in frames 1 and 2.
        self.assertEqual(census["full_res_stores"], 13)
        self.assertAlmostEqual(census["full_res_stores_per_frame"], 4.33, places=2)
        self.assertEqual(census["full_res_stores_by_slot"], {"color": 10, "depth": 3})
        self.assertEqual(census["unknown_format_attachments"], 0)

    def test_census_bytes_and_bandwidth(self):
        traffic = self.summary["census"]["bytes"]
        load_bytes_frame = OUT_W * OUT_H * 4
        store_bytes_frame = (
            OUT_W * OUT_H * 4          # GBuffer colour0 (BGRA8)
            + OUT_W * OUT_H * 8        # GBuffer colour1 (RGBA16Float)
            + OUT_W * OUT_H * 4        # GBuffer depth (Depth32Float)
            + OUT_W * OUT_H * 4        # Post colour0 (RGB10A2)
            + 1024 * 1024 * 4          # Shadow depth
        )
        msaa_store_bytes = OUT_W * OUT_H * 4 * 4 + OUT_W * OUT_H * 4  # samples + resolve
        mean_load = load_bytes_frame / (1024.0 * 1024.0)
        mean_store = (store_bytes_frame * 3 + msaa_store_bytes) / 3.0 / (1024.0 * 1024.0)
        total = mean_load + mean_store
        fps = 1000.0 / 17.0
        self.assertAlmostEqual(traffic["load_mb_per_frame"], mean_load, places=2)
        self.assertAlmostEqual(traffic["store_mb_per_frame"], mean_store, places=2)
        self.assertAlmostEqual(traffic["total_mb_per_frame"], total, places=2)
        self.assertAlmostEqual(traffic["observed_fps"], fps, places=2)
        self.assertAlmostEqual(traffic["bandwidth_gb_per_s"], total * fps / 1024.0, places=2)

    def test_census_by_size_rows(self):
        rows = self.summary["census"]["by_size"]
        self.assertEqual(len(rows), 6)
        # Sorted by bytes * count: RGBA16Float 1920x1080 (8 bpp) x 3 frames is the biggest.
        self.assertEqual(rows[0]["pixel_format"], "RGBA16Float")
        self.assertEqual(rows[0]["count"], 3)
        self.assertEqual(rows[0]["bytes"], OUT_W * OUT_H * 8)
        self.assertAlmostEqual(rows[0]["per_frame"], 1.0, places=2)
        msaa_rows = [r for r in rows if r["sample_count"] == 4]
        self.assertEqual(len(msaa_rows), 1)
        self.assertEqual(msaa_rows[0]["store_action"], "store_and_multisample_resolve")
        self.assertEqual(msaa_rows[0]["bytes"], OUT_W * OUT_H * 4 * 4)
        shadow_rows = [r for r in rows if r["width"] == 1024]
        self.assertEqual(len(shadow_rows), 1)
        self.assertEqual(shadow_rows[0]["slot"], "depth")

    def test_cb_only_profile_has_no_encoder_timings(self):
        summary = PP.summarize(cb_only_profile(), top=25)
        self.assertEqual(summary["counter_mode"], "cb-only")
        self.assertFalse(summary["timing"]["encoder_timings"])
        self.assertEqual(summary["timing"]["timed_encoders"], 0)
        self.assertEqual(summary["group_count"], 5)
        for row in summary["groups"]:
            self.assertIsNone(row["mean_gpu_ms_per_frame"])
            self.assertIsNone(row["share_of_frame"])
        # Still ranked by draws/dispatches: GBuffer (50 draws/frame) first.
        self.assertEqual(summary["groups"][0]["first_pipeline"], "1000")
        self.assertAlmostEqual(summary["totals"]["mean_gpu_busy_ms"], 13.0, places=3)
        self.assertEqual(summary["census"]["full_res_stores"], 13)
        text = PP.format_summary(summary, "synthetic.json")
        self.assertIn("cb-only", text)
        self.assertIn("GPU busy and the attachment census still apply", text)

    def test_zero_frames_profile(self):
        profile = three_frame_profile()
        profile["frames"] = []
        summary = PP.summarize(profile)
        self.assertEqual(summary["frames"], 0)
        self.assertIsNone(summary["totals"]["mean_gpu_busy_ms"])
        self.assertIsNone(summary["totals"]["observed_fps"])
        self.assertEqual(summary["groups"], [])
        self.assertEqual(summary["census"]["attachments_seen"], 0)
        text = PP.format_summary(summary, "empty.json")
        self.assertIn("frames: 0", text)

    def test_unknown_format_is_not_counted_in_bytes(self):
        profile = three_frame_profile()
        frames = profile["frames"]
        for frame in frames:
            frame["encoders"][1]["attachments"] = [
                att("color0", "MadeUpFormat", OUT_W, OUT_H, load="load", store="store")
            ]
        summary = PP.summarize(profile)
        census = summary["census"]
        self.assertEqual(census["unknown_format_attachments"], 3)
        # Only the unknown-format Post attachment is gone from the byte estimate.
        self.assertAlmostEqual(census["bytes"]["load_mb_per_frame"], 0.0, places=2)
        rows = [r for r in census["by_size"] if r["pixel_format"] == "MadeUpFormat"]
        self.assertEqual(len(rows), 1)
        self.assertIsNone(rows[0]["bytes"])

    def test_pixel_format_id_fallback_for_bpp(self):
        attachment = {"pixel_format": "not-a-name", "pixel_format_id": 80, "width": 16, "height": 16,
                      "sample_count": 1}
        self.assertEqual(PP.bytes_per_pixel(attachment), 4)
        attachment = {"pixel_format": "BGRA8Unorm", "width": 16, "height": 16, "sample_count": 1}
        self.assertEqual(PP.bytes_per_pixel(attachment), 4)
        attachment = {"pixel_format": "nope", "pixel_format_id": 9999}
        self.assertIsNone(PP.bytes_per_pixel(attachment))


class AttributionTests(unittest.TestCase):
    def _enc(self, start, end):
        return {"type": "render", "gpu_start_ms": start, "gpu_end_ms": end, "gpu_ms": end - start}

    def test_overlap_splits_time_and_sums_to_union(self):
        # A: 0-10, B: 5-15 -> 0-5 A only, 5-10 shared, 10-15 B only
        attributed = PP.attribute_overlap([self._enc(0.0, 10.0), self._enc(5.0, 15.0)])
        self.assertAlmostEqual(attributed[0], 7.5)
        self.assertAlmostEqual(attributed[1], 7.5)
        self.assertAlmostEqual(sum(attributed.values()), 15.0)

    def test_long_waiting_span_gets_little_time(self):
        # a tiny pass spanning the whole frame while 4 others run gets a fifth of it
        encs = [self._enc(0.0, 10.0)] + [self._enc(i * 2.5, (i + 1) * 2.5) for i in range(4)]
        attributed = PP.attribute_overlap(encs)
        self.assertAlmostEqual(attributed[0], 5.0)
        self.assertAlmostEqual(sum(attributed.values()), 10.0)

    def test_render_stage_intervals_exclude_the_binning_gap(self):
        # render pass spans 0-10 but works 0-1 (vertex) and 8-10 (fragment); a compute
        # pass runs 1-8 alone in the gap and is credited all of it
        render = {"type": "render", "gpu_start_ms": 0.0, "gpu_end_ms": 10.0, "gpu_ms": 10.0,
                  "vertex_start_ms": 0.0, "vertex_end_ms": 1.0,
                  "fragment_start_ms": 8.0, "fragment_end_ms": 10.0}
        attributed = PP.attribute_overlap([render, self._enc(1.0, 8.0)])
        self.assertAlmostEqual(attributed[0], 3.0)
        self.assertAlmostEqual(attributed[1], 7.0)

    def test_overlapping_stages_of_one_encoder_count_once(self):
        render = {"type": "render", "gpu_start_ms": 0.0, "gpu_end_ms": 4.0, "gpu_ms": 4.0,
                  "vertex_start_ms": 0.0, "vertex_end_ms": 3.0,
                  "fragment_start_ms": 1.0, "fragment_end_ms": 4.0}
        attributed = PP.attribute_overlap([render])
        self.assertAlmostEqual(attributed[0], 4.0)

    def test_gaps_and_untimed_encoders(self):
        encs = [self._enc(0.0, 2.0), {"type": "compute", "gpu_start_ms": None, "gpu_end_ms": None},
                self._enc(5.0, 6.0), self._enc(3.0, 3.0)]
        attributed = PP.attribute_overlap(encs)
        self.assertEqual(set(attributed), {0, 2})
        self.assertAlmostEqual(sum(attributed.values()), 3.0)


class EncodersCommandTests(unittest.TestCase):
    def test_find_encoders_by_pipeline_and_thread_totals(self):
        profile = {"frames": [{"index": 0, "encoders": [
            {"type": "compute", "pipelines": ["cs=other"], "dispatches": 1},
            {"type": "compute", "pipelines": ["cs=computeLuminance", "cs=downSample"], "dispatches": 3,
             "dispatch_dims": [["groups", 70, 44, 1, 32, 32, 1], ["threads", 1000, 1, 1, 64, 1, 1]],
             "gpu_ms": 4.5},
        ]}]}
        rows = PP.find_encoders(profile, "computeLuminance")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["position"], 1)
        self.assertEqual(rows[0]["recorded_threads"], 70 * 44 * 32 * 32 + 1000)
        text = PP.format_encoders(rows, "computeLuminance", 3)
        self.assertIn("threadgroups 70x44x1", text)
        self.assertIn("(1 later dispatches not recorded)", text)


class LoadProfileTests(unittest.TestCase):
    def test_loads_legacy_perf_schema(self):
        legacy = three_frame_profile()
        legacy["schema"] = "macwall.perf.profile.v1"
        path = self.write("legacy.json", legacy)
        doc = PP.load_profile(path)
        self.assertEqual(doc["schema"], "macwall.perf.profile.v1")
        summary = PP.summarize(doc)
        self.assertEqual(summary["schema"], PP.SUMMARY_SCHEMA)
        self.assertEqual(summary["profile_schema"], PP.PROFILE_SCHEMA)

    def test_accepts_both_schema_constants(self):
        self.assertEqual(set(PP.PROFILE_SCHEMAS),
                         {"macwall.observer.profile.v1", "macwall.perf.profile.v1"})


    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def write(self, name, doc):
        path = os.path.join(self.tmp.name, name)
        with open(path, "w", encoding="utf-8") as handle:
            if isinstance(doc, str):
                handle.write(doc)
            else:
                json.dump(doc, handle)
        return path

    def test_loads_a_valid_profile(self):
        path = self.write("p.json", three_frame_profile())
        doc = PP.load_profile(path)
        self.assertEqual(doc["schema"], PP.PROFILE_SCHEMA)

    def test_rejects_wrong_schema(self):
        path = self.write("bad.json", {"schema": "macwall.observer.live.v1", "frames": []})
        with self.assertRaises(PP.ProfileError) as ctx:
            PP.load_profile(path)
        self.assertIn("macwall.observer.profile.v1", str(ctx.exception))
        self.assertIn("macwall.perf.profile.v1", str(ctx.exception))

    def test_rejects_invalid_json(self):
        path = self.write("broken.json", "{not json")
        with self.assertRaises(PP.ProfileError):
            PP.load_profile(path)

    def test_rejects_missing_file(self):
        with self.assertRaises(PP.ProfileError):
            PP.load_profile(os.path.join(self.tmp.name, "nope.json"))

    def test_rejects_non_list_frames(self):
        path = self.write("weird.json", {"schema": PP.PROFILE_SCHEMA, "frames": {}})
        with self.assertRaises(PP.ProfileError):
            PP.load_profile(path)

class PluginPathTests(unittest.TestCase):
    def test_new_plugin_folder_preferred_and_old_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = os.path.join(tmp, "game")
            old = os.path.join(root, "red4ext", "plugins", "macwall_perf")
            new = os.path.join(root, "red4ext", "plugins", "macwall_observer")
            self.assertEqual(PP.plugin_dir(root),
                             PP.Path(os.path.join(root, "red4ext", "plugins", "macwall_observer")))
            os.makedirs(os.path.join(old, "profiles"))
            with open(os.path.join(old, "live.json"), "w", encoding="utf-8") as fh:
                fh.write("{}")
            self.assertEqual(PP.plugin_dir(root), PP.Path(old))
            self.assertEqual(PP.plugin_file(root, "live.json"), PP.Path(old) / "live.json")
            os.makedirs(new)
            self.assertEqual(PP.plugin_dir(root), PP.Path(new))
            # New folder exists but the file is only in the old one: fall back to old data.
            self.assertEqual(PP.plugin_file(root, "live.json"), PP.Path(old) / "live.json")
            with open(os.path.join(new, "live.json"), "w", encoding="utf-8") as fh:
                fh.write("{}")
            self.assertEqual(PP.plugin_file(root, "live.json"), PP.Path(new) / "live.json")
            self.assertIsNone(PP.plugin_file(root, "missing.json"))


class CliTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.good = os.path.join(self.tmp.name, "profile-test.json")
        with open(self.good, "w", encoding="utf-8") as handle:
            json.dump(three_frame_profile(), handle)

    def run_cli(self, *args):
        cmd = [sys.executable, "-I", PERF_PASSES, *args]
        return subprocess.run(cmd, capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=60)

    def test_summarize_text(self):
        result = self.run_cli("summarize", self.good)
        self.assertEqual(result.returncode, 0, result.stderr)
        out = result.stdout
        self.assertIn("Profile:", out)
        self.assertIn("counter_mode: stage-boundary", out)
        self.assertIn("All 5 encoder groups", out)
        self.assertIn("pso:1000", out)
        self.assertIn("Render-pass attachment census", out)
        self.assertIn("load actions/frame", out)
        self.assertIn("store actions/frame", out)
        self.assertIn("MSAA attachments/frame", out)
        self.assertIn("estimated DRAM traffic", out)

    def test_summarize_top_one(self):
        result = self.run_cli("summarize", self.good, "--top", "1")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Top 1 of 5 encoder groups", result.stdout)
        self.assertIn("pso:1000", result.stdout)
        self.assertNotIn("pso:3000", result.stdout)

    def test_summarize_json(self):
        result = self.run_cli("summarize", self.good, "--json")
        self.assertEqual(result.returncode, 0, result.stderr)
        doc = json.loads(result.stdout)
        self.assertEqual(doc["schema"], PP.SUMMARY_SCHEMA)
        self.assertEqual(doc["profile_schema"], PP.PROFILE_SCHEMA)
        self.assertEqual(doc["frames"], 3)
        self.assertEqual(doc["group_count"], 5)
        self.assertAlmostEqual(doc["totals"]["mean_gpu_busy_ms"], 13.0, places=3)
        self.assertEqual(doc["census"]["msaa_attachments"], 1)
        self.assertAlmostEqual(doc["census"]["bytes"]["total_mb_per_frame"], 64.64, delta=0.05)

    def test_summarize_cb_only_text_mentions_fallback(self):
        path = os.path.join(self.tmp.name, "profile-cbonly.json")
        with open(path, "w", encoding="utf-8") as handle:
            json.dump(cb_only_profile(), handle)
        result = self.run_cli("summarize", path)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("no encoder GPU timings", result.stdout)
        self.assertEqual(self.run_cli("summarize", path, "--json").returncode, 0)

    def test_missing_file_exits_2(self):
        result = self.run_cli("summarize", os.path.join(self.tmp.name, "missing.json"))
        self.assertEqual(result.returncode, 2)
        self.assertIn("perf_passes:", result.stderr)

    def test_wrong_schema_exits_2(self):
        path = os.path.join(self.tmp.name, "other.json")
        with open(path, "w", encoding="utf-8") as handle:
            json.dump({"schema": "something.else", "frames": []}, handle)
        result = self.run_cli("summarize", path)
        self.assertEqual(result.returncode, 2)
        self.assertIn("expected 'macwall.observer.profile.v1'", result.stderr)

    def test_unknown_command_exits_2(self):
        result = self.run_cli("nonsense", self.good)
        self.assertEqual(result.returncode, 2)
        self.assertIn("expected 'summarize'", result.stderr)


if __name__ == "__main__":
    unittest.main()
