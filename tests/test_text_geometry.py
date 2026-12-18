"""Overlay text and designators drawn as printed (fypa/viewer/text_geometry.py,
from FYTA):
Altium's stroke font and TrueType faces as board geometry, placed and mirrored as
Altium places them, and KiCad text centred on its anchor."""
from __future__ import annotations

import os
from dataclasses import replace

import pytest

from fypa.altium.extract import Pt2D, RawText
from fypa.viewer.text_geometry import stroke_text_shape, text_shape, truetype_text_shape

H, PEN, X, Y = 2.0, 0.2, 10.0, 20.0


def _text(text="CH1", **kw) -> RawText:
    base = RawText(text=text, center=Pt2D(X, Y), height_mm=H, rotation_deg=0.0, layer_id=33,
                   component_index=-1, is_designator=False, is_comment=False,
                   is_mirrored=False, stroke_kind=1, stroke_width_mm=PEN)
    return replace(base, **kw)


def test_stroke_text_sits_on_its_anchor_at_its_height():
    g = stroke_text_shape("H", 1, H, PEN, X, Y, 0.0, False)
    x0, y0, x1, y1 = g.bounds
    # The pen's round ends reach half its width past the glyph.
    assert x0 == pytest.approx(X - PEN / 2, abs=1e-3)
    assert y0 == pytest.approx(Y - PEN / 2, abs=1e-3)
    assert y1 - y0 == pytest.approx(H + PEN, abs=0.01)
    assert x1 > X + H / 3


def test_stroke_text_mirrors_and_turns_about_its_anchor():
    mirrored = stroke_text_shape("H", 1, H, PEN, X, Y, 0.0, True)
    assert mirrored.bounds[2] == pytest.approx(X + PEN / 2, abs=1e-3)
    assert mirrored.bounds[0] < X - H / 3
    turned = stroke_text_shape("H", 1, H, PEN, X, Y, 90.0, False)
    # A quarter turn anticlockwise: the text runs up, its height to the left.
    assert turned.bounds[2] == pytest.approx(X + PEN / 2, abs=1e-3)
    assert turned.bounds[0] == pytest.approx(X - H - PEN / 2, abs=0.01)
    assert turned.bounds[3] > Y + H / 3


def test_stroke_fonts_differ():
    shapes = [stroke_text_shape("R5", k, H, PEN, X, Y, 0.0, False) for k in (1, 2, 3)]
    assert not shapes[0].equals(shapes[1]) and not shapes[1].equals(shapes[2])


def test_kicad_text_is_centred_and_readable():
    up = text_shape(_text("C1"), centred=True)
    cx, cy = up.centroid.x, up.centroid.y
    assert (cx, cy) == (pytest.approx(X, abs=0.15), pytest.approx(Y, abs=0.15))
    # Upside down (180 degrees) reads the same as upright, KiCad's keep-readable.
    flipped = text_shape(_text("C1", rotation_deg=180.0), centred=True)
    assert flipped.symmetric_difference(up).area < 1e-6


@pytest.fixture(scope="module")
def qapp():
    """A GUI application that knows Arial (the offscreen platform has no fonts
    of its own, so Arial is added from the system's)."""
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtGui import QFontDatabase
    from PySide6.QtWidgets import QApplication
    app = QApplication.instance() or QApplication([])
    added = []
    if "Arial" not in QFontDatabase.families():
        windir = os.environ.get("WINDIR", r"C:\Windows")
        for name in ("arial.ttf", "arialbd.ttf"):
            added.append(QFontDatabase.addApplicationFont(os.path.join(windir, "Fonts", name)))
    if "Arial" not in QFontDatabase.families():
        pytest.skip("Arial isn't available to Qt here")
    yield app
    for font_id in added:           # later tests see the platform's fonts, as before
        if font_id >= 0:
            QFontDatabase.removeApplicationFont(font_id)


def test_truetype_text_falls_back_to_the_stroke_font_without_a_face():
    # No GUI application yet in this process (or one without fonts): still drawn.
    g = text_shape(_text(is_stroke=False, font_name="Arial"))
    assert g is not None and g.area > 0


def test_truetype_text_box_anchor(qapp):
    t = _text(is_stroke=False, font_name="Arial", is_bold=True, height_mm=3.0,
              box_anchor=True)
    g = truetype_text_shape(t)
    assert g is not None and g.area > 0
    x0, y0, x1, y1 = g.bounds
    # Text-box placement: the glyphs' box has its bottom-left on the anchor;
    # capitals fill most of the character cell (ascent + descent) but not all.
    assert (x0, y0) == (pytest.approx(X, abs=1e-6), pytest.approx(Y, abs=1e-6))
    assert 0.5 * 3.0 < y1 - y0 < 3.0
    assert x1 - x0 > 3.0


def test_truetype_text_legacy_anchor_is_the_cell_corner(qapp):
    g = truetype_text_shape(_text(is_stroke=False, font_name="Arial", height_mm=3.0))
    assert g is not None
    # The baseline sits one descent above the anchor; capitals stand on it.
    assert Y + 0.1 < g.bounds[1] < Y + 1.0
    assert g.bounds[3] < Y + 3.0


def test_truetype_glyphs_keep_their_counters(qapp):
    g = truetype_text_shape(_text("O", is_stroke=False, font_name="Arial", height_mm=3.0))
    assert g is not None
    assert any(len(p.interiors) for p in getattr(g, "geoms", [g]))


def test_texts_are_drawn_as_geometry_by_row():
    """Designators get their own row's mesh; free overlay text joins the
    Overlay row; comments and special strings are left out."""
    from types import SimpleNamespace

    from fypa.viewer.features import BOTTOM, TOP, build_features

    texts = [
        _text("R1", is_designator=True),
        _text("U7", is_designator=True, layer_id=34, is_mirrored=True),
        _text("REV A"),
        _text("10k", is_comment=True),
        _text(".Designator"),
    ]
    x = SimpleNamespace(pads=[], tracks=[], arcs=[], vias=[], texts=texts)
    board = SimpleNamespace(extract=x, stackup=SimpleNamespace(
        copper=[SimpleNamespace(layer_id=1), SimpleNamespace(layer_id=32)]))
    f = build_features(board)
    assert [(t.key, t.side, t.text) for t in f.texts] == [
        ("designators", TOP, "R1"), ("designators", BOTTOM, "U7"),
        ("silkscreen", TOP, "REV A")]
    for key, side in (("designators", TOP), ("designators", BOTTOM), ("silkscreen", TOP)):
        m = f.meshes[(key, side)]
        assert m.n_items == 1 and len(m.tris) and len(m.tris) % 3 == 0
        assert len(m.edges) and len(m.edges) % 2 == 0
    assert not len(f.meshes[("silkscreen", BOTTOM)].tris)
