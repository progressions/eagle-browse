"""Thumbnail cache bounds."""

from __future__ import annotations

import unittest

from thumb_cache import (
    ThumbTextureCache,
    estimate_texture_bytes,
)


class ThumbCacheBoundsTest(unittest.TestCase):
    def test_stays_within_byte_budget_under_churn(self) -> None:
        budget = estimate_texture_bytes(64) * 5
        cache = ThumbTextureCache(byte_budget=budget)
        for i in range(40):
            cache.put(f"k{i}", f"tex-{i}", size=64)
            self.assertLessEqual(cache.bytes, budget)
        self.assertLessEqual(len(cache), 5)
        self.assertGreaterEqual(cache.evictions, 35)
