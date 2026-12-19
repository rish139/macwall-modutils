#!/usr/bin/env python3
"""NEXUS image prefetch/lazy cache for MACWALL (stdlib-only).

    python3 tools/nexus_media.py --dry-run
    python3 tools/nexus_media.py --prefetch-good 50 --prefetch-good-adult 20
    python3 tools/nexus_media.py --lazy 107
    python3 tools/nexus_media.py --stats
    python3 tools/nexus_media.py --reset-manifest
    python3 tools/nexus_media.py --self-test

Inputs
------
- ``cache/nexus/index.jsonl`` when present, otherwise fall back to
  ``cache/nexus/catalog.jsonl``.  Compact records are expected to carry:
  ``modId, name, adultContent, endorsements, downloads, updatedAt, createdAt,
  category, tags, mediaUrls, pictureUrl, thumbnailUrl, thumbnailLargeUrl``.
  Raw catalog rows (camelCase GraphQL nodes) are accepted by the same field
  reader.
- ``cache/nexus/classifications.jsonl`` when present: one JSON object per mod
  with ``modId`` and a tier under ``tier``/``classification``/``class``/
  ``tierLabel`` (``DropIn``/``DROP_IN``, ``FitOld``, ``NeedsDep``,
  ``PortedStack``, ``NeedsPort``, ``KnownIssue`` and the non-work tiers).
  A tier embedded on the record itself is used as a fallback.

Pool and selection
------------------
Only fresh records (``updatedAt``, falling back to ``createdAt``, no older
than ``--max-age-days``, default 1095) whose tier is one of ``DropIn``,
``FitOld`` or ``NeedsDep`` enter the likely-work pool; ``PortedStack``,
``NeedsPort``, ``KnownIssue`` and every other tier are excluded.  Ranking is
tier order (DropIn, FitOld, NeedsDep), endorsements descending, downloads
descending (modId only breaks exact ties).  Prefetch takes up to
``--prefetch-good`` (default 1000) non-adult mods and
``--prefetch-good-adult`` (default 500) adult mods from that pool, dedups by
modId, and downloads only each selected mod's primary URL (extra images stay
lazy); short-pool counts are reported when fewer candidates exist than
requested.  ``--lazy MODID`` bypasses the pool and freshness filters for an
explicit on-demand fetch and also fills any missing extra URLs.

Media and cache
---------------
Media URLs come from the record's ``mediaUrls`` (strings, or objects with a
``url``/``uri``/``src`` field) first, then any missing URLs from
``thumbnailLargeUrl``, ``pictureUrl`` and ``thumbnailUrl`` in that order.
The first URL becomes ``primary`` and later unique URLs become ``extra-1``,
``extra-2``, ...  Prefetch downloads only ``primary`` per selected mod; lazy
fetching downloads every missing URL for that mod.  Records with no usable URL
are skipped and counted missing.

Files live under ``cache/nexus/images/<modId>/primary.<ext>`` and
``extra-<n>.<ext>``; ``cache/nexus/images/manifest.jsonl`` holds one JSON line
per (modId, kind):
``{modId, kind, url, file, status, fetchedAt, width, height}`` where ``file``
is relative to ``cache/nexus/images`` (e.g. ``107/primary.jpg``).  Status is
``ok``, ``failed`` or ``missing``.  ``--reset-manifest`` deletes only the
manifest, leaving images in place.

Downloader
----------
No API key is read, used or printed.  Images are fetched with ``urllib`` (UA
header, 20 s timeout), two worker threads at most, 0.15 s pacing between
request starts, and limited retries (2) on 5xx/network errors; 4xx responses
are skipped without retry.  Existing manifest entries with ``status=ok`` whose
file is present are skipped on reruns.  Downloads use a temp file in the target
directory and an atomic ``os.replace``; each attempt is appended to
``cache/nexus/requests.log`` with query strings stripped so tokens are not
logged.  ``--dry-run`` performs no requests and writes no files or manifest.

``--self-test`` runs offline temp-directory checks for ranking, adult split,
dedup, freshness, resume, manifest, picture-field ordering, primary-only
prefetch vs lazy extras, retries/4xx and catalog fallback; it never touches
the real cache or the network.
"""
from __future__ import annotations

import argparse
import concurrent.futures
import datetime
import json
import os
import re
import struct
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
CACHE_DIR = REPO / "cache" / "nexus"
INDEX_PATH = CACHE_DIR / "index.jsonl"
CATALOG_PATH = CACHE_DIR / "catalog.jsonl"
CLASSIFICATIONS_PATH = CACHE_DIR / "classifications.jsonl"
IMAGES_DIR = CACHE_DIR / "images"
MANIFEST_NAME = "manifest.jsonl"
REQLOG_PATH = CACHE_DIR / "requests.log"

DEFAULT_MAX_AGE_DAYS = 1095
DEFAULT_PREFETCH_GOOD = 1000
DEFAULT_PREFETCH_GOOD_ADULT = 500

MAX_WORKERS = 2
PACE_SECONDS = 0.15
TIMEOUT_SECONDS = 20.0
MAX_RETRIES = 2
RETRY_BASE_DELAY = 0.25
UA = "cp2077-epic-modkit-nexus-media/0.1"

TIER_RANK = {"DropIn": 0, "FitOld": 1, "NeedsDep": 2}
LIKELY_TIERS = tuple(TIER_RANK)
EXCLUDED_TIERS = ("PortedStack", "NeedsPort", "KnownIssue")
TIER_ALIASES = {
    "dropin": "DropIn",
    "fitold": "FitOld",
    "viableolder": "FitOld",
    "viableatolder": "FitOld",
    "needsdep": "NeedsDep",
    "needsdependency": "NeedsDep",
    "portedstack": "PortedStack",
    "needsport": "NeedsPort",
    "knownissue": "KnownIssue",
    "needsbump": "NeedsBump",
    "frameworkbump": "NeedsBump",
    "unknown": "Unknown",
    "skipframework": "SkipFramework",
    "skiptool": "SkipTool",
}
MANIFEST_KEYS = ("modId", "kind", "url", "file", "status", "fetchedAt", "width", "height")

_REQLOG_LOCK = threading.Lock()


# ---------------------------------------------------------------------------
# input loading


@dataclass
class ModRecord:
    mod_id: int
    name: str
    adult: bool
    endorsements: int
    downloads: int
    updated_at: datetime.datetime | None
    created_at: datetime.datetime | None
    category: str
    tags: list[str]
    media_urls: list[str]
    thumbnail_url: str | None
    tier: str = "Unknown"


@dataclass
class Dataset:
    records: list[ModRecord]
    by_mod_id: dict[int, ModRecord]
    source_path: Path | None
    classifications_path: Path | None
    records_bad: int
    classifications_bad: int
    classified_count: int


@dataclass
class Pool:
    all_records: list[ModRecord]
    fresh: list[ModRecord]
    stale: list[ModRecord]
    likely: list[ModRecord]
    ranked: list[ModRecord]
    non_adult: list[ModRecord]
    adult: list[ModRecord]
    tier_counts_fresh: dict[str, int]
    max_age_days: int


@dataclass
class Selection:
    good: list[ModRecord]
    adult: list[ModRecord]
    good_requested: int
    adult_requested: int

    @property
    def good_short(self) -> int:
        return max(0, self.good_requested - len(self.good))

    @property
    def adult_short(self) -> int:
        return max(0, self.adult_requested - len(self.adult))


@dataclass
class MediaItem:
    mod_id: int
    kind: str
    url: str


def _get_first(raw: dict, *keys):
    for key in keys:
        if key in raw and raw[key] is not None:
            return raw[key]
    return None


def _as_int(value) -> int:
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, (int, float)):
        return int(value)
    if isinstance(value, str):
        text = value.strip().replace(",", "")
        try:
            return int(float(text))
        except ValueError:
            return 0
    return 0


def _as_bool(value) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "y")
    return False


def parse_timestamp(value) -> datetime.datetime | None:
    if value is None:
        return None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        secs = float(value) / 1000.0 if float(value) > 1e12 else float(value)
        try:
            return datetime.datetime.fromtimestamp(secs, datetime.timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=datetime.timezone.utc)
    return parsed.astimezone(datetime.timezone.utc)


def normalize_tier(value) -> str | None:
    if isinstance(value, dict):
        for key in ("tier", "classification", "class", "label", "name", "value", "result"):
            if key in value:
                tier = normalize_tier(value[key])
                if tier:
                    return tier
        return None
    if not isinstance(value, str):
        return None
    key = re.sub(r"[^a-z0-9]+", "", value.lower())
    for prefix in ("tier", "classification"):
        if key.startswith(prefix) and key[len(prefix):] in TIER_ALIASES:
            key = key[len(prefix):]
            break
    return TIER_ALIASES.get(key)


def extract_tier_field(obj: dict) -> str | None:
    for key in ("tier", "classification", "class", "tierLabel", "tier_label", "label"):
        if key in obj:
            tier = normalize_tier(obj[key])
            if tier:
                return tier
    return None


def _extract_mod_id(obj: dict) -> int | None:
    for key in ("modId", "mod_id", "id"):
        if key in obj:
            value = obj[key]
            if isinstance(value, bool):
                continue
            try:
                mod_id = int(value)
            except (TypeError, ValueError):
                continue
            if mod_id > 0:
                return mod_id
    return None


def _url_list(value) -> list[str]:
    out: list[str] = []

    def visit(item):
        if isinstance(item, str):
            out.append(item)
        elif isinstance(item, list):
            for child in item:
                visit(child)
        elif isinstance(item, dict):
            for key in ("url", "uri", "src", "imageUrl", "image_url", "link", "href"):
                if key in item:
                    visit(item[key])
                    return

    visit(value)
    return out


def _normalize_url(value: str) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    if text.startswith("//"):
        text = "https:" + text
    try:
        parts = urllib.parse.urlsplit(text)
    except ValueError:
        return None
    if parts.scheme not in ("http", "https") or not parts.netloc:
        return None
    return text


def _record_from_raw(raw: dict, mod_id: int) -> ModRecord:
    name = str(_get_first(raw, "name") or f"mod {mod_id}")
    adult = _as_bool(_get_first(raw, "adultContent", "adult_content"))
    endorsements = _as_int(_get_first(raw, "endorsements"))
    downloads = _as_int(_get_first(raw, "downloads"))
    updated_at = parse_timestamp(_get_first(raw, "updatedAt", "updated_at"))
    created_at = parse_timestamp(_get_first(raw, "createdAt", "created_at"))

    category = _get_first(raw, "category", "modCategory") or ""
    if isinstance(category, dict):
        category = category.get("name") or ""
    category = str(category)

    tags: list[str] = []
    raw_tags = _get_first(raw, "tags") or []
    if isinstance(raw_tags, list):
        for tag in raw_tags:
            if isinstance(tag, str):
                tags.append(tag)
            elif isinstance(tag, dict) and isinstance(tag.get("name"), str):
                tags.append(tag["name"])

    media_urls: list[str] = []
    for candidate in _url_list(_get_first(raw, "mediaUrls", "media_urls")):
        url = _normalize_url(candidate)
        if url and url not in media_urls:
            media_urls.append(url)
    # Live picture fields fall back in primary/extra order: large, full, thumbnail.
    for keys in (
        ("thumbnailLargeUrl", "thumbnail_large_url"),
        ("pictureUrl", "picture_url"),
        ("thumbnailUrl", "thumbnail_url"),
    ):
        for candidate in _url_list(_get_first(raw, *keys)):
            url = _normalize_url(candidate)
            if url and url not in media_urls:
                media_urls.append(url)

    thumbnail_url = None
    for candidate in _url_list(_get_first(raw, "thumbnailUrl", "thumbnail_url")):
        url = _normalize_url(candidate)
        if url:
            thumbnail_url = url
            break

    return ModRecord(
        mod_id=mod_id,
        name=name,
        adult=adult,
        endorsements=endorsements,
        downloads=downloads,
        updated_at=updated_at,
        created_at=created_at,
        category=category,
        tags=tags,
        media_urls=media_urls,
        thumbnail_url=thumbnail_url,
    )


def read_jsonl(path: Path | None) -> tuple[list[dict], int]:
    rows: list[dict] = []
    bad = 0
    if path is None or not Path(path).exists():
        return rows, bad
    with Path(path).open("r", encoding="utf-8", errors="replace") as fh:
        for line in fh:
            text = line.strip()
            if not text or text.startswith("#"):
                continue
            try:
                obj = json.loads(text)
            except json.JSONDecodeError:
                bad += 1
                continue
            if isinstance(obj, dict):
                rows.append(obj)
            else:
                bad += 1
    return rows, bad


def load_classifications(path: Path) -> tuple[dict[int, str], int]:
    rows, bad = read_jsonl(path)
    tiers: dict[int, str] = {}
    for row in rows:
        mod_id = _extract_mod_id(row)
        tier = extract_tier_field(row)
        if mod_id is None or not tier:
            bad += 1
            continue
        tiers[mod_id] = tier
    return tiers, bad


def load_dataset(cache_dir: Path = CACHE_DIR) -> Dataset:
    cache_dir = Path(cache_dir)
    index_path = cache_dir / "index.jsonl"
    catalog_path = cache_dir / "catalog.jsonl"
    source_path: Path | None = None
    if index_path.exists():
        source_path = index_path
    elif catalog_path.exists():
        source_path = catalog_path

    classifications_path = cache_dir / "classifications.jsonl"
    if not classifications_path.exists():
        classifications_path = None

    class_map: dict[int, str] = {}
    class_bad = 0
    if classifications_path is not None:
        class_map, class_bad = load_classifications(classifications_path)

    rows, records_bad = read_jsonl(source_path)
    by_mod_id: dict[int, ModRecord] = {}
    for raw in rows:
        mod_id = _extract_mod_id(raw)
        if mod_id is None:
            records_bad += 1
            continue
        record = _record_from_raw(raw, mod_id)
        record.tier = class_map.get(mod_id) or extract_tier_field(raw) or "Unknown"
        by_mod_id[mod_id] = record  # later duplicate lines replace earlier ones

    records = [by_mod_id[key] for key in sorted(by_mod_id)]
    classified = sum(1 for record in records if record.tier != "Unknown")
    return Dataset(
        records=records,
        by_mod_id=by_mod_id,
        source_path=source_path,
        classifications_path=classifications_path,
        records_bad=records_bad,
        classifications_bad=class_bad,
        classified_count=classified,
    )


# ---------------------------------------------------------------------------
# pool, ranking, selection


def is_fresh(record: ModRecord, now: datetime.datetime, max_age_days: int) -> bool:
    stamp = record.updated_at or record.created_at
    if stamp is None:
        return False
    age_days = (now - stamp).total_seconds() / 86400.0
    return age_days <= max_age_days


def _rank_key(record: ModRecord):
    return (
        TIER_RANK.get(record.tier, 99),
        -record.endorsements,
        -record.downloads,
        record.mod_id,
    )


def build_pool(dataset: Dataset, max_age_days: int = DEFAULT_MAX_AGE_DAYS,
               now: datetime.datetime | None = None) -> Pool:
    if now is None:
        now = datetime.datetime.now(datetime.timezone.utc)
    elif now.tzinfo is None:
        now = now.replace(tzinfo=datetime.timezone.utc)

    fresh: list[ModRecord] = []
    stale: list[ModRecord] = []
    tier_counts: Counter = Counter()
    for record in dataset.records:
        if is_fresh(record, now, max_age_days):
            fresh.append(record)
            tier_counts[record.tier] += 1
        else:
            stale.append(record)

    likely = [record for record in fresh if record.tier in TIER_RANK]
    ranked = sorted(likely, key=_rank_key)
    non_adult = [record for record in ranked if not record.adult]
    adult = [record for record in ranked if record.adult]
    return Pool(
        all_records=list(dataset.records),
        fresh=fresh,
        stale=stale,
        likely=likely,
        ranked=ranked,
        non_adult=non_adult,
        adult=adult,
        tier_counts_fresh=dict(tier_counts),
        max_age_days=max_age_days,
    )


def select_prefetch(pool: Pool, good_n: int, adult_n: int) -> Selection:
    good_n = max(0, int(good_n))
    adult_n = max(0, int(adult_n))
    return Selection(
        good=pool.non_adult[:good_n],
        adult=pool.adult[:adult_n],
        good_requested=good_n,
        adult_requested=adult_n,
    )


def lazy_records(dataset: Dataset, mod_ids: list[int]) -> tuple[list[ModRecord], list[int]]:
    records: list[ModRecord] = []
    not_found: list[int] = []
    seen: set[int] = set()
    for mod_id in mod_ids:
        if mod_id in seen:
            continue
        seen.add(mod_id)
        record = dataset.by_mod_id.get(mod_id)
        if record is None:
            not_found.append(mod_id)
        else:
            records.append(record)
    return records, not_found


# ---------------------------------------------------------------------------
# media resolution and image helpers


def resolve_media_urls(record: ModRecord) -> list[tuple[str, str]]:
    """Resolve (kind, url) pairs from record mediaUrls plus thumbnailUrl.

    ``_record_from_raw`` has already merged ``thumbnailLargeUrl``/``pictureUrl``/
    ``thumbnailUrl`` into ``media_urls`` in order.  First unique URL is
    ``primary``, the rest are ``extra-1``, ``extra-2``, ...  An absent/empty
    result means the caller skips the mod and counts it missing.
    """
    urls: list[str] = []
    for candidate in list(record.media_urls) + ([record.thumbnail_url] if record.thumbnail_url else []):
        url = _normalize_url(candidate) if isinstance(candidate, str) else None
        if url and url not in urls:
            urls.append(url)
    out: list[tuple[str, str]] = []
    for index, url in enumerate(urls):
        kind = "primary" if index == 0 else f"extra-{index}"
        out.append((kind, url))
    return out


_KNOWN_EXTENSIONS = ("png", "jpg", "jpeg", "webp", "gif", "avif", "bmp")


def guess_extension(url: str) -> str | None:
    try:
        path = urllib.parse.urlsplit(url).path
    except ValueError:
        return None
    suffix = Path(path).suffix.lower().lstrip(".")
    if suffix in _KNOWN_EXTENSIONS:
        return suffix
    return None


def extension_from_content_type(content_type: str) -> str | None:
    if not content_type:
        return None
    mime = content_type.split(";", 1)[0].strip().lower()
    return {
        "image/png": "png",
        "image/jpeg": "jpg",
        "image/jpg": "jpg",
        "image/webp": "webp",
        "image/gif": "gif",
        "image/avif": "avif",
        "image/bmp": "bmp",
        "image/svg+xml": "svg",
    }.get(mime)


def extension_from_magic(body: bytes) -> str | None:
    if body.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if body.startswith(b"\xff\xd8"):
        return "jpg"
    if body[:6] in (b"GIF87a", b"GIF89a"):
        return "gif"
    if len(body) >= 12 and body[:4] == b"RIFF" and body[8:12] == b"WEBP":
        return "webp"
    if body.startswith(b"BM"):
        return "bmp"
    return None


def _select_extension(url: str, content_type: str, body: bytes) -> str:
    return (
        guess_extension(url)
        or extension_from_content_type(content_type)
        or extension_from_magic(body)
        or "img"
    )


def image_dimensions(body: bytes) -> tuple[int | None, int | None]:
    if not body:
        return None, None
    try:
        if body.startswith(b"\x89PNG\r\n\x1a\n") and len(body) >= 24 and body[12:16] == b"IHDR":
            width, height = struct.unpack(">II", body[16:24])
            return int(width), int(height)

        if body[:6] in (b"GIF87a", b"GIF89a") and len(body) >= 10:
            width, height = struct.unpack("<HH", body[6:10])
            return int(width), int(height)

        if body.startswith(b"\xff\xd8"):
            i = 2
            n = len(body)
            while i + 9 < n:
                if body[i] != 0xFF:
                    i += 1
                    continue
                while i < n and body[i] == 0xFF:
                    i += 1
                if i >= n:
                    break
                marker = body[i]
                i += 1
                if marker in (0xD8, 0xD9, 0x00) or 0xD0 <= marker <= 0xD7:
                    continue
                if i + 2 > n:
                    break
                seg_len = struct.unpack(">H", body[i:i + 2])[0]
                if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
                    if i + 7 <= n:
                        height, width = struct.unpack(">HH", body[i + 3:i + 7])
                        return int(width), int(height)
                    break
                if seg_len < 2:
                    break
                i += seg_len

        if len(body) >= 30 and body[:4] == b"RIFF" and body[8:12] == b"WEBP":
            chunk = body[12:16]
            if chunk == b"VP8X":
                width = 1 + int.from_bytes(body[24:27], "little")
                height = 1 + int.from_bytes(body[27:30], "little")
                return width, height
            if chunk == b"VP8 " and body[23:26] == b"\x9d\x01\x2a":
                width = struct.unpack("<H", body[26:28])[0] & 0x3FFF
                height = struct.unpack("<H", body[28:30])[0] & 0x3FFF
                return int(width), int(height)
            if chunk == b"VP8L" and len(body) >= 25 and body[20] == 0x2F:
                bits = int.from_bytes(body[21:25], "little")
                width = (bits & 0x3FFF) + 1
                height = ((bits >> 14) & 0x3FFF) + 1
                return width, height
    except (struct.error, IndexError, ValueError):
        pass
    return None, None


def redact_url(url: str) -> str:
    try:
        parts = urllib.parse.urlsplit(url)
    except ValueError:
        return ""
    if parts.scheme and parts.netloc:
        return f"{parts.scheme}://{parts.netloc}{parts.path}"
    return parts.path


# ---------------------------------------------------------------------------
# manifest


def _iso_now(now: datetime.datetime | None = None) -> str:
    stamp = now or datetime.datetime.now(datetime.timezone.utc)
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=datetime.timezone.utc)
    return stamp.astimezone(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def manifest_entry(mod_id: int, kind: str, url: str, file: str, status: str,
                   fetched_at: str, width: int | None = None,
                   height: int | None = None) -> dict:
    return {
        "modId": int(mod_id),
        "kind": kind,
        "url": url or "",
        "file": file or "",
        "status": status,
        "fetchedAt": fetched_at,
        "width": width,
        "height": height,
    }


def _kind_sort_key(kind: str):
    if kind == "primary":
        return (0, 0)
    match = re.fullmatch(r"extra-(\d+)", kind)
    if match:
        return (1, int(match.group(1)))
    return (2, 0)


class Manifest:
    def __init__(self, path: Path, images_dir: Path):
        self.path = Path(path)
        self.images_dir = Path(images_dir)
        self.entries: dict[tuple[int, str], dict] = {}

    @classmethod
    def load(cls, path: Path, images_dir: Path) -> "Manifest":
        manifest = cls(path, images_dir)
        rows, _bad = read_jsonl(manifest.path)
        for row in rows:
            mod_id = _extract_mod_id(row)
            kind = row.get("kind")
            if mod_id is None or not isinstance(kind, str) or not kind:
                continue
            entry = manifest_entry(
                mod_id,
                kind,
                row.get("url", ""),
                row.get("file", ""),
                str(row.get("status") or "pending"),
                row.get("fetchedAt"),
                row.get("width"),
                row.get("height"),
            )
            manifest.entries[(mod_id, kind)] = entry
        return manifest

    def get(self, mod_id: int, kind: str) -> dict | None:
        return self.entries.get((int(mod_id), kind))

    def upsert(self, entry: dict) -> None:
        normalized = manifest_entry(
            entry["modId"],
            entry["kind"],
            entry.get("url", ""),
            entry.get("file", ""),
            entry.get("status", "pending"),
            entry.get("fetchedAt"),
            entry.get("width"),
            entry.get("height"),
        )
        self.entries[(normalized["modId"], normalized["kind"])] = normalized

    def sorted_entries(self) -> list[dict]:
        return sorted(
            self.entries.values(),
            key=lambda entry: (entry["modId"], _kind_sort_key(entry["kind"])),
        )

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        text = "".join(
            json.dumps(entry, ensure_ascii=False) + "\n"
            for entry in self.sorted_entries()
        )
        tmp = self.path.with_name(
            f"{self.path.name}.tmp.{os.getpid()}.{threading.get_ident()}"
        )
        try:
            tmp.write_text(text, encoding="utf-8")
            os.replace(tmp, self.path)
        finally:
            if tmp.exists():
                try:
                    tmp.unlink()
                except OSError:
                    pass

    def file_path(self, entry: dict | None) -> Path | None:
        if not entry:
            return None
        rel = entry.get("file") or ""
        if not rel:
            return None
        path = Path(rel)
        return path if path.is_absolute() else self.images_dir / path


def _is_ok_present(entry: dict | None, images_dir: Path) -> bool:
    if not entry or entry.get("status") != "ok":
        return False
    rel = entry.get("file") or ""
    if not rel:
        return False
    path = Path(rel)
    if not path.is_absolute():
        path = Path(images_dir) / path
    try:
        return path.is_file() and path.stat().st_size > 0
    except OSError:
        return False


def reset_manifest(manifest_path: Path = IMAGES_DIR / MANIFEST_NAME) -> bool:
    path = Path(manifest_path)
    if path.exists():
        path.unlink()
        return True
    return False


def cache_size(images_dir: Path = IMAGES_DIR) -> tuple[int, int]:
    files = 0
    total = 0
    root = Path(images_dir)
    if not root.exists():
        return files, total
    for path in root.rglob("*"):
        if not path.is_file():
            continue
        name = path.name
        if name == MANIFEST_NAME or name.endswith(".tmp") or ".tmp." in name:
            continue
        try:
            total += path.stat().st_size
        except OSError:
            continue
        files += 1
    return files, total


# ---------------------------------------------------------------------------
# downloader


class Pacer:
    """Space request starts at least ``delay`` seconds apart across workers."""

    def __init__(self, delay: float):
        self.delay = max(0.0, float(delay))
        self._lock = threading.Lock()
        self._next = 0.0

    def wait(self) -> None:
        if self.delay <= 0:
            return
        with self._lock:
            now = time.monotonic()
            start = max(now, self._next)
            self._next = start + self.delay
        remaining = start - time.monotonic()
        if remaining > 0:
            time.sleep(remaining)


def append_request_log(log_path: Path, url: str, status: int, secs: float,
                       mod_id: int | None = None) -> None:
    entry = {
        "ts": int(time.time()),
        "url": redact_url(url),
        "status": int(status),
        "secs": round(float(secs), 3),
        "kind": "image",
    }
    if mod_id is not None:
        entry["modId"] = int(mod_id)
    line = json.dumps(entry, ensure_ascii=False) + "\n"
    path = Path(log_path)
    with _REQLOG_LOCK:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as fh:
            fh.write(line)


def urllib_fetch(url: str, timeout: float = TIMEOUT_SECONDS) -> tuple[int, bytes, str]:
    request = urllib.request.Request(
        url,
        headers={"User-Agent": UA, "Accept": "image/*,*/*;q=0.8"},
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            body = response.read()
            content_type = response.headers.get("Content-Type", "")
            status = getattr(response, "status", 200) or 200
            return int(status), body, content_type
    except urllib.error.HTTPError as exc:
        content_type = ""
        try:
            content_type = exc.headers.get("Content-Type", "") if exc.headers else ""
        except Exception:
            content_type = ""
        return int(exc.code), b"", content_type
    except (urllib.error.URLError, TimeoutError, OSError, ValueError):
        return 0, b"", ""


def download_item(
    item: MediaItem,
    images_dir: Path,
    log_path: Path = REQLOG_PATH,
    *,
    fetcher=urllib_fetch,
    pacer: Pacer | None = None,
    timeout: float = TIMEOUT_SECONDS,
    retries: int = MAX_RETRIES,
    retry_delay: float = RETRY_BASE_DELAY,
    now: datetime.datetime | None = None,
) -> tuple[str, dict]:
    """Fetch one media item, retrying 5xx/network errors but not 4xx."""
    attempts = max(0, int(retries)) + 1
    status = 0
    body = b""
    content_type = ""
    for attempt in range(attempts):
        if pacer is not None:
            pacer.wait()
        started = time.monotonic()
        try:
            status, body, content_type = fetcher(item.url, timeout)
        except Exception:
            status, body, content_type = 0, b"", ""
        secs = time.monotonic() - started
        append_request_log(log_path, item.url, status, secs, item.mod_id)

        if 200 <= status < 300 and body:
            break
        if 400 <= status < 500:
            break  # skip 4xx without retrying
        if status == 0 or 500 <= status < 600:
            if attempt < attempts - 1:
                if retry_delay > 0:
                    time.sleep(retry_delay * (2 ** attempt))
                continue
        break

    fetched_at = _iso_now(now)
    if 200 <= status < 300 and body:
        extension = _select_extension(item.url, content_type, body)
        rel_file = f"{item.mod_id}/{item.kind}.{extension}"
        target = Path(images_dir) / rel_file
        tmp = target.with_name(
            f".{target.name}.{os.getpid()}.{threading.get_ident()}.tmp"
        )
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            with tmp.open("wb") as fh:
                fh.write(body)
            os.replace(tmp, target)
        except OSError:
            if tmp.exists():
                try:
                    tmp.unlink()
                except OSError:
                    pass
            entry = manifest_entry(
                item.mod_id, item.kind, item.url, "", "failed", fetched_at
            )
            return "failed", entry
        finally:
            if tmp.exists():
                try:
                    tmp.unlink()
                except OSError:
                    pass
        width, height = image_dimensions(body)
        entry = manifest_entry(
            item.mod_id, item.kind, item.url, rel_file, "ok", fetched_at, width, height
        )
        return "downloaded", entry

    entry = manifest_entry(
        item.mod_id, item.kind, item.url, "", "failed", fetched_at
    )
    return "failed", entry


def build_media_plan(
    records: list[ModRecord], *, primary_only: bool = False
) -> tuple[list[MediaItem], list[ModRecord]]:
    items: list[MediaItem] = []
    missing: list[ModRecord] = []
    seen_mods: set[int] = set()
    seen_keys: set[tuple[int, str]] = set()
    for record in records:
        if record.mod_id in seen_mods:
            continue
        seen_mods.add(record.mod_id)
        media = resolve_media_urls(record)
        if not media:
            missing.append(record)
            continue
        if primary_only:
            media = media[:1]
        for kind, url in media:
            key = (record.mod_id, kind)
            if key in seen_keys:
                continue
            seen_keys.add(key)
            items.append(MediaItem(record.mod_id, kind, url))
    return items, missing


def execute_items(
    records: list[ModRecord],
    images_dir: Path = IMAGES_DIR,
    manifest_path: Path | None = None,
    log_path: Path = REQLOG_PATH,
    *,
    dry_run: bool = False,
    fetcher=urllib_fetch,
    pace_seconds: float = PACE_SECONDS,
    timeout: float = TIMEOUT_SECONDS,
    retries: int = MAX_RETRIES,
    retry_delay: float = RETRY_BASE_DELAY,
    max_workers: int = MAX_WORKERS,
    verbose: bool = True,
    primary_only: bool = False,
    now: datetime.datetime | None = None,
) -> dict:
    images_dir = Path(images_dir)
    if manifest_path is None:
        manifest_path = images_dir / MANIFEST_NAME
    manifest = Manifest.load(manifest_path, images_dir)
    items, missing_records = build_media_plan(records, primary_only=primary_only)

    tally = {
        "mods": len({record.mod_id for record in records}),
        "items": len(items),
        "downloaded": 0,
        "skipped": 0,
        "missing": len(missing_records),
        "failed": 0,
        "pending": 0,
    }

    if dry_run:
        for item in items:
            if _is_ok_present(manifest.get(item.mod_id, item.kind), images_dir):
                tally["skipped"] += 1
            else:
                tally["pending"] += 1
        return tally

    if missing_records:
        fetched_at = _iso_now(now)
        for record in missing_records:
            manifest.upsert(
                manifest_entry(record.mod_id, "primary", "", "", "missing", fetched_at)
            )
        manifest.save()

    to_fetch: list[MediaItem] = []
    for item in items:
        if _is_ok_present(manifest.get(item.mod_id, item.kind), images_dir):
            tally["skipped"] += 1
        else:
            to_fetch.append(item)

    if to_fetch:
        images_dir.mkdir(parents=True, exist_ok=True)
        pacer = Pacer(pace_seconds)

        def work(item: MediaItem) -> tuple[str, dict]:
            try:
                return download_item(
                    item,
                    images_dir,
                    log_path,
                    fetcher=fetcher,
                    pacer=pacer,
                    timeout=timeout,
                    retries=retries,
                    retry_delay=retry_delay,
                    now=now,
                )
            except Exception:
                return "failed", manifest_entry(
                    item.mod_id, item.kind, item.url, "", "failed", _iso_now(now)
                )

        with concurrent.futures.ThreadPoolExecutor(
            max_workers=max(1, int(max_workers))
        ) as executor:
            futures = {executor.submit(work, item): item for item in to_fetch}
            for future in concurrent.futures.as_completed(futures):
                item = futures[future]
                outcome, entry = future.result()
                manifest.upsert(entry)
                manifest.save()
                if outcome == "downloaded":
                    tally["downloaded"] += 1
                elif outcome == "failed":
                    tally["failed"] += 1
                    if verbose:
                        print(
                            f"  failed: {item.mod_id}/{item.kind} {redact_url(item.url)}",
                            flush=True,
                        )
                elif outcome == "skipped":
                    tally["skipped"] += 1
        tally["pending"] = max(
            0,
            len(to_fetch) - tally["downloaded"] - tally["failed"],
        )
        if tally["pending"] == 0:
            manifest.save()
    return tally


# ---------------------------------------------------------------------------
# reporting


def print_pool_report(dataset: Dataset, pool: Pool, selection: Selection) -> None:
    source = dataset.source_path.name if dataset.source_path else "missing"
    classifications = (
        dataset.classifications_path.name if dataset.classifications_path else "absent"
    )
    print(
        f"candidate pool: {len(dataset.records)} records from {source} · "
        f"classifications {classifications} ({dataset.classified_count} classified)",
        flush=True,
    )
    tier_counts = pool.tier_counts_fresh
    if (
        dataset.classifications_path is None
        and dataset.classified_count == 0
        and dataset.records
    ):
        print(
            "note: classifications.jsonl absent and no embedded tier fields; "
            "likely-work pool is 0",
            flush=True,
        )
    print(
        f"fresh: {len(pool.fresh)} · stale: {len(pool.stale)} · "
        f"max-age-days: {pool.max_age_days}",
        flush=True,
    )
    print(
        f"likely-work fresh pool: {len(pool.likely)} ("
        f"DropIn {tier_counts.get('DropIn', 0)} · "
        f"FitOld {tier_counts.get('FitOld', 0)} · "
        f"NeedsDep {tier_counts.get('NeedsDep', 0)}) · "
        f"non-adult {len(pool.non_adult)} · adult {len(pool.adult)}",
        flush=True,
    )
    other = sum(
        count for tier, count in tier_counts.items() if tier not in TIER_RANK
    )
    print(
        f"excluded fresh: PortedStack {tier_counts.get('PortedStack', 0)} · "
        f"NeedsPort {tier_counts.get('NeedsPort', 0)} · "
        f"KnownIssue {tier_counts.get('KnownIssue', 0)} · other {other}",
        flush=True,
    )
    print(
        f"selection: good requested {selection.good_requested} "
        f"selected {len(selection.good)} short pool {selection.good_short} · "
        f"adult requested {selection.adult_requested} "
        f"selected {len(selection.adult)} short pool {selection.adult_short} · "
        f"total {len(selection.good) + len(selection.adult)}",
        flush=True,
    )


def print_missing_note(missing: int) -> None:
    if missing <= 0:
        return
    print(
        f"note: {missing} selected mod(s) lacked picture/thumbnail URLs and were "
        "skipped + counted missing",
        flush=True,
    )


def selection_status(
    records: list[ModRecord],
    manifest: Manifest,
    images_dir: Path,
    *,
    primary_only: bool = False,
) -> dict:
    downloaded = 0
    missing = 0
    failed = 0
    pending = 0
    for record in records:
        media = resolve_media_urls(record)
        if not media:
            missing += 1
            continue
        if primary_only:
            media = media[:1]
        for kind, _url in media:
            entry = manifest.get(record.mod_id, kind)
            if _is_ok_present(entry, images_dir):
                downloaded += 1
            elif entry and entry.get("status") == "failed":
                failed += 1
            else:
                pending += 1
    return {
        "downloaded": downloaded,
        "missing": missing,
        "failed": failed,
        "pending": pending,
    }


def print_run_summary(summary: dict, images_dir: Path, dry_run: bool) -> None:
    if dry_run:
        print(
            f"dry-run: mods {summary['mods']} · media items {summary['items']} · "
            f"would fetch {summary['pending']} · already ok {summary['skipped']} · "
            f"missing {summary['missing']} · no network, no writes",
            flush=True,
        )
        return
    files, total_bytes = cache_size(images_dir)
    print(
        f"done: mods {summary['mods']} · downloaded {summary['downloaded']} · "
        f"skipped {summary['skipped']} · missing {summary['missing']} · "
        f"failed {summary['failed']} · pending {summary['pending']} · "
        f"cache bytes {total_bytes} across {files} file(s)",
        flush=True,
    )


# ---------------------------------------------------------------------------
# commands


def cmd_prefetch(args, cache_dir: Path = CACHE_DIR) -> None:
    dataset = load_dataset(cache_dir)
    if dataset.source_path is None:
        sys.exit(
            f"error: no index.jsonl or catalog.jsonl under {cache_dir}"
        )
    now = datetime.datetime.now(datetime.timezone.utc)
    pool = build_pool(dataset, args.max_age_days, now)
    selection = select_prefetch(pool, args.prefetch_good, args.prefetch_good_adult)
    print_pool_report(dataset, pool, selection)

    records = selection.good + selection.adult
    if not records:
        print("prefetch: nothing selected — likely-work fresh pool is empty", flush=True)
        return

    images_dir = Path(cache_dir) / "images"
    manifest_path = images_dir / MANIFEST_NAME
    log_path = Path(cache_dir) / "requests.log"
    summary = execute_items(
        records,
        images_dir=images_dir,
        manifest_path=manifest_path,
        log_path=log_path,
        dry_run=args.dry_run,
        verbose=not args.dry_run,
        primary_only=True,
    )
    print_run_summary(summary, images_dir, args.dry_run)
    print_missing_note(summary["missing"])


def cmd_lazy(args, cache_dir: Path = CACHE_DIR) -> None:
    dataset = load_dataset(cache_dir)
    if dataset.source_path is None:
        sys.exit(f"error: no index.jsonl or catalog.jsonl under {cache_dir}")
    records, not_found = lazy_records(dataset, args.lazy)
    for mod_id in not_found:
        print(f"lazy {mod_id}: not found in {dataset.source_path.name}", flush=True)
    for record in records:
        media = resolve_media_urls(record)
        print(
            f"lazy {record.mod_id}: {record.name[:48]} · tier {record.tier} · "
            f"media {len(media)}",
            flush=True,
        )
        if args.dry_run:
            for kind, url in media:
                print(f"  plan {kind}: {redact_url(url)}", flush=True)
            if not media:
                print(
                    "  missing media or thumbnail URL",
                    flush=True,
                )
    if not records:
        print("lazy: nothing to fetch", flush=True)
        return
    images_dir = Path(cache_dir) / "images"
    manifest_path = images_dir / MANIFEST_NAME
    log_path = Path(cache_dir) / "requests.log"
    summary = execute_items(
        records,
        images_dir=images_dir,
        manifest_path=manifest_path,
        log_path=log_path,
        dry_run=args.dry_run,
        verbose=not args.dry_run,
        primary_only=False,
    )
    print_run_summary(summary, images_dir, args.dry_run)
    print_missing_note(summary["missing"])


def cmd_stats(args, cache_dir: Path = CACHE_DIR) -> None:
    dataset = load_dataset(cache_dir)
    now = datetime.datetime.now(datetime.timezone.utc)
    pool = build_pool(dataset, args.max_age_days, now)
    selection = select_prefetch(pool, args.prefetch_good, args.prefetch_good_adult)
    print_pool_report(dataset, pool, selection)
    if dataset.source_path is None:
        print("note: no index.jsonl or catalog.jsonl found", flush=True)

    images_dir = Path(cache_dir) / "images"
    manifest = Manifest.load(images_dir / MANIFEST_NAME, images_dir)
    counts = selection_status(
        selection.good + selection.adult, manifest, images_dir, primary_only=True
    )
    manifest_counts = Counter(entry.get("status") for entry in manifest.entries.values())
    files, total_bytes = cache_size(images_dir)
    print(
        f"status: downloaded {counts['downloaded']} · missing {counts['missing']} · "
        f"failed {counts['failed']} · pending {counts['pending']}",
        flush=True,
    )
    print(
        f"manifest: {len(manifest.entries)} entries "
        f"(ok {manifest_counts.get('ok', 0)} · failed {manifest_counts.get('failed', 0)} · "
        f"missing {manifest_counts.get('missing', 0)} · "
        f"pending {manifest_counts.get('pending', 0)})",
        flush=True,
    )
    print(f"cache bytes: {total_bytes} across {files} file(s)", flush=True)
    print_missing_note(counts["missing"])


def cmd_reset_manifest(cache_dir: Path = CACHE_DIR) -> None:
    manifest_path = Path(cache_dir) / "images" / MANIFEST_NAME
    removed = reset_manifest(manifest_path)
    if removed:
        print(f"reset manifest: removed {manifest_path}", flush=True)
    else:
        print(f"reset manifest: nothing at {manifest_path}", flush=True)


# ---------------------------------------------------------------------------
# offline self-test


def _selftest_png(width: int, height: int) -> bytes:
    signature = b"\x89PNG\r\n\x1a\n"
    payload = struct.pack(">II", width, height) + bytes([8, 2, 0, 0, 0])
    ihdr = (
        struct.pack(">I", len(payload))
        + b"IHDR"
        + payload
        + struct.pack(">I", zlib.crc32(b"IHDR" + payload) & 0xFFFFFFFF)
    )
    iend = (
        struct.pack(">I", 0)
        + b"IEND"
        + struct.pack(">I", zlib.crc32(b"IEND") & 0xFFFFFFFF)
    )
    return signature + ihdr + iend


def run_self_test() -> int:
    checks: list[str] = []

    def check(name: str, condition: bool, detail: str = "") -> None:
        if not condition:
            raise AssertionError(f"{name}: {detail}")
        checks.append(name)

    with tempfile.TemporaryDirectory(prefix="nexus_media_selftest_") as tmp:
        base = Path(tmp)
        cache = base / "cache" / "nexus"
        cache.mkdir(parents=True)
        fixed_now = datetime.datetime(2026, 12, 18, 12, 0, 0, tzinfo=datetime.timezone.utc)

        def days_ago(days: int) -> str:
            stamp = fixed_now - datetime.timedelta(days=days)
            return stamp.strftime("%Y-%m-%dT%H:%M:%SZ")

        def rec(mod_id: int, end: int = 0, dl: int = 0, adult: bool = False,
                days: int = 10, media=None, thumb=None, tier: str | None = None) -> dict:
            row = {
                "modId": mod_id,
                "name": f"Mod {mod_id}",
                "adultContent": adult,
                "endorsements": end,
                "downloads": dl,
                "updatedAt": days_ago(days),
                "createdAt": days_ago(days + 1),
                "category": "Test",
                "tags": ["test"],
            }
            if media is not None:
                row["mediaUrls"] = media
            if thumb is not None:
                row["thumbnailUrl"] = thumb
            if tier is not None:
                row["tier"] = tier
            return row

        index_rows = [
            rec(3, 200, 500, media=["https://cdn.test/3.png"], thumb="https://cdn.test/3.png"),
            rec(2, 200, 50, media=["https://cdn.test/2.jpg"]),
            rec(
                1,
                100,
                999,
                media=[
                    {"url": "https://cdn.test/1.png?token=topsecret"},
                    "https://cdn.test/1b.png",
                ],
                thumb="https://cdn.test/1.png?token=topsecret",
            ),
            rec(4, 9999, 9999, media=["https://cdn.test/4.png"], tier="FitOld"),
            rec(5, 500, 0, media=["https://cdn.test/5.png"]),
            rec(6, 99999, 99999, media=["https://cdn.test/6.png"]),
            rec(7, 50, 0, media=["https://cdn.test/7.png"]),
            rec(8, 50, 0, media=["https://cdn.test/8.png"]),
            rec(9, 50, 0, adult=True, media=["https://cdn.test/9.png"]),
            rec(10, 80, 0, adult=True, media=["https://cdn.test/10.png"]),
            rec(11, 0, 0, days=2000, media=["https://cdn.test/11.png"]),
            rec(12, 0, 0),
            rec(13, 0, 0, days=1095, media=["https://cdn.test/13.png"]),
            rec(14, 0, 0, days=1096, media=["https://cdn.test/14.png"]),
        ]
        index_rows.append(dict(index_rows[2]))  # duplicate modId 1 line
        (cache / "index.jsonl").write_text(
            "".join(json.dumps(row) + "\n" for row in index_rows), encoding="utf-8"
        )

        class_rows = [
            {"modId": 3, "tier": "DROP_IN"},
            {"modId": 2, "tier": "drop-in"},
            {"modId": 1, "tier": "DropIn"},
            {"modId": 1, "tier": "DropIn"},
            {"modId": 5, "tier": "NeedsDep"},
            {"modId": 6, "tier": "PortedStack"},
            {"modId": 7, "tier": "NeedsPort"},
            {"modId": 8, "tier": "KnownIssue"},
            {"modId": 9, "tier": "DropIn"},
            {"modId": 10, "tier": "FitOld"},
            {"modId": 11, "tier": "DropIn"},
            {"modId": 12, "tier": "DropIn"},
            {"modId": 13, "tier": "DropIn"},
            {"modId": 14, "tier": "DropIn"},
        ]
        (cache / "classifications.jsonl").write_text(
            "".join(json.dumps(row) + "\n" for row in class_rows) + "not-json\n",
            encoding="utf-8",
        )

        dataset = load_dataset(cache)
        check(
            "index preferred over catalog",
            dataset.source_path is not None and dataset.source_path.name == "index.jsonl",
        )
        check("duplicate modId dedup", len(dataset.records) == 14 and len(dataset.by_mod_id) == 14)
        check(
            "tier aliases normalized",
            dataset.by_mod_id[2].tier == "DropIn" and dataset.by_mod_id[3].tier == "DropIn",
        )
        check("embedded tier fallback", dataset.by_mod_id[4].tier == "FitOld")
        check("bad classification line tolerated", dataset.classifications_bad == 1)

        pool = build_pool(dataset, DEFAULT_MAX_AGE_DAYS, fixed_now)
        fresh_ids = {record.mod_id for record in pool.fresh}
        stale_ids = {record.mod_id for record in pool.stale}
        check(
            "freshness default boundary",
            13 in fresh_ids and 14 in stale_ids and 11 in stale_ids,
            f"fresh={sorted(fresh_ids)} stale={sorted(stale_ids)}",
        )
        check(
            "excluded tiers and stale not in likely pool",
            not ({6, 7, 8, 11, 14} & {record.mod_id for record in pool.likely}),
        )
        check(
            "ranking tier then endorsements then downloads",
            [record.mod_id for record in pool.non_adult] == [3, 2, 1, 12, 13, 4, 5],
            str([record.mod_id for record in pool.non_adult]),
        )
        check(
            "adult split",
            [record.mod_id for record in pool.adult] == [9, 10]
            and not (
                {record.mod_id for record in pool.adult}
                & {record.mod_id for record in pool.non_adult}
            ),
        )

        selection = select_prefetch(pool, 2, 5)
        check(
            "prefetch selection split",
            [record.mod_id for record in selection.good] == [3, 2]
            and [record.mod_id for record in selection.adult] == [9, 10],
        )
        check(
            "short pool counts",
            selection.good_short == 0 and selection.adult_short == 3,
            f"good={selection.good_short} adult={selection.adult_short}",
        )
        selected6 = select_prefetch(pool, 6, 0)
        check(
            "selection dedup includes missing-media mod once",
            [record.mod_id for record in selected6.good] == [3, 2, 1, 12, 13, 4],
            str([record.mod_id for record in selected6.good]),
        )

        wider = build_pool(dataset, 2500, fixed_now)
        check(
            "max-age override includes older mod",
            11 in {record.mod_id for record in wider.fresh},
        )

        media1 = resolve_media_urls(dataset.by_mod_id[1])
        check(
            "mediaUrls/thumbnailUrl resolution dedup",
            media1
            == [
                ("primary", "https://cdn.test/1.png?token=topsecret"),
                ("extra-1", "https://cdn.test/1b.png"),
            ],
            str(media1),
        )
        media3 = resolve_media_urls(dataset.by_mod_id[3])
        check(
            "thumbnail duplicate collapses to primary",
            media3 == [("primary", "https://cdn.test/3.png")],
            str(media3),
        )
        check("absent media resolves empty", resolve_media_urls(dataset.by_mod_id[12]) == [])
        thumb_only = _record_from_raw(
            {"modId": 88, "thumbnailUrl": "https://cdn.test/88.png"}, 88
        )
        check(
            "thumbnail-only fallback is primary",
            resolve_media_urls(thumb_only) == [("primary", "https://cdn.test/88.png")],
        )
        raw_media = _record_from_raw({
            "modId": 89,
            "pictureUrl": "https://cdn.test/89-pic.jpg",
            "thumbnailUrl": "https://cdn.test/89-thumb.jpg",
            "thumbnailLargeUrl": "https://cdn.test/89-large.jpg",
            "thumbnailBlurredUrl": "https://cdn.test/89-blur.jpg",
            "thumbnailLargeBlurredUrl": "https://cdn.test/89-large-blur.jpg",
        }, 89)
        check(
            "raw picture/thumbnail fields ordered dedup",
            raw_media.media_urls == [
                "https://cdn.test/89-large.jpg",
                "https://cdn.test/89-pic.jpg",
                "https://cdn.test/89-thumb.jpg",
            ]
            and raw_media.thumbnail_url == "https://cdn.test/89-thumb.jpg"
            and "https://cdn.test/89-blur.jpg" not in raw_media.media_urls
            and "https://cdn.test/89-large-blur.jpg" not in raw_media.media_urls,
            str(raw_media.media_urls),
        )
        raw_mixed = _record_from_raw({
            "modId": 90,
            "mediaUrls": ["https://cdn.test/90-existing.png"],
            "thumbnailLargeUrl": "https://cdn.test/90-large.jpg",
            "pictureUrl": "https://cdn.test/90-pic.jpg",
            "thumbnailUrl": "https://cdn.test/90-thumb.jpg",
        }, 90)
        check(
            "mediaUrls keeps priority then appends ordered fields",
            raw_mixed.media_urls == [
                "https://cdn.test/90-existing.png",
                "https://cdn.test/90-large.jpg",
                "https://cdn.test/90-pic.jpg",
                "https://cdn.test/90-thumb.jpg",
            ],
            str(raw_mixed.media_urls),
        )
        check(
            "raw fields resolve ordered media kinds",
            resolve_media_urls(raw_media) == [
                ("primary", "https://cdn.test/89-large.jpg"),
                ("extra-1", "https://cdn.test/89-pic.jpg"),
                ("extra-2", "https://cdn.test/89-thumb.jpg"),
            ],
            str(resolve_media_urls(raw_media)),
        )
        primary_plan, _ = build_media_plan([dataset.by_mod_id[1]], primary_only=True)
        all_plan, _ = build_media_plan([dataset.by_mod_id[1]])
        check(
            "prefetch plan enqueues primary only",
            [(item.mod_id, item.kind) for item in primary_plan] == [(1, "primary")],
            str([(item.mod_id, item.kind) for item in primary_plan]),
        )
        check(
            "lazy/all plan enqueues extras",
            [(item.mod_id, item.kind) for item in all_plan]
            == [(1, "primary"), (1, "extra-1")],
            str([(item.mod_id, item.kind) for item in all_plan]),
        )
        check("png dimensions", image_dimensions(_selftest_png(12, 7)) == (12, 7))
        check(
            "gif dimensions",
            image_dimensions(b"GIF89a" + struct.pack("<HH", 9, 5)) == (9, 5),
        )

        run_dir = base / "run"
        images_dir = run_dir / "images"
        manifest_path = images_dir / MANIFEST_NAME
        log_path = run_dir / "requests.log"
        seed_manifest = Manifest.load(manifest_path, images_dir)
        seed_manifest.upsert(
            manifest_entry(
                1,
                "primary",
                "https://cdn.test/1.png?token=topsecret",
                "1/primary.png",
                "ok",
                "2026-12-01T00:00:00Z",
                4,
                3,
            )
        )
        seed_manifest.save()
        (images_dir / "1").mkdir(parents=True, exist_ok=True)
        (images_dir / "1" / "primary.png").write_bytes(_selftest_png(4, 3))

        calls: list[str] = []
        flaky = {"n": 0}
        call_lock = threading.Lock()

        def fake_fetch(url: str, timeout: float = TIMEOUT_SECONDS):
            with call_lock:
                calls.append(url)
                if "flaky" in url:
                    flaky["n"] += 1
                    flaky_n = flaky["n"]
                else:
                    flaky_n = 0
            if "flaky" in url:
                if flaky_n == 1:
                    return 503, b"", ""
                return 200, _selftest_png(6, 5), "image/png"
            if "gone" in url:
                return 404, b"", ""
            if "dead" in url:
                return 0, b"", ""
            return 200, _selftest_png(4, 3), "image/png"

        summary = execute_items(
            [dataset.by_mod_id[1]],
            images_dir=images_dir,
            manifest_path=manifest_path,
            log_path=log_path,
            fetcher=fake_fetch,
            pace_seconds=0,
            retry_delay=0,
            verbose=False,
        )
        check(
            "resume skips status=ok existing file",
            summary["skipped"] == 1
            and summary["downloaded"] == 1
            and "https://cdn.test/1.png?token=topsecret" not in calls,
            str(summary),
        )
        reloaded = Manifest.load(manifest_path, images_dir)
        entry_extra = reloaded.get(1, "extra-1")
        check(
            "manifest entry ok with dimensions and relative file",
            entry_extra is not None
            and entry_extra["status"] == "ok"
            and entry_extra["file"] == "1/extra-1.png"
            and entry_extra["width"] == 4
            and entry_extra["height"] == 3,
            str(entry_extra),
        )
        manifest_rows, manifest_bad = read_jsonl(manifest_path)
        check(
            "manifest schema keys exact",
            manifest_bad == 0
            and manifest_rows
            and all(set(row.keys()) == set(MANIFEST_KEYS) for row in manifest_rows),
        )
        check(
            "extra file written atomically without tmp leftovers",
            (images_dir / "1" / "extra-1.png").is_file()
            and not [
                path
                for path in images_dir.rglob("*")
                if path.is_file() and (path.name.endswith(".tmp") or ".tmp." in path.name)
            ],
        )
        log_text = log_path.read_text(encoding="utf-8")
        log_rows = [json.loads(line) for line in log_text.splitlines() if line.strip()]
        check(
            "requests log appended and query redacted",
            log_rows
            and log_rows[-1]["url"] == "https://cdn.test/1b.png"
            and "topsecret" not in log_text,
            log_text,
        )

        missing_summary = execute_items(
            [dataset.by_mod_id[12]],
            images_dir=images_dir,
            manifest_path=manifest_path,
            log_path=log_path,
            fetcher=fake_fetch,
            pace_seconds=0,
            retry_delay=0,
            verbose=False,
        )
        reloaded = Manifest.load(manifest_path, images_dir)
        missing_entry = reloaded.get(12, "primary")
        check(
            "absent media skipped and counted missing in manifest",
            missing_summary["missing"] == 1
            and missing_entry is not None
            and missing_entry["status"] == "missing"
            and missing_entry["url"] == "",
            str(missing_entry),
        )

        # retry on 5xx then success
        retry_outcome, retry_entry = download_item(
            MediaItem(50, "primary", "https://cdn.test/flaky.png"),
            run_dir / "retry-images",
            run_dir / "retry.log",
            fetcher=fake_fetch,
            pacer=Pacer(0),
            timeout=1,
            retries=2,
            retry_delay=0,
        )
        check(
            "5xx retried then succeeds",
            retry_outcome == "downloaded"
            and flaky["n"] == 2
            and retry_entry["width"] == 6
            and retry_entry["height"] == 5,
            str(retry_entry),
        )
        # 404 skipped without retry
        calls_before = len([call for call in calls if "gone" in call])
        gone_outcome, gone_entry = download_item(
            MediaItem(51, "primary", "https://cdn.test/gone.png"),
            run_dir / "retry-images",
            run_dir / "retry.log",
            fetcher=fake_fetch,
            pacer=Pacer(0),
            timeout=1,
            retries=2,
            retry_delay=0,
        )
        gone_calls = len([call for call in calls if "gone" in call]) - calls_before
        check(
            "4xx skipped without retry",
            gone_outcome == "failed"
            and gone_entry["status"] == "failed"
            and gone_calls == 1,
            f"calls={gone_calls}",
        )
        # network failures exhausted after limited retries
        dead_before = len([call for call in calls if "dead" in call])
        dead_outcome, _dead_entry = download_item(
            MediaItem(52, "primary", "https://cdn.test/dead.png"),
            run_dir / "retry-images",
            run_dir / "retry.log",
            fetcher=fake_fetch,
            pacer=Pacer(0),
            timeout=1,
            retries=2,
            retry_delay=0,
        )
        dead_calls = len([call for call in calls if "dead" in call]) - dead_before
        check(
            "network errors retried then fail",
            dead_outcome == "failed" and dead_calls == 3,
            f"calls={dead_calls}",
        )

        dry_dir = base / "dry"
        dry_summary = execute_items(
            [dataset.by_mod_id[1]],
            images_dir=dry_dir / "images",
            manifest_path=dry_dir / "images" / MANIFEST_NAME,
            log_path=dry_dir / "requests.log",
            dry_run=True,
            fetcher=fake_fetch,
            pace_seconds=0,
            retry_delay=0,
            verbose=False,
        )
        check(
            "dry-run plans without writes",
            dry_summary["pending"] == 2
            and dry_summary["downloaded"] == 0
            and not (dry_dir / "images").exists()
            and not (dry_dir / "requests.log").exists(),
            str(dry_summary),
        )
        prefetch_dry = execute_items(
            [dataset.by_mod_id[1]],
            images_dir=dry_dir / "prefetch-images",
            manifest_path=dry_dir / "prefetch-images" / MANIFEST_NAME,
            log_path=dry_dir / "prefetch-requests.log",
            dry_run=True,
            primary_only=True,
            fetcher=fake_fetch,
            pace_seconds=0,
            retry_delay=0,
            verbose=False,
        )
        check(
            "prefetch dry-run plans primary only",
            prefetch_dry["items"] == 1
            and prefetch_dry["pending"] == 1
            and prefetch_dry["missing"] == 0
            and not (dry_dir / "prefetch-images").exists(),
            str(prefetch_dry),
        )

        lazy_cache = base / "lazy"
        lazy_images = lazy_cache / "images"
        lazy_manifest = lazy_images / MANIFEST_NAME
        lazy_log = lazy_cache / "requests.log"
        records, not_found = lazy_records(dataset, [6, 6, 999, 11])
        check(
            "lazy selection bypasses pool and dedups ids",
            [record.mod_id for record in records] == [6, 11] and not_found == [999],
        )
        lazy_first = execute_items(
            records,
            images_dir=lazy_images,
            manifest_path=lazy_manifest,
            log_path=lazy_log,
            fetcher=fake_fetch,
            pace_seconds=0,
            retry_delay=0,
            verbose=False,
        )
        lazy_second = execute_items(
            records,
            images_dir=lazy_images,
            manifest_path=lazy_manifest,
            log_path=lazy_log,
            fetcher=fake_fetch,
            pace_seconds=0,
            retry_delay=0,
            verbose=False,
        )
        check(
            "lazy fetch then resume skip",
            lazy_first["downloaded"] == 2
            and lazy_second["downloaded"] == 0
            and lazy_second["skipped"] == 2,
            f"first={lazy_first} second={lazy_second}",
        )

        prefetch_cache = base / "prefetch"
        prefetch_images = prefetch_cache / "images"
        prefetch_manifest_path = prefetch_images / MANIFEST_NAME
        prefetch_log = prefetch_cache / "requests.log"
        prefetch_records = [dataset.by_mod_id[1]]
        prefetch_first = execute_items(
            prefetch_records,
            images_dir=prefetch_images,
            manifest_path=prefetch_manifest_path,
            log_path=prefetch_log,
            primary_only=True,
            fetcher=fake_fetch,
            pace_seconds=0,
            retry_delay=0,
            verbose=False,
        )
        prefetch_loaded = Manifest.load(prefetch_manifest_path, prefetch_images)
        check(
            "prefetch downloads primary only, no extra entries",
            prefetch_first["items"] == 1
            and prefetch_first["downloaded"] == 1
            and prefetch_loaded.get(1, "primary") is not None
            and prefetch_loaded.get(1, "primary")["status"] == "ok"
            and prefetch_loaded.get(1, "extra-1") is None
            and not (prefetch_images / "1" / "extra-1.png").exists(),
            f"{prefetch_first} entries={prefetch_loaded.sorted_entries()}",
        )
        prefetch_status = selection_status(
            prefetch_records, prefetch_loaded, prefetch_images, primary_only=True
        )
        lazy_status = selection_status(
            prefetch_records, prefetch_loaded, prefetch_images, primary_only=False
        )
        check(
            "stats status primary-only vs full plan",
            prefetch_status == {"downloaded": 1, "missing": 0, "failed": 0, "pending": 0}
            and lazy_status == {"downloaded": 1, "missing": 0, "failed": 0, "pending": 1},
            f"primary={prefetch_status} lazy={lazy_status}",
        )
        lazy_after_prefetch = execute_items(
            prefetch_records,
            images_dir=prefetch_images,
            manifest_path=prefetch_manifest_path,
            log_path=prefetch_log,
            primary_only=False,
            fetcher=fake_fetch,
            pace_seconds=0,
            retry_delay=0,
            verbose=False,
        )
        reloaded_prefetch = Manifest.load(prefetch_manifest_path, prefetch_images)
        check(
            "lazy fills missing extras after prefetch",
            lazy_after_prefetch["downloaded"] == 1
            and lazy_after_prefetch["skipped"] == 1
            and reloaded_prefetch.get(1, "extra-1") is not None
            and reloaded_prefetch.get(1, "extra-1")["status"] == "ok"
            and (prefetch_images / "1" / "extra-1.png").is_file(),
            str(lazy_after_prefetch),
        )

        check(
            "reset manifest removes manifest only",
            reset_manifest(manifest_path) is True
            and not manifest_path.exists()
            and (images_dir / "1" / "primary.png").is_file()
            and reset_manifest(manifest_path) is False,
        )

        fallback = base / "fallback"
        fallback.mkdir()
        catalog_row = {
            "modId": 77,
            "name": "Catalog Mod",
            "adultContent": False,
            "endorsements": 5,
            "downloads": 6,
            "updatedAt": days_ago(1),
            "createdAt": days_ago(2),
            "category": "X",
            "tags": [{"name": "T"}],
            "mediaUrls": ["https://cdn.test/77.png"],
        }
        (fallback / "catalog.jsonl").write_text(
            json.dumps(catalog_row) + "\n", encoding="utf-8"
        )
        (fallback / "classifications.jsonl").write_text(
            json.dumps({"modId": 77, "classification": {"tier": "DropIn"}}) + "\n",
            encoding="utf-8",
        )
        fallback_dataset = load_dataset(fallback)
        check(
            "catalog fallback with nested classification tier",
            fallback_dataset.source_path is not None
            and fallback_dataset.source_path.name == "catalog.jsonl"
            and len(fallback_dataset.records) == 1
            and fallback_dataset.by_mod_id[77].tier == "DropIn",
        )

    return len(checks)


def cmd_self_test() -> None:
    try:
        count = run_self_test()
    except AssertionError as exc:
        print(f"self-test: FAIL: {exc}", file=sys.stderr, flush=True)
        sys.exit(1)
    print(f"self-test: OK ({count} checks)", flush=True)


# ---------------------------------------------------------------------------
# CLI


def main() -> None:
    parser = argparse.ArgumentParser(
        description="NEXUS image prefetch/lazy cache (stdlib-only; no API key)",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--prefetch-good",
        type=int,
        default=DEFAULT_PREFETCH_GOOD,
        metavar="N",
        help=(
            "max non-adult mods to prefetch from the likely-work fresh pool "
            f"(default {DEFAULT_PREFETCH_GOOD})"
        ),
    )
    parser.add_argument(
        "--prefetch-good-adult",
        type=int,
        default=DEFAULT_PREFETCH_GOOD_ADULT,
        metavar="M",
        help=(
            "max adult mods to prefetch from the likely-work fresh pool "
            f"(default {DEFAULT_PREFETCH_GOOD_ADULT})"
        ),
    )
    parser.add_argument(
        "--max-age-days",
        type=int,
        default=DEFAULT_MAX_AGE_DAYS,
        metavar="D",
        help=f"freshness window in days (default {DEFAULT_MAX_AGE_DAYS})",
    )
    parser.add_argument(
        "--lazy",
        type=int,
        action="append",
        default=[],
        metavar="MODID",
        help="fetch images for MODID now (repeatable; bypasses pool/freshness filters)",
    )
    parser.add_argument(
        "--stats",
        action="store_true",
        help="print candidate pool, selection, status and cache bytes (no network)",
    )
    parser.add_argument(
        "--reset-manifest",
        action="store_true",
        help="delete cache/nexus/images/manifest.jsonl (keeps cached images)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="print plan without network requests or file/manifest writes",
    )
    parser.add_argument(
        "--self-test",
        action="store_true",
        help="run offline temp-directory tests (no network)",
    )
    args = parser.parse_args()

    if args.prefetch_good < 0 or args.prefetch_good_adult < 0:
        parser.error("--prefetch-good and --prefetch-good-adult must be >= 0")
    if args.max_age_days < 0:
        parser.error("--max-age-days must be >= 0")

    if args.self_test:
        cmd_self_test()
    elif args.reset_manifest:
        cmd_reset_manifest()
    elif args.stats:
        cmd_stats(args)
    elif args.lazy:
        cmd_lazy(args)
    else:
        cmd_prefetch(args)


if __name__ == "__main__":
    main()
