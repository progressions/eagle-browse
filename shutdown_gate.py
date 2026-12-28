"""Window-owned shutdown gate, single-instance liveness, and GUI diagnostics (#525)."""

from __future__ import annotations

import datetime as _dt
import os
import sys
import threading
import traceback
from collections.abc import Callable
from pathlib import Path
from typing import Any

DEFAULT_GUI_LOG_PATH = Path.home() / ".local" / "state" / "eagle-browse" / "gui.log"
_active_gui_log_path: Path | None = None
_log_lock = threading.Lock()


def wrap_idle_callback(
    shutdown: threading.Event,
    callback: Callable[..., Any],
) -> Callable[..., bool]:
    """Return an idle callback that no-ops once *shutdown* is set.

    GLib idle handlers should return False to not reschedule. Any truthy
    return from *callback* is preserved when shutdown has not begun.
    """

    def wrapped(*args: Any) -> bool:
        if shutdown.is_set():
            return False
        result = callback(*args)
        return bool(result) if result is not None else False

    return wrapped


def window_is_live(win: Any) -> bool:
    """True when *win* is both visible and mapped on the compositor."""
    if win is None:
        return False
    try:
        if not bool(win.get_visible()):
            return False
    except Exception:  # noqa: BLE001
        return False
    get_mapped = getattr(win, "get_mapped", None)
    if callable(get_mapped):
        try:
            if not bool(get_mapped()):
                return False
        except Exception:  # noqa: BLE001
            return False
    return True


def pick_live_window(app: Any) -> Any | None:
    """Return a live (visible + mapped) window owned by *app*, or None."""
    active = None
    props = getattr(app, "props", None)
    if props is not None:
        try:
            active = props.active_window
        except Exception:  # noqa: BLE001
            active = None
    if window_is_live(active):
        return active

    get_windows = getattr(app, "get_windows", None)
    if callable(get_windows):
        try:
            for win in list(get_windows() or ()):
                if window_is_live(win):
                    return win
        except Exception:  # noqa: BLE001
            pass
    return None


def reap_stale_windows(
    app: Any,
    *,
    logger: Callable[[str], None] | None = None,
) -> int:
    """Shut down and destroy any unmapped/invisible windows still held by *app*."""
    get_windows = getattr(app, "get_windows", None)
    if not callable(get_windows):
        return 0
    try:
        windows = list(get_windows() or ())
    except Exception:  # noqa: BLE001
        return 0

    reaped = 0
    for win in windows:
        if window_is_live(win):
            continue
        reaped += 1
        if logger is not None:
            logger(f"reaping stale unmapped window {type(win).__name__}")
        shutdown_bg = getattr(win, "_shutdown_background", None)
        if callable(shutdown_bg):
            try:
                shutdown_bg()
            except Exception:  # noqa: BLE001
                pass
        destroy = getattr(win, "destroy", None)
        if callable(destroy):
            try:
                destroy()
            except Exception:  # noqa: BLE001
                pass
    return reaped


def gui_log(message: str, *, log_path: Path | None = None) -> None:
    """Append one timestamped diagnostic line to the GUI log (best-effort)."""
    path = log_path or _active_gui_log_path or DEFAULT_GUI_LOG_PATH
    stamp = _dt.datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S")
    line = f"[{stamp} pid={os.getpid()}] {message}\n"
    try:
        with _log_lock:
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as fh:
                fh.write(line)
    except OSError:
        pass


def _stderr_is_devnull() -> bool:
    try:
        return os.path.samefile("/proc/self/fd/2", os.devnull)
    except OSError:
        return False


def attach_gui_log_file(
    log_path: Path | None = None,
    *,
    max_bytes: int = 512 * 1024,
    redirect_devnull_stderr: bool = True,
) -> Path | None:
    """Prepare ``gui.log``, capture uncaught exceptions, and redirect ``/dev/null`` stderr.

    Under ``uwsm-app`` / desktop launches, fd 2 points to ``/dev/null`` so GTK4,
    GDK, Vulkan, and Python tracebacks vanish silently. Redirecting fd 2 only
    when it points to ``/dev/null`` preserves interactive terminal output while
    preserving crash/map diagnostics on desktop launches.
    """
    global _active_gui_log_path
    path = Path(log_path) if log_path is not None else DEFAULT_GUI_LOG_PATH
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.is_file() and path.stat().st_size > max_bytes:
            backup = path.with_suffix(path.suffix + ".1")
            try:
                path.replace(backup)
            except OSError:
                pass
    except OSError:
        return None

    _active_gui_log_path = path

    if redirect_devnull_stderr and _stderr_is_devnull():
        try:
            fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
            try:
                os.dup2(fd, 2)
            finally:
                os.close(fd)
        except OSError:
            pass

    prev_excepthook = sys.excepthook

    def _excepthook(exc_type, exc_val, exc_tb) -> None:
        tb = "".join(traceback.format_exception(exc_type, exc_val, exc_tb)).rstrip()
        gui_log(f"uncaught exception:\n{tb}", log_path=path)
        prev_excepthook(exc_type, exc_val, exc_tb)

    sys.excepthook = _excepthook

    prev_thread_hook = getattr(threading, "excepthook", None)

    def _thread_excepthook(args: Any) -> None:
        tb = "".join(
            traceback.format_exception(args.exc_type, args.exc_value, args.exc_traceback)
        ).rstrip()
        tname = getattr(getattr(args, "thread", None), "name", "thread")
        gui_log(f"uncaught thread exception ({tname}):\n{tb}", log_path=path)
        if callable(prev_thread_hook):
            prev_thread_hook(args)

    if prev_thread_hook is not None:
        threading.excepthook = _thread_excepthook

    return path
