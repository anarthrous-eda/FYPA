"""The validation structures in ``ExampleDesigns/Sandbox``.

Four structures on the Top layer, each its own net with a 1 V source at one
end and a 1 A sink at the other, written into the Altium files by
``tools/sandbox_validation_structures.py``. They are read here through the
same route a user takes: the Altium board and schematic are loaded, and the
design is solved at the default settings.

    P1V_HATCH  a hatched pour as Altium stores one (a polygon with the 90
               degree hatch style, and the tracks that belong to it),
               against FEMM on the same copper
    P1V_NECK   a neck-down, against FEMM
    P1V_VDP    a van der Pauw square: the theorem's closed form
    P1V_HOLE   a round hole in a pour: the current density beside the hole

FEMM 4.2 gives the hatch 4.81783 squares edge to edge at 0.02 mm elements
(4.81261 at 0.04 mm). The pads short the first and last
0.5 mm of each structure, where the current is uniform, so the figure
between the pads is the edge-to-edge one less the pads' own length.
"""
from __future__ import annotations

import math
from pathlib import Path

import numpy as np
import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
PRJPCB = REPO_ROOT / "ExampleDesigns" / "Sandbox" / "Sandbox.PrjPcb"

FEMM_HATCH_SQUARES = 4.817829          # edge to edge, 12.0 x 5.0 mm
FEMM_NECK_SQUARES = 5.285072130678296  # edge to edge, 25 x 10 mm
SIGMA_S_PER_MM = 5.95e4


@pytest.fixture(scope="module")
def sandbox():
    """Solve the Sandbox once. Returns ``(nets, extracted)``: for each net on
    the Top layer its vertices, triangles, potentials and sheet conductance."""
    pytest.importorskip("altium_monkey")
    if not PRJPCB.exists():
        pytest.skip(f"example design not present: {PRJPCB}")
    from pdnsolver import mesh as _pdn_mesh

    from fypa.altium.loader import load_project, solve_problem_adaptive

    loaded = load_project(PRJPCB)
    assert loaded.is_solveable, loaded.diagnostic_summary()
    solution = solve_problem_adaptive(loaded, _pdn_mesh.Mesher.Config())[0]
    nets: dict[str, dict] = {}
    for layer, layer_solution in zip(solution.problem.layers,
                                     solution.layer_solutions):
        if "|" not in layer.name or not layer.name.lower().startswith("top"):
            continue
        net = layer.name.split("|", 1)[1]
        for mesh, potential in zip(layer_solution.meshes, layer_solution.potentials):
            nets[net] = {
                "xy": np.asarray(mesh._source_xys, dtype=float),
                "tris": np.asarray(mesh._source_tris, dtype=np.int64),
                "v": np.asarray(potential.values, dtype=float),
                "rs": 1.0 / layer.conductance,
            }
    return nets, loaded.extracted


def _drop(net: dict) -> float:
    return float(net["v"].max() - net["v"].min())


def _v_at(net: dict, x: float, y: float) -> float:
    return float(net["v"][np.argmin(np.hypot(net["xy"][:, 0] - x, net["xy"][:, 1] - y))])


def _density_at(net: dict, x: float, y: float) -> tuple[float, float, float]:
    """Current density, A/mm2 of copper cross-section, in the triangle whose
    centre is nearest (x, y), and that centre: conductivity times the
    potential gradient."""
    p = net["xy"][net["tris"]]
    centre = p.mean(axis=1)
    i = int(np.argmin(np.hypot(centre[:, 0] - x, centre[:, 1] - y)))
    (x0, y0), (x1, y1), (x2, y2) = p[i]
    v0, v1, v2 = net["v"][net["tris"][i]]
    det = (x1 - x0) * (y2 - y0) - (x2 - x0) * (y1 - y0)
    gx = ((v1 - v0) * (y2 - y0) - (v2 - v0) * (y1 - y0)) / det
    gy = ((x1 - x0) * (v2 - v0) - (x2 - x0) * (v1 - v0)) / det
    return SIGMA_S_PER_MM * math.hypot(gx, gy), float(centre[i, 0]), float(centre[i, 1])


def test_the_new_structures_leave_the_old_ones_alone(sandbox):
    """Surface-mount pads and Top copper only: the planes and the Bottom
    pour are what they were, so every older structure solves as before
    (``test_sandbox_test_structures.py`` and the regression baseline hold
    them to their figures)."""
    _nets, extracted = sandbox
    names = [n if isinstance(n, str) else n.name for n in extracted.nets]
    new = {"P1V_HATCH", "P1V_HOLE", "P1V_NECK", "P1V_VDP"}
    assert new <= set(names)
    for pad in extracted.pads:
        if names[pad.net_index] in new:
            assert pad.is_smt and not pad.is_through_hole
    assert not [v for v in extracted.vias if names[v.net_index] in new]


def test_hatched_pour_is_stored_as_altium_stores_one(sandbox):
    """The hatch tracks carry no net of their own in the file: they belong
    to a polygon with the 90 degree hatch style and take its net, and the
    four round its edge are copper too, which only a hatched pour's are."""
    nets, extracted = sandbox
    names = [n if isinstance(n, str) else n.name for n in extracted.nets]
    hatch = [t for t in extracted.tracks
             if t.polygon_hatched and names[t.net_index] == "P1V_HATCH"]
    assert len(hatch) == 9 + 14
    assert sum(1 for t in hatch if t.is_polygon_outline) == 4
    # 12.0 x 5.0 mm less 104 holes of 0.4 mm: all the copper arrived.
    p = nets["P1V_HATCH"]["xy"][nets["P1V_HATCH"]["tris"]]
    d1, d2 = p[:, 1] - p[:, 0], p[:, 2] - p[:, 0]
    area = 0.5 * np.abs(d1[:, 0] * d2[:, 1] - d1[:, 1] * d2[:, 0]).sum()
    assert area == pytest.approx(12.0 * 5.0 - 104 * 0.16, rel=1e-6)


def test_hatched_pour_against_femm(sandbox):
    """1.25 % low at the default mesh. Before the mesher refined thin copper
    beside sharp inside corners a hatch like this read 12 % low."""
    nets, _ = sandbox
    net = nets["P1V_HATCH"]
    between_pads = FEMM_HATCH_SQUARES - 2 * 0.5 / 5.0
    error = _drop(net) / net["rs"] / between_pads - 1.0
    assert -0.02 < error < 0.0
    assert len(net["tris"]) > 20_000          # the tracks were refined


def test_neck_down_against_femm(sandbox):
    """1.2 % low: the 2 mm neck is four triangles wide already, so it is
    not refined, and the error is at its four corners."""
    nets, _ = sandbox
    net = nets["P1V_NECK"]
    between_pads = FEMM_NECK_SQUARES - 2 * 0.5 / 10.0
    assert _drop(net) / net["rs"] == pytest.approx(between_pads, rel=0.02)


def test_van_der_pauw_square(sandbox):
    """Current in at one corner and out at the next; the voltage between
    the other two is ``Rs ln 2 / pi`` whatever the size of the square."""
    nets, _ = sandbox
    net = nets["P1V_VDP"]
    got = abs(_v_at(net, 88.0, 52.0) - _v_at(net, 108.0, 52.0))
    assert got == pytest.approx(net["rs"] * math.log(2) / math.pi, rel=0.01)


def test_no_copper_of_two_nets_touches(sandbox):
    """The board's own clearance rule, 10 mil, between every two nets on the
    Top and Bottom layers, via pads included. FYPA solves each net on its
    own, so a short between two of them would not show in any result. One
    pour was drawn over a GND via until this test was written.

    The Bottom GND pour as it was last poured covers two through-hole pads of
    ``P1V_PLANE_TEST``; that is in the design as it came and wants a repour in
    Altium."""
    from fypa.altium_geometry import build_net_layer_shapes
    _nets, extracted = sandbox
    by_layer: dict[int, list] = {}
    for (layer, net), shape in build_net_layer_shapes(
            extracted, [1, 32], include_vias=True).items():
        if net >= 0 and not shape.is_empty:
            by_layer.setdefault(layer, []).append((extracted.net_name(net), shape))
    close = {
        (layer, *sorted((a, b)))
        for layer, shapes in by_layer.items()
        for i, (a, sa) in enumerate(shapes) for b, sb in shapes[i + 1:]
        if sa.distance(sb) < 0.253}          # 0.254 less the arcs' chords
    assert close <= {(32, "GND", "P1V_PLANE_TEST")}


def test_round_hole_current_density(sandbox):
    """Beside a round hole the density is twice the undisturbed value
    (2.017 with the pour's edges counted), falling back as 1 + a2/y2. Each
    reading is one triangle, compared with the formula at that triangle's
    centre: within 6 % a few triangles from the hole, 4 % at one radius
    out and 2 % further out (the RMS error from 0.8 to 2.4 mm is 1.8 %)."""
    nets, _ = sandbox
    net = nets["P1V_HOLE"]
    width, a, t = 20.0, 1.0, 1.0 / (SIGMA_S_PER_MM * net["rs"])
    cx, cy = 44.0 + 30.0, 7.0 + 10.0
    j0 = 1.0 / (width * t)

    def formula(dx: float, dy: float) -> float:
        """J / J0 at (dx, dy) from the centre of the hole, the flow along x,
        with the pour's edges counted (a column of image holes)."""
        mu = a * a / (1.0 - (math.pi * a / width) ** 2 / 3.0)
        z = complex(dx, dy)
        return abs(1.0 - mu * (math.pi / width) ** 2 / np.sinh(math.pi * z / width) ** 2)

    assert formula(0.0, a) == pytest.approx(2.017, abs=0.001)
    # Far from the hole and the pads the density is the undisturbed one.
    far, _x, _y = _density_at(net, cx - 15.0, cy)
    assert far == pytest.approx(j0, rel=0.02)
    for distance, mark in ((0.1, 0.06), (0.5, 0.06), (1.0, 0.04), (2.0, 0.02)):
        got, x, y = _density_at(net, cx, cy + a + distance)
        assert got / j0 == pytest.approx(formula(x - cx, y - cy), rel=mark), distance
