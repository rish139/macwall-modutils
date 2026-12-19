#!/usr/bin/env python3
"""Nexus Mods v2 GraphQL probe: bounded, resumable JSONL cache for Cyberpunk 2077 mods.

Stdlib only. Never prints the API key. Usage:
  python3 tools/nexus_probe.py fetch --sort endorsements --limit 270
  python3 tools/nexus_probe.py fetch --sort updatedAt --limit 90
  python3 tools/nexus_probe.py stats
Cache (gitignored cache/nexus/): sample.jsonl (one mod node per line, deduped by modId),
sample.state.json (per-stream next_offset/limit), quota.json (last x-rl-* headers; the
GraphQL endpoint sends none), requests.log (one line per HTTP attempt).
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
ENV_FILE = REPO / ".nexus.env"
CACHE_DIR = REPO / "cache" / "nexus"
SAMPLE = CACHE_DIR / "sample.jsonl"
STATE = CACHE_DIR / "sample.state.json"
QUOTA = CACHE_DIR / "quota.json"
REQLOG = CACHE_DIR / "requests.log"
GQL_URL = "https://api.nexusmods.com/v2/graphql"
VALIDATE_URL = "https://api.nexusmods.com/v1/users/validate.json"
UA = "cp2077-epic-modkit/nexus_probe"

SORTS = {"endorsements", "downloads", "updatedAt", "createdAt", "name", "relevance", "size"}
DIRECTIONS = {"DESC", "ASC"}
MAX_REQUESTS_DEFAULT = 10          # per invocation
MIN_HOURLY_REMAINING = 50          # stop early if observed hourly quota drops below
RETRIES = 4

# Verified against the live v2 schema.
MOD_FIELDS = """
  modId name version author downloads endorsements createdAt updatedAt
  adultContent status summary description category gameId uid fileSize
  legacyModRequirementsEnabled
  tags { name }
  modCategory { name }
  modRequirements {
    dlcRequirements { notes gameExpansion { id gameId name } }
    nexusRequirements { totalCount nodes { id modId gameId modName externalRequirement url notes } }
  }
"""

QUERY = """
query ($offset: Int!, $count: Int!) {
  mods(filter: {gameDomainName: {value: "cyberpunk2077", op: EQUALS}},
       sort: [{%s: {direction: %s}}], count: $count, offset: $offset) {
    totalCount
    nodes { %s }
  }
}
"""


def load_key() -> str:
    key = os.environ.get("NEXUS_API_KEY", "").strip()
    if key:
        return key
    if ENV_FILE.exists():
        for line in ENV_FILE.read_text().splitlines():
            line = line.strip()
            if line.startswith("export "):
                line = line[len("export "):]
            if line.startswith("NEXUS_API_KEY="):
                return line.split("=", 1)[1].strip().strip("'\"")
    sys.exit("error: NEXUS_API_KEY not set and not found in .nexus.env")


def quota_headers(headers) -> dict[str, str]:
    return {k.lower(): v for k, v in headers.items() if k.lower().startswith("x-rl-")}


def request(url: str, key: str, payload: dict | None = None) -> tuple[int, dict, dict]:
    """HTTP attempt; retries 429/5xx with backoff. Returns (status, body_dict, quota_headers)."""
    data = json.dumps(payload).encode() if payload is not None else None
    headers = {"apikey": key, "User-Agent": UA}
    if data is not None:
        headers["Content-Type"] = "application/json"
    delay = 2.0
    for attempt in range(RETRIES + 1):
        t0 = time.monotonic()
        req = urllib.request.Request(url, data=data, headers=headers)
        status, body, rl = 0, b"", {}
        try:
            with urllib.request.urlopen(req, timeout=45) as r:
                status, body, rl = r.status, r.read(), quota_headers(r.headers)
        except urllib.error.HTTPError as e:
            status, body, rl = e.code, e.read(), quota_headers(e.headers)
        except (urllib.error.URLError, TimeoutError) as e:
            status, body = 0, str(e).encode()
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        with REQLOG.open("a") as fh:
            fh.write(json.dumps({"ts": int(time.time()), "url": url, "status": status,
                                 "secs": round(time.monotonic() - t0, 2), "rl": rl}) + "\n")
        if status == 200:
            return status, json.loads(body), rl
        if status in (401, 403):
            sys.exit(f"error: HTTP {status} (auth/quota refusal); stopping")
        if status != 429 and not (500 <= status < 600):
            sys.exit(f"error: HTTP {status}: {body[:300]!r}")
        wait = delay * (2 ** attempt)
        print(f"  HTTP {status}; backing off {wait:.1f}s", file=sys.stderr, flush=True)
        time.sleep(wait)
    sys.exit(f"error: giving up after {RETRIES} retries (last HTTP {status})")


def load_state() -> dict:
    return json.loads(STATE.read_text()) if STATE.exists() else {"streams": {}}


def cached_ids() -> set[int]:
    if not SAMPLE.exists():
        return set()
    return {json.loads(l)["modId"] for l in SAMPLE.read_text().splitlines() if l.strip()}


def cmd_fetch(args, key: str) -> None:
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    state = load_state()
    seen = cached_ids()
    stream_key = f"{args.sort}:{'DESC' if args.sort in ('endorsements', 'downloads', 'updatedAt', 'createdAt', 'size') else 'ASC'}"
    stream = state["streams"].setdefault(stream_key, {"next_offset": 0, "target": args.limit, "total": None})
    stream["target"] = args.limit
    used = 0
    while stream["next_offset"] < stream["target"] and used < args.max_requests:
        count = min(args.page_size, stream["target"] - stream["next_offset"])
        sort_dir = stream_key.split(":")[1]
        q = QUERY % (args.sort, sort_dir, MOD_FIELDS)
        print(f"{stream_key} offset={stream['next_offset']} count={count}", flush=True)
        status, d, rl = request(GQL_URL, key, {"query": q, "variables": {"offset": stream["next_offset"], "count": count}})
        used += 1
        if rl:
            QUOTA.write_text(json.dumps({"ts": int(time.time()), "rl": rl}, indent=1) + "\n")
            rem = int(rl.get("x-rl-hourly-remaining", "999999"))
            if rem < MIN_HOURLY_REMAINING:
                print(f"  hourly quota low ({rem}); stopping", file=sys.stderr)
                break
        if "errors" in d:
            sys.exit(f"GraphQL errors: {json.dumps(d['errors'])[:500]}")
        page = d["data"]["mods"]
        stream["total"] = page["totalCount"]
        nodes = page["nodes"]
        with SAMPLE.open("a") as fh:
            for n in nodes:
                if n["modId"] not in seen:
                    seen.add(n["modId"])
                    fh.write(json.dumps(n, ensure_ascii=False) + "\n")
        stream["next_offset"] += len(nodes)
        STATE.write_text(json.dumps(state, indent=1) + "\n")
        if len(nodes) < count:
            break
        time.sleep(args.delay)
    print(f"done: {stream['next_offset']}/{stream['total']} ids cached in {SAMPLE} "
          f"({len(seen)} unique); requests used this run: {used}")


def cmd_stats() -> None:
    rows = [json.loads(l) for l in SAMPLE.read_text().splitlines() if l.strip()] if SAMPLE.exists() else []
    state = load_state()
    print(f"cache: {SAMPLE} rows={len(rows)} unique_modIds={len({r['modId'] for r in rows})}")
    for k, v in state.get("streams", {}).items():
        print(f"  stream {k}: next_offset={v['next_offset']} target={v['target']} total={v['total']}")
    if QUOTA.exists():
        print("last quota headers:", json.dumps(json.loads(QUOTA.read_text())["rl"]))
    if REQLOG.exists():
        print(f"requests logged: {len(REQLOG.read_text().splitlines())}")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    f = sub.add_parser("fetch")
    f.add_argument("--sort", choices=sorted(SORTS), default="endorsements")
    f.add_argument("--limit", type=int, default=270, help="total records for this stream")
    f.add_argument("--page-size", type=int, default=45, help="<=47: 50 nodes with description exceeds the 10000 GraphQL complexity cap")
    f.add_argument("--delay", type=float, default=1.1)
    f.add_argument("--max-requests", type=int, default=MAX_REQUESTS_DEFAULT)
    sub.add_parser("stats")
    args = ap.parse_args()
    if args.cmd == "fetch":
        cmd_fetch(args, load_key())
    else:
        cmd_stats()


if __name__ == "__main__":
    main()
