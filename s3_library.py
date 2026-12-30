"""Serverless S3 / Backblaze B2 backend for Eagle Browse.

Decouples Ginger, Jack, and Eric into identical peer clients backed by a single
S3-compatible bucket (Backblaze B2, Cloudflare R2, AWS S3, or MinIO):

  - ``media/<id>/<filename>``                immutable original media (HTTP Range)
  - ``thumbs/<id>.<ext>``                    immutable thumbnails
  - ``catalog/latest.json``                  pointer to newest compacted snapshot
  - ``catalog/snapshot-<id>.json.gz``        gzipped full catalog snapshot
  - ``events/<ts_ms>-<rand>-<client>.json``  append-only immutable mutation events

Each machine maintains a local SQLite catalog replica plus independent bounded
LRU caches for thumbnails and originals under ``~/.cache/eagle-browse/s3/``.
"""

from __future__ import annotations

import concurrent.futures
import gzip
import hashlib
import json
import mimetypes
import os
import re
import secrets
import shutil
import socket
import sqlite3
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from import_media import (
    ImportResult,
    _file_times_ms,
    _image_size,
    _make_audio_thumbnail,
    _make_image_thumbnail,
    _make_video_thumbnail,
    _media_kind,
    _video_meta,
    check_media_complete,
    file_content_hash,
    media_ext,
    new_eagle_id,
)
from library import (
    DurationBackfillBatch,
    EagleLibrary,
    ExternalChanges,
    Folder,
    Item,
    SmartFolder,
    _is_thumbnail,
    _parse_folders,
    _parse_smart_folders,
)
from remote_library import _MIME_TO_EXT, _SAFE_SEGMENT_RE, _safe_filename
from remote_protocol import (
    deserialize_folders,
    deserialize_smart_folders,
    serialize_folders,
    serialize_smart_folders,
)
from s3_client import (
    S3Client,
    S3Config,
    S3Error,
    S3NotFound,
    S3PreconditionFailed,
)
from write import (
    WriteError,
    _find_smart_in_tree,
    _smart_descendant_ids,
    _smart_folder_roots,
    _smart_parent_id,
    apply_annotation,
    apply_deleted,
    apply_folders,
    apply_star,
    apply_tags,
    canonicalize_tags,
    folder_auto_tags_from_metadata,
    new_library_id,
    sanitize_item_name,
)

DEFAULT_S3_CACHE_MB = 10240  # 10 GiB originals LRU cache per host
DEFAULT_S3_THUMB_CACHE_MB = 2048  # 2 GiB thumbnails LRU cache per host
DEFAULT_COMPACT_THRESHOLD = 250
_CLOCK_SKEW_LOOKBACK_MS = 60_000
_LOCAL_DB_SCHEMA = 1

_EXTRA_MIME: dict[str, str] = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
    ".avif": "image/avif",
    ".bmp": "image/bmp",
    ".svg": "image/svg+xml",
    ".mp4": "video/mp4",
    ".m4v": "video/mp4",
    ".mov": "video/quicktime",
    ".webm": "video/webm",
    ".mkv": "video/x-matroska",
    ".avi": "video/x-msvideo",
    ".mp3": "audio/mpeg",
    ".wav": "audio/wav",
    ".flac": "audio/flac",
    ".m4a": "audio/mp4",
    ".aac": "audio/aac",
    ".ogg": "audio/ogg",
}


def _guess_mime(path: Path | str) -> str:
    ext = Path(path).suffix.lower()
    if ext in _EXTRA_MIME:
        return _EXTRA_MIME[ext]
    guessed, _ = mimetypes.guess_type(str(path))
    return guessed or "application/octet-stream"


def _file_sha256(path: Path, *, chunk: int = 1024 * 1024) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            buf = fh.read(chunk)
            if not buf:
                break
            h.update(buf)
    return h.hexdigest()


def _now_ms() -> int:
    return int(time.time() * 1000)


def _client_slug() -> str:
    raw = os.environ.get("EAGLE_CLIENT_ID") or socket.gethostname() or "client"
    cleaned = _SAFE_SEGMENT_RE.sub("-", raw.lower()).strip("-")
    return (cleaned or "client")[:24]


def _default_s3_cache_root() -> Path:
    xdg = os.environ.get("XDG_CACHE_HOME")
    base = Path(xdg).expanduser() if xdg else Path.home() / ".cache"
    return base / "eagle-browse" / "s3"


def _bucket_slug(cfg: S3Config) -> str:
    ident = f"{cfg.endpoint_url.rstrip('/')}/{cfg.bucket}/{cfg.prefix.strip('/')}"
    digest = hashlib.sha256(ident.encode("utf-8")).hexdigest()[:10]
    safe_bucket = _SAFE_SEGMENT_RE.sub("_", cfg.bucket).strip("_") or "bucket"
    return f"{safe_bucket}-{digest}"


@dataclass(slots=True)
class CloudRecord:
    """Cloud storage metadata kept per item alongside EagleLibrary.Item."""

    media_key: str = ""
    thumb_key: str = ""
    sha256: str = ""
    marks: dict[str, float] = field(default_factory=dict)


class _BoundedDirCache:
    """Thread-safe, byte-bounded LRU cache for one directory (thumbs or media)."""

    def __init__(self, directory: Path, *, max_bytes: int) -> None:
        self.directory = Path(directory).expanduser()
        self.max_bytes = max(4 * 1024 * 1024, int(max_bytes))
        self._locks_guard = threading.Lock()
        self._locks: dict[str, threading.Lock] = {}
        self._evict_lock = threading.Lock()
        self._bytes_since_evict = 0

    def _lock_for(self, key: str) -> threading.Lock:
        with self._locks_guard:
            lk = self._locks.get(key)
            if lk is None:
                lk = threading.Lock()
                self._locks[key] = lk
            return lk

    def _touch(self, path: Path) -> None:
        try:
            os.utime(path, None)
        except OSError:
            pass

    def find(self, filename: str) -> Path | None:
        target = self.directory / filename
        if target.is_file():
            self._touch(target)
            return target
        return None

    def get_or_fetch(
        self,
        key: str,
        filename: str,
        fetcher: Callable[[Path], str | None],
    ) -> Path | None:
        hit = self.find(filename)
        if hit is not None:
            return hit
        with self._lock_for(key):
            hit = self.find(filename)
            if hit is not None:
                return hit
            self.directory.mkdir(parents=True, exist_ok=True)
            target = self.directory / filename
            tmp = self.directory / f".tmp.{os.getpid()}.{threading.get_ident()}.{secrets.token_hex(4)}"
            try:
                ctype = fetcher(tmp)
                if ctype is None or not tmp.is_file():
                    tmp.unlink(missing_ok=True)
                    return None
                size = tmp.stat().st_size
                os.replace(tmp, target)
            except Exception:
                tmp.unlink(missing_ok=True)
                raise
        self._maybe_evict(size)
        return target

    def seed(self, key: str, filename: str, src: Path) -> Path | None:
        """Copy *src* into the cache so the local host already has a warm copy."""
        if not src.is_file():
            return None
        with self._lock_for(key):
            self.directory.mkdir(parents=True, exist_ok=True)
            target = self.directory / filename
            tmp = self.directory / f".tmp.{os.getpid()}.{threading.get_ident()}.{secrets.token_hex(4)}"
            try:
                shutil.copy2(src, tmp)
                size = tmp.stat().st_size
                os.replace(tmp, target)
            except OSError:
                tmp.unlink(missing_ok=True)
                return None
        self._maybe_evict(size)
        return target

    def _maybe_evict(self, added_bytes: int) -> None:
        with self._evict_lock:
            self._bytes_since_evict += max(0, int(added_bytes))
            threshold = max(2 * 1024 * 1024, self.max_bytes // 16)
            if self._bytes_since_evict < threshold:
                return
            self._bytes_since_evict = 0
        self.evict_to_budget()

    def evict_to_budget(self) -> int:
        with self._evict_lock:
            if not self.directory.is_dir():
                return 0
            entries: list[tuple[float, int, Path]] = []
            total = 0
            try:
                with os.scandir(self.directory) as it:
                    for entry in it:
                        if entry.name.startswith(".tmp."):
                            continue
                        try:
                            st = entry.stat(follow_symlinks=False)
                        except OSError:
                            continue
                        if not os.path.isfile(entry.path):
                            continue
                        entries.append((st.st_mtime, st.st_size, Path(entry.path)))
                        total += st.st_size
            except OSError:
                return 0

            if total <= self.max_bytes:
                return 0
            target = int(self.max_bytes * 0.85)
            entries.sort(key=lambda row: row[0])  # oldest mtime first (LRU)
            removed = 0
            for _, size, path in entries:
                if total <= target:
                    break
                try:
                    path.unlink()
                    total -= size
                    removed += 1
                except OSError:
                    continue
            return removed

    def stats(self) -> tuple[int, int]:
        """Return ``(file_count, total_bytes)`` currently stored on disk."""
        if not self.directory.is_dir():
            return 0, 0
        count = 0
        total = 0
        try:
            with os.scandir(self.directory) as it:
                for entry in it:
                    if entry.name.startswith(".tmp."):
                        continue
                    try:
                        st = entry.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    if os.path.isfile(entry.path):
                        count += 1
                        total += st.st_size
        except OSError:
            pass
        return count, total

    def clear(self) -> int:
        with self._evict_lock:
            if not self.directory.is_dir():
                return 0
            removed = 0
            for p in list(self.directory.iterdir()):
                if p.is_file():
                    try:
                        p.unlink()
                        removed += 1
                    except OSError:
                        pass
            return removed


class S3LocalCache:
    """Separate bounded LRU disk caches for thumbnails and original media."""

    def __init__(
        self,
        root: Path,
        *,
        media_max_bytes: int = DEFAULT_S3_CACHE_MB * 1024 * 1024,
        thumb_max_bytes: int = DEFAULT_S3_THUMB_CACHE_MB * 1024 * 1024,
    ) -> None:
        self.root = Path(root).expanduser()
        self.root.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.root, 0o700)
        except OSError:
            pass
        self.thumbs = _BoundedDirCache(self.root / "thumbs", max_bytes=thumb_max_bytes)
        self.media = _BoundedDirCache(self.root / "media", max_bytes=media_max_bytes)
        self.db_path = self.root / "catalog-v1.sqlite3"

    def thumb_filename(self, item: Item, thumb_key: str) -> str:
        safe_id = _SAFE_SEGMENT_RE.sub("_", item.id)
        ext = Path(thumb_key).suffix.lower() or ".png"
        if ext not in _MIME_TO_EXT.values():
            ext = ".png"
        return f"{safe_id}_{int(item.modification_time or 0)}{ext}"

    def media_filename(self, item: Item, media_key: str) -> str:
        safe_id = _SAFE_SEGMENT_RE.sub("_", item.id)
        base_name = Path(media_key).name if media_key else item.display_name
        clean_name = _safe_filename(base_name, f"{safe_id}.bin")
        return f"{safe_id}_{clean_name}"

    def stats(self) -> dict[str, Any]:
        tc, tb = self.thumbs.stats()
        mc, mb = self.media.stats()
        return {
            "root": str(self.root),
            "thumbs_files": tc,
            "thumbs_bytes": tb,
            "thumbs_budget_bytes": self.thumbs.max_bytes,
            "media_files": mc,
            "media_bytes": mb,
            "media_budget_bytes": self.media.max_bytes,
            "db_bytes": self.db_path.stat().st_size if self.db_path.is_file() else 0,
        }


# ── Local SQLite replica ──────────────────────────────────────────────


def _open_state_db(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    is_new = not path.exists()
    conn = sqlite3.connect(str(path), timeout=30.0)
    if is_new:
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS meta (
            k TEXT PRIMARY KEY,
            v TEXT NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS items (
            item_id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            ext TEXT NOT NULL,
            tags_json TEXT NOT NULL,
            folders_json TEXT NOT NULL,
            is_deleted INTEGER NOT NULL,
            size INTEGER NOT NULL,
            width INTEGER NOT NULL,
            height INTEGER NOT NULL,
            annotation TEXT NOT NULL,
            modification_time INTEGER NOT NULL,
            btime INTEGER NOT NULL,
            created_time INTEGER NOT NULL,
            star INTEGER,
            duration REAL,
            media_key TEXT NOT NULL,
            thumb_key TEXT NOT NULL,
            sha256 TEXT NOT NULL,
            marks_json TEXT NOT NULL
        )
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_items_size ON items(size)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_items_sha256 ON items(sha256)")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS applied_events (
            event_key TEXT PRIMARY KEY,
            applied_ms INTEGER NOT NULL
        )
        """
    )
    conn.execute(
        "INSERT OR REPLACE INTO meta(k, v) VALUES('schema_version', ?)",
        (str(_LOCAL_DB_SCHEMA),),
    )
    conn.commit()
    return conn


def _item_to_cloud_dict(item: Item, rec: CloudRecord) -> dict[str, Any]:
    return {
        "id": item.id,
        "name": item.name,
        "ext": item.ext,
        "tags": list(item.tags),
        "folders": list(item.folders),
        "is_deleted": bool(item.is_deleted),
        "size": int(item.size or 0),
        "width": int(item.width or 0),
        "height": int(item.height or 0),
        "annotation": str(item.annotation or ""),
        "modification_time": int(item.modification_time or 0),
        "btime": int(item.btime or 0),
        "created_time": int(item.created_time or 0),
        "star": item.star,
        "duration": item.duration,
        "media_key": rec.media_key,
        "thumb_key": rec.thumb_key,
        "sha256": rec.sha256,
        "marks": dict(rec.marks) if rec.marks else {},
    }


def _cloud_dict_to_item(raw: dict[str, Any]) -> tuple[Item, CloudRecord]:
    item_id = str(raw["id"])
    name = str(raw.get("name") or item_id)
    ext = str(raw.get("ext") or "").lstrip(".")
    tags = canonicalize_tags(raw.get("tags") or [])
    folders = [str(f) for f in (raw.get("folders") or []) if f]
    star_raw = raw.get("star")
    try:
        star = int(star_raw) if star_raw not in (None, 0) else None
    except (TypeError, ValueError):
        star = None
    dur_raw = raw.get("duration")
    try:
        duration = float(dur_raw) if dur_raw is not None else None
    except (TypeError, ValueError):
        duration = None

    media_key = str(raw.get("media_key") or "")
    thumb_key = str(raw.get("thumb_key") or "")
    sha256 = str(raw.get("sha256") or "")
    raw_marks = raw.get("marks") or {}
    marks: dict[str, float] = {}
    if isinstance(raw_marks, dict):
        for mk in ("in", "out"):
            val = raw_marks.get(mk)
            if val is not None:
                try:
                    marks[mk] = float(val)
                except (TypeError, ValueError):
                    pass

    display = f"{name}.{ext}" if ext else name
    remote_path = media_key or display
    has_media = bool(media_key) and not _is_thumbnail(media_key)
    has_thumb = bool(thumb_key) or (has_media and ext.lower() in {
        "png", "jpg", "jpeg", "webp", "gif", "bmp", "avif"
    })
    item = Item(
        id=item_id,
        name=name,
        ext=ext,
        tags=tags,
        folders=folders,
        path=Path(remote_path),
        thumb=None,
        is_deleted=bool(raw.get("is_deleted", False)),
        size=int(raw.get("size") or 0),
        width=int(raw.get("width") or 0),
        height=int(raw.get("height") or 0),
        annotation=str(raw.get("annotation") or ""),
        modification_time=int(raw.get("modification_time") or 0),
        btime=int(raw.get("btime") or 0),
        created_time=int(raw.get("created_time") or 0),
        star=star,
        duration=duration,
        item_dir=None,
        tag_set=frozenset(tags),
        folder_set=frozenset(folders),
        name_lower=name.lower(),
        ext_lower=ext.lower(),
        is_remote=True,
        remote_path=remote_path,
        remote_has_thumb=has_thumb,
        remote_has_media=has_media,
    )
    return item, CloudRecord(
        media_key=media_key,
        thumb_key=thumb_key,
        sha256=sha256,
        marks=marks,
    )


def _event_ts_from_key(rel_key: str) -> int | None:
    name = rel_key.rsplit("/", 1)[-1]
    prefix = name.split("-", 1)[0]
    if prefix.isdigit():
        return int(prefix)
    return None


def _sort_items_newest(items: list[Item]) -> None:
    now_ms = _now_ms()

    def _key(i: Item) -> int:
        t = int(i.btime or 0)
        if t <= 0 or t > now_ms + 60_000:
            t = int(i.modification_time or 0)
        return t

    items.sort(key=_key, reverse=True)


# ── Pure in-memory folder / smart-folder tree mutations ───────────────


def _find_folder_dict(roots: list[dict[str, Any]], folder_id: str) -> dict[str, Any] | None:
    for node in roots:
        if not isinstance(node, dict):
            continue
        if str(node.get("id") or "") == folder_id:
            return node
        found = _find_folder_dict(node.get("children") or [], folder_id)
        if found is not None:
            return found
    return None


def _apply_folder_create(
    raw_folders: list[dict[str, Any]], *, folder_id: str, name: str, when_ms: int
) -> bool:
    clean = name.strip()
    if not clean:
        return False
    if _find_folder_dict(raw_folders, folder_id) is not None:
        return False
    lower = clean.casefold()
    for node in raw_folders:
        if isinstance(node, dict) and str(node.get("name") or "").strip().casefold() == lower:
            return False
    raw_folders.append(
        {
            "id": folder_id,
            "name": clean,
            "description": "",
            "children": [],
            "modificationTime": when_ms,
            "tags": [],
        }
    )
    return True


def _apply_folder_auto_tags(
    raw_folders: list[dict[str, Any]], *, folder_id: str, tags: list[str], when_ms: int
) -> bool:
    node = _find_folder_dict(raw_folders, folder_id)
    if node is None:
        return False
    node["tags"] = canonicalize_tags(tags)
    node["modificationTime"] = when_ms
    return True


def _find_smart_node(roots: list[Any], smart_id: str) -> dict[str, Any] | None:
    """Return the raw smart-folder dict for *smart_id* (unwrapping ``_find_smart_in_tree``)."""
    found = _find_smart_in_tree(roots, smart_id)
    return found[0] if found is not None else None


def _apply_smart_create(
    raw_smart: list[dict[str, Any]],
    *,
    smart_id: str,
    name: str,
    conditions: list[dict[str, Any]],
    parent_id: str | None,
    description: str,
    when_ms: int,
) -> bool:
    meta = {"smartFolders": raw_smart}
    if _find_smart_node(_smart_folder_roots(meta), smart_id) is not None:
        return False
    node: dict[str, Any] = {
        "id": smart_id,
        "name": name.strip(),
        "description": description.strip(),
        "modificationTime": when_ms,
        "conditions": list(conditions),
        "children": [],
    }
    if parent_id:
        parent = _find_smart_node(_smart_folder_roots(meta), parent_id)
        if parent is None:
            raw_smart.append(node)
        else:
            parent.setdefault("children", []).append(node)
    else:
        raw_smart.append(node)
    return True


def _apply_smart_update(
    raw_smart: list[dict[str, Any]],
    *,
    smart_id: str,
    name: str | None = None,
    conditions: list[dict[str, Any]] | None = None,
    parent_id: str | None | object = ...,
    description: str | None = None,
    when_ms: int = 0,
) -> bool:
    meta = {"smartFolders": raw_smart}
    roots = _smart_folder_roots(meta)
    node = _find_smart_node(roots, smart_id)
    if node is None:
        return False
    if name is not None:
        node["name"] = name.strip()
    if conditions is not None:
        node["conditions"] = list(conditions)
    if description is not None:
        node["description"] = description.strip()
    if parent_id is not ...:
        cur_parent = _smart_parent_id(roots, smart_id)
        new_parent = parent_id or None
        if new_parent != cur_parent:
            if new_parent and (new_parent == smart_id or new_parent in _smart_descendant_ids(node)):
                return False
            # detach
            if cur_parent is None:
                roots[:] = [n for n in roots if isinstance(n, dict) and n.get("id") != smart_id]
            else:
                old_p = _find_smart_node(roots, str(cur_parent))
                if old_p is not None:
                    old_p["children"] = [
                        n for n in (old_p.get("children") or [])
                        if isinstance(n, dict) and n.get("id") != smart_id
                    ]
            # attach
            if new_parent is None:
                roots.append(node)
            else:
                new_p = _find_smart_node(roots, str(new_parent))
                if new_p is not None:
                    new_p.setdefault("children", []).append(node)
                else:
                    roots.append(node)
    if when_ms:
        node["modificationTime"] = when_ms
    return True


def _apply_smart_delete(raw_smart: list[dict[str, Any]], *, smart_id: str) -> int:
    meta = {"smartFolders": raw_smart}
    roots = _smart_folder_roots(meta)
    node = _find_smart_node(roots, smart_id)
    if node is None:
        return 0
    removed = 1 + len(_smart_descendant_ids(node))
    parent = _smart_parent_id(roots, smart_id)
    if parent is None:
        roots[:] = [n for n in roots if isinstance(n, dict) and n.get("id") != smart_id]
    else:
        p = _find_smart_node(roots, str(parent))
        if p is not None:
            p["children"] = [
                n for n in (p.get("children") or [])
                if isinstance(n, dict) and n.get("id") != smart_id
            ]
    return removed


def _apply_smart_move(
    raw_smart: list[dict[str, Any]],
    *,
    smart_id: str,
    target_id: str | None,
    place: str,
) -> bool:
    meta = {"smartFolders": raw_smart}
    roots = _smart_folder_roots(meta)
    node = _find_smart_node(roots, smart_id)
    if node is None:
        return False
    if target_id and (target_id == smart_id or target_id in _smart_descendant_ids(node)):
        return False

    # detach
    cur_parent = _smart_parent_id(roots, smart_id)
    if cur_parent is None:
        roots[:] = [n for n in roots if isinstance(n, dict) and n.get("id") != smart_id]
    else:
        old_p = _find_smart_node(roots, str(cur_parent))
        if old_p is not None:
            old_p["children"] = [
                n for n in (old_p.get("children") or [])
                if isinstance(n, dict) and n.get("id") != smart_id
            ]

    if target_id is None:
        if place == "before":
            roots.insert(0, node)
        else:
            roots.append(node)
        return True

    target = _find_smart_node(roots, target_id)
    if target is None:
        roots.append(node)
        return True
    if place == "into":
        target.setdefault("children", []).append(node)
        return True

    t_parent = _smart_parent_id(roots, target_id)
    parent_node = None if t_parent is None else _find_smart_node(roots, str(t_parent))
    siblings = roots if parent_node is None else parent_node.setdefault("children", [])
    idx = next(
        (i for i, n in enumerate(siblings) if isinstance(n, dict) and n.get("id") == target_id),
        len(siblings),
    )
    if place == "after":
        idx += 1
    siblings.insert(idx, node)
    return True


# ── S3EagleLibrary ────────────────────────────────────────────────────


class S3EagleLibrary(EagleLibrary):
    """Serverless S3 / Backblaze B2 EagleLibrary peer client.

    Supports full browsing, search, smart folders, metadata mutations,
    direct media import from any host, on-demand bounded LRU caching, and
    presigned URL video streaming.
    """

    is_remote: bool = True
    is_s3: bool = True
    supports_import: bool = True

    def __init__(
        self,
        s3_config: S3Config,
        *,
        cache_dir: Path | str | None = None,
        cache_bytes: int = DEFAULT_S3_CACHE_MB * 1024 * 1024,
        thumb_cache_bytes: int = DEFAULT_S3_THUMB_CACHE_MB * 1024 * 1024,
        compact_threshold: int = DEFAULT_COMPACT_THRESHOLD,
        client_id: str | None = None,
        client: S3Client | None = None,
    ) -> None:
        self.s3_config = s3_config
        self.s3 = client or S3Client(s3_config)
        uri = f"s3://{s3_config.bucket}/{s3_config.prefix.strip('/')}".rstrip("/")
        super().__init__(root=Path(uri))
        self.uri = uri
        self.library_name: str = s3_config.bucket
        self.client_id = client_id or _client_slug()
        self.compact_threshold = max(10, int(compact_threshold))
        self.snapshot_jump_threshold = 30
        self.event_fetch_workers = 8

        croot = (
            Path(cache_dir).expanduser()
            if cache_dir is not None
            else _default_s3_cache_root() / _bucket_slug(s3_config)
        )
        self.cache = S3LocalCache(
            croot,
            media_max_bytes=cache_bytes,
            thumb_max_bytes=thumb_cache_bytes,
        )

        self._cloud_records: dict[str, CloudRecord] = {}
        self._raw_folders: list[dict[str, Any]] = []
        self._raw_smart_folders: list[dict[str, Any]] = []
        self._last_event_key: str = ""
        self._snapshot_key: str = ""
        self._latest_etag: str = ""
        self._events_since_snapshot: int = 0
        self._applied_events: set[str] = set()
        self._sync_lock = threading.Lock()
        self._db_lock = threading.Lock()
        self.loaded_optimistically: bool = False

    def display_location(self) -> str:
        prefix = self.s3_config.prefix.strip("/")
        if prefix:
            return f"B2/S3: {self.s3_config.bucket}/{prefix}"
        return f"B2/S3: {self.s3_config.bucket}"

    # ── Bucket key helpers ────────────────────────────────────────────

    def _latest_key(self) -> str:
        return self.s3_config.full_key("catalog/latest.json")

    def _events_prefix(self) -> str:
        return self.s3_config.full_key("events/")

    def _media_key_for(self, item_id: str, filename: str) -> str:
        safe = _safe_filename(filename, f"{item_id}.bin")
        return self.s3_config.full_key(f"media/{item_id}/{safe}")

    def _thumb_key_for(self, item_id: str, ext: str) -> str:
        clean_ext = ext.lstrip(".").lower() or "png"
        return self.s3_config.full_key(f"thumbs/{item_id}.{clean_ext}")

    def _new_event_key(self, ts_ms: int) -> tuple[str, str]:
        rand = secrets.token_hex(5)
        event_id = f"{ts_ms:013d}-{rand}-{self.client_id}"
        rel = f"events/{event_id}.json"
        return event_id, self.s3_config.full_key(rel)

    # ── Local SQLite persistence ──────────────────────────────────────

    def _load_local_db(self) -> bool:
        """Load cached state from local SQLite. Returns True if populated."""
        if not self.cache.db_path.is_file():
            return False
        with self._db_lock:
            conn = _open_state_db(self.cache.db_path)
            try:
                meta = dict(conn.execute("SELECT k, v FROM meta").fetchall())
                if "initialized" not in meta:
                    return False
                rows = conn.execute(
                    """
                    SELECT item_id, name, ext, tags_json, folders_json, is_deleted,
                           size, width, height, annotation, modification_time,
                           btime, created_time, star, duration,
                           media_key, thumb_key, sha256, marks_json
                    FROM items
                    """
                ).fetchall()
                applied = {
                    r[0] for r in conn.execute("SELECT event_key FROM applied_events").fetchall()
                }
            finally:
                conn.close()

        items: list[Item] = []
        items_by_id: dict[str, Item] = {}
        cloud_records: dict[str, CloudRecord] = {}
        for row in rows:
            raw = {
                "id": row[0],
                "name": row[1],
                "ext": row[2],
                "tags": json.loads(row[3] or "[]"),
                "folders": json.loads(row[4] or "[]"),
                "is_deleted": bool(row[5]),
                "size": row[6],
                "width": row[7],
                "height": row[8],
                "annotation": row[9],
                "modification_time": row[10],
                "btime": row[11],
                "created_time": row[12],
                "star": row[13],
                "duration": row[14],
                "media_key": row[15],
                "thumb_key": row[16],
                "sha256": row[17],
                "marks": json.loads(row[18] or "{}"),
            }
            it, rec = _cloud_dict_to_item(raw)
            items.append(it)
            items_by_id[it.id] = it
            cloud_records[it.id] = rec
        _sort_items_newest(items)

        raw_folders = json.loads(meta.get("folders_json") or "[]")
        raw_smart = json.loads(meta.get("smart_folders_json") or "[]")

        with self._lock:
            self.library_name = meta.get("library_name") or self.s3_config.bucket
            self._snapshot_key = meta.get("snapshot_key") or ""
            self._last_event_key = meta.get("last_event_key") or ""
            self._latest_etag = meta.get("latest_etag") or ""
            self._events_since_snapshot = int(meta.get("events_since_snapshot") or 0)
            self._applied_events = applied
            self._apply_trees_unlocked(raw_folders, raw_smart)
            self.items = items
            self.items_by_id = items_by_id
            self._cloud_records = cloud_records
            self._clear_derived_caches()
        return True

    def _save_full_local_db(self) -> None:
        with self._lock:
            items_copy = [
                (it, self._cloud_records.get(it.id, CloudRecord()))
                for it in self.items
            ]
            meta_pairs = {
                "initialized": "1",
                "library_name": self.library_name,
                "snapshot_key": self._snapshot_key,
                "last_event_key": self._last_event_key,
                "latest_etag": self._latest_etag,
                "events_since_snapshot": str(self._events_since_snapshot),
                "folders_json": json.dumps(self._raw_folders, ensure_ascii=False),
                "smart_folders_json": json.dumps(self._raw_smart_folders, ensure_ascii=False),
            }
            applied_copy = list(self._applied_events)

        now = _now_ms()
        with self._db_lock:
            conn = _open_state_db(self.cache.db_path)
            try:
                conn.execute("DELETE FROM items")
                conn.executemany(
                    """
                    INSERT INTO items (
                        item_id, name, ext, tags_json, folders_json, is_deleted,
                        size, width, height, annotation, modification_time,
                        btime, created_time, star, duration,
                        media_key, thumb_key, sha256, marks_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    [
                        (
                            it.id,
                            it.name,
                            it.ext,
                            json.dumps(it.tags, ensure_ascii=False),
                            json.dumps(it.folders, ensure_ascii=False),
                            1 if it.is_deleted else 0,
                            int(it.size or 0),
                            int(it.width or 0),
                            int(it.height or 0),
                            str(it.annotation or ""),
                            int(it.modification_time or 0),
                            int(it.btime or 0),
                            int(it.created_time or 0),
                            it.star,
                            it.duration,
                            rec.media_key,
                            rec.thumb_key,
                            rec.sha256,
                            json.dumps(rec.marks, ensure_ascii=False),
                        )
                        for it, rec in items_copy
                    ],
                )
                conn.execute("DELETE FROM applied_events")
                conn.executemany(
                    "INSERT OR IGNORE INTO applied_events(event_key, applied_ms) VALUES(?, ?)",
                    [(ek, now) for ek in applied_copy],
                )
                conn.executemany(
                    "INSERT OR REPLACE INTO meta(k, v) VALUES(?, ?)",
                    list(meta_pairs.items()),
                )
                conn.commit()
            finally:
                conn.close()

    def _persist_incremental(
        self,
        changed_ids: set[str],
        *,
        trees_changed: bool,
        new_event_keys: list[str],
        purged_ids: set[str] | None = None,
    ) -> None:
        with self._lock:
            rows = []
            for iid in changed_ids:
                it = self.items_by_id.get(iid)
                if it is None:
                    continue
                rec = self._cloud_records.get(iid, CloudRecord())
                rows.append(
                    (
                        it.id,
                        it.name,
                        it.ext,
                        json.dumps(it.tags, ensure_ascii=False),
                        json.dumps(it.folders, ensure_ascii=False),
                        1 if it.is_deleted else 0,
                        int(it.size or 0),
                        int(it.width or 0),
                        int(it.height or 0),
                        str(it.annotation or ""),
                        int(it.modification_time or 0),
                        int(it.btime or 0),
                        int(it.created_time or 0),
                        it.star,
                        it.duration,
                        rec.media_key,
                        rec.thumb_key,
                        rec.sha256,
                        json.dumps(rec.marks, ensure_ascii=False),
                    )
                )
            meta_updates: dict[str, str] = {
                "initialized": "1",
                "library_name": self.library_name,
                "snapshot_key": self._snapshot_key,
                "last_event_key": self._last_event_key,
                "latest_etag": self._latest_etag,
                "events_since_snapshot": str(self._events_since_snapshot),
            }
            if trees_changed:
                meta_updates["folders_json"] = json.dumps(self._raw_folders, ensure_ascii=False)
                meta_updates["smart_folders_json"] = json.dumps(
                    self._raw_smart_folders, ensure_ascii=False
                )

        now = _now_ms()
        purge_list = sorted(purged_ids) if purged_ids else []
        with self._db_lock:
            conn = _open_state_db(self.cache.db_path)
            try:
                if purge_list:
                    conn.executemany(
                        "DELETE FROM items WHERE item_id = ?",
                        [(iid,) for iid in purge_list],
                    )
                if rows:
                    conn.executemany(
                        """
                        INSERT OR REPLACE INTO items (
                            item_id, name, ext, tags_json, folders_json, is_deleted,
                            size, width, height, annotation, modification_time,
                            btime, created_time, star, duration,
                            media_key, thumb_key, sha256, marks_json
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        rows,
                    )
                if new_event_keys:
                    conn.executemany(
                        "INSERT OR IGNORE INTO applied_events(event_key, applied_ms) VALUES(?, ?)",
                        [(ek, now) for ek in new_event_keys],
                    )
                conn.executemany(
                    "INSERT OR REPLACE INTO meta(k, v) VALUES(?, ?)",
                    list(meta_updates.items()),
                )
                conn.commit()
            finally:
                conn.close()

    def _apply_trees_unlocked(
        self,
        raw_folders: list[dict[str, Any]] | None,
        raw_smart: list[dict[str, Any]] | None,
    ) -> None:
        if raw_folders is not None:
            self._raw_folders = list(raw_folders)
            self.folders, self.folders_by_id = deserialize_folders(self._raw_folders)
            self.folder_paths = {}
            self._build_folder_paths(self.folders, [])
        if raw_smart is not None:
            self._raw_smart_folders = list(raw_smart)
            self.smart_folders, self.smart_folders_by_id = deserialize_smart_folders(
                self._raw_smart_folders
            )
            self.smart_folder_paths = {}
            self._build_smart_folder_paths(self.smart_folders, [])

    # ── Snapshot & event sync ─────────────────────────────────────────

    def load(self, *, optimistic: bool = False) -> None:
        """Load catalog from local SQLite (fast) or remote B2/S3 snapshot + events."""
        if optimistic and self._load_local_db():
            self.loaded_optimistically = True
            return

        self.loaded_optimistically = False
        had_local = self._load_local_db()
        if had_local:
            # Fast delta catch-up against B2/S3
            self.refresh_changed_items()
            return

        # Cold start: pull compacted snapshot (if any) + replay tail events
        self._cold_load_from_s3()

    def _cold_load_from_s3(self) -> None:
        with self._sync_lock:
            latest_data: dict[str, Any] | None = None
            latest_etag = ""
            try:
                raw_latest, latest_etag = self.s3.get_bytes(self._latest_key())
                parsed = json.loads(raw_latest.decode("utf-8"))
                if isinstance(parsed, dict):
                    latest_data = parsed
            except S3NotFound:
                latest_data = None

            items: list[Item] = []
            items_by_id: dict[str, Item] = {}
            cloud_records: dict[str, CloudRecord] = {}
            raw_folders: list[dict[str, Any]] = []
            raw_smart: list[dict[str, Any]] = []
            snapshot_key = ""
            last_event_key = ""
            lib_name = self.s3_config.bucket

            if latest_data and latest_data.get("snapshot_key"):
                snapshot_key = str(latest_data["snapshot_key"])
                raw_snap, _ = self.s3.get_bytes(snapshot_key, timeout=max(self.s3_config.timeout_s, 60.0))
                if snapshot_key.endswith(".gz"):
                    raw_snap = gzip.decompress(raw_snap)
                snap = json.loads(raw_snap.decode("utf-8"))
                lib_name = str(snap.get("library_name") or latest_data.get("library_name") or lib_name)
                raw_folders = list(snap.get("folders") or [])
                raw_smart = list(snap.get("smart_folders") or [])
                last_event_key = str(snap.get("last_event_key") or latest_data.get("last_event_key") or "")
                for raw_it in snap.get("items") or []:
                    try:
                        it, rec = _cloud_dict_to_item(raw_it)
                    except (KeyError, TypeError, ValueError):
                        continue
                    items.append(it)
                    items_by_id[it.id] = it
                    cloud_records[it.id] = rec
                _sort_items_newest(items)

            with self._lock:
                self.library_name = lib_name
                self._snapshot_key = snapshot_key
                self._last_event_key = last_event_key
                self._latest_etag = latest_etag
                self._events_since_snapshot = 0
                recent_keys = (
                    [str(k) for k in (snap.get("recent_event_keys") or []) if k]
                    if latest_data and latest_data.get("snapshot_key")
                    else []
                )
                self._applied_events = set(recent_keys)
                if last_event_key:
                    self._applied_events.add(last_event_key)
                self._apply_trees_unlocked(raw_folders, raw_smart)
                self.items = items
                self.items_by_id = items_by_id
                self._cloud_records = cloud_records
                self._clear_derived_caches()

            self._save_full_local_db()

        # Replay any events appended after the snapshot
        self.refresh_changed_items()

    def reconcile_catalog(
        self, *, cancelled: Callable[[], bool] | None = None
    ) -> ExternalChanges:
        return self.refresh_changed_items(cancelled=cancelled)

    def reload_metadata_trees(self) -> None:
        if not self.items and not self._last_event_key and not self._snapshot_key:
            self.load(optimistic=False)
        else:
            self.refresh_changed_items()

    def _event_list_start_after(self) -> str | None:
        """Return a clock-skew-safe ``StartAfter`` key slightly before ``_last_event_key``."""
        if not self._last_event_key:
            return None
        rel = self.s3_config.rel_key(self._last_event_key)
        ts = _event_ts_from_key(rel)
        if ts is None:
            return self._last_event_key
        lookback_ts = max(0, ts - _CLOCK_SKEW_LOOKBACK_MS)
        return self.s3_config.full_key(f"events/{lookback_ts:013d}")

    @staticmethod
    def _item_diff_sig(it: Item) -> tuple[Any, ...]:
        return (
            it.modification_time,
            it.name,
            it.ext,
            tuple(it.tags),
            tuple(it.folders),
            it.star,
            it.annotation,
            it.is_deleted,
            it.size,
            it.width,
            it.height,
            it.duration,
        )

    def _try_snapshot_jump_unlocked(self) -> tuple[set[str], set[str], bool] | None:
        """Fast-forward directly to a newer compacted snapshot instead of replaying hundreds of events.

        Caller must hold ``self._sync_lock``. Returns ``(changed_ids, purged_ids, trees_changed)``
        if a jump occurred, or ``None`` if no newer snapshot is available.
        """
        try:
            raw_latest, latest_etag = self.s3.get_bytes(self._latest_key())
            latest_data = json.loads(raw_latest.decode("utf-8"))
        except (S3Error, ValueError, OSError):
            return None
        if not isinstance(latest_data, dict):
            return None
        snapshot_key = str(latest_data.get("snapshot_key") or "")
        if not snapshot_key or snapshot_key == self._snapshot_key:
            return None
        if latest_etag and latest_etag == self._latest_etag:
            return None

        try:
            raw_snap, _ = self.s3.get_bytes(
                snapshot_key, timeout=max(self.s3_config.timeout_s, 60.0)
            )
            if snapshot_key.endswith(".gz"):
                raw_snap = gzip.decompress(raw_snap)
            snap = json.loads(raw_snap.decode("utf-8"))
        except (S3Error, ValueError, OSError):
            return None
        if not isinstance(snap, dict):
            return None

        lib_name = str(snap.get("library_name") or latest_data.get("library_name") or self.library_name)
        raw_folders = list(snap.get("folders") or [])
        raw_smart = list(snap.get("smart_folders") or [])
        last_event_key = str(snap.get("last_event_key") or latest_data.get("last_event_key") or "")
        recent_keys = [str(k) for k in (snap.get("recent_event_keys") or []) if k]

        items: list[Item] = []
        items_by_id: dict[str, Item] = {}
        cloud_records: dict[str, CloudRecord] = {}
        for raw_it in snap.get("items") or []:
            try:
                it, rec = _cloud_dict_to_item(raw_it)
            except (KeyError, TypeError, ValueError):
                continue
            items.append(it)
            items_by_id[it.id] = it
            cloud_records[it.id] = rec
        _sort_items_newest(items)

        with self._lock:
            old_by_id = self.items_by_id
            changed_ids: set[str] = set()
            for iid, new_it in items_by_id.items():
                old_it = old_by_id.get(iid)
                if old_it is None or self._item_diff_sig(old_it) != self._item_diff_sig(new_it):
                    changed_ids.add(iid)
            purged_ids = set(old_by_id.keys()) - set(items_by_id.keys())
            trees_changed = (
                raw_folders != self._raw_folders or raw_smart != self._raw_smart_folders
            )

            self.library_name = lib_name
            self._snapshot_key = snapshot_key
            self._last_event_key = last_event_key
            self._latest_etag = latest_etag
            self._events_since_snapshot = 0
            self._applied_events = set(recent_keys)
            if last_event_key:
                self._applied_events.add(last_event_key)
            self._apply_trees_unlocked(raw_folders, raw_smart)
            self.items = items
            self.items_by_id = items_by_id
            self._cloud_records = cloud_records
            self._clear_derived_caches()

        self._save_full_local_db()
        return changed_ids, purged_ids, trees_changed

    def _fetch_events_parallel(
        self,
        entries: list[Any],
        *,
        cancelled: Callable[[], bool] | None = None,
    ) -> dict[str, dict[str, Any]]:
        """Download unseen event JSON objects concurrently (up to ``event_fetch_workers``)."""
        if not entries:
            return {}

        def _get_one(key: str) -> dict[str, Any] | None:
            if cancelled is not None and cancelled():
                return None
            try:
                raw_ev, _ = self.s3.get_bytes(key)
                ev = json.loads(raw_ev.decode("utf-8"))
            except (S3NotFound, json.JSONDecodeError, UnicodeDecodeError):
                return None
            return ev if isinstance(ev, dict) else None

        if len(entries) == 1 or self.event_fetch_workers <= 1:
            out: dict[str, dict[str, Any]] = {}
            for entry in entries:
                if cancelled is not None and cancelled():
                    break
                ev = _get_one(entry.key)
                if ev is not None:
                    out[entry.key] = ev
            return out

        workers = min(max(1, int(self.event_fetch_workers)), len(entries))
        out = {}
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
            futs = {pool.submit(_get_one, e.key): e.key for e in entries}
            for fut in concurrent.futures.as_completed(futs):
                key = futs[fut]
                try:
                    ev = fut.result()
                except Exception:  # noqa: BLE001
                    ev = None
                if ev is not None:
                    out[key] = ev
        return out

    def refresh_changed_items(
        self,
        *,
        cancelled: Callable[[], bool] | None = None,
    ) -> ExternalChanges:
        if cancelled is not None and cancelled():
            return ExternalChanges()

        with self._sync_lock:
            prefix = self._events_prefix()
            start_after = self._event_list_start_after()
            entries = list(self.s3.list_objects(prefix, start_after=start_after))
            if cancelled is not None and cancelled():
                return ExternalChanges()

            unseen = [e for e in entries if e.key not in self._applied_events]
            if not unseen:
                return ExternalChanges(changed=[], trees_changed=False, checked=len(entries))

            changed_ids: set[str] = set()
            purged_ids: set[str] = set()
            trees_changed = False
            checked = len(entries)

            # Fast path: if many events accumulated and a newer compacted snapshot
            # exists, jump directly to that snapshot (~1.5s) instead of fetching
            # hundreds of individual event JSON objects.
            if len(unseen) >= self.snapshot_jump_threshold:
                jumped = self._try_snapshot_jump_unlocked()
                if jumped is not None:
                    j_chg, j_purged, j_trees = jumped
                    changed_ids.update(j_chg)
                    purged_ids.update(j_purged)
                    trees_changed = trees_changed or j_trees
                    if cancelled is not None and cancelled():
                        return ExternalChanges(
                            changed=sorted(changed_ids | purged_ids),
                            trees_changed=trees_changed,
                            checked=checked,
                        )
                    # Re-list only the small tail after the jumped snapshot
                    start_after = self._event_list_start_after()
                    entries = list(self.s3.list_objects(prefix, start_after=start_after))
                    unseen = [e for e in entries if e.key not in self._applied_events]
                    checked += len(entries)

            new_keys: list[str] = []
            inserted_any = False

            fetched = self._fetch_events_parallel(unseen, cancelled=cancelled)
            for entry in unseen:
                if cancelled is not None and cancelled():
                    break
                ev = fetched.get(entry.key)
                if ev is None:
                    continue

                with self._lock:
                    c_ids, t_chg, ins = self._apply_event_unlocked(ev)
                    if str(ev.get("op") or "") == "item_purge":
                        purged_ids.update(c_ids)
                        changed_ids.difference_update(c_ids)
                    else:
                        changed_ids.update(c_ids)
                        purged_ids.difference_update(c_ids)
                    trees_changed = trees_changed or t_chg
                    inserted_any = inserted_any or ins
                    self._applied_events.add(entry.key)
                    if entry.key > self._last_event_key:
                        self._last_event_key = entry.key
                    self._events_since_snapshot += 1
                    new_keys.append(entry.key)

            if new_keys:
                with self._lock:
                    if inserted_any:
                        _sort_items_newest(self.items)
                    self._clear_derived_caches()
                self._persist_incremental(
                    changed_ids,
                    trees_changed=trees_changed,
                    new_event_keys=new_keys,
                    purged_ids=purged_ids,
                )

            if self._events_since_snapshot >= self.compact_threshold:
                try:
                    self._compact_unlocked()
                except Exception:  # noqa: BLE001
                    pass

            return ExternalChanges(
                changed=sorted(changed_ids | purged_ids),
                trees_changed=trees_changed,
                checked=checked,
            )

    def scan_new_items(self) -> list[Item]:
        with self._lock:
            before = set(self.items_by_id.keys())
        self.refresh_changed_items()
        with self._lock:
            return [it for iid, it in self.items_by_id.items() if iid not in before]

    def load_item(self, item_id: str) -> Item | None:
        it = self.items_by_id.get(item_id)
        if it is not None:
            return it
        self.refresh_changed_items()
        return self.items_by_id.get(item_id)

    def backfill_missing_durations(self, **_kwargs: Any) -> DurationBackfillBatch:
        return DurationBackfillBatch(written=[], probed=0, remaining=0)

    # ── Event application (caller holds self._lock) ───────────────────

    def _apply_event_unlocked(
        self, ev: dict[str, Any]
    ) -> tuple[set[str], bool, bool]:
        """Apply one event dict to in-memory state. Returns (changed_ids, trees_changed, inserted)."""
        op = str(ev.get("op") or "")
        changed: set[str] = set()
        trees_changed = False
        inserted = False
        when_ms = int(ev.get("ts_ms") or _now_ms())

        if op == "item_import":
            raw_item = ev.get("item")
            if isinstance(raw_item, dict) and raw_item.get("id"):
                it, rec = _cloud_dict_to_item(raw_item)
                existing = self.items_by_id.get(it.id)
                if existing is not None:
                    self._replace_item_unlocked(existing, it, rec)
                else:
                    self.items.insert(0, it)
                    self.items_by_id[it.id] = it
                    self._cloud_records[it.id] = rec
                    inserted = True
                changed.add(it.id)
            return changed, trees_changed, inserted

        if op == "item_update":
            item_ids = [str(i) for i in (ev.get("item_ids") or []) if i]
            for iid in item_ids:
                it = self.items_by_id.get(iid)
                if it is None:
                    continue
                data: dict[str, Any] = {
                    "tags": list(it.tags),
                    "folders": list(it.folders),
                    "star": it.star,
                    "annotation": it.annotation,
                    "modificationTime": it.modification_time,
                }
                if "star" in ev:
                    apply_star(data, ev["star"])
                if "annotation" in ev:
                    apply_annotation(data, ev["annotation"])
                if any(k in ev for k in ("set_tags", "add_tags", "remove_tags")):
                    apply_tags(
                        data,
                        set_tags=ev.get("set_tags"),
                        add_tags=ev.get("add_tags"),
                        remove_tags=ev.get("remove_tags"),
                    )
                if any(k in ev for k in ("set_folders", "add_folders", "remove_folders")):
                    before_folders = set(data.get("folders") or [])
                    apply_folders(
                        data,
                        set_folders=ev.get("set_folders"),
                        add_folders=ev.get("add_folders"),
                        remove_folders=ev.get("remove_folders"),
                    )
                    added_folders = set(data.get("folders") or []) - before_folders
                    if added_folders:
                        auto = self.auto_tags_for_folders(added_folders)
                        if auto:
                            apply_tags(data, add_tags=auto)
                it.tags = canonicalize_tags(data.get("tags") or [])
                it.tag_set = frozenset(it.tags)
                it.folders = [str(f) for f in (data.get("folders") or []) if f]
                it.folder_set = frozenset(it.folders)
                it.star = data.get("star")
                it.annotation = str(data.get("annotation") or "")
                it.modification_time = max(int(it.modification_time or 0), when_ms)
                changed.add(iid)
            return changed, trees_changed, inserted

        if op == "item_deleted":
            deleted = bool(ev.get("deleted", True))
            for iid in [str(i) for i in (ev.get("item_ids") or []) if i]:
                it = self.items_by_id.get(iid)
                if it is None:
                    continue
                data = {"isDeleted": it.is_deleted}
                apply_deleted(data, deleted)
                it.is_deleted = bool(data.get("isDeleted", deleted))
                it.modification_time = max(int(it.modification_time or 0), when_ms)
                changed.add(iid)
            return changed, trees_changed, inserted

        if op == "item_purge":
            drop = {str(i) for i in (ev.get("item_ids") or []) if i}
            if drop:
                kept: list[Item] = []
                for it in self.items:
                    if it.id in drop:
                        self.items_by_id.pop(it.id, None)
                        self._cloud_records.pop(it.id, None)
                        changed.add(it.id)
                    else:
                        kept.append(it)
                self.items = kept
            return changed, trees_changed, inserted

        if op == "item_rename":
            iid = str(ev.get("item_id") or "")
            new_name = str(ev.get("name") or "").strip()
            it = self.items_by_id.get(iid)
            if it is not None and new_name:
                it.name = new_name
                it.name_lower = new_name.lower()
                it.modification_time = max(int(it.modification_time or 0), when_ms)
                changed.add(iid)
            return changed, trees_changed, inserted

        if op == "item_marks":
            iid = str(ev.get("item_id") or "")
            it = self.items_by_id.get(iid)
            if it is not None:
                rec = self._cloud_records.setdefault(iid, CloudRecord())
                if ev.get("clear"):
                    rec.marks = {}
                else:
                    if "in" in ev:
                        if ev["in"] is None:
                            rec.marks.pop("in", None)
                        else:
                            rec.marks["in"] = float(ev["in"])
                    if "out" in ev:
                        if ev["out"] is None:
                            rec.marks.pop("out", None)
                        else:
                            rec.marks["out"] = float(ev["out"])
                it.modification_time = max(int(it.modification_time or 0), when_ms)
                changed.add(iid)
            return changed, trees_changed, inserted

        if op == "item_duration":
            iid = str(ev.get("item_id") or "")
            it = self.items_by_id.get(iid)
            if it is not None and ev.get("duration") is not None:
                it.duration = float(ev["duration"])
                changed.add(iid)
            return changed, trees_changed, inserted

        if op == "folder_create":
            fid = str(ev.get("folder_id") or "")
            name = str(ev.get("name") or "")
            if fid and _apply_folder_create(
                self._raw_folders, folder_id=fid, name=name, when_ms=when_ms
            ):
                self._apply_trees_unlocked(self._raw_folders, None)
                trees_changed = True
            return changed, trees_changed, inserted

        if op == "folder_auto_tags":
            fid = str(ev.get("folder_id") or "")
            tags = [str(t) for t in (ev.get("tags") or [])]
            if fid and _apply_folder_auto_tags(
                self._raw_folders, folder_id=fid, tags=tags, when_ms=when_ms
            ):
                self._apply_trees_unlocked(self._raw_folders, None)
                trees_changed = True
            return changed, trees_changed, inserted

        if op == "smart_folder_create":
            sid = str(ev.get("smart_id") or "")
            if sid and _apply_smart_create(
                self._raw_smart_folders,
                smart_id=sid,
                name=str(ev.get("name") or ""),
                conditions=list(ev.get("conditions") or []),
                parent_id=ev.get("parent_id"),
                description=str(ev.get("description") or ""),
                when_ms=when_ms,
            ):
                self._apply_trees_unlocked(None, self._raw_smart_folders)
                trees_changed = True
            return changed, trees_changed, inserted

        if op == "smart_folder_update":
            sid = str(ev.get("smart_id") or "")
            if sid and _apply_smart_update(
                self._raw_smart_folders,
                smart_id=sid,
                name=ev.get("name") if "name" in ev else None,
                conditions=ev.get("conditions") if "conditions" in ev else None,
                parent_id=ev.get("parent_id") if "parent_id" in ev else ...,
                description=ev.get("description") if "description" in ev else None,
                when_ms=when_ms,
            ):
                self._apply_trees_unlocked(None, self._raw_smart_folders)
                trees_changed = True
            return changed, trees_changed, inserted

        if op == "smart_folder_delete":
            sid = str(ev.get("smart_id") or "")
            if sid and _apply_smart_delete(self._raw_smart_folders, smart_id=sid) > 0:
                self._apply_trees_unlocked(None, self._raw_smart_folders)
                trees_changed = True
            return changed, trees_changed, inserted

        if op == "smart_folder_move":
            sid = str(ev.get("smart_id") or "")
            if sid and _apply_smart_move(
                self._raw_smart_folders,
                smart_id=sid,
                target_id=ev.get("target_id"),
                place=str(ev.get("place") or "after"),
            ):
                self._apply_trees_unlocked(None, self._raw_smart_folders)
                trees_changed = True
            return changed, trees_changed, inserted

        return changed, trees_changed, inserted

    def _replace_item_unlocked(self, target: Item, src: Item, rec: CloudRecord) -> None:
        target.name = src.name
        target.ext = src.ext
        target.tags = src.tags
        target.folders = src.folders
        target.path = src.path
        target.is_deleted = src.is_deleted
        target.size = src.size
        target.width = src.width
        target.height = src.height
        target.annotation = src.annotation
        target.modification_time = src.modification_time
        target.btime = src.btime
        target.created_time = src.created_time
        target.star = src.star
        target.duration = src.duration
        target.tag_set = src.tag_set
        target.folder_set = src.folder_set
        target.name_lower = src.name_lower
        target.ext_lower = src.ext_lower
        target.remote_path = src.remote_path
        target.remote_has_thumb = src.remote_has_thumb
        target.remote_has_media = src.remote_has_media
        self._cloud_records[target.id] = rec

    def _publish_event(self, payload: dict[str, Any]) -> tuple[set[str], bool]:
        """Write an immutable event to B2/S3, then apply & persist locally."""
        ts_ms = int(payload.get("ts_ms") or _now_ms())
        event_id, event_key = self._new_event_key(ts_ms)
        event = {
            "v": 1,
            "id": event_id,
            "ts_ms": ts_ms,
            "client": self.client_id,
            **payload,
        }
        raw = json.dumps(event, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        try:
            self.s3.put_bytes(event_key, raw, content_type="application/json")
        except S3Error as exc:
            raise WriteError(f"B2/S3 write failed: {exc}") from exc

        with self._lock:
            changed_ids, trees_changed, inserted = self._apply_event_unlocked(event)
            self._applied_events.add(event_key)
            if event_key > self._last_event_key:
                self._last_event_key = event_key
            self._events_since_snapshot += 1
            if inserted:
                _sort_items_newest(self.items)
            self._clear_derived_caches()

        is_purge = str(payload.get("op") or "") == "item_purge"
        self._persist_incremental(
            set() if is_purge else changed_ids,
            trees_changed=trees_changed,
            new_event_keys=[event_key],
            purged_ids=changed_ids if is_purge else None,
        )

        if self._events_since_snapshot >= self.compact_threshold:
            try:
                self.compact_snapshot()
            except Exception:  # noqa: BLE001
                pass

        return changed_ids, trees_changed

    def compact_snapshot(self) -> str:
        """Write a compacted gzipped catalog snapshot to B2/S3 and update latest.json."""
        with self._sync_lock:
            return self._compact_unlocked()

    def _compact_unlocked(self) -> str:
        ts_ms = _now_ms()
        snap_rel = f"catalog/snapshot-{ts_ms:013d}-{secrets.token_hex(4)}.json.gz"
        snap_key = self.s3_config.full_key(snap_rel)

        with self._lock:
            # Retain recent event keys inside the clock-skew window so cold
            # readers never re-apply events already baked into this snapshot.
            cutoff_ts = 0
            if self._last_event_key:
                ts_last = _event_ts_from_key(self.s3_config.rel_key(self._last_event_key))
                if ts_last is not None:
                    cutoff_ts = max(0, ts_last - (_CLOCK_SKEW_LOOKBACK_MS * 2))
            recent_event_keys = sorted(
                ek
                for ek in self._applied_events
                if (
                    cutoff_ts == 0
                    or (_event_ts_from_key(self.s3_config.rel_key(ek)) or 0) >= cutoff_ts
                )
            )
            snap_payload = {
                "v": 1,
                "library_name": self.library_name,
                "last_event_key": self._last_event_key,
                "recent_event_keys": recent_event_keys,
                "created_ms": ts_ms,
                "folders": list(self._raw_folders),
                "smart_folders": list(self._raw_smart_folders),
                "items": [
                    _item_to_cloud_dict(it, self._cloud_records.get(it.id, CloudRecord()))
                    for it in self.items
                ],
            }
            prev_etag = self._latest_etag
            item_count = len(self.items)
            last_ev = self._last_event_key
            lib_name = self.library_name

        gz_bytes = gzip.compress(
            json.dumps(snap_payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8"),
            compresslevel=6,
        )
        self.s3.put_bytes(snap_key, gz_bytes, content_type="application/gzip")

        latest_payload = {
            "v": 1,
            "library_name": lib_name,
            "snapshot_key": snap_key,
            "last_event_key": last_ev,
            "item_count": item_count,
            "updated_ms": ts_ms,
        }
        latest_bytes = json.dumps(latest_payload, ensure_ascii=False, indent=2).encode("utf-8")
        try:
            new_etag = self.s3.put_bytes(
                self._latest_key(),
                latest_bytes,
                content_type="application/json",
                if_match=prev_etag if prev_etag else None,
                if_none_match="*" if not prev_etag else None,
            )
        except S3PreconditionFailed:
            # Another peer compacted first; keep our state and re-read etag on next sync.
            return snap_key
        except S3Error as exc:
            # Backblaze B2's S3 API returns 501 NotImplemented for conditional PutObject
            # headers (If-Match / If-None-Match). Snapshots are immutable and events are
            # retained, so unconditional pointer update is lossless on B2.
            if exc.status == 501 or exc.code == "NotImplemented":
                new_etag = self.s3.put_bytes(
                    self._latest_key(),
                    latest_bytes,
                    content_type="application/json",
                )
            else:
                raise

        with self._lock:
            self._snapshot_key = snap_key
            self._latest_etag = new_etag
            self._events_since_snapshot = 0
        self._persist_incremental(set(), trees_changed=False, new_event_keys=[])
        return snap_key

    # ── Media & thumbnails (dynamic LRU cache + direct B2 Range URL) ──

    def cloud_record(self, item_id: str) -> CloudRecord | None:
        return self._cloud_records.get(item_id)

    def has_media(self, item: Item) -> bool:
        rec = self._cloud_records.get(item.id)
        if rec is not None and rec.media_key:
            return True
        return bool(item.remote_has_media)

    def thumb_cache_key(self, item: Item, size: int) -> str | None:
        rec = self._cloud_records.get(item.id)
        if rec is None or not (rec.thumb_key or (item.is_image and rec.media_key)):
            return None
        return f"s3:{self.s3_config.bucket}:{item.id}@{size}@{int(item.modification_time or 0)}"

    def cached_local_media(self, item: Item) -> Path | None:
        rec = self._cloud_records.get(item.id)
        if rec is None or not rec.media_key:
            return None
        return self.cache.media.find(self.cache.media_filename(item, rec.media_key))

    def ensure_local_thumb(self, item: Item) -> Path | None:
        rec = self._cloud_records.get(item.id)
        if rec is None:
            return None
        key = rec.thumb_key or (rec.media_key if item.is_image else "")
        if not key:
            return None
        fname = self.cache.thumb_filename(item, key)
        return self.cache.thumbs.get_or_fetch(
            f"t:{item.id}:{int(item.modification_time or 0)}",
            fname,
            lambda tmp: self.s3.download_file(key, tmp, timeout=30.0),
        )

    def ensure_local_media(self, item: Item) -> Path | None:
        rec = self._cloud_records.get(item.id)
        if rec is None or not rec.media_key:
            return None
        fname = self.cache.media_filename(item, rec.media_key)
        return self.cache.media.get_or_fetch(
            f"m:{item.id}:{rec.media_key}",
            fname,
            lambda tmp: self.s3.download_file(rec.media_key, tmp, timeout=180.0),
        )

    def media_url_for(self, item: Item) -> str | None:
        """Return a presigned HTTPS GET URL for direct Range streaming (e.g. video)."""
        rec = self._cloud_records.get(item.id)
        if rec is None or not rec.media_key:
            return None
        return self.s3.presign_get(rec.media_key, expires=3600)

    def item_marks(self, item_id: str) -> dict[str, float]:
        rec = self._cloud_records.get(item_id)
        return dict(rec.marks) if rec and rec.marks else {}

    def set_item_marks(
        self,
        item_id: str,
        *,
        start: float | None | object = ...,
        end: float | None | object = ...,
        clear: bool = False,
    ) -> dict[str, float]:
        if item_id not in self.items_by_id:
            raise WriteError(f"Unknown item id: {item_id}")
        payload: dict[str, Any] = {
            "op": "item_marks",
            "item_id": item_id,
            "clear": bool(clear),
        }
        if not clear:
            if start is not ...:
                payload["in"] = None if start is None else float(start)  # type: ignore[arg-type]
            if end is not ...:
                payload["out"] = None if end is None else float(end)  # type: ignore[arg-type]
        self._publish_event(payload)
        return self.item_marks(item_id)

    # ── Mutations (append-only B2/S3 events) ──────────────────────────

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
        if item_id not in self.items_by_id:
            raise WriteError(f"Unknown item id: {item_id}")
        payload: dict[str, Any] = {"op": "item_update", "item_ids": [item_id]}
        if star is not ...:
            payload["star"] = None if star in (0, None) else int(star)  # type: ignore[arg-type]
        if annotation is not ...:
            payload["annotation"] = "" if annotation is None else str(annotation)
        for key, val in (
            ("set_tags", set_tags),
            ("add_tags", add_tags),
            ("remove_tags", remove_tags),
            ("set_folders", set_folders),
            ("add_folders", add_folders),
            ("remove_folders", remove_folders),
        ):
            if val is not None:
                payload[key] = list(val)
        self._publish_event(payload)
        return self.items_by_id[item_id]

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
        if not item_ids:
            return 0, []
        valid: list[str] = []
        errors: list[str] = []
        for iid in item_ids:
            if iid in self.items_by_id:
                valid.append(iid)
            else:
                errors.append(f"Unknown item id: {iid}")
        if not valid:
            return 0, errors

        payload: dict[str, Any] = {"op": "item_update", "item_ids": valid}
        if star is not ...:
            payload["star"] = None if star in (0, None) else int(star)  # type: ignore[arg-type]
        if annotation is not ...:
            payload["annotation"] = "" if annotation is None else str(annotation)
        for key, val in (
            ("add_tags", add_tags),
            ("remove_tags", remove_tags),
            ("add_folders", add_folders),
            ("remove_folders", remove_folders),
        ):
            if val is not None:
                payload[key] = list(val)
        try:
            self._publish_event(payload)
        except WriteError as exc:
            return 0, errors + [str(exc)]
        if progress is not None:
            try:
                progress(len(valid), len(item_ids))
            except Exception:  # noqa: BLE001
                pass
        return len(valid), errors

    def set_items_deleted(
        self, item_ids: list[str], *, deleted: bool
    ) -> tuple[list[str], list[str]]:
        if not item_ids:
            return [], []
        valid = [iid for iid in item_ids if iid in self.items_by_id]
        errors = [f"Unknown item id: {iid}" for iid in item_ids if iid not in self.items_by_id]
        if not valid:
            return [], errors
        try:
            self._publish_event(
                {"op": "item_deleted", "item_ids": valid, "deleted": bool(deleted)}
            )
        except WriteError as exc:
            return [], errors + [str(exc)]
        return valid, errors

    def rename_item(self, item_id: str, new_name: str) -> Item:
        it = self.items_by_id.get(item_id)
        if it is None:
            raise WriteError(f"Unknown item id: {item_id}")
        clean = sanitize_item_name(new_name, ext=it.ext)
        self._publish_event({"op": "item_rename", "item_id": item_id, "name": clean})
        return self.items_by_id[item_id]

    def create_folder(self, name: str) -> Folder:
        clean = name.strip()
        if not clean:
            raise WriteError("Folder name cannot be empty")
        lower = clean.casefold()
        for f in self.folders:
            if f.name.strip().casefold() == lower:
                raise WriteError(f"A folder named {clean!r} already exists")
        fid = new_library_id()
        self._publish_event({"op": "folder_create", "folder_id": fid, "name": clean})
        return self.folders_by_id[fid]

    def set_folder_auto_tags(self, folder_id: str, tags: list[str]) -> Folder:
        if folder_id not in self.folders_by_id:
            raise WriteError(f"Unknown folder id: {folder_id}")
        self._publish_event(
            {
                "op": "folder_auto_tags",
                "folder_id": folder_id,
                "tags": canonicalize_tags(tags),
            }
        )
        return self.folders_by_id[folder_id]

    def create_smart_folder(
        self,
        name: str,
        *,
        conditions: list[dict[str, Any]],
        parent_id: str | None = None,
        description: str = "",
    ) -> SmartFolder:
        clean = name.strip()
        if not clean:
            raise WriteError("Smart folder name cannot be empty")
        if parent_id and parent_id not in self.smart_folders_by_id:
            raise WriteError(f"Unknown parent smart folder: {parent_id}")
        sid = new_library_id()
        self._publish_event(
            {
                "op": "smart_folder_create",
                "smart_id": sid,
                "name": clean,
                "conditions": list(conditions),
                "parent_id": parent_id,
                "description": description.strip(),
            }
        )
        return self.smart_folders_by_id[sid]

    def update_smart_folder(
        self,
        smart_id: str,
        *,
        name: str | None = None,
        conditions: list[dict[str, Any]] | None = None,
        parent_id: str | None | object = ...,
        description: str | None = None,
    ) -> SmartFolder:
        if smart_id not in self.smart_folders_by_id:
            raise WriteError(f"Unknown smart folder id: {smart_id}")
        payload: dict[str, Any] = {"op": "smart_folder_update", "smart_id": smart_id}
        if name is not None:
            payload["name"] = name.strip()
        if conditions is not None:
            payload["conditions"] = list(conditions)
        if parent_id is not ...:
            payload["parent_id"] = parent_id
        if description is not None:
            payload["description"] = description.strip()
        self._publish_event(payload)
        return self.smart_folders_by_id[smart_id]

    def delete_smart_folder(self, smart_id: str) -> int:
        if smart_id not in self.smart_folders_by_id:
            raise WriteError(f"Unknown smart folder id: {smart_id}")
        node = _find_smart_node(self._raw_smart_folders, smart_id)
        count = 1 + len(_smart_descendant_ids(node)) if node is not None else 1
        self._publish_event({"op": "smart_folder_delete", "smart_id": smart_id})
        return count

    def move_smart_folder(
        self,
        smart_id: str,
        *,
        target_id: str | None = None,
        place: str = "after",
    ) -> None:
        if smart_id not in self.smart_folders_by_id:
            raise WriteError(f"Unknown smart folder id: {smart_id}")
        self._publish_event(
            {
                "op": "smart_folder_move",
                "smart_id": smart_id,
                "target_id": target_id,
                "place": place,
            }
        )

    # ── Direct peer import (Ginger, Eric, or Jack → B2) ───────────────

    def find_duplicate_by_hash(self, size: int, sha256: str) -> Item | None:
        """Find an active (non-deleted) item matching *size* and *sha256* without downloading."""
        if not sha256:
            return None
        with self._lock:
            for iid, rec in self._cloud_records.items():
                if rec.sha256 == sha256:
                    it = self.items_by_id.get(iid)
                    if it is not None and not it.is_deleted and (size <= 0 or it.size == size):
                        return it
        return None

    def _resolve_intake_folders(self, src: Path, inbox_root: Path | None) -> list[str]:
        if inbox_root is None:
            return []
        from config import load_settings

        if not load_settings().inbox_subfolders_as_categories:
            return []
        try:
            rel = src.resolve().relative_to(inbox_root.resolve())
        except ValueError:
            return []
        if len(rel.parts) < 2:
            return []
        cat_name = rel.parts[0].strip()
        if not cat_name or cat_name.startswith("."):
            return []
        lower = cat_name.casefold()
        for f in self.folders:
            if f.name.strip().casefold() == lower:
                return [f.id]
        created = self.create_folder(cat_name)
        return [created.id]

    def _auto_tags_for_folders(self, folder_ids: list[str]) -> list[str]:
        if not folder_ids:
            return []
        return self.auto_tags_for_folders(folder_ids)

    def import_path(
        self,
        source: Path | str,
        *,
        inbox_root: Path | None = None,
        move_source: bool = False,
        dup_policy: str = "reuse",
        tags: list[str] | None = None,
        folders: list[str] | None = None,
        check_complete: bool = True,
    ) -> ImportResult:
        """Import one local file directly into B2/S3 from any host.

        Uploads original + thumbnail to B2 first, seeds the local LRU cache,
        publishes the ``item_import`` event, applies PromptForge stamp + set
        grouping, and only removes *source* (when ``move_source=True``) after
        B2 confirms persistence.
        """
        src = Path(source).expanduser()
        if not src.is_file():
            return ImportResult(ok=False, source=src, error="file not found")

        ext = media_ext(src)
        if not ext:
            return ImportResult(ok=False, source=src, skipped=True, error="unsupported extension")

        if check_complete:
            ok, reason = check_media_complete(src)
            if not ok:
                return ImportResult(
                    ok=False,
                    source=src,
                    skipped=True,
                    error=f"not-ready:{reason}",
                )

        size = src.stat().st_size
        sha256 = _file_sha256(src)

        if dup_policy != "new":
            dup = self.find_duplicate_by_hash(size, sha256)
            if dup is not None:
                if dup_policy == "skip":
                    return ImportResult(
                        ok=False,
                        source=src,
                        item_id=dup.id,
                        skipped=True,
                        error=f"duplicate of {dup.id}",
                    )
                if dup_policy == "reuse":
                    now = _now_ms()
                    add_f = self._resolve_intake_folders(src, inbox_root)
                    if folders:
                        add_f = list(dict.fromkeys([*add_f, *folders]))
                    auto_t = self._auto_tags_for_folders(add_f)
                    add_t = list(dict.fromkeys([*(tags or []), *auto_t]))
                    rec = self._cloud_records.get(dup.id, CloudRecord())
                    # Bump btime & apply any new tags/folders via item_import upsert
                    updated_dict = _item_to_cloud_dict(dup, rec)
                    updated_dict["btime"] = now
                    updated_dict["modification_time"] = now
                    updated_dict["tags"] = canonicalize_tags([*dup.tags, *add_t])
                    updated_dict["folders"] = list(dict.fromkeys([*dup.folders, *add_f]))
                    self._publish_event({"op": "item_import", "item": updated_dict})
                    if move_source:
                        try:
                            src.unlink()
                        except OSError:
                            pass
                    return ImportResult(
                        ok=True,
                        source=src,
                        item_id=dup.id,
                        reused=True,
                    )

        # New item import
        item_id = new_eagle_id()
        name = sanitize_item_name(src.stem, ext=ext) or item_id
        kind = _media_kind(src)
        width, height = 0, 0
        duration: float | None = None
        if kind == "image":
            width, height = _image_size(src)
        elif kind == "video":
            width, height, dur = _video_meta(src)
            duration = dur if dur > 0 else None

        created_ms, _ = _file_times_ms(src)
        now = _now_ms()
        folder_ids = self._resolve_intake_folders(src, inbox_root)
        if folders:
            folder_ids = list(dict.fromkeys([*folder_ids, *folders]))
        auto_tags = self._auto_tags_for_folders(folder_ids)
        all_tags = canonicalize_tags([*(tags or []), *auto_tags])

        media_filename = f"{name}.{ext}"
        media_key = self._media_key_for(item_id, media_filename)
        thumb_key = ""

        with tempfile.TemporaryDirectory(prefix="eagle-s3-import-") as tmpdir:
            tmp_root = Path(tmpdir)
            thumb_tmp: Path | None = None
            thumb_ext = "png"
            if kind == "image":
                cand = tmp_root / f"{item_id}_thumbnail.png"
                if _make_image_thumbnail(src, cand):
                    thumb_tmp = cand
                    thumb_ext = "png"
            elif kind == "video":
                cand = tmp_root / f"{item_id}_thumbnail.jpg"
                if _make_video_thumbnail(src, cand):
                    thumb_tmp = cand
                    thumb_ext = "jpg"
            elif kind == "audio":
                cand = tmp_root / f"{item_id}_thumbnail.png"
                if _make_audio_thumbnail(cand):
                    thumb_tmp = cand
                    thumb_ext = "png"

            # 1. Upload original media to B2/S3
            try:
                self.s3.put_file(media_key, src, content_type=_guess_mime(src))
                # 2. Upload thumbnail to B2/S3
                if thumb_tmp is not None and thumb_tmp.is_file():
                    thumb_key = self._thumb_key_for(item_id, thumb_ext)
                    self.s3.put_file(thumb_key, thumb_tmp, content_type=_guess_mime(thumb_tmp))
            except S3Error as exc:
                return ImportResult(ok=False, source=src, error=f"upload failed: {exc}")

            item_dict: dict[str, Any] = {
                "id": item_id,
                "name": name,
                "ext": ext,
                "tags": all_tags,
                "folders": folder_ids,
                "is_deleted": False,
                "size": size,
                "width": width,
                "height": height,
                "annotation": "",
                "modification_time": now,
                "btime": now,
                "created_time": created_ms,
                "star": None,
                "duration": duration,
                "media_key": media_key,
                "thumb_key": thumb_key,
                "sha256": sha256,
                "marks": {},
            }

            # 3. Publish immutable import event
            try:
                self._publish_event({"op": "item_import", "item": item_dict, "ts_ms": now})
            except WriteError as exc:
                return ImportResult(ok=False, source=src, error=str(exc))

            # 4. Warm local LRU caches on the importing host
            item = self.items_by_id.get(item_id)
            if item is not None:
                self.cache.media.seed(
                    f"m:{item.id}:{media_key}",
                    self.cache.media_filename(item, media_key),
                    src,
                )
                if thumb_tmp is not None and thumb_key:
                    self.cache.thumbs.seed(
                        f"t:{item.id}:{int(item.modification_time or 0)}",
                        self.cache.thumb_filename(item, thumb_key),
                        thumb_tmp,
                    )

        # 5. Apply PromptForge stamp & set/upscale lineage
        item = self.items_by_id.get(item_id)
        if item is not None:
            from promptforge_stamp import apply_stamp_to_item
            from sets import join_imported_by_name

            apply_stamp_to_item(self, item)
            item = self.items_by_id.get(item_id) or item
            join_imported_by_name(self, item)

        # 6. Remove source file ONLY after B2 upload + event succeeded
        if move_source:
            try:
                src.unlink()
            except OSError:
                pass

        return ImportResult(ok=True, source=src, item_id=item_id)

    def import_inbox(
        self,
        inbox: Path,
        *,
        move_source: bool = True,
        dup_policy: str = "reuse",
        only_names: set[str] | None = None,
    ) -> list[ImportResult]:
        """Import ready files from *inbox* directly into B2/S3."""
        from import_media import list_inbox_files

        results: list[ImportResult] = []
        for f in list_inbox_files(inbox):
            if only_names is not None and f.name not in only_names:
                continue
            results.append(
                self.import_path(
                    f,
                    inbox_root=inbox,
                    move_source=move_source,
                    dup_policy=dup_policy,
                )
            )
        return results

    # ── Media editing (crop, audio crop, video 9:16, trim, frame grab) ──

    def replace_item_media(self, item_id: str, new_file: Path) -> Item:
        """Replace an existing item's media in B2 with a versioned key, keeping metadata."""
        item = self.items_by_id.get(item_id)
        if item is None:
            raise WriteError(f"Unknown item id: {item_id}")
        src = Path(new_file)
        if not src.is_file():
            raise WriteError(f"Replacement file not found: {src}")

        ext = media_ext(src) or item.ext or "png"
        size = src.stat().st_size
        sha256 = _file_sha256(src)
        kind = _media_kind(src)
        width, height = int(item.width or 0), int(item.height or 0)
        duration = item.duration
        if kind == "image":
            width, height = _image_size(src)
        elif kind == "video":
            width, height, dur = _video_meta(src)
            duration = dur if dur > 0 else duration
        elif kind == "audio":
            from audio_crop import probe_duration

            dur = probe_duration(src)
            if dur > 0:
                duration = dur

        now = _now_ms()
        # Use a versioned object key so peer caches invalidate cleanly without clobbering
        safe_base = _safe_filename(f"{item.name}_{now}.{ext}", f"{item_id}_{now}.{ext}")
        media_key = self.s3_config.full_key(f"media/{item_id}/{safe_base}")
        old_rec = self._cloud_records.get(item_id, CloudRecord())
        thumb_key = old_rec.thumb_key

        with tempfile.TemporaryDirectory(prefix="eagle-s3-replace-") as tmpdir:
            tmp_root = Path(tmpdir)
            thumb_tmp: Path | None = None
            thumb_ext = "png"
            if kind == "image":
                cand = tmp_root / f"{item_id}_thumbnail.png"
                if _make_image_thumbnail(src, cand):
                    thumb_tmp = cand
                    thumb_ext = "png"
            elif kind == "video":
                cand = tmp_root / f"{item_id}_thumbnail.jpg"
                if _make_video_thumbnail(src, cand):
                    thumb_tmp = cand
                    thumb_ext = "jpg"
            elif kind == "audio":
                cand = tmp_root / f"{item_id}_thumbnail.png"
                if _make_audio_thumbnail(cand):
                    thumb_tmp = cand
                    thumb_ext = "png"

            try:
                self.s3.put_file(media_key, src, content_type=_guess_mime(src))
                if thumb_tmp is not None and thumb_tmp.is_file():
                    thumb_key = self.s3_config.full_key(f"thumbs/{item_id}_{now}.{thumb_ext}")
                    self.s3.put_file(thumb_key, thumb_tmp, content_type=_guess_mime(thumb_tmp))
            except S3Error as exc:
                raise WriteError(f"B2 upload failed: {exc}") from exc

            new_rec = CloudRecord(
                media_key=media_key,
                thumb_key=thumb_key,
                sha256=sha256,
                marks=dict(old_rec.marks),
            )
            updated_dict = _item_to_cloud_dict(item, new_rec)
            updated_dict["ext"] = ext
            updated_dict["size"] = size
            updated_dict["width"] = width
            updated_dict["height"] = height
            updated_dict["duration"] = duration
            updated_dict["modification_time"] = now

            self._publish_event({"op": "item_import", "item": updated_dict, "ts_ms": now})

            updated_item = self.items_by_id[item_id]
            self.cache.media.seed(
                f"m:{updated_item.id}:{media_key}",
                self.cache.media_filename(updated_item, media_key),
                src,
            )
            if thumb_tmp is not None and thumb_key:
                self.cache.thumbs.seed(
                    f"t:{updated_item.id}:{int(updated_item.modification_time or 0)}",
                    self.cache.thumb_filename(updated_item, thumb_key),
                    thumb_tmp,
                )
        return self.items_by_id[item_id]

    def crop_image(self, item: Item, rect: Any, *, mode: str = "overwrite") -> Item:
        """Crop *item* locally from B2 cache and upload either as overwrite or a new item."""
        from crop import _clamp_rect_for_item, _write_crop_pixels

        local_src = self.ensure_local_media(item)
        if local_src is None or not local_src.is_file():
            raise WriteError(f"Could not download {item.display_name} from B2")
        clamped = _clamp_rect_for_item(item, local_src, rect)
        ext = (item.ext or local_src.suffix.lstrip(".") or "png").lower()

        with tempfile.TemporaryDirectory(prefix="eagle-s3-crop-") as tmpdir:
            if mode == "overwrite":
                out_path = Path(tmpdir) / f"{item.name}.{ext}"
                _write_crop_pixels(local_src, out_path, clamped, ext)
                return self.replace_item_media(item.id, out_path)
            stem = f"{item.name}_crop"
            out_path = Path(tmpdir) / f"{stem}.{ext}"
            _write_crop_pixels(local_src, out_path, clamped, ext)
            res = self.import_path(
                out_path,
                move_source=False,
                dup_policy="new",
                check_complete=False,
            )
            if not res.ok or not res.item_id:
                raise WriteError(res.error or "Failed to upload cropped image to B2")
            return self.items_by_id[res.item_id]

    def crop_audio(self, item: Item, start_s: float, end_s: float, *, mode: str = "overwrite") -> Item:
        """Crop audio *item* to [start_s, end_s] and upload to B2."""
        from audio_crop import write_audio_segment

        local_src = self.ensure_local_media(item)
        if local_src is None or not local_src.is_file():
            raise WriteError(f"Could not download {item.display_name} from B2")
        ext = (item.ext or local_src.suffix.lstrip(".") or "mp3").lower()

        with tempfile.TemporaryDirectory(prefix="eagle-s3-acrop-") as tmpdir:
            if mode == "overwrite":
                out_path = Path(tmpdir) / f"{item.name}.{ext}"
                write_audio_segment(local_src, out_path, start_s, end_s)
                return self.replace_item_media(item.id, out_path)
            out_path = Path(tmpdir) / f"{item.name}_crop.{ext}"
            write_audio_segment(local_src, out_path, start_s, end_s)
            res = self.import_path(
                out_path,
                move_source=False,
                dup_policy="new",
                check_complete=False,
            )
            if not res.ok or not res.item_id:
                raise WriteError(res.error or "Failed to upload cropped audio to B2")
            return self.items_by_id[res.item_id]

    def crop_video_as_new(self, item: Item, rect: Any) -> Item:
        """Crop video *item* to *rect* and upload as a new H.264 item in B2."""
        from crop import write_video_crop

        local_src = self.ensure_local_media(item)
        if local_src is None or not local_src.is_file():
            raise WriteError(f"Could not download {item.display_name} from B2")
        with tempfile.TemporaryDirectory(prefix="eagle-s3-vcrop-") as tmpdir:
            out_path = Path(tmpdir) / f"{item.name}_9x16.mp4"
            write_video_crop(local_src, out_path, rect)
            res = self.import_path(
                out_path,
                move_source=False,
                dup_policy="new",
                check_complete=False,
            )
            if not res.ok or not res.item_id:
                raise WriteError(res.error or "Failed to upload cropped video to B2")
            return self.items_by_id[res.item_id]

    def trim_video_as_new(self, item: Item, start_s: float, end_s: float) -> Item:
        """Cut video *item* to [start_s, end_s] and upload as a new H.264 item in B2."""
        from video_trim import _compact_time, write_video_segment

        local_src = self.ensure_local_media(item)
        if local_src is None or not local_src.is_file():
            raise WriteError(f"Could not download {item.display_name} from B2")
        with tempfile.TemporaryDirectory(prefix="eagle-s3-vtrim-") as tmpdir:
            out_path = (
                Path(tmpdir)
                / f"{item.name}_cut_{_compact_time(start_s)}-{_compact_time(end_s)}.mp4"
            )
            write_video_segment(local_src, out_path, start_s, end_s)
            res = self.import_path(
                out_path,
                move_source=False,
                dup_policy="new",
                check_complete=False,
            )
            if not res.ok or not res.item_id:
                raise WriteError(res.error or "Failed to upload trimmed video to B2")
            return self.items_by_id[res.item_id]

    def save_video_frame_as_new(
        self, item: Item, seconds: float, *, last_frame: bool = False
    ) -> Item:
        """Extract a still frame from video *item* and upload as a new PNG item in B2."""
        from import_media import _frame_item_name, extract_video_frame

        local_src = self.ensure_local_media(item)
        if local_src is None or not local_src.is_file():
            raise WriteError(f"Could not download {item.display_name} from B2")
        with tempfile.TemporaryDirectory(prefix="eagle-s3-frame-") as tmpdir:
            stem = _frame_item_name(item.name, seconds)
            out_path = Path(tmpdir) / f"{stem}.png"
            extract_video_frame(local_src, out_path, seconds, last_frame=last_frame)
            res = self.import_path(
                out_path,
                move_source=False,
                dup_policy="new",
                check_complete=False,
            )
            if not res.ok or not res.item_id:
                raise WriteError(res.error or "Failed to upload extracted frame to B2")
            return self.items_by_id[res.item_id]

    # ── Trash purge ───────────────────────────────────────────────────

    def purge_trashed(
        self,
        *,
        older_than_days: float = 30.0,
        dry_run: bool = False,
        compact: bool = True,
    ) -> dict[str, Any]:
        """Permanently delete soft-deleted items (and their B2 blobs) older than *older_than_days*.

        Syncs latest events first so items recently restored on another peer are never purged.
        """
        self.refresh_changed_items()
        now_ms = _now_ms()
        cutoff_ms = now_ms - int(max(0.0, float(older_than_days)) * 86_400_000)

        targets: list[tuple[Item, CloudRecord]] = []
        skipped_recent = 0
        with self._lock:
            for it in self.items:
                if not it.is_deleted:
                    continue
                stamp = int(it.modification_time or it.btime or 0)
                if older_than_days > 0 and stamp > cutoff_ms:
                    skipped_recent += 1
                    continue
                targets.append((it, self._cloud_records.get(it.id, CloudRecord())))

        reclaimed_bytes = sum(int(it.size or 0) for it, _ in targets)
        if dry_run or not targets:
            return {
                "ok": True,
                "dry_run": bool(dry_run),
                "older_than_days": older_than_days,
                "purged_items": len(targets),
                "skipped_recent_trash": skipped_recent,
                "reclaimed_bytes": reclaimed_bytes,
                "deleted_objects": 0,
                "sample_ids": [it.id for it, _ in targets[:10]],
            }

        deleted_objects = 0
        errors: list[str] = []
        purged_ids: list[str] = []
        for it, rec in targets:
            item_ok = True
            for key in (rec.media_key, rec.thumb_key):
                if not key:
                    continue
                try:
                    if self.s3.delete_object(key):
                        deleted_objects += 1
                except S3Error as exc:
                    errors.append(f"{it.id} ({key}): {exc}")
                    item_ok = False
            if item_ok:
                purged_ids.append(it.id)
                try:
                    if rec.media_key:
                        p = self.cache.media.directory / self.cache.media_filename(it, rec.media_key)
                        p.unlink(missing_ok=True)
                    if rec.thumb_key:
                        tp = self.cache.thumbs.directory / self.cache.thumb_filename(it, rec.thumb_key)
                        tp.unlink(missing_ok=True)
                except OSError:
                    pass

        snapshot_key = ""
        if purged_ids:
            self._publish_event({"op": "item_purge", "item_ids": purged_ids})
            if compact:
                snapshot_key = self.compact_snapshot()

        return {
            "ok": not errors,
            "dry_run": False,
            "older_than_days": older_than_days,
            "purged_items": len(purged_ids),
            "skipped_recent_trash": skipped_recent,
            "reclaimed_bytes": reclaimed_bytes,
            "deleted_objects": deleted_objects,
            "snapshot_key": snapshot_key,
            "errors": errors[:20],
        }
