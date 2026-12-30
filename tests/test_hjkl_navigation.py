"""Regression tests for h/j/k/l grid movement and GTK4 descendant focus tracking."""

from __future__ import annotations

import unittest
from types import SimpleNamespace
from unittest.mock import Mock

from app import EagleBrowseWindow, Gdk


class _WidgetNode:
    def __init__(self, parent: _WidgetNode | None = None) -> None:
        self._parent = parent

    def get_parent(self) -> _WidgetNode | None:
        return self._parent


class HjklNavigationTests(unittest.TestCase):
    def _make_window(self, *, focus, grid, sidebar=None, search=None, grid_has_focus=False, viewer_open=False):
        win = EagleBrowseWindow.__new__(EagleBrowseWindow)
        win._grid_has_focus = grid_has_focus
        win._cols = 4
        win._g_prefix_context = None
        win._picker_blocking = False
        win._open_dialog = None
        win.grid = grid
        win._grid_focus_ctrl = SimpleNamespace(contains_focus=lambda: False)
        win.folder_list = sidebar or _WidgetNode()
        win.search = search or _WidgetNode()
        win.get_focus = lambda: focus
        win._hotkeys_blocked = lambda: False
        win.is_viewer_open = lambda: viewer_open
        win._viewer_mode = "image"
        win._cancel_g_prefix = Mock()
        win._set_grid_focus = Mock(side_effect=lambda v: setattr(win, "_grid_has_focus", v))
        win.focus_grid = Mock()
        win.move_selection = Mock()
        win.viewer_navigate = Mock()
        return win

    def test_focus_is_grid_recognizes_descendant_tile_widget(self) -> None:
        grid = _WidgetNode()
        tile_child = _WidgetNode(parent=grid)
        win = self._make_window(focus=tile_child, grid=grid, grid_has_focus=False)

        self.assertTrue(win._focus_is_grid(tile_child))
        # notify::has-focus on GridView must keep _grid_has_focus True when a tile child has focus
        win._on_grid_has_focus_notify()
        win._set_grid_focus.assert_called_once_with(True)
        self.assertTrue(win._grid_has_focus)

    def test_hjkl_moves_selection_when_focus_is_on_tile_child_or_header(self) -> None:
        grid = _WidgetNode()
        header_btn = _WidgetNode()
        win = self._make_window(focus=header_btn, grid=grid, grid_has_focus=False)

        self.assertTrue(win._on_key(None, Gdk.KEY_l, 0, Gdk.ModifierType(0)))
        win.focus_grid.assert_called_once()
        win.move_selection.assert_called_once_with(1, extend=False, keep_selection=False)

        win.move_selection.reset_mock()
        self.assertTrue(win._on_key(None, Gdk.KEY_j, 0, Gdk.ModifierType(0)))
        win.move_selection.assert_called_once_with(4, extend=False, keep_selection=False)

        win.move_selection.reset_mock()
        self.assertTrue(win._on_key(None, Gdk.KEY_k, 0, Gdk.ModifierType(0)))
        win.move_selection.assert_called_once_with(-4, extend=False, keep_selection=False)

        win.move_selection.reset_mock()
        self.assertTrue(win._on_key(None, Gdk.KEY_h, 0, Gdk.ModifierType(0)))
        win.move_selection.assert_called_once_with(-1, extend=False, keep_selection=False)

    def test_hjkl_does_not_steal_from_search_or_sidebar(self) -> None:
        grid = _WidgetNode()
        sidebar = _WidgetNode()
        sidebar_row = _WidgetNode(parent=sidebar)
        win_sb = self._make_window(focus=sidebar_row, grid=grid, sidebar=sidebar, grid_has_focus=False)
        self.assertFalse(win_sb._on_key(None, Gdk.KEY_j, 0, Gdk.ModifierType(0)))
        win_sb.move_selection.assert_not_called()

        search = _WidgetNode()
        search_text = _WidgetNode(parent=search)
        win_s = self._make_window(focus=search_text, grid=grid, search=search, grid_has_focus=False)
        self.assertFalse(win_s._on_key(None, Gdk.KEY_l, 0, Gdk.ModifierType(0)))
        win_s.move_selection.assert_not_called()

    def test_arrows_stay_scoped_when_outside_grid(self) -> None:
        grid = _WidgetNode()
        dropdown = _WidgetNode()
        win = self._make_window(focus=dropdown, grid=grid, grid_has_focus=False)
        self.assertFalse(win._on_key(None, Gdk.KEY_Down, 0, Gdk.ModifierType(0)))
        win.move_selection.assert_not_called()

    def test_viewer_supports_hjkl_navigation(self) -> None:
        grid = _WidgetNode()
        win = self._make_window(focus=grid, grid=grid, grid_has_focus=True, viewer_open=True)
        self.assertTrue(win._on_key(None, Gdk.KEY_j, 0, Gdk.ModifierType(0)))
        self.assertTrue(win._on_key(None, Gdk.KEY_k, 0, Gdk.ModifierType(0)))
        self.assertEqual(
            [c.args for c in win.viewer_navigate.call_args_list],
            [(+1,), (-1,)],
        )

    def test_s3_refresh_items_schedules_async_external_refresh(self) -> None:
        import threading
        from filters import ViewFilters

        win = EagleBrowseWindow.__new__(EagleBrowseWindow)
        win._shutdown = threading.Event()
        win._query_gen = 0
        win.current_folder_id = None
        win.current_smart_folder_id = None
        win._special_view = None
        win._set_view_tag = None
        win._collapse_groups = False
        win.include_descendants = True
        win._filter_text = ""
        win._view_filters = ViewFilters()
        win._scope_label = lambda: "All items"
        win.status_left = Mock()
        win._cancel_scroll_restore = Mock()
        win._request_external_refresh = Mock()
        win._ui_idle = Mock()
        win._sort_items = lambda xs: xs
        win._smart_counts = {}
        win._special_counts = {}
        win.library = SimpleNamespace(
            is_s3=True,
            is_remote=True,
            query=Mock(return_value=[]),
            refresh_changed_items=Mock(),
            scan_new_items=Mock(),
        )

        ran_work = []

        class _InlineWorker:
            def submit(self, fn):
                ran_work.append(fn)
                fn(threading.Event())

        win._query_worker = _InlineWorker()
        win.refresh_items(reset_selection=True, scroll_to_top=True, revalidate=True)

        win._request_external_refresh.assert_called_once_with(0)
        win.library.refresh_changed_items.assert_not_called()
        win.library.scan_new_items.assert_not_called()
        win.library.query.assert_called_once()
