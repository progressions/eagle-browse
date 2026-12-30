"""Comprehensive unit and real-HTTP mock-S3 integration tests for the B2/S3 backend."""

from __future__ import annotations

import datetime as _dt
import hashlib
import http.server
import io
import json
import os
import struct
import tempfile
import threading
import unittest
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
import zlib
from pathlib import Path
from unittest.mock import patch

import s3_client as s3_client_mod
from api import EagleAPI
from config import is_s3_library_spec, load_settings
from inbox_watch import process_ready
from library import EagleLibrary, open_library
from s3_client import (
    S3Client,
    S3Config,
    S3NotFound,
    S3PreconditionFailed,
    parse_s3_uri,
)
from s3_library import S3EagleLibrary
from s3_migrate import export_s3_to_local, gc_s3_library, migrate_local_to_s3, verify_s3_library
from write import atomic_write_json


def _make_png(width: int = 8, height: int = 8, color: tuple[int, int, int] = (200, 80, 120)) -> bytes:
    """Create a valid minimal RGB PNG in pure Python."""
    raw = bytearray()
    row = bytes([0]) + bytes(color) * width
    for _ in range(height):
        raw.extend(row)

    def _chunk(ctype: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(ctype + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + ctype + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", ihdr)
        + _chunk(b"IDAT", zlib.compress(bytes(raw)))
        + _chunk(b"IEND", b"")
    )


class _MockS3State:
    """In-memory S3-compatible bucket backing our local HTTP test server."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        # (bucket, key) -> (data, content_type, etag)
        self.objects: dict[tuple[str, str], tuple[bytes, str, str]] = {}
        # upload_id -> (bucket, key, content_type, {part_num: bytes})
        self.uploads: dict[str, tuple[str, str, str, dict[int, bytes]]] = {}
        self.upload_seq = 0
        self.requests: list[tuple[str, str]] = []


class _MockS3Handler(http.server.BaseHTTPRequestHandler):
    state: _MockS3State  # attached on server class

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        return

    def _split_target(self) -> tuple[str, str, dict[str, list[str]]]:
        parsed = urllib.parse.urlsplit(self.path)
        qs = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
        path = urllib.parse.unquote(parsed.path.lstrip("/"))
        if "/" in path:
            bucket, key = path.split("/", 1)
        else:
            bucket, key = path, ""
        return bucket, key, qs

    def _send_xml(self, status: int, xml_text: str) -> None:
        raw = xml_text.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/xml")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_HEAD(self) -> None:  # noqa: N802
        bucket, key, _ = self._split_target()
        with self.state.lock:
            self.state.requests.append(("HEAD", key))
            obj = self.state.objects.get((bucket, key))
        if obj is None:
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        data, ctype, etag = obj
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("ETag", f'"{etag}"')
        self.end_headers()

    def do_GET(self) -> None:  # noqa: N802
        bucket, key, qs = self._split_target()
        if "list-type" in qs:
            prefix = (qs.get("prefix") or [""])[0]
            start_after = (qs.get("start-after") or [""])[0]
            cont = (qs.get("continuation-token") or [""])[0]
            max_keys = int((qs.get("max-keys") or ["1000"])[0])
            with self.state.lock:
                self.state.requests.append(("LIST", prefix))
                keys = sorted(
                    k
                    for (b, k) in self.state.objects
                    if b == bucket and k.startswith(prefix)
                )
                if start_after:
                    keys = [k for k in keys if k > start_after]
                if cont:
                    keys = [k for k in keys if k > cont]
                page = keys[:max_keys]
                truncated = len(keys) > max_keys
                next_tok = page[-1] if truncated and page else ""
                entries = [
                    (k, self.state.objects[(bucket, k)])
                    for k in page
                ]
            root = ET.Element("ListBucketResult")
            ET.SubElement(root, "IsTruncated").text = "true" if truncated else "false"
            if next_tok:
                ET.SubElement(root, "NextContinuationToken").text = next_tok
            now_iso = _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
            for k, (data, _, etag) in entries:
                c = ET.SubElement(root, "Contents")
                ET.SubElement(c, "Key").text = k
                ET.SubElement(c, "Size").text = str(len(data))
                ET.SubElement(c, "ETag").text = f'"{etag}"'
                ET.SubElement(c, "LastModified").text = now_iso
            self._send_xml(200, ET.tostring(root, encoding="unicode"))
            return

        with self.state.lock:
            self.state.requests.append(("GET", key))
            obj = self.state.objects.get((bucket, key))
        if obj is None:
            self._send_xml(404, "<Error><Code>NoSuchKey</Code><Message>Not found</Message></Error>")
            return
        data, ctype, etag = obj
        rng = self.headers.get("Range")
        if rng and rng.startswith("bytes="):
            spec = rng[6:].split(",")[0]
            s_str, e_str = spec.split("-", 1)
            start = int(s_str) if s_str else 0
            end = int(e_str) if e_str else len(data) - 1
            chunk = data[start : end + 1]
            self.send_response(206)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(chunk)))
            self.send_header("Content-Range", f"bytes {start}-{end}/{len(data)}")
            self.send_header("ETag", f'"{etag}"')
            self.end_headers()
            self.wfile.write(chunk)
            return

        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("ETag", f'"{etag}"')
        self.end_headers()
        self.wfile.write(data)

    def do_PUT(self) -> None:  # noqa: N802
        bucket, key, qs = self._split_target()
        length = int(self.headers.get("Content-Length") or "0")
        body = self.rfile.read(length) if length > 0 else b""
        ctype = self.headers.get("Content-Type") or "application/octet-stream"

        if "uploadId" in qs and "partNumber" in qs:
            uid = qs["uploadId"][0]
            pnum = int(qs["partNumber"][0])
            etag = hashlib.md5(body).hexdigest()
            with self.state.lock:
                self.state.uploads[uid][3][pnum] = body
            self.send_response(200)
            self.send_header("ETag", f'"{etag}"')
            self.send_header("Content-Length", "0")
            self.end_headers()
            return

        if_match = (self.headers.get("If-Match") or "").strip().strip('"')
        if_none_match = (self.headers.get("If-None-Match") or "").strip()
        etag = hashlib.md5(body).hexdigest()
        with self.state.lock:
            self.state.requests.append(("PUT", key))
            existing = self.state.objects.get((bucket, key))
            if if_match:
                if existing is None or existing[2] != if_match:
                    self._send_xml(
                        412,
                        "<Error><Code>PreconditionFailed</Code><Message>ETag mismatch</Message></Error>",
                    )
                    return
            if if_none_match == "*" and existing is not None:
                self._send_xml(
                    412,
                    "<Error><Code>PreconditionFailed</Code><Message>Already exists</Message></Error>",
                )
                return
            self.state.objects[(bucket, key)] = (body, ctype, etag)
        self.send_response(200)
        self.send_header("ETag", f'"{etag}"')
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_POST(self) -> None:  # noqa: N802
        bucket, key, qs = self._split_target()
        length = int(self.headers.get("Content-Length") or "0")
        body = self.rfile.read(length) if length > 0 else b""
        ctype = self.headers.get("Content-Type") or "application/octet-stream"

        if "uploads" in qs:
            with self.state.lock:
                self.state.upload_seq += 1
                uid = f"upload-{self.state.upload_seq}"
                self.state.uploads[uid] = (bucket, key, ctype, {})
            self._send_xml(
                200,
                f"<InitiateMultipartUploadResult><UploadId>{uid}</UploadId></InitiateMultipartUploadResult>",
            )
            return

        if "uploadId" in qs:
            uid = qs["uploadId"][0]
            with self.state.lock:
                b, k, orig_ct, parts = self.state.uploads.pop(uid)
                merged = b"".join(parts[n] for n in sorted(parts))
                etag = hashlib.md5(merged).hexdigest()
                self.state.objects[(b, k)] = (merged, orig_ct, etag)
            self._send_xml(
                200,
                f"<CompleteMultipartUploadResult><ETag>\"{etag}\"</ETag></CompleteMultipartUploadResult>",
            )
            return

        self.send_response(400)
        self.end_headers()

    def do_DELETE(self) -> None:  # noqa: N802
        bucket, key, qs = self._split_target()
        if "uploadId" in qs:
            with self.state.lock:
                self.state.uploads.pop(qs["uploadId"][0], None)
            self.send_response(204)
            self.end_headers()
            return
        with self.state.lock:
            self.state.requests.append(("DELETE", key))
            self.state.objects.pop((bucket, key), None)
        self.send_response(204)
        self.end_headers()


class _MockS3Server:
    def __init__(self) -> None:
        self.state = _MockS3State()
        handler_cls = type("BoundMockS3Handler", (_MockS3Handler,), {"state": self.state})
        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
        self.port = self.httpd.server_address[1]
        self.endpoint_url = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    def __enter__(self) -> _MockS3Server:
        self.thread.start()
        return self

    def __exit__(self, *_args: object) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()

    def config(self, bucket: str = "test-eagle", prefix: str = "eagle") -> S3Config:
        return S3Config(
            endpoint_url=self.endpoint_url,
            bucket=bucket,
            prefix=prefix,
            region="us-west-004",
            access_key="test-key-id",
            secret_key="test-secret-key",
            path_style=True,
        )


class S3ClientTests(unittest.TestCase):
    def test_uri_parsing_and_config_detection(self) -> None:
        self.assertTrue(is_s3_library_spec("b2://isaac-eagle/eagle"))
        self.assertTrue(is_s3_library_spec("s3://my-bucket"))
        self.assertFalse(is_s3_library_spec("http://ginger:41596"))
        self.assertFalse(is_s3_library_spec("/tmp/Eunbi.library"))
        self.assertEqual(parse_s3_uri("b2://isaac-eagle/prod/v1"), ("isaac-eagle", "prod/v1"))
        self.assertEqual(parse_s3_uri("s3://my-bucket"), ("my-bucket", "eagle"))

    def test_put_get_head_list_range_and_preconditions(self) -> None:
        with _MockS3Server() as srv:
            client = S3Client(srv.config())
            etag1 = client.put_bytes("eagle/hello.txt", b"0123456789abcdef", content_type="text/plain")
            self.assertTrue(etag1)

            meta = client.head_object("eagle/hello.txt")
            self.assertIsNotNone(meta)
            assert meta is not None
            self.assertEqual(meta.size, 16)
            self.assertEqual(meta.etag, etag1)

            data, got_etag = client.get_bytes("eagle/hello.txt")
            self.assertEqual(data, b"0123456789abcdef")
            self.assertEqual(got_etag, etag1)

            # Presigned GET URL + HTTP Range request
            signed_url = client.presign_get("eagle/hello.txt", expires=600)
            self.assertIn("X-Amz-Signature=", signed_url)
            req = urllib.request.Request(signed_url, headers={"Range": "bytes=4-9"})
            with urllib.request.urlopen(req) as resp:
                self.assertEqual(resp.status, 206)
                self.assertEqual(resp.read(), b"456789")

            # Conditional If-Match succeeds on right ETag, fails with 412 on stale ETag
            etag2 = client.put_bytes("eagle/hello.txt", b"updated", if_match=etag1)
            self.assertNotEqual(etag1, etag2)
            with self.assertRaises(S3PreconditionFailed):
                client.put_bytes("eagle/hello.txt", b"conflict", if_match=etag1)

            # Pagination
            for i in range(5):
                client.put_bytes(f"eagle/page/{i:02d}.json", b"{}")
            listed = list(client.list_objects("eagle/page/", max_keys=2))
            self.assertEqual(len(listed), 5)
            after = list(client.list_objects("eagle/page/", start_after="eagle/page/02.json", max_keys=2))
            self.assertEqual([e.key for e in after], ["eagle/page/03.json", "eagle/page/04.json"])

            # Delete & 404
            client.delete_object("eagle/hello.txt")
            self.assertIsNone(client.head_object("eagle/hello.txt"))
            with self.assertRaises(S3NotFound):
                client.get_bytes("eagle/hello.txt")

    def test_multipart_upload(self) -> None:
        with _MockS3Server() as srv, tempfile.TemporaryDirectory() as tmp:
            client = S3Client(srv.config())
            payload = os.urandom(35_000)
            src = Path(tmp) / "big.bin"
            src.write_bytes(payload)

            with patch.object(s3_client_mod, "_MULTIPART_THRESHOLD", 10_000), patch.object(
                s3_client_mod, "_MULTIPART_PART_SIZE", 12_000
            ):
                etag = client.put_file("eagle/media/big.bin", src)
            self.assertTrue(etag)
            got, _ = client.get_bytes("eagle/media/big.bin")
            self.assertEqual(got, payload)


class S3PeerLibraryTests(unittest.TestCase):
    def test_multi_peer_import_sync_conflict_free_merge_and_lru_eviction(self) -> None:
        with _MockS3Server() as srv, tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = srv.config()

            # Three independent peer hosts: Eric, Ginger, Jack
            eric = S3EagleLibrary(cfg, cache_dir=root / "cache-eric", client_id="eric")
            ginger = S3EagleLibrary(
                cfg,
                cache_dir=root / "cache-ginger",
                cache_bytes=4 * 1024 * 1024,
                thumb_cache_bytes=4 * 1024 * 1024,
                client_id="ginger",
            )
            jack = S3EagleLibrary(cfg, cache_dir=root / "cache-jack", client_id="jack")

            eric.load()
            ginger.load()
            jack.load()

            # 1. Eric imports a ComfyUI still directly into B2 (with PromptForge prefix)
            still_path = root / "image-4210-eunbi-sunset.png"
            png_bytes = _make_png(32, 32, (240, 120, 180))
            still_path.write_bytes(png_bytes)

            res = eric.import_path(still_path, move_source=True, tags=["eunbi"])
            self.assertTrue(res.ok)
            self.assertIsNotNone(res.item_id)
            assert res.item_id is not None
            self.assertFalse(still_path.exists())  # moved after confirmed upload

            # PromptForge stamp applied automatically
            eric_item = eric.items_by_id[res.item_id]
            self.assertIn("pf:4210", eric_item.tags)
            self.assertIn("promptforge:4210", eric_item.annotation)

            # 2. Ginger and Jack sync and see Eric's import immediately
            ch_g = ginger.refresh_changed_items()
            ch_j = jack.refresh_changed_items()
            self.assertIn(res.item_id, ch_g.changed)
            self.assertIn(res.item_id, ch_j.changed)

            # 3. Concurrent edits from Ginger & Jack merge cleanly with ZERO lost updates
            ginger.update_item(res.item_id, add_tags=["from-ginger"], star=5)
            jack.update_item(res.item_id, add_tags=["from-jack"], annotation="keep this")

            # Sync all three peers
            for peer in (eric, ginger, jack):
                peer.refresh_changed_items()

            for peer in (eric, ginger, jack):
                it = peer.items_by_id[res.item_id]
                self.assertIn("eunbi", it.tags)
                self.assertIn("from-ginger", it.tags)
                self.assertIn("from-jack", it.tags)
                self.assertEqual(it.star, 5)
                self.assertEqual(it.annotation, "keep this")

            # 4. Duplicate detection without downloading existing files on Ginger
            dup_copy = root / "dup-copy.png"
            dup_copy.write_bytes(png_bytes)
            dup_res = ginger.import_path(dup_copy, move_source=True, dup_policy="reuse")
            self.assertTrue(dup_res.ok)
            self.assertTrue(dup_res.reused)
            self.assertEqual(dup_res.item_id, res.item_id)
            self.assertFalse(dup_copy.exists())

            # 5. Upscale lineage & set grouping on Eric referencing source ID
            upscaled = root / f"upscale-{res.item_id}-2x.png"
            upscaled.write_bytes(_make_png(64, 64, (100, 180, 220)))
            up_res = eric.import_path(upscaled, move_source=True)
            self.assertTrue(up_res.ok)
            assert up_res.item_id is not None

            jack.refresh_changed_items()
            src_j = jack.items_by_id[res.item_id]
            child_j = jack.items_by_id[up_res.item_id]
            self.assertIn("upscaled", src_j.tags)
            self.assertIn(f"upscale-of-{res.item_id.lower()}", child_j.tags)
            self.assertTrue(any(t.startswith("set:") for t in src_j.tags))
            self.assertEqual(
                [t for t in src_j.tags if t.startswith("set:")],
                [t for t in child_j.tags if t.startswith("set:")],
            )

            # 6. Dynamic LRU cache hydration & eviction (media evicted, thumbs kept!)
            local_thumb = jack.ensure_local_thumb(src_j)
            self.assertIsNotNone(local_thumb)
            assert local_thumb is not None
            self.assertTrue(local_thumb.is_file())

            local_media = jack.ensure_local_media(src_j)
            self.assertIsNotNone(local_media)
            assert local_media is not None
            self.assertEqual(local_media.read_bytes(), png_bytes)

            # Clear media cache to simulate eviction -> thumb stays, media re-hydrates on demand
            removed = jack.cache.media.clear()
            self.assertGreaterEqual(removed, 1)
            self.assertIsNone(jack.cached_local_media(src_j))
            self.assertTrue(local_thumb.is_file())  # independent thumb budget!

            rehydrated = jack.ensure_local_media(src_j)
            self.assertIsNotNone(rehydrated)
            assert rehydrated is not None
            self.assertEqual(rehydrated.read_bytes(), png_bytes)

            # 7. Folder & Smart Folder mutations + rename + soft delete + marks sync across peers
            ginger.refresh_changed_items()
            folder = ginger.create_folder("Eunbi")
            ginger.set_folder_auto_tags(folder.id, ["eunbi"])
            sf = ginger.create_smart_folder(
                "Eunbi 5-star",
                conditions=[
                    {
                        "match": "AND",
                        "rules": [
                            {"property": "tags", "method": "contain", "value": ["eunbi"]},
                            {"property": "rating", "method": "equal", "value": 5},
                        ],
                    }
                ],
            )
            # Nested smart folder create, update, move, and delete
            sf_child = ginger.create_smart_folder(
                "Child SF",
                parent_id=sf.id,
                conditions=[{"match": "AND", "boolean": "TRUE", "rules": [{"property": "tags", "method": "union", "value": ["eunbi"]}]}],
            )
            ginger.update_smart_folder(
                sf_child.id,
                name="Child SF Updated",
                conditions=[{"match": "AND", "boolean": "TRUE", "rules": [{"property": "tags", "method": "union", "value": ["remade-eunbi"]}]}],
            )
            ginger.move_smart_folder(sf_child.id, target_id=sf.id, place="after")
            removed_sf = ginger.delete_smart_folder(sf_child.id)
            self.assertEqual(removed_sf, 1)
            self.assertNotIn(sf_child.id, ginger.smart_folders_by_id)
            ginger.rename_item(res.item_id, "eunbi-hero-shot")
            ok_del, err_del = ginger.set_items_deleted([up_res.item_id], deleted=True)
            self.assertEqual(ok_del, [up_res.item_id])
            self.assertEqual(err_del, [])
            ginger.set_item_marks(res.item_id, start=1.25, end=4.75)

            eric.refresh_changed_items()
            self.assertIn(folder.id, eric.folders_by_id)
            self.assertEqual(eric.folders_by_id[folder.id].tags, ["eunbi"])
            self.assertIn(sf.id, eric.smart_folders_by_id)
            self.assertNotIn(sf_child.id, eric.smart_folders_by_id)
            self.assertEqual(eric.items_by_id[res.item_id].name, "eunbi-hero-shot")
            self.assertTrue(eric.items_by_id[up_res.item_id].is_deleted)
            self.assertEqual(eric.item_marks(res.item_id), {"in": 1.25, "out": 4.75})

            # 8. Concurrent snapshot compaction (HTTP 412 race) + cold start on 4th host
            snap_key = eric.compact_snapshot()
            self.assertTrue(snap_key.endswith(".json.gz"))
            # Ginger holds a stale latest_etag; compacting concurrently must not raise
            ginger_snap = ginger.compact_snapshot()
            self.assertTrue(ginger_snap.endswith(".json.gz"))
            # Add one post-snapshot event to verify snapshot + tail replay
            jack.update_item(res.item_id, add_tags=["after-snapshot"])

            laptop = S3EagleLibrary(cfg, cache_dir=root / "cache-laptop", client_id="laptop")
            laptop.load(optimistic=False)
            self.assertEqual(len(laptop.items), 2)
            self.assertIn("after-snapshot", laptop.items_by_id[res.item_id].tags)
            self.assertIn(folder.id, laptop.folders_by_id)
            self.assertIn(sf.id, laptop.smart_folders_by_id)
            self.assertEqual(laptop.item_marks(res.item_id), {"in": 1.25, "out": 4.75})

            # Warm optimistic reload from local SQLite
            laptop2 = S3EagleLibrary(cfg, cache_dir=root / "cache-laptop", client_id="laptop")
            laptop2.load(optimistic=True)
            self.assertTrue(laptop2.loaded_optimistically)
            self.assertEqual(len(laptop2.items), 2)

    def test_automatic_lru_eviction_by_byte_budget(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            from s3_library import _BoundedDirCache

            cache_dir = Path(tmp) / "media"
            # Minimum budget is 4 MiB; write 5 x 1 MiB files and ensure oldest are evicted
            cache = _BoundedDirCache(cache_dir, max_bytes=4 * 1024 * 1024)
            created: list[Path] = []
            for idx in range(5):
                src = Path(tmp) / f"f{idx}.bin"
                src.write_bytes(bytes([idx]) * (1024 * 1024))
                p = cache.seed(f"k{idx}", f"f{idx}.bin", src)
                assert p is not None
                # Give deterministic ascending mtimes
                os.utime(p, (1_700_000_000 + idx * 10, 1_700_000_000 + idx * 10))
                created.append(p)
            removed = cache.evict_to_budget()
            self.assertGreaterEqual(removed, 2)
            count, total = cache.stats()
            self.assertLessEqual(total, 4 * 1024 * 1024)
            self.assertFalse(created[0].exists())  # oldest evicted
            self.assertTrue(created[-1].exists())  # newest kept

    def test_inbox_watch_and_eagle_api_and_config_wiring(self) -> None:
        with _MockS3Server() as srv, tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            inbox = root / "comfy-out"
            inbox.mkdir()
            img1 = inbox / "render_001.png"
            img1.write_bytes(_make_png(24, 24, (40, 200, 140)))

            env = {
                "EAGLE_LIBRARY": "b2://test-eagle/eagle",
                "EAGLE_S3_ENDPOINT": srv.endpoint_url,
                "EAGLE_S3_REGION": "us-west-004",
                "EAGLE_S3_ACCESS_KEY": "ak",
                "EAGLE_S3_SECRET_KEY": "sk",
                "EAGLE_S3_CACHE_DIR": str(root / "api-cache"),
                "EAGLE_S3_CACHE_MB": "64",
                "EAGLE_S3_THUMB_CACHE_MB": "16",
            }
            with patch.dict(os.environ, env, clear=False):
                settings = load_settings()
                self.assertEqual(settings.library_spec, "b2://test-eagle/eagle")
                self.assertEqual(settings.s3_cache_mb, 64)

                lib = open_library()
                self.assertIsInstance(lib, S3EagleLibrary)
                lib.load()

                # Run inbox_watch.process_ready directly against B2 library
                new_n, reused_n, fail_n = process_ready(
                    lib,
                    [img1],
                    dup_policy="reuse",
                    notify=False,
                    sound=False,
                    inbox_root=inbox,
                )
                self.assertEqual((new_n, reused_n, fail_n), (1, 0, 0))
                self.assertFalse(img1.exists())

                # EagleAPI path / get --ensure / import
                api = EagleAPI("b2://test-eagle/eagle")
                search = api.search(limit=10)
                self.assertEqual(search["total"], 1)
                iid = search["items"][0]["id"]

                p_res = api.ensure_path(iid)
                self.assertTrue(p_res["ok"])
                self.assertTrue(Path(p_res["path"]).is_file())

                # Default get() on B2 auto-hydrates both path and thumb
                g_default = api.get(iid)
                self.assertTrue(g_default["ok"])
                self.assertTrue(Path(g_default["item"]["path"]).is_file())
                self.assertTrue(Path(g_default["item"]["local_path"]).is_file())
                self.assertTrue(Path(g_default["item"]["thumb"]).is_file())

                # --no-ensure returns metadata without local_path
                g_meta = api.get(iid, ensure=False)
                self.assertTrue(g_meta["ok"])
                self.assertNotIn("local_path", g_meta["item"])

                img2 = root / "direct_cli.png"
                img2.write_bytes(_make_png(16, 16, (10, 20, 30)))
                imp_res = api.import_file(img2, tags=["cli-test"])
                self.assertTrue(imp_res["ok"])
                self.assertIn("cli-test", imp_res["item"]["tags"])

                # B2 crop via EagleAPI (save-as-new AND overwrite)
                c_new = api.crop(iid, mode="new", x=2, y=2, width=12, height=12)
                self.assertTrue(c_new["ok"], c_new)
                self.assertEqual(c_new["item"]["width"], 12)
                self.assertEqual(c_new["item"]["height"], 12)
                self.assertNotEqual(c_new["item"]["id"], iid)

                c_over = api.crop(iid, mode="overwrite", x=0, y=0, width=16, height=10)
                self.assertTrue(c_over["ok"], c_over)
                self.assertEqual(c_over["item"]["id"], iid)
                self.assertEqual(c_over["item"]["width"], 16)
                self.assertEqual(c_over["item"]["height"], 10)

                # A second peer sees the overwritten cropped dimensions & new bytes
                peer2 = S3EagleLibrary(srv.config(), cache_dir=root / "peer2-crop", client_id="jack")
                peer2.load(optimistic=False)
                it_p2 = peer2.items_by_id[iid]
                self.assertEqual((it_p2.width, it_p2.height), (16, 10))
                local_p2 = peer2.ensure_local_media(it_p2)
                self.assertIsNotNone(local_p2)
                assert local_p2 is not None
                self.assertTrue(local_p2.is_file())


class S3MigrateAndExportTests(unittest.TestCase):
    def test_migrate_resume_verify_and_export_round_trip(self) -> None:
        with _MockS3Server() as srv, tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            local_lib = root / "Source.library"
            (local_lib / "images").mkdir(parents=True)

            # Build a realistic local Eagle library with 2 items (1 with thumb, 1 missing thumb)
            atomic_write_json(
                local_lib / "metadata.json",
                {
                    "folders": [
                        {
                            "id": "F001",
                            "name": "Eunbi",
                            "description": "",
                            "children": [],
                            "modificationTime": 1700000000000,
                            "tags": ["eunbi"],
                        }
                    ],
                    "smartFolders": [
                        {
                            "id": "SF001",
                            "name": "Top Rated",
                            "description": "",
                            "modificationTime": 1700000000000,
                            "conditions": [
                                {
                                    "match": "AND",
                                    "rules": [
                                        {"property": "rating", "method": "equal", "value": 5}
                                    ],
                                }
                            ],
                            "children": [],
                        }
                    ],
                    "modificationTime": 1700000000000,
                },
            )

            # Item 1: has explicit thumbnail
            info1 = local_lib / "images" / "MITEM00000001.info"
            info1.mkdir()
            png1 = _make_png(40, 40, (220, 60, 100))
            thumb1 = _make_png(16, 16, (220, 60, 100))
            (info1 / "hero.png").write_bytes(png1)
            (info1 / "hero_thumbnail.png").write_bytes(thumb1)
            atomic_write_json(
                info1 / "metadata.json",
                {
                    "id": "MITEM00000001",
                    "name": "hero",
                    "ext": "png",
                    "size": len(png1),
                    "width": 40,
                    "height": 40,
                    "btime": 1700000001000,
                    "mtime": 1700000001000,
                    "modificationTime": 1700000001000,
                    "tags": ["eunbi", "sunset"],
                    "folders": ["F001"],
                    "star": 5,
                    "annotation": "favorite still",
                    "isDeleted": False,
                },
            )

            # Item 2: NO thumbnail (migrate must synthesize one!)
            info2 = local_lib / "images" / "MITEM00000002.info"
            info2.mkdir()
            png2 = _make_png(48, 32, (60, 140, 220))
            (info2 / "no_thumb.png").write_bytes(png2)
            atomic_write_json(
                info2 / "metadata.json",
                {
                    "id": "MITEM00000002",
                    "name": "no_thumb",
                    "ext": "png",
                    "size": len(png2),
                    "width": 48,
                    "height": 32,
                    "btime": 1700000002000,
                    "mtime": 1700000002000,
                    "modificationTime": 1700000002000,
                    "tags": ["sofie"],
                    "folders": [],
                    "isDeleted": False,
                },
            )

            cfg = srv.config()

            # 1. Dry-run uploads nothing
            dry = migrate_local_to_s3(local_lib, cfg, workers=2, dry_run=True)
            self.assertEqual(dry.total_items, 2)
            self.assertEqual(dry.generated_thumbs, 1)
            self.assertEqual(len(srv.state.objects), 0)

            # 2. Real migration uploads both originals, 1 existing thumb + 1 generated thumb, snapshot + latest
            s1 = migrate_local_to_s3(local_lib, cfg, workers=2)
            self.assertEqual(s1.total_items, 2)
            self.assertEqual(s1.uploaded_media, 2)
            self.assertEqual(s1.uploaded_thumbs, 2)
            self.assertEqual(s1.generated_thumbs, 1)
            self.assertFalse(s1.errors)

            # 3. Resume re-run skips all existing media & thumbs
            s2 = migrate_local_to_s3(local_lib, cfg, workers=2)
            self.assertEqual(s2.uploaded_media, 0)
            self.assertEqual(s2.skipped_media, 2)
            self.assertEqual(s2.uploaded_thumbs, 0)
            self.assertEqual(s2.skipped_thumbs, 2)

            # 4. Verify 100% parity against local library
            rep = verify_s3_library(cfg, local_root=local_lib)
            self.assertTrue(rep["ok"], rep)
            self.assertEqual(rep["catalog_items"], 2)
            self.assertEqual(rep["missing_media"], 0)
            self.assertEqual(rep["missing_thumbs"], 0)
            self.assertEqual(rep["missing_in_cloud"], 0)

            # 5. Escape-hatch export back to a standard local .library
            exported_dir = root / "Restored.library"
            exp = export_s3_to_local(cfg, exported_dir, workers=2)
            self.assertTrue(exp["ok"], exp)
            self.assertEqual(exp["exported"], 2)

            restored = EagleLibrary(exported_dir, use_catalog=False)
            restored.load()
            self.assertEqual(len(restored.items), 2)
            self.assertIn("F001", restored.folders_by_id)
            self.assertIn("SF001", restored.smart_folders_by_id)
            it1 = restored.items_by_id["MITEM00000001"]
            self.assertEqual(it1.star, 5)
            self.assertEqual(it1.annotation, "favorite still")
            self.assertEqual(it1.path.read_bytes(), png1)
            self.assertIsNotNone(it1.thumb)
            assert it1.thumb is not None
            self.assertTrue(it1.thumb.is_file())

    def test_purge_trashed_and_gc_reclaim_b2_storage(self) -> None:
        with _MockS3Server() as srv, tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = srv.config()

            ginger = S3EagleLibrary(cfg, cache_dir=root / "cache-ginger", client_id="ginger")
            ginger.load(optimistic=False)
            jack = S3EagleLibrary(cfg, cache_dir=root / "cache-jack", client_id="jack")
            jack.load(optimistic=False)

            p1 = root / "keep.png"
            p2 = root / "trash_me.png"
            p1.write_bytes(_make_png(32, 32, (20, 180, 90)))
            p2.write_bytes(_make_png(24, 24, (200, 40, 40)))

            r1 = ginger.import_path(p1, tags=["keep"])
            r2 = ginger.import_path(p2, tags=["trash"])
            self.assertTrue(r1.ok and r2.ok)
            assert r1.item_id and r2.item_id

            rec2 = ginger.cloud_record(r2.item_id)
            assert rec2 is not None
            trash_media_key = rec2.media_key
            trash_thumb_key = rec2.thumb_key
            self.assertIn(("test-eagle", trash_media_key), srv.state.objects)
            self.assertIn(("test-eagle", trash_thumb_key), srv.state.objects)

            # Soft-delete item 2 and sync to peer Jack
            ginger.set_items_deleted([r2.item_id], deleted=True)
            jack.refresh_changed_items()
            self.assertTrue(jack.items_by_id[r2.item_id].is_deleted)

            # 1. Default 30-day retention skips freshly trashed item
            skip_res = ginger.purge_trashed(older_than_days=30.0)
            self.assertTrue(skip_res["ok"])
            self.assertEqual(skip_res["purged_items"], 0)
            self.assertEqual(skip_res["skipped_recent_trash"], 1)
            self.assertIn(("test-eagle", trash_media_key), srv.state.objects)

            # 2. Dry-run reports purge without removing objects
            dry_res = ginger.purge_trashed(older_than_days=0.0, dry_run=True)
            self.assertTrue(dry_res["ok"])
            self.assertEqual(dry_res["purged_items"], 1)
            self.assertIn(("test-eagle", trash_media_key), srv.state.objects)

            # 3. Real purge deletes B2 blobs, compacts snapshot, and propagates to peers
            purge_res = ginger.purge_trashed(older_than_days=0.0, dry_run=False, compact=True)
            self.assertTrue(purge_res["ok"], purge_res)
            self.assertEqual(purge_res["purged_items"], 1)
            self.assertEqual(purge_res["deleted_objects"], 2)
            self.assertNotIn(("test-eagle", trash_media_key), srv.state.objects)
            self.assertNotIn(("test-eagle", trash_thumb_key), srv.state.objects)
            self.assertNotIn(r2.item_id, ginger.items_by_id)

            # Peer Jack replays item_purge and drops item from memory + local SQLite
            jack.refresh_changed_items()
            self.assertNotIn(r2.item_id, jack.items_by_id)
            self.assertEqual(len(jack.items), 1)
            jack_warm = S3EagleLibrary(cfg, cache_dir=root / "cache-jack", client_id="jack")
            jack_warm.load(optimistic=True)
            self.assertNotIn(r2.item_id, jack_warm.items_by_id)

            # 4. Overwrite crop creates a superseded media/ key + second snapshot
            from crop import CropRect

            old_rec1 = ginger.cloud_record(r1.item_id)
            assert old_rec1 is not None
            old_media_key = old_rec1.media_key
            ginger.crop_image(ginger.items_by_id[r1.item_id], CropRect(0, 0, 16, 16), mode="overwrite")
            new_rec1 = ginger.cloud_record(r1.item_id)
            assert new_rec1 is not None
            self.assertNotEqual(old_media_key, new_rec1.media_key)
            self.assertIn(("test-eagle", old_media_key), srv.state.objects)
            ginger.compact_snapshot()

            # GC with 24h guard protects young unreferenced blob
            gc_guarded = gc_s3_library(cfg, keep_snapshots=1, min_age_hours=24.0, dry_run=True)
            self.assertTrue(gc_guarded["ok"], gc_guarded)
            self.assertGreaterEqual(gc_guarded["skipped_young_blobs"], 1)
            self.assertEqual(gc_guarded["orphan_blobs"], 0)
            self.assertGreaterEqual(gc_guarded["old_snapshots"], 1)

            # GC with min_age_hours=0 reclaims superseded blob + older snapshots
            gc_real = gc_s3_library(cfg, keep_snapshots=1, min_age_hours=0.0, dry_run=False)
            self.assertTrue(gc_real["ok"], gc_real)
            self.assertGreaterEqual(gc_real["orphan_blobs"], 1)
            self.assertGreaterEqual(gc_real["old_snapshots"], 1)
            self.assertNotIn(("test-eagle", old_media_key), srv.state.objects)
            self.assertIn(("test-eagle", new_rec1.media_key), srv.state.objects)

            # Catalog parity stays 100% clean after purge + GC
            ver = verify_s3_library(cfg)
            self.assertTrue(ver["ok"], ver)
            self.assertEqual(ver["catalog_items"], 1)
            self.assertEqual(ver["missing_media"], 0)
            self.assertEqual(ver["missing_thumbs"], 0)

    def test_snapshot_jump_and_parallel_tail_catchup(self) -> None:
        with _MockS3Server() as srv, tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = srv.config()

            ginger = S3EagleLibrary(cfg, cache_dir=root / "cache-ginger", client_id="ginger")
            ginger.load(optimistic=False)
            p0 = root / "init.png"
            p0.write_bytes(_make_png(16, 16, (10, 20, 30)))
            r0 = ginger.import_path(p0, tags=["initial"])
            assert r0.item_id
            ginger.compact_snapshot()

            # Peer starts at snapshot 1 with low snapshot_jump_threshold
            mobile = S3EagleLibrary(cfg, cache_dir=root / "cache-mobile", client_id="mobile")
            mobile.snapshot_jump_threshold = 3
            mobile.load(optimistic=False)
            self.assertEqual(len(mobile.items), 1)
            old_snap = mobile._snapshot_key

            # Ginger makes 4 mutations + compacts to snapshot 2, then adds 2 tail events
            p1 = root / "new1.png"
            p1.write_bytes(_make_png(20, 20, (50, 60, 70)))
            r1 = ginger.import_path(p1, tags=["fresh"])
            assert r1.item_id
            ginger.update_item(r0.item_id, star=5)
            sf = ginger.create_smart_folder("Fresh SF", conditions=[])
            ginger.compact_snapshot()

            # Tail events appended AFTER snapshot 2
            ginger.update_item(r1.item_id, add_tags=["post-snap-tail-1"])
            ginger.update_item(r1.item_id, add_tags=["post-snap-tail-2"])

            # Clear request log and refresh mobile -> should jump directly to snapshot 2
            srv.state.requests.clear()
            ext = mobile.refresh_changed_items()
            self.assertNotEqual(mobile._snapshot_key, old_snap)
            self.assertIn(r0.item_id, ext.changed)
            self.assertIn(r1.item_id, ext.changed)
            self.assertTrue(ext.trees_changed)
            self.assertIn(sf.id, mobile.smart_folders_by_id)
            self.assertEqual(mobile.items_by_id[r0.item_id].star, 5)
            self.assertIn("post-snap-tail-1", mobile.items_by_id[r1.item_id].tags)
            self.assertIn("post-snap-tail-2", mobile.items_by_id[r1.item_id].tags)

            # Verify it downloaded the compacted snapshot and only the 2 post-snapshot events (not all 5+ events)
            event_gets = [k for (op, k) in srv.state.requests if op == "GET" and "/events/" in k]
            snap_gets = [k for (op, k) in srv.state.requests if op == "GET" and "/catalog/snapshot-" in k]
            self.assertEqual(len(snap_gets), 1)
            self.assertEqual(len(event_gets), 2)

    def test_folder_auto_tags_applied_on_b2_update_batch_and_import(self) -> None:
        with _MockS3Server() as srv, tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = srv.config()

            ginger = S3EagleLibrary(cfg, cache_dir=root / "cache-ginger", client_id="ginger")
            ginger.load(optimistic=False)
            jack = S3EagleLibrary(cfg, cache_dir=root / "cache-jack", client_id="jack")
            jack.load(optimistic=False)

            folder = ginger.create_folder("Eunbi")
            ginger.set_folder_auto_tags(folder.id, ["eunbi"])

            p1 = root / "a.png"
            p2 = root / "b.png"
            p3 = root / "c.png"
            p1.write_bytes(_make_png(16, 16, (10, 20, 30)))
            p2.write_bytes(_make_png(16, 16, (40, 50, 60)))
            p3.write_bytes(_make_png(16, 16, (70, 80, 90)))

            r1 = ginger.import_path(p1)
            r2 = ginger.import_path(p2)
            # Import directly into folder Eunbi -> auto-tag applied
            r3 = ginger.import_path(p3, folders=[folder.id])
            assert r1.item_id and r2.item_id and r3.item_id
            self.assertIn("eunbi", ginger.items_by_id[r3.item_id].tags)

            # Single update_item adding folder -> auto-tag applied
            ginger.update_item(r1.item_id, add_folders=[folder.id])
            self.assertIn("eunbi", ginger.items_by_id[r1.item_id].tags)

            # Batch update_items_batch adding folder -> auto-tag applied
            ok_n, errs = ginger.update_items_batch([r2.item_id], add_folders=[folder.id])
            self.assertEqual((ok_n, errs), (1, []))
            self.assertIn("eunbi", ginger.items_by_id[r2.item_id].tags)

            # Removing the tag while keeping the folder should NOT re-add it on later folder-noop update
            ginger.update_item(r1.item_id, remove_tags=["eunbi"])
            self.assertNotIn("eunbi", ginger.items_by_id[r1.item_id].tags)
            ginger.update_item(r1.item_id, set_folders=[folder.id])
            self.assertNotIn("eunbi", ginger.items_by_id[r1.item_id].tags)

            # Peer Jack replays all events and sees identical auto-tags
            jack.refresh_changed_items()
            self.assertNotIn("eunbi", jack.items_by_id[r1.item_id].tags)
            self.assertIn("eunbi", jack.items_by_id[r2.item_id].tags)
            self.assertIn("eunbi", jack.items_by_id[r3.item_id].tags)


if __name__ == "__main__":
    unittest.main()
