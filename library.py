"""Read-only Eagle.cool library access, including smart folders."""

from __future__ import annotations

import json
import os
import threading
import time
from collections import defaultdict
from contextlib import nullcontext
from dataclasses import dataclass, field, fields
from datetime import date
from pathlib import Path
from typing import Any, Callable, Iterable

from config import (  # noqa: F401
    DEFAULT_LIBRARY,
    DEFAULT_LIBRARY_SPEC,
    inbox_path,
    is_remote_library_spec,
    is_s3_library_spec,
    library_spec,
)
from write import canonicalize_tags


class QueryCancelled(Exception):
    """Raised when a caller cancels an in-progress library query."""


@dataclass(frozen=True, slots=True)
class DurationBackfillBatch:
    """One bounded backfill pass."""

    written: list[tuple[str, float]]
    probed: int
    remaining: int


# Startup duration backfill: probe outside the library write lock.
DURATION_BACKFILL_LIMIT = 25
DURATION_BACKFILL_TIME_BUDGET_S = 20.0
DURATION_PROBE_MAX_FAILURES = 5
DURATION_PROBE_BASE_BACKOFF_S = 30.0
_DURATION_SKIP_STATE = Path.home() / ".local" / "state" / "eagle-browse" / "duration-probe-skips.json"

VIDEO_EXTS = frozenset({"mp4", "mov", "webm", "mkv", "m4v", "avi", "wmv", "flv"})
AUDIO_EXTS = frozenset({"mp3", "wav", "flac", "aac", "m4a", "ogg", "wma", "aiff", "aif"})
IMAGE_EXTS = frozenset(
    {
        "png",
        "jpg",
        "jpeg",
        "webp",
        "gif",
        "bmp",
        "tif",
        "tiff",
        "avif",
        "heic",
        "heif",
        "svg",
        "ico",
    }
)


@dataclass(slots=True)
class Folder:
    id: str
    name: str
    children: list[Folder] = field(default_factory=list)
    parent_id: str | None = None
    # Eagle "Auto tagging" on folders — applied when an item is added to this folder
    tags: list[str] = field(default_factory=list)


@dataclass(slots=True)
class SmartFolder:
    id: str
    name: str
    conditions: list[dict[str, Any]]
    children: list[SmartFolder] = field(default_factory=list)
    parent_id: str | None = None
    # Conditions from root ancestor → self (inclusive), for evaluation
    inherited_conditions: list[dict[str, Any]] = field(default_factory=list)


@dataclass(slots=True)
class Item:
    id: str
    name: str
    ext: str
    tags: list[str]
    folders: list[str]
    path: Path
    thumb: Path | None
    is_deleted: bool
    size: int
    width: int
    height: int
    annotation: str
    modification_time: int
    # Eagle btime — when the item was added to the library.
    # Stable across tag/folder edits; use for "Added · newest" sort.
    btime: int = 0
    # Eagle mtime — original file time at import (created). Not modificationTime.
    created_time: int = 0
    star: int | None = None  # Eagle UI "rating"; absent = unrated
    duration: float | None = None  # seconds (video/audio)
    item_dir: Path | None = None  # images/<id>.info for metadata writes
    # Precomputed for fast smart-folder evaluation
    tag_set: frozenset[str] = field(default_factory=frozenset)
    folder_set: frozenset[str] = field(default_factory=frozenset)
    name_lower: str = ""
    ext_lower: str = ""
    # Identity of metadata.json when this item was parsed (see _file_stamp).
    # Lets refresh_changed_items() spot edits made by eagle-api, Dropbox sync
    # or other tools. Not part of equality: two parses of the same content
    # compare equal even if the file was rewritten.
    meta_stamp: tuple[int, int, int, int] | None = field(default=None, compare=False)
    # Remote library metadata (populated when served by RemoteEagleLibrary).
    is_remote: bool = False
    remote_path: str | None = None
    remote_has_thumb: bool = False
    remote_has_media: bool = False
    # A preview can arrive before its original. Keep the expected path for
    # callers, and retry resolution even if metadata.json stays unchanged.
    preview_only: bool = False
    dangling_media_link: bool = False

    @property
    def display_name(self) -> str:
        return f"{self.name}.{self.ext}" if self.ext else self.name

    @property
    def is_image(self) -> bool:
        return self.ext_lower in IMAGE_EXTS

    @property
    def is_video(self) -> bool:
        return self.ext_lower in VIDEO_EXTS

    @property
    def is_audio(self) -> bool:
        return self.ext_lower in AUDIO_EXTS

    @property
    def has_media(self) -> bool:
        if self.is_remote:
            return bool(self.remote_has_media)
        try:
            return bool(self.path and self.path.is_file())
        except OSError:
            return False


@dataclass(slots=True)
class ExternalChanges:
    """Result of one read-only pass over metadata.json files on disk."""

    # Item ids whose in-memory fields were updated from disk
    changed: list[str] = field(default_factory=list)
    # Library metadata.json (folders / smart folders) differs from what we parsed
    trees_changed: bool = False
    # How many item metadata files were stat'ed
    checked: int = 0


def _file_stamp(path: Path | str) -> tuple[int, int, int, int] | None:
    """Cheap change token for a file: (inode, mtime_ns, ctime_ns, size).

    Atomic replace (write.atomic_write_json, Eagle, Dropbox) always yields a
    new inode/ctime, so this catches rewrites even when mtime is preserved.
    None when the file is missing or unreadable.
    """
    try:
        st = os.stat(path)
    except OSError:
        return None
    return (st.st_ino, st.st_mtime_ns, st.st_ctime_ns, st.st_size)


def _load_json(path: Path) -> dict | list | None:
    try:
        with path.open("r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None


def _parse_folders(
    nodes: list[dict], parent_id: str | None = None
) -> tuple[list[Folder], dict[str, Folder]]:
    roots: list[Folder] = []
    by_id: dict[str, Folder] = {}
    for node in nodes:
        raw_tags = node.get("tags") or []
        tags = canonicalize_tags(raw_tags) if isinstance(raw_tags, list) else []
        folder = Folder(
            id=node["id"],
            name=node.get("name") or "(unnamed)",
            parent_id=parent_id,
            tags=tags,
        )
        by_id[folder.id] = folder
        children, child_map = _parse_folders(node.get("children") or [], folder.id)
        folder.children = children
        by_id.update(child_map)
        roots.append(folder)
    return roots, by_id


def _parse_smart_folders(
    nodes: list[dict],
    parent_id: str | None = None,
    ancestor_conditions: list[dict[str, Any]] | None = None,
) -> tuple[list[SmartFolder], dict[str, SmartFolder]]:
    ancestor_conditions = ancestor_conditions or []
    roots: list[SmartFolder] = []
    by_id: dict[str, SmartFolder] = {}
    for node in nodes:
        own = list(node.get("conditions") or [])
        inherited = ancestor_conditions + own
        sf = SmartFolder(
            id=node["id"],
            name=node.get("name") or "(unnamed)",
            conditions=own,
            parent_id=parent_id,
            inherited_conditions=inherited,
        )
        by_id[sf.id] = sf
        children, child_map = _parse_smart_folders(
            node.get("children") or [], sf.id, inherited
        )
        sf.children = children
        by_id.update(child_map)
        roots.append(sf)
    return roots, by_id


def _filename(name: str) -> bool:
    return isinstance(name, str) and name not in ("", ".", "..") and "/" not in name and "\0" not in name


def _is_thumbnail(filename: str) -> bool:
    stem, _, ext = filename.rpartition(".")
    return stem.lower().endswith("_thumbnail") and ext.lower() in IMAGE_EXTS


def _original_names(name: str, ext: str) -> tuple[str, ...]:
    if not ext:
        return (name,)
    return (f"{name}.{ext}", f"{name}.{ext.lower()}", f"{name}.{ext.upper()}")


def _resolve_media_paths(
    item_dir: Path, name: str, ext: str, size: int,
) -> tuple[Path | None, Path | None, bool]:
    """Return original, preview and whether a link needs to be retried."""
    files = {}
    dangling = False
    try:
        with os.scandir(item_dir) as entries:
            for entry in entries:
                if entry.is_file():
                    files[entry.name] = entry
                elif entry.is_symlink():
                    dangling = True
    except OSError:
        return None, None, False

    originals = _original_names(name, ext)
    thumbs = (f"{name}_thumbnail.{suffix}" for suffix in ("png", "jpg", "webp", "jpeg"))
    original = next((f for f in originals if f in files), None)
    thumb = next((f for f in thumbs if f in files), None)
    if thumb is None:
        thumb = next((f for f in files if _is_thumbnail(f)), None)
    if original is None and ext:
        # An Eagle rename can leave a different basename on disk. Require
        # one unambiguous candidate and check the recorded size when known.
        suffix = "." + ext.lower()
        candidates = [
            f for f in files
            if not f.startswith(".") and f.lower() != "metadata.json"
            and f.lower().endswith(suffix) and not _is_thumbnail(f)
        ]
        if len(candidates) == 1:
            candidate = candidates[0]
            try:
                if not size or files[candidate].stat().st_size == size:
                    original = candidate
            except OSError:
                pass
    return (
        item_dir / original if original else None,
        item_dir / thumb if thumb else None,
        dangling,
    )


def _item_from_dir(item_dir: Path) -> Item | None:
    """Parse one images/<id>.info folder. Retry incomplete arrivals."""
    if not item_dir.name.endswith(".info"):
        return None
    # Stamp before reading: if the file changes after this, the next
    # refresh_changed_items() pass sees a different stamp and re-reads it.
    stamp = _file_stamp(item_dir / "metadata.json")
    raw = _load_json(item_dir / "metadata.json")
    if not isinstance(raw, dict):
        return None
    if raw.get("id") and raw["id"] != item_dir.name.removesuffix(".info"):
        return None  # Never route edits for one ID to another item's sidecar.

    name = raw.get("name") or item_dir.name
    ext = (raw.get("ext") or "").lstrip(".")
    expected = f"{name}.{ext}" if ext else name
    if not _filename(expected) or expected.lower() == "metadata.json" or _is_thumbnail(expected):
        return None
    original, thumb, dangling = _resolve_media_paths(item_dir, name, ext, int(raw.get("size") or 0))
    if original is None and thumb is None:
        return None

    item = _item_from_metadata(item_dir, raw, stamp, original or item_dir / expected, thumb)
    item.preview_only = original is None
    item.dangling_media_link = dangling
    return item


def _item_from_metadata(
    item_dir: Path, raw: dict, stamp: tuple[int, int, int, int] | None,
    original: Path, thumb: Path | None,
) -> Item:
    name = raw.get("name") or item_dir.name
    ext = (raw.get("ext") or "").lstrip(".")
    star_raw = raw.get("star")
    try:
        star = int(star_raw) if star_raw is not None else None
    except (TypeError, ValueError):
        star = None

    try:
        duration = float(raw["duration"]) if raw.get("duration") is not None else None
    except (TypeError, ValueError):
        duration = None

    tags = canonicalize_tags(raw.get("tags") or [])
    folders = list(raw.get("folders") or [])
    return Item(
        id=raw.get("id") or item_dir.name.removesuffix(".info"),
        name=name,
        ext=ext,
        tags=tags,
        folders=folders,
        path=original,
        thumb=thumb,
        is_deleted=bool(raw.get("isDeleted")),
        size=int(raw.get("size") or 0),
        width=int(raw.get("width") or 0),
        height=int(raw.get("height") or 0),
        annotation=str(raw.get("annotation") or ""),
        modification_time=int(raw.get("modificationTime") or 0),
        btime=int(raw.get("btime") or 0),
        created_time=int(raw.get("mtime") or 0),
        star=star,
        duration=duration,
        item_dir=item_dir,
        tag_set=frozenset(tags),
        folder_set=frozenset(folders),
        name_lower=name.lower(),
        ext_lower=ext.lower(),
        meta_stamp=stamp,
    )


# Fields copied from a fresh parse onto the live Item (identity is kept so
# grid rows, selection and the inspector keep pointing at the same object).
_ITEM_SYNC_FIELDS = tuple(f.name for f in fields(Item) if f.name != "id")


def _as_str_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, list):
        return [str(v) for v in value]
    return [str(value)]


def _type_matches(ext: str, value: str) -> bool:
    v = value.lower().lstrip(".")
    e = ext.lower().lstrip(".")
    if v == "video":
        return e in VIDEO_EXTS
    if v == "audio":
        return e in AUDIO_EXTS
    if v in ("image", "img", "photo"):
        return e in IMAGE_EXTS
    return e == v


def _type_rule(ext: str, method: str, value: Any) -> bool:
    ok = _type_matches(ext, str(value))
    if method == "equal":
        return ok
    if method == "unequal":
        return not ok
    if method in ("intersection", "union"):
        return ok
    if method == "identity":
        return not ok
    return False


def _rating_rule(star: int | None, method: str, value: Any) -> bool:
    # Eagle stores stars as "star" on items; unrated → 0
    star = 0 if star is None else int(star)
    try:
        target = int(value)
    except (TypeError, ValueError):
        return False
    if method == "equal":
        return star == target
    if method == "unequal":
        return star != target
    if method in ("gt", "greater"):
        return star > target
    if method in ("lt", "less"):
        return star < target
    if method in ("gte", "ge"):
        return star >= target
    if method in ("lte", "le"):
        return star <= target
    return False


def _eval_rule(item: Item, property_name: str, method: str, value: Any) -> bool:
    """
    Evaluate one Eagle smart-folder rule.

    Empirically calibrated against this library's metadata:

    - tags/folders + intersection | union → has any of the listed values
    - tags/folders + subset | contain | all → has all of the listed values
    - tags/folders + identity           → has none of the listed values (exclude)
    - type/name/rating use equal/unequal/contain/uncontain
    - property "rating" maps to item.star (missing star treated as 0)
    """
    method = (method or "").lower()
    prop = (property_name or "").lower()

    if prop == "tags":
        vals = set(canonicalize_tags(_as_str_list(value)))
        tags = item.tag_set
        if method in ("intersection", "union"):
            return not tags.isdisjoint(vals)
        if method in ("subset", "contain", "all"):
            return bool(vals) and vals.issubset(tags)
        if method == "identity":
            return tags.isdisjoint(vals)
        if method == "equal":
            return tags == vals
        if method == "unequal":
            return tags != vals
        return False

    if prop == "folders":
        vals = set(_as_str_list(value))
        folders = item.folder_set
        if method in ("intersection", "union"):
            return not folders.isdisjoint(vals)
        if method in ("subset", "contain", "all"):
            return bool(vals) and vals.issubset(folders)
        if method == "identity":
            return folders.isdisjoint(vals)
        if method == "equal":
            return folders == vals
        if method == "unequal":
            return folders != vals
        return False

    if prop == "type":
        return _type_rule(item.ext_lower, method, value)

    if prop == "name":
        name = item.name_lower
        v = str(value).lower()
        if method == "contain":
            return v in name
        if method == "uncontain":
            return v not in name
        if method == "equal":
            return name == v
        if method == "unequal":
            return name != v
        return False

    if prop == "rating":
        return _rating_rule(item.star, method, value)

    if prop == "annotation":
        text = (item.annotation or "").lower()
        v = str(value).lower()
        if method == "contain":
            return v in text
        if method == "uncontain":
            return v not in text
        if method == "equal":
            return text == v
        if method == "unequal":
            return text != v
        return False

    if prop in ("createtime", "mtime"):
        from filters import item_created_ms, timestamp_matches_rule

        return timestamp_matches_rule(item_created_ms(item), method, value)
    if prop in ("btime", "importtime", "addedtime"):
        from filters import item_added_ms, timestamp_matches_rule

        return timestamp_matches_rule(item_added_ms(item), method, value)

    # Unknown property: fail closed so we don't over-include
    return False


def _eval_group(item: Item, group: dict[str, Any]) -> bool:
    rules = group.get("rules") or []
    match = str(group.get("match") or "AND").upper()
    boolean = str(group.get("boolean") or "TRUE").upper()

    if not rules:
        ok = True
    else:
        results = [
            _eval_rule(item, r.get("property"), r.get("method"), r.get("value"))
            for r in rules
        ]
        ok = any(results) if match == "OR" else all(results)

    if boolean == "FALSE":
        ok = not ok
    return ok


def eval_smart_conditions(item: Item, conditions: list[dict[str, Any]]) -> bool:
    """All condition groups must pass (AND between groups)."""
    if not conditions:
        return True
    return all(_eval_group(item, g) for g in conditions)


def _search_text(item: Item) -> str:
    return " ".join((item.id.lower(), item.name_lower, item.ext_lower,
                     item.annotation.lower(), " ".join(item.tags).lower()))


def _mask(positions: list[int]) -> int:
    """One bit per catalog position. Pack in linear time even for dense fields."""
    if not positions:
        return 0
    buf = bytearray(1 + positions[-1] // 8)
    for pos in positions:
        buf[pos >> 3] |= 1 << (pos & 7)
    return int.from_bytes(buf, "little")


_BYTE_POSITIONS = tuple(tuple(i for i in range(8) if byte & (1 << i))
                        for byte in range(256))


def _positions(mask: int) -> Iterable[int]:
    """Walk hits in library order without repeatedly shifting a large integer."""
    for offset, byte in enumerate(mask.to_bytes((mask.bit_length() + 7) // 8, "little")):
        if byte:
            for bit in _BYTE_POSITIONS[byte]:
                yield offset * 8 + bit


class _BrowseIndex:
    """Read-only inverted index over one snapshot, shared by badges and queries."""

    def __init__(self, items: list[Item], check: Callable[[], None]):
        self.items = items
        self.all = (1 << len(items)) - 1
        deleted = []
        tags = defaultdict(list)
        folders = defaultdict(list)
        types = defaultdict(list)
        stars = defaultdict(list)
        for i, item in enumerate(items):
            if i % 512 == 0:
                check()
            if item.is_deleted:
                deleted.append(i)
            for tag in item.tag_set:
                tags[tag].append(i)
            for folder in item.folder_set:
                folders[folder].append(i)
            types[item.ext_lower].append(i)
            stars[item.star or 0].append(i)
        self.live = self.all ^ _mask(deleted)
        # A full-width integer per rare tag (especially set:<id>) would
        # require quadratic memory. Keep sparse postings as sorted positions.
        threshold = max(8, len(items) // 256)
        self.postings = {
            prop: {key: _mask(rows) if len(rows) >= threshold else rows
                   for key, rows in groups.items()}
            for prop, groups in (("tags", tags), ("folders", folders))
        }
        # Store values, never live representative items. A concurrent rating
        # change must not change how we evaluate every item with the same star.
        self.buckets = {
            prop: [(key, _mask(rows)) for key, rows in groups.items()]
            for prop, groups in (("type", types), ("rating", stars))
            if len(groups) <= 256  # fall back to a scan on high-cardinality input
        }

    def _rule(self, rule: dict) -> int | None:
        prop = (rule.get("property") or "").lower()
        method = (rule.get("method") or "").lower()
        value = rule.get("value")
        if prop in self.buckets:
            result = 0
            matches = _type_rule if prop == "type" else _rating_rule
            for key, mask in self.buckets[prop]:
                if matches(key, method, value):
                    result |= mask
            return result
        if prop not in self.postings:
            return None
        require_all = method in ("subset", "contain", "all")
        if not require_all and method not in ("intersection", "union", "identity"):
            return None
        keys = _as_str_list(value)
        if prop == "tags":
            keys = canonicalize_tags(keys)
        result = self.all if require_all and keys else 0
        for key in keys:
            rows = self.postings[prop].get(key, 0)
            mask = rows if isinstance(rows, int) else _mask(rows)
            result = result & mask if require_all else result | mask
        return self.all ^ result if method == "identity" else result

    def _scan_rule(self, rule: dict, candidates: int, check: Callable[[], None]) -> int:
        """Evaluate unindexed rules only where they can change this group's result."""
        prop = (rule.get("property") or "").lower()
        method = (rule.get("method") or "").lower()
        value = rule.get("value")
        if method == "within" and prop in ("createtime", "mtime", "btime", "importtime", "addedtime"):
            from filters import item_created_ms, item_added_ms, within_start_ms

            timestamp = item_created_ms if prop in ("createtime", "mtime") else item_added_ms
            start = within_start_ms(value)
            if start is None:
                return 0

            def matches(item: Item) -> bool:
                ms = timestamp(item)
                return ms > 0 and ms >= start
        else:
            def matches(item: Item) -> bool:
                return _eval_rule(item, prop, method, value)

        hits = []
        for i in _positions(candidates):
            check()
            if matches(self.items[i]):
                hits.append(i)
        return _mask(hits)

    def match(
        self, conditions: list[dict], include_deleted: bool, check: Callable[[], None]
    ) -> int:
        candidates = self.all if include_deleted else self.live
        for group in conditions:
            rules = group.get("rules") or []
            use_or = str(group.get("match")).upper() == "OR"
            group_mask = 0 if use_or and rules else candidates
            residual = []
            for rule in rules:
                mask = self._rule(rule)
                if mask is None:
                    residual.append(rule)
                else:
                    group_mask = group_mask | mask if use_or else group_mask & mask
            for rule in residual:
                pending = candidates & ~group_mask if use_or else group_mask
                if not pending:
                    break
                mask = self._scan_rule(rule, pending, check)
                group_mask = group_mask | mask if use_or else mask
            if str(group.get("boolean")).upper() == "FALSE":
                group_mask = ~group_mask
            candidates &= group_mask
            if not candidates:
                break
        return candidates


class EagleLibrary:
    is_remote: bool = False

    def __init__(self, root: Path | str | None = None, *, use_catalog: bool = False):
        self.use_catalog = use_catalog
        self.catalog_hits = 0
        self.loaded_optimistically = False
        self.root = Path(root or os.environ.get("EAGLE_LIBRARY", DEFAULT_LIBRARY)).expanduser()
        self.folders: list[Folder] = []
        self.folders_by_id: dict[str, Folder] = {}
        self.smart_folders: list[SmartFolder] = []
        self.smart_folders_by_id: dict[str, SmartFolder] = {}
        self.items: list[Item] = []
        self.items_by_id: dict[str, Item] = {}
        self.folder_paths: dict[str, str] = {}  # id -> "Parent / Child"
        self.smart_folder_paths: dict[str, str] = {}
        self._images_stamp: tuple[int, int, int, int] | None = None
        self._retry_dirs: list[Path] = []
        self._last_dir_scan = 0.0
        self._browse_index: _BrowseIndex | None = None
        self._search_rows: list[str] | None = None
        self._query_cache: dict[tuple, list[Item]] = {}
        self._query_cache_day = date.today()
        self._all_tags_cache: list[str] | None = None
        self._user_tags_cache: list[str] | None = None
        self._cache_generation = 0
        self._lock = threading.Lock()
        # id -> (failure_count, next_eligible_monotonic)
        self._duration_probe_failures: dict[str, tuple[int, float]] = {}
        # Stamp of the library metadata.json last parsed into folder trees
        self._tree_stamp: tuple[int, int, int, int] | None = None

    def display_location(self) -> str:
        return str(self.root)

    def has_media(self, item: Item) -> bool:
        return item.has_media

    def cached_local_media(self, item: Item) -> Path | None:
        """Return a local media path if already available without network I/O."""
        try:
            if item.path and item.path.is_file():
                return item.path
        except OSError:
            pass
        return None

    def ensure_local_thumb(self, item: Item) -> Path | None:
        """Return a local thumbnail path (or image fallback), fetching if remote."""
        if item.thumb is not None:
            return item.thumb
        if item.is_image:
            return item.path
        return None

    def ensure_local_media(self, item: Item) -> Path | None:
        """Return a local media file path, downloading into cache if remote."""
        try:
            if item.path and item.path.is_file():
                return item.path
        except OSError:
            pass
        return None

    def media_url_for(self, item: Item) -> str | None:
        """HTTP(S) URL for streaming media when remote, else None."""
        return None

    def thumb_cache_key(self, item: Item, size: int) -> str | None:
        """Stable key for decoded grid/inspector thumbnail textures."""
        p: Path | None = item.thumb if item.thumb is not None else (item.path if item.is_image else None)
        if p is None:
            return None
        path_str = str(p)
        try:
            mt = os.path.getmtime(path_str)
        except OSError:
            mt = 0.0
        return f"{path_str}@{size}@{mt:.3f}"

    def _clear_derived_caches(self) -> None:
        """Drop derived caches and bump generation. Caller must hold ``_lock``."""
        self._query_cache.clear()
        self._browse_index = None
        self._search_rows = None
        self._all_tags_cache = None
        self._user_tags_cache = None
        self._cache_generation += 1

    def _sync_catalog_items(self, items: Iterable[Item]) -> None:
        if not self.use_catalog or self.is_remote:
            return
        batch = list(items)
        if not batch:
            return
        from eagle_catalog import upsert_items

        upsert_items(self.root, batch)

    def load_metadata_trees(self) -> None:
        """Read folders and smart folders from metadata.json without scanning items."""
        if not self.root.is_dir():
            raise FileNotFoundError(f"Eagle library not found: {self.root}")

        meta_path = self.root / "metadata.json"
        tree_stamp = _file_stamp(meta_path)
        meta = _load_json(meta_path)
        if not isinstance(meta, dict):
            raise RuntimeError(f"Invalid library metadata: {meta_path}")
        self._tree_stamp = tree_stamp

        self.folders, self.folders_by_id = _parse_folders(meta.get("folders") or [])
        self.folder_paths = {}
        self._build_folder_paths(self.folders, [])

        self.smart_folders, self.smart_folders_by_id = _parse_smart_folders(
            meta.get("smartFolders") or []
        )
        self.smart_folder_paths = {}
        self._build_smart_folder_paths(self.smart_folders, [])

    def load(self, *, optimistic: bool = False) -> None:
        self.load_metadata_trees()

        images_dir = self.root / "images"
        self.catalog_hits = 0
        self.loaded_optimistically = False

        if optimistic and self.use_catalog and images_dir.is_dir():
            from eagle_catalog import load_snapshot

            snap = load_snapshot(self.root)
            if snap is not None:
                items, items_by_id, cached_images_stamp = snap
                with self._lock:
                    self.items = items
                    self.items_by_id = items_by_id
                    self._images_stamp = cached_images_stamp
                    self._retry_dirs = []
                    self._last_dir_scan = 0.0
                    self.catalog_hits = len(items)
                    self.loaded_optimistically = True
                    self._clear_derived_caches()
                return

        items: list[Item] = []
        items_by_id: dict[str, Item] = {}
        images_stamp = _file_stamp(images_dir)
        retry = []
        if images_dir.is_dir():
            if self.use_catalog:
                from eagle_catalog import local_catalog

                cache = local_catalog(self.root, images_stamp=images_stamp)
            else:
                cache = nullcontext(None)
            with cache as catalog, os.scandir(images_dir) as entries:
                if catalog is not None:
                    read_item = catalog.read
                    for entry in entries:
                        if not entry.name.endswith(".info") or not entry.is_dir():
                            continue
                        item = read_item(entry.path)
                        if item is None:
                            retry.append(Path(entry.path))
                            continue
                        items.append(item)
                        items_by_id[item.id] = item
                    self.catalog_hits = catalog.hits
                else:
                    for entry in entries:
                        if not entry.name.endswith(".info") or not entry.is_dir():
                            continue
                        item_dir = Path(entry.path)
                        item = _item_from_dir(item_dir)
                        if item is None:
                            retry.append(item_dir)
                            continue
                        items.append(item)
                        items_by_id[item.id] = item

        # Default in-memory order: added-to-library (btime), not modificationTime.
        # File-birth values in the future (clock skew) must not sort above now.
        now_ms = int(time.time() * 1000)

        def added_key(i: Item) -> int:
            t = int(i.btime or 0)
            if t <= 0 or t > now_ms + 60_000:
                t = int(i.modification_time or 0)
            return t

        items.sort(key=added_key, reverse=True)
        with self._lock:
            self.items = items
            self.items_by_id = items_by_id
            self._images_stamp = images_stamp
            self._retry_dirs = retry
            self._last_dir_scan = time.monotonic()
            self._clear_derived_caches()

    def reconcile_catalog(
        self, *, cancelled: Callable[[], bool] | None = None
    ) -> ExternalChanges:
        """Reconcile an optimistically-loaded library against disk and update SQLite.

        Safe to run on a background thread while the UI is active. Updates
        existing Item objects in place (preserving UI references), inserts new
        items, removes deleted folders, and commits diffs to SQLite v3 only
        after a complete enumeration.
        """
        result = ExternalChanges()
        tree_stamp = _file_stamp(self.root / "metadata.json")
        if tree_stamp is not None and tree_stamp != self._tree_stamp:
            result.trees_changed = True

        images_dir = self.root / "images"
        if not images_dir.is_dir():
            self.loaded_optimistically = False
            return result

        with self._lock:
            old_stamps = {it.id: it.meta_stamp for it in self.items}

        images_stamp = _file_stamp(images_dir)
        disk_items: dict[str, Item] = {}
        retry: list[Path] = []
        was_cancelled = False

        if self.use_catalog:
            from eagle_catalog import local_catalog

            cache = local_catalog(self.root, images_stamp=images_stamp)
        else:
            cache = nullcontext(None)

        with cache as catalog, os.scandir(images_dir) as entries:
            for n, entry in enumerate(entries):
                if cancelled is not None and n % 256 == 0 and cancelled():
                    was_cancelled = True
                    break
                if not entry.name.endswith(".info") or not entry.is_dir():
                    continue
                result.checked += 1
                item = (
                    catalog.read(entry.path)
                    if catalog is not None
                    else _item_from_dir(Path(entry.path))
                )
                if item is None:
                    retry.append(Path(entry.path))
                    continue
                disk_items[item.id] = item
            if was_cancelled and catalog is not None:
                # Never commit a partial scan to SQLite.
                catalog.unseen.clear()
                catalog.updates.clear()
                catalog.invalid.clear()

        if was_cancelled:
            return result

        now_ms = int(time.time() * 1000)

        def added_key(i: Item) -> int:
            t = int(i.btime or 0)
            if t <= 0 or t > now_ms + 60_000:
                t = int(i.modification_time or 0)
            return t

        with self._lock:
            added_or_removed = False
            # Remove items no longer on disk.
            missing_ids = [iid for iid in self.items_by_id if iid not in disk_items]
            if missing_ids:
                missing_set = set(missing_ids)
                self.items = [it for it in self.items if it.id not in missing_set]
                for iid in missing_ids:
                    self.items_by_id.pop(iid, None)
                    result.changed.append(iid)
                added_or_removed = True

            # Update changed items in place and append new items.
            for iid, fresh in disk_items.items():
                existing = self.items_by_id.get(iid)
                if existing is None:
                    self.items.append(fresh)
                    self.items_by_id[iid] = fresh
                    result.changed.append(iid)
                    added_or_removed = True
                    continue
                if existing.meta_stamp != old_stamps.get(iid):
                    continue  # edited in-process while reconcile was scanning
                if fresh == existing:
                    existing.meta_stamp = fresh.meta_stamp
                    continue
                for name in _ITEM_SYNC_FIELDS:
                    setattr(existing, name, getattr(fresh, name))
                result.changed.append(iid)

            if added_or_removed:
                self.items.sort(key=added_key, reverse=True)
            if result.changed:
                self._clear_derived_caches()
            self._images_stamp = images_stamp
            self._retry_dirs = retry
            self._last_dir_scan = time.monotonic()
            self.loaded_optimistically = False

        return result

    def reload_metadata_trees(self) -> None:
        """Re-read folders + smart folders from metadata.json. Does not rescan items."""
        meta_path = self.root / "metadata.json"
        tree_stamp = _file_stamp(meta_path)
        meta = _load_json(meta_path)
        if not isinstance(meta, dict):
            raise RuntimeError(f"Invalid library metadata: {meta_path}")
        self._tree_stamp = tree_stamp
        self.folders, self.folders_by_id = _parse_folders(meta.get("folders") or [])
        self.folder_paths = {}
        self._build_folder_paths(self.folders, [])
        self.smart_folders, self.smart_folders_by_id = _parse_smart_folders(
            meta.get("smartFolders") or []
        )
        self.smart_folder_paths = {}
        self._build_smart_folder_paths(self.smart_folders, [])
        with self._lock:
            self._clear_derived_caches()

    def count_conditions(
        self,
        conditions: list[dict[str, Any]],
        *,
        inherited: list[dict[str, Any]] | None = None,
    ) -> int:
        """How many non-deleted items match inherited + own conditions."""
        all_c = list(inherited or []) + list(conditions or [])
        index = self._get_browse_index()
        return index.match(all_c, False, lambda: None).bit_count()

    def prepare_browse_index(self) -> None:
        """Warm the sidebar on the GUI load worker before creating the rows."""
        if self.smart_folders:
            self._get_browse_index()

    def _get_browse_index(self, check: Callable[[], None] = lambda: None) -> _BrowseIndex:
        with self._lock:
            if self._browse_index is not None:
                return self._browse_index
            snapshot = self.items[:]
            generation = self._cache_generation
        index = _BrowseIndex(snapshot, check)
        check()
        with self._lock:
            if generation == self._cache_generation:
                self._browse_index = index
        return index

    def upsert_item(self, item: Item) -> Item:
        """Insert or replace one item in the in-memory model. No disk scan."""
        with self._lock:
            existing = self.items_by_id.get(item.id)
            if existing is not None:
                try:
                    idx = self.items.index(existing)
                    self.items[idx] = item
                except ValueError:
                    self.items.insert(0, item)
            else:
                self.items.insert(0, item)
            self.items_by_id[item.id] = item
            self._clear_derived_caches()
        return item

    def load_item(self, item_id: str) -> Item | None:
        """Read one images/<id>.info folder and upsert it. None if not ready."""
        item_dir = self.root / "images" / f"{item_id}.info"
        if not item_dir.is_dir():
            return None
        item = _item_from_dir(item_dir)
        if item is None:
            return None
        upserted = self.upsert_item(item)
        self._sync_catalog_items([upserted])
        return upserted

    def ingest_imported(self, item_id: str) -> Item | None:
        """Load a newly imported item and join it to a source set if the name
        contains an existing Eagle id (same as inspector Group)."""
        item = self.load_item(item_id)
        if item is None:
            return None
        from promptforge_stamp import apply_stamp_to_item
        from sets import join_imported_by_name

        # Idempotent: import_file usually stamped already; catches older paths.
        apply_stamp_to_item(self, item)
        item = self.items_by_id.get(item_id) or item
        join_imported_by_name(self, item)
        return self.items_by_id.get(item_id) or item

    def scan_new_items(self) -> list[Item]:
        """Load any .info folders that are not already in memory."""
        images_dir = self.root / "images"
        # Changes inside a half-synced .info directory do not touch its
        # parent. Retry those paths even when the directory stamp is stable.
        stamp = _file_stamp(images_dir)
        now = time.monotonic()
        with self._lock:
            snapshot = self.items_by_id
            rescan = (
                stamp is None or stamp != self._images_stamp
                or now - self._last_dir_scan >= 30
            )
            if rescan:
                known = set(snapshot)
            else:
                pending = self._retry_dirs
        if rescan:
            try:
                with os.scandir(images_dir) as entries:
                    pending = [
                        Path(e.path) for e in entries
                        if e.name.endswith(".info")
                        and e.name.removesuffix(".info") not in known and e.is_dir()
                    ]
            except OSError:
                return []
        new: list[Item] = []
        retry = []
        for item_dir in pending:
            item = _item_from_dir(item_dir)
            if item is None:
                retry.append(item_dir)
                continue
            with self._lock:
                if snapshot is not self.items_by_id:
                    return new
                if item.id in snapshot:
                    continue
                self.items.insert(0, item)
                snapshot[item.id] = item
                self._clear_derived_caches()
            new.append(item)
        with self._lock:
            if snapshot is self.items_by_id:
                self._images_stamp = stamp
                self._retry_dirs = retry
                if rescan:
                    self._last_dir_scan = now
        if new:
            self._sync_catalog_items(new)
        return new

    def refresh_changed_items(
        self, *, cancelled: Callable[[], bool] | None = None
    ) -> ExternalChanges:
        """Pick up metadata.json edits made outside this process. Read-only.

        Stats every known item's ``images/<id>.info/metadata.json`` (about
        130 ms for ~37k items on btrfs), re-parses only files whose stamp moved
        since we last read them, and copies the new values onto the existing
        ``Item`` objects in place. Derived caches (query, tags) are dropped
        when anything changed so smart folders re-evaluate on the next query.

        Never writes to disk. Safe against in-process edits racing with it:
        an item is only updated if neither the in-memory item (an in-window
        edit) nor the file (a newer external write) moved while we parsed it;
        otherwise it is left for the next pass. Unparseable / half-synced
        files are skipped and retried next pass. Missing folders are ignored
        (new folders are handled by ``scan_new_items``).
        """
        result = ExternalChanges()
        tree_stamp = _file_stamp(self.root / "metadata.json")
        if tree_stamp is not None and tree_stamp != self._tree_stamp:
            result.trees_changed = True

        with self._lock:
            snapshot = [
                (it, it.item_dir, it.meta_stamp)
                for it in self.items
                if it.item_dir is not None
            ]

        stale: list[tuple[Item, Path, tuple[int, int, int, int] | None]] = []
        stat = os.stat
        sep = os.sep
        for n, (it, item_dir, old_stamp) in enumerate(snapshot):
            if cancelled is not None and n % 512 == 0 and cancelled():
                return result
            # Hot loop (one stat per item): plain strings, no Path objects.
            try:
                st = stat(f"{item_dir}{sep}metadata.json")
            except OSError:
                continue  # folder gone / mid-sync; not our business here
            result.checked += 1
            if old_stamp is not None and old_stamp == (
                st.st_ino, st.st_mtime_ns, st.st_ctime_ns, st.st_size
            ) and not (it.preview_only or it.dangling_media_link):
                continue
            stale.append((it, item_dir, old_stamp))

        changed_items: list[Item] = []
        for it, item_dir, old_stamp in stale:
            if cancelled is not None and cancelled():
                break
            fresh = _item_from_dir(item_dir)
            if fresh is None or fresh.meta_stamp is None or fresh.id != it.id:
                continue  # mid-write or partial sync; retry next pass
            with self._lock:
                if self.items_by_id.get(it.id) is not it:
                    continue  # replaced (reload / in-place edit) meanwhile
                if it.meta_stamp != old_stamp:
                    continue  # another pass or edit already handled it
                if _file_stamp(item_dir / "metadata.json") != fresh.meta_stamp:
                    continue  # rewritten while we parsed; next pass
                if fresh == it:
                    it.meta_stamp = fresh.meta_stamp
                    continue
                for name in _ITEM_SYNC_FIELDS:
                    setattr(it, name, getattr(fresh, name))
                # Bump the generation under the same lock so no in-flight
                # query can cache a result computed from the old values.
                self._clear_derived_caches()
                result.changed.append(it.id)
                changed_items.append(it)
        if changed_items:
            self._sync_catalog_items(changed_items)
        return result

    def _build_folder_paths(self, folders: list[Folder], prefix: list[str]) -> None:
        for folder in folders:
            parts = prefix + [folder.name]
            self.folder_paths[folder.id] = " / ".join(parts)
            if folder.children:
                self._build_folder_paths(folder.children, parts)

    def _build_smart_folder_paths(
        self, folders: list[SmartFolder], prefix: list[str]
    ) -> None:
        for folder in folders:
            parts = prefix + [folder.name]
            self.smart_folder_paths[folder.id] = " / ".join(parts)
            if folder.children:
                self._build_smart_folder_paths(folder.children, parts)

    def folder_and_descendants(self, folder_id: str) -> set[str]:
        ids = {folder_id}
        folder = self.folders_by_id.get(folder_id)
        if not folder:
            return ids

        def walk(f: Folder) -> None:
            for child in f.children:
                ids.add(child.id)
                walk(child)

        walk(folder)
        return ids

    def query(
        self,
        *,
        folder_id: str | None = None,
        smart_folder_id: str | None = None,
        include_descendants: bool = True,
        search: str = "",
        include_deleted: bool = False,
        images_only: bool = False,
        limit: int | None = None,
        cancelled: Callable[[], bool] | None = None,
    ) -> list[Item]:
        def check_cancelled() -> None:
            if cancelled is not None and cancelled():
                raise QueryCancelled

        check_cancelled()
        search = search.strip().lower()
        tokens = tuple(t for t in search.split() if t)
        cache_key = (
            folder_id,
            smart_folder_id,
            include_descendants,
            tokens,
            include_deleted,
            images_only,
            limit,
        )
        with self._lock:
            # Relative date rules ("today", "last N days") change without a
            # metadata write. Expire parent and child results together at the
            # next query on a new local calendar day.
            today = date.today()
            if today != self._query_cache_day:
                self._query_cache.clear()
                self._cache_generation += 1
                self._query_cache_day = today
            cached = self._query_cache.get(cache_key)
            if cached is not None:
                return cached
            # Reuse normalized text across keystrokes, never search results.
            full_search = bool(
                tokens and not smart_folder_id and not folder_id and limit is None
            )
            search_rows = self._search_rows if full_search else None
            items_snapshot = [] if smart_folder_id else self.items[:]
            cache_generation = self._cache_generation

        folder_ids: set[str] | None = None
        if folder_id:
            folder_ids = (
                self.folder_and_descendants(folder_id)
                if include_descendants
                else {folder_id}
            )

        pool: Iterable[Item] = items_snapshot
        if smart_folder_id:
            smart = self.smart_folders_by_id.get(smart_folder_id)
            if smart is None:
                return []
            index = self._get_browse_index(check_cancelled)
            mask = index.match(smart.inherited_conditions, include_deleted, check_cancelled)
            pool = (index.items[i] for i in _positions(mask))

        if full_search and search_rows is None:
            search_rows = []
            for item in items_snapshot:
                check_cancelled()
                search_rows.append(_search_text(item))
            check_cancelled()
            with self._lock:
                if cache_generation == self._cache_generation:
                    self._search_rows = search_rows

        results: list[Item] = []
        other_tokens = tokens[1:]
        for pos, item in enumerate(pool):
            check_cancelled()
            if not include_deleted and item.is_deleted:
                continue
            if images_only and not item.is_image:
                continue
            if folder_ids is not None and item.folder_set.isdisjoint(folder_ids):
                continue
            if tokens:
                hay = search_rows[pos] if search_rows is not None else _search_text(item)
                if tokens[0] not in hay or (other_tokens and not all(t in hay for t in other_tokens)):
                    continue
            results.append(item)
            if limit is not None and len(results) >= limit:
                break

        # Keep search results out of the view cache.
        if not tokens:
            check_cancelled()
            with self._lock:
                if (
                    cache_generation == self._cache_generation
                    and len(self._query_cache) < 256
                ):
                    self._query_cache[cache_key] = results
        return results

    def flatten_folders(self) -> list[tuple[Folder, int]]:
        """Depth-first list of (folder, depth) for sidebar display."""
        out: list[tuple[Folder, int]] = []

        def walk(nodes: Iterable[Folder], depth: int) -> None:
            for node in nodes:
                out.append((node, depth))
                if node.children:
                    walk(node.children, depth + 1)

        walk(self.folders, 0)
        return out

    def flatten_smart_folders(self) -> list[tuple[SmartFolder, int]]:
        """Depth-first list of (smart folder, depth) for sidebar display."""
        out: list[tuple[SmartFolder, int]] = []

        def walk(nodes: Iterable[SmartFolder], depth: int) -> None:
            for node in nodes:
                out.append((node, depth))
                if node.children:
                    walk(node.children, depth + 1)

        walk(self.smart_folders, 0)
        return out

    def invalidate_smart_folder_cache(self, smart_folder_id: str | None = None) -> None:
        """Drop cached query results for one smart folder, or all if None."""
        with self._lock:
            if smart_folder_id is None:
                self._query_cache.clear()
            else:
                self._query_cache = {
                    k: v
                    for k, v in self._query_cache.items()
                    if k[1] != smart_folder_id
                }
            self._cache_generation += 1

    def count_smart_folder(
        self, smart_folder_id: str, *, fresh: bool = False
    ) -> int:
        """Number of non-deleted items matching a smart folder."""
        if fresh:
            self.invalidate_smart_folder_cache(smart_folder_id)
        smart = self.smart_folders_by_id.get(smart_folder_id)
        if smart is None:
            return 0
        return self.count_conditions(smart.inherited_conditions)

    def count_special_view(self, view: str) -> int:
        """Number of non-deleted items in Untagged / Uncategorized virtual views."""
        if view == "untagged":
            return sum(1 for it in self.items if not it.is_deleted and not it.tags)
        if view == "uncategorized":
            return sum(1 for it in self.items if not it.is_deleted and not it.folders)
        raise ValueError(f"unknown special view: {view}")

    def _duration_skip_key(self) -> str:
        try:
            return str(self.root.resolve())
        except OSError:
            return str(self.root)

    def _load_duration_skips(self) -> set[str]:
        try:
            raw = json.loads(_DURATION_SKIP_STATE.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError, TypeError):
            return set()
        if not isinstance(raw, dict):
            return set()
        entry = raw.get(self._duration_skip_key())
        if not isinstance(entry, dict):
            return set()
        return {str(k) for k, v in entry.items() if v}

    def _persist_duration_skip(self, item_id: str) -> None:
        key = self._duration_skip_key()
        try:
            _DURATION_SKIP_STATE.parent.mkdir(parents=True, exist_ok=True)
            try:
                raw = json.loads(_DURATION_SKIP_STATE.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError, TypeError):
                raw = {}
            if not isinstance(raw, dict):
                raw = {}
            bucket = raw.get(key)
            if not isinstance(bucket, dict):
                bucket = {}
            bucket[item_id] = {"skipped_at": time.time()}
            raw[key] = bucket
            _DURATION_SKIP_STATE.write_text(
                json.dumps(raw, indent=2, sort_keys=True) + "\n",
                encoding="utf-8",
            )
        except OSError:
            pass

    def _duration_probe_eligible(
        self, item_id: str, *, now_mono: float, skipped: set[str]
    ) -> bool:
        if item_id in skipped:
            return False
        state = self._duration_probe_failures.get(item_id)
        if state is None:
            return True
        _count, next_ok = state
        return now_mono >= next_ok

    def _record_duration_probe_failure(self, item_id: str, *, now_mono: float) -> None:
        count, _ = self._duration_probe_failures.get(item_id, (0, 0.0))
        count += 1
        if count >= DURATION_PROBE_MAX_FAILURES:
            self._duration_probe_failures[item_id] = (count, float("inf"))
            self._persist_duration_skip(item_id)
            return
        backoff = DURATION_PROBE_BASE_BACKOFF_S * (2 ** (count - 1))
        self._duration_probe_failures[item_id] = (count, now_mono + backoff)

    def _clear_duration_probe_failure(self, item_id: str) -> None:
        self._duration_probe_failures.pop(item_id, None)

    def backfill_missing_durations(
        self,
        *,
        limit: int | None = DURATION_BACKFILL_LIMIT,
        time_budget_s: float | None = DURATION_BACKFILL_TIME_BUDGET_S,
        probe_fn: Callable[[Path], tuple[int, int, float]] | None = None,
        monotonic: Callable[[], float] | None = None,
        lock_hold_times: list[float] | None = None,
        cancelled: Callable[[], bool] | None = None,
    ) -> DurationBackfillBatch:
        """ffprobe audio/video items that have no duration; write onto disk.

        Probing runs **outside** the shared library write lock. The lock is
        taken only for a short metadata-write batch with per-item revalidation.

        Does not bump Eagle modificationTime. Bounded by ``limit`` and
        ``time_budget_s`` so callers can resume across passes. Repeated probe
        failures use in-process backoff, then a durable skip list.
        """
        from import_media import _video_meta
        from write import WriteError, write_item_duration, write_session

        probe = probe_fn or _video_meta
        now_mono = (monotonic or time.monotonic)()
        skipped = self._load_duration_skips()

        with self._lock:
            candidates = [
                it
                for it in self.items
                if not it.is_deleted
                and (it.is_video or it.is_audio)
                and not it.duration
                and it.item_dir is not None
                and it.path.is_file()
                and self._duration_probe_eligible(
                    it.id, now_mono=now_mono, skipped=skipped
                )
            ]

        if not candidates:
            return DurationBackfillBatch(written=[], probed=0, remaining=0)

        to_probe = candidates if limit is None else candidates[: max(0, int(limit))]
        probed_ok: list[tuple[str, Path, Path, float]] = []
        probed = 0
        deadline = (
            None
            if time_budget_s is None
            else now_mono + max(0.0, float(time_budget_s))
        )

        for it in to_probe:
            if cancelled is not None and cancelled():
                break
            if deadline is not None and (monotonic or time.monotonic)() >= deadline:
                break
            probed += 1
            try:
                _w, _h, duration = probe(it.path)
            except Exception:  # noqa: BLE001
                duration = 0.0
            if duration <= 0:
                self._record_duration_probe_failure(
                    it.id, now_mono=(monotonic or time.monotonic)()
                )
                continue
            probed_ok.append((it.id, it.item_dir, it.path, float(duration)))

        written: list[tuple[str, float]] = []
        # Finish a short write batch for probes already done, even if cancelled.
        if probed_ok:
            hold_start = (monotonic or time.monotonic)()
            try:
                with write_session(self.root):
                    for item_id, item_dir, path, duration in probed_ok:
                        current = self.items_by_id.get(item_id)
                        if current is None or current.is_deleted:
                            continue
                        if current.duration:
                            self._clear_duration_probe_failure(item_id)
                            continue
                        if current.item_dir != item_dir or current.path != path:
                            continue
                        if not item_dir.is_dir() or not path.is_file():
                            continue
                        try:
                            write_item_duration(item_dir, duration)
                        except WriteError:
                            self._record_duration_probe_failure(
                                item_id,
                                now_mono=(monotonic or time.monotonic)(),
                            )
                            continue
                        current.duration = duration
                        self._clear_duration_probe_failure(item_id)
                        written.append((item_id, duration))
            except WriteError:
                pass
            if lock_hold_times is not None:
                lock_hold_times.append((monotonic or time.monotonic)() - hold_start)

        # Recompute remaining eligible after this pass (backoff/skips applied).
        now_after = (monotonic or time.monotonic)()
        skipped_after = self._load_duration_skips()
        with self._lock:
            remaining = sum(
                1
                for it in self.items
                if not it.is_deleted
                and (it.is_video or it.is_audio)
                and not it.duration
                and it.item_dir is not None
                and it.path.is_file()
                and self._duration_probe_eligible(
                    it.id, now_mono=now_after, skipped=skipped_after
                )
            )
        if written:
            self._sync_catalog_items(
                it for iid, _dur in written if (it := self.items_by_id.get(iid)) is not None
            )
        return DurationBackfillBatch(
            written=written, probed=probed, remaining=remaining
        )

    def items_in_set(self, tag: str) -> list[Item]:
        """Non-deleted items that carry this set: tag."""
        from sets import items_with_set_tag

        return items_with_set_tag(self.items, tag)

    # ── Writes (tags, ratings) ────────────────────────────────────────

    def _invalidate_caches(self) -> None:
        with self._lock:
            self._clear_derived_caches()

    def _refresh_item_derived(self, item: Item) -> None:
        item.tags = canonicalize_tags(item.tags)
        item.tag_set = frozenset(item.tags)
        item.folder_set = frozenset(item.folders)
        item.name_lower = item.name.lower()
        item.ext_lower = item.ext.lower()

    def all_tags(self, *, include_set: bool = True) -> list[str]:
        """Unique tags in first-seen order. ``include_set=False`` drops ``set:``."""
        if self._all_tags_cache is None or self._user_tags_cache is None:
            self._fill_tag_caches()
        cached = self._all_tags_cache if include_set else self._user_tags_cache
        return list(cached or [])

    def _fill_tag_caches(self) -> None:
        from sets import is_set_tag

        seen: set[str] = set()
        all_tags: list[str] = []
        user: list[str] = []
        for it in self.items:
            for t in it.tags:
                if t in seen:
                    continue
                seen.add(t)
                all_tags.append(t)
                if not is_set_tag(t):
                    user.append(t)
        for folder in self.folders_by_id.values():
            for t in folder.tags:
                if t in seen:
                    continue
                seen.add(t)
                all_tags.append(t)
                if not is_set_tag(t):
                    user.append(t)
        self._all_tags_cache = all_tags
        self._user_tags_cache = user

    def folder_ancestor_ids(self, folder_id: str) -> list[str]:
        """Root → … → folder_id (inclusive)."""
        chain: list[str] = []
        seen: set[str] = set()
        cur: str | None = folder_id
        while cur and cur not in seen:
            seen.add(cur)
            chain.append(cur)
            folder = self.folders_by_id.get(cur)
            cur = folder.parent_id if folder else None
        chain.reverse()
        return chain

    def auto_tags_for_folders(self, folder_ids: Iterable[str]) -> list[str]:
        """
        Eagle-style folder auto-tags for the given folders.

        Tags from each folder and its ancestors are merged (order preserved,
        de-duplicated). Nested auto-tag folders stack when an item is filed deep.
        """
        out: list[str] = []
        seen: set[str] = set()
        for fid in folder_ids:
            for aid in self.folder_ancestor_ids(fid):
                folder = self.folders_by_id.get(aid)
                if not folder:
                    continue
                for t in canonicalize_tags(folder.tags):
                    if t and t not in seen:
                        seen.add(t)
                        out.append(t)
        return out

    def create_folder(self, name: str) -> Folder:
        """Persist a category and refresh paths used by navigation and filing."""
        from write import create_folder_node, write_session

        with write_session(self.root):
            node = create_folder_node(self.root, name=name)
            self.reload_metadata_trees()
        return self.folders_by_id[node["id"]]

    def set_folder_auto_tags(self, folder_id: str, tags: list[str]) -> Folder:
        """Persist Eagle folder auto-tags into library metadata.json."""
        from write import WriteError, set_folder_auto_tags, write_session

        if folder_id not in self.folders_by_id:
            raise WriteError(f"Unknown folder id: {folder_id}")
        cleaned = canonicalize_tags(tags)
        with write_session(self.root):
            set_folder_auto_tags(self.root, folder_id, cleaned)
        with self._lock:
            folder = self.folders_by_id[folder_id]
            folder.tags = cleaned
            self._clear_derived_caches()
        return folder

    def create_smart_folder(
        self,
        name: str,
        *,
        conditions: list[dict[str, Any]],
        parent_id: str | None = None,
        description: str = "",
    ) -> SmartFolder:
        """Persist a new smart folder and reload folder trees."""
        from write import create_smart_folder_node, write_session

        with write_session(self.root):
            node = create_smart_folder_node(
                self.root,
                name=name,
                conditions=conditions,
                parent_id=parent_id,
                description=description,
            )
            self.reload_metadata_trees()
        return self.smart_folders_by_id[node["id"]]

    def update_smart_folder(
        self,
        smart_id: str,
        *,
        name: str | None = None,
        conditions: list[dict[str, Any]] | None = None,
        parent_id: str | None | object = ...,
        description: str | None = None,
    ) -> SmartFolder:
        """Update an existing smart folder and reload folder trees."""
        from write import update_smart_folder_node, write_session

        with write_session(self.root):
            update_smart_folder_node(
                self.root,
                smart_id,
                name=name,
                conditions=conditions,
                parent_id=parent_id,  # type: ignore[arg-type]
                description=description,
            )
            self.reload_metadata_trees()
        return self.smart_folders_by_id[smart_id]

    def delete_smart_folder(self, smart_id: str) -> int:
        """Delete a smart folder (and its descendants); return removed count."""
        from write import _count_smart_subtree, delete_smart_folder_node, write_session

        with write_session(self.root):
            removed = delete_smart_folder_node(self.root, smart_id)
            self.reload_metadata_trees()
        return _count_smart_subtree(removed) if isinstance(removed, dict) else 1

    def move_smart_folder(
        self,
        smart_id: str,
        *,
        target_id: str | None = None,
        place: str = "after",
    ) -> None:
        """Move a smart folder before/after *target_id* or first among roots."""
        from write import move_smart_folder_node, write_session

        with write_session(self.root):
            move_smart_folder_node(
                self.root,
                smart_id,
                target_id=target_id,
                place=place,
            )
            self.reload_metadata_trees()

    def set_items_deleted(
        self, item_ids: list[str], *, deleted: bool
    ) -> tuple[list[str], list[str]]:
        """
        Soft-delete or restore items (Eagle isDeleted / deletedTime).

        Returns (ok_ids, error messages). Files are not removed from disk.
        """
        from write import (
            WriteError,
            apply_deleted,
            batch_item_writes,
            load_item_metadata,
            save_item_metadata,
            write_session,
        )

        ok_ids: list[str] = []
        errors: list[str] = []
        if not item_ids:
            return ok_ids, errors
        try:
            with write_session(self.root), batch_item_writes(self.root) as updates:
                for iid in item_ids:
                    item = self.items_by_id.get(iid)
                    if item is None:
                        errors.append(f"{iid}: unknown")
                        continue
                    if item.item_dir is None or not item.item_dir.is_dir():
                        errors.append(f"{iid}: no item dir")
                        continue
                    if bool(item.is_deleted) == bool(deleted):
                        # Already in desired state — still count as ok for undo noop
                        ok_ids.append(iid)
                        continue
                    try:
                        data = load_item_metadata(item.item_dir)
                        apply_deleted(data, deleted)
                        save_item_metadata(
                            self.root, item.item_dir, data, mtime_updates=updates
                        )
                        item.is_deleted = deleted
                        item.modification_time = int(
                            data.get("modificationTime") or item.modification_time
                        )
                        self._refresh_item_derived(item)
                        ok_ids.append(iid)
                    except WriteError as exc:
                        errors.append(f"{iid}: {exc}")
                    except Exception as exc:  # noqa: BLE001
                        errors.append(f"{iid}: {exc}")
        except WriteError as exc:
            return [], [str(exc)]
        self._invalidate_caches()
        if ok_ids:
            self._sync_catalog_items(
                it for iid in ok_ids if (it := self.items_by_id.get(iid)) is not None
            )
        return ok_ids, errors

    def update_item(
        self,
        item_id: str,
        *,
        star: int | None | object = ...,  # type: ignore[assignment]
        annotation: str | None | object = ...,  # type: ignore[assignment]
        set_tags: list[str] | None = None,
        add_tags: list[str] | None = None,
        remove_tags: list[str] | None = None,
        set_folders: list[str] | None = None,
        add_folders: list[str] | None = None,
        remove_folders: list[str] | None = None,
    ) -> Item:
        """
        Persist rating, annotation, tag, and/or folder changes for one item.

        star: 1–5 to set, 0 or None to clear, omit (Ellipsis) to leave unchanged.
        annotation: text to set, empty string to clear, omit (Ellipsis) to leave unchanged.
        """
        from write import write_session

        with write_session(self.root):
            updated = self._update_item_unlocked(
                item_id, star=star, annotation=annotation,
                set_tags=set_tags, add_tags=add_tags, remove_tags=remove_tags,
                set_folders=set_folders, add_folders=add_folders,
                remove_folders=remove_folders,
            )
        self._sync_catalog_items([updated])
        return updated

    def rename_item(self, item_id: str, new_name: str) -> Item:
        """Rename the item stem. Media file and matching thumbnails move with it."""
        from write import WriteError, rename_item_media, write_session

        item = self.items_by_id.get(item_id)
        if item is None:
            raise WriteError(f"Unknown item id: {item_id}")
        if item.item_dir is None or not item.item_dir.is_dir():
            raise WriteError(f"No item directory for {item_id}")

        with write_session(self.root):
            cleaned, new_path, new_thumb = rename_item_media(
                self.root, item, new_name
            )

        item.name = cleaned
        item.path = new_path
        if new_thumb is not None:
            item.thumb = new_thumb
        item.modification_time = int(time.time() * 1000)
        self._refresh_item_derived(item)
        self._invalidate_caches()
        self._sync_catalog_items([item])
        return item

    def update_items_batch(
        self,
        item_ids: list[str],
        *,
        star: int | None | object = ...,  # type: ignore[assignment]
        annotation: str | None | object = ...,  # type: ignore[assignment]
        add_tags: list[str] | None = None,
        remove_tags: list[str] | None = None,
        add_folders: list[str] | None = None,
        remove_folders: list[str] | None = None,
        progress: Callable[[int, int], None] | None = None,
    ) -> tuple[int, list[str]]:
        """Apply a metadata delta; return (successful count, per-item errors).

        Unchanged items count as successful without being rewritten. ``progress``
        receives (attempted, total) on the calling thread and must not raise.
        """
        from write import WriteError, batch_item_writes, write_session

        ok = 0
        errors: list[str] = []
        updated_items: list[Item] = []
        # One lock for the whole batch
        try:
            with write_session(self.root), batch_item_writes(self.root) as updates:
                for done, iid in enumerate(item_ids, 1):
                    try:
                        # Nested session would re-lock; do inner write without new lock
                        updated_items.append(
                            self._update_item_unlocked(
                                iid,
                                star=star,
                                annotation=annotation,
                                add_tags=add_tags,
                                remove_tags=remove_tags,
                                add_folders=add_folders,
                                remove_folders=remove_folders,
                                mtime_updates=updates,
                            )
                        )
                        ok += 1
                    except WriteError as exc:
                        errors.append(f"{iid}: {exc}")
                    except Exception as exc:  # noqa: BLE001
                        errors.append(f"{iid}: {exc}")
                    if progress is not None:
                        progress(done, len(item_ids))
        except WriteError as exc:
            return 0, [str(exc)]
        if updated_items:
            self._sync_catalog_items(updated_items)
        return ok, errors

    def import_inbox(
        self,
        inbox: Path | str | None = None,
        *,
        folder_ids: list[str] | None = None,
        tags: list[str] | None = None,
        move_source: bool = True,
    ) -> list:
        """Import all media from inbox into this library; reload new items into memory."""
        from import_media import import_inbox as _import_inbox

        dest = Path(inbox).expanduser() if inbox else inbox_path()
        results = _import_inbox(
            self.root,
            dest,
            folder_ids=folder_ids,
            tags=tags,
            move_source=move_source,
        )
        for r in results:
            if getattr(r, "ok", False) and getattr(r, "item_id", None) and not getattr(r, "reused", False):
                self.ingest_imported(r.item_id)
        return results

    def _update_item_unlocked(
        self,
        item_id: str,
        *,
        star: int | None | object = ...,
        annotation: str | None | object = ...,
        set_tags: list[str] | None = None,
        add_tags: list[str] | None = None,
        remove_tags: list[str] | None = None,
        set_folders: list[str] | None = None,
        add_folders: list[str] | None = None,
        remove_folders: list[str] | None = None,
        mtime_updates: dict[str, int] | None = None,
    ) -> Item:
        from write import (
            WriteError,
            apply_annotation,
            apply_folders,
            apply_star,
            apply_tags,
            load_item_metadata,
            save_item_metadata,
        )

        item = self.items_by_id.get(item_id)
        if item is None:
            raise WriteError(f"Unknown item id: {item_id}")
        if item.item_dir is None or not item.item_dir.is_dir():
            raise WriteError(f"No item directory for {item_id}")

        data = load_item_metadata(item.item_dir)
        original = data.copy()
        if star is not ...:
            apply_star(data, None if star in (0, None) else int(star))  # type: ignore[arg-type]
        if annotation is not ...:
            apply_annotation(data, "" if annotation is None else str(annotation))
        if set_tags is not None or add_tags is not None or remove_tags is not None:
            apply_tags(
                data,
                set_tags=set_tags,
                add_tags=add_tags,
                remove_tags=remove_tags,
            )
        if (
            set_folders is not None
            or add_folders is not None
            or remove_folders is not None
        ):
            before = set(data.get("folders") or [])
            apply_folders(
                data,
                set_folders=set_folders,
                add_folders=add_folders,
                remove_folders=remove_folders,
            )
            after = set(data.get("folders") or [])
            added = after - before
            if added:
                auto = self.auto_tags_for_folders(added)
                if auto:
                    apply_tags(data, add_tags=auto)
        if data != original:
            save_item_metadata(
                self.root, item.item_dir, data, mtime_updates=mtime_updates
            )

        with self._lock:
            if star is not ...:
                item.star = None if star in (0, None) else int(star)  # type: ignore[arg-type]
            if annotation is not ...:
                item.annotation = str(data.get("annotation") or "")
            if (
                set_tags is not None
                or add_tags is not None
                or remove_tags is not None
                or set_folders is not None
                or add_folders is not None
            ):
                item.tags = list(data.get("tags") or [])
            if (
                set_folders is not None
                or add_folders is not None
                or remove_folders is not None
            ):
                item.folders = list(data.get("folders") or [])
            item.modification_time = int(data.get("modificationTime") or item.modification_time)
            self._refresh_item_derived(item)
            self._clear_derived_caches()
        return item


def open_library(
    spec: Path | str | None = None,
    *,
    token: str | None = None,
    cache_dir: Path | str | None = None,
    cache_bytes: int | None = None,
) -> EagleLibrary:
    """Open a local EagleLibrary, RemoteEagleLibrary, or S3EagleLibrary from *spec*.

    When *spec* is None, consults ``EAGLE_LIBRARY`` and ``config.toml``
    (via :func:`config.load_settings`).
    """
    from config import load_settings

    settings = load_settings()
    chosen: str | Path = spec if spec is not None else settings.library_spec
    if is_s3_library_spec(chosen):
        from s3_client import S3Config, parse_s3_uri
        from s3_library import S3EagleLibrary

        bucket, prefix = parse_s3_uri(str(chosen))
        endpoint = settings.s3_endpoint or f"https://s3.{settings.s3_region}.backblazeb2.com"
        s3_cfg = S3Config(
            endpoint_url=endpoint,
            bucket=bucket,
            prefix=prefix,
            region=settings.s3_region,
            access_key=settings.s3_access_key or "",
            secret_key=settings.s3_secret_key or "",
            path_style=settings.s3_path_style,
        )
        return S3EagleLibrary(
            s3_cfg,
            cache_dir=cache_dir if cache_dir is not None else settings.s3_cache_dir,
            cache_bytes=(
                cache_bytes
                if cache_bytes is not None
                else settings.s3_cache_mb * 1024 * 1024
            ),
            thumb_cache_bytes=settings.s3_thumb_cache_mb * 1024 * 1024,
        )
    if is_remote_library_spec(chosen):
        from remote_library import RemoteEagleLibrary

        return RemoteEagleLibrary(
            str(chosen),
            token=token if token is not None else settings.remote_token,
            cache_dir=cache_dir if cache_dir is not None else settings.remote_cache_dir,
            cache_bytes=(
                cache_bytes
                if cache_bytes is not None
                else settings.remote_cache_mb * 1024 * 1024
            ),
        )
    from eagle_catalog import catalog_enabled

    return EagleLibrary(chosen, use_catalog=catalog_enabled())
