"""Decoupling trials retain all the fixed packages at their selected taps."""
from __future__ import annotations

import numpy as np
import pytest

from fypa.acpdn import network, optimise, rail
from fypa.acpdn.setup import AcSetup, Probe, RailAc, Sweep
from fypa.acpdn.vrm import VrmModel


def _pair():
    """Two board nodes joined by a feed, with a regulator at node 0."""
    f = np.geomspace(3e5, 1e8, 123)
    jw = 2j * np.pi * f
    z = np.broadcast_to((0.012 + jw * 0.8e-9)[:, None, None], (len(f), 2, 2)).copy()
    z[:, 1, 1] += 0.007 + jw * 1e-9
    caps = []
    for i in (0, 1):
        name = f"C{i}"
        variants = [optimise.Variant(str(c), j, network.Branch(
            name, i, "cap", c, 0.012, 0.6e-9)) for j, c in enumerate((100e-9, 1e-6))]
        caps.append(optimise.OptCap(name, name, i, variants=variants))
    return optimise.OptProblem(
        f, z, [0, 1, 0], ["U1", "U2", "U3"], [0.3e-9, 0.1e-9, 0.4e-9],
        [(0.5e-9, 200e-9), (0.4e-9, 40e-9), (0.7e-9, 0.0)],
        np.ones((3, len(f))), caps, probe_r_ohm=[0.008, 0.035, 0.009],
        probe_planes=["pad", "die", "plane"])


def _nodal_reference(prob, choice):
    """Stamp two planes and three separate pad/die pairs, independent of
    the optimiser's Z reduction, package loading and rank-one updates."""
    jw = 2j * np.pi * prob.freqs_hz
    y = np.zeros((len(jw), 8, 8), complex)

    def connect(a, b, z):
        g = 1 / z
        y[:, a, a] += g
        y[:, b, b] += g
        y[:, a, b] -= g
        y[:, b, a] -= g

    y[:, 0, 0] = 1 / (0.012 + jw * 0.8e-9)
    connect(0, 1, 0.007 + jw * 1e-9)
    for node, variant in enumerate(choice):
        if variant >= 0:
            c = (100e-9, 1e-6)[variant]
            y[:, node, node] += 1 / (0.012 + jw * 0.6e-9 + 1 / (jw * c))
    measurements = []
    for i, plane in enumerate(prob.probe_ports):
        pad, die = 2 + 2 * i, 3 + 2 * i
        l, c = prob.probe_package[i]
        connect(plane, pad, jw * prob.probe_l_via_h[i])
        connect(pad, die, prob.probe_r_ohm[i] + jw * l)
        y[:, die, die] += jw * c
        measurements.append({"plane": plane, "pad": pad, "die": die}[prob.probe_planes[i]])
    return np.linalg.inv(y)[:, measurements, measurements].T


@pytest.mark.parametrize("planes", [
    ["plane", "die", "pad"], ["die", "pad", "plane"], ["pad", "plane", "die"]])
def test_rank_one_changes_agree_with_independent_nodal_solve(planes):
    prob = _pair()
    prob.probe_planes = planes
    choice = [0, 0]
    state = optimise._State(prob, choice)
    np.testing.assert_allclose(state.probe_z(), _nodal_reference(prob, choice), rtol=1e-9)
    for k, variant in [(0, -1), (1, 1), (0, 0)]:
        choice[k] = variant
        want = _nodal_reference(prob, choice)
        # Isolate each mask in turn to exercise every trial measurement.
        for i in range(len(planes)):
            prob.limits[:] = np.inf
            prob.limits[i] = 0.1
            ratio = optimise._worst(abs(want[i]), prob.limits[i], state.lf)
            assert state.trial_ratio(k, variant) == pytest.approx(ratio, rel=1e-9)
        state.apply(k, variant)
        np.testing.assert_allclose(state.probe_z(), want, rtol=1e-9)


@pytest.mark.parametrize("regulator", ["rl", "open"])
def test_optimiser_keeps_lumped_vias_and_same_node_packages(regulator):
    probes = [Probe(name="U1", package_r_ohm=0.015, package_l_h=0.5e-9,
                    package_c_f=200e-9, reference_plane="pad"),
              Probe(name="U2", package_r_ohm=0.01, package_l_h=0.3e-9,
                    package_c_f=30e-9, reference_plane="die")]
    board = rail.RailInputs("V", 1.0,
                            [rail.CapInput("C1", 1e-6, 0.2e-9, 0.015, l_lumped_h=0.6e-9)],
                            [(p, rail.PortInput(p.name, (), l_via_h=0.4e-9)) for p in probes],
                            None, None)
    settings = RailAc("V", vrm=VrmModel(kind=regulator, r_ohm=0.01, l_h=1e-9),
                      sweep=Sweep(1e5, 1e8), probes=probes)
    result = rail.analyse(board, settings)
    prob = optimise.build_problem(result, {}, AcSetup(), set())
    assert prob is not None
    assert prob.probe_l_via_h == [0.4e-9, 0.4e-9]
    selected = np.searchsorted(result.freqs_hz, prob.freqs_hz)
    want = np.array([curve.z[selected] for curve in result.curves])
    np.testing.assert_allclose(optimise._State(prob, [0]).probe_z(), want, rtol=1e-9)


@pytest.mark.parametrize("level", ["quasi", "plane"])
def test_optimiser_matches_a_new_solve_across_two_plane_pairs(level):
    from fypa.acpdn.setup import Case
    from tests.test_acpdn_multicavity import _inputs, _rail_ac

    inputs, first = _inputs(0.2e-9)
    first.package_l_h = 0.4e-9
    first.package_c_f = 80e-9
    second = Probe(name="U2", reference_plane="pad", package_r_ohm=0.005,
                   package_l_h=0.3e-9, package_c_f=200e-9)
    inputs.probes.append((second, rail.PortInput(
        "U2", ((10., 10.),), l_via_h=0.2e-9, cavity_key=(3, 2))))
    settings = _rail_ac(level)
    cache = rail.CavityCache()
    result = rail.analyse(inputs, settings, cache=cache)
    assert result.level == level and len(result.curves) == 2
    prob = optimise.build_problem(result, {}, AcSetup(), set())
    state = optimise._State(prob, [0, 0])
    state.apply(1, -1)
    updated = rail.analyse(inputs, settings, Case(disabled=["C2"]), cache=cache)
    selected = np.searchsorted(updated.freqs_hz, prob.freqs_hz)
    want = np.array([curve.z[selected] for curve in updated.curves])
    np.testing.assert_allclose(state.probe_z(), want, rtol=1e-7, atol=1e-10)
