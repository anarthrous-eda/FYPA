"""Low-frequency plane currents when via links approach ideal shorts."""

import numpy as np
import pytest

from fypa.acpdn import network, rail
from fypa.acpdn.setup import Probe, Sweep
from fypa.acpdn.vrm import VrmModel
from tests.test_acpdn_multicavity import _inputs, _rail_ac


@pytest.mark.parametrize("l_h", [0., 0.3e-9])
def test_linked_planes_match_two_node_circuit(l_h):
    # The plane capacitance impedance exceeds the tiny via impedance by
    # over 17 orders of magnitude at 1 Hz. Opposite link orientations are
    # intentional, including two ideal shorts in parallel.
    w = 2 * np.pi * np.array([1., 1e3, 1e6, 1e9])
    z = np.zeros((len(w), 2, 2), complex)
    z[:, 0, 0] = 1 / (1j * w * 0.3e-9)
    z[:, 1, 1] = 1 / (1j * w * 0.2e-9)
    branches = [
        network.Branch("L1", 0, "series", port2=1,
                       series=network.SeriesModel(l_h=l_h)),
        network.Branch("L2", 1, "series", port2=0,
                       series=network.SeriesModel(l_h=2 * l_h)),
        network.Branch("VRM", 0, "vrm",
                       vrm=VrmModel(kind="rl", r_ohm=.01, l_h=1e-9)),
    ]
    left = 1 / (1 / z[:, 0, 0] + 1 / (.01 + 1j * w * 1e-9))
    right = z[:, 1, 1]
    link = 1j * w * (2 * l_h / 3)
    total = left + right + link
    expected = np.empty_like(z)
    expected[:, 0, 0] = left * (link + right) / total
    expected[:, 0, 1] = expected[:, 1, 0] = left * right / total
    expected[:, 1, 1] = right * (link + left) / total

    observed = np.empty_like(z)

    def observe(sel, volts):
        observed[sel] = volts

    actual = network.reduce_to_probes(z, branches, [1, 0], w, chunk=1,
                                      observe=observe)
    np.testing.assert_allclose(actual, expected[:, ::-1, ::-1], rtol=1e-8)
    np.testing.assert_allclose(observed, expected[:, :, ::-1], rtol=1e-8)
    fixed = network.reduce_fixed(z, branches, [0, 1], w)
    np.testing.assert_allclose(fixed, expected, rtol=1e-8)
    for i, omega in enumerate(w):
        net = network.probe_currents(z[i], branches, [0, 1], omega)
        np.testing.assert_allclose(z[i] @ net, expected[i], rtol=1e-8)
        single = network.branch_currents(z[i], branches, 1, omega, 2j)
        np.testing.assert_allclose(single, 2j * net[:, 1], rtol=1e-8)


def test_low_frequency_linked_rail_is_reciprocal():
    inputs, probe = _inputs(0.2e-9)
    probe.package_l_h = .4e-9
    probe.package_c_f = 80e-9
    probe.package_r_ohm = .001
    other = Probe(name="U2", reference_plane="pad", package_r_ohm=.005,
                  package_l_h=.3e-9, package_c_f=200e-9)
    inputs.probes.append((other, rail.PortInput(
        "U2", ((10., 10.),), l_via_h=.2e-9, cavity_key=(3, 2))))
    ac = _rail_ac("quasi")
    ac.sweep = Sweep(1., 1e9)
    result = rail.analyse(inputs, ac)
    assert np.all(np.isfinite(result.transfer))
    assert np.all(np.isfinite(result.open_loop[probe.id]))
    diff = abs(result.transfer[:, 0, 1] - result.transfer[:, 1, 0])
    assert diff.max() < 1e-6
    assert diff[result.freqs_hz >= 1e3].max() < 1e-8
    # Both frequencies are in the resistive part of this rail's response.
    # The field calculation must handle the same near-short as the sweep.
    low = rail.map_field(result, probe.id, 1.)
    reference = rail.map_field(result, probe.id, 1e3)
    np.testing.assert_allclose(low, reference, rtol=1e-3)
