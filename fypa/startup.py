"""Open the launcher first, then load the solver and the viewer behind it.

Those take most of a start-up, and the launcher needs neither. So
:func:`show_launcher` (``FYPA`` with no arguments) imports only what the window
is made of, and the rest is imported on a thread once the window is up.
Whatever needs the rest calls :func:`finish_loading` first.

Nothing here may import numpy, the solver or the viewer at module level.
"""
from __future__ import annotations

import logging
import os
import sys
import tempfile
import threading
from collections.abc import Callable
from pathlib import Path

from fypa.app_dirs import user_data_dir

log = logging.getLogger(__name__)


def keep_matplotlib_cache() -> None:
    """Let a packaged FYPA keep matplotlib's list of the installed fonts.

    PyInstaller gives matplotlib an empty temporary folder on every launch, so
    it searched all the fonts again each time (0.4 s). matplotlib stores the
    paths of its own fonts relative to itself, so the list outlives an update.
    Call before matplotlib is first imported.
    """
    if getattr(sys, "frozen", False):
        os.environ["MPLCONFIGDIR"] = str(user_data_dir() / "matplotlib")


# --- the log file ---------------------------------------------------------------

_log_file: Path | None = None


def log_file() -> Path:
    """The log in use, or where it will go before :func:`open_log`: the user's
    own FYPA folder when packaged, ``log/`` in a source checkout."""
    if _log_file is not None:
        return _log_file
    folder = (user_data_dir() if getattr(sys, "frozen", False)
              else Path(__file__).resolve().parent.parent)
    return folder / "log" / "fypa.log"


def open_log(path: Path, debug: bool) -> Path:
    """Set up logging to *path*; returns the file really used."""
    global _log_file
    logging.basicConfig(
        level=logging.DEBUG if debug else logging.INFO,
        format="%(levelname)s %(name)s: %(message)s",
    )
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fh = logging.FileHandler(path, mode="w", encoding="utf-8")
    except OSError as exc:
        # The log folder can't be written (a read-only checkout, a locked
        # profile): log to the temp folder instead of not starting.
        beside = path
        path = Path(tempfile.gettempdir()) / "FYPA" / "log" / "fypa.log"
        path.parent.mkdir(parents=True, exist_ok=True)
        fh = logging.FileHandler(path, mode="w", encoding="utf-8")
        log.warning("Couldn't write the log at %s (%s).", beside, exc)
    fh.setLevel(logging.DEBUG)
    fh.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    logging.getLogger().addHandler(fh)
    # Route Python warnings.warn() through the logging system so the
    # padne solver's SolverWarning (e.g. "Ground node current is not zero…")
    # appears in the log file. Without this, warnings.warn writes only to
    # stderr and is invisible when running through the GUI.
    logging.captureWarnings(True)
    # In-memory mirror of every log record, used by the viewer's Messages
    # tab. Installed here so solve-time warnings emitted before the
    # viewer is imported are still captured.
    from fypa.log_buffer import install as _install_msg_buffer
    _install_msg_buffer()
    log.info("Log file: %s", path)
    _log_file = path
    return path


# --- loading the rest -------------------------------------------------------------

_thread: threading.Thread | None = None
_on_loaded: Callable[[], None] | None = None
#: Why the rest could not be imported, if it could not.
load_error: Exception | None = None


def is_loaded() -> bool:
    """Whether the solver and the viewer are already imported."""
    return (_thread is None and "fypa.cli" in sys.modules
            and "fypa.viewer.window" in sys.modules)


def _load() -> None:
    global load_error
    try:
        import fypa.altium_viewer
        import fypa.cli  # noqa: F401
    except Exception as exc:  # noqa: BLE001 - shown by the launcher
        load_error = exc
        log.exception("Couldn't load the rest of FYPA.")


def load_in_background(on_loaded: Callable[[], None]) -> None:
    """Import the rest on a thread. *on_loaded* then runs once, on the thread
    that calls :func:`finish_loading`."""
    global _thread, _on_loaded
    _on_loaded = on_loaded
    # Not a daemon: see the end of show_launcher().
    _thread = threading.Thread(target=_load, name="FYPA start-up import")
    _thread.start()


def still_loading() -> bool:
    return _thread is not None and _thread.is_alive()


def finish_loading() -> None:
    """Return once the rest is imported and set up. Call it (on the GUI
    thread) before anything that opens a design or reads the Settings tab;
    does nothing when nothing is being loaded."""
    global _thread, _on_loaded
    if _thread is None:
        return
    if _thread.is_alive():
        from PySide6.QtCore import Qt
        from PySide6.QtWidgets import QApplication
        QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
        try:
            _thread.join()
        finally:
            QApplication.restoreOverrideCursor()
    _thread = None
    done, _on_loaded = _on_loaded, None
    if done is not None:
        done()


def show_launcher() -> int:
    """``FYPA`` with no arguments: the empty launcher."""
    open_log(log_file(), False)
    from fypa.viewer.app import main
    try:
        return main(None) or 0
    finally:
        # Closed straight away: an import can't finish once Python has begun
        # to shut down. The window is already gone, so nobody waits for this.
        if _thread is not None:
            _thread.join()
