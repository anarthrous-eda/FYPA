"""Adjoint copper sensitivity, checked against finite differences.

The solver returns, per target load, the adjoint field λ with Lᵀλ = e_f - e_t.
``pdnsolver.sensitivity`` turns (v, λ) into per-triangle values
σ_t·dJ/dσ_t. Summed over a layer they must equal dJ/d(ln σ_layer), which a
central difference on the layer's conductance measures directly; a via
resistor's value I·(λ_a - λ_b) must equal R·(-dJ/dR) likewise.
"""
from __future__ import annotations

import dataclasses

import numpy as np
import pytest
from shapely.geometry import MultiPolygon, Point, box

from pdnsolver import problem as P
from pdnsolver import sensitivity as SENS
from pdnsolver import solver as S

_CU = 5.95e4 * 0.035  # 1 oz sheet conductance, S
_PAD = 0.6


def _pad(layer, x, y, node):
    return P.Connection(layer=layer, point=Point(x, y), node_id=node,
                        region=box(x - _PAD / 2, y - _PAD / 2,
                                   x + _PAD / 2, y + _PAD / 2))


def _board(cond_a=_CU, cond_b=_CU, cond_gnd=_CU, via_r=2e-3,
           regulator=False):
    """A rail split over two layers joined by a via, a GND plane, a source at
    the left and two sinks. With ``regulator`` the rail is fed by a regulator
    from a separate 5 V input rail (an unsymmetric system)."""
    top_a = P.Layer(shape=MultiPolygon([box(0, 0, 20, 3)]), name="top_a",
                    conductance=cond_a)
    top_b = P.Layer(shape=MultiPolygon([box(19, 0, 40, 3)]), name="top_b",
                    conductance=cond_b)
    gnd = P.Layer(shape=MultiPolygon([box(0, -6, 40, 9)]), name="gnd",
                  conductance=cond_gnd)
    layers = [top_a, top_b, gnd]
    nets = []

    # Via between the two rail layers where they overlap.
    va, vb = P.NodeID(), P.NodeID()
    via = P.Resistor(a=va, b=vb, resistance=via_r)
    nets.append(P.Network(
        connections=[P.Connection(layer=top_a, point=Point(19.5, 1.5),
                                  node_id=va),
                     P.Connection(layer=top_b, point=Point(19.6, 1.5),
                                  node_id=vb)],
        elements=[via]))

    sp, sn = P.NodeID(), P.NodeID()
    if regulator:
        vin = P.Layer(shape=MultiPolygon([box(0, 12, 10, 14)]), name="vin",
                      conductance=_CU)
        layers.append(vin)
        ip, i_n = P.NodeID(), P.NodeID()
        nets.append(P.Network(
            connections=[_pad(vin, 0.5, 13, ip), _pad(gnd, 0.5, 8, i_n)],
            elements=[P.VoltageSource(p=ip, n=i_n, voltage=5.0)]))
        s_f, s_t = P.NodeID(), P.NodeID()
        nets.append(P.Network(
            connections=[_pad(top_a, 1.0, 1.5, sp), _pad(gnd, 1.0, -3, sn),
                         _pad(vin, 9.0, 13, s_f), _pad(gnd, 9.0, 8, s_t)],
            elements=[P.VoltageRegulator(v_p=sp, v_n=sn, s_f=s_f, s_t=s_t,
                                         voltage=1.0, gain=0.25)]))
    else:
        nets.append(P.Network(
            connections=[_pad(top_a, 1.0, 1.5, sp), _pad(gnd, 1.0, -3, sn)],
            elements=[P.VoltageSource(p=sp, n=sn, voltage=1.0)]))

    targets = []
    for key, layer, x, amps in (("U1", top_b, 38.5, 3.0),
                                ("U2", top_a, 10.0, 1.0)):
        f, t = P.NodeID(), P.NodeID()
        sink = P.CurrentSource(f=f, t=t, current=amps)
        nets.append(P.Network(
            connections=[_pad(layer, x, 1.5, f), _pad(gnd, x, -3, t)],
            elements=[sink]))
        targets.append((key, sink))
    prob = P.Problem(layers=layers, networks=nets, project_name="sens",
                     sensitivity_targets=tuple(targets))
    return prob, via


def _solve(**kw):
    prob, via = _board(**kw)
    return S.solve(prob), prob, via


def _layer_value_sum(sol, prob, layer_name, key):
    li = next(i for i, L in enumerate(prob.layers) if L.name == layer_name)
    ls = sol.layer_solutions[li]
    total = 0.0
    for mi, (m, zf) in enumerate(zip(ls.meshes, ls.potentials)):
        xys, tris = S._mesh_source_arrays(m)
        lam = SENS.mesh_adjoint(ls, key, mi)
        total += float(SENS.triangle_values(
            xys, tris, np.asarray(zf.values), lam,
            prob.layers[li].conductance).sum())
    return total


def _objective(sol, key):
    return sol.sensitivity[key]["objective_v"]


def _sample_adjoint(sol, prob, layer_name, key, x, y):
    """λ at the mesh vertex nearest (x, y) on a layer."""
    li = next(i for i, L in enumerate(prob.layers) if L.name == layer_name)
    ls = sol.layer_solutions[li]
    best = (np.inf, 0.0, 0.0)
    for mi, (m, zf) in enumerate(zip(ls.meshes, ls.potentials)):
        xys, _ = S._mesh_source_arrays(m)
        d = np.hypot(xys[:, 0] - x, xys[:, 1] - y)
        k = int(np.argmin(d))
        if d[k] < best[0]:
            best = (d[k], SENS.mesh_adjoint(ls, key, mi)[k],
                    float(np.asarray(zf.values)[k]))
    return best[1], best[2]


@pytest.mark.parametrize("regulator", [False, True])
@pytest.mark.parametrize("key", ["U1", "U2"])
@pytest.mark.parametrize("layer, kwarg", [
    ("top_a", "cond_a"), ("top_b", "cond_b"), ("gnd", "cond_gnd")])
def test_layer_sum_matches_central_difference(regulator, key, layer, kwarg):
    sol, prob, _ = _solve(regulator=regulator)
    predicted = _layer_value_sum(sol, prob, layer, key)

    eps = 1e-3
    hi, _, _ = _solve(regulator=regulator, **{kwarg: _CU * (1 + eps)})
    lo, _, _ = _solve(regulator=regulator, **{kwarg: _CU * (1 - eps)})
    measured = (_objective(hi, key) - _objective(lo, key)) / (2 * eps)

    # Absolute floor: a layer that doesn't matter to the load predicts ~0,
    # and the difference then only measures solver round-off / eps (~1e-11).
    assert predicted == pytest.approx(measured, rel=1e-3, abs=1e-8)


def test_more_copper_on_the_loads_own_path_helps():
    """Doubling copper on the rail between source and load can only raise
    the voltage the load receives."""
    sol, prob, _ = _solve()
    assert _layer_value_sum(sol, prob, "top_b", "U1") > 0
    assert _layer_value_sum(sol, prob, "gnd", "U1") > 0


def test_copper_beyond_a_load_does_not_matter_to_it():
    """U2 sits on top_a; top_b only feeds U1, so its copper is worth ~nothing
    to U2 while it is worth a lot to U1."""
    sol, prob, _ = _solve()
    to_u1 = _layer_value_sum(sol, prob, "top_b", "U1")
    to_u2 = _layer_value_sum(sol, prob, "top_b", "U2")
    assert abs(to_u2) < 1e-3 * abs(to_u1)


@pytest.mark.parametrize("regulator", [False, True])
def test_via_value_matches_central_difference(regulator):
    r = 2e-3
    sol, prob, via = _solve(regulator=regulator, via_r=r)
    # Current through the via from the solved potentials at its two ends.
    lam_a, v_a = _sample_adjoint(sol, prob, "top_a", "U1", 19.5, 1.5)
    lam_b, v_b = _sample_adjoint(sol, prob, "top_b", "U1", 19.6, 1.5)
    predicted = SENS.resistor_value((v_a - v_b) / r, lam_a, lam_b)

    eps = 1e-3
    hi, _, _ = _solve(regulator=regulator, via_r=r * (1 + eps))
    lo, _, _ = _solve(regulator=regulator, via_r=r * (1 - eps))
    # Doubling G is ΔG = G: G·dJ/dG = -R·dJ/dR.
    measured = -(_objective(hi, "U1") - _objective(lo, "U1")) / (2 * eps)
    assert predicted == pytest.approx(measured, rel=2e-2)


def test_no_targets_means_no_adjoint_work():
    prob, _ = _board()
    sol = S.solve(dataclasses.replace(prob, sensitivity_targets=()))
    assert sol.sensitivity == {}
    assert all(ls.adjoints == {} for ls in sol.layer_solutions)


def test_objective_is_the_load_voltage():
    sol, _, _ = _solve()
    for key in ("U1", "U2"):
        j = _objective(sol, key)
        assert 0.8 < j < 1.0  # below the 1 V source, above a silly drop


@pytest.mark.parametrize("regulator", [False, True])
def test_superlu_fallback_gives_the_same_adjoint(regulator, monkeypatch):
    """Without PARDISO the adjoints come from SuperLU; they must agree."""
    sol, prob, _ = _solve(regulator=regulator)
    monkeypatch.setattr(S, "_HAVE_PARDISO", False)
    alt, _, _ = _solve(regulator=regulator)
    for key in ("U1", "U2"):
        assert (_layer_value_sum(alt, prob, "gnd", key)
                == pytest.approx(_layer_value_sum(sol, prob, "gnd", key),
                                 rel=1e-6))


def test_held_factor_solves_the_transpose():
    """_HeldUnsymFactor(L.T) answers Lᵀx = b, batch after batch, from one
    factorisation (the CSR view of Lᵀ that the solve hands it)."""
    pytest.importorskip("pypardiso")
    if not S._HAVE_PARDISO:
        pytest.skip("PARDISO not available")
    import scipy.sparse

    rng = np.random.default_rng(3)
    n = 400
    L = (scipy.sparse.random(n, n, density=0.03, rng=rng, format="csc")
         + scipy.sparse.eye(n) * 5.0).tocsc()
    held = S._HeldUnsymFactor(L.T)
    try:
        for cols in (1, 16, 5):
            x_true = rng.standard_normal((n, cols))
            x = held.solve(L.T @ x_true)
            assert np.abs(x.reshape(x_true.shape) - x_true).max() < 1e-9
    finally:
        held.free()


@pytest.mark.parametrize("batch", [1, 16])
def test_adjoint_batches_share_one_factorisation(batch, monkeypatch, caplog):
    """One forward LU solves every transposed batch, even a single batch."""
    pypardiso = pytest.importorskip("pypardiso")
    if not S._HAVE_PARDISO:
        pytest.skip("PARDISO not available")
    monkeypatch.setattr(S, "_ADJOINT_BATCH", batch)
    monkeypatch.setattr(S, "_LOW_RANK_MAX", 0)  # the LU route
    S.free_pardiso_cache()

    def _no_held(*a, **k):
        raise RuntimeError("held factorisation disabled for the reference")
    with monkeypatch.context() as m:
        m.setattr(S, "_HeldUnsymFactor", _no_held)
        ref, prob, _ = _solve(regulator=True)

    S.free_pardiso_cache()
    phases = []
    call = pypardiso.PyPardisoSolver._call_pardiso

    def count(self, A, b):
        phases.append((self.phase, self.get_iparm(12)))
        return call(self, A, b)

    monkeypatch.setattr(pypardiso.PyPardisoSolver, "_call_pardiso", count)
    caplog.set_level("INFO", logger="pdnsolver.solver")
    sol, _, _ = _solve(regulator=True)
    S.free_pardiso_cache()  # A bounded LU may stay resident for RHS edits.

    n_batches = 2 if batch == 1 else 1
    # Two columns: a batch this small is solved one column per call.
    assert phases == [(13, 0)] + [(33, 2)] * 2 + [(-1, 0)]
    progress = [r.getMessage() for r in caplog.records
                if r.getMessage().startswith("Copper sensitivity: batch")]
    assert [m.split(" done")[0] for m in progress] == [
        f"Copper sensitivity: batch {i + 1}/{n_batches}" for i in range(n_batches)]
    for key in ("U1", "U2"):
        assert _objective(sol, key) == _objective(ref, key)
        assert (_layer_value_sum(sol, prob, "gnd", key)
                == pytest.approx(_layer_value_sum(ref, prob, "gnd", key),
                                 rel=1e-9))


def test_failed_forward_solve_skips_sensitivity(monkeypatch):
    """A forward solve that misses tolerance (a near-singular board) skips the
    adjoint solves - they would be wrong in the same place and on a large
    board cost tens of minutes - and records why."""
    real = S._solve_robust
    monkeypatch.setattr(S, "_LOW_RANK_MAX", 0)  # the route _solve_robust serves

    def _missed_tolerance(*a, **k):
        v, _method, iters, _res = real(*a, **k)
        return v, "direct-best-effort", iters, 1.0  # far above tolerance
    monkeypatch.setattr(S, "_solve_robust", _missed_tolerance)

    def _no_adjoint(*a, **k):
        raise AssertionError("adjoint solved after a failed forward solve")
    monkeypatch.setattr(S, "_solve_transposed_multi", _no_adjoint)

    sol, _, _ = _solve(regulator=True)
    assert sol.sensitivity == {}
    assert all(ls.adjoints == {} for ls in sol.layer_solutions)
    assert "near-singular" in sol.solver_info.sensitivity_skipped


def test_sensitivity_not_skipped_on_a_good_solve():
    sol, _, _ = _solve(regulator=True)
    assert set(sol.sensitivity) == {"U1", "U2"}
    assert sol.solver_info.sensitivity_skipped == ""


# --- Sharing, trimming, per-rail fields, batch size ---------------------------

def _field_sum(sol, prob, key):
    return sum(_layer_value_sum(sol, prob, L.name, key) for L in prob.layers)


def test_loads_on_the_same_pads_share_one_solve(monkeypatch, caplog):
    """A second key on the same load's terminals gets the same field from
    the same solve (and the same arrays), and sharing off solves it twice
    for the same answer."""
    prob, _ = _board()
    u1 = dict(prob.sensitivity_targets)["U1"]
    prob = dataclasses.replace(
        prob, sensitivity_targets=prob.sensitivity_targets + (("U1b", u1),))
    caplog.set_level("INFO", logger="pdnsolver.solver")
    monkeypatch.setattr(S, "_ADJOINT_SHARE_TERMINALS", True)
    shared = S.solve(prob)
    assert any("Solving 2 adjoint system(s)" in r.getMessage()
               for r in caplog.records)
    for ls in shared.layer_solutions:
        assert all(a is b for a, b in zip(ls.adjoints["U1"],
                                          ls.adjoints["U1b"]))
    caplog.clear()
    monkeypatch.setattr(S, "_ADJOINT_SHARE_TERMINALS", False)
    apart = S.solve(prob)
    assert any("Solving 3 adjoint system(s)" in r.getMessage()
               for r in caplog.records)
    assert (_field_sum(shared, prob, "U1b")
            == pytest.approx(_field_sum(apart, prob, "U1b"), rel=1e-9))
    assert _objective(shared, "U1b") == _objective(shared, "U1")


@pytest.mark.parametrize("regulator", [False, True])
def test_trimmed_fields_give_the_same_values(monkeypatch, regulator):
    """Keeping a field only where it varies changes no layer's value."""
    monkeypatch.setattr(S, "_ADJOINT_TRIM_FIELDS", False)
    full, prob, _ = _solve(regulator=regulator)
    monkeypatch.setattr(S, "_ADJOINT_TRIM_FIELDS", True)
    trim, _, _ = _solve(regulator=regulator)
    for key in ("U1", "U2"):
        for L in prob.layers:
            assert (_layer_value_sum(trim, prob, L.name, key)
                    == pytest.approx(_layer_value_sum(full, prob, L.name, key),
                                     rel=1e-6, abs=1e-12))
    assert all(d is not None
               for ls in full.layer_solutions for d in ls.adjoints["U1"])


def test_flat_mesh_reads_as_its_constant():
    """A trimmed (None) mesh reads back as its offset on every vertex."""
    sol, prob, _ = _solve(regulator=True)
    for ls in sol.layer_solutions:
        for key, deltas in ls.adjoints.items():
            for mi, d in enumerate(deltas):
                lam = SENS.mesh_adjoint(ls, key, mi)
                n = len(ls.potentials[mi].values)
                assert lam is not None and lam.shape == (n,)
                if d is None:
                    assert np.all(lam == ls.adjoint_offsets[key][mi])


@pytest.mark.parametrize("regulator", [False, True])
def test_rail_field_is_the_current_weighted_mix(regulator):
    """One field per rail: by linearity it is Σ wₖλₖ, wₖ = Iₖ/ΣI - so every
    layer's value is the same mix of the per-load values. Each load keeps
    its own objective."""
    per_load, prob, _ = _solve(regulator=regulator)
    grouped = S.solve(dataclasses.replace(
        prob, sensitivity_groups=(("rail:R", ("U1", "U2")),)))
    w1, w2 = 3.0 / 4.0, 1.0 / 4.0        # U1 draws 3 A, U2 1 A
    for L in prob.layers:
        want = (w1 * _layer_value_sum(per_load, prob, L.name, "U1")
                + w2 * _layer_value_sum(per_load, prob, L.name, "U2"))
        for key in ("U1", "U2"):
            assert (_layer_value_sum(grouped, prob, L.name, key)
                    == pytest.approx(want, rel=1e-6, abs=1e-10))
    for key in ("U1", "U2"):
        assert _objective(grouped, key) == _objective(per_load, key)
        assert grouped.sensitivity[key]["field_group"] == "rail:R"


def test_batch_size_does_not_change_the_answer(monkeypatch):
    ref, prob, _ = _solve(regulator=True)
    S.set_adjoint_options(batch=1)
    try:
        assert S._ADJOINT_BATCH == 1
        alt, _, _ = _solve(regulator=True)
    finally:
        S.set_adjoint_options(batch=16)
    for key in ("U1", "U2"):
        assert (_field_sum(alt, prob, key)
                == pytest.approx(_field_sum(ref, prob, key), rel=1e-9))


def test_adjoint_units_weights_and_sharing():
    class _E:
        def __init__(self, amps):
            self.current = amps
    targets = [("A", _E(1.0), 0, 5), ("B", _E(1.0), 0, 5),
               ("C", _E(3.0), 1, 5), ("D", _E(1.0), 2, 5)]
    units = S._adjoint_units(targets, None, (("rail:X", ("C", "D")),),
                             share=True)
    assert units[0] == (((0, 1.0), (5, -1.0)), ["A", "B"])
    rhs, keys = units[1]
    assert keys == ["C", "D"]
    assert dict(rhs) == pytest.approx({1: 0.75, 2: 0.25, 5: -1.0})
    assert len(S._adjoint_units(targets, None, share=False)) == 4
