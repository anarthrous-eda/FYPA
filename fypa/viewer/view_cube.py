# Adapted from FYTA fyta/viewer/view_cube.py at be1b92b for FYPA display and controls.
# AGPL-3.0-or-later. See NOTICE.
"""The view cube: a labelled cube in the board view's bottom-right corner,
above the readout box, that turns with the 3D camera.

Clicking a face turns the camera to look at that face (the standard views:
Top, Bottom, Front, Back, Left, Right). Clicking near an edge looks along
the edge's diagonal, and near a corner from that corner (Top Front Right is
the isometric view). The house at its top right is the default view (as 0). Shown
in 3D only. Board turn sits below Home and stays in place in 2D.

The cube is drawn with the camera's own rotation, orthographic, so its
faces line up with the board's: +Z is Top, -Y Front, +X Right. Its edges
show the axes: each in its axis's colour (X red, Y green, Z blue), the
three from the origin corner (left, front, bottom, ringed) thick and
ending at a corner lettered X, Y or Z.
"""

from __future__ import annotations

import math

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QFont, QPainter, QPainterPath, QPen, QPolygonF, QTransform
from PySide6.QtWidgets import QToolButton, QWidget

from fypa.viewer.theme import _T, current_theme_mode
from fypa.viewer.plain_text import plain

#: The widget's size, px, and the gap above the readout box: room round
#: the cube for the X, Y and Z letters.
SIZE = 136
_GAP = 6
_MARGIN = 8
#: The cube's half-size on screen, px: its corner-to-corner span is at
#: most 2 * sqrt(3) * this.
_HALF = 30.0
#: Share of a face, from each side, that belongs to its edges and corners.
_BAND = 0.24
#: The house (default view) button's rect, top right, clear of the cube.
_HOME = QRectF(SIZE - 26, 2, 24, 24)
_TURN = _HOME.translated(0, SIZE - _HOME.bottom() - _HOME.top())

_FACE_FILL = QColor(226, 230, 237)
_FACE_TEXT = QColor(43, 47, 54)
_EDGE = QColor(125, 133, 148)
_HOVER = QColor(143, 184, 248)
_HOVER_EDGE = QColor(61, 123, 224)
_HOVER_TEXT = QColor(13, 42, 92)
#: Axis colours, X red, Y green, Z blue: each edge takes its axis's colour.
_AXIS = (QColor(229, 83, 75), QColor(87, 171, 90), QColor(83, 155, 245))
#: The origin corner (left, front, bottom), ringed; its three edges are
#: drawn thick, as the axes, to the X, Y and Z corners, which are lettered.
_ORIGIN = (-1, -1, -1)
_AXIS_ENDS = {(1, -1, -1): 0, (-1, 1, -1): 1, (-1, -1, 1): 2}
_ORIGIN_RING = QColor(230, 231, 234)
_ORIGIN_FILL = QColor(21, 22, 24)
#: Where an axis's letter sits: off its corner by this much along the axis
#: and this much out from the cube's centre, in cube half-sizes. A fixed 3D
#: point, so the letter turns with the cube and never jumps.
_LETTER_ALONG = 0.3
_LETTER_OUT = 0.35
#: The letter's gap from its corner's centre on screen, px: its direction
#: comes from the 3D point above, its length is held at this.
_LETTER_GAP = 9.0

# (name, label, normal, a, c): a face's local u runs along a, v along c, so
# its label reads upright when the face is seen in its own standard view.
_FACES = (
    ("top", "TOP", (0, 0, 1), (1, 0, 0), (0, -1, 0)),
    ("bottom", "BOTTOM", (0, 0, -1), (-1, 0, 0), (0, -1, 0)),
    ("front", "FRONT", (0, -1, 0), (1, 0, 0), (0, 0, -1)),
    ("back", "BACK", (0, 1, 0), (-1, 0, 0), (0, 0, -1)),
    ("right", "RIGHT", (1, 0, 0), (0, 1, 0), (0, 0, -1)),
    ("left", "LEFT", (-1, 0, 0), (0, -1, 0), (0, 0, -1)),
)
_FACE_BY_NORMAL = {f[2]: f for f in _FACES}


def _dot(p, q) -> float:
    return p[0] * q[0] + p[1] * q[1] + p[2] * q[2]


def camera_basis(yaw_deg: float, pitch_deg: float):
    """The camera's right, up and back (towards the camera) unit vectors,
    as the board view builds them (GLMeshViewer._orbit_up_vector)."""
    yaw, pitch = math.radians(yaw_deg), math.radians(pitch_deg)
    right = (math.cos(yaw), math.sin(yaw), 0.0)
    up = (-math.sin(pitch) * math.sin(yaw), math.sin(pitch) * math.cos(yaw),
          math.cos(pitch))
    back = (math.cos(pitch) * math.sin(yaw), -math.cos(pitch) * math.cos(yaw),
            math.sin(pitch))
    return right, up, back


def direction_angles(d) -> tuple[float, float]:
    """(yaw, pitch) of a camera looking at the board from direction *d*
    (a target: a face, edge or corner, as a vector of -1 / 0 / 1)."""
    x, y, z = (float(v) for v in d)
    n = math.sqrt(x * x + y * y + z * z)
    x, y, z = x / n, y / n, z / n
    pitch = math.degrees(math.asin(max(-1.0, min(1.0, z))))
    if abs(x) < 1e-9 and abs(y) < 1e-9:
        return (0.0, 90.0) if z > 0 else (180.0, -90.0)   # as Top / Bottom
    return math.degrees(math.atan2(x, -y)), pitch


def _clip_half_plane(poly, nx: float, ny: float, limit: float):
    """The part of convex polygon *poly* ((x, y) pairs) where
    x * nx + y * ny < limit."""
    out = []
    for i, p in enumerate(poly):
        q = poly[(i + 1) % len(poly)]
        fp = p[0] * nx + p[1] * ny - limit
        fq = q[0] * nx + q[1] * ny - limit
        if fp < 0:
            out.append(p)
        if (fp < 0) != (fq < 0):
            t = fp / (fp - fq)
            out.append((p[0] + t * (q[0] - p[0]), p[1] + t * (q[1] - p[1])))
    return out


def letter_point(axis: int):
    """Where the letter of *axis* (0, 1, 2 for X, Y, Z) sits, in cube
    coordinates: off the axis's corner, along the axis and out from the
    centre."""
    q = next(k for k, v in _AXIS_ENDS.items() if v == axis)
    return tuple(q[i] * (1.0 + _LETTER_OUT / math.sqrt(3.0))
                 + (_LETTER_ALONG if i == axis else 0.0) for i in range(3))


def _cell(t: float) -> int:
    return 0 if t < _BAND else 2 if t > 1.0 - _BAND else 1


def _icon_pen(colour: str) -> QPen:
    """Home and Board turn share a rounded stroke at every display scale."""
    pen = QPen(QColor(colour), 1.7)
    pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
    pen.setCapStyle(Qt.PenCapStyle.RoundCap)
    return pen


class BoardTurnButton(QToolButton):
    """A sibling of the cube so only the button covers the 2D canvas."""

    def __init__(self, window) -> None:
        super().__init__(window._gl_viewer)
        self.win = window
        self._icon = self._board_path()
        self.setFixedSize(_TURN.size().toSize())
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setCheckable(True)
        self.clicked.connect(self._turn)
        window._gl_viewer.viewChanged.connect(self.sync)
        self.sync()
        self.show()

    def _turn(self) -> None:
        gl = self.win._gl_viewer
        gl.flip_board()
        if gl.view_mode() == "2d":
            # The layer batches and picks are ordered from the viewing side.
            self.win._render_with_busy_popup()

    def sync(self) -> None:
        bottom = self.win._gl_viewer.from_bottom
        self.setChecked(bottom)
        action = "View from top" if bottom else "View from bottom"
        if action != self.toolTip():
            self.setToolTip(plain(action))
            self.setAccessibleName(action)

    @staticmethod
    def _board_path() -> QPainterPath:
        """A curved arrow over a board in Home's 14 px drawing area."""
        path = QPainterPath()
        path.moveTo(5.5, 8.3)
        path.cubicTo(8, 3.9, 16, 3.9, 18.5, 8.3)
        path.moveTo(18.5, 5)
        path.lineTo(18.5, 8.3)
        path.lineTo(15.2, 8.3)
        path.moveTo(7.25, 11.25)
        path.lineTo(16.75, 11.25)
        path.lineTo(19, 16.4)
        path.lineTo(5, 16.4)
        path.closeSubpath()
        path.moveTo(5, 16.4)
        path.lineTo(5, 19)
        path.lineTo(19, 19)
        path.lineTo(19, 16.4)
        path.moveTo(9, 13.8)
        path.lineTo(10, 13.8)
        return path

    def paintEvent(self, _event) -> None:  # noqa: N802
        t = _T()
        colour = t["fg_strong" if self.underMouse() else "fg"]
        if self.isChecked():
            colour = t["accent"]
            if current_theme_mode() == "dark" and not self.underMouse():
                colour = "#9ac6ff"
        with QPainter(self) as p:
            p.setRenderHint(QPainter.RenderHint.Antialiasing)
            if self.isChecked():
                p.translate(self.width(), 0)
                p.scale(-1, 1)
            p.strokePath(self._icon, _icon_pen(colour))


class ViewCube(QWidget):
    """The view cube and its independent Board turn control."""

    def __init__(self, window) -> None:
        super().__init__(window._gl_viewer)
        self.win = window
        self.viewer = window._gl_viewer
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setMouseTracking(True)
        self.setFixedSize(SIZE, SIZE)
        self._hover = None            # a target (tuple) or "home"
        self._pressed = None
        self.flip = BoardTurnButton(window)
        self.viewer.viewChanged.connect(self.update)
        window.view_3d_box.toggled.connect(lambda _on: self.sync())
        self.sync()

    # --- geometry -------------------------------------------------------------

    def _centre(self) -> QPointF:
        return QPointF(SIZE * 0.5 - 2, SIZE * 0.5 + 4)

    def _project(self, p, right, up) -> QPointF:
        c = self._centre()
        return QPointF(c.x() + _HALF * _dot(p, right), c.y() - _HALF * _dot(p, up))

    def visible_faces(self):
        """(face, facing, transform) for each face towards the camera, where
        *transform* maps the face's local square (0..100, 0..100) to widget
        px and *facing* is how squarely it faces the camera (0..1)."""
        right, up, back = camera_basis(*self.viewer.view_angles())
        unit = QPolygonF([QPointF(0, 0), QPointF(100, 0), QPointF(100, 100),
                          QPointF(0, 100)])
        out = []
        for face in _FACES:
            _name, _label, n, a, c = face
            facing = _dot(n, back)
            if facing < 0.02:
                continue
            corners = [tuple(n[i] + su * a[i] + sv * c[i] for i in range(3))
                       for su, sv in ((-1, -1), (1, -1), (1, 1), (-1, 1))]
            quad = QPolygonF([self._project(p, right, up) for p in corners])
            t = QTransform()
            if QTransform.quadToQuad(unit, quad, t):
                out.append((face, facing, t))
        return out

    def target_at(self, pos: QPointF):
        """The target under *pos* (widget px): "home", a direction tuple
        for a face, edge or corner, or None."""
        if _HOME.contains(pos):
            return "home"
        best = None
        for face, facing, t in self.visible_faces():
            inv, ok = t.inverted()
            if not ok:
                continue
            local = inv.map(pos)
            u, v = local.x() / 100.0, local.y() / 100.0
            if not (0.0 <= u <= 1.0 and 0.0 <= v <= 1.0):
                continue
            if best is None or facing > best[0]:
                best = (facing, face, u, v)
        if best is None:
            return None
        _f, (_name, _label, n, a, c), u, v = best
        du, dv = _cell(u) - 1, _cell(v) - 1
        return tuple(n[i] + du * a[i] + dv * c[i] for i in range(3))

    # --- actions --------------------------------------------------------------

    def activate(self, target) -> None:
        """Turn the camera to *target* (as target_at gives it)."""
        if target == "home":
            self.viewer.reset_3d_view()
            return
        face = _FACE_BY_NORMAL.get(tuple(target))
        if face is not None:
            self.viewer.set_standard_view(face[0])
        else:
            self.viewer.set_view_angles(*direction_angles(target))

    def sync(self) -> None:
        """Shown in 3D only."""
        self.setVisible(self.win.view_3d_box.isChecked())
        self.position()

    def position(self) -> None:
        """Bottom right of the board view, right-aligned with the readout
        box and just above it. With no readout box it sits above the 3D
        view controls hint, or drops into the corner when the hint is
        turned off in Settings > Appearance."""
        v = self.viewer
        chip = v.bottom_right_chip_rect()
        if chip is not None:
            right, bottom = chip.right(), chip.top() - _GAP
        else:
            from fypa.viewer import prefs
            right = v.width() - _MARGIN - v._legend_right_inset
            hint = 34 if prefs.view_option("view_3d_hint", True) else 0
            bottom = v.height() - _MARGIN - hint
        self.move(int(round(right - SIZE)), max(0, int(round(bottom - SIZE))))
        self.raise_()
        self.flip.move(self.pos() + _TURN.topLeft().toPoint())
        self.flip.raise_()
        self.flip.update()

    # --- events ---------------------------------------------------------------

    def _set_hover(self, target) -> None:
        if target == self._hover:
            return
        self._hover = target
        self.setCursor(Qt.CursorShape.PointingHandCursor if target is not None
                       else Qt.CursorShape.ArrowCursor)
        self.update()

    def mouseMoveEvent(self, event) -> None:  # noqa: N802 (Qt override)
        if self._pressed is None and event.buttons():
            # A drag the board took the press of (pan, orbit or zoom).
            self._set_hover(None)
            event.ignore()
            return
        target = self.target_at(event.position())
        self._set_hover(target)
        if target is None:
            event.ignore()                # the board's readout keeps working

    def leaveEvent(self, event) -> None:  # noqa: N802 (Qt override)
        self._set_hover(None)
        super().leaveEvent(event)

    def mousePressEvent(self, event) -> None:  # noqa: N802 (Qt override)
        target = self.target_at(event.position())
        if target is None or event.button() != Qt.MouseButton.LeftButton:
            event.ignore()                # empty corners: the board gets it
            return
        self._pressed = target

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802 (Qt override)
        if self._pressed is None or event.button() != Qt.MouseButton.LeftButton:
            # Qt sends the release here, but the board had the press: without
            # its release the board's drag never ends.
            event.ignore()
            return
        pressed, self._pressed = self._pressed, None
        if self.target_at(event.position()) == pressed:
            self.activate(pressed)

    # --- painting -------------------------------------------------------------

    def paintEvent(self, _event) -> None:  # noqa: N802 (Qt override)
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        self._paint_home(p)
        font = QFont("Segoe UI")
        font.setPixelSize(22)
        font.setBold(True)
        hover = self._hover if self._hover != "home" else None
        faces = sorted(self.visible_faces(), key=lambda f: f[1])
        for face, facing, t in faces:
            _name, label, n, _a, _c = face
            hovered = hover == n
            p.save()
            p.setTransform(t, True)
            if hovered:
                fill, text = _HOVER, _HOVER_TEXT
            else:
                # Grazing faces a little darker, so the cube reads as solid.
                shade = 0.82 + 0.18 * facing
                fill = QColor.fromRgbF(_FACE_FILL.redF() * shade,
                                       _FACE_FILL.greenF() * shade,
                                       _FACE_FILL.blueF() * shade)
                text = _FACE_TEXT
            pen = QPen(_HOVER_EDGE if hovered else _EDGE, 1.6 if hovered else 1.2)
            pen.setCosmetic(True)
            pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
            p.setPen(pen)
            p.setBrush(fill)
            p.drawRect(QRectF(0, 0, 100, 100))
            # Every face in sight keeps its label, however steeply it is
            # seen. As a path: text drawn through a skewing transform gets
            # ClearType colour fringes.
            path = QPainterPath()
            path.addText(0, 0, font, label)
            box = path.boundingRect()
            path.translate(50 - box.center().x(), 50 - box.center().y())
            p.fillPath(path, text)
            p.restore()
        self._paint_edges_and_vertices(p, faces, hover)
        p.end()

    def _paint_edges_and_vertices(self, p: QPainter, faces, hover) -> None:
        """Every edge in sight in its axis's colour, the three from the
        origin corner thick; a dot on every corner in sight, the origin
        ringed and the X, Y and Z ends coloured and lettered; and the
        hovered face, edge or corner in the hover colour."""
        right, up, back = camera_basis(*self.viewer.view_angles())
        corners = set()
        edges = set()
        for (_name, _label, n, a, c), _facing, _t in faces:
            quad = [tuple(n[i] + su * a[i] + sv * c[i] for i in range(3))
                    for su, sv in ((-1, -1), (1, -1), (1, 1), (-1, 1))]
            corners.update(quad)
            edges.update(frozenset((quad[i], quad[(i + 1) % 4])) for i in range(4))
        thin, thick = [], []
        for edge in edges:
            q0, q1 = tuple(edge)
            axis = next(i for i in range(3) if q0[i] != q1[i])
            (thick if _ORIGIN in edge else thin).append((axis, q0, q1))
        for group, width, alpha in ((thin, 1.4, 140), (thick, 2.8, 255)):
            for axis, q0, q1 in group:
                colour = QColor(_AXIS[axis])
                colour.setAlpha(alpha)
                pen = QPen(colour, width)
                pen.setCapStyle(Qt.PenCapStyle.RoundCap)
                p.setPen(pen)
                p.drawLine(self._project(q0, right, up), self._project(q1, right, up))
        face = _FACE_BY_NORMAL.get(hover) if isinstance(hover, tuple) else None
        if face is not None:
            # The hovered face's outline, over the axis colours.
            _name, _label, n, a, c = face
            pen = QPen(_HOVER_EDGE, 1.6)
            pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
            p.setPen(pen)
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.drawPolygon(QPolygonF([
                self._project(tuple(n[i] + su * a[i] + sv * c[i] for i in range(3)), right, up)
                for su, sv in ((-1, -1), (1, -1), (1, 1), (-1, 1))]))
        if hover is not None and sum(1 for v in hover if v) == 2:
            # An edge: its two ends are the hover vector with the free axis
            # at -1 and +1.
            free = next(i for i, v in enumerate(hover) if v == 0)
            ends = []
            for s in (-1, 1):
                q = list(hover)
                q[free] = s
                ends.append(self._project(tuple(q), right, up))
            pen = QPen(_HOVER_EDGE, 3.2)
            pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            p.setPen(pen)
            p.drawLine(ends[0], ends[1])
        for q in corners:
            if q == _ORIGIN or q in _AXIS_ENDS:
                continue                  # with the axes, below
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(_HOVER_EDGE if q == hover else _EDGE)
            r = 4.5 if q == hover else 2.5
            p.drawEllipse(self._project(q, right, up), r, r)
        self._paint_axis_marks(p, faces, hover, right, up, back)

    def _screen(self, x: float, y: float) -> QPointF:
        """Widget px of a point *x* along the camera's right and *y* up."""
        c = self._centre()
        return QPointF(c.x() + _HALF * x, c.y() - _HALF * y)

    def _nearer_than(self, faces, right, up, depth: float, skip=None) -> QPainterPath:
        """The parts of *faces* (as visible_faces gives them) nearer the
        camera than *depth* (along the camera's back vector), leaving out
        the faces through corner *skip*: what hides a point at that depth.

        On a face (n . w = 1), a point x right and y up is at depth
        (1 - x n.right - y n.up) / n.back, so it is nearer where
        x n.right + y n.up < 1 - depth n.back: a half-plane."""
        path = QPainterPath()
        path.setFillRule(Qt.FillRule.WindingFill)
        for (_name, _label, n, a, c), facing, _t in faces:
            if skip is not None and _dot(n, skip) == 1:
                continue                  # a face never hides its own corner
            quad = [tuple(n[i] + su * a[i] + sv * c[i] for i in range(3))
                    for su, sv in ((-1, -1), (1, -1), (1, 1), (-1, 1))]
            poly = _clip_half_plane([(_dot(q, right), _dot(q, up)) for q in quad],
                                    _dot(n, right), _dot(n, up), 1.0 - depth * facing)
            if len(poly) >= 3:
                path.addPolygon(QPolygonF([self._screen(x, y) for x, y in poly]))
                path.closeSubpath()
        return path

    def letter_spot(self, axis: int, right, up) -> QPointF:
        """Widget px of the letter of *axis*: _LETTER_GAP from its corner,
        towards letter_point as the camera sees it. The gap shrinks only
        when that way points almost straight at the camera, so the letter
        moves smoothly at every angle and never jumps."""
        q = next(k for k, v in _AXIS_ENDS.items() if v == axis)
        at = self._project(q, right, up)
        off = tuple(a - b for a, b in zip(letter_point(axis), q, strict=True))
        dx, dy = _HALF * _dot(off, right), -_HALF * _dot(off, up)
        full = _HALF * math.sqrt(_dot(off, off))
        k = _LETTER_GAP / max(math.hypot(dx, dy), 0.5 * full)
        x = min(max(at.x() + dx * k, 6.0), SIZE - 6.0)
        y = min(max(at.y() + dy * k, 6.0), SIZE - 6.0)
        return QPointF(x, y)

    def _paint_axis_marks(self, p: QPainter, faces, hover, right, up, back) -> None:
        """The origin ring, the X, Y and Z dots and their letters. All are
        drawn at every angle, each cut where a nearer face covers it, so
        they pass behind the cube smoothly instead of popping out.

        A letter sits at a fixed 3D point off its corner (along the axis
        and out from the cube's centre), so it turns with the cube."""
        whole = QPainterPath()
        whole.addRect(QRectF(self.rect()))
        everything = self._nearer_than(faces, right, up, -10.0)   # the cube's outline
        font = QFont("Segoe UI")
        font.setPixelSize(10)
        font.setBold(True)
        halo = QPen(_FACE_FILL, 3.0)
        halo.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        for q, axis in ((_ORIGIN, None), *_AXIS_ENDS.items()):
            at = self._project(q, right, up)
            p.save()
            p.setClipPath(whole.subtracted(
                self._nearer_than(faces, right, up, _dot(q, back), skip=q)))
            p.setPen(Qt.PenStyle.NoPen)
            if q == hover:
                p.setBrush(_HOVER_EDGE)
                p.drawEllipse(at, 4.5, 4.5)
            elif axis is None:
                p.setPen(QPen(_ORIGIN_RING, 1.5))
                p.setBrush(_ORIGIN_FILL)
                p.drawEllipse(at, 3.2, 3.2)
            else:
                p.setBrush(_AXIS[axis])
                p.drawEllipse(at, 3.5, 3.5)
            p.restore()
            if axis is None:
                continue
            spot3 = letter_point(axis)
            spot = self.letter_spot(axis, right, up)
            x, y = spot.x(), spot.y()
            path = QPainterPath()
            path.addText(0, 0, font, "XYZ"[axis])
            box = path.boundingRect()
            path.translate(x - box.center().x(), y - box.center().y())
            p.save()
            p.setClipPath(whole.subtracted(
                self._nearer_than(faces, right, up, _dot(spot3, back))))
            # Where the letter is over the cube, a halo in the face colour
            # keeps it clear of the edges and labels.
            p.save()
            p.setClipPath(everything, Qt.ClipOperation.IntersectClip)
            p.strokePath(path, halo)
            p.restore()
            p.fillPath(path, _AXIS[axis])
            p.restore()

    def _paint_home(self, p: QPainter) -> None:
        r = _HOME
        if self._hover == "home":
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QColor(_HOVER.red(), _HOVER.green(), _HOVER.blue(), 90))
            p.drawRoundedRect(r, 5, 5)
        p.setPen(_icon_pen(_T()["fg"]))
        p.setBrush(Qt.BrushStyle.NoBrush)
        x, y = r.x(), r.y()
        p.drawPolyline(QPolygonF([QPointF(x + 5, y + 12), QPointF(x + 12, y + 5),
                                  QPointF(x + 19, y + 12)]))
        p.drawPolyline(QPolygonF([QPointF(x + 7.5, y + 10.5), QPointF(x + 7.5, y + 19),
                                  QPointF(x + 16.5, y + 19), QPointF(x + 16.5, y + 10.5)]))
