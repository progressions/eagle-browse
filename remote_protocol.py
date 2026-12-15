"""Shared JSON wire protocol for Eagle Browse remote library mode."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from library import (
    Folder,
    Item,
    SmartFolder,
    _is_thumbnail,
    _parse_folders,
    _parse_smart_folders,
)
from write import canonicalize_tags

PROTOCOL_VERSION = 1


def serialize_folder(folder: Folder) -> dict[str, Any]:
    return {
        "id": folder.id,
        "name": folder.name,
        "tags": list(folder.tags),
        "children": [serialize_folder(c) for c in folder.children],
    }


def serialize_folders(folders: list[Folder]) -> list[dict[str, Any]]:
    return [serialize_folder(f) for f in folders]


def deserialize_folders(
    raw: list[dict[str, Any]] | None,
) -> tuple[list[Folder], dict[str, Folder]]:
    return _parse_folders(raw or [])


def serialize_smart_folder(sf: SmartFolder) -> dict[str, Any]:
    return {
        "id": sf.id,
        "name": sf.name,
        "conditions": list(sf.conditions),
        "children": [serialize_smart_folder(c) for c in sf.children],
    }


def serialize_smart_folders(
    smart_folders: list[SmartFolder],
) -> list[dict[str, Any]]:
    return [serialize_smart_folder(sf) for sf in smart_folders]


def deserialize_smart_folders(
    raw: list[dict[str, Any]] | None,
) -> tuple[list[SmartFolder], dict[str, SmartFolder]]:
    return _parse_smart_folders(raw or [])


def serialize_item(item: Item) -> dict[str, Any]:
    """Serialize one Item for snapshot or delta transfer (no disk stat I/O)."""
    has_thumb = bool(item.thumb is not None or item.is_image)
    remote_path = item.remote_path or str(item.path)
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
        "remote_path": remote_path,
        "has_thumb": has_thumb,
        "has_media": item.has_media if item.is_remote else not item.preview_only,
    }


def deserialize_item(raw: dict[str, Any]) -> Item:
    """Reconstruct a remote Item from wire JSON."""
    item_id = str(raw["id"])
    name = str(raw.get("name") or item_id)
    ext = str(raw.get("ext") or "").lstrip(".")
    tags = canonicalize_tags(raw.get("tags") or [])
    folders = [str(f) for f in (raw.get("folders") or []) if f]
    star_raw = raw.get("star")
    try:
        star = int(star_raw) if star_raw is not None else None
    except (TypeError, ValueError):
        star = None
    dur_raw = raw.get("duration")
    try:
        duration = float(dur_raw) if dur_raw is not None else None
    except (TypeError, ValueError):
        duration = None
    remote_path = str(raw.get("remote_path") or f"{name}.{ext}" if ext else name)
    has_thumb = bool(raw.get("has_thumb", False))
    # Older servers may advertise the thumbnail as the original.
    has_media = bool(raw.get("has_media", True)) and not _is_thumbnail(remote_path)
    return Item(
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


def apply_item_dict(item: Item, raw: dict[str, Any]) -> None:
    """Update an existing remote Item in place from wire JSON."""
    updated = deserialize_item(raw)
    item.name = updated.name
    item.ext = updated.ext
    item.tags = updated.tags
    item.folders = updated.folders
    item.path = updated.path
    item.is_deleted = updated.is_deleted
    item.size = updated.size
    item.width = updated.width
    item.height = updated.height
    item.annotation = updated.annotation
    item.modification_time = updated.modification_time
    item.btime = updated.btime
    item.created_time = updated.created_time
    item.star = updated.star
    item.duration = updated.duration
    item.tag_set = updated.tag_set
    item.folder_set = updated.folder_set
    item.name_lower = updated.name_lower
    item.ext_lower = updated.ext_lower
    item.remote_path = updated.remote_path
    item.remote_has_thumb = updated.remote_has_thumb
    item.remote_has_media = updated.remote_has_media
