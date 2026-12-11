"""Topology view mouse gestures match the Board view's.

Wheel zooms about the cursor (any modifier), middle-drag up / down zooms
in / out about the press point, right-drag pans.
"""
from __future__ import annotations

import pytest

pytest.importorskip("PySide6")

_SVG = (b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 2000 2000" '
        b'width="2000" height="2000"><rect x="0" y="0" width="2000" '
        b'height="2000" fill="none" stroke="black"/></svg>')


@pytest.fixture(scope="module")
def qapp():
    import os
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication
    yield QApplication.instance() or QApplication([])


@pytest.fixture
def view(qapp):
    from types import SimpleNamespace

    from PySide6.QtCore import QByteArray

    from fypa.viewer.tabs.topology import _TopologyView

    v = _TopologyView(SimpleNamespace(_topology_model=None))
    v.resize(400, 300)
    v.show()
    v.set_diagram_svg(QByteArray(_SVG))
    yield v
    v.close()
    v.deleteLater()


def _wheel(view, pos, dy, mods=None):
    from PySide6.QtCore import QPoint, QPointF, Qt
    from PySide6.QtGui import QWheelEvent

    p = QPointF(*pos)
    ev = QWheelEvent(p, p, QPoint(0, 0), QPoint(0, dy), Qt.NoButton,
                     mods if mods is not None else Qt.NoModifier,
                     Qt.NoScrollPhase, False)
    view.wheelEvent(ev)
    return ev


def _mouse(view, kind, pos, button, buttons):
    from PySide6.QtCore import QEvent, QPointF, Qt
    from PySide6.QtGui import QMouseEvent

    p = QPointF(*pos)
    etype = {"press": QEvent.MouseButtonPress, "move": QEvent.MouseMove,
             "release": QEvent.MouseButtonRelease}[kind]
    ev = QMouseEvent(etype, p, p, p, button, buttons, Qt.NoModifier)
    getattr(view, {"press": "mousePressEvent", "move": "mouseMoveEvent",
                   "release": "mouseReleaseEvent"}[kind])(ev)


@pytest.mark.parametrize("mods", ["none", "shift", "ctrl"])
def test_wheel_zooms_about_the_cursor_whatever_the_modifier(view, mods):
    from PySide6.QtCore import QPointF, Qt

    mod = {"none": Qt.NoModifier, "shift": Qt.ShiftModifier,
           "ctrl": Qt.ControlModifier}[mods]
    cursor = (120.0, 90.0)
    before = view.diagram_pos(QPointF(*cursor))
    scale = view._current_scale()
    _wheel(view, cursor, 120, mod)
    assert view._current_scale() == pytest.approx(scale * 1.2)
    after = view.diagram_pos(QPointF(*cursor))
    assert after == pytest.approx(before, abs=1.0 / view._current_scale() + 1e-6)


def test_wheel_back_zooms_out(view):
    scale = view._current_scale()
    _wheel(view, (200.0, 150.0), -120)
    assert view._current_scale() == pytest.approx(scale / 1.2)


def test_middle_drag_up_zooms_in_and_back_restores(view):
    from PySide6.QtCore import QPointF, Qt

    origin = (200.0, 150.0)
    pinned = view.diagram_pos(QPointF(*origin))
    scale = view._current_scale()
    _mouse(view, "press", origin, Qt.MiddleButton, Qt.MiddleButton)
    _mouse(view, "move", (200.0, 0.0), Qt.NoButton, Qt.MiddleButton)
    # 150 px up doubles the zoom, about the press point.
    assert view._current_scale() == pytest.approx(scale * 2.0)
    assert view.diagram_pos(QPointF(*origin)) == pytest.approx(pinned, abs=1.0)
    _mouse(view, "move", origin, Qt.NoButton, Qt.MiddleButton)
    assert view._current_scale() == pytest.approx(scale)
    _mouse(view, "release", origin, Qt.MiddleButton, Qt.NoButton)
    assert view._zoom_drag is None


def _right_drag(view, start, end):
    from PySide6.QtCore import Qt

    _mouse(view, "press", start, Qt.RightButton, Qt.RightButton)
    _mouse(view, "move", end, Qt.NoButton, Qt.RightButton)
    _mouse(view, "release", end, Qt.RightButton, Qt.NoButton)


@pytest.mark.parametrize("notches", [3, -12], ids=["zoomed-in", "zoomed-out"])
def test_right_drag_pans_at_any_zoom(view, notches):
    """The diagram point under the cursor follows it, even zoomed out so far
    that the whole diagram fits in the window (no scroll range left)."""
    from PySide6.QtCore import QPointF

    _wheel(view, (200.0, 150.0), 120 * notches)
    if notches < 0:
        assert view._current_scale() * 2000 < 300   # diagram smaller than view
    grabbed = view.diagram_pos(QPointF(200.0, 150.0))
    _right_drag(view, (200.0, 150.0), (130.0, 110.0))
    tol = 1.5 / view._current_scale()
    assert view.diagram_pos(QPointF(130.0, 110.0)) == pytest.approx(grabbed, abs=tol)
    # And back again, past where it started.
    _right_drag(view, (130.0, 110.0), (280.0, 210.0))
    assert view.diagram_pos(QPointF(280.0, 210.0)) == pytest.approx(grabbed, abs=tol)


def test_no_scroll_bars(view):
    assert not view.horizontalScrollBar().isVisible()
    assert not view.verticalScrollBar().isVisible()


@pytest.mark.parametrize("notches", [3, -12], ids=["zoomed-in", "zoomed-out"])
@pytest.mark.parametrize("drag", [(5000.0, 4000.0), (-5000.0, -4000.0)],
                         ids=["right-down", "left-up"])
def test_panning_stops_with_part_of_the_diagram_in_view(view, notches, drag):
    from PySide6.QtCore import QRectF

    _wheel(view, (200.0, 150.0), 120 * notches)
    _right_drag(view, (200.0, 150.0), (200.0 + drag[0], 150.0 + drag[1]))
    seen = view.mapToScene(view.viewport().rect()).boundingRect()
    on_screen = seen.intersected(QRectF(0, 0, 2000, 2000))
    keep = 0.25 * min(seen.width(), 2000)
    assert on_screen.width() >= keep - 2.0 / view._current_scale()
    assert on_screen.height() >= 0.25 * min(seen.height(), 2000) - 2.0 / view._current_scale()


def test_arrow_keys_pan_when_zoomed_out(view):
    from PySide6.QtCore import QEvent, QPointF, Qt
    from PySide6.QtGui import QKeyEvent

    view.fit_in_view()
    _wheel(view, (200.0, 150.0), -360)
    before = view.diagram_pos(QPointF(200.0, 150.0))
    for key in (Qt.Key_Right, Qt.Key_Down):
        view.keyPressEvent(QKeyEvent(QEvent.KeyPress, key, Qt.NoModifier))
    after = view.diagram_pos(QPointF(200.0, 150.0))
    assert after[0] != pytest.approx(before[0], abs=1.0)
    assert after[1] != pytest.approx(before[1], abs=1.0)
