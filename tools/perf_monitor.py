#!/usr/bin/env python3
"""Sudoless power/clock telemetry recorder and summarizer for Apple Silicon macOS.

    python3 tools/perf_monitor.py probe
    python3 tools/perf_monitor.py record [--interval 1.0] [--duration SEC] [--out PATH]
    python3 tools/perf_monitor.py stop
    python3 tools/perf_monitor.py status
    python3 tools/perf_monitor.py summarize PATH [--from ISO] [--to ISO] [--json]

Every subcommand takes `--pidfile PATH` (except `summarize`) for the recorder
pidfile, default <repo>/out/perf/monitor/recording.pid.

Only the Python standard library and ctypes are used. Nothing here needs root,
an entitlement, or a helper process: the data comes from IOReport
(`/usr/lib/libIOReport.dylib`), the IOKit registry, IOHID, Darwin notifications
and libproc, all read-only. No game process is launched, signalled or inspected
for anything but its published per-process CPU/RSS counters.

Sources and units
-----------------

IOReport subscriptions are created once and only the channels listed below are
subscribed (the raw `Energy Model` group has ~160 channels on an M1 Max; they
are filtered out of the channel dictionary before subscribing so each sample
costs a delta over ~23 channels instead of 183):

* `gpu.pstate_residency` - `GPU Stats` / `GPU Performance States` / `GPUPH`,
  unit `24Mticks` (a fixed 24 MHz tick counter). The per-sample sample delta
  gives per-state residency; fractions are residency / total residency, over
  all states including `OFF`, so they sum to 1. `active_mhz` weights the active
  P-states by those fractions.
* `gpu.power_w` - `Energy Model` / `GPU Energy`, unit `nJ` (mJ/uJ/nJ are all
  scaled from their unit label). `power_w = delta / dt / scale`, so a gated or
  missing channel becomes null, never a fake 0 W.
* `gpu.throttle` - `GPU Stats` / `GPU Throttler Counters`: per-sample deltas of
  each counter. Keys are channel names with the `Throttle Counter ` prefix and
  surrounding whitespace stripped, e.g. `{"Total": 0, "HWPI": 0, ...}`.
* `cpu.clusters` - `CPU Stats` / `CPU Core Performance States`: for each
  `ECPU*` / `PCPU*` core channel the non-IDLE share (`1 - IDLE - OFF`), averaged
  per cluster.
* `temps_c` - IOHID services matching `{PrimaryUsagePage: 0xff00,
  PrimaryUsage: 0x0005}` queried for event type 15 at field `15 << 16`. Readings
  below 10 C or above 150 C (and non-finite ones) are dropped. `max` is over
  every valid reading, `gpu_max` over products whose name contains "GPU",
  `soc_max` over the PMU/SoC-class ones (`PMU t*`, `soc*`, `*cpu*`, `pacc*`,
  `eacc*`); `n` is the number of valid readings. On M1-generation chips no
  HID service is named after the GPU (the die sensors are `PMU tdie*` /
  `PMU tdev*`), so `gpu_max` is null there and `soc_max` is the die reading
  to watch for throttling.
* `thermal_pressure` - Darwin notification
  `com.apple.system.thermalpressurelevel` (`notify_register_check` once,
  `notify_get_state` per sample): 0 Nominal, 1 Moderate, 2 Heavy, 3 Trapping,
  4 Sleeping. Raw integer, no interpretation added.
* `fans` - AppleSMC through `IOServiceOpen` + `IOConnectCallStructMethod`
  selector 2 with the `KeyData` struct (only read operations: `data8 = 9` key
  info and `data8 = 5` read value; nothing is ever written). `FNum` gives the
  fan count, `F<i>Ac` the actual RPM, `F<i>Mx` the rated maximum and `F0Tg` the
  target. Numeric values are decoded like macmon's `smc_numeric_value`
  (`flt ` little-endian float, `fpe2` 14.2 fixed point, `ui8`/`ui16`/`ui32`).
  `fans` is `{"rpm": [int, ...], "max_rpm": [int|null, ...]}` with one entry
  per readable fan, or null when SMC is unavailable / `FNum` fails / no fan
  RPM can be read.
* `gpu.util_device` / `util_renderer` / `util_tiler` - IOKit
  `AGXAccelerator` `PerformanceStatistics` ("Device/Renderer/Tiler Utilization
  %"), read via `IORegistryEntryCreateCFProperty` (no subprocess).
* `game` - `Cyberpunk2077` located by `proc_listallpids` + `proc_pidpath`
  (fallback `pgrep -x`). `cpu_pct` is 100 * (delta of
  `PROC_PIDTASKINFO.pti_total_user + pti_total_system`, converted from mach
  absolute ticks with `mach_timebase_info`) / dt, so it can exceed 100 for a
  multi-threaded process. `rss_mb` is `pti_resident_size / 1 MiB`. `threads`
  is the top 8 by CPU from libproc (`proc_pidinfo` `PROC_PIDLISTTHREADS` then
  `PROC_PIDTHREADINFO` per thread id): `{"name", "cpu_pct", "tid"}`. `name` is
  `pth_name` ("" when the thread has no name), and `cpu_pct` is 100 * (delta of
  `pth_user_time + pth_system_time`, which libproc reports in nanoseconds) / dt,
  keyed by thread id; a thread seen for the first time reports 0.0. Same-user
  processes read without root. If libproc is denied, the sampler falls back to
  `ps -M -p PID` (`{"name", "cpu_pct", "tid": null}`), which is the previous
  instantaneous figure with no names on macOS 27, and says so once on stderr.

CPU/DRAM energy is deliberately absent: on macOS 27 the Energy Model CPU/ANE/
DRAM counters enumerate but read 0 unless the caller holds
`com.apple.private.pmgr.nrg.reporting` (verified on this host, see
private/perf-research/plugin-C-telemetry.report.md). Reporting those zeros as
power would be a lie, so they are omitted from the sample schema; `probe`
prints a `cpu_energy` row that says so.

GPU frequency table and the ambiguity rule
------------------------------------------

`active_mhz` needs the GPU DVFS table. It is read once from the IOKit
`AppleARMIODevice` node named `pmgr` (key `voltage-states9`, falling back to
`voltage-states9-sram`), decoded as little-endian `(uint32 freq_Hz, uint32 mV)`
pairs with zero-frequency entries skipped (M1 Max: 388.8, 486, 648, 777.6, 972,
1296 MHz).

GPUPH exposes P1..P15 on this machine while the table has 6 non-zero entries.
The P-state index space is not documented; the established convention (macmon,
`calc_freq_from_residencies` in src/metrics.rs, MIT) maps the first n active
states P1..Pn onto the n table frequencies in ascending order, so on M1 Max
P1..P6 = 388.8 .. 1296 MHz and P7..P15 are unmapped. That convention is used
here with a guard instead of a guess: `active_mhz = sum(frac[P_i] * MHz_i)` is
emitted only while every active state with non-zero residency is mapped; a
sample with any residency in an unmapped state (P7..P15 here) gets
`active_mhz: null`, so a wrong convention shows up as nulls, never as a wrong
number. Residencies and state names are always recorded. With no frequency
table at all, `active_mhz` is null and `probe` reports the
`gpu_freq_mapping` row as unavailable.

Sample record (JSONL, one object per line, flushed per sample)
--------------------------------------------------------------

All keys are always present; a source that did not work is null:

    {"t": epoch float, "iso": local ISO-8601, "dt": seconds since previous sample,
     "thermal_pressure": int|null,
     "gpu": {"util_device": int|null, "util_renderer": int|null,
             "util_tiler": int|null,
             "pstate_residency": {"OFF": frac, "P1": frac, ...}|null,
             "active_mhz": float|null,
             "power_w": float|null,
             "throttle": {"<counter>": delta, ...}|null},
     "temps_c": {"max": float|null, "gpu_max": float|null,
                 "soc_max": float|null, "n": int},
     "fans": {"rpm": [int, ...], "max_rpm": [int|null, ...]}|null,
     "cpu": {"clusters": {"ECPU": {"active_frac": float|null},
                          "PCPU": {"active_frac": float|null}}},
     "game": {"pid": int|null, "cpu_pct": float|null, "rss_mb": float|null,
              "threads": [{"name": str, "cpu_pct": float, "tid": int|null}]|null}}

`record` primes the subscriptions once, then emits one sample per interval
(`dt = t_now - t_prev` from the monotonic clock, so the first sample already has
a real delta). A source that fails is reported once on stderr and then simply
stays null; it never aborts the recorder. Two sources are refreshed on a slower
cadence than the record and the last reading is repeated in between: `temps_c`
every 10 s (one IOHID sweep over ~64 services costs ~6 ms CPU / ~80 ms wall, so
a 1 Hz sweep would triple the recorder's CPU), and the `Cyberpunk2077` lookup
every 5 s while no game process is found. The GPU PMU can also coalesce the
first interval after a subscription is created: that one sample carries
`pstate_residency: null` and the next one is whole.

Measured cost on the M1 Max host (macOS 27.2 / 26B123, 10 cores), recorder alone at
`--interval 1.0`: ~11 ms CPU per sample, ~1.1 % of one core by `ps` (~0.11 % of
the machine). ~7-8 ms of that is `IOReportCreateSamples` itself (the API's
floor: 5 ms with 2 channels, 6.5 ms with 23, so subscribing fewer channels buys
little), the rest is delta extraction (~0.4 ms), the throttled temperature
sweep (~0.6 ms amortised), the 5 s game scan (~0.4 ms amortised) and Python
glue. A 2 s interval roughly halves it. Recorder memory is flat (~33 MB RSS,
all CF objects released per tick and in `close()`).

File is opened in append mode, so
re-recording into an explicit `--out` keeps earlier samples. The pidfile
(default out/perf/monitor/recording.pid) holds
`{"pid": ..., "out": ..., "started": ...}`, is written atomically, and is
removed on exit including SIGINT/SIGTERM. `record` refuses (exit 2) while a
live recorder pidfile exists; a stale one (dead pid, or a pid that is no longer
perf_monitor.py) is removed with a note on stderr.

Exit codes: 0 ok (probe: core sources work; record: clean stop, also on signal;
status: recorder running; stop: stopped), 1 error (probe: a core source is
unavailable; status: no recorder; stop: no recorder or still running after
5 s; summarize: nothing to summarize), 2 refused (live pidfile).

Join with perf_bench (recommended, not wired up here)
-----------------------------------------------------

`summarize_window(samples, start_epoch, end_epoch)` is the importable join
point; it takes parsed JSONL records (e.g. from `load_samples(path)`) plus an
epoch window and returns a JSON-serialisable dict, so a later `perf_bench.py`
change can attach it to a benchmark run without spawning this tool:

    import perf_monitor as PM
    samples, skipped = PM.load_samples(monitor_jsonl)
    window = PM.summarize_window(samples, run_start_epoch, run_end_epoch)
    state["perf"]["monitor"] = window

The natural window for a benchmark run is the wall-clock span of its
frames.csv (first/last frame timestamp mapped to epoch), not the run id's
second-resolution name, and the recorder should be started before the run and
stopped after it so the window has samples on both edges. `perf_bench.py`
should stay read-only about recordings: it only reads out/perf/monitor/*.jsonl.
"""

from __future__ import annotations

import argparse
import ctypes
import datetime
import json
import math
import os
import re
import select
import signal
import struct
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HERE = os.path.dirname(os.path.abspath(__file__))
REPO_ROOT = os.path.dirname(HERE)

DEFAULT_MONITOR_DIR = os.path.join(REPO_ROOT, "out", "perf", "monitor")
DEFAULT_PIDFILE = os.path.join(DEFAULT_MONITOR_DIR, "recording.pid")

GAME_PROCESS = "Cyberpunk2077"
MONITOR_MARKER = "perf_monitor.py"

# Plugin files live in the observer folder; old perf folder data stays readable.
PLUGIN_DIR_RELS = ("red4ext/plugins/macwall_observer", "red4ext/plugins/macwall_perf")
LIVE_SCHEMAS = ("macwall.observer.live.v1", "macwall.perf.live.v1")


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


def live_schema_supported(schema):
    """True for both the observer and the legacy perf live.json schema strings."""
    return schema in LIVE_SCHEMAS

GPU_IDLE_STATES = ("OFF",)
CPU_IDLE_STATES = ("IDLE", "OFF")
THREAD_TOP_N = 8
GAME_SCAN_INTERVAL_S = 5.0
STOP_WAIT_S = 5.0
PROBE_SETTLE_S = 0.5
# A full IOHID temperature sweep costs ~6 ms CPU / ~80 ms wall, so readings are
# refreshed at most this often and reused in between.
TEMP_REFRESH_S = 10.0
TEMP_MIN_C = 10.0
TEMP_MAX_C = 150.0

# IOReport "24Mticks" is a fixed 24 MHz tick counter: ticks / 24e6 = seconds.
TICK_HZ = 24e6
# Energy unit label -> divisor that turns the delta into joules.
ENERGY_DIVISORS = {"nJ": 1e9, "uJ": 1e6, "mJ": 1e3}

# Only these groups/subgroups are subscribed, and inside them only the channels
# channel_selected() keeps.
IOREPORT_GROUPS = (
    ("GPU Stats", "GPU Performance States"),
    ("Energy Model", None),
    ("GPU Stats", "GPU Throttler Counters"),
    ("CPU Stats", "CPU Core Performance States"),
)

FREQ_TABLE_KEYS = ("voltage-states9", "voltage-states9-sram")

CF_PATH = "/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation"
IOKIT_PATH = "/System/Library/Frameworks/IOKit.framework/IOKit"
IOREPORT_PATH = "/usr/lib/libIOReport.dylib"
NOTIFY_PATH = "/usr/lib/system/libsystem_notify.dylib"
LIBPROC_PATH = "/usr/lib/libproc.dylib"
LIBSYSTEM_PATH = "/usr/lib/libSystem.B.dylib"

CF_UTF8 = 0x08000100
K_CF_NUMBER_SINT64 = 4
K_CF_NUMBER_DOUBLE = 13
K_CF_PROPERTY_LIST_MUTABLE_CONTAINERS = 1
K_IO_MAIN_PORT_DEFAULT = 0
K_IOHID_EVENT_TYPE_TEMPERATURE = 15
K_IOHID_TEMPERATURE_PAGE = 0xFF00
K_IOHID_TEMPERATURE_USAGE = 0x0005
PROC_PIDTASKINFO = 4
PROC_TASKINFO_SIZE = 96  # 6 * uint64 + 12 * int32
PROC_PIDLISTTHREADS = 6
PROC_PIDTHREADINFO = 5
PROC_THREADINFO_SIZE = 112  # 2 * uint64 + 8 * int32 + char[64]
PROC_THREADINFO_NAME_OFFSET = 48
SMC_SELECTOR = 2
SMC_CMD_READ_KEY_INFO = 9
SMC_CMD_READ_VALUE = 5
SMC_RESULT_OK = 0
SMC_RESULT_KEY_NOT_FOUND = 132
SMC_KEY_DATA_BYTES = 32
SMC_FAN_COUNT_KEY = "FNum"
SMC_FAN_TARGET_KEY = "F0Tg"
SMC_MAX_FAN_RPM = 100000.0

THERMAL_NOTIFICATION = b"com.apple.system.thermalpressurelevel"

SAMPLE_KEYS = ("t", "iso", "dt", "thermal_pressure", "gpu", "temps_c", "cpu",
               "fans", "game")
GPU_KEYS = ("util_device", "util_renderer", "util_tiler", "pstate_residency",
            "active_mhz", "power_w", "throttle")
TEMPS_KEYS = ("max", "gpu_max", "soc_max", "n")
FANS_KEYS = ("rpm", "max_rpm")
CPU_CLUSTERS = ("ECPU", "PCPU")
GAME_KEYS = ("pid", "cpu_pct", "rss_mb", "threads")

# Probe rows in display order. cpu_energy is probe-only (gated on macOS 27);
# gpu_freq_mapping is the ambiguity verdict for the P-state -> MHz mapping.
SOURCE_NAMES = (
    "thermal_pressure",
    "gpu_pstates",
    "gpu_energy",
    "gpu_throttler",
    "cpu_pstates",
    "cpu_energy",
    "gpu_util",
    "gpu_freq_table",
    "gpu_freq_mapping",
    "temps",
    "fans",
    "game_process",
    "game_threads",
)

CORE_SOURCES = ("thermal_pressure", "gpu_pstates", "gpu_energy")

_PSTATE_RE = re.compile(r"^P(\d+)$")


class PerfError(Exception):
    """A plain failure: printed as an error, exit 1."""


class Refusal(Exception):
    """A deliberate refusal: printed as a refusal, exit 2."""


# --------------------------------------------------------------------------- #
# small helpers
# --------------------------------------------------------------------------- #

def _abs(path: str) -> str:
    return os.path.abspath(os.path.expanduser(path))


def _display_path(path) -> str:
    """Repo-relative posix path when inside the repo, absolute otherwise."""
    p = os.path.abspath(str(path))
    try:
        rel = os.path.relpath(p, REPO_ROOT)
    except ValueError:
        return p
    if rel == os.pardir or rel.startswith(os.pardir + os.sep):
        return p
    return rel.replace(os.sep, "/")


def _local_now_iso(epoch=None) -> str:
    if epoch is None:
        moment = datetime.datetime.now().astimezone()
    else:
        moment = datetime.datetime.fromtimestamp(float(epoch)).astimezone()
    return moment.isoformat(timespec="milliseconds")


def _parse_iso_epoch(text: str) -> float:
    """Parse an ISO-8601 timestamp to epoch seconds; naive values are local time."""
    value = str(text).strip()
    if value.endswith(("Z", "z")):
        value = value[:-1] + "+00:00"
    try:
        moment = datetime.datetime.fromisoformat(value)
    except ValueError as exc:
        raise PerfError(f"not an ISO-8601 timestamp: {text!r}") from exc
    if moment.tzinfo is None:
        moment = moment.astimezone()
    return moment.timestamp()


def _print_table(headers, rows, aligns=None) -> None:
    """Left/right aligned plain text table (no borders, script friendly)."""
    aligns = aligns or ["l"] * len(headers)
    widths = [len(str(h)) for h in headers]
    for row in rows:
        for i, cell in enumerate(row):
            widths[i] = max(widths[i], len(str(cell)))

    def line(cells):
        out = []
        for i, cell in enumerate(cells):
            text = str(cell)
            out.append(text.rjust(widths[i]) if aligns[i] == "r" else text.ljust(widths[i]))
        return "  ".join(out).rstrip()

    print(line(headers))
    print(line(["-" * w for w in widths]))
    for row in rows:
        print(line(row))


def write_atomic(path, data: bytes, mode=None) -> None:
    """Write bytes via a temp file in the same dir, fsync, then os.replace."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix="." + path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        if mode is not None:
            os.chmod(tmp, mode)
        elif path.exists():
            os.chmod(tmp, os.stat(path).st_mode & 0o7777)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    try:
        dir_fd = os.open(str(path.parent), os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    except OSError:
        pass


# --------------------------------------------------------------------------- #
# pure math shared by the sampler and the summarizer
# --------------------------------------------------------------------------- #

def residency_fractions(residencies) -> dict | None:
    """Normalise raw per-state residencies (ticks) to fractions of their total.

    Zero/negative totals and empty input give None. Fractions keep the order of
    the input mapping and are rounded to 6 decimal places in the sample record.
    """
    if not residencies:
        return None
    total = sum(int(v) for v in residencies.values() if v and v > 0)
    if total <= 0:
        return None
    out = {}
    for name, ticks in residencies.items():
        value = ticks if ticks and ticks > 0 else 0
        out[str(name)] = round(value / total, 6)
    return out


def active_mhz(fractions, mapping) -> float | None:
    """Residency-weighted average MHz over active states, or None if unweighted-able.

    States in GPU_IDLE_STATES are skipped (they contribute 0 MHz). If any
    active state with non-zero residency is missing from `mapping`, the result
    is None: an unknown frequency is never guessed as 0 or as a neighbour.
    """
    if not fractions or not mapping:
        return None
    total = 0.0
    for state, frac in fractions.items():
        if not frac or frac <= 0:
            continue
        if state in GPU_IDLE_STATES:
            continue
        mhz = mapping.get(state)
        if mhz is None:
            return None
        total += float(frac) * float(mhz)
    return total


def decode_voltage_states(blob: bytes) -> list:
    """Decode a pmgr `voltage-statesN` blob into ascending MHz values.

    The blob is a little-endian array of (uint32 frequency_Hz, uint32 mV)
    pairs. Zero frequencies are skipped, trailing partial pairs are ignored,
    and the remaining frequencies are converted to MHz and sorted ascending.
    """
    if not blob:
        return []
    freqs = []
    usable = len(blob) - (len(blob) % 8)
    for offset in range(0, usable, 8):
        freq_hz, _millivolts = struct.unpack_from("<II", blob, offset)
        if freq_hz <= 0:
            continue
        freqs.append(round(freq_hz / 1e6, 3))
    freqs.sort()
    return freqs


def pstate_names(state_names) -> list:
    """The `P<n>` state names from `state_names`, ordered by n."""
    found = []
    for name in state_names:
        match = _PSTATE_RE.match(str(name))
        if match:
            found.append((int(match.group(1)), str(name)))
    found.sort()
    return [name for _index, name in found]


def map_pstate_frequencies(state_names, freqs_mhz) -> dict | None:
    """Map GPU P-state names onto frequencies, or None when that is impossible.

    P1..Pn map onto the n ascending table frequencies (macmon's convention).
    When there are more states than frequencies (M1 Max: P1..P15 vs 6) only the
    first n states are mapped; `active_mhz` returns None for any sample with
    residency in an unmapped state, so the convention is checked on every
    sample. Fewer states than frequencies cannot be mapped and returns None.
    """
    states = pstate_names(state_names)
    freqs = sorted(float(f) for f in (freqs_mhz or []) if f and f > 0)
    if not states or not freqs or len(states) < len(freqs):
        return None
    return dict(zip(states[:len(freqs)], freqs))


def channel_selected(group: str, subgroup: str, name: str) -> bool:
    """True when an IOReport channel is one the monitor subscribes to."""
    if group == "GPU Stats" and subgroup == "GPU Performance States":
        return name == "GPUPH"
    if group == "Energy Model":
        return name in ("GPU Energy", "CPU Energy")
    if group == "GPU Stats" and subgroup == "GPU Throttler Counters":
        return True
    if group == "CPU Stats" and subgroup == "CPU Core Performance States":
        return name.startswith("ECPU") or name.startswith("PCPU")
    return False


def throttle_key(channel_name: str) -> str:
    """Normalise a throttler channel name to a sample key."""
    name = str(channel_name).strip()
    prefix = "Throttle Counter "
    if name.startswith(prefix):
        name = name[len(prefix):].strip()
    return name


def cluster_of(core_channel: str) -> str | None:
    if core_channel.startswith("ECPU"):
        return "ECPU"
    if core_channel.startswith("PCPU"):
        return "PCPU"
    return None


def core_active_fraction(fractions) -> float | None:
    """Non-IDLE share of a CPU core's residency fractions (0..1)."""
    if not fractions:
        return None
    idle = 0.0
    for state in CPU_IDLE_STATES:
        idle += float(fractions.get(state, 0.0) or 0.0)
    return max(0.0, min(1.0, 1.0 - idle))


def is_gpu_sensor(product: str) -> bool:
    return "gpu" in str(product).lower()


def is_soc_sensor(product: str) -> bool:
    low = str(product).lower()
    if "gpu" in low:
        return False
    return ("pmu t" in low) or low.startswith("soc") or "cpu" in low \
        or "pacc" in low or "eacc" in low


def temp_plausible(value) -> bool:
    """Temperature readings outside 10..150 C (and non-finite ones) are bogus."""
    try:
        celsius = float(value)
    except (TypeError, ValueError):
        return False
    return math.isfinite(celsius) and TEMP_MIN_C <= celsius <= TEMP_MAX_C


def ticks_to_seconds(ticks, numer, denom) -> float:
    """Convert mach absolute time ticks to seconds with a mach_timebase_info."""
    if not numer or not denom:
        return 0.0
    return float(ticks) * float(numer) / float(denom) / 1e9


def tick_rate_matches(total_ticks, dt, tick_hz=TICK_HZ, tolerance=0.2) -> bool:
    """True when a 24Mticks total agrees with the wall interval `dt` (within 20%).

    A GPU P-state delta over `dt` seconds should sum to about dt * 24e6 ticks;
    a wider gap means the tick source stalled or samples were coalesced.
    """
    if not dt or dt <= 0:
        return True
    if total_ticks <= 0:
        return False
    expected = float(dt) * float(tick_hz)
    return abs(float(total_ticks) - expected) <= tolerance * expected

# --------------------------------------------------------------------------- #
# libproc thread and AppleSMC fan decoding
# --------------------------------------------------------------------------- #

def parse_proc_threadinfo(blob: bytes) -> dict | None:
    """Decode a `struct proc_threadinfo` blob from PROC_PIDTHREADINFO.

    Returns {"user_time", "system_time", "total_time", "cpu_usage", "name"}
    where the times are the raw libproc nanoseconds (pth_user_time and
    pth_system_time) and name is pth_name[64] up to the first NUL. None for a
    short or non-bytes blob.
    """
    if not isinstance(blob, (bytes, bytearray)) or len(blob) < PROC_THREADINFO_SIZE:
        return None
    raw = bytes(blob[:PROC_THREADINFO_SIZE])
    user_time, system_time = struct.unpack_from("<QQ", raw, 0)
    cpu_usage = struct.unpack_from("<i", raw, 16)[0]
    name_raw = raw[PROC_THREADINFO_NAME_OFFSET:PROC_THREADINFO_SIZE].split(b"\0", 1)[0]
    return {
        "user_time": int(user_time),
        "system_time": int(system_time),
        "total_time": int(user_time + system_time),
        "cpu_usage": int(cpu_usage),
        "name": name_raw.decode("utf-8", "replace"),
    }


def thread_cpu_records(previous, current, dt, limit=None):
    """Per-thread CPU% from (tid, total_ns, name) readings and prior totals.

    `previous` maps tid -> total_ns from the last sample. A tid not in previous
    starts at 0.0%; deltas are nanoseconds over `dt` seconds times 100, so
    multi-threaded values can sum above 100. Returns (records, new_previous);
    records are {"name", "cpu_pct", "tid"} sorted by CPU descending and capped
    at `limit` when given, while new_previous keeps every current tid.
    """
    new_previous = {}
    records = []
    for tid, total, name in current:
        tid_int = int(tid)
        total_int = int(total)
        new_previous[tid_int] = total_int
        prior = previous.get(tid_int) if isinstance(previous, dict) else None
        if prior is None or not dt or dt <= 0:
            pct = 0.0
        else:
            delta = total_int - int(prior)
            if delta < 0:
                delta = 0
            pct = (delta / 1e9) / float(dt) * 100.0
        records.append({
            "name": str(name),
            "cpu_pct": round(pct, 2),
            "tid": tid_int,
        })
    records.sort(key=lambda row: (-row["cpu_pct"], row["name"], row["tid"]))
    if limit is not None:
        records = records[:max(0, int(limit))]
    return records, new_previous


def parse_smc_key(key: str) -> int:
    """FourCC SMC key string -> big-endian u32 (the KeyData.key value)."""
    if not isinstance(key, str) or len(key) != 4:
        raise ValueError(f"SMC key must be 4 characters: {key!r}")
    try:
        data = key.encode("ascii")
    except UnicodeEncodeError as exc:
        raise ValueError(f"SMC key must be ASCII: {key!r}") from exc
    return int.from_bytes(data, "big")


def decode_smc_numeric(data, unit: str) -> float | None:
    """Decode SMC bytes and data type like macmon's smc_numeric_value."""
    if not isinstance(data, (bytes, bytearray)):
        return None
    raw = bytes(data)
    if unit == "flt ":
        return struct.unpack("<f", raw)[0] if len(raw) == 4 else None
    if unit == "fpe2":
        if len(raw) < 2:
            return None
        return float((raw[0] << 6) | (raw[1] >> 2))
    if unit == "ui8 ":
        return float(raw[0]) if len(raw) >= 1 else None
    if unit == "ui16":
        return float(int.from_bytes(raw[:2], "big")) if len(raw) >= 2 else None
    if unit == "ui32":
        return float(int.from_bytes(raw[:4], "big")) if len(raw) >= 4 else None
    return None


def decode_fan_rpm(data, unit: str) -> int | None:
    """Numeric SMC fan reading in RPM (0..100000, truncated to int)."""
    value = decode_smc_numeric(data, unit)
    if value is None or not math.isfinite(value):
        return None
    if value < 0.0 or value > SMC_MAX_FAN_RPM:
        return None
    return int(value)


# --------------------------------------------------------------------------- #
# sample schema
# --------------------------------------------------------------------------- #

def build_sample(t, iso, dt, thermal_pressure=None, gpu=None, temps_c=None,
                 cpu=None, game=None, fans=None) -> dict:
    """Assemble one sample record with every key present (missing -> null)."""
    gpu_in = gpu or {}
    gpu_out = {key: gpu_in.get(key) for key in GPU_KEYS}
    temps_in = temps_c or {}
    temps_out = {key: temps_in.get(key) for key in TEMPS_KEYS}
    if temps_out["n"] is None:
        temps_out["n"] = 0
    clusters_in = (cpu or {}).get("clusters") or {}
    clusters_out = {}
    for cluster in CPU_CLUSTERS:
        entry = clusters_in.get(cluster) or {}
        clusters_out[cluster] = {"active_frac": entry.get("active_frac")}
    game_in = game or {}
    game_out = {key: game_in.get(key) for key in GAME_KEYS}
    if not fans:
        fans_out = None
    else:
        fans_out = {key: fans.get(key) for key in FANS_KEYS}
    return {
        "t": float(t),
        "iso": str(iso),
        "dt": round(float(dt), 4),
        "thermal_pressure": thermal_pressure,
        "gpu": gpu_out,
        "temps_c": temps_out,
        "cpu": {"clusters": clusters_out},
        "fans": fans_out,
        "game": game_out,
    }


def sample_to_line(sample: dict) -> str:
    """Serialise one sample as a single compact JSON line (no newline)."""
    return json.dumps(sample, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def load_samples(path):
    """Read a JSONL recording; returns (samples, skipped_line_count)."""
    samples = []
    skipped = 0
    with open(path, "r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                doc = json.loads(line)
            except ValueError:
                skipped += 1
                continue
            if isinstance(doc, dict) and isinstance(doc.get("t"), (int, float)):
                samples.append(doc)
            else:
                skipped += 1
    return samples, skipped


def sample_schema_problems(sample: dict) -> list:
    """List schema violations in a sample record (empty list when conformant)."""
    problems = []
    if not isinstance(sample, dict):
        return ["sample is not a JSON object"]
    for key in SAMPLE_KEYS:
        if key not in sample:
            problems.append(f"missing key: {key}")
    gpu = sample.get("gpu")
    if not isinstance(gpu, dict):
        problems.append("gpu is not an object")
    else:
        for key in GPU_KEYS:
            if key not in gpu:
                problems.append(f"missing key: gpu.{key}")
    temps = sample.get("temps_c")
    if not isinstance(temps, dict):
        problems.append("temps_c is not an object")
    else:
        for key in TEMPS_KEYS:
            if key not in temps:
                problems.append(f"missing key: temps_c.{key}")
    fans = sample.get("fans")
    if fans is not None:
        if not isinstance(fans, dict):
            problems.append("fans is not an object or null")
        else:
            for key in FANS_KEYS:
                if key not in fans:
                    problems.append(f"missing key: fans.{key}")
                elif not isinstance(fans[key], list):
                    problems.append(f"fans.{key} is not a list")
            rpm_list = fans.get("rpm")
            max_list = fans.get("max_rpm")
            if isinstance(rpm_list, list) and isinstance(max_list, list):
                if len(rpm_list) != len(max_list):
                    problems.append("fans.rpm and fans.max_rpm differ in length")
                for value in rpm_list:
                    if not isinstance(value, (int, float)) or isinstance(value, bool):
                        problems.append("fans.rpm contains a non-number")
                        break
                for value in max_list:
                    if value is not None and (
                            not isinstance(value, (int, float)) or isinstance(value, bool)):
                        problems.append("fans.max_rpm contains a non-number")
                        break
    cpu = sample.get("cpu")
    clusters = cpu.get("clusters") if isinstance(cpu, dict) else None
    if not isinstance(clusters, dict):
        problems.append("cpu.clusters is not an object")
    else:
        for cluster in CPU_CLUSTERS:
            entry = clusters.get(cluster)
            if not isinstance(entry, dict) or "active_frac" not in entry:
                problems.append(f"missing key: cpu.clusters.{cluster}.active_frac")
    game = sample.get("game")
    if not isinstance(game, dict):
        problems.append("game is not an object")
    else:
        for key in GAME_KEYS:
            if key not in game:
                problems.append(f"missing key: game.{key}")
    return problems


# --------------------------------------------------------------------------- #
# summarize_window: the importable join point
# --------------------------------------------------------------------------- #

def _sample_dt(sample) -> float:
    dt = sample.get("dt")
    if isinstance(dt, (int, float)) and not isinstance(dt, bool) and dt > 0:
        return float(dt)
    return 0.0


def _weighted_mean(pairs):
    """pairs: [(value, weight)]. Falls back to a plain mean with no weights."""
    pairs = [(v, w) for v, w in pairs if isinstance(v, (int, float)) and not isinstance(v, bool)]
    if not pairs:
        return None
    total_weight = sum(w for _v, w in pairs if w > 0)
    if total_weight <= 0:
        return sum(v for v, _w in pairs) / len(pairs)
    return sum(v * max(w, 0.0) for v, w in pairs) / total_weight


def _max_or_none(values):
    values = [v for v in values if isinstance(v, (int, float)) and not isinstance(v, bool)]
    return max(values) if values else None


def _round_or_none(value, digits):
    return None if value is None else round(float(value), digits)


def summarize_window(samples, start_epoch=None, end_epoch=None) -> dict:
    """Aggregate samples inside [start_epoch, end_epoch] into one summary dict.

    `samples` is an iterable of parsed sample records; either bound may be None
    for an open window. Each sample's `dt` is the interval it stands for, so
    means are time-weighted by `dt` and P-state shares are shares of that time.

    Returned keys (all JSON-serialisable, None where the data is missing):
    samples, start, end (iso of first/last sample), start_epoch, end_epoch,
    duration_s, dt_mean, gpu_power_w{mean,max,n}, gpu_util_device{mean,max},
    pstate_time_share, pstate_share (share of active time per active state),
    top_pstate, top_pstate_share, gpu_active_share, active_mhz_mean,
    temps_c{max,gpu_max,soc_max}, thermal_pressure_max, thermal_pressure_counts,
    throttle_deltas, fans{rpm_mean,rpm_max,pct_of_max_mean,pct_of_max_max,n},
    game_cpu_pct{mean,max,n}, game_rss_mb_max,
    game_present_share, cpu_cluster_active_frac{ECPU,PCPU}.

    `pstate_time_share` is the fraction of total time per state (OFF included,
    sums to 1); `pstate_share` and `top_pstate_share` are shares of GPU-active
    time only. `active_mhz_mean` is weighted by GPU-active time and only over
    samples that carried an `active_mhz` (null when the mapping is ambiguous).
    """
    selected = []
    for sample in samples or ():
        if not isinstance(sample, dict):
            continue
        t = sample.get("t")
        if not isinstance(t, (int, float)) or isinstance(t, bool):
            continue
        if start_epoch is not None and t < start_epoch:
            continue
        if end_epoch is not None and t > end_epoch:
            continue
        selected.append(sample)

    summary = {
        "samples": len(selected),
        "start": None,
        "end": None,
        "start_epoch": None,
        "end_epoch": None,
        "duration_s": 0.0,
        "dt_mean": None,
        "gpu_power_w": {"mean": None, "max": None, "n": 0},
        "gpu_util_device": {"mean": None, "max": None},
        "pstate_time_share": None,
        "pstate_share": None,
        "top_pstate": None,
        "top_pstate_share": None,
        "gpu_active_share": None,
        "active_mhz_mean": None,
        "temps_c": {"max": None, "gpu_max": None, "soc_max": None},
        "thermal_pressure_max": None,
        "thermal_pressure_counts": {},
        "throttle_deltas": None,
        "fans": {"rpm_mean": None, "rpm_max": None,
                 "pct_of_max_mean": None, "pct_of_max_max": None, "n": 0},
        "game_cpu_pct": {"mean": None, "max": None, "n": 0},
        "game_rss_mb_max": None,
        "game_present_share": None,
        "cpu_cluster_active_frac": {cluster: None for cluster in CPU_CLUSTERS},
    }
    if not selected:
        return summary

    summary["start"] = selected[0].get("iso")
    summary["end"] = selected[-1].get("iso")
    summary["start_epoch"] = selected[0].get("t")
    summary["end_epoch"] = selected[-1].get("t")

    dts = [_sample_dt(s) for s in selected]
    summary["duration_s"] = round(sum(dts), 4)
    summary["dt_mean"] = _round_or_none(_weighted_mean([(d, 1.0) for d in dts]), 4)

    power_pairs = []
    power_values = []
    util_pairs = []
    util_values = []
    mhz_pairs = []
    temp_max = []
    temp_gpu = []
    temp_soc = []
    thermal = []
    thermal_counts = {}
    throttle_sums = {}
    throttle_seen = False
    fan_pairs = []
    fan_values = []
    fan_pct_pairs = []
    fan_pct_values = []
    cpu_pairs = []
    cpu_values = []
    rss_values = []
    game_cpu_pairs = []
    present_weight = 0.0
    present_total = 0.0
    total_state_time = 0.0
    total_active_time = 0.0
    state_time = {}
    active_state_time = {}

    for sample, dt in zip(selected, dts):
        weight = dt if dt > 0 else 1.0
        gpu = sample.get("gpu") if isinstance(sample.get("gpu"), dict) else {}
        power = gpu.get("power_w")
        if isinstance(power, (int, float)) and not isinstance(power, bool):
            power_pairs.append((float(power), weight))
            power_values.append(float(power))
        device = gpu.get("util_device")
        if isinstance(device, (int, float)) and not isinstance(device, bool):
            util_pairs.append((float(device), weight))
            util_values.append(float(device))

        residency = gpu.get("pstate_residency")
        active_frac = None
        if isinstance(residency, dict) and residency:
            sample_total = 0.0
            sample_active = 0.0
            for state, frac in residency.items():
                if not isinstance(frac, (int, float)) or isinstance(frac, bool) or frac <= 0:
                    continue
                sample_total += float(frac)
                sample_time = weight * float(frac)
                state_time[state] = state_time.get(state, 0.0) + sample_time
                if state not in GPU_IDLE_STATES:
                    sample_active += float(frac)
                    active_state_time[state] = active_state_time.get(state, 0.0) + sample_time
            if sample_total > 0:
                total_state_time += weight * sample_total
                total_active_time += weight * sample_active
                active_frac = sample_active / sample_total

        sampler_mhz = gpu.get("active_mhz")
        if active_frac is not None and active_frac > 0 and isinstance(sampler_mhz, (int, float)) \
                and not isinstance(sampler_mhz, bool):
            mhz_pairs.append((float(sampler_mhz), weight * active_frac))

        throttle = gpu.get("throttle")
        if isinstance(throttle, dict):
            throttle_seen = True
            for name, delta in throttle.items():
                if isinstance(delta, (int, float)) and not isinstance(delta, bool):
                    throttle_sums[name] = throttle_sums.get(name, 0) + delta

        temps = sample.get("temps_c") if isinstance(sample.get("temps_c"), dict) else {}
        if isinstance(temps.get("max"), (int, float)):
            temp_max.append(float(temps["max"]))
        if isinstance(temps.get("gpu_max"), (int, float)):
            temp_gpu.append(float(temps["gpu_max"]))
        if isinstance(temps.get("soc_max"), (int, float)):
            temp_soc.append(float(temps["soc_max"]))
        fans = sample.get("fans") if isinstance(sample.get("fans"), dict) else {}
        rpm_list = fans.get("rpm") if isinstance(fans.get("rpm"), list) else []
        max_list = fans.get("max_rpm") if isinstance(fans.get("max_rpm"), list) else []
        for index, rpm in enumerate(rpm_list):
            if not isinstance(rpm, (int, float)) or isinstance(rpm, bool):
                continue
            rpm_value = float(rpm)
            fan_pairs.append((rpm_value, weight))
            fan_values.append(rpm_value)
            max_rpm = max_list[index] if index < len(max_list) else None
            if isinstance(max_rpm, (int, float)) and not isinstance(max_rpm, bool) and max_rpm > 0:
                pct = rpm_value / float(max_rpm) * 100.0
                fan_pct_pairs.append((pct, weight))
                fan_pct_values.append(pct)

        pressure = sample.get("thermal_pressure")
        if isinstance(pressure, int) and not isinstance(pressure, bool):
            thermal.append(pressure)
            thermal_counts[pressure] = thermal_counts.get(pressure, 0) + 1

        cpu = sample.get("cpu") if isinstance(sample.get("cpu"), dict) else {}
        clusters = cpu.get("clusters") if isinstance(cpu.get("clusters"), dict) else {}
        for cluster in CPU_CLUSTERS:
            entry = clusters.get(cluster)
            if isinstance(entry, dict):
                frac = entry.get("active_frac")
                if isinstance(frac, (int, float)) and not isinstance(frac, bool):
                    cpu_pairs.append((cluster, float(frac), weight))
                    cpu_values.append((cluster, float(frac)))

        game = sample.get("game") if isinstance(sample.get("game"), dict) else {}
        present_total += weight
        if game.get("pid") is not None:
            present_weight += weight
        cpu_pct = game.get("cpu_pct")
        if isinstance(cpu_pct, (int, float)) and not isinstance(cpu_pct, bool):
            summary["game_cpu_pct"]["n"] += 1
            game_cpu_pairs.append((float(cpu_pct), weight))
        rss = game.get("rss_mb")
        if isinstance(rss, (int, float)) and not isinstance(rss, bool):
            rss_values.append(float(rss))

    summary["gpu_power_w"] = {
        "mean": _round_or_none(_weighted_mean(power_pairs), 4),
        "max": _round_or_none(_max_or_none(power_values), 4),
        "n": len(power_values),
    }
    summary["gpu_util_device"] = {
        "mean": _round_or_none(_weighted_mean(util_pairs), 2),
        "max": _round_or_none(_max_or_none(util_values), 2),
    }
    if total_state_time > 0:
        summary["pstate_time_share"] = {
            state: round(value / total_state_time, 6) for state, value in state_time.items()
        }
        summary["gpu_active_share"] = round(total_active_time / total_state_time, 6)
    if total_active_time > 0:
        active_share = {
            state: round(value / total_active_time, 6)
            for state, value in active_state_time.items()
        }
        summary["pstate_share"] = active_share
        top_state = max(active_state_time, key=lambda name: (active_state_time[name], name))
        summary["top_pstate"] = top_state
        summary["top_pstate_share"] = active_share[top_state]
    summary["active_mhz_mean"] = _round_or_none(_weighted_mean(mhz_pairs), 1)
    summary["temps_c"] = {
        "max": _round_or_none(_max_or_none(temp_max), 2),
        "gpu_max": _round_or_none(_max_or_none(temp_gpu), 2),
        "soc_max": _round_or_none(_max_or_none(temp_soc), 2),
    }
    summary["thermal_pressure_max"] = max(thermal) if thermal else None
    summary["thermal_pressure_counts"] = {str(k): v for k, v in sorted(thermal_counts.items())}
    summary["throttle_deltas"] = throttle_sums if throttle_seen else None
    summary["fans"] = {
        "rpm_mean": _round_or_none(_weighted_mean(fan_pairs), 2),
        "rpm_max": _round_or_none(_max_or_none(fan_values), 2),
        "pct_of_max_mean": _round_or_none(_weighted_mean(fan_pct_pairs), 2),
        "pct_of_max_max": _round_or_none(_max_or_none(fan_pct_values), 2),
        "n": len(fan_values),
    }
    summary["game_cpu_pct"]["mean"] = _round_or_none(_weighted_mean(game_cpu_pairs), 2)
    summary["game_cpu_pct"]["max"] = _round_or_none(
        _max_or_none([value for value, _w in game_cpu_pairs]), 2)
    summary["game_rss_mb_max"] = _round_or_none(_max_or_none(rss_values), 1)
    summary["game_present_share"] = (
        round(present_weight / present_total, 6) if present_total > 0 else None
    )
    for cluster in CPU_CLUSTERS:
        pairs = [(value, weight) for name, value, weight in cpu_pairs if name == cluster]
        values = [value for name, value in cpu_values if name == cluster]
        summary["cpu_cluster_active_frac"][cluster] = _round_or_none(
            _weighted_mean(pairs) if pairs else _max_or_none(values), 6)

    return summary


# --------------------------------------------------------------------------- #
# pidfile handling
# --------------------------------------------------------------------------- #

def _pid_alive(pid) -> bool:
    """True when a live (non-zombie) process with this pid exists.

    os.kill(pid, 0) still succeeds for a zombie, and a zombie child can sit
    unreaped for a while when the caller has not wait()ed (e.g. a recorder
    started by a test or a supervisor), so the process state is checked too.
    """
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 1:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    if _pid_is_zombie(pid):
        return False
    return True


def _pid_is_zombie(pid) -> bool:
    """True when `ps` reports state Z for a pid; False when ps cannot tell."""
    try:
        result = subprocess.run(["ps", "-p", str(pid), "-o", "stat="],
                                capture_output=True, text=True, timeout=3.0)
    except (OSError, subprocess.SubprocessError):
        return False
    if result.returncode != 0:
        return False
    state = result.stdout.strip()
    return bool(state) and state[0] in ("Z", "z")


def _pid_command(pid) -> str | None:
    """The `ps -o command=` string for a pid, or None when ps cannot tell."""
    try:
        result = subprocess.run(["ps", "-p", str(pid), "-o", "command="],
                                capture_output=True, text=True, timeout=3.0)
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    command = result.stdout.strip()
    return command or None


def pidfile_state(path, alive=None, command=None) -> dict:
    """Classify a recorder pidfile as missing, stale or live.

    `alive(pid)` and `command(pid)` can be injected for tests; defaults are
    `_pid_alive` and `_pid_command`. A pidfile is stale when it is not valid
    JSON, when the pid is gone, or when the pid is alive but its command is not
    perf_monitor.py (pid reuse). A command that cannot be read is treated as
    live, because refusing is safer than stomping on a running recorder.
    """
    check_alive = alive or _pid_alive
    get_command = command or _pid_command
    pid_path = Path(path)
    info = {"path": str(pid_path), "pid": None, "out": None, "started": None}
    if not pid_path.is_file():
        return dict(info, state="missing")
    try:
        doc = json.loads(pid_path.read_text("utf-8"))
        pid = int(doc["pid"])
        out = doc.get("out")
        started = doc.get("started")
    except (OSError, ValueError, KeyError, TypeError):
        return dict(info, state="stale", reason="pidfile is not valid JSON")
    info.update(pid=pid, out=out, started=started)
    if pid <= 1 or not check_alive(pid):
        return dict(info, state="stale", reason=f"pid {pid} is not running")
    cmd = get_command(pid)
    if cmd is not None and MONITOR_MARKER not in cmd:
        return dict(info, state="stale", reason=f"pid {pid} is not a perf_monitor recorder")
    return dict(info, state="live")


def _remove_pidfile_if_ours(path, pid) -> None:
    try:
        doc = json.loads(Path(path).read_text("utf-8"))
    except (OSError, ValueError):
        return
    if doc.get("pid") != pid:
        return
    try:
        os.unlink(path)
    except OSError:
        pass


# --------------------------------------------------------------------------- #
# process lookup (game pid, per-thread CPU)
# --------------------------------------------------------------------------- #

def parse_ps_threads(text: str) -> list:
    """Parse `ps -M -p PID` output into [{"name", "cpu_pct"}] sorted by cpu desc.

    With `-M`, ps prints one process row (leading USER column) followed by one
    row per thread with the USER column empty: pid, %CPU, STAT, PRI, STIME,
    UTIME, then the thread name in the COMMAND column. Rows are recognised by
    shape rather than by fixed column offsets, because right-aligned pid and
    %CPU fields can spill into their neighbour's header width. On macOS 27 the
    COMMAND column of thread rows comes out empty (ps -M does not print
    pth_name here), so `name` is "" in that case; nothing is invented.
    """
    lines = (text or "").splitlines()
    if len(lines) < 2:
        return []
    header = lines[0]
    if "PID" not in header or "%CPU" not in header:
        return []
    threads = []
    for line in lines[1:]:
        if not line.strip():
            continue
        tokens = list(re.finditer(r"\S+", line))
        if len(tokens) < 6:
            continue
        # Thread rows start with the pid: thread rows have no USER column.
        if not tokens[0].group().isdigit():
            continue
        try:
            cpu_pct = float(tokens[1].group())
        except ValueError:
            continue
        if tokens[2].group().isdigit():
            continue
        if ":" not in tokens[4].group() or ":" not in tokens[5].group():
            continue  # process row: token 4 is STAT, not STIME
        if not re.match(r"^\d+[A-Za-z]?$", tokens[3].group()):
            continue  # PRI column looks like 31T / 79R
        name = line[tokens[5].end():].strip()
        threads.append({"name": name, "cpu_pct": round(cpu_pct, 2)})
    threads.sort(key=lambda row: (-row["cpu_pct"], row["name"]))
    return threads


def _list_pids(bindings) -> list:
    """All pids via libproc's proc_listallpids (grows the buffer as needed)."""
    proc = bindings.libproc
    count = proc.proc_listallpids(None, 0)
    if count <= 0:
        return []
    capacity = count + 64
    for _attempt in range(4):
        buffer = (ctypes.c_int32 * capacity)()
        got = proc.proc_listallpids(buffer, ctypes.sizeof(buffer))
        if got <= 0:
            return []
        if got < capacity:
            return [int(buffer[i]) for i in range(got)]
        capacity *= 2
    return [int(buffer[i]) for i in range(capacity)]


def find_game_pid(name: str, bindings=None) -> int | None:
    """Find a running process whose executable basename is `name`.

    `proc_name` is consulted first (one cheap syscall per pid) and only the
    candidates whose short name matches get a `proc_pidpath` resolution, so a
    sweep over ~1000 pids costs ~2 ms instead of allocating a 4 KiB path buffer
    per process. Falls back to `pgrep -x` when libproc is unavailable.
    """
    if bindings is not None:
        try:
            comm_buffer = ctypes.create_string_buffer(64)
            path_buffer = ctypes.create_string_buffer(4096)
            for pid in _list_pids(bindings):
                length = bindings.libproc.proc_name(pid, comm_buffer, len(comm_buffer))
                if length <= 0:
                    continue
                if comm_buffer.value.decode("utf-8", "replace") != name:
                    continue
                path_length = bindings.libproc.proc_pidpath(pid, path_buffer, len(path_buffer))
                if path_length <= 0:
                    return pid  # short name matched, path not readable
                base = os.path.basename(path_buffer.value.decode("utf-8", "replace"))
                if base == name:
                    return pid
            return None
        except Exception:
            pass  # fall through to pgrep
        except Exception:
            pass  # fall through to pgrep
    try:
        result = subprocess.run(["pgrep", "-x", name], capture_output=True, text=True, timeout=3.0)
    except (OSError, subprocess.SubprocessError):
        return None
    for line in result.stdout.splitlines():
        line = line.strip()
        if line.isdigit():
            return int(line)
    return None


def _list_thread_ids(pid: int, bindings) -> list:
    """Thread ids of `pid` via proc_pidinfo(PROC_PIDLISTTHREADS).

    Grows the uint64 buffer when it fills. Raises OSError (with errno) when
    proc_pidinfo refuses, e.g. EPERM for another user's process.
    """
    proc = bindings.libproc
    capacity = 64
    buffer = None
    count = 0
    for _attempt in range(8):
        buffer = (ctypes.c_uint64 * capacity)()
        ctypes.set_errno(0)
        got = proc.proc_pidinfo(pid, PROC_PIDLISTTHREADS, 0, buffer, ctypes.sizeof(buffer))
        if got <= 0:
            err = ctypes.get_errno()
            raise OSError(err or 1, os.strerror(err) if err else "proc_pidinfo listthreads failed")
        count = int(got) // 8
        if int(got) < ctypes.sizeof(buffer):
            return [int(buffer[i]) for i in range(count)]
        capacity *= 2
    return [int(buffer[i]) for i in range(min(count, capacity))]


def _read_proc_threadinfo(pid: int, tid: int, bindings) -> dict:
    """Decode one thread's proc_threadinfo; raises OSError if refused or gone."""
    buffer = ctypes.create_string_buffer(PROC_THREADINFO_SIZE)
    ctypes.set_errno(0)
    got = bindings.libproc.proc_pidinfo(
        pid, PROC_PIDTHREADINFO, int(tid), buffer, PROC_THREADINFO_SIZE)
    if got != PROC_THREADINFO_SIZE:
        err = ctypes.get_errno()
        detail = os.strerror(err) if err else f"proc_pidinfo threadinfo returned {got}"
        raise OSError(err or 1, detail)
    info = parse_proc_threadinfo(buffer.raw)
    if info is None:
        raise OSError(1, "short proc_threadinfo")
    return info


# --------------------------------------------------------------------------- #
# ctypes bindings
# --------------------------------------------------------------------------- #

class _MachTimebase(ctypes.Structure):
    _fields_ = [("numer", ctypes.c_uint32), ("denom", ctypes.c_uint32)]


class _SmcKeyDataVer(ctypes.Structure):
    _fields_ = [("major", ctypes.c_uint8), ("minor", ctypes.c_uint8),
                ("build", ctypes.c_uint8), ("reserved", ctypes.c_uint8),
                ("release", ctypes.c_uint16)]


class _SmcPLimitData(ctypes.Structure):
    _fields_ = [("version", ctypes.c_uint16), ("length", ctypes.c_uint16),
                ("cpu_p_limit", ctypes.c_uint32), ("gpu_p_limit", ctypes.c_uint32),
                ("mem_p_limit", ctypes.c_uint32)]


class _SmcKeyInfo(ctypes.Structure):
    _fields_ = [("data_size", ctypes.c_uint32), ("data_type", ctypes.c_uint32),
                ("data_attributes", ctypes.c_uint8)]


class _SmcKeyData(ctypes.Structure):
    _fields_ = [
        ("key", ctypes.c_uint32),
        ("vers", _SmcKeyDataVer),
        ("p_limit_data", _SmcPLimitData),
        ("key_info", _SmcKeyInfo),
        ("result", ctypes.c_uint8),
        ("status", ctypes.c_uint8),
        ("data8", ctypes.c_uint8),
        ("data32", ctypes.c_uint32),
        ("bytes", ctypes.c_uint8 * SMC_KEY_DATA_BYTES),
    ]


class _SmcError(Exception):
    """Internal AppleSMC read failure (never escapes the sampler)."""


class Bindings:
    """Typed ctypes bindings for the frameworks the sampler reads from.

    Every call used below has explicit argtypes/restype. Loaded lazily so that
    importing this module on a non-macOS host (or for unit tests of the pure
    parts) never touches a framework.
    """

    def __init__(self):
        self.cf = ctypes.CDLL(CF_PATH)
        self.iokit = ctypes.CDLL(IOKIT_PATH)
        self.ioreport = ctypes.CDLL(IOREPORT_PATH)
        self.notify = ctypes.CDLL(NOTIFY_PATH)
        self.libproc = ctypes.CDLL(LIBPROC_PATH, use_errno=True)
        self.libsystem = ctypes.CDLL(LIBSYSTEM_PATH)
        self._bind_corefoundation()
        self._bind_iokit()
        self._bind_ioreport()
        self._bind_notify()
        self._bind_proc()
        self._bind_system()
        self.type_data = self.cf.CFDataGetTypeID()
        self.array_callbacks = ctypes.addressof(
            ctypes.c_void_p.in_dll(self.cf, "kCFTypeArrayCallBacks"))
        self.dict_key_callbacks = ctypes.addressof(
            ctypes.c_void_p.in_dll(self.cf, "kCFTypeDictionaryKeyCallBacks"))
        self.dict_value_callbacks = ctypes.addressof(
            ctypes.c_void_p.in_dll(self.cf, "kCFTypeDictionaryValueCallBacks"))

    # -- prototype setup ---------------------------------------------------- #

    def _bind_corefoundation(self):
        cf = self.cf
        vp = ctypes.c_void_p
        cf.CFRelease.argtypes = [vp]
        cf.CFRelease.restype = None
        cf.CFGetTypeID.argtypes = [vp]
        cf.CFGetTypeID.restype = ctypes.c_ulong
        cf.CFStringGetTypeID.argtypes = []
        cf.CFStringGetTypeID.restype = ctypes.c_ulong
        cf.CFNumberGetTypeID.argtypes = []
        cf.CFNumberGetTypeID.restype = ctypes.c_ulong
        cf.CFDataGetTypeID.argtypes = []
        cf.CFDataGetTypeID.restype = ctypes.c_ulong
        cf.CFArrayGetTypeID.argtypes = []
        cf.CFArrayGetTypeID.restype = ctypes.c_ulong
        cf.CFDictionaryGetTypeID.argtypes = []
        cf.CFDictionaryGetTypeID.restype = ctypes.c_ulong
        cf.CFStringCreateWithCString.argtypes = [vp, ctypes.c_char_p, ctypes.c_uint32]
        cf.CFStringCreateWithCString.restype = vp
        cf.CFStringGetCString.argtypes = [vp, ctypes.c_char_p, ctypes.c_long, ctypes.c_uint32]
        cf.CFStringGetCString.restype = ctypes.c_bool
        cf.CFStringGetLength.argtypes = [vp]
        cf.CFStringGetLength.restype = ctypes.c_long
        cf.CFNumberCreate.argtypes = [vp, ctypes.c_int, vp]
        cf.CFNumberCreate.restype = vp
        cf.CFNumberGetValue.argtypes = [vp, ctypes.c_int, vp]
        cf.CFNumberGetValue.restype = ctypes.c_bool
        cf.CFArrayGetCount.argtypes = [vp]
        cf.CFArrayGetCount.restype = ctypes.c_long
        cf.CFArrayGetValueAtIndex.argtypes = [vp, ctypes.c_long]
        cf.CFArrayGetValueAtIndex.restype = vp
        cf.CFArrayCreateMutable.argtypes = [vp, ctypes.c_long, vp]
        cf.CFArrayCreateMutable.restype = vp
        cf.CFArrayAppendValue.argtypes = [vp, vp]
        cf.CFArrayAppendValue.restype = None
        cf.CFDictionaryCreateMutable.argtypes = [vp, ctypes.c_long, vp, vp]
        cf.CFDictionaryCreateMutable.restype = vp
        cf.CFDictionarySetValue.argtypes = [vp, vp, vp]
        cf.CFDictionarySetValue.restype = None
        cf.CFDictionaryGetValue.argtypes = [vp, vp]
        cf.CFDictionaryGetValue.restype = vp
        cf.CFDictionaryGetCount.argtypes = [vp]
        cf.CFDictionaryGetCount.restype = ctypes.c_long
        cf.CFDataGetLength.argtypes = [vp]
        cf.CFDataGetLength.restype = ctypes.c_long
        cf.CFDataGetBytePtr.argtypes = [vp]
        cf.CFDataGetBytePtr.restype = vp
        cf.CFPropertyListCreateDeepCopy.argtypes = [vp, vp, ctypes.c_ulong]
        cf.CFPropertyListCreateDeepCopy.restype = vp

    def _bind_iokit(self):
        ik = self.iokit
        vp = ctypes.c_void_p
        ik.IOServiceMatching.argtypes = [ctypes.c_char_p]
        ik.IOServiceMatching.restype = vp
        ik.IOServiceGetMatchingService.argtypes = [ctypes.c_uint32, vp]
        ik.IOServiceGetMatchingService.restype = ctypes.c_uint32
        ik.IOServiceGetMatchingServices.argtypes = [ctypes.c_uint32, vp, ctypes.POINTER(ctypes.c_uint32)]
        ik.IOServiceGetMatchingServices.restype = ctypes.c_int
        ik.IOIteratorNext.argtypes = [ctypes.c_uint32]
        ik.IOIteratorNext.restype = ctypes.c_uint32
        ik.IOObjectRelease.argtypes = [ctypes.c_uint32]
        ik.IOObjectRelease.restype = ctypes.c_int
        ik.IORegistryEntryCreateCFProperty.argtypes = [ctypes.c_uint32, vp, vp, ctypes.c_uint32]
        ik.IORegistryEntryCreateCFProperty.restype = vp
        ik.IORegistryEntryGetName.argtypes = [ctypes.c_uint32, ctypes.c_char_p]
        ik.IORegistryEntryGetName.restype = ctypes.c_int
        ik.IOServiceOpen.argtypes = [ctypes.c_uint32, ctypes.c_uint32,
                                     ctypes.c_uint32, ctypes.POINTER(ctypes.c_uint32)]
        ik.IOServiceOpen.restype = ctypes.c_int
        ik.IOServiceClose.argtypes = [ctypes.c_uint32]
        ik.IOServiceClose.restype = ctypes.c_int
        ik.IOConnectCallStructMethod.argtypes = [
            ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p, ctypes.c_size_t,
            ctypes.c_void_p, ctypes.POINTER(ctypes.c_size_t)]
        ik.IOConnectCallStructMethod.restype = ctypes.c_int
        ik.IOHIDEventSystemClientCreate.argtypes = [vp]
        ik.IOHIDEventSystemClientCreate.restype = vp
        ik.IOHIDEventSystemClientSetMatching.argtypes = [vp, vp]
        ik.IOHIDEventSystemClientSetMatching.restype = None
        ik.IOHIDEventSystemClientCopyServices.argtypes = [vp]
        ik.IOHIDEventSystemClientCopyServices.restype = vp
        ik.IOHIDServiceClientCopyProperty.argtypes = [vp, vp]
        ik.IOHIDServiceClientCopyProperty.restype = vp
        ik.IOHIDServiceClientCopyEvent.argtypes = [vp, ctypes.c_int64, ctypes.c_int32, ctypes.c_int64]
        ik.IOHIDServiceClientCopyEvent.restype = vp
        ik.IOHIDEventGetFloatValue.argtypes = [vp, ctypes.c_int32]
        ik.IOHIDEventGetFloatValue.restype = ctypes.c_double

    def _bind_ioreport(self):
        ir = self.ioreport
        vp = ctypes.c_void_p
        ir.IOReportCopyChannelsInGroup.argtypes = [vp, vp, ctypes.c_uint64, ctypes.c_uint64, ctypes.c_uint64]
        ir.IOReportCopyChannelsInGroup.restype = vp
        ir.IOReportMergeChannels.argtypes = [vp, vp, vp]
        ir.IOReportMergeChannels.restype = None
        ir.IOReportCreateSubscription.argtypes = [vp, vp, ctypes.POINTER(vp), ctypes.c_uint64, vp]
        ir.IOReportCreateSubscription.restype = vp
        ir.IOReportCreateSamples.argtypes = [vp, vp, vp]
        ir.IOReportCreateSamples.restype = vp
        ir.IOReportCreateSamplesDelta.argtypes = [vp, vp, vp]
        ir.IOReportCreateSamplesDelta.restype = vp
        ir.IOReportChannelGetGroup.argtypes = [vp]
        ir.IOReportChannelGetGroup.restype = vp
        ir.IOReportChannelGetSubGroup.argtypes = [vp]
        ir.IOReportChannelGetSubGroup.restype = vp
        ir.IOReportChannelGetChannelName.argtypes = [vp]
        ir.IOReportChannelGetChannelName.restype = vp
        ir.IOReportChannelGetUnitLabel.argtypes = [vp]
        ir.IOReportChannelGetUnitLabel.restype = vp
        ir.IOReportSimpleGetIntegerValue.argtypes = [vp, ctypes.c_int32]
        ir.IOReportSimpleGetIntegerValue.restype = ctypes.c_int64
        ir.IOReportStateGetCount.argtypes = [vp]
        ir.IOReportStateGetCount.restype = ctypes.c_int32
        ir.IOReportStateGetNameForIndex.argtypes = [vp, ctypes.c_int32]
        ir.IOReportStateGetNameForIndex.restype = vp
        ir.IOReportStateGetResidency.argtypes = [vp, ctypes.c_int32]
        ir.IOReportStateGetResidency.restype = ctypes.c_int64

    def _bind_notify(self):
        nb = self.notify
        nb.notify_register_check.argtypes = [ctypes.c_char_p, ctypes.POINTER(ctypes.c_int32)]
        nb.notify_register_check.restype = ctypes.c_uint32
        nb.notify_get_state.argtypes = [ctypes.c_int32, ctypes.POINTER(ctypes.c_uint64)]
        nb.notify_get_state.restype = ctypes.c_uint32
        nb.notify_cancel.argtypes = [ctypes.c_int32]
        nb.notify_cancel.restype = ctypes.c_uint32

    def _bind_proc(self):
        lp = self.libproc
        lp.proc_listallpids.argtypes = [ctypes.c_void_p, ctypes.c_int]
        lp.proc_listallpids.restype = ctypes.c_int
        lp.proc_name.argtypes = [ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32]
        lp.proc_name.restype = ctypes.c_int
        lp.proc_pidpath.argtypes = [ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32]
        lp.proc_pidpath.restype = ctypes.c_int
        lp.proc_pidinfo.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_uint64,
                                    ctypes.c_void_p, ctypes.c_int]
        lp.proc_pidinfo.restype = ctypes.c_int

    def _bind_system(self):
        ls = self.libsystem
        ls.mach_timebase_info.argtypes = [ctypes.POINTER(_MachTimebase)]
        ls.mach_timebase_info.restype = ctypes.c_int
        ls.mach_absolute_time.argtypes = []
        ls.mach_absolute_time.restype = ctypes.c_uint64
        ls.mach_task_self.argtypes = []
        ls.mach_task_self.restype = ctypes.c_uint32

    # -- CoreFoundation helpers --------------------------------------------- #

    def cfstring(self, text: str):
        """New CFStringRef (owned; caller releases) or None."""
        return self.cf.CFStringCreateWithCString(None, text.encode("utf-8"), CF_UTF8)

    def string_value(self, obj) -> str | None:
        """Python str from a borrowed CFStringRef, None for NULL/unconvertible."""
        if not obj:
            return None
        buffer = ctypes.create_string_buffer(1024)
        if not self.cf.CFStringGetCString(obj, buffer, len(buffer), CF_UTF8):
            return None
        return buffer.value.decode("utf-8", "replace")

    def number_int(self, obj) -> int | None:
        """Python int from a borrowed CFNumberRef (or None)."""
        if not obj:
            return None
        holder = ctypes.c_int64(0)
        if self.cf.CFNumberGetValue(obj, K_CF_NUMBER_SINT64, ctypes.byref(holder)):
            return int(holder.value)
        double = ctypes.c_double(0.0)
        if self.cf.CFNumberGetValue(obj, K_CF_NUMBER_DOUBLE, ctypes.byref(double)):
            return int(double.value)
        return None

    def cfnumber_int(self, value: int):
        """New CFNumberRef (owned) holding a 64-bit integer."""
        holder = ctypes.c_int64(int(value))
        return self.cf.CFNumberCreate(None, K_CF_NUMBER_SINT64, ctypes.byref(holder))

    def dict_get(self, dictionary, key):
        if not dictionary or not key:
            return None
        return self.cf.CFDictionaryGetValue(dictionary, key)

    def release(self, *objects) -> None:
        for obj in objects:
            if obj:
                self.cf.CFRelease(obj)

    def timebase(self):
        info = _MachTimebase()
        if self.libsystem.mach_timebase_info(ctypes.byref(info)) != 0 or not info.denom:
            return (125, 3) if os.uname().machine == "arm64" else (1, 1)
        return (int(info.numer), int(info.denom))


# --------------------------------------------------------------------------- #
# source status bookkeeping
# --------------------------------------------------------------------------- #

class SourceStatus:
    """First failure per source, announced once on stderr; never raises."""

    def __init__(self):
        self._reasons = {}
        self._announced = set()

    def ok(self, name: str) -> None:
        self._reasons[name] = None

    def fail(self, name: str, reason) -> None:
        self._reasons[name] = str(reason)
        if name not in self._announced:
            self._announced.add(name)
            sys.stderr.write(f"perf_monitor: {name} unavailable: {reason}\n")

    def reason(self, name: str):
        return self._reasons.get(name)

    def is_ok(self, name: str) -> bool:
        return name in self._reasons and self._reasons[name] is None

    def snapshot(self) -> dict:
        return dict(self._reasons)


# --------------------------------------------------------------------------- #
# the sampler
# --------------------------------------------------------------------------- #

_UNSET = object()


class Sampler:
    """Opens every telemetry source once and takes one cheap sample per tick.

    Nothing in here raises into the recorder: each source is guarded and a
    failing source stays null for the rest of the run (its reason recorded once
    in `self.status`). All CF objects created by the sampler are released in
    `close()`, and the per-tick ones (samples, delta, HID events, property
    dictionaries) are released in the same tick, so memory stays flat over
    hours of sampling.
    """

    def __init__(self, game_name: str = GAME_PROCESS):
        self.game_name = game_name
        self.status = SourceStatus()
        self.bindings = None
        self._timebase = (0, 0)
        # Darwin notification
        self._notify_token = None
        # IOKit GPU stats
        self._agx_service = 0
        self._key_perfstats = None
        self._util_keys = ()
        # frequency table
        self.freq_table_mhz = None
        self._pstate_map = _UNSET
        self._tick_warned = False
        self._pstate_deltas = 0
        # IOReport
        self._io_ready = False
        self._ioreport_sub = None
        self._ioreport_channels = None
        self._ioreport_channels_src = None
        self._ioreport_subscribed = None
        self._key_channels = None
        self._key_queryopts = None
        self._state_names = {}
        self._delta_keys = []
        self._unit_labels = {}
        self._prev_samples = None
        self.last_cpu_energy = None
        # IOHID
        self._hid_client = None
        self._hid_services = None
        self._hid_products = []
        self._hid_product_key = None
        self._temps_cache = None
        self._next_temps = 0.0
        self._cpu_cluster_cache = None
        # AppleSMC fans
        self._smc_conn = 0
        self._smc_infos = {}
        self.fan_target_rpm = None
        # game tracking
        self._game_pid = None
        self._game_prev_total = None
        self._next_game_scan = 0.0
        self._thread_prev = {}
        self._ps_fallback_noted = False
        self._prev_mono = None

    # -- lifecycle ---------------------------------------------------------- #

    def open(self) -> None:
        try:
            self.bindings = Bindings()
            self._timebase = self.bindings.timebase()
        except Exception as exc:  # non-macOS host, missing framework, ...
            self.bindings = None
            for name in SOURCE_NAMES:
                self.status.fail(name, f"platform bindings unavailable: {exc}")
            return
        self._open_thermal_pressure()
        self._open_gpu_util()
        self._open_freq_table()
        self._open_ioreport()
        self._open_temps()
        self._open_smc()

    def close(self) -> None:
        b = self.bindings
        if b is None:
            return
        for step in (
            lambda: b.release(self._prev_samples),
            lambda: b.release(self._ioreport_subscribed),
            lambda: b.release(self._ioreport_channels_src),
            lambda: b.release(self._key_channels, self._key_queryopts),
            lambda: b.release(self._key_perfstats, *self._util_keys),
            lambda: b.iokit.IOObjectRelease(self._agx_service) if self._agx_service else None,
            lambda: b.release(self._hid_services, self._hid_client, self._hid_product_key),
            lambda: b.notify.notify_cancel(self._notify_token) if self._notify_token is not None else None,
            lambda: b.iokit.IOServiceClose(self._smc_conn) if self._smc_conn else None,
        ):
            try:
                step()
            except Exception:
                pass
        self._prev_samples = None
        self._ioreport_subscribed = None
        self._ioreport_channels_src = None
        self._key_channels = None
        self._key_queryopts = None
        self._agx_service = 0
        self._hid_services = None
        self._hid_client = None
        self._hid_product_key = None
        self._notify_token = None
        self._io_ready = False
        self._smc_conn = 0
        self._smc_infos = {}
        self.fan_target_rpm = None
        self._thread_prev = {}

    # -- opening sources ---------------------------------------------------- #

    def _open_thermal_pressure(self) -> None:
        token = ctypes.c_int32(0)
        try:
            rc = self.bindings.notify.notify_register_check(
                THERMAL_NOTIFICATION, ctypes.byref(token))
        except Exception as exc:
            self.status.fail("thermal_pressure", str(exc))
            return
        if rc != 0:
            self.status.fail("thermal_pressure", f"notify_register_check returned {rc}")
            return
        self._notify_token = int(token.value)
        self.status.ok("thermal_pressure")

    def _open_gpu_util(self) -> None:
        b = self.bindings
        try:
            service = b.iokit.IOServiceGetMatchingService(
                K_IO_MAIN_PORT_DEFAULT, b.iokit.IOServiceMatching(b"AGXAccelerator"))
        except Exception as exc:
            self.status.fail("gpu_util", str(exc))
            return
        if not service:
            self.status.fail("gpu_util", "no AGXAccelerator service in the registry")
            return
        self._agx_service = int(service)
        self._key_perfstats = b.cfstring("PerformanceStatistics")
        self._util_keys = tuple(
            b.cfstring(name) for name in
            ("Device Utilization %", "Renderer Utilization %", "Tiler Utilization %"))
        self.status.ok("gpu_util")

    def _open_freq_table(self) -> None:
        try:
            freqs = self._read_pmgr_voltage_states()
        except Exception as exc:
            self.status.fail("gpu_freq_table", f"pmgr read failed: {exc}")
            return
        if not freqs:
            self.status.fail(
                "gpu_freq_table",
                f"no non-zero frequencies in {'/'.join(FREQ_TABLE_KEYS)} on the pmgr node")
            self.status.fail("gpu_freq_mapping", "no GPU frequency table")
            return
        self.freq_table_mhz = freqs
        self.status.ok("gpu_freq_table")

    def _read_pmgr_voltage_states(self):
        b = self.bindings
        iterator = ctypes.c_uint32(0)
        rc = b.iokit.IOServiceGetMatchingServices(
            K_IO_MAIN_PORT_DEFAULT,
            b.iokit.IOServiceMatching(b"AppleARMIODevice"),
            ctypes.byref(iterator))
        if rc != 0 or not iterator.value:
            return None
        pmgr_entry = 0
        try:
            while True:
                entry = b.iokit.IOIteratorNext(iterator.value)
                if not entry:
                    break
                buffer = ctypes.create_string_buffer(128)
                b.iokit.IORegistryEntryGetName(entry, buffer)
                if buffer.value.decode("utf-8", "replace").startswith("pmgr"):
                    pmgr_entry = entry
                    break
                b.iokit.IOObjectRelease(entry)
        finally:
            b.iokit.IOObjectRelease(iterator.value)
        if not pmgr_entry:
            return None
        try:
            for key_name in FREQ_TABLE_KEYS:
                key = b.cfstring(key_name)
                try:
                    prop = b.iokit.IORegistryEntryCreateCFProperty(pmgr_entry, key, None, 0)
                finally:
                    b.release(key)
                if not prop:
                    continue
                try:
                    if b.cf.CFGetTypeID(prop) != b.type_data:
                        continue
                    length = b.cf.CFDataGetLength(prop)
                    pointer = b.cf.CFDataGetBytePtr(prop)
                    if length <= 0 or not pointer:
                        continue
                    blob = ctypes.string_at(pointer, length)
                    freqs = decode_voltage_states(blob)
                    if freqs:
                        return freqs
                finally:
                    b.release(prop)
            return None
        finally:
            b.iokit.IOObjectRelease(pmgr_entry)

    def _open_ioreport(self) -> None:
        b = self.bindings
        io = b.ioreport
        merged = None
        try:
            for group, subgroup in IOREPORT_GROUPS:
                group_ref = b.cfstring(group)
                subgroup_ref = b.cfstring(subgroup) if subgroup else None
                try:
                    channels = io.IOReportCopyChannelsInGroup(
                        group_ref, subgroup_ref, 0, 0, 0)
                finally:
                    b.release(group_ref, subgroup_ref)
                if not channels:
                    continue  # group absent here; its sources fail at sample time
                if merged is None:
                    merged = channels
                else:
                    io.IOReportMergeChannels(merged, channels, None)
                    b.release(channels)
            if not merged:
                self._fail_ioreport("no GPU/CPU IOReport channels on this machine")
                return
            self._key_channels = b.cfstring("IOReportChannels")
            self._key_queryopts = b.cfstring("QueryOpts")
            merged_channels = b.dict_get(merged, self._key_channels)
            if not merged_channels:
                self._fail_ioreport("IOReport channel dictionary has no IOReportChannels")
                return
            total = b.cf.CFArrayGetCount(merged_channels)
            selected = b.cf.CFArrayCreateMutable(None, 0, b.array_callbacks)
            if not selected:
                self._fail_ioreport("CFArrayCreateMutable failed")
                return
            try:
                for index in range(total):
                    item = b.cf.CFArrayGetValueAtIndex(merged_channels, index)
                    group = b.string_value(io.IOReportChannelGetGroup(item)) or ""
                    subgroup = b.string_value(io.IOReportChannelGetSubGroup(item)) or ""
                    name = b.string_value(io.IOReportChannelGetChannelName(item)) or ""
                    if channel_selected(group, subgroup, name):
                        b.cf.CFArrayAppendValue(selected, item)
                kept = b.cf.CFArrayGetCount(selected)
                if kept == 0:
                    self._fail_ioreport("none of the wanted IOReport channels exist")
                    return
                source = b.cf.CFDictionaryCreateMutable(
                    None, 0, b.dict_key_callbacks, b.dict_value_callbacks)
                if not source:
                    self._fail_ioreport("CFDictionaryCreateMutable failed")
                    return
                b.cf.CFDictionarySetValue(source, self._key_channels, selected)
                query_opts = b.dict_get(merged, self._key_queryopts)
                if query_opts:
                    b.cf.CFDictionarySetValue(source, self._key_queryopts, query_opts)
            finally:
                b.release(selected, merged)
                merged = None
            mutable = b.cf.CFPropertyListCreateDeepCopy(
                None, source, K_CF_PROPERTY_LIST_MUTABLE_CONTAINERS)
            b.release(source)
            if not mutable:
                self._fail_ioreport("CFPropertyListCreateDeepCopy failed")
                return
            subscribed = ctypes.c_void_p()
            subscription = io.IOReportCreateSubscription(
                None, mutable, ctypes.byref(subscribed), 0, None)
            if not subscription or not subscribed.value:
                b.release(mutable, subscribed.value if subscribed.value else None)
                self._fail_ioreport("IOReportCreateSubscription returned NULL")
                return
            self._ioreport_sub = subscription
            self._ioreport_channels_src = mutable
            self._ioreport_subscribed = subscribed.value
            self._ioreport_channels = ctypes.c_void_p(subscribed.value)
            self._io_ready = True
        except Exception as exc:
            b.release(merged)
            self._fail_ioreport(str(exc))

    def _fail_ioreport(self, reason: str) -> None:
        for name in ("gpu_pstates", "gpu_energy", "gpu_throttler", "cpu_pstates", "cpu_energy"):
            self.status.fail(name, reason)
        self.status.fail("gpu_freq_mapping", "GPU P-states unavailable")

    def _open_temps(self) -> None:
        b = self.bindings
        client = None
        matching = None
        try:
            client = b.iokit.IOHIDEventSystemClientCreate(None)
            if not client:
                self.status.fail("temps", "IOHIDEventSystemClientCreate returned NULL")
                return
            matching = b.cf.CFDictionaryCreateMutable(
                None, 0, b.dict_key_callbacks, b.dict_value_callbacks)
            key_page = b.cfstring("PrimaryUsagePage")
            key_usage = b.cfstring("PrimaryUsage")
            value_page = b.cfnumber_int(K_IOHID_TEMPERATURE_PAGE)
            value_usage = b.cfnumber_int(K_IOHID_TEMPERATURE_USAGE)
            try:
                if not (matching and key_page and key_usage and value_page and value_usage):
                    self.status.fail("temps", "could not build the IOHID matching dictionary")
                    return
                b.cf.CFDictionarySetValue(matching, key_page, value_page)
                b.cf.CFDictionarySetValue(matching, key_usage, value_usage)
            finally:
                b.release(key_page, key_usage, value_page, value_usage)
            b.iokit.IOHIDEventSystemClientSetMatching(client, matching)
            services = b.iokit.IOHIDEventSystemClientCopyServices(client)
            if not services:
                self.status.fail("temps", "no IOHID temperature services")
                return
            product_key = b.cfstring("Product")
            if not product_key:
                b.release(services)
                self.status.fail("temps", "could not allocate the Product key")
                return
            products = []
            for index in range(b.cf.CFArrayGetCount(services)):
                service = b.cf.CFArrayGetValueAtIndex(services, index)
                product = b.iokit.IOHIDServiceClientCopyProperty(service, product_key)
                name = b.string_value(product) if product else None
                if product:
                    b.release(product)
                products.append(name or "")
            self._hid_client = client
            self._hid_services = services
            self._hid_products = products
            self._hid_product_key = product_key
            client = None
        except Exception as exc:
            self.status.fail("temps", str(exc))
        finally:
            b.release(matching)
            if client:
                b.release(client)

    # -- AppleSMC fans ------------------------------------------------------ #

    def _open_smc(self) -> None:
        b = self.bindings
        iterator = ctypes.c_uint32(0)
        conn = 0
        try:
            rc = b.iokit.IOServiceGetMatchingServices(
                K_IO_MAIN_PORT_DEFAULT, b.iokit.IOServiceMatching(b"AppleSMC"),
                ctypes.byref(iterator))
            if rc != 0 or not iterator.value:
                self.status.fail("fans", f"no AppleSMC service (rc={rc})")
                return
            open_error = None
            try:
                while True:
                    entry = b.iokit.IOIteratorNext(iterator.value)
                    if not entry:
                        break
                    try:
                        name_buffer = ctypes.create_string_buffer(128)
                        b.iokit.IORegistryEntryGetName(entry, name_buffer)
                        if name_buffer.value == b"AppleSMCKeysEndpoint" and not conn:
                            task = b.libsystem.mach_task_self()
                            handle = ctypes.c_uint32(0)
                            open_rc = b.iokit.IOServiceOpen(
                                entry, task, 0, ctypes.byref(handle))
                            if open_rc == 0 and handle.value:
                                conn = int(handle.value)
                            else:
                                open_error = f"IOServiceOpen returned {open_rc}"
                    finally:
                        b.iokit.IOObjectRelease(entry)
            finally:
                b.iokit.IOObjectRelease(iterator.value)
        except Exception as exc:
            if conn:
                try:
                    b.iokit.IOServiceClose(conn)
                except Exception:
                    pass
            self.status.fail("fans", f"AppleSMC open failed: {exc}")
            return
        if not conn:
            self.status.fail("fans", open_error or "AppleSMCKeysEndpoint not found")
            return
        self._smc_conn = conn

    def _smc_call(self, key: str, request: _SmcKeyData) -> _SmcKeyData:
        out = _SmcKeyData()
        out_len = ctypes.c_size_t(ctypes.sizeof(_SmcKeyData))
        rc = self.bindings.iokit.IOConnectCallStructMethod(
            self._smc_conn, SMC_SELECTOR, ctypes.byref(request),
            ctypes.sizeof(_SmcKeyData), ctypes.byref(out), ctypes.byref(out_len))
        if rc != 0:
            raise _SmcError(f"IOConnectCallStructMethod returned {rc} for {key}")
        if out.result == SMC_RESULT_KEY_NOT_FOUND:
            raise _SmcError(f"SMC key not found: {key}")
        if out.result != SMC_RESULT_OK:
            raise _SmcError(f"SMC error {int(out.result)} for {key}")
        return out

    def _smc_read_key_info(self, key: str):
        """(data_size, data_type, data_attributes) for a key, cached."""
        key_id = parse_smc_key(key)
        cached = self._smc_infos.get(key_id)
        if cached is not None:
            return cached
        request = _SmcKeyData()
        request.key = key_id
        request.data8 = SMC_CMD_READ_KEY_INFO
        out = self._smc_call(key, request)
        info = (int(out.key_info.data_size), int(out.key_info.data_type),
                int(out.key_info.data_attributes))
        self._smc_infos[key_id] = info
        return info

    def _smc_read_value(self, key: str):
        """Read a key's raw value bytes and unit string (read-only SMC call)."""
        key_id = parse_smc_key(key)
        data_size, data_type, data_attributes = self._smc_read_key_info(key)
        if data_size <= 0 or data_size > SMC_KEY_DATA_BYTES:
            raise _SmcError(f"SMC key {key} has invalid data size {data_size}")
        request = _SmcKeyData()
        request.key = key_id
        request.key_info.data_size = data_size
        request.key_info.data_type = data_type
        request.key_info.data_attributes = data_attributes
        request.data8 = SMC_CMD_READ_VALUE
        out = self._smc_call(key, request)
        data = bytes(out.bytes[:data_size])
        unit = int(data_type).to_bytes(4, "big").decode("ascii", "replace")
        return data, unit

    def _sample_fans(self):
        if self.bindings is None or not self._smc_conn:
            return None
        try:
            count_data, count_unit = self._smc_read_value(SMC_FAN_COUNT_KEY)
            count_value = decode_smc_numeric(count_data, count_unit)
            if count_value is None or not math.isfinite(count_value):
                raise _SmcError(
                    f"{SMC_FAN_COUNT_KEY} did not decode (unit {count_unit!r})")
            count = int(count_value)
            if count <= 0:
                self.fan_target_rpm = None
                self.status.fail("fans", f"{SMC_FAN_COUNT_KEY} reports {count} fan(s)")
                return None
            if count > 32:
                raise _SmcError(f"{SMC_FAN_COUNT_KEY} reports implausible count {count}")
            rpms = []
            max_rpms = []
            for index in range(count):
                try:
                    data, unit = self._smc_read_value(f"F{index}Ac")
                except Exception:
                    continue
                rpm = decode_fan_rpm(data, unit)
                if rpm is None:
                    continue
                rpms.append(rpm)
                max_rpm = None
                try:
                    max_data, max_unit = self._smc_read_value(f"F{index}Mx")
                    decoded_max = decode_fan_rpm(max_data, max_unit)
                    if decoded_max is not None and decoded_max > 0:
                        max_rpm = decoded_max
                except Exception:
                    max_rpm = None
                max_rpms.append(max_rpm)
            if not rpms:
                self.fan_target_rpm = None
                self.status.fail("fans", "no readable fan RPM keys from AppleSMC")
                return None
            try:
                target_data, target_unit = self._smc_read_value(SMC_FAN_TARGET_KEY)
                self.fan_target_rpm = decode_fan_rpm(target_data, target_unit)
            except Exception:
                self.fan_target_rpm = None
            self.status.ok("fans")
            return {"rpm": rpms, "max_rpm": max_rpms}
        except Exception as exc:
            self.fan_target_rpm = None
            self.status.fail("fans", str(exc))
            return None

    # -- priming and sampling ---------------------------------------------- #

    def prime(self) -> None:
        """Take the baseline samples/totals the first emitted sample diffs from."""
        self._prev_mono = time.monotonic()
        if self._io_ready:
            try:
                baseline = self.bindings.ioreport.IOReportCreateSamples(
                    self._ioreport_sub, self._ioreport_channels, None)
                if baseline:
                    self.bindings.release(self._prev_samples)
                    self._prev_samples = baseline
                else:
                    self.status.fail("gpu_pstates", "IOReportCreateSamples returned NULL")
            except Exception as exc:
                self.status.fail("gpu_pstates", str(exc))
        self._ensure_game(scan=True)

    def collect(self, dt: float) -> dict:
        """One sample's worth of fields, dt seconds after the previous collect."""
        gpu = {key: None for key in GPU_KEYS}
        thermal = self._sample_thermal_pressure()
        self._sample_ioreport(dt, gpu)
        self._sample_gpu_util(gpu)
        temps_c = self._sample_temps()
        fans = self._sample_fans()
        cpu = self._sample_cpu()
        game = self._sample_game(dt)
        self._prev_mono = time.monotonic()
        return {
            "thermal_pressure": thermal,
            "gpu": gpu,
            "temps_c": temps_c,
            "cpu": cpu,
            "fans": fans,
            "game": game,
        }

    def _sample_thermal_pressure(self):
        if self._notify_token is None or self.bindings is None:
            return None
        state = ctypes.c_uint64(0)
        try:
            rc = self.bindings.notify.notify_get_state(self._notify_token, ctypes.byref(state))
        except Exception as exc:
            self.status.fail("thermal_pressure", str(exc))
            return None
        if rc != 0:
            self.status.fail("thermal_pressure", f"notify_get_state returned {rc}")
            return None
        self.status.ok("thermal_pressure")
        return int(state.value)

    def _sample_ioreport(self, dt: float, gpu: dict) -> None:
        self._cpu_cluster_cache = None
        if not self._io_ready:
            return
        b = self.bindings
        io = b.ioreport
        try:
            current = io.IOReportCreateSamples(self._ioreport_sub, self._ioreport_channels, None)
        except Exception as exc:
            self.status.fail("gpu_pstates", str(exc))
            return
        if not current:
            self.status.fail("gpu_pstates", "IOReportCreateSamples returned NULL")
            return
        previous = self._prev_samples
        self._prev_samples = current
        if previous is None:
            return
        delta = io.IOReportCreateSamplesDelta(previous, current, None)
        b.release(previous)
        if not delta:
            self.status.fail("gpu_pstates", "IOReportCreateSamplesDelta returned NULL")
            return
        try:
            records = self._extract_delta(delta)
        finally:
            b.release(delta)
        self._fill_gpu_from_records(records, dt, gpu)

    def _extract_delta(self, delta) -> dict:
        """Delta CFDictionary -> {(group, subgroup, name): {"states"|"value"}}.

        Channel names are resolved once per subscription: a fixed subscription
        yields the same channel order on every delta, so the (group, subgroup,
        name) tuple per array index is cached and only the first/last names are
        re-checked each tick as a canary (a reordered array rebuilds the cache).
        """
        b = self.bindings
        io = b.ioreport
        out = {}
        array = b.dict_get(delta, self._key_channels)
        if not array:
            return out
        array_get = b.cf.CFArrayGetValueAtIndex
        count = b.cf.CFArrayGetCount(array)
        if not self._delta_keys_match(array, count):
            self._delta_keys = self._build_delta_keys(array, count)
        specs = self._delta_keys
        state_get_count = io.IOReportStateGetCount
        state_get_residency = io.IOReportStateGetResidency
        for index in range(count):
            spec = specs[index] if index < len(specs) else None
            if spec is None:
                continue
            item = array_get(array, index)
            key = spec
            state_count = state_get_count(item)
            if state_count > 0:
                names = self._state_names.get(key)
                if names is None or len(names) != state_count:
                    names = []
                    for state_index in range(state_count):
                        state_name = b.string_value(
                            io.IOReportStateGetNameForIndex(item, state_index))
                        names.append(state_name or f"S{state_index}")
                    self._state_names[key] = names
                states = {}
                for state_index, state_name in enumerate(names):
                    states[state_name] = int(state_get_residency(item, state_index))
                out[key] = {"states": states}
            else:
                out[key] = {
                    "value": int(io.IOReportSimpleGetIntegerValue(item, 0)),
                    "unit": self._unit_labels.get(key, ""),
                }
        return out

    def _build_delta_keys(self, array, count):
        """Resolve (group, subgroup, name) for every channel of the delta array."""
        b = self.bindings
        io = b.ioreport
        array_get = b.cf.CFArrayGetValueAtIndex
        specs = []
        self._unit_labels = {}
        for index in range(count):
            item = array_get(array, index)
            group = b.string_value(io.IOReportChannelGetGroup(item)) or ""
            subgroup = b.string_value(io.IOReportChannelGetSubGroup(item)) or ""
            name = b.string_value(io.IOReportChannelGetChannelName(item)) or ""
            if not channel_selected(group, subgroup, name):
                specs.append(None)
                continue
            key = (group, subgroup, name)
            specs.append(key)
            if io.IOReportStateGetCount(item) <= 0:
                self._unit_labels[key] = b.string_value(io.IOReportChannelGetUnitLabel(item)) or ""
        return specs

    def _delta_keys_match(self, array, count) -> bool:
        keys = self._delta_keys
        if not keys or len(keys) != count:
            return False
        io = self.bindings.ioreport
        array_get = self.bindings.cf.CFArrayGetValueAtIndex
        for index in (0, count - 1):
            spec = keys[index]
            if spec is None:
                continue
            name = self.bindings.string_value(
                io.IOReportChannelGetChannelName(array_get(array, index)))
            if name != spec[2]:
                return False
        return True

    def _fill_gpu_from_records(self, records: dict, dt: float, gpu: dict) -> None:
        self._cpu_cluster_cache = records
        # GPU P-states + frequency weighting
        channel = records.get(("GPU Stats", "GPU Performance States", "GPUPH"))
        if channel is None:
            self.status.fail("gpu_pstates", "GPUPH channel missing from the IOReport delta")
        elif "states" not in channel:
            self.status.fail("gpu_pstates", "GPUPH is not a state channel")
        else:
            fractions = residency_fractions(channel["states"])
            first_delta = self._pstate_deltas == 0
            self._pstate_deltas += 1
            if fractions is None:
                if first_delta:
                    # The GPU PMU can coalesce the very first interval after a
                    # subscription is created; null once, not a failure.
                    self.status.ok("gpu_pstates")
                else:
                    self.status.fail("gpu_pstates", "GPUPH delta carried no residency")
            else:
                self.status.ok("gpu_pstates")
                total_ticks = sum(v for v in channel["states"].values() if v and v > 0)
                if not self._tick_warned and not tick_rate_matches(total_ticks, dt):
                    self._tick_warned = True
                    sys.stderr.write(
                        "perf_monitor: note: GPUPH tick total (%.3f s at 24 MHz) differs from "
                        "sample dt (%.3f s)\n" % (total_ticks / TICK_HZ, dt))
                gpu["pstate_residency"] = fractions
                if self._pstate_map is _UNSET:
                    self._pstate_map = map_pstate_frequencies(
                        list(fractions.keys()), self.freq_table_mhz)
                    if self._pstate_map is None:
                        active = pstate_names(fractions.keys())
                        known = len(self.freq_table_mhz or [])
                        if not known:
                            why = "no GPU frequency table"
                        else:
                            why = (f"ambiguous: {len(active)} GPU P-states vs {known} "
                                   f"frequencies in pmgr; active_mhz left null")
                        self.status.fail("gpu_freq_mapping", why)
                    else:
                        self.status.ok("gpu_freq_mapping")
                        self.pstate_states_total = len(pstate_names(fractions.keys()))
                mapping = self._pstate_map if self._pstate_map is not _UNSET else None
                mhz = active_mhz(fractions, mapping)
                gpu["active_mhz"] = round(mhz, 1) if mhz is not None else None

        # GPU energy -> watts
        energy = records.get(("Energy Model", "", "GPU Energy"))
        if energy is None or "value" not in energy:
            self.status.fail("gpu_energy", "GPU Energy channel missing from the IOReport delta")
        else:
            divisor = ENERGY_DIVISORS.get(energy.get("unit", ""))
            if divisor is None:
                self.status.fail(
                    "gpu_energy", f"unknown GPU Energy unit {energy.get('unit')!r}")
            elif dt > 0:
                watts = max(0.0, energy["value"] / divisor / dt)
                gpu["power_w"] = round(watts, 4)
                self.status.ok("gpu_energy")

        # CPU Energy is only read to report the macOS 27 gate in `probe`.
        cpu_energy = records.get(("Energy Model", "", "CPU Energy"))
        if cpu_energy is not None and "value" in cpu_energy:
            divisor = ENERGY_DIVISORS.get(cpu_energy.get("unit", ""))
            if divisor and dt > 0:
                self.last_cpu_energy = max(0.0, cpu_energy["value"] / divisor / dt)
            else:
                self.last_cpu_energy = 0.0
            if self.last_cpu_energy > 0:
                self.status.ok("cpu_energy")
            else:
                self.status.fail(
                    "cpu_energy",
                    "macOS 27 gates Energy Model CPU Energy (reads 0); omitted from samples")
        else:
            self.status.fail("cpu_energy", "CPU Energy channel missing from the IOReport delta")

        # GPU throttler counters
        throttle = {}
        for (group, subgroup, name), record in records.items():
            if group == "GPU Stats" and subgroup == "GPU Throttler Counters" \
                    and "value" in record:
                throttle[throttle_key(name)] = int(record["value"])
        if throttle:
            gpu["throttle"] = throttle
            self.status.ok("gpu_throttler")
        else:
            self.status.fail("gpu_throttler", "no GPU Throttler Counters in the IOReport delta")

    def _sample_gpu_util(self, gpu: dict) -> None:
        if not self._agx_service or self.bindings is None:
            return
        b = self.bindings
        try:
            stats = b.iokit.IORegistryEntryCreateCFProperty(
                self._agx_service, self._key_perfstats, None, 0)
        except Exception as exc:
            self.status.fail("gpu_util", str(exc))
            return
        if not stats:
            self.status.fail("gpu_util", "AGXAccelerator has no PerformanceStatistics")
            return
        try:
            for field, key in zip(("util_device", "util_renderer", "util_tiler"), self._util_keys):
                gpu[field] = b.number_int(b.dict_get(stats, key))
            self.status.ok("gpu_util")
        finally:
            b.release(stats)

    def _sample_cpu(self) -> dict:
        clusters = {cluster: {"active_frac": None} for cluster in CPU_CLUSTERS}
        records = getattr(self, "_cpu_cluster_cache", None)
        if not records:
            return {"clusters": clusters}
        per_cluster = {cluster: [] for cluster in CPU_CLUSTERS}
        for (group, subgroup, name), record in records.items():
            if group != "CPU Stats" or subgroup != "CPU Core Performance States":
                continue
            if "states" not in record:
                continue
            cluster = cluster_of(name)
            if cluster is None:
                continue
            fractions = residency_fractions(record["states"])
            active = core_active_fraction(fractions)
            if active is not None:
                per_cluster[cluster].append(active)
        any_core = False
        for cluster, values in per_cluster.items():
            if values:
                any_core = True
                clusters[cluster]["active_frac"] = round(sum(values) / len(values), 6)
        if any_core:
            self.status.ok("cpu_pstates")
        else:
            self.status.fail("cpu_pstates", "no CPU core residency in the IOReport delta")
        return {"clusters": clusters}

    def _sample_temps(self) -> dict:
        """Temperature sweep, refreshed at most every TEMP_REFRESH_S seconds.

        A full IOHID sweep over ~64 services blocks for ~80 ms of wall time and
        costs ~6 ms of CPU, so the last reading is reused between sweeps; the
        record says nothing about staleness, the docstring does.
        """
        now = time.monotonic()
        if self._temps_cache is not None and now < self._next_temps:
            return dict(self._temps_cache)
        result = {"max": None, "gpu_max": None, "soc_max": None, "n": 0}
        if not self._hid_services or self.bindings is None:
            return result
        self._next_temps = now + TEMP_REFRESH_S
        # Interim cache: a failed sweep stays null until the next refresh.
        self._temps_cache = dict(result)
        b = self.bindings
        best = None
        gpu_best = None
        soc_best = None
        valid = 0
        count = b.cf.CFArrayGetCount(self._hid_services)
        for index in range(count):
            service = b.cf.CFArrayGetValueAtIndex(self._hid_services, index)
            event = b.iokit.IOHIDServiceClientCopyEvent(
                service, K_IOHID_EVENT_TYPE_TEMPERATURE, 0, 0)
            if not event:
                continue
            try:
                value = float(b.iokit.IOHIDEventGetFloatValue(
                    event, K_IOHID_EVENT_TYPE_TEMPERATURE << 16))
            finally:
                b.release(event)
            if not temp_plausible(value):
                continue
            valid += 1
            if best is None or value > best:
                best = value
            product = self._hid_products[index] if index < len(self._hid_products) else ""
            if is_gpu_sensor(product):
                gpu_best = value if gpu_best is None or value > gpu_best else gpu_best
            elif is_soc_sensor(product):
                soc_best = value if soc_best is None or value > soc_best else soc_best
        if valid == 0:
            self.status.fail("temps", "no plausible temperature readings from IOHID")
            return result
        self.status.ok("temps")
        result["max"] = round(best, 2)
        result["gpu_max"] = round(gpu_best, 2) if gpu_best is not None else None
        result["soc_max"] = round(soc_best, 2) if soc_best is not None else None
        result["n"] = valid
        self._temps_cache = dict(result)
        return result

    # -- game process ------------------------------------------------------- #

    def _ensure_game(self, scan: bool = False) -> None:
        if self.bindings is None:
            return
        now = time.monotonic()
        if self._game_pid is not None and not _pid_alive(self._game_pid):
            self._game_pid = None
            self._game_prev_total = None
            self._thread_prev = {}
        if self._game_pid is not None:
            return
        if not scan and now < self._next_game_scan:
            return
        self._next_game_scan = now + GAME_SCAN_INTERVAL_S
        try:
            pid = find_game_pid(self.game_name, self.bindings)
        except Exception as exc:
            self.status.fail("game_process", str(exc))
            return
        self.status.ok("game_process")
        if pid is not None:
            self._game_pid = pid
            self._game_prev_total = None
            self._thread_prev = {}
            info = self._proc_taskinfo(pid)
            if info is not None:
                self._game_prev_total = info[0]
        else:
            # Nothing to read per-thread either; not a source failure.
            self.status.ok("game_threads")

    def _proc_taskinfo(self, pid: int):
        """(total user+system mach ticks, resident bytes) for a pid, or None."""
        buffer = ctypes.create_string_buffer(PROC_TASKINFO_SIZE)
        try:
            rc = self.bindings.libproc.proc_pidinfo(
                pid, PROC_PIDTASKINFO, 0, buffer, PROC_TASKINFO_SIZE)
        except Exception as exc:
            self.status.fail("game_process", str(exc))
            return None
        if rc != PROC_TASKINFO_SIZE:
            return None
        values = struct.unpack_from("<6Q12i", buffer.raw, 0)
        resident = int(values[1])
        total = int(values[2]) + int(values[3])
        return total, resident

    def _sample_game(self, dt: float) -> dict:
        game = {"pid": None, "cpu_pct": None, "rss_mb": None, "threads": None}
        if self.bindings is None:
            return game
        self._ensure_game()
        pid = self._game_pid
        if pid is None:
            return game
        info = self._proc_taskinfo(pid)
        if info is None:
            self._game_pid = None
            self._game_prev_total = None
            self._thread_prev = {}
            return game
        total, resident = info
        game["pid"] = pid
        game["rss_mb"] = round(resident / (1024.0 * 1024.0), 1)
        if self._game_prev_total is not None and dt > 0:
            delta = total - self._game_prev_total
            if delta >= 0:
                seconds = ticks_to_seconds(delta, self._timebase[0], self._timebase[1])
                game["cpu_pct"] = round(seconds / dt * 100.0, 2)
        self._game_prev_total = total
        game["threads"] = self._sample_game_threads(pid, dt)
        return game

    def _libproc_game_threads(self, pid: int, dt: float):
        """(records, None) from libproc, or (None, reason) when it cannot read."""
        try:
            thread_ids = _list_thread_ids(pid, self.bindings)
        except Exception as exc:
            return None, f"thread list failed: {exc}"
        if not thread_ids:
            return None, "thread list was empty"
        current = []
        last_error = None
        for tid in thread_ids:
            try:
                info = _read_proc_threadinfo(pid, tid, self.bindings)
            except Exception as exc:
                last_error = exc
                continue
            current.append((tid, info["total_time"], info["name"]))
        if not current:
            return None, f"thread info failed: {last_error or 'no readable threads'}"
        records, self._thread_prev = thread_cpu_records(
            self._thread_prev, current, dt, limit=THREAD_TOP_N)
        return records, None

    def _sample_game_threads(self, pid: int, dt: float):
        records, reason = self._libproc_game_threads(pid, dt)
        if records is not None:
            self.status.ok("game_threads")
            return records
        self._thread_prev = {}
        if not self._ps_fallback_noted:
            self._ps_fallback_noted = True
            sys.stderr.write(
                f"perf_monitor: note: libproc thread sampling unavailable ({reason}); "
                "falling back to ps -M\n")
        try:
            result = subprocess.run(
                ["ps", "-M", "-p", str(pid)],
                capture_output=True, text=True, timeout=3.0)
        except (OSError, subprocess.SubprocessError) as exc:
            self.status.fail(
                "game_threads", f"ps fallback failed: {exc} (libproc: {reason})")
            return None
        if result.returncode != 0:
            self.status.fail(
                "game_threads", f"ps -M exited {result.returncode} (libproc: {reason})")
            return None
        threads = [dict(row, tid=None) for row in parse_ps_threads(result.stdout)]
        self.status.ok("game_threads")
        return threads[:THREAD_TOP_N]


# --------------------------------------------------------------------------- #
# commands
# --------------------------------------------------------------------------- #

def cmd_probe(args) -> int:
    sampler = Sampler()
    sampler.open()
    try:
        sampler.prime()
        # Two intervals: the first delta after a fresh subscription may be
        # coalesced by the GPU PMU, the second one is the probe's sample.
        time.sleep(PROBE_SETTLE_S)
        sampler.collect(PROBE_SETTLE_S)
        time.sleep(PROBE_SETTLE_S)
        now = time.monotonic()
        dt = max(now - (sampler._prev_mono or now), 1e-3)
        fields = sampler.collect(dt)
        epoch = time.time()
        sample = build_sample(epoch, _local_now_iso(epoch), dt, **fields)
        snapshot = sampler.status.snapshot()
        rows = []
        for name in SOURCE_NAMES:
            reason = snapshot.get(name, "not checked")
            if reason is None:
                detail = "ok"
                if name == "gpu_freq_table" and sampler.freq_table_mhz:
                    freqs = ", ".join(f"{value:g}" for value in sampler.freq_table_mhz)
                    detail = f"ok ({len(sampler.freq_table_mhz)} freqs: {freqs} MHz)"
                elif name == "gpu_freq_mapping" and isinstance(sampler._pstate_map, dict):
                    mapped = sorted(sampler._pstate_map, key=lambda s: int(s[1:]))
                    unmapped = getattr(sampler, "pstate_states_total", len(mapped)) - len(mapped)
                    detail = f"ok ({mapped[0]}..{mapped[-1]} -> table, macmon convention"
                    detail += (f"; {unmapped} higher states unmapped: a sample using them gets MHz null)"
                               if unmapped > 0 else ")")
                elif name == "temps":
                    detail = f"ok ({sample['temps_c']['n']} readings)"
                elif name == "fans":
                    fans = sample.get("fans")
                    if fans:
                        rpms = ", ".join(str(value) for value in fans["rpm"])
                        maxes = ", ".join(
                            "-" if value is None else str(value)
                            for value in fans["max_rpm"])
                        detail = f"ok ({len(fans['rpm'])} fan(s): {rpms} rpm, max {maxes} rpm"
                        if sampler.fan_target_rpm is not None:
                            detail += f", target {sampler.fan_target_rpm} rpm"
                        detail += ")"
                    else:
                        detail = "ok (no fans)"
                elif name == "game_process":
                    pid = sample["game"]["pid"]
                    detail = f"ok (pid {pid})" if pid else "ok (no Cyberpunk2077 running)"
                rows.append([name, detail])
            else:
                rows.append([name, f"unavailable: {reason}"])
        _print_table(["source", "status"], rows)
        print()
        print("sample:")
        print(json.dumps(sample, indent=2, ensure_ascii=False))
        core_ok = all(snapshot.get(name) is None for name in CORE_SOURCES)
        return 0 if core_ok else 1
    finally:
        sampler.close()


def _wait_until(deadline: float, wake_fd: int, stop_flag: dict) -> bool:
    """Sleep until `deadline`; returns False when a stop signal arrived."""
    while True:
        if stop_flag.get("stop"):
            return False
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return True
        try:
            if wake_fd >= 0:
                ready, _, _ = select.select([wake_fd], [], [], remaining)
            else:
                ready = select.select([], [], [], min(remaining, 0.1))[0]
        except (OSError, ValueError):
            return not stop_flag.get("stop")
        if ready and wake_fd >= 0:
            try:
                os.read(wake_fd, 512)
            except OSError:
                pass
        if stop_flag.get("stop"):
            return False


def default_out_path() -> str:
    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    return os.path.join(DEFAULT_MONITOR_DIR, f"monitor-{stamp}.jsonl")


def cmd_record(args) -> int:
    interval = float(args.interval)
    if not (interval > 0):
        raise PerfError("--interval must be positive")
    duration = args.duration
    if duration is not None and float(duration) < 0:
        raise PerfError("--duration must not be negative")
    pidfile = _abs(args.pidfile or DEFAULT_PIDFILE)
    state = pidfile_state(pidfile)
    if state["state"] == "live":
        raise Refusal(
            f"recorder already running (pid {state['pid']}, out {state.get('out') or '-'}); "
            "stop it first")
    if state["state"] == "stale":
        try:
            os.unlink(pidfile)
        except OSError:
            pass
        sys.stderr.write(
            f"perf_monitor: removed stale pidfile {_display_path(pidfile)}: {state.get('reason')}\n")

    out_path = _abs(args.out) if args.out else default_out_path()
    Path(out_path).parent.mkdir(parents=True, exist_ok=True)
    write_atomic(pidfile, json.dumps({
        "pid": os.getpid(),
        "out": out_path,
        "started": _local_now_iso(),
    }, ensure_ascii=False).encode("utf-8"))

    sampler = Sampler()
    file_handle = None
    wake_r = wake_w = -1
    old_wakeup = -1
    old_handlers = {}
    stop_flag = {"stop": False, "signal": None}

    def _on_signal(signum, _frame):
        stop_flag["stop"] = True
        stop_flag["signal"] = signum

    samples = 0
    start_mono = time.monotonic()
    prev_mono = start_mono
    try:
        for sig in (signal.SIGINT, signal.SIGTERM):
            old_handlers[sig] = signal.signal(sig, _on_signal)
        try:
            wake_r, wake_w = os.pipe()
            os.set_blocking(wake_r, False)
            os.set_blocking(wake_w, False)
            old_wakeup = signal.set_wakeup_fd(wake_w)
        except (OSError, ValueError):
            wake_r = wake_w = -1
        sampler.open()
        sampler.prime()
        prev_mono = time.monotonic()
        start_mono = prev_mono
        file_handle = open(out_path, "a", encoding="utf-8")
        print(f"recording -> {_display_path(out_path)} (interval {interval:g}s, "
              + (f"duration {float(duration):g}s)" if duration is not None
                 else "until SIGINT/SIGTERM)"))
        sys.stdout.flush()
        tick = 0
        while True:
            tick += 1
            if duration is not None and tick * interval > float(duration) + 1e-9:
                break
            deadline = start_mono + tick * interval
            if not _wait_until(deadline, wake_r, stop_flag):
                break
            now_mono = time.monotonic()
            dt = now_mono - prev_mono
            prev_mono = now_mono
            epoch = time.time()
            fields = sampler.collect(dt)
            record = build_sample(epoch, _local_now_iso(epoch), dt, **fields)
            file_handle.write(sample_to_line(record) + "\n")
            file_handle.flush()
            samples += 1
    finally:
        try:
            if old_wakeup != -1:
                signal.set_wakeup_fd(old_wakeup)
        except (OSError, ValueError):
            pass
        for sig, handler in old_handlers.items():
            try:
                signal.signal(sig, handler)
            except (OSError, ValueError):
                pass
        for fd in (wake_r, wake_w):
            if fd >= 0:
                try:
                    os.close(fd)
                except OSError:
                    pass
        sampler.close()
        if file_handle is not None:
            try:
                file_handle.close()
            except OSError:
                pass
        _remove_pidfile_if_ours(pidfile, os.getpid())

    elapsed = time.monotonic() - start_mono
    if stop_flag.get("signal"):
        print(f"stopped by signal {stop_flag['signal']}: {samples} sample(s) in "
              f"{elapsed:.1f} s -> {_display_path(out_path)}")
    else:
        print(f"done: {samples} sample(s) in {elapsed:.1f} s -> {_display_path(out_path)}")
    return 0


def cmd_stop(args) -> int:
    pidfile = _abs(args.pidfile or DEFAULT_PIDFILE)
    state = pidfile_state(pidfile)
    if state["state"] == "missing":
        raise PerfError(f"no recorder running (no pidfile {_display_path(pidfile)})")
    if state["state"] == "stale":
        try:
            os.unlink(pidfile)
        except OSError:
            pass
        raise PerfError(f"no recorder running: removed stale pidfile ({state.get('reason')})")
    pid = state["pid"]
    print(f"stopping recorder pid {pid} ({_display_path(state.get('out') or '-')})")
    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        _remove_pidfile_if_ours(pidfile, pid)
        print("process already gone; removed its pidfile")
        return 0
    except PermissionError as exc:
        raise PerfError(f"cannot signal pid {pid}: {exc}") from exc
    started_wait = time.monotonic()
    deadline = started_wait + STOP_WAIT_S
    while time.monotonic() < deadline:
        if not _pid_alive(pid):
            break
        time.sleep(0.1)
    if _pid_alive(pid):
        print(f"recorder pid {pid} is still running after {STOP_WAIT_S:g} s")
        return 1
    _remove_pidfile_if_ours(pidfile, pid)
    print(f"recorder stopped after {time.monotonic() - started_wait:.1f} s")
    return 0


def cmd_status(args) -> int:
    pidfile = _abs(args.pidfile or DEFAULT_PIDFILE)
    state = pidfile_state(pidfile)
    if state["state"] == "live":
        out = state.get("out")
        count = 0
        if out and os.path.isfile(out):
            try:
                with open(out, "r", encoding="utf-8", errors="replace") as fh:
                    count = sum(1 for line in fh if line.strip())
            except OSError:
                count = 0
        print("recorder: running")
        print(f"  pid:     {state['pid']}")
        print(f"  file:    {_display_path(out) if out else '-'}")
        print(f"  started: {state.get('started') or '-'}")
        print(f"  samples: {count}")
        return 0
    reason = state.get("reason")
    print(f"recorder: not running ({state['state']}{': ' + reason if reason else ''})")
    print(f"  pidfile: {_display_path(pidfile)}")
    return 1


def _fmt(value, digits=2, suffix=""):
    if value is None:
        return "-"
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, int):
        return f"{value}{suffix}"
    return f"{value:.{digits}f}{suffix}"


def cmd_summarize(args) -> int:
    path = _abs(args.path)
    if not os.path.isfile(path):
        raise PerfError(f"recording not found: {path}")
    samples, skipped = load_samples(path)
    if skipped:
        sys.stderr.write(
            f"perf_monitor: skipped {skipped} unparsable line(s) in {_display_path(path)}\n")
    start_epoch = _parse_iso_epoch(args.from_iso) if args.from_iso else None
    end_epoch = _parse_iso_epoch(args.to_iso) if args.to_iso else None
    if start_epoch is not None and end_epoch is not None and end_epoch < start_epoch:
        raise PerfError("--to is before --from")
    summary = summarize_window(samples, start_epoch, end_epoch)
    if args.json:
        print(json.dumps(summary, indent=2, ensure_ascii=False))
        return 0 if summary["samples"] else 1
    if not summary["samples"]:
        print(f"no samples in the requested window of {_display_path(path)}")
        return 1

    print(f"file:    {_display_path(path)}")
    print(f"window:  {summary['start']} -> {summary['end']}")
    print(f"samples: {summary['samples']}  duration {summary['duration_s']:.2f} s  "
          f"dt mean {_fmt(summary['dt_mean'], 3)} s")
    power = summary["gpu_power_w"]
    print(f"GPU power W:         mean {_fmt(power['mean'], 3)}  max {_fmt(power['max'], 3)}  "
          f"(n={power['n']})")
    util = summary["gpu_util_device"]
    print(f"GPU util device %:   mean {_fmt(util['mean'], 1)}  max {_fmt(util['max'], 1)}")
    print(f"GPU active share:    {_fmt(None if summary['gpu_active_share'] is None else summary['gpu_active_share'] * 100, 1, '%')}")
    shares = summary["pstate_share"]
    if shares:
        print("GPU P-state mix (share of active time):")
        for state in sorted(shares, key=lambda s: (-shares[s], s)):
            print(f"  {state:<5} {shares[state] * 100:6.2f}%")
        print(f"top state: {summary['top_pstate']} "
              f"({summary['top_pstate_share'] * 100:.2f}% of active time)")
    else:
        print("GPU P-state mix:     -")
    if summary["active_mhz_mean"] is None:
        print("GPU active MHz:      - (frequency mapping unavailable or ambiguous)")
    else:
        print(f"GPU active MHz:      mean {summary['active_mhz_mean']:.1f}")
    temps = summary["temps_c"]
    print(f"temperatures C:      max {_fmt(temps['max'], 1)}  "
          f"gpu {_fmt(temps['gpu_max'], 1)}  soc {_fmt(temps['soc_max'], 1)}")
    fans = summary["fans"]
    if fans["n"]:
        print(f"fans RPM:            mean {_fmt(fans['rpm_mean'], 1)}  max {_fmt(fans['rpm_max'], 1)}  "
              f"of max mean {_fmt(fans['pct_of_max_mean'], 1, '%')}  "
              f"max {_fmt(fans['pct_of_max_max'], 1, '%')}  (n={fans['n']})")
    else:
        print("fans RPM:            -")
    print(f"thermal pressure max: {_fmt(summary['thermal_pressure_max'])}  "
          f"(counts {summary['thermal_pressure_counts']})")
    if summary["throttle_deltas"] is None:
        print("throttler deltas:    -")
    else:
        deltas = ", ".join(f"{name}={value}" for name, value in
                           sorted(summary["throttle_deltas"].items()))
        print(f"throttler deltas:    {deltas}")
    game = summary["game_cpu_pct"]
    print(f"game CPU %:          mean {_fmt(game['mean'], 2)}  max {_fmt(game['max'], 2)}  "
          f"(n={game['n']})  rss max {_fmt(summary['game_rss_mb_max'], 1, ' MB')}  "
          f"present {_fmt(None if summary['game_present_share'] is None else summary['game_present_share'] * 100, 1, '%')}")
    clusters = summary["cpu_cluster_active_frac"]
    print("CPU cluster active:  " + "  ".join(
        f"{cluster} {_fmt(None if clusters[cluster] is None else clusters[cluster] * 100, 1, '%')}"
        for cluster in CPU_CLUSTERS))
    return 0


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="perf_monitor.py",
        description="Sudoless power/clock telemetry recorder and summarizer "
                    "(IOReport, IOKit, IOHID, Darwin notifications, libproc).",
    )
    sub = parser.add_subparsers(dest="command", metavar="COMMAND")
    sub.required = True

    def add(name, help_text):
        return sub.add_parser(name, help=help_text, description=help_text)

    p_probe = add("probe", "One-shot check of every source plus one sample.")
    p_probe.set_defaults(func=cmd_probe)

    p_record = add("record", "Sample until --duration or SIGINT/SIGTERM, one JSON line per sample.")
    p_record.add_argument("--interval", type=float, default=1.0, metavar="SEC",
                          help="seconds between samples (default 1.0)")
    p_record.add_argument("--duration", type=float, default=None, metavar="SEC",
                          help="stop after this many seconds (default: until signalled)")
    p_record.add_argument("--out", metavar="PATH", default=None,
                          help="output JSONL (default out/perf/monitor/monitor-YYYYmmdd-HHMMSS.jsonl)")
    p_record.add_argument("--pidfile", metavar="PATH", default=None,
                          help=f"recorder pidfile (default {DEFAULT_PIDFILE})")
    p_record.set_defaults(func=cmd_record)

    p_stop = add("stop", "SIGTERM the recorder named in the pidfile and wait up to 5 s.")
    p_stop.add_argument("--pidfile", metavar="PATH", default=None,
                        help=f"recorder pidfile (default {DEFAULT_PIDFILE})")
    p_stop.set_defaults(func=cmd_stop)

    p_status = add("status", "Report whether a recorder is running, its file and sample count.")
    p_status.add_argument("--pidfile", metavar="PATH", default=None,
                          help=f"recorder pidfile (default {DEFAULT_PIDFILE})")
    p_status.set_defaults(func=cmd_status)

    p_sum = add("summarize", "Aggregate a recording (optionally an ISO-8601 window).")
    p_sum.add_argument("path", metavar="PATH", help="recording JSONL")
    p_sum.add_argument("--from", dest="from_iso", metavar="ISO", default=None,
                       help="window start (ISO-8601; naive means local time)")
    p_sum.add_argument("--to", dest="to_iso", metavar="ISO", default=None,
                       help="window end (ISO-8601; naive means local time)")
    p_sum.add_argument("--json", action="store_true", help="print the summary dict as JSON")
    p_sum.set_defaults(func=cmd_summarize)

    return parser


def main(argv=None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except Refusal as exc:
        sys.stderr.write(f"perf_monitor: refused: {exc}\n")
        return 2
    except PerfError as exc:
        sys.stderr.write(f"perf_monitor: error: {exc}\n")
        return 1
    except KeyboardInterrupt:
        sys.stderr.write("perf_monitor: interrupted\n")
        return 1


if __name__ == "__main__":
    sys.exit(main())
