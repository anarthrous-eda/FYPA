# Adapted from FYTA (github.com/anarthrous-eda/FYTA) fyta/viewer/text_geometry.py at
# commit 2ce16fb, itself adapted from FYPA's fypa/viewer/truetype_text.py and
# fypa/altium/loader.py's stroke-font layout. Changed for FYPA: imports only.
# AGPL-3.0-or-later; see NOTICE.
"""Overlay text and designators as board geometry, drawn as Altium prints them.

A screen label in the interface's font, centred on the text's anchor, reads
nothing like the silkscreen: Altium anchors text at its bottom-left corner and
prints it in one of its three single-stroke fonts or in a TrueType face, at a
height in millimetres. Here each text becomes its printed shape in board
millimetres, so it scales with zoom, mirrors on the bottom side and lies on
the board in 2D, 3D and the realistic view.

Stroke-font text is laid out from Altium's own glyph tables (altium_monkey's)
and swept by a round pen of the text's stroke width. TrueType text is outlined
in its real face with Qt's font engine. Altium sizes TrueType text by its
character cell: the height is the font's ascent + descent. Placement depends
on the record:

* ``box_anchor`` (Altium's text-box mode): the bottom-left corner of the
  glyphs' bounding box sits on the anchor, in the text's rotated frame,
  whatever the justification;
* otherwise (legacy text): the anchor is the bottom-left of the character
  cell, one descent below the baseline.
"""
from __future__ import annotations

import math

import numpy as np
import shapely
from shapely.geometry.base import BaseGeometry

from fypa.altium.extract import RawText

# TrueType layout pixel size: large, so the flattened outline is fine next to
# the glyph; the result is scaled to the real height.
_LAYOUT_PX = 256
# A stroke text with no pen width (a KiCad text without a thickness) is drawn
# at this share of its height, about KiCad's default.
_DEFAULT_PEN_FRAC = 0.15
_MIN_PEN_MM = 0.02


def _stroke_font_tables(kind: int):
    """``(glyphs, advances)`` of one of Altium's three PCB stroke fonts.

    ``kind`` is Altium's ``stroke_font_type``: 1 = Default, 2 = Sans Serif,
    3 = Serif; 0 and unknown values are Default, as in Altium's renderer."""
    import altium_monkey.altium_stroke_font_data as sfd
    if kind == 2:
        return sfd.STROKE_FONT_SANS_SERIF, sfd.STROKE_ADVANCES_SANS_SERIF
    if kind == 3:
        return sfd.STROKE_FONT_SERIF, sfd.STROKE_ADVANCES_SERIF
    return sfd.STROKE_FONT_DEFAULT, sfd.STROKE_ADVANCES_DEFAULT


def _place(pts: np.ndarray, scale: float, mirrored: bool, rotation_deg: float,
           x: float, y: float) -> np.ndarray:
    """Local text coordinates to board mm: scale, mirror (bottom side), rotate
    counter-clockwise about the anchor, move to it."""
    a = math.radians(rotation_deg)
    c, s = math.cos(a), math.sin(a)
    lx = pts[:, 0] * (-scale if mirrored else scale)
    ly = pts[:, 1] * scale
    return np.column_stack((x + lx * c - ly * s, y + lx * s + ly * c))


def stroke_text_shape(text: str, kind: int, height_mm: float, pen_mm: float,
                      x: float, y: float, rotation_deg: float, mirrored: bool,
                      *, centred: bool = False) -> BaseGeometry | None:
    """*text* in an Altium stroke font, swept by a round pen *pen_mm* wide.

    The glyph tables are normalised to a unit character height with the
    baseline at y = 0; the advances (with Altium's per-font spacing) are in
    the same unit. The anchor is the start of the baseline, or the middle of
    the text when *centred*."""
    if height_mm <= 0.0 or not text:
        return None
    try:
        glyphs, advances = _stroke_font_tables(kind)
    except Exception:  # noqa: BLE001 - no font tables: no text, not a failed load
        return None
    strokes: list[np.ndarray] = []
    pen = 0.0
    for ch in text:
        code = ord(ch)
        for stroke in glyphs.get(code, ()):
            if len(stroke) >= 2:
                pts = np.asarray(stroke, dtype=np.float64)
                strokes.append(np.column_stack((pts[:, 0] + pen, pts[:, 1])))
        pen += float(advances.get(code, 0.7))
    if not strokes:
        return None
    if centred:
        allp = np.concatenate(strokes)
        mid = 0.5 * (allp.min(axis=0) + allp.max(axis=0))
        strokes = [s - mid for s in strokes]
    if pen_mm <= 0.0:
        pen_mm = _DEFAULT_PEN_FRAC * height_mm
    lines = shapely.MultiLineString(
        [_place(s, height_mm, mirrored, rotation_deg, x, y) for s in strokes])
    # A round pen: round caps and joins, as Altium strokes its fonts.
    return lines.buffer(max(pen_mm, _MIN_PEN_MM) / 2, quad_segs=2)


def _glyph_shape(text: str, font_name: str, bold: bool, italic: bool):
    """``(shape, cell, descent)``: *text*'s glyphs in font units (y up,
    baseline at 0) with the font's ascent + descent and descent; ``None``
    when there is no font engine or nothing could be laid out."""
    from PySide6.QtGui import (
        QFont,
        QFontDatabase,
        QFontMetricsF,
        QGuiApplication,
        QPainterPath,
    )

    # No GUI application, or a platform with no fonts (offscreen): no face.
    if (not isinstance(QGuiApplication.instance(), QGuiApplication)
            or not QFontDatabase.families()):
        return None
    font = QFont(font_name)
    font.setPixelSize(_LAYOUT_PX)
    font.setBold(bold)
    font.setItalic(italic)
    fm = QFontMetricsF(font)
    path = QPainterPath()
    path.addText(0.0, 0.0, font, text)

    # TrueType outlines fill non-zero: outer contours run one way, counters
    # (the hole in "O") the other. Split the rings by winding, union each
    # group and subtract, which holds for letters that touch or overlap.
    outers_pos: list[BaseGeometry] = []
    outers_neg: list[BaseGeometry] = []
    biggest = (0.0, 1.0)
    for qpoly in path.toSubpathPolygons():
        pts = np.asarray([(p.x(), -p.y()) for p in qpoly.toList()],  # Qt y is down
                         dtype=np.float64)
        if len(pts) < 3:
            continue
        ring = shapely.Polygon(pts)
        if not ring.is_valid:
            ring = ring.buffer(0)
        if ring.is_empty or ring.area <= 0.0:
            continue
        xs, ys = pts[:, 0], pts[:, 1]
        signed = 0.5 * float(np.dot(xs, np.roll(ys, -1)) - np.dot(ys, np.roll(xs, -1)))
        (outers_pos if signed > 0 else outers_neg).append(ring)
        if abs(signed) > biggest[0]:
            biggest = (abs(signed), math.copysign(1.0, signed))
    outers, holes = (outers_pos, outers_neg) if biggest[1] > 0 else (outers_neg, outers_pos)
    if not outers:
        return None
    try:
        shape = shapely.unary_union(outers)
        if holes:
            shape = shape.difference(shapely.unary_union(holes))
    except Exception:  # noqa: BLE001 - a face that will not outline is left out
        return None
    if shape.is_empty:
        return None
    return shape, fm.ascent() + fm.descent(), fm.descent()


def truetype_text_shape(t: RawText, text: str | None = None) -> BaseGeometry | None:
    """*t* outlined in its TrueType face; ``None`` with no font engine."""
    text = t.text if text is None else text
    if not text.strip() or t.height_mm <= 0.0:
        return None
    laid = _glyph_shape(text, t.font_name or "Arial", t.is_bold, t.is_italic)
    if laid is None:
        return None
    shape, cell, descent = laid
    if cell <= 0.0:
        return None
    if t.box_anchor:
        # Text-box placement: the glyphs' bounding box has its bottom-left
        # corner on the anchor (the justification is already in the anchor).
        off = np.array([-shape.bounds[0], -shape.bounds[1]])
    else:
        # Legacy placement: the bottom-left of the character cell.
        off = np.array([0.0, descent])
    s = t.height_mm / cell
    return shapely.transform(
        shape, lambda p: _place(p + off, s, t.is_mirrored, t.rotation_deg,
                                t.center.x, t.center.y))


def text_shape(t: RawText, *, centred: bool = False) -> BaseGeometry | None:
    """The printed shape of *t*, in board mm: its stroke font, or its
    TrueType face (the Default stroke font when no face can be outlined).
    *centred*: the anchor is the text's middle and the text is kept readable
    (KiCad turns text between 90 and 270 degrees the other way up)."""
    if not t.is_stroke:
        shape = truetype_text_shape(t)
        if shape is not None:
            return shape
    rotation = t.rotation_deg
    if centred and 90.0 < rotation % 360.0 <= 270.0:
        rotation += 180.0
    return stroke_text_shape(t.text, t.stroke_kind, t.height_mm, t.stroke_width_mm,
                             t.center.x, t.center.y, rotation, t.is_mirrored,
                             centred=centred)
