"""Storage inventory and bounded thumbnail lookup regressions."""

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from remote_library import RemoteMediaCache
from scripts.storage_report import inventory


class StorageTest(unittest.TestCase):
    def test_thumbnail_lookup_never_enumerates_cache(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache = RemoteMediaCache(Path(tmp))
            cache.thumbs_dir.mkdir()
            item = SimpleNamespace(id="A", modification_time=123)
            (cache.thumbs_dir / "A_123.part").touch()
            (cache.thumbs_dir / "A_1234.jpg").touch()
            with patch("os.scandir", side_effect=AssertionError("unbounded lookup")):
                self.assertIsNone(cache.find_cached_thumb(item))
                for suffix in (".png", ".jpg", ".webp", ".bin"):
                    f = cache.thumbs_dir / ("A_123" + suffix)
                    f.touch()
                    self.assertEqual(cache.find_cached_thumb(item), f)
                    f.unlink()

    def test_inventory_uses_import_time_skips_missing_and_preserves_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            now = 2_000_000_000_000
            cutoff = now - 14 * 86_400_000
            items = []
            for i, added in enumerate([cutoff, cutoff - 1, 1, 0, now + 1, 2]):
                path = Path(tmp) / f"{i}.png"
                if i != 5:
                    path.write_bytes(b"image")
                items.append(SimpleNamespace(
                    is_image=i != 2, is_video=i == 2, path=path, thumb=None, btime=added
                ))
            before = {p: p.stat().st_mtime_ns for p in Path(tmp).iterdir()}
            counts, sizes = inventory(items, now_ms=now, days=14)
            self.assertEqual(counts["older image"], 1)
            self.assertEqual(counts["older video"], 1)
            self.assertEqual(counts["older without thumbnail"], 2)
            self.assertEqual(counts["recent"], 1)
            self.assertEqual(counts["unknown age"], 2)
            self.assertEqual(counts["unavailable"], 1)
            self.assertEqual(sizes["older image"], items[1].path.stat().st_blocks * 512)
            self.assertEqual(before, {p: p.stat().st_mtime_ns for p in Path(tmp).iterdir()})
