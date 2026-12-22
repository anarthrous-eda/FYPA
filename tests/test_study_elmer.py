"""FYPA against Elmer, a 3D finite element program
(``studies/elmer_cases.py``).

Elmer's answers are stored in ``studies/elmer_reference.json`` with its
version, mesh sizes and convergence, so neither Elmer nor a mesher is needed
here. The tests check:

* the set-up: a bar and a bend with exact answers, and four vias FEMM has
  already solved;
* that every stored figure is settled on its three meshes;
* FYPA against it. The planned mark is 5 % in 3D
  (``docs/roadmap-validation.md``). Where FYPA is inside it the test asserts
  so. Where it is outside, the test pins by how much and which way, as a
  known limit of the sheet model: a change to the model that closes one of
  these should fail its test, and docs/validation.md be updated with it.
"""
from __future__ import annotations

import os

import pytest

from studies import elmer_cases as ec

REF = ec.load_reference()
TOL_3D = 0.05
_SOLVED: dict[str, dict[str, float]] = {}


def _case(name: str) -> ec.Case:
    return next(c for c in ec.CASES if c.name == name)


def _fypa(name: str) -> dict[str, float]:
    if name not in _SOLVED:
        _SOLVED[name] = _case(name).fypa()
    return _SOLVED[name]


def _error(name: str, key: str = "ohm") -> float:
    """FYPA at the default mesh over Elmer's finest mesh, less one."""
    return _fypa(name)[key] / ec.finest(REF, name)[key] - 1.0


def _names(cases) -> list[str]:
    return [c.name for c in cases]


def _vias(name: str) -> list[str]:
    return [k for k in ec.finest(REF, name) if k.startswith("via:")]


ARRAYS = [c.name for c in ec.ARRAYS
          if isinstance(c, ec.ViaArray) and not c.sheet]
CONTROL = "array3x3_planes_cu35_diel1.5_sheet"


# ------------------------------------------------------------ the reference

def test_reference_says_what_made_it():
    assert "Elmer FEM 26.1" in REF["program"]
    assert len(REF["sha256"]) == 64
    assert REF["fineness"] == list(ec.FINENESS)
    assert REF["conductivity_s_per_mm"]["copper"] == ec.SIGMA_S_PER_MM
    assert list(REF["cases"]) == _names(ec.CASES)
    for case in ec.CASES:
        assert REF["cases"][case.name]["title"] == case.title


@pytest.mark.parametrize("name", _names(ec.CASES))
def test_elmer_answer_is_settled(name):
    """Three meshes, each 1.5 times finer. The last refinement moves the
    resistance under 0.05 %, and any other figure under 0.2 %; the change
    shrinks; and the current in equals the current out."""
    meshes = REF["cases"][name]["meshes"]
    assert len(meshes) == 3
    assert meshes[0]["elements"] < meshes[1]["elements"] < meshes[2]["elements"]
    for key in meshes[-1]:
        if key in ("elements", "nodes", "balance"):
            continue
        first, last = (abs(c) for c in ec.change(REF, name, key))
        assert last < (5e-4 if key == "ohm" else 2e-3), key
        assert last < first + 5e-5, key
    assert all(abs(m["balance"]) < 1e-5 for m in meshes)


# -------------------------------------------------------------- calibration

@pytest.mark.parametrize("name", ["bar", "bend"])
def test_elmer_and_fypa_on_exact_shapes(name):
    """The bend is in copper two thirds as thick as it is wide. Nothing
    varies through the thickness, so the sheet model has no error there."""
    case = _case(name)
    assert isinstance(case, (ec.Bar, ec.Bend))
    assert ec.finest(REF, name)["ohm"] == pytest.approx(case.exact(), rel=1e-5)
    assert _fypa(name)["ohm"] == pytest.approx(case.exact(), rel=5e-3)


@pytest.mark.parametrize("case", [c for c in ec.CALIBRATION
                                  if isinstance(c, ec.OneVia)],
                         ids=lambda c: c.name)
def test_elmer_reproduces_femm_on_one_via(case):
    assert ec.finest(REF, case.name)["ohm"] == pytest.approx(case.femm(), rel=5e-4)


# --------------------------------------------------------------- via arrays

@pytest.mark.parametrize("name", ARRAYS)
def test_array_resistance_is_inside_the_mark(name):
    assert abs(_error(name)) < 0.025 < TOL_3D


@pytest.mark.parametrize("name", [n for n in ARRAYS if "_cu35_" in n])
def test_array_shares_in_one_ounce_copper(name):
    """Every via within 2 % of Elmer, the busiest within 0.5 %."""
    ref = ec.finest(REF, name)
    corner = max(_vias(name), key=lambda k: ref[k])
    assert abs(_error(name, corner)) < 0.005
    assert all(abs(_error(name, k)) < 0.02 for k in _vias(name))


@pytest.mark.parametrize("name", [n for n in ARRAYS if "_cu70_" in n])
def test_array_shares_in_heavy_copper_are_too_even(name):
    """Known limit, on 2 oz copper and 0.2 mm of dielectric: the hole is not
    cut out of the sheet and the barrel counts half a layer too long at each
    end. The busiest via is inside the mark, up to 3.5 % low; the middle via
    reads high, by up to 22 % of its own current. In amps no via is out by
    more than 0.6 % of the current through the array."""
    got, ref = _fypa(name), ec.finest(REF, name)
    keys = _vias(name)
    corner = max(keys, key=lambda k: ref[k])
    centre = min(keys, key=lambda k: ref[k])
    assert -0.035 < _error(name, corner) < -0.01
    assert 0.04 < _error(name, centre) < 0.22
    assert max(abs(got[k] - ref[k]) for k in keys) < 0.006


def test_control_with_solid_barrels_agrees():
    """Elmer given a solid conductor in the drill circle and a barrel from
    layer centre to layer centre gives FYPA's currents for barrels FYPA
    takes as solid (a pin soldered in)."""
    for key in _vias(CONTROL):
        assert _error(CONTROL, key) == pytest.approx(0.0, abs=1e-3)
    assert abs(_error(CONTROL)) < 0.01


@pytest.mark.parametrize("name", [n for n in ARRAYS if "planes_cu35" in n])
def test_array_matches_the_closed_form_of_its_own_model(name):
    """The same model of a via in closed form, sharing no code with the
    solver: each via's current evenly round its circle, its potential the
    mean there."""
    case = _case(name)
    assert isinstance(case, ec.ViaArray)
    even, got = case.spread_feed(), _fypa(name)
    for key in _vias(name):
        assert got[key] == pytest.approx(even[key], rel=0.005), key
    assert got["ohm"] == pytest.approx(even["ohm"], rel=0.02)


# ---------------------------------------------------- current past the vias

@pytest.mark.parametrize(("name", "low", "high"), [
    ("via_field_pitch1_cu35_diel1.5", -0.017, -0.011),
    ("via_field_pitch0.6_cu35_diel1.5", -0.039, -0.033),
    ("via_field_pitch1_cu70_diel0.2", -0.065, -0.058),
])
def test_plane_full_of_vias_reads_a_little_low(name, low, high):
    """Vias that carry nothing leave FYPA's plane as it is without them. The
    copper has a hole there with a thin wall, which raises its resistance by
    1 to 7 %. Inside the mark in 1 oz; a known limit in 2 oz."""
    case = _case(name)
    assert isinstance(case, ec.ViaField)
    assert low < _error(name) < high
    assert 1.0 < ec.finest(REF, name)["ohm"] / case.bare() < 1.07
    assert _fypa(name)["ohm"] == pytest.approx(case.bare(), rel=3e-3)


# ------------------------------------------------------------------- ladder

@pytest.mark.parametrize("name", _names(ec.LADDERS))
def test_ladder_as_a_solid(name):
    """The resistance and the end vias, which carry most of the current, are
    within 2 %. The inner vias read high, by less than 0.7 % of the ladder's
    current."""
    got, ref = _fypa(name), ec.finest(REF, name)
    assert abs(_error(name)) < 0.015
    for end in ("via:1", "via:8"):
        assert abs(_error(name, end)) < 0.02
    for key in _vias(name):
        assert abs(got[key] - ref[key]) < 0.009
        if key not in ("via:1", "via:8"):
            assert got[key] > ref[key]


# --------------------------------------------------------- a pad and a lead

@pytest.mark.parametrize(("name", "squares"), [
    ("lead_w0.3_cu35_fillet", 0.52),
    ("lead_w0.3_cu35_thin", 0.81),
    ("lead_w0.6_cu35_fillet", 0.45),
    ("lead_w0.3_cu140_fillet", 0.93),
    ("lead_w0.3_cu35_fillet_through", 1.60),
])
def test_pad_under_a_lead_is_not_at_one_voltage(name, squares):
    """Known limit: FYPA leaves out the pad's own copper. What is missing is
    half a square to a square of the layer where the current goes up the
    lead, and 1.6 squares where it crosses the pad."""
    case = _case(name)
    assert isinstance(case, ec.LeadPad)
    missing = ec.finest(REF, name)["ohm"] - _fypa(name)["ohm"]
    sheet = 1.0 / (ec.SIGMA_S_PER_MM * case.t)
    assert missing / sheet == pytest.approx(squares, abs=0.02)


def test_lead_and_solder_powers_add_up():
    for case in ec.LEADS:
        r = ec.finest(REF, case.name)
        assert r["copper_ohm"] + r["solder_ohm"] + r["lead_ohm"] == pytest.approx(
            r["total_ohm"], rel=1e-5)


# ------------------------------------------------------------- layer change

@pytest.mark.parametrize("name", _names(ec.CHANGES))
def test_layer_change_in_a_narrow_trace_is_inside_the_mark(name):
    """0.2 and 0.3 mm traces: within 0.4 % in 1 and 2 oz copper, 1.6 to 3.2 %
    high in 4 oz, where the barrel counts half a layer too long at each
    end."""
    limit = 0.035 if "_cu140_" in name else 0.004
    assert abs(_error(name)) < limit < TOL_3D


# ------------------------------------------------------------- Elmer itself

@pytest.mark.skipif(
    not os.environ.get("FYPA_RUN_ELMER") or ec.elmer_exe() is None,
    reason="set FYPA_RUN_ELMER=1 with Elmer and gmsh installed to solve again")
def test_stored_answer_is_what_elmer_gives_today():
    pytest.importorskip("gmsh")
    case = _case("via_cu35_drill0.3_plate25_diel1.5")
    again = case.elmer(ec.FINENESS[0])
    stored = REF["cases"][case.name]["meshes"][0]
    assert again["ohm"] == pytest.approx(stored["ohm"], rel=1e-4)
