"""3D mouse navigation acts on the board point under the cursor.

Right-drag pans with that point held under the cursor (so the pan rate
follows the zoom), Shift+right-drag orbits around it, and the wheel and
middle drag zoom toward it - the point stays put on screen throughout.
"""
from __future__ import annotations

import math

import pytest

pytest.importorskip("PySide6")

BOARD = (0.0, 100.0, 0.0, 50.0)   # x_min, x_max, y_min, y_max (mm)
Z_MAX = 0.2                       # top of the stack (mm, before exaggeration)
# world_to_screen goes through QMatrix4x4, which is single precision.
PX_TOL = 1e-3


@pytest.fixture(scope="module")
def qapp():
    import os
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication
    yield QApplication.instance() or QApplication([])


@pytest.fixture(params=["perspective", "orthographic"])
def gl(qapp, request):
    from fypa.gl_mesh_viewer import GLMeshViewer
    g = GLMeshViewer()
    g.resize(400, 300)
    g.set_navlib_frame_bounds(BOARD)
    g._data_z_max = Z_MAX
    g.set_view_mode("3d")
    g.set_projection(request.param)
    # A tilted view zoomed in on part of the board.
    g._cam_yaw_deg, g._cam_pitch_deg = 20.0, 50.0
    g._cam_target = (40.0, 20.0, 0.0)
    g._cam_distance = 15.0
    return g


def _screen_of(gl, p):
    """Pixel of a point in the camera's (exaggerated) world space."""
    return gl.world_to_screen(p[0], p[1], p[2] / gl._vertical_exaggeration)


def _drag(gl, button, start, end, mods=None, steps=4):
    from PySide6.QtCore import QEvent, QPointF, Qt
    from PySide6.QtGui import QMouseEvent

    mods = Qt.NoModifier if mods is None else mods
    p = QPointF(*start)
    gl.mousePressEvent(QMouseEvent(QEvent.MouseButtonPress, p, p, p,
                                   button, button, mods))
    for i in range(1, steps + 1):
        f = i / steps
        p = QPointF(start[0] + (end[0] - start[0]) * f,
                    start[1] + (end[1] - start[1]) * f)
        gl.mouseMoveEvent(QMouseEvent(QEvent.MouseMove, p, p, p,
                                      Qt.NoButton, button, mods))
    gl.mouseReleaseEvent(QMouseEvent(QEvent.MouseButtonRelease, p, p, p,
                                     button, Qt.NoButton, mods))


def _wheel(gl, pos, delta):
    from PySide6.QtCore import QPoint, QPointF, Qt
    from PySide6.QtGui import QWheelEvent

    p = QPointF(*pos)
    gl.wheelEvent(QWheelEvent(p, p, QPoint(0, 0), QPoint(0, delta),
                              Qt.NoButton, Qt.NoModifier,
                              Qt.NoScrollPhase, False))


def test_pick_lands_on_the_copper_top(gl):
    p = gl._pick_point_3d(150.0, 120.0)
    assert p[2] == pytest.approx(Z_MAX * gl._vertical_exaggeration)
    assert _screen_of(gl, p) == pytest.approx((150.0, 120.0), abs=PX_TOL)


def test_rebase_does_not_move_the_picture(gl):
    probes = [(10.0, 5.0, 0.0), (60.0, 40.0, 2.0), (35.0, 22.0, 1.0)]
    before = [_screen_of(gl, p) for p in probes]
    gl._rebase_target_to(gl._pick_point_3d(330.0, 40.0))
    for p, px in zip(probes, before, strict=True):
        assert _screen_of(gl, p) == pytest.approx(px, abs=PX_TOL)


def test_pan_keeps_the_grabbed_point_under_the_cursor(gl):
    start, end = (150.0, 120.0), (260.0, 200.0)
    grabbed = gl._pick_point_3d(*start)
    _drag(gl, _qt().RightButton, start, end)
    assert _screen_of(gl, grabbed) == pytest.approx(end, abs=PX_TOL)


def test_pan_is_not_slowed_by_a_target_near_the_camera(gl):
    """A target left just in front of the camera (as panning a tilted
    view or zooming to the copper used to leave it) made panning crawl."""
    if gl.projection() == "orthographic":
        pytest.skip("orthographic pan speed doesn't depend on depth")
    cam = gl._camera_position()
    _r, _u, back = gl._camera_basis()
    gl._cam_target = tuple(cam[i] - 0.05 * back[i] for i in range(3))
    gl._cam_distance = 0.05
    start, end = (200.0, 150.0), (300.0, 150.0)
    grabbed = gl._pick_point_3d(*start)
    _drag(gl, _qt().RightButton, start, end)
    assert _screen_of(gl, grabbed) == pytest.approx(end, abs=PX_TOL)


def test_orbit_pivots_on_the_point_under_the_cursor(gl):
    qt = _qt()
    start = (100.0, 200.0)
    pivot = gl._pick_point_3d(*start)
    yaw0, pitch0 = gl.view_angles()
    _drag(gl, qt.RightButton, start, (180.0, 160.0), mods=qt.ShiftModifier)
    yaw1, pitch1 = gl.view_angles()
    assert yaw1 == pytest.approx(yaw0 - 80.0 / gl._ROTATE_PIXELS_PER_DEG)
    assert pitch1 == pytest.approx(pitch0 - 40.0 / gl._ROTATE_PIXELS_PER_DEG)
    assert _screen_of(gl, pivot) == pytest.approx(start, abs=PX_TOL)


def test_orbit_clamps_pitch_and_still_holds_the_pivot(gl):
    qt = _qt()
    start = (220.0, 100.0)
    pivot = gl._pick_point_3d(*start)
    _drag(gl, qt.RightButton, start, (220.0, 2000.0), mods=qt.ShiftModifier)
    assert gl.view_angles()[1] == 90.0
    assert _screen_of(gl, pivot) == pytest.approx(start, abs=PX_TOL)


@pytest.mark.parametrize("delta", [120, -120], ids=["in", "out"])
def test_wheel_zooms_about_the_cursor(gl, delta):
    pos = (320.0, 60.0)
    pivot = gl._pick_point_3d(*pos)
    d0 = math.dist(gl._camera_position(), pivot)
    _wheel(gl, pos, delta)
    assert _screen_of(gl, pivot) == pytest.approx(pos, abs=PX_TOL)
    if gl.projection() == "perspective":
        d1 = math.dist(gl._camera_position(), pivot)
        expected = 1.0 / 1.2 if delta > 0 else 1.2
        assert d1 / d0 == pytest.approx(expected)


def test_wheel_zoom_in_stops_short_of_the_copper(gl):
    pos = (200.0, 150.0)
    for _ in range(200):
        _wheel(gl, pos, 120)
    assert gl._cam_distance == pytest.approx(gl._CAM_MIN_COPPER_CLEARANCE)


def test_middle_drag_zooms_about_the_press_point(gl):
    start = (90.0, 220.0)
    pivot = gl._pick_point_3d(*start)
    _drag(gl, _qt().MiddleButton, start, (90.0, 70.0))
    assert _screen_of(gl, pivot) == pytest.approx(start, abs=PX_TOL)


def test_off_board_press_falls_back_to_the_target_depth(qapp):
    from fypa.gl_mesh_viewer import GLMeshViewer
    g = GLMeshViewer()
    g.resize(400, 300)
    g.set_view_mode("3d")      # no board bounds at all
    g._cam_target = (5.0, 5.0, 0.0)
    g._cam_distance = 30.0
    p = g._pick_point_3d(200.0, 150.0)
    assert p == pytest.approx(g._cam_target)
    _drag(g, _qt().RightButton, (200.0, 150.0), (250.0, 150.0))
    assert _screen_of(g, p) == pytest.approx((250.0, 150.0), abs=PX_TOL)


def _qt():
    from PySide6.QtCore import Qt
    return Qt
