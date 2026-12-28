"""Tests for automatic per-character remake lineage tagging on inspo videos."""

from __future__ import annotations

import unittest
from types import SimpleNamespace

from sets import join_imported_by_name


class _FakeLib:
    def __init__(self, items: list[SimpleNamespace]) -> None:
        self.items = list(items)
        self.items_by_id = {it.id: it for it in self.items}

    def update_items_batch(self, ids: list[str], *, add_tags: list[str] | None = None, **_kw):
        for iid in ids:
            it = self.items_by_id[iid]
            for t in add_tags or []:
                if t not in it.tags:
                    it.tags.append(t)
            it.tag_set = frozenset(it.tags)
        return len(ids), []


def _item(iid: str, name: str, *, is_video: bool = True, is_image: bool = False, tags: list[str] | None = None):
    t = list(tags or [])
    return SimpleNamespace(
        id=iid,
        name=name,
        is_video=is_video,
        is_image=is_image,
        is_deleted=False,
        tags=t,
        tag_set=frozenset(t),
    )


class RemakeLineageTests(unittest.TestCase):
    def test_eunbi_scail2_video_marks_source_inspo_remade_eunbi(self) -> None:
        inspo = _item("MDY2BJUJSPC5V", "Tom - 2130044493990928384", is_video=True, tags=["inspo", "eunbi", "sofie"])
        keyframe = _item("M7W1GCLFORBPH", "eunbi-scail-xmas24-01-MDY2BJUJSPC5V", is_video=False, is_image=True, tags=["eunbi", "set:mdy2bjujspc5v"])
        remake = _item("MF9YRDV9Q38MT", "eunbi-scail2-xmas24-01-MDY2BJUJSPC5V-M7W1GCLFORBPH", is_video=True, tags=["eunbi"])
        inspo.tags.append("set:mdy2bjujspc5v")
        inspo.tag_set = frozenset(inspo.tags)
        lib = _FakeLib([inspo, keyframe, remake])

        join_imported_by_name(lib, remake)
        self.assertIn("remade", inspo.tags)
        self.assertIn("remade-eunbi", inspo.tags)
        self.assertNotIn("remade-sofie", inspo.tags)
        self.assertIn("remade-by:mf9yrdv9q38mt", inspo.tags)

    def test_keyframe_still_does_not_mark_inspo_remade(self) -> None:
        inspo = _item("MDY2BJUJSPC5V", "Tom - 2130044493990928384", is_video=True, tags=["inspo", "eunbi"])
        keyframe = _item("M7W1GCLFORBPH", "eunbi-scail-xmas24-01-MDY2BJUJSPC5V", is_video=False, is_image=True, tags=["eunbi"])
        lib = _FakeLib([inspo, keyframe])

        join_imported_by_name(lib, keyframe)
        self.assertNotIn("remade", inspo.tags)
        self.assertNotIn("remade-eunbi", inspo.tags)

    def test_sofie_remake_marks_only_remade_sofie(self) -> None:
        inspo = _item("M111111111111", "dance - 123", is_video=True, tags=["inspo", "eunbi", "sofie"])
        remake = _item("M222222222222", "sofie-scail2-M111111111111", is_video=True, tags=["sofie"])
        lib = _FakeLib([inspo, remake])

        join_imported_by_name(lib, remake)
        self.assertIn("remade", inspo.tags)
        self.assertIn("remade-sofie", inspo.tags)
        self.assertNotIn("remade-eunbi", inspo.tags)
        self.assertIn("remade-by:m222222222222", inspo.tags)

    def test_upscale_video_does_not_add_remade(self) -> None:
        inspo = _item("M111111111111", "dance - 123", is_video=True, tags=["inspo", "eunbi"])
        upscale = _item("M333333333333", "seedvr2-eunbi-M111111111111", is_video=True, tags=["eunbi"])
        lib = _FakeLib([inspo, upscale])

        join_imported_by_name(lib, upscale)
        self.assertNotIn("remade", inspo.tags)
