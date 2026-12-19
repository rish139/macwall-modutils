#!/usr/bin/env python3
"""Per-mod Nexus Mods file/version probe for MACWALL (GraphQL v2).

    python3 tools/nexus_files.py --mod-id 6945
    python3 tools/nexus_files.py --mod-id 6945 9429 --refresh
    python3 tools/nexus_files.py --ids-file - --refresh
    python3 tools/nexus_files.py --stats

- Reads NEXUS_API_KEY from the environment, .nexus.env in the repo, or ~/.config/nexus.env.
  The key is never printed.
- Calls Query.modFiles(modId, gameId) once per mod, paced 1.1 s apart, with 429/5xx
  backoff and a hard request cap. Quota: the first request is the REST validate call
  (which is where x-rl-* quota headers come from); the run only proceeds to modFiles
  requests when the remaining hourly/daily quota is above the thresholds. Mods already
  cached are skipped unless --refresh is passed (a cache-only run makes zero network
  calls), and --max-requests <= 1 makes no request at all (validate would already spend 1).
- `--game DIR` is read to map the install dir to the Nexus gameId (Cyberpunk 2077 = 3333).
- Writes cache/nexus/files/<modId>.json (gitignored) atomically:
      {"modId": N, "fetchedAt": ISO, "files": [ ...raw ModFile fields... ]}
  Every field in MODFILE_FIELDS is stored verbatim (name, version, category, size,
  sizeInBytes, uri, modId, fileId, detectedFileExtension). Date fields are not requested —
  add them to the query when the live schema exposes them.
  The live GraphQL schema exposes no date fields on ModFile; the TUI shows its date
  column only when a response/fixture carries uploadedTime/createdAt/updatedAt.
- Never called automatically: only from an explicit CLI/TUI probe action.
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
FILES_DIR = CACHE_DIR / "files"
REQLOG = CACHE_DIR / "requests.log"

GQL_URL = "https://api.nexusmods.com/v2/graphql"
VALIDATE_URL = "https://api.nexusmods.com/v1/users/validate.json"
UA = "cp2077-epic-modkit-macwall/0.1"
GAME_ID = 3333  # Cyberpunk 2077 (the catalog's gameId)
GAME_DEFAULT = (os.environ.get("GAME") or os.environ.get("CP2077_GAME")
                or "/Users/Shared/Epic Games/Cyberpunk2077")  # same default as macwall_admit.py


GAME_IDS_BY_DIR = {
    "cyberpunk2077": GAME_ID,
    "cyberpunk2077game": GAME_ID,
    "cp2077": GAME_ID,
}


def game_id_for(game_dir: str) -> int:
    """Map the --game install dir name to the Nexus gameId.

    Accepted for CLI parity with macwall_admit.py; unrecognized directory names
    fall back to Cyberpunk 2077 (3333) — this is not an install check.
    """
    slug = "".join(ch for ch in Path(str(game_dir).rstrip("/\\")).name.lower() if ch.isalnum())
    return GAME_IDS_BY_DIR.get(slug, GAME_ID)

DELAY = 1.1
RETRIES = 4
MIN_HOURLY_REMAINING = 50
MIN_DAILY_REMAINING = 100
MAX_REQUESTS_DEFAULT = 8  # 1 validate + up to 7 mod probes per invocation

# Verified against the live v2 schema; ModFile carries no date fields today.
MODFILE_FIELDS = """
  name version category detectedFileExtension size sizeInBytes uri modId fileId
"""

QUERY = """
query ($modId: ID!, $gameId: ID!) {
  modFiles(modId: $modId, gameId: $gameId) { %s }
}
""" % MODFILE_FIELDS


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
    """Map raw x-rl-* headers to the compact shape MACWALL reads."""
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
    return {"safe": safe, "quota": quota_summary(rl)}


def now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def cache_path(mod_id: int) -> Path:
    return FILES_DIR / f"{mod_id}.json"


def read_cache(mod_id: int) -> dict | None:
    path = cache_path(mod_id)
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text())
    except (json.JSONDecodeError, OSError):
        return None
    if not isinstance(data, dict) or not isinstance(data.get("files"), list):
        return None
    if data.get("modId") not in (None, mod_id):
        return None  # renamed/copied fixture guard
    return data


def write_cache(mod_id: int, files: list) -> Path:
    """Atomic write: temp file in the same directory, then rename over the target."""
    FILES_DIR.mkdir(parents=True, exist_ok=True)
    path = cache_path(mod_id)
    tmp = path.with_suffix(".json.tmp")
    payload = {"modId": mod_id, "fetchedAt": now_iso(), "files": files}
    tmp.write_text(json.dumps(payload, indent=1, ensure_ascii=False) + "\n")
    tmp.replace(path)
    return path


def fetch_files(key: str, mod_id: int, game_id: int = GAME_ID) -> list:
    """One GraphQL Query.modFiles call. Returns the raw list of ModFile dicts."""
    status, body, _rl = http(
        GQL_URL,
        key,
        {"query": QUERY, "variables": {"modId": mod_id, "gameId": game_id}},
    )
    try:
        data = json.loads(body)
    except json.JSONDecodeError:
        sys.exit("error: GraphQL response was not JSON")
    if "errors" in data:
        sys.exit(f"error: GraphQL errors: {json.dumps(data['errors'])[:400]}")
    files = (data.get("data") or {}).get("modFiles")
    if files is None:
        sys.exit(f"error: modFiles returned null for modId {mod_id}")
    if not isinstance(files, list):
        sys.exit(f"error: unexpected modFiles payload for modId {mod_id}")
    return files


def summarize_files(files: list) -> str:
    versions = []
    for f in files:
        if isinstance(f, dict):
            v = f.get("version")
            if v not in (None, ""):
                versions.append(str(v))
    shown = ", ".join(versions[:6])
    more = f" (+{len(versions) - 6} more)" if len(versions) > 6 else ""
    version_txt = f" · versions {shown}{more}" if versions else " · no versions listed"
    return f"{len(files)} file{'s' if len(files) != 1 else ''}{version_txt}"


def collect_ids(args) -> list[int]:
    ids: list[int] = list(args.mod_id or [])
    if args.ids_file:
        if args.ids_file == "-":
            text = sys.stdin.read()
        else:
            path = Path(args.ids_file)
            if not path.exists():
                sys.exit(f"error: ids file not found: {path}")
            text = path.read_text()
        for line in text.splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            try:
                ids.append(int(line))
            except ValueError:
                sys.exit(f"error: bad modId in ids file: {line!r}")
    seen: set[int] = set()
    unique: list[int] = []
    for mid in ids:
        if mid <= 0:
            sys.exit(f"error: modId must be positive: {mid}")
        if mid not in seen:
            seen.add(mid)
            unique.append(mid)
    return unique


def cmd_probe(args) -> None:
    ids = collect_ids(args)
    if not ids:
        sys.exit("error: pass --mod-id N [...] or --ids-file PATH (or --stats)")

    todo: list[int] = []
    for mid in ids:
        if args.refresh:
            todo.append(mid)
            continue
        cached = read_cache(mid)
        if cached:
            print(
                f"{mid}: cached · {summarize_files(cached['files'])} · {cached.get('fetchedAt') or '?'}"
                " (use --refresh to re-probe)",
                flush=True,
            )
        else:
            todo.append(mid)
    if not todo:
        return

    game_id = game_id_for(args.game)
    if args.max_requests < 0:
        sys.exit("error: --max-requests must be >= 0")
    if args.max_requests <= 1:
        print(
            "request cap allows no probe (the validate call itself is 1 request) — nothing fetched",
            flush=True,
        )
        return

    key = load_key()
    v = validate(key)
    quota = v["quota"]
    hourly = quota.get("hourly_remaining")
    daily = quota.get("daily_remaining")
    who = v["safe"].get("name") or "user"
    print(
        f"key ok ({who}) · hourly {hourly if hourly is not None else '?'} · "
        f"daily {daily if daily is not None else '?'}",
        flush=True,
    )
    if hourly is not None and hourly < MIN_HOURLY_REMAINING:
        # Exit non-zero so the TUI reports the quota stop instead of a
        # misleading "probe finished but listed no files".
        print(f"stopping: hourly quota low ({hourly} left)", flush=True)
        sys.exit(3)
    if daily is not None and daily < MIN_DAILY_REMAINING:
        print(f"stopping: daily quota low ({daily} left)", flush=True)
        sys.exit(3)

    # validate already spent 1 request; the rest of the budget is for modFiles calls
    max_requests = min(args.max_requests, 1 + len(todo))
    budget = max(0, max_requests - 1)
    probed = 0
    for i, mid in enumerate(todo):
        if probed >= budget:
            print(
                f"request cap reached ({max_requests} including validate) — "
                f"{len(todo) - probed} mod(s) left for a later run",
                flush=True,
            )
            break
        time.sleep(args.delay)  # pace the validate → first probe gap too
        print(f"probing modId {mid} (modFiles, gameId {game_id})", flush=True)
        files = fetch_files(key, mid, game_id)
        probed += 1
        path = write_cache(mid, files)
        rel = path.relative_to(REPO) if path.is_relative_to(REPO) else path
        print(f"{mid}: {summarize_files(files)} · wrote {rel}", flush=True)
    print(f"done: {probed} mod(s) probed · {len(todo) - probed} skipped by cap", flush=True)


def cmd_stats() -> None:
    mods = 0
    total_files = 0
    parse_errors = 0
    last_fetch = None
    if FILES_DIR.exists():
        for path in sorted(FILES_DIR.glob("*.json")):
            try:
                data = json.loads(path.read_text())
                files = data.get("files") or []
            except (json.JSONDecodeError, OSError, AttributeError):
                parse_errors += 1
                continue
            mods += 1
            total_files += len(files) if isinstance(files, list) else 0
            fetched = data.get("fetchedAt")
            if isinstance(fetched, str) and (last_fetch is None or fetched > last_fetch):
                last_fetch = fetched
    suffix = "" if FILES_DIR.exists() else " (missing)"
    print(f"files cache: {FILES_DIR} · {mods} mods · {total_files} files{suffix}")
    if last_fetch:
        print(f"last probe: {last_fetch}")
    if parse_errors:
        print(f"unreadable cache files: {parse_errors}")


def main() -> None:
    ap = argparse.ArgumentParser(
        description="Probe Nexus file/version lists per mod into cache/nexus/files/<modId>.json",
    )
    ap.add_argument(
        "--mod-id", nargs="+", type=int, action="extend", default=[], metavar="N",
        help="mod id(s) to probe (repeatable; cached ids are skipped unless --refresh)",
    )
    ap.add_argument(
        "--ids-file", metavar="PATH",
        help="file with one modId per line ('-' reads stdin)",
    )
    ap.add_argument("--refresh", action="store_true", help="re-probe even if cached")
    ap.add_argument(
        "--game", default=GAME_DEFAULT,
        help=f"Cyberpunk 2077 install dir → Nexus gameId {GAME_ID} (default {GAME_DEFAULT})",
    )
    ap.add_argument("--stats", action="store_true", help="print files cache summary (no network)")
    ap.add_argument("--delay", type=float, default=DELAY, help=f"seconds between probes (default {DELAY})")
    ap.add_argument(
        "--max-requests", type=int, default=MAX_REQUESTS_DEFAULT,
        help=(
            "hard request cap per run incl. the validate call; <=1 makes no request "
            f"(default {MAX_REQUESTS_DEFAULT})"
        ),
    )
    args = ap.parse_args()
    if args.stats:
        cmd_stats()
    else:
        cmd_probe(args)


if __name__ == "__main__":
    main()
