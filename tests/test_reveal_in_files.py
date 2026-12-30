"""Unit tests for clean reveal folder (`e` key / reveal_selected_in_files)."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from app import EagleBrowseWindow, _prepare_reveal_dir


class PrepareRevealDirTests(unittest.TestCase):
    def test_populates_only_selected_asset_and_clears_previous(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cache_dir = root / "cache"
            cache_dir.mkdir()
            other_cached = cache_dir / "OTHER_noise.png"
            other_cached.write_bytes(b"noise")
            selected_cached = cache_dir / "ABC123_eunbi_look.png"
            selected_cached.write_bytes(b"target-image-bytes")

            reveal_dir = root / "reveal"
            reveal_dir.mkdir()
            stale = reveal_dir / "stale_previous.png"
            stale.write_bytes(b"old")

            item = SimpleNamespace(id="ABC123", display_name="eunbi_look.png")
            out_dir, created = _prepare_reveal_dir([(item, selected_cached)], reveal_dir)

            self.assertEqual(out_dir, reveal_dir)
            self.assertEqual(len(created), 1)
            self.assertEqual(created[0].name, "eunbi_look.png")
            self.assertEqual(created[0].read_bytes(), b"target-image-bytes")
            self.assertEqual(os.stat(created[0]).st_ino, os.stat(selected_cached).st_ino)
            self.assertEqual([p.name for p in reveal_dir.iterdir()], ["eunbi_look.png"])

    def test_deduplicates_marked_items_and_adds_missing_extension(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src1 = root / "id1_shot.png"
            src2 = root / "id2_shot.png"
            src1.write_bytes(b"one")
            src2.write_bytes(b"two")

            item1 = SimpleNamespace(id="ID1", display_name="shot")
            item2 = SimpleNamespace(id="ID2", display_name="shot.png")
            reveal_dir = root / "reveal"

            _dir, created = _prepare_reveal_dir(
                [(item1, src1), (item2, src2)], reveal_dir
            )

            self.assertEqual([p.name for p in created], ["shot.png", "shot_2.png"])
            self.assertEqual(created[0].read_bytes(), b"one")
            self.assertEqual(created[1].read_bytes(), b"two")

    def test_falls_back_to_symlink_when_hardlink_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / "video.mp4"
            src.write_bytes(b"video")
            item = SimpleNamespace(id="VID1", display_name="clip.mp4")
            reveal_dir = root / "reveal"

            with mock.patch("app.os.link", side_effect=OSError("EXDEV")):
                _dir, created = _prepare_reveal_dir([(item, src)], reveal_dir)

            self.assertEqual(len(created), 1)
            self.assertTrue(created[0].is_symlink())
            self.assertEqual(created[0].resolve(), src.resolve())


class RevealSelectedInFilesTests(unittest.TestCase):
    def test_opens_clean_reveal_dir_in_default_file_manager(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cached = root / "b2_media" / "ID99_pose.png"
            cached.parent.mkdir()
            cached.write_bytes(b"img")
            reveal_dir = root / "reveal"

            item = SimpleNamespace(id="ID99", display_name="pose.png")
            toasts: list[str] = []
            spawned: list[list[str]] = []

            fake_win = SimpleNamespace(
                _effective_hand_off_items=lambda: [item],
                _toast=lambda msg: toasts.append(msg),
                _with_local_media=lambda items, on_ready, label="": on_ready(
                    [(items[0], cached)]
                ),
            )

            with mock.patch.dict(os.environ, {"EAGLE_REVEAL_DIR": str(reveal_dir)}), \
                 mock.patch("app._default_file_manager_is_nautilus", return_value=False), \
                 mock.patch(
                     "app._spawn_detached",
                     side_effect=lambda cmd: spawned.append(cmd) or True,
                 ):
                EagleBrowseWindow.reveal_selected_in_files(fake_win)

            self.assertEqual(spawned, [["xdg-open", str(reveal_dir)]])
            self.assertEqual([p.name for p in reveal_dir.iterdir()], ["pose.png"])
            self.assertEqual(len(toasts), 1)
            self.assertIn("Opened in Files", toasts[0])

    def test_nautilus_default_selects_revealed_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cached = root / "b2_media" / "ID99_pose.png"
            cached.parent.mkdir()
            cached.write_bytes(b"img")
            reveal_dir = root / "reveal"

            item = SimpleNamespace(id="ID99", display_name="pose.png")
            spawned: list[list[str]] = []

            fake_win = SimpleNamespace(
                _effective_hand_off_items=lambda: [item],
                _toast=lambda _msg: None,
                _with_local_media=lambda items, on_ready, label="": on_ready(
                    [(items[0], cached)]
                ),
            )

            with mock.patch.dict(os.environ, {"EAGLE_REVEAL_DIR": str(reveal_dir)}), \
                 mock.patch("app._default_file_manager_is_nautilus", return_value=True), \
                 mock.patch(
                     "app._spawn_detached",
                     side_effect=lambda cmd: spawned.append(cmd) or True,
                 ):
                EagleBrowseWindow.reveal_selected_in_files(fake_win)

            self.assertEqual(
                spawned, [["nautilus", "--select", str(reveal_dir / "pose.png")]]
            )


if __name__ == "__main__":
    unittest.main()
