"""Persistent catalog must preserve disk scan semantics across processes."""

import json
import os
from pathlib import Path
import shutil
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from api import EagleAPI, _item_to_dict
from write import WriteError
from eagle_catalog import catalog_path, local_catalog
from library import EagleLibrary, open_library
from test_external_refresh import TempLibrary


class CatalogTest(unittest.TestCase):
    def setUp(self):
        self.tmp = TempLibrary()
        self.addCleanup(self.tmp.cleanup)
        self.root = self.tmp.root
        cache = TemporaryDirectory()
        self.addCleanup(cache.cleanup)
        env = patch.dict(os.environ, XDG_CACHE_HOME=cache.name)
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("EAGLE_BROWSE_SQLITE", None)
        self.path = catalog_path(self.root)

    def load(self, hits, *, optimistic=False):
        lib = open_library(self.root)
        lib.load(optimistic=optimistic)
        self.assertEqual(lib.catalog_hits, hits)
        return lib

    def test_default_on_opt_out_and_cache_isolation(self):
        with patch.dict(os.environ, EAGLE_BROWSE_SQLITE="0"):
            self.load(0)
        self.assertFalse(self.path.exists())
        # Enabled by default when EAGLE_BROWSE_SQLITE is unset.
        self.load(0)
        self.assertTrue(self.path.exists())
        self.load(3)
        other = TempLibrary()
        self.addCleanup(other.cleanup)
        self.assertNotEqual(catalog_path(other.root), self.path)
        with patch.dict(os.environ, XDG_CACHE_HOME=str(self.root)):
            with self.assertLogs("eagle_catalog", level="WARNING"):
                self.assertEqual(len(self.load(0).items), 3)
        self.assertFalse((self.root / "eagle-browse").exists())

    def test_round_trip_no_sidecar_reads_or_writes_on_hit(self):
        self.tmp.external_edit("ITEM1", tags=["READY", "a"], folders=["B"], star=4,
                               width=230, height=900, duration=3.75, mtime=888,
                               annotation="café", size=123)
        self.tmp.external_edit("ITEM2", isDeleted=True)
        (self.tmp.item_dir("ITEM1") / "asset1_thumbnail.png").touch()
        before = {p: p.stat().st_mtime_ns for p in self.root.rglob("*")}
        disk = EagleLibrary(self.root)
        disk.load()
        self.assertEqual(disk.items, self.load(0).items)
        self.assertEqual(self.path.stat().st_mode & 0o077, 0)
        mtime = self.path.stat().st_mtime_ns
        with patch("eagle_catalog._item_from_dir", side_effect=AssertionError("reparse")):
            warm = self.load(3)
        self.assertEqual(disk.items, warm.items)
        self.assertEqual(warm.count_smart_folder("sf-ready"), 1)
        self.assertEqual(self.path.stat().st_mtime_ns, mtime)
        self.assertEqual(before, {p: p.stat().st_mtime_ns for p in self.root.rglob("*")})
        self.assertEqual(warm.refresh_changed_items().changed, [])

    def test_optimistic_load_and_background_reconcile(self):
        self.tmp.external_edit("ITEM1", tags=["ready"], star=5, annotation="note")
        disk = EagleLibrary(self.root)
        disk.load()
        # First call builds v3 catalog even when optimistic=True (cold fallback).
        cold = self.load(0, optimistic=True)
        self.assertFalse(cold.loaded_optimistically)
        self.assertEqual(disk.items, cold.items)

        # Warm optimistic load reads SQLite without scanning or stat'ing images/.
        with patch("eagle_catalog._item_from_dir", side_effect=AssertionError("reparse")), \
                patch("os.scandir", side_effect=AssertionError("scandir")):
            fast = self.load(3, optimistic=True)
        self.assertTrue(fast.loaded_optimistically)
        self.assertEqual(disk.items, fast.items)
        self.assertEqual(fast.count_smart_folder("sf-ready"), 1)

        # Simulate offline changes (edit + delete + add) then reconcile.
        existing_ref = fast.items_by_id["ITEM0"]
        self.tmp.external_edit("ITEM0", tags=["ready"], star=3)
        shutil.rmtree(self.tmp.item_dir("ITEM2"))
        added_dir = self.tmp.item_dir("ADDED")
        added_dir.mkdir()
        (added_dir / "new.png").write_bytes(b"png")
        (added_dir / "metadata.json").write_text(
            json.dumps({"id": "ADDED", "name": "new", "ext": "png", "tags": ["ready"]})
        )

        # Cancelled reconcile must never prune SQLite or mutate partial state.
        cancelled = fast.reconcile_catalog(cancelled=lambda: True)
        self.assertEqual(cancelled.changed, [])
        self.assertTrue(fast.loaded_optimistically)

        changes = fast.reconcile_catalog()
        self.assertFalse(fast.loaded_optimistically)
        self.assertEqual(set(changes.changed), {"ITEM0", "ITEM2", "ADDED"})
        # Live Item identity is preserved across in-place update.
        self.assertIs(fast.items_by_id["ITEM0"], existing_ref)
        self.assertEqual(existing_ref.star, 3)
        self.assertNotIn("ITEM2", fast.items_by_id)
        self.assertIn("ADDED", fast.items_by_id)
        self.assertEqual(fast.count_smart_folder("sf-ready"), 3)

        # Reconcile also persisted the diff into SQLite v3.
        next_fast = self.load(3, optimistic=True)
        self.assertEqual(set(next_fast.items_by_id), {"ITEM0", "ITEM1", "ADDED"})
        self.assertEqual(next_fast.items_by_id["ITEM0"].star, 3)

    def test_new_edited_removed_and_partial_items(self):
        self.load(0)
        self.tmp.external_edit("ITEM0", tags=["ready"])
        shutil.rmtree(self.tmp.item_dir("ITEM1"))
        new = self.tmp.item_dir("NEW")
        new.mkdir()
        (new / "image.jpg").touch()
        meta = new / "metadata.json"
        meta.write_text('{"id":')
        lib = self.load(1)
        self.assertEqual(set(lib.items_by_id), {"ITEM0", "ITEM2"})
        self.assertEqual(lib.count_smart_folder("sf-ready"), 1)
        meta.write_text(json.dumps({"id": "NEW", "name": "image", "ext": "jpg"}))
        self.assertEqual([it.id for it in lib.scan_new_items()], ["NEW"])
        # scan_new_items persisted NEW to SQLite incrementally.
        self.load(3)
        with sqlite3.connect(self.path) as db:
            self.addCleanup(db.close)
            ids = {row[0] for row in db.execute("SELECT item_id FROM items")}
        self.assertEqual(ids, {"ITEM0", "ITEM2", "NEW"})

    def test_metadata_only_and_media_only_changes(self):
        self.load(0)
        meta = self.tmp.item_dir("ITEM0") / "metadata.json"
        old = meta.stat()
        meta.write_text(meta.read_text().replace("asset0", "edited"))
        os.utime(meta, ns=(old.st_atime_ns, old.st_mtime_ns))
        self.assertEqual(self.load(2).items_by_id["ITEM0"].name, "edited")
        (self.tmp.item_dir("ITEM1") / "asset1.png").unlink()
        thumb = self.tmp.item_dir("ITEM2") / "asset2_thumbnail.jpg"
        thumb.touch()
        lib = self.load(1)
        self.assertNotIn("ITEM1", lib.items_by_id)
        self.assertEqual(lib.items_by_id["ITEM2"].thumb, thumb)

    def test_local_writes_and_live_external_refresh_survive_restart(self):
        self.load(0)
        lib = self.load(3)
        lib.update_item("ITEM1", add_tags=["ready"])
        self.tmp.external_edit("ITEM2", star=5)
        self.assertIn("ITEM2", lib.refresh_changed_items().changed)
        # Incremental SQLite updates keep all 3 rows warm across restart.
        reopened = self.load(3)
        self.assertEqual(reopened.items_by_id["ITEM2"].star, 5)
        self.assertEqual(reopened.count_smart_folder("sf-ready"), 1)

    def test_incomplete_scan_never_prunes_and_newer_commit_wins(self):
        self.load(0)
        with self.assertRaises(InterruptedError):
            with local_catalog(self.root) as catalog:
                catalog.read(self.tmp.item_dir("ITEM0"))
                raise InterruptedError
        self.load(3)
        with local_catalog(self.root) as slow:
            slow.read(self.tmp.item_dir("ITEM1"))
            self.tmp.external_edit("ITEM2", star=3)
            self.load(2)
        self.assertEqual(self.load(3).items_by_id["ITEM2"].star, 3)

    def test_malformed_cache_row_reparsed(self):
        self.load(0)
        with sqlite3.connect(self.path) as db:
            self.addCleanup(db.close)
            db.execute("UPDATE items SET original='../escape' WHERE item_id='ITEM0'")
            db.execute("UPDATE items SET tags=? WHERE item_id='ITEM1'", ("\x1ejson:{",))
        self.assertEqual(self.load(1).items_by_id["ITEM0"].path.name, "asset0.png")
        self.load(3)

    def test_swapped_ids_cannot_redirect_edits(self):
        self.load(0)
        with sqlite3.connect(self.path) as db:
            self.addCleanup(db.close)
            db.execute("UPDATE items SET item_id=CASE item_id WHEN 'ITEM0' THEN 'ITEM1' "
                       "ELSE 'ITEM0' END WHERE item_id IN ('ITEM0','ITEM1')")
        lib = self.load(1)
        self.assertEqual(lib.items_by_id["ITEM0"].item_dir, self.tmp.item_dir("ITEM0"))
        self.load(3)
        lib.update_item("ITEM0", star=5)
        for iid, expected in (("ITEM0", 5), ("ITEM1", None)):
            data = json.loads((self.tmp.item_dir(iid) / "metadata.json").read_text())
            self.assertEqual(data.get("star"), expected)

    def test_wrong_sidecar_identity_retried(self):
        self.tmp.external_edit("ITEM0", id="ITEM1")
        lib = self.load(0)
        self.assertNotIn("ITEM0", lib.items_by_id)
        self.assertEqual(lib.items_by_id["ITEM1"].item_dir, self.tmp.item_dir("ITEM1"))
        self.tmp.external_edit("ITEM0", id="ITEM0")
        self.assertEqual([it.id for it in lib.scan_new_items()], ["ITEM0"])

    def test_valid_looking_cache_damage_repaired(self):
        (self.tmp.item_dir("ITEM1") / "stray.png").touch()
        thumb = self.tmp.item_dir("ITEM2") / "asset2_thumbnail.png"
        thumb.touch()
        disk = self.load(0)
        with sqlite3.connect(self.path) as db:
            self.addCleanup(db.close)
            db.execute("UPDATE items SET is_deleted=1 WHERE item_id='ITEM0'")
            db.execute("UPDATE items SET original='stray.png' WHERE item_id='ITEM1'")
            db.execute("UPDATE items SET original=thumbnail WHERE item_id='ITEM2'")
        self.assertEqual(self.load(0).items, disk.items)
        self.assertEqual(self.load(3).items, disk.items)

    def test_link_targets_disappear_and_reappear_without_directory_changes(self):
        media = self.tmp.item_dir("ITEM0") / "asset0.png"
        thumb = self.tmp.item_dir("ITEM1") / "asset1_thumbnail.png"
        media_target = self.root / "media.png"
        thumb_target = self.root / "thumb.png"
        media.rename(media_target)
        media.symlink_to(media_target)
        thumb_target.touch()
        thumb.symlink_to(thumb_target)
        before = self.load(0)
        self.load(3)
        media_target.unlink()
        thumb_target.unlink()
        after = self.load(1)
        self.assertNotIn("ITEM0", after.items_by_id)
        self.assertIsNone(after.items_by_id["ITEM1"].thumb)
        media_target.touch()
        thumb_target.touch()
        self.assertEqual(self.load(1).items, before.items)
        self.load(3)

    def test_preview_is_browsable_but_never_an_original(self):
        folder = self.tmp.item_dir("ITEM0")
        original = folder / "asset0.png"
        thumb = folder / "asset0_thumbnail.png"
        thumb.write_bytes(b"preview")
        self.load(0)
        original.unlink()
        for name in (".DS_Store", "readme.txt", ".partial.png", "other_thumbnail.png"):
            (folder / name).touch()
        disk = EagleLibrary(self.root)
        disk.load()
        for lib in (disk, self.load(2), self.load(2)):
            item = lib.items_by_id["ITEM0"]
            self.assertEqual(item.path, original)
            self.assertEqual(lib.ensure_local_thumb(item), thumb)
            self.assertFalse(item.has_media)
            self.assertFalse(_item_to_dict(item)["has_media"])
            self.assertIsNone(lib.cached_local_media(item))
            self.assertIsNone(lib.ensure_local_media(item))
            with self.assertRaises(WriteError):
                lib.rename_item("ITEM0", "renamed")
        self.assertEqual(thumb.read_bytes(), b"preview")
        original.write_bytes(b"original")
        self.assertEqual(disk.refresh_changed_items().changed, ["ITEM0"])
        self.assertEqual(disk.ensure_local_media(disk.items_by_id["ITEM0"]), original)
        self.assertTrue(self.load(2).items_by_id["ITEM0"].has_media)
        self.load(3)

    def test_renamed_original_requires_unambiguous_match(self):
        folder = self.tmp.item_dir("ITEM0")
        renamed = folder / "other.PNG"
        (folder / "asset0_thumbnail.png").touch()
        (folder / "asset0.png").rename(renamed)
        self.tmp.external_edit("ITEM0", size=3)
        self.assertEqual(self.load(0).items_by_id["ITEM0"].path, renamed)
        renamed.write_bytes(b"changed")
        self.assertFalse(self.load(2).items_by_id["ITEM0"].has_media)
        renamed.write_bytes(b"png")
        self.assertTrue(self.load(2).items_by_id["ITEM0"].has_media)
        stray = folder / "second.png"
        stray.touch()
        self.assertFalse(self.load(2).items_by_id["ITEM0"].has_media)
        renamed.unlink()
        self.assertFalse(self.load(2).items_by_id["ITEM0"].has_media)

    def test_locked_or_corrupt_cache_falls_back_to_disk(self):
        self.load(0)
        db = sqlite3.connect(self.path)
        try:
            db.execute("BEGIN EXCLUSIVE")
            self.tmp.external_edit("ITEM0", star=4)
            # WAL allows reads even during a writer lock; commit warns cleanly without failing load.
            with self.assertLogs("eagle_catalog", level="WARNING"):
                lib = self.load(2)
                self.assertEqual(lib.items_by_id["ITEM0"].star, 4)
        finally:
            db.close()
        self.path.write_bytes(b"damaged database")
        with self.assertLogs("eagle_catalog", level="WARNING"):
            self.assertEqual(len(self.load(0).items), 3)

    def test_lazy_api_fast_paths_avoid_full_scan(self):
        self.load(0)
        api = EagleAPI(self.root, lazy=True)
        # folders / smart-folder list / get / tag edits must not scan images/.
        images_dir = (self.root / "images").resolve()
        real_scandir = os.scandir

        def guarded_scandir(target="."):
            if Path(target).resolve() == images_dir:
                raise AssertionError("unexpected full scan of images/")
            return real_scandir(target)

        with patch("os.scandir", side_effect=guarded_scandir):
            self.assertTrue(api.list_folders()["ok"])
            self.assertTrue(api.list_smart_folders()["ok"])
            got = api.get("ITEM1")
            self.assertTrue(got["ok"])
            self.assertEqual(got["item"]["id"], "ITEM1")
            tagged = api.add_tags("ITEM1", ["ready"])
            self.assertTrue(tagged["ok"])
        # Optimistic search sees the tag edit persisted to SQLite AND picks up a brand-new item.
        added = self.tmp.item_dir("NEWCLI")
        added.mkdir()
        (added / "fresh.png").write_bytes(b"png")
        (added / "metadata.json").write_text(
            json.dumps({"id": "NEWCLI", "name": "fresh", "ext": "png", "tags": ["ready"]})
        )
        api2 = EagleAPI(self.root, lazy=True)
        res = api2.search(tags=["ready"])
        self.assertTrue(res["ok"])
        self.assertEqual({it["id"] for it in res["items"]}, {"ITEM1", "NEWCLI"})
