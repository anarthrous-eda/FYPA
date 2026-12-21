"""Coupled electro-thermal solve: analytic validation and opt-in guarantees.

Copper resistivity rises ~0.39 %/K, so a rail dissipating real power is more
resistive than an isothermal solve assumes - and the error compounds, because
the extra resistance dissipates more power. ``solver.ThermalConfig`` turns on
a fixed-point loop that models this.

A uniform strip is the one geometry where the loop's fixed point can be solved
in closed form, so it pins the physics exactly. With sheet current density
``j = I/W`` [A/mm] the areal power density is ``p = j^2 * Rs(T)`` and the local
rise is ``dT = p * 1e6 / h``, giving

    dT = j^2 * Rs20 * r_th / (1 - j^2 * Rs20 * alpha * r_th),   r_th = 1e6 / h

and a hot resistance of ``R(T) = R20 * (1 + alpha * dT)``.
"""
from __future__ import annotations

import numpy as np
import pytest
from shapely.geometry import MultiPolygon, Point, box

from pdnsolver import problem as P
from pdnsolver import solver as S

SIGMA_S_PER_MM = 5.95e4      # copper conductivity
THICKNESS_MM = 0.035         # 1 oz finished copper
_CU = SIGMA_S_PER_MM * THICKNESS_MM      # sheet conductance, S
RS = 1.0 / _CU                           # sheet resistance, ohm/sq
ALPHA = 0.00393                          # /K

# 2 A on a 2 mm-wide 1 oz trace - ~1 A/mm, a realistically warm rail. Far
# above this the closed form runs away (the denominator approaches zero) and
# the trace would not survive in reality either.
WIDTH_MM, LENGTH_MM, PAD_MM, CURRENT_A = 2.0, 100.0, 0.5, 2.0


def _solve_strip(current_a: float = CURRENT_A,
                 thermal: S.ThermalConfig | None = None,
                 width_mm: float = WIDTH_MM):
    """Solve a strip with full-width equipotential end pads; return
    ``(solution, resistance_ohm)``."""
    layer = P.Layer(shape=MultiPolygon([box(0.0, 0.0, LENGTH_MM, width_mm)]),
                    name="strip", conductance=_CU)
    src, snk = P.NodeID(), P.NodeID()
    net = P.Network(
        connections=[
            P.Connection(layer=layer, point=Point(0.01, width_mm / 2),
                         node_id=src, region=box(0.0, 0.0, PAD_MM, width_mm)),
            P.Connection(layer=layer, point=Point(LENGTH_MM - 0.01, width_mm / 2),
                         node_id=snk,
                         region=box(LENGTH_MM - PAD_MM, 0.0, LENGTH_MM, width_mm)),
        ],
        elements=[P.CurrentSource(f=src, t=snk, current=current_a)],
    )
    sol = S.solve(
        P.Problem(layers=[layer], networks=[net], project_name="thermal"),
        thermal=thermal,
    )
    vals = np.concatenate([np.asarray(zf.values, np.float64)
                           for ls in sol.layer_solutions for zf in ls.potentials])
    return sol, float(vals.max() - vals.min()) / current_a


def _analytic(h_w_per_m2k: float, current_a: float = CURRENT_A,
              width_mm: float = WIDTH_MM) -> tuple[float, float]:
    """Closed-form ``(temperature_rise_k, hot_resistance_ohm)``."""
    r_th = 1.0e6 / h_w_per_m2k          # K.mm^2/W
    j = current_a / width_mm            # A/mm
    dt = (j * j * RS * r_th) / (1.0 - j * j * RS * ALPHA * r_th)
    r20 = RS * (LENGTH_MM - 2.0 * PAD_MM) / width_mm
    return dt, r20 * (1.0 + ALPHA * dt)


# --------------------------------------------------------------------------
# Opt-in guarantees: the default path must be untouched.
# --------------------------------------------------------------------------

def test_thermal_defaults_to_off():
    assert S.ThermalConfig().enabled is False


def test_omitting_thermal_is_bit_identical_to_disabling_it():
    """A disabled config must not perturb the solve by even one ULP -
    electro-thermal is opt-in, so every existing result has to be reproduced
    exactly."""
    _, r_default = _solve_strip()
    _, r_disabled = _solve_strip(thermal=S.ThermalConfig(enabled=False))
    assert r_default == r_disabled


def test_disabled_thermal_reports_no_iterations():
    sol, _ = _solve_strip(thermal=S.ThermalConfig(enabled=False))
    info = sol.solver_info
    assert info.thermal_iterations == 0
    assert info.max_temperature_rise_c == 0.0
    assert info.thermal_converged is True


def test_disabled_thermal_leaves_temperature_field_empty():
    sol, _ = _solve_strip()
    for ls in sol.layer_solutions:
        assert ls.temperature_rises == []


# --------------------------------------------------------------------------
# Physics.
# --------------------------------------------------------------------------

@pytest.mark.parametrize("h_w_per_m2k", [20.0, 50.0])
def test_temperature_rise_matches_closed_form(h_w_per_m2k):
    """The converged rise must match the scalar fixed point. Tolerance is
    loose (5 %) only because the FEM's end-pad regions are cooler than the
    uniform interior the closed form assumes."""
    cfg = S.ThermalConfig(enabled=True, heat_transfer_w_per_m2k=h_w_per_m2k,
                          alpha_per_c=ALPHA, max_iterations=40,
                          tolerance_c=1e-4)
    sol, _ = _solve_strip(thermal=cfg)
    dt_exact, _ = _analytic(h_w_per_m2k)
    measured = sol.solver_info.max_temperature_rise_c
    rel_err = abs(measured - dt_exact) / dt_exact
    assert rel_err < 0.05, (
        f"h={h_w_per_m2k}: rise {measured:.3f} K deviates {rel_err:.2%} from "
        f"closed form {dt_exact:.3f} K"
    )


@pytest.mark.parametrize("h_w_per_m2k", [20.0, 50.0])
def test_hot_resistance_matches_closed_form(h_w_per_m2k):
    cfg = S.ThermalConfig(enabled=True, heat_transfer_w_per_m2k=h_w_per_m2k,
                          alpha_per_c=ALPHA, max_iterations=40,
                          tolerance_c=1e-4)
    _, r_hot = _solve_strip(thermal=cfg)
    _, r_exact = _analytic(h_w_per_m2k)
    rel_err = abs(r_hot - r_exact) / r_exact
    assert rel_err < 0.01, (
        f"h={h_w_per_m2k}: R_hot {r_hot * 1e3:.4f} mohm deviates "
        f"{rel_err:.2%} from closed form {r_exact * 1e3:.4f} mohm"
    )


def test_self_heating_always_raises_resistance():
    """Sign check - the coupling is positive feedback, never negative."""
    _, r_cold = _solve_strip()
    cfg = S.ThermalConfig(enabled=True, heat_transfer_w_per_m2k=20.0)
    _, r_hot = _solve_strip(thermal=cfg)
    assert r_hot > r_cold


def test_more_current_means_more_heating():
    cfg = S.ThermalConfig(enabled=True, heat_transfer_w_per_m2k=20.0)
    sol_low, r_low = _solve_strip(current_a=0.5, thermal=cfg)
    sol_high, r_high = _solve_strip(current_a=2.0, thermal=cfg)
    assert r_high > r_low
    assert (sol_high.solver_info.max_temperature_rise_c
            > sol_low.solver_info.max_temperature_rise_c)


def test_better_cooling_means_less_heating():
    """Raising the heat-transfer coefficient must cool the board."""
    warm = S.ThermalConfig(enabled=True, heat_transfer_w_per_m2k=20.0)
    cool = S.ThermalConfig(enabled=True, heat_transfer_w_per_m2k=200.0)
    sol_warm, r_warm = _solve_strip(thermal=warm)
    sol_cool, r_cool = _solve_strip(thermal=cool)
    assert (sol_cool.solver_info.max_temperature_rise_c
            < sol_warm.solver_info.max_temperature_rise_c)
    assert r_cool < r_warm


def test_loop_converges_and_reports_it():
    cfg = S.ThermalConfig(enabled=True, heat_transfer_w_per_m2k=20.0,
                          max_iterations=40, tolerance_c=1e-4)
    sol, _ = _solve_strip(thermal=cfg)
    info = sol.solver_info
    assert info.thermal_converged is True
    assert 0 < info.thermal_iterations < 40


def test_temperature_field_is_populated_and_parallel_to_power_density():
    cfg = S.ThermalConfig(enabled=True, heat_transfer_w_per_m2k=20.0)
    sol, _ = _solve_strip(thermal=cfg)
    seen = 0
    for ls in sol.layer_solutions:
        assert len(ls.temperature_rises) == len(ls.power_densities)
        for rise, power in zip(ls.temperature_rises, ls.power_densities):
            assert rise.values.size == power.values.size
            assert np.all(np.isfinite(rise.values))
            assert np.all(rise.values >= 0.0)
            seen += 1
    assert seen > 0, "no meshes carried a temperature field"


def test_runaway_heating_is_clamped_and_warned():
    """An unphysically low heat-transfer coefficient would otherwise drive
    the conductance toward zero and the matrix singular."""
    cfg = S.ThermalConfig(enabled=True, heat_transfer_w_per_m2k=0.5,
                          max_rise_c=150.0, max_iterations=6)
    with pytest.warns(S.SolverWarning, match="rise clamp"):
        sol, _ = _solve_strip(thermal=cfg)
    assert sol.solver_info.max_temperature_rise_c <= 150.0 + 1e-9


def test_zero_heat_transfer_is_inert_rather_than_dividing_by_zero():
    """h = 0 means 'no cooling path modelled'; treat it as no rise instead
    of raising."""
    cfg = S.ThermalConfig(enabled=True, heat_transfer_w_per_m2k=0.0,
                          max_iterations=3)
    sol, r = _solve_strip(thermal=cfg)
    _, r_cold = _solve_strip()
    assert sol.solver_info.max_temperature_rise_c == 0.0
    assert r == pytest.approx(r_cold, rel=1e-9)


# --- Anderson acceleration of the temperature update ---------------------------

def test_acceleration_reaches_the_same_fixed_point_in_fewer_solves():
    """A strip hot enough to need several relaxed iterations: the accelerated
    loop stops on the same criterion, sooner, at the same temperature."""
    common = {"enabled": True, "heat_transfer_w_per_m2k": 20.0,
              "max_iterations": 60, "tolerance_c": 1e-3}
    plain, _ = _solve_strip(current_a=2.6, thermal=S.ThermalConfig(
        acceleration_depth=0, **common))
    fast, _ = _solve_strip(current_a=2.6, thermal=S.ThermalConfig(**common))
    assert plain.solver_info.thermal_converged and fast.solver_info.thermal_converged
    assert plain.solver_info.max_temperature_rise_c > 5.0
    assert fast.solver_info.thermal_iterations < plain.solver_info.thermal_iterations
    assert fast.solver_info.max_temperature_rise_c == pytest.approx(
        plain.solver_info.max_temperature_rise_c, abs=5 * common["tolerance_c"])


def test_acceleration_off_is_the_plain_relaxed_iteration():
    """Depth 0 keeps the original update, whose first step from zero moves
    0.7 of the way to the isothermal rise. The accelerated loop takes that
    first step in full."""
    one = {"enabled": True, "heat_transfer_w_per_m2k": 20.0,
           "max_iterations": 1, "tolerance_c": 1e-9}
    with pytest.warns(S.SolverWarning, match="did not converge"):
        plain, _ = _solve_strip(thermal=S.ThermalConfig(acceleration_depth=0, **one))
    with pytest.warns(S.SolverWarning, match="did not converge"):
        full, _ = _solve_strip(thermal=S.ThermalConfig(**one))
    assert S.ThermalConfig().relaxation == 0.7
    assert plain.solver_info.max_temperature_rise_c == pytest.approx(
        0.7 * full.solver_info.max_temperature_rise_c, rel=1e-9)


def test_anderson_steps_and_restart():
    """On a linear contraction the accelerated iterate lands on the fixed
    point at once. A step that makes the mismatch grow drops the history
    and falls back to the damped step."""
    target = np.array([3.0, -1.0, 2.0])
    g = lambda x: 0.4 * x + 0.6 * target  # noqa: E731
    acc = S._Anderson(2, 0.7)
    x = np.zeros(3)
    x = acc.step(x, g(x) - x)                 # no history: the full step
    np.testing.assert_allclose(x, g(np.zeros(3)))
    x = acc.step(x, g(x) - x)                 # one difference: exact here
    np.testing.assert_allclose(x, target, atol=1e-12)
    assert acc.restarts == 0

    acc = S._Anderson(2, 0.7)
    x0 = np.zeros(3)
    x1 = acc.step(x0, np.ones(3))
    grown = 2.0 * np.ones(3)
    x2 = acc.step(x1, grown)                  # the mismatch grew
    assert acc.restarts == 1 and acc._df == []
    np.testing.assert_allclose(x2, x1 + 0.7 * grown)


# --- What is saved with an electro-thermal solve --------------------------------
#
# The loop ends with one conductance per triangle, the heated copper's, and
# the voltages are solved with it. The saved power density, and everything
# read from it, has to be that copper's too. Worked out with the layer's
# unheated conductance it reads high by 1 + alpha * rise: 10 % on this strip.

_HEATED = {"enabled": True, "heat_transfer_w_per_m2k": 20.0,
           "alpha_per_c": ALPHA, "max_iterations": 40, "tolerance_c": 1e-4}


def _triangles(sol):
    """Every triangle of a one-layer solve: ``(area, |grad V|^2, saved power
    density, saved conductance, saved rise, potentials)``. The gradient is
    taken here from voltage differences, not with the solver's kernel."""
    (ls,) = sol.layer_solutions
    area, grad_sq, power, cond, rise, volts = [], [], [], [], [], []
    for i, msh in enumerate(ls.meshes):
        xy = np.asarray(msh._source_xys, np.float64)
        tris = np.asarray(msh._source_tris, np.int64)
        v = np.asarray(ls.potentials[i].values, np.float64)
        ax, ay = (xy[tris[:, 0]] - xy[tris[:, 2]]).T
        bx, by = (xy[tris[:, 1]] - xy[tris[:, 2]]).T
        da, db = v[tris[:, 0]] - v[tris[:, 2]], v[tris[:, 1]] - v[tris[:, 2]]
        det = ax * by - bx * ay
        area.append(0.5 * np.abs(det))
        grad_sq.append(((by * da - ay * db) ** 2 + (ax * db - bx * da) ** 2) / det ** 2)
        power.append(np.asarray(ls.power_densities[i].values, np.float64))
        cond.append(np.asarray(ls.tri_conductances[i], np.float64))
        rise.append(np.asarray(ls.temperature_rises[i].values, np.float64))
        volts.append(v)
    return tuple(np.concatenate(part) for part in (area, grad_sq, power, cond, rise, volts))


def _assert_saved_fields_are_the_heated_coppers(sol, current_a, sheet_s):
    area, grad_sq, power, cond, rise, volts = _triangles(sol)
    assert rise.max() > 5.0
    # The conductance the solve ended with: the layer's at each triangle's
    # own temperature (the ambient is the 20 C reference).
    np.testing.assert_allclose(cond, sheet_s / (1.0 + ALPHA * rise), rtol=1e-12)
    # Triangle by triangle the saved density is that conductance times
    # |grad V|^2 ...
    np.testing.assert_allclose(power, cond * grad_sq, rtol=1e-10, atol=0.0)
    # ... so its sum is the power the source puts in.
    power_in = current_a * float(volts.max() - volts.min())
    assert float(np.sum(power * area)) == pytest.approx(power_in, rel=1e-9)
    # The unheated conductance would not balance.
    assert float(np.sum(sheet_s * grad_sq * area)) > 1.03 * power_in


def test_saved_power_density_is_the_heated_coppers(caplog, monkeypatch):
    """On a first solve, on a value-only re-solve (mesh and Laplacian from
    the cache) and on a re-solve with another copper weight (mesh from the
    cache, Laplacian rebuilt)."""
    import sys

    cfg = S.ThermalConfig(**_HEATED)
    S.free_mesh_assembly_cache()
    with caplog.at_level("INFO", logger="pdnsolver.solver"):
        first, _ = _solve_strip(thermal=cfg)
        assert "Reusing" not in caplog.text
        _assert_saved_fields_are_the_heated_coppers(first, CURRENT_A, _CU)

        again, _ = _solve_strip(current_a=1.5, thermal=cfg)
        assert "value-only re-solve" in caplog.text
        _assert_saved_fields_are_the_heated_coppers(again, 1.5, _CU)

        monkeypatch.setattr(sys.modules[__name__], "_CU", 1.5 * _CU)
        thicker, _ = _solve_strip(thermal=cfg)
        assert "rebuilding Laplacian" in caplog.text
        _assert_saved_fields_are_the_heated_coppers(thicker, CURRENT_A, _CU)
    S.free_mesh_assembly_cache()


def test_isothermal_solve_saves_the_layers_own_conductance():
    """No per-triangle conductance, and the density is the layer's times
    |grad V|^2: the electro-thermal branch is not taken."""
    S.free_mesh_assembly_cache()
    sol, _ = _solve_strip()
    (ls,) = sol.layer_solutions
    assert ls.tri_conductances == []
    for i, msh in enumerate(ls.meshes):
        expected = S._power_density_kernel(
            np.asarray(msh._source_xys), np.asarray(msh._source_tris),
            np.asarray(ls.potentials[i].values), _CU)
        assert ls.power_densities[i].values.tobytes() == expected.tobytes()


def test_readers_of_the_saved_map_see_the_heated_copper():
    """A set current along a uniform strip: the current density is I / (W t)
    whatever the temperature, and the copper loss is the power put in. Read
    through the heatmap's values, the Nodes table, the report's layer
    figures, What-If's loss and the ParaView fields."""
    from fypa import whatif
    from fypa.lean_solution import current_density_power, to_lean_solution
    from fypa.report.collect import _Context
    from fypa.report.model import ReportSettings
    from fypa.solution_sampling import SolutionSampler, compute_node_rows
    from fypa.viewer.display import _current_density_per_vertex
    from pdnsolver.vtu_fields import per_vertex_fields

    S.free_mesh_assembly_cache()
    sol, _ = _solve_strip(thermal=S.ThermalConfig(**_HEATED))
    assert sol.solver_info.max_temperature_rise_c > 20.0
    lean = to_lean_solution(sol)
    (ls,) = lean.layer_solutions
    xy, tris, v = ls.vertex_xys[0], ls.triangles[0], ls.potentials[0]
    exact_j = CURRENT_A / (WIDTH_MM * THICKNESS_MM)          # 28.57 A/mm^2
    power_in = CURRENT_A * float(v.max() - v.min())
    # Clear of the end pads, where the copper is cooler and carries nothing.
    mid = (xy[:, 0] > 20.0) & (xy[:, 0] < 80.0)
    # The conductivity the solve used, whatever a test before this left set.
    metadata = {
        "stackup": [{"name": "strip", "layer_id": 1}],
        "physics_constants": {"copper_conductivity_S_per_mm": SIGMA_S_PER_MM},
        "directives": [{"role": "SINK", "designator": "U1", "terminals": {"P": {
            "pins": [{"layer_id": 1, "net": "", "pad": "1"}]}}}],
    }
    centre = int(np.argmin(np.hypot(xy[:, 0] - LENGTH_MM / 2, xy[:, 1] - WIDTH_MM / 2)))
    pin = metadata["directives"][0]["terminals"]["P"]["pins"][0]
    pin["x_mm"], pin["y_mm"] = float(xy[centre, 0]), float(xy[centre, 1])

    # The heatmap (What-If's difference view builds its values the same way).
    _xy, _tris, heat = whatif.layer_vertex_field(
        lean, 0, _current_density_per_vertex, SIGMA_S_PER_MM)
    np.testing.assert_allclose(heat[mid], exact_j, rtol=1e-6)
    # The Nodes table.
    sampler = SolutionSampler(lean, metadata)
    (row,) = compute_node_rows(sampler, {})
    assert row["current_density"] == pytest.approx(exact_j, rel=1e-6)
    # The report: copper loss, and the per-triangle figures behind its peak.
    ctx = _Context(sampler, metadata, [], {}, {}, {}, ReportSettings())
    stats = ctx.layer_stats("strip", "")
    assert stats["loss"] == pytest.approx(power_in, rel=1e-9)
    ((txy, ttri, _pot, _pd, face_j),) = stats["parts"]
    cx = txy[ttri].mean(axis=1)[:, 0]
    np.testing.assert_allclose(face_j[(cx > 20.0) & (cx < 80.0)], exact_j, rtol=1e-6)
    # What-If's copper loss.
    assert whatif.total_copper_loss_w(lean) == pytest.approx(power_in, rel=1e-9)
    # The ParaView export's fields.
    fields = per_vertex_fields(
        tris, v, ls.power_densities[0], _CU, copper_conductivity=SIGMA_S_PER_MM,
        tri_conductance=ls.tri_conductances[0])
    np.testing.assert_allclose(fields["current_density"][mid], exact_j, rtol=1e-6)
    np.testing.assert_allclose(fields["sheet_current_density"][mid],
                               CURRENT_A / WIDTH_MM, rtol=1e-6)

    # Any other solve has no per-triangle conductance: the readers are handed
    # the saved density itself.
    S.free_mesh_assembly_cache()
    plain = to_lean_solution(_solve_strip()[0]).layer_solutions[0]
    saved = plain.power_densities[0]
    assert current_density_power(plain, 0, saved, _CU) is saved
