"""Where FYPA keeps the files it writes for itself.

A packaged FYPA must write nothing into its own program folder: an installer
such as Velopack swaps that whole folder for the new version on every update,
and Program Files is read-only anyway. This module imports only the standard
library, so the launcher can use it before anything heavy is loaded.
"""
from __future__ import annotations

import os
from pathlib import Path


def user_data_dir() -> Path:
    """FYPA's own per-user folder: ``%LOCALAPPDATA%\\FYPA`` on Windows,
    ``$XDG_CACHE_HOME/fypa`` (``~/.cache/fypa``) elsewhere.

    The solve results, 3D body meshes and CUDA libraries live here too, each
    in a subfolder. It is not the folder an installer puts the program in.
    """
    local = os.environ.get("LOCALAPPDATA")
    if local:
        return Path(local) / "FYPA"
    xdg = os.environ.get("XDG_CACHE_HOME")
    return (Path(xdg) if xdg else Path.home() / ".cache") / "fypa"
