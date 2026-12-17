"""The optional native acceleration must produce the NumPy results byte for byte."""
import numpy as np
import pytest

from pdnsolver import solver


def _require_kernel(name):
    native = pytest.importorskip("pdnsolver._native")
    if not hasattr(native, name):
        pytest.skip(f"installed extension predates {name}")
    return native


def test_native_laplacian_matches_numpy_block_order_and_diagonals(monkeypatch):
    native = _require_kernel("dc_laplacian")
    monkeypatch.setattr(solver, "_native", None)
    rng = np.random.default_rng(813)
    points = rng.normal(size=(2_000, 2))
    indices = rng.integers(0, 1_998, (25_000, 3), dtype=np.int32)
    indices[0] = [0, 0, 1]
    indices[1] = [1, 2, 3]
    points[1:4] = [[0, 0], [1, 0], [1, 1e-30]]
    tc = rng.uniform(0.25, 100.0, len(indices))
    vc = rng.uniform(1, 2, len(points))
    orphans = np.array([1998, 1999], dtype=np.int32)
    args = points, indices, tc, vc, orphans
    geom = solver._unscaled_laplace(*args)
    reference = *solver._laplace_indices(geom), solver._laplace_values(geom)
    actual = native.dc_laplacian(*args, solver._MAX_HALF_COT)
    for a, b in zip(actual, reference, strict=True):
        assert a.dtype == b.dtype and a.shape == b.shape
        assert a.tobytes() == b.tobytes()
    assert native.dc_laplacian(points, indices.astype(np.int64), tc, vc,
                               orphans, 1.0) is NotImplemented
    assert native.dc_laplacian(points, indices, tc, vc[:-1], orphans, 1.0) is NotImplemented
    assert native.dc_laplacian(points, indices[:0], tc[:0], vc, orphans, 1.0) is NotImplemented
    with pytest.raises(IndexError):
        native.dc_laplacian(points, indices, tc, vc, orphans + 5, 1.0)
    indices[-1, 1] = -1
    with pytest.raises(IndexError):
        native.dc_laplacian(*args, 1.0)


@pytest.mark.parametrize("contract", [False, True])
def test_direct_csc_matches_scipy_with_duplicate_stamps(contract):
    from scipy import sparse

    native = _require_kernel("assemble_csc")
    rng = np.random.default_rng(778)
    n = 89
    m = n // 3 if contract else n
    inv = np.arange(n, dtype=np.int32) % m if contract else None
    for entries in [0, 1, 31, 500, 50_000]:
        r, c = rng.integers(n, size=(2, entries), dtype=np.int32)
        v = rng.normal(size=entries)
        # Rounding-sensitive duplicates must reach SciPy in insertion order.
        v[::5] *= 1e15
        k = entries // 2
        buffers = native.assemble_csc(r[:k], c[:k], v[:k], r[k:], c[k:], v[k:], inv, n, m)
        got = sparse.csc_matrix(buffers, shape=(m, m))
        got.sum_duplicates()
        if inv is not None:
            r, c = inv[r], inv[c]
        ref = sparse.coo_matrix((v, (r, c)), shape=(m, m)).tocsc()
        for key in ("data", "indices", "indptr"):
            a, b = getattr(got, key), getattr(ref, key)
            assert a.dtype == b.dtype and a.tobytes() == b.tobytes()


def test_direct_csc_validates_input_and_rejects_invalid_remaps():
    native = _require_kernel("assemble_csc")
    r = np.array([0, 1], dtype=np.int32)
    v = np.ones(2)
    empty = r[:0], r[:0], v[:0]
    for bad in [np.array([-1, 0], dtype=np.int32), r + 1]:
        with pytest.raises(IndexError):
            native.assemble_csc(r, bad, v, *empty, None, 2, 2)
        with pytest.raises(IndexError):
            native.assemble_csc(*empty, bad, r, v, None, 2, 2)
        with pytest.raises(IndexError):
            native.assemble_csc(r, r, v, *empty, bad, 2, 2)
    for bad in [r.astype(np.int64), r[:1], r[::-1], [0, 1]]:
        assert native.assemble_csc(r, r, v, *empty, bad, 2, 2) is NotImplemented
    assert native.assemble_csc(r, r, v[:1], *empty, None, 2, 2) is NotImplemented
    assert native.assemble_csc(r, r, v, *empty, None, 2**31, 2**31) is NotImplemented


def test_hole_packing_preserves_python_double_bytes_and_rejects_mixed_records():
    native = _require_kernel("ring_coordinates")
    rings = [[], [[-0.0, 2.0]], [[1.0, -2.5], [1e-275, 1e275]]]
    data = native.ring_coordinates(rings)
    expected = np.asarray(rings[1] + rings[2], dtype=np.float64)
    assert data.dtype == expected.dtype and data.shape == expected.shape
    assert data.tobytes() == expected.tobytes()
    assert native.ring_coordinates([[]]).shape == (0, 2)
    for bad in [None, (), [None], [[None]], [[(0.0, 1.0)]],
                [[[1, 2.0]]], [[[1.0, "b"]]], [[[1.0]]], [[[1.0, 2.0, 3.0]]]]:
        assert native.ring_coordinates(bad) is NotImplemented


@pytest.mark.parametrize("index_dtype", [np.int32, np.int64])
def test_weights_cover_block_boundaries_clockwise_obtuse_and_degenerate(index_dtype, monkeypatch):
    rng = np.random.default_rng(77)
    xy = rng.normal(size=(17_000, 2))
    tris = rng.integers(0, len(xy), (65_539, 3), dtype=index_dtype)
    xy[:3] = [[0, 0], [1, 0], [1.01, 1e-10]]
    tris[:3] = [[0, 0, 1], [0, 1, 2], [2, 1, 0]]
    p, q, r = (xy[col] for col in tris.T)
    ref = np.repeat([
        solver._half_cotangent(q - p, r - p),
        solver._half_cotangent(r - q, p - q),
        solver._half_cotangent(p - r, q - r),
    ], 2, axis=0).ravel()
    assert ref.min() == -solver._MAX_HALF_COT and ref.max() == solver._MAX_HALF_COT
    assert solver._laplace_weights(xy, tris).tobytes() == ref.tobytes()
    monkeypatch.setattr(solver, "_native", None)
    assert solver._laplace_weights(xy, tris).tobytes() == ref.tobytes()


@pytest.mark.parametrize("index_dtype", [np.int32, np.int64])
def test_native_layout_and_index_checks(index_dtype, monkeypatch):
    native = pytest.importorskip("pdnsolver._native")
    xy = np.array([[0, 0], [1, 0], [0.5, 1]], dtype=np.float64)
    tris = np.array([[2, 0, 1], [0, 0, 0]], dtype=index_dtype)
    v = np.array([0.3, 0.4, 1.1])
    monkeypatch.setattr(solver, "_native", None)
    xy.flags.writeable = False
    expected = solver._power_density_kernel(xy, tris, v, 2000.0)
    assert native.power_density(xy, tris, v, 2000.0).tobytes() == expected.tobytes()
    assert native.cotangents(xy, tris[:0], 5e3).size == 0
    assert native.cotangents(xy[::-1], tris, 5e3) is NotImplemented
    assert native.cotangents(xy.astype(">f8"), tris, 5e3) is NotImplemented
    assert native.cotangents(xy, tris.ravel(), 5e3) is NotImplemented
    assert native.power_density(xy, tris, v[:2], 1.0) is NotImplemented
    assert native.power_density(xy, tris, v.astype("f4"), 1.0) is NotImplemented
    for bad in (-1, 3, np.iinfo(index_dtype).max):
        tris[0, 2] = bad
        with pytest.raises(IndexError):
            native.cotangents(xy, tris, 5e3)
        with pytest.raises(IndexError):
            native.power_density(xy, tris, v, 1.0)


def test_mesh_worker_import_keeps_linear_solver_lazy():
    import subprocess
    import sys

    # Uniform Triangle tasks in a fresh interpreter should reach the
    # mesher without importing MKL, the solver or SciPy's spatial stack.
    subprocess.run([sys.executable, "-c", """
import sys
import pdnsolver
from pdnsolver import mesh
assert pdnsolver.mesh is mesh and "solver" in dir(pdnsolver)
assert "pdnsolver.solver" not in sys.modules
assert "scipy.spatial" not in sys.modules
assert pdnsolver.solver.__name__ == "pdnsolver.solver"
from pdnsolver import solver
assert pdnsolver.solver is solver
"""], check=True)


def test_neighbour_hash_matches_scipy_for_seed_and_weld_chains(monkeypatch):
    from pdnsolver import mesh

    native = _require_kernel("nearby_xy")
    monkeypatch.setattr(mesh, "_nearby_xy", None)
    tol = mesh._MESH_VERTEX_SIMPLIFY_TOL_MM
    # An interior point can join two previous components, and the
    # neighbour of a discarded seed must still be discarded.
    ring = tol * np.array([[-0.25, 0], [1.5, 0], [0.6, 0], [25, 3]])
    chain = tol * np.array([[0, 0], [0.8, 0], [1.6, 0], [2.4, 0]])
    assert native.nearby_xy(ring, None, tol).tolist() == [0, 0, 0, 3]
    assert native.nearby_xy(ring[:0], chain, tol).tolist() == [True, False, False, False]
    assert native.nearby_xy(chain[:1], chain[1:], tol).tolist() == [False] * 3
    assert native.nearby_xy(ring[:0], None, tol) is None
    repeated = np.repeat(ring, [2048, 5, 3, 2], axis=0)
    expected = np.array([0] * 2056 + [2056, 2056])
    np.testing.assert_array_equal(native.nearby_xy(repeated, None, tol), expected)

    rng = np.random.default_rng(2991)
    for scale in (0.3, 5, 10, 100, 10_000):
        for i in range(10):
            points = rng.uniform(-1, 1, size=(80, 2)) * scale * tol
            points[4:6] = points[2]
            points[7] = points[3] + [tol, 0]
            # Coordinates of both signs and positions close to cell edges.
            x = (i - 5) * 8 * tol
            points[:2] = [[x - tol / 3, 0], [x + tol / 3, 0]]
            expected = mesh._boundary_representatives(points, tol)
            actual = native.nearby_xy(points, None, tol)
            np.testing.assert_array_equal(actual, expected)
            seeds = points[22:]
            mask = native.nearby_xy(points[:22], seeds, tol)
            assert mask.dtype == np.bool_
            assert seeds[mask].tobytes() == mesh._drop_seeds_on_vertices(
                seeds, points[:22]).tobytes()


def test_neighbour_hash_preserves_cutoff_and_declines_nonstandard_arrays():
    from pdnsolver import mesh

    native = _require_kernel("nearby_xy")
    tol = mesh._MESH_VERTEX_SIMPLIFY_TOL_MM
    edge = np.zeros((1, 2))
    for amount, kept in [(np.nextafter(tol, 0), False), (tol, False),
                         (np.nextafter(tol, np.inf), True)]:
        xy = np.array([[amount, 0.0]])
        assert native.nearby_xy(edge, xy, tol).tolist() == [kept]
    for bad in (np.zeros((5, 3)), np.zeros((4, 2))[::2], np.zeros(2),
                np.zeros((1, 2), dtype=np.float32),
                edge.astype(edge.dtype.newbyteorder("S")),
                np.array([[np.inf, 0.]]), np.array([[np.nan, 0.]]),
                np.array([[1e100, 0.]])):
        assert native.nearby_xy(bad, None, tol) is NotImplemented
        assert native.nearby_xy(edge, bad, tol) is NotImplemented
    for invalid in (0., -1., np.inf, np.nan, 1e-220):
        assert native.nearby_xy(edge, None, invalid) is NotImplemented


@pytest.mark.parametrize("indices", (np.int32, np.int64))
def test_thermal_heating_matches_numpy_for_per_triangle_conductance(monkeypatch, indices):
    native = _require_kernel("thermal_power")
    rng = np.random.default_rng(146)
    xy = rng.normal(size=(2100, 2))
    xy[:3] = [[1, 0], [1, 1e-18], [1+1e-13, 0]]
    tri = rng.integers(len(xy), size=(12002, 3), dtype=indices)
    tri[:2] = [[0, 1, 2], [1, 0, 1]]
    v = rng.normal(size=len(xy) + 21)  # extra circuit unknowns
    sigma = rng.uniform(0.1, 25.0, size=len(tri))
    actual = native.thermal_power(xy, tri, v, sigma)
    monkeypatch.setattr(solver, "_native", None)
    control = solver.triangle_power_density(xy, tri, sigma, v)
    assert actual.tobytes() == control.tobytes()
    assert native.thermal_power(xy, tri, v[:5], sigma) is NotImplemented
    assert native.thermal_power(xy, tri, v, sigma[:-1]) is NotImplemented
    assert native.thermal_power(xy, tri, v, sigma[::-1]) is NotImplemented
    tri[1, 1] = len(xy)
    with pytest.raises(IndexError):
        native.thermal_power(xy, tri, v, sigma)


def test_thermal_refill_reuses_only_matching_csc_positions(monkeypatch):
    from scipy import sparse

    native = _require_kernel("thermal_slots")
    rng = np.random.default_rng(1546)
    n = 120
    faces = 1957
    tri = rng.integers(n-2, size=(faces, 3), dtype=np.int32)
    xy = rng.normal(size=(n, 2))
    geom = solver._unscaled_laplace(xy, tri, np.ones(faces), rng.random(n),
                                    np.array([n-2, n-1], dtype=np.int32))
    row, col = solver._laplace_indices(geom)
    # Contract some vertices. Keep true orphans and duplicate stamps.
    fold = np.arange(n, dtype=np.int32)
    fold[14:30] = 6
    rows = np.concatenate((fold[row], np.array([3, 4, 4, 3], dtype=np.int32)))
    cols = np.concatenate((fold[col], np.array([4, 3, 3, 4], dtype=np.int32)))
    network = np.array([0., 3., -3., 0.])
    mat = sparse.coo_matrix((np.ones(len(rows)), (rows, cols)), (n, n)).tocsc()
    slots = native.thermal_slots(rows, cols, mat.indices, mat.indptr)
    assert slots is not NotImplemented
    with monkeypatch.context() as m:
        m.setattr(solver, "_native", None)
        legacy = solver._CscRefill(rows, cols, n)
    assert np.array_equal(slots, legacy._slot)
    new = solver._CscRefill(rows, cols, n, template=mat)
    assert new.indices.tobytes() == legacy.indices.tobytes()
    assert new.indptr.tobytes() == legacy.indptr.tobytes()
    original = mat.data.copy()
    for _ in range(5):
        sigma = rng.uniform(0.1, 5, size=faces)
        values = np.concatenate([solver._laplace_values(geom, sigma), network])
        expected = legacy.matrix(values)
        actual = new.thermal_matrix(geom, sigma, network)
        assert actual.data.tobytes() == expected.data.tobytes()
        assert actual.has_canonical_format
        raw = native.thermal_refill(slots, geom.rows_off, geom.w_off, sigma,
                                    geom.vert_cond[geom.orphans], network, n, mat.nnz)
        assert raw.tobytes() == expected.data.tobytes()
    assert mat.data.tobytes() == original.tobytes()
    for bad in (-1, mat.nnz, np.iinfo(np.int32).max):
        wrong = slots.copy()
        wrong[-1] = bad
        assert native.thermal_refill(wrong, geom.rows_off, geom.w_off, sigma,
                                     np.ones(2), network, n, mat.nnz) is NotImplemented
        indices = mat.indices.copy()
        indices[0] = bad
        assert native.thermal_slots(rows, cols, indices, mat.indptr) is NotImplemented
        offsets = mat.indptr.copy()
        offsets[1] = bad
        assert native.thermal_slots(rows, cols, mat.indices, offsets) is NotImplemented
    # Extra slots, missing slots and non-native buffers must fall back.
    assert native.thermal_slots(rows, cols[::-1], mat.indices, mat.indptr) is NotImplemented
    assert native.thermal_slots(rows[:-1], cols, mat.indices, mat.indptr) is NotImplemented
    extra = mat.tolil()
    extra[14, 14] = 1
    extra = extra.tocsc()
    assert native.thermal_slots(rows, cols, extra.indices, extra.indptr) is NotImplemented
    fallback = solver._CscRefill(rows, cols, n, template=extra)
    assert np.array_equal(fallback._slot, legacy._slot)
    assert fallback.indices.tobytes() == legacy.indices.tobytes()
    assert fallback.indptr.tobytes() == legacy.indptr.tobytes()
