"""Regression guards for factor reuse, exact adjoints and their fallbacks.

A regulator board normally solves through its symmetric part (see
tests/test_low_rank.py). These tests pin the unsymmetric LU that remains the
fallback, so they switch that route off.
"""
from __future__ import annotations

from dataclasses import replace
import threading

import numpy as np
import pytest
import scipy.sparse as sp

from pdnsolver import problem as P
from pdnsolver import solver as S
from tests.test_sensitivity import _board


@pytest.fixture(autouse=True)
def clear_cache(monkeypatch):
    monkeypatch.setattr(S, "_LOW_RANK_MAX", 0)
    S.free_pardiso_cache()
    yield
    S.free_pardiso_cache()


def test_network_order_follows_terminals_across_rebuilds():
    for _ in range(8):
        a, b, c = P.NodeID(), P.NodeID(), P.NodeID()
        net = P.Network([], [P.Resistor(a, b, 2.0), P.Resistor(c, a, 1.0)])
        assert list(net.nodes.items()) == [(a, 0), (b, 1), (c, 2)]


def test_fingerprint_includes_single_entry_edits_in_large_matrix():
    # Odd entries were skipped by the old stride-2 sample.
    A = sp.eye(140_000, format="csc")
    key = S._csr_fingerprint(A)
    other = A.copy()
    other.data[71] = np.nextafter(1.0, 0.0)
    assert S._csr_fingerprint(other) != key
    other = A.copy()
    other.indices[71] = 72
    assert S._csr_fingerprint(other) != key


@pytest.mark.skipif(not S._HAVE_PARDISO, reason="PARDISO unavailable")
def test_transpose_of_held_forward_factor_matches_independent_factors():
    rng = np.random.default_rng(480)
    n = 180
    A = (sp.random(n, n, density=0.06, rng=rng) + sp.eye(n) * 8).tocsr()
    held = S._HeldUnsymFactor(A)
    try:
        r = rng.normal(size=n)
        x = held.solve(r)
        np.testing.assert_allclose(A @ x, r, atol=1e-12)
        for width in (1, 2, 16):
            G = rng.normal(size=(n, width))
            lam = held.solve(G, transpose=True)
            ref = S._pardiso_solve_unsym(A.T, G)
            err = np.linalg.norm(lam - ref, axis=0) / np.linalg.norm(ref, axis=0)
            assert np.all(err < 1e-10)
            np.testing.assert_allclose(A.T @ lam, G, atol=1e-12)
        # The temporary transpose flag must not leak into a normal solve.
        np.testing.assert_allclose(held.solve(r), x, atol=1e-12)
    finally:
        held.free()


@pytest.mark.skipif(not S._HAVE_PARDISO, reason="PARDISO unavailable")
def test_regulator_thermal_adjoints_use_final_matrix(monkeypatch):
    board, _ = _board(regulator=True)
    thermal = S.ThermalConfig(enabled=True, heat_transfer_w_per_m2k=1e4,
                              tolerance_c=300.)
    forwards, checked = [], []
    original_forward = S._solve_robust
    original_adjoint = S._solve_transposed_multi

    def forward(A, b, *args, **kwargs):
        forwards.append(A.copy())
        return original_forward(A, b, *args, **kwargs)

    def adjoint(A, G, *args, **kwargs):
        lam, verified = original_adjoint(A, G, *args, **kwargs)
        np.testing.assert_allclose(forwards[-1].T @ lam, G, atol=1e-10)
        checked.append(G.shape[1])
        return lam, verified

    monkeypatch.setattr(S, "_ADJOINT_BATCH", 1)
    monkeypatch.setattr(S, "_solve_robust", forward)
    monkeypatch.setattr(S, "_solve_transposed_multi", adjoint)
    sol = S.solve(board, thermal=thermal)
    assert sol.solver_info.thermal_iterations == 1
    assert len(forwards) == 2
    assert (forwards[0] != forwards[1]).nnz > 0
    assert checked == [1, 1]


@pytest.mark.skipif(not S._HAVE_PARDISO, reason="PARDISO unavailable")
def test_forward_factor_released_if_adjoint_stage_aborts(monkeypatch):
    board, _ = _board(regulator=True)
    opened = []

    def abort(*args, factor, **kwargs):
        assert factor._solver is not None
        opened.append(factor)
        raise RuntimeError("adjoint stage aborted")

    monkeypatch.setattr(S, "_solve_transposed_multi", abort)
    with pytest.raises(RuntimeError, match="stage aborted"):
        S.solve(board)
    assert len(opened) == 1
    assert opened[0]._solver is None
    assert S._unsym_cache is None
    assert S._adjoint_cache is None


def test_failed_transpose_restores_phase_and_direction():
    class Solver:
        def _check_b(self, A, rhs):
            return rhs

        def set_phase(self, phase):
            self.phase = phase

        def set_iparm(self, idx, value):
            assert idx == 12
            self.direction = value

        def _call_pardiso(self, A, b):
            assert (self.phase, self.direction) == (33, 2)
            raise RuntimeError("transpose failed")

    solver = Solver()
    with pytest.raises(RuntimeError, match="transpose failed"):
        S._solve_factored(solver, sp.eye(2, format="csr"), np.ones(2),
                          transpose=True)
    assert (solver.phase, solver.direction) == (13, 0)


@pytest.mark.parametrize("failure", ["exception", "residual"])
def test_rejected_forward_factor_released_before_retry(monkeypatch, failure):
    A = sp.csc_matrix([[3., 1.], [0., 5.]])
    r = np.array([5., 10.])
    calls = []

    class Factor(S._HeldUnsymFactor):
        def solve(self, B, *, transpose=False):
            if failure == "exception":
                raise RuntimeError("failed")
            return np.zeros_like(B)

        def free(self):
            calls.append("release")

    def recover(matrix, rhs):
        calls.append("retry")
        return np.linalg.solve(matrix.toarray(), rhs)

    monkeypatch.setattr(S, "_HAVE_PARDISO", True)
    monkeypatch.setattr(S, "_configure_mkl_threads", lambda: None)
    monkeypatch.setattr(sp.linalg, "spsolve", recover)
    x, method, *_ = S._solve_robust(A, r, forward_factor=Factor(A.tocsr()))
    np.testing.assert_allclose(A @ x, r)
    assert method == "superlu"
    assert calls == ["release", "retry"]


@pytest.mark.parametrize("bad", [float("nan"), 0.0])
def test_nonfinite_or_failed_transpose_column_retried_and_not_cached(monkeypatch, bad):
    A = sp.csc_matrix([[3., 1.], [0., 5.]])
    G = np.array([[3., 6.], [1., 12.]])
    calls = []

    class Factor(S._HeldUnsymFactor):
        def solve(self, B, *, transpose=False):
            assert transpose
            lam = np.linalg.solve(A.T.toarray(), B)
            lam[:, 1] = bad
            return lam

        def free(self):
            calls.append("release")

    def recover(matrix, rhs, **kwargs):
        assert matrix.format == "csc"
        np.testing.assert_array_equal(rhs, G[:, 1])
        calls.append("retry")
        return np.linalg.solve(matrix.toarray(), rhs), "superlu", 1, 0.

    monkeypatch.setattr(S, "_solve_robust", recover)
    result, verified = S._solve_transposed_multi(
        A, G, False, factor=Factor(A.tocsr()), transpose_factor=True)
    np.testing.assert_allclose(A.T @ result, G)
    assert calls == ["release", "retry"]
    assert not verified
    assert S._adjoint_cache is None


def test_pardiso_capacity_includes_one_based_end_pointer():
    from types import SimpleNamespace

    limit = 2**31 - 1
    S._check_pardiso_size(SimpleNamespace(shape=(limit, limit), nnz=limit - 1))
    for n, nnz in [(100_000, limit), (limit + 1, 1)]:
        with pytest.raises(OverflowError):
            S._check_pardiso_size(SimpleNamespace(shape=(n, n), nnz=nnz))


def test_symmetric_adjoint_checks_the_actual_transpose(monkeypatch):
    from scipy import sparse

    # Simulate a matrix incorrectly classified as symmetric so the
    # difference is large enough to provoke the recovery ladder.
    matrix = sparse.csc_matrix([[2.0, 1.0], [0.0, 1.0]])
    rhs = np.array([[1.0], [0.0]])
    monkeypatch.setattr(S, "_HAVE_PARDISO", True)
    monkeypatch.setattr(S, "_configure_mkl_threads", lambda: None)
    monkeypatch.setattr(S, "_pardiso_solve_sym", lambda a, g: np.linalg.solve(a.toarray(), g))

    def recover(a, g, **kwargs):
        np.testing.assert_array_equal(a.toarray(), matrix.toarray().T)
        return np.linalg.solve(a.toarray(), g), "superlu", 1, 0.0

    monkeypatch.setattr(S, "_solve_robust", recover)
    result, verified = S._solve_transposed_multi(matrix, rhs, True)
    assert not verified
    np.testing.assert_allclose(matrix.T @ result, rhs)


def _columns(*pairs):
    return tuple(((f, 1.), (t, -1.)) for f, t in pairs)


def test_adjoint_rhs_is_column_major_and_residual_leaves_inputs_intact(monkeypatch):
    # Include a zero column, as when both terminals contract to one vertex.
    expected = np.array([[1., 0., 0.], [-1., 0., 1.], [0., 0., -1.]])
    answers = []

    def solve(A, G):
        assert G.flags.f_contiguous
        np.testing.assert_array_equal(G, expected)
        lam = G.copy()
        answers.extend((G, lam))
        return lam

    monkeypatch.setattr(S, "_HAVE_PARDISO", True)
    monkeypatch.setattr(S, "_configure_mkl_threads", lambda: None)
    monkeypatch.setattr(S, "_pardiso_solve_sym", solve)
    columns = _columns((0, 1), (1, 1), (1, 2))
    fields = S._adjoint_fields(sp.eye(3, format="csc"), columns, True, None, np.array([0, 3]))
    assert len(answers) == 2
    for a in answers:
        np.testing.assert_array_equal(a, expected)
    for (delta, mean), col in zip(fields, expected.T, strict=True):
        np.testing.assert_array_equal(delta[0] + mean[0], col)


def test_adjoint_cache_is_bounded_private_and_depends_on_all_inputs(monkeypatch):
    monkeypatch.setattr(S, "_HAVE_PARDISO", False)
    A = sp.csc_matrix([[3., 1.], [0., 5.]])
    pairs = ((0, 1), (1, 0))
    inverse = np.array([0, 1, 0, 1, 0])
    offsets = np.array([0, 2, 2, 5])
    calls = []
    splu = sp.linalg.splu

    def count(matrix):
        calls.append(1)
        return splu(matrix)

    monkeypatch.setattr(sp.linalg, "splu", count)

    def check():
        fields = S._adjoint_fields(A, _columns(*pairs), False, inverse, offsets, cache=True)
        for (rf, rt), (delta, means) in zip(pairs, fields, strict=True):
            rhs = np.zeros(A.shape[0])
            rhs[rf] += 1.
            rhs[rt] -= 1.
            full = np.linalg.solve(A.T.toarray(), rhs)[inverse]
            assert all(not d.flags.writeable for d in delta)
            assert not means.flags.writeable
            np.testing.assert_allclose(
                np.concatenate(delta) + np.repeat(means, np.diff(offsets)), full, atol=1e-7)
        return sum(means.nbytes + sum(d.nbytes + S._ADJOINT_MESH_OVERHEAD for d in delta)
                   for delta, means in fields)

    check()
    check()
    check()
    assert len(calls) == 1
    A.data[1] += 0.3
    check()
    pairs = ((0, 0), (1, 0))
    check()
    pairs = pairs[::-1]
    check()
    inverse[0] = 1
    check()
    offsets[1:3] = 3
    size = check()
    check()
    assert len(calls) == 6
    S.free_pardiso_cache()
    assert S._adjoint_cache is None
    monkeypatch.setattr(S, "_ADJOINT_CACHE_BYTES", size - 1)
    check()
    check()
    assert len(calls) == 8
    assert S._adjoint_cache is None


@pytest.mark.parametrize("available, retained", [
    (0, False), ((2 << 30) - 1, False), (2 << 30, True),
])
def test_large_field_cache_requires_free_ram_and_drops_stale_entries(
        monkeypatch, available, retained):
    # Two float32 deltas and one double mean model the large-entry threshold
    # without allocating hundreds of MiB in a unit test.
    size = 16 + S._ADJOINT_MESH_OVERHEAD
    monkeypatch.setattr(S, "_ADJOINT_SMALL_BYTES", size - 1)
    monkeypatch.setattr(S, "_ADJOINT_CACHE_BYTES", size)
    monkeypatch.setattr(S, "_available_memory", lambda: available)
    matrix = sp.eye(2, format="csc")
    offsets = np.array([0, 2])

    def solve(A, G, *args, **kwargs):
        assert S._adjoint_cache is None
        return G, True

    monkeypatch.setattr(S, "_solve_transposed_multi", solve)
    fields = S._adjoint_fields(matrix, _columns((0, 1)), True, None, offsets, cache=True)
    assert (S._adjoint_cache is not None) is retained
    monkeypatch.setattr(S, "_available_memory", lambda: 0)
    again = S._adjoint_fields(matrix, _columns((0, 1)), True, None, offsets, cache=True)
    assert (again is fields) is retained
    assert S._adjoint_cache is None  # The last hit retires under memory pressure.
    # A different key must release a stale entry before entering the solver.
    monkeypatch.setattr(S, "_available_memory", lambda: 2 << 30)
    S._adjoint_fields(matrix, _columns((0, 1)), True, None, offsets, cache=True)
    assert S._adjoint_cache is not None
    monkeypatch.setattr(S, "_available_memory", lambda: 0)
    reversed_fields = S._adjoint_fields(matrix, _columns((1, 0)), True, None, offsets, cache=True)
    np.testing.assert_array_equal(reversed_fields[0][0][0], -fields[0][0][0])
    assert S._adjoint_cache is None


def test_adjoint_cache_separates_trimmed_and_full_fields():
    matrix = sp.eye(4, format="csc")
    offsets = np.array([0, 2, 2, 4])

    def solve(trim):
        return S._adjoint_fields(matrix, _columns((0, 1)), True, None, offsets,
                                 trim=trim, cache=True)

    full = solve(False)
    assert all(d is not None for d in full[0][0])
    trimmed = solve(True)
    assert trimmed is solve(True)
    np.testing.assert_array_equal(trimmed[0][0][0], full[0][0][0])
    assert trimmed[0][0][1:] == [None, None]
    assert all(d is not None for d in solve(False)[0][0])


@pytest.mark.skipif(not S._HAVE_PARDISO, reason="PARDISO unavailable")
@pytest.mark.parametrize("regulator", [False, True])
def test_rail_adjoint_cache_tracks_relative_currents(monkeypatch, regulator):
    from pdnsolver.sensitivity import mesh_adjoint

    monkeypatch.setattr(S, "_available_memory", lambda: 8 << 30)
    board, _ = _board(regulator=regulator)
    board = replace(board, sensitivity_groups=(("rail:R", ("U1", "U2")),))
    calls = []
    solve = S._solve_transposed_multi

    def track(A, G, *args, **kwargs):
        calls.append(G.copy())
        return solve(A, G, *args, **kwargs)

    def edit(a, b):
        targets = [(key, replace(elem, current=current))
                   for (key, elem), current in zip(board.sensitivity_targets, (a, b), strict=True)]
        by_id = {id(old): new for (_, old), (_, new) in
                 zip(board.sensitivity_targets, targets, strict=True)}
        return replace(board, sensitivity_targets=tuple(targets), networks=[
            P.Network(n.connections, [by_id.get(id(e), e) for e in n.elements])
            for n in board.networks])

    monkeypatch.setattr(S, "_solve_transposed_multi", track)
    S.solve(edit(3., 1.))
    changed = S.solve(edit(1., 3.))
    assert len(calls) == 2
    assert calls[0].shape[1] == calls[1].shape[1] == 1
    assert not np.array_equal(calls[0], calls[1])
    for layer in changed.layer_solutions:
        for d, other in zip(layer.adjoints["U1"], layer.adjoints["U2"], strict=True):
            assert d is other
            if d is not None:
                d.fill(100.)  # Mutating a result must leave the cache intact.

    scaled = edit(2., 6.)
    warm = S.solve(scaled)
    assert len(calls) == 2  # The ratio stayed the same.
    assert warm.sensitivity["U2"]["current_a"] == 6.
    S.free_pardiso_cache()
    fresh = S.solve(scaled)
    assert len(calls) == 3
    for x, y in zip(warm.layer_solutions, fresh.layer_solutions, strict=True):
        for mi in range(len(x.meshes)):
            np.testing.assert_allclose(mesh_adjoint(x, "U1", mi),
                                       mesh_adjoint(y, "U1", mi), atol=1e-12)


@pytest.mark.parametrize("cancel", [False, True])
def test_retried_or_cancelled_adjoints_do_not_publish_fields(monkeypatch, cancel):
    def solve(A, G, *args, **kwargs):
        if cancel:
            S.free_pardiso_cache()
        return G, cancel  # Either unverified, or verified after cancellation.

    monkeypatch.setattr(S, "_solve_transposed_multi", solve)
    S._adjoint_fields(sp.eye(2, format="csc"), _columns((0, 1)), True, None,
                      np.array([0, 2]), cache=True)
    assert S._adjoint_cache is None


@pytest.mark.skipif(not S._HAVE_PARDISO, reason="PARDISO unavailable")
@pytest.mark.parametrize("regulator", [False, True])
def test_rhs_edit_reuses_adjoints_but_recomputes_objectives(regulator, caplog, monkeypatch):
    monkeypatch.setattr(S, "_available_memory", lambda: 8 << 30)
    board, _ = _board(regulator=regulator)
    original = S.solve(board)
    key, sink = board.sensitivity_targets[0]
    for layer in original.layer_solutions:
        for delta in layer.adjoints[key]:
            if delta is not None:
                delta.fill(100.)
        layer.adjoint_offsets[key][:] = [-123.] * len(layer.adjoint_offsets[key])
    changed = replace(sink, current=sink.current * 1.25)
    edited = replace(
        board,
        networks=[P.Network(n.connections, [changed if e is sink else e for e in n.elements])
                  for n in board.networks],
        sensitivity_targets=((key, changed), *board.sensitivity_targets[1:]),
    )
    with caplog.at_level("INFO", logger="pdnsolver.solver"):
        warm = S.solve(edited)
    assert "Reusing verified adjoints" in caplog.text
    if regulator:
        assert "Reusing unsymmetric PARDISO factors" in caplog.text
    assert warm.sensitivity[key]["current_a"] == changed.current
    assert warm.sensitivity[key]["objective_v"] != original.sensitivity[key]["objective_v"]
    S.free_pardiso_cache()
    fresh = S.solve(edited)
    for x, y in zip(warm.layer_solutions, fresh.layer_solutions, strict=True):
        for a, b in zip(x.adjoints[key], y.adjoints[key], strict=True):
            np.testing.assert_array_equal(a, b)
        np.testing.assert_allclose(x.adjoint_offsets[key], y.adjoint_offsets[key], atol=1e-12)
    assert warm.sensitivity[key]["objective_v"] == pytest.approx(
        fresh.sensitivity[key]["objective_v"], rel=1e-12)


@pytest.mark.skipif(not S._HAVE_PARDISO, reason="PARDISO unavailable")
def test_lu_evicted_on_value_change_and_on_switch_to_symmetric_or_thermal(monkeypatch):
    monkeypatch.setattr(S, "_available_memory", lambda: 8 << 30)
    board, _ = _board(regulator=True)
    S.solve(board)
    first = S._unsym_cache
    assert first is not None
    key, native = first.fingerprint, first._solver
    edited, _ = _board(regulator=True, via_r=.0021)
    S.solve(edited)
    # New values on the same pattern keep the analysis: the same native
    # solver, refactorised, under the new matrix's key.
    second = S._unsym_cache
    assert second is first and second._solver is native
    assert second.fingerprint != key

    S.solve(_board(regulator=False)[0])
    assert second._solver is None
    assert S._unsym_cache is None and S._sym_solver is not None
    S.solve(replace(board, sensitivity_targets=()))
    third = S._unsym_cache
    assert third is not None and S._sym_solver is None
    S.solve(board, thermal=S.ThermalConfig(
        enabled=True, heat_transfer_w_per_m2k=1e4, tolerance_c=300.))
    assert third._solver is None
    assert S._unsym_cache is None and S._sym_solver is None


@pytest.mark.parametrize("limit, available", [(1, 8 << 30), (1 << 30, 1 << 30)])
@pytest.mark.skipif(not S._HAVE_PARDISO, reason="PARDISO unavailable")
def test_large_lu_or_low_memory_disables_retention(monkeypatch, limit, available):
    monkeypatch.setattr(S, "_UNSYM_CACHE_BYTES", limit)
    monkeypatch.setattr(S, "_available_memory", lambda: available)
    sol = S.solve(_board(regulator=True)[0])
    assert sol.solver_info.method == "pardiso"
    assert len(sol.sensitivity) == 2
    assert S._unsym_cache is None


@pytest.mark.parametrize("estimate_mib, available, keep", [
    (1023, 4 << 30, True),
    (1024, (8 << 30) - 1, False),  # CSR bytes take this above the 1 GiB tier.
    (1024, 8 << 30, True),
    (2047, 8 << 30, True),
    (2048, 32 << 30, False),
])
def test_large_lu_has_a_hard_cap_and_requires_8_gib_free(
        monkeypatch, estimate_mib, available, keep):
    monkeypatch.setattr(S, "_available_memory", lambda: available)
    releases = []

    class Native:
        iparm = np.zeros(64, dtype=np.int32)

        def free_memory(self, *, everything):
            releases.append(everything)

    # Model the actual KiB counters without allocating a large matrix.
    Native.iparm[15:17] = [1, estimate_mib * 1024 - 1]
    held = S._take_forward_factor(sp.eye(4, format="csc"))
    held._solver = Native()
    try:
        assert S._cache_forward_factor(held) is keep
        assert (S._unsym_cache is held) is keep
    finally:
        S.free_pardiso_cache()
        held.free()
    assert releases == [True]


@pytest.mark.skipif(not S._HAVE_PARDISO, reason="PARDISO unavailable")
def test_already_held_lu_serves_last_hit_when_free_ram_drops(monkeypatch, caplog):
    # Exercise the large-factor policy on a small real regulator circuit.
    monkeypatch.setattr(S, "_UNSYM_SMALL_BYTES", 1)
    monkeypatch.setattr(S, "_available_memory", lambda: 8 << 30)
    board, _ = _board(regulator=True)
    original = S.solve(board)
    held = S._unsym_cache
    assert held is not None
    monkeypatch.setattr(S, "_available_memory", lambda: 1 << 30)
    with caplog.at_level("INFO", logger="pdnsolver.solver"):
        warm = S.solve(board)
    assert "Reusing unsymmetric PARDISO factors" in caplog.text
    assert held._solver is None and S._unsym_cache is None
    assert original.sensitivity == warm.sensitivity


def test_cancelled_or_unmeasured_lu_cannot_be_published(monkeypatch):
    monkeypatch.setattr(S, "_available_memory", lambda: 8 << 30)
    releases = []

    class Native:
        iparm = np.zeros(64, dtype=np.int32)

        def free_memory(self, *, everything):
            releases.append(everything)

    factor = S._take_forward_factor(sp.eye(4, format="csc"))
    factor._solver = Native()
    try:
        assert not S._cache_forward_factor(factor)  # size unknown
        Native.iparm[15:17] = [12, 34]
        assert S._cache_forward_factor(factor)
        borrowed = S._take_forward_factor(sp.eye(4, format="csc"))
        assert borrowed is factor
        assert S._unsym_cache is None
        S.free_pardiso_cache()
        assert not S._cache_forward_factor(borrowed)  # cancelled while in use
        assert not releases
    finally:
        factor.free()
    assert releases == [True]


def test_hard_cancel_discards_lu_without_calling_into_killed_native_solver(monkeypatch):
    class Unsafe:
        def free(self):
            pytest.fail("a hard cancel must never enter the native solver")

    old = threading.Lock()
    monkeypatch.setattr(S, "_sym_solver_lock", old)
    monkeypatch.setattr(S, "_unsym_cache", Unsafe())
    monkeypatch.setattr(S, "_adjoint_cache", ((), ()))
    with old:
        S.force_reset_caches_after_terminate()
    assert S._unsym_cache is None
    assert S._adjoint_cache is None
    assert S._sym_solver_lock is not old


@pytest.fixture
def unsym_phases(monkeypatch):
    """Phases of every unsymmetric PARDISO call, releases left out."""
    import pypardiso

    seen = []
    call = pypardiso.PyPardisoSolver._call_pardiso

    def record(self, A, b):
        if self.phase != -1:
            assert self.mtype == 11
            seen.append(self.phase)
        return call(self, A, b)

    monkeypatch.setattr(pypardiso.PyPardisoSolver, "_call_pardiso", record)
    return seen


@pytest.mark.skipif(not S._HAVE_PARDISO, reason="PARDISO unavailable")
def test_value_edit_refactorises_the_lu_numerically(monkeypatch, unsym_phases, caplog):
    monkeypatch.setattr(S, "_available_memory", lambda: 8 << 30)
    S.solve(_board(regulator=True)[0])
    assert unsym_phases[0] == 13 and set(unsym_phases[1:]) == {33}
    del unsym_phases[:]
    edited, _ = _board(regulator=True, via_r=.0021)
    with caplog.at_level("INFO", logger="pdnsolver.solver"):
        warm = S.solve(edited)
    assert "Reusing the unsymmetric PARDISO analysis for new values" in caplog.text
    assert unsym_phases[0] == 22 and set(unsym_phases[1:]) == {33}
    assert warm.solver_info.method == "pardiso"
    S.free_pardiso_cache()
    fresh = S.solve(edited)
    for key in fresh.sensitivity:
        assert warm.sensitivity[key]["objective_v"] == pytest.approx(
            fresh.sensitivity[key]["objective_v"], rel=1e-11)
    for x, y in zip(warm.layer_solutions, fresh.layer_solutions, strict=True):
        for a, b in zip(x.potentials, y.potentials, strict=True):
            np.testing.assert_allclose(a.values, b.values, rtol=0, atol=1e-11)


@pytest.mark.skipif(not S._HAVE_PARDISO, reason="PARDISO unavailable")
def test_changed_pattern_gets_a_fresh_lu():
    rng = np.random.default_rng(7)
    n = 120
    A = (sp.random(n, n, density=0.05, rng=rng) + sp.eye(n) * 6).tocsr()
    A.sort_indices()
    held = S._HeldUnsymFactor(A)
    try:
        r = rng.normal(size=n)
        held.solve(r)
        other = (A + sp.csr_matrix(([0.5], ([0], [n - 1])), shape=(n, n))).tocsr()
        other.sort_indices()
        assert other.nnz != A.nnz or not np.array_equal(other.indices, A.indices)
        assert not held.refactor(other)
        assert held.A is A and not held.refactored
        scaled = A * 1.5
        scaled.sort_indices()
        assert held.refactor(scaled) and held.refactored
        np.testing.assert_allclose(scaled @ held.solve(r), r, atol=1e-11)
        held.free()
        assert not held.refactored and not held.refactor(scaled)
    finally:
        held.free()


@pytest.mark.skipif(not S._HAVE_PARDISO, reason="PARDISO unavailable")
def test_refactored_lu_that_misses_tolerance_is_analysed_afresh(monkeypatch, caplog):
    """Scaling and matching stay from the old values. If that costs the
    tolerance, the same matrix is analysed again before anything slower."""
    rng = np.random.default_rng(9)
    n = 150
    A = (sp.random(n, n, density=0.05, rng=rng) + sp.eye(n) * 7).tocsr()
    A.sort_indices()
    r = rng.normal(size=n)
    held = S._HeldUnsymFactor(A)
    try:
        held.solve(r)
        B = (A * 2.0).tocsr()
        B.sort_indices()
        assert held.refactor(B)
        solve = held.solve
        calls = []

        def first_is_wrong(rhs, **kwargs):
            calls.append(held.refactored)
            x = solve(rhs, **kwargs)
            return x * 1.5 if len(calls) == 1 else x

        monkeypatch.setattr(held, "solve", first_is_wrong)
        with caplog.at_level("WARNING", logger="pdnsolver.solver"):
            x, method, _, norm = S._solve_robust(B.tocsc(), r, forward_factor=held)
        # The stale factor, then a fresh analysis of the same matrix.
        assert calls == [True, False]
        assert method == "pardiso" and norm < 1e-9
        np.testing.assert_allclose(B @ x, r, atol=1e-10)
        assert held._solver is not None and not held.refactored
    finally:
        held.free()


@pytest.mark.skipif(not S._HAVE_PARDISO, reason="PARDISO unavailable")
def test_thermal_loop_keeps_one_lu_analysis_and_transposes_it(unsym_phases):
    board, _ = _board(regulator=True)
    thermal = S.ThermalConfig(enabled=True, heat_transfer_w_per_m2k=1e4,
                              max_iterations=4, tolerance_c=1e-6)
    with pytest.warns(S.SolverWarning, match="did not converge"):
        sol = S.solve(board, thermal=thermal)
    assert sol.solver_info.thermal_iterations == 4
    assert sol.solver_info.method == "pardiso"
    # The isothermal solve, the first iterate, then numeric refactorisations.
    # The last iterate's factor also serves the transposed adjoints.
    assert unsym_phases.count(13) == 2
    assert unsym_phases.count(22) == 3
    assert unsym_phases[-2:] == [33, 33]
    assert S._unsym_cache is None
