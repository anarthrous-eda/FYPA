"""The Board's 2D view pans freely but stops before the board leaves it.

Along each axis at least a quarter of the smaller of the view and the board
stays on screen - the same limit as the Topology canvas.
"""
from __future__ import annotations

import pytest

pytest.importorskip("PySide6")

BOARD = (0.0, 100.0, 0.0, 50.0)   # x_min, x_max, y_min, y_max (mm)


@pytest.fixture(scope="module")
def qapp():
    import os
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication
    yield QApplication.instance() or QApplication([])


@pytest.fixture
def gl(qapp):
    from fypa.gl_mesh_viewer import GLMeshViewer
    g = GLMeshViewer()
    g.resize(200, 200)
    g.set_view_mode("2d")
    g.set_navlib_frame_bounds(BOARD)
    return g


def _on_screen(gl) -> tuple[float, float, float, float]:
    """(board width shown, view width, board height shown, view height)."""
    x0, x1, y0, y1 = gl.view_range()
    bx0, bx1, by0, by1 = BOARD
    return (max(0.0, min(x1, bx1) - max(x0, bx0)), x1 - x0,
            max(0.0, min(y1, by1) - max(y0, by0)), y1 - y0)


def _right_drag(gl, start, end):
    from PySide6.QtCore import QEvent, QPointF, Qt
    from PySide6.QtGui import QMouseEvent

    for etype, pos, button, buttons in (
        (QEvent.MouseButtonPress, start, Qt.RightButton, Qt.RightButton),
        (QEvent.MouseMove, end, Qt.NoButton, Qt.RightButton),
        (QEvent.MouseButtonRelease, end, Qt.RightButton, Qt.NoButton),
    ):
        p = QPointF(*pos)
        ev = QMouseEvent(etype, p, p, p, button, buttons, Qt.NoModifier)
        {QEvent.MouseButtonPress: gl.mousePressEvent,
         QEvent.MouseMove: gl.mouseMoveEvent,
         QEvent.MouseButtonRelease: gl.mouseReleaseEvent}[etype](ev)


@pytest.mark.parametrize("mpp", [0.05, 5.0], ids=["zoomed-in", "zoomed-out"])
@pytest.mark.parametrize("drag", [(5000, 4000), (-5000, -4000)],
                         ids=["right-down", "left-up"])
def test_right_drag_stops_with_part_of_the_board_in_view(gl, mpp, drag):
    gl.set_view_center_scale(50.0, 25.0, mpp)
    _right_drag(gl, (100.0, 100.0), (100.0 + drag[0], 100.0 + drag[1]))
    shown_w, view_w, shown_h, view_h = _on_screen(gl)
    assert shown_w == pytest.approx(0.25 * min(view_w, 100.0))
    assert shown_h == pytest.approx(0.25 * min(view_h, 50.0))


def test_panning_inside_the_limit_is_untouched(gl):
    gl.set_view_center_scale(50.0, 25.0, 1.0)     # whole board in view
    _right_drag(gl, (100.0, 100.0), (160.0, 70.0))
    cx, cy, _ = gl.view_center_scale()
    assert (cx, cy) == pytest.approx((-10.0, -5.0))  # drag right/up: board follows


def test_wheel_zoom_out_at_the_edge_keeps_the_board_in_view(gl):
    from PySide6.QtCore import QPoint, QPointF, Qt
    from PySide6.QtGui import QWheelEvent

    gl.set_view_center_scale(100.0, 50.0, 0.05)   # corner of the board
    p = QPointF(0.0, 200.0)
    for _ in range(30):
        gl.wheelEvent(QWheelEvent(p, p, QPoint(0, 0), QPoint(0, -120),
                                  Qt.NoButton, Qt.NoModifier,
                                  Qt.NoScrollPhase, False))
    shown_w, view_w, shown_h, view_h = _on_screen(gl)
    assert shown_w >= 0.25 * min(view_w, 100.0) - 1e-9
    assert shown_h >= 0.25 * min(view_h, 50.0) - 1e-9


def test_no_board_no_limit(qapp):
    from fypa.gl_mesh_viewer import GLMeshViewer
    g = GLMeshViewer()
    g.resize(200, 200)
    g.set_view_center_scale(1000.0, -1000.0, 0.1)
    assert g.view_center_scale()[:2] == (1000.0, -1000.0)
