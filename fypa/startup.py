"""What happens before :mod:`fypa.cli` is imported.

Everything FYPA needs is loaded before its first window opens, which takes a few
seconds, so :func:`load_behind_splash` does it behind a panel that says what is
being loaded (:mod:`fypa.splash`).

Nothing here may import numpy, the solver or the viewer at module level.
"""
from __future__ import annotations

import os
import sys
from collections.abc import Sequence
from importlib import import_module

from fypa import splash
from fypa.app_dirs import user_data_dir

# The commands that open a window; the others only print or write files.
_WINDOW_COMMANDS = frozenset({"gui", "gerber-gui", "show"})

# What the pill says, how much is loaded by then (0 to 1), and what is imported.
_STEPS = (
    ("Loading the solver", 0.1, "pdnsolver.solver"),
    ("Loading the design readers", 0.4, "fypa.cli"),
    ("Loading the 2D and 3D viewer", 0.6, "fypa.altium_viewer"),
)


def keep_matplotlib_cache() -> None:
    """Let a packaged FYPA keep matplotlib's list of the installed fonts.

    PyInstaller gives matplotlib an empty temporary folder on every launch, so
    it searched all the fonts again each time (0.4 s). matplotlib stores the
    paths of its own fonts relative to itself, so the list outlives an update.
    Call before matplotlib is first imported.
    """
    if getattr(sys, "frozen", False):
        os.environ["MPLCONFIGDIR"] = str(user_data_dir() / "matplotlib")


def opens_a_window(args: Sequence[str]) -> bool:
    """Whether FYPA started with these arguments (without the program's own
    name) opens a window: the empty launcher, or a command that shows one."""
    if not args:
        return True
    if any(arg in ("-h", "--help", "--version") for arg in args):
        return False
    command = next((arg for arg in args if not arg.startswith("-")), None)
    return command in _WINDOW_COMMANDS


def load_behind_splash() -> None:
    """Show the splash panel and import the program behind it. The panel stays
    up until :func:`fypa.viewer.app.main` has opened a window."""
    splash.show("Starting FYPA")
    if not splash.is_open():
        return
    for text, done, module in _STEPS:
        splash.step(text, done)
        import_module(module)
