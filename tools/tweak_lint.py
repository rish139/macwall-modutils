#!/usr/bin/env python3
"""Static TweakXL validator for staged Cyberpunk 2077 YAML tweaks.

Checks, without running the game:
  * $base / $type references against game TweakDB and staged YAML definitions
  * record property names against the RTTI record classes
  * prereqRecord and <TDBID:hash:len> targets against game records/flats
  * deferred provider hints by reading all mod zips in a directory read-only

Anything that cannot be grounded is reported as UNKNOWN with a reason, never PASS.

Usage:
  python3 tools/tweak_lint.py
  python3 tools/tweak_lint.py --game "/Users/Shared/Epic Games/Cyberpunk2077"
  python3 tools/tweak_lint.py --tweaks /path/to/r6/tweaks --zips /path/to/zips
  python3 tools/tweak_lint.py --json out/modset/tweak-lint.json \
      --report out/modset/tweak-lint.report.md

Exit code is 0 when no FAIL issues were found, 1 otherwise.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import struct
import sys
import zipfile
from collections import Counter, defaultdict
from pathlib import Path

try:
    import yaml
except ImportError:
    sys.stderr.write("PyYAML is required: python3 -m pip install pyyaml\n")
    raise SystemExit(2)

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_GAME = Path(os.environ.get("GAME") or os.environ.get("CP2077_GAME")
                    or "/Users/Shared/Epic Games/Cyberpunk2077")


def _default_zips() -> Path:
    env = os.environ.get("ZIPS_DIR")
    if env:
        return Path(env).expanduser()
    return Path.home() / "Downloads"


DEFAULT_ZIPS = _default_zips()
DEFAULT_OUT = ROOT / "out" / "modset"

TDBID_RE = re.compile(r"<TDBID:([0-9a-fA-F]+):(\d+)>")
TDBID_RE_B = re.compile(r"<TDBID:(?:0x)?([0-9a-fA-F]+):(\d+)>")

FLAT_TYPES = {
    0xF7BDD5A7C820889D: "bool",
    0xB9A127F5B4A621BF: "int32",
    0xB64F4A0ACCC8A8C5: "float",
    0x58B4B3ECD4EB6238: "string",
    0xA5E23DE2A2657AF9: "cname",
    0xAF78D916D59A1E5E: "resref",
    0xC5527AD607D034ED: "lockey",
    0x4072151FF3DCF7BC: "tweakdbid",
    0x679F6B8BB9083FF0: "vector2",
    0x679F6C8BB90841A3: "vector3",
    0xF1C0252CFFE275CD: "quaternion",
    0x527459E8B7D4F756: "euler_angles",
    0x272D3F5DBEDEC48C: "array_bool",
    0xA1ED713E69FB24D8: "array_int32",
    0xBA0EF953A5018666: "array_float",
    0x91E86AB153877615: "array_string",
    0x24D1E72A8BBE64D6: "array_cname",
    0xBF98C02523E2073D: "array_resref",
    0x2E57DE748521342F: "array_tweakdbid",
    0xDC6F7517BD4358D3: "array_vector2",
    0xDC6F7417BD435720: "array_vector3",
}

FIXED_VALUE_SIZE = {
    "bool": 1,
    "int32": 4,
    "float": 4,
    "resref": 8,
    "lockey": 8,
    "tweakdbid": 8,
    "vector2": 8,
    "vector3": 12,
    "quaternion": 16,
    "euler_angles": 12,
}

ARRAY_ELEMENT = {
    "array_bool": "bool",
    "array_int32": "int32",
    "array_float": "float",
    "array_string": "string",
    "array_cname": "cname",
    "array_resref": "resref",
    "array_tweakdbid": "tweakdbid",
    "array_vector2": "vector2",
    "array_vector3": "vector3",
}


class ParseError(Exception):
    pass


def crc32_name(name: str) -> tuple[int, int]:
    import zlib

    return zlib.crc32(name.encode("utf-8")) & 0xFFFFFFFF, len(name.encode("utf-8"))


def murmur3_32(data: bytes, seed: int = 0x5EEDBA5E) -> int:
    data = bytearray(data)
    length = len(data)
    nblocks = length // 4
    h1 = seed & 0xFFFFFFFF
    c1 = 0xCC9E2D51
    c2 = 0x1B873593
    for i in range(nblocks):
        k1 = struct.unpack_from("<I", data, i * 4)[0]
        k1 = (k1 * c1) & 0xFFFFFFFF
        k1 = ((k1 << 15) | (k1 >> 17)) & 0xFFFFFFFF
        k1 = (k1 * c2) & 0xFFFFFFFF
        h1 ^= k1
        h1 = ((h1 << 13) | (h1 >> 19)) & 0xFFFFFFFF
        h1 = (h1 * 5 + 0xE6546B64) & 0xFFFFFFFF
    tail = data[nblocks * 4:]
    k1 = 0
    if len(tail) >= 3:
        k1 ^= tail[2] << 16
    if len(tail) >= 2:
        k1 ^= tail[1] << 8
    if len(tail) >= 1:
        k1 ^= tail[0]
        k1 = (k1 * c1) & 0xFFFFFFFF
        k1 = ((k1 << 15) | (k1 >> 17)) & 0xFFFFFFFF
        k1 = (k1 * c2) & 0xFFFFFFFF
        h1 ^= k1
    h1 ^= length
    h1 ^= h1 >> 16
    h1 = (h1 * 0x85EBCA6B) & 0xFFFFFFFF
    h1 ^= h1 >> 13
    h1 = (h1 * 0xC2B2AE35) & 0xFFFFFFFF
    h1 ^= h1 >> 16
    return h1


def schema_name(class_name: str) -> str:
    name = class_name
    if name.startswith("gamedata"):
        name = name[len("gamedata"):]
    if name.endswith("_Record"):
        name = name[:-len("_Record")]
    return name


EXTRA_FLATS_REL = Path("red4ext") / "plugins" / "TweakXL" / "Data" / "ExtraFlats.yaml"


def load_extra_flats(game: Path) -> dict:
    """Read the installed TweakXL ExtraFlats declarations.

    The plugin merges these properties into its TweakDB record mapping, so a
    field declared here is valid on the matching record class even when the
    macOS RTTI dump does not list it. Only the installed file is authoritative;
    copies under out/ and upstream/ are fallbacks for when it is absent.
    """
    candidates = [
        game / EXTRA_FLATS_REL,
        ROOT / "out" / "ExtraFlats.yaml",
        ROOT / "upstream" / "tweakxl-fentz26" / "data" / "ExtraFlats.yaml",
    ]
    result = {"flats": {}, "source": "", "schema_count": 0, "prop_count": 0, "error": ""}
    for path in candidates:
        if not path.is_file():
            continue
        try:
            doc = yaml.safe_load(path.read_text(encoding="utf-8", errors="replace"))
        except Exception as exc:
            result["error"] = "%s: %s" % (path, exc)
            continue
        flats: dict[str, dict[str, str]] = {}
        if isinstance(doc, dict):
            for schema, props in doc.items():
                if not isinstance(schema, str) or not isinstance(props, dict):
                    continue
                declared: dict[str, str] = {}
                for prop, info in props.items():
                    if not isinstance(prop, str) or not isinstance(info, dict):
                        continue
                    flat_type = info.get("flatType")
                    if isinstance(flat_type, str) and flat_type:
                        declared[prop] = flat_type
                if declared:
                    flats[schema] = declared
        result["flats"] = flats
        result["source"] = str(path)
        result["schema_count"] = len(flats)
        result["prop_count"] = sum(len(p) for p in flats.values())
        result["error"] = ""
        return result
    return result


def read_vlq_uint32(data: bytes, off: int) -> tuple[int, int]:
    value = 0
    shift = 0
    while True:
        if off >= len(data):
            raise ParseError("vlq uint32 out of bounds")
        b = data[off]
        off += 1
        value |= (b & 0x7F) << shift
        shift += 7
        if not (b & 0x80):
            return value, off


def read_vlq_int32(data: bytes, off: int) -> tuple[int, int, bool]:
    b = data[off]
    off += 1
    negative = bool(b & 0x80)
    has_next = bool(b & 0x40)
    value = b & 0x3F
    if has_next:
        extra, off = read_vlq_uint32(data, off)
        value += extra << 6
    return (-value if negative else value), off, negative


def skip_vlq_string(data: bytes, off: int) -> int:
    length, off, _negative = read_vlq_int32(data, off)
    off += abs(length)
    if off > len(data):
        raise ParseError("vlq string out of bounds")
    return off


def skip_flat_value(data: bytes, off: int, type_hash: int) -> int:
    name = FLAT_TYPES.get(type_hash)
    if name is None:
        raise ParseError("unknown flat type hash 0x%x" % type_hash)
    if name in ("string", "cname"):
        return skip_vlq_string(data, off)
    if name in FIXED_VALUE_SIZE:
        return off + FIXED_VALUE_SIZE[name]
    if name in ARRAY_ELEMENT:
        count, off, _negative = read_vlq_int32(data, off)
        if count < 0:
            raise ParseError("negative array count")
        elem = ARRAY_ELEMENT[name]
        for _ in range(count):
            if elem in ("string", "cname"):
                off = skip_vlq_string(data, off)
            else:
                off += FIXED_VALUE_SIZE[elem]
        return off
    raise ParseError("unhandled flat type %s" % name)


class TweakDB:
    def __init__(self) -> None:
        self.records: dict[tuple[int, int], int] = {}
        self.flats: set[tuple[int, int]] = set()
        self.sources: list[str] = []
        self.errors: list[str] = []
        self.flats_complete = True

    @classmethod
    def load(cls, paths: list[Path]) -> "TweakDB":
        db = cls()
        for path in paths:
            if not path.is_file():
                continue
            try:
                db._load_one(path)
                db.sources.append(str(path))
            except Exception as exc:
                db.errors.append("%s: %s" % (path, exc))
        return db

    def _load_one(self, path: Path) -> None:
        data = path.read_bytes()
        if len(data) < 0x20:
            raise ParseError("file too short")
        header = struct.unpack_from("<8I", data, 0)
        magic, _blob, _parser, _checksum, ofs_flats, ofs_records, _ofs_queries, _ofs_tags = header
        if magic != 0x0BB1DB47:
            raise ParseError("bad magic 0x%x" % magic)
        if not (0x20 <= ofs_flats < ofs_records <= len(data)):
            raise ParseError("bad section offsets")
        count = struct.unpack_from("<I", data, ofs_records)[0]
        end = ofs_records + 4 + count * 12
        if end > len(data):
            raise ParseError("record table out of bounds")
        for i in range(count):
            off = ofs_records + 4 + i * 12
            tid = struct.unpack_from("<Q", data, off)[0]
            schema = struct.unpack_from("<I", data, off + 8)[0]
            self.records[(tid & 0xFFFFFFFF, (tid >> 32) & 0xFF)] = schema
        self._load_flats(data, ofs_flats, ofs_records)

    def _load_flats(self, data: bytes, ofs_flats: int, ofs_records: int) -> None:
        off = ofs_flats
        type_count = struct.unpack_from("<I", data, off)[0]
        off += 4
        types = []
        for _ in range(type_count):
            type_hash, value_count, key_count, value_offset = struct.unpack_from("<QIII", data, off)
            off += 20
            types.append((type_hash, value_count, key_count, value_offset))
        try:
            for type_hash, value_count, key_count, value_offset in types:
                if type_hash not in FLAT_TYPES:
                    if value_count == 0 and key_count == 0:
                        continue
                    raise ParseError("unknown flat type hash 0x%x" % type_hash)
                pos = value_offset
                actual_values = struct.unpack_from("<I", data, pos)[0]
                pos += 4
                for _ in range(actual_values):
                    pos = skip_flat_value(data, pos, type_hash)
                actual_keys = struct.unpack_from("<I", data, pos)[0]
                pos += 4
                for _ in range(actual_keys):
                    tid = struct.unpack_from("<Q", data, pos)[0]
                    pos += 12
                    self.flats.add((tid & 0xFFFFFFFF, (tid >> 32) & 0xFF))
        except Exception:
            self.flats_complete = False
            raise

    def has(self, name: str) -> str | None:
        key = crc32_name(name)
        if key in self.records:
            return "record"
        if key in self.flats:
            return "flat"
        return None

    def record_schema(self, name: str) -> int | None:
        return self.records.get(crc32_name(name))

    def has_flat_name(self, name: str) -> bool:
        return crc32_name(name) in self.flats


class RTTI:
    def __init__(self, path: Path, extra_flats: dict[str, dict[str, str]] | None = None) -> None:
        self.classes = json.loads(path.read_text()).get("classes", {})
        self.extra_flats = extra_flats or {}
        self.schema_to_class: dict[int, str] = {}
        self.normalized_to_class: dict[str, str] = {}
        self._prop_cache: dict[str, tuple[set[str], set[str], list[str]]] = {}
        for class_name, info in self.classes.items():
            normalized = schema_name(class_name)
            if not normalized:
                continue
            is_record = class_name.startswith("gamedata") and class_name.endswith("_Record")
            current = self.normalized_to_class.get(normalized)
            if current is None or (is_record and not current.startswith("gamedata")):
                self.normalized_to_class[normalized] = class_name
            hashed = murmur3_32(normalized.encode("utf-8"))
            old = self.schema_to_class.get(hashed)
            if old is None or (is_record and not (old.startswith("gamedata") and old.endswith("_Record"))):
                self.schema_to_class[hashed] = class_name

    def class_for_schema(self, schema: int) -> str | None:
        return self.schema_to_class.get(schema)

    def class_for_type(self, name: str) -> str | None:
        preferred = self.normalized_to_class.get(name)
        if preferred:
            return preferred
        if name in self.classes:
            return name
        return None

    def props(self, class_name: str) -> tuple[set[str], set[str], list[str]]:
        if class_name in self._prop_cache:
            return self._prop_cache[class_name]
        allowed: set[str] = set()
        explicit: set[str] = set()
        taken: list[str] = []
        seen: set[str] = set()
        current = class_name
        while current and current in self.classes and current not in seen:
            seen.add(current)
            info = self.classes[current]
            taken.append(current)
            for prop in info.get("props", []) or []:
                if isinstance(prop, dict) and prop.get("name"):
                    allowed.add(prop["name"])
                    explicit.add(prop["name"])
            # TweakXL ExtraFlats: properties the installed plugin adds to the
            # record's property table. They extend `allowed` only; `explicit`
            # stays RTTI-only, and nothing outside the declared names is accepted.
            for prop in self.extra_flats.get(schema_name(current), {}):
                allowed.add(prop)
            for func in info.get("funcs", []) or []:
                func_name = func.split(";", 1)[0] if isinstance(func, str) else ""
                if not func_name:
                    continue
                if func_name.startswith("Get") and (
                    func_name.endswith("Count")
                    or func_name.endswith("Item")
                    or func_name.endswith("Handle")
                    or func_name.endswith("Contains")
                ):
                    continue
                if func_name in ("GetID", "GetRecordID"):
                    continue
                allowed.add(func_name)
                allowed.add(func_name[:1].lower() + func_name[1:])
            current = info.get("parent")
        result = (allowed, explicit, taken)
        self._prop_cache[class_name] = result
        return result


class TweakLoader(yaml.SafeLoader):
    pass


def _unknown_tag(loader, tag_suffix, node):
    if isinstance(node, yaml.MappingNode):
        return loader.construct_mapping(node, deep=True)
    if isinstance(node, yaml.SequenceNode):
        return loader.construct_sequence(node, deep=True)
    return loader.construct_scalar(node)


TweakLoader.add_multi_constructor("!", _unknown_tag)


def load_yaml_text(text: str):
    return yaml.load(text, Loader=TweakLoader)


def top_definitions(doc) -> dict[str, object]:
    result = {}
    if not isinstance(doc, dict):
        return result
    for key, value in doc.items():
        if isinstance(key, str) and not key.startswith("$"):
            result[key] = value
    return result


def line_of(text: str, needle: str) -> int | None:
    if not needle:
        return None
    for idx, line in enumerate(text.splitlines(), 1):
        if needle in line:
            return idx
    return None


class StagedFile:
    def __init__(self, path: Path, root: Path, text: str, doc) -> None:
        self.path = path
        self.text = text
        self.doc = doc
        try:
            rel = path.relative_to(root)
        except ValueError:
            rel = path
        self.rel = rel
        self.group = rel.parts[0] if len(rel.parts) > 1 else "(root)"
        self.defs = top_definitions(doc)

    def refs(self) -> list[dict]:
        out: list[dict] = []
        text_lines = self.text.splitlines()
        name_lines: Counter = Counter()

        def ref_line(name: str) -> int | None:
            seen = name_lines[name]
            name_lines[name] = seen + 1
            hits = [idx for idx, line in enumerate(text_lines, 1) if name in line]
            if not hits:
                return None
            return hits[seen] if seen < len(hits) else hits[-1]

        def add(kind: str, name: str, trail: list[str]) -> None:
            out.append({
                "kind": kind,
                "name": name,
                "line": ref_line(name),
                "path": ".".join(trail),
            })

        def walk(node, trail):
            if isinstance(node, dict):
                for key, value in node.items():
                    if key == "$base" and isinstance(value, str):
                        add("base", value, trail + [str(key)])
                    elif key == "$type" and isinstance(value, str):
                        add("type", value, trail + [str(key)])
                    elif key == "prereqRecord":
                        if isinstance(value, str):
                            add("prereqRecord", value, trail + [str(key)])
                        elif isinstance(value, list):
                            for idx, item in enumerate(value):
                                if isinstance(item, str):
                                    add("prereqRecord", item, trail + [str(key), "[%d]" % idx])
                    elif key == "nestedPrereqs" and isinstance(value, list):
                        for idx, item in enumerate(value):
                            if isinstance(item, str):
                                add("prereqRecord", item, trail + [str(key), "[%d]" % idx])
                    walk(value, trail + [str(key)])
            elif isinstance(node, list):
                for idx, item in enumerate(node):
                    walk(item, trail + ["[%d]" % idx])
            elif isinstance(node, str):
                for match in TDBID_RE_B.finditer(node):
                    out.append({
                        "kind": "tdbid",
                        "hash": int(match.group(1), 16),
                        "length": int(match.group(2)),
                        "literal": match.group(0),
                        "line": line_of(self.text, match.group(0)),
                        "path": ".".join(trail),
                    })

        walk(self.doc, [])
        return out


def collect_staged(tweak_roots: list[Path]) -> list[StagedFile]:
    files: list[StagedFile] = []
    seen: set[Path] = set()
    for root in tweak_roots:
        if not root.exists():
            continue
        for path in sorted(list(root.rglob("*.yaml")) + list(root.rglob("*.yml"))):
            if path in seen:
                continue
            seen.add(path)
            try:
                text = path.read_text(encoding="utf-8", errors="replace")
                doc = load_yaml_text(text)
            except Exception as exc:
                files.append(StagedFile(path, root, "", {"__parse_error__": str(exc)}))
                continue
            files.append(StagedFile(path, root, text, doc))
    return files


class ZipIndex:
    def __init__(self) -> None:
        self.by_definition: dict[str, list[str]] = defaultdict(list)
        self.zip_names: list[str] = []
        self.errors: list[str] = []

    def load(self, directory: Path) -> None:
        if not directory.is_dir():
            return
        for zip_path in sorted(directory.glob("*.zip")):
            self.zip_names.append(zip_path.name)
            try:
                with zipfile.ZipFile(zip_path) as archive:
                    for member in archive.namelist():
                        if not re.search(r"\.(yaml|yml)$", member, re.I):
                            continue
                        try:
                            text = archive.read(member).decode("utf-8", errors="replace")
                            doc = load_yaml_text(text)
                        except Exception as exc:
                            self.errors.append("%s!%s: %s" % (zip_path.name, member, exc))
                            continue
                        for name in top_definitions(doc):
                            if zip_path.name not in self.by_definition[name]:
                                self.by_definition[name].append(zip_path.name)
            except Exception as exc:
                self.errors.append("%s: %s" % (zip_path.name, exc))

    def providers(self, name: str) -> list[str]:
        return self.by_definition.get(name, [])


def issue(status: str, **fields) -> dict:
    return {"status": status, **fields}


def main() -> int:
    parser = argparse.ArgumentParser(description="Static TweakXL validator")
    parser.add_argument("--game", default=str(DEFAULT_GAME))
    parser.add_argument("--tweaks", action="append", default=[])
    parser.add_argument("--zips", default=str(DEFAULT_ZIPS))
    parser.add_argument("--rtti", default="")
    parser.add_argument("--out-dir", default=str(DEFAULT_OUT))
    parser.add_argument("--json", default="")
    parser.add_argument("--report", default="")
    args = parser.parse_args()

    game = Path(args.game)
    out_dir = Path(args.out_dir)
    json_path = Path(args.json) if args.json else out_dir / "tweak-lint.json"
    report_path = Path(args.report) if args.report else out_dir / "tweak-lint.report.md"
    tweak_roots = [Path(p) for p in args.tweaks] or [game / "r6" / "tweaks"]
    zips_dir = Path(args.zips)
    extra_flats = load_extra_flats(game)

    if args.rtti:
        rtti_path = Path(args.rtti)
    elif (game / "red4ext" / "logs" / "rtti_layout_macos.json").is_file():
        rtti_path = game / "red4ext" / "logs" / "rtti_layout_macos.json"
    else:
        rtti_path = ROOT / "out" / "epic_rtti_layout.json"

    hash_names_path = ROOT / "data" / "hash_names.json"
    epic25_path = ROOT / "data" / "epic25_db.json"

    rtti = RTTI(rtti_path, extra_flats=extra_flats["flats"])
    tdb = TweakDB.load([game / "r6" / "cache" / "tweakdb.bin", game / "r6" / "cache" / "tweakdb_ep1.bin"])
    staged = collect_staged(tweak_roots)
    zip_index = ZipIndex()
    zip_index.load(zips_dir)

    staged_defs: dict[str, dict] = {}
    for sf in staged:
        for name, node in sf.defs.items():
            staged_defs.setdefault(name, {"file": sf, "node": node})

    known_names: set[str] = set()
    try:
        hash_names = json.loads(hash_names_path.read_text())
        known_names.update(str(v) for v in hash_names.values())
    except Exception:
        hash_names = {}
    try:
        epic25 = json.loads(epic25_path.read_text())
    except Exception:
        epic25 = {}
    known_names.update(staged_defs)
    for sf in staged:
        for ref in sf.refs():
            if "name" in ref:
                known_names.add(ref["name"])
    for name in zip_index.by_definition:
        known_names.add(name)

    name_by_id: dict[tuple[int, int], str] = {}
    for name in known_names:
        name_by_id.setdefault(crc32_name(name), name)
    rtti_names = set(rtti.classes)
    for name in rtti_names:
        name_by_id.setdefault(crc32_name(name), name)

    def resolve_ref(ref: dict) -> dict:
        kind = ref["kind"]
        if kind == "tdbid":
            key = (ref["hash"], ref["length"])
            decoded = name_by_id.get(key)
            if key in tdb.records:
                return issue("PASS", via="game-record", resolved=decoded)
            if key in tdb.flats:
                return issue("PASS", via="game-flat", resolved=decoded)
            return issue(
                "UNRESOLVED",
                reason="tdbid not in game records/flats",
                decoded=decoded,
                decoded_status="known" if decoded else "UNKNOWN:name_not_in_dictionaries",
                providers=zip_index.providers(decoded) if decoded else [],
            )
        name = ref["name"]
        if kind == "type":
            if rtti.class_for_type(name):
                return issue("PASS", via="rtti-record-type", cls=rtti.class_for_type(name))
            if name in staged_defs:
                return issue("PASS", via="staged-definition", file=str(staged_defs[name]["file"].rel))
            return issue(
                "UNRESOLVED",
                reason="type not in RTTI record classes and not defined by staged YAML",
                providers=zip_index.providers(name),
            )
        game_kind = tdb.has(name) if not name.startswith("$") else None
        if game_kind:
            return issue("PASS", via="game-" + game_kind)
        if name in staged_defs:
            return issue("PASS", via="staged-definition", file=str(staged_defs[name]["file"].rel))
        return issue(
            "UNRESOLVED",
            reason="not a game record/flat and not defined by staged YAML",
            providers=zip_index.providers(name),
        )

    def resolve_def_class(def_name: str, node, stack=()) -> tuple[str | None, str]:
        if def_name in stack:
            return None, "cycle"
        if isinstance(node, dict):
            type_name = node.get("$type")
            if isinstance(type_name, str):
                cls = rtti.class_for_type(type_name)
                if cls:
                    return cls, "$type"
            base = node.get("$base")
            if isinstance(base, str):
                if base in staged_defs:
                    target = staged_defs[base]
                    cls, why = resolve_def_class(base, target["node"], stack + (def_name,))
                    if cls:
                        return cls, "staged:$base:" + why
                schema = tdb.record_schema(base)
                if schema is not None:
                    cls = rtti.class_for_schema(schema)
                    if cls:
                        return cls, "game-record:$base"
        schema = tdb.record_schema(def_name)
        if schema is not None:
            cls = rtti.class_for_schema(schema)
            if cls:
                return cls, "game-record:same-name"
        return None, "no record type"

    def resolve_node_class(node) -> tuple[str | None, str]:
        if not isinstance(node, dict):
            return None, "not a mapping"
        type_name = node.get("$type")
        if isinstance(type_name, str):
            cls = rtti.class_for_type(type_name)
            if cls:
                return cls, "$type"
        base = node.get("$base")
        if isinstance(base, str):
            if base in staged_defs:
                target = staged_defs[base]
                cls, why = resolve_def_class(base, target["node"], ())
                if cls:
                    return cls, "staged:$base:" + why
            schema = tdb.record_schema(base)
            if schema is not None:
                cls = rtti.class_for_schema(schema)
                if cls:
                    return cls, "game-record:$base"
            if tdb.has(base) == "flat":
                return None, "$base is a flat"
        return None, "no $type/$base record"

    property_issues: list[dict] = []
    unknown_checks: list[dict] = []
    ref_issues: list[dict] = []
    runtime_properties: list[dict] = []

    for sf in staged:
        key_line_state: Counter = Counter()

        def key_line(key: str, scope: str | None) -> int | None:
            lines = sf.text.splitlines()
            start = 0
            if scope:
                for idx, line in enumerate(lines):
                    if line.strip().startswith(scope + ":"):
                        start = idx
                        break
            matches = [
                idx for idx in range(start, len(lines))
                if re.match(r"^\s*" + re.escape(key) + r"\s*:", lines[idx])
            ]
            seen = key_line_state[(scope or "", key)]
            key_line_state[(scope or "", key)] = seen + 1
            if not matches:
                return line_of(sf.text, key)
            return matches[seen] + 1 if seen < len(matches) else matches[-1] + 1

        if sf.defs.get("__parse_error__"):
            ref_issues.append(issue(
                "UNKNOWN:yaml_parse_error",
                file=str(sf.rel),
                detail=sf.defs["__parse_error__"],
            ))
            continue
        for ref in sf.refs():
            resolved = resolve_ref(ref)
            if resolved["status"] != "PASS":
                ref_issues.append({
                    "file": str(sf.rel),
                    "group": sf.group,
                    "line": ref.get("line"),
                    "kind": ref["kind"],
                    "name": ref.get("name") or ref.get("literal"),
                    "path": ref.get("path"),
                    **resolved,
                })

        def is_record_class(cls: str) -> bool:
            return cls.startswith("gamedata") and cls.endswith("_Record")

        def dynamic_subtype(node, seen=()):
            if not isinstance(node, dict):
                return False
            for selector in ("prereqClassName", "effectorClassName"):
                if isinstance(node.get(selector), str):
                    return True
            base = node.get("$base")
            if isinstance(base, str) and base in staged_defs and base not in seen:
                return dynamic_subtype(staged_defs[base]["node"], seen + (base,))
            return False

        def check_node(node, trail, def_name=None, root_def=None):
            if root_def is None:
                root_def = def_name
            if isinstance(node, dict):
                cls, how = resolve_node_class(node)
                if def_name and cls is None:
                    cls, how = resolve_def_class(def_name, node)
                if cls and is_record_class(cls):
                    allowed, explicit, chain = rtti.props(cls)
                    keys = [
                        k for k in node
                        if isinstance(k, str)
                        and not k.startswith("$")
                        and not k.startswith("!")
                        and k != "__parse_error__"
                    ]
                    if not allowed:
                        unknown_checks.append({
                            "file": str(sf.rel),
                            "group": sf.group,
                            "class": cls,
                            "path": ".".join(trail) or "(root)",
                            "status": "UNKNOWN:no_rtti_props",
                            "keys": keys,
                            "class_chain": chain,
                        })
                    else:
                        for key in keys:
                            if key in allowed:
                                continue
                            # An !append/$base may add a property declared by the record's
                            # runtime class (e.g. Prereqs.WeaponSlotHitPrereqCondition ->
                            # WeaponSlotHitPrereqCondition). The TweakDB record maps to the
                            # data-record class, which does not declare runtime subclass props.
                            base_name = node.get("$base") if isinstance(node, dict) else None
                            if isinstance(base_name, str):
                                leaf = base_name.rsplit(".", 1)[-1]
                                runtime_cls = rtti.class_for_type(leaf)
                                if runtime_cls:
                                    runtime_allowed = rtti.props(runtime_cls)[0]
                                    if key in runtime_allowed:
                                        runtime_properties.append({
                                            "file": str(sf.rel),
                                            "group": sf.group,
                                            "class": runtime_cls,
                                            "property": key,
                                            "path": ".".join(trail + [key]),
                                            "via": "$base-runtime-class",
                                        })
                                        continue
                            candidates = []
                            for candidate in (root_def, def_name, node.get("$base")):
                                if isinstance(candidate, str) and candidate not in candidates:
                                    candidates.append(candidate)
                            flat_match = any(tdb.has_flat_name(candidate + "." + key) for candidate in candidates)
                            if dynamic_subtype(node):
                                unknown_checks.append({
                                    "file": str(sf.rel),
                                    "group": sf.group,
                                    "class": cls,
                                    "path": ".".join(trail + [key]),
                                    "status": "UNKNOWN:dynamic_subtype",
                                    "keys": [key],
                                    "line": key_line(key, trail[0] if trail else None),
                                    "class_chain": chain,
                                    "reason": "record subtype is selected by prereqClassName/effectorClassName; property set is not resolvable statically",
                                })
                                continue
                            if flat_match:
                                unknown_checks.append({
                                    "file": str(sf.rel),
                                    "group": sf.group,
                                    "class": cls,
                                    "path": ".".join(trail + [key]),
                                    "status": "UNKNOWN:flat_without_rtti_property",
                                    "keys": [key],
                                    "line": key_line(key, trail[0] if trail else None),
                                    "class_chain": chain,
                                    "reason": "a TweakDB flat with this name exists, but the resolved RTTI record class does not declare it",
                                })
                                continue
                            if not tdb.flats_complete:
                                unknown_checks.append({
                                    "file": str(sf.rel),
                                    "group": sf.group,
                                    "class": cls,
                                    "path": ".".join(trail + [key]),
                                    "status": "UNKNOWN:flats_unavailable",
                                    "keys": [key],
                                    "class_chain": chain,
                                })
                                continue
                            property_issues.append({
                                "file": str(sf.rel),
                                "group": sf.group,
                                "class": cls,
                                "property": key,
                                "path": ".".join(trail + [key]),
                                "line": key_line(key, trail[0] if trail else None),
                                "status": "FAIL:unknown_property",
                                "allowed_sample": sorted(allowed)[:20],
                                "class_chain": chain,
                                "why": how,
                            })
                for key, value in node.items():
                    if isinstance(key, str) and key.startswith("$"):
                        continue
                    check_node(value, trail + [str(key)], None, root_def)
            elif isinstance(node, list):
                for idx, item in enumerate(node):
                    check_node(item, trail + ["[%d]" % idx], None, root_def)

        for def_name, node in sf.defs.items():
            if def_name == "__parse_error__":
                continue
            check_node(node, [def_name], def_name, def_name)

    def group_for(name: str) -> str:
        if name in staged_defs:
            return staged_defs[name]["file"].group
        return ""

    extra_refs = [r for r in ref_issues if r.get("group") == "SeijaxIconics"]
    extra_props = [p for p in property_issues if p.get("group") == "SeijaxIconics"]
    extra_unknown = [u for u in unknown_checks if u.get("group") == "SeijaxIconics"]

    counts = Counter()
    for ref in ref_issues:
        counts[ref["status"]] += 1
    for prop in property_issues:
        counts[prop["status"]] += 1
    for unknown in unknown_checks:
        counts[unknown["status"]] += 1

    unresolved_refs = [r for r in ref_issues if r["status"] == "UNRESOLVED"]
    provider_count = sum(1 for r in unresolved_refs if r.get("providers"))
    verdict = "FAIL" if property_issues else ("PARTIAL" if unresolved_refs else "PASS")

    payload = {
        "tool": "tools/tweak_lint.py",
        "game": str(game),
        "tweak_roots": [str(p) for p in tweak_roots],
        "staged_files": [str(sf.path) for sf in staged],
        "staged_file_count": len(staged),
        "staged_definition_count": len(staged_defs),
        "tdb_sources": tdb.sources,
        "tdb_errors": tdb.errors,
        "tdb_records": len(tdb.records),
        "tdb_flats": len(tdb.flats),
        "tdb_flats_complete": tdb.flats_complete,
        "rtti_path": str(rtti_path),
        "rtti_class_count": len(rtti.classes),
        "rtti_schema_map_count": len(rtti.schema_to_class),
        "extra_flats_source": extra_flats["source"],
        "extra_flats_schema_count": extra_flats["schema_count"],
        "extra_flats_prop_count": extra_flats["prop_count"],
        "extra_flats_error": extra_flats["error"],
        "zips_dir": str(zips_dir),
        "zips": zip_index.zip_names,
        "zip_errors": zip_index.errors,
        "hash_names_count": len(hash_names),
        "epic25_addresses": len(epic25.get("Addresses", [])) if isinstance(epic25, dict) else 0,
        "dictionary_name_count": len(name_by_id),
        "refs": ref_issues,
        "property_issues": property_issues,
        "unknown_checks": unknown_checks,
        "runtime_properties": runtime_properties,
        "runtime_property_count": len(runtime_properties),
        "summary": dict(counts),
        "unresolved_count": len(unresolved_refs),
        "unresolved_with_provider": provider_count,
        "extra_iconics": {
            "refs": extra_refs,
            "property_issues": extra_props,
            "unknown_checks": extra_unknown,
            "verdict": "FAIL" if extra_props else ("PARTIAL" if extra_refs else "PASS"),
        },
        "verdict": verdict,
    }

    out_dir.mkdir(parents=True, exist_ok=True)
    json_path.parent.mkdir(parents=True, exist_ok=True)
    json_path.write_text(json.dumps(payload, indent=2) + "\n")

    def fmt_ref(r):
        deps = ", ".join(r.get("providers") or []) or "none"
        return "| `%s` | %s | %s | %s | %s |" % (
            r.get("name"),
            r.get("kind"),
            r.get("file"),
            r.get("line") if r.get("line") is not None else "",
            deps,
        )

    lines: list[str] = []
    lines.append("# TweakXL static lint report")
    lines.append("")
    lines.append("**Verdict: %s** — %d staged file(s), %d unresolved reference(s), %d property FAIL(s), %d UNKNOWN check(s)." % (
        verdict, len(staged), len(unresolved_refs), len(property_issues), len(unknown_checks)))
    lines.append("")
    lines.append("**Run summary:** files checked %d; unresolved %d (%d with a deferred provider, %d without); UNKNOWN %d (%s)." % (
        len(staged), len(unresolved_refs), provider_count,
        len(unresolved_refs) - provider_count, len(unknown_checks),
        ", ".join("%s=%d" % (s.split(":", 1)[1], c) for s, c in sorted(counts.items()) if s.startswith("UNKNOWN")) or "none"))
    lines.append("")
    lines.append("## Inputs")
    lines.append("")
    lines.append("| Input | Value |")
    lines.append("|---|---|")
    lines.append("| Game | `%s` |" % game)
    lines.append("| Staged tweak roots | %s |" % ", ".join("`%s`" % p for p in tweak_roots))
    lines.append("| Staged YAML files | %d |" % len(staged))
    lines.append("| Staged definitions | %d |" % len(staged_defs))
    lines.append("| TweakDB records | %d |" % len(tdb.records))
    lines.append("| TweakDB flats | %d%s |" % (len(tdb.flats), "" if tdb.flats_complete else " (incomplete)"))
    lines.append("| RTTI classes | %d (%d schema names) |" % (len(rtti.classes), len(rtti.schema_to_class)))
    lines.append("| TweakXL ExtraFlats | %s (%d schemas, %d properties) |" % (
        "`%s`" % extra_flats["source"] if extra_flats["source"] else "not found",
        extra_flats["schema_count"], extra_flats["prop_count"]))
    lines.append("| Deferred zips scanned | %d |" % len(zip_index.zip_names))
    lines.append("| TDBID name dictionary | %d ids |" % len(name_by_id))
    lines.append("")
    if tdb.errors:
        lines.append("TweakDB load errors: " + "; ".join(tdb.errors))
        lines.append("")
    if extra_flats["error"]:
        lines.append("ExtraFlats load error: " + extra_flats["error"])
        lines.append("")
    if zip_index.errors:
        lines.append("Zip parse errors: " + "; ".join(zip_index.errors))
        lines.append("")

    lines.append("## Summary")
    lines.append("")
    lines.append("| Status | Count |")
    lines.append("|---|---|")
    for status, count in sorted(counts.items()):
        lines.append("| `%s` | %d |" % (status, count))
    lines.append("")

    lines.append("## Unresolved references")
    lines.append("")
    if not unresolved_refs:
        lines.append("None.")
    else:
        lines.append("These are not a game record/flat and are not defined by another staged YAML. `providers` lists deferred zips that define the exact name.")
        lines.append("")
        lines.append("| Name | Kind | File | Line | Deferred provider(s) |")
        lines.append("|---|---|---|---|---|")
        for ref in sorted(unresolved_refs, key=lambda r: (r.get("group", ""), r.get("file", ""), r.get("line") or 0)):
            lines.append(fmt_ref(ref))
        no_provider = [r for r in unresolved_refs if not r.get("providers")]
        if no_provider:
            lines.append("")
            lines.append("No provider found for: " + ", ".join("`%s`" % r["name"] for r in no_provider))
    lines.append("")

    lines.append("## Property failures")
    lines.append("")
    if not property_issues:
        lines.append("None.")
    else:
        lines.append("| Property | Target RTTI class | File | Line | Path |")
        lines.append("|---|---|---|---|---|")
        for prop in property_issues:
            lines.append("| `%s` | `%s` | %s | %s | `%s` |" % (
                prop["property"], prop["class"], prop["file"],
                prop.get("line") if prop.get("line") is not None else "",
                prop["path"]))
        lines.append("")
        lines.append("Targets with no RTTI property data are reported under UNKNOWN checks, not here.")
    lines.append("")

    lines.append("## UNKNOWN checks")
    lines.append("")
    if not unknown_checks:
        lines.append("None.")
    else:
        lines.append("| File | Line | Target RTTI class | Path | Reason | Keys not checked |")
        lines.append("|---|---|---|---|---|---|")
        for u in unknown_checks:
            lines.append("| %s | %s | `%s` | `%s` | `%s` | %s |" % (
                u["file"], u.get("line") if u.get("line") is not None else "",
                u["class"], u["path"], u["status"],
                ", ".join("`%s`" % k for k in u["keys"][:8])))
    lines.append("")

    lines.append("## Extra Iconics")
    lines.append("")
    lines.append("Scope: staged files in `SeijaxIconics` (the Extra Iconics 2.3.2 tweak folder).")
    lines.append("")
    lines.append("Unresolved references: %d. Property failures: %d. UNKNOWN checks: %d." % (
        len(extra_refs), len(extra_props), len(extra_unknown)))
    lines.append("")
    if extra_refs:
        lines.append("| Name | Kind | File | Line | Deferred provider(s) |")
        lines.append("|---|---|---|---|---|")
        for ref in extra_refs:
            lines.append(fmt_ref(ref))
        lines.append("")
    if extra_props:
        lines.append("| Property | Target RTTI class | File | Line | Path |")
        lines.append("|---|---|---|---|---|")
        for prop in extra_props:
            lines.append("| `%s` | `%s` | %s | %s | `%s` |" % (
                prop["property"], prop["class"], prop["file"],
                prop.get("line") if prop.get("line") is not None else "",
                prop["path"]))
        lines.append("")
    if extra_unknown:
        lines.append("| File | Line | Target RTTI class | Path | Reason | Keys not checked |")
        lines.append("|---|---|---|---|---|---|")
        for u in extra_unknown:
            lines.append("| %s | %s | `%s` | `%s` | `%s` | %s |" % (
                u["file"], u.get("line") if u.get("line") is not None else "",
                u["class"], u["path"], u["status"],
                ", ".join("`%s`" % k for k in u["keys"][:8])))
        lines.append("")
    by_provider: dict[str, list[str]] = defaultdict(list)
    genuinely_missing: list[str] = []
    for ref in extra_refs:
        name = ref.get("name")
        if ref.get("providers"):
            for provider in ref["providers"]:
                by_provider[provider].append(name)
        else:
            genuinely_missing.append(name)
    if by_provider:
        lines.append("Satisfied by deferred provider if that mod is staged:")
        lines.append("")
        for provider, names in sorted(by_provider.items()):
            lines.append("- **%s**: %s" % (provider, ", ".join("`%s`" % n for n in sorted(set(names)))))
        lines.append("")
    if genuinely_missing:
        lines.append("Genuinely missing with no staged/deferred provider: " + ", ".join("`%s`" % n for n in genuinely_missing))
        lines.append("")
    if extra_props:
        lines.append("Genuinely invalid properties (not refs): " + ", ".join("`%s`" % p["property"] for p in extra_props))
        lines.append("")
    lines.append("Verdict: **%s**." % payload["extra_iconics"]["verdict"])
    lines.append("")

    lines.append("## Usage")
    lines.append("")
    lines.append("```bash")
    lines.append("python3 tools/tweak_lint.py")
    lines.append("python3 tools/tweak_lint.py --game \"/Users/Shared/Epic Games/Cyberpunk2077\"")
    lines.append("python3 tools/tweak_lint.py --tweaks /path/to/r6/tweaks --zips /path/to/mods")
    lines.append("python3 tools/tweak_lint.py --json out/modset/tweak-lint.json --report out/modset/tweak-lint.report.md")
    lines.append("```")
    lines.append("")
    lines.append("The default roots are the game's `r6/tweaks`, the deferred zips under `$ZIPS_DIR` (or `~/Downloads`), and `out/modset` for artifacts.")
    lines.append("")

    lines.append("## Known limits")
    lines.append("")
    lines.append("- Game TweakDB stores TDBID hashes and lengths, not names. A reference is checked by computing its CRC32/length and looking it up in `tweakdb.bin` + `tweakdb_ep1.bin`. This is exact for existence, but an explicit `<TDBID:hash:len>` can only be decoded to a name when that id is in the known-name dictionary (staged/deferred YAML, `data/hash_names.json`, or RTTI names).")
    lines.append("- `gamedata*_Record` RTTI classes have empty explicit `props` arrays; property names come from their RTTI accessor `funcs` (original and lower-camel forms) plus any explicit `props`. Classes with neither are reported `UNKNOWN:no_rtti_props`.")
    lines.append("- Property checks only run on mappings whose record type is resolvable from `$type`, `$base`, or an existing game record with the same name. Inline structs without either are not guessed.")
    lines.append("- A property that is not declared by the resolved RTTI record class is never PASS. It is `UNKNOWN:dynamic_subtype` when `prereqClassName`/`effectorClassName` selects the concrete subtype, or `UNKNOWN:flat_without_rtti_property` when a TweakDB flat of that exact name exists but the resolved RTTI class does not expose it. TweakXL's own property mapping can differ from raw flat names, so neither is treated as proof.")
    lines.append("- The RTTI source is the macOS runtime dump; record classes absent from it can only be checked through TweakDB schema/flat evidence, not RTTI field names. Record existence (CRC32 TDBID) and RTTI property validity are separate ground truths and are reported separately.")
    lines.append("- Deferred provider hints index top-level YAML definitions inside the zips only. Records created dynamically by `.reds` scripts are not seen.")
    lines.append("- YAML is parsed with PyYAML and unknown TweakXL tags (`!append`, `!append-once`, `!remove`, ...) are accepted as plain values. Duplicate keys and macro expansion (`$instances`, `${var}`) are not semantically evaluated.")
    lines.append("- The game is read only: `tweakdb.bin`/`tweakdb_ep1.bin`, `r6/tweaks`, and the mod zips are opened for reading; nothing is extracted or written outside the requested output artifacts.")
    lines.append("")

    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text("\n".join(lines) + "\n")

    print("staged files: %d" % len(staged))
    print("extra flats:  %d schemas, %d props (%s)" % (
        extra_flats["schema_count"], extra_flats["prop_count"],
        extra_flats["source"] or "not found"))
    print("unresolved:   %d (%d with deferred provider)" % (len(unresolved_refs), provider_count))
    print("property FAIL: %d" % len(property_issues))
    print("UNKNOWN:      %d" % len(unknown_checks))
    print("verdict:      %s" % verdict)
    print("json:         %s" % json_path)
    print("report:       %s" % report_path)
    return 1 if property_issues else 0


if __name__ == "__main__":
    sys.exit(main())
