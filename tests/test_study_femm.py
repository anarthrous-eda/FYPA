"""FYPA against FEMM, a third-party finite element program
(``studies/femm_cases.py``).

FEMM's answers are stored in ``studies/femm_reference.json`` with its
version and mesh sizes, so FEMM is not needed to run these tests. They check
three things:

* FEMM's own answer is settled (its two mesh sizes agree);
* the 3D via study's own solver, and FYPA's model of a via, against FEMM's
  axisymmetric solve;
* FYPA on four shapes with no formula: a neck-down, a thermal relief, a
  hatched pour and a via array.

Pass marks (``docs/roadmap-validation.md``): 5 % against an independent
field solver at the default mesh, 1 % on a fine mesh, 0.5 % for the current
in a via.

The hatched pour read 12.6 % low at the default mesh until the mesher
learned to refine thin copper beside sharp inside corners
(``pdnsolver.mesh._refine_thin_copper``); it now reads 1.1 % low.
"""
from __future__ import annotations

import os

import pytest

from fypa.validation.core import FINE_MESH_MM, TOL_VIA, TOL_VOLTAGE, density_tol
from studies import femm_cases as fc
from studies.via_3d_axisymmetric import via_3d, via_model

REF = fc.load_reference()
VIA = REF["via"]
TOL_INDEPENDENT = 0.05


def _via_args(row):
    return (row["copper_mm"], row["drill_mm"], row["plating_mm"],
            row["dielectric_mm"])


def _via_id(row) -> str:
    return "cu{:g}_drill{:g}_plate{:g}_diel{:g}".format(
        row["copper_mm"] * 1e3, row["drill_mm"], row["plating_mm"] * 1e3,
        row["dielectric_mm"])


def _stored(name: str) -> dict:
    return REF["planar"][name]["fine"]


_SOLVED: dict[tuple[str, float | None], dict] = {}


def _fypa(case, mesh_size: float | None) -> dict:
    key = (case.name, mesh_size)
    if key not in _SOLVED:
        _SOLVED[key] = case.fypa(mesh_size)
    return _SOLVED[key]


def _case(name: str):
    return next(c for c in [*fc.PLANAR, fc.VIA_ARRAY] if c.name == name)


# ------------------------------------------------------------ the reference

def test_reference_says_what_made_it():
    assert "FEMM 4.2" in REF["program"]
    assert REF["script"].startswith("studies/femm_cases.py")
    assert len(VIA) == len(fc.VIA_CASES)
    for case in [*fc.PLANAR, fc.VIA_ARRAY]:
        stored = REF["planar"][case.name]
        assert stored["element_mm"] == list(case.femm_sizes)
        assert stored["fine"]["elements"] > stored["coarse"]["elements"]


@pytest.mark.parametrize("row", VIA, ids=_via_id)
def test_femm_via_is_settled(row):
    assert row["femm_ohm_fine"] == pytest.approx(row["femm_ohm_coarse"],
                                                 rel=3e-3)


@pytest.mark.parametrize("name", ["neck_down", "thermal_relief",
                                  "hatched_pour", "via_array"])
def test_femm_planar_case_is_settled(name):
    stored = REF["planar"][name]
    assert stored["fine"]["squares"] == pytest.approx(
        stored["coarse"]["squares"], rel=2e-3)


# ------------------------------------------------------------ one via in 3D

@pytest.mark.parametrize("row", VIA, ids=_via_id)
def test_own_3d_solve_agrees_with_femm(row):
    """The study's finite-volume solve and FEMM's finite elements are two
    programs with nothing in common. They agree within 0.5 % on every via
    (0.06 % on an ordinary one, 0.42 % on the microvia)."""
    assert via_3d(*_via_args(row)) == pytest.approx(
        row["femm_ohm_extrapolated"], rel=5e-3)


def test_via_model_against_femm_for_ordinary_vias():
    """Half- and one-ounce copper on a 1.5 mm board: FYPA's model of a via
    is within 1 % of FEMM."""
    checked = 0
    for row in VIA:
        if row["copper_mm"] <= 0.035 and row["dielectric_mm"] >= 1.5:
            model = via_model(*_via_args(row))[0]
            assert model == pytest.approx(row["femm_ohm_extrapolated"],
                                          rel=0.01), _via_id(row)
            checked += 1
    assert checked >= 5


def test_via_model_reads_high_against_femm_on_heavy_copper_and_microvias():
    """The known limit, now against a third-party solver: the model reads
    high where the copper is thick or the barrel short. Its lowest reading
    is 0.33 % under, on half-ounce copper."""
    excess = {_via_id(row): via_model(*_via_args(row))[0]
              / row["femm_ohm_extrapolated"] - 1.0 for row in VIA}
    assert 0.01 < excess["cu70_drill0.3_plate25_diel1.5"] < 0.03      # 2 oz
    assert 0.04 < excess["cu140_drill0.3_plate25_diel1.5"] < 0.07     # 4 oz
    assert 0.04 < excess["cu70_drill0.3_plate25_diel0.2"] < 0.08
    assert 0.05 < excess["cu35_drill0.1_plate12_diel0.1"] < 0.09      # microvia
    assert min(excess.values()) > -0.005


# ------------------------------------------------------------ neck-down

def test_neck_down_resistance():
    case, ref = _case("neck_down"), _stored("neck_down")
    assert _fypa(case, None)["squares"] == pytest.approx(
        ref["squares"], rel=TOL_INDEPENDENT)
    assert _fypa(case, FINE_MESH_MM)["squares"] == pytest.approx(
        ref["squares"], rel=TOL_VOLTAGE)


def test_neck_down_reads_low_at_the_default_mesh():
    """The neck is far narrower than the strip it is part of, and the mesher
    sizes elements from the whole piece of copper. The resistance reads
    about 1.3 % low, and a finer mesh closes it."""
    case, ref = _case("neck_down"), _stored("neck_down")
    default = _fypa(case, None)["squares"] / ref["squares"] - 1.0
    fine = _fypa(case, FINE_MESH_MM)["squares"] / ref["squares"] - 1.0
    assert -0.02 < default < -0.005
    assert abs(fine) < 0.25 * abs(default)


@pytest.mark.parametrize(("point", "near"), [
    ("middle of the neck", False),
    ("neck, 1 mm in from its mouth, on the axis", True),
    ("wide part, 2 mm before the neck, on the axis", True),
    ("wide part, in the dead corner", True),
])
def test_neck_down_current_density(point, near):
    case, ref = _case("neck_down"), _stored("neck_down")
    key = f"j:{point}"
    assert _fypa(case, None)[key] == pytest.approx(
        ref[key], rel=density_tol(None, near))


# ------------------------------------------------------------ thermal relief

def test_thermal_relief_resistance():
    case, ref = _case("thermal_relief"), _stored("thermal_relief")
    assert _fypa(case, None)["squares"] == pytest.approx(
        ref["squares"], rel=TOL_INDEPENDENT)
    assert _fypa(case, FINE_MESH_MM)["squares"] == pytest.approx(
        ref["squares"], rel=TOL_VOLTAGE)


@pytest.mark.parametrize("mesh_size", [None, FINE_MESH_MM])
def test_thermal_relief_spoke_currents(mesh_size):
    """The four spokes share unequally (the pad is off centre). Each
    spoke's current, read with the Current Cut arithmetic, is within 1 % of
    FEMM's, and the four add up to the whole amp."""
    case, ref = _case("thermal_relief"), _stored("thermal_relief")
    got = _fypa(case, mesh_size)
    keys = [k for k in got if k.startswith("cut:")]
    assert len(keys) == 4
    for key in keys:
        assert got[key] == pytest.approx(ref[key], rel=0.01), key
    assert sum(got[k] for k in keys) == pytest.approx(1.0, rel=1e-6)
    assert sum(ref[k] for k in keys) == pytest.approx(1.0, rel=2e-3)


# ------------------------------------------------------------ hatched pour

def test_hatched_pour_at_the_default_mesh():
    """The mesher re-meshes thin copper beside sharp inside corners five
    triangles wide, so the 0.2 mm tracks of the hatch are resolved and the
    pour reads 1.1 % low. Low, never high: a mesh that cannot bend the
    current round a corner can only over-state conductance."""
    case, ref = _case("hatched_pour"), _stored("hatched_pour")
    error = _fypa(case, None)["squares"] / ref["squares"] - 1.0
    assert abs(error) < TOL_INDEPENDENT
    assert -0.02 < error < 0.0


def test_hatched_pour_without_the_thin_copper_pass(monkeypatch):
    """What that pass is for. Without it the mesher sizes triangles from
    the pour's outline, the tracks are one triangle wide and the pour reads
    12.6 % low; the error falls steadily as the whole mesh is refined, to
    under 1 % with five triangles across a track (0.04 mm). The error was
    the mesh and nothing else."""
    from pdnsolver import mesh as M
    from pdnsolver import solver as S

    case, ref = _case("hatched_pour"), _stored("hatched_pour")
    monkeypatch.setattr(M.Mesher.Config, "thin_copper", lambda self: None)
    # The solver keeps its last mesh by settings and geometry, and this
    # switch is neither: do not let it hand a refined mesh back, or keep
    # an unrefined one for the next test.
    S.free_mesh_assembly_cache()
    try:
        errors = [case.fypa(m)["squares"] / ref["squares"] - 1.0
                  for m in (None, 0.15, 0.075, 0.04)]
    finally:
        S.free_mesh_assembly_cache()
    assert errors[0] < -0.10
    assert all(a < b < 0.0 for a, b in zip(errors, errors[1:]))
    assert abs(errors[-1]) < TOL_VOLTAGE


def test_hatched_pour_current_density_in_a_track():
    """The current in each track is right even at the default mesh: the
    tracks share the current equally whatever the mesh."""
    case, ref = _case("hatched_pour"), _stored("hatched_pour")
    key = "j:middle of a track along the current"
    assert _fypa(case, None)[key] == pytest.approx(ref[key],
                                                   rel=density_tol(None))


# ------------------------------------------------------------ via array

@pytest.mark.parametrize("mesh_size", [None, FINE_MESH_MM])
def test_via_array_currents(mesh_size):
    """Nine vias that share unequally (the row nearest the feed takes most):
    each via's current within 0.5 % of FEMM's sheet solve with the same
    barrels."""
    ref = _stored("via_array")
    got = _fypa(fc.VIA_ARRAY, mesh_size)
    keys = [k for k in got if k.startswith("via:")]
    assert len(keys) == 9
    for key in keys:
        assert got[key] == pytest.approx(ref[key], rel=TOL_VIA), key
    assert sum(got[k] for k in keys) == pytest.approx(1.0, rel=1e-9)
    assert max(ref[k] for k in keys) > 1.3 * min(ref[k] for k in keys)


def test_via_array_cut_read_equals_barrel_read():
    got = _fypa(fc.VIA_ARRAY, None)
    for key, value in got.items():
        if key.startswith("cutvia:"):
            assert value == pytest.approx(got["via:" + key[7:]], rel=1e-6)


def test_via_array_resistance():
    ref = _stored("via_array")
    assert _fypa(fc.VIA_ARRAY, None)["squares"] == pytest.approx(
        ref["squares"], rel=TOL_VOLTAGE)


# ------------------------------------------------------------ FEMM itself

@pytest.mark.skipif(
    not os.environ.get("FYPA_RUN_FEMM") or fc.femm_exe() is None,
    reason="set FYPA_RUN_FEMM=1 with FEMM 4.2 installed to solve in FEMM again")
def test_stored_answer_is_what_femm_gives_today():
    case = _case("neck_down")
    again = case.femm(case.femm_sizes[0])
    stored = REF["planar"]["neck_down"]["coarse"]
    assert again["squares"] == pytest.approx(stored["squares"], rel=1e-4)
