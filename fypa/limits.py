"""Size limits for files that FYPA reads.

A design, model or datasheet can come from anyone. Each limit is far above
what a real board needs, and is there so that a damaged or hostile file gives
an error message and not an endless wait or a full memory.
"""
from __future__ import annotations

import os
from pathlib import Path

MB = 1024 * 1024
MAX_TEXT_MODEL_BYTES = 20 * MB      # Touchstone, SPICE and CSV files
MAX_PROJECT_TEXT_BYTES = 64 * MB    # .PrjPcb


MAX_MODEL_BYTES = 256 * MB          # one component's STEP file, unpacked
MAX_MODELS_BYTES = 2048 * MB        # all of a board's together

# One arc as straight lines. A full turn of a 500 m radius needs this many at
# FYPA's normal tolerance, so no arc on a real board is drawn any coarser.
MAX_ARC_STEPS = 10_000
MAX_SLOT_STAMPS = 500               # circles that stand in for one drill slot
MAX_NET_NUMBER = 500_000            # KiCad numbers a board's nets from 1

MAX_FILM_BYTES = 1024 * MB          # one Gerber file
MAX_FILM_PRIMITIVES = 5_000_000     # shapes that one Gerber file draws
MAX_FILM_REPEATS = 20_000_000       # statements, after step and repeat
MAX_LOOSE_FILM_TEXT = 10_000        # characters with no * to end them
MAX_DRILL_BYTES = 128 * MB
MAX_DRILL_HOLES = 2_000_000         # in one import
MAX_ROUT_STAMPS = 10_000            # circles that stand in for one rout move


class TooLargeError(ValueError):
    """A file, or something it asks for, is above a limit."""


def check_size(path: str | os.PathLike, limit: int) -> None:
    size = os.stat(path).st_size
    if size > limit:
        raise TooLargeError(
            f"{Path(path).name} is {size / MB:.0f} MB; the most FYPA reads "
            f"for this kind of file is {limit / MB:.0f} MB")


def read_model_text(path: str | os.PathLike) -> str:
    """The text of a model or table file the user picked."""
    check_size(path, MAX_TEXT_MODEL_BYTES)
    return Path(path).read_text(encoding="utf-8", errors="replace")


def key_values(text: str, key: str) -> list[str]:
    """Every value of ``key=value`` lines in *text* (an Altium project file),
    in order. Compares the key without case."""
    want = key.lower()
    out = []
    for line in text.splitlines():
        name, sep, value = line.partition("=")
        if sep and name.strip().lower() == want and value.strip():
            out.append(value.strip())
    return out
