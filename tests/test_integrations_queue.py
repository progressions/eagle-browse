"""Unit tests for integrations enqueue helpers (no network)."""

from __future__ import annotations

import os
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from integrations_queue import (
    BUST_PATH,
    DEFAULT_BUST_ENGINE,
    DEFAULT_EDIT_ENGINE,
    DEFAULT_FLAT_LAY_PROMPT,
    DEFAULT_WARDROBE_ENGINE,
    EDIT_PATH,
    EDIT_REF_LIMIT,
    FLAT_LAY_H,
    FLAT_LAY_W,
    STATUS_FILE_MISSING,
    STATUS_OK,
    STATUS_UNSUPPORTED,
    IntegrationResult,
    character_for,
    extra_still_ref_ids,
    flat_lay_prompt_for,
    normalize_bust_engine,
    normalize_edit_engine,
    normalize_wardrobe_engine,
    post_bust_enhance,
    post_edit,
    post_flat_lay,
    promptforge_base_url,
    promptforge_build_url,
    resolve_promptforge_history_id,
    sanitize_ref_image_eagle_ids,
    summarize_integration_results,
)


class IntegrationsQueueTest(unittest.TestCase):
    def test_normalize_bust_engines(self) -> None:
        self.assertEqual(normalize_bust_engine("klein"), "klein")
        self.assertEqual(normalize_bust_engine("Flux"), "klein")
        self.assertEqual(normalize_bust_engine("krea"), "krea2")
        self.assertEqual(normalize_bust_engine("qwen"), "qwen")
        self.assertEqual(normalize_bust_engine("ideogram"), "ideogram")
        self.assertEqual(normalize_bust_engine("Ideogram-4.6"), "ideogram")
        self.assertEqual(normalize_bust_engine("ideogram46"), "ideogram")
        self.assertIsNone(normalize_bust_engine("nope"))
        self.assertEqual(DEFAULT_BUST_ENGINE, "qwen")

    def test_normalize_wardrobe_engines(self) -> None:
        self.assertEqual(normalize_wardrobe_engine("qwen"), "qwen")
        self.assertEqual(normalize_wardrobe_engine("krea2"), "krea2")
        self.assertEqual(normalize_wardrobe_engine("flux-klein"), "klein")
        self.assertEqual(DEFAULT_WARDROBE_ENGINE, "qwen")

    def test_normalize_edit_engines(self) -> None:
        self.assertEqual(normalize_edit_engine("qwen"), "qwen")
        self.assertEqual(normalize_edit_engine("Flux"), "flux")
        self.assertEqual(normalize_edit_engine("klein"), "flux")
        self.assertEqual(normalize_edit_engine("krea"), "krea")
        self.assertEqual(normalize_edit_engine("krea2"), "krea")
        self.assertEqual(normalize_edit_engine("Ideogram"), "ideogram")
        self.assertIsNone(normalize_edit_engine("nope"))
        self.assertEqual(DEFAULT_EDIT_ENGINE, "qwen")

    def test_character_from_tags(self) -> None:
        sofie = SimpleNamespace(tag_set={"sofie", "ready-to-post"}, tags=[])
        eunbi = SimpleNamespace(tag_set={"eunbi"}, tags=[])
        self.assertEqual(character_for(sofie), "Sofie")
        self.assertEqual(character_for(eunbi), "Eunbi")

    def test_summarize_multi_engine_results(self) -> None:
        self.assertEqual(summarize_integration_results([]), "No engines selected")
        one = IntegrationResult(STATUS_OK, "Queued edit (Qwen) on Eric")
        self.assertEqual(summarize_integration_results([one]), one.toast)
        three_ok = [
            IntegrationResult(STATUS_OK, "Queued edit (Qwen) on Eric"),
            IntegrationResult(STATUS_OK, "Queued edit (Flux) on Eric"),
            IntegrationResult(STATUS_OK, "Queued edit (Krea) on Eric"),
        ]
        self.assertEqual(summarize_integration_results(three_ok), "Queued 3")
        mixed = [
            IntegrationResult(STATUS_OK, "Queued edit (Qwen) on Eric"),
            IntegrationResult(STATUS_UNSUPPORTED, "Unknown edit engine"),
        ]
        self.assertIn("Queued 1, 1 failed", summarize_integration_results(mixed))


class PostBustEnhanceTest(unittest.TestCase):
    def test_posts_ideogram_engine_and_label(self) -> None:
        captured: dict = {}

        def fake_post_json(path: str, payload: dict):
            captured["path"] = path
            captured["payload"] = payload
            return IntegrationResult(STATUS_OK, "Queued on Eric")

        with mock.patch("integrations_queue._file_missing", return_value=False):
            with mock.patch("integrations_queue._post_json", side_effect=fake_post_json):
                item = SimpleNamespace(
                    id="eagle-bust-1",
                    is_image=True,
                    path=Path("/x.png"),
                    tag_set={"eunbi"},
                    tags=[],
                )
                result = post_bust_enhance(item, engine="ideogram")

        self.assertEqual(result.status, STATUS_OK)
        self.assertEqual(result.toast, "Queued bust (Ideogram 4.6) on Eric")
        self.assertEqual(captured["path"], BUST_PATH)
        self.assertEqual(
            captured["payload"],
            {
                "eagle_id": "eagle-bust-1",
                "engine": "ideogram",
                "character": "Eunbi",
                "count": 2,
            },
        )


class PostEditTest(unittest.TestCase):
    def _still(self, tmp: Path, *, is_image: bool = True) -> SimpleNamespace:
        path = tmp / "still.png"
        path.write_bytes(b"x")
        return SimpleNamespace(id="eagle-1", is_image=is_image, path=path)

    def test_rejects_non_still(self) -> None:
        item = SimpleNamespace(id="v1", is_image=False, path=Path("/nope"))
        result = post_edit(item, prompt="make warmer", engine="qwen")
        self.assertEqual(result.status, STATUS_UNSUPPORTED)
        self.assertIn("stills", result.toast)

    def test_rejects_empty_prompt(self) -> None:
        with mock.patch("integrations_queue._file_missing", return_value=False):
            item = SimpleNamespace(id="eagle-1", is_image=True, path=Path("/x.png"))
            result = post_edit(item, prompt="  ", engine="qwen")
        self.assertEqual(result.status, STATUS_UNSUPPORTED)
        self.assertIn("prompt", result.toast.lower())

    def test_rejects_unknown_engine(self) -> None:
        with mock.patch("integrations_queue._file_missing", return_value=False):
            item = SimpleNamespace(id="eagle-1", is_image=True, path=Path("/x.png"))
            result = post_edit(item, prompt="blur bg", engine="sdxl")
        self.assertEqual(result.status, STATUS_UNSUPPORTED)

    def test_posts_ui_engine_labels(self) -> None:
        captured: dict = {}

        def fake_post_json(path: str, payload: dict):
            captured["path"] = path
            captured["payload"] = payload
            from integrations_queue import IntegrationResult

            return IntegrationResult(STATUS_OK, "Queued on Eric")

        with mock.patch("integrations_queue._file_missing", return_value=False):
            with mock.patch("integrations_queue._post_json", side_effect=fake_post_json):
                item = SimpleNamespace(id="eagle-99", is_image=True, path=Path("/x.png"))
                result = post_edit(item, prompt="remove watermark", engine="flux")

        self.assertEqual(result.status, STATUS_OK)
        self.assertIn("Flux", result.toast)
        self.assertEqual(captured["path"], EDIT_PATH)
        self.assertEqual(
            captured["payload"],
            {
                "eagle_id": "eagle-99",
                "prompt": "remove watermark",
                "engine": "flux",
            },
        )

    def test_file_missing(self) -> None:
        item = SimpleNamespace(id="eagle-1", is_image=True, path=Path("/missing-nope.png"))
        result = post_edit(item, prompt="edit me", engine="qwen")
        self.assertEqual(result.status, STATUS_FILE_MISSING)

    def test_one_still_omits_ref_key(self) -> None:
        captured: dict = {}

        def fake_post_json(path: str, payload: dict):
            captured["payload"] = payload
            return IntegrationResult(STATUS_OK, "Queued on Eric")

        with mock.patch("integrations_queue._file_missing", return_value=False):
            with mock.patch("integrations_queue._post_json", side_effect=fake_post_json):
                item = SimpleNamespace(id="eagle-1", is_image=True, path=Path("/x.png"))
                result = post_edit(item, prompt="warmer", engine="qwen")

        self.assertEqual(result.status, STATUS_OK)
        self.assertEqual(result.toast, "Queued edit (Qwen) on Eric")
        self.assertNotIn("ref_image_eagle_ids", captured["payload"])
        self.assertEqual(captured["payload"]["engine"], "qwen")

    def test_extra_stills_posted_as_refs(self) -> None:
        captured: dict = {}

        def fake_post_json(path: str, payload: dict):
            captured["payload"] = payload
            return IntegrationResult(STATUS_OK, "Queued on Eric")

        with mock.patch("integrations_queue._file_missing", return_value=False):
            with mock.patch("integrations_queue._post_json", side_effect=fake_post_json):
                item = SimpleNamespace(id="eagle-1", is_image=True, path=Path("/x.png"))
                result = post_edit(
                    item,
                    prompt="match pose of <image2>",
                    engine="qwen",
                    ref_image_eagle_ids=["eagle-2", "eagle-3", "eagle-1", ""],
                )

        self.assertEqual(result.status, STATUS_OK)
        self.assertIn("2 refs", result.toast)
        self.assertEqual(
            captured["payload"]["ref_image_eagle_ids"], ["eagle-2", "eagle-3"]
        )
        self.assertEqual(captured["payload"]["eagle_id"], "eagle-1")
        self.assertEqual(captured["payload"]["engine"], "qwen")

    def test_qwen_ref_ids_capped(self) -> None:
        captured: dict = {}

        def fake_post_json(path: str, payload: dict):
            captured["payload"] = payload
            return IntegrationResult(STATUS_OK, "Queued on Eric")

        extras = [f"r{i}" for i in range(20)]
        with mock.patch("integrations_queue._file_missing", return_value=False):
            with mock.patch("integrations_queue._post_json", side_effect=fake_post_json):
                item = SimpleNamespace(id="eagle-1", is_image=True, path=Path("/x.png"))
                post_edit(
                    item,
                    prompt="use refs",
                    engine="qwen",
                    ref_image_eagle_ids=extras,
                )

        refs = captured["payload"]["ref_image_eagle_ids"]
        self.assertEqual(len(refs), EDIT_REF_LIMIT)
        self.assertEqual(refs, extras[:EDIT_REF_LIMIT])
        self.assertEqual(captured["payload"]["engine"], "qwen")

    def test_single_image_engines_post_only_the_focused_still(self) -> None:
        item = SimpleNamespace(id="eagle-1", is_image=True, path=Path("/x.png"))
        for engine, label in (("flux", "Flux"), ("krea", "Krea"), ("ideogram", "Ideogram 4.6")):
            with self.subTest(engine=engine), mock.patch(
                "integrations_queue._file_missing", return_value=False
            ), mock.patch(
                "integrations_queue._post_json", return_value=IntegrationResult(STATUS_OK, "Queued")
            ) as post:
                result = post_edit(item, prompt="edit", engine=engine, ref_image_eagle_ids=["ref-1"])
                post.assert_called_once_with(
                    EDIT_PATH, {"eagle_id": "eagle-1", "prompt": "edit", "engine": engine}
                )
                self.assertEqual(result.toast, f"Queued edit ({label}) on Eric")


class ExtraStillRefIdsTest(unittest.TestCase):
    def test_skips_primary_videos_and_missing(self) -> None:
        tmp = Path("/tmp")
        primary = SimpleNamespace(id="A", is_image=True, path=tmp / "a.png")
        still_b = SimpleNamespace(id="B", is_image=True, path=tmp / "b.png")
        video = SimpleNamespace(id="V", is_image=False, path=tmp / "v.mp4")
        missing = SimpleNamespace(id="M", is_image=True, path=Path("/no-such.png"))
        dup = SimpleNamespace(id="B", is_image=True, path=tmp / "b2.png")

        def missing_check(it):
            return getattr(it, "id", "") == "M"

        with mock.patch("integrations_queue._file_missing", side_effect=missing_check):
            refs = extra_still_ref_ids(
                primary, [primary, still_b, video, missing, dup]
            )
        self.assertEqual(refs, ["B"])

    def test_sanitize_drops_blank_and_primary(self) -> None:
        self.assertEqual(
            sanitize_ref_image_eagle_ids("A", ["A", " B ", "", "C", "B"]),
            ["B", "C"],
        )
        self.assertEqual(sanitize_ref_image_eagle_ids("A", None), [])


class PostFlatLayTest(unittest.TestCase):
    def test_posts_ideogram_46_job_1008x1792_by_default(self) -> None:
        captured: dict = {}

        def fake_post_json(path: str, payload: dict):
            captured["path"] = path
            captured["payload"] = payload
            from integrations_queue import IntegrationResult

            return IntegrationResult(STATUS_OK, "Queued on Eric")

        with mock.patch("integrations_queue._file_missing", return_value=False):
            with mock.patch("integrations_queue._post_json", side_effect=fake_post_json):
                item = SimpleNamespace(
                    id="eagle-flat",
                    is_image=True,
                    path=Path("/x.png"),
                    tag_set={"sofie"},
                    tags=[],
                )
                result = post_flat_lay(item, prompt=None, engine="flux")

        self.assertEqual(result.status, STATUS_OK)
        self.assertIn("ideogram 4.6", result.toast.lower())
        self.assertEqual(captured["path"], EDIT_PATH)
        self.assertEqual(captured["payload"]["eagle_id"], "eagle-flat")
        self.assertEqual(captured["payload"]["engine"], "ideogram")
        self.assertEqual(captured["payload"]["job"], "flat-lay")
        self.assertEqual(captured["payload"]["character"], "Sofie")
        self.assertEqual(captured["payload"]["width"], FLAT_LAY_W)
        self.assertEqual(captured["payload"]["height"], FLAT_LAY_H)
        self.assertEqual(captured["payload"]["prompt"], "auto")

    def test_custom_prompt_kept_with_ideogram_default(self) -> None:
        captured: dict = {}

        def fake_post_json(path: str, payload: dict):
            captured["payload"] = payload
            from integrations_queue import IntegrationResult

            return IntegrationResult(STATUS_OK, "Queued on Eric")

        with mock.patch("integrations_queue._file_missing", return_value=False):
            with mock.patch("integrations_queue._post_json", side_effect=fake_post_json):
                item = SimpleNamespace(
                    id="eagle-flat", is_image=True, path=Path("/x.png"), tag_set=set(), tags=[]
                )
                post_flat_lay(item, prompt="  only the jacket  ", engine="krea")

        self.assertEqual(captured["payload"]["prompt"], "only the jacket")
        self.assertEqual(captured["payload"]["engine"], "ideogram")
        self.assertEqual(captured["payload"]["job"], "flat-lay")

    def test_explicit_qwen_fallback_uses_864x1536_and_qwen_prompt(self) -> None:
        captured: dict = {}

        def fake_post_json(path: str, payload: dict):
            captured["payload"] = payload
            from integrations_queue import IntegrationResult

            return IntegrationResult(STATUS_OK, "Queued on Eric")

        with mock.patch("integrations_queue._file_missing", return_value=False):
            with mock.patch("integrations_queue._post_json", side_effect=fake_post_json):
                item = SimpleNamespace(
                    id="eagle-flat",
                    is_image=True,
                    path=Path("/x.png"),
                    tag_set={"sofie"},
                    tags=[],
                )
                result = post_flat_lay(item, prompt=None, engine="qwen")

        self.assertEqual(result.status, STATUS_OK)
        self.assertIn("qwen 2.1", result.toast.lower())
        self.assertEqual(captured["payload"]["engine"], "qwen")
        self.assertEqual(captured["payload"]["width"], 864)
        self.assertEqual(captured["payload"]["height"], 1536)
        self.assertIn("Extract the clothing", captured["payload"]["prompt"])
        self.assertIn("Do not add a black velvet choker", captured["payload"]["prompt"])

    def test_eunbi_extras_on_default_prompt(self) -> None:
        item = SimpleNamespace(tag_set={"eunbi"}, tags=[])
        text = flat_lay_prompt_for(item, None)
        self.assertIn("black velvet choker", text)


class ResolvePromptforgeHistoryIdTest(unittest.TestCase):
    def test_prefers_pf_colon_tag(self) -> None:
        item = SimpleNamespace(
            tags=["eunbi", "pf:1125"],
            tag_set=frozenset({"eunbi", "pf:1125"}),
            annotation="promptforge:999",
            name="image-888-zt",
            display_name="image-888-zt.png",
            path=Path("/lib/images/image-888-zt.png"),
        )
        self.assertEqual(resolve_promptforge_history_id(item), 1125)

    def test_pf_dash_tag(self) -> None:
        item = SimpleNamespace(
            tags=["pf-42"],
            tag_set=frozenset({"pf-42"}),
            annotation="",
            name="other",
            display_name="other.png",
            path=Path("/lib/other.png"),
        )
        self.assertEqual(resolve_promptforge_history_id(item), 42)

    def test_annotation_when_no_tag(self) -> None:
        item = SimpleNamespace(
            tags=["eunbi"],
            tag_set=frozenset({"eunbi"}),
            annotation="Built from promptforge:77 for set A",
            name="still",
            display_name="still.png",
            path=Path("/lib/still.png"),
        )
        self.assertEqual(resolve_promptforge_history_id(item), 77)

    def test_filename_image_prefix(self) -> None:
        item = SimpleNamespace(
            tags=[],
            tag_set=frozenset(),
            annotation="",
            name="image-1125-zt-eunbi5-075",
            display_name="image-1125-zt-eunbi5-075.png",
            path=Path("/lib/images/image-1125-zt-eunbi5-075.png"),
        )
        self.assertEqual(resolve_promptforge_history_id(item), 1125)

    def test_path_with_underscore_prefix(self) -> None:
        item = SimpleNamespace(
            tags=[],
            tag_set=frozenset(),
            annotation="",
            name="bust-klein-M50",
            display_name="bust-klein-M50.png",
            path=Path("/tmp/run_image-903-extra.png"),
        )
        self.assertEqual(resolve_promptforge_history_id(item), 903)

    def test_no_link_returns_none(self) -> None:
        item = SimpleNamespace(
            tags=["eunbi", "ready-to-post"],
            tag_set=frozenset({"eunbi", "ready-to-post"}),
            annotation="nice still",
            name="bust-klein-M50RKQ7XLHCIZ",
            display_name="bust-klein-M50RKQ7XLHCIZ.png",
            path=Path("/lib/bust-klein-M50RKQ7XLHCIZ.png"),
        )
        self.assertIsNone(resolve_promptforge_history_id(item))

    def test_build_url_honors_promptforge_url(self) -> None:
        with mock.patch.dict(os.environ, {"PROMPTFORGE_URL": "http://127.0.0.1:4001"}):
            self.assertEqual(promptforge_base_url(), "http://127.0.0.1:4001")
            self.assertEqual(
                promptforge_build_url(1125),
                "http://127.0.0.1:4001/build?id=1125",
            )


if __name__ == "__main__":
    unittest.main()
