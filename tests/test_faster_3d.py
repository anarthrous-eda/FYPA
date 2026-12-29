"""What keeps the 3D board quick: the parts in few draws, small buffers, and
the fast graphics card."""
from __future__ import annotations

import os

import numpy as np
import pytest

pytest.importorskip("PySide6")
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from fypa.gpu_preference import with_fast_card  # noqa: E402
from fypa.viewer import board_scene  # noqa: E402
from fypa.viewer.board_scene import Bodies  # noqa: E402
from fypa.viewer.lit_surface import (  # noqa: E402
    COLOUR_STRIDE,
    LitSurfacePass,
    SurfaceDraw,
    bevel_strips,
    flat_vertices,
    merge_ranges,
)


def _mesh(n: int, value: float) -> np.ndarray:
    return np.full((n, COLOUR_STRIDE), value, np.float32)


def _models():
    return {"U1": ("top", _mesh(3, 1), False), "R1": ("top", _mesh(6, 2), True),
            "R2": ("bottom", _mesh(3, 3), True), "R3": ("top", _mesh(9, 4), True),
            "R4": ("top", _mesh(3, 5), True)}


def test_parts_share_a_buffer_per_side_and_material():
    bodies, models = Bodies(_models()), _models()
    assert list(bodies) == list(models)
    batches = {(b.side, b.approx): b for b in bodies.batches}
    assert set(batches) == {("top", False), ("top", True), ("bottom", True)}
    assert len({b.key for b in bodies.batches}) == 3
    for name, (side, mesh, approx) in models.items():
        assert bodies[name][0] == side and bodies[name][2] == approx
        assert np.array_equal(bodies[name][1], mesh)
        # Kept once: the body is a part of its buffer.
        assert np.shares_memory(bodies[name][1], batches[side, approx].verts)
    b = batches["top", True]
    for name, first, count in zip(b.names, b.first, b.count, strict=True):
        assert np.array_equal(b.verts[first:first + count], models[name][1])
    assert [r.tolist() for r in b.ranges(lambda _n: True)] == [[0], [18]]
    assert [r.tolist() for r in b.ranges(lambda n: n != "R3")] == [[0, 15], [6, 3]]
    assert [r.tolist() for r in b.ranges(lambda _n: False)] == [[], []]
    assert Bodies({}).batches == []


def test_a_buffer_has_a_largest_size(monkeypatch):
    monkeypatch.setattr(board_scene, "MAX_BATCH_VERTICES", 8)
    batches = [b for b in Bodies(_models()).batches if (b.side, b.approx) == ("top", True)]
    # R3 alone is over it, and still drawn.
    assert [b.names for b in batches] == [["R1"], ["R3"], ["R4"]]
    assert len({b.key for b in batches}) == 3


def test_touching_runs_are_joined():
    first, count = merge_ranges(np.array([0, 3, 9, 12, 20]), np.array([3, 3, 3, 3, 1]))
    assert first.tolist() == [0, 9, 20] and count.tolist() == [6, 6, 1]


def test_a_flat_face_is_kept_as_x_and_y():
    from shapely import box
    lit = LitSurfacePass()
    tris = np.array([[0, 0], [1, 0], [0, 1]], np.float32)
    lit.set_geometry("face", flat_vertices(tris, 0.5))
    face = lit._bufs["face"]
    assert np.array_equal(face["pending"], tris) and face["stride"] == 2
    assert face["rest"] == [0.5, 0.0, 0.0, 1.0, 0.0, 0.0] and face["n"] == 3
    strips = bevel_strips(box(0, 0, 1, 1))
    lit.set_geometry("edge", strips)
    assert np.array_equal(lit._bufs["edge"]["pending"], strips)
    lit.set_geometry("none", np.zeros((0, 8), np.float32))
    assert lit._bufs["none"]["n"] == 0


def test_a_face_turned_from_the_camera():
    away = LitSurfacePass._faces_away
    top = SurfaceDraw("t", (0, 0, 0, 1), z=0.0)
    under = SurfaceDraw("b", (0, 0, 0, 1), z=-1.6, nz=-1.0)
    above = {"ortho": False, "eye": (0, 0, 50.0), "back": (0, 0, 1.0)}
    below = {"ortho": False, "eye": (0, 0, -50.0), "back": (0, 0, -1.0)}
    for ortho in (False, True):
        for cam, seen, hidden in ((above, top, under), (below, under, top)):
            cam = {**cam, "ortho": ortho}
            assert not away(cam, seen, 1.0) and away(cam, hidden, 1.0)
    # The face is where the layer spacing puts it.
    assert not away(below, under, 10.0) and away(below, under, 40.0)


def test_a_choice_of_graphics_card_in_windows_is_left_alone():
    assert with_fast_card(None) == "GpuPreference=2;"
    assert with_fast_card("AppStatus=4;") == "AppStatus=4;GpuPreference=2;"
    assert with_fast_card("GpuPreference=1;") is None


@pytest.fixture
def viewer():
    """A 3D viewer, never on screen; skipped where Qt has no OpenGL."""
    from PySide6.QtWidgets import QApplication

    from fypa.gl_mesh_viewer import GLMeshViewer
    app = QApplication.instance() or QApplication([])
    if app.platformName() in ("offscreen", "minimal"):
        pytest.skip("no OpenGL on this Qt platform")
    v = GLMeshViewer()
    v.resize(320, 240)
    v.set_mesh(np.array([-30., 30., -30.]), np.array([-20., -20., 20.]),
               np.array([[0, 1, 2]], np.int32), zs=np.full(3, -5.0, np.float32))
    v.set_mesh_draw_ranges([], [])
    v.set_board_bottom_z(-1.6)
    v.set_view_mode("3d")
    yield v
    v.deleteLater()


def _quad(x0: float, x1: float, z: float = 0.0) -> np.ndarray:
    a, b, c, d = (x0, -20), (x1, -20), (x1, 20), (x0, 20)
    return flat_vertices(np.array([a, b, c, a, c, d], np.float32), z)


def _rgb(v, x: float) -> tuple[int, int, int]:
    img = v.grabFramebuffer()
    sx, sy = v.world_to_screen(x, 0.0)
    c = img.pixelColor(int(sx * img.devicePixelRatio()), int(sy * img.devicePixelRatio()))
    return c.red(), c.green(), c.blue()


_GREEN, _WHITE = (0.0, 0.5, 0.0, 1.0), (1.0, 1.0, 1.0, 1.0)


def test_only_the_parts_asked_for_are_drawn(viewer):
    v = viewer
    v.set_view_angles(0, 90, animate=False)
    v.set_surface_geometry("board", _quad(-30, 30))
    # Not flat: the first part stands higher.
    v.set_surface_geometry("parts", np.concatenate([_quad(5, 25, 2.0), _quad(-25, -5, 1.0)]))

    def shown(first) -> tuple[bool, bool]:
        runs = np.array(first, np.int32), np.full(len(first), 6, np.int32)
        v.set_surface_draws([SurfaceDraw("board", _GREEN, spec=0.0, base=True),
                             SurfaceDraw("parts", _WHITE, spec=0.0, base=True, ranges=runs)])
        return min(_rgb(v, -15)) > 120, min(_rgb(v, 15)) > 120

    assert shown([6]) == (True, False) and shown([0]) == (False, True)
    assert shown([0, 6]) == (True, True) and shown([]) == (False, False)


@pytest.mark.parametrize("projection", ["perspective", "orthographic"])
def test_each_face_shows_its_own_paint(viewer, projection):
    v = viewer
    v.set_projection(projection)
    v.set_surface_geometry("face", _quad(-30, 30))
    red, blue = (0.8, 0.0, 0.0, 1.0), (0.0, 0.0, 0.8, 1.0)
    v.set_surface_draws([SurfaceDraw("face", _GREEN, spec=0.0, base=True),
                         SurfaceDraw("face", _GREEN, z=-1.6, nz=-1.0, spec=0.0, base=True),
                         SurfaceDraw("face", red, spec=0.0),
                         SurfaceDraw("face", blue, z=-1.6, nz=-1.0, spec=0.0)])
    v.set_view_angles(0, 90, animate=False)
    r, g, b = _rgb(v, 15)
    assert r > 60 > max(g, b), (r, g, b)
    v.set_view_angles(0, -90, animate=False)
    r, g, b = _rgb(v, 15)
    assert b > 60 > max(r, g), (r, g, b)
