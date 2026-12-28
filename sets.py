"""Asset sets — families of related stills and videos, joined by a set: tag."""

from __future__ import annotations

import re
from typing import Any, Iterable

SET_PREFIX = "set:"

# Eagle item ids are M + 12 chars from 0-9A-Z (import_media / write).
EAGLE_ID_RE = re.compile(r"(?<![0-9A-Za-z])(M[0-9A-Za-z]{12})(?![0-9A-Za-z])", re.I)


def is_set_tag(tag: str) -> bool:
    return bool(tag) and tag.startswith(SET_PREFIX)


def mint_set_tag(item_id: str) -> str:
    """`set:` plus the item id, stored lowercase like every other tag."""
    from write import normalize_tag

    return normalize_tag(f"{SET_PREFIX}{item_id}")


def set_tags_of(item: Any) -> list[str]:
    return [t for t in (getattr(item, "tags", None) or []) if is_set_tag(t)]


def set_tag_of(item: Any) -> str | None:
    tags = set_tags_of(item)
    return tags[0] if tags else None


def collapse_sets(items: Iterable[Any]) -> list[Any]:
    """Keep the first sorted, filtered member of each set, plus ungrouped items.

    Use the same primary set as the grid badge and inspector for legacy items
    with multiple set tags. Collapse the full result before pagination.
    """
    seen: set[str] = set()
    result = []
    for item in items:
        tag = set_tag_of(item)
        if tag:
            if tag in seen:
                continue
            seen.add(tag)
        result.append(item)
    return result


def ensure_set_tag(library_root: Any, source: Any) -> str:
    """Return source's set: tag, writing it onto source if it had none.

    Call while the library write lock is already held (inside write_session).
    Updates source.tags / tag_set in memory when the sidecar write succeeds.
    """
    from pathlib import Path

    from write import apply_tags, load_item_metadata, save_item_metadata

    tag = set_tag_of(source)
    if not tag:
        tag = mint_set_tag(str(getattr(source, "id", "") or ""))
    if not tag:
        return tag
    extras = [t for t in set_tags_of(source) if t != tag]
    tag_set = getattr(source, "tag_set", None) or frozenset(
        getattr(source, "tags", None) or []
    )
    if tag in tag_set and not extras:
        return tag
    item_dir = getattr(source, "item_dir", None)
    if item_dir is None:
        return tag
    data = load_item_metadata(Path(item_dir))
    apply_tags(data, add_tags=[tag])
    save_item_metadata(Path(library_root), Path(item_dir), data)
    source.tags = list(data.get("tags") or [])
    source.tag_set = frozenset(source.tags)
    return tag


def items_with_set_tag(items: Iterable[Any], tag: str) -> list[Any]:
    want = (tag or "").strip().lower()
    if not want:
        return []
    out: list[Any] = []
    for it in items:
        if getattr(it, "is_deleted", False):
            continue
        tag_set = getattr(it, "tag_set", None)
        if tag_set is not None:
            if want in tag_set:
                out.append(it)
            continue
        if want in (getattr(it, "tags", None) or []):
            out.append(it)
    return out


def eagle_ids_in_text(text: str) -> list[str]:
    """Unique Eagle ids found in a filename or other string, uppercase."""
    seen: list[str] = []
    for m in EAGLE_ID_RE.finditer(text or ""):
        iid = m.group(1).upper()
        if iid not in seen:
            seen.append(iid)
    return seen


def _item_by_id(library: Any, iid: str) -> Any | None:
    by_id = getattr(library, "items_by_id", None) or {}
    it = by_id.get(iid)
    if it is not None:
        return it
    want = iid.upper()
    for key, val in by_id.items():
        if str(key).upper() == want:
            return val
    return None


def join_into_set(library: Any, source: Any, *children: Any) -> str | None:
    """Put source + children on one set: tag. Reuses source's tag, or mints.

    Same rule as the inspector Group button / in-app derivatives.
    Returns the tag, or None if the write failed.
    """
    from write import WriteError

    if source is None:
        return None
    kids = [c for c in children if c is not None and getattr(c, "id", None)]
    tag = set_tag_of(source)
    if tag is None:
        tag = mint_set_tag(source.id)
    ids: list[str] = []

    def _needs_set(it: Any) -> bool:
        have = set_tags_of(it)
        return have != [tag]

    if _needs_set(source):
        ids.append(source.id)
    for child in kids:
        if _needs_set(child):
            ids.append(child.id)
    ids = list(dict.fromkeys(ids))
    if not ids:
        return tag
    try:
        library.update_items_batch(ids, add_tags=[tag])
    except WriteError:
        return None
    return tag


def join_imported_by_name(library: Any, new_item: Any) -> str | None:
    """If the new item's name contains an existing Eagle id, join that set.

    When the new item is a video and more than one id is in the name, prefer
    an image (the still being animated) over another video.
    """
    if new_item is None:
        return None
    name = getattr(new_item, "name", "") or ""
    self_id = getattr(new_item, "id", "")
    candidates: list[Any] = []
    for iid in eagle_ids_in_text(name):
        if iid == self_id:
            continue
        it = _item_by_id(library, iid)
        if it is None or getattr(it, "is_deleted", False):
            continue
        candidates.append(it)
    if not candidates:
        return None
    source = candidates[0]
    if getattr(new_item, "is_video", False):
        for it in candidates:
            if getattr(it, "is_image", False):
                source = it
                break
    tag = join_into_set(library, source, new_item)
    apply_upscale_lineage(library, source, new_item)
    apply_remake_lineage(library, new_item, candidates=candidates, set_tag=tag)
    return tag


# Prefixes that mean "this file is an upscale of the id in the name."
# Do not fire on h3-/ltx-/tt-wan- derivatives.
UPSCALE_NAME_RE = re.compile(
    r"(?i)(?:^|[^a-z0-9])(?:upscale|seedvr2?|rtp-upscale)(?:[^a-z0-9]|$)"
)


def apply_upscale_lineage(library: Any, source: Any, child: Any) -> None:
    """If the new file is an upscale, tag lineage and clear the in-flight mark.

    Child: ``upscale-of-<sourceid>``. Source: add ``upscaled``, drop ``upscaling``.
    Set join is already done by ``join_imported_by_name``.
    """
    from write import WriteError

    name = getattr(child, "name", "") or ""
    if not UPSCALE_NAME_RE.search(name):
        return
    src_id = str(getattr(source, "id", "") or "")
    child_id = str(getattr(child, "id", "") or "")
    if not src_id or not child_id:
        return
    try:
        library.update_items_batch(
            [child_id],
            add_tags=[f"upscale-of-{src_id.lower()}"],
        )
        library.update_items_batch(
            [src_id],
            add_tags=["upscaled"],
            remove_tags=["upscaling"],
        )
    except WriteError:
        return


_REMAKE_CHARACTERS = ("eunbi", "sofie")


def apply_remake_lineage(
    library: Any,
    child: Any,
    *,
    candidates: Iterable[Any] = (),
    set_tag: str | None = None,
) -> list[str]:
    """Mark source ``inspo`` video(s) as remade when a character video imports into their set.

    Adds ``remade``, ``remade-<character>`` (e.g. ``remade-eunbi`` / ``remade-sofie``),
    and ``remade-by:<child_id>`` on matching source inspo video items. Skips stills,
    upscales, and inspo items themselves. Returns the list of updated inspo item ids.
    """
    from write import WriteError

    if child is None or not getattr(child, "is_video", False):
        return []
    child_id = str(getattr(child, "id", "") or "")
    if not child_id:
        return []
    name = str(getattr(child, "name", "") or "")
    if UPSCALE_NAME_RE.search(name):
        return []
    child_tags = {str(t).lower() for t in (getattr(child, "tags", None) or [])}
    if "inspo" in child_tags:
        return []

    name_l = name.lower()
    char_tags = [
        f"remade-{ch}"
        for ch in _REMAKE_CHARACTERS
        if ch in child_tags or ch in name_l
    ]
    if not char_tags:
        return []

    pool: list[Any] = list(candidates)
    if set_tag:
        pool.extend(items_with_set_tag(getattr(library, "items", None) or (), set_tag))

    seen_ids: set[str] = set()
    targets: list[Any] = []
    for it in pool:
        iid = str(getattr(it, "id", "") or "")
        if not iid or iid == child_id or iid in seen_ids:
            continue
        seen_ids.add(iid)
        if getattr(it, "is_deleted", False) or not getattr(it, "is_video", False):
            continue
        it_tags = {str(t).lower() for t in (getattr(it, "tags", None) or [])}
        if "inspo" not in it_tags:
            continue
        targets.append(it)

    if not targets:
        return []

    add_tags = ["remade", *char_tags, f"remade-by:{child_id.lower()}"]
    updated: list[str] = []
    for src in targets:
        existing = {str(t).lower() for t in (getattr(src, "tags", None) or [])}
        missing = [t for t in add_tags if t not in existing]
        if not missing:
            continue
        try:
            library.update_items_batch([src.id], add_tags=missing)
            updated.append(src.id)
        except WriteError:
            continue
    return updated
