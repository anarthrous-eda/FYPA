"""Small I/O helpers for writing large pickles from a GUI process.

Kept free of other FYPA imports so the importers (``fypa.altium.extract``
and friends) can use it without pulling in the CLI.
"""
from __future__ import annotations

import time


class GilYieldingWriter:
    """File wrapper that drops the GIL on every pickle ``write()`` call,
    rate-limited to once every ``min_interval_s`` seconds.

    Why: ``pickle.dump`` of the per-solve metadata + lean solution is one
    long C call that holds the GIL through its serialisation loop. On
    large boards the metadata dict can be tens of MB and the dump can run
    for several seconds - long enough to freeze the GUI's progress dialog
    and trip the Windows "Not Responding" watchdog. Each time the C
    pickler flushes its internal buffer it calls ``write()`` on us; we
    hand the bytes through to the real file and drop the GIL
    (``time.sleep`` enters ``Py_BEGIN_ALLOW_THREADS``) so the GUI thread
    can repaint. The time-based throttle keeps overhead bounded if pickle
    happens to call ``write()`` in many small chunks (cap at one yield
    per ~30 ms - comfortably finer-grained than the progress-bar repaint
    timer and Windows' "Not Responding" watchdog window)."""

    def __init__(self, f, min_interval_s: float = 0.030) -> None:
        self._f = f
        self._min_interval_s = min_interval_s
        self._next_yield = time.monotonic()

    def write(self, data) -> int:
        n = self._f.write(data)
        now = time.monotonic()
        if now >= self._next_yield:
            time.sleep(0.001)
            self._next_yield = time.monotonic() + self._min_interval_s
        return n
