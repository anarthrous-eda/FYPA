"""A near-singular system too large for SuperLU must not reach SuperLU.

On a 12.3 M-DOF board the unsymmetric PARDISO solve came back near-singular
and the ladder retried with SuperLU, whose factorisation could not fit in
31 GB: it printed "Not enough memory to perform factorization." and the solve
process died with an access violation, before the worst-residual diagnostic
or the best-effort answer. These tests shrink the size ceiling so a small
matrix stands in for the large one.
"""
from __future__ import annotations

import numpy as np
import pytest
import scipy.sparse
import scipy.sparse.linalg

from fypa.solve_subprocess import _describe_exitcode
from pdnsolver import solver as S


def _system(n: int = 50):
    A = (scipy.sparse.random(n, n, density=0.1, rng=np.random.default_rng(1),
                             format="csc") + scipy.sparse.eye(n) * 5.0).tocsc()
    return A, np.ones(n)


@pytest.fixture
def pardiso_returns_garbage(monkeypatch):
    """PARDISO 'present' but every solve misses tolerance, as a near-singular
    matrix makes it; SuperLU must not be called."""
    monkeypatch.setattr(S, "_HAVE_PARDISO", True)
    monkeypatch.setattr(S, "_configure_mkl_threads", lambda: None)
    monkeypatch.setattr(S, "_pardiso_solve_unsym",
                        lambda L, r: np.zeros(r.shape))

    def _no_superlu(*a, **k):
        raise AssertionError("SuperLU was tried on an over-size system")
    monkeypatch.setattr(scipy.sparse.linalg, "spsolve", _no_superlu)
    monkeypatch.setattr(S, "_SUPERLU_RETRY_MAX_DOF", 10)
    # Large enough that the iterative stage is skipped, as on a real board.
    monkeypatch.setattr(S, "_MINRES_MAX_DOF", 10)


def test_superlu_skipped_after_pardiso_on_large_system(pardiso_returns_garbage):
    A, r = _system()
    described = []
    v, method, _iters, res = S._solve_robust(
        A, r, symmetric=False,
        row_describer=lambda i: described.append(i) or f"row {i}")
    assert method == "direct-best-effort"
    assert res > 0
    # The near-singular diagnostic still ran.
    assert described


def test_superlu_still_tried_on_small_system(monkeypatch):
    monkeypatch.setattr(S, "_HAVE_PARDISO", True)
    monkeypatch.setattr(S, "_configure_mkl_threads", lambda: None)
    monkeypatch.setattr(S, "_pardiso_solve_unsym",
                        lambda L, r: np.zeros(L.shape[0]))
    A, r = _system()
    v, method, _iters, res = S._solve_robust(A, r, symmetric=False)
    assert method == "superlu"
    assert res < 1e-9


def test_access_violation_exit_code_is_explained():
    assert "0xC0000005" in _describe_exitcode(3221225477)
    assert "0xC0000005" in _describe_exitcode(-1073741819)
    assert _describe_exitcode(1) == "1"
    assert _describe_exitcode(None) == "None"


def test_fixes_tab_says_why_copper_fixes_are_missing():
    """A skipped sensitivity stage is explained, not called an old pickle."""
    pytest.importorskip("PySide6")
    from fypa.viewer.tabs.fixes import _FixesTabMixin

    class _Tab(_FixesTabMixin):
        def __init__(self, info):
            self.solution = type("Sol", (), {"sensitivity": {},
                                             "solver_info": info})()

        def _needs_solve_state(self, shows):
            return None

    reason = "the solve did not reach its accuracy tolerance"
    title, body, _ = _Tab({"sensitivity_skipped": reason}) \
        ._needs_fixes_state("copper fixes")
    assert title == "Copper fixes not ranked" and reason in body
    title, _, _ = _Tab({})._needs_fixes_state("copper fixes")
    assert title == "Run again to rank fixes"
