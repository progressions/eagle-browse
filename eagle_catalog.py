"""Disposable local SQLite index for Eagle Browse startup.

The scanner owns directory enumeration, sort order and retries. Only reuse
rows whose directory and metadata file still match the original snapshot.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import sqlite3
import stat
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Iterator

from library import (
    Item, _file_stamp, _filename, _is_thumbnail, _item_from_dir, _item_from_metadata,
    _original_names,
)

_LOG = logging.getLogger(__name__)
_SCHEMA = """
CREATE TABLE IF NOT EXISTS items (
    directory TEXT PRIMARY KEY,
    dir_stamp TEXT NOT NULL,
    meta_stamp TEXT NOT NULL,
    item_id TEXT NOT NULL,
    added_ms INTEGER NOT NULL,
    original TEXT NOT NULL,
    thumbnail TEXT,
    metadata TEXT NOT NULL,
    checksum BLOB NOT NULL
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS by_id ON items(item_id);
CREATE INDEX IF NOT EXISTS by_import ON items(added_ms);
"""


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
    return directory / f"{key}-v2.sqlite3"


def _metadata(item: Item) -> str:
    # Only persist fields the local item parser uses. Exclude arbitrary
    # sidecar fields, color palettes and binary media. Notes can be private.
    return json.dumps({
        "name": item.name, "ext": item.ext, "tags": item.tags, "folders": item.folders,
        "isDeleted": item.is_deleted, "size": item.size, "width": item.width,
        "height": item.height, "annotation": item.annotation,
        "modificationTime": item.modification_time, "mtime": item.created_time,
        "star": item.star, "duration": item.duration,
    }, separators=(",", ":"))


def _checksum(row: tuple) -> bytes:
    """Detect accidental changes to any column, including valid-looking JSON."""
    return hashlib.sha256(json.dumps(row).encode()).digest()


def _cached_item(directory: Path, meta: tuple[int, int, int, int], row: tuple) -> Item:
    _, _, iid, added, original, thumb, payload, checksum = row
    if iid != directory.name.removesuffix(".info"):
        raise ValueError("cached ID does not match item directory")
    if checksum != _checksum((directory.name, *row[:-1])):
        raise ValueError("damaged cached record")
    if not _filename(original) or _is_thumbnail(original) or original.lower() == "metadata.json":
        raise ValueError("invalid original filename")
    if thumb is not None and (
        not _filename(thumb) or not _is_thumbnail(thumb)
        or not os.path.isfile(f"{directory}/{thumb}")
    ):
        raise ValueError("invalid or missing thumbnail")
    raw = json.loads(payload)
    if not isinstance(raw, dict) or not isinstance(raw.get("name"), str):
        raise ValueError("invalid cached metadata")
    if not isinstance(raw.get("tags"), list) or not isinstance(raw.get("folders"), list):
        raise ValueError("invalid cached lists")

    # A link target can disappear or a renamed file can change size without
    # changing either stamp. Apply the same size check as the disk fallback.
    info = os.stat(f"{directory}/{original}")
    if not stat.S_ISREG(info.st_mode):
        raise ValueError("missing original")
    if (raw.get("size") and info.st_size != raw["size"]
            and original not in _original_names(raw["name"], raw["ext"])):
        raise ValueError("renamed original no longer matches")
    raw.update(id=iid, btime=added)
    return _item_from_metadata(
        directory, raw, meta, directory / original,
        directory / thumb if thumb else None,
    )


class Catalog:
    def __init__(self, db: sqlite3.Connection):
        self.db = db
        db.executescript(_SCHEMA)
        self.version = db.execute("PRAGMA data_version").fetchone()[0]
        self.unseen = {
            row[0]: row[1:] for row in db.execute(
                "SELECT directory, dir_stamp, meta_stamp, item_id, added_ms, "
                "original, thumbnail, metadata, checksum FROM items"
            )
        }
        self.updates = []
        self.invalid = []
        self.hits = 0

    def read(self, directory: Path) -> Item | None:
        stamp = _file_stamp(directory)
        row = self.unseen.pop(directory.name, None)
        if row is not None and stamp is not None and row[0] == str(stamp):
            meta = _file_stamp(f"{directory}/metadata.json")
            if meta is not None and row[1] == str(meta):
                try:
                    item = _cached_item(directory, meta, row)
                except (OSError, ValueError, TypeError, AttributeError, KeyError, OverflowError):
                    pass  # Replace a malformed row from the authoritative sidecar.
                else:
                    self.hits += 1
                    return item

        item = _item_from_dir(directory)
        # A symlink target can reappear without changing the .info stamp.
        if (item is None or item.meta_stamp is None or stamp is None
                or item.preview_only or item.dangling_media_link):
            if row is not None:
                self.invalid.append(directory.name)
        else:
            data = (
                directory.name, str(stamp), str(item.meta_stamp), item.id, item.btime,
                item.path.name, item.thumb.name if item.thumb else None, _metadata(item),
            )
            self.updates.append((*data, _checksum(data)))
        return item

    def commit(self) -> None:
        """Only reconcile after a complete enumeration. Keep the write lock short."""
        if not (self.updates or self.invalid or self.unseen):
            return
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            if self.version != self.db.execute("PRAGMA data_version").fetchone()[0]:
                return  # Another loader committed during our scan.
            self.db.executemany(
                "DELETE FROM items WHERE directory = ?",
                ((name,) for name in [*self.unseen, *self.invalid]),
            )
            self.db.executemany(
                "INSERT OR REPLACE INTO items VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                self.updates,
            )


@contextmanager
def local_catalog(root: Path) -> Iterator[Catalog | None]:
    """A cache failure must never prevent the normal disk scan or a launch."""
    try:
        path = catalog_path(root)
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if path.is_symlink():
            raise ValueError("catalog path is a symbolic link")
        # SQLite inherits the mode of an existing database.
        if not path.exists():
            path.touch(mode=0o600, exist_ok=False)
        db = sqlite3.connect(path, timeout=0.2)
    except (OSError, ValueError, sqlite3.Error) as exc:
        _LOG.warning("SQLite catalog unavailable, scanning files: %s", exc)
        yield None
        return
    with closing(db):
        try:
            catalog = Catalog(db)
        except sqlite3.Error as exc:
            _LOG.warning("Cannot read SQLite catalog, scanning files: %s", exc)
            yield None
            return
        yield catalog
        try:
            catalog.commit()
        except (sqlite3.Error, OverflowError, UnicodeError) as exc:
            _LOG.warning("Cannot update SQLite catalog: %s", exc)
