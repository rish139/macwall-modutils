#!/usr/bin/env python3
"""Summarise a MacWall Observer profile (schema `macwall.observer.profile.v1`; legacy
`macwall.perf.profile.v1` profiles are still accepted).

    python3 -I tools/perf_passes.py summarize <profile.json> [--top 25] [--json]

The profile is written by porting/macwall_observer (profiles/profile-YYYYmmdd-HHMMSS.json
next to the dylib) when a capture is armed with profile.request or profile_on_start.

`summarize` prints:
  * per-frame totals: present interval, GPU busy (union of the frame's command buffer
    GPU intervals), the sum of encoder GPU times (counts overlapping work twice), encoder
    / draw / dispatch counts;
  * encoder groups: encoders are fingerprinted across frames by
    (type, attachment formats/sizes, first pipeline-state label) and ranked by mean GPU
    ms per frame, with their share of the frame's GPU busy time and mean draws and
    dispatches per frame;
  * a render-pass attachment census to size a bandwidth plan: load/store action counts,
    MSAA attachments, attachments stored at the frame's full output resolution, and an
    estimated load/store DRAM traffic per frame (bytes = pixels x sample count x bytes
    per pixel) at the observed frame rate.

`share_of_frame` divides the group's mean GPU ms by the mean frame GPU busy time. On a
tile-based Apple GPU consecutive passes overlap (the next pass's vertex stage runs under
the previous pass's fragment stage), so shares can add up past 100%; that overlap is
also why the encoder sum can exceed the busy union.

In `cb-only` profiles (the device does not support stage-boundary counter sampling)
encoders carry no `gpu_ms`; the group table then ranks by draws/dispatches only, and the
GPU busy / present / attachment census still work.

`--json` prints the summary document instead of the tables (schema
`macwall.observer.passes.v1`).
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from pathlib import Path

PROFILE_SCHEMA = "macwall.observer.profile.v1"
LEGACY_PROFILE_SCHEMA = "macwall.perf.profile.v1"
PROFILE_SCHEMAS = (PROFILE_SCHEMA, LEGACY_PROFILE_SCHEMA)
SUMMARY_SCHEMA = "macwall.observer.passes.v1"

# Plugin files live in the observer folder; old perf folder data stays readable.
PLUGIN_DIR_RELS = ("red4ext/plugins/macwall_observer", "red4ext/plugins/macwall_perf")


def plugin_dir(game_dir):
    """Plugin folder under game_dir: the observer folder, else old perf folder, else new."""
    root = Path(game_dir)
    for rel in PLUGIN_DIR_RELS:
        candidate = root / rel
        if candidate.is_dir():
            return candidate
    return root / PLUGIN_DIR_RELS[0]


def plugin_file(game_dir, name):
    """Path to a plugin file in the new folder first, falling back to the old folder."""
    root = Path(game_dir)
    for rel in PLUGIN_DIR_RELS:
        candidate = root / rel / name
        if candidate.is_file():
            return candidate
    return None

# Bytes per pixel for the MTLPixelFormat values the plugin names (and their numeric ids).
BPP_BY_NAME = {
    "R8Unorm": 1, "R8Uint": 1,
    "R16Unorm": 2, "R16Uint": 2, "R16Float": 2,
    "RG8Unorm": 2,
    "R32Uint": 4, "R32Float": 4,
    "RG16Unorm": 4, "RG16Snorm": 4, "RG16Uint": 4, "RG16Float": 4,
    "RGBA8Unorm": 4, "RGBA8Unorm_sRGB": 4, "RGBA8Uint": 4,
    "BGRA8Unorm": 4, "BGRA8Unorm_sRGB": 4,
    "RGB10A2Unorm": 4, "RG11B10Float": 4, "RGB9E5Float": 4, "BGR10A2Unorm": 4,
    "RG32Uint": 8, "RG32Float": 8,
    "RGBA16Unorm": 8, "RGBA16Uint": 8, "RGBA16Float": 8,
    "RGBA32Uint": 16, "RGBA32Float": 16,
    "Depth16Unorm": 2, "Depth32Float": 4, "Stencil8": 1,
    "Depth32Float_Stencil8": 8, "X32_Stencil8": 4,
}
BPP_BY_ID = {
    10: 1, 13: 1, 20: 2, 23: 2, 25: 2, 30: 2,
    53: 4, 55: 4, 60: 4, 62: 4, 63: 4, 65: 4,
    70: 4, 71: 4, 73: 4, 80: 4, 81: 4,
    90: 4, 92: 4, 93: 4, 94: 4,
    103: 8, 105: 8, 110: 8, 113: 8, 115: 8,
    123: 16, 125: 16,
    250: 2, 252: 4, 253: 1, 260: 8, 261: 4,
}

LOAD_ACTIONS = ("load", "clear", "dont_care")
STORE_ACTIONS = ("store", "multisample_resolve", "store_and_multisample_resolve", "dont_care", "unknown")


class ProfileError(Exception):
    """The input is not a readable macwall.perf.profile.v1 document."""


def bytes_per_pixel(attachment):
    """Bytes per pixel for an attachment dict, or None when the format is unknown."""
    fmt = attachment.get("pixel_format")
    if isinstance(fmt, str) and fmt in BPP_BY_NAME:
        return BPP_BY_NAME[fmt]
    fmt_id = attachment.get("pixel_format_id")
    if isinstance(fmt_id, int) and fmt_id in BPP_BY_ID:
        return BPP_BY_ID[fmt_id]
    return None


def load_profile(path):
    try:
        with open(path, "r", encoding="utf-8") as handle:
            doc = json.load(handle)
    except OSError as exc:
        raise ProfileError(f"cannot read {path}: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise ProfileError(f"{path} is not valid JSON: {exc}") from exc
    if not isinstance(doc, dict):
        raise ProfileError(f"{path}: expected a JSON object")
    schema = doc.get("schema")
    if schema not in PROFILE_SCHEMAS:
        raise ProfileError(
            f"{path}: schema is {schema!r}, expected {PROFILE_SCHEMA!r} (or legacy {LEGACY_PROFILE_SCHEMA!r})")
    frames = doc.get("frames")
    if frames is not None and not isinstance(frames, list):
        raise ProfileError(f"{path}: 'frames' must be a list")
    return doc


def _attachment_key(att):
    """Attachment identity for grouping: slot, format and pixel size."""
    return (
        str(att.get("slot", "")),
        str(att.get("pixel_format", "unknown")),
        int(att.get("width", 0) or 0),
        int(att.get("height", 0) or 0),
        int(att.get("sample_count", 1) or 1),
    )


def encoder_fingerprint(encoder):
    """(type, attachment formats/sizes, first pipeline label) of one encoder record."""
    atts = tuple(_attachment_key(a) for a in (encoder.get("attachments") or []))
    pipelines = encoder.get("pipelines") or []
    first_pipeline = str(pipelines[0]) if pipelines else ""
    return (str(encoder.get("type", "other")), atts, first_pipeline)


def fingerprint_label(fingerprint):
    kind, atts, first_pipeline = fingerprint
    parts = [kind]
    if atts:
        parts.append(";".join(f"{slot}:{fmt} {w}x{h}x{sc}" for slot, fmt, w, h, sc in atts))
    parts.append(f"pso:{first_pipeline}" if first_pipeline else "pso:-")
    return " | ".join(parts)


def fingerprint_dict(fingerprint):
    kind, atts, first_pipeline = fingerprint
    return {
        "type": kind,
        "attachments": [
            {"slot": slot, "pixel_format": fmt, "width": w, "height": h, "sample_count": sc}
            for slot, fmt, w, h, sc in atts
        ],
        "first_pipeline": first_pipeline,
    }


def _mean(values):
    values = [v for v in values if isinstance(v, (int, float))]
    if not values:
        return None
    return sum(values) / len(values)


def _round(value, digits=3):
    return None if value is None else round(value, digits)


def _store_bytes(attachment, bpp):
    """Estimated DRAM bytes written by this attachment's store action (None if unknown)."""
    if bpp is None:
        return None
    pixels = int(attachment.get("width", 0) or 0) * int(attachment.get("height", 0) or 0)
    samples = max(1, int(attachment.get("sample_count", 1) or 1))
    action = str(attachment.get("store_action", ""))
    if action == "store":
        return pixels * samples * bpp
    if action == "store_and_multisample_resolve":
        return pixels * samples * bpp + pixels * bpp
    if action == "multisample_resolve":
        return pixels * bpp
    return 0


def _load_bytes(attachment, bpp):
    """Estimated DRAM bytes read by this attachment's load action (None if unknown)."""
    if bpp is None:
        return None
    if str(attachment.get("load_action", "")) != "load":
        return 0
    pixels = int(attachment.get("width", 0) or 0) * int(attachment.get("height", 0) or 0)
    samples = max(1, int(attachment.get("sample_count", 1) or 1))
    return pixels * samples * bpp


def attribute_overlap(encoders):
    """Split each instant of GPU time evenly among the encoders active at that instant.

    Stage-boundary spans overlap heavily on a tile GPU (a small pass waiting behind
    others spans a long interval while doing little), so raw spans sum far past the
    frame's real GPU time. Sweeping the intervals and dividing every elementary slice
    by the number of encoders running in it gives an attributed time per encoder that
    sums exactly to the union of the timed intervals. Returns {position: ms} keyed by
    the encoder's position in `encoders`, timed encoders only.
    """
    events = []
    for pos, enc in enumerate(encoders):
        for start, end in _work_intervals(enc):
            events.append((start, 1, pos))
            events.append((end, -1, pos))
    events.sort(key=lambda e: (e[0], e[1]))  # ends before starts at the same instant
    out = {}
    active = {}
    previous = None
    for time, kind, pos in events:
        if previous is not None and active and time > previous:
            share = (time - previous) / len(active)
            for a in active:
                out[a] = out.get(a, 0.0) + share
        if kind == 1:
            active[pos] = active.get(pos, 0) + 1
            out.setdefault(pos, 0.0)
        else:
            count = active.get(pos, 0) - 1
            if count > 0:
                active[pos] = count
            else:
                active.pop(pos, None)
        previous = time
    return out


def _number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _work_intervals(encoder):
    """The GPU intervals an encoder is credited for.

    Render passes with stage samples (profiler v0.2+) count their vertex and
    fragment stage intervals only: the gap between vertex end and fragment start is
    tile binning or waiting on another pass, not this pass's shading. Everything
    else (compute, blit, older profiles) counts its whole start..end span.
    """
    stages = []
    for start_key, end_key in (("vertex_start_ms", "vertex_end_ms"), ("fragment_start_ms", "fragment_end_ms")):
        start, end = encoder.get(start_key), encoder.get(end_key)
        if _number(start) and _number(end) and end > start:
            stages.append((float(start), float(end)))
    if stages:
        return stages
    start, end = encoder.get("gpu_start_ms"), encoder.get("gpu_end_ms")
    if _number(start) and _number(end) and end > start:
        return [(float(start), float(end))]
    return []


def summarize(profile, top=25):
    """Compute the summary document for one loaded profile."""
    frames = profile.get("frames") or []
    n_frames = len(frames)
    counter_mode = str(profile.get("counter_mode", "unknown"))

    per_frame = []
    groups = {}
    load_counts = Counter()
    store_counts = Counter()
    attachments_seen = 0
    msaa_attachments = 0
    msaa_stored = 0
    full_res_stores = 0
    full_res_stores_by_slot = Counter()
    unknown_format_attachments = 0
    size_rows = {}
    frame_load_bytes = []
    frame_store_bytes = []

    for frame in frames:
        encoders = frame.get("encoders") or []
        timed = [e for e in encoders if isinstance(e.get("gpu_ms"), (int, float))]
        encoder_ms_sum = sum(e["gpu_ms"] for e in timed)
        attributed = attribute_overlap(encoders)
        attributed_sum = sum(attributed.values())
        draws_total = sum(int(e.get("draws", 0) or 0) for e in encoders)
        dispatches_total = sum(int(e.get("dispatches", 0) or 0) for e in encoders)
        present_ms = frame.get("present_interval_ms")
        busy_ms = frame.get("gpu_busy_ms")
        per_frame.append({
            "index": frame.get("index"),
            "present_interval_ms": present_ms,
            "gpu_busy_ms": busy_ms,
            "encoder_ms_sum": round(encoder_ms_sum, 3),
            "attributed_ms_sum": round(attributed_sum, 3),
            "encoders": len(encoders),
            "timed_encoders": len(timed),
            "draws": draws_total,
            "dispatches": dispatches_total,
        })

        # Output resolution of this frame: the largest render attachment area.
        output_area = 0
        for encoder in encoders:
            if str(encoder.get("type", "")) != "render":
                continue
            for att in encoder.get("attachments") or []:
                area = int(att.get("width", 0) or 0) * int(att.get("height", 0) or 0)
                if area > output_area:
                    output_area = area

        frame_load = 0
        frame_store = 0
        for position, encoder in enumerate(encoders):
            fingerprint = encoder_fingerprint(encoder)
            group = groups.get(fingerprint)
            if group is None:
                group = {
                    "instances": 0,
                    "timed_instances": 0,
                    "gpu_ms_sum": 0.0,
                    "attr_ms_sum": 0.0,
                    "draws": 0,
                    "dispatches": 0,
                }
                groups[fingerprint] = group
            group["instances"] += 1
            group["draws"] += int(encoder.get("draws", 0) or 0)
            group["dispatches"] += int(encoder.get("dispatches", 0) or 0)
            gpu_ms = encoder.get("gpu_ms")
            if isinstance(gpu_ms, (int, float)):
                group["gpu_ms_sum"] += float(gpu_ms)
                group["timed_instances"] += 1
            if position in attributed:
                group["attr_ms_sum"] += attributed[position]

            if str(encoder.get("type", "")) != "render":
                continue
            for att in encoder.get("attachments") or []:
                attachments_seen += 1
                slot = str(att.get("slot", ""))
                load_action = str(att.get("load_action", "unknown"))
                store_action = str(att.get("store_action", "unknown"))
                load_counts[load_action] += 1
                store_counts[store_action] += 1

                samples = max(1, int(att.get("sample_count", 1) or 1))
                area = int(att.get("width", 0) or 0) * int(att.get("height", 0) or 0)
                stored = store_action in ("store", "store_and_multisample_resolve", "multisample_resolve")
                if samples > 1:
                    msaa_attachments += 1
                    if stored:
                        msaa_stored += 1
                if stored and output_area > 0 and area == output_area:
                    full_res_stores += 1
                    kind = "color" if slot.startswith("color") else slot
                    full_res_stores_by_slot[kind] += 1

                bpp = bytes_per_pixel(att)
                lb = _load_bytes(att, bpp)
                sb = _store_bytes(att, bpp)
                if bpp is None:
                    unknown_format_attachments += 1
                if lb is not None:
                    frame_load += lb
                if sb is not None:
                    frame_store += sb

                key = (slot, str(att.get("pixel_format", "unknown")), int(att.get("width", 0) or 0),
                       int(att.get("height", 0) or 0), samples, load_action, store_action)
                row = size_rows.get(key)
                if row is None:
                    row = {
                        "slot": slot,
                        "pixel_format": key[1],
                        "width": key[2],
                        "height": key[3],
                        "sample_count": samples,
                        "load_action": load_action,
                        "store_action": store_action,
                        "count": 0,
                        "bytes": bpp * key[2] * key[3] * samples if bpp is not None else None,
                    }
                    size_rows[key] = row
                row["count"] += 1
        frame_load_bytes.append(frame_load)
        frame_store_bytes.append(frame_store)

    mean_busy = _mean([f["gpu_busy_ms"] for f in per_frame])
    mean_attr_total = _mean([f["attributed_ms_sum"] for f in per_frame])
    mean_interval = _mean([f["present_interval_ms"] for f in per_frame])
    observed_fps = (1000.0 / mean_interval) if mean_interval and mean_interval > 0 else None

    group_rows = []
    for fingerprint, group in groups.items():
        mean_gpu = (group["gpu_ms_sum"] / n_frames) if (n_frames and group["timed_instances"]) else None
        share = (mean_gpu / mean_busy) if (mean_gpu is not None and mean_busy and mean_busy > 0) else None
        mean_attr = (group["attr_ms_sum"] / n_frames) if (n_frames and group["timed_instances"]) else None
        attr_share = (mean_attr / mean_attr_total) if (mean_attr is not None and mean_attr_total) else None
        group_rows.append({
            "fingerprint": fingerprint_label(fingerprint),
            "type": fingerprint[0],
            "attachments": fingerprint_dict(fingerprint)["attachments"],
            "first_pipeline": fingerprint[2],
            "instances": group["instances"],
            "instances_per_frame": round(group["instances"] / n_frames, 3) if n_frames else None,
            "timed_instances": group["timed_instances"],
            "mean_gpu_ms_per_frame": _round(mean_gpu),
            "share_of_frame": _round(share, 4),
            "attributed_ms_per_frame": _round(mean_attr),
            "attributed_share": _round(attr_share, 4),
            "mean_draws_per_frame": round(group["draws"] / n_frames, 2) if n_frames else None,
            "mean_dispatches_per_frame": round(group["dispatches"] / n_frames, 2) if n_frames else None,
        })
    group_rows.sort(
        key=lambda row: (
            row["attributed_ms_per_frame"] is not None,
            row["attributed_ms_per_frame"] or 0.0,
            row["mean_gpu_ms_per_frame"] or 0.0,
            (row["mean_draws_per_frame"] or 0.0) + (row["mean_dispatches_per_frame"] or 0.0),
            row["instances"],
        ),
        reverse=True,
    )
    total_groups = len(group_rows)
    if top is not None and top > 0:
        shown_groups = group_rows[:top]
    else:
        shown_groups = group_rows

    size_list = sorted(
        size_rows.values(),
        key=lambda row: ((row["bytes"] or 0) * row["count"], row["count"]),
        reverse=True,
    )
    for row in size_list:
        row["per_frame"] = round(row["count"] / n_frames, 2) if n_frames else None

    mean_load_mb = (sum(frame_load_bytes) / n_frames / (1024.0 * 1024.0)) if n_frames else 0.0
    mean_store_mb = (sum(frame_store_bytes) / n_frames / (1024.0 * 1024.0)) if n_frames else 0.0
    total_mb = mean_load_mb + mean_store_mb
    bandwidth_gbs = (total_mb * observed_fps / 1024.0) if observed_fps else None

    present_values = [f["present_interval_ms"] for f in per_frame if isinstance(f["present_interval_ms"], (int, float))]
    timed_encoders = sum(f["timed_encoders"] for f in per_frame)
    all_encoders = sum(f["encoders"] for f in per_frame)

    def per_frame_mean(counter, keys):
        return {
            key: round(counter.get(key, 0) / n_frames, 2) if n_frames else 0.0
            for key in keys
        }

    census = {
        "attachments_seen": attachments_seen,
        "attachments_per_frame": round(attachments_seen / n_frames, 2) if n_frames else 0.0,
        "load_actions": dict(load_counts),
        "store_actions": dict(store_counts),
        "load_actions_per_frame": per_frame_mean(load_counts, LOAD_ACTIONS),
        "store_actions_per_frame": per_frame_mean(store_counts, STORE_ACTIONS),
        "msaa_attachments": msaa_attachments,
        "msaa_attachments_per_frame": round(msaa_attachments / n_frames, 2) if n_frames else 0.0,
        "msaa_stored": msaa_stored,
        "msaa_stored_per_frame": round(msaa_stored / n_frames, 2) if n_frames else 0.0,
        "full_res_stores": full_res_stores,
        "full_res_stores_per_frame": round(full_res_stores / n_frames, 2) if n_frames else 0.0,
        "full_res_stores_by_slot": dict(full_res_stores_by_slot),
        "unknown_format_attachments": unknown_format_attachments,
        "bytes": {
            "load_mb_per_frame": round(mean_load_mb, 2),
            "store_mb_per_frame": round(mean_store_mb, 2),
            "total_mb_per_frame": round(total_mb, 2),
            "observed_fps": round(observed_fps, 2) if observed_fps else None,
            "bandwidth_gb_per_s": round(bandwidth_gbs, 2) if bandwidth_gbs else None,
        },
        "by_size": size_list,
    }

    return {
        "schema": SUMMARY_SCHEMA,
        "profile_schema": PROFILE_SCHEMA,
        "counter_mode": counter_mode,
        "notes": list(profile.get("notes") or []),
        "frames": n_frames,
        "timing": {
            "encoder_timings": counter_mode == "stage-boundary" and timed_encoders > 0,
            "timed_encoders": timed_encoders,
            "encoders": all_encoders,
        },
        "totals": {
            "mean_present_interval_ms": _round(mean_interval),
            "present_interval_ms_p50": _round(_percentile(present_values, 50)),
            "present_interval_ms_p95": _round(_percentile(present_values, 95)),
            "observed_fps": _round(observed_fps, 2),
            "mean_gpu_busy_ms": _round(mean_busy),
            "mean_encoder_ms_sum": _round(_mean([f["encoder_ms_sum"] for f in per_frame])),
            "mean_attributed_ms_sum": _round(_mean([f["attributed_ms_sum"] for f in per_frame])),
            "mean_encoders_per_frame": round(all_encoders / n_frames, 2) if n_frames else 0.0,
            "mean_draws_per_frame": round(sum(f["draws"] for f in per_frame) / n_frames, 2) if n_frames else 0.0,
            "mean_dispatches_per_frame": round(sum(f["dispatches"] for f in per_frame) / n_frames, 2)
            if n_frames
            else 0.0,
        },
        "per_frame": per_frame,
        "top": top if (top is not None and top > 0) else None,
        "group_count": total_groups,
        "groups": shown_groups,
        "census": census,
    }


def _percentile(values, pct):
    values = sorted(v for v in values if isinstance(v, (int, float)))
    if not values:
        return None
    if len(values) == 1:
        return values[0]
    pos = (pct / 100.0) * (len(values) - 1)
    lo = int(pos)
    hi = min(len(values) - 1, lo + 1)
    frac = pos - lo
    return values[lo] * (1.0 - frac) + values[hi] * frac


def _fmt(value, digits=3, width=8):
    if value is None:
        return "-".rjust(width)
    return f"{value:.{digits}f}".rjust(width)


def format_summary(summary, source_path):
    """Render the summary document as the human-readable report."""
    lines = []
    totals = summary["totals"]
    lines.append(f"Profile: {source_path}")
    lines.append(
        f"schema: {summary['profile_schema']}  counter_mode: {summary['counter_mode']}  frames: {summary['frames']}"
    )
    for note in summary["notes"]:
        lines.append(f"note: {note}")
    if not summary["timing"]["encoder_timings"]:
        lines.append(
            "timing: no encoder GPU timings in this profile (cb-only capture or encoder timings null); "
            "GPU busy and the attachment census still apply"
        )
    lines.append("")
    lines.append("Per-frame totals (mean over the captured frames):")
    fps = totals["observed_fps"]
    lines.append(
        "  present interval: {} ms ({})   gpu busy: {} ms   timed pass time: {} ms   raw span sum: {} ms".format(
            _fmt(totals["mean_present_interval_ms"], 2).strip(),
            f"{fps:.1f} fps" if fps else "fps n/a",
            _fmt(totals["mean_gpu_busy_ms"], 2).strip(),
            _fmt(totals.get("mean_attributed_ms_sum"), 2).strip(),
            _fmt(totals["mean_encoder_ms_sum"], 2).strip(),
        )
    )
    lines.append(
        "  present p50/p95: {} / {} ms   encoders/frame: {} (timed {})   draws/frame: {}   dispatches/frame: {}".format(
            _fmt(totals["present_interval_ms_p50"], 2).strip(),
            _fmt(totals["present_interval_ms_p95"], 2).strip(),
            totals["mean_encoders_per_frame"],
            summary["timing"]["timed_encoders"],
            totals["mean_draws_per_frame"],
            totals["mean_dispatches_per_frame"],
        )
    )
    if summary["per_frame"]:
        lines.append("  frames: " + ", ".join(
            f"#{f['index']}: busy {_fmt(f['gpu_busy_ms'], 2).strip()} ms / present "
            f"{_fmt(f['present_interval_ms'], 2).strip()} ms / {f['encoders']} enc"
            for f in summary["per_frame"][:8]
        ) + (" ..." if len(summary["per_frame"]) > 8 else ""))

    lines.append("")
    shown = len(summary["groups"])
    label = f"Top {shown} of {summary['group_count']}" if shown != summary["group_count"] else f"All {shown}"
    lines.append(
        f"{label} encoder groups (fingerprint = type + attachment formats/sizes + first pipeline label):"
    )
    lines.append(
        "  {:>3}  {:>9}  {:>7}  {:>10}  {:>7}  {:>8}  {:>7}  fingerprint".format(
            "#", "attr ms", "attr %", "span ms", "inst/fr", "draws/fr", "disp/fr"
        )
    )
    for rank, group in enumerate(summary["groups"], start=1):
        attr_share = group.get("attributed_share")
        lines.append(
            "  {:>3}  {:>9}  {:>7}  {:>10}  {:>7}  {:>8}  {:>7}  {}".format(
                rank,
                _fmt(group.get("attributed_ms_per_frame"), 3, 9).strip(),
                "-" if attr_share is None else f"{attr_share * 100.0:.1f}%".rjust(7),
                _fmt(group["mean_gpu_ms_per_frame"], 3, 10).strip(),
                _fmt(group["instances_per_frame"], 2, 7).strip(),
                _fmt(group["mean_draws_per_frame"], 1, 8).strip(),
                _fmt(group["mean_dispatches_per_frame"], 1, 7).strip(),
                group["fingerprint"],
            )
        )
    lines.append("  (attr ms: each instant of GPU work split evenly among the passes working in it, per frame mean.")
    lines.append("   Render passes count only their vertex and fragment stage intervals (v0.2 profiles), so the")
    lines.append("   binning/waiting gap between them is not credited and the column sums to stage-active time,")
    lines.append("   below gpu busy. span ms: first-to-last stage boundary, which overlaps other passes on a")
    lines.append("   tile GPU and sums far past the frame. Ranked by attr ms.)")

    census = summary["census"]
    lines.append("")
    lines.append(f"Render-pass attachment census (mean per frame over {summary['frames']} frames):")
    load_per_frame = census["load_actions_per_frame"]
    store_per_frame = census["store_actions_per_frame"]
    lines.append("  load actions/frame:  " + "  ".join(f"{k}={v}" for k, v in load_per_frame.items()))
    lines.append("  store actions/frame: " + "  ".join(f"{k}={v}" for k, v in store_per_frame.items()))
    lines.append(
        "  MSAA attachments/frame: {} (stored {})   attachments stored at full output res/frame: {}".format(
            census["msaa_attachments_per_frame"], census["msaa_stored_per_frame"],
            census["full_res_stores_per_frame"],
        )
    )
    if census["full_res_stores_by_slot"]:
        lines.append("  full-res stores by slot/frame: " + "  ".join(
            f"{slot}={count / summary['frames']:.2f}" if summary["frames"] else f"{slot}={count}"
            for slot, count in sorted(census["full_res_stores_by_slot"].items())
        ))
    traffic = census["bytes"]
    bw = traffic["bandwidth_gb_per_s"]
    lines.append(
        "  estimated DRAM traffic (bytes = pixels x samples x bpp): load {} MB/frame + store {} MB/frame = "
        "{} MB/frame{}".format(
            traffic["load_mb_per_frame"], traffic["store_mb_per_frame"], traffic["total_mb_per_frame"],
            f" (~{bw:.2f} GB/s at {traffic['observed_fps']:.1f} fps)" if bw else "",
        )
    )
    if census["unknown_format_attachments"]:
        lines.append(f"  note: {census['unknown_format_attachments']} attachments have an unknown pixel format and "
                     "are left out of the byte estimate")
    if census["by_size"]:
        lines.append("  by attachment signature:")
        lines.append(
            "    {:>7}  {:>9}  {:<8} {:<22} {:<12} {:>3}  {:<14} {:<20}".format(
                "count/f", "bytes", "slot", "format", "size", "smp", "load", "store"
            )
        )
        for row in census["by_size"]:
            lines.append(
                "    {:>7}  {:>9}  {:<8} {:<22} {:<12} {:>3}  {:<14} {:<20}".format(
                    _fmt(row["per_frame"], 2, 7).strip(),
                    "-" if row["bytes"] is None else str(row["bytes"]),
                    row["slot"],
                    row["pixel_format"],
                    f"{row['width']}x{row['height']}",
                    row["sample_count"],
                    row["load_action"],
                    row["store_action"],
                )
            )
    return "\n".join(lines) + "\n"


def find_encoders(profile, match):
    """Encoders whose pipeline names or label contain `match` (case-sensitive), per frame."""
    rows = []
    for frame in profile.get("frames") or []:
        encoders = frame.get("encoders") or []
        for position, enc in enumerate(encoders):
            names = [str(p) for p in (enc.get("pipelines") or []) if p]
            haystack = names + [str(enc.get("label") or "")]
            if any(match in h for h in haystack):
                dims = enc.get("dispatch_dims") or []
                threads = 0
                for d in dims:
                    if len(d) == 7 and d[0] == "groups":
                        threads += d[1] * d[2] * d[3] * d[4] * d[5] * d[6]
                    elif len(d) == 7 and d[0] == "threads":
                        threads += d[1] * d[2] * d[3]
                rows.append({
                    "frame": frame.get("index"),
                    "position": position,
                    "encoders_in_frame": len(encoders),
                    "type": enc.get("type"),
                    "pipelines": names,
                    "dispatches": enc.get("dispatches"),
                    "dispatch_dims": dims,
                    "recorded_threads": threads,
                    "gpu_ms": enc.get("gpu_ms"),
                })
    return rows


def format_encoders(rows, match, limit):
    lines = [f"encoders matching {match!r}: {len(rows)} instance(s)"]
    for row in rows[:limit]:
        lines.append(
            f"  frame {row['frame']} encoder {row['position']}/{row['encoders_in_frame']} {row['type']} "
            f"gpu {row['gpu_ms'] if row['gpu_ms'] is not None else '-'} ms, {row['dispatches']} dispatches, "
            f"pipelines {', '.join(row['pipelines']) or '-'}"
        )
        for d in row["dispatch_dims"]:
            if len(d) == 7:
                kind, gx, gy, gz, tx, ty, tz = d
                total = (gx * gy * gz * tx * ty * tz) if kind == "groups" else (gx * gy * gz if kind == "threads" else 0)
                what = "threadgroups" if kind == "groups" else ("threads" if kind == "threads" else "indirect")
                lines.append(f"      {what} {gx}x{gy}x{gz}  threads/group {tx}x{ty}x{tz}"
                             + (f"  = {total:,} threads" if total else ""))
        if row["dispatches"] and len(row["dispatch_dims"]) < row["dispatches"]:
            lines.append(f"      ({row['dispatches'] - len(row['dispatch_dims'])} later dispatches not recorded)")
    if len(rows) > limit:
        lines.append(f"  ... {len(rows) - limit} more")
    return "\n".join(lines) + "\n"


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="perf_passes.py",
        description="Summarise a MacWall Observer profile (macwall.observer.profile.v1 or legacy macwall.perf.profile.v1).",
    )
    parser.add_argument("command", help="subcommand: summarize | encoders")
    parser.add_argument("profile", help="path to a profile-*.json written by macwall_observer (or legacy macwall_perf)")
    parser.add_argument("--top", type=int, default=25, help="number of encoder groups to show (0 = all, default 25)")
    parser.add_argument("--json", action="store_true", help="print the summary as JSON")
    parser.add_argument("--match", default=None,
                        help="encoders: pipeline-name or label substring to look for (e.g. computeLuminance)")
    parser.add_argument("--limit", type=int, default=3, help="encoders: instances to print (default 3)")
    args = parser.parse_args(argv)

    if args.command not in ("summarize", "encoders"):
        parser.error(f"unknown command {args.command!r} (expected 'summarize' or 'encoders')")
    if args.command == "encoders" and not args.match:
        parser.error("encoders needs --match")

    try:
        profile = load_profile(args.profile)
    except ProfileError as exc:
        print(f"perf_passes: {exc}", file=sys.stderr)
        return 2

    if args.command == "encoders":
        rows = find_encoders(profile, args.match)
        if args.json:
            print(json.dumps(rows, indent=2))
        else:
            sys.stdout.write(format_encoders(rows, args.match, max(1, args.limit)))
        return 0

    summary = summarize(profile, top=args.top)
    if args.json:
        print(json.dumps(summary, indent=2))
    else:
        sys.stdout.write(format_summary(summary, args.profile))
    return 0


if __name__ == "__main__":
    sys.exit(main())
