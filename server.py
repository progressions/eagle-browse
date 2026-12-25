#!/usr/bin/env python3
"""HTTP server exposing a local Eagle.cool library to remote Eagle Browse clients.

Designed for Tailscale / LAN use so secondary machines (e.g. a laptop) can
browse, search, view, and triage a large library without syncing tens or
hundreds of gigabytes locally.

Endpoints (all JSON unless noted):
  GET  /v1/health
  GET  /v1/snapshot                      (gzip-capable full catalog)
  GET  /v1/trees                         (folders + smart folders)
  GET  /v1/changes?since=<rev>&server_id=<id>
  GET  /v1/items/<id>
  GET  /v1/items/<id>/thumb              (thumbnail or image fallback, ETag)
  GET  /v1/items/<id>/media              (full media, HTTP Range + HEAD)
  POST /v1/items/<id>/update
  POST /v1/items/batch-update
  POST /v1/items/deleted
  POST /v1/items/<id>/rename
  POST /v1/folders
  POST /v1/folders/<id>/auto-tags
  POST /v1/smart-folders
  POST /v1/smart-folders/<id>/update
  POST /v1/smart-folders/<id>/delete
  POST /v1/smart-folders/<id>/move
"""

from __future__ import annotations

import argparse
import collections
import gzip
import hmac
import json
import mimetypes
import os
import re
import signal
import subprocess
import sys
import threading
import time
import urllib.parse
import uuid
from dataclasses import dataclass
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from config import DEFAULT_LIBRARY, DEFAULT_SERVER_PORT
from library import EagleLibrary, Item
from remote_protocol import (
    PROTOCOL_VERSION,
    serialize_folders,
    serialize_item,
    serialize_smart_folders,
)
from write import INBOX_SIGNAL_FILENAME, WriteError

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

_STREAM_CHUNK = 65536
_CHANGE_LOG_MAX = 5000
_MAX_BODY_BYTES = 16 * 1024 * 1024
_RANGE_RE = re.compile(r"^bytes=(\d*)-(\d*)$")


def _guess_mime(path: Path) -> str:
    ext = path.suffix.lower()
    if ext in _EXTRA_MIME:
        return _EXTRA_MIME[ext]
    guessed, _ = mimetypes.guess_type(str(path))
    return guessed or "application/octet-stream"


def _parse_range(header: str | None, total_size: int) -> tuple[int, int] | None | str:
    """Parse a single HTTP Range header.

    Returns:
      - ``None`` when no Range header is present
      - ``(start, end)`` inclusive byte range when valid
      - ``"invalid"`` when unsatisfiable (caller responds 416)
    """
    if not header:
        return None
    spec = header.strip()
    if "," in spec:
        # Multi-range not needed; serve first valid range or fail cleanly
        spec = spec.split(",", 1)[0].strip()
    m = _RANGE_RE.match(spec)
    if not m or total_size <= 0:
        return "invalid"
    start_s, end_s = m.group(1), m.group(2)
    if not start_s and not end_s:
        return "invalid"
    if not start_s:
        suffix = int(end_s)
        if suffix <= 0:
            return "invalid"
        start = max(0, total_size - suffix)
        end = total_size - 1
        return (start, end)
    start = int(start_s)
    if start >= total_size:
        return "invalid"
    end = int(end_s) if end_s else total_size - 1
    if end < start:
        return "invalid"
    end = min(end, total_size - 1)
    return (start, end)


@dataclass(frozen=True, slots=True)
class _ChangeEvent:
    revision: int
    changed_ids: tuple[str, ...]
    removed_ids: tuple[str, ...]
    trees_changed: bool


class LibraryServerState:
    """Thread-safe warm library state, revision log, and background watcher."""

    def __init__(
        self,
        library: EagleLibrary,
        *,
        token: str | None = None,
        watch_interval_s: float = 2.0,
        safety_sweep_s: float = 30.0,
    ) -> None:
        self.library = library
        self.token = (token or "").strip() or None
        self.watch_interval_s = max(0.2, float(watch_interval_s))
        self.safety_sweep_s = max(2.0, float(safety_sweep_s))
        self.server_id = uuid.uuid4().hex
        self._lock = threading.RLock()
        self._revision = 1
        self._events: collections.deque[_ChangeEvent] = collections.deque(
            maxlen=_CHANGE_LOG_MAX
        )
        self._snapshot_cache_rev = -1
        self._snapshot_raw: bytes = b""
        self._snapshot_gz: bytes = b""

        self._images_mtime: float = 0.0
        self._signal_mtime: float = 0.0
        self._mtime_index_mtime: float = 0.0
        self._meta_mtime: float = 0.0
        self._last_sweep: float = time.monotonic()

        self._stop_event = threading.Event()
        self._watcher: threading.Thread | None = None

    @property
    def revision(self) -> int:
        with self._lock:
            return self._revision

    def load(self, *, optimistic: bool = False) -> None:
        self.library.load(optimistic=optimistic)
        self._capture_disk_mtimes()
        with self._lock:
            self._snapshot_cache_rev = -1

    def _stat_mtime(self, path: Path) -> float:
        try:
            return path.stat().st_mtime
        except OSError:
            return 0.0

    def _capture_disk_mtimes(self) -> None:
        root = self.library.root
        self._images_mtime = self._stat_mtime(root / "images")
        self._signal_mtime = self._stat_mtime(root / INBOX_SIGNAL_FILENAME)
        self._mtime_index_mtime = self._stat_mtime(root / "mtime.json")
        self._meta_mtime = self._stat_mtime(root / "metadata.json")
        self._last_sweep = time.monotonic()

    def start_watcher(self) -> None:
        if self._watcher is not None and self._watcher.is_alive():
            return
        self._stop_event.clear()
        self._watcher = threading.Thread(
            target=self._watch_loop, name="eagle-server-watch", daemon=True
        )
        self._watcher.start()

    def stop_watcher(self) -> None:
        self._stop_event.set()
        if self._watcher is not None:
            self._watcher.join(timeout=3.0)
            self._watcher = None

    def _watch_loop(self) -> None:
        if self.library.loaded_optimistically and not self._stop_event.is_set():
            try:
                ext = self.library.reconcile_catalog(cancelled=self._stop_event.is_set)
                with self._lock:
                    trees_changed = False
                    if ext.trees_changed:
                        try:
                            self.library.reload_metadata_trees()
                            trees_changed = True
                        except Exception:  # noqa: BLE001
                            pass
                    if ext.changed or trees_changed:
                        self._record_change_unlocked(
                            changed_ids=ext.changed, trees_changed=trees_changed
                        )
                    self._capture_disk_mtimes()
            except Exception:  # noqa: BLE001
                pass
        while not self._stop_event.wait(self.watch_interval_s):
            try:
                self.poll_disk_changes()
            except Exception:  # noqa: BLE001
                pass

    def poll_disk_changes(self, *, force: bool = False) -> int:
        """Check local disk for external imports/edits and bump revision if changed."""
        root = self.library.root
        images_mt = self._stat_mtime(root / "images")
        signal_mt = self._stat_mtime(root / INBOX_SIGNAL_FILENAME)
        mtime_idx_mt = self._stat_mtime(root / "mtime.json")
        meta_mt = self._stat_mtime(root / "metadata.json")
        now = time.monotonic()

        need_scan_new = force or images_mt != self._images_mtime or signal_mt != self._signal_mtime
        need_refresh = (
            force
            or mtime_idx_mt != self._mtime_index_mtime
            or meta_mt != self._meta_mtime
            or (now - self._last_sweep) >= self.safety_sweep_s
        )
        if not need_scan_new and not need_refresh:
            return self.revision

        changed_ids: list[str] = []
        trees_changed = False

        with self._lock:
            if need_scan_new:
                new_items = self.library.scan_new_items()
                changed_ids.extend(it.id for it in new_items)
                self._images_mtime = images_mt
                self._signal_mtime = signal_mt

            if need_refresh:
                ext = self.library.refresh_changed_items(
                    cancelled=self._stop_event.is_set
                )
                changed_ids.extend(ext.changed)
                if ext.trees_changed:
                    try:
                        self.library.reload_metadata_trees()
                    except Exception:  # noqa: BLE001
                        pass
                    trees_changed = True
                self._mtime_index_mtime = mtime_idx_mt
                self._meta_mtime = meta_mt
                self._last_sweep = now

            if changed_ids or trees_changed:
                return self._record_change_unlocked(
                    changed_ids=changed_ids, trees_changed=trees_changed
                )
            return self._revision

    def _record_change_unlocked(
        self,
        *,
        changed_ids: list[str] | tuple[str, ...] = (),
        removed_ids: list[str] | tuple[str, ...] = (),
        trees_changed: bool = False,
    ) -> int:
        self._revision += 1
        dedup_changed = tuple(dict.fromkeys(str(i) for i in changed_ids if i))
        dedup_removed = tuple(dict.fromkeys(str(i) for i in removed_ids if i))
        self._events.append(
            _ChangeEvent(
                revision=self._revision,
                changed_ids=dedup_changed,
                removed_ids=dedup_removed,
                trees_changed=bool(trees_changed),
            )
        )
        self._snapshot_cache_rev = -1
        return self._revision

    def health_payload(self) -> dict[str, Any]:
        with self._lock:
            return {
                "ok": True,
                "protocol": PROTOCOL_VERSION,
                "server_id": self.server_id,
                "revision": self._revision,
                "item_count": len(self.library.items),
                "library_name": self.library.root.name,
                "library_root": str(self.library.root),
            }

    def snapshot_bytes(self, *, accept_gzip: bool) -> tuple[bytes, bool]:
        """Return (payload_bytes, is_gzipped), cached per revision."""
        with self._lock:
            if self._snapshot_cache_rev != self._revision:
                payload = {
                    "ok": True,
                    "protocol": PROTOCOL_VERSION,
                    "server_id": self.server_id,
                    "revision": self._revision,
                    "library_name": self.library.root.name,
                    "library_root": str(self.library.root),
                    "folders": serialize_folders(self.library.folders),
                    "smart_folders": serialize_smart_folders(
                        self.library.smart_folders
                    ),
                    "items": [serialize_item(it) for it in self.library.items],
                }
                raw = json.dumps(
                    payload, ensure_ascii=False, separators=(",", ":")
                ).encode("utf-8")
                self._snapshot_raw = raw
                self._snapshot_gz = gzip.compress(raw, compresslevel=5)
                self._snapshot_cache_rev = self._revision
            if accept_gzip:
                return self._snapshot_gz, True
            return self._snapshot_raw, False

    def trees_payload(self) -> dict[str, Any]:
        with self._lock:
            return {
                "ok": True,
                "server_id": self.server_id,
                "revision": self._revision,
                "folders": serialize_folders(self.library.folders),
                "smart_folders": serialize_smart_folders(self.library.smart_folders),
            }

    def changes_payload(
        self, *, since: int, client_server_id: str | None = None
    ) -> dict[str, Any]:
        with self._lock:
            if client_server_id and client_server_id != self.server_id:
                return {
                    "ok": True,
                    "resync": True,
                    "server_id": self.server_id,
                    "revision": self._revision,
                }
            if since == self._revision:
                return {
                    "ok": True,
                    "resync": False,
                    "server_id": self.server_id,
                    "revision": self._revision,
                    "trees_changed": False,
                    "items": [],
                    "removed_ids": [],
                }
            if since < 1 or since > self._revision:
                return {
                    "ok": True,
                    "resync": True,
                    "server_id": self.server_id,
                    "revision": self._revision,
                }
            if not self._events or (since + 1) < self._events[0].revision:
                return {
                    "ok": True,
                    "resync": True,
                    "server_id": self.server_id,
                    "revision": self._revision,
                }

            changed_set: list[str] = []
            removed_set: list[str] = []
            trees_changed = False
            for ev in self._events:
                if ev.revision <= since:
                    continue
                if ev.trees_changed:
                    trees_changed = True
                changed_set.extend(ev.changed_ids)
                removed_set.extend(ev.removed_ids)

            items_out: list[dict[str, Any]] = []
            removed_out = list(dict.fromkeys(removed_set))
            for iid in dict.fromkeys(changed_set):
                it = self.library.items_by_id.get(iid)
                if it is not None:
                    items_out.append(serialize_item(it))
                elif iid not in removed_out:
                    removed_out.append(iid)

            resp: dict[str, Any] = {
                "ok": True,
                "resync": False,
                "server_id": self.server_id,
                "revision": self._revision,
                "trees_changed": trees_changed,
                "items": items_out,
                "removed_ids": removed_out,
            }
            if trees_changed:
                resp["folders"] = serialize_folders(self.library.folders)
                resp["smart_folders"] = serialize_smart_folders(
                    self.library.smart_folders
                )
            return resp

    def get_item(self, item_id: str) -> Item | None:
        with self._lock:
            return self.library.items_by_id.get(item_id)

    def thumb_file_for(self, item_id: str) -> Path | None:
        item = self.get_item(item_id)
        if item is None:
            return None
        if item.thumb is not None and item.thumb.is_file():
            return item.thumb
        if item.is_image and item.path.is_file():
            return item.path
        return None

    def media_file_for(self, item_id: str) -> Path | None:
        item = self.get_item(item_id)
        if item is None:
            return None
        if item.path.is_file():
            return item.path
        return None

    # ── Mutations ─────────────────────────────────────────────────────

    def update_item(self, item_id: str, body: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            kwargs: dict[str, Any] = {}
            if "star" in body:
                kwargs["star"] = body["star"]
            if "annotation" in body:
                kwargs["annotation"] = body["annotation"]
            for key in (
                "set_tags",
                "add_tags",
                "remove_tags",
                "set_folders",
                "add_folders",
                "remove_folders",
            ):
                if key in body and body[key] is not None:
                    kwargs[key] = list(body[key])
            item = self.library.update_item(item_id, **kwargs)
            rev = self._record_change_unlocked(changed_ids=[item.id])
            self._capture_disk_mtimes()
            return {"ok": True, "revision": rev, "item": serialize_item(item)}

    def batch_update_items(self, body: dict[str, Any]) -> dict[str, Any]:
        item_ids = [str(i) for i in (body.get("item_ids") or []) if i]
        kwargs: dict[str, Any] = {}
        if "star" in body:
            kwargs["star"] = body["star"]
        if "annotation" in body:
            kwargs["annotation"] = body["annotation"]
        for key in ("add_tags", "remove_tags", "add_folders", "remove_folders"):
            if key in body and body[key] is not None:
                kwargs[key] = list(body[key])
        with self._lock:
            ok_count, errors = self.library.update_items_batch(item_ids, **kwargs)
            updated_items = [
                serialize_item(self.library.items_by_id[iid])
                for iid in item_ids
                if iid in self.library.items_by_id
            ]
            rev = self._record_change_unlocked(changed_ids=item_ids)
            self._capture_disk_mtimes()
            return {
                "ok": True,
                "revision": rev,
                "ok_count": ok_count,
                "errors": errors,
                "items": updated_items,
            }

    def set_items_deleted(self, body: dict[str, Any]) -> dict[str, Any]:
        item_ids = [str(i) for i in (body.get("item_ids") or []) if i]
        deleted = bool(body.get("deleted", True))
        with self._lock:
            ok_ids, errors = self.library.set_items_deleted(item_ids, deleted=deleted)
            updated_items = [
                serialize_item(self.library.items_by_id[iid])
                for iid in ok_ids
                if iid in self.library.items_by_id
            ]
            rev = self._record_change_unlocked(changed_ids=ok_ids)
            self._capture_disk_mtimes()
            return {
                "ok": True,
                "revision": rev,
                "ok_ids": ok_ids,
                "errors": errors,
                "items": updated_items,
            }

    def rename_item(self, item_id: str, body: dict[str, Any]) -> dict[str, Any]:
        new_name = str(body.get("name") or "")
        with self._lock:
            item = self.library.rename_item(item_id, new_name)
            rev = self._record_change_unlocked(changed_ids=[item.id])
            self._capture_disk_mtimes()
            return {"ok": True, "revision": rev, "item": serialize_item(item)}

    def create_folder(self, body: dict[str, Any]) -> dict[str, Any]:
        name = str(body.get("name") or "")
        with self._lock:
            folder = self.library.create_folder(name)
            rev = self._record_change_unlocked(trees_changed=True)
            self._capture_disk_mtimes()
            return {
                "ok": True,
                "revision": rev,
                "folder_id": folder.id,
                "folders": serialize_folders(self.library.folders),
            }

    def set_folder_auto_tags(
        self, folder_id: str, body: dict[str, Any]
    ) -> dict[str, Any]:
        tags = [str(t) for t in (body.get("tags") or [])]
        with self._lock:
            folder = self.library.set_folder_auto_tags(folder_id, tags)
            rev = self._record_change_unlocked(trees_changed=True)
            self._capture_disk_mtimes()
            return {
                "ok": True,
                "revision": rev,
                "folder_id": folder.id,
                "folders": serialize_folders(self.library.folders),
            }

    def create_smart_folder(self, body: dict[str, Any]) -> dict[str, Any]:
        name = str(body.get("name") or "")
        conditions = body.get("conditions")
        if not isinstance(conditions, list):
            raise WriteError("conditions must be a list")
        parent_id = body.get("parent_id")
        description = str(body.get("description") or "")
        with self._lock:
            sf = self.library.create_smart_folder(
                name,
                conditions=conditions,
                parent_id=parent_id,
                description=description,
            )
            rev = self._record_change_unlocked(trees_changed=True)
            self._capture_disk_mtimes()
            return {
                "ok": True,
                "revision": rev,
                "smart_folder_id": sf.id,
                "smart_folders": serialize_smart_folders(self.library.smart_folders),
            }

    def update_smart_folder(
        self, smart_id: str, body: dict[str, Any]
    ) -> dict[str, Any]:
        kwargs: dict[str, Any] = {}
        if "name" in body:
            kwargs["name"] = body["name"]
        if "conditions" in body:
            kwargs["conditions"] = body["conditions"]
        if "parent_id" in body:
            kwargs["parent_id"] = body["parent_id"]
        if "description" in body:
            kwargs["description"] = body["description"]
        with self._lock:
            sf = self.library.update_smart_folder(smart_id, **kwargs)
            rev = self._record_change_unlocked(trees_changed=True)
            self._capture_disk_mtimes()
            return {
                "ok": True,
                "revision": rev,
                "smart_folder_id": sf.id,
                "smart_folders": serialize_smart_folders(self.library.smart_folders),
            }

    def delete_smart_folder(self, smart_id: str) -> dict[str, Any]:
        with self._lock:
            removed = self.library.delete_smart_folder(smart_id)
            rev = self._record_change_unlocked(trees_changed=True)
            self._capture_disk_mtimes()
            return {
                "ok": True,
                "revision": rev,
                "removed_count": removed,
                "smart_folders": serialize_smart_folders(self.library.smart_folders),
            }

    def move_smart_folder(
        self, smart_id: str, body: dict[str, Any]
    ) -> dict[str, Any]:
        with self._lock:
            self.library.move_smart_folder(
                smart_id,
                target_id=body.get("target_id"),
                place=str(body.get("place") or "after"),
            )
            rev = self._record_change_unlocked(trees_changed=True)
            self._capture_disk_mtimes()
            return {
                "ok": True,
                "revision": rev,
                "smart_folders": serialize_smart_folders(self.library.smart_folders),
            }


class EagleHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True
    request_queue_size = 64

    def __init__(
        self,
        server_address: tuple[str, int],
        state: LibraryServerState,
        *,
        quiet: bool = False,
    ) -> None:
        self.state = state
        self.quiet = quiet
        super().__init__(server_address, _EagleRequestHandler)

    def handle_error(self, request: Any, client_address: Any) -> None:
        # Clients drop idle keep-alive connections all day. That is normal, and
        # the default handler would print a full traceback for each one.
        if isinstance(sys.exception(), ConnectionError):
            return
        super().handle_error(request, client_address)


class _EagleRequestHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server: EagleHTTPServer

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        if self.server.quiet:
            return
        super().log_message(format, *args)

    def _check_auth(self, query: dict[str, list[str]]) -> bool:
        expected = self.server.state.token
        if not expected:
            return True
        auth = self.headers.get("Authorization", "")
        candidate = ""
        if auth.lower().startswith("bearer "):
            candidate = auth[7:].strip()
        elif "token" in query and query["token"]:
            candidate = query["token"][0].strip()
        if candidate and hmac.compare_digest(candidate, expected):
            return True
        self._send_json(
            {"ok": False, "error": "Unauthorized"},
            status=HTTPStatus.UNAUTHORIZED,
        )
        return False

    def _send_json(
        self,
        payload: dict[str, Any],
        *,
        status: int = HTTPStatus.OK,
        allow_gzip: bool = False,
    ) -> None:
        raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode(
            "utf-8"
        )
        use_gz = (
            allow_gzip
            and len(raw) > 1024
            and "gzip" in (self.headers.get("Accept-Encoding") or "").lower()
        )
        body = gzip.compress(raw, compresslevel=5) if use_gz else raw
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            if use_gz:
                self.send_header("Content-Encoding", "gzip")
                self.send_header("Vary", "Accept-Encoding")
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _send_bytes(
        self,
        body: bytes,
        *,
        content_type: str,
        gzipped: bool = False,
        status: int = HTTPStatus.OK,
    ) -> None:
        try:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            if gzipped:
                self.send_header("Content-Encoding", "gzip")
                self.send_header("Vary", "Accept-Encoding")
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _send_file(self, path: Path, *, head_only: bool = False) -> None:
        try:
            st = path.stat()
        except OSError:
            self._send_json(
                {"ok": False, "error": "File not found"}, status=HTTPStatus.NOT_FOUND
            )
            return

        total = st.st_size
        etag = f'"{st.st_size}-{st.st_mtime_ns}"'
        inm = (self.headers.get("If-None-Match") or "").strip()
        if inm and inm == etag:
            try:
                self.send_response(HTTPStatus.NOT_MODIFIED)
                self.send_header("ETag", etag)
                self.send_header("Content-Length", "0")
                self.end_headers()
            except (BrokenPipeError, ConnectionResetError):
                pass
            return

        range_hdr = self.headers.get("Range")
        parsed_range = _parse_range(range_hdr, total)
        if parsed_range == "invalid":
            try:
                self.send_response(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE)
                self.send_header("Content-Range", f"bytes */{total}")
                self.send_header("Content-Length", "0")
                self.end_headers()
            except (BrokenPipeError, ConnectionResetError):
                pass
            return

        if parsed_range is not None:
            start, end = parsed_range
            length = end - start + 1
            status = HTTPStatus.PARTIAL_CONTENT
        else:
            start, end = 0, total - 1
            length = total
            status = HTTPStatus.OK

        try:
            self.send_response(status)
            self.send_header("Content-Type", _guess_mime(path))
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("ETag", etag)
            self.send_header("Cache-Control", "private, max-age=60")
            if parsed_range is not None:
                self.send_header("Content-Range", f"bytes {start}-{end}/{total}")
            self.send_header("Content-Length", str(length))
            self.end_headers()
            if head_only or length == 0:
                return
            with path.open("rb") as fh:
                if start:
                    fh.seek(start)
                remaining = length
                while remaining > 0:
                    chunk = fh.read(min(_STREAM_CHUNK, remaining))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    remaining -= len(chunk)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _read_json_body(self) -> dict[str, Any]:
        raw_len = self.headers.get("Content-Length")
        if not raw_len:
            return {}
        try:
            length = int(raw_len)
        except ValueError as exc:
            raise ValueError("Invalid Content-Length") from exc
        if length < 0 or length > _MAX_BODY_BYTES:
            raise ValueError("Request body too large")
        data = self.rfile.read(length) if length else b""
        if not data:
            return {}
        parsed = json.loads(data.decode("utf-8"))
        if not isinstance(parsed, dict):
            raise ValueError("JSON body must be an object")
        return parsed

    def do_HEAD(self) -> None:  # noqa: N802
        self._handle_get(head_only=True)

    def do_GET(self) -> None:  # noqa: N802
        self._handle_get(head_only=False)

    def _handle_get(self, *, head_only: bool) -> None:
        parsed = urllib.parse.urlsplit(self.path)
        query = urllib.parse.parse_qs(parsed.query)
        if not self._check_auth(query):
            return
        route = parsed.path.rstrip("/") or "/"
        state = self.server.state

        if route == "/v1/health":
            self._send_json(state.health_payload())
            return

        if route == "/v1/snapshot":
            accept_gz = "gzip" in (self.headers.get("Accept-Encoding") or "").lower()
            data, is_gz = state.snapshot_bytes(accept_gzip=accept_gz)
            if head_only:
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(data)))
                if is_gz:
                    self.send_header("Content-Encoding", "gzip")
                self.end_headers()
                return
            self._send_bytes(
                data,
                content_type="application/json; charset=utf-8",
                gzipped=is_gz,
            )
            return

        if route == "/v1/trees":
            self._send_json(state.trees_payload(), allow_gzip=True)
            return

        if route == "/v1/changes":
            raw_since = (query.get("since") or ["0"])[0]
            try:
                since = int(raw_since)
            except ValueError:
                self._send_json(
                    {"ok": False, "error": "Invalid since parameter"},
                    status=HTTPStatus.BAD_REQUEST,
                )
                return
            client_sid = (query.get("server_id") or [None])[0]
            self._send_json(
                state.changes_payload(since=since, client_server_id=client_sid),
                allow_gzip=True,
            )
            return

        parts = [urllib.parse.unquote(p) for p in route.split("/") if p]
        if len(parts) == 3 and parts[0] == "v1" and parts[1] == "items":
            item = state.get_item(parts[2])
            if item is None:
                self._send_json(
                    {"ok": False, "error": "Item not found"},
                    status=HTTPStatus.NOT_FOUND,
                )
                return
            self._send_json(
                {
                    "ok": True,
                    "revision": state.revision,
                    "item": serialize_item(item),
                }
            )
            return

        if len(parts) == 4 and parts[0] == "v1" and parts[1] == "items":
            item_id, kind = parts[2], parts[3]
            if kind == "thumb":
                fp = state.thumb_file_for(item_id)
                if fp is None:
                    self._send_json(
                        {"ok": False, "error": "Thumbnail not found"},
                        status=HTTPStatus.NOT_FOUND,
                    )
                    return
                self._send_file(fp, head_only=head_only)
                return
            if kind == "media":
                fp = state.media_file_for(item_id)
                if fp is None:
                    self._send_json(
                        {"ok": False, "error": "Media not found"},
                        status=HTTPStatus.NOT_FOUND,
                    )
                    return
                self._send_file(fp, head_only=head_only)
                return

        self._send_json(
            {"ok": False, "error": f"Unknown route: {route}"},
            status=HTTPStatus.NOT_FOUND,
        )

    def do_POST(self) -> None:  # noqa: N802
        parsed = urllib.parse.urlsplit(self.path)
        query = urllib.parse.parse_qs(parsed.query)
        if not self._check_auth(query):
            return
        route = parsed.path.rstrip("/") or "/"
        state = self.server.state

        try:
            body = self._read_json_body()
        except (ValueError, json.JSONDecodeError) as exc:
            self._send_json(
                {"ok": False, "error": str(exc)}, status=HTTPStatus.BAD_REQUEST
            )
            return

        parts = [urllib.parse.unquote(p) for p in route.split("/") if p]
        try:
            if route == "/v1/items/batch-update":
                self._send_json(state.batch_update_items(body))
                return
            if route == "/v1/items/deleted":
                self._send_json(state.set_items_deleted(body))
                return
            if len(parts) == 4 and parts[0] == "v1" and parts[1] == "items":
                item_id, action = parts[2], parts[3]
                if action == "update":
                    self._send_json(state.update_item(item_id, body))
                    return
                if action == "rename":
                    self._send_json(state.rename_item(item_id, body))
                    return
            if route == "/v1/folders":
                self._send_json(state.create_folder(body))
                return
            if (
                len(parts) == 4
                and parts[0] == "v1"
                and parts[1] == "folders"
                and parts[3] == "auto-tags"
            ):
                self._send_json(state.set_folder_auto_tags(parts[2], body))
                return
            if route == "/v1/smart-folders":
                self._send_json(state.create_smart_folder(body))
                return
            if len(parts) == 4 and parts[0] == "v1" and parts[1] == "smart-folders":
                smart_id, action = parts[2], parts[3]
                if action == "update":
                    self._send_json(state.update_smart_folder(smart_id, body))
                    return
                if action == "delete":
                    self._send_json(state.delete_smart_folder(smart_id))
                    return
                if action == "move":
                    self._send_json(state.move_smart_folder(smart_id, body))
                    return
            self._send_json(
                {"ok": False, "error": f"Unknown route: {route}"},
                status=HTTPStatus.NOT_FOUND,
            )
        except WriteError as exc:
            self._send_json(
                {"ok": False, "error": str(exc)}, status=HTTPStatus.BAD_REQUEST
            )
        except Exception as exc:  # noqa: BLE001
            self._send_json(
                {"ok": False, "error": str(exc)},
                status=HTTPStatus.INTERNAL_SERVER_ERROR,
            )


def _detect_tailscale_ipv4() -> str:
    """Resolve the local machine's Tailscale IPv4 address."""
    try:
        out = subprocess.check_output(
            ["tailscale", "ip", "-4"], text=True, timeout=3.0
        ).strip()
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError(f"Could not detect Tailscale IPv4: {exc}") from exc
    first = out.splitlines()[0].strip() if out else ""
    if not first:
        raise RuntimeError("tailscale ip -4 returned empty output")
    return first


def create_server(
    library_root: Path | str,
    *,
    host: str = "0.0.0.0",
    port: int = DEFAULT_SERVER_PORT,
    token: str | None = None,
    watch_interval_s: float = 2.0,
    quiet: bool = False,
    optimistic: bool = False,
) -> tuple[EagleHTTPServer, LibraryServerState]:
    """Load the library and construct a ready-to-serve EagleHTTPServer."""
    from eagle_catalog import catalog_enabled

    lib = EagleLibrary(library_root, use_catalog=catalog_enabled())
    state = LibraryServerState(
        lib, token=token, watch_interval_s=watch_interval_s
    )
    state.load(optimistic=optimistic)
    httpd = EagleHTTPServer((host, int(port)), state, quiet=quiet)
    return httpd, state


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="eagle-server",
        description="Serve a local Eagle.cool library over HTTP for remote Eagle Browse clients.",
    )
    parser.add_argument(
        "--library",
        default=os.environ.get("EAGLE_LIBRARY", str(DEFAULT_LIBRARY)),
        help=f"Path to local .library directory (default: {DEFAULT_LIBRARY})",
    )
    parser.add_argument(
        "--host",
        default=os.environ.get("EAGLE_SERVER_HOST", "0.0.0.0"),
        help="Bind host (default: 0.0.0.0, or override with EAGLE_SERVER_HOST)",
    )
    parser.add_argument(
        "--bind-tailscale",
        action="store_true",
        help="Bind exclusively to this host's Tailscale IPv4 address (`tailscale ip -4`)",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=int(os.environ.get("EAGLE_SERVER_PORT", str(DEFAULT_SERVER_PORT))),
        help=f"Bind port (default: {DEFAULT_SERVER_PORT})",
    )
    parser.add_argument(
        "--token",
        default=os.environ.get("EAGLE_SERVER_TOKEN", ""),
        help="Optional Bearer token required on requests (or EAGLE_SERVER_TOKEN)",
    )
    parser.add_argument(
        "--watch-interval",
        type=float,
        default=2.0,
        help="Seconds between disk change polls (default: 2.0)",
    )
    parser.add_argument(
        "--quiet",
        action="store_true",
        help="Suppress per-request access logs",
    )
    args = parser.parse_args(argv)

    host = _detect_tailscale_ipv4() if args.bind_tailscale else args.host
    t0 = time.monotonic()
    httpd, state = create_server(
        Path(args.library).expanduser(),
        host=host,
        port=args.port,
        token=args.token or None,
        watch_interval_s=args.watch_interval,
        quiet=args.quiet,
        optimistic=True,
    )
    elapsed = time.monotonic() - t0
    print(
        f"eagle-server: loaded {len(state.library.items)} items from "
        f"{state.library.root} in {elapsed:.2f}s; listening on http://{host}:{args.port}",
        flush=True,
    )
    state.start_watcher()

    def _handle_sig(_signum: int, _frame: Any) -> None:
        threading.Thread(target=httpd.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, _handle_sig)
    signal.signal(signal.SIGINT, _handle_sig)

    try:
        httpd.serve_forever(poll_interval=0.5)
    finally:
        state.stop_watcher()
        httpd.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
