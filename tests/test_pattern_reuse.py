"""Re-solving a matrix whose values change but whose sparsity pattern does not.

The electro-thermal loop re-assembles the same board with a new copper
conductance on every iteration. Two shortcuts make that cheap:

* ``_CscRefill`` sums the fixed COO positions straight into their CSC slots
  instead of sorting them again through ``coo_matrix(...).tocsc()``.
* ``_pardiso_solve_sym`` keeps PARDISO's ordering and symbolic analysis when
  the upper triangle's pattern is unchanged, and only refactorises the values
  (PARDISO phase 22).

These tests pin both against the full path they replace.
"""
from __future__ import annotations

import numpy as np
import pytest
import scipy.sparse

from pdnsolver import solver as S
from tests.test_electrothermal import _solve_strip


def _saddle_matrix(n: int, scale: np.ndarray | None = None,
                   extra: bool = False) -> scipy.sparse.csc_matrix:
    """A symmetric indefinite MNA-like matrix: a weighted path-graph
    Laplacian plus one Lagrange row/column (fixing node 0) with no diagonal
    entry, the structure that needs ``setdiag`` before PARDISO.
    ``scale`` sets the edge conductances; ``extra`` adds one edge, changing
    the pattern."""
    g = np.ones(n - 1) if scale is None else scale
    rows, cols, vals = [], [], []
    for k in range(n - 1):
        i, j = k, k + 1
        rows += [i, j, i, j]
        cols += [i, j, j, i]
        vals += [g[k], g[k], -g[k], -g[k]]
    if extra:
        i, j = 0, n - 1
        rows += [i, j, i, j]
        cols += [i, j, j, i]
        vals += [0.5, 0.5, -0.5, -0.5]
    lag = n
    rows += [0, lag]
    cols += [lag, 0]
    vals += [1.0, 1.0]
    return scipy.sparse.coo_matrix(
        (vals, (rows, cols)), shape=(n + 1, n + 1)).tocsc()


def _rhs(n: int) -> np.ndarray:
    r = np.zeros(n + 1)
    r[n - 1] = 1.0  # inject 1 A at the far end, fixed node 0 sinks it
    return r


@pytest.fixture
def pardiso_counts(monkeypatch):
    """Count full analyses (``factorize``) and numeric-only refactorisations
    made through the symmetric cache."""
    pypardiso = pytest.importorskip("pypardiso")
    if not S._HAVE_PARDISO:
        pytest.skip("PARDISO not available")
    S.free_pardiso_cache()
    counts = {"factorize": 0, "numeric": 0}
    orig_factorize = pypardiso.PyPardisoSolver.factorize
    orig_numeric = S._pardiso_refactor_numeric

    def factorize(self, A):
        counts["factorize"] += 1
        return orig_factorize(self, A)

    def numeric(solver, M):
        counts["numeric"] += 1
        return orig_numeric(solver, M)

    monkeypatch.setattr(pypardiso.PyPardisoSolver, "factorize", factorize)
    monkeypatch.setattr(S, "_pardiso_refactor_numeric", numeric)
    yield counts
    S.free_pardiso_cache()


def _fresh_solve(A: scipy.sparse.csc_matrix, r: np.ndarray) -> np.ndarray:
    """Analyse + factorise ``A`` from scratch, outside the cache."""
    import pypardiso
    M = scipy.sparse.triu(A, format="csr")
    M.setdiag(M.diagonal())
    M.sort_indices()
    ps = pypardiso.PyPardisoSolver(mtype=-2, size_limit_storage=0)
    try:
        ps.factorize(M)
        return ps.solve(M, r)
    finally:
        ps.free_memory(everything=True)


def test_new_values_on_same_pattern_refactorise_numerically(pardiso_counts):
    n = 400
    rng = np.random.default_rng(1)
    r = _rhs(n)
    S._pardiso_solve_sym(_saddle_matrix(n), r)
    assert pardiso_counts == {"factorize": 1, "numeric": 0}

    solved = []
    for _ in range(3):
        A = _saddle_matrix(n, scale=rng.uniform(0.5, 2.0, n - 1))
        solved.append((A, S._pardiso_solve_sym(A, r)))
    assert pardiso_counts == {"factorize": 1, "numeric": 3}

    for A, x in solved:
        np.testing.assert_allclose(A @ x, r, atol=1e-10)
        # The kept analysis depends only on the pattern, so the factor is the
        # same as a fresh one.
        np.testing.assert_array_equal(x, _fresh_solve(A, r))


def test_unchanged_matrix_still_skips_factorisation(pardiso_counts):
    n = 200
    A = _saddle_matrix(n, scale=np.linspace(1.0, 2.0, n - 1))
    S._pardiso_solve_sym(A, _rhs(n))
    S._pardiso_solve_sym(A, 2.0 * _rhs(n))
    assert pardiso_counts == {"factorize": 1, "numeric": 0}


def test_changed_pattern_is_analysed_afresh(pardiso_counts):
    n = 200
    r = _rhs(n)
    S._pardiso_solve_sym(_saddle_matrix(n), r)
    A = _saddle_matrix(n, extra=True)
    x = S._pardiso_solve_sym(A, r)
    np.testing.assert_allclose(A @ x, r, atol=1e-10)
    assert pardiso_counts == {"factorize": 2, "numeric": 0}


def test_failed_numeric_refactorisation_falls_back_to_full(
        pardiso_counts, monkeypatch):
    n = 200
    r = _rhs(n)
    S._pardiso_solve_sym(_saddle_matrix(n), r)

    def fail(solver, M):
        raise RuntimeError("simulated phase-22 failure")

    monkeypatch.setattr(S, "_pardiso_refactor_numeric", fail)
    A = _saddle_matrix(n, scale=np.full(n - 1, 3.0))
    x = S._pardiso_solve_sym(A, r)
    np.testing.assert_allclose(A @ x, r, atol=1e-10)
    assert pardiso_counts["factorize"] == 2


def test_csc_refill_matches_scipy_assembly():
    rng = np.random.default_rng(7)
    n, k = 300, 6000
    rows = rng.integers(0, n, k)
    cols = rng.integers(0, n, k)  # plenty of duplicate positions
    refill = S._CscRefill(rows, cols, n)
    for _ in range(3):
        vals = rng.normal(size=k)
        ref = scipy.sparse.coo_matrix((vals, (rows, cols)), shape=(n, n)).tocsc()
        got = refill.matrix(vals)
        np.testing.assert_array_equal(got.indptr, ref.indptr)
        np.testing.assert_array_equal(got.indices, ref.indices)
        np.testing.assert_allclose(got.data, ref.data, rtol=1e-13, atol=1e-13)


def test_electrothermal_loop_analyses_the_board_once(pardiso_counts):
    """Every iteration after the isothermal solve reuses its analysis."""
    cfg = S.ThermalConfig(enabled=True, heat_transfer_w_per_m2k=20.0,
                          max_iterations=40, tolerance_c=1e-4)
    sol, _ = _solve_strip(thermal=cfg)
    assert sol.solver_info.thermal_iterations > 1
    assert pardiso_counts["factorize"] == 1
    assert pardiso_counts["numeric"] == sol.solver_info.thermal_iterations


def test_thermal_weights_reuse_only_positions_with_mixed_layers_and_orphans():
    from types import SimpleNamespace

    xy = np.array([[1., 0.], [0., 0.], [3., 1.], [3., 2.], [6., 5.],
                   [6., 6.], [6., 7.], [7., 6.], [7., 7.]])
    tris = np.array([[0, 1, 2], [1, 2, 3], [5, 6, 7]], dtype=np.int32)
    cond = np.array([2., 4.])
    tc = cond[[0, 0, 1]]
    vc = np.repeat(cond, [5, 4])
    ref = S._unscaled_laplace(xy, tris, tc, vc, np.array([4, 8], dtype=np.int32))
    row, col = S._laplace_indices(ref)
    assembly = SimpleNamespace(
        vindex=SimpleNamespace(mesh_vertex_offsets=np.array([0, 5, 9])),
        mesh_rows=row, mesh_cols=col,
    )
    actual = S._laplace_geometry(assembly, xy, tris, tc, cond)
    for name in ("rows_off", "cols_off", "orphans", "vert_cond", "tri_cond", "w_off"):
        assert getattr(ref, name).tobytes() == getattr(actual, name).tobytes()
    assert np.shares_memory(row, actual.rows_off)
    assert np.shares_memory(col, actual.cols_off)
    new_cond = np.array([1.9, 1.8, 3.9])
    assert S._laplace_values(ref, new_cond).tobytes() == S._laplace_values(actual, new_cond).tobytes()
