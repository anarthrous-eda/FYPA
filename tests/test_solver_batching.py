"""Batched forms of two per-item solver passes must reproduce the per-item
results exactly: which mesh vertices lie under each pad (node indexing), and
the per-triangle power density."""
from __future__ import annotations

import numpy as np
import pytest
import scipy.spatial
import shapely
import shapely.geometry

from pdnsolver import solver as S


def test_worker_batches_restore_input_order_and_localise_failures(monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from pdnsolver import mesh

    # Exercise the actual dispatch loop, with a thread executor so a fake
    # Triangle entry point is inherited even on Windows.
    monkeypatch.setattr(S, "ProcessPoolExecutor", ThreadPoolExecutor)
    monkeypatch.setattr(S, "_MESH_MAX_WORKERS", 2)
    monkeypatch.setattr(S, "_parallel_mesh_min_coords", lambda pool: 1)
    monkeypatch.setattr(S, "_mesh_cancel_event", Event())
    polys = [shapely.box(i, 0, i + 1, 1) for i in range(50)]
    contexts = [{"layer_index": i // 10, "geom_index": i % 10} for i in range(len(polys))]
    error_index = None

    def worker(wkb, seeds, switches, adaptive):
        index = int(switches)
        if index == error_index:
            raise mesh.MeshingException("rejected")
        return index, len(seeds)

    def dispatch():
        return S._mesh_polygons_in_parallel(
            polys, [np.zeros((i % 3, 2)) for i in range(len(polys))],
            list(map(str, range(len(polys)))), "test", piece_contexts=contexts,
        )

    monkeypatch.setattr(mesh, "triangulate_worker", worker)
    assert dispatch() == [(i, i % 3) for i in range(len(polys))]
    error_index = 36
    with pytest.raises(mesh.MeshingException) as caught:
        dispatch()
    assert caught.value.piece_index == 36
    assert (caught.value.layer_index, caught.value.geom_index) == (3, 6)
    assert caught.value.bounds == polys[36].bounds


@pytest.mark.parametrize("failure", ["cancelled", "broken", "failed"])
def test_aborted_worker_is_never_parked_and_can_be_retried(monkeypatch, failure):
    from concurrent.futures import Future
    from threading import Event

    from pdnsolver import mesh

    class Pool:
        def __init__(self, max_workers):
            self.stopped = False

        def submit(self, fn, *args):
            f = Future()
            if fn is mesh.triangulate_worker:  # isolated diagnostic probe
                f.set_exception(mesh.MeshingException("bad piece"))
            elif failure == "cancelled":
                f.cancel()  # no worker left to call set_running_or_notify_cancel
            elif failure == "broken":
                f.set_exception(S.BrokenProcessPool("worker aborted"))
            else:
                f.set_exception(mesh.MeshingException("bad piece", piece_index=0))
            return f

        def shutdown(self, *, cancel_futures, wait):
            self.stopped = True

    monkeypatch.setattr(S, "ProcessPoolExecutor", Pool)
    monkeypatch.setattr(S, "_idle_pool", None)
    monkeypatch.setattr(S, "_idle_pool_workers", 0)
    monkeypatch.setattr(S, "_MESH_POOL_PERSIST", True)
    monkeypatch.setattr(S, "_MESH_MAX_WORKERS", 2)
    monkeypatch.setattr(S, "_MESH_PARALLEL_THRESHOLD", 1)
    monkeypatch.setattr(S, "_parallel_mesh_min_coords", lambda pool: 1)
    monkeypatch.setattr(S, "_mesh_cancel_event", Event())
    holder = S._SharedMeshPool()
    first = holder.get(2)
    expected = S.SolveCancelled if failure == "cancelled" else mesh.MeshingException
    try:
        with pytest.raises(expected):
            S._mesh_polygons_in_parallel(
                [shapely.box(0, 0, 2, 1)], [None], ["p"], "test", shared_pool=holder,
            )
    finally:
        holder.release(success=False)
    assert first.stopped and S._idle_pool is None
    assert S._active_mesh_pool is None and S._active_shared_pool is None
    try:
        assert holder.get(2) is not first
    finally:
        holder.release(success=False)


def test_cancel_while_acquiring_worker_pool_cannot_park_it(monkeypatch):
    from threading import Event
    from unittest.mock import Mock

    aborted = Event()
    pool = Mock()

    def acquire(workers):
        aborted.set()  # cancel just before registration
        return pool

    monkeypatch.setattr(S, "_mesh_cancel_event", aborted)
    monkeypatch.setattr(S, "_acquire_pooled_executor", acquire)
    monkeypatch.setattr(S, "_active_mesh_pool", None)
    monkeypatch.setattr(S, "_active_shared_pool", None)
    holder = S._SharedMeshPool()
    with pytest.raises(S.SolveCancelled):
        holder.get(2)
    holder.release()
    pool.shutdown.assert_called_once_with(cancel_futures=True, wait=False)
    assert S._active_mesh_pool is S._active_shared_pool is holder.pool is None


def test_windows_pool_threshold_accounts_for_startup_and_overrides(monkeypatch):
    monkeypatch.setattr(S.sys, "platform", "win32")
    monkeypatch.setattr(S, "_MESH_MAX_WORKERS", 4)
    monkeypatch.setattr(S, "_MESH_PARALLEL_MIN_COORDS", 123)
    monkeypatch.delenv("PDNSOLVER_MESH_PARALLEL_MIN_COORDS", raising=False)
    monkeypatch.setattr(S, "_idle_pool", object())
    monkeypatch.setattr(S, "_idle_pool_workers", 4)
    monkeypatch.setattr(S, "_MESH_POOL_IDLE_TIMEOUT_S", 10)
    now = S.time.monotonic()
    monkeypatch.setattr(S, "_idle_pool_parked_at", now)
    holder = S._SharedMeshPool()
    assert S._parallel_mesh_min_coords(holder) == 123
    assert S._parallel_mesh_min_coords(None) == 16_000  # standalone, no adoption
    monkeypatch.setattr(S, "_idle_pool_workers", 3)
    assert S._parallel_mesh_min_coords(holder) == 16_000
    monkeypatch.setattr(S, "_idle_pool_workers", 4)
    monkeypatch.setattr(S, "_idle_pool_parked_at", now - 20)
    assert S._parallel_mesh_min_coords(holder) == 16_000
    monkeypatch.setenv("PDNSOLVER_MESH_PARALLEL_MIN_COORDS", "123")
    assert S._parallel_mesh_min_coords(holder) == 123


def test_existing_and_new_points_match_tree_for_large_and_small_groups():
    shapes = [shapely.box(0, 0, 10, 10), shapely.box(1, 1, 2, 2),
              shapely.box(9, 9, 12, 12), shapely.box(15, 15, 16, 16)]
    tree = shapely.STRtree(shapes)
    xy = np.array([(i / 2, i / 2) for i in range(24)] + [(2, 2), (-1, -1), (0, 0)])
    pts = shapely.points(xy)
    for boundary in (True, False):
        pi, gi = tree.query(pts, predicate="intersects" if boundary else "within")
        for accept in (None, np.array([False, True, True, False])):
            expected = sorted((i, j) for i, j in zip(pi, gi) if accept is None or accept[j])
            for sample in (xy, pts):
                result = S._points_within_geoms(tree, sample, accept, boundary)
                assert list(zip(*result)) == expected
    assert not shapely.is_prepared(shapes).any()


def test_pad_candidate_cache_tracks_tree_regions_order_and_tolerance(monkeypatch):
    tree = scipy.spatial.KDTree([[0, 0], [1.5, 1.5], [1.999, 2.001]])
    a, b = shapely.box(-1, -1, 1, 1), shapely.box(1, 1, 2, 2)
    cache = {}
    regions = [a, b, b]
    first = S._pad_members_for_layer(tree, 0, regions, cache)
    assert first[1] is first[2]
    assert S._pad_members_for_layer(tree, 0, [a, b, shapely.box(1, 1, 2, 2)], cache) is first
    assert S._pad_members_for_layer(tree, 1, regions, cache) is not first
    snapped = shapely.set_precision(b, 0.25, mode="pointwise")
    fixed = S._pad_members_for_layer(tree, 0, [a, b, snapped], cache)
    assert fixed is not first
    want = S._pad_members_batch(tree, [snapped])[0]
    np.testing.assert_array_equal(fixed[2], want)
    reordered = S._pad_members_for_layer(tree, 0, regions[::-1], cache)
    assert [p.tolist() for p in reordered] == [p.tolist() for p in first[::-1]]
    monkeypatch.setattr(S, "_PAD_MEMBERSHIP_EPS_MM", 0.0)
    strict = S._pad_members_for_layer(tree, 0, regions[::-1], cache)
    assert 2 in reordered[0] and 2 not in strict[0]
    moved = scipy.spatial.KDTree([[10, 10]])
    assert not any(s.size for s in S._pad_members_for_layer(moved, 0, regions[::-1], cache))


def _random_pads(rng, n):
    pads = []
    for _ in range(n):
        cx, cy = rng.uniform(5, 95, size=2)
        kind = rng.integers(0, 3)
        if kind == 0:       # drill / round pad
            pads.append(shapely.geometry.Point(cx, cy).buffer(
                rng.uniform(0.1, 1.5), quad_segs=8))
        elif kind == 1:     # rectangular SMT pad
            w, h = rng.uniform(0.2, 3.0, size=2)
            pads.append(shapely.geometry.box(cx - w, cy - h, cx + w, cy + h))
        else:               # two-part region
            pads.append(shapely.geometry.MultiPolygon([
                shapely.geometry.box(cx, cy, cx + 0.8, cy + 0.8),
                shapely.geometry.box(cx + 1.5, cy, cx + 2.3, cy + 0.8)]))
    return pads


def test_nearest_pad_vertex_moves_to_front_preserving_remaining_members():
    tree = scipy.spatial.KDTree([[0., 0.], [1., 0.], [2., 0.], [3., 0.], [4., 0.]])
    indices = np.array([4, 2, 1, 0, 3])
    local = np.array([3, 1, 4, 0, 2])
    claimed = np.array([False, False, True, False, False])
    region = shapely.box(-1, -1, 5, 1)
    pt = shapely.Point(0., 0.)
    for taken, expected in [(None, [4, 0, 2, 3, 1]), (claimed, [4, 0, 3, 1])]:
        group = S._vertices_under_pad(tree, indices, region, pt, taken, local, (0., 0.))
        assert group.tolist() == expected
        assert local.tolist() == [3, 1, 4, 0, 2]
        assert indices.tolist() == [4, 2, 1, 0, 3]


def test_pad_members_batch_matches_the_per_pad_path(monkeypatch):
    rng = np.random.default_rng(7)
    xy = rng.uniform(0, 100, size=(60_000, 2))
    tree = scipy.spatial.KDTree(xy, leafsize=32)
    globals_arr = rng.permutation(xy.shape[0]).astype(np.int64)
    pads = _random_pads(rng, 700)
    pads.append(shapely.geometry.Polygon())                    # empty outline
    pads.append(shapely.geometry.box(500, 500, 501, 501))      # catches nothing
    points = [shapely.geometry.Point(
        *(p.centroid.coords[0] if not p.is_empty else (0.0, 0.0)))
        for p in pads]
    # Several slices, so the chunk seams are exercised too.
    monkeypatch.setattr(S, "_PAD_BATCH", 128)

    batch = S._pad_members_batch(tree, pads)
    assert len(batch) == len(pads)
    assert sum(len(b) for b in batch) > 1000        # the test has teeth

    claimed_a = np.zeros(xy.shape[0], dtype=bool)
    claimed_b = np.zeros(xy.shape[0], dtype=bool)
    for pad, pt, sel in zip(pads, points, batch):
        if pad.is_empty:
            assert sel.size == 0
            continue
        ref = S._vertices_under_pad(tree, globals_arr, pad, pt, claimed_a)
        got = S._vertices_under_pad(tree, globals_arr, pad, pt, claimed_b,
                                    sel_local=sel)
        # Same vertices, same order (representative first).
        assert np.array_equal(ref, got)
        claimed_a[ref] = True
        claimed_b[got] = True


def _reference_power_density(xys, tris, vals, conductivity, *, relative=False):
    """Original masked thermal expression with an optional per-face voltage datum."""
    p0, p1, p2 = xys[tris[:, 0]], xys[tris[:, 1]], xys[tris[:, 2]]
    f0, f1, f2 = vals[tris[:, 0]], vals[tris[:, 1]], vals[tris[:, 2]]
    if relative:
        f0, f1, f2 = f0 - f2, f1 - f2, np.zeros_like(f2)
    y23 = p1[:, 1] - p2[:, 1]
    x32 = p2[:, 0] - p1[:, 0]
    y31 = p2[:, 1] - p0[:, 1]
    x13 = p0[:, 0] - p2[:, 0]
    y12 = p0[:, 1] - p1[:, 1]
    x21 = p1[:, 0] - p0[:, 0]
    D = y23 * (p0[:, 0] - p2[:, 0]) + x32 * (p0[:, 1] - p2[:, 1])
    Ex = np.zeros_like(D)
    Ey = np.zeros_like(D)
    nz = D != 0
    invD = np.zeros_like(D)
    invD[nz] = 1.0 / D[nz]
    Ex[nz] = (y23[nz] * f0[nz] + y31[nz] * f1[nz] + y12[nz] * f2[nz]) * invD[nz]
    Ey[nz] = (x32[nz] * f0[nz] + x13[nz] * f1[nz] + x21[nz] * f2[nz]) * invD[nz]
    return conductivity * (Ex * Ex + Ey * Ey)


def test_power_density_kernel_is_bit_identical(monkeypatch):
    rng = np.random.default_rng(3)
    n_v, n_t = 5_000, 20_000
    xys = rng.uniform(0, 50, size=(n_v, 2))
    tris = rng.integers(0, n_v, size=(n_t, 3)).astype(np.int32)
    tris[::500, 1] = tris[::500, 0]                 # degenerate triangles
    vals = rng.uniform(0, 1, size=n_v)
    heat = _reference_power_density(xys, tris, vals, 2030.0)
    conductance = np.full(n_t, 2030.0)
    assert np.array_equal(S.triangle_power_density(xys, tris, conductance, vals), heat)
    ref = _reference_power_density(xys, tris, vals, 2030.0, relative=True)
    assert (ref[::500] == 0).all()

    # One block, many blocks, and blocks on threads all agree to the bit.
    assert np.array_equal(S._power_density_kernel(xys, tris, vals, 2030.0), ref)
    monkeypatch.setattr(S, "_native", None)
    assert np.array_equal(S.triangle_power_density(xys, tris, conductance, vals), heat)
    monkeypatch.setattr(S, "_POWER_DENSITY_BLOCK", 1024)
    assert np.array_equal(S._power_density_kernel(xys, tris, vals, 2030.0), ref)
    monkeypatch.setattr(S, "_POWER_DENSITY_PARALLEL_MIN", 2048)
    assert np.array_equal(S._power_density_kernel(xys, tris, vals, 2030.0), ref)

    # A non-finite potential must not leak into a degenerate triangle.
    bad = vals.copy()
    bad[tris[0, 0]] = np.nan
    assert S._power_density_kernel(xys, tris, bad, 2030.0)[0] == 0.0
