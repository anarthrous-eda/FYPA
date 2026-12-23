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


@pytest.fixture(params=["cube", "turn", "swipe"])
def overlay(gl, request):
    """A control drawn over the board view, and a point on it (viewer px):
    the view cube and Board turn in 3D, the comparison divider in 2D."""
    from types import SimpleNamespace

    from PySide6.QtCore import QPoint
    from PySide6.QtGui import QAction

    from fypa.viewer.swipe import SwipeHandle
    from fypa.viewer.view_cube import ViewCube

    gl.show()
    if request.param in ("cube", "turn"):
        action = QAction(gl, checkable=True, checked=True)
        w = ViewCube(SimpleNamespace(_gl_viewer=gl, view_3d_box=action))
        at = w._centre().toPoint()
        assert w.target_at(w._centre()) is not None
        if request.param == "turn":
            w = w.flip
            at = w.rect().center()
    else:
        gl.set_view_mode("2d")
        w = SwipeHandle(gl)
        w.show_split(True)
        at = QPoint(w._line, w._y)
    start = w.mapTo(gl, at)
    assert gl.childAt(start) is w
    yield w, start
    gl.close()


def _view(gl):
    return (*gl.view_angles(), *gl._cam_target, gl._cam_distance,
            gl._view_center_x, gl._view_center_y, gl._mm_per_pixel)


@pytest.mark.parametrize("button, shift", [
    ("RightButton", True), ("RightButton", False), ("MiddleButton", False)],
    ids=["orbit", "pan", "zoom"])
def test_a_drag_begun_on_an_overlay_moves_the_view_and_ends(gl, overlay, button, shift):
    """The view gets the press, so it must get the moves and the release
    too: without the release it went on turning with no button held."""
    from PySide6.QtCore import QPoint
    from PySide6.QtTest import QTest

    qt = _qt()
    _w, start = overlay
    btn = getattr(qt, button)
    mods = qt.ShiftModifier if shift else qt.NoModifier
    # Through the window, as real input is, so Qt picks the receiver.
    window = gl.windowHandle()
    QTest.mousePress(window, btn, mods, start)
    pressed = _view(gl)
    QTest.mouseMove(window, start + QPoint(-6, -6))      # still over it
    QTest.mouseMove(window, start + QPoint(-12, -12))
    near = _view(gl)
    assert near != pytest.approx(pressed)
    QTest.mouseMove(window, QPoint(60, 60))
    QTest.mouseRelease(window, btn, mods, QPoint(60, 60))
    dragged = _view(gl)
    assert dragged != pytest.approx(near)
    QTest.mouseMove(window, QPoint(120, 90))
    QTest.mouseMove(window, QPoint(200, 140))
    assert _view(gl) == pytest.approx(dragged)


def _qt():
    from PySide6.QtCore import Qt
    return Qt


def test_board_turn_preserves_oblique_close_up_and_is_reversible(gl):
    gl.set_board_bottom_z(-1.6)
    z = -1.6 * gl.vertical_exaggeration()
    target, distance, angles = gl._cam_target, gl._cam_distance, gl.view_angles()
    gl.flip_board()
    assert gl.from_bottom
    assert gl.view_angles() == pytest.approx((200, -50))
    assert gl._cam_target == pytest.approx((*target[:2], z))
    assert gl._cam_distance == distance
    assert gl._pick_point_3d(200, 150) == pytest.approx(gl._cam_target)
    gl.flip_board()
    assert not gl.from_bottom
    assert gl.view_angles() == pytest.approx(angles)
    assert gl._cam_target == pytest.approx(target)
    assert gl._cam_distance == distance


def test_turn_from_edge_and_switch_during_cube_animation(gl):
    gl.set_standard_view("front", animate=False)
    gl.flip_board()
    assert gl.view_angles() == gl.STANDARD_VIEWS["bottom"]
    gl.set_standard_view("top")
    gl.set_view_mode("2d")
    assert gl._view_anim is None
    assert gl.from_bottom
    gl.set_view_mode_preserving("3d")
    assert gl.from_bottom
    gl.fit_3d_view()
    assert gl.from_bottom
    gl.set_standard_view("top", animate=False)
    assert not gl.from_bottom


def test_2d_board_turn_projection_picking_pan_and_zoom(qapp):
    import numpy as np
    from PySide6.QtGui import QVector3D
    from fypa.gl_mesh_viewer import GLMeshViewer

    gl = GLMeshViewer()
    gl.resize(400, 300)
    gl.set_view_center_scale(36, 20, 0.1)
    world = (42.0, 16.0)
    assert gl.world_to_screen(*world) == pytest.approx((260, 190))
    gl.flip_board()
    assert gl.view_center_scale() == (36, 20, 0.1)
    pixel = (140, 190)
    assert gl.world_to_screen(*world) == pytest.approx(pixel)
    assert gl.screen_to_world(*pixel) == pytest.approx(world)
    assert gl.screen_to_world_at_z(*pixel, -1.6) == pytest.approx(world)
    xs, ys = gl._project_points_screen(np.array([42., 30.]), np.array([16., 20.]))
    np.testing.assert_allclose(xs, [140, 260])
    np.testing.assert_allclose(ys, [190, 150])
    mvp = gl._current_mvp()
    top = mvp.map(QVector3D(*world, 0))
    bottom = mvp.map(QVector3D(*world, -1.6))
    assert bottom.z() < top.z()
    assert ((1 + top.x()) * 200, (1 - top.y()) * 150) == pytest.approx(pixel)
    assert gl.navlib_camera_matrix()[0][0] == pytest.approx(-1)
    _wheel(gl, pixel, 120)
    assert gl.world_to_screen(*world) == pytest.approx(pixel)
    _drag(gl, _qt().MiddleButton, pixel, (140, 120))
    assert gl.world_to_screen(*world) == pytest.approx(pixel)
    _drag(gl, _qt().RightButton, pixel, (190, 170))
    assert gl.world_to_screen(*world) == pytest.approx((190, 170))
    gl.flip_board()
    assert gl.world_to_screen(*world) == pytest.approx((210, 170))
