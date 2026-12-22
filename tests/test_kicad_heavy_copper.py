"""The ``ExampleDesigns/KiCad_HeavyCopper`` board: a known limit, in the open.

The board draws three cases of ``studies/elmer_cases.py`` in KiCad: a 5 x 5
via array and a ladder of eight vias in 2 oz copper on 0.2 mm of dielectric,
where FYPA's via model is weakest, and a single via in a narrow trace, where
the same copper gives it no trouble. It is written by
``tools/kicad_heavy_copper_board.py`` and read here as a user would: loaded
from its KiCad files with the sources and sinks they carry, and solved at the
default settings.

* **The reference applies.** The copper FYPA reads, less the terminal pads,
  is the copper Elmer was given, and so are the vias, the plating, the
  thicknesses and the conductivity.
* **The errors are the known ones.** Each figure is held to a narrow band on
  both sides. A change that makes FYPA worse fails, and so does one that
  makes it better: then update the band, the README beside the board and
  docs/validation.md (known limit 12).
* **The copper is KiCad's.** Against the Gerbers KiCad 9.0.6 plotted from
  this board, kept in ``tests/fixtures/heavy_copper_gerbers``. After writing
  the board again, plot them again:
  ``kicad-cli pcb export gerbers --layers F.Cu,B.Cu --no-protel-ext``.
"""
from __future__ import annotations

import math
import re
from itertools import combinations
from pathlib import Path

import numpy as np
import pytest
import shapely
from shapely.affinity import translate
from shapely.geometry import Point

from studies import elmer_cases as ec

REPO_ROOT = Path(__file__).resolve().parent.parent
FOLDER = REPO_ROOT / "ExampleDesigns" / "KiCad_HeavyCopper"
BOARD = FOLDER / "KiCad_HeavyCopper.kicad_pcb"
GERBERS = REPO_ROOT / "tests" / "fixtures" / "heavy_copper_gerbers"
CLEARANCE_MM = 0.2                      # the board's rule, in its .kicad_pro
TOP, BOTTOM = 1, 32

# net: (Elmer's case, where its origin is on the board in FYPA's mm, amps)
STRUCTURES = {
    "VIA_ARRAY": ("array5x5_planes_cu70_diel0.2", (113.0, -105.0), 10.0),
    "VIA_LADDER": ("ladder_cu70_diel0.2", (129.0, -98.5), 10.0),
    "LAYER_CHANGE": ("layer_change_w0.3_cu70_diel0.2", (131.5, -113.0), 1.0),
}
NETS = list(STRUCTURES)


def _case(net: str) -> ec.Case:
    return next(c for c in ec.CASES if c.name == STRUCTURES[net][0])


def _elmer(net: str) -> dict:
    return ec.finest(ec.load_reference(), STRUCTURES[net][0])


@pytest.fixture(scope="module")
def loaded():
    from fypa.altium.loader import load_project

    project = load_project(BOARD)
    assert project.is_solveable, project.diagnostic_summary()
    return project


@pytest.fixture(scope="module")
def copper(loaded):
    """``{(layer id, net): shape}``, the copper the solver meshes."""
    from fypa.altium_geometry import build_per_net_geometry_layers

    out: dict = {}
    for gl in build_per_net_geometry_layers(loaded.extracted):
        out[gl.layer_id, gl.name.split("|", 1)[1]] = gl.shape
    return out


def _solve(board: Path, folder: Path):
    """``(solution, metadata, via rows)`` through the command line's solve."""
    from fypa.cli import _load_solution_pickle, main
    from fypa.solution_sampling import SolutionSampler, compute_via_rows

    out = folder / "board.pkl"
    assert main(["solve", str(board), str(out)]) == 0
    solution, metadata = _load_solution_pickle(out)
    assert metadata is not None
    return solution, metadata, compute_via_rows(SolutionSampler(solution, metadata))


def _figures(solved) -> dict[str, dict[str, float]]:
    """FYPA's figures under Elmer's names, per amp."""
    solution, _metadata, rows = solved
    volts: dict[str, list[float]] = {}
    for layer, answer in zip(solution.problem.layers, solution.layer_solutions):
        for v in answer.potentials:
            v = np.asarray(getattr(v, "values", v))
            volts.setdefault(layer.name.split("|", 1)[1], []).extend((v.min(), v.max()))
    out: dict[str, dict[str, float]] = {}
    for net, (_name, (x0, y0), amps) in STRUCTURES.items():
        # Highest at the source's pads, lowest at the sink's.
        figures = {"ohm": (max(volts[net]) - min(volts[net])) / amps}
        shares: dict[str, list[float]] = {}
        for k, row in enumerate(sorted((r for r in rows if r["net"] == net),
                                       key=lambda r: (r["x_mm"], r["y_mm"])), start=1):
            if net == "VIA_ARRAY":
                a, b = sorted((abs(row["x_mm"] - x0), abs(row["y_mm"] - y0)),
                              reverse=True)
                key = f"via:{a:.0f},{b:.0f}"
            else:
                key = f"via:{k}"
            shares.setdefault(key, []).append(row["current"] / amps)
        out[net] = figures | {k: float(np.mean(v)) for k, v in shares.items()}
    return out


@pytest.fixture(scope="module")
def solved(tmp_path_factory):
    return _solve(BOARD, tmp_path_factory.mktemp("heavy"))


@pytest.fixture(scope="module")
def got(solved):
    return _figures(solved)


@pytest.fixture(scope="module")
def one_ounce(tmp_path_factory):
    """The same board with 35 um copper, as the README tells a reader to try."""
    folder = tmp_path_factory.mktemp("one_ounce")
    text = BOARD.read_text(encoding="utf-8")
    assert text.count("(thickness 0.07)") == 2
    board = folder / "one_ounce.kicad_pcb"
    board.write_text(text.replace("(thickness 0.07)", "(thickness 0.035)"), encoding="utf-8")
    return _figures(_solve(board, folder))["VIA_ARRAY"]


def _error(got, net: str, key: str) -> float:
    return got[net][key] / _elmer(net)[key] - 1.0


# ------------------------------------------- the reference applies to it

def _pads(project, net: str, layer_id: int):
    names = [n.name for n in project.extracted.nets]
    return [shapely.affinity.rotate(
                shapely.box(p.center.x - p.width_mm / 2, p.center.y - p.height_mm / 2,
                            p.center.x + p.width_mm / 2, p.center.y + p.height_mm / 2),
                p.rotation_deg)
            for p in project.extracted.pads
            if names[p.net_index] == net and p.layer_id == layer_id]


def _elmer_copper(net: str) -> dict[int, shapely.Geometry]:
    """The copper of each layer in Elmer's solid, whole, on the board."""
    case, (x0, y0) = _case(net), STRUCTURES[net][1]
    solid = case.solid(1.0)
    top = [p for p in solid.parts if p.body and p.z0 == 0 and p.z1 == case.t]
    low = [p for p in solid.parts if p.body and p.z0 == case.t + case.d]
    assert len(top) == len(low) == 1
    return {TOP: translate(top[0].shape, x0, y0), BOTTOM: translate(low[0].shape, x0, y0)}


@pytest.mark.parametrize("layer_id", [TOP, BOTTOM])
@pytest.mark.parametrize("net", NETS)
def test_copper_is_what_elmer_was_given(loaded, copper, net, layer_id):
    """Take the pads away, and what is left is Elmer's copper. Between the
    rim's pads there are slivers outside it. They are left out here: they meet
    it only at the corners between pads, so no current comes through them."""
    elmer = _elmer_copper(net)[layer_id]
    # Grown by 2 nm: KiCad places a pad to the nearest nanometre.
    pads = shapely.union_all(_pads(loaded, net, layer_id)).buffer(2e-6)
    ours = copper[layer_id, net].difference(pads)
    missing, extra = elmer.difference(ours), ours.difference(elmer)
    # A round 0.6 mm via pad drawn with 32 sides in one and 48 in the other is
    # out by 2 um. KiCad rounds the free corners of the ladder's strips.
    assert missing.area < {"VIA_ARRAY": 1e-6, "VIA_LADDER": 1e-4,
                           "LAYER_CHANGE": 3e-3}[net] * elmer.area
    if net == "VIA_ARRAY":
        assert extra.distance(elmer) > 0.0
    else:
        assert extra.area < 1e-6 * elmer.area


@pytest.mark.parametrize("net", NETS)
def test_pads_hold_the_edges_elmer_holds(loaded, net):
    """The source's pads on Top and the sink's on Bottom meet Elmer's copper
    along the whole of the edge that it holds at one voltage, and nowhere
    else."""
    case, (x0, y0) = _case(net), STRUCTURES[net][1]
    solid = case.solid(1.0)
    for side, layer_id in (("hi", TOP), ("lo", BOTTOM)):
        on = solid.sides[side][1]
        edge = _elmer_copper(net)[layer_id].exterior
        held = []
        for a, b in zip(edge.coords, edge.coords[1:]):
            xs, ys = np.array([a[0], b[0]]) - x0, np.array([a[1], b[1]]) - y0
            if np.all(on(xs, ys)):
                held.append(shapely.LineString([a, b]))
        held = shapely.union_all(held)
        pads = _pads(loaded, net, layer_id)
        assert len(pads) == (ec.RIM_SIDES if net == "VIA_ARRAY" else 1)
        near = shapely.union_all(pads).buffer(1e-5)
        assert held.difference(near).length < 1e-3
        assert edge.intersection(near).length == pytest.approx(held.length, abs=3e-3)
        assert _elmer_copper(net)[layer_id].intersection(near).area < 1e-3


def _problem(loaded):
    from fypa.altium.loader import build_problem

    built = build_problem(loaded)
    return built[0] if isinstance(built, tuple) else built


def test_vias_are_where_and_what_elmers_are(loaded, solved):
    """Position, drill, plating and length as FYPA reads them from KiCad.
    KiCad tents the vias; that must not make them solid barrels."""
    _solution, metadata, _rows = solved
    assert len(metadata["vias"]) == 25 + 8 + 1
    for net, (_name, (x0, y0), _amps) in STRUCTURES.items():
        case = _case(net)
        centres = case.centres() if net != "LAYER_CHANGE" else [(0.0, 0.0)]
        want = {(round(x + x0, 6), round(y + y0, 6)) for x, y in centres}
        vias = [v for v in metadata["vias"] if v["net"] == net]
        assert {(round(v["x_mm"], 6), round(v["y_mm"], 6)) for v in vias} == want
        for via in vias:
            assert via["hole_diameter_mm"] == case.DRILL
            assert via["via_kind"] == "through"
            assert via["ipc4761_label"] == "Ib (tent, both)"
            (hop,) = via["segments"]
            assert hop["plating_mm"] == ec.PLATING
            assert hop["hop_length_mm"] == pytest.approx(case.t + case.d)
            assert not hop["is_conductive_fill"]
    barrels = [c for n in _problem(loaded).networks for c in n.connections if c.barrel]
    assert len(barrels) == 2 * 34
    assert all(c.hollow for c in barrels)


def test_stackup_and_conductivity_are_elmers(loaded, solved):
    solution, _metadata, _rows = solved
    top, bottom = loaded.extracted.stackup
    for net in NETS:
        case = _case(net)
        assert top.copper_thickness_mm == bottom.copper_thickness_mm == case.t
        assert top.dielectric_thickness_mm == case.d
        for layer in solution.problem.layers:
            assert layer.conductance == pytest.approx(ec.SIGMA_S_PER_MM * case.t)
    conductivity = ec.load_reference()["conductivity_s_per_mm"]["copper"]
    assert conductivity == ec.SIGMA_S_PER_MM


# ------------------------------------------------------ the known errors

# (net, figure): the error at the default mesh, and how far it may move.
KNOWN = [
    ("VIA_ARRAY", "ohm", 0.0097, 0.003),
    ("VIA_ARRAY", "via:2,2", -0.0347, 0.003),         # corner, the busiest
    ("VIA_ARRAY", "via:2,1", -0.0090, 0.003),
    ("VIA_ARRAY", "via:2,0", -0.0081, 0.003),
    ("VIA_ARRAY", "via:1,1", 0.0969, 0.010),
    ("VIA_ARRAY", "via:1,0", 0.1335, 0.010),
    ("VIA_ARRAY", "via:0,0", 0.2156, 0.015),          # centre, the quietest
    ("VIA_LADDER", "ohm", -0.0128, 0.002),
    ("VIA_LADDER", "via:1", -0.0190, 0.003),
    ("VIA_LADDER", "via:2", 0.1210, 0.010),
    ("VIA_LADDER", "via:3", 0.2820, 0.020),
    ("VIA_LADDER", "via:4", 0.4860, 0.030),
    ("VIA_LADDER", "via:5", 0.4860, 0.030),
    ("VIA_LADDER", "via:6", 0.2819, 0.020),
    ("VIA_LADDER", "via:7", 0.1210, 0.010),
    ("VIA_LADDER", "via:8", -0.0190, 0.003),
]


@pytest.mark.parametrize("net, key, known, band", KNOWN,
                         ids=[f"{n}-{k}" for n, k, _e, _b in KNOWN])
def test_error_is_the_known_one(got, net, key, known, band):
    """In both directions: a better answer is news too."""
    error = _error(got, net, key)
    assert abs(error - known) < band, (
        f"{net} {key}: FYPA is {error:+.2%} from Elmer, was {known:+.2%}. If the "
        "via model was improved on purpose, update this table, "
        "ExampleDesigns/KiCad_HeavyCopper/README.md and docs/validation.md.")


def test_one_via_in_a_narrow_trace_has_no_such_error(got):
    assert abs(_error(got, "LAYER_CHANGE", "ohm")) < 0.003
    assert got["LAYER_CHANGE"]["via:1"] == pytest.approx(1.0, rel=1e-4)


def test_array_in_one_ounce_copper_is_much_better(one_ounce):
    """Same layout, same dielectric: corner -0.07 %, centre +1.6 %."""
    elmer = ec.finest(ec.load_reference(), "array5x5_planes_cu35_diel0.2")
    errors = {k: v / elmer[k] - 1.0 for k, v in one_ounce.items()}
    assert abs(errors["via:2,2"]) < 0.004
    assert abs(errors["ohm"]) < 0.005
    assert all(abs(e) < 0.02 for e in errors.values()), errors


@pytest.mark.parametrize("net", ["VIA_ARRAY", "VIA_LADDER"])
def test_board_gives_what_the_case_built_in_code_gives(got, net):
    """Every via within 0.1 % of the study's own model. The array's
    resistance differs: see the next test."""
    code = _case(net).fypa()
    for key, value in code.items():
        if (net, key) != ("VIA_ARRAY", "ohm"):
            assert got[net][key] == pytest.approx(value, rel=1e-3), key


def test_array_resistance_is_its_models_exact_answer(got):
    """The sheet model has a closed form for this array, 1.1 % above Elmer.
    The board is within 0.2 % of it. The case built in code reads 1.3 % above
    it at the default mesh, because the mesh there follows its rim less
    closely; the board's 128 pads mark the rim."""
    case = _case("VIA_ARRAY")
    assert isinstance(case, ec.ViaArray)
    exact = case.spread_feed()
    assert exact["ohm"] / _elmer("VIA_ARRAY")["ohm"] - 1.0 == pytest.approx(0.011, abs=0.001)
    for key, value in exact.items():
        assert got["VIA_ARRAY"][key] == pytest.approx(value, rel=2e-3), key


def test_currents_add_up(solved):
    _solution, _metadata, rows = solved
    for net, (_name, _origin, amps) in STRUCTURES.items():
        total = sum(r["current"] for r in rows if r["net"] == net)
        assert total == pytest.approx(amps, rel=1e-3)


# --------------------------------------------------------- what is written

def test_silkscreen_gives_elmers_answers(loaded):
    """The board carries the reference, never FYPA's own figure."""
    texts = " / ".join(t.text for t in loaded.extracted.texts)
    array, ladder, change = (_elmer(n) for n in NETS)
    for figure in (f"{array['ohm'] * 1e4:.2f} mV", f"{ladder['ohm'] * 1e4:.1f} mV",
                   f"{change['ohm'] * 1e3:.2f} mV",
                   f"corner via {array['via:2,2'] * 10:.3f} A",
                   f"centre via {array['via:0,0'] * 10:.3f} A",
                   f"end via {ladder['via:1'] * 10:.2f} A",
                   "not a bug"):
        assert figure in texts, figure


def test_readme_gives_the_figures_of_this_solve(got, one_ounce):
    """Every row of the README's tables: Elmer, FYPA and the error."""
    text = (FOLDER / "README.md").read_text(encoding="utf-8")

    def row(net: str, key: str, value: float, elmer: float) -> str:
        amps = STRUCTURES[net][2]
        unit, k, digits = ("mV", 1e3, 3) if key == "ohm" else ("A", 1.0, 4)
        error = f"{100 * (value / elmer - 1):+.1f} %".replace("+0.0", "0.0")
        return " | ".join([f"{elmer * amps * k:.{digits}f} {unit}",
                           f"{value * amps * k:.{digits}f} {unit}", error])

    for net in NETS:
        for key, value in got[net].items():
            if (net, key) != ("LAYER_CHANGE", "via:1"):
                want = row(net, key, value, _elmer(net)[key])
                assert want in text, f"{net} {key}: {want}"
    elmer = ec.finest(ec.load_reference(), "array5x5_planes_cu35_diel0.2")
    for key in ("ohm", "via:2,2", "via:0,0"):
        want = row("VIA_ARRAY", key, one_ounce[key], elmer[key])
        assert want in text, f"1 oz {key}: {want}"


def test_schematic_and_board_carry_the_same_setup():
    """The fields are on both, so the setup is there when the board is
    opened, and KiCad's Update PCB from Schematic would change nothing."""
    from fypa.kicad import sexpr
    from fypa.kicad.extract import footprint_properties

    def pdn(fields: dict[str, str]) -> dict[str, str]:
        return {k: v for k, v in fields.items() if k.startswith("PDN_") or k == "Value"}

    board = {f["Reference"]: pdn(f) for f in
             (footprint_properties(fp) for fp in sexpr.parse_file(BOARD).nodes("footprint"))}
    sheet = {}
    for symbol in sexpr.parse_file(BOARD.with_suffix(".kicad_sch")).nodes("symbol"):
        fields = {p.atom(0): p.atom(1) or "" for p in symbol.nodes("property")}
        sheet[fields["Reference"]] = pdn(fields)
    assert sorted(board) == ["J1", "J2", "J3", "J4", "J5", "J6"]
    assert board == sheet


def test_no_em_dash_and_no_line_ending_mix():
    for path in FOLDER.iterdir():
        if path.suffix not in (".kicad_pcb", ".kicad_sch", ".kicad_pro", ".md"):
            continue
        data = path.read_bytes()
        assert "\u2014" not in data.decode("utf-8"), path.name
        assert data.count(b"\r\n") in (0, data.count(b"\n")), path.name


# ------------------------------------------------------------- the copper

def test_no_two_nets_closer_than_the_clearance_rule(copper):
    rule = re.search(r'"min_clearance":\s*([\d.]+)',
                     BOARD.with_suffix(".kicad_pro").read_text(encoding="utf-8"))
    assert rule is not None and float(rule.group(1)) == CLEARANCE_MM
    for layer_id in (TOP, BOTTOM):
        shapes = {net: s for (lid, net), s in copper.items() if lid == layer_id}
        assert sorted(shapes) == sorted(NETS)
        for a, b in combinations(shapes, 2):
            assert shapes[a].distance(shapes[b]) >= CLEARANCE_MM, (layer_id, a, b)


@pytest.mark.parametrize("layer_id, film", [(TOP, "F_Cu"), (BOTTOM, "B_Cu")])
def test_copper_matches_kicads_gerber(copper, layer_id, film):
    """Difference under 0.1 % of the area and no edge out by more than 10 um,
    the marks the Altium Gerbers are held to."""
    pytest.importorskip("gerbonara")
    from fypa.gerber.extract import render_gerber_to_shapely

    plotted = render_gerber_to_shapely(GERBERS / f"KiCad_HeavyCopper-{film}.gbr")
    ours = shapely.union_all([s for (lid, _n), s in copper.items() if lid == layer_id])
    assert ours.area > 200.0
    assert shapely.symmetric_difference(ours, plotted).area < 1e-3 * ours.area
    assert ours.difference(plotted.buffer(0.010)).area < 1e-9
    assert plotted.difference(ours.buffer(0.010)).area < 1e-9
    centre = Point(113.0, -105.0)
    assert plotted.contains(centre) and ours.contains(centre)
    assert math.isclose(ours.bounds[0], 104.5, abs_tol=0.01)
