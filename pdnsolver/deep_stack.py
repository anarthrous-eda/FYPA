"""Work whose depth of calls grows with the size of the design.

GEOS simplifies an outline by splitting it again and again, one call inside
another, and Clipper2 frees nested copper the same way. An outline with
thousands of equal teeth, or copper nested as deep, runs past the end of a
normal thread's stack, and that ends the program without an error message.
"""
from __future__ import annotations

import threading

import numpy as np
import shapely

#: Python on Windows only takes less than 256 MiB (THREAD_MAX_STACKSIZE in
#: CPython's thread_nt.h).
_STACK_BYTES = 255 << 20
#: Corners in one geometry that a normal thread can take in the worst case.
_DEEP_CORNERS = 2000
_lock = threading.Lock()


def with_deep_stack(fn, *args):
    """``fn(*args)``, run on a thread with a deep stack."""
    out: list = []

    def run() -> None:
        try:
            out.append((fn(*args), None))
        except BaseException as exc:  # noqa: BLE001 - raised again below
            out.append((None, exc))

    with _lock:     # the stack size is one setting for the whole program
        before = threading.stack_size(_STACK_BYTES)
        try:
            worker = threading.Thread(target=run, name="fypa-deep-stack")
            worker.start()
        finally:
            threading.stack_size(before)
    worker.join()
    result, error = out.pop()
    if error is not None:
        raise error
    return result


def simplify(shape, tolerance: float, preserve_topology: bool = True):
    """``shapely.simplify`` for a shape, or an array of them, of any size."""
    def work():
        return shapely.simplify(shape, tolerance, preserve_topology=preserve_topology)

    if np.max(shapely.get_num_coordinates(shape), initial=0) > _DEEP_CORNERS:
        return with_deep_stack(work)
    return work()
