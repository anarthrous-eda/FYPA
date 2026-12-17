"""Protect the caller's warning policy when geometry and solves overlap."""
from concurrent.futures import ThreadPoolExecutor
from threading import Event, local
from types import SimpleNamespace
import warnings

import numpy as np
import pytest
import scipy.sparse as sp
import shapely

from fypa import altium_geometry as geometry
from pdnsolver import mesh
from pdnsolver import solver as S


def _region():
    points = tuple(SimpleNamespace(x=x, y=y) for x, y in [(0., 0.), (1., 0.), (0., 1.)])
    region = SimpleNamespace(outline=points, holes=(), layer_id=1)
    return geometry._region_polygon(region)


@pytest.mark.parametrize("first", ["polygon", "mesh", "upper", "direct", "adjoint"])
def test_interleaved_contexts_do_not_lose_solver_warnings(monkeypatch, first):
    # Python 3.12 saves one global filter list on entry to catch_warnings.
    # Force the sequence A enter, B enter, A exit, B exit. Wait only at the
    # underlying operations so a real concurrent call can reproduce the race.
    entered_a, entered_b, done_a = Event(), Event(), Event()
    state = local()

    def overlap():
        if getattr(state, "visited", False):
            return
        state.visited = True
        if state.second:
            warnings.warn("during overlap", S.SolverWarning)
            entered_b.set()
            assert done_a.wait(5)
        else:
            entered_a.set()
            assert entered_b.wait(5)

    raw = shapely.lib.is_valid

    def validity(value, **kw):
        overlap()
        return raw(value, **kw)

    setdiag = sp.csr_matrix.setdiag

    def diagonal(matrix, values, *args, **kwargs):
        overlap()
        return setdiag(matrix, values, *args, **kwargs)

    class Identity:
        def solve(self, rhs, **kw):
            overlap()
            return rhs.copy()

    matrix = sp.eye(3, format="csc")
    rhs = np.ones(3)
    monkeypatch.setattr(shapely.lib, "is_valid", validity)
    monkeypatch.setattr(sp.csr_matrix, "setdiag", diagonal)
    monkeypatch.setattr(S, "_native", None)
    monkeypatch.setattr(S, "_HAVE_PARDISO", True)
    monkeypatch.setattr(S, "_configure_mkl_threads", lambda: None)

    def worker_a():
        state.second = False
        try:
            if first == "polygon":
                assert _region().area == .5
            elif first == "mesh":
                result = mesh.repair_polygon_for_triangulation(shapely.box(0., 0., 1., 1.))
                assert result.area == 1.
            elif first == "upper":
                assert np.array_equal(S._pardiso_upper(matrix).diagonal(), rhs)
            elif first == "direct":
                out, method, *_ = S._solve_robust(matrix, rhs, forward_factor=Identity())
                assert method == "pardiso" and np.array_equal(out, rhs)
            else:
                out, ok = S._solve_transposed_multi(matrix, rhs[:, None], False, factor=Identity())
                assert ok and np.array_equal(out, rhs[:, None])
        finally:
            done_a.set()

    def worker_b():
        state.second = True
        assert entered_a.wait(5)
        assert _region().area == .5

    # This single outer recording context outlives both worker threads.
    with warnings.catch_warnings(record=True) as seen:
        warnings.simplefilter("always", S.SolverWarning)
        original = warnings.filters
        filters = list(original)
        handler = warnings.showwarning
        with ThreadPoolExecutor(max_workers=2) as pool:
            a, b = pool.submit(worker_a), pool.submit(worker_b)
            a.result(timeout=12)
            b.result(timeout=12)
        warnings.warn("after overlap", S.SolverWarning)
        assert warnings.filters is original and warnings.filters == filters
        assert warnings.showwarning is handler
        assert [str(m.message) for m in seen if m.category is S.SolverWarning] == [
            "during overlap", "after overlap"]


def test_validity_matches_geos_and_preserves_object_arrays(monkeypatch):
    from fypa._pour_repair import is_valid

    bow = shapely.Polygon([(0., 0.), (1., 1.), (1., 0.), (0., 1.)])
    ring = shapely.LinearRing([(0., 0.), (1., 0.), (0., 1.)])
    cases = [shapely.box(0., 0., 2., 2.), bow, ring, None, shapely.GeometryCollection(),
             shapely.LineString([(1., 2.), (1., 2.)]), shapely.Point(np.inf, 0.)]
    values = np.array(cases, dtype=object)
    expected = shapely.is_valid(values)
    original = warnings.filters
    real = shapely.lib.is_valid

    def check(geometry):
        if isinstance(geometry, np.ndarray):
            assert not geometry.flags.writeable
        assert warnings.filters is original
        return real(geometry)

    monkeypatch.setattr(shapely.lib, "is_valid", check)
    for value, wanted in zip(cases, expected, strict=True):
        assert is_valid(value) == wanted
    for before in (True, False):
        values.flags.writeable = before
        np.testing.assert_array_equal(is_valid(values), expected)
        assert values.flags.writeable is before

    def fail(geometry):
        assert not geometry.flags.writeable
        raise ValueError("GEOS error")

    values.flags.writeable = True
    monkeypatch.setattr(shapely.lib, "is_valid", fail)
    with pytest.raises(ValueError, match="GEOS error"):
        is_valid(values)
    assert values.flags.writeable and warnings.filters is original


def test_user_warning_policy_survives_fallback(monkeypatch):
    monkeypatch.setattr(S, "_HAVE_PARDISO", False)
    matrix = sp.csc_matrix(np.array([[1., 0.], [0., 0.]]))
    rhs = np.array([1., 0.])
    for policy in ["always", "error"]:
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter(policy, sp.linalg.MatrixRankWarning)
            original = warnings.filters
            output, _, _, norm = S._solve_robust(matrix, rhs, symmetric=True)
            assert norm < 1e-9
            np.testing.assert_allclose(matrix @ output, rhs)
            assert warnings.filters is original
            if policy == "always":
                assert any(m.category is sp.linalg.MatrixRankWarning for m in caught)
