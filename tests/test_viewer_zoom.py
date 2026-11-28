from __future__ import annotations

import os
import tomllib
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from viewer_zoom import (
    VIEWER_ZOOM_MAX,
    VIEWER_ZOOM_STEP,
    clamp_pan,
    fit_scale_for,
    image_rect,
    max_zoom_for,
    scroll_zoom_factor,
    zoom_around_point,
    zoom_label,
)


class ViewerZoomMathTest(unittest.TestCase):
    def test_portrait_in_wide_pane_stays_horizontally_centered_on_initial_zoom(self) -> None:
        # Regression: previously halign=START inside ScrolledWindow jumped ox from
        # centered (200) to the left edge (0) on the first wheel notch when dw < vw.
        nw, nh = 1200, 1600
        vw, vh = 1000.0, 800.0  # fit is 600x800, centered at ox=200, oy=0
        ox0, oy0, dw0, dh0, _, _ = image_rect(nw, nh, vw, vh, 1.0, 0.0, 0.0)
        self.assertAlmostEqual(ox0, 200.0)
        self.assertAlmostEqual(oy0, 0.0)
        self.assertAlmostEqual(dw0, 600.0)
        self.assertAlmostEqual(dh0, 800.0)

        z1, px1, py1 = zoom_around_point(
            nw, nh, vw, vh, 1.0, 0.0, 0.0, VIEWER_ZOOM_STEP, anchor_x=500.0, anchor_y=400.0
        )
        ox1, oy1, dw1, dh1, _, _ = image_rect(nw, nh, vw, vh, z1, px1, py1)
        self.assertLess(dw1, vw)
        self.assertAlmostEqual(px1, 0.0)
        self.assertAlmostEqual(ox1, (vw - dw1) / 2.0)
        self.assertAlmostEqual(oy1, (vh - dh1) / 2.0)

    def test_cursor_point_remains_stationary_while_zooming_in_and_out(self) -> None:
        nw, nh = 2000, 2000
        vw, vh = 800.0, 800.0
        mx, my = 620.0, 210.0  # off-center detail under cursor

        # Normalized image coordinate (u, v) in [0, 1] under (mx, my) at fit:
        ox0, oy0, dw0, dh0, _, _ = image_rect(nw, nh, vw, vh, 1.0, 0.0, 0.0)
        u0 = (mx - ox0) / dw0
        v0 = (my - oy0) / dh0

        z, px, py = 1.0, 0.0, 0.0
        for _ in range(6):
            z, px, py = zoom_around_point(
                nw, nh, vw, vh, z, px, py, VIEWER_ZOOM_STEP, anchor_x=mx, anchor_y=my
            )
            ox, oy, dw, dh, _, _ = image_rect(nw, nh, vw, vh, z, px, py)
            self.assertAlmostEqual(ox + u0 * dw, mx, places=6)
            self.assertAlmostEqual(oy + v0 * dh, my, places=6)

        # Zooming back out around the same cursor keeps the point pinned and
        # returns cleanly to centered fit at 1.0.
        for _ in range(6):
            z, px, py = zoom_around_point(
                nw, nh, vw, vh, z, px, py, 1.0 / VIEWER_ZOOM_STEP, anchor_x=mx, anchor_y=my
            )
            ox, oy, dw, dh, _, _ = image_rect(nw, nh, vw, vh, z, px, py)
            self.assertAlmostEqual(ox + u0 * dw, mx, places=6)
            self.assertAlmostEqual(oy + v0 * dh, my, places=6)

        self.assertEqual((z, px, py), (1.0, 0.0, 0.0))

    def test_high_res_fractional_wheel_ticks_match_single_discrete_notch(self) -> None:
        nw, nh = 1600, 2000
        vw, vh = 900.0, 900.0
        mx, my = 480.0, 260.0

        z_disc, px_disc, py_disc = zoom_around_point(
            nw, nh, vw, vh, 1.0, 0.0, 0.0, scroll_zoom_factor(-1.0), anchor_x=mx, anchor_y=my
        )

        z_frac, px_frac, py_frac = 1.0, 0.0, 0.0
        for _ in range(8):
            f = scroll_zoom_factor(-0.125)
            z_frac, px_frac, py_frac = zoom_around_point(
                nw, nh, vw, vh, z_frac, px_frac, py_frac, f, anchor_x=mx, anchor_y=my
            )

        self.assertAlmostEqual(z_frac, z_disc, places=6)
        self.assertAlmostEqual(px_frac, px_disc, places=6)
        self.assertAlmostEqual(py_frac, py_disc, places=6)

    def test_zoom_preserves_user_pan_instead_of_snapping_to_image_center(self) -> None:
        # Regression: _apply_viewer_zoom previously re-enabled _viewer_lock_center
        # and reset scroll adjustments to the image center on every zoom step.
        nw, nh = 2000, 2000
        vw, vh = 800.0, 800.0
        z = 2.0  # dw=1600, max_pan=400
        px, py = 250.0, -300.0  # user dragged away from center

        # Viewport-centered zoom (+ button / hotkey) keeps current viewport center fixed:
        ox0, oy0, dw0, dh0, _, _ = image_rect(nw, nh, vw, vh, z, px, py)
        center_u0 = (vw / 2.0 - ox0) / dw0
        center_v0 = (vh / 2.0 - oy0) / dh0

        z2, px2, py2 = zoom_around_point(nw, nh, vw, vh, z, px, py, VIEWER_ZOOM_STEP)
        ox2, oy2, dw2, dh2, _, _ = image_rect(nw, nh, vw, vh, z2, px2, py2)
        center_u2 = (vw / 2.0 - ox2) / dw2
        center_v2 = (vh / 2.0 - oy2) / dh2

        self.assertAlmostEqual(center_u2, center_u0, places=6)
        self.assertAlmostEqual(center_v2, center_v0, places=6)
        self.assertNotAlmostEqual(px2, 0.0)
        self.assertNotAlmostEqual(py2, 0.0)

    def test_pillarbox_cursor_has_no_discontinuity_and_clamps_edges(self) -> None:
        nw, nh = 1200, 1600
        vw, vh = 1000.0, 800.0
        # Identity factor (1.0) with cursor in left pillarbox must never shift pan:
        z, px, py = zoom_around_point(
            nw, nh, vw, vh, 1.5, 0.0, 40.0, 1.0, anchor_x=20.0, anchor_y=200.0
        )
        self.assertAlmostEqual(z, 1.5)
        self.assertAlmostEqual(px, 0.0)
        self.assertAlmostEqual(py, 40.0)

        # Extreme pan is clamped so image edges never pull inside the viewport:
        px_c, py_c = clamp_pan(9999.0, -9999.0, 1400.0, 1200.0, vw, vh)
        self.assertAlmostEqual(px_c, 200.0)
        self.assertAlmostEqual(py_c, -200.0)

    def test_max_zoom_and_labels_and_surface_scroll(self) -> None:
        nw, nh = 1000, 1000
        vw, vh = 500.0, 500.0  # fit_scale = 0.5 -> max_zoom = 8.0 / 0.5 = 16.0
        self.assertAlmostEqual(fit_scale_for(nw, nh, vw, vh), 0.5)
        self.assertAlmostEqual(max_zoom_for(nw, nh, vw, vh), VIEWER_ZOOM_MAX / 0.5)
        z, _, _ = zoom_around_point(nw, nh, vw, vh, 1.0, 0.0, 0.0, 1000.0)
        self.assertAlmostEqual(z, 16.0)
        self.assertEqual(zoom_label(1.0), "")
        self.assertEqual(zoom_label(2.0), "200%")
        self.assertGreater(scroll_zoom_factor(-20.0, surface_units=True), 1.0)
        self.assertLess(scroll_zoom_factor(20.0, surface_units=True), 1.0)

    def test_pyproject_lists_viewer_zoom_module(self) -> None:
        pyproject = Path(__file__).resolve().parent.parent / "pyproject.toml"
        data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
        modules = data["tool"]["setuptools"]["py-modules"]
        self.assertIn("viewer_zoom", modules)


class ViewerPaintableAndScrollBurstTest(unittest.TestCase):
    def test_paintable_renders_image_and_compare_nodes_without_error(self) -> None:
        from app import Gdk, GdkPixbuf, Gtk, _ViewerPaintable

        pb_a = GdkPixbuf.Pixbuf.new(GdkPixbuf.Colorspace.RGB, False, 8, 600, 800)
        pb_a.fill(0x224488FF)
        pb_b = GdkPixbuf.Pixbuf.new(GdkPixbuf.Colorspace.RGB, False, 8, 600, 800)
        pb_b.fill(0x884422FF)
        tex_a = Gdk.Texture.new_for_pixbuf(pb_a)
        tex_b = Gdk.Texture.new_for_pixbuf(pb_b)

        dummy = MagicMock()
        dummy._viewer_mode = "image"
        dummy._viewer_src_texture = tex_a
        dummy._viewer_zoom = 2.2
        dummy._viewer_pan_x = 45.0
        dummy._viewer_pan_y = -60.0
        dummy.viewer_picture.get_scale_factor.return_value = 1

        from app import EagleBrowseWindow

        dummy._viewer_scaling_filter = EagleBrowseWindow._viewer_scaling_filter.__get__(dummy)
        dummy._append_fitted_texture = EagleBrowseWindow._append_fitted_texture.__get__(dummy)
        dummy._fit_pixbuf_rect = EagleBrowseWindow._fit_pixbuf_rect
        on_snap = EagleBrowseWindow._on_viewer_snapshot.__get__(dummy)

        paintable = _ViewerPaintable(on_snap)
        snap = Gtk.Snapshot.new()
        paintable.snapshot(snap, 900.0, 700.0)
        node = snap.to_node()
        self.assertIsNotNone(node)

        dummy._viewer_mode = "compare"
        dummy._compare_a_texture = tex_a
        dummy._compare_b_texture = tex_b
        dummy._compare_split = 0.4
        snap_cmp = Gtk.Snapshot.new()
        paintable.snapshot(snap_cmp, 900.0, 700.0)
        self.assertIsNotNone(snap_cmp.to_node())

    @unittest.skipUnless(
        os.environ.get("EAGLE_GTK_INTEGRATION") == "1",
        "set EAGLE_GTK_INTEGRATION=1 with a GTK display",
    )
    def test_rapid_wheel_scroll_burst_never_drops_ticks_or_shifts_anchor(self) -> None:
        import sys
        from app import Adw, EagleBrowseWindow, GdkPixbuf, Gio, GLib
        from library import EagleLibrary

        tests_dir = str(Path(__file__).resolve().parent)
        if tests_dir not in sys.path:
            sys.path.insert(0, tests_dir)
        from test_external_refresh import TempLibrary

        tmp = TempLibrary(2)
        self.addCleanup(tmp.cleanup)
        pb = GdkPixbuf.Pixbuf.new(GdkPixbuf.Colorspace.RGB, False, 8, 800, 1200)
        pb.fill(0x336699FF)
        for idx in range(2):
            pb.savev(str(tmp.item_dir(f"ITEM{idx}") / f"asset{idx}.png"), "png", [], [])
        app = Adw.Application(
            application_id="local.eagle.ViewerZoomBurstTest",
            flags=Gio.ApplicationFlags.NON_UNIQUE,
        )
        app.register(None)
        with patch("app.mark_gui_running"), patch("app.mark_gui_stopped"), patch.object(
            EagleBrowseWindow, "_load_sidebar_state"
        ), patch.object(EagleBrowseWindow, "_save_sidebar_state"), patch.object(
            EagleBrowseWindow, "_start_duration_backfill"
        ):
            w = EagleBrowseWindow(app, EagleLibrary(tmp.root))
            try:
                w.present()
                ctx = GLib.MainContext.default()
                for _ in range(100):
                    while ctx.pending():
                        ctx.iteration(False)
                    if w._items:
                        break
                self.assertTrue(w._items)
                w.open_inline_viewer(w._items[0])
                for _ in range(20):
                    while ctx.pending():
                        ctx.iteration(False)

                vw, vh = w._viewer_viewport_px()
                mx, my = vw * 0.65, vh * 0.30
                w._viewer_pointer = (mx, my)

                # Fire 5 immediate wheel ticks back-to-back (0ms apart).
                # Previously VIEWER_ZOOM_COOLDOWN_S=0.12 dropped ticks 2..5!
                for _ in range(5):
                    handled = w._on_viewer_scroll(None, 0.0, -1.0)
                    self.assertTrue(handled)

                self.assertAlmostEqual(w._viewer_zoom, VIEWER_ZOOM_STEP ** 5, places=4)

                # Simulate dragging to pan and verify subsequent wheel zoom keeps pan
                # instead of snapping back to image center:
                gesture = MagicMock()
                w._on_viewer_drag_begin(gesture, mx, my)
                w._on_viewer_drag_update(gesture, -50.0, 40.0)
                w._on_viewer_drag_end(gesture, -50.0, 40.0)
                panned_x, panned_y = w._viewer_pan_x, w._viewer_pan_y

                nat = w._viewer_native_size()
                assert nat is not None
                ox_before, oy_before, dw_before, dh_before, _, _ = image_rect(
                    nat[0], nat[1], vw, vh, w._viewer_zoom, panned_x, panned_y
                )
                u_anchor = (mx - ox_before) / dw_before
                v_anchor = (my - oy_before) / dh_before

                w._viewer_pointer = (mx, my)
                w._on_viewer_scroll(None, 0.0, -1.0)
                ox_after, oy_after, dw_after, dh_after, _, _ = image_rect(
                    nat[0], nat[1], vw, vh, w._viewer_zoom, w._viewer_pan_x, w._viewer_pan_y
                )
                if dw_before >= vw and dw_after >= vw:
                    self.assertAlmostEqual(ox_after + u_anchor * dw_after, mx, places=3)
                if dh_before >= vh and dh_after >= vh:
                    self.assertAlmostEqual(oy_after + v_anchor * dh_after, my, places=3)
            finally:
                w._shutdown_background()
                w.destroy()


if __name__ == "__main__":
    unittest.main()
