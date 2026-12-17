"""Settings > Micro-scale geometry (``SolveSettings.micro_scale``).

PCB defaults snap copper to a 1 µm grid and let a terminal tie together the
copper within 5 µm of its pad. On a film a few microns wide both read low: a
3.8 µm strip meshes as 4 µm, and each terminal shorts 5 µm of strip. Micro-
scale brings both to 0.1 µm.
"""
import argparse

import pytest

import fypa.altium_geometry as geom
import pdnsolver.solver as pdn_solver
from fypa import cli
from fypa.altium.loader import (
    MICRO_SCALE_TOLERANCE_MM,
    SolveSettings,
    load_project,
)


@pytest.fixture(autouse=True)
def _restore_tolerances():
    yield
    SolveSettings().apply_geometry_tolerances()


def test_tolerances_follow_the_setting():
    SolveSettings(micro_scale=True).apply_geometry_tolerances()
    assert geom._UNION_SNAP_GRID_MM == MICRO_SCALE_TOLERANCE_MM
    assert pdn_solver._PAD_MEMBERSHIP_EPS_MM == MICRO_SCALE_TOLERANCE_MM
    SolveSettings(micro_scale=False).apply_geometry_tolerances()
    assert geom._UNION_SNAP_GRID_MM == geom.UNION_SNAP_GRID_MM_DEFAULT
    assert (pdn_solver._PAD_MEMBERSHIP_EPS_MM
            == pdn_solver.PAD_MEMBERSHIP_EPS_MM_DEFAULT)


def test_tolerances_leave_physics_alone():
    before = geom.COPPER_CONDUCTIVITY_S_PER_MM
    SolveSettings(micro_scale=True,
                  copper_resistivity_20c_microohm_cm=100.0
                  ).apply_geometry_tolerances()
    assert geom.COPPER_CONDUCTIVITY_S_PER_MM == before


def test_setting_round_trips_through_metadata():
    meta = {"mesher_config": {"minimum_angle_deg": 20.0,
                              "maximum_size_mm": 0.6,
                              "adaptive_mesh": False,
                              "micro_scale": True}}
    assert SolveSettings.from_metadata(meta).micro_scale is True
    del meta["mesher_config"]["micro_scale"]   # an older solve
    assert SolveSettings.from_metadata(meta).micro_scale is False


def test_geometry_cache_fingerprint_names_the_snap_grid():
    SolveSettings(micro_scale=True).apply_geometry_tolerances()
    assert cli._union_snap_grid_mm() == MICRO_SCALE_TOLERANCE_MM


# A 40 x 3.8 um strip on a 0.435 um film, a 0.5 um terminal at each end.
_W, _L, _T, _CU = 0.0038, 0.040, 0.0005, 0.435e-3


def _terminal(ref, role, key, val, x):
    return f"""
  (footprint "T" (layer "F.Cu") (at {x:.6f} {10 + _W / 2:.6f} 0)
    (property "Reference" "{ref}") (property "Value" "{role}")
    (property "PDN_ROLE" "{role}") (property "{key}" "{val}")
    (property "PDN_NET" "HTR")
    (pad "1" smd rect (at 0 0) (size {_T:.6f} {_W:.6f}) (layers "F.Cu")
      (net 1 "HTR")))"""


def _strip_board(tmp_path):
    x0, y0, x1, y1 = 10.0, 10.0, 10.0 + _L, 10.0 + _W
    edge = [(x0 - .01, y0 - .01), (x1 + .01, y0 - .01),
            (x1 + .01, y1 + .01), (x0 - .01, y1 + .01)]
    lines = "\n".join(
        f'  (gr_line (start {a[0]:.6f} {a[1]:.6f}) (end {b[0]:.6f} {b[1]:.6f})'
        f' (layer "Edge.Cuts") (width 0.001))'
        for a, b in zip(edge, edge[1:] + edge[:1]))
    pcb = f"""(kicad_pcb (version 20241229) (generator "pcbnew")
  (general (thickness 0.5))
  (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user))
  (setup (stackup
    (layer "F.Cu" (type "copper") (thickness {_CU}))
    (layer "dielectric 1" (type "core") (thickness 0.5))
    (layer "B.Cu" (type "copper") (thickness 0.035))))
  (net 0 "") (net 1 "HTR")
{lines}
  (zone (net 1) (net_name "HTR") (layer "F.Cu") (hatch edge 0.5)
    (filled_polygon (layer "F.Cu")
      (pts (xy {x0} {y0}) (xy {x1:.6f} {y0}) (xy {x1:.6f} {y1:.6f})
           (xy {x0} {y1:.6f}))))
{_terminal("U1", "SOURCE", "PDN_V", "1", x0 + _T / 2)}
{_terminal("U2", "SINK", "PDN_I", "1", x1 - _T / 2)})
"""
    path = tmp_path / "strip.kicad_pcb"
    path.write_text(pcb, encoding="utf-8")
    return path


def _strip_resistance(board, micro):
    args = argparse.Namespace(mesh_angle=20.0, mesh_size=0.0005,
                              adaptive_regulator_gain=False,
                              micro_scale=micro)
    if not micro:
        SolveSettings().apply_geometry_tolerances()
    loaded = load_project(board)
    solution, metadata = cli._solve_loaded(loaded, args)
    assert not metadata.get("mesh_failed")
    assert metadata["mesher_config"]["micro_scale"] is micro
    pots = [p for layer in solution.layer_solutions
            for piece in layer.potentials for p in piece]
    return (max(pots) - min(pots)) / 1.0   # 1 A sink


def test_micro_scale_strip_matches_sheet_resistance(tmp_path):
    board = _strip_board(tmp_path)
    r_sheet = 1.0 / (geom.COPPER_CONDUCTIVITY_S_PER_MM * _CU)
    # Each terminal ties its whole pad together, so the strip conducts
    # between the pads' inner edges.
    expected = r_sheet * (_L - 2 * _T) / _W
    r_micro = _strip_resistance(board, micro=True)
    assert r_micro == pytest.approx(expected, rel=0.01)
    # PCB tolerances: 4 um wide and 10 um shorted - well over 1 % low.
    r_pcb = _strip_resistance(board, micro=False)
    assert r_pcb < 0.9 * expected
