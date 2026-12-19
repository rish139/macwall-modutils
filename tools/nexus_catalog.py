#!/usr/bin/env python3
"""Bounded, resumable Nexus Mods catalog cache for NIGHTKIT (GraphQL v2).

    python3 tools/nexus_catalog.py --refresh --limit 500
    python3 tools/nexus_catalog.py --stats
    python3 tools/nexus_catalog.py --validate
    python3 tools/nexus_catalog.py --reset

- Reads NEXUS_API_KEY from the environment, .nexus.env in the repo, or ~/.config/nexus.env.
  The key is never printed.
- Fetches at most 45 mods per request (the v2 complexity cap is 10,000 with descriptions),
  paced 1.1 s apart, resumable via cache/nexus/state.json, and stops on 429/5xx backoff,
  auth refusal, or low quota.
- Writes cache/nexus/catalog.jsonl (one GraphQL Mod node per line, deduped by modId) and
  cache/nexus/state.json (offset, totals, last fetch, quota seen on the REST validate call).
- If catalog.jsonl does not exist yet and the earlier sample.jsonl does, seeds from it so
  the feasibility sample is not fetched twice.
"""
from __future__ import annotations

import argparse
import datetime
import json
import os
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
CACHE_DIR = REPO / "cache" / "nexus"
CATALOG = CACHE_DIR / "catalog.jsonl"
STATE = CACHE_DIR / "state.json"
SAMPLE = CACHE_DIR / "sample.jsonl"
SAMPLE_STATE = CACHE_DIR / "sample.state.json"
REQLOG = CACHE_DIR / "requests.log"

GQL_URL = "https://api.nexusmods.com/v2/graphql"
VALIDATE_URL = "https://api.nexusmods.com/v1/users/validate.json"
UA = "cp2077-epic-modkit-nightkit/0.1"

PAGE_SIZE = 45  # 50 nodes with description exceeds the 10,000 GraphQL complexity cap
DELAY = 1.1
RETRIES = 4
MIN_HOURLY_REMAINING = 50
MIN_DAILY_REMAINING = 100
MAX_REQUESTS_DEFAULT = 16  # 1 validate + 15 pages = 675 mods max per invocation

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
       sort: [{endorsements: {direction: DESC}}], count: $count, offset: $offset) {
    totalCount
    nodes { %s }
  }
}
""" % MOD_FIELDS


def load_key() -> str:
    key = os.environ.get("NEXUS_API_KEY", "").strip()
    if key:
        return key
    candidates = [REPO / ".nexus.env", Path.home() / ".config" / "nexus.env"]
    for path in candidates:
        if not path.exists():
            continue
        for line in path.read_text().splitlines():
            line = line.strip()
            if line.startswith("export "):
                line = line[len("export "):]
            if line.startswith("NEXUS_API_KEY="):
                value = line.split("=", 1)[1].strip().strip("'\"")
                if value:
                    return value
    sys.exit("error: NEXUS_API_KEY not set and not found in .nexus.env or ~/.config/nexus.env")


def quota_from(headers) -> dict:
    out = {}
    for k, v in headers.items():
        lk = k.lower()
        if lk.startswith("x-rl-"):
            out[lk[len("x-rl-"):]] = v
    return out


def quota_summary(raw: dict) -> dict:
    """Map raw x-rl-* headers to the compact shape NIGHTKIT reads."""
    def as_int(name):
        try:
            return int(raw.get(name, ""))
        except (TypeError, ValueError):
            return None
    return {
        "daily_remaining": as_int("daily-remaining"),
        "hourly_remaining": as_int("hourly-remaining"),
        "daily_limit": as_int("daily-limit"),
        "hourly_limit": as_int("hourly-limit"),
        "daily_reset": raw.get("daily-reset"),
        "hourly_reset": raw.get("hourly-reset"),
    }


def http(url: str, key: str, payload: dict | None = None) -> tuple[int, bytes, dict]:
    """Single HTTP attempt with retries on 429/5xx. Returns (status, body, rl_headers)."""
    data = json.dumps(payload).encode() if payload is not None else None
    headers = {"apikey": key, "User-Agent": UA, "Accept": "application/json"}
    if data is not None:
        headers["Content-Type"] = "application/json"
    delay = 2.0
    status, body, rl = 0, b"", {}
    for attempt in range(RETRIES + 1):
        t0 = time.monotonic()
        req = urllib.request.Request(url, data=data, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=45) as resp:
                status, body, rl = resp.status, resp.read(), quota_from(resp.headers)
        except urllib.error.HTTPError as exc:
            status, body, rl = exc.code, exc.read(), quota_from(exc.headers)
        except (urllib.error.URLError, TimeoutError) as exc:
            status, body = 0, str(exc).encode()
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        with REQLOG.open("a") as fh:
            fh.write(json.dumps({
                "ts": int(time.time()), "url": url.split("?")[0], "status": status,
                "secs": round(time.monotonic() - t0, 2), "rl": rl,
            }) + "\n")
        if status == 200:
            return status, body, rl
        if status in (401, 403):
            sys.exit(f"error: HTTP {status} from Nexus (key rejected or refused); stopping")
        if status != 429 and not (500 <= status < 600):
            sys.exit(f"error: HTTP {status} from Nexus: {body[:300]!r}")
        wait = delay * (2 ** attempt)
        print(f"  HTTP {status}; backing off {wait:.1f}s", flush=True)
        time.sleep(wait)
    sys.exit(f"error: giving up after {RETRIES} retries (last HTTP {status})")


def validate(key: str) -> dict:
    """Validate the key and read the quota headers the GraphQL endpoint does not send."""
    _, body, rl = http(VALIDATE_URL, key)
    try:
        info = json.loads(body)
    except json.JSONDecodeError:
        info = {}
    # The endpoint echoes the key: keep only non-secret fields.
    safe = {
        "name": info.get("name"),
        "is_premium": info.get("is_premium"),
        "is_supporter": info.get("is_supporter"),
    }
    raw = quota_summary(rl)
    return {"safe": safe, "quota": raw}


def now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def load_state() -> dict:
    if STATE.exists():
        try:
            return json.loads(STATE.read_text())
        except json.JSONDecodeError:
            pass
    return {"offset": 0, "fetched": 0, "total": None, "requests": 0, "last_fetch": None,
            "quota": {}, "note": ""}


def write_state(state: dict) -> None:
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    tmp = STATE.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state, indent=1) + "\n")
    tmp.replace(STATE)


def cached_ids() -> set[int]:
    ids: set[int] = set()
    if CATALOG.exists():
        for line in CATALOG.read_text().splitlines():
            if line.strip():
                try:
                    ids.add(json.loads(line)["modId"])
                except (json.JSONDecodeError, KeyError):
                    pass
    return ids


def seed_from_sample() -> dict:
    """First run: reuse the feasibility sample when present so nothing is fetched twice."""
    state = load_state()
    if CATALOG.exists() or not SAMPLE.exists():
        return state
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    CATALOG.write_text(SAMPLE.read_text())
    offset = len(cached_ids())
    if SAMPLE_STATE.exists():
        try:
            sample_state = json.loads(SAMPLE_STATE.read_text())
            streams = sample_state.get("streams", {})
            for key, stream in streams.items():
                if key.startswith("endorsements:"):
                    offset = int(stream.get("next_offset", offset))
                    state["total"] = stream.get("total") or state.get("total")
                    break
        except (json.JSONDecodeError, KeyError, TypeError, ValueError):
            pass
    state["offset"] = offset
    state["fetched"] = len(cached_ids())
    state["note"] = "seeded from sample.jsonl"
    print(f"seeded catalog from sample.jsonl ({state['fetched']} mods, offset {offset})", flush=True)
    return state


def cmd_refresh(args) -> None:
    key = load_key()
    state = seed_from_sample()
    ids = cached_ids()
    CACHE_DIR.mkdir(parents=True, exist_ok=True)

    # 1. Validate + quota (the REST call carries x-rl-* headers).
    v = validate(key)
    quota = v["quota"]
    state["quota"] = quota
    write_state(state)
    hourly = quota.get("hourly_remaining")
    daily = quota.get("daily_remaining")
    who = v["safe"].get("name") or "user"
    print(f"key ok ({who}) · hourly {hourly if hourly is not None else '?'} · daily {daily if daily is not None else '?'}",
          flush=True)
    if hourly is not None and hourly < MIN_HOURLY_REMAINING:
        state["note"] = f"stopped: hourly quota low ({hourly})"
        write_state(state)
        print(f"stopping: hourly quota low ({hourly} left)", flush=True)
        return
    if daily is not None and daily < MIN_DAILY_REMAINING:
        state["note"] = f"stopped: daily quota low ({daily})"
        write_state(state)
        print(f"stopping: daily quota low ({daily} left)", flush=True)
        return

    # 2. Fetch pages until the requested limit or the request budget.
    requests = 0
    fetched_now = 0
    offset = int(state.get("offset", 0))
    max_requests = min(args.max_requests, 1 + (args.limit + PAGE_SIZE - 1) // PAGE_SIZE)
    target = offset + args.limit
    total = state.get("total")

    while offset < target and requests < max_requests:
        if total is not None and offset >= total:
            print(f"reached end of catalog ({offset}/{total})", flush=True)
            break
        count = min(PAGE_SIZE, target - offset)
        print(f"fetching endorsements offset={offset} count={count}", flush=True)
        status, body, rl = http(GQL_URL, key, {"query": QUERY, "variables": {"offset": offset, "count": count}})
        requests += 1
        try:
            data = json.loads(body)
        except json.JSONDecodeError:
            sys.exit("error: GraphQL response was not JSON")
        if "errors" in data:
            sys.exit(f"error: GraphQL errors: {json.dumps(data['errors'])[:400]}")
        page = data["data"]["mods"]
        total = page["totalCount"]
        nodes = page["nodes"]
        if not nodes:
            break
        with CATALOG.open("a") as fh:
            for node in nodes:
                mid = node.get("modId")
                if mid is None or mid in ids:
                    continue
                ids.add(mid)
                fh.write(json.dumps(node, ensure_ascii=False) + "\n")
        offset += len(nodes)
        fetched_now += len(nodes)
        state.update({
            "offset": offset,
            "fetched": len(ids),
            "total": total,
            "requests": int(state.get("requests", 0)) + 1,
            "last_fetch": now_iso(),
            "note": "",
        })
        write_state(state)
        print(f"Fetched {offset}/{total} · cached {len(ids)} · requests {requests}/{max_requests}", flush=True)
        if offset < target and requests < max_requests:
            time.sleep(args.delay)

    state.update({
        "offset": offset,
        "fetched": len(ids),
        "total": total,
        "requests": int(state.get("requests", 0)) if fetched_now == 0 else state.get("requests", 0),
        "last_fetch": now_iso() if fetched_now else state.get("last_fetch"),
        "note": "" if fetched_now else "no new mods fetched",
    })
    write_state(state)
    print(f"done: {fetched_now} new mods this run · {len(ids)} cached · catalog total {total} · "
          f"{requests} requests", flush=True)


def cmd_stats() -> None:
    state = load_state()
    ids = cached_ids()
    print(f"catalog: {CATALOG} · {len(ids)} unique modIds"
          + ("" if CATALOG.exists() else " (missing)"))
    print(f"state: offset={state.get('offset')} total={state.get('total')} "
          f"last_fetch={state.get('last_fetch')} requests={state.get('requests')}")
    q = state.get("quota") or {}
    if q:
        print(f"quota: hourly {q.get('hourly_remaining')}/{q.get('hourly_limit')} · "
              f"daily {q.get('daily_remaining')}/{q.get('daily_limit')}")
    if REQLOG.exists():
        print(f"requests logged: {len(REQLOG.read_text().splitlines())}")


def cmd_validate() -> None:
    v = validate(load_key())
    print(f"key valid · user {v['safe'].get('name')} · premium={v['safe'].get('is_premium')} "
          f"supporter={v['safe'].get('is_supporter')}")
    print(f"quota: hourly {v['quota'].get('hourly_remaining')}/{v['quota'].get('hourly_limit')} · "
          f"daily {v['quota'].get('daily_remaining')}/{v['quota'].get('daily_limit')}")


def cmd_reset() -> None:
    removed = []
    for path in (CATALOG, STATE):
        if path.exists():
            path.unlink()
            removed.append(path.name)
    print("reset: removed " + (", ".join(removed) if removed else "nothing"))


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--refresh", action="store_true", help="fetch the next batch into the catalog cache")
    ap.add_argument("--limit", type=int, default=500, help="max mods to fetch this run (default 500)")
    ap.add_argument("--delay", type=float, default=DELAY, help=f"seconds between pages (default {DELAY})")
    ap.add_argument("--max-requests", type=int, default=MAX_REQUESTS_DEFAULT,
                    help=f"hard request cap per run (default {MAX_REQUESTS_DEFAULT})")
    ap.add_argument("--stats", action="store_true", help="print cache and quota summary")
    ap.add_argument("--validate", action="store_true", help="validate the key and print quota")
    ap.add_argument("--reset", action="store_true", help="delete catalog.jsonl and state.json")
    args = ap.parse_args()
    if args.reset:
        cmd_reset()
    elif args.refresh:
        cmd_refresh(args)
    elif args.stats:
        cmd_stats()
    elif args.validate:
        cmd_validate()
    else:
        ap.print_help()


if __name__ == "__main__":
    main()
