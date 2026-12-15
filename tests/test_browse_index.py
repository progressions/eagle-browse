"""Compare indexed browse results with Eagle's single-item rule evaluator."""

import itertools
import json
import os
import time
import unittest
from dataclasses import replace
from unittest.mock import patch

from library import EagleLibrary, QueryCancelled, SmartFolder, eval_smart_conditions
from test_external_refresh import TempLibrary


def rule(prop, method, value):
    return {"property": prop, "method": method, "value": value}


class BrowseIndexTest(unittest.TestCase):
    def setUp(self):
        tmp = TempLibrary(1)
        self.addCleanup(tmp.cleanup)
        self.lib = EagleLibrary(tmp.root)
        self.lib.load()
        base = self.lib.items[0]
        now = int(time.time() * 1000)
        items = []
        for i in range(79):
            ext = ("png", "mp4", "wav")[i % 3]
            tags = [f"unique-{i}"]
            if i % 2:
                tags.append("keep")
            if i % 5:
                tags.append("extra")
            item = replace(
                base, id=f"id-{i}", name=f"Demo {i}", ext=ext, tags=tags,
                folders=["A", "B"] if i % 4 else ["B"], is_deleted=i % 11 == 0,
                annotation="Sample" if i % 7 else "", star=i % 6 or None,
                btime=now if i % 3 else 1, created_time=now if i % 4 else 1,
            )
            self.lib._refresh_item_derived(item)
            items.append(item)
        self.lib.items = items
        self.lib.items_by_id = {it.id: it for it in items}

    def test_index_matches_scalar_for_compound_and_negated_groups(self):
        rules = [
            rule("tags", "intersection", [" KEEP ", "unique-74"]),
            rule("tags", "identity", ["keep", "missing"]),
            rule("tags", "subset", ["keep", "extra"]),
            rule("tags", "subset", []),
            rule("tags", "equal", ["unique-20"]),
            rule("folders", "contain", ["A", "B"]),
            rule("folders", "union", ["a"]),
            rule("folders", "identity", []),
            rule("name", "uncontain", "3"),
            rule("annotation", "contain", "sam"),
            rule("type", "equal", "image"),
            rule("type", "identity", "mp4"),
            rule("rating", "gte", "3"),
            rule("rating", "equal", 0),
            rule("createTime", "within", [2]),
            rule("btime", "within", 1),
            rule("btime", "within", 0),
            rule("unknown", "equal", 1),
        ]
        parent = [{"rules": [rule("type", "unequal", "audio")]}]
        for r, mode, boolean in itertools.product(rules + [None], ("AND", "OR"), ("TRUE", "FALSE")):
            with self.subTest(rule=r, mode=mode, boolean=boolean):
                group = {"match": mode, "boolean": boolean,
                         "rules": [r, rule("tags", "union", ["keep"])] if r else []}
                conditions = parent + [group]
                self.lib.smart_folders_by_id["s"] = SmartFolder(
                    "s", "Demo", [group], inherited_conditions=conditions
                )
                self.lib.invalidate_smart_folder_cache("s")
                for deleted in (True, False):
                    expected = [it for it in self.lib.items if (deleted or not it.is_deleted)
                                and eval_smart_conditions(it, conditions)]
                    result = self.lib.query(smart_folder_id="s", include_deleted=deleted)
                    self.assertEqual(result, expected)
                    if not deleted:
                        self.assertEqual(self.lib.count_smart_folder("s"), len(expected))

    def test_search_filters_order_limits_and_replacement(self):
        self.lib.smart_folders_by_id["s"] = SmartFolder("s", "All", [])
        args = dict(search="DEMO sam", images_only=True, folder_id="A",
                    include_descendants=False, smart_folder_id="s", limit=3)
        self.assertEqual([it.id for it in self.lib.query(**args)], ["id-3", "id-6", "id-9"])
        self.assertEqual(len(self.lib.query(search="unique-73")), 1)
        self.lib.upsert_item(replace(self.lib.items[73], is_deleted=True))
        self.assertEqual(self.lib.query(search="unique-73"), [])
        self.assertEqual(len(self.lib.query(search="unique-73", include_deleted=True)), 1)
        self.assertEqual(self.lib.count_smart_folder("s"), 70)

    def test_cancelled_build_and_concurrent_invalidation_cannot_publish(self):
        for args in (dict(smart_folder_id="sf-ready"), dict(search="demo")):
            checks = itertools.count()
            with self.assertRaises(QueryCancelled):
                self.lib.query(**args, cancelled=lambda: next(checks) == 2)
            self.assertIsNone(self.lib._browse_index)
            self.assertIsNone(self.lib._search_rows)
            checks = itertools.count()

            def invalidate():
                if next(checks) == 1:
                    self.lib._invalidate_caches()
                return False

            self.lib.query(**args, cancelled=invalidate)
            self.assertIsNone(self.lib._browse_index)
            self.assertIsNone(self.lib._search_rows)
            self.assertEqual(self.lib._query_cache, {})


class ImportScanTest(unittest.TestCase):
    def test_directory_fast_path_retries_partial_sync_and_detects_new_folders(self):
        tmp = TempLibrary(1)
        self.addCleanup(tmp.cleanup)
        lib = EagleLibrary(tmp.root)
        partial = tmp.item_dir("PARTIAL")
        partial.mkdir()
        lib.load()
        with patch("library.os.scandir", side_effect=AssertionError("unexpected scan")):
            self.assertEqual(lib.scan_new_items(), [])
        (partial / "metadata.json").write_text(json.dumps(
            {"id": "PARTIAL", "name": "demo", "ext": "png"}
        ))
        self.assertEqual(lib.scan_new_items(), [])
        (partial / "demo.png").touch()
        self.assertEqual([it.id for it in lib.scan_new_items()], ["PARTIAL"])
        self.assertEqual(lib.scan_new_items(), [])
        new = tmp.item_dir("NEW")
        new.mkdir()
        (new / "new.jpg").touch()
        (new / "metadata.json").write_text(json.dumps(
            {"id": "NEW", "name": "new", "ext": "jpg"}
        ))
        self.assertEqual([it.id for it in lib.scan_new_items()], ["NEW"])
        self.assertEqual(len(lib.items), 3)
        with patch("library.time.monotonic", return_value=lib._last_dir_scan + 31), \
                patch("library.os.scandir", wraps=os.scandir) as scan:
            self.assertEqual(lib.scan_new_items(), [])
            scan.assert_called_once_with(tmp.root / "images")
