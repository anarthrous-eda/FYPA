"""The optional CSC conversion must match the established SciPy path."""
from __future__ import annotations

from types import SimpleNamespace

import numpy as np
import pytest
import scipy.sparse as sp

from pdnsolver import solver as S


def _compare(A, monkeypatch):
    with monkeypatch.context() as m:
        m.setattr(S, "_native", None)
        expected = S._pardiso_upper(A)
    actual = S._pardiso_upper(A)
    assert actual.has_canonical_format
    assert actual.shape == A.shape
    for field in ("data", "indices", "indptr"):
        assert getattr(actual, field).tobytes() == getattr(expected, field).tobytes()


def test_missing_old_or_unsupported_native_kernel_falls_back(monkeypatch):
    A = sp.csc_matrix([[1., 0., 2.], [3., 0., 1.], [4., 2., 0.]])
    for ext in (None, SimpleNamespace(), SimpleNamespace(upper_csr=lambda *a: NotImplemented)):
        monkeypatch.setattr(S, "_native", ext)
        out = S._pardiso_upper(A)
        assert out.nnz == 5  # includes both missing diagonal zeros
        np.testing.assert_array_equal(out.toarray(), np.triu(A.toarray()))


@pytest.fixture
def upper():
    kernel = getattr(S._native, "upper_csr", None)
    if kernel is None:
        pytest.skip("Optional upper-triangle kernel not built")
    return kernel


def test_upper_matches_scipy_for_mixed_diagonals_and_asymmetric_data(upper, monkeypatch):
    rng = np.random.default_rng(1963)
    for n, density in [(0, 0.), (3, 0.), (5, 1.), (1500, .007)]:
        A = sp.random(n, n, density=density, format="csc", rng=rng)
        A.data[:] = rng.normal(size=A.nnz)
        assert upper(A.indptr, A.indices, A.data) is not NotImplemented
        _compare(A, monkeypatch)
    A = sp.csc_matrix(([-0., -0., 0.], [0, 0, 1], [0, 1, 3]), shape=(2, 2))
    _compare(A, monkeypatch)


def test_noncanonical_and_nonstandard_buffers_use_scipy(upper, monkeypatch):
    for rows in ([1, 0], [0, 0]):
        A = sp.csc_matrix(([1., 2.], rows, [0, 2, 2]), shape=(2, 2))
        assert upper(A.indptr, A.indices, A.data) is NotImplemented
        _compare(A, monkeypatch)
    A = sp.eye(8, format="csc")
    for data in (A.data.astype("f4"), np.ones(16)[::2], A.data.astype(">f8")):
        assert upper(A.indptr, A.indices, data) is NotImplemented
    assert upper(A.indptr.astype("i8"), A.indices, A.data) is NotImplemented


@pytest.mark.parametrize("p, i", [([], []), ([0, 1], [-1]), ([0, 1], [1]),
                                  ([0, 2, 1], [1]), ([0, -1, 0], [])])
def test_invalid_pointers_or_row_indices_are_rejected(upper, p, i):
    with pytest.raises(ValueError):
        upper(np.array(p, dtype="i4"), np.array(i, dtype="i4"), np.ones(len(i)))
