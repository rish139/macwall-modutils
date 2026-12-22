#!/usr/bin/env python3
"""Staged, compact Nexus Mods explorer index for NIGHTKIT (GraphQL v2).

    python3 tools/nexus_index.py --refresh --limit 500
    python3 tools/nexus_index.py --refresh-media --media-page-size 200
    python3 tools/nexus_index.py --refresh --limit 0 --detail-limit 100
    python3 tools/nexus_index.py --stats
    python3 tools/nexus_index.py --validate
    python3 tools/nexus_index.py --reset
    python3 tools/nexus_index.py --self-test

Reads NEXUS_API_KEY from the environment, .nexus.env in the repo, or
~/.config/nexus.env. The key is never printed.

Caches (all under cache/nexus/):
  index.jsonl            compact one-JSON-per-mod explorer rows, deduped by modId.
                         Stage A stores only metadata (no 8.5 KB descriptions).
                         Stage B merges description/modRequirements/legacy fields
                         for prioritized rows; detail rows are skipped later.
  classifications.jsonl  lightweight per-mod rows (modId, tier, reasons, reqs, soft).
                         Tiering itself stays in the TUI, which classifies from the
                         merged index; this file carries the stable row shape and
                         extracted requirement names.
  state.json             resumable state extended with indexFetched, staleSkipped,
                         detailed, lastFetch (plus offset, total, requests, quota,
                         note). Existing catalog.jsonl-era fields are preserved.

Staging:
  A. Metadata pages (45/page default, NEXUS_INDEX_PAGE_SIZE / --page-size override),
     paced 1.1 s, resumable from state.offset, guarded by hourly/daily quota checks
     and a hard request cap. Rows older than --max-age-days (default 1095) or with
     no updatedAt/createdAt are skipped and counted in staleSkipped. The media query
     is attempted first; on GraphQL errors or HTTP 400 it retries the base query and
     records the fallback in state.note (adjust MEDIA_FIELDS if the schema changes).
  B. Detail upgrade builds a priority queue of fresh, non-framework rows: drop-in-
     likely categories first, summary/tag signals (.archive/.xl/.tweak/.yaml/.reds
     boost; .dll/.exe/.asi/native/redmod/installer demote), then endorsements,
     downloads, updatedAt descending. Detail GraphQL tries a bulk modId IN filter
     and falls back to per-id mods-filter queries. Merges are atomic rewrites of
     index.jsonl; detailed rows are skipped on later runs.

Migration:
  If index.jsonl is missing and catalog.jsonl exists, the index and classification
  caches are seeded from the existing catalog without network access. Description
  and modRequirements stay out of the compact index until Stage B.

The HTTP layer follows tools/nexus_catalog.py and tools/nexus_files.py: 429/5xx
backoff, auth refusal exits, request log (requests.log), and no key output.
"""

from __future__ import annotations

import argparse
import datetime
import json
import os
import re
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

HERE = str(Path(__file__).resolve().parent)
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import macwall_rules as R  # noqa: E402

REPO = Path(__file__).resolve().parent.parent

CACHE_DIR = REPO / "cache" / "nexus"
INDEX = CACHE_DIR / "index.jsonl"
INDEX_PATH = INDEX
CLASSIFICATIONS = CACHE_DIR / "classifications.jsonl"
CLASSIFICATIONS_PATH = CLASSIFICATIONS
STATE = CACHE_DIR / "state.json"
STATE_PATH = STATE
CATALOG = CACHE_DIR / "catalog.jsonl"
REQLOG = CACHE_DIR / "requests.log"

GQL_URL = "https://api.nexusmods.com/v2/graphql"
VALIDATE_URL = "https://api.nexusmods.com/v1/users/validate.json"
UA = "cp2077-epic-modkit-nightkit-index/0.1"

PAGE_SIZE = 45  # 45 nodes with descriptions fits the v2 10,000 complexity cap
DELAY = 1.1
RETRIES = 4
MIN_HOURLY_REMAINING = 50
MIN_DAILY_REMAINING = 100
MAX_REQUESTS_DEFAULT = 16
MAX_AGE_DAYS_DEFAULT = 1095
DETAIL_LIMIT_DEFAULT = 100
MEDIA_REFRESH_PAGE_SIZE_DEFAULT = 200
MEDIA_WRITE_EVERY_PAGES = 5

FRAMEWORK_IDS = {107, 1511, 2380, 4197, 4198, 7780, 4885, 4575}

# Categories whose mods are most likely to be clean drop-ins on this stack.
DROP_IN_CATEGORIES = (
    "Gameplay",
    "User Interface",
    "Vehicles",
    "Weapons",
    "Crafting",
    "Locations",
    "Audio",
    "Apartment",
    "Animations",
    "Atelier Shop",
    "Armour and Clothing",
    "Appearance",
    "Visuals and Graphics",
)
CATEGORY_WEIGHTS = {
    name: len(DROP_IN_CATEGORIES) - index
    for index, name in enumerate(DROP_IN_CATEGORIES)
}
DEFAULT_CATEGORY_WEIGHT = 0

BOOST_SIGNALS = (".archive", ".xl", ".tweak", ".yaml", ".reds")
DEMOTE_SIGNALS = (".dll", ".exe", ".asi", "native", "redmod", "installer")

# Base Stage A projection. Descriptions and requirements are Stage B only.
BASE_MOD_FIELDS = """
  modId name version author summary category adultContent downloads endorsements
  createdAt updatedAt status gameId uid fileSize legacyModRequirementsEnabled
  tags { name }
  modCategory { name }
"""
# Live v2 Mod picture fields; the media query is attempted first and the base
# metadata query is used only as a schema fallback.
MEDIA_FIELDS = (
    "pictureUrl thumbnailUrl thumbnailLargeUrl "
    "thumbnailBlurredUrl thumbnailLargeBlurredUrl"
)
MEDIA_REFRESH_FIELDS = "modId pictureUrl thumbnailUrl thumbnailLargeUrl"
MEDIA_URL_ORDER = ("thumbnailLargeUrl", "pictureUrl", "thumbnailUrl")

COMPACT_FIELDS = (
    "modId",
    "name",
    "version",
    "author",
    "summary",
    "category",
    "adultContent",
    "downloads",
    "endorsements",
    "createdAt",
    "updatedAt",
    "status",
    "gameId",
    "uid",
    "fileSize",
    "legacyModRequirementsEnabled",
    "tags",
    "modCategory",
)
MEDIA_KEYS = (
    "mediaUrls",
    "pictureUrl",
    "thumbnailUrl",
    "thumbnailLargeUrl",
    "thumbnailBlurredUrl",
    "thumbnailLargeBlurredUrl",
    "media",
    "thumbnail",
)

REQUIREMENTS_FIELDS = """
  modRequirements {
    dlcRequirements { notes gameExpansion { id gameId name } }
    nexusRequirements {
      totalCount
      nodes { id modId gameId modName externalRequirement url notes }
    }
  }
"""
DETAIL_FIELDS = "modId description legacyModRequirementsEnabled\n" + REQUIREMENTS_FIELDS
DETAIL_MERGE_FIELDS = (
    "description",
    "modRequirements",
    "legacyModRequirementsEnabled",
    "legacyModRequirements",
)

MEDIA_FALLBACK_NOTE = "media fields unavailable; using base metadata query"
MEDIA_MERGE_FIELDS = ("pictureUrl", "thumbnailUrl", "thumbnailLargeUrl")
BULK_FALLBACK_NOTE = "bulk modId IN filter unsupported; using per-id detail queries"
MIGRATION_NOTE = "seeded from catalog.jsonl"

DEFAULT_STATE = {
    "offset": 0,
    "mediaOffset": 0,
    "total": None,
    "indexFetched": 0,
    "staleSkipped": 0,
    "detailed": 0,
    "requests": 0,
    "lastFetch": None,
    "quota": {},
    "note": "",
}


# ---------------------------------------------------------------------------
# paths, keys, quota, HTTP


def configured_page_size(cli_value: int | None = None) -> int:
    """Page size: CLI --page-size > NEXUS_INDEX_PAGE_SIZE > PAGE_SIZE, clamped > 0."""
    raw: object = cli_value
    if raw is None:
        raw = os.environ.get("NEXUS_INDEX_PAGE_SIZE")
    if raw in (None, ""):
        return PAGE_SIZE
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return PAGE_SIZE
    return max(1, value)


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
    sys.exit(
        "error: NEXUS_API_KEY not set and not found in .nexus.env or ~/.config/nexus.env"
    )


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
    """HTTP attempt with retries on 429/5xx. Returns (status, body, rl_headers).

    HTTP 400 is returned to the caller so GraphQL schema/filter fallbacks can
    retry a reduced query. Auth refusals and other client errors exit.
    """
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
                "ts": int(time.time()),
                "url": url.split("?")[0],
                "status": status,
                "secs": round(time.monotonic() - t0, 2),
                "rl": rl,
            }) + "\n")
        if status == 200:
            return status, body, rl
        if status == 400:
            return status, body, rl
        if status in (401, 403):
            sys.exit(f"error: HTTP {status} from Nexus (key rejected or refused); stopping")
        if status != 429 and status != 0 and not (500 <= status < 600):
            sys.exit(f"error: HTTP {status} from Nexus: {body[:300]!r}")
        wait = delay * (2 ** attempt)
        print(f"  HTTP {status}; backing off {wait:.1f}s", flush=True)
        time.sleep(wait)
    sys.exit(f"error: giving up after {RETRIES} retries (last HTTP {status})")


def validate(key: str) -> dict:
    """Validate the key and read the quota headers the GraphQL endpoint does not send."""
    status, body, rl = http(VALIDATE_URL, key)
    if status != 200:
        sys.exit(f"error: HTTP {status} from Nexus key validation")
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


# ---------------------------------------------------------------------------
# atomic file helpers and state


def atomic_write_text(path: Path, text: str) -> None:
    """Write via a sibling temp file and rename so readers never see a partial file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(path)


def read_jsonl(path: Path) -> list[dict]:
    if not path.exists():
        return []
    rows: list[dict] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            value = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(value, dict):
            rows.append(value)
    return rows


def as_mod_id(value) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        mid = int(value)
    except (TypeError, ValueError):
        return None
    return mid if mid > 0 else None


def load_index(path: Path | None = None) -> list[dict]:
    """Load index.jsonl, deduping by modId (last line wins, first order kept)."""
    path = path or INDEX
    by_id: dict[int, dict] = {}
    for row in read_jsonl(path):
        mid = as_mod_id(row.get("modId"))
        if mid is None:
            continue
        row = dict(row)
        row["modId"] = mid
        by_id[mid] = row
    return list(by_id.values())


def write_index(rows: list[dict], path: Path | None = None) -> None:
    path = path or INDEX
    by_id: dict[int, dict] = {}
    for row in rows:
        mid = as_mod_id(row.get("modId"))
        if mid is None:
            continue
        row = dict(row)
        row["modId"] = mid
        by_id[mid] = row
    text = "".join(
        json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n"
        for row in by_id.values()
    )
    atomic_write_text(path, text)


def load_classifications(path: Path | None = None) -> list[dict]:
    path = path or CLASSIFICATIONS
    by_id: dict[int, dict] = {}
    for row in read_jsonl(path):
        mid = as_mod_id(row.get("modId"))
        if mid is None:
            continue
        row = dict(row)
        row["modId"] = mid
        by_id[mid] = row
    return list(by_id.values())


def write_classifications(rows: list[dict], path: Path | None = None) -> None:
    path = path or CLASSIFICATIONS
    by_id: dict[int, dict] = {}
    for row in rows:
        mid = as_mod_id(row.get("modId"))
        if mid is None:
            continue
        row = dict(row)
        row["modId"] = mid
        by_id[mid] = row
    text = "".join(
        json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n"
        for row in by_id.values()
    )
    atomic_write_text(path, text)


def default_state() -> dict:
    return dict(DEFAULT_STATE)


def load_state(path: Path | None = None) -> dict:
    path = path or STATE
    state = default_state()
    if path.exists():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            data = {}
        if isinstance(data, dict):
            state.update(data)
            # Existing cache/nexus/state.json from nexus_catalog.py uses snake_case.
            if "lastFetch" not in data and "last_fetch" in data:
                state["lastFetch"] = data["last_fetch"]
    for key, value in DEFAULT_STATE.items():
        if key not in state:
            state[key] = value
    if not isinstance(state.get("quota"), dict):
        state["quota"] = {}
    return state


def write_state(state: dict, path: Path | None = None) -> None:
    path = path or STATE
    atomic_write_text(path, json.dumps(state, indent=1, ensure_ascii=False) + "\n")


def add_note(state: dict, note: str) -> None:
    if not note:
        return
    current = str(state.get("note") or "")
    if note in current:
        return
    state["note"] = f"{current}; {note}" if current else note


def refresh_state_counts(state: dict, index_rows: list[dict]) -> None:
    state["indexFetched"] = len(index_rows)
    state["detailed"] = count_detailed(index_rows)


# ---------------------------------------------------------------------------
# freshness, compact projection, extraction


def parse_iso_datetime(value) -> datetime.datetime | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=datetime.timezone.utc)
    return parsed.astimezone(datetime.timezone.utc)


def row_timestamp(row: dict) -> datetime.datetime | None:
    """updatedAt else createdAt (snake_case accepted for older fixtures)."""
    for key in ("updatedAt", "updated_at", "createdAt", "created_at"):
        parsed = parse_iso_datetime(row.get(key))
        if parsed is not None:
            return parsed
    return None


def is_fresh(
    row: dict,
    max_age_days: int = MAX_AGE_DAYS_DEFAULT,
    now: datetime.datetime | None = None,
) -> bool:
    stamp = row_timestamp(row)
    if stamp is None:
        return False
    current = now or datetime.datetime.now(datetime.timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=datetime.timezone.utc)
    age = current - stamp
    return age <= datetime.timedelta(days=max_age_days)


def media_urls_from_node(node: dict) -> list[str]:
    """Non-blurred picture URLs ordered for NIGHTKIT: large, full, thumbnail."""
    urls: list[str] = []
    for key in MEDIA_URL_ORDER:
        value = node.get(key)
        if not isinstance(value, str):
            continue
        url = value.strip()
        if url and url not in urls:
            urls.append(url)
    return urls


def compact_index_row(node: dict) -> dict | None:
    """Project a GraphQL/catalog Mod node onto the compact index shape.

    Description and modRequirements are deliberately excluded; Stage B merges
    them for prioritized rows.
    """
    mid = as_mod_id(node.get("modId"))
    if mid is None:
        return None
    out: dict = {}
    for key in COMPACT_FIELDS:
        if key in node:
            out[key] = node[key]
    out["modId"] = mid
    if not out.get("category"):
        mod_category = node.get("modCategory")
        if isinstance(mod_category, dict) and mod_category.get("name"):
            out["category"] = mod_category["name"]
    for key in MEDIA_KEYS:
        if key in node and key not in out:
            out[key] = node[key]
    media = media_urls_from_node(node)
    if media:
        existing = out.get("mediaUrls")
        if isinstance(existing, list):
            merged: list[str] = []
            for candidate in existing:
                if isinstance(candidate, str):
                    url = candidate.strip()
                    if url and url not in merged:
                        merged.append(url)
            for url in media:
                if url not in merged:
                    merged.append(url)
            out["mediaUrls"] = merged
        else:
            out["mediaUrls"] = media
    return out


def is_detailed(row: dict) -> bool:
    return (
        row.get("detailed") is True
        or "description" in row
        or "modRequirements" in row
        or "detailFetched" in row
    )


def count_detailed(rows: list[dict]) -> int:
    return sum(1 for row in rows if is_detailed(row))


def extract_reqs(row: dict) -> list[str]:
    """Requirement names from a mod's modRequirements.nexusRequirements nodes."""
    reqs: list[str] = []
    mod_requirements = row.get("modRequirements")
    if not isinstance(mod_requirements, dict):
        return reqs
    nexus = mod_requirements.get("nexusRequirements")
    if not isinstance(nexus, dict):
        return reqs
    nodes = nexus.get("nodes")
    if not isinstance(nodes, list):
        return reqs
    seen: set[str] = set()
    for node in nodes:
        if not isinstance(node, dict):
            continue
        value = node.get("modName") or node.get("url") or node.get("modId")
        if value in (None, ""):
            continue
        text = str(value)
        if text not in seen:
            seen.add(text)
            reqs.append(text)
    return reqs


def classification_for(row: dict, existing: dict | None = None) -> dict:
    """Stable classification row shape; tiering is done by the TUI from the index."""
    mid = as_mod_id(row.get("modId"))
    base = dict(existing) if isinstance(existing, dict) else {}
    base["modId"] = mid
    base.setdefault("tier", "UNKNOWN")
    if not isinstance(base.get("reasons"), list):
        base["reasons"] = []
    if not isinstance(base.get("reqs"), list):
        base["reqs"] = []
    if not isinstance(base.get("soft"), list):
        base["soft"] = []
    if "modRequirements" in row:
        base["reqs"] = extract_reqs(row)
    return base


# ---------------------------------------------------------------------------
# priority queue for Stage B detail upgrade


def _as_int(value, default: int = 0) -> int:
    if isinstance(value, bool):
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def category_of(row_or_category) -> str:
    if isinstance(row_or_category, str):
        return row_or_category.strip()
    if not isinstance(row_or_category, dict):
        return ""
    category = row_or_category.get("category")
    if isinstance(category, str) and category.strip():
        return category.strip()
    mod_category = row_or_category.get("modCategory")
    if isinstance(mod_category, dict):
        name = mod_category.get("name")
        if isinstance(name, str) and name.strip():
            return name.strip()
    return ""


def category_weight(value) -> int:
    name = category_of(value)
    if not name:
        return DEFAULT_CATEGORY_WEIGHT
    if name in CATEGORY_WEIGHTS:
        return CATEGORY_WEIGHTS[name]
    lowered = name.lower()
    for known, weight in CATEGORY_WEIGHTS.items():
        if known.lower() == lowered:
            return weight
    return DEFAULT_CATEGORY_WEIGHT


def _signal_text(row: dict) -> str:
    parts = [str(row.get("summary") or "")]
    tags = row.get("tags")
    if isinstance(tags, list):
        for tag in tags:
            if isinstance(tag, dict):
                name = tag.get("name")
                if name:
                    parts.append(str(name))
            elif tag:
                parts.append(str(tag))
    return " ".join(parts).lower()


def _has_signal(text: str, token: str) -> bool:
    if token.startswith("."):
        return token in text
    return re.search(r"(?<![a-z0-9])" + re.escape(token) + r"(?![a-z0-9])", text) is not None


def signal_score(row: dict) -> int:
    text = _signal_text(row)
    score = 0
    for token in BOOST_SIGNALS:
        if _has_signal(text, token):
            score += 1
    for token in DEMOTE_SIGNALS:
        if _has_signal(text, token):
            score -= 1
    return score


def priority_key(row: dict) -> tuple:
    stamp = row_timestamp(row)
    stamp_ts = stamp.timestamp() if stamp is not None else 0.0
    return (
        -category_weight(row),
        -signal_score(row),
        -_as_int(row.get("endorsements")),
        -_as_int(row.get("downloads")),
        -stamp_ts,
        as_mod_id(row.get("modId")) or 0,
    )


def build_priority_queue(
    rows: list[dict],
    max_age_days: int = MAX_AGE_DAYS_DEFAULT,
    now: datetime.datetime | None = None,
    include_detailed: bool = False,
) -> list[dict]:
    """Fresh, non-framework rows ordered for Stage B detail fetches."""
    candidates: list[dict] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        mid = as_mod_id(row.get("modId"))
        if mid is None or mid in FRAMEWORK_IDS:
            continue
        if not include_detailed and is_detailed(row):
            continue
        if not is_fresh(row, max_age_days, now):
            continue
        candidates.append(row)
    candidates.sort(key=priority_key)
    return candidates


def merge_detail_nodes(index_rows: list[dict], detail_nodes: list[dict]) -> int:
    """Merge detail fields into matching index rows in place; return matched count."""
    by_id = {
        as_mod_id(row.get("modId")): row
        for row in index_rows
        if as_mod_id(row.get("modId")) is not None
    }
    matched = 0
    for detail in detail_nodes:
        if not isinstance(detail, dict):
            continue
        mid = as_mod_id(detail.get("modId"))
        row = by_id.get(mid) if mid is not None else None
        if row is None:
            continue
        for key in DETAIL_MERGE_FIELDS:
            if key in detail:
                row[key] = detail[key]
        # Presence of description/modRequirements marks the row detailed even when null.
        row.setdefault("description", detail.get("description"))
        row.setdefault("modRequirements", detail.get("modRequirements"))
        matched += 1
    return matched


def merge_media_nodes(index_rows: list[dict], media_nodes: list[dict]) -> int:
    """Merge non-blurred picture fields into existing index rows only."""
    by_id = {
        as_mod_id(row.get("modId")): row
        for row in index_rows
        if as_mod_id(row.get("modId")) is not None
    }
    matched = 0
    for node in media_nodes:
        if not isinstance(node, dict):
            continue
        mid = as_mod_id(node.get("modId"))
        row = by_id.get(mid) if mid is not None else None
        if row is None:
            continue
        for key in MEDIA_MERGE_FIELDS:
            if key in node and node[key] is not None:
                row[key] = node[key]
        media = media_urls_from_node(node)
        if media:
            row["mediaUrls"] = media
        matched += 1
    return matched


def update_classifications(
    classifications: list[dict], index_rows: list[dict]
) -> list[dict]:
    by_id = {
        as_mod_id(row.get("modId")): row
        for row in classifications
        if as_mod_id(row.get("modId")) is not None
    }
    out: list[dict] = []
    seen: set[int] = set()
    for row in index_rows:
        mid = as_mod_id(row.get("modId"))
        if mid is None or mid in seen:
            continue
        seen.add(mid)
        out.append(classification_for(row, by_id.get(mid)))
    # Keep classification rows for ids that are no longer in the index? The index is
    # the source of truth; dropping orphaned rows keeps the cache compact and deduped.
    return out


def merge_details(
    detail_nodes: list[dict],
    index_path: Path | None = None,
    classifications_path: Path | None = None,
    state_path: Path | None = None,
) -> int:
    """Atomically merge detail nodes into index, classifications, and state."""
    index_path = index_path or INDEX
    classifications_path = classifications_path or CLASSIFICATIONS
    state_path = state_path or STATE
    rows = load_index(index_path)
    matched = merge_detail_nodes(rows, detail_nodes)
    if not matched:
        return 0
    write_index(rows, index_path)
    classifications = load_classifications(classifications_path)
    classifications = update_classifications(classifications, rows)
    write_classifications(classifications, classifications_path)
    state = load_state(state_path)
    refresh_state_counts(state, rows)
    write_state(state, state_path)
    return matched


# ---------------------------------------------------------------------------
# migration from catalog.jsonl


def migrate_catalog(
    catalog_path: Path | None = None,
    index_path: Path | None = None,
    classifications_path: Path | None = None,
    state_path: Path | None = None,
    max_age_days: int = MAX_AGE_DAYS_DEFAULT,
    now: datetime.datetime | None = None,
    force: bool = False,
) -> dict:
    """Seed index/classifications from catalog.jsonl when index.jsonl is absent.

    No network is used. Description/modRequirements are kept out of the compact
    index; requirement names are still extracted into classifications.
    Returns {"migrated": bool, "indexCount": int, "staleSkipped": int}.
    """
    catalog_path = catalog_path or CATALOG
    index_path = index_path or INDEX
    classifications_path = classifications_path or CLASSIFICATIONS
    state_path = state_path or STATE
    if index_path.exists() and not force:
        return {
            "migrated": False,
            "indexCount": len(load_index(index_path)),
            "staleSkipped": 0,
        }
    if not catalog_path.exists():
        return {"migrated": False, "indexCount": 0, "staleSkipped": 0}

    # Dedup first (later catalog lines win) so freshness is counted once per mod.
    catalog_by_id: dict[int, dict] = {}
    for node in read_jsonl(catalog_path):
        mid = as_mod_id(node.get("modId"))
        if mid is not None:
            catalog_by_id[mid] = node

    index_rows: list[dict] = []
    stale_skipped = 0
    for mid, node in catalog_by_id.items():
        compact = compact_index_row(node)
        if compact is None:
            continue
        if not is_fresh(compact, max_age_days, now):
            stale_skipped += 1
            continue
        index_rows.append(compact)

    # Build classifications from the original catalog nodes so their existing
    # modRequirements can populate reqs even though index rows stay compact.
    classifications = [
        classification_for(catalog_by_id.get(row["modId"], row))
        for row in index_rows
    ]

    write_index(index_rows, index_path)
    write_classifications(classifications, classifications_path)

    state = load_state(state_path)
    for key, value in DEFAULT_STATE.items():
        state.setdefault(key, value)
    state["indexFetched"] = len(index_rows)
    state["staleSkipped"] = stale_skipped
    state["detailed"] = count_detailed(index_rows)
    add_note(state, MIGRATION_NOTE)
    write_state(state, state_path)
    return {
        "migrated": True,
        "indexCount": len(index_rows),
        "staleSkipped": stale_skipped,
    }


# ---------------------------------------------------------------------------
# GraphQL queries and staged fetches


def metadata_query(use_media: bool = True) -> str:
    fields = BASE_MOD_FIELDS.strip()
    if use_media and MEDIA_FIELDS:
        fields += "\n" + MEDIA_FIELDS
    return """
query ($offset: Int!, $count: Int!) {
  mods(filter: {gameDomainName: {value: "cyberpunk2077", op: EQUALS}},
       sort: [{endorsements: {direction: DESC}}], count: $count, offset: $offset) {
    totalCount
    nodes { %s }
  }
}
""" % fields


def media_refresh_query() -> str:
    """Page endorsements-sorted mods to refresh picture fields on index rows."""
    return """
query ($offset: Int!, $count: Int!) {
  mods(filter: {gameDomainName: {value: "cyberpunk2077", op: EQUALS}},
       sort: [{endorsements: {direction: DESC}}], count: $count, offset: $offset) {
    totalCount
    nodes { %s }
  }
}
""" % MEDIA_REFRESH_FIELDS


def detail_bulk_query(ids: list[int]) -> str:
    """Batched detail query using aliased single-mod lookups.

    The live ModsFilter supports `modId: {value: "<id>", op: EQUALS}` together
    with `gameId`, but not `IN` lists; aliasing stays one HTTP request per batch.
    """
    fields = DETAIL_FIELDS.strip()
    parts: list[str] = []
    for i, mid in enumerate(ids):
        parts.append(
            f'  m{i}: mods(filter: {{gameId: {{value: "3333", op: EQUALS}}, '
            f'modId: {{value: "{int(mid)}", op: EQUALS}}}}, count: 1, offset: 0) '
            f"{{ nodes {{ {fields} }} }}"
        )
    return "query {\n" + "\n".join(parts) + "\n}"


def detail_one_query() -> str:
    return """
query ($modId: String!) {
  mods(filter: {gameId: {value: "3333", op: EQUALS},
       count: 1, offset: 0) {
    nodes { %s }
  }
}
""" % DETAIL_FIELDS.strip()


class RequestBudget:
    """Hard per-run request cap (validate call included)."""

    def __init__(self, max_requests: int):
        self.max_requests = max(0, int(max_requests))
        self.used = 0

    @property
    def remaining(self) -> int:
        return max(0, self.max_requests - self.used)

    def spend(self, count: int = 1) -> None:
        self.used += count


def _call_graphql(
    key: str,
    query: str,
    variables: dict,
    budget: RequestBudget,
) -> tuple[int, dict, dict] | None:
    if budget.remaining <= 0:
        return None
    budget.spend()
    status, body, rl = http(GQL_URL, key, {"query": query, "variables": variables})
    try:
        data = json.loads(body)
    except json.JSONDecodeError:
        if status == 400:
            # Non-JSON 400 bodies still mean "schema/filter rejected"; let the
            # caller fall back to the reduced query.
            data = {"errors": [{"message": body[:200].decode("utf-8", "replace")}]}
        else:
            sys.exit("error: GraphQL response was not JSON")
    if not isinstance(data, dict):
        sys.exit("error: GraphQL response was not a JSON object")
    return status, data, rl or {}


def fetch_metadata_page(
    key: str,
    offset: int,
    count: int,
    use_media: bool = True,
    budget: RequestBudget | None = None,
    delay: float = DELAY,
) -> dict | None:
    """Fetch one Stage A metadata page with media-schema fallback.

    Returns None when the request budget is exhausted. Otherwise returns a dict:
    {"ok", "nodes", "total", "mediaOk", "fallback", "used", "quota"}.
    Fatal GraphQL errors exit, matching the catalog tools.
    """
    budget = budget or RequestBudget(2)
    variables = {"offset": offset, "count": count}
    used = 0
    rl: dict = {}
    media_attempted = False

    if use_media and MEDIA_FIELDS and budget.remaining > 0:
        media_attempted = True
        result = _call_graphql(key, metadata_query(True), variables, budget)
        if result is not None:
            used += 1
            status, data, rl = result
            rl = rl or {}
            mods = (data.get("data") or {}).get("mods") if status == 200 else None
            if status == 200 and "errors" not in data and isinstance(mods, dict):
                return {
                    "ok": True,
                    "nodes": mods.get("nodes") or [],
                    "total": mods.get("totalCount"),
                    "mediaOk": True,
                    "fallback": False,
                    "used": used,
                    "quota": rl or {},
                }
            if budget.remaining <= 0:
                return {
                    "ok": False,
                    "nodes": None,
                    "total": None,
                    "mediaOk": False,
                    "fallback": True,
                    "used": used,
                    "quota": rl or {},
                }
            if delay > 0:
                time.sleep(delay)

    if budget.remaining <= 0:
        return None
    result = _call_graphql(key, metadata_query(False), variables, budget)
    if result is None:
        return None
    used += 1
    status, data, rl = result
    rl = rl or {}
    if status == 400:
        sys.exit(f"error: HTTP 400 for base metadata query: {json.dumps(data)[:300]}")
    if status != 200:
        sys.exit(f"error: unexpected HTTP {status} for metadata query")
    if "errors" in data:
        sys.exit(f"error: GraphQL errors: {json.dumps(data['errors'])[:400]}")
    mods = (data.get("data") or {}).get("mods")
    if not isinstance(mods, dict):
        sys.exit("error: unexpected metadata payload")
    return {
        "ok": True,
        "nodes": mods.get("nodes") or [],
        "total": mods.get("totalCount"),
        "mediaOk": False,
        "fallback": media_attempted,
        "used": used,
        "quota": rl or {},
    }


def fetch_media_page(
    key: str,
    offset: int,
    count: int,
    budget: RequestBudget | None = None,
) -> dict | None:
    """Fetch one --refresh-media page; None means the request cap was hit."""
    budget = budget or RequestBudget(1)
    variables = {"offset": int(offset), "count": int(count)}
    result = _call_graphql(key, media_refresh_query(), variables, budget)
    if result is None:
        return None
    status, data, rl = result
    rl = rl or {}
    error = None
    nodes = None
    total = None
    if status != 200:
        error = f"HTTP {status}: {json.dumps(data)[:200]}"
    elif "errors" in data:
        error = f"GraphQL errors: {json.dumps(data.get('errors'))[:300]}"
    else:
        mods = (data.get("data") or {}).get("mods")
        if isinstance(mods, dict):
            nodes = mods.get("nodes") or []
            total = mods.get("totalCount")
        else:
            error = "unexpected media refresh payload"
    return {
        "ok": error is None,
        "nodes": nodes,
        "total": total,
        "used": 1,
        "quota": rl or {},
        "error": error,
    }


def fetch_detail_bulk(
    key: str,
    ids: list[int],
    budget: RequestBudget | None = None,
) -> tuple[list[dict], bool, int, dict] | None:
    """Batched aliased modId=id detail query (one HTTP request per batch).
    """
    if not ids:
        return [], True, 0, {}
    budget = budget or RequestBudget(1)
    if budget.remaining <= 0:
        return None
    started = budget.used
    result = _call_graphql(
        key,
        detail_bulk_query(ids),
        {},
        budget,
    )
    if result is None:
        return None
    status, data, rl = result
    used = budget.used - started
    if status != 200 or "errors" in data:
        return [], False, used, rl or {}
    root = data.get("data") or {}
    nodes: list[dict] = []
    for item in root.values():
        if isinstance(item, dict):
            batch = item.get("nodes")
            if isinstance(batch, list):
                nodes.extend(n for n in batch if isinstance(n, dict))
    return nodes, True, used, rl or {}


def fetch_detail_one(
    key: str,
    mod_id: int,
    budget: RequestBudget | None = None,
) -> tuple[dict | None, int, dict] | None:
    """Per-id detail fallback using the mods filter with modId EQUALS."""
    budget = budget or RequestBudget(1)
    if budget.remaining <= 0:
        return None
    started = budget.used
    result = _call_graphql(
        key,
        detail_one_query(),
        {"modId": str(mod_id)},
        budget,
    )
    if result is None:
        return None
    status, data, rl = result
    used = budget.used - started
    if status != 200 or "errors" in data:
        detail = json.dumps(data.get("errors"))[:400] if isinstance(data, dict) else ""
        print(
            f"warning: detail query failed for {mod_id}: {detail}",
            file=sys.stderr,
            flush=True,
        )
        return None, used, rl or {}
    mods = (data.get("data") or {}).get("mods") or {}
    nodes = mods.get("nodes") if isinstance(mods, dict) else None
    if not isinstance(nodes, list):
        return None, used, rl or {}
    for node in nodes:
        if isinstance(node, dict) and as_mod_id(node.get("modId")) == int(mod_id):
            return node, used, rl or {}
    return None, used, rl or {}


# ---------------------------------------------------------------------------
# commands


def _apply_quota_state(state: dict, rl: dict) -> None:
    if rl:
        summary = quota_summary(rl)
        current = dict(state.get("quota") or {})
        current.update({k: v for k, v in summary.items() if v is not None})
        state["quota"] = current


def _merge_detail_into_cache(
    nodes: list[dict],
    rows: list[dict],
    classifications: list[dict],
    state: dict,
    index_path: Path,
    classifications_path: Path,
    state_path: Path,
) -> int:
    matched = merge_detail_nodes(rows, nodes)
    if not matched:
        return 0
    write_index(rows, index_path)
    classifications[:] = update_classifications(classifications, rows)
    write_classifications(classifications, classifications_path)
    refresh_state_counts(state, rows)
    write_state(state, state_path)
    return matched


def normalize_manifest_name(text) -> str:
    return "".join(ch.lower() for ch in str(text or "") if ch.isalnum())


def load_manifest_keep(root: Path | None = None) -> tuple[set[int], set[str]]:
    """Manifest entries to keep even when older than the freshness window.

    Reads top-level `mods.yaml` entries for `nexus:` aliases and `name:` values
    without requiring PyYAML (stdlib-only tools).
    """
    path = Path(root) if root is not None else Path(R.resolve_manifest(str(REPO)))
    ids: set[int] = set()
    names: set[str] = set()
    if not path.exists():
        return ids, names
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return ids, names
    for line in text.splitlines():
        if line.startswith("  - id:"):
            continue
        if line.startswith("    name:"):
            raw = line.split(":", 1)[1].strip().strip("'\"")
            norm = normalize_manifest_name(raw)
            if norm:
                names.add(norm)
        elif line.startswith("    nexus:"):
            raw = line.split(":", 1)[1].strip()
            try:
                ids.add(int(raw))
            except ValueError:
                pass
    return ids, names


def fetch_manifest_mod(
    key: str,
    mod_id: int,
    budget: RequestBudget,
) -> tuple[dict | None, dict]:
    """Fetch one manifest-referenced mod with metadata + detail fields."""
    if budget.remaining <= 0:
        return None, {}
    fields = BASE_MOD_FIELDS.strip() + "\n  description\n" + REQUIREMENTS_FIELDS.strip()
    query = (
        'query { mods(filter: {gameId: {value: "3333", op: EQUALS}, '
        f'modId: {{value: "{int(mod_id)}", op: EQUALS}}}}, count: 1, offset: 0) '
        f"{{ nodes {{ {fields} }} }} }}"
    )
    result = _call_graphql(key, query, {}, budget)
    if result is None:
        return None, {}
    status, data, rl = result
    if status != 200 or "errors" in data:
        detail = json.dumps(data.get("errors") if isinstance(data, dict) else data)[:300]
        print(f"warning: ensure-manifest #{mod_id} failed: {detail}", file=sys.stderr, flush=True)
        return None, rl or {}
    nodes = (((data.get("data") or {}).get("mods") or {}).get("nodes")) or []
    for node in nodes:
        if isinstance(node, dict) and as_mod_id(node.get("modId")) == int(mod_id):
            return node, rl or {}
    return None, rl or {}


def cmd_ensure_manifest(args) -> None:
    state = load_state()
    rows = load_index()
    classifications = load_classifications()
    rows_by_id = {as_mod_id(row.get("modId")): row for row in rows}
    keep_ids, _ = load_manifest_keep()
    targets = sorted(mid for mid in keep_ids if mid not in rows_by_id)
    if not targets:
        print("ensure-manifest: all manifest nexus aliases already indexed", flush=True)
        return
    if args.max_requests <= 1:
        print("request cap allows no data requests (validate itself is 1 request) — nothing fetched", flush=True)
        return
    key = load_key()
    budget = RequestBudget(args.max_requests)
    budget.spend()
    validation = validate(key)
    quota = validation["quota"]
    state["quota"] = quota
    state["requests"] = int(state.get("requests") or 0) + 1
    write_state(state)
    hourly = quota.get("hourly_remaining")
    if hourly is not None and hourly < MIN_HOURLY_REMAINING:
        print(f"stopping: hourly quota low ({hourly} left)", flush=True)
        return
    fetched = 0
    for mid in targets:
        if budget.remaining <= 0:
            print(f"request cap reached — {len(targets) - fetched} manifest ids left", flush=True)
            break
        node, rl = fetch_manifest_mod(key, mid, budget)
        if rl:
            _apply_quota_state(state, rl)
        if node is None:
            continue
        compact = compact_index_row(node)
        if compact is None:
            continue
        for keyfield in DETAIL_MERGE_FIELDS:
            if keyfield in node:
                compact[keyfield] = node[keyfield]
        rows.append(compact)
        rows_by_id[mid] = compact
        classifications.append(classification_for(compact))
        fetched += 1
        print(f"ensure-manifest: added #{mid} {compact.get('name') or ''}".rstrip(), flush=True)
    if fetched:
        write_index(rows)
        write_classifications(classifications)
        refresh_state_counts(state, rows)
        state["lastFetch"] = now_iso()
        write_state(state)
    print(f"ensure-manifest: {fetched}/{len(targets)} missing manifest ids added", flush=True)


def cmd_refresh(args) -> None:
    args.page_size = configured_page_size(getattr(args, "page_size", None))
    migrated = migrate_catalog(max_age_days=args.max_age_days)
    if migrated.get("migrated"):
        print(
            f"seeded index from catalog.jsonl ({migrated['indexCount']} mods, "
            f"stale skipped {migrated['staleSkipped']})",
            flush=True,
        )

    state = load_state()
    rows = load_index()
    classifications = load_classifications()
    rows_by_id = {as_mod_id(row.get("modId")): row for row in rows}
    keep_ids, keep_names = load_manifest_keep()

    if args.max_requests <= 0:
        print("request cap is 0 — nothing fetched", flush=True)
        return
    if args.max_requests <= 1:
        # The REST validate call itself costs 1 request (same cap convention as
        # tools/nexus_files.py), so a cap of 1 leaves no data requests.
        print(
            "request cap allows no data requests (validate itself is 1 request) — nothing fetched",
            flush=True,
        )
        return

    page_size = args.page_size
    budget = RequestBudget(args.max_requests)
    requests_this_run = 0

    # Determine whether any work exists before touching the key.
    detail_queue = build_priority_queue(rows, args.max_age_days)
    selected_ids = [
        as_mod_id(row.get("modId"))
        for row in detail_queue[: max(0, args.detail_limit)]
    ]
    selected_ids = [mid for mid in selected_ids if mid is not None]
    stage_a_work = args.limit > 0 and not (
        state.get("total") is not None and int(state.get("offset") or 0) >= int(state["total"])
    )
    if not stage_a_work and not selected_ids:
        print("nothing to fetch (index up to date, no detail candidates)", flush=True)
        return

    key = load_key()
    # 1. Validate + quota (REST validate is where x-rl-* headers come from).
    if budget.remaining <= 0:
        print("request cap allows no calls (validate itself is 1 request) — nothing fetched", flush=True)
        return
    budget.spend()
    requests_this_run += 1
    validation = validate(key)
    quota = validation["quota"]
    state["quota"] = quota
    state["requests"] = int(state.get("requests") or 0) + 1
    write_state(state)
    hourly = quota.get("hourly_remaining")
    daily = quota.get("daily_remaining")
    who = validation["safe"].get("name") or "user"
    print(
        f"key ok ({who}) · hourly {hourly if hourly is not None else '?'} · "
        f"daily {daily if daily is not None else '?'}",
        flush=True,
    )
    if hourly is not None and hourly < MIN_HOURLY_REMAINING:
        add_note(state, f"stopped: hourly quota low ({hourly})")
        write_state(state)
        print(f"stopping: hourly quota low ({hourly} left)", flush=True)
        return
    if daily is not None and daily < MIN_DAILY_REMAINING:
        add_note(state, f"stopped: daily quota low ({daily})")
        write_state(state)
        print(f"stopping: daily quota low ({daily} left)", flush=True)
        return

    # 2. Stage A — metadata pages, paced and resumable via state.offset.
    offset = int(state.get("offset") or 0)
    target = offset + max(0, args.limit)
    fetched_now = 0
    stale_this_run = 0
    media_enabled = MEDIA_FIELDS != ""
    last_request_was_data = True  # pace the first data request after validate

    while stage_a_work and offset < target and budget.remaining > 0:
        total = state.get("total")
        if total is not None and offset >= int(total):
            print(f"reached end of catalog ({offset}/{total})", flush=True)
            break
        count = min(page_size, target - offset)
        if last_request_was_data and args.delay > 0:
            time.sleep(args.delay)
        print(f"fetching metadata offset={offset} count={count}", flush=True)
        page = fetch_metadata_page(
            key, offset, count, use_media=media_enabled, budget=budget, delay=args.delay
        )
        if page is None:
            break
        last_request_was_data = True
        used = int(page.get("used") or 0)
        requests_this_run += used
        state["requests"] = int(state.get("requests") or 0) + used
        _apply_quota_state(state, page.get("quota") or {})
        if page.get("fallback"):
            media_enabled = False
            add_note(state, MEDIA_FALLBACK_NOTE)
        if not page.get("ok"):
            print("stopping: media-schema fallback needs another request (cap reached)", flush=True)
            write_state(state)
            break

        total = page.get("total")
        if total is not None:
            state["total"] = total
        nodes = page.get("nodes") or []
        new_rows = 0
        stale_page = 0
        for node in nodes:
            if not isinstance(node, dict):
                continue
            compact = compact_index_row(node)
            if compact is None:
                continue
            mid = compact["modId"]
            if mid in rows_by_id:
                continue
            keep_stale = mid in keep_ids or normalize_manifest_name(compact.get("name")) in keep_names
            if not is_fresh(compact, args.max_age_days) and not keep_stale:
                stale_page += 1
                continue
            rows.append(compact)
            rows_by_id[mid] = compact
            classifications.append(classification_for(compact))
            new_rows += 1
        offset += len(nodes)
        fetched_now += new_rows
        stale_this_run += stale_page
        state["offset"] = offset
        state["staleSkipped"] = int(state.get("staleSkipped") or 0) + stale_page
        refresh_state_counts(state, rows)
        if new_rows:
            write_index(rows)
            write_classifications(classifications)
        state["lastFetch"] = now_iso()
        write_state(state)
        print(
            f"Fetched {offset}/{state.get('total')} · index {len(rows)} · "
            f"new {new_rows} · stale skipped {stale_this_run} · "
            f"requests {requests_this_run}/{args.max_requests}",
            flush=True,
        )
        if not nodes or offset >= target or budget.remaining <= 0:
            break

    # 3. Stage B — detail/classification upgrade for prioritized fresh entries.
    detail_queue = build_priority_queue(rows, args.max_age_days)
    selected_ids = [
        as_mod_id(row.get("modId"))
        for row in detail_queue[: max(0, args.detail_limit)]
    ]
    selected_ids = [mid for mid in selected_ids if mid is not None]
    if not selected_ids:
        state.update({
            "offset": offset,
            "indexFetched": len(rows),
            "detailed": count_detailed(rows),
            "requests": int(state.get("requests") or 0),
            "lastFetch": state.get("lastFetch"),
        })
        write_state(state)
        print(
            f"done: {fetched_now} new index rows this run · index {len(rows)} · "
            f"{requests_this_run} requests",
            flush=True,
        )
        return

    detail_fetched = 0
    fetched_detail_ids: set[int] = set()
    bulk_ok = True
    pending = list(selected_ids)

    if bulk_ok:
        idx = 0
        while idx < len(pending) and budget.remaining > 0:
            chunk = pending[idx: idx + min(page_size, 30)]
            if last_request_was_data and args.delay > 0:
                time.sleep(args.delay)
            result = fetch_detail_bulk(key, chunk, budget)
            if result is None:
                break
            last_request_was_data = True
            nodes, supported, used, rl = result
            requests_this_run += used
            state["requests"] = int(state.get("requests") or 0) + used
            _apply_quota_state(state, rl)
            if not supported:
                add_note(state, BULK_FALLBACK_NOTE)
                bulk_ok = False
                write_state(state)
                break
            if not nodes:
                # An empty result for non-empty ids means the filter is not doing
                # what we expect; prefer the reliable per-id fallback.
                add_note(state, BULK_FALLBACK_NOTE)
                bulk_ok = False
                write_state(state)
                break
            requested = {int(mid) for mid in chunk}
            matched_nodes = [
                node for node in nodes
                if isinstance(node, dict) and as_mod_id(node.get("modId")) in requested
            ]
            matched = _merge_detail_into_cache(
                matched_nodes, rows, classifications, state,
                INDEX, CLASSIFICATIONS, STATE,
            )
            detail_fetched += matched
            for node in matched_nodes:
                mid = as_mod_id(node.get("modId"))
                if mid is not None:
                    fetched_detail_ids.add(mid)
            state["lastFetch"] = now_iso()
            refresh_state_counts(state, rows)
            write_state(state)
            print(
                f"detail bulk {idx + len(chunk)}/{len(pending)} · matched {matched} · "
                f"detailed {count_detailed(rows)}",
                flush=True,
            )
            idx += len(chunk)

    # Per-id fallback for anything the bulk pass could not fetch.
    remaining_ids = [mid for mid in selected_ids if mid not in fetched_detail_ids]
    for mid in remaining_ids:
        if budget.remaining <= 0:
            print(
                f"request cap reached ({args.max_requests}) — "
                f"{len([x for x in remaining_ids if x not in fetched_detail_ids])} detail(s) left",
                flush=True,
            )
            break
        if last_request_was_data and args.delay > 0:
            time.sleep(args.delay)
        print(f"fetching detail modId {mid}", flush=True)
        result = fetch_detail_one(key, mid, budget)
        if result is None:
            break
        last_request_was_data = True
        node, used, rl = result
        requests_this_run += used
        state["requests"] = int(state.get("requests") or 0) + used
        _apply_quota_state(state, rl)
        if node is None:
            print(f"  modId {mid}: no detail node returned", flush=True)
            continue
        matched = _merge_detail_into_cache(
            [node], rows, classifications, state,
            INDEX, CLASSIFICATIONS, STATE,
        )
        detail_fetched += matched
        if matched:
            fetched_detail_ids.add(mid)
        state["lastFetch"] = now_iso()
        refresh_state_counts(state, rows)
        write_state(state)
        print(
            f"  modId {mid}: detail merged · detailed {count_detailed(rows)}",
            flush=True,
        )

    state.update({
        "offset": offset,
        "indexFetched": len(rows),
        "detailed": count_detailed(rows),
        "requests": int(state.get("requests") or 0),
        "lastFetch": state.get("lastFetch"),
    })
    write_state(state)
    print(
        f"done: {fetched_now} new index rows · {detail_fetched} detail rows · "
        f"index {len(rows)} · detailed {count_detailed(rows)} · "
        f"{requests_this_run} requests this run",
        flush=True,
    )


def cmd_refresh_media(
    args,
    index_path: Path | None = None,
    state_path: Path | None = None,
) -> None:
    """Page endorsements-sorted mods and merge picture fields into index rows."""
    index_path = index_path or INDEX
    state_path = state_path or STATE
    if args.max_requests <= 0:
        print("request cap is 0 — nothing fetched", flush=True)
        return
    if args.max_requests <= 1:
        print(
            "request cap allows no data requests (validate itself is 1 request) — nothing fetched",
            flush=True,
        )
        return

    page_size = max(
        1, int(getattr(args, "media_page_size", MEDIA_REFRESH_PAGE_SIZE_DEFAULT))
    )
    state = load_state(state_path)
    rows = load_index(index_path)
    if not rows:
        print("refresh-media: index is empty — run --refresh first", flush=True)
        return
    key = load_key()
    budget = RequestBudget(args.max_requests)
    requests_this_run = 0

    budget.spend()
    requests_this_run += 1
    validation = validate(key)
    quota = validation["quota"]
    state["quota"] = quota
    state["requests"] = int(state.get("requests") or 0) + 1
    write_state(state, state_path)
    hourly = quota.get("hourly_remaining")
    daily = quota.get("daily_remaining")
    who = validation["safe"].get("name") or "user"
    print(
        f"key ok ({who}) · hourly {hourly if hourly is not None else '?'} · "
        f"daily {daily if daily is not None else '?'}",
        flush=True,
    )
    if hourly is not None and hourly < MIN_HOURLY_REMAINING:
        add_note(state, f"stopped: hourly quota low ({hourly})")
        write_state(state, state_path)
        print(f"stopping: hourly quota low ({hourly} left)", flush=True)
        return
    if daily is not None and daily < MIN_DAILY_REMAINING:
        add_note(state, f"stopped: daily quota low ({daily})")
        write_state(state, state_path)
        print(f"stopping: daily quota low ({daily} left)", flush=True)
        return

    offset = int(state.get("mediaOffset") or 0)
    total: int | None = None
    matched_total = 0
    last_request_was_data = True
    index_dirty = False
    pages_since_write = 0

    def flush_cache() -> None:
        nonlocal index_dirty, pages_since_write
        state["mediaOffset"] = offset
        # Index first, then state: a crash between them only re-fetches pages.
        if index_dirty:
            write_index(rows, index_path)
            index_dirty = False
        write_state(state, state_path)
        pages_since_write = 0

    while budget.remaining > 0:
        if total is not None and offset >= total:
            print(f"media refresh complete ({offset}/{total})", flush=True)
            break
        count = page_size
        if total is not None:
            count = min(page_size, max(1, total - offset))
        if last_request_was_data and args.delay > 0:
            time.sleep(args.delay)
        print(f"fetching media offset={offset} count={count}", flush=True)
        page = fetch_media_page(key, offset, count, budget=budget)
        if page is None:
            break
        last_request_was_data = True
        used = int(page.get("used") or 0)
        requests_this_run += used
        state["requests"] = int(state.get("requests") or 0) + used
        _apply_quota_state(state, page.get("quota") or {})
        if not page.get("ok"):
            error = page.get("error") or "media refresh query failed"
            add_note(state, f"media refresh stopped: {error}")
            flush_cache()
            print(f"stopping: {error}", flush=True)
            break
        if page.get("total") is not None:
            total = int(page["total"])
        nodes = page.get("nodes") or []
        matched = merge_media_nodes(rows, nodes)
        matched_total += matched
        offset += len(nodes)
        state["mediaOffset"] = offset
        state["lastFetch"] = now_iso()
        if matched:
            index_dirty = True
        pages_since_write += 1
        if pages_since_write >= MEDIA_WRITE_EVERY_PAGES:
            flush_cache()
        print(
            f"Media {offset}/{total if total is not None else '?'} · "
            f"matched {matched} (total {matched_total}) · "
            f"requests {requests_this_run}/{args.max_requests}",
            flush=True,
        )
        if not nodes or budget.remaining <= 0:
            break

    flush_cache()
    print(
        f"done: media rows matched {matched_total} · mediaOffset {offset} · "
        f"{requests_this_run} requests this run",
        flush=True,
    )


def cmd_stats() -> None:
    state = load_state()
    rows = load_index()
    classifications = load_classifications()
    detailed = count_detailed(rows)
    cats = {
        category_of(row)
        for row in rows
        if category_of(row)
    }
    stale = int(state.get("staleSkipped") or 0)
    suffix = "" if INDEX.exists() else " (missing)"
    print(f"index: {INDEX} · {len(rows)} mods{suffix}", flush=True)
    print(f"detailed: {detailed} · classifications: {len(classifications)}", flush=True)
    print(f"stale skipped: {stale}", flush=True)
    print(
        f"state: offset={state.get('offset')} total={state.get('total')} "
        f"lastFetch={state.get('lastFetch')} requests={state.get('requests')}",
        flush=True,
    )
    quota = state.get("quota") or {}
    if quota:
        print(
            f"quota: hourly {quota.get('hourly_remaining')}/{quota.get('hourly_limit')} · "
            f"daily {quota.get('daily_remaining')}/{quota.get('daily_limit')}",
            flush=True,
        )
    else:
        print("quota: unknown", flush=True)
    print(f"categories: {len(cats)}", flush=True)
    if state.get("note"):
        print(f"note: {state.get('note')}", flush=True)


def cmd_validate() -> None:
    v = validate(load_key())
    print(
        f"key valid · user {v['safe'].get('name')} · "
        f"premium={v['safe'].get('is_premium')} supporter={v['safe'].get('is_supporter')}",
        flush=True,
    )
    print(
        f"quota: hourly {v['quota'].get('hourly_remaining')}/{v['quota'].get('hourly_limit')} · "
        f"daily {v['quota'].get('daily_remaining')}/{v['quota'].get('daily_limit')}",
        flush=True,
    )


def cmd_reset() -> None:
    removed = []
    for path in (INDEX, CLASSIFICATIONS, STATE):
        if path.exists():
            path.unlink()
            removed.append(path.name)
        tmp = path.with_name(path.name + ".tmp")
        if tmp.exists():
            tmp.unlink()
            removed.append(tmp.name)
    print("reset: removed " + (", ".join(removed) if removed else "nothing"), flush=True)


# ---------------------------------------------------------------------------
# offline self-test


def self_test() -> None:
    """Offline checks in a temp directory: freshness, priority, migration, merge, state."""
    checks = 0

    def check(condition: bool, message: str) -> None:
        nonlocal checks
        checks += 1
        if not condition:
            raise AssertionError(message)

    now = datetime.datetime(2026, 12, 18, 12, 0, 0, tzinfo=datetime.timezone.utc)
    day = datetime.timedelta(days=1)

    with tempfile.TemporaryDirectory() as tmpdir:
        tmp = Path(tmpdir)
        catalog_path = tmp / "catalog.jsonl"
        index_path = tmp / "index.jsonl"
        classifications_path = tmp / "classifications.jsonl"
        state_path = tmp / "state.json"

        # ---- freshness math -------------------------------------------------
        fresh_row = {
            "modId": 10,
            "updatedAt": (now - 10 * day).strftime("%Y-%m-%dT%H:%M:%SZ"),
        }
        check(is_fresh(fresh_row, 1095, now), "recent updatedAt should be fresh")
        check(
            not is_fresh(
                {"modId": 11, "updatedAt": (now - 1096 * day).strftime("%Y-%m-%dT%H:%M:%SZ")},
                1095,
                now,
            ),
            "updatedAt older than max age should be stale",
        )
        check(not is_fresh({"modId": 12}, 1095, now), "missing dates should be stale")
        boundary = {
            "modId": 13,
            "updatedAt": (now - 30 * day).strftime("%Y-%m-%dT%H:%M:%SZ"),
        }
        check(is_fresh(boundary, 30, now), "age equal to max should be fresh")
        fallback_created = {
            "modId": 14,
            "createdAt": (now - 5 * day).strftime("%Y-%m-%dT%H:%M:%SZ"),
        }
        check(is_fresh(fallback_created, 30, now), "createdAt fallback should work")
        updated_wins = {
            "modId": 15,
            "updatedAt": (now - 100 * day).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "createdAt": (now - 1 * day).strftime("%Y-%m-%dT%H:%M:%SZ"),
        }
        check(not is_fresh(updated_wins, 30, now), "updatedAt must win over createdAt")

        # ---- priority queue ------------------------------------------------
        def row(mid, category, summary, end, downloads=0, updated=None, **extra):
            item = {
                "modId": mid,
                "name": f"Mod {mid}",
                "summary": summary,
                "category": category,
                "tags": [],
                "endorsements": end,
                "downloads": downloads,
                "updatedAt": (updated or now).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "createdAt": (now - 1000 * day).strftime("%Y-%m-%dT%H:%M:%SZ"),
            }
            item.update(extra)
            return item

        priority_rows = [
            row(107, "Gameplay", "framework .archive", 999999),
            row(20, "Gameplay", "ships .archive and .reds", 10),
            row(21, "Gameplay", "contains .dll installer", 5000),
            row(22, "Gameplay", "neutral summary", 500),
            row(23, "Appearance", "neutral summary", 90000),
            row(24, "Miscellaneous", "neutral summary", 900000),
            row(25, "Gameplay", "old .archive", 999999,
                updated=now - 5000 * day),
            row(26, "Gameplay", "detailed .archive", 999999,
                description="already fetched", modRequirements={}),
        ]
        queue = build_priority_queue(priority_rows, 1095, now)
        queue_ids = [item["modId"] for item in queue]
        check(107 not in queue_ids, "framework ids must be skipped")
        check(25 not in queue_ids, "stale rows must be skipped")
        check(26 not in queue_ids, "detailed rows must be skipped")
        check(
            queue_ids[:5] == [20, 22, 21, 23, 24],
            f"unexpected priority order: {queue_ids}",
        )
        # tie-breaks: endorsements then downloads then updatedAt desc
        tie_rows = [
            row(31, "Vehicles", "neutral", 10, downloads=5, updated=now - 2 * day),
            row(32, "Vehicles", "neutral", 10, downloads=5, updated=now - 1 * day),
            row(33, "Vehicles", "neutral", 10, downloads=9, updated=now - 3 * day),
            row(34, "Vehicles", "neutral", 11, downloads=0, updated=now - 4 * day),
        ]
        tie_ids = [item["modId"] for item in build_priority_queue(tie_rows, 1095, now)]
        check(tie_ids == [34, 33, 32, 31], f"tie-break order wrong: {tie_ids}")

        # ---- migration from catalog.jsonl ---------------------------------
        def catalog_node(mid, updated, **extra):
            node = {
                "modId": mid,
                "name": f"Catalog {mid}",
                "version": "1.0",
                "author": "author",
                "summary": "summary .archive",
                "description": "HUGE DESCRIPTION " * 50,
                "category": "Gameplay",
                "adultContent": False,
                "downloads": 100,
                "endorsements": 10,
                "createdAt": (now - 2000 * day).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "updatedAt": updated,
                "status": "published",
                "gameId": 3333,
                "uid": str(14315100000000 + mid),
                "fileSize": 123,
                "legacyModRequirementsEnabled": False,
                "tags": [{"name": "Gameplay"}],
                "modCategory": {"name": "Gameplay"},
                "modRequirements": {
                    "dlcRequirements": [],
                    "nexusRequirements": {
                        "totalCount": 1,
                        "nodes": [{
                            "modId": "4197",
                            "modName": "TweakXL",
                            "externalRequirement": False,
                            "url": "",
                            "notes": "",
                        }],
                    },
                },
            }
            node.update(extra)
            return node

        recent = (now - 2 * day).strftime("%Y-%m-%dT%H:%M:%SZ")
        stale = (now - 100 * day).strftime("%Y-%m-%dT%H:%M:%SZ")
        catalog_nodes = [
            catalog_node(1, recent),
            catalog_node(2, stale),
            {"modId": 3, "name": "No dates"},
            catalog_node(1, recent),  # duplicate modId must not duplicate index rows
        ]
        catalog_path.write_text(
            "".join(json.dumps(node) + "\n" for node in catalog_nodes),
            encoding="utf-8",
        )
        result = migrate_catalog(
            catalog_path=catalog_path,
            index_path=index_path,
            classifications_path=classifications_path,
            state_path=state_path,
            max_age_days=30,
            now=now,
        )
        check(result["migrated"], "migration should run when index is missing")
        check(result["indexCount"] == 1, "migration should dedup and skip stale rows")
        check(result["staleSkipped"] == 2, "stale and missing-date rows should be counted")
        index_rows = load_index(index_path)
        check(len(index_rows) == 1 and index_rows[0]["modId"] == 1, "index rows wrong")
        check("description" not in index_rows[0], "description must stay out of migration")
        check("modRequirements" not in index_rows[0], "requirements stay for detail stage")
        check(index_rows[0]["category"] == "Gameplay", "compact fields should be preserved")
        check(index_rows[0]["tags"] == [{"name": "Gameplay"}], "tags should be preserved")
        cls_rows = load_classifications(classifications_path)
        check(len(cls_rows) == 1, "classification row should be seeded")
        for key in ("modId", "tier", "reasons", "reqs", "soft"):
            check(key in cls_rows[0], f"classification missing {key}")
        check("TweakXL" in cls_rows[0]["reqs"], "catalog reqs should seed classifications")
        state = load_state(state_path)
        for key in ("offset", "total", "indexFetched", "staleSkipped", "detailed",
                    "requests", "lastFetch", "quota", "note"):
            check(key in state, f"state missing {key}")
        check(state["indexFetched"] == 1, "state indexFetched wrong")
        check(state["staleSkipped"] == 2, "state staleSkipped wrong")
        check(state["detailed"] == 0, "migration should leave rows undetailed")
        check("catalog" in state["note"], "migration note should mention catalog")
        check(not index_path.with_name(index_path.name + ".tmp").exists(),
              "atomic temp file must not remain")
        # Second migration must not overwrite an existing index.
        again = migrate_catalog(
            catalog_path=catalog_path,
            index_path=index_path,
            classifications_path=classifications_path,
            state_path=state_path,
            max_age_days=30,
            now=now,
        )
        check(not again["migrated"], "migration should be skipped when index exists")

        # ---- detail merge and skip-later behavior --------------------------
        detail = {
            "modId": 1,
            "description": "FULL DETAIL DESCRIPTION",
            "legacyModRequirementsEnabled": True,
            "modRequirements": {
                "dlcRequirements": [],
                "nexusRequirements": {
                    "totalCount": 1,
                    "nodes": [{"modId": "1511", "modName": "redscript",
                               "externalRequirement": False, "url": "", "notes": ""}],
                },
            },
        }
        matched = merge_details([detail], index_path, classifications_path, state_path)
        check(matched == 1, "detail merge should match existing index row")
        merged = load_index(index_path)[0]
        check(merged["description"] == "FULL DETAIL DESCRIPTION", "description not merged")
        check(merged["legacyModRequirementsEnabled"] is True, "legacy field not merged")
        check("modRequirements" in merged, "requirements not merged")
        check(merged["summary"] == "summary .archive", "compact fields must be preserved")
        check(is_detailed(merged), "merged row should be recognized as detailed")
        updated_state = load_state(state_path)
        check(updated_state["detailed"] == 1, "state detailed count wrong")
        cls_after = load_classifications(classifications_path)[0]
        check("redscript" in cls_after["reqs"], "classification reqs not updated")
        check(build_priority_queue(load_index(index_path), 1095, now) == [],
              "detailed rows must be skipped by the priority queue")
        check(not index_path.with_name(index_path.name + ".tmp").exists(),
              "merge temp file must not remain")

        # ---- state roundtrip and legacy last_fetch mapping ----------------
        legacy_state = tmp / "legacy_state.json"
        legacy_state.write_text(json.dumps({"offset": 4, "last_fetch": "2026-01-02T03:04:05Z"}))
        loaded = load_state(legacy_state)
        check(loaded["offset"] == 4, "state offset should load")
        check(loaded["lastFetch"] == "2026-01-02T03:04:05Z",
              "legacy last_fetch should map to lastFetch")
        write_state(loaded, legacy_state)
        check(json.loads(legacy_state.read_text())["lastFetch"] == "2026-01-02T03:04:05Z",
              "atomic state write failed")

        # ---- media fields extraction --------------------------------------
        media_row = compact_index_row({
            "modId": 7,
            "name": "Media Mod",
            "pictureUrl": "https://cdn.test/7-pic.jpg",
            "thumbnailUrl": "https://cdn.test/7-thumb.jpg",
            "thumbnailLargeUrl": "https://cdn.test/7-large.jpg",
            "thumbnailBlurredUrl": "https://cdn.test/7-blur.jpg",
            "thumbnailLargeBlurredUrl": "https://cdn.test/7-large-blur.jpg",
        })
        check(media_row is not None, "media compact row should exist")
        check(
            media_row["mediaUrls"] == [
                "https://cdn.test/7-large.jpg",
                "https://cdn.test/7-pic.jpg",
                "https://cdn.test/7-thumb.jpg",
            ],
            f"mediaUrls order wrong: {media_row.get('mediaUrls')}",
        )
        check(
            media_row.get("pictureUrl") == "https://cdn.test/7-pic.jpg"
            and media_row.get("thumbnailUrl") == "https://cdn.test/7-thumb.jpg"
            and media_row.get("thumbnailLargeUrl") == "https://cdn.test/7-large.jpg",
            "camelCase media fields should be retained",
        )
        check(
            "https://cdn.test/7-blur.jpg" not in media_row["mediaUrls"]
            and "https://cdn.test/7-large-blur.jpg" not in media_row["mediaUrls"],
            "blurred media URLs must stay out of mediaUrls",
        )
        dedup_row = compact_index_row({
            "modId": 8,
            "thumbnailLargeUrl": "https://cdn.test/8.jpg",
            "pictureUrl": "https://cdn.test/8.jpg",
            "thumbnailUrl": "https://cdn.test/8.jpg",
        })
        check(dedup_row["mediaUrls"] == ["https://cdn.test/8.jpg"],
              "duplicate media URLs should dedup")
        merged_media = compact_index_row({
            "modId": 10,
            "mediaUrls": ["https://cdn.test/10-existing.png"],
            "thumbnailUrl": "https://cdn.test/10-thumb.jpg",
            "pictureUrl": "https://cdn.test/10-pic.jpg",
            "thumbnailLargeUrl": "https://cdn.test/10-large.jpg",
        })
        check(
            merged_media["mediaUrls"] == [
                "https://cdn.test/10-existing.png",
                "https://cdn.test/10-large.jpg",
                "https://cdn.test/10-pic.jpg",
                "https://cdn.test/10-thumb.jpg",
            ],
            "existing mediaUrls should stay first then append ordered fields",
        )
        blurred_only = compact_index_row({
            "modId": 9,
            "thumbnailBlurredUrl": "https://cdn.test/9-blur.jpg",
        })
        check("mediaUrls" not in blurred_only, "blurred-only row should have no mediaUrls")

        # ---- media schema fallback (offline, fake http) -------------------
        original_http = http
        calls: list[str] = []

        def fake_http(url, key, payload=None):
            query = (payload or {}).get("query", "")
            calls.append(query)
            if "pictureUrl" in query:
                return 400, b'{"errors":[{"message":"unknown field pictureUrl"}]}', {}
            return 200, json.dumps({
                "data": {
                    "mods": {
                        "totalCount": 1,
                        "nodes": [{"modId": 99, "name": "Fake", "category": "Gameplay"}],
                    }
                }
            }).encode(), {}

        try:
            globals()["http"] = fake_http
            budget = RequestBudget(5)
            page = fetch_metadata_page("test-key", 0, 1, True, budget, delay=0)
            check(page is not None and page["ok"], "fallback page should succeed")
            check(page["fallback"] and page["used"] == 2, "fallback should use 2 requests")
            check(budget.used == 2, "budget should count both attempts")
            check(page["nodes"][0]["modId"] == 99, "fallback nodes wrong")
            check(len(calls) == 2 and "pictureUrl" not in calls[1],
                  "fallback query should drop media fields")
        finally:
            globals()["http"] = original_http

        # ---- live media fields succeed without fallback -------------------
        media_calls: list[dict] = []

        def fake_media_http(url, key, payload=None):
            media_calls.append(payload or {})
            return 200, json.dumps({
                "data": {
                    "mods": {
                        "totalCount": 1,
                        "nodes": [{
                            "modId": 100,
                            "pictureUrl": "https://cdn.test/100-pic.jpg",
                            "thumbnailUrl": "https://cdn.test/100-thumb.jpg",
                            "thumbnailLargeUrl": "https://cdn.test/100-large.jpg",
                            "thumbnailBlurredUrl": "https://cdn.test/100-blur.jpg",
                            "thumbnailLargeBlurredUrl": "https://cdn.test/100-large-blur.jpg",
                        }],
                    }
                }
            }).encode(), {}

        try:
            globals()["http"] = fake_media_http
            budget = RequestBudget(2)
            page = fetch_metadata_page("test-key", 0, 1, True, budget, delay=0)
            check(page is not None and page["ok"] and page["mediaOk"] and not page["fallback"],
                  "correct media fields should succeed without fallback")
            check(page["used"] == 1 and budget.used == 1, "media page should use 1 request")
            query = media_calls[0].get("query", "")
            for field in ("pictureUrl", "thumbnailUrl", "thumbnailLargeUrl",
                          "thumbnailBlurredUrl", "thumbnailLargeBlurredUrl"):
                check(field in query, f"metadata media query missing {field}")
            check("mediaUrls" not in query, "metadata media query must not ask for mediaUrls")
            compact = compact_index_row(page["nodes"][0])
            check(
                compact["mediaUrls"] == [
                    "https://cdn.test/100-large.jpg",
                    "https://cdn.test/100-pic.jpg",
                    "https://cdn.test/100-thumb.jpg",
                ],
                "metadata page media fields should compact in order",
            )
        finally:
            globals()["http"] = original_http

        # ---- refresh-media mock, merge, cap, and resume --------------------
        refresh_index = tmp / "refresh_index.jsonl"
        refresh_state = tmp / "refresh_state.json"
        write_index([
            {"modId": 1, "name": "Refresh 1"},
            {"modId": 2, "name": "Refresh 2"},
            {"modId": 4, "name": "Refresh 4"},
        ], refresh_index)
        write_state({
            "offset": 7,
            "total": 100,
            "indexFetched": 3,
            "staleSkipped": 0,
            "detailed": 0,
            "requests": 3,
            "lastFetch": None,
            "quota": {},
            "note": "",
        }, refresh_state)

        refresh_calls: list[tuple[str, dict]] = []
        validate_calls: list[str] = []
        refresh_nodes = [
            {"modId": 1,
             "pictureUrl": "https://cdn.test/1-pic.jpg",
             "thumbnailUrl": "https://cdn.test/1-thumb.jpg",
             "thumbnailLargeUrl": "https://cdn.test/1-large.jpg"},
            {"modId": 3, "pictureUrl": "https://cdn.test/3-pic.jpg"},
            {"modId": 2,
             "thumbnailLargeUrl": "https://cdn.test/2-large.jpg",
             "thumbnailUrl": "https://cdn.test/2-thumb.jpg"},
            {"modId": 4, "pictureUrl": "https://cdn.test/4-pic.jpg"},
        ]

        def fake_refresh_http(url, key, payload=None):
            payload = payload or {}
            refresh_calls.append((payload.get("query", ""), payload.get("variables") or {}))
            variables = payload.get("variables") or {}
            offset = int(variables.get("offset") or 0)
            count = int(variables.get("count") or 0)
            return 200, json.dumps({
                "data": {
                    "mods": {
                        "totalCount": len(refresh_nodes),
                        "nodes": refresh_nodes[offset:offset + count],
                    }
                }
            }).encode(), {}

        original_load_key = load_key
        original_validate = validate
        try:
            globals()["http"] = fake_refresh_http
            globals()["load_key"] = lambda: "test-key"
            globals()["validate"] = lambda key: (
                validate_calls.append(key) or {
                    "safe": {"name": "tester", "is_premium": False, "is_supporter": False},
                    "quota": {"hourly_remaining": 500, "daily_remaining": 500},
                }
            )
            cmd_refresh_media(
                argparse.Namespace(media_page_size=2, delay=0, max_requests=2),
                index_path=refresh_index,
                state_path=refresh_state,
            )
            first_rows = {row["modId"]: row for row in load_index(refresh_index)}
            first_state = load_state(refresh_state)
            check(
                sorted(first_rows) == [1, 2, 4],
                "refresh-media must not add mods missing from the index",
            )
            check(
                first_rows[1]["mediaUrls"] == [
                    "https://cdn.test/1-large.jpg",
                    "https://cdn.test/1-pic.jpg",
                    "https://cdn.test/1-thumb.jpg",
                ],
                "refresh-media order wrong",
            )
            check("mediaUrls" not in first_rows[2], "capped run must not touch later page")
            check(
                first_state["mediaOffset"] == 2
                and first_state["offset"] == 7
                and first_state["total"] == 100
                and first_state["requests"] == 5,
                f"refresh-media state wrong after cap: {first_state}",
            )
            check(len(refresh_calls) == 1 and validate_calls == ["test-key"],
                  "capped refresh-media should validate once and fetch one page")
            query, variables = refresh_calls[0]
            check(
                "query ($offset: Int!, $count: Int!)" in query
                and "gameDomainName" in query and "cyberpunk2077" in query
                and "endorsements" in query
                and "modId pictureUrl thumbnailUrl thumbnailLargeUrl" in query
                and "mediaUrls" not in query,
                f"refresh-media query shape wrong: {query}",
            )
            check(
                variables.get("offset") == 0 and variables.get("count") == 2
                and isinstance(variables.get("offset"), int)
                and isinstance(variables.get("count"), int),
                f"refresh-media variables wrong: {variables}",
            )
            check(
                first_rows[1].get("thumbnailUrl") == "https://cdn.test/1-thumb.jpg"
                and first_rows[1].get("pictureUrl") == "https://cdn.test/1-pic.jpg"
                and first_rows[1].get("thumbnailLargeUrl") == "https://cdn.test/1-large.jpg",
                "refresh-media should keep individual camelCase fields",
            )
            check("https://cdn.test/3-pic.jpg" not in json.dumps(first_rows),
                  "refresh-media must skip rows not in index")

            cmd_refresh_media(
                argparse.Namespace(media_page_size=2, delay=0, max_requests=3),
                index_path=refresh_index,
                state_path=refresh_state,
            )
            second_rows = {row["modId"]: row for row in load_index(refresh_index)}
            second_state = load_state(refresh_state)
            check(
                len(refresh_calls) == 2
                and refresh_calls[1][1] == {"offset": 2, "count": 2},
                f"resume should continue from mediaOffset: {refresh_calls}",
            )
            check(
                second_rows[2]["mediaUrls"] == [
                    "https://cdn.test/2-large.jpg",
                    "https://cdn.test/2-thumb.jpg",
                ]
                and second_rows[4]["mediaUrls"] == ["https://cdn.test/4-pic.jpg"],
                "resumed refresh-media rows wrong",
            )
            check(
                second_state["mediaOffset"] == 4
                and second_state["offset"] == 7
                and second_state["total"] == 100
                and second_state["requests"] == 7,
                f"resume state wrong: {second_state}",
            )
            check(validate_calls == ["test-key", "test-key"],
                  "each refresh-media run should validate once")
        finally:
            globals()["http"] = original_http
            globals()["load_key"] = original_load_key
            globals()["validate"] = original_validate

    print(f"self-test: ok ({checks} checks)", flush=True)


# ---------------------------------------------------------------------------
# CLI


def main() -> None:
    ap = argparse.ArgumentParser(
        description="Staged compact Nexus Mods explorer index (cache/nexus/index.jsonl)",
    )
    ap.add_argument("--refresh", action="store_true",
                    help="fetch metadata pages and upgrade prioritized details")
    ap.add_argument("--refresh-media", action="store_true",
                    help="merge live picture/thumbnail fields into existing index rows")
    ap.add_argument("--media-page-size", type=int,
                    default=MEDIA_REFRESH_PAGE_SIZE_DEFAULT,
                    help="page size for --refresh-media "
                         f"(default {MEDIA_REFRESH_PAGE_SIZE_DEFAULT})")
    ap.add_argument("--limit", type=int, default=500,
                    help="max metadata mods to fetch this run (default 500; 0 = detail-only)")
    ap.add_argument("--max-age-days", type=int, default=MAX_AGE_DAYS_DEFAULT,
                    help=f"skip rows older than this many days (default {MAX_AGE_DAYS_DEFAULT})")
    ap.add_argument("--detail-limit", type=int, default=DETAIL_LIMIT_DEFAULT,
                    help=f"max prioritized detail rows per run (default {DETAIL_LIMIT_DEFAULT})")
    ap.add_argument("--page-size", type=int, default=None,
                    help=f"metadata page size (default {PAGE_SIZE} or NEXUS_INDEX_PAGE_SIZE)")
    ap.add_argument("--delay", type=float, default=DELAY,
                    help=f"seconds between Nexus requests (default {DELAY})")
    ap.add_argument("--max-requests", type=int, default=MAX_REQUESTS_DEFAULT,
                    help=f"hard request cap per run including validate (default {MAX_REQUESTS_DEFAULT})")
    ap.add_argument("--stats", action="store_true",
                    help="print index/detail/stale/quota/category summary (no network unless migrating)")
    ap.add_argument("--validate", action="store_true",
                    help="validate the key and print quota (network)")
    ap.add_argument("--ensure-manifest", action="store_true",
                    help="fetch any manifest nexus: alias ids missing from the index (even if stale)")
    ap.add_argument("--reset", action="store_true",
                    help="delete index.jsonl, classifications.jsonl, and state.json")
    ap.add_argument("--self-test", action="store_true",
                    help="run offline temp-dir checks (no network)")
    args = ap.parse_args()

    if args.media_page_size <= 0:
        ap.error("--media-page-size must be > 0")

    if args.self_test:
        try:
            self_test()
        except AssertionError as exc:
            sys.exit(f"self-test: FAILED: {exc}")
    elif args.reset:
        cmd_reset()
    elif args.refresh_media:
        cmd_refresh_media(args)
    elif args.refresh:
        cmd_refresh(args)
    elif args.stats:
        cmd_stats()
    elif args.ensure_manifest:
        cmd_ensure_manifest(args)
    elif args.validate:
        cmd_validate()
    else:
        ap.print_help()


if __name__ == "__main__":
    main()
