#!/bin/bash
# Multithreaded stress test for macwall_observer's capture path, outside the game.
# 8 threads encode render/compute/blit work (indexed draws included) while the main
# thread presents; a capture is armed through profile.request exactly as in the game.
# Runs the release build N times (default 10) and, with --tsan, once under
# ThreadSanitizer, which fails on any data race in the plugin.
#   porting/macwall_observer/tests/run_stress.sh [--tsan] [runs]
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../../.." && pwd)"
WORK="$ROOT/out/macwall-observer-stress"
TSAN=0; RUNS=10
for a in "$@"; do case "$a" in --tsan) TSAN=1 ;; *) RUNS="$a" ;; esac; done
mkdir -p "$WORK"
build() { # $1 = build dir, $2 = extra flags
  cmake -S "$ROOT/porting/macwall_observer" -B "$1" -G Ninja -DCMAKE_BUILD_TYPE=RelWithDebInfo \
    -DCMAKE_CXX_FLAGS="$2" -DCMAKE_OBJCXX_FLAGS="$2" -DCMAKE_SHARED_LINKER_FLAGS="$2" >/dev/null
  cmake --build "$1" >/dev/null
  clang++ -std=c++20 -fobjc-arc -O1 -g $2 "$ROOT/porting/macwall_observer/tests/stress.mm" -o "$1/stress" \
    -framework Metal -framework QuartzCore -framework Foundation "$1/macwall_observer.dylib" -Wl,-rpath,"$1"
}
run_once() { # $1 = binary, $2 = log
  local dir="$WORK/run"; rm -rf "$dir"; mkdir -p "$dir"
  "$1" "$dir" 8 >"$2" 2>&1 || return 1
  grep -q 'profile written' "$2" || return 1
  # The profile must carry the shader names of the async (unlabelled) pipeline and
  # per-stage render timings.
  local profile; profile="$(ls -t "$dir"/profiles/*.json 2>/dev/null | head -1)"
  [[ -n "$profile" ]] || return 1
  grep -q '"vs=vs fs=fs"' "$profile" || { echo "missing pipeline names in $profile" >>"$2"; return 1; }
  grep -q '"fragment_start_ms"' "$profile" || { echo "missing stage timings in $profile" >>"$2"; return 1; }
}
build "$WORK/release" ""
pass=0
for i in $(seq 1 "$RUNS"); do
  if run_once "$WORK/release/stress" "$WORK/release-$i.log"; then pass=$((pass + 1)); fi
done
echo "release: $pass/$RUNS runs completed with a written profile"
# Frame-generation harness: the game's MetalFX setup (upscaler + interpolator with the
# depth texture bound as motion). Both modes must run clean and write a profile; with
# the motion experiment on, every encode must get the upscaler's motion vectors.
clang++ -std=c++20 -fobjc-arc -O1 -g "$ROOT/porting/macwall_observer/tests/fg_harness.mm" -o "$WORK/release/fg_harness" \
  -framework Metal -framework MetalFX -framework QuartzCore -framework Foundation \
  "$WORK/release/macwall_observer.dylib" -Wl,-rpath,"$WORK/release"
fg_ok=0
for m in 0 1; do
  d="$WORK/fg$m"; rm -rf "$d"; mkdir -p "$d"
  if MWOBS_FG_MOTION=$m "$WORK/release/fg_harness" "$d" 6 >"$WORK/fg$m.log" 2>&1 \
     && grep -q 'profile written' "$WORK/fg$m.log"; then
    line="$(grep 'fg harness done' "$WORK/fg$m.log")"; echo "fg harness: $line"
    if [[ "$m" -eq 0 ]] || python3 -I -c "import re,sys; m=re.search(r'frames=(\d+) fix=1 patched=1 substituted=(\d+) fallback=0', sys.argv[1]); sys.exit(0 if m and m.group(1)==m.group(2) else 1)" "$line"; then
      fg_ok=$((fg_ok + 1))
    else
      echo "fg harness fix=$m: counters wrong"
    fi
  else
    echo "fg harness fix=$m: FAILED (see $WORK/fg$m.log)"
  fi
done
[[ "$fg_ok" -eq 2 ]] || pass=-1

# Lifecycle test: a profile.request made during an active capture is kept and honoured
# afterwards, and ControlStart/ControlStop + ProfileShutdown join/cancel a pending
# watchdog cleanly without blocking.
clang++ -std=c++20 -fobjc-arc -O1 -g "$ROOT/porting/macwall_observer/tests/lifecycle.mm" -o "$WORK/release/lifecycle" \
  -framework Metal -framework QuartzCore -framework Foundation "$WORK/release/macwall_observer.dylib" \
  -Wl,-rpath,"$WORK/release"
lifedir="$WORK/lifecycle"; rm -rf "$lifedir"; mkdir -p "$lifedir"
if "$WORK/release/lifecycle" "$lifedir" >"$WORK/lifecycle.log" 2>&1 \
   && grep -q 'lifecycle ok' "$WORK/lifecycle.log" \
   && grep -q 'profile request kept' "$WORK/lifecycle.log"; then
  echo "lifecycle: ok ($(grep 'lifecycle: stop=' "$WORK/lifecycle.log"))"
else
  echo "lifecycle: FAILED (see $WORK/lifecycle.log)"; pass=-1
fi

fail=$(( pass == RUNS ? 0 : 1 ))
if [[ "$TSAN" -eq 1 ]]; then
  build "$WORK/tsan" "-fsanitize=thread"
  if TSAN_OPTIONS="halt_on_error=0 report_signal_unsafe=0" run_once "$WORK/tsan/stress" "$WORK/tsan.log" \
     && ! grep -q 'WARNING: ThreadSanitizer' "$WORK/tsan.log"; then
    echo "tsan: clean"
  else
    echo "tsan: FAILED (see $WORK/tsan.log)"; fail=1
  fi
fi
exit "$fail"
