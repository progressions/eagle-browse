"""Remote Eagle.cool library client + bounded local LRU disk cache."""

from __future__ import annotations

import gzip
import hashlib
import json
import os
import re
import stat
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable

from config import DEFAULT_REMOTE_CACHE_MB
from library import (
    DurationBackfillBatch,
    EagleLibrary,
    ExternalChanges,
    Folder,
    Item,
    SmartFolder,
)
from remote_protocol import (
    apply_item_dict,
    deserialize_folders,
    deserialize_item,
    deserialize_smart_folders,
)
from write import WriteError

_MIME_TO_EXT: dict[str, str] = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/webp": ".webp",
    "image/gif": ".gif",
    "image/avif": ".avif",
    "image/bmp": ".bmp",
    "image/svg+xml": ".svg",
    "video/mp4": ".mp4",
    "video/webm": ".webm",
    "video/quicktime": ".mov",
    "video/x-matroska": ".mkv",
    "audio/mpeg": ".mp3",
    "audio/wav": ".wav",
    "audio/flac": ".flac",
    "audio/mp4": ".m4a",
    "audio/ogg": ".ogg",
}

# All suffixes written by get_or_fetch_thumb, in common-image-first order.
_THUMB_SUFFIXES = (*dict.fromkeys(_MIME_TO_EXT.values()), ".bin")

_SAFE_SEGMENT_RE = re.compile(r"[^A-Za-z0-9._-]+")
_DOWNLOAD_CHUNK = 65536


def _default_cache_root() -> Path:
    xdg = os.environ.get("XDG_CACHE_HOME")
    base = Path(xdg).expanduser() if xdg else Path.home() / ".cache"
    return base / "eagle-browse" / "remote"


def _server_slug(base_url: str) -> str:
    parsed = urllib.parse.urlsplit(base_url)
    host = (parsed.hostname or "remote").lower()
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    digest = hashlib.sha256(base_url.encode("utf-8")).hexdigest()[:8]
    safe_host = _SAFE_SEGMENT_RE.sub("_", host).strip("_") or "remote"
    return f"{safe_host}-{port}-{digest}"


def _safe_filename(name: str, fallback: str) -> str:
    # Keep human-readable filename while preventing path traversal or NULs.
    cleaned = name.replace("/", "_").replace("\\", "_").replace("\x00", "").strip()
    if not cleaned or cleaned in (".", ".."):
        return fallback
    return cleaned


class RemoteMediaCache:
    """Thread-safe, byte-bounded LRU disk cache for remote thumbs and media."""

    def __init__(
        self,
        root: Path,
        *,
        max_bytes: int = DEFAULT_REMOTE_CACHE_MB * 1024 * 1024,
    ) -> None:
        self.root = Path(root).expanduser()
        self.thumbs_dir = self.root / "thumbs"
        self.media_dir = self.root / "media"
        self.max_bytes = max(4 * 1024 * 1024, int(max_bytes))
        self._key_locks_guard = threading.Lock()
        self._key_locks: dict[str, threading.Lock] = {}
        self._evict_lock = threading.Lock()
        self._bytes_written_since_evict = 0

    def _lock_for(self, key: str) -> threading.Lock:
        with self._key_locks_guard:
            lk = self._key_locks.get(key)
            if lk is None:
                lk = threading.Lock()
                self._key_locks[key] = lk
            return lk

    def _touch(self, path: Path) -> None:
        try:
            os.utime(path, None)
        except OSError:
            pass

    def find_cached_thumb(self, item: Item) -> Path | None:
        prefix = f"{_SAFE_SEGMENT_RE.sub('_', item.id)}_{int(item.modification_time or 0)}"
        try:
            if not self.thumbs_dir.is_dir():
                return None
            # A glob scans the whole cache for every tile, twice on a miss.
            for suffix in _THUMB_SUFFIXES:
                candidate = self.thumbs_dir / (prefix + suffix)
                if candidate.is_file():
                    self._touch(candidate)
                    return candidate
        except OSError:
            return None
        return None

    def media_target_path(self, item: Item) -> Path:
        safe_id = _SAFE_SEGMENT_RE.sub("_", item.id) or "item"
        ver = str(int(item.modification_time or 0))
        fname = _safe_filename(item.display_name, f"{safe_id}.{item.ext or 'bin'}")
        return self.media_dir / safe_id / ver / fname

    def find_cached_media(self, item: Item) -> Path | None:
        target = self.media_target_path(item)
        try:
            # Older servers could supply a preview at the media URL.
            info = target.stat()
            if stat.S_ISREG(info.st_mode) and (not item.size or info.st_size == item.size):
                self._touch(target)
                return target
        except OSError:
            return None
        return None

    def get_or_fetch_thumb(
        self,
        item: Item,
        fetcher: Callable[[Path], str | None],
    ) -> Path | None:
        hit = self.find_cached_thumb(item)
        if hit is not None:
            return hit
        key = f"thumb:{item.id}:{item.modification_time}"
        with self._lock_for(key):
            hit = self.find_cached_thumb(item)
            if hit is not None:
                return hit
            self.thumbs_dir.mkdir(parents=True, exist_ok=True)
            prefix = f"{_SAFE_SEGMENT_RE.sub('_', item.id)}_{int(item.modification_time or 0)}"
            tmp = self.thumbs_dir / f".{prefix}.{os.getpid()}.{threading.get_ident()}.part"
            try:
                content_type = fetcher(tmp)
                if content_type is None or not tmp.is_file():
                    tmp.unlink(missing_ok=True)
                    return None
                ext = _MIME_TO_EXT.get(content_type.split(";", 1)[0].strip().lower(), ".bin")
                dest = self.thumbs_dir / f"{prefix}{ext}"
                size = tmp.stat().st_size
                os.replace(tmp, dest)
                self._maybe_evict(size)
                return dest
            except Exception:  # noqa: BLE001
                tmp.unlink(missing_ok=True)
                return None

    def get_or_fetch_media(
        self,
        item: Item,
        fetcher: Callable[[Path], str | None],
    ) -> Path | None:
        hit = self.find_cached_media(item)
        if hit is not None:
            return hit
        key = f"media:{item.id}:{item.modification_time}:{item.display_name}"
        with self._lock_for(key):
            hit = self.find_cached_media(item)
            if hit is not None:
                return hit
            dest = self.media_target_path(item)
            dest.parent.mkdir(parents=True, exist_ok=True)
            tmp = dest.parent / f".{dest.name}.{os.getpid()}.{threading.get_ident()}.part"
            try:
                content_type = fetcher(tmp)
                if content_type is None or not tmp.is_file():
                    tmp.unlink(missing_ok=True)
                    return None
                size = tmp.stat().st_size
                os.replace(tmp, dest)
                self._maybe_evict(size)
                return dest
            except Exception:  # noqa: BLE001
                tmp.unlink(missing_ok=True)
                return None

    def _maybe_evict(self, added_bytes: int) -> None:
        with self._evict_lock:
            self._bytes_written_since_evict += max(0, int(added_bytes))
            # Check disk usage once we've written a noticeable chunk (or >5% of budget)
            threshold = max(256 * 1024, self.max_bytes // 20)
            if self._bytes_written_since_evict < threshold:
                return
            self._bytes_written_since_evict = 0
            self.evict_to_budget()

    def evict_to_budget(self) -> int:
        """Evict least-recently-used cached files until total <= max_bytes.

        Returns the number of files removed.
        """
        entries: list[tuple[float, int, Path]] = []
        total = 0
        for sub in (self.thumbs_dir, self.media_dir):
            if not sub.is_dir():
                continue
            for root_dir, _dirs, files in os.walk(sub):
                for name in files:
                    if name.endswith(".part"):
                        continue
                    p = Path(root_dir) / name
                    try:
                        st = p.stat()
                    except OSError:
                        continue
                    total += st.st_size
                    entries.append((st.st_mtime, st.st_size, p))

        if total <= self.max_bytes:
            return 0

        target = int(self.max_bytes * 0.85)
        entries.sort(key=lambda row: row[0])  # oldest mtime first
        removed = 0
        for _mt, sz, p in entries:
            if total <= target:
                break
            try:
                p.unlink()
                total -= sz
                removed += 1
                # Clean empty media/<id>/<ver> parents best-effort
                parent = p.parent
                while parent not in (self.media_dir, self.thumbs_dir, self.root):
                    try:
                        parent.rmdir()
                    except OSError:
                        break
                    parent = parent.parent
            except OSError:
                continue
        return removed


class RemoteEagleLibrary(EagleLibrary):
    """EagleLibrary backed by an HTTP `eagle-server` instance (e.g. over Tailscale)."""

    is_remote: bool = True

    def __init__(
        self,
        base_url: str,
        *,
        token: str | None = None,
        cache_dir: Path | str | None = None,
        cache_bytes: int = DEFAULT_REMOTE_CACHE_MB * 1024 * 1024,
        timeout_s: float = 15.0,
    ) -> None:
        cleaned = str(base_url).strip().rstrip("/")
        super().__init__(root=Path(cleaned))
        self.base_url = cleaned
        parsed = urllib.parse.urlsplit(cleaned)
        host = parsed.hostname or cleaned
        port = f":{parsed.port}" if parsed.port else ""
        self.server_label = f"{host}{port}"
        self.token = (token or "").strip() or None
        self.timeout_s = max(2.0, float(timeout_s))
        self.library_name: str = self.server_label
        self.remote_root: str = ""
        self._server_id: str | None = None
        self._revision: int = 0

        croot = (
            Path(cache_dir).expanduser()
            if cache_dir is not None
            else _default_cache_root() / _server_slug(cleaned)
        )
        self.cache = RemoteMediaCache(croot, max_bytes=cache_bytes)

    def display_location(self) -> str:
        if self.library_name and self.library_name != self.server_label:
            return f"{self.library_name} @ {self.server_label}"
        return self.server_label

    # ── HTTP transport ────────────────────────────────────────────────

    def _headers(self, *, accept_gzip: bool = True, is_json: bool = False) -> dict[str, str]:
        hdrs: dict[str, str] = {"User-Agent": "eagle-browse-remote/1"}
        if accept_gzip:
            hdrs["Accept-Encoding"] = "gzip"
        if is_json:
            hdrs["Content-Type"] = "application/json"
        if self.token:
            hdrs["Authorization"] = f"Bearer {self.token}"
        return hdrs

    def _request_json(
        self,
        method: str,
        path: str,
        *,
        body: dict[str, Any] | None = None,
        timeout: float | None = None,
        as_write: bool = False,
    ) -> dict[str, Any]:
        url = f"{self.base_url}{path}"
        data = (
            json.dumps(body, ensure_ascii=False).encode("utf-8")
            if body is not None
            else None
        )
        req = urllib.request.Request(
            url,
            data=data,
            headers=self._headers(accept_gzip=True, is_json=body is not None),
            method=method,
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout or self.timeout_s) as resp:
                raw = resp.read()
                if (resp.headers.get("Content-Encoding") or "").lower() == "gzip":
                    raw = gzip.decompress(raw)
                parsed = json.loads(raw.decode("utf-8"))
                if not isinstance(parsed, dict):
                    raise RuntimeError("Invalid JSON response from server")
                return parsed
        except urllib.error.HTTPError as exc:
            err_msg = f"HTTP {exc.code}"
            try:
                raw = exc.read()
                if (exc.headers.get("Content-Encoding") or "").lower() == "gzip":
                    raw = gzip.decompress(raw)
                payload = json.loads(raw.decode("utf-8", errors="replace"))
                if isinstance(payload, dict) and payload.get("error"):
                    err_msg = str(payload["error"])
            except Exception:  # noqa: BLE001
                pass
            if as_write:
                raise WriteError(err_msg) from exc
            raise RuntimeError(f"Remote library error ({self.server_label}): {err_msg}") from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            msg = f"Remote library unreachable ({self.server_label}): {exc}"
            if as_write:
                raise WriteError(msg) from exc
            raise ConnectionError(msg) from exc

    def _download_file(self, path: str, dest: Path, *, timeout: float = 60.0) -> str | None:
        url = f"{self.base_url}{path}"
        req = urllib.request.Request(
            url,
            headers=self._headers(accept_gzip=False, is_json=False),
            method="GET",
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                ctype = resp.headers.get("Content-Type") or "application/octet-stream"
                with dest.open("wb") as fh:
                    while True:
                        chunk = resp.read(_DOWNLOAD_CHUNK)
                        if not chunk:
                            break
                        fh.write(chunk)
                return ctype
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                return None
            raise
        except (urllib.error.URLError, TimeoutError, OSError):
            return None

    # ── Catalog loading & incremental refresh ─────────────────────────

    def _apply_trees_unlocked(
        self,
        raw_folders: list[dict[str, Any]] | None,
        raw_smart: list[dict[str, Any]] | None,
    ) -> None:
        if raw_folders is not None:
            self.folders, self.folders_by_id = deserialize_folders(raw_folders)
            self.folder_paths = {}
            self._build_folder_paths(self.folders, [])
        if raw_smart is not None:
            self.smart_folders, self.smart_folders_by_id = deserialize_smart_folders(
                raw_smart
            )
            self.smart_folder_paths = {}
            self._build_smart_folder_paths(self.smart_folders, [])

    def load(self, *, optimistic: bool = False) -> None:
        data = self._request_json("GET", "/v1/snapshot", timeout=max(self.timeout_s, 30.0))
        items: list[Item] = []
        items_by_id: dict[str, Item] = {}
        for raw in data.get("items") or []:
            try:
                it = deserialize_item(raw)
            except (KeyError, TypeError, ValueError):
                continue
            items.append(it)
            items_by_id[it.id] = it

        with self._lock:
            self._server_id = str(data.get("server_id") or "") or None
            self._revision = int(data.get("revision") or 0)
            self.library_name = str(data.get("library_name") or self.server_label)
            self.remote_root = str(data.get("library_root") or "")
            self._apply_trees_unlocked(
                data.get("folders") or [],
                data.get("smart_folders") or [],
            )
            self.items = items
            self.items_by_id = items_by_id
            self._clear_derived_caches()

    def reconcile_catalog(
        self, *, cancelled: Callable[[], bool] | None = None
    ) -> ExternalChanges:
        return ExternalChanges()

    def reload_metadata_trees(self) -> None:
        data = self._request_json("GET", "/v1/trees")
        with self._lock:
            self._apply_trees_unlocked(
                data.get("folders") or [],
                data.get("smart_folders") or [],
            )
            if data.get("revision"):
                self._revision = max(self._revision, int(data["revision"]))
            self._clear_derived_caches()

    def refresh_changed_items(
        self,
        *,
        cancelled: Callable[[], bool] | None = None,
    ) -> ExternalChanges:
        if cancelled is not None and cancelled():
            return ExternalChanges()
        params: dict[str, str] = {"since": str(self._revision)}
        if self._server_id:
            params["server_id"] = self._server_id
        qs = urllib.parse.urlencode(params)
        data = self._request_json("GET", f"/v1/changes?{qs}")
        if cancelled is not None and cancelled():
            return ExternalChanges()

        if data.get("resync"):
            self.load()
            with self._lock:
                all_ids = [it.id for it in self.items]
            return ExternalChanges(changed=all_ids, trees_changed=True, checked=len(all_ids))

        changed_ids: list[str] = []
        trees_changed = bool(data.get("trees_changed"))
        raw_items = data.get("items") or []
        removed_ids = [str(i) for i in (data.get("removed_ids") or []) if i]
        new_rev = int(data.get("revision") or self._revision)

        if not trees_changed and not raw_items and not removed_ids:
            with self._lock:
                self._revision = max(self._revision, new_rev)
            return ExternalChanges(changed=[], trees_changed=False, checked=0)

        with self._lock:
            if trees_changed:
                self._apply_trees_unlocked(
                    data.get("folders"),
                    data.get("smart_folders"),
                )
            inserted_any = False
            for raw in raw_items:
                iid = str(raw.get("id") or "")
                if not iid:
                    continue
                existing = self.items_by_id.get(iid)
                if existing is not None:
                    apply_item_dict(existing, raw)
                else:
                    it = deserialize_item(raw)
                    self.items.insert(0, it)
                    self.items_by_id[iid] = it
                    inserted_any = True
                changed_ids.append(iid)

            if removed_ids:
                drop = set(removed_ids)
                self.items = [it for it in self.items if it.id not in drop]
                for rid in removed_ids:
                    self.items_by_id.pop(rid, None)
                    changed_ids.append(rid)

            if inserted_any:
                now_ms = int(time.time() * 1000)

                def added_key(i: Item) -> int:
                    t = int(i.btime or 0)
                    if t <= 0 or t > now_ms + 60_000:
                        t = int(i.modification_time or 0)
                    return t

                self.items.sort(key=added_key, reverse=True)

            self._revision = max(self._revision, new_rev)
            self._clear_derived_caches()

        return ExternalChanges(
            changed=changed_ids,
            trees_changed=trees_changed,
            checked=len(raw_items) + len(removed_ids),
        )

    def scan_new_items(self) -> list[Item]:
        with self._lock:
            before = set(self.items_by_id.keys())
        self.refresh_changed_items()
        with self._lock:
            return [it for iid, it in self.items_by_id.items() if iid not in before]

    def load_item(self, item_id: str) -> Item | None:
        try:
            data = self._request_json(
                "GET", f"/v1/items/{urllib.parse.quote(item_id, safe='')}"
            )
        except Exception:  # noqa: BLE001
            return None
        raw = data.get("item")
        if not isinstance(raw, dict):
            return None
        return deserialize_item(raw)

    def backfill_missing_durations(self, **_kwargs: Any) -> DurationBackfillBatch:
        # Duration probing runs on the host owning the library files.
        return DurationBackfillBatch(written=[], probed=0, remaining=0)

    # ── Media & thumbnails (local LRU cache + HTTP streaming) ─────────

    def has_media(self, item: Item) -> bool:
        return bool(item.remote_has_media)

    def thumb_cache_key(self, item: Item, size: int) -> str | None:
        if not item.remote_has_thumb:
            return None
        return f"remote:{self.server_label}:{item.id}@{size}@{int(item.modification_time or 0)}"

    def cached_local_media(self, item: Item) -> Path | None:
        if not item.remote_has_media:
            return None
        return self.cache.find_cached_media(item)

    def ensure_local_thumb(self, item: Item) -> Path | None:
        if not item.remote_has_thumb:
            return None
        route = f"/v1/items/{urllib.parse.quote(item.id, safe='')}/thumb"
        return self.cache.get_or_fetch_thumb(
            item, lambda tmp: self._download_file(route, tmp, timeout=20.0)
        )

    def ensure_local_media(self, item: Item) -> Path | None:
        if not item.remote_has_media:
            return None
        route = f"/v1/items/{urllib.parse.quote(item.id, safe='')}/media"
        return self.cache.get_or_fetch_media(
            item, lambda tmp: self._download_file(route, tmp, timeout=120.0)
        )

    def media_url_for(self, item: Item) -> str | None:
        if not item.remote_has_media:
            return None
        url = f"{self.base_url}/v1/items/{urllib.parse.quote(item.id, safe='')}/media"
        if self.token:
            url = f"{url}?{urllib.parse.urlencode({'token': self.token})}"
        return url

    # ── Mutations (proxied to eagle-server) ───────────────────────────

    def _apply_server_items(self, raw_items: list[dict[str, Any]], revision: int | None) -> None:
        with self._lock:
            for raw in raw_items:
                iid = str(raw.get("id") or "")
                if not iid:
                    continue
                existing = self.items_by_id.get(iid)
                if existing is not None:
                    apply_item_dict(existing, raw)
                else:
                    it = deserialize_item(raw)
                    self.items.insert(0, it)
                    self.items_by_id[iid] = it
            if revision:
                self._revision = max(self._revision, int(revision))
            self._clear_derived_caches()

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
        payload: dict[str, Any] = {}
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
        resp = self._request_json(
            "POST",
            f"/v1/items/{urllib.parse.quote(item_id, safe='')}/update",
            body=payload,
            as_write=True,
        )
        raw_item = resp.get("item")
        if isinstance(raw_item, dict):
            self._apply_server_items([raw_item], resp.get("revision"))
        item = self.items_by_id.get(item_id)
        if item is None:
            raise WriteError(f"Unknown item id: {item_id}")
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
        if not item_ids:
            return 0, []
        payload: dict[str, Any] = {"item_ids": list(item_ids)}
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
            resp = self._request_json(
                "POST",
                "/v1/items/batch-update",
                body=payload,
                timeout=max(self.timeout_s, 60.0),
                as_write=True,
            )
        except WriteError as exc:
            return 0, [str(exc)]
        raw_items = resp.get("items") or []
        if raw_items:
            self._apply_server_items(raw_items, resp.get("revision"))
        if progress is not None:
            try:
                progress(len(item_ids), len(item_ids))
            except Exception:  # noqa: BLE001
                pass
        return int(resp.get("ok_count") or 0), [str(e) for e in (resp.get("errors") or [])]

    def set_items_deleted(
        self, item_ids: list[str], *, deleted: bool
    ) -> tuple[list[str], list[str]]:
        if not item_ids:
            return [], []
        try:
            resp = self._request_json(
                "POST",
                "/v1/items/deleted",
                body={"item_ids": list(item_ids), "deleted": bool(deleted)},
                timeout=max(self.timeout_s, 30.0),
                as_write=True,
            )
        except WriteError as exc:
            return [], [str(exc)]
        raw_items = resp.get("items") or []
        if raw_items:
            self._apply_server_items(raw_items, resp.get("revision"))
        return (
            [str(i) for i in (resp.get("ok_ids") or [])],
            [str(e) for e in (resp.get("errors") or [])],
        )

    def rename_item(self, item_id: str, new_name: str) -> Item:
        resp = self._request_json(
            "POST",
            f"/v1/items/{urllib.parse.quote(item_id, safe='')}/rename",
            body={"name": new_name},
            as_write=True,
        )
        raw_item = resp.get("item")
        if isinstance(raw_item, dict):
            self._apply_server_items([raw_item], resp.get("revision"))
        item = self.items_by_id.get(item_id)
        if item is None:
            raise WriteError(f"Unknown item id: {item_id}")
        return item

    def create_folder(self, name: str) -> Folder:
        resp = self._request_json(
            "POST", "/v1/folders", body={"name": name}, as_write=True
        )
        with self._lock:
            self._apply_trees_unlocked(resp.get("folders"), None)
            if resp.get("revision"):
                self._revision = max(self._revision, int(resp["revision"]))
            self._clear_derived_caches()
        return self.folders_by_id[str(resp["folder_id"])]

    def set_folder_auto_tags(self, folder_id: str, tags: list[str]) -> Folder:
        resp = self._request_json(
            "POST",
            f"/v1/folders/{urllib.parse.quote(folder_id, safe='')}/auto-tags",
            body={"tags": list(tags)},
            as_write=True,
        )
        with self._lock:
            self._apply_trees_unlocked(resp.get("folders"), None)
            if resp.get("revision"):
                self._revision = max(self._revision, int(resp["revision"]))
            self._clear_derived_caches()
        return self.folders_by_id[folder_id]

    def create_smart_folder(
        self,
        name: str,
        *,
        conditions: list[dict[str, Any]],
        parent_id: str | None = None,
        description: str = "",
    ) -> SmartFolder:
        resp = self._request_json(
            "POST",
            "/v1/smart-folders",
            body={
                "name": name,
                "conditions": conditions,
                "parent_id": parent_id,
                "description": description,
            },
            as_write=True,
        )
        with self._lock:
            self._apply_trees_unlocked(None, resp.get("smart_folders"))
            if resp.get("revision"):
                self._revision = max(self._revision, int(resp["revision"]))
            self._clear_derived_caches()
        return self.smart_folders_by_id[str(resp["smart_folder_id"])]

    def update_smart_folder(
        self,
        smart_id: str,
        *,
        name: str | None = None,
        conditions: list[dict[str, Any]] | None = None,
        parent_id: str | None | object = ...,
        description: str | None = None,
    ) -> SmartFolder:
        payload: dict[str, Any] = {}
        if name is not None:
            payload["name"] = name
        if conditions is not None:
            payload["conditions"] = conditions
        if parent_id is not ...:
            payload["parent_id"] = parent_id
        if description is not None:
            payload["description"] = description
        resp = self._request_json(
            "POST",
            f"/v1/smart-folders/{urllib.parse.quote(smart_id, safe='')}/update",
            body=payload,
            as_write=True,
        )
        with self._lock:
            self._apply_trees_unlocked(None, resp.get("smart_folders"))
            if resp.get("revision"):
                self._revision = max(self._revision, int(resp["revision"]))
            self._clear_derived_caches()
        return self.smart_folders_by_id[smart_id]

    def delete_smart_folder(self, smart_id: str) -> int:
        resp = self._request_json(
            "POST",
            f"/v1/smart-folders/{urllib.parse.quote(smart_id, safe='')}/delete",
            body={},
            as_write=True,
        )
        with self._lock:
            self._apply_trees_unlocked(None, resp.get("smart_folders"))
            if resp.get("revision"):
                self._revision = max(self._revision, int(resp["revision"]))
            self._clear_derived_caches()
        return int(resp.get("removed_count") or 0)

    def move_smart_folder(
        self,
        smart_id: str,
        *,
        target_id: str | None = None,
        place: str = "after",
    ) -> None:
        resp = self._request_json(
            "POST",
            f"/v1/smart-folders/{urllib.parse.quote(smart_id, safe='')}/move",
            body={
                "target_id": target_id,
                "place": place,
            },
            as_write=True,
        )
        with self._lock:
            self._apply_trees_unlocked(None, resp.get("smart_folders"))
            if resp.get("revision"):
                self._revision = max(self._revision, int(resp["revision"]))
            self._clear_derived_caches()

    def import_inbox(self, *_args: Any, **_kwargs: Any) -> list:
        raise WriteError("Inbox import runs on the server host")

    def import_path(self, *_args: Any, **_kwargs: Any) -> Any:
        raise WriteError("File import runs on the server host")
