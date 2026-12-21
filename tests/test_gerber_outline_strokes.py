"""Board-outline strokes on a copper film are not copper.

CAD tools can add the board outline to every plot (Altium: the Board layer).
On a copper film that stroke would import as a ring of copper round the
board edge, joining every pour that reaches the edge. The importer leaves
out a stroke on a positive copper film only when the outline film it was
given has the same stroke; anything else, including copper running along
the edge, stays.
"""
from pathlib import Path

import pytest

shapely = pytest.importorskip("shapely")
pytest.importorskip("gerbonara")

from fypa.gerber import extract as gx  # noqa: E402

HEAD = "%FSLAX46Y46*%\n%MOMM*%\n"

# A 20 mm x 10 mm board outline, 0.1 mm pen, with one rounded corner (an arc
# from (20, 8) to (18, 10) about (18, 8)).
OUTLINE_STROKES = (
    "X0Y0D02*\nX20000000Y0D01*\nX20000000Y8000000D01*\n"
    "G75*\nG03X18000000Y10000000I-2000000J0D01*\nG01*\n"
    "X0Y10000000D01*\nX0Y0D01*\n"
)
# The same five strokes, drawn the other way round (as another film might).
OUTLINE_STROKES_REVERSED = (
    "X0Y0D02*\nX0Y10000000D01*\nX18000000Y10000000D01*\n"
    "G75*\nG02X20000000Y8000000I0J-2000000D01*\nG01*\n"
    "X20000000Y0D01*\nX0Y0D01*\n"
)
POUR = "G36*\nX2000000Y2000000D02*\nX8000000Y2000000D01*\nX8000000Y8000000D01*\n" \
       "X2000000Y8000000D01*\nX2000000Y2000000D01*\nG37*\n"
POUR_AREA = 36.0
# Real copper: a 0.2 mm track 0.3 mm in from the bottom edge, and a 0.2 mm
# track drawn exactly on the right edge (a different pen from the outline).
EDGE_TRACK = "D11*\nX1000000Y300000D02*\nX19000000Y300000D01*\n"
ON_EDGE_TRACK = "D11*\nX20000000Y1000000D02*\nX20000000Y5000000D01*\n"


def _outline(path: Path, strokes: str = OUTLINE_STROKES) -> Path:
    path.write_text(HEAD + "%ADD10C,0.100*%\nD10*\n" + strokes + "M02*\n")
    return path


def _copper(path: Path, *extra: str, negative: bool = False,
            strokes: str = OUTLINE_STROKES) -> Path:
    path.write_text(
        HEAD + ("%IPNEG*%\n" if negative else "")
        + "%ADD10C,0.100*%\n%ADD11C,0.200*%\n" + POUR
        + "D10*\n" + strokes + "".join(extra) + "M02*\n")
    return path


def _ring_area(tmp_path: Path) -> float:
    return gx.render_gerber_to_shapely(_outline(tmp_path / "ring.gko")).area


def test_outline_strokes_on_a_copper_film_are_left_out(tmp_path):
    keys = gx.outline_stroke_keys(_outline(tmp_path / "board.gko"))
    assert len(keys) == 5
    geom, dropped = gx.render_copper_gerber(_copper(tmp_path / "top.gtl"), keys)
    assert dropped == 5
    assert geom.area == pytest.approx(POUR_AREA, abs=1e-6)


def test_the_match_does_not_depend_on_drawing_direction(tmp_path):
    keys = gx.outline_stroke_keys(_outline(tmp_path / "board.gko"))
    copper = _copper(tmp_path / "top.gtl", strokes=OUTLINE_STROKES_REVERSED)
    geom, dropped = gx.render_copper_gerber(copper, keys)
    assert dropped == 5
    assert geom.area == pytest.approx(POUR_AREA, abs=1e-6)


def test_copper_along_the_edge_is_kept(tmp_path):
    keys = gx.outline_stroke_keys(_outline(tmp_path / "board.gko"))
    copper = _copper(tmp_path / "top.gtl", EDGE_TRACK, ON_EDGE_TRACK)
    geom, dropped = gx.render_copper_gerber(copper, keys)
    assert dropped == 5
    edge = 18.0 * 0.2 + 3.14159265 * 0.1 ** 2      # 18 mm track, round ends
    on_edge = 4.0 * 0.2 + 3.14159265 * 0.1 ** 2
    assert geom.area == pytest.approx(POUR_AREA + edge + on_edge, rel=1e-3)
    # The track on the edge is still there, on both sides of the edge line.
    assert geom.intersects(shapely.geometry.Point(20.05, 3.0))
    assert geom.intersects(shapely.geometry.Point(19.95, 3.0))


def test_a_different_pen_on_the_outline_is_not_matched(tmp_path):
    """Same path, 0.1 mm pen on the outline film, 0.2 mm on copper: kept."""
    keys = gx.outline_stroke_keys(_outline(tmp_path / "board.gko"))
    wide = OUTLINE_STROKES.replace("X0Y0D02*", "D11*\nX0Y0D02*", 1)
    geom, dropped = gx.render_copper_gerber(
        _copper(tmp_path / "top.gtl", strokes=wide), keys)
    assert dropped == 0
    assert geom.area > POUR_AREA + 50 * 0.2 * 0.9


def test_without_an_outline_film_nothing_is_left_out(tmp_path):
    copper = _copper(tmp_path / "top.gtl")
    geom, dropped = gx.render_copper_gerber(copper)
    assert dropped == 0
    assert geom.area == pytest.approx(POUR_AREA + _ring_area(tmp_path), rel=1e-6)
    assert gx.render_gerber_to_shapely(copper).equals(geom)


def test_a_negative_film_keeps_its_strokes(tmp_path):
    """On a negative (plane) film a dark stroke removes copper; it is never
    left out."""
    keys = gx.outline_stroke_keys(_outline(tmp_path / "board.gko"))
    copper = _copper(tmp_path / "plane.gp1", negative=True)
    geom, dropped = gx.render_copper_gerber(copper, keys)
    assert dropped == 0
    assert geom.equals(gx.render_gerber_to_shapely(copper))


def _stack():
    return [gx.GerberStackupLayer(gx.LAYER_ID_TOP, "Top", 0.035, 1.5),
            gx.GerberStackupLayer(gx.LAYER_ID_BOTTOM, "Bottom", 0.035, 0.0)]


def _extract(tmp_path: Path, outline: Path | None):
    top = _copper(tmp_path / "board.gtl", EDGE_TRACK)
    bottom = _copper(tmp_path / "board.gbl")
    return gx.extract_gerber_project(
        copper_files={gx.LAYER_ID_TOP: top, gx.LAYER_ID_BOTTOM: bottom},
        drill_files=[], outline_file=outline, stackup=_stack(),
        pseudo_prjpcb_path=tmp_path / "board.fypa-gerber")


def _copper_area(project) -> float:
    from fypa.altium_geometry import build_per_net_geometry_layers
    return sum(gl.shape.area for gl in build_per_net_geometry_layers(project))


def test_import_leaves_the_outline_out_and_says_so(tmp_path):
    project, warnings = _extract(tmp_path, _outline(tmp_path / "board.gko"))
    edge = 18.0 * 0.2 + 3.14159265 * 0.1 ** 2
    assert _copper_area(project) == pytest.approx(2 * POUR_AREA + edge, rel=1e-3)
    notes = [w for w in warnings if w.startswith("Ignored the board outline")]
    assert notes == [
        "Ignored the board outline drawn on 2 copper films (board.gtl, board.gbl): "
        "10 stroke(s) that are also on the outline film board.gko were not "
        "treated as copper."]
    assert all("\u2014" not in w for w in warnings)


def test_import_without_an_outline_film_is_unchanged(tmp_path):
    project, warnings = _extract(tmp_path, None)
    edge = 18.0 * 0.2 + 3.14159265 * 0.1 ** 2
    # The outline strokes stay as copper (merged with the edge track on Top).
    ring = _ring_area(tmp_path)
    assert _copper_area(project) > 2 * POUR_AREA + edge + 1.9 * ring - 0.1
    assert not any(w.startswith("Ignored the board outline") for w in warnings)


def test_a_copper_film_mapped_as_the_outline_keeps_its_copper(tmp_path):
    """If the outline is mapped to one of the copper films, its strokes all
    match themselves; nothing is left out."""
    top = _copper(tmp_path / "board.gtl", EDGE_TRACK)
    project, warnings = gx.extract_gerber_project(
        copper_files={gx.LAYER_ID_TOP: top}, drill_files=[], outline_file=top,
        stackup=_stack()[:1], pseudo_prjpcb_path=tmp_path / "board.fypa-gerber")
    assert _copper_area(project) == pytest.approx(
        gx.render_gerber_to_shapely(top).area, abs=1e-3)   # 1 um snap; the ring is ~6 mm2
    assert not any(w.startswith("Ignored the board outline") for w in warnings)
