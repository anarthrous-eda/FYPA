"""Layer order with see-through layers and when turning the board.

In 2D the selected layer is lifted above the stack and drawn on top. A layer
the Physical layers control has made see-through must not paint over a layer
above it (the selected one included), and must hide nothing behind it: the
lower layers' copper and outlines show through it. These render a real
frame, so they need an OpenGL platform (skipped on ``offscreen``).
"""
from __future__ import annotations

import numpy as np
import pytest

pytest.importorskip("PySide6")

#: A quad over x in [0, 30] and one over x in [-30, 30], y in [-20, 20].
_HALF = np.array([[0, -20], [30, -20], [0, 20],
                  [30, -20], [30, 20], [0, 20]], np.float32)
_WIDE = np.array([[-30, -20], [30, -20], [-30, 20],
                  [30, -20], [30, 20], [-30, 20]], np.float32)
#: The selected layer's lifted z and a lower layer's, as viewport gives them.
_SEL_Z, _LOW_Z = 1.0, -1.6


@pytest.fixture(scope="module")
def qapp():
    import os
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication
    yield QApplication.instance() or QApplication([])


@pytest.fixture
def viewer(qapp):
    """A shown 2D GLMeshViewer, or a skip on a platform without OpenGL (see
    test_marker_occlusion._no_opengl: showing it there can crash Qt)."""
    if qapp.platformName() in ("offscreen", "minimal"):
        pytest.skip("no OpenGL on this Qt platform")
    from fypa.gl_mesh_viewer import GLMeshViewer
    v = GLMeshViewer()
    v.resize(320, 240)
    v.show()
    v.set_supersampling(False)
    yield v
    v.deleteLater()


def _bounds_only(v) -> None:
    """A heatmap that draws nothing, giving the view its extent."""
    v.set_mesh(np.array([-30., 30., -30.]), np.array([-20., -20., 20.]),
               np.array([[0, 1, 2]], np.int32), zs=np.full(3, -5.0, np.float32))
    v.set_mesh_draw_ranges([], [])


def _rail(v, z: float, alpha: float) -> None:
    """A heatmap over the whole view at *z*, of *alpha*."""
    v.set_mesh(np.array([-30., 30., -30., 30.]), np.array([-20., -20., 20., 20.]),
               np.array([[0, 1, 2], [1, 3, 2]], np.int32),
               zs=np.full(4, z, np.float32))
    v.set_values(np.zeros(4, np.float32))
    v.set_levels(-1.0, 1.0)
    if alpha < 1.0:
        v.set_vertex_alpha(np.full(4, alpha, np.float32))


def _copper(v, key, quad, z: float, rgba):
    """As _refresh_copper_layers routes a layer in 2D: opaque before the
    heatmap, see-through after it."""
    from fypa.gl_mesh_viewer import CopperDraw
    v.set_copper_geometry(key, quad, 1)
    return CopperDraw(key, z, rgba[3] >= 1.0, [(rgba, None, None)])


def _rgb(qapp, v, x: float, y: float = 0.0) -> tuple[int, int, int]:
    for _ in range(3):
        qapp.processEvents()
    img = v.grabFramebuffer()
    sx, sy = v.world_to_screen(x, y)
    dpr = img.devicePixelRatio()
    c = img.pixelColor(int(sx * dpr), int(sy * dpr))
    return c.red(), c.green(), c.blue()


def test_board_turn_mirrors_copper_and_reverses_depth(qapp, viewer):
    """The bottom copper covers just the board's positive-X half."""
    v = viewer
    _bounds_only(v)
    v.set_board_bottom_z(_LOW_Z)
    v.set_copper_draws([_copper(v, "bottom", _HALF, _LOW_Z, (0.0, 0.0, 1.0, 1.0)),
                        _copper(v, "top", _WIDE, 0.0, (1.0, 0.0, 0.0, 1.0))])
    v.fit_to_data()
    assert _rgb(qapp, v, 15.0)[0] > 220
    v.flip_board()
    assert v.world_to_screen(15.0, 0.0)[0] < v.width() / 2
    assert _rgb(qapp, v, 15.0)[2] > 220
    assert _rgb(qapp, v, -15.0)[0] > 220
    v.flip_board()
    assert _rgb(qapp, v, 15.0)[0] > 220


def test_board_turn_hides_transparent_copper_on_the_far_side(qapp, viewer):
    v = viewer
    _bounds_only(v)
    v.set_copper_draws([_copper(v, "bottom", _WIDE, _LOW_Z, (1.0, 0.0, 0.0, 1.0)),
                        _copper(v, "top", _HALF, 0.0, (0.0, 0.0, 1.0, 0.5))])
    v.fit_to_data()
    assert _rgb(qapp, v, 15.0)[2] > 90
    v.flip_board()
    assert _rgb(qapp, v, 15.0) == _rgb(qapp, v, -15.0)


@pytest.mark.parametrize("kind", ["rail", "copper"])
def test_board_turn_blends_3d_layers_back_to_front(qapp, viewer, kind):
    """A translucent blue bottom layer should reveal the opaque red top."""
    v = viewer
    v.set_board_bottom_z(_LOW_Z)
    if kind == "rail":
        verts = np.tile(_WIDE, (2, 1))
        v.set_mesh(*verts.T, np.arange(12, dtype=np.int32).reshape(-1, 3),
                   zs=np.repeat([_LOW_Z, 0.0], 6).astype(np.float32))
        v.set_mesh_draw_ranges([0, 6], [6, 6])
        v.set_values(np.repeat([0., 1.], 6).astype(np.float32))
        v.set_levels(0., 1.)
        v.set_colormap(np.repeat([[0, 0, 255, 255], [255, 0, 0, 255]], 128, axis=0))
        v.set_vertex_alpha(np.repeat([0.5, 1.0], 6).astype(np.float32))
    else:
        _bounds_only(v)
        blue = _copper(v, "bottom", _WIDE, _LOW_Z, (0.0, 0.0, 1.0, 0.5))
        red = _copper(v, "top", _WIDE, 0.0, (1.0, 0.0, 0.0, 1.0))
        red.under = False  # 3D draws all copper after the mesh.
        v.set_copper_draws([blue, red])
    v.set_view_mode("3d")
    v.set_view_angles(30, 55, animate=False)
    assert _rgb(qapp, v, 0.0)[0] > 220
    v.flip_board()
    r, _g, b = _rgb(qapp, v, 0.0)
    assert 90 < r < 170 and 90 < b < 170


def test_see_through_lower_copper_is_hidden_by_the_selected_layer(qapp, viewer):
    v = viewer
    _bounds_only(v)
    v.set_copper_draws([_copper(v, "low", _WIDE, _LOW_Z, (1.0, 1.0, 0.0, 0.5)),
                        _copper(v, "sel", _HALF, _SEL_Z, (0.0, 0.0, 1.0, 1.0))])
    v.fit_to_data()
    assert _rgb(qapp, v, -15.0)[0] > 60                  # drawn where uncovered
    r, _g, b = _rgb(qapp, v, 15.0)
    assert r < 30 and b > 220                            # not over the selected


def test_see_through_lower_copper_is_hidden_by_the_selected_heatmap(qapp, viewer):
    v = viewer
    _rail(v, _SEL_Z, 1.0)
    v.set_copper_geometry("low", _WIDE, 1)
    from fypa.gl_mesh_viewer import CopperDraw
    v.set_copper_draws([CopperDraw("low", _LOW_Z, False,
                                   [((1.0, 1.0, 0.0, 0.5), None, None)])])
    v.fit_to_data()
    plain = _rgb(qapp, v, 15.0)
    v.set_copper_draws([])
    assert plain == _rgb(qapp, v, 15.0)


def test_lower_copper_shows_through_see_through_selected_copper(qapp, viewer):
    v = viewer
    _bounds_only(v)
    v.set_copper_draws([_copper(v, "low", _WIDE, _LOW_Z, (1.0, 0.0, 0.0, 1.0)),
                        _copper(v, "sel", _HALF, _SEL_Z, (0.0, 0.0, 1.0, 0.5))])
    v.fit_to_data()
    r, _g, b = _rgb(qapp, v, 15.0)
    assert 90 < r < 170 and 90 < b < 170                 # half each


def test_lower_outline_shows_through_see_through_selected_heatmap(qapp, viewer):
    v = viewer
    _rail(v, _SEL_Z, 0.5)
    seg = np.array([[-25, 0, _LOW_Z], [25, 0, _LOW_Z]], np.float32)
    v.set_outlines(seg, np.array([[1.0, 0.0, 0.0]] * 2, np.float32))
    v.fit_to_data()
    assert _rgb(qapp, v, 0.0, 0.0) != _rgb(qapp, v, 0.0, 10.0)


def test_lower_outline_is_hidden_by_opaque_selected_heatmap(qapp, viewer):
    v = viewer
    _rail(v, _SEL_Z, 1.0)
    seg = np.array([[-25, 0, _LOW_Z], [25, 0, _LOW_Z]], np.float32)
    v.set_outlines(seg, np.array([[1.0, 0.0, 0.0]] * 2, np.float32))
    v.fit_to_data()
    assert _rgb(qapp, v, 0.0, 0.0) == _rgb(qapp, v, 0.0, 10.0)


def test_lower_heatmap_is_hidden_by_opaque_selected_heatmap(qapp, viewer):
    """Two layers' heatmaps in one batch, bottom first: the lower one
    see-through, the selected opaque above it. Only the selected shows."""
    v = viewer
    xs = np.tile([-30., 30., -30., 30.], 2)
    ys = np.tile([-20., -20., 20., 20.], 2)
    zs = np.repeat([_LOW_Z, _SEL_Z], 4).astype(np.float32)
    quad = np.array([[0, 1, 2], [1, 3, 2]], np.int32)
    v.set_mesh(xs, ys, np.concatenate([quad, quad + 4]), zs=zs)
    v.set_values(np.repeat([1.0, -1.0], 4).astype(np.float32))
    v.set_levels(-1.0, 1.0)
    v.fit_to_data()
    alone = _rgb(qapp, v, 0.0)                       # both opaque
    v.set_vertex_alpha(np.repeat([0.5, 1.0], 4).astype(np.float32))
    assert _rgb(qapp, v, 0.0) == alone
