from __future__ import annotations

import contextlib
import io
import json
import os
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest.mock import patch

from api import EagleAPI
from config import is_remote_library_spec, load_settings
from integrations_queue import STATUS_FILE_MISSING, STATUS_OK, post_bust_enhance, post_edit
from library import EagleLibrary, open_library
from remote_library import RemoteEagleLibrary, RemoteMediaCache
from remote_protocol import deserialize_item
from server import EagleHTTPServer, LibraryServerState, create_server
from sets import join_into_set
from upscale_queue import post_upscale
from write import WriteError, atomic_write_json

# Valid minimal 1x1 PNG bytes
_TINY_PNG = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc\xf8\xcf\xc0"
    b"\x00\x00\x03\x01\x01\x00\x18\xdd\x8d\xb0\x00\x00\x00\x00IEND\xaeB`\x82"
)


def _make_sample_library(root: Path) -> Path:
    lib = root / "Sample.library"
    (lib / "images").mkdir(parents=True)
    meta = {
        "folders": [
            {"id": "FOLD1", "name": "Portraits", "tags": ["auto-portrait"], "children": []},
        ],
        "smartFolders": [
            {
                "id": "SF1",
                "name": "Rated 4+",
                "conditions": [
                    {
                        "match": "AND",
                        "rules": [
                            {"property": "rating", "method": "gte", "value": 4}
                        ],
                    }
                ],
                "children": [],
            },
            {
                "id": "SF2",
                "name": "Tagged Eunbi",
                "conditions": [
                    {
                        "match": "AND",
                        "rules": [
                            {"property": "tags", "method": "contain", "value": ["eunbi"]}
                        ],
                    }
                ],
                "children": [],
            },
        ],
    }
    atomic_write_json(lib / "metadata.json", meta)
    atomic_write_json(lib / "mtime.json", {})

    def add_item(
        iid: str,
        name: str,
        ext: str,
        payload: bytes,
        *,
        tags: list[str],
        star: int | None = None,
        with_thumb: bool = True,
        btime: int = 1_700_000_000_000,
    ) -> None:
        idir = lib / "images" / f"{iid}.info"
        idir.mkdir(parents=True)
        (idir / f"{name}.{ext}").write_bytes(payload)
        if with_thumb:
            (idir / f"{name}_thumbnail.png").write_bytes(_TINY_PNG)
        imeta = {
            "id": iid,
            "name": name,
            "ext": ext,
            "size": len(payload),
            "width": 100,
            "height": 200,
            "tags": tags,
            "folders": [],
            "annotation": "",
            "isDeleted": False,
            "modificationTime": btime,
            "btime": btime,
            "mtime": btime,
        }
        if star is not None:
            imeta["star"] = star
        atomic_write_json(idir / "metadata.json", imeta)

    add_item(
        "M000000000001",
        "eunbi-cafe",
        "png",
        _TINY_PNG,
        tags=["eunbi", "cafe"],
        star=5,
        btime=1_700_000_001_000,
    )
    add_item(
        "M000000000002",
        "clip-demo",
        "mp4",
        b"0123456789ABCDEF" * 4,
        tags=["eunbi"],
        star=3,
        btime=1_700_000_002_000,
    )
    return lib


class _RunningServer:
    def __init__(self, lib_root: Path, *, token: str | None = None) -> None:
        self.httpd, self.state = create_server(
            lib_root,
            host="127.0.0.1",
            port=0,
            token=token,
            watch_interval_s=60.0,
            quiet=True,
        )
        host, port = self.httpd.server_address[:2]
        self.url = f"http://{host}:{port}"
        self._thread = threading.Thread(
            target=self.httpd.serve_forever,
            kwargs={"poll_interval": 0.1},
            daemon=True,
        )

    def __enter__(self) -> _RunningServer:
        self._thread.start()
        return self

    def __exit__(self, *_exc: object) -> None:
        self.state.stop_watcher()
        self.httpd.shutdown()
        self.httpd.server_close()
        self._thread.join(timeout=3.0)


class RemoteConfigTest(unittest.TestCase):
    def test_is_remote_library_spec(self) -> None:
        self.assertTrue(is_remote_library_spec("http://ginger:41596"))
        self.assertTrue(is_remote_library_spec("https://ginger.ts.net/eagle"))
        self.assertFalse(is_remote_library_spec("/home/isaac/Eunbi.library"))
        self.assertFalse(is_remote_library_spec(Path("/tmp/Lib.library")))
        self.assertFalse(is_remote_library_spec(None))

    def test_config_toml_remote_library(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = Path(td) / "config.toml"
            cfg.write_text(
                'library = "http://ginger:41596/"\n'
                'remote_token = "secret-tok"\n'
                "remote_cache_mb = 512\n",
                encoding="utf-8",
            )
            env = {
                "EAGLE_BROWSE_CONFIG": str(cfg),
                "EAGLE_LIBRARY": "",
                "EAGLE_REMOTE_TOKEN": "",
                "EAGLE_REMOTE_CACHE_MB": "",
            }
            with patch.dict(os.environ, env, clear=False):
                settings = load_settings()
            self.assertEqual(settings.library_url, "http://ginger:41596")
            self.assertEqual(settings.library_spec, "http://ginger:41596")
            self.assertEqual(settings.remote_token, "secret-tok")
            self.assertEqual(settings.remote_cache_mb, 512)

            lib = open_library("http://ginger:41596", cache_dir=Path(td) / "cache")
            self.assertIsInstance(lib, RemoteEagleLibrary)
            self.assertTrue(lib.is_remote)

            local = open_library(Path(td) / "Local.library")
            self.assertIsInstance(local, EagleLibrary)
            self.assertFalse(local.is_remote)


class RemoteLibraryRoundTripTest(unittest.TestCase):
    def test_legacy_thumbnail_path_is_not_remote_media(self) -> None:
        item = deserialize_item({
            "id": "IMAGE", "name": "image", "ext": "png",
            "remote_path": "/library/images/IMAGE.info/image_thumbnail.png",
            "has_media": True, "has_thumb": True,
        })
        self.assertTrue(item.remote_has_thumb)
        self.assertFalse(item.has_media)

    def test_preview_only_snapshot_and_media_endpoint(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            lib_dir = _make_sample_library(root)
            iid = "M000000000001"
            (lib_dir / "images" / f"{iid}.info" / "eunbi-cafe.png").unlink()
            with _RunningServer(lib_dir) as srv:
                remote = RemoteEagleLibrary(srv.url, cache_dir=root / "cache")
                remote.load()
                item = remote.items_by_id[iid]
                self.assertFalse(remote.has_media(item))
                self.assertIsNone(remote.ensure_local_media(item))
                self.assertIsNone(remote.media_url_for(item))
                self.assertEqual(remote.ensure_local_thumb(item).read_bytes(), _TINY_PNG)
                with self.assertRaises(urllib.error.HTTPError) as error:
                    urllib.request.urlopen(f"{srv.url}/v1/items/{iid}/media", timeout=5)
                self.assertEqual(error.exception.code, 404)
                error.exception.close()

                # A client may have downloaded the preview as media before
                # this fix. Ignore it even after the original returns.
                stale = remote.cache.media_target_path(item)
                stale.parent.mkdir(parents=True, exist_ok=True)
                stale.write_bytes(b"preview")
                self.assertIsNone(remote.cached_local_media(item))
                (lib_dir / "images" / f"{iid}.info" / "eunbi-cafe.png").write_bytes(_TINY_PNG)
                srv.state.poll_disk_changes(force=True)
                self.assertIn(iid, remote.refresh_changed_items().changed)
                self.assertTrue(remote.has_media(item))
                self.assertIsNone(remote.cached_local_media(item))
                self.assertEqual(remote.ensure_local_media(item).read_bytes(), _TINY_PNG)

    def test_snapshot_range_etag_and_cache(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            lib_dir = _make_sample_library(root)
            with _RunningServer(lib_dir) as srv:
                remote = RemoteEagleLibrary(
                    srv.url, cache_dir=root / "cache", cache_bytes=16 * 1024 * 1024
                )
                remote.load()

                self.assertTrue(remote.is_remote)
                self.assertEqual(len(remote.items), 2)
                self.assertEqual(remote.library_name, "Sample.library")
                self.assertIn("FOLD1", remote.folders_by_id)
                self.assertEqual(remote.count_smart_folder("SF1"), 1)
                self.assertEqual(remote.count_smart_folder("SF2"), 2)

                img = remote.items_by_id["M000000000001"]
                vid = remote.items_by_id["M000000000002"]
                self.assertTrue(img.is_remote)
                self.assertTrue(remote.has_media(img))
                self.assertIsNone(remote.cached_local_media(img))

                # Thumbnail fetch & disk cache hit
                thumb_p = remote.ensure_local_thumb(img)
                self.assertIsNotNone(thumb_p)
                assert thumb_p is not None
                self.assertEqual(thumb_p.read_bytes(), _TINY_PNG)
                self.assertEqual(remote.ensure_local_thumb(img), thumb_p)

                # Full media fetch preserves real filename
                media_p = remote.ensure_local_media(img)
                self.assertIsNotNone(media_p)
                assert media_p is not None
                self.assertEqual(media_p.name, "eunbi-cafe.png")
                self.assertEqual(media_p.read_bytes(), _TINY_PNG)
                self.assertEqual(remote.cached_local_media(img), media_p)

                # HTTP Range request on video media (206 + HEAD + 416 + ETag 304)
                media_url = remote.media_url_for(vid)
                assert media_url is not None
                req = urllib.request.Request(media_url, headers={"Range": "bytes=4-11"})
                with urllib.request.urlopen(req) as resp:
                    self.assertEqual(resp.status, 206)
                    self.assertEqual(resp.headers.get("Accept-Ranges"), "bytes")
                    self.assertEqual(resp.headers.get("Content-Range"), "bytes 4-11/64")
                    self.assertEqual(resp.read(), b"456789AB")
                    etag = resp.headers.get("ETag")

                # ETag conditional request returns 304
                assert etag is not None
                req_304 = urllib.request.Request(media_url, headers={"If-None-Match": etag})
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    urllib.request.urlopen(req_304)
                self.assertEqual(ctx.exception.code, 304)

                # Out-of-bounds range returns 416
                req_416 = urllib.request.Request(media_url, headers={"Range": "bytes=999-1000"})
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    urllib.request.urlopen(req_416)
                self.assertEqual(ctx.exception.code, 416)

                # HEAD returns Content-Length without body
                req_head = urllib.request.Request(media_url, method="HEAD")
                with urllib.request.urlopen(req_head) as resp:
                    self.assertEqual(resp.status, 200)
                    self.assertEqual(resp.headers.get("Content-Length"), "64")
                    self.assertEqual(resp.read(), b"")

    def test_auth_token_enforcement(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            lib_dir = _make_sample_library(root)
            with _RunningServer(lib_dir, token="top-secret") as srv:
                no_tok = RemoteEagleLibrary(srv.url, cache_dir=root / "c1")
                with self.assertRaises(RuntimeError):
                    no_tok.load()

                good = RemoteEagleLibrary(
                    srv.url, token="top-secret", cache_dir=root / "c2"
                )
                good.load()
                self.assertEqual(len(good.items), 2)
                vid = good.items_by_id["M000000000002"]
                url = good.media_url_for(vid)
                assert url is not None
                self.assertIn("token=top-secret", url)
                with urllib.request.urlopen(url) as resp:
                    self.assertEqual(resp.status, 200)
                    self.assertEqual(len(resp.read()), 64)

    def test_mutations_sets_and_smart_folders_persist_to_disk(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            lib_dir = _make_sample_library(root)
            with _RunningServer(lib_dir) as srv:
                remote = RemoteEagleLibrary(srv.url, cache_dir=root / "cache")
                remote.load()

                # Single update: rating, annotation, tags, folder (triggers auto-tag!)
                updated = remote.update_item(
                    "M000000000002",
                    star=4,
                    annotation="favorite clip",
                    add_tags=["night"],
                    add_folders=["FOLD1"],
                )
                self.assertEqual(updated.star, 4)
                self.assertEqual(updated.annotation, "favorite clip")
                self.assertIn("night", updated.tags)
                self.assertIn("auto-portrait", updated.tags)
                self.assertIn("FOLD1", updated.folders)
                self.assertEqual(remote.count_smart_folder("SF1"), 2)

                # Batch update + set grouping
                ok, errs = remote.update_items_batch(
                    ["M000000000001", "M000000000002"], add_tags=["batch-tag"]
                )
                self.assertEqual(ok, 2)
                self.assertEqual(errs, [])
                set_tag = join_into_set(
                    remote,
                    remote.items_by_id["M000000000001"],
                    remote.items_by_id["M000000000002"],
                )
                self.assertIsNotNone(set_tag)
                assert set_tag is not None
                self.assertEqual(len(remote.items_in_set(set_tag)), 2)

                # Soft delete and restore
                ok_ids, errs = remote.set_items_deleted(["M000000000002"], deleted=True)
                self.assertEqual(ok_ids, ["M000000000002"])
                self.assertEqual(errs, [])
                self.assertTrue(remote.items_by_id["M000000000002"].is_deleted)
                remote.set_items_deleted(["M000000000002"], deleted=False)
                self.assertFalse(remote.items_by_id["M000000000002"].is_deleted)

                # Rename item
                renamed = remote.rename_item("M000000000001", "eunbi-rooftop")
                self.assertEqual(renamed.name, "eunbi-rooftop")
                self.assertTrue(
                    (lib_dir / "images/M000000000001.info/eunbi-rooftop.png").is_file()
                )

                # Create folder & auto-tags
                folder = remote.create_folder("Outfits")
                self.assertEqual(folder.name, "Outfits")
                folder = remote.set_folder_auto_tags(folder.id, ["outfit", "wardrobe"])
                self.assertEqual(folder.tags, ["outfit", "wardrobe"])

                # Smart folder create, update, move, delete
                sf = remote.create_smart_folder(
                    "Night shots",
                    conditions=[
                        {
                            "match": "AND",
                            "rules": [{"property": "tags", "method": "contain", "value": ["night"]}],
                        }
                    ],
                )
                self.assertEqual(remote.count_smart_folder(sf.id), 1)
                sf = remote.update_smart_folder(sf.id, name="Night clips")
                self.assertEqual(sf.name, "Night clips")
                remote.move_smart_folder(sf.id, place="first")
                self.assertEqual(remote.smart_folders[0].id, sf.id)
                removed = remote.delete_smart_folder(sf.id)
                self.assertEqual(removed, 1)
                self.assertNotIn(sf.id, remote.smart_folders_by_id)

            # Re-open locally from disk to confirm every mutation persisted cleanly
            disk = EagleLibrary(lib_dir)
            disk.load()
            self.assertEqual(disk.items_by_id["M000000000001"].name, "eunbi-rooftop")
            self.assertEqual(disk.items_by_id["M000000000002"].star, 4)
            self.assertIn("batch-tag", disk.items_by_id["M000000000001"].tags)
            self.assertIn("Outfits", {f.name for f in disk.folders})

    def test_incremental_refresh_and_server_restart_resync(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            lib_dir = _make_sample_library(root)
            with _RunningServer(lib_dir) as srv:
                remote = RemoteEagleLibrary(srv.url, cache_dir=root / "cache")
                remote.load()
                self.assertEqual(len(remote.items), 2)

                # No-op refresh returns empty ExternalChanges
                noop = remote.refresh_changed_items()
                self.assertEqual(noop.changed, [])
                self.assertFalse(noop.trees_changed)

                # External disk edit + brand-new item imported on server host
                ext_lib = EagleLibrary(lib_dir)
                ext_lib.load()
                ext_lib.update_item("M000000000001", add_tags=["from-ginger"])

                new_dir = lib_dir / "images" / "M000000000003.info"
                new_dir.mkdir(parents=True)
                (new_dir / "fresh.png").write_bytes(_TINY_PNG)
                atomic_write_json(
                    new_dir / "metadata.json",
                    {
                        "id": "M000000000003",
                        "name": "fresh",
                        "ext": "png",
                        "size": len(_TINY_PNG),
                        "width": 10,
                        "height": 10,
                        "tags": ["new-import"],
                        "folders": [],
                        "annotation": "",
                        "isDeleted": False,
                        "modificationTime": 1_700_000_009_000,
                        "btime": 1_700_000_009_000,
                        "mtime": 1_700_000_009_000,
                    },
                )

                srv.state.poll_disk_changes(force=True)
                delta = remote.refresh_changed_items()
                self.assertIn("M000000000001", delta.changed)
                self.assertIn("M000000000003", delta.changed)
                self.assertIn("from-ginger", remote.items_by_id["M000000000001"].tags)
                self.assertIn("M000000000003", remote.items_by_id)

            # Restart server on a fresh instance (new server_id) on same port/url
            with _RunningServer(lib_dir) as srv2:
                remote.base_url = srv2.url
                resync = remote.refresh_changed_items()
                self.assertTrue(resync.trees_changed)
                self.assertEqual(len(remote.items), 3)

    def test_lru_cache_eviction(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cache = RemoteMediaCache(Path(td) / "cache", max_bytes=4 * 1024 * 1024)
            # Override budget smaller for fast unit testing
            cache.max_bytes = 2000
            cache.thumbs_dir.mkdir(parents=True)
            f1 = cache.thumbs_dir / "a.png"
            f2 = cache.thumbs_dir / "b.png"
            f3 = cache.thumbs_dir / "c.png"
            f1.write_bytes(b"x" * 1000)
            f2.write_bytes(b"y" * 1000)
            f3.write_bytes(b"z" * 1000)
            now = time.time()
            os.utime(f1, (now - 30, now - 30))
            os.utime(f2, (now - 20, now - 20))
            os.utime(f3, (now - 10, now - 10))
            removed = cache.evict_to_budget()
            self.assertGreaterEqual(removed, 2)
            self.assertFalse(f1.exists())
            self.assertTrue(f3.exists())

    def test_promptforge_and_eagle_api_against_remote(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            lib_dir = _make_sample_library(root)
            with _RunningServer(lib_dir) as srv:
                api = EagleAPI(srv.url)
                self.assertTrue(api.library.is_remote)
                found = api.search(tags=["cafe"])
                self.assertTrue(found["ok"])
                self.assertEqual(found["total"], 1)
                self.assertEqual(found["items"][0]["id"], "M000000000001")

                # Mutations via EagleAPI
                res = api.add_tags("M000000000001", ["api-remote"])
                self.assertTrue(res["ok"])
                self.assertIn("api-remote", api.get("M000000000001")["item"]["tags"])

                # Phase 2 actions return clean unsupported message
                crop_res = api.crop("M000000000001", aspect="1:1")
                self.assertFalse(crop_res["ok"])
                self.assertIn("remote", crop_res["error"].lower())

                # PromptForge upscale uses server's remote_path, not local missing check
                item = api.library.items_by_id["M000000000001"]
                # Pretend item.path doesn't exist locally (different machine)
                item.path = Path("/nonexistent/on/jack/eunbi-cafe.png")
                item.remote_path = "/home/isaac/Dropbox/ISAAC/GENNIE/Eunbi.library/images/M000000000001.info/eunbi-cafe.png"

                captured: dict[str, object] = {}

                def fake_post(url: str, payload: dict, *, token: str | None) -> tuple[int, dict]:
                    captured["url"] = url
                    captured["payload"] = payload
                    return 200, {"ok": True}

                with patch("upscale_queue._post", side_effect=fake_post):
                    up = post_upscale(item)
                self.assertEqual(up.status, STATUS_OK)
                self.assertEqual(captured["payload"]["image_path"], item.remote_path)

                with patch("integrations_queue._post", side_effect=fake_post):
                    ed = post_edit(item, prompt="blue dress", engine="qwen")
                    bu = post_bust_enhance(item, engine="qwen")
                self.assertNotEqual(ed.status, STATUS_FILE_MISSING)
                self.assertEqual(ed.status, STATUS_OK)
                self.assertEqual(bu.status, STATUS_OK)

                # CLI accepts --library both before and after the subcommand
                import io
                from contextlib import redirect_stdout
                import cli

                for argv in (
                    ["--library", srv.url, "search", "--limit", "1", "--json"],
                    ["search", "--library", srv.url, "--limit", "1", "--json"],
                ):
                    buf = io.StringIO()
                    with redirect_stdout(buf):
                        rc = cli.main(argv)
                    self.assertEqual(rc, 0)
                    parsed = json.loads(buf.getvalue())
                    self.assertTrue(parsed["ok"])
                    self.assertEqual(parsed["count"], 1)


class ServerErrorLogTest(unittest.TestCase):
    def _logged(self, exc: Exception) -> str:
        server = EagleHTTPServer.__new__(EagleHTTPServer)
        out = io.StringIO()
        with contextlib.redirect_stderr(out):
            try:
                raise exc
            except Exception:  # noqa: BLE001
                server.handle_error(None, ("127.0.0.1", 1))
        return out.getvalue()

    def test_client_disconnects_are_not_logged(self) -> None:
        self.assertEqual(self._logged(ConnectionResetError(104, "reset by peer")), "")
        self.assertEqual(self._logged(BrokenPipeError()), "")

    def test_other_errors_keep_their_traceback(self) -> None:
        self.assertIn("ValueError: boom", self._logged(ValueError("boom")))


if __name__ == "__main__":
    unittest.main()
