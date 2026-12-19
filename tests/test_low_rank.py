"""Unsymmetric systems solved through their symmetric part.

A regulator's input draw and a remote-sensed source's constraint row are the
only unsymmetric stamps. ``solve`` keeps each out of the matrix as one
rank-one term, factorises the symmetric rest and corrects the solution (the
Woodbury identity, :class:`pdnsolver.solver._LowRank`). These tests pin that
route against the unsymmetric LU it replaces, and its fallbacks to it.
"""
from __future__ import annotations

import dataclasses

import numpy as np
import pytest
from shapely.geometry import MultiPolygon, box

from pdnsolver import problem as P
from pdnsolver import solver as S
from tests.test_sensitivity import _CU, _pad

pytestmark = pytest.mark.skipif(not S._HAVE_PARDISO, reason="PARDISO unavailable")


@pytest.fixture(autouse=True)
def clear_cache():
    S.free_pardiso_cache()
    S.free_mesh_assembly_cache()
    yield
    S.free_pardiso_cache()
    S.free_mesh_assembly_cache()


def _board(n_reg=2, *, sense=False, legs=False, sensed_source=False,
           gain=0.25, via_r=2e-3, load_scale=1.0, phases=1, negative=False):
    """A 5 V rail feeding ``n_reg`` regulators, each with its own output
    rail and load over a shared ground plane. ``sense`` moves every
    regulator's feedback to its load, ``legs`` adds an averaged switch leg,
    ``sensed_source`` remote-senses the 5 V source at the rail's far end.
    ``phases`` > 1 makes each a multi-phase stage: the element delivers
    1/phases of the current and each other phase is a leg into the rail.
    ``negative`` gives each a negative output and a signed gain."""
    width = 12.0 * max(n_reg, 1) + 4.0
    gnd = P.Layer(shape=MultiPolygon([box(0, -6, width, 30)]), name="gnd",
                  conductance=_CU)
    vin = P.Layer(shape=MultiPolygon([box(0, 24, width, 26)]), name="vin",
                  conductance=_CU)
    layers, nets, targets, regulators = [gnd, vin], [], [], []

    ip, i_n = P.NodeID(), P.NodeID()
    conns = [_pad(vin, 0.5, 25, ip), _pad(gnd, 0.5, 20, i_n)]
    sense_kw = {}
    if sensed_source:
        qp, qn = P.NodeID(), P.NodeID()
        conns += [_pad(vin, width - 0.5, 25, qp), _pad(gnd, width - 0.5, 20, qn)]
        sense_kw = {"sense_p": qp, "sense_n": qn}
    source = P.VoltageSource(p=ip, n=i_n, voltage=5.0, **sense_kw)
    nets.append(P.Network(connections=conns, elements=[source]))

    for i in range(n_reg):
        x0 = 2.0 + 12.0 * i
        rail = P.Layer(shape=MultiPolygon([box(x0, 0, x0 + 10, 3)]),
                       name=f"rail{i}", conductance=_CU)
        layers.append(rail)
        vp, vn, sf, st = (P.NodeID() for _ in range(4))
        conns = [_pad(rail, x0 + 1, 1.5, vp), _pad(gnd, x0 + 1, -3, vn),
                 _pad(vin, x0 + 5, 25, sf), _pad(gnd, x0 + 5, 20, st)]
        kw = {}
        if sense:
            qp, qn = P.NodeID(), P.NodeID()
            conns += [_pad(rail, x0 + 8, 1.5, qp), _pad(gnd, x0 + 8, -3, qn)]
            kw.update(sense_p=qp, sense_n=qn)
        leg_list = []
        if legs:
            lf, lt = P.NodeID(), P.NodeID()
            conns += [_pad(gnd, x0 + 3, -3, lf), _pad(rail, x0 + 3, 1.5, lt)]
            leg_list.append((lf, lt, 0.3 + 0.1 * i))
            kw.update(input_gain=1.0)
        for k in range(1, phases):
            pf, pt = P.NodeID(), P.NodeID()
            conns += [_pad(gnd, x0 + 1.5 + k, -3, pf), _pad(rail, x0 + 1.5 + k, 2.4, pt)]
            leg_list.append((pf, pt, 1.0 / phases))
        if phases > 1:
            kw.update(share=1.0 / phases)
        if leg_list:
            kw.update(switch_legs=tuple(leg_list))
        sign = -1.0 if negative else 1.0
        reg = P.VoltageRegulator(v_p=vp, v_n=vn, s_f=sf, s_t=st,
                                 voltage=sign * (1.0 + 0.2 * i),
                                 gain=sign * (gain + 0.05 * i), **kw)
        regulators.append(reg)
        nets.append(P.Network(connections=conns, elements=[reg]))

        # A series resistor between two rail points: a value to edit.
        ra, rb = P.NodeID(), P.NodeID()
        nets.append(P.Network(
            connections=[_pad(rail, x0 + 4.5, 0.6, ra), _pad(rail, x0 + 6.5, 2.4, rb)],
            elements=[P.Resistor(a=ra, b=rb, resistance=via_r)]))

        f, t = P.NodeID(), P.NodeID()
        sink = P.CurrentSource(f=f, t=t, current=(1.0 + i) * load_scale)
        nets.append(P.Network(
            connections=[_pad(rail, x0 + 9, 1.5, f), _pad(gnd, x0 + 9, -3, t)],
            elements=[sink]))
        targets.append((f"U{i}", sink))
    prob = P.Problem(layers=layers, networks=nets, project_name="low-rank",
                     sensitivity_targets=tuple(targets))
    return prob, regulators


def _solve(prob, monkeypatch, *, limit=8, thermal=None):
    """Solution, concatenated potentials and the raw float64 adjoints."""
    raw = []
    split = S._split_adjoint

    def keep(full, offs, counts, trim):
        raw.append(np.array(full, dtype=np.float64))
        return split(full, offs, counts, trim)

    with monkeypatch.context() as m:
        m.setattr(S, "_LOW_RANK_MAX", limit)
        m.setattr(S, "_split_adjoint", keep)
        sol = S.solve(prob, thermal=thermal)
    v = np.concatenate([np.asarray(zf.values, dtype=np.float64)
                        for ls in sol.layer_solutions for zf in ls.potentials])
    return sol, v, raw


def _rel(a, b):
    return float(np.max(np.abs(a - b)) / np.max(np.abs(a)))


@pytest.fixture
def phases(monkeypatch):
    """Every PARDISO call as ``(matrix type, phase)``, releases left out."""
    pypardiso = pytest.importorskip("pypardiso")
    seen = []
    call = pypardiso.PyPardisoSolver._call_pardiso

    def record(self, A, b):
        if self.phase != -1:
            seen.append((self.mtype, self.phase))
        return call(self, A, b)

    monkeypatch.setattr(pypardiso.PyPardisoSolver, "_call_pardiso", record)
    return seen


CASES = {
    "one regulator": {"n_reg": 1},
    "three regulators": {"n_reg": 3},
    "remote sense": {"n_reg": 2, "sense": True},
    "switch legs": {"n_reg": 2, "legs": True},
    "sense and legs": {"n_reg": 2, "sense": True, "legs": True},
    "sensed source": {"n_reg": 1, "sensed_source": True},
    "all together": {"n_reg": 3, "sense": True, "legs": True, "sensed_source": True},
    "multi-phase": {"n_reg": 2, "phases": 3},
    "multi-phase, sense and legs": {"n_reg": 2, "phases": 2, "sense": True, "legs": True},
    "negative output": {"n_reg": 2, "negative": True},
}


@pytest.mark.parametrize("case", CASES)
def test_matches_the_unsymmetric_factorisation(case, monkeypatch):
    prob, _ = _board(**CASES[case])
    ref, v_ref, adj_ref = _solve(prob, monkeypatch, limit=0)
    S.free_pardiso_cache()
    sol, v, adj = _solve(prob, monkeypatch)
    # PARDISO's unsymmetric factor misses tolerance on some remote-sensed
    # systems and SuperLU then answers. Either is a valid reference.
    assert ref.solver_info.method in {"pardiso", "superlu"}
    assert sol.solver_info.method == S._LOW_RANK_METHOD
    assert _rel(v_ref, v) < 1e-10
    assert len(adj) == len(adj_ref) == len(prob.sensitivity_targets)
    for a, b in zip(adj_ref, adj, strict=True):
        assert _rel(a, b) < 1e-10
    for key in ref.sensitivity:
        assert sol.sensitivity[key]["objective_v"] == pytest.approx(
            ref.sensitivity[key]["objective_v"], rel=1e-11)


@pytest.mark.parametrize("case", CASES)
def test_symmetric_part_plus_terms_is_the_assembled_system(case, monkeypatch):
    """The decomposition itself: S + U·Wᵀ rebuilt equals the classic matrix,
    and S is symmetric."""
    prob, _ = _board(**CASES[case])
    seen = {}
    assemble, build = S._assemble_dc_matrix, S._LowRank.build

    def keep_matrix(*args, **kwargs):
        seen["matrix"] = assemble(*args, **kwargs)
        return seen["matrix"]

    def keep_terms(terms, inverse, m):
        seen["terms"] = build(terms, inverse, m)
        return seen["terms"]

    monkeypatch.setattr(S, "_assemble_dc_matrix", keep_matrix)
    monkeypatch.setattr(S._LowRank, "build", staticmethod(keep_terms))
    _solve(prob, monkeypatch, limit=0)
    full = seen.pop("matrix")
    assert "terms" not in seen
    S.free_pardiso_cache()
    S.free_mesh_assembly_cache()
    _solve(prob, monkeypatch)
    sym, terms = seen["matrix"], seen["terms"]
    scale = np.abs(full.data).max()
    assert abs(sym - sym.T).max() <= 1e-12 * scale
    assert abs(terms.full_matrix(sym) - full).max() <= 1e-12 * scale
    assert abs(full - full.T).max() > 0.01  # the system really is unsymmetric
    x = np.random.default_rng(5).normal(size=(full.shape[0], 3))
    np.testing.assert_allclose(terms.apply(sym, x), full @ x, rtol=0, atol=1e-9 * scale)
    np.testing.assert_allclose(terms.apply(sym, x, transpose=True), full.T @ x,
                               rtol=0, atol=1e-9 * scale)


def test_remote_sensed_regulator_holds_its_set_point_at_the_sense_pads(monkeypatch):
    prob, regs = _board(n_reg=1, sense=True)
    sol, _, _ = _solve(prob, monkeypatch)
    assert sol.solver_info.method == S._LOW_RANK_METHOD
    local, _, _ = _solve(_board(n_reg=1)[0], monkeypatch)
    # The load sits beyond the sense point, so it sees almost the set-point
    # with remote sense and the copper drop below it without.
    sensed = sol.sensitivity["U0"]["objective_v"]
    assert regs[0].voltage - sensed < 0.5 * (
        regs[0].voltage - local.sensitivity["U0"]["objective_v"])


def test_value_edit_keeps_the_analysis(monkeypatch, phases):
    prob, _ = _board(n_reg=2)
    _solve(prob, monkeypatch)
    assert phases[0] == (-2, 12) and (11, 13) not in phases
    del phases[:]
    edited, _ = _board(n_reg=2, via_r=3e-3)
    sol, v, adj = _solve(edited, monkeypatch)
    assert sol.solver_info.method == S._LOW_RANK_METHOD
    # One numeric refactorisation, then solves only.
    assert phases[0] == (-2, 22)
    assert set(phases[1:]) == {(-2, 33)}
    S.free_pardiso_cache()
    _, v_ref, adj_ref = _solve(edited, monkeypatch, limit=0)
    assert _rel(v_ref, v) < 1e-10
    assert all(_rel(a, b) < 1e-10 for a, b in zip(adj_ref, adj, strict=True))


def test_gain_edit_needs_no_factorisation_and_no_forward_solve(monkeypatch, phases):
    """The symmetric part does not contain the gains, and the solutions of
    the terms' fixed vectors are kept with the factor."""
    prob, regs = _board(n_reg=2, legs=True)
    bare = dataclasses.replace(prob, sensitivity_targets=())
    _solve(bare, monkeypatch)
    del phases[:]
    for net in bare.networks:
        for i, e in enumerate(net.elements):
            if isinstance(e, P.VoltageRegulator):
                net.elements[i] = dataclasses.replace(
                    e, gain=e.gain * 1.3,
                    switch_legs=tuple((f, t, c * 0.8) for f, t, c in e.switch_legs))
    sol, v, _ = _solve(bare, monkeypatch)
    assert phases == []
    assert sol.solver_info.method == S._LOW_RANK_METHOD
    S.free_pardiso_cache()
    _, v_ref, _ = _solve(bare, monkeypatch, limit=0)
    assert _rel(v_ref, v) < 1e-10

    # With sensitivity targets only their transposed solves run.
    S.free_pardiso_cache()
    prob, _ = _board(n_reg=2)
    _solve(prob, monkeypatch)
    del phases[:]
    for net in prob.networks:
        for i, e in enumerate(net.elements):
            if isinstance(e, P.VoltageRegulator):
                net.elements[i] = dataclasses.replace(e, gain=e.gain * 1.1)
    sol, v, adj = _solve(prob, monkeypatch)
    assert phases and set(phases) == {(-2, 33)}
    assert len(phases) == len(prob.sensitivity_targets)
    S.free_pardiso_cache()
    _, v_ref, adj_ref = _solve(prob, monkeypatch, limit=0)
    assert _rel(v_ref, v) < 1e-10
    assert all(_rel(a, b) < 1e-10 for a, b in zip(adj_ref, adj, strict=True))


def test_load_edit_solves_one_right_hand_side(monkeypatch, phases, caplog):
    prob, _ = _board(n_reg=2)
    first, _, _ = _solve(prob, monkeypatch)
    del phases[:]
    edited, _ = _board(n_reg=2, load_scale=1.5)
    with caplog.at_level("INFO", logger="pdnsolver.solver"):
        sol, v, _ = _solve(edited, monkeypatch)
    # The matrix and the terms are unchanged: one solve for the new loads,
    # and the sensitivity fields come from the cache.
    assert phases == [(-2, 33)]
    assert "Reusing verified adjoints" in caplog.text
    assert sol.sensitivity["U1"]["objective_v"] != first.sensitivity["U1"]["objective_v"]
    S.free_pardiso_cache()
    _, v_ref, _ = _solve(edited, monkeypatch, limit=0)
    assert _rel(v_ref, v) < 1e-10


def test_thermal_loop_analyses_once_and_adjoints_use_the_final_matrix(
        monkeypatch, phases):
    prob, _ = _board(n_reg=2, sense=True)
    thermal = S.ThermalConfig(enabled=True, heat_transfer_w_per_m2k=2e3,
                              max_iterations=6, tolerance_c=1e-3)
    sol, v, adj = _solve(prob, monkeypatch, thermal=thermal)
    iterations = sol.solver_info.thermal_iterations
    assert iterations > 1 and sol.solver_info.method == S._LOW_RANK_METHOD
    assert phases.count((-2, 12)) == 1
    assert phases.count((-2, 22)) == iterations
    assert not [p for p in phases if p[0] == 11]
    S.free_pardiso_cache()
    ref, v_ref, adj_ref = _solve(prob, monkeypatch, limit=0, thermal=thermal)
    assert ref.solver_info.thermal_iterations == iterations
    assert ref.solver_info.max_temperature_rise_c == pytest.approx(
        sol.solver_info.max_temperature_rise_c, rel=1e-9)
    assert _rel(v_ref, v) < 1e-9
    assert all(_rel(a, b) < 1e-9 for a, b in zip(adj_ref, adj, strict=True))


@pytest.mark.parametrize("failure", ["raise", "wrong", "singular"])
def test_failed_correction_falls_back_to_the_unsymmetric_factor(
        failure, monkeypatch, caplog):
    prob, _ = _board(n_reg=2)
    _, v_ref, adj_ref = _solve(prob, monkeypatch, limit=0)
    S.free_pardiso_cache()
    solve = S._LowRank.solve

    def broken(self, sym, r, fp, **kwargs):
        if failure == "raise":
            raise RuntimeError("no symmetric factor today")
        if failure == "singular":
            raise np.linalg.LinAlgError("singular capacitance matrix")
        return solve(self, sym, r, fp, **kwargs) * 1.01

    monkeypatch.setattr(S._LowRank, "solve", broken)
    with caplog.at_level("WARNING", logger="pdnsolver.solver"):
        sol, v, adj = _solve(prob, monkeypatch)
    assert "using the unsymmetric factorisation" in caplog.text
    assert sol.solver_info.method == "pardiso"
    assert S._low_rank_cache is None and S._sym_solver is None
    assert _rel(v_ref, v) < 1e-12
    assert all(_rel(a, b) < 1e-12 for a, b in zip(adj_ref, adj, strict=True))


def test_one_refinement_step_recovers_a_slightly_inaccurate_correction(monkeypatch):
    prob, _ = _board(n_reg=2)
    _, v_ref, _ = _solve(prob, monkeypatch, limit=0)
    S.free_pardiso_cache()
    solve = S._LowRank.solve
    calls = []

    def lossy(self, sym, r, fp, **kwargs):
        calls.append(kwargs.get("remember", True))
        return solve(self, sym, r, fp, **kwargs) * (1.0 + 1e-4)

    monkeypatch.setattr(S._LowRank, "solve", lossy)
    sol, v, _ = _solve(prob, monkeypatch)
    assert calls == [True, False]  # the solve, then one refinement
    assert sol.solver_info.method == S._LOW_RANK_METHOD
    assert _rel(v_ref, v) < 1e-7


def test_failure_inside_the_thermal_loop_finishes_on_the_unsymmetric_factor(
        monkeypatch, caplog):
    prob, _ = _board(n_reg=1)
    thermal = S.ThermalConfig(enabled=True, heat_transfer_w_per_m2k=2e3,
                              max_iterations=5, tolerance_c=1e-3)
    ref, v_ref, adj_ref = _solve(prob, monkeypatch, limit=0, thermal=thermal)
    S.free_pardiso_cache()
    solve = S._LowRank.solve
    count = []

    def fails_later(self, sym, r, fp, **kwargs):
        count.append(1)
        if len(count) >= 3:
            raise RuntimeError("lost the symmetric factor")
        return solve(self, sym, r, fp, **kwargs)

    monkeypatch.setattr(S._LowRank, "solve", fails_later)
    sol, v, adj = _solve(prob, monkeypatch, thermal=thermal)
    assert len(count) == 3  # not tried again after the failure
    assert sol.solver_info.method == "pardiso"
    assert sol.solver_info.thermal_iterations == ref.solver_info.thermal_iterations
    assert _rel(v_ref, v) < 1e-9
    assert all(_rel(a, b) < 1e-9 for a, b in zip(adj_ref, adj, strict=True))


def test_bad_transposed_column_is_solved_again_against_the_real_transpose(monkeypatch):
    prob, _ = _board(n_reg=2)
    _, _, adj_ref = _solve(prob, monkeypatch, limit=0)
    S.free_pardiso_cache()
    solve = S._LowRank.solve_transposed

    def one_bad(self, sym, G, fp):
        lam = solve(self, sym, G, fp)
        lam[:, 0] = np.nan
        return lam

    monkeypatch.setattr(S._LowRank, "solve_transposed", one_bad)
    _, _, adj = _solve(prob, monkeypatch)
    assert all(_rel(a, b) < 1e-10 for a, b in zip(adj_ref, adj, strict=True))
    assert S._adjoint_cache is None  # a retried batch is not published


def test_more_terms_than_the_limit_use_the_unsymmetric_factor(monkeypatch):
    prob, _ = _board(n_reg=3)
    sol, _, _ = _solve(prob, monkeypatch, limit=2)
    assert sol.solver_info.method == "pardiso"
    S.free_pardiso_cache()
    sol, _, _ = _solve(prob, monkeypatch, limit=3)
    assert sol.solver_info.method == S._LOW_RANK_METHOD
    # A remote-sensed regulator is two terms.
    S.free_pardiso_cache()
    sensed, _ = _board(n_reg=2, sense=True)
    assert _solve(sensed, monkeypatch, limit=3)[0].solver_info.method in {
        "pardiso", "superlu"}
    S.free_pardiso_cache()
    assert _solve(sensed, monkeypatch, limit=4)[0].solver_info.method == S._LOW_RANK_METHOD


def test_terms_that_vanish_leave_a_symmetric_system(monkeypatch):
    """A regulator that draws nothing at its input is a plain source."""
    prob, _ = _board(n_reg=1, gain=0.0)
    sol, v, _ = _solve(prob, monkeypatch)
    assert sol.solver_info.method == "pardiso-sym"
    S.free_pardiso_cache()
    ref, v_ref, _ = _solve(prob, monkeypatch, limit=0)
    assert ref.solver_info.method == "pardiso"
    assert _rel(v_ref, v) < 1e-10


def test_kept_solutions_follow_the_symmetric_factor(monkeypatch):
    prob, _ = _board(n_reg=2)
    _solve(prob, monkeypatch)
    entry = S._low_rank_cache
    assert entry is not None and entry["fp"] == S._sym_fingerprint
    assert {"u", "w", "rhs"} <= set(entry)
    assert not entry["u"][1].flags.writeable and not entry["rhs"][1].flags.writeable

    # Another matrix in the symmetric solver drops them.
    plain, _ = _board(n_reg=1, gain=0.0)
    _solve(plain, monkeypatch)
    assert S._low_rank_cache is None

    _solve(prob, monkeypatch)
    assert S._low_rank_cache is not None
    S.free_pardiso_cache()
    assert S._low_rank_cache is None

    _solve(prob, monkeypatch)
    S.force_reset_caches_after_terminate()
    assert S._low_rank_cache is None


def test_low_memory_keeps_nothing_and_still_solves(monkeypatch):
    prob, _ = _board(n_reg=2)
    _, v_ref, adj_ref = _solve(prob, monkeypatch, limit=0)
    S.free_pardiso_cache()
    monkeypatch.setattr(S, "_LOW_RANK_CACHE_BYTES", 1)
    _, v, adj = _solve(prob, monkeypatch)
    assert S._low_rank_cache is None
    assert _rel(v_ref, v) < 1e-10
    assert all(_rel(a, b) < 1e-10 for a, b in zip(adj_ref, adj, strict=True))


def test_small_batches_are_solved_one_column_per_call():
    import scipy.sparse as sp

    rng = np.random.default_rng(11)
    n = 300
    A = (sp.random(n, n, density=0.05, rng=rng) + sp.eye(n) * 9).tocsr()
    held = S._HeldUnsymFactor(A)
    try:
        held.solve(rng.normal(size=n))
        calls = []
        native = held._solver._call_pardiso

        def count(M, b):
            calls.append(1 if b.ndim == 1 else b.shape[1])
            return native(M, b)

        held._solver._call_pardiso = count
        for width in (1, 2, S._SINGLE_SOLVE_MAX_UNSYM, S._SINGLE_SOLVE_MAX_UNSYM + 1):
            del calls[:]
            G = rng.normal(size=(n, width))
            for transpose in (False, True):
                lam = held.solve(G, transpose=transpose)
                np.testing.assert_allclose((A.T if transpose else A) @ lam, G, atol=1e-11)
            expected = [1] * width if width <= S._SINGLE_SOLVE_MAX_UNSYM else [width]
            assert calls == expected * 2
    finally:
        held.free()


def test_a_failed_system_goes_straight_to_the_lu_next_time(monkeypatch, caplog):
    """A near-singular regulator board fails the symmetric route every time.
    Only its first solve pays for the attempt."""
    prob, _ = _board(n_reg=2)
    solve = S._LowRank.solve
    attempts = []

    def wrong(self, sym, r, fp, **kwargs):
        attempts.append(1)
        return solve(self, sym, r, fp, **kwargs) * 1.01

    monkeypatch.setattr(S._LowRank, "solve", wrong)
    first, v1, _ = _solve(prob, monkeypatch)
    assert first.solver_info.method == "pardiso" and len(attempts) == 2
    with caplog.at_level("INFO", logger="pdnsolver.solver"):
        again, v2, _ = _solve(prob, monkeypatch)
    assert len(attempts) == 2  # not tried again
    assert "failed for this system before" in caplog.text
    assert again.solver_info.method == "pardiso"
    assert _rel(v1, v2) < 1e-12
    # A different system is tried afresh, and a cache release forgets.
    edited, _ = _board(n_reg=2, via_r=3e-3)
    _solve(edited, monkeypatch)
    assert len(attempts) == 4
    S.free_pardiso_cache()
    assert not S._low_rank_failed
