"""Background triangulation of a board's copper for the all-copper view.

Filling a large board's copper can mean triangulating hundreds of thousands
of polygons. :class:`CopperTriangulator` does this in worker processes after
the viewer opens. A prepared layer appears as soon as its eye is clicked.
A layer the user asks for early jumps the queue.
"""
from __future__ import annotations

import concurrent.futures
import logging
import multiprocessing
import os
from collections import deque

import numpy as np
from PySide6.QtCore import QObject, Qt, Signal

from fypa.viewer import copper_tris as _ct

log = logging.getLogger(__name__)

# A chunk is one task handed to a worker. Small enough that a layer the user
# just asked for is not stuck behind a long task, large enough that pickling
# the rings out and the triangles back is noise next to the triangulation.
_CHUNK_MAX_POLYGONS = 1500
_CHUNK_MAX_COORDS = 60_000


def default_workers() -> int:
    """Worker processes to use: most of the machine, leaving two cores for
    the GUI and whatever else is running (a solve meshes in its own pool)."""
    try:
        forced = int(os.environ.get("FYPA_COPPER_WORKERS", "0"))
    except ValueError:
        forced = 0
    if forced > 0:
        return forced
    return max(1, min(8, (os.cpu_count() or 4) - 2))


def _chunks(polys: list[dict]) -> deque:
    runs = []
    cur: list[dict] = []
    weight = 0
    for poly in polys:
        ext = poly.get("exterior")
        w = len(ext) if ext is not None else 0
        for hole in poly.get("holes") or ():
            w += len(hole)
        if cur and (len(cur) >= _CHUNK_MAX_POLYGONS
                    or weight + w > _CHUNK_MAX_COORDS):
            runs.append((weight, cur))
            cur, weight = [], 0
        cur.append(poly)
        weight += w
    if cur:
        runs.append((weight, cur))
    # Start the largest pours early. Results land on their original
    # polygon dictionaries, independent of the workers' finish order.
    runs.sort(key=lambda pair: pair[0], reverse=True)
    return deque(chunk for _, chunk in runs)


def _chunk_task(kind, chunk):
    """Prepare a worker call. Avoid pickling thousands of individual holes."""
    rings = [(p.get("exterior"), p.get("holes") or []) for p in chunk]
    if kind == _ct.SOLID and len(rings) == 1:
        ext, holes = rings[0]
        if (isinstance(holes, list | tuple) and len(holes) >= 512
                and all(type(h) is np.ndarray and h.dtype == np.float32
                        and h.ndim == 2 and h.shape[1] == 2 for h in holes)):
            return _ct.build_pour, (ext, np.concatenate(holes),
                                    np.cumsum([0, *map(len, holes)]))
    return _ct.build_chunk, (kind, rings)


class _FillCache:
    """Reuse exact, small contours across layers during one preparation.

    The value is immutable, and separate ndarray headers let one polygon
    change its view without affecting a different one. Limit the payload
    plus a conservative allowance for Python objects and dictionary slots.
    """
    _LIMIT = 32 << 20

    def __init__(self):
        self.cache = {}
        self.size = 0

    @staticmethod
    def key(poly):
        # Native float32 (N, 2) only. Byte length fixes the vertex count,
        # and the tuple keeps every hole boundary and the original order.
        ext, holes = poly.get("exterior"), poly.get("holes")
        if (type(ext) is not np.ndarray or ext.dtype != np.float32
                or ext.ndim != 2 or ext.shape[1] != 2 or not 4 <= len(ext) <= 128):
            return None
        if holes is None:
            return ext.tobytes()
        if not isinstance(holes, (list, tuple)) or len(holes) > 2:
            return None
        if not holes:
            return ext.tobytes()
        if any(type(r) is not np.ndarray or r.dtype != np.float32 or r.ndim != 2
               or r.shape[1] != 2 or not 4 <= len(r) <= 128 for r in holes):
            return None
        return tuple(r.tobytes() for r in (ext, *holes))

    def missing(self, chunk):
        """Fill exact hits and return the other polygons and their keys."""
        send, keys = [], []
        cache_key = _ct.CACHE_KEY[_ct.SOLID]
        for poly in chunk:
            if poly.get(cache_key) is not None:
                continue
            key = self.key(poly)
            data = self.cache.get(key)
            if data is None:
                send.append(poly)
                keys.append(key)
            else:
                poly[cache_key] = np.ndarray((len(data) // 8, 2), np.float32, buffer=data)
        return send, keys

    def store(self, kind, chunk, keys, result) -> None:
        """Publish one finished chunk in order, remembering only solid fills."""
        xy, counts = result
        # Validate before writing to any polygon.
        if (xy.dtype != np.float32 or xy.shape[1:] != (2,)
                or counts.dtype != np.int64 or counts.shape != (len(chunk),)
                or (counts < 0).any() or (counts > len(xy)).any()
                or (counts % 3).any() or counts.sum() != len(xy)
                or not np.isfinite(xy).all()):
            raise ValueError("Invalid copper triangle buffer")
        cache_key = _ct.CACHE_KEY[kind]
        start = 0
        for i, end in enumerate(np.cumsum(counts).tolist()):
            poly = chunk[i]
            if poly.get(cache_key) is None:
                poly[cache_key] = xy[start:end]
                if keys is not None:
                    self._remember(keys[i], poly[cache_key])
            start = end

    def _remember(self, key, xy):
        if key is None or not xy.size or key in self.cache:
            return
        cost = (len(key) if isinstance(key, bytes) else sum(map(len, key))) + xy.nbytes + 512
        if self.size + cost <= self._LIMIT:
            self.cache[key] = xy.tobytes()
            self.size += cost


class _Job:
    __slots__ = ("chunks", "outstanding", "sink")

    def __init__(self, chunks: deque, sink=None) -> None:
        self.chunks = chunks            # not yet handed to a worker
        self.outstanding = len(chunks)  # not yet finished
        # ``None``: a polygon job, whose chunks are lists of polygon dicts
        # and whose results land on those dicts. Otherwise a one-off task:
        # the single chunk is ``(fn, args)`` and the result goes to ``sink``.
        self.sink = sink


class CopperTriangulator(QObject):
    """Triangulates all-copper polygons in worker processes.

    Jobs are keyed ``(layer_id, kind)`` with ``kind`` a fill style from
    :mod:`fypa.viewer.copper_tris`. Results land on the polygon dicts under
    the same cache keys the lazy in-process path uses, on the GUI thread, so
    the rest of the viewer cannot tell which path produced them.
    """

    # (layer_id, kind): every polygon of that job now has its triangles.
    layer_ready = Signal(int, str)
    # The pool died (a worker crashed or could not start). Callers fall back
    # to triangulating in-process.
    failed = Signal(str)

    _chunk_done = Signal(object, object, object)

    def __init__(self, parent: QObject | None = None,
                 max_workers: int | None = None) -> None:
        super().__init__(parent)
        self._max_workers = max_workers or default_workers()
        self._jobs: dict[tuple[int, str], _Job] = {}
        self._order: list[tuple[int, str]] = []
        self._pool: concurrent.futures.ProcessPoolExecutor | None = None
        self._inflight = 0
        self._fills = _FillCache()
        self.active = True
        self._chunk_done.connect(self._on_chunk_done, Qt.QueuedConnection)

    # --- queueing -----------------------------------------------------------

    def add(self, layer_id: int, kind: str, polys: list[dict], *,
            front: bool = False) -> None:
        """Queue the polygons of ``polys`` that still lack ``kind`` triangles.
        ``front`` puts the job ahead of everything already waiting."""
        if not self.active:
            return
        key = (int(layer_id), kind)
        if key in self._jobs:
            if front:
                self.prioritise(layer_id, kind)
            return
        cache_key = _ct.CACHE_KEY[kind]
        todo = []
        for poly in polys:
            if poly.get(cache_key) is not None:
                continue
            prebuilt = poly.get("triangles_xy") if kind == _ct.SOLID else None
            if prebuilt is not None:
                poly[cache_key] = np.asarray(prebuilt, dtype=np.float32)
                continue
            todo.append(poly)
        if not todo:
            return
        self._jobs[key] = _Job(_chunks(todo))
        if front:
            self._order.insert(0, key)
        else:
            self._order.append(key)
        self._pump()

    def add_task(self, layer_id: int, kind, fn, args: tuple, sink) -> None:
        """Run ``fn(*args)`` in a worker ahead of the queued polygon work and
        hand its result to ``sink`` on the GUI thread. ``fn`` must be a
        module-level function. A task already queued under the same
        ``(layer_id, kind)`` is left to finish."""
        if not self.active:
            return
        key = (int(layer_id), kind)
        if key not in self._jobs:
            self._jobs[key] = _Job(deque([(fn, args)]), sink)
            self._order.insert(0, key)
        self._pump()

    def prioritise(self, layer_id: int, kind: str) -> None:
        key = (int(layer_id), kind)
        if key in self._jobs and self._order and self._order[0] != key:
            self._order.remove(key)
            self._order.insert(0, key)

    def is_pending(self, layer_id: int, kind: str) -> bool:
        return (int(layer_id), kind) in self._jobs

    def busy(self) -> bool:
        return bool(self._jobs)

    # --- running ------------------------------------------------------------

    def _pump(self) -> None:
        if not self.active:
            return
        limit = self._max_workers + 1
        while self._inflight < limit:
            key = next((k for k in self._order if self._jobs[k].chunks), None)
            if key is None:
                return
            job = self._jobs[key]
            chunk = job.chunks.popleft()
            keys = None
            try:
                if job.sink is not None:
                    fn, args = chunk
                else:
                    if key[1] == _ct.SOLID:
                        chunk, keys = self._fills.missing(chunk)
                        if not chunk:
                            # Even a full cache hit must finish on the next
                            # event loop turn to avoid reentering the viewer.
                            self._inflight += 1
                            self._chunk_done.emit(key, None, None)
                            continue
                    fn, args = _chunk_task(key[1], chunk)
                if self._pool is None:
                    self._pool = concurrent.futures.ProcessPoolExecutor(
                        max_workers=self._max_workers,
                        mp_context=multiprocessing.get_context("spawn"),
                        initializer=_ct._worker_init)
                fut = self._pool.submit(fn, *args)
            except Exception as e:  # noqa: BLE001 - any pool failure
                self._fail(e)
                return
            self._inflight += 1
            fut.add_done_callback(
                lambda f, k=key, c=(chunk, keys): self._emit_done(k, c, f))

    def _emit_done(self, key, chunk, fut) -> None:
        # Runs on a pool thread; the queued signal hops to the GUI thread.
        try:
            self._chunk_done.emit(key, chunk, fut)
        except RuntimeError:
            pass  # the triangulator was destroyed with its window

    def _on_chunk_done(self, key, chunk, fut) -> None:
        self._inflight = max(0, self._inflight - 1)
        if not self.active:
            return
        job = self._jobs.get(key)
        if job is None:
            return
        try:
            if fut is not None:
                result = fut.result()
                if job.sink is not None:
                    job.sink(result)
                else:
                    polys, keys = chunk
                    self._fills.store(key[1], polys, keys, result)
        except Exception as e:  # noqa: BLE001 - cancellation, worker or result failure
            self._fail(e)
            return
        job.outstanding -= 1
        if job.outstanding <= 0:
            del self._jobs[key]
            self._order.remove(key)
            self.layer_ready.emit(
                key[0], key[1] if isinstance(key[1], str) else "task")
        if self._jobs:
            self._pump()
        else:
            self._release_pool()

    def _release_pool(self) -> None:
        self._fills = _FillCache()
        pool, self._pool = self._pool, None
        if pool is not None:
            pool.shutdown(wait=False, cancel_futures=True)

    def _fail(self, exc: BaseException) -> None:
        log.warning("Background copper triangulation stopped (%s: %s); "
                    "layers will be prepared on demand instead.",
                    type(exc).__name__, exc)
        self.active = False
        self._jobs.clear()
        self._order.clear()
        self._release_pool()
        self.failed.emit(f"{type(exc).__name__}: {exc}")

    def shutdown(self) -> None:
        """Stop for good: drop queued work and let the workers exit."""
        self.active = False
        self._jobs.clear()
        self._order.clear()
        self._release_pool()
