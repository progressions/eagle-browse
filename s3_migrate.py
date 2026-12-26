#!/usr/bin/env python3
"""CLI for migrating, verifying, compacting, and exporting an S3 / Backblaze B2 Eagle library.

Commands:
  eagle-cloud migrate <local.library> [--target b2://bucket/prefix] [--workers 8] [--dry-run]
  eagle-cloud verify  [--local <local.library>] [--target b2://bucket/prefix]
  eagle-cloud compact [--target b2://bucket/prefix]
  eagle-cloud status  [--target b2://bucket/prefix]
  eagle-cloud cache-prune [--target b2://bucket/prefix] [--clear]
  eagle-cloud export  <dest.library> [--target b2://bucket/prefix] [--metadata-only] [--workers 8]
"""

from __future__ import annotations

import argparse
import concurrent.futures
import datetime as _dt
import gzip
import json
import os
import secrets
import signal
import sys
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from config import is_s3_library_spec, load_settings
from import_media import (
    _make_audio_thumbnail,
    _make_image_thumbnail,
    _make_video_thumbnail,
    _media_kind,
)
from library import EagleLibrary, Item
from remote_library import _safe_filename
from remote_protocol import serialize_folders, serialize_smart_folders
from s3_client import S3Client, S3Config, S3Error, S3NotFound, parse_s3_uri
from s3_library import (
    CloudRecord,
    S3EagleLibrary,
    _event_ts_from_key,
    _file_sha256,
    _guess_mime,
    _item_to_cloud_dict,
    _now_ms,
)
from video_trim import load_marks
from write import atomic_write_json


@dataclass
class MigrateSummary:
    total_items: int = 0
    uploaded_media: int = 0
    skipped_media: int = 0
    uploaded_thumbs: int = 0
    generated_thumbs: int = 0
    skipped_thumbs: int = 0
    missing_media: int = 0
    errors: list[str] | None = None
    snapshot_key: str = ""
    interrupted: bool = False


def _resolve_s3_config(
    target: str | None = None,
    *,
    endpoint: str | None = None,
    region: str | None = None,
    access_key: str | None = None,
    secret_key: str | None = None,
) -> S3Config:
    settings = load_settings()
    uri = target or (str(settings.library_spec) if is_s3_library_spec(settings.library_spec) else "")
    if not uri or not is_s3_library_spec(uri):
        raise ValueError(
            "Target S3/B2 URI required (pass --target b2://bucket/prefix or set library in config.toml)"
        )
    bucket, prefix = parse_s3_uri(uri)
    eff_region = region or settings.s3_region
    eff_endpoint = endpoint or settings.s3_endpoint or f"https://s3.{eff_region}.backblazeb2.com"
    return S3Config(
        endpoint_url=eff_endpoint,
        bucket=bucket,
        prefix=prefix,
        region=eff_region,
        access_key=access_key if access_key is not None else (settings.s3_access_key or ""),
        secret_key=secret_key if secret_key is not None else (settings.s3_secret_key or ""),
        path_style=settings.s3_path_style,
    )


def _load_raw_trees(local_root: Path) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    meta_path = local_root / "metadata.json"
    if not meta_path.is_file():
        return [], []
    data = json.loads(meta_path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        return [], []
    return list(data.get("folders") or []), list(data.get("smartFolders") or [])


def migrate_local_to_s3(
    local_root: Path,
    s3_config: S3Config,
    *,
    workers: int = 8,
    dry_run: bool = False,
    progress: Any = None,
    client: S3Client | None = None,
    stop_event: threading.Event | None = None,
) -> MigrateSummary:
    """Upload a local Eagle.cool library read-only into an S3 / Backblaze B2 bucket.

    Resumable: lists existing objects once up front and skips any object already
    present in the bucket with the exact same byte size.
    """
    local_root = Path(local_root).expanduser().resolve()
    if not local_root.is_dir():
        raise FileNotFoundError(f"Local library not found: {local_root}")

    lib = EagleLibrary(local_root, use_catalog=True)
    lib.load(optimistic=False)
    raw_folders, raw_smart = _load_raw_trees(local_root)
    s3 = client or S3Client(s3_config)

    existing_sizes: dict[str, int] = {}
    if not dry_run:
        for prefix_sub in ("media/", "thumbs/"):
            for entry in s3.list_objects(s3_config.full_key(prefix_sub)):
                existing_sizes[entry.key] = entry.size

    summary = MigrateSummary(total_items=len(lib.items), errors=[])
    lock = threading.Lock()
    cloud_items: list[dict[str, Any]] = []
    done_count = 0

    def _process_one(item: Item) -> dict[str, Any] | None:
        nonlocal done_count
        if stop_event is not None and stop_event.is_set():
            return None
        media_src = item.path if (item.path and item.path.is_file() and not item.preview_only) else None
        thumb_src = (
            item.thumb
            if (item.thumb is not None and item.thumb.is_file() and item.thumb != media_src)
            else None
        )
        marks = load_marks(item) if item.is_video else {}

        media_key = ""
        thumb_key = ""
        sha256 = ""
        size = int(item.size or 0)

        if media_src is not None:
            size = media_src.stat().st_size
            safe_name = _safe_filename(media_src.name, f"{item.id}.{item.ext or 'bin'}")
            media_key = s3_config.full_key(f"media/{item.id}/{safe_name}")
            sha256 = _file_sha256(media_src)
            if not dry_run:
                if existing_sizes.get(media_key) == size:
                    with lock:
                        summary.skipped_media += 1
                else:
                    s3.put_file(media_key, media_src, content_type=_guess_mime(media_src))
                    with lock:
                        summary.uploaded_media += 1
            else:
                with lock:
                    summary.uploaded_media += 1
        else:
            with lock:
                summary.missing_media += 1

        # Upload existing thumbnail, or synthesize one into a temp dir if missing
        if thumb_src is not None:
            t_ext = thumb_src.suffix.lstrip(".").lower() or "png"
            thumb_key = s3_config.full_key(f"thumbs/{item.id}.{t_ext}")
            t_size = thumb_src.stat().st_size
            if not dry_run:
                if existing_sizes.get(thumb_key) == t_size:
                    with lock:
                        summary.skipped_thumbs += 1
                else:
                    s3.put_file(thumb_key, thumb_src, content_type=_guess_mime(thumb_src))
                    with lock:
                        summary.uploaded_thumbs += 1
            else:
                with lock:
                    summary.uploaded_thumbs += 1
        elif media_src is not None:
            kind = _media_kind(media_src)
            t_ext = "jpg" if kind == "video" else "png"
            thumb_key = s3_config.full_key(f"thumbs/{item.id}.{t_ext}")
            if not dry_run and thumb_key in existing_sizes and existing_sizes[thumb_key] > 0:
                with lock:
                    summary.skipped_thumbs += 1
            elif not dry_run:
                with tempfile.TemporaryDirectory(prefix="eagle-thumb-") as tmpdir:
                    cand = Path(tmpdir) / f"{item.id}_thumbnail.{t_ext}"
                    ok = False
                    if kind == "image":
                        ok = _make_image_thumbnail(media_src, cand)
                    elif kind == "video":
                        ok = _make_video_thumbnail(media_src, cand)
                    elif kind == "audio":
                        ok = _make_audio_thumbnail(cand)
                    if ok and cand.is_file():
                        s3.put_file(thumb_key, cand, content_type=_guess_mime(cand))
                        with lock:
                            summary.generated_thumbs += 1
                            summary.uploaded_thumbs += 1
                    else:
                        thumb_key = ""
            else:
                with lock:
                    summary.generated_thumbs += 1

        rec = CloudRecord(
            media_key=media_key,
            thumb_key=thumb_key,
            sha256=sha256,
            marks=marks,
        )
        out_dict = _item_to_cloud_dict(item, rec)
        out_dict["size"] = size

        with lock:
            done_count += 1
            if progress is not None and (done_count % 250 == 0 or done_count == summary.total_items):
                progress(done_count, summary.total_items)
        return out_dict

    max_workers = max(1, int(workers))
    with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as pool:
        futs = {pool.submit(_process_one, it): it.id for it in lib.items}
        for fut in concurrent.futures.as_completed(futs):
            iid = futs[fut]
            try:
                res = fut.result()
                if res is not None:
                    cloud_items.append(res)
            except Exception as exc:  # noqa: BLE001
                assert summary.errors is not None
                summary.errors.append(f"{iid}: {exc}")

    if stop_event is not None and stop_event.is_set():
        summary.interrupted = True
        return summary

    if dry_run:
        return summary

    # Write compacted initial snapshot + catalog/latest.json
    ts_ms = _now_ms()
    snap_key = s3_config.full_key(f"catalog/snapshot-{ts_ms:013d}-{secrets.token_hex(4)}.json.gz")
    snap_payload = {
        "v": 1,
        "library_name": local_root.name,
        "last_event_key": "",
        "created_ms": ts_ms,
        "folders": raw_folders,
        "smart_folders": raw_smart,
        "items": cloud_items,
    }
    gz_bytes = gzip.compress(
        json.dumps(snap_payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8"),
        compresslevel=6,
    )
    s3.put_bytes(snap_key, gz_bytes, content_type="application/gzip")

    latest_payload = {
        "v": 1,
        "library_name": local_root.name,
        "snapshot_key": snap_key,
        "last_event_key": "",
        "item_count": len(cloud_items),
        "updated_ms": ts_ms,
    }
    s3.put_bytes(
        s3_config.full_key("catalog/latest.json"),
        json.dumps(latest_payload, ensure_ascii=False, indent=2).encode("utf-8"),
        content_type="application/json",
    )
    summary.snapshot_key = snap_key
    return summary


def verify_s3_library(
    s3_config: S3Config,
    *,
    local_root: Path | None = None,
    client: S3Client | None = None,
) -> dict[str, Any]:
    """Verify bucket catalog integrity, object presence, and optional parity with local library."""
    s3 = client or S3Client(s3_config)
    with tempfile.TemporaryDirectory(prefix="eagle-s3-verify-") as tmpdir:
        lib = S3EagleLibrary(s3_config, cache_dir=Path(tmpdir), client=s3)
        lib.load(optimistic=False)

        remote_sizes: dict[str, int] = {}
        for prefix_sub in ("media/", "thumbs/"):
            for entry in s3.list_objects(s3_config.full_key(prefix_sub)):
                remote_sizes[entry.key] = entry.size

        missing_media: list[str] = []
        size_mismatch: list[str] = []
        missing_thumbs: list[str] = []

        for it in lib.items:
            rec = lib.cloud_record(it.id)
            if rec is None:
                missing_media.append(it.id)
                continue
            if rec.media_key:
                r_sz = remote_sizes.get(rec.media_key)
                if r_sz is None:
                    missing_media.append(it.id)
                elif it.size > 0 and r_sz != it.size:
                    size_mismatch.append(f"{it.id} (catalog={it.size}, bucket={r_sz})")
            if rec.thumb_key and rec.thumb_key not in remote_sizes:
                missing_thumbs.append(it.id)

        report: dict[str, Any] = {
            "ok": not missing_media and not size_mismatch and not missing_thumbs,
            "bucket": s3_config.bucket,
            "prefix": s3_config.prefix,
            "catalog_items": len(lib.items),
            "missing_media": len(missing_media),
            "size_mismatch": len(size_mismatch),
            "missing_thumbs": len(missing_thumbs),
            "sample_missing_media": missing_media[:10],
            "sample_size_mismatch": size_mismatch[:10],
            "sample_missing_thumbs": missing_thumbs[:10],
        }

        if local_root is not None:
            local_lib = EagleLibrary(Path(local_root).expanduser(), use_catalog=True)
            local_lib.load(optimistic=False)
            local_ids = set(local_lib.items_by_id.keys())
            cloud_ids = set(lib.items_by_id.keys())
            missing_in_cloud = sorted(local_ids - cloud_ids)
            extra_in_cloud = sorted(cloud_ids - local_ids)
            report["local_items"] = len(local_ids)
            report["missing_in_cloud"] = len(missing_in_cloud)
            report["extra_in_cloud"] = len(extra_in_cloud)
            report["sample_missing_in_cloud"] = missing_in_cloud[:10]
            if missing_in_cloud:
                report["ok"] = False

        return report


def export_s3_to_local(
    s3_config: S3Config,
    dest_root: Path,
    *,
    metadata_only: bool = False,
    workers: int = 8,
    client: S3Client | None = None,
) -> dict[str, Any]:
    """Reconstruct a standard Eagle.cool ``.library`` directory from B2/S3."""
    dest = Path(dest_root).expanduser().resolve()
    images_dir = dest / "images"
    images_dir.mkdir(parents=True, exist_ok=True)
    s3 = client or S3Client(s3_config)

    with tempfile.TemporaryDirectory(prefix="eagle-s3-export-") as tmpdir:
        lib = S3EagleLibrary(s3_config, cache_dir=Path(tmpdir), client=s3)
        lib.load(optimistic=False)

        # Write root metadata.json + mtime.json
        root_meta = {
            "folders": serialize_folders(lib.folders),
            "smartFolders": serialize_smart_folders(lib.smart_folders),
            "quickAccess": [],
            "tagsGroups": [],
            "modificationTime": _now_ms(),
            "applicationVersion": "4.0.0",
        }
        atomic_write_json(dest / "metadata.json", root_meta)

        mtime_map: dict[str, int] = {"all": len(lib.items)}
        for it in lib.items:
            mtime_map[it.id] = int(it.modification_time or it.btime or 0)
        atomic_write_json(dest / "mtime.json", mtime_map)

        exported = 0
        errors: list[str] = []
        lock = threading.Lock()

        def _export_one(it: Item) -> None:
            nonlocal exported
            rec = lib.cloud_record(it.id) or CloudRecord()
            info_dir = images_dir / f"{it.id}.info"
            info_dir.mkdir(parents=True, exist_ok=True)

            sidecar: dict[str, Any] = {
                "id": it.id,
                "name": it.name,
                "size": int(it.size or 0),
                "btime": int(it.btime or 0),
                "mtime": int(it.created_time or 0),
                "ext": it.ext,
                "tags": list(it.tags),
                "folders": list(it.folders),
                "isDeleted": bool(it.is_deleted),
                "url": "",
                "annotation": it.annotation or "",
                "modificationTime": int(it.modification_time or 0),
                "width": int(it.width or 0),
                "height": int(it.height or 0),
                "lastModified": int(it.modification_time or 0),
                "palettes": [],
            }
            if it.star is not None:
                sidecar["star"] = it.star
            if it.duration is not None:
                sidecar["duration"] = it.duration
            if rec.marks:
                sidecar["eagleBrowseMarks"] = dict(rec.marks)
            atomic_write_json(info_dir / "metadata.json", sidecar)

            if rec.thumb_key:
                t_ext = Path(rec.thumb_key).suffix or ".png"
                t_dest = info_dir / f"{it.name}_thumbnail{t_ext}"
                if not t_dest.is_file():
                    s3.download_file(rec.thumb_key, t_dest, timeout=60.0)

            if not metadata_only and rec.media_key:
                m_name = f"{it.name}.{it.ext}" if it.ext else it.name
                m_dest = info_dir / _safe_filename(m_name, Path(rec.media_key).name)
                if not m_dest.is_file():
                    s3.download_file(rec.media_key, m_dest, timeout=180.0)

            with lock:
                exported += 1

        with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, int(workers))) as pool:
            futs = {pool.submit(_export_one, it): it.id for it in lib.items}
            for fut in concurrent.futures.as_completed(futs):
                iid = futs[fut]
                try:
                    fut.result()
                except Exception as exc:  # noqa: BLE001
                    errors.append(f"{iid}: {exc}")

        return {
            "ok": not errors,
            "dest": str(dest),
            "exported": exported,
            "metadata_only": metadata_only,
            "errors": errors[:20],
        }


def _parse_iso_ts_ms(raw: str) -> int | None:
    text = (raw or "").strip()
    if not text:
        return None
    try:
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        dt = _dt.datetime.fromisoformat(text)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=_dt.timezone.utc)
        return int(dt.timestamp() * 1000)
    except ValueError:
        return None


def gc_s3_library(
    s3_config: S3Config,
    *,
    keep_snapshots: int = 5,
    min_age_hours: float = 24.0,
    dry_run: bool = False,
    client: S3Client | None = None,
) -> dict[str, Any]:
    """Delete unreferenced media/thumb blobs, old snapshots, and compacted events from B2/S3.

    Never deletes objects referenced by any catalog item (including items in Trash;
    use ``empty-trash`` to purge trashed items). Skips unreferenced blobs newer than
    *min_age_hours* to protect in-flight uploads on peer hosts.
    """
    s3 = client or S3Client(s3_config)
    now_ms = _now_ms()
    blob_cutoff_ms = now_ms - int(max(0.0, float(min_age_hours)) * 3_600_000)

    with tempfile.TemporaryDirectory(prefix="eagle-s3-gc-") as tmpdir:
        lib = S3EagleLibrary(s3_config, cache_dir=Path(tmpdir), client=s3)
        lib.load(optimistic=False)

        live_keys: set[str] = set()
        for it in lib.items:
            rec = lib.cloud_record(it.id)
            if rec is None:
                continue
            if rec.media_key:
                live_keys.add(rec.media_key)
            if rec.thumb_key:
                live_keys.add(rec.thumb_key)

        orphan_blobs: list[tuple[str, int]] = []
        skipped_young_blobs = 0
        for sub in ("media/", "thumbs/"):
            for entry in s3.list_objects(s3_config.full_key(sub)):
                if entry.key in live_keys:
                    continue
                if min_age_hours > 0:
                    lm_ms = _parse_iso_ts_ms(entry.last_modified)
                    if lm_ms is not None and lm_ms > blob_cutoff_ms:
                        skipped_young_blobs += 1
                        continue
                orphan_blobs.append((entry.key, entry.size))

        # Old snapshots (always keep active snapshot + newest keep_snapshots)
        active_snap = lib._snapshot_key
        snap_last_event_key = ""
        try:
            raw_latest, _ = s3.get_bytes(s3_config.full_key("catalog/latest.json"))
            latest_doc = json.loads(raw_latest.decode("utf-8"))
            if isinstance(latest_doc, dict):
                active_snap = str(latest_doc.get("snapshot_key") or active_snap)
                snap_last_event_key = str(latest_doc.get("last_event_key") or "")
        except (S3Error, ValueError, OSError):
            pass

        snap_prefix = s3_config.full_key("catalog/snapshot-")
        snaps = sorted(
            s3.list_objects(snap_prefix),
            key=lambda e: e.key,
            reverse=True,
        )
        keep_n = max(1, int(keep_snapshots))
        kept_snap_keys = {e.key for e in snaps[:keep_n]}
        if active_snap:
            kept_snap_keys.add(active_snap)
        old_snaps = [(e.key, e.size) for e in snaps if e.key not in kept_snap_keys]

        # Old events strictly older than active snapshot's last_event_key minus safety margin
        old_events: list[tuple[str, int]] = []
        if active_snap and snap_last_event_key:
            last_ev_ts = _event_ts_from_key(s3_config.rel_key(snap_last_event_key))
            if last_ev_ts is not None:
                ev_cutoff_ts = last_ev_ts - int(max(0.0, float(min_age_hours)) * 3_600_000)
                # Ensure we never delete events inside the snapshot clock-skew window
                ev_cutoff_ts = min(ev_cutoff_ts, last_ev_ts - 300_000)
                for entry in s3.list_objects(s3_config.full_key("events/")):
                    ev_ts = _event_ts_from_key(s3_config.rel_key(entry.key))
                    if ev_ts is not None and ev_ts < ev_cutoff_ts and entry.key < snap_last_event_key:
                        old_events.append((entry.key, entry.size))

        reclaimed_bytes = (
            sum(sz for _, sz in orphan_blobs)
            + sum(sz for _, sz in old_snaps)
            + sum(sz for _, sz in old_events)
        )

        errors: list[str] = []
        deleted = 0
        if not dry_run:
            for key, _ in [*orphan_blobs, *old_snaps, *old_events]:
                try:
                    if s3.delete_object(key):
                        deleted += 1
                except S3Error as exc:
                    errors.append(f"{key}: {exc}")

        return {
            "ok": not errors,
            "dry_run": bool(dry_run),
            "live_items": len(lib.items),
            "orphan_blobs": len(orphan_blobs),
            "skipped_young_blobs": skipped_young_blobs,
            "old_snapshots": len(old_snaps),
            "old_events": len(old_events),
            "deleted_objects": deleted,
            "reclaimed_bytes": reclaimed_bytes,
            "sample_orphans": [k for k, _ in orphan_blobs[:10]],
            "errors": errors[:20],
        }


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="eagle-cloud",
        description="Manage S3 / Backblaze B2 backend for Eagle Browse",
    )
    shared = argparse.ArgumentParser(add_help=False)
    shared.add_argument("--target", default=None, help="S3/B2 URI (e.g. b2://bucket/eagle)")
    shared.add_argument("--endpoint", default=None, help="S3 endpoint URL override")
    shared.add_argument("--region", default=None, help="S3 region override")
    shared.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON output")

    sub = p.add_subparsers(dest="cmd", required=True)

    mig = sub.add_parser("migrate", parents=[shared], help="Upload a local .library into B2/S3 (read-only)")
    mig.add_argument("local_library", type=Path, help="Path to local Eagle .library directory")
    mig.add_argument("--workers", type=int, default=8, help="Parallel upload threads (default: 8)")
    mig.add_argument("--dry-run", action="store_true", help="Scan and report without uploading")

    ver = sub.add_parser("verify", parents=[shared], help="Verify B2/S3 catalog and object parity")
    ver.add_argument("--local", type=Path, default=None, help="Optional local .library for parity check")

    sub.add_parser("compact", parents=[shared], help="Compact B2/S3 event log into a fresh snapshot")
    sub.add_parser("status", parents=[shared], help="Show B2/S3 library and local cache status")

    cp = sub.add_parser("cache-prune", parents=[shared], help="Evict local LRU cache to budget (or clear)")
    cp.add_argument("--clear", action="store_true", help="Remove all cached originals and thumbs")

    exp = sub.add_parser("export", parents=[shared], help="Reconstruct a standard local .library from B2/S3")
    exp.add_argument("dest_library", type=Path, help="Destination .library directory")
    exp.add_argument("--metadata-only", action="store_true", help="Export metadata + thumbs only (skip originals)")
    exp.add_argument("--workers", type=int, default=8, help="Parallel download threads (default: 8)")

    et = sub.add_parser(
        "empty-trash",
        parents=[shared],
        help="Permanently delete trashed items and their B2/S3 blobs",
    )
    et.add_argument(
        "--older-than-days",
        type=float,
        default=30.0,
        help="Only purge items trashed more than N days ago (0 = purge all trash; default: 30)",
    )
    et.add_argument("--dry-run", action="store_true", help="Report what would be purged without deleting")

    gc = sub.add_parser(
        "gc",
        parents=[shared],
        help="Remove unreferenced/superseded B2/S3 blobs, old snapshots, and compacted events",
    )
    gc.add_argument("--keep-snapshots", type=int, default=5, help="Number of newest snapshots to retain (default: 5)")
    gc.add_argument(
        "--min-age-hours",
        type=float,
        default=24.0,
        help="Skip unreferenced blobs newer than N hours (protects in-flight uploads; default: 24)",
    )
    gc.add_argument("--dry-run", action="store_true", help="Report reclaimable objects without deleting")
    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    as_json = bool(args.as_json)

    def _emit(payload: dict[str, Any]) -> None:
        if as_json:
            print(json.dumps(payload, indent=2, ensure_ascii=False))
        else:
            for k, v in payload.items():
                print(f"{k}: {v}")

    try:
        cfg = _resolve_s3_config(args.target, endpoint=args.endpoint, region=args.region)
    except Exception as exc:  # noqa: BLE001
        _emit({"ok": False, "error": str(exc)})
        return 2

    if args.cmd == "migrate":
        t0 = time.perf_counter()
        stop_event = threading.Event()

        def _on_stop(signum: int, _frame: Any) -> None:
            if not stop_event.is_set():
                stop_event.set()
                print(
                    f"  received signal {signum}; draining in-flight uploads for clean pause...",
                    file=sys.stderr,
                    flush=True,
                )

        signal.signal(signal.SIGTERM, _on_stop)
        signal.signal(signal.SIGINT, _on_stop)

        def _prog(done: int, total: int) -> None:
            if not as_json:
                dt = max(0.001, time.perf_counter() - t0)
                rate = done / dt
                eta_min = ((total - done) / rate / 60.0) if rate > 0 else 0.0
                print(
                    f"  progress: {done}/{total} ({100.0 * done / max(1, total):.1f}%) · "
                    f"{rate:.1f} items/s · ETA {eta_min:.1f}m",
                    file=sys.stderr,
                    flush=True,
                )

        summary = migrate_local_to_s3(
            args.local_library,
            cfg,
            workers=args.workers,
            dry_run=bool(args.dry_run),
            progress=_prog,
            stop_event=stop_event,
        )
        elapsed = round(time.perf_counter() - t0, 2)
        payload = {
            "ok": not summary.errors and not summary.interrupted,
            "interrupted": bool(summary.interrupted),
            "dry_run": bool(args.dry_run),
            "total_items": summary.total_items,
            "uploaded_media": summary.uploaded_media,
            "skipped_media": summary.skipped_media,
            "uploaded_thumbs": summary.uploaded_thumbs,
            "generated_thumbs": summary.generated_thumbs,
            "skipped_thumbs": summary.skipped_thumbs,
            "missing_media": summary.missing_media,
            "snapshot_key": summary.snapshot_key,
            "elapsed_s": elapsed,
            "errors": (summary.errors or [])[:20],
        }
        _emit(payload)
        if summary.interrupted:
            return 75
        return 0 if payload["ok"] else 1

    if args.cmd == "verify":
        report = verify_s3_library(cfg, local_root=args.local)
        _emit(report)
        return 0 if report.get("ok") else 1

    if args.cmd == "compact":
        lib = S3EagleLibrary(cfg)
        lib.load(optimistic=False)
        snap_key = lib.compact_snapshot()
        _emit({"ok": True, "items": len(lib.items), "snapshot_key": snap_key})
        return 0

    if args.cmd == "status":
        settings = load_settings()
        lib = S3EagleLibrary(
            cfg,
            cache_dir=settings.s3_cache_dir,
            cache_bytes=settings.s3_cache_mb * 1024 * 1024,
            thumb_cache_bytes=settings.s3_thumb_cache_mb * 1024 * 1024,
        )
        lib.load(optimistic=True)
        cache_stats = lib.cache.stats()
        payload = {
            "ok": True,
            "location": lib.display_location(),
            "endpoint": cfg.endpoint_url,
            "items": len(lib.items),
            "folders": len(lib.folders_by_id),
            "smart_folders": len(lib.smart_folders_by_id),
            "events_since_snapshot": lib._events_since_snapshot,
            "cache_root": cache_stats["root"],
            "media_cached_files": cache_stats["media_files"],
            "media_cached_mb": round(cache_stats["media_bytes"] / (1024 * 1024), 1),
            "media_budget_mb": round(cache_stats["media_budget_bytes"] / (1024 * 1024), 1),
            "thumbs_cached_files": cache_stats["thumbs_files"],
            "thumbs_cached_mb": round(cache_stats["thumbs_bytes"] / (1024 * 1024), 1),
            "thumbs_budget_mb": round(cache_stats["thumbs_budget_bytes"] / (1024 * 1024), 1),
            "catalog_db_mb": round(cache_stats["db_bytes"] / (1024 * 1024), 2),
        }
        _emit(payload)
        return 0

    if args.cmd == "cache-prune":
        settings = load_settings()
        lib = S3EagleLibrary(
            cfg,
            cache_dir=settings.s3_cache_dir,
            cache_bytes=settings.s3_cache_mb * 1024 * 1024,
            thumb_cache_bytes=settings.s3_thumb_cache_mb * 1024 * 1024,
        )
        if args.clear:
            rm_m = lib.cache.media.clear()
            rm_t = lib.cache.thumbs.clear()
        else:
            rm_m = lib.cache.media.evict_to_budget()
            rm_t = lib.cache.thumbs.evict_to_budget()
        _emit(
            {
                "ok": True,
                "cleared": bool(args.clear),
                "removed_media": rm_m,
                "removed_thumbs": rm_t,
            }
        )
        return 0

    if args.cmd == "export":
        res = export_s3_to_local(
            cfg,
            args.dest_library,
            metadata_only=bool(args.metadata_only),
            workers=args.workers,
        )
        _emit(res)
        return 0 if res.get("ok") else 1

    if args.cmd == "empty-trash":
        settings = load_settings()
        lib = S3EagleLibrary(
            cfg,
            cache_dir=settings.s3_cache_dir,
            cache_bytes=settings.s3_cache_mb * 1024 * 1024,
            thumb_cache_bytes=settings.s3_thumb_cache_mb * 1024 * 1024,
        )
        lib.load(optimistic=False)
        res = lib.purge_trashed(
            older_than_days=float(args.older_than_days),
            dry_run=bool(args.dry_run),
        )
        _emit(res)
        return 0 if res.get("ok") else 1

    if args.cmd == "gc":
        res = gc_s3_library(
            cfg,
            keep_snapshots=int(args.keep_snapshots),
            min_age_hours=float(args.min_age_hours),
            dry_run=bool(args.dry_run),
        )
        _emit(res)
        return 0 if res.get("ok") else 1

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
