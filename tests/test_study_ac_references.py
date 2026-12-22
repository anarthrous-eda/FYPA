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

The mounting model was fixed before FastHenry was run on the ``fresh`` layouts,
so those are the honest test of it. Every case is inside its mark. The tests say by
how much each mounting is off, so that a change to the model shows up here.
"""
from __future__ import annotations

import dataclasses
import math

import numpy as np
import pytest

from fypa.caploop.partial import microstrip_h_per_mm
from fypa.caploop.tier1 import via_pair_loop_h
from studies import fasthenry_cases as fh
from studies import lumped_network as ln
from studies import mount_surface_check as surface

REF = fh.load_reference()
LUMPED = ln.load_reference()
MOUNT = {c.name: c for c in fh.MOUNT}
BLIND = {c.name: c for c in fh.MOUNT_BLIND}
UNSEEN = {c.name: c for c in fh.MOUNT_UNSEEN}
FRESH = {c.name: c for c in fh.MOUNT_FRESH}
ALL_MOUNT = MOUNT | BLIND | UNSEEN | FRESH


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
    assert set(REF["mount_unseen"]) == set(UNSEEN)
    assert set(REF["mount_fresh"]) == set(FRESH)
    assert set(surface.load_reference()["ph"]) == set(ALL_MOUNT)


@pytest.mark.parametrize("name", list(fh.CALIBRATION))
def test_fasthenry_matches_formulas(name):
    _, formula, _ = fh.CALIBRATION[name]
    assert REF["calibration"][name]["ph"] == pytest.approx(
        formula() * 1e12, rel=1e-3)          # the mark is 1 %


@pytest.mark.parametrize(("group", "name"), [
    *(("spread", c.name) for c in fh.SPREAD),
    *(("mount", c.name) for c in fh.MOUNT),
    *(("mount_blind", c.name) for c in fh.MOUNT_BLIND),
    *(("mount_unseen", c.name) for c in fh.MOUNT_UNSEEN),
    *(("mount_fresh", c.name) for c in fh.MOUNT_FRESH),
    *(("one_plane", c.name) for c in fh.ONE_PLANE)])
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


# FYPA over FastHenry, in percent.
@pytest.mark.parametrize(("name", "known"), [
    ("end_0.2", 3), ("end_0.5", 3), ("end_1.0", 2), ("long_0.2", 11),
    ("side_0.2", 6), ("in_pad_0.2", -4), ("in_pad_1.0", -1), ("double_0.2", 6),
    ("double_1.0", 5), ("0201_shallow", 7), ("0603_two_end", 2),
    ("0603_in_pad", 2), ("0805_beside", 9), ("1206_three", 3),
    ("0603_both_sides", 6), ("0201_both_sides", 14), ("0201_thick", 2),
    ("0402_thick", 0), ("0402_in_pad_mid", -3), ("0805_two_in_pad", 2),
    ("0603_end_deep", 1), ("0201_beside", 9), ("1206_beside", 7),
    ("0402_end_thick", 6), ("0603_beside", 8), ("0402_both_shallow", 4),
    ("0805_two_end", 5), ("1206_both_sides", 9), ("0201_long", 10),
    ("1206_in_pad", 2)])
def test_capacitor_mounting(name, known):
    row = (REF["mount"] | REF["mount_blind"] | REF["mount_unseen"]
           | REF["mount_fresh"])[name]
    want = row["ph"][-1] - row["ph_body"]
    error = ALL_MOUNT[name].fypa()["total_ph"] / want - 1.0
    assert error == pytest.approx(known / 100, abs=0.015)
    assert abs(error) < fh.TOL_MOUNT


@pytest.mark.parametrize("name", list(ALL_MOUNT))
def test_capacitor_mounting_over_one_plane(name):
    """The same against surface currents, which have no grid to be coarse
    across a small pad."""
    coarse, fine = surface.load_reference()["ph"][name]
    # Still falling: by 2 to 4 % on 0201 parts, 1.6 % at most elsewhere.
    assert 0.0 < coarse / fine - 1.0 < (0.04 if name.startswith("0201") else 0.017)
    assert -0.03 < ALL_MOUNT[name].fypa_one_plane_ph() / fine - 1.0 < 0.055



@pytest.mark.parametrize("name", ["in_pad_0.2", "in_pad_1.0"])
def test_barrel_ends_in_the_reference(name):
    """The same mounting over one plane by a second method, surface currents
    on a closed barrel. It bears out FastHenry with the barrel joined to the
    sheet at its rim, and FYPA; it rules out joining all of the grid nodes
    within the barrel, which lets the current cross it for nothing."""
    row = REF["one_plane"][name]
    want = surface.reference_ph(MOUNT[name], h=0.11, ring=12)
    assert row["ph"][-1] == pytest.approx(want, rel=0.04)
    assert MOUNT[name].fypa_one_plane_ph() == pytest.approx(want, rel=0.05)
    assert row["ph_tied"][-1] < 0.9 * want


def test_surface_currents_on_a_long_pair_of_barrels():
    """Far from the strip each millimetre adds what the formula says."""
    case = MOUNT["in_pad_1.0"]
    near, far = (surface.reference_ph(dataclasses.replace(case, depth=d),
                                      h=0.3, ring=12) for d in (5.0, 7.0))
    assert 0.5 * (far - near) == pytest.approx(
        1e12 * via_pair_loop_h(1.0, 2 * case.via_x, case.r), rel=0.01)
