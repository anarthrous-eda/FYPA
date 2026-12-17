"""Copper queue contracts. Fake worker futures, real Qt queued delivery, no GL."""
from concurrent.futures import Future
from concurrent.futures.process import BrokenProcessPool
from types import SimpleNamespace

import numpy as np
import pytest

pytest.importorskip("PySide6")

from PySide6.QtCore import QCoreApplication, QEvent
from PySide6.QtWidgets import QApplication

from fypa.viewer import copper_layers as layers
from fypa.viewer import copper_triangulator as queue
from fypa.viewer import copper_tris as ct
from tests.test_copper_layers import _host, _square


def deliver():
    QCoreApplication.sendPostedEvents(None, QEvent.Type.MetaCall)


@pytest.fixture
def rig(monkeypatch):
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    app = QApplication.instance() or QApplication([])
    pools, timers = [], []

    class Pool:
        def __init__(self, **kwargs):
            self.calls = []
            self.stops = []
            pools.append(self)

        def submit(self, fn, *args):
            fut = Future()
            self.calls.append(SimpleNamespace(fn=fn, args=args, future=fut))
            return fut

        def shutdown(self, **kwargs):
            self.stops.append(kwargs)

    monkeypatch.setenv("FYPA_COPPER_BACKGROUND", "1")
    monkeypatch.setenv("FYPA_COPPER_WORKERS", "1")
    monkeypatch.setattr(queue.concurrent.futures, "ProcessPoolExecutor", Pool)
    monkeypatch.setattr(layers, "QTimer", SimpleNamespace(
        singleShot=lambda *args: timers.append(args[-1])))
    host = _host(app)
    host._COPPER_BG_MIN_POLYGONS = 1
    host._render_busy_active = False
    yield SimpleNamespace(host=host, pools=pools, timers=timers, pool=Pool)
    host._shutdown_copper_layers()
    deliver()


def finish(call):
    call.future.set_result(call.fn(*call.args))


def transparent_board(h, x):
    poly = _square(x, 0)
    poly["triangles_xy"] = ct.triangulate_rings(poly["exterior"], [])
    h.metadata = {"all_copper": [{"layer_id": 1, "net": "GND", "polygons": [poly]}]}
    dict(h._layer_transparency_buttons)["Top"].a = 0.5
    h._merged_all_copper_cache.clear()  # window._clear_solution_derived_caches


def test_priority_is_next_free_slot_and_queued_completion(rig, monkeypatch):
    monkeypatch.setattr(queue, "_CHUNK_MAX_POLYGONS", 1)
    t = queue.CopperTriangulator(rig.host)
    rig.host._copper_triangulator = t
    background = [_square(x, 0) for x in range(5)]
    chosen = _square(8, 0)
    t.add(1, ct.SOLID, background)
    t.add(2, ct.SOLID, [_square(7, 0)])
    t.add(3, ct.SOLID, [chosen])
    t.add(3, ct.SOLID, [chosen], front=True)
    calls = rig.pools[0].calls
    finish(calls[1])
    assert len(calls) == 2 and "_tris_cache" not in background[1]
    deliver()
    assert len(calls) == 3 and calls[2].args[1][0][0] is chosen["exterior"]
    finish(calls[2])
    deliver()
    assert not t.is_pending(3, ct.SOLID) and "_tris_cache" in chosen


def test_shutdown_ignores_cancel_and_already_posted_result(rig):
    h = rig.host
    h._refresh_copper_layers()
    t = h._copper_triangulator
    failed, ready = [], []
    t.failed.connect(failed.append)
    t.layer_ready.connect(lambda *args: ready.append(args))
    pool, = rig.pools
    finish(pool.calls[0])
    h._shutdown_copper_layers()
    pool.calls[1].future.cancel()
    h._shutdown_copper_layers()
    deliver()
    assert not failed and not ready and not t.busy()
    assert not any("_tris_cache" in p for r in h.metadata["all_copper"] for p in r["polygons"])
    assert pool.stops == [{"wait": False, "cancel_futures": True}]


def test_broken_pool_falls_back_once_and_discards_other_success(rig):
    h = rig.host
    h._refresh_copper_layers()
    errors = []
    h._copper_triangulator.failed.connect(errors.append)
    pool, = rig.pools
    pool.calls[0].future.set_exception(BrokenProcessPool("worker exited"))
    finish(pool.calls[1])
    deliver()
    assert len(errors) == 1 and not h._copper_waiting
    assert not h._copper_triangulator.active and not h._copper_triangulator.busy()
    assert h._gl_viewer.uploads == [("Top", ct.SOLID)]
    assert "_tris_cache" not in h.metadata["all_copper"][-1]["polygons"][0]
    assert pool.stops == [{"wait": False, "cancel_futures": True}]


def test_replacement_before_qt_delivery_drops_old_solid_and_merge(rig):
    h = rig.host
    dict(h._layer_transparency_buttons)["Top"].a = .5
    h._refresh_copper_layers()
    old = h._copper_triangulator
    finish(rig.pools[0].calls[0])
    deliver()
    finish(rig.pools[0].calls[-1])  # merged task
    transparent_board(h, 40)
    h._refresh_copper_layers()
    deliver()
    assert not old.active and len(rig.pools) == 2
    assert not h._merged_all_copper_cache and h._copper_waiting
    finish(rig.pools[-1].calls[0])
    deliver()
    assert h._gl_viewer.bufs[("Top", "merged")][1][:, 0].min() >= 40


def test_replacement_during_lazy_index_gap_cannot_publish_stale_merge(rig):
    h = rig.host
    transparent_board(h, 0)
    h._refresh_copper_layers()
    finish(rig.pools[0].calls[0])
    transparent_board(h, 40)
    deliver()  # Qt processes the old result before the replacement's first refresh
    h._refresh_copper_layers()
    for draw in h._gl_viewer.draws:
        assert h._gl_viewer.bufs[draw.key][1][:, 0].min() >= 40
    for xy in h._merged_all_copper_cache.values():
        assert xy[:, 0].min() >= 40
    assert h._copper_waiting == ("Top",)
    assert [d.key for d in h._gl_viewer.draws] == [("Top", ct.SOLID)]


def test_busy_retry_must_not_reopen_pool_after_close(rig):
    h = rig.host
    h._refresh_copper_layers()
    h._render_busy_active = True
    finish(rig.pools[0].calls[0])
    deliver()
    h._shutdown_copper_layers()
    h._render_busy_active = False
    for retry in rig.timers.copy():
        retry()
    assert len(rig.pools) == 1 and h._copper_triangulator is None
    assert not h._copper_waiting


def test_unexpected_active_cancellation_leaves_no_indefinite_waiter(rig):
    h = rig.host
    h._refresh_copper_layers()
    pool, = rig.pools
    assert pool.calls[0].future.cancel()
    finish(pool.calls[1])
    deliver()
    assert not h._copper_waiting and not h._copper_triangulator.busy()
    assert h._gl_viewer.uploads == [("Top", ct.SOLID)]


def test_merge_submit_failure_draws_exact_transparency(rig, monkeypatch):
    def fail(*args):
        raise BrokenProcessPool("cannot submit")

    h = rig.host
    transparent_board(h, 0)
    monkeypatch.setattr(rig.pool, "submit", fail)
    h._refresh_copper_layers()
    deliver()
    assert not h._copper_triangulator.active
    assert not h._copper_waiting
    assert [d.key for d in h._gl_viewer.draws] == [("Top", "merged")]


def test_nested_pump_before_waiting_is_published(rig):
    h = rig.host
    dict(h._layer_eye2_buttons)["Bottom"].on = True
    dict(h._layer_fill_buttons)["Top"].solid = False
    h._render_busy_active = True

    def pump():
        # Bottom is waiting for solid. Top's small wire build pumps Qt.
        for call in rig.pools[0].calls:
            if not call.future.done():
                finish(call)
        deliver()

    h._pump_busy_ui = pump
    h._refresh_copper_layers()
    h._render_busy_active = False
    for retry in rig.timers.copy():
        retry()
    deliver()
    assert not h._copper_triangulator.busy()
    assert not h._copper_waiting
    assert ("Bottom", ct.SOLID) in [d.key for d in h._gl_viewer.draws]


def test_duplicate_pending_merge_does_not_traverse_geometry_again(rig):
    h = rig.host
    transparent_board(h, 0)
    calls, original = [], h._merged_copper_rings

    def rings(*args):
        calls.append(1)
        return original(*args)

    h._merged_copper_rings = rings
    h._refresh_copper_layers()
    h._refresh_copper_layers()
    assert len(rig.pools[0].calls) == 1
    assert len(calls) == 1


def test_deleted_qobject_ignores_late_future(rig, caplog):
    h = rig.host
    h._refresh_copper_layers()
    old = h._copper_triangulator
    h._shutdown_copper_layers()
    old.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    finish(rig.pools[0].calls[0])
    deliver()
    assert not h._gl_viewer.uploads
    assert "exception calling callback" not in caplog.text


def test_busy_retry_coalesces(rig):
    h = rig.host
    h._refresh_copper_layers()
    h._render_busy_active = True
    for call in rig.pools[0].calls:
        finish(call)
    deliver()
    assert len(rig.timers) <= 1


def test_busy_retry_respects_board_replacement(rig):
    h = rig.host
    h._refresh_copper_layers()
    h._render_busy_active = True
    finish(rig.pools[0].calls[0])
    deliver()
    transparent_board(h, 40)
    h._refresh_copper_layers()
    h._render_busy_active = False
    work = []
    h._run_with_busy_popup = work.append
    for retry in rig.timers.copy():
        retry()
    assert not work


def test_replacement_with_empty_board_drops_old_jobs(rig):
    h = rig.host
    h._refresh_copper_layers()
    old = h._copper_triangulator
    h.metadata = {"all_copper": []}
    h._refresh_copper_layers()
    assert not old.active and not old.busy() and rig.pools[0].stops


def test_replacement_prefers_fresh_prebuilt_over_old_empty(rig):
    h = rig.host
    transparent_board(h, 0)
    old = h.metadata["all_copper"][0]["polygons"][0]
    old.pop("triangles_xy")
    old["_tris_cache"] = np.empty((0, 2), dtype=np.float32)
    h._copper_layer_index()
    transparent_board(h, 0)
    fresh = h.metadata["all_copper"][0]["polygons"][0]
    lc = h._copper_layer_index()[1]
    assert np.array_equal(h._copper_layer_xy(lc, ct.SOLID), fresh["triangles_xy"])


def test_bad_payload_is_not_published(rig):
    h = rig.host
    h._refresh_copper_layers()
    errors = []
    h._copper_triangulator.failed.connect(errors.append)
    bad = np.zeros((3, 2), np.float32), np.array([3], np.int64)
    top = rig.pools[0].calls[0]
    expected = np.concatenate([ct.triangulate_rings(*r) for r in top.args[1]])
    top.future.set_result(bad)
    deliver()
    assert len(errors) == 1 and not h._copper_triangulator.busy()
    assert np.array_equal(h._gl_viewer.bufs[("Top", ct.SOLID)][1], expected)


def test_mixed_and_fully_cached_chunks_finish_in_original_order(rig, monkeypatch):
    # At most two chunks can be submitted at a time. Once the first
    # finishes, its geometry can serve a different net or layer.
    monkeypatch.setattr(queue, "_CHUNK_MAX_POLYGONS", 3)
    t = queue.CopperTriangulator(rig.host)
    rig.host._copper_triangulator = t
    polygons = [_square(x, 0) for x in (0, 1, 2, 3, 4, 5, 0, 6, 0)]
    ready = []
    t.layer_ready.connect(lambda *args: ready.append(args))
    t.add(1, ct.SOLID, polygons)
    repeat = _square(0, 0)
    t.add(2, ct.SOLID, [repeat])
    pool, = rig.pools
    assert len(pool.calls) == 2
    finish(pool.calls[0])
    deliver()
    assert len(pool.calls) == 3 and len(pool.calls[2].args[1]) == 1
    assert pool.calls[2].args[1][0][0] is polygons[7]["exterior"]
    finish(pool.calls[1])
    deliver()
    assert not ready and t.is_pending(2, ct.SOLID)
    deliver()
    assert ready == [(2, ct.SOLID)] and len(pool.calls) == 3
    finish(pool.calls[2])
    deliver()
    assert ready[-1] == (1, ct.SOLID) and not t.busy()
    assert not t._fills.cache and pool.stops
    for p in [*polygons, repeat]:
        assert np.array_equal(p["_tris_cache"], ct.triangulate_rings(p["exterior"], []))
    shared = polygons[6]["_tris_cache"]
    assert shared is not repeat["_tris_cache"] and not shared.flags.writeable
    shared.shape = (-1, 3, 2)
    assert repeat["_tris_cache"].shape == (6, 2)


def test_exact_keys_keep_holes_separate_and_bound_memory(monkeypatch):
    fills = queue._FillCache()
    p = _square(0, 0, 10)
    a, b = (_square(i, i)["exterior"] for i in (2, 4))
    p["holes"] = [a, b]
    key = fills.key(p)
    assert key is not None
    assert key == fills.key(dict(p, exterior=np.asfortranarray(p["exterior"])))
    for holes in ([], [a], [b, a], [a, b[::-1]], [np.concatenate([a, b])]):
        assert fills.key(dict(p, holes=holes)) != key
    assert fills.key(dict(p, holes=[a, b, a])) is None
    assert fills.key(dict(p, exterior=p["exterior"].astype(np.float64))) is None
    assert fills.key(dict(p, exterior=np.zeros((129, 2), np.float32))) is None
    negative = p["exterior"].copy()
    negative[0, 0] = -0.0
    assert fills.key(dict(p, exterior=negative)) != key
    monkeypatch.setattr(fills, "_LIMIT", 64)
    fills.store(ct.SOLID, [p], [key], ct.build_chunk(ct.SOLID, [(p["exterior"], p["holes"])]))
    assert p["_tris_cache"].size and not fills.cache and fills.size == 0


def test_pack_large_hole_arrays_only_for_supported_solids():
    p = _square(0, 0, 100)
    holes = [_square(1 + 3 * (i % 32), 1 + 3 * (i // 32))["exterior"]
             for i in range(512)]
    p["holes"] = holes
    fn, args = queue._chunk_task(ct.SOLID, [p])
    assert fn is ct.build_pour
    xy, sizes = fn(*args)
    reference = ct.triangulate_rings(p["exterior"], holes)
    assert sizes.tolist() == [len(reference)]
    assert xy.tobytes() == reference.tobytes()
    assert queue._chunk_task(ct.WIRE, [p])[0] is ct.build_chunk
    holes[0] = holes[0].astype(np.float64)
    assert queue._chunk_task(ct.SOLID, [p])[0] is ct.build_chunk


@pytest.mark.parametrize("bad", ("nonfinite", "negative", "fraction", "total", "shape"))
def test_invalid_counts_and_vertices_leave_entire_batch_unset(bad):
    xy = np.zeros((6, 2), np.float32)
    counts = np.array([3, 3], np.int64)
    if bad == "nonfinite":
        xy[-1, -1] = np.nan
    elif bad == "negative":
        counts[:] = [9, -3]
    elif bad == "fraction":
        counts[:] = [2, 4]
    elif bad == "total":
        counts[:] = [3, 0]
    else:
        xy = xy.reshape(6, 1, 2)
    cache = queue._FillCache()
    chunk, keys = cache.missing([_square(0, 0), _square(1, 0)])
    with pytest.raises(ValueError, match="Invalid copper"):
        cache.store(ct.SOLID, chunk, keys, (xy, counts))
    assert not cache.cache and all("_tris_cache" not in p for p in chunk)
