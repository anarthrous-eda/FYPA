"""FYPA's AC models against independent programs.

* The lumped and N-port network arithmetic against scikit-rf
  (``studies/lumped_network.py``).
* Plane spreading, via pairs and capacitor mounting against FastHenry
  (``studies/fasthenry_cases.py``).

Both programs' answers are stored in ``studies/*_reference.json``, so
neither is needed here. The marks were set before the comparison was run:
1 % for FastHenry against formulas, 2 % for its own convergence, 5 % for
plane spreading and for one via pair, 20 % for via pairs in parallel, 25 %
for a whole capacitor mounting.

The mounting model was fixed before FastHenry was run on the ``blind``
layouts, so those are the honest test of it. Every case is inside its mark.
The mountings mostly read high; the tests say by how much, so that a change
to the model shows up here.
"""
from __future__ import annotations

import math

import numpy as np
import pytest

from fypa.caploop.partial import microstrip_h_per_mm
from fypa.caploop.tier1 import via_pair_loop_h
from studies import fasthenry_cases as fh
from studies import lumped_network as ln

REF = fh.load_reference()
LUMPED = ln.load_reference()
MOUNT = {c.name: c for c in fh.MOUNT}
BLIND = {c.name: c for c in fh.MOUNT_BLIND}
ALL_MOUNT = MOUNT | BLIND


# ------------------------------------------------- the network, scikit-rf

def test_lumped_reference_says_what_made_it():
    assert LUMPED["program"].startswith("scikit-rf ")
    assert "Not output of the PDN Tool" in LUMPED["circuit"]
    np.testing.assert_allclose(LUMPED["freqs_hz"], ln.FREQS_HZ, rtol=1e-12)


@pytest.mark.parametrize("case", list(ln.CASES))
def test_network_matches_scikit_rf(case):
    z = ln.CASES[case][0]()
    np.testing.assert_allclose(z, ln.reference_z(LUMPED, case), rtol=1e-6)


def test_capacitors_tab_function_matches_scikit_rf():
    np.testing.assert_allclose(ln.fypa_caploop(),
                               ln.reference_z(LUMPED, "lumped"), rtol=1e-6)


def test_lumped_case_has_antiresonances_to_get_wrong():
    mag = np.abs(ln.reference_z(LUMPED, "lumped"))
    peaks = (mag[1:-1] > mag[:-2]) & (mag[1:-1] > mag[2:])
    assert peaks.sum() >= 4


# ------------------------------------------------------- FastHenry itself

def test_fasthenry_reference_says_what_made_it():
    assert "FastHenry 3.0wr" in REF["program"]
    assert "06c2ab71" in REF["program"]
    assert set(REF["mount"]) == set(MOUNT)
    assert set(REF["mount_blind"]) == set(BLIND)


@pytest.mark.parametrize("name", list(fh.CALIBRATION))
def test_fasthenry_matches_formulas(name):
    _, formula, _ = fh.CALIBRATION[name]
    assert REF["calibration"][name]["ph"] == pytest.approx(
        formula() * 1e12, rel=1e-3)          # the mark is 1 %


@pytest.mark.parametrize(("group", "name"), [
    *(("spread", c.name) for c in fh.SPREAD),
    *(("mount", c.name) for c in fh.MOUNT),
    *(("mount_blind", c.name) for c in fh.MOUNT_BLIND)])
def test_fasthenry_grids_are_settled(group, name):
    row = REF[group][name]
    assert row["filaments"] == sorted(row["filaments"])
    assert row["ph"][-1] == pytest.approx(row["ph"][-2],
                                          rel=fh.TOL_CONVERGED)


def test_fasthenry_solvers_agree():
    for row in REF["lu_check"].values():
        assert row["iterative_ph"] == pytest.approx(row["direct_ph"],
                                                    rel=1e-4)


@pytest.mark.parametrize("case", fh.SPREAD, ids=lambda c: c.name)
def test_fasthenry_grid_error_is_small(case):
    """The finest grid solved as a flat network, against the exact double
    sum: how much of a difference from FYPA is the reference's own grid."""
    assert case.flat_network_ph(fh.SPREAD_GRIDS[-1]) == pytest.approx(
        case.double_sum_ph(), rel=0.015)


# ------------------------------------------------ FYPA against FastHenry

@pytest.mark.parametrize("case", fh.SPREAD, ids=lambda c: c.name)
def test_plane_spreading(case):
    want = REF["spread"][case.name]["ph"][-1]
    assert case.fypa_tier2_ph() == pytest.approx(want, rel=fh.TOL_SPREADING)
    assert case.fypa_ac_ph() == pytest.approx(want, rel=fh.TOL_SPREADING)


def test_current_penetration_into_the_planes():
    """The AC levels add the field inside real 35 um copper: +23 % at low
    frequency on a 0.1 mm dielectric, +7 % at 100 MHz. Tier 2 does not."""
    p = REF["penetration"]
    surface = fh.PENETRATION.fypa_ac_ph()
    for f, ph in zip(p["hz"], p["ph_fine"]):
        assert fh.PENETRATION.fypa_ac_ph(f) / surface == pytest.approx(
            ph / p["surface_ph"], rel=0.02)
    assert p["ph_fine"][0] / p["surface_ph"] > 1.2
    assert fh.PENETRATION.fypa_tier2_ph() == pytest.approx(surface, rel=0.01)


@pytest.mark.parametrize("name", ["one", "one_wide"])
def test_via_pair_formula_is_exact(name):
    case = next(c for c in fh.PARALLEL if c.name == name)
    want = REF["parallel"][name]["ph_per_mm_fine"]
    s = math.dist(case.rail[0], case.ret[0])
    assert via_pair_loop_h(1.0, s, case.r) * 1e12 == pytest.approx(
        want, rel=1e-3)


@pytest.mark.parametrize("case", [*fh.PARALLEL, *fh.PARALLEL_BLIND],
                         ids=lambda c: c.name)
def test_via_groups(case):
    group = "parallel" if case in fh.PARALLEL else "parallel_blind"
    row = REF[group][case.name]
    assert row["ph_per_mm_coarse"] == pytest.approx(row["ph_per_mm_fine"],
                                                    rel=fh.TOL_CONVERGED)
    # The mark for groups is 20 %; they are far inside it.
    assert case.fypa_ph_per_mm() == pytest.approx(row["ph_per_mm_fine"],
                                                  rel=0.05)


@pytest.mark.parametrize("depth", ["0.2", "0.5", "1"])
def test_escape_run_per_mm(depth):
    want = REF["strip_ph_per_mm"][depth]
    assert microstrip_h_per_mm(0.5, float(depth)) * 1e12 == pytest.approx(
        want, rel=0.02)


@pytest.mark.parametrize(("name", "low", "high"), [
    ("end_0.2", 0.09, 0.13), ("end_0.5", 0.10, 0.14), ("end_1.0", 0.09, 0.13),
    ("long_0.2", 0.08, 0.13), ("side_0.2", 0.19, 0.24),
    ("in_pad_0.2", 0.11, 0.15), ("in_pad_1.0", 0.13, 0.17),
    ("double_0.2", 0.18, 0.22), ("double_1.0", 0.23, 0.25),
    ("0201_shallow", 0.12, 0.16), ("0603_two_end", -0.06, -0.02),
    ("0603_in_pad", 0.07, 0.11), ("0805_beside", 0.04, 0.08),
    ("1206_three", 0.0, 0.04), ("0603_both_sides", 0.08, 0.12),
    ("0201_both_sides", 0.16, 0.20), ("0201_thick", 0.03, 0.07),
    ("0402_thick", 0.06, 0.10)])
def test_capacitor_mounting(name, low, high):
    assert max(abs(low), abs(high)) <= fh.TOL_MOUNT
    row = (REF["mount"] | REF["mount_blind"])[name]
    want = row["ph"][-1] - row["ph_body"]
    assert low < ALL_MOUNT[name].fypa()["total_ph"] / want - 1 < high
