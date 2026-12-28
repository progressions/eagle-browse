"""Shutdown gate, single-instance window liveness, and GUI log tests (#525)."""

from __future__ import annotations

import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace

from shutdown_gate import (
    attach_gui_log_file,
    compositor_has_pid_window,
    gui_log,
    pick_live_window,
    reap_stale_windows,
    window_is_live,
    wrap_idle_callback,
)


class _FakeWindow:
    def __init__(self, *, visible: bool, mapped: bool) -> None:
        self._visible = visible
        self._mapped = mapped
        self.shutdown_called = False
        self.destroyed = False

    def get_visible(self) -> bool:
        return self._visible

    def get_mapped(self) -> bool:
        return self._mapped

    def _shutdown_background(self) -> None:
        self.shutdown_called = True

    def destroy(self) -> None:
        self.destroyed = True
        self._visible = False
        self._mapped = False


class _FakeApp:
    def __init__(self, windows: list[_FakeWindow], active: _FakeWindow | None = None) -> None:
        self._windows = list(windows)
        self.props = SimpleNamespace(active_window=active if active is not None else (windows[0] if windows else None))

    def get_windows(self) -> list[_FakeWindow]:
        return list(self._windows)


class ShutdownGateTest(unittest.TestCase):
    def test_wrap_skips_callback_after_shutdown(self) -> None:
        ev = threading.Event()
        ran: list[int] = []

        def cb() -> bool:
            ran.append(1)
            return False

        wrapped = wrap_idle_callback(ev, cb)
        self.assertFalse(wrapped())
        self.assertEqual(ran, [1])
        ev.set()
        self.assertFalse(wrapped())
        self.assertEqual(ran, [1])

    def test_wrap_passes_args_when_allowed(self) -> None:
        ev = threading.Event()
        seen: list[tuple] = []

        def cb(a: int, b: str) -> bool:
            seen.append((a, b))
            return False

        wrap_idle_callback(ev, cb)(3, "x")
        self.assertEqual(seen, [(3, "x")])

    def test_window_liveness_requires_visible_and_mapped(self) -> None:
        self.assertFalse(window_is_live(None))
        self.assertFalse(window_is_live(_FakeWindow(visible=True, mapped=False)))
        self.assertFalse(window_is_live(_FakeWindow(visible=False, mapped=True)))
        self.assertTrue(window_is_live(_FakeWindow(visible=True, mapped=True)))

    def test_pick_live_window_ignores_unmapped_active_window(self) -> None:
        stale = _FakeWindow(visible=True, mapped=False)
        live = _FakeWindow(visible=True, mapped=True)

        app_only_stale = _FakeApp([stale], active=stale)
        self.assertIsNone(pick_live_window(app_only_stale))

        app_mixed = _FakeApp([stale, live], active=stale)
        self.assertIs(pick_live_window(app_mixed), live)

    def test_reap_stale_windows_destroys_only_unmapped(self) -> None:
        stale = _FakeWindow(visible=True, mapped=False)
        live = _FakeWindow(visible=True, mapped=True)
        app = _FakeApp([stale, live], active=stale)
        logged: list[str] = []

        reaped = reap_stale_windows(app, logger=logged.append)
        self.assertEqual(reaped, 1)
        self.assertTrue(stale.shutdown_called)
        self.assertTrue(stale.destroyed)
        self.assertFalse(live.shutdown_called)
        self.assertFalse(live.destroyed)
        self.assertEqual(len(logged), 1)

    def test_attach_gui_log_file_writes_and_rotates(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            log_path = Path(tmp) / "gui.log"
            log_path.write_text("x" * 200, encoding="utf-8")
            attached = attach_gui_log_file(
                log_path,
                max_bytes=100,
                redirect_devnull_stderr=False,
            )
            self.assertEqual(attached, log_path)
            self.assertTrue((Path(tmp) / "gui.log.1").is_file())
            gui_log("hello watchdog", log_path=log_path)
            text = log_path.read_text(encoding="utf-8")
            self.assertIn("hello watchdog", text)

    def test_compositor_has_pid_window_parses_hyprctl_clients(self) -> None:
        # Outside Hyprland -> None (unknown)
        self.assertIsNone(compositor_has_pid_window(1234, env={}))

        hypr_env = {"HYPRLAND_INSTANCE_SIGNATURE": "sig123"}

        def fake_run_present(*_a, **_kw):
            return SimpleNamespace(
                returncode=0,
                stdout='[{"pid": 999, "mapped": true}, {"pid": 1234, "mapped": true}]',
            )

        def fake_run_missing(*_a, **_kw):
            return SimpleNamespace(
                returncode=0,
                stdout='[{"pid": 999, "mapped": true}]',
            )

        def fake_run_unmapped(*_a, **_kw):
            return SimpleNamespace(
                returncode=0,
                stdout='[{"pid": 1234, "mapped": false}]',
            )

        self.assertIs(
            compositor_has_pid_window(1234, env=hypr_env, runner=fake_run_present), True
        )
        self.assertIs(
            compositor_has_pid_window(1234, env=hypr_env, runner=fake_run_missing), False
        )
        self.assertIs(
            compositor_has_pid_window(1234, env=hypr_env, runner=fake_run_unmapped), False
        )

    def test_pick_live_window_rejects_gtk_mapped_window_when_compositor_says_missing(self) -> None:
        # GTK claims visible=True, mapped=True, but Hyprland confirms no window exists
        ghost = _FakeWindow(visible=True, mapped=True)
        app = _FakeApp([ghost], active=ghost)
        self.assertIs(pick_live_window(app, compositor_check=lambda: True), ghost)
        self.assertIsNone(pick_live_window(app, compositor_check=lambda: False))
        # force_all reaps ghost window even though GTK claims mapped=True
        reaped = reap_stale_windows(app, force_all=True)
        self.assertEqual(reaped, 1)
        self.assertTrue(ghost.destroyed)
