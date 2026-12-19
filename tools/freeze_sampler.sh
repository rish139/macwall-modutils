#!/bin/bash
# freeze_sampler.sh — watch a modded-game stdout log; when the MacWall watchdog
# shows the main loop stalled (last_hit_ago_ms keeps growing while the process
# is alive), capture /usr/bin/sample of the game process.
#
#   tools/freeze_sampler.sh [logfile]     (default: out/play-twr.log)
#
# Notes:
# - Uses /usr/bin/sample (a conda-installed `sample` on PATH is a different, broken tool).
# - One sample is taken per stall; it keeps watching afterwards in case of repeats.
# - The engine watchdog kills the game ~120 s after the stall begins, so the
#   default threshold (45 s) leaves plenty of window.

set -u
LOG="${1:-out/play-twr.log}"
THRESH_MS=45000
SAMPLE_SECS=10
OUTDIR="$(dirname "$LOG")"

echo "freeze_sampler: watching $LOG (threshold ${THRESH_MS} ms)"
last_line=""
last_ago=-1
sampled=0

while true; do
  pid=$(pgrep -x Cyberpunk2077 | head -1)
  if [[ -z "$pid" ]]; then
    if [[ "$sampled" -gt 0 ]]; then
      echo "freeze_sampler: game exited; done ($sampled sample(s) taken)."
      exit 0
    fi
    sleep 5
    continue
  fi

  line=$(grep "\[mw\] alive" "$LOG" 2>/dev/null | tail -1)
  if [[ -n "$line" && "$line" != "$last_line" ]]; then
    last_line="$line"
    last_ago=$(echo "$line" | sed -n 's/.*last_hit_ago_ms=\([0-9-]*\).*/\1/p')
    now=$(date +%H:%M:%S)
    echo "$now  alive-line: $line"
    if [[ "$last_ago" -gt "$THRESH_MS" && "$sampled" -eq 0 ]]; then
      ts=$(date +%Y%m%d-%H%M%S)
      out="$OUTDIR/freeze-sample-$ts.txt"
      echo "$now  *** MAIN LOOP STALLED (last_hit_ago_ms=$last_ago) — sampling pid $pid for ${SAMPLE_SECS}s -> $out"
      /usr/bin/sample "$pid" "$SAMPLE_SECS" -file "$out" >/dev/null 2>&1
      sampled=1
      echo "$now  sample saved. The game will be watchdog-killed ~120s after the stall; you can also quit it now."
    fi
  fi
  sleep 5
done
