"""The self-check on every solve (:mod:`fypa.selfcheck`).

Conservation laws hold on any board, so the check has to come out clean on
every correct solve - the code-built validation boards, both Sandbox designs,
an electro-thermal solve - and has to notice a solution that was tampered
with. It must also never raise an alarm that is not one: a solution it cannot
reproduce the terminals of is "not checked", not a warning.
"""
from __future__ import annotations

import dataclasses
import json
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
from shapely.geometry import box

from fypa import selfcheck
from fypa.validation import core, current_density, via_current
from pdnsolver import problem as P
from pdnsolver import solver as S

REPO_ROOT = Path(__file__).resolve().parent.parent
SANDBOX = REPO_ROOT / "ExampleDesigns" / "Sandbox" / "Sandbox.PrjPcb"
KICAD_SANDBOX = (REPO_ROOT / "ExampleDesigns" / "KiCad_Sandbox"
                 / "KiCad_Sandbox.kicad_pcb")


@pytest.fixture(autouse=True)
def _check_every_solve(monkeypatch):
    """These tests solve the same boards again and again in one process, so
    with the default choice every solve after the first would reuse a mesh
    and skip the check. The choices are tested in test_selfcheck_mode.py."""
    monkeypatch.delenv(selfcheck.LEGACY_ENV, raising=False)
    monkeypatch.setenv(selfcheck.MODE_ENV, selfcheck.ALWAYS)
    monkeypatch.setattr(selfcheck, "_override", None)


def _build(module, case):
    """Run one validation case and return what it solved, as
    ``(layers, networks, Solved)`` per solve."""
    seen = []
    real = module.solve

    def spy(layers, networks, mesh_size=None):
        solved = real(layers, networks, mesh_size)
        seen.append((layers, networks, solved))
        return solved

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(module, "solve", spy)
        case()
    assert seen, f"{case.__name__} solved nothing"
    return seen


def _ladder():
    """The via ladder: two strips joined by eight vias, 1 A end to end."""
    (built,) = _build(via_current, via_current.via_ladder)
    return built


# --- (a) code-built boards ---------------------------------------------------------

@pytest.mark.parametrize(("module", "name", "resistors"), [
    (via_current, "via_ladder", 8),
    (via_current, "ring_of_vias", 6),
    (via_current, "unequal_vias", 2),
    (via_current, "via_through_three_layers", 2),
    (current_density, "straight_strip", 0),
    (current_density, "round_hole", 0),
    # Each terminal sits on two layers, joined by a 10 nano-ohm link.
    (current_density, "two_layers_in_parallel", 2),
])
def test_code_built_boards_balance(module, name, resistors):
    for _layers, _networks, solved in _build(module, getattr(module, name)):
        check = selfcheck.check_solution(solved.solution)
        assert check.status == selfcheck.OK, check
        assert not check.issues and not check.reason
        # 1 A boards: the limit is 1 uA, real solves sit far below it.
        assert check.current_limit_a == pytest.approx(
            1e-6 * check.load_current_a)
        assert check.leak_worst_a < 1e-10
        assert check.leak_net_a < 1e-10
        # Every load and every via or link is checked, none skipped.
        assert check.loads_checked == check.loads >= 1
        assert check.resistors_checked == check.resistors == resistors
        assert not check.loads_skipped and not check.resistors_skipped
        assert check.load_mismatch_a < 1e-8
        assert check.resistor_mismatch_a < 1e-8
        # The current density map integrates to the solver's own V' K V.
        assert check.copper_loss_w > 0
        assert abs(check.field_mismatch) < 1e-12
        assert abs(check.balance_mismatch) < 1e-9
        assert check.clamped_triangles == 0
        # Whole-board power: what the current sources put in is the copper
        # loss plus the loss in the vias (a source "takes" negative power).
        assert check.loads_in_power == check.loads
        assert -check.load_power_w == pytest.approx(
            check.copper_loss_w + check.resistor_loss_w, rel=1e-8)


def test_three_layer_via_checks_hops_that_share_a_pad():
    """The two hops of one via share its drill patch on the middle layer:
    that row closes on both hops together, so neither is skipped."""
    ((_layers, networks, solved),) = _build(
        via_current, via_current.via_through_three_layers)
    check = selfcheck.check_solution(solved.solution)
    assert check.resistors_checked == 2
    hops = [e for net in networks for e in net.elements
            if isinstance(e, P.Resistor) and e.heat_source]
    assert len(hops) == 2
    # 1 A through the upper hop, 0.6 A through the lower one.
    expected = sum(i * i * hop.resistance for i, hop in zip((1.0, 0.6), hops))
    assert check.resistor_loss_w == pytest.approx(expected, rel=1e-3)


# --- (b) a solution that is not self-consistent is flagged ------------------------

def test_perturbed_interior_potentials_are_flagged():
    _layers, _networks, solved = _ladder()
    ls = solved.solution.layer_solutions[0]
    xy = np.asarray(ls.meshes[0]._source_xys)
    # Between the feed pad (x < 1) and the first via (x = 5): plain copper.
    pick = np.flatnonzero((xy[:, 0] > 2.0) & (xy[:, 0] < 3.0))[:3]
    assert pick.size == 3
    ls.potentials[0].values[pick] += 1e-8          # 10 nV
    check = selfcheck.check_solution(solved.solution)
    assert check.status == selfcheck.WARN
    assert any("not conserved in the copper" in s for s in check.issues)
    assert check.leak_worst_a > 10 * check.current_limit_a
    assert check.leak_worst_layer == "L1"
    assert check.leak_worst_xy is not None
    assert 1.5 < check.leak_worst_xy[0] < 3.5


def test_a_load_current_the_copper_does_not_carry_is_flagged():
    _layers, networks, solved = _ladder()
    drive = networks[-1]
    i = next(k for k, e in enumerate(drive.elements)
             if isinstance(e, P.CurrentSource))
    drive.elements[i] = dataclasses.replace(drive.elements[i], current=1.001)
    check = selfcheck.check_solution(solved.solution)
    assert check.status == selfcheck.WARN
    assert any("load's set current" in s for s in check.issues)
    assert check.load_mismatch_a == pytest.approx(1e-3, rel=1e-3)
    # The copper itself is still consistent.
    assert not any("not conserved" in s for s in check.issues)


def test_a_via_resistance_that_does_not_match_its_current_is_flagged():
    _layers, networks, solved = _ladder()
    hop = networks[0].elements[0]
    assert isinstance(hop, P.Resistor)
    networks[0].elements[0] = dataclasses.replace(
        hop, resistance=hop.resistance * 1.05)
    check = selfcheck.check_solution(solved.solution)
    assert check.status == selfcheck.WARN
    assert any("via or series resistor" in s for s in check.issues)


def test_a_current_density_map_that_does_not_match_the_solve_is_flagged():
    _layers, _networks, solved = _ladder()
    solved.solution.layer_solutions[0].power_densities[0].values *= 1.01
    check = selfcheck.check_solution(solved.solution)
    assert check.status == selfcheck.WARN
    assert any("current density map" in s for s in check.issues)
    assert 1e-3 < check.field_mismatch < 1e-2


# --- no alarm that is not one -------------------------------------------------------

def test_solution_checked_with_larger_pads_than_it_was_solved_with(monkeypatch):
    """Guard 1: the pads rebuilt for it take in vertices at other potentials."""
    _layers, _networks, solved = _ladder()
    monkeypatch.setattr(S, "_PAD_MEMBERSHIP_EPS_MM", 0.3)
    check = selfcheck.check_solution(solved.solution)
    assert check.status == selfcheck.NOT_CHECKED
    assert "other terminals" in check.reason


def test_solution_checked_with_smaller_pads_than_it_was_solved_with(monkeypatch):
    """Guard 2: vertices outside the rebuilt pads carry current, but each
    still holds the potential of the pad it was solved in."""
    monkeypatch.setattr(S, "_PAD_MEMBERSHIP_EPS_MM", 0.3)
    _layers, _networks, solved = _ladder()
    monkeypatch.setattr(S, "_PAD_MEMBERSHIP_EPS_MM",
                        S.PAD_MEMBERSHIP_EPS_MM_DEFAULT)
    check = selfcheck.check_solution(solved.solution)
    assert check.status == selfcheck.NOT_CHECKED
    assert "other terminals" in check.reason


def test_unattached_connection_is_not_warned_about_twice():
    """A connection on a layer with no meshed copper: the solver warns and
    leaves its node without copper. The check must come to the same
    attachment without repeating the warning, and without touching the
    process-wide warning filters."""
    import warnings

    layers, networks, _solved = _ladder()
    stray = core.layer(box(100, 100, 101, 101), "STRAY")      # no terminal on it
    top = layers[0]
    on_top, floating = P.NodeID(), P.NodeID()
    probe = P.Network(
        [P.Connection(layer=top, point=box(2, 0.25, 2.5, 0.75).centroid,
                      node_id=on_top, region=box(2, 0.25, 2.5, 0.75)),
         P.Connection(layer=stray, point=box(50, 50, 51, 51).centroid,
                      node_id=floating)],
        [P.Resistor(a=on_top, b=floating, resistance=1.0)])
    with pytest.warns(S.SolverWarning, match="left unattached"):
        solved = core.solve([*layers, stray], [*networks, probe])
    filters = list(warnings.filters)
    with warnings.catch_warnings(record=True) as seen:
        warnings.simplefilter("always")
        check = selfcheck.check_solution(solved.solution)
    assert not seen
    assert warnings.filters == filters
    assert check.status == selfcheck.OK, check
    assert check.resistors_skipped == {selfcheck.SKIP_LINK: 1}
    assert check.resistors_checked == 8 and check.loads_checked == 1


@pytest.mark.parametrize("broken", [
    None,
    object(),
    SimpleNamespace(problem=SimpleNamespace(layers=[], networks=[]),
                    layer_solutions=None),
    SimpleNamespace(problem=SimpleNamespace(layers=[], networks=[]),
                    layer_solutions=[]),
])
def test_never_raises(broken):
    check = selfcheck.check_solution(broken)
    assert check.status == selfcheck.NOT_CHECKED and check.reason
    assert selfcheck.report_rows(check) == [
        ("Verdict", f"Not checked: {check.reason}.")]


def test_a_lean_solution_is_not_available():
    from fypa.lean_solution import to_lean_solution

    _layers, _networks, solved = _ladder()
    lean = to_lean_solution(solved.solution)
    assert selfcheck.check_solution(lean).reason == selfcheck.NOT_AVAILABLE


# --- (c) the Sandbox designs ----------------------------------------------------------

def _solve_design(path: Path):
    """``(full solution, lean solution, metadata)`` at the default mesh."""
    from fypa.altium.loader import (
        SolveSettings,
        build_solve_metadata,
        load_project,
        solve_problem_adaptive,
    )
    from fypa.lean_solution import to_lean_solution
    from pdnsolver import mesh as M

    loaded = load_project(path)
    assert loaded.is_solveable, loaded.diagnostic_summary()
    cfg = M.Mesher.Config()
    solution, problem, segments, stubs, per_net_layers, _adaptive = (
        solve_problem_adaptive(loaded, cfg))
    assert isinstance(solution, S.Solution)
    metadata = build_solve_metadata(
        loaded, problem, mesher_config=cfg, solver_info=solution.solver_info,
        via_segment_records=segments, settings=SolveSettings(),
        stub_pieces_by_pair=stubs, per_net_layers=per_net_layers)
    # Module-scoped callers set up before the autouse fixture above, and an
    # earlier test may have solved this board already: check every solve.
    with pytest.MonkeyPatch.context() as patch:
        patch.delenv(selfcheck.LEGACY_ENV, raising=False)
        patch.setenv(selfcheck.MODE_ENV, selfcheck.ALWAYS)
        patch.setattr(selfcheck, "_override", None)
        lean = to_lean_solution(solution)
    return solution, lean, metadata


@pytest.fixture(scope="module")
def sandbox():
    pytest.importorskip("altium_monkey")
    if not SANDBOX.exists():
        pytest.skip(f"example design not present: {SANDBOX}")
    return _solve_design(SANDBOX)


@pytest.fixture(scope="module")
def kicad_sandbox():
    if not KICAD_SANDBOX.exists():
        pytest.skip(f"example design not present: {KICAD_SANDBOX}")
    return _solve_design(KICAD_SANDBOX)


def _assert_design_ok(check: selfcheck.SelfCheck) -> None:
    assert check.status == selfcheck.OK, check
    lim = check.current_limit_a
    assert lim == pytest.approx(1e-6 * check.load_current_a)
    # At least two orders of magnitude inside every limit.
    assert check.leak_worst_a < 1e-2 * lim
    assert check.leak_net_a < 1e-2 * lim
    assert check.loads_checked >= 1 and check.load_mismatch_a < lim
    assert check.resistors_checked >= 1 and check.resistor_mismatch_a < 1e-2 * lim
    assert check.reference_current_a is not None
    assert abs(check.reference_current_a) < lim
    assert abs(check.field_mismatch) < 1e-9
    assert abs(check.balance_mismatch) < 1e-6
    assert check.clamped_area_fraction < 1e-6
    assert check.copper_loss_w > 0 and check.resistor_loss_w > 0


def test_sandbox_is_ok(sandbox):
    solution, lean, _metadata = sandbox
    check = selfcheck.check_solution(solution)
    _assert_design_ok(check)
    # The 1 A loads are checked, and every via hop but those on a source pad.
    assert check.loads >= 12 and check.loads_checked >= 0.9 * check.loads
    assert check.resistors_checked >= 0.9 * check.resistors
    assert check.triangles > 500_000
    # The summary travels with the lean solution, unchanged.
    assert lean.solver_info["self_check"] == check.to_dict()


def test_kicad_sandbox_is_ok(kicad_sandbox):
    solution, lean, _metadata = kicad_sandbox
    check = selfcheck.check_solution(solution)
    _assert_design_ok(check)
    assert check.loads_checked == check.loads == 1
    assert check.resistors_checked == check.resistors == 2
    assert lean.solver_info["self_check"] == check.to_dict()


# --- (d) reciprocity -------------------------------------------------------------------

def test_reciprocity_on_a_two_layer_board_with_vias():
    """The voltage at pad B from 1 A injected at pad A equals the voltage at
    A from 1 A at B. Two solves of one board: both pads and the return are
    present in each, only the currents swap, so the meshes are the same."""
    from fypa.altium import loader as L

    top_shape = box(0, 0, 30, 6).union(box(0, 0, 6, 20))      # an L
    bot_shape = box(0, 0, 30, 20)
    top = core.layer(top_shape, "L1")
    bot = core.layer(bot_shape, "L32")
    z = {1: 0.0175, 32: 1.5525}
    sites = [L._ViaSite(x_mm=x, y_mm=y, span=(1, 32), net_index=0,
                        drill_diameter_mm=d, kind="through")
             for x, y, d in ((3.0, 17.0, 0.3), (15.0, 3.0, 0.5), (27.0, 3.0, 0.2))]
    pad_a = box(1.0, 9.0, 2.0, 10.0)        # top, on the L's upright
    pad_b = box(24.0, 15.0, 25.0, 16.0)     # bottom, far corner
    pad_r = box(13.0, 9.0, 14.0, 10.0)      # bottom, the common return

    def solve(i_a: float, i_b: float):
        vias, _records = L._coupling_networks(
            sites, {(1, 0): top, (32, 0): bot}, z, plating_thickness_mm=0.025)
        return core.solve([top, bot], vias + [
            core.drive([(top, pad_a)], [(bot, pad_r)], i_a),
            core.drive([(bot, pad_b)], [(bot, pad_r)], i_b)])

    from_a = solve(1.0, 0.0)
    from_b = solve(0.0, 1.0)
    z_ba = from_a.v_at(1, 24.5, 15.5) - from_a.v_at(1, 13.5, 9.5)
    z_ab = from_b.v_at(0, 1.5, 9.5) - from_b.v_at(1, 13.5, 9.5)
    assert z_ba > 1e-5                       # a real transfer resistance
    assert z_ab == pytest.approx(z_ba, rel=1e-4)
    # The driving-point resistances differ, so the match above is not trivial.
    r_a = from_a.v_at(0, 1.5, 9.5) - from_a.v_at(1, 13.5, 9.5)
    r_b = from_b.v_at(1, 24.5, 15.5) - from_b.v_at(1, 13.5, 9.5)
    assert abs(r_a - r_b) > 0.1 * r_b
    for solved in (from_a, from_b):
        check = selfcheck.check_solution(solved.solution)
        assert check.status == selfcheck.OK, check
        assert check.loads_checked == 2 and check.resistors_checked == 3


# --- sources, a regulator, and round-off at low current --------------------------------

def _regulator_board(v_in: float, amps: float):
    """An input rail fed by a voltage source, a regulator (1 V out, gain
    0.25) onto an output rail, a load at the far end, a ground under all."""
    rail_in = core.layer(box(0, 0, 20, 2), "IN")
    rail_out = core.layer(box(0, 0, 20, 2), "OUT")
    ground = core.layer(box(-2, -2, 22, 4), "GND")
    left, right = box(0, 0.5, 1, 1.5), box(19, 0.5, 20, 1.5)

    def conn(layer, region, node):
        return P.Connection(layer=layer, point=region.centroid, node_id=node,
                            region=region)

    n = [P.NodeID() for _ in range(8)]
    source = P.Network(
        [conn(rail_in, left, n[0]), conn(ground, left, n[1])],
        [P.VoltageSource(p=n[0], n=n[1], voltage=v_in)])
    regulator = P.Network(
        [conn(rail_in, right, n[2]), conn(ground, right, n[3]),
         conn(rail_out, right, n[4]), conn(ground, box(19, 2.2, 20, 3.2), n[5])],
        [P.VoltageRegulator(v_p=n[4], v_n=n[5], s_f=n[2], s_t=n[3],
                            voltage=1.0, gain=0.25)])
    load = P.Network(
        [conn(rail_out, left, n[6]), conn(ground, box(0, 2.2, 1, 3.2), n[7])],
        [P.CurrentSource(f=n[6], t=n[7], current=amps)])
    return core.solve([rail_in, rail_out, ground], [source, regulator, load])


def test_board_with_a_source_and_a_regulator():
    """Sources and regulators are never checked themselves (their current is
    not stored), and a pad they sit on is left open. The load is on pads of
    its own, so it closes."""
    check = selfcheck.check_solution(_regulator_board(5.0, 2.0).solution)
    assert check.status == selfcheck.OK, check
    assert check.other_elements == 2
    assert check.loads_checked == check.loads == 1
    assert check.load_mismatch_a < 1e-8
    assert check.loads_in_power == 1
    assert check.load_power_w == pytest.approx(2.0, rel=0.02)   # 2 A at ~1 V
    assert not check.within_roundoff


@pytest.mark.filterwarnings("ignore:Ground node current:Warning")
@pytest.mark.parametrize(("v_in", "amps"), [(48.0, 1e-3), (48.0, 1e-6)])
def test_round_off_at_low_current_is_not_a_fault(v_in, amps):
    """A high rail voltage with almost no load current: the round-off of the
    solve (set by the voltage) is then larger than a millionth of the load
    current. Each figure is judged against its own equation's round-off, so
    the check stays quiet, and says that it did so."""
    check = selfcheck.check_solution(_regulator_board(v_in, amps).solution)
    assert check.status == selfcheck.OK, check
    assert check.current_limit_a == selfcheck.CURRENT_FLOOR_A
    assert max(check.leak_net_a, abs(check.reference_current_a or 0.0)) > \
        check.current_limit_a
    assert check.within_roundoff
    assert "Round-off" in dict(selfcheck.report_rows(check))


# --- (e) the electro-thermal path -----------------------------------------------------

def _heated_ladder():
    """The via ladder solved electro-thermally: an 82 K peak rise."""
    layers, networks, _solved = _ladder()
    S.free_mesh_assembly_cache()
    solution = S.solve(
        P.Problem(layers=layers, networks=networks),
        thermal=S.ThermalConfig(enabled=True, heat_transfer_w_per_m2k=20.0))
    assert solution.solver_info.thermal_iterations > 0
    assert solution.solver_info.max_temperature_rise_c > 10.0
    return layers, solution


def test_electrothermal_solve_balances_with_its_own_conductance():
    """After the electro-thermal loop each triangle has its own conductance.
    The check uses it for ``V' K V`` and takes the saved power density as it
    stands, so the two agree only because that density is the heated
    copper's."""
    _layers, solution = _heated_ladder()
    check = selfcheck.check_solution(solution)
    assert check.status == selfcheck.OK, check
    assert check.thermal
    assert check.leak_worst_a < 1e-10
    assert check.loads_checked == 1 and check.resistors_checked == 8
    assert abs(check.field_mismatch) < 1e-12
    assert abs(check.balance_mismatch) < 1e-9
    assert -check.load_power_w == pytest.approx(
        check.copper_loss_w + check.resistor_loss_w, rel=1e-8)
    # The loss is the saved map's own sum, with nothing applied to it.
    saved = 0.0
    for ls in solution.layer_solutions:
        for msh, power in zip(ls.meshes, ls.power_densities, strict=True):
            p = np.asarray(msh._source_xys)[np.asarray(msh._source_tris)]
            e1, e2 = p[:, 1] - p[:, 0], p[:, 2] - p[:, 0]
            saved += float(np.sum(power.values * 0.5 * np.abs(
                e1[:, 0] * e2[:, 1] - e1[:, 1] * e2[:, 0])))
    assert check.copper_loss_w == pytest.approx(saved, rel=1e-12)
    assert any("electrothermal" in text
               for _label, text in selfcheck.report_rows(check))


def test_a_map_worked_out_with_unheated_copper_is_flagged():
    """The fault this check found: the voltages solved with the heated
    copper's conductance, the saved density worked out with the layer's.
    On the ladder that map sums 6.7 % high."""
    layers, solution = _heated_ladder()
    for layer, ls in zip(layers, solution.layer_solutions, strict=True):
        for power, heated in zip(ls.power_densities, ls.tri_conductances, strict=True):
            power.values *= layer.conductance / heated
    check = selfcheck.check_solution(solution)
    assert check.status == selfcheck.WARN
    assert any("current density map" in s for s in check.issues)
    # (8.938 - 8.380) / 8.938 mW.
    assert check.field_mismatch == pytest.approx(0.0624, abs=0.001)


# --- the summary that travels with a solve ----------------------------------------------

def test_summary_round_trips_and_ignores_unknown_keys():
    _layers, _networks, solved = _ladder()
    check = selfcheck.check_solution(solved.solution)
    data = json.loads(json.dumps(check.to_dict()))        # JSON-safe
    assert selfcheck.SelfCheck.from_dict({**data, "added_later": 1}) == check
    assert selfcheck.SelfCheck.from_dict(None).status == selfcheck.NOT_CHECKED
    assert selfcheck.SelfCheck.from_dict({"status": "?"}).status == \
        selfcheck.NOT_CHECKED
    # The same solution always gives the same summary, whether or not the
    # solver still holds the vertex trees of the solve.
    meshes = [m for ls in solved.solution.layer_solutions for m in ls.meshes]
    assert len(meshes) == 2
    assert selfcheck._solve_kdtrees(S, meshes, [0, 1]) is not None
    assert selfcheck.check_solution(solved.solution) == check
    S.free_mesh_assembly_cache()
    assert selfcheck._solve_kdtrees(S, meshes, [0, 1]) is None
    assert selfcheck.check_solution(solved.solution) == check
    # Round-off figures are kept short, so a last-bit change between two
    # solves of one board does not show.
    for name in selfcheck._ROUNDOFF_FIGURES:
        value = getattr(check, name)
        assert value == float(f"{value:.4g}")


def test_lean_conversion_carries_the_check(monkeypatch):
    from fypa.lean_solution import to_lean_solution

    _layers, _networks, solved = _ladder()
    lean = to_lean_solution(solved.solution)
    stored = lean.solver_info["self_check"]
    assert stored["status"] == selfcheck.OK
    assert selfcheck.for_report(lean) == selfcheck.SelfCheck.from_dict(stored)
    # A full solution is checked on the spot.
    assert selfcheck.for_report(solved.solution).status == selfcheck.OK

    # FYPA_SELFCHECK=0 still turns it off, and says so: skipped, no figures.
    monkeypatch.setenv("FYPA_SELFCHECK", "0")
    off = to_lean_solution(solved.solution)
    assert off.solver_info["self_check"] == selfcheck.skipped(
        "turned off by FYPA_SELFCHECK=0").to_dict()
    assert selfcheck.for_report(off).status == selfcheck.SKIPPED


def test_warning_is_logged_when_the_solve_is_converted(caplog):
    from fypa.lean_solution import to_lean_solution

    _layers, _networks, solved = _ladder()
    solved.solution.layer_solutions[0].power_densities[0].values *= 1.01
    with caplog.at_level("WARNING", logger="fypa.selfcheck"):
        lean = to_lean_solution(solved.solution)
    assert lean.solver_info["self_check"]["status"] == selfcheck.WARN
    assert any("Solve self-check" in r.getMessage() for r in caplog.records)


# --- the design report -------------------------------------------------------------------

def _report(lean, metadata):
    from fypa.report import build_report

    return build_report(lean, metadata, render_figures=False, topology=False)


def test_report_shows_the_check(kicad_sandbox):
    from fypa.report import report_to_json
    from fypa.report.html import render_html
    from fypa.report.pdf import render_pdf

    _solution, lean, metadata = kicad_sandbox
    report = _report(lean, metadata)
    assert report.self_check.status == selfcheck.OK
    assert not [f for f in report.design_findings if f.code == "self-check"]

    html = render_html(report)
    assert '<h3 id="self-check">Solve self-check</h3>' in html
    assert "OK. Current and power balance on this solve." in html
    for label in ("Current in the copper", "Loads", "Vias and series resistors",
                  "Sources against loads", "Power", "Sliver triangles"):
        assert f">{label}</td>" in html
    start = html.index('id="self-check"')
    block = html[start:html.index("</table>", start)]
    assert "\u2014" not in block and "\u2013" not in block   # plain hyphens

    data = json.loads(report_to_json(report))
    assert data["self_check"]["status"] == "ok"
    assert data["self_check"]["loads_checked"] == 1
    assert data["self_check"]["resistors_checked"] == 2
    assert data["self_check"] == lean.solver_info["self_check"]

    assert render_pdf(report)[:5] == b"%PDF-"


def test_report_of_a_solve_saved_without_the_check(kicad_sandbox):
    from fypa.report import report_to_json
    from fypa.report.html import render_html

    _solution, lean, metadata = kicad_sandbox
    info = {k: v for k, v in lean.solver_info.items() if k != "self_check"}
    old = dataclasses.replace(lean, solver_info=info)
    report = _report(old, metadata)
    assert report.self_check.status == selfcheck.NOT_CHECKED
    assert "Not checked: not available for this saved solve." in render_html(report)
    assert not [f for f in report.design_findings if f.code == "self-check"]
    assert json.loads(report_to_json(report))["self_check"]["status"] == \
        "not checked"


def test_report_warns_when_a_balance_does_not_close(kicad_sandbox):
    from fypa.report.html import render_html
    from fypa.report.model import WARN

    _solution, lean, metadata = kicad_sandbox
    issue = ("Current is not conserved in the copper: 1.2 mA appears at one "
             "vertex on F.Cu|+5V near (1.00, 2.00) mm, away from any pad or "
             "via (limit 1 µA).")
    stored = {**lean.solver_info["self_check"], "status": "warn",
              "issues": [issue]}
    bad = dataclasses.replace(
        lean, solver_info={**lean.solver_info, "self_check": stored})
    report = _report(bad, metadata)
    (finding,) = [f for f in report.design_findings if f.code == "self-check"]
    assert finding.severity == WARN
    assert finding.title == "Solve self-check: a balance does not close"
    assert issue in finding.detail
    assert report.count(WARN) >= 1
    html = render_html(report)
    assert "Solve self-check: a balance does not close" in html
    assert "Warning. " + issue in html
