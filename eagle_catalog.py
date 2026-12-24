"""Disposable local SQLite index (v3) for fast Eagle Browse startup.

Dropbox / local Eagle files remain the source of truth. The SQLite database is
normalized (typed columns, WAL mode) so startup can load a cached library
snapshot without per-item filesystem stat() calls or JSON parsing, then
reconcile against disk asynchronously.
"""

from __future__ import annotations

import gc
import hashlib
import json
import logging
import os
import sqlite3
import stat
import time
import zlib
from contextlib import closing, contextmanager
from pathlib import Path, PosixPath
from typing import Iterable, Iterator

from library import (
    Item,
    _file_stamp,
    _filename,
    _is_thumbnail,
    _item_from_dir,
    _original_names,
)

_LOG = logging.getLogger(__name__)
_SEP = "\x1f"
_JSON_PREFIX = "\x1ejson:"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS items (
    directory TEXT PRIMARY KEY,
    dir_ino INTEGER NOT NULL,
    dir_mtime_ns INTEGER NOT NULL,
    dir_ctime_ns INTEGER NOT NULL,
    dir_size INTEGER NOT NULL,
    meta_ino INTEGER NOT NULL,
    meta_mtime_ns INTEGER NOT NULL,
    meta_ctime_ns INTEGER NOT NULL,
    meta_size INTEGER NOT NULL,
    item_id TEXT NOT NULL,
    name TEXT NOT NULL,
    ext TEXT NOT NULL,
    tags TEXT NOT NULL,
    folders TEXT NOT NULL,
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
    original TEXT NOT NULL,
    thumbnail TEXT,
    sort_ms INTEGER NOT NULL,
    checksum INTEGER NOT NULL
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS by_id ON items(item_id);
CREATE INDEX IF NOT EXISTS by_sort ON items(sort_ms DESC);
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
) WITHOUT ROWID;
"""

_SELECT_ALL_COLS = (
    "directory, dir_ino, dir_mtime_ns, dir_ctime_ns, dir_size, "
    "meta_ino, meta_mtime_ns, meta_ctime_ns, meta_size, "
    "item_id, name, ext, tags, folders, is_deleted, size, width, height, "
    "annotation, modification_time, btime, created_time, star, duration, "
    "original, thumbnail, sort_ms, checksum"
)

_INSERT_SQL = (
    "INSERT OR REPLACE INTO items VALUES ("
    "?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?"
    ")"
)


def catalog_enabled() -> bool:
    """True unless the user explicitly disables the local SQLite catalog."""
    raw = (os.environ.get("EAGLE_BROWSE_SQLITE") or "").strip().lower()
    if raw in ("0", "false", "no", "off"):
        return False
    return True


def catalog_path(root: Path) -> Path:
    """Use a private, per-library directory. Version the rebuildable format."""
    root = root.resolve()
    cache = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache")
    if not cache.is_absolute():
        raise ValueError("XDG_CACHE_HOME must be absolute")
    directory = (cache / "eagle-browse" / "catalog").resolve()
    if directory.is_relative_to(root) or directory.is_relative_to((Path.home() / "Dropbox").resolve()):
        raise ValueError("catalog must be outside the library and Dropbox")
    key = hashlib.sha256(os.fsencode(root)).hexdigest()
    return directory / f"{key}-v3.sqlite3"


def _encode_list(values: list[str]) -> str:
    if not values:
        return ""
    for v in values:
        if _SEP in v or v.startswith(_JSON_PREFIX) or "\x1e" in v:
            return _JSON_PREFIX + json.dumps(values, separators=(",", ":"))
    return _SEP.join(values)


def _decode_list(raw: str) -> list[str]:
    if not raw:
        return []
    if raw.startswith(_JSON_PREFIX):
        parsed = json.loads(raw[len(_JSON_PREFIX) :])
        if not isinstance(parsed, list) or not all(isinstance(x, str) for x in parsed):
            raise ValueError("invalid cached list")
        return parsed
    return raw.split(_SEP)


def _sort_ms(btime: int, modification_time: int, now_ms: int) -> int:
    if 0 < btime <= now_ms + 60_000:
        return btime
    return modification_time


def _row_checksum(data: tuple) -> int:
    """Fast C-level integrity checksum over every non-checksum column."""
    parts = [repr(x) for x in data]
    return zlib.crc32("\x1e".join(parts).encode("utf-8")) & 0xFFFFFFFF


def _pack_item(
    dir_name: str,
    dir_stamp: tuple[int, int, int, int],
    item: Item,
    now_ms: int,
) -> tuple:
    meta_stamp = item.meta_stamp
    assert meta_stamp is not None
    orig_name = item.path.name
    thumb_name = item.thumb.name if item.thumb is not None else None
    sms = _sort_ms(int(item.btime or 0), int(item.modification_time or 0), now_ms)
    data = (
        dir_name,
        dir_stamp[0],
        dir_stamp[1],
        dir_stamp[2],
        dir_stamp[3],
        meta_stamp[0],
        meta_stamp[1],
        meta_stamp[2],
        meta_stamp[3],
        item.id,
        item.name,
        item.ext,
        _encode_list(item.tags),
        _encode_list(item.folders),
        1 if item.is_deleted else 0,
        int(item.size or 0),
        int(item.width or 0),
        int(item.height or 0),
        item.annotation or "",
        int(item.modification_time or 0),
        int(item.btime or 0),
        int(item.created_time or 0),
        item.star,
        item.duration,
        orig_name,
        thumb_name,
        sms,
    )
    return (*data, _row_checksum(data))


def _item_from_row(
    images_prefix: str,
    dname: str,
    meta_stamp: tuple[int, int, int, int],
    iid: str,
    name: str,
    ext: str,
    tags_s: str,
    folders_s: str,
    is_del: int,
    size: int,
    width: int,
    height: int,
    annotation: str,
    modification_time: int,
    btime: int,
    created_time: int,
    star: int | None,
    duration: float | None,
    original: str,
    thumb: str | None,
    *,
    empty_fs: frozenset[str] = frozenset(),
) -> Item:
    tags = _decode_list(tags_s)
    folders = _decode_list(folders_s)
    dir_str = images_prefix + dname
    dir_path = Path(dir_str)
    orig_path = Path(dir_str + "/" + original)
    thumb_path = Path(dir_str + "/" + thumb) if thumb is not None else None
    return Item(
        id=iid,
        name=name,
        ext=ext,
        tags=tags,
        folders=folders,
        path=orig_path,
        thumb=thumb_path,
        is_deleted=bool(is_del),
        size=int(size),
        width=int(width),
        height=int(height),
        annotation=annotation,
        modification_time=int(modification_time),
        btime=int(btime),
        created_time=int(created_time),
        star=star,
        duration=duration,
        item_dir=dir_path,
        tag_set=frozenset(tags) if tags else empty_fs,
        folder_set=frozenset(folders) if folders else empty_fs,
        name_lower=name.lower(),
        ext_lower=ext.lower(),
        meta_stamp=meta_stamp,
    )


def _validated_item(
    dir_str: str,
    dname: str,
    meta: tuple[int, int, int, int],
    row: tuple,
) -> Item:
    (
        _di, _dm, _dc, _ds,
        _mi, _mm, _mc, _ms,
        iid, name, ext, tags_s, folders_s, is_del, size, width, height,
        annotation, modification_time, btime, created_time, star, duration,
        original, thumb, _sms, checksum,
    ) = row
    if iid != dname.removesuffix(".info"):
        raise ValueError("cached ID does not match item directory")
    if checksum != _row_checksum((dname, *row[:-1])):
        raise ValueError("damaged cached record")
    if not isinstance(name, str) or not isinstance(ext, str):
        raise ValueError("invalid cached metadata")
    if not _filename(original) or _is_thumbnail(original) or original.lower() == "metadata.json":
        raise ValueError("invalid original filename")
    if thumb is not None and (
        not _filename(thumb) or not _is_thumbnail(thumb)
        or not os.path.isfile(f"{dir_str}/{thumb}")
    ):
        raise ValueError("invalid or missing thumbnail")

    # A link target can disappear or a renamed file can change size without
    # changing either stamp. Apply the same size check as the disk fallback.
    info = os.stat(f"{dir_str}/{original}")
    if not stat.S_ISREG(info.st_mode):
        raise ValueError("missing original")
    if (size and info.st_size != size
            and original not in _original_names(name, ext)):
        raise ValueError("renamed original no longer matches")

    tags = _decode_list(tags_s)
    folders = _decode_list(folders_s)
    dir_path = Path(dir_str)
    return Item(
        id=iid,
        name=name,
        ext=ext,
        tags=tags,
        folders=folders,
        path=Path(f"{dir_str}/{original}"),
        thumb=Path(f"{dir_str}/{thumb}") if thumb is not None else None,
        is_deleted=bool(is_del),
        size=int(size),
        width=int(width),
        height=int(height),
        annotation=annotation,
        modification_time=int(modification_time),
        btime=int(btime),
        created_time=int(created_time),
        star=star,
        duration=duration,
        item_dir=dir_path,
        tag_set=frozenset(tags),
        folder_set=frozenset(folders),
        name_lower=name.lower(),
        ext_lower=ext.lower(),
        meta_stamp=meta,
    )


def _open_db(root: Path, *, readonly: bool = False) -> sqlite3.Connection:
    path = catalog_path(root)
    if path.is_symlink():
        raise ValueError("catalog path is a symbolic link")
    if readonly:
        if not path.is_file():
            raise FileNotFoundError(path)
        return sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=0.2)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    # SQLite inherits the mode of an existing database.
    if not path.exists():
        path.touch(mode=0o600, exist_ok=False)
    db = sqlite3.connect(path, timeout=0.2)
    try:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA synchronous=NORMAL")
    except Exception:
        db.close()
        raise
    return db


_SELECT_SNAPSHOT_COLS = (
    "directory, meta_ino, meta_mtime_ns, meta_ctime_ns, meta_size, "
    "item_id, name, ext, tags, folders, is_deleted, size, width, height, "
    "annotation, modification_time, btime, created_time, star, duration, "
    "original, thumbnail, sort_ms"
)


def load_snapshot(root: Path) -> tuple[list[Item], dict[str, Item], tuple[int, int, int, int] | None] | None:
    """Fast optimistic load directly from SQLite v3 with zero startup stat() calls.

    Returns ``(items, items_by_id, cached_images_stamp)`` or ``None`` if the
    catalog does not exist, is empty, or fails structural validation.
    """
    try:
        db = _open_db(root, readonly=True)
    except (OSError, ValueError, sqlite3.Error):
        return None

    with closing(db):
        try:
            rows = db.execute(f"SELECT {_SELECT_SNAPSHOT_COLS} FROM items").fetchall()
            if not rows:
                return None
            stamp_row = db.execute(
                "SELECT value FROM meta WHERE key = 'images_stamp'"
            ).fetchone()
        except sqlite3.Error as exc:
            _LOG.warning("Cannot read SQLite catalog snapshot, falling back: %s", exc)
            return None

    cached_images_stamp: tuple[int, int, int, int] | None = None
    if stamp_row is not None:
        try:
            parts = tuple(int(p) for p in stamp_row[0].split(","))
            if len(parts) == 4:
                cached_images_stamp = parts  # type: ignore[assignment]
        except (ValueError, TypeError):
            cached_images_stamp = None

    images_prefix = str(root / "images") + os.sep
    now_ms = int(time.time() * 1000)
    max_btime = now_ms + 60_000

    # Sort by added/modified timestamp descending (matching EagleLibrary.load).
    # Fast path uses precomputed sort_ms unless btime was in the future.
    rows.sort(
        key=lambda r: r[16] if (0 < r[16] <= max_btime) else r[15],
        reverse=True,
    )

    items: list[Item] = []
    items_by_id: dict[str, Item] = {}
    empty_fs: frozenset[str] = frozenset()
    append = items.append
    _Path = PosixPath if os.name == "posix" else Path
    _fs = frozenset
    _sep = _SEP
    _jp = _JSON_PREFIX
    _decode = _decode_list
    _Item = Item

    gc_was_enabled = gc.isenabled()
    gc.disable()
    try:
        for row in rows:
            (
                dname,
                mi, mm, mc, ms,
                iid, name, ext, tags_s, folders_s, is_del, size, width, height,
                annotation, modification_time, btime, created_time, star, duration,
                original, thumb, _sms,
            ) = row
            if not dname.endswith(".info") or iid != dname[:-5]:
                return None
            if not original or "/" in original or "\0" in original or original in (".", ".."):
                return None
            if thumb is not None and (not thumb or "/" in thumb or "\0" in thumb or thumb in (".", "..")):
                return None
            tags = (
                _decode(tags_s)
                if tags_s.startswith(_jp)
                else (tags_s.split(_sep) if tags_s else [])
            )
            folders = (
                _decode(folders_s)
                if folders_s.startswith(_jp)
                else (folders_s.split(_sep) if folders_s else [])
            )
            dstr = images_prefix + dname
            it = _Item(
                iid,
                name,
                ext,
                tags,
                folders,
                _Path(dstr + "/" + original),
                _Path(dstr + "/" + thumb) if thumb is not None else None,
                bool(is_del),
                size,
                width,
                height,
                annotation,
                modification_time,
                btime,
                created_time,
                star,
                duration,
                _Path(dstr),
                _fs(tags) if tags else empty_fs,
                _fs(folders) if folders else empty_fs,
                name.lower(),
                ext.lower(),
                (mi, mm, mc, ms),
            )
            append(it)
            items_by_id[iid] = it
    except (ValueError, TypeError, json.JSONDecodeError) as exc:
        _LOG.warning("Malformed SQLite snapshot, falling back to scan: %s", exc)
        return None
    finally:
        if gc_was_enabled:
            gc.enable()

    return items, items_by_id, cached_images_stamp


def upsert_items(root: Path, items: Iterable[Item]) -> None:
    """Best-effort incremental upsert of updated/imported items into SQLite v3."""
    rows: list[tuple] = []
    invalid_dirs: list[tuple[str]] = []
    now_ms = int(time.time() * 1000)
    for item in items:
        item_dir = item.item_dir
        if item_dir is None:
            continue
        dname = item_dir.name
        dir_stamp = _file_stamp(item_dir)
        meta_stamp = _file_stamp(f"{item_dir}/metadata.json")
        if (
            dir_stamp is None
            or meta_stamp is None
            or item.preview_only
            or item.dangling_media_link
        ):
            invalid_dirs.append((dname,))
            continue
        item.meta_stamp = meta_stamp
        rows.append(_pack_item(dname, dir_stamp, item, now_ms))
    if not rows and not invalid_dirs:
        return
    try:
        db = _open_db(root, readonly=False)
    except (OSError, ValueError, sqlite3.Error):
        return
    with closing(db):
        try:
            db.executescript(_SCHEMA)
            with db:
                db.execute("BEGIN IMMEDIATE")
                if invalid_dirs:
                    db.executemany("DELETE FROM items WHERE directory = ?", invalid_dirs)
                if rows:
                    db.executemany(_INSERT_SQL, rows)
        except (sqlite3.Error, OverflowError, UnicodeError):
            pass


class Catalog:
    def __init__(self, db: sqlite3.Connection, images_stamp: tuple[int, int, int, int] | None = None):
        self.db = db
        self.images_stamp = images_stamp
        db.executescript(_SCHEMA)
        self.version = db.execute("PRAGMA data_version").fetchone()[0]
        self.unseen: dict[str, tuple] = {
            row[0]: row[1:]
            for row in db.execute(f"SELECT {_SELECT_ALL_COLS} FROM items")
        }
        self.updates: list[tuple] = []
        self.invalid: list[str] = []
        self.hits = 0
        self._now_ms = int(time.time() * 1000)

    def read(self, directory: Path | str) -> Item | None:
        if isinstance(directory, Path):
            dir_str = str(directory)
            dname = directory.name
        else:
            dir_str = directory
            dname = os.path.basename(dir_str)
        stamp = _file_stamp(dir_str)
        row = self.unseen.pop(dname, None)
        if row is not None and stamp is not None and row[0:4] == stamp:
            meta = _file_stamp(f"{dir_str}/metadata.json")
            if meta is not None and row[4:8] == meta:
                try:
                    item = _validated_item(dir_str, dname, meta, row)
                except (OSError, ValueError, TypeError, AttributeError, KeyError, OverflowError):
                    pass  # Replace a malformed row from the authoritative sidecar.
                else:
                    self.hits += 1
                    return item

        dir_path = directory if isinstance(directory, Path) else Path(dir_str)
        item = _item_from_dir(dir_path)
        # A symlink target can reappear without changing the .info stamp.
        if (item is None or item.meta_stamp is None or stamp is None
                or item.preview_only or item.dangling_media_link):
            if row is not None:
                self.invalid.append(dname)
        else:
            self.updates.append(_pack_item(dname, stamp, item, self._now_ms))
        return item

    def commit(self) -> None:
        """Only reconcile after a complete enumeration. Keep the write lock short."""
        if not (self.updates or self.invalid or self.unseen):
            return
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            if self.version != self.db.execute("PRAGMA data_version").fetchone()[0]:
                return  # Another loader committed during our scan.
            if self.unseen or self.invalid:
                self.db.executemany(
                    "DELETE FROM items WHERE directory = ?",
                    ((name,) for name in [*self.unseen, *self.invalid]),
                )
            if self.updates:
                self.db.executemany(_INSERT_SQL, self.updates)
            if self.images_stamp is not None:
                self.db.execute(
                    "INSERT OR REPLACE INTO meta (key, value) VALUES ('images_stamp', ?)",
                    (",".join(str(x) for x in self.images_stamp),),
                )


@contextmanager
def local_catalog(
    root: Path,
    *,
    images_stamp: tuple[int, int, int, int] | None = None,
) -> Iterator[Catalog | None]:
    """A cache failure must never prevent the normal disk scan or a launch."""
    try:
        db = _open_db(root, readonly=False)
    except (OSError, ValueError, sqlite3.Error) as exc:
        _LOG.warning("SQLite catalog unavailable, scanning files: %s", exc)
        yield None
        return
    with closing(db):
        try:
            catalog = Catalog(db, images_stamp=images_stamp)
        except sqlite3.Error as exc:
            _LOG.warning("Cannot read SQLite catalog, scanning files: %s", exc)
            yield None
            return
        yield catalog
        try:
            catalog.commit()
        except (sqlite3.Error, OverflowError, UnicodeError) as exc:
            _LOG.warning("Cannot update SQLite catalog: %s", exc)
