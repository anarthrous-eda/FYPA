# From FYSA (github.com/anarthrous-eda/FYSA) fysa/importers/allegro/__init__.py at commit 8e25e0d, itself
# from FYTA, with names changed for FYPA. AGPL-3.0-or-later; see NOTICE.
"""Cadence Allegro board import (``.brd``, Allegro 16.0 to 17.5).

The board file is decoded by ``allegro_brd`` (the allegro-brd-decoder
package, GPL-3.0-or-later; see NOTICE) and adapted here into the
:class:`~fypa.altium.extract.ExtractedProject` the Altium and
KiCad importers produce, so the analyses and the viewer work unchanged.

Eagle also uses ``.brd``, so a path is an Allegro board only when its first
bytes say so (:func:`is_allegro_path`).

Not affiliated with or endorsed by Cadence. Allegro is a trademark of
Cadence Design Systems.
"""
from __future__ import annotations

from pathlib import Path

ALLEGRO_SUFFIXES: frozenset[str] = frozenset({".brd"})


def is_allegro_path(path: str | Path | None) -> bool:
    """True when *path* is a ``.brd`` whose first bytes are an Allegro
    header. Reads four bytes; an unreadable or missing file is not one."""
    if path is None or Path(path).suffix.lower() not in ALLEGRO_SUFFIXES:
        return False
    try:
        with open(path, "rb") as fh:
            head = fh.read(4)
    except OSError:
        return False
    try:
        from allegro_brd.header import looks_like_allegro
    except ImportError:          # decoder not installed: tell by the bytes alone
        return len(head) == 4 and head[3] == 0 and 0x0C <= head[2] <= 0x16
    return looks_like_allegro(head)
