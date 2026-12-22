# macwall_observer — measure-only Metal pass profiler and light frame telemetry (v0.5.0)

A RED4ext plugin for Epic 2.5 macOS (`Cyberpunk 2077.app`), built the same way as
[`porting/macwall_gateway/`](../macwall_gateway/): UUID-gated, config next to the
dylib, logging mirrored to stdout as `[mwobs] ...`.

**MacWall Observer is an observer.** It measures and logs what the game's Metal work does, and by
default it never changes what the game renders or how fast it runs: no load/store action changes,
no skipped work, no pipeline edits. The one exception is the opt-in `fg_motion_from_scaler`
experiment below, which is off by default and measured to save no GPU time. It never touches the
game's own pass descriptors either (a descriptor is copied before a sample-buffer attachment is
added to the copy).

## What it does not do (current limits)

- **It is not an optimizer and it is not prepared to be one.** There are no optimization code
  paths in the plugin, no hook points designed for them and no config keys for them.
- **It is the intended foundation for possible future optimization work, and two directions are
  kept open on purpose:** the plugin may eventually grow an optimizer mode of its own (e.g. a
  custom frame-generation path behind an opt-in switch), or a separate optimizer plugin may be
  built instead, using what MacWall Observer measures. No decision between the two has been made;
  neither is designed, planned or scheduled, and nothing of either exists in this code.
- **The fps gain measured on this Mac did not come from the plugin.** Real fps went ~28 -> ~50
  with frame generation on (78 with it off) after the `Stage 0 · balanced` settings preset was
  applied by `tools/perf_bench.py` and the TUI PERF page. The tooling applies settings presets and
  measures benchmark runs; the plugin measures the frame.
- **`fg_motion_from_scaler` is an experiment, not a fix or an optimization.** It is off by default
  and measured to save no GPU time (see v0.4 below).

## What it does

1. **Gate.** Checks the game image UUID (`C2BDBD51-5F20-3C93-BBC2-8A0A3C7D36D6`) like
   the Gateway. A mismatch logs and attaches nothing.
2. **Class discovery.** On the game's device (`MTLCreateSystemDefaultDevice`) creates one
   throwaway queue, command buffer and encoder of each kind (render, parallel render,
   compute, blit, acceleration structure, resource state) inside the plugin's
   `thread_local` internal guard and learns the concrete driver classes. It swizzles
   only those classes (`class_addMethod` + `method_setImplementation` with the saved
   original IMP; every hook calls the original; never double-hooks; a missing selector
   skips that hook and is logged once).
3. **Always-on light telemetry** (`telemetry = true`). One `addCompletedHandler` per
   command buffer (added in the `commit` hook) writes `GPUStartTime`/`GPUEndTime` into
   a fixed 2048-slot ring (lock-free, no allocation per command buffer beyond the
   handler block). Present calls (`presentDrawable:`, `presentDrawable:atTime:`,
   `presentDrawable:afterMinimumDuration:` on the command-buffer class and
   `-[CAMetalDrawable present]`, `presentAtTime:`, `presentAfterMinimumDuration:`)
   mark frame boundaries in a fixed 1024-slot frame ring (slot claimed with an atomic fetch_add, since presents can come from more than one thread). Each drawable counts once:
   a drawable handed to `presentDrawable:` is marked, and its later drawable-level
   `present` (Metal may present through it from a scheduled handler) is not counted
   again; a drawable presented directly is counted at the drawable hook. A background thread writes
   `live.json` next to the dylib once per second through a tmp file + atomic rename:

   ```json
   {
     "schema": "macwall.observer.live.v1",
     "pid": 12345,
     "t": 1766260000.123,
     "fps_presented": 59.9,
     "presents": 60,
     "frame_ms_p05": 16.40,
     "frame_ms_p50": 16.71,
     "frame_ms_p95": 17.20,
     "frame_ms_max": 18.02,
     "gpu_busy_ms_p50": 14.22,
     "gpu_busy_ms_p95": 15.61,
     "cb_per_frame": 3.20,
     "fg_motion_from_scaler": false,
     "fg_motion_interpolators": 0,
     "fg_motion_substituted": 0,
     "fg_motion_fallback": 0,
     "profiling": false,
     "last_profile": "/path/to/red4ext/plugins/macwall_observer/profiles/profile-20261220-193000.json"
   }
   ```

   `frame_ms_*` are present intervals over the last second; `gpu_busy_ms_*` are the
   union of a frame's command-buffer GPU intervals; `cb_per_frame` is the mean command
   buffers per presented frame; `fg_motion_from_scaler` reports the opt-in switch and
   `fg_motion_interpolators` / `fg_motion_substituted` / `fg_motion_fallback` count the v0.4
   experiment (0 when off); `last_profile` is `null` until a profile was written.
4. **Profile capture** (only when armed). Armed by creating a file `profile.request`
   next to the dylib (the background thread polls once a second and deletes it; a request
   made while a capture is already armed stays pending and arms the next capture once the
   current one ends) or by `profile_on_start = true`. Captures the next `profile_frames` frames, then drops all
   profiling hooks back to the cheap path and writes
   `profiles/profile-YYYYmmdd-HHMMSS.json` next to the dylib.

   Per encoder: frame index, command buffer index, encoder index, type
   (`render` / `compute` / `blit` / `accel` / `resource-state` / `other`), encoder label
   and command buffer label, first 3 distinct pipeline-state labels, pipeline-set
   count, draw and dispatch call counts, and for render passes the attachment summary
   (each colour attachment + depth + stencil: pixel format, width x height, sample
   count, load action, store action, FNV-1a 64 hash of the texture pointer).

   Short encoder GPU start/end times come from an `MTLCounterSampleBuffer` at stage
   boundaries (render passes: vertex start/end + fragment start/end; compute, blit,
   accel and resource-state: encoder start/end). The plugin allocates one shared sample
   buffer per frame (4096 samples, extra buffers if a frame overflows; pool of buffers
   reused across frames), attaches it to a **copy** of the pass descriptor (or creates a
   `…WithDescriptor:` encoder for the descriptor-less variants), resolves it with
   `resolveCounterRange:` after the frame's command buffers completed, validates every
   sample against the command buffer's `GPUStartTime..GPUEndTime` window, and converts
   to ms relative to the frame's earliest GPU timestamp. If
   `supportsCounterSampling:MTLCounterSamplingPointAtStageBoundary` is unsupported (or
   there is no `MTLCommonCounterSetTimestamp` counter set), sampling is skipped,
   `counter_mode` is `"cb-only"`, encoder timings are `null` and a note says so.

   ```json
   {
     "schema": "macwall.observer.profile.v1",
     "game_uuid": "C2BDBD51-5F20-3C93-BBC2-8A0A3C7D36D6",
     "counter_mode": "stage-boundary",
     "calibration": { "cpu_start": 0, "gpu_start": 0, "timebase_numer": 1, "timebase_denom": 1 },
     "notes": ["..."],
     "frames": [
       {
         "index": 0,
         "present_interval_ms": 16.712,
         "gpu_busy_ms": 14.201,
         "command_buffers": [
           { "index": 0, "label": "", "gpu_start_ms": 0.0, "gpu_end_ms": 3.21, "gpu_ms": 3.21 }
         ],
         "encoders": [
           {
             "index": 0, "cb_index": 0, "cb_label": "", "type": "render", "label": "GBuffer",
             "pipelines": ["12345", "678"], "pipeline_sets": 42, "draws": 120, "dispatches": 0,
             "attachments": [
               { "slot": "color0", "pixel_format": "BGRA8Unorm", "pixel_format_id": 80,
                 "width": 2238, "height": 1398, "sample_count": 1,
                 "load_action": "clear", "store_action": "store", "texture_hash": "0a1b2c3d4e5f6071" }
             ],
             "gpu_start_ms": 0.120, "gpu_end_ms": 1.450, "gpu_ms": 1.330
           }
         ]
       }
     ]
   }
   ```

   `calibration` is `[device sampleTimestamps:gpuTimestamp:]` plus the mach timebase
   captured when arming, kept for cross-checking the GPU timestamp clock. `gpu_*_ms`
   are `null` when a timing was unavailable or failed validation. Encoder GPU ms is
   vertex-start..fragment-end for render passes and start..end otherwise (the same
   convention as MetalTrace's `gpu_profile.py`). The per-frame encoder cap is 1024
   (noted in `notes` if hit); if a command buffer of a capture never completes, a 3 s
   watchdog writes what resolved and says so in `notes`.
5. **Safety.** `thread_local` internal guard around all of the plugin's own Metal work;
   every hook is wrapped in `try/catch` and always calls the original exactly once;
   mutex-protected failure paths fall back to the original descriptor/encoder; any
   internal error only disables profiling, never the game. `enabled = false` attaches
   nothing. Config and live/profile files sit next to the dylib.

## Config — `macwall_observer.ini` next to `macwall_observer.dylib`

See `macwall_observer.ini.example`:

| key | default | meaning |
|---|---|---|
| `enabled` | `true` | `false` attaches nothing at all |
| `telemetry` | `true` | always-on light telemetry + `live.json` (commit/present hooks stay installed either way so a profile request can still arm) |
| `profile_frames` | `60` | frames captured per request (1..600) |
| `profile_on_start` | `false` | arm a capture as soon as the plugin loads |
| `fg_motion_from_scaler` | `false` | opt-in v0.4 experiment: create the frame interpolator with the upscaler's motion format and feed it the upscaler's motion vectors (does not save GPU time; see v0.4 below) |

## Build (Release, arm64)

```sh
cmake -S porting/macwall_observer -B out/macwall-observer-build -G Ninja -DCMAKE_BUILD_TYPE=Release
cmake --build out/macwall-observer-build
codesign --force --sign - out/macwall-observer-build/macwall_observer.dylib
```

Output: `out/macwall-observer-build/macwall_observer.dylib` (exports `Main`, `Query`,
`Supports`). Compiles with `-Wall -Wextra` and no warnings. Install by copying the
dylib (ad-hoc signed) and `macwall_observer.ini` into
`<game>/red4ext/plugins/macwall_observer/`; the plugin creates `live.json`,
`profiles/` and reads/deletes `profile.request` there.

## Arming a capture

```sh
touch "<game>/red4ext/plugins/macwall_observer/profile.request"   # within ~1 s the capture arms
```

The `[mwobs]` log reports: classes and counter sampling at load, `profile armed`,
`profile capture started: frame 0 of N`, `profile written: <path>`, `profile disarmed`,
`profiling hooks installed/removed`.

## Summarising with `tools/perf_passes.py`

```sh
python3 -I tools/perf_passes.py summarize <profile.json> [--top 25] [--json]
```

Prints per-frame totals (present interval, GPU busy union, encoder GPU sum, draws /
dispatches), the top `--top` encoder groups (fingerprinted by type + attachment
formats/sizes + first pipeline label; mean GPU ms per frame, share of the frame's GPU
busy time, draws/dispatches per frame), and a render-pass attachment census (load/store
action counts, MSAA attachments, attachments stored at full output resolution, and an
estimated DRAM traffic per frame at the observed frame rate). `--top 0` shows all
groups; `--json` prints the `macwall.observer.passes.v1` summary document. Tests:
`python3 -I tools/test_perf_passes.py`.

## Credits

Swizzling structure, throwaway-encoder class discovery, sample-buffer attachment
handling, timestamp validation and the pixel-format table are ported from
`cp2077-metalfx-denoiser MetalTrace.mm (MIT, Cyberpunk 2077 macOS Modding Community)`
and from VXpro's `shims/vxprof.m` (the compute/blit/accel descriptor-swap and
sample-buffer pattern). Ideas used with care; the code here is measure-only.

## Not verifiable without running the game

- That `MTLCreateSystemDefaultDevice` in the plugin returns the game's device object and
  that the discovered private CB/encoder classes are the ones the game instantiates
  (the research says the game uses Metal 3 `MTLCommandBuffer`/encoders; if the game's
  queue produces a subclass the class-chain lookup still finds the original IMP, but
  only the discovered classes are swizzled).
- `-[CAMetalDrawable present]` class presence in QuartzCore (MetalTrace hooks it, so it
  is expected; if missing it is logged once and only command-buffer presents count).
- The real `loadAction`/`storeAction`/`sampleCount`/`sampleBufferAttachments` values on
  the game's pass descriptors, the number of encoders per frame, and whether the game
  uses parallel render encoders or resource-state encoders at all.
- That GPU timestamp counters are 1 ns/tick on this GPU (verified indirectly by the
  `GPUStartTime..GPUEndTime` window check; calibration values are stored in the
  profile).
- The cost of the cheap path on the game (one completed handler per command buffer +
  one associated-object lookup per commit/present).

## Live history

Every `live.json` line is also appended to `live-<pid>.jsonl` next to the dylib, one line per
second for the whole session (the newest 10 session files are kept), so a run can be read
back afterwards.

## Capturing a useful profile

Frame boundaries are presents. With frame generation on, the game presents two frames
per rendered frame, so one captured "frame" holds either half of the real frame's work
or the interpolation work. For the pass map (where the real frame's GPU time goes),
capture with frame generation **off**; capture again with it on to measure what the
interpolator itself costs. Every capture adds stage-boundary sample attachments, which
can cost the driver some pass merging, so absolute times in a capture read slightly high;
compare passes within one capture, and use `live.json` (no sampling) for frame totals.

## Stress test (run before installing a changed build)

`porting/macwall_observer/tests/run_stress.sh [--tsan] [runs]` builds the plugin, then runs
`tests/stress.mm`: 8 threads encode render, compute and blit work (indexed draws included)
into one command queue while the main thread presents, and a capture is armed through
`profile.request` the same way as in the game. Every run must finish and write a profile;
`--tsan` adds one ThreadSanitizer run that fails on any data race in the plugin. It
reproduced the v0.1 capture crash (draw counters read the frame's encoder vector while
other threads appended to it) before the fix and passes after it.

## v0.2 additions

- **Pipeline names.** The game creates its pipelines unlabelled, so v0.1 profiles showed
  `pso:-`. v0.2 hooks the device's pipeline factories (all ten render/compute variants,
  synchronous and asynchronous; always on, since pipeline creation is rare) and attaches the
  shader function names to each new pipeline (`vs=<vertex> fs=<fragment>`, `cs=<kernel>`);
  asynchronous factories get a wrapping completion handler that tags the pipeline before the
  game's handler runs. An explicit pipeline label still wins. Pipelines created before the
  plugin loads stay unnamed.
- **Stage timings.** Render passes now also record `vertex_start_ms`/`vertex_end_ms` and
  `fragment_start_ms`/`fragment_end_ms` (each pair only when both samples passed the window
  check). `tools/perf_passes.py` credits render passes with those stage intervals only, so the
  binning/waiting gap between vertex and fragment work is no longer counted as the pass's cost.

## v0.3 additions

- **Frame interpolator observation** (always on, logs only). The MetalFX
  `MTLFXFrameInterpolatorDescriptor` factories are hooked: each interpolator the game creates is
  logged (`fg interpolator created: ...` with input/output sizes and texture formats), and the first
  three `encodeToCommandBuffer:` calls log the textures and settings the game passes
  (`fg interpolator encode: ... uiComposited=... dt=... fov=...`).
- **Dispatch sizes.** Captures record the first 32 dispatches of every compute encoder as
  `dispatch_dims` (`["groups", gx, gy, gz, tx, ty, tz]`, `"threads"` for `dispatchThreads:`,
  `"indirect"` when the size is in a GPU buffer). `python3 tools/perf_passes.py encoders <profile>
  --match computeLuminance` prints them per encoder with the thread totals, which shows how much of
  the GPU a pass can occupy.

## v0.4: the `fg_motion_from_scaler` experiment (opt-in) and what the frame-generation harness showed

The v0.3 log shows the game creates its MetalFX frame interpolator with **no motion format**
and binds its **depth texture as the motion texture** (`motion=Depth32Float_Stencil8 1119x699`),
with the upscaler attached (`scaler=set`) and a motion scale of (1119, 699). With
`fg_motion_from_scaler = true` the plugin creates the interpolator with the upscaler's motion
format and, on every encode, hands it the motion texture and motion scale the upscaler used
that frame, restoring the game's values afterwards. If MetalFX refuses the changed descriptor,
the game's original interpolator is created; if the upscaler has no motion texture of the right
format on a frame, a private zero-motion texture is passed instead, so the interpolator never
sees a format it was not created for. `live.json` reports `fg_motion_interpolators`,
`fg_motion_substituted` and `fg_motion_fallback`. The fallback texture is allocated once per
interpolator and cleared with a render pass on the game's command buffer just before the
interpolator encode, so the encode thread never creates a queue or waits on the GPU. The
game's motion texture and scale are restored on every path out of the encode hook.

`tests/fg_harness.mm` reproduces the game's setup with real MetalFX. Measured on this M1 Max,
the 29-dispatch chain that starts with `computeLuminance` (a luminance pyramid and a
coarse-to-fine pass back up: optical-flow estimation at output resolution) costs **4.48 ms with
or without real motion vectors**: MetalFX's interpolator always estimates flow itself. So this
option does **not** recover GPU time; it only gives the interpolator true motion vectors, whose
effect on image quality is untested. It is an experiment, off by default. The harness also confirms the cost is
MetalFX's own at 2238x1398 (4.5 ms here vs 4.7 ms in game), not the game's doing.


## v0.5.0: renamed from MacWall Perf, no functional change

- The plugin is now **MacWall Observer**: `macwall_observer.dylib`, `macwall_observer.ini`,
  `<game>/red4ext/plugins/macwall_observer/`, `[mwobs]` log lines and `MWOBS_*` test env vars.
- `live.json`, `live-<pid>.jsonl` and profiles use the `macwall.observer.*` schema strings; the tools
  accept both `macwall.observer.*` and the old `macwall.perf.*` strings, and look in
  `red4ext/plugins/macwall_observer/` first with a fallback to `red4ext/plugins/macwall_perf/`.
- `scripts/install_observer_plugin.sh` migrates an old `macwall_perf` install (keeps the user's ini
  values, moves `profiles/` and `live*.json*`, removes the old folder) and has `--dry-run`.

## v0.4.1: fixes and hardening

- **Capture timeout race.** `ProfileCbCompleted` checks `frame->resolved` under the frame
  lock before touching a command-buffer record, and `BuildProfileJson` snapshots each frame
  under its lock, so a late completion after the 3 s watchdog cannot race the profile writer.
- **Unload lifetime.** The control thread is joinable and waits on a condition variable
  (one wakeup per second, immediate stop, joined in `ControlStop`). The capture watchdog is
  a cancellable dispatch source; `ProfileShutdown` sets a shutting-down flag, cancels the
  watchdogs and drains the resolve queue before unload returns.
- **`profile.request` during a capture.** A request created while a capture is armed is no
  longer deleted and dropped: it stays pending (logged once) and arms the next capture.
- **Sample buffers.** Frames abandoned at a capture timeout return their counter sample
  buffers to the pool; `ProfileShutdown` releases the pool.
- **Present work with `telemetry = false`.** Present hooks skip the telemetry ring writes
  and the drawable association when telemetry is off and no capture is armed (a capture
  still arms and still counts frames once).
- **Telemetry completions.** Command-buffer completions that arrive out of order are
  consumed through a small bitmap window instead of a single watermark, and a stale
  completion no longer overwrites a ring slot that a later commit already reused.
- **Per-interpolator encode log.** The first-3-encodes log cap is per interpolator instead
  of global, so a second interpolator also logs its first encodes.
- Removed the unused `ProfileHooksInstalled()` declaration/definition.
