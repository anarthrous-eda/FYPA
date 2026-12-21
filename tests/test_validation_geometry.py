"""The copper FYPA solves is the copper Altium makes (validation item 6).

Reference: Gerbers Altium wrote for the Sandbox example board, kept in
``tests/fixtures/sandbox_gerbers/`` with the exact board revision they came
from (``manifest.json`` there says which, and how to regenerate them).

* **Geometry, per copper layer.** FYPA's per-net copper, unioned per layer,
  against Altium's film: symmetric-difference area under 0.1 % and no edge
  more than 10 um out. Both sides polygonise arcs, so the pass marks are
  applied with both tessellated finely (chord error under 0.1 um); at FYPA's
  normal tessellation the check is that every difference stays within the
  two sides' stated chord tolerances.
* **Two routes.** The resistance between the same two pad patches on the
  copper of the Altium route and on the copper FYPA's Gerber importer builds
  from the same films, same solver and via model: within 0.5 %.

The comparison code lives in ``tools/geometry_vs_gerber.py``, which prints
the same figures as Markdown.
"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
_TOOL_PATH = REPO_ROOT / "tools" / "geometry_vs_gerber.py"


def _load_tool():
    spec = importlib.util.spec_from_file_location("geometry_vs_gerber", _TOOL_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


T = _load_tool()
MANIFEST = T.load_manifest()
LAYERS = [pytest.param(int(s["layer_id"]), id=s["name"].replace(" ", "_"))
          for s in MANIFEST["copper"]]

# Every structure the fixture board carries that a source and a load drive.
# The four rectangular pours and the via structure are the ones the plan
# names; the rest come free with the same machinery.
ROUTE_NETS = [
    "P1V_1W100L", "P1V_1W50L", "P1V_1W10L", "P1V_10W100L", "P1V_VIA",
    "P1V_ARC", "P1V_TRACE", "P1V_REGION", "P1V_FILL", "P1V_MANUAL",
    "P1V_SINGLE_NET", "GND",
]


@pytest.fixture(scope="module")
def fixture_ok():
    pytest.importorskip("altium_monkey")
    pytest.importorskip("gerbonara")
    problems = T.fixture_problems(MANIFEST)
    assert not problems, (
        "tests/fixtures/sandbox_gerbers is inconsistent with its manifest: "
        + "; ".join(problems) + ". " + MANIFEST["regenerate"])
    return True


@pytest.fixture(scope="module")
def fine_rows(fixture_ok):
    return {r.layer_id: r for r in T.compare_geometry(MANIFEST, fine=True)}


@pytest.fixture(scope="module")
def normal_rows(fixture_ok):
    return {r.layer_id: r for r in T.compare_geometry(MANIFEST, fine=False)}


@pytest.fixture(scope="module")
def importer_rows(fixture_ok):
    return {r.layer_id: r for r in T.compare_importer(MANIFEST)}


@pytest.fixture(scope="module")
def route_cases(fixture_ok):
    return {c.net: c for c in T.compare_routes(MANIFEST)}


def _describe(row) -> str:
    nets = ", ".join(f"{n} {a:.4f} mm²" for n, a in
                     sorted(row.by_net.items(), key=lambda kv: -kv[1])[:5])
    return (f"{row.name}: FYPA {row.fypa_area:.4f} mm², Gerber {row.gerber_area:.4f} mm², "
            f"difference {row.symdiff_area:.4f} mm² ({row.symdiff_pct:.4f} %), worst edge "
            f"{row.worst_edge_mm * 1e3:.2f} um at {row.worst_edge_xy}; by net: {nets}")


# ----------------------------------------------------------------- fixture

def test_fixture_covers_the_current_example_board(fixture_ok):
    """The fixture pins its own board revision, so the checks below always
    compare a matched pair. This one says whether that revision is still the
    example board; when the Sandbox gains copper it skips, naming the fix."""
    if not T.EXAMPLE_PCBDOC.exists():
        pytest.skip(f"example design not present: {T.EXAMPLE_PCBDOC}")
    pinned = MANIFEST["sha256"][MANIFEST["pcbdoc"]]
    current = T.sha256_of(T.EXAMPLE_PCBDOC)
    if current != pinned:
        pytest.skip(
            "The Gerber fixture was made from an earlier Sandbox.PcbDoc (SHA-256 "
            f"{pinned[:12]}...) than ExampleDesigns/Sandbox/Sandbox.PcbDoc "
            f"({current[:12]}...), so copper added since (for example the internal "
            "planes) is not compared. " + MANIFEST["regenerate"])


# ----------------------------------------------------------------- geometry

@pytest.mark.parametrize("layer_id", LAYERS)
def test_layer_area_matches_the_gerber_film(fine_rows, layer_id):
    row = fine_rows[layer_id]
    assert row.fypa_area > 0 and row.gerber_area > 0, _describe(row)
    assert row.symdiff_pct < T.AREA_PASS_PCT, _describe(row)


@pytest.mark.parametrize("layer_id", LAYERS)
def test_no_edge_more_than_10_um_from_the_gerber_film(fine_rows, layer_id):
    row = fine_rows[layer_id]
    assert row.worst_edge_mm <= T.EDGE_PASS_MM, _describe(row)


def test_the_comparison_notices_a_15_um_shift(fixture_ok):
    """The measure is not blind: the same Top copper moved 15 um sideways
    fails both pass marks, by about the amount it was moved."""
    import shapely.affinity

    spec = next(s for s in MANIFEST["copper"] if int(s["layer_id"]) == 1)
    outline = T.FIXTURE_DIR / MANIFEST["outline"]
    with T.tessellation(T.FINE_CHORD_MM, T.FINE_CIRCLE_SEGMENTS):
        board = T.fypa_board(T.fixture_pcbdoc(MANIFEST))
        film = T.gerber_film(T.FIXTURE_DIR / spec["file"], polarity=spec["polarity"],
                             outline_gerber=outline, drop=T.board_strokes(outline))
    moved = {n: shapely.affinity.translate(s, xoff=0.015)
             for n, s in board.by_layer[1].items()}
    row = T.compare_layer(1, "Top (moved)", moved, film)
    assert not row.passes, _describe(row)
    assert row.worst_edge_mm == pytest.approx(0.015, abs=0.003), _describe(row)


@pytest.mark.parametrize("layer_id", LAYERS)
def test_normal_tessellation_stays_within_its_chord_tolerances(normal_rows, layer_id):
    """At FYPA's normal settings an arc edge may sit up to one chord
    tolerance off on each side, so two polygonisations of the same arc can
    differ by up to the sum. Anything beyond that is a real difference."""
    import fypa.altium_geometry as ag
    import fypa.gerber.extract as gx

    row = normal_rows[layer_id]
    budget = ag.ARC_CHORD_TOLERANCE_MM + gx.ARC_CHORD_TOLERANCE_MM
    assert row.symdiff_pct < T.AREA_PASS_PCT, _describe(row)
    assert row.worst_edge_mm <= budget, _describe(row)


def test_the_board_outline_overlay_was_the_only_thing_removed(normal_rows):
    """The films carry Altium's "Board" layer (four 0.1 mm outline strokes)
    on top of the copper. The comparison drops exactly the strokes that also
    make up the outline film, and nothing else."""
    outline = T.board_strokes(T.FIXTURE_DIR / MANIFEST["outline"])
    assert outline, "the outline film has no strokes"
    polarity = {int(s["layer_id"]): s["polarity"] for s in MANIFEST["copper"]}
    for row in normal_rows.values():
        expected = len(outline) if polarity[row.layer_id] == "positive" else 0
        assert row.removed_strokes == expected, row.name
    for spec in MANIFEST["copper"]:
        if spec["polarity"] == "positive":
            error = T.film_filter_error(MANIFEST, spec["file"])
            assert error < 1e-3, f"{spec['file']}: filtering changed {error:.6f} mm² of copper"


@pytest.mark.parametrize("layer_id", LAYERS)
def test_gerber_importer_copper_matches_the_altium_route(importer_rows, layer_id):
    """The copper FYPA's Gerber importer builds (the outline-stroke rule its
    own, not this file's filter) against the Altium route at normal
    tessellation: same marks as the test above. Before the importer left out
    the outline strokes Altium adds to each copper film, this failed with a
    0.1 mm ring round the board edge (74.0 mm² on Top, 37.0 mm² outside the
    board joined to the GND pour on Bottom)."""
    import fypa.altium_geometry as ag
    import fypa.gerber.extract as gx

    row = importer_rows[layer_id]
    assert row.symdiff_pct < T.AREA_PASS_PCT, _describe(row)
    assert row.worst_edge_mm <= ag.ARC_CHORD_TOLERANCE_MM + gx.ARC_CHORD_TOLERANCE_MM, (
        _describe(row))


def test_gerber_importer_says_it_ignored_the_board_outline(fixture_ok):
    _project, warnings = T.gerber_route_project(MANIFEST)
    positive = [s["file"] for s in MANIFEST["copper"] if s["polarity"] == "positive"]
    notes = [w for w in warnings if w.startswith("Ignored the board outline")]
    assert len(notes) == 1, warnings
    assert f"on {len(positive)} copper film" in notes[0]
    assert all(name in notes[0] for name in positive), notes[0]


# ----------------------------------------------------------------- two routes

def test_every_structure_was_compared(route_cases):
    missing = [n for n in ROUTE_NETS if n not in route_cases]
    assert not missing, f"not compared: {missing}; compared: {sorted(route_cases)}"


@pytest.mark.parametrize("net", ROUTE_NETS)
def test_resistance_is_the_same_on_both_routes(route_cases, net):
    case = route_cases[net]
    assert case.resistance_altium > 0, net
    assert abs(case.diff_pct) < T.RESISTANCE_PASS_PCT, (
        f"{net}: Altium route {case.resistance_altium * 1e3:.4f} mOhm, Gerber route "
        f"{case.resistance_gerber * 1e3:.4f} mOhm ({case.diff_pct:+.3f} %)")


def test_via_currents_are_the_same_on_both_routes(route_cases):
    case = route_cases["P1V_VIA"]
    assert case.via_current_altium, "P1V_VIA has no via records"
    assert len(case.via_current_altium) == len(case.via_current_gerber)
    for a, g in zip(case.via_current_altium, case.via_current_gerber):
        assert g == pytest.approx(a, rel=T.RESISTANCE_PASS_PCT / 100)
    # Two vias in series on one strip: each carries the whole 1 A.
    assert sum(case.via_current_altium) == pytest.approx(2.0, rel=1e-3)
