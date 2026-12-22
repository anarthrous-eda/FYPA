"""The ``ExampleDesigns/KiCad_CapMounting`` board, against its references.

One 0402 capacitor mounted five ways over a plane pair, and a trace into a
component's pad. The board is written by ``tools/kicad_cap_mounting_board.py``
and read here as a user would: loaded from its KiCad files with the source and
load they carry, and worked out at the default settings.

* **The references apply.** The pads, vias and traces are those of the cases
  in ``studies/fasthenry_cases.py`` and ``studies/elmer_cases.py``, and the
  planes, holes and thicknesses are those of ``studies/cap_board_cases.py``,
  which solved this board in FastHenry.
* **The errors are the known ones.** Each figure is held to a narrow band on
  both sides. A change that makes FYPA better fails too: then update the
  band, the README beside the board and docs/validation.md.
* **The figures are those on the screen.** The Capacitors tab's own code gives
  them, and its tooltips are read.
* **The copper is KiCad's.** Against the Gerbers KiCad 9.0.6 plotted from this
  board, kept in ``tests/fixtures/cap_mounting_gerbers``. After writing the
  board again, plot them again: ``kicad-cli pcb export gerbers --layers
  F.Cu,In1.Cu,In2.Cu,B.Cu --no-protel-ext``.
"""
from __future__ import annotations

import re
from itertools import combinations
from pathlib import Path

import numpy as np
import pytest
import shapely
from shapely.affinity import translate
from shapely.geometry import Point, box

from studies import cap_board_cases as cb
from studies import elmer_cases as ec
from studies import fasthenry_cases as fh

REPO_ROOT = Path(__file__).resolve().parent.parent
FOLDER = REPO_ROOT / "ExampleDesigns" / "KiCad_CapMounting"
BOARD = FOLDER / "KiCad_CapMounting.kicad_pcb"
GERBERS = REPO_ROOT / "tests" / "fixtures" / "cap_mounting_gerbers"
CLEARANCE_MM = 0.2                      # the board's rule, in its .kicad_pro
TOP, VDD_LAYER, GND_LAYER, BOTTOM = 1, 2, 3, 32
CAPS = list(cb.CAPS)
REF = cb.load_reference()
LEAD: ec.LeadPad = next(c for c in ec.LEADS if c.name == "lead_w0.3_cu35_fillet")  # ty: ignore[invalid-assignment]
LEAD_AT = (188.0, -90.0)                # where the trace meets the pad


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

    return {(gl.layer_id, gl.name.split("|", 1)[1]): gl.shape
            for gl in build_per_net_geometry_layers(loaded.extracted)}


@pytest.fixture(scope="module")
def solved(tmp_path_factory):
    """``(solution, metadata)`` through the command line's solve."""
    from fypa.cli import _load_solution_pickle, main

    out = tmp_path_factory.mktemp("caps") / "board.pkl"
    assert main(["solve", str(BOARD), str(out)]) == 0
    return _load_solution_pickle(out)


@pytest.fixture(scope="module")
def rows():
    return cb.fypa_rows(BOARD)


@pytest.fixture(scope="module")
def lead_volts(solved) -> float:
    """The drop from the end of the trace to the pad, at 1 A."""
    solution, _ = solved
    values = [np.asarray(getattr(v, "values", v))
              for layer, answer in zip(solution.problem.layers, solution.layer_solutions)
              if layer.name.endswith("|LEAD_PAD") for v in answer.potentials]
    return float(max(v.max() for v in values) - min(v.min() for v in values))


# ------------------------------------------------ the references themselves

@pytest.mark.parametrize("ref", CAPS)
def test_reference_grids_are_settled(ref):
    row = REF["caps"][ref]
    assert row["filaments"] == sorted(row["filaments"])
    assert row["ph"][-1] == pytest.approx(row["ph"][-2], rel=fh.TOL_CONVERGED)


def test_lapack_and_fasthenry_solve_the_same_equations_alike():
    check = REF["lapack_check"]
    assert check["lapack_ph"] == pytest.approx(check["fasthenry_ph"], rel=1e-5)


@pytest.mark.parametrize("ref", CAPS)
def test_the_models_give_the_studys_answer_for_the_studys_case(ref):
    """The board's models are built by code of their own. With every
    difference between board and case switched off, on the study's grid, they
    give the answer stored for the case."""
    stored = fh.load_reference()["mount"][cb.CAPS[ref][0]]
    grid = stored["grids"].index(cb.STUDY_GRID)
    assert REF["case"][ref]["ph_study_grid"] == pytest.approx(stored["ph"][grid], rel=5e-4)
    assert REF["case"][ref]["ph_body"] == pytest.approx(stored["ph_body"], rel=1e-3)
    case, copy = cb.BoardCase(ref).case, cb.BoardCase(ref).step("case")
    assert copy.model(cb.STUDY_GRID).filaments == case.model(cb.STUDY_GRID).filaments


# ------------------------------------------------- the references apply

def _in_frame(case: cb.BoardCase, shape: shapely.Geometry) -> shapely.Geometry:
    """A shape on the board, in the capacitor's own frame."""
    return shapely.transform(
        shape, lambda c: np.array([case.local(x, y) for x, y in c]))


@pytest.mark.parametrize("ref", CAPS)
@pytest.mark.parametrize("sign, net", [(-1, "VDD"), (1, "GND")])
def test_pads_traces_and_lands_are_the_models(copper, ref, sign, net):
    """The top copper FYPA reads, on each side of each capacitor, is what
    FastHenry was given less the strip that stands for the capacitor."""
    case = cb.BoardCase(ref)
    want = case.half_copper().difference(box(-1, -9, case.case.gap / 2, 9))
    if sign < 0:
        want = shapely.transform(want, lambda c: c * (-1.0, 1.0))
    near = Point(case.centre).buffer(3.0)
    ours = _in_frame(case, copper[TOP, net].intersection(near))
    # A land drawn with fewer sides is out by up to 2 um at its rim.
    assert ours.difference(want.buffer(0.003)).area < 1e-9
    assert want.difference(ours.buffer(0.003)).area < 1e-9


@pytest.mark.parametrize("ref", CAPS)
def test_vias_are_the_models(loaded, ref):
    case = cb.BoardCase(ref)
    names = [n.name for n in loaded.extracted.nets]
    for sign, net in ((-1, "VDD"), (1, "GND")):
        found = sorted(
            tuple(round(v, 4) + 0.0 for v in case.local(via.center.x, via.center.y))
            for via in loaded.extracted.vias if names[via.net_index] == net
            and Point(case.centre).distance(Point(via.center.x, via.center.y)) < 3)
        assert found == pytest.approx(sorted(case.vias(sign)), abs=1e-4)
    for via in loaded.extracted.vias:
        assert (via.hole_diameter_mm, via.diameter_mm) == (fh.DRILL_MM, fh.LAND_MM)


def test_load_is_where_the_model_closes_the_loop(loaded):
    names = [n.name for n in loaded.extracted.nets]
    for ref in CAPS:
        case = cb.BoardCase(ref)
        assert case.local(*cb.LOAD_XY) == pytest.approx((fh.SHORT_X, 0.0), abs=1e-9)
    near = {names[v.net_index]: (v.center.x, v.center.y) for v in loaded.extracted.vias
            if Point(cb.LOAD_XY).distance(Point(v.center.x, v.center.y)) < 2}
    assert near == {"VDD": pytest.approx(cb.LOAD_XY), "GND": pytest.approx(cb.LOAD_GND_XY)}


def test_stackup_is_the_models(loaded):
    top, vdd, gnd, bottom = loaded.extracted.stackup
    assert [s.copper_thickness_mm for s in (top, vdd, gnd, bottom)] == [cb.COPPER_MM] * 4
    assert (top.dielectric_thickness_mm, vdd.dielectric_thickness_mm) \
        == (cb.DEPTH_MM, cb.GAP_MM)
    for ref in CAPS:
        case = cb.BoardCase(ref).case
        assert (case.depth, case.h) == (cb.DEPTH_MM, cb.GAP_MM)


@pytest.mark.parametrize("layer_id, net, other", [
    (VDD_LAYER, "VDD", "GND"), (GND_LAYER, "GND", "VDD")])
def test_planes_and_their_holes_are_the_models(loaded, copper, layer_id, net, other):
    """One sheet, with a 0.7 mm hole round each via of the other net and none
    round its own."""
    plane = copper[layer_id, net]
    (sheet,) = getattr(plane, "geoms", [plane])
    assert sheet.bounds == pytest.approx(cb.PLANES, abs=2e-3)
    names = [n.name for n in loaded.extracted.nets]
    vias = {(round(v.center.x, 2), round(v.center.y, 2)) for v in loaded.extracted.vias
            if names[v.net_index] == other}
    holes = [shapely.Polygon(h) for h in sheet.interiors]
    assert {(round(h.centroid.x, 2), round(h.centroid.y, 2)) for h in holes} == vias
    for hole in holes:
        out = shapely.distance(hole.centroid, shapely.points(hole.exterior.coords))
        # KiCad keeps its circles outside the clearance, by up to 4 um.
        assert fh.ANTIPAD_R - 1e-3 < out.min() <= out.max() < fh.ANTIPAD_R + 5e-3


def test_other_holes_in_the_planes_do_not_matter(rows):
    """The model has the capacitor's own holes and the load's. Those of the
    other capacitors and of J1 are left out; they are worth under 1 pH."""
    from fypa.caploop.tier2_fem import (
        _make_port,
        sheet_coefficient,
        solve_cavity_matrix,
    )
    from pdnsolver import problem as P

    every = {ref: [cb.BoardCase(ref).on_board(x, y) for sign in (-1, 1)
                   for x, y in cb.BoardCase(ref).vias(sign)] for ref in CAPS}
    source = [(105.5, -111.5), (105.5, -112.5), (108.5, -111.5), (108.5, -112.5)]

    def spread(ref: str, holes) -> float:
        sheet = box(*cb.PLANES).difference(shapely.union_all(
            [Point(p).buffer(fh.ANTIPAD_R) for p in holes]))
        layer = P.Layer(shape=fh._multi(sheet), name="cavity",
                        conductance=sheet_coefficient(cb.GAP_MM))
        return 1e12 * float(solve_cavity_matrix(
            layer, [_make_port(ref, every[ref], 0.4, layer.shape)],
            _make_port("U1", [cb.LOAD_XY], 0.4, layer.shape))[0, 0])
    for ref in CAPS:
        near = [*every[ref], cb.LOAD_XY, cb.LOAD_GND_XY]
        rest = [p for other in CAPS if other != ref for p in every[other]]
        assert abs(spread(ref, near + rest + source) - spread(ref, near)) < 1.0


def test_lead_pad_is_elmers_copper(loaded, copper):
    """Take the source's pad away and what is left is the trace and pad that
    Elmer was given. Its lead and solder are not on a board."""
    x, y = LEAD_AT
    ours = copper[TOP, "LEAD_PAD"].difference(box(x - 9, y - 9, x - LEAD.RUN, y + 9))
    want = translate(LEAD.copper(), x, y)
    assert shapely.symmetric_difference(ours, want).area < 1e-6
    names = [n.name for n in loaded.extracted.nets]
    pads = {round(p.width_mm, 3): p for p in loaded.extracted.pads
            if names[p.net_index] == "LEAD_PAD"}
    assert sorted(pads) == [0.5, LEAD.PAD]
    # The source's pad begins where Elmer holds the end of the trace.
    assert pads[0.5].center.x + 0.25 == pytest.approx(x - LEAD.RUN)
    assert pads[0.5].height_mm == LEAD.w
    assert (pads[LEAD.PAD].center.x, pads[LEAD.PAD].height_mm) \
        == (pytest.approx(x + LEAD.PAD / 2), LEAD.PAD_W)
    assert loaded.extracted.stackup[0].copper_thickness_mm == LEAD.t
    assert ec.load_reference()["conductivity_s_per_mm"]["copper"] == ec.SIGMA_S_PER_MM


def test_lead_pad_is_clear_of_the_planes(copper):
    planes = copper[VDD_LAYER, "VDD"].union(copper[GND_LAYER, "GND"])
    assert copper[TOP, "LEAD_PAD"].distance(planes) > 5.0
    assert not [lid for lid, net in copper if net == "LEAD_PAD" and lid != TOP]


# ------------------------------------------------------- the known errors

# FYPA over the reference, and how far it may move.
KNOWN = {"C1": (-0.054, 0.01), "C2": (0.002, 0.01), "C3": (0.010, 0.01),
         "C4": (0.013, 0.01), "C5": (0.035, 0.01)}


@pytest.mark.parametrize("ref", CAPS)
def test_capacitor_error_is_the_known_one(rows, ref):
    """Escape, vias and spreading together. In both directions: a better
    answer is news too."""
    known, band = KNOWN[ref]
    error = rows[ref]["total_ph"] / cb.answer_ph(REF, ref) - 1.0
    assert abs(error - known) < band, (
        f"{ref}: FYPA is {error:+.2%} from FastHenry, was {known:+.2%}. If the "
        "model was changed on purpose, update this table, "
        "ExampleDesigns/KiCad_CapMounting/README.md and docs/validation.md.")
    assert abs(error) < fh.TOL_MOUNT


def test_depth_is_the_dielectric(monkeypatch):
    """From the board's own stackup FYPA must find the depth and the gap the
    references were solved with. It once added half the plane and all of the
    outer copper to the depth, and read 9 to 25.5 % high here."""
    from fypa.caploop import tier1

    as_it_is, cavities = tier1.mounted_inductance, []

    def watched(cap, settings=None):
        cavities.append((cap.cavity.depth_mm, cap.cavity.h_cav_mm))
        return as_it_is(cap, settings)
    monkeypatch.setattr(tier1, "mounted_inductance", watched)
    cb.fypa_rows(BOARD)
    assert cavities == [pytest.approx((cb.DEPTH_MM, cb.GAP_MM))] * len(CAPS)


def test_wider_holes_in_the_planes_add_what_the_docs_say():
    """FastHenry's, and what FYPA leaves out."""
    rise = {ref: [round(100 * (by[f"{r:.2f}"] / by["0.35"] - 1)) for r in cb.HOLES[1:]]
            for ref, by in REF["holes"].items()}
    assert rise == {"C1": [4, 11], "C3": [2, 5]}
    for ref, by in REF["holes"].items():
        first = REF["caps"][ref]
        assert by["0.35"] == pytest.approx(first["ph"][0] - first["ph_body"], abs=0.02)


def test_the_five_are_in_the_right_order(rows):
    """Vias on both sides of each pad (C4) are the best of the five. With a
    straight strip to each via, FYPA had vias in the pads (C1) before them."""
    def order(figure):
        return sorted(CAPS, key=figure)
    assert order(lambda r: cb.answer_ph(REF, r)) == ["C4", "C1", "C3", "C2", "C5"]
    assert order(lambda r: rows[r]["total_ph"]) == ["C4", "C1", "C3", "C2", "C5"]


def test_lead_pad_error_is_the_known_one(lead_volts):
    """FYPA holds the whole pad at one voltage and leaves out the copper
    between its edge and the lead: low, the optimistic side."""
    elmer = ec.finest(ec.load_reference(), LEAD.name)["ohm"]
    assert lead_volts / elmer - 1.0 == pytest.approx(-0.073, abs=0.003)
    assert lead_volts == pytest.approx(LEAD.fypa()["ohm"], rel=2e-3)


# ------------------------------------------------------ what the tab shows

@pytest.fixture
def viewer(qapp, solved, loaded):
    from fypa.project_file import ProjectFile
    from fypa.viewer.headless_ac import HeadlessAc

    solution, metadata = solved
    return HeadlessAc(solution, metadata, loaded, ProjectFile())


@pytest.fixture(scope="module")
def qapp():
    import os

    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication

    return QApplication.instance() or QApplication([])


def test_tab_shows_these_figures(viewer, rows):
    """The rows of the Capacitors tab, after Compute Tier 2/3."""
    from pdnsolver import mesh

    from fypa.viewer.solve_worker import _CapLoopWorker

    table = {r["designator"]: r for r in viewer._get_or_compute_cap_rows()}
    assert sorted(table) == CAPS
    extracted = viewer._loaded_project.extracted
    worker = _CapLoopWorker(
        extracted, [r["cap"] for r in table.values()],
        viewer._cap_net_layer_shapes(extracted), viewer._rail_to_members,
        viewer._caploop_settings(), mesh.Mesher.Config())
    done: list = []
    worker.finished_ok.connect(lambda *a: done.append(a))
    worker.run()
    ((_spread, _matrices, loops),) = done
    for ref, row in rows.items():
        cap, loop = table[ref], loops[ref]
        assert cap["target_label"] == "U1"
        assert cap["cavity_str"] == "In1.Cu ↔ In2.Cu"
        assert cap["package"] == "0402"
        assert cap["capacitance_f"] == pytest.approx(1e-7)
        for got, key in ((loop.escape_h, "escape_ph"), (loop.via_loop_cap_h, "vias_ph"),
                         (loop.spread_h, "spread_ph"), (loop.via_loop_ic_h, "device_ph")):
            assert 1e12 * got == pytest.approx(row[key], rel=5e-3), key
        assert 1e12 * loop.total_h == pytest.approx(
            row["total_ph"] + row["device_ph"], rel=5e-3)


@pytest.mark.parametrize("level", ["lumped", "quasi", "plane"])
def test_impedance_is_ready_to_run(viewer, level):
    """The board opens with what the AC side needs."""
    result = viewer.analyse_rail("VDD", level)
    assert len(result.curves) == 1
    assert sorted(b.name for b in result.branches if b.kind == "cap") == CAPS


# --------------------------------------------------------- what is written

def test_silkscreen_gives_the_references(loaded):
    """The board carries the reference, never FYPA's own figure."""
    texts = {(round(t.center.x, 1), round(t.center.y, 1)): t.text
             for t in loaded.extracted.texts}
    for ref in CAPS:
        x, y = next(at for at, t in texts.items() if t.startswith(f"{ref}  "))
        below = texts[x, round(y - 2.0, 1)]
        assert below == f"{cb.answer_ph(REF, ref) / 1e3:.2f} nH", ref
    elmer = ec.finest(ec.load_reference(), LEAD.name)["ohm"]
    assert f"{1e3 * elmer:.2f} mV" in texts.values()


def test_readme_gives_these_figures(rows, lead_volts):
    """Every row of the README's tables."""
    text = (FOLDER / "README.md").read_text(encoding="utf-8")

    def percent(ratio: float) -> str:
        return f"{100 * (ratio - 1):+.1f} %"
    for ref, row in rows.items():
        want = cb.answer_ph(REF, ref)
        line = " | ".join([
            f"{want / 1e3:.3f} nH", f"{row['total_ph'] / 1e3:.3f} nH",
            percent(row["total_ph"] / want)])
        assert line in text, f"{ref}: {line}"
        terms = " | ".join(f"{row[k] / 1e3:.3f}" for k in
                           ("escape_ph", "vias_ph", "spread_ph", "total_ph", "device_ph"))
        terms += f" | {(row['total_ph'] + row['device_ph']) / 1e3:.3f}"
        assert terms in text.replace("**", ""), f"{ref}: {terms}"
    elmer = ec.finest(ec.load_reference(), LEAD.name)["ohm"]
    line = (f"{1e3 * elmer:.3f} mV | {1e3 * lead_volts:.3f} mV | "
            f"{percent(lead_volts / elmer)}")
    assert line in text, line


def test_schematic_and_board_carry_the_same_setup():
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
    assert sorted(board) == [*CAPS, "J1", "J2", "U1", "U2"]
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
    rules = BOARD.with_suffix(".kicad_pro").read_text(encoding="utf-8")
    for name in ("min_clearance", "min_hole_clearance"):
        rule = re.search(rf'"{name}":\s*([\d.]+)', rules)
        assert rule is not None and float(rule.group(1)) == CLEARANCE_MM
    for layer_id in (TOP, VDD_LAYER, GND_LAYER, BOTTOM):
        shapes = {net: s for (lid, net), s in copper.items() if lid == layer_id}
        for a, b in combinations(shapes, 2):
            assert shapes[a].distance(shapes[b]) >= CLEARANCE_MM, (layer_id, a, b)


@pytest.mark.parametrize("layer_id, film", [
    (TOP, "F_Cu"), (VDD_LAYER, "In1_Cu"), (GND_LAYER, "In2_Cu"), (BOTTOM, "B_Cu")])
def test_copper_matches_kicads_gerber(copper, layer_id, film):
    """No edge out by more than 2 um. The outer layers are a few small pads,
    so a share of the area is a poor measure there: 2 um round a 0.5 mm via
    land is 0.5 % of it."""
    pytest.importorskip("gerbonara")
    from fypa.gerber.extract import render_gerber_to_shapely

    plotted = render_gerber_to_shapely(GERBERS / f"KiCad_CapMounting-{film}.gbr")
    ours = shapely.union_all([s for (lid, _n), s in copper.items() if lid == layer_id])
    share = 1e-4 if layer_id in (VDD_LAYER, GND_LAYER) else 6e-3
    assert ours.area > 3.0
    assert shapely.symmetric_difference(ours, plotted).area < share * ours.area
    assert ours.difference(plotted.buffer(0.002)).area < 1e-9
    assert plotted.difference(ours.buffer(0.002)).area < 1e-9
