"""The board's current cuts (fypa.viewer.current_cuts): per-net labels over
the visible layers, the partial-cut warning, Shift+C, and the Shift+Ctrl
gesture placing a cut.

Two layers of the same comb (tests/test_current_cut.py), the second at half
the potentials: a cut across one finger reads 1 A on the first, 0.5 A on
the second.
"""
from __future__ import annotations

import os
from types import SimpleNamespace

import numpy as np
import pytest
import shapely.geometry
import shapely.prepared

pytest.importorskip("PySide6")
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from fypa.altium_viewer import PdnViewer  # noqa: E402
from tests.test_current_cut import _FINGERS, _G, _comb_solution  # noqa: E402

P = PdnViewer
_FINGER_CUT = ((0.5, 5.0), (2.5, 5.0))


class _GL:
    def __init__(self):
        self.cuts = "unset"
        self.line = None

    def set_current_cuts(self, cuts):
        self.cuts = cuts

    def set_measurement_line(self, *a, cut=False):
        self.line = a
        self.cut_style = cut

    def clear_measurement_line(self):
        self.line = None

    def mapFromGlobal(self, _pos):  # noqa: N802 - Qt name
        return SimpleNamespace(x=lambda: -1, y=lambda: -1)   # off the widget

    def width(self):
        return 100

    def height(self):
        return 100


def _comb_shape():
    comb = shapely.geometry.box(0.0, 0.0, 10.0, 2.0)
    for x0, x1 in _FINGERS:
        comb = comb.union(shapely.geometry.box(x0, 2.0, x1, 8.0))
    return shapely.prepared.prep(comb)


@pytest.fixture(scope="module")
def comb():
    return _comb_solution()


@pytest.fixture
def host(comb):
    xys, tris, pot = comb
    geoms = {li: {"xs": xys[:, 0], "ys": xys[:, 1], "tris": tris,
                  "_kept": [(tris, pot * scale, None, len(xys))],
                  "_kept_mesh_idx": [0]}
             for li, scale in ((0, 1.0), (1, 0.5))}
    h = SimpleNamespace(
        solution=SimpleNamespace(
            layer_solutions=[SimpleNamespace(tri_conductances=[])] * 2,
            problem=SimpleNamespace(
                layers=[SimpleNamespace(conductance=_G)] * 2)),
        _gl_viewer=_GL(), _current_cuts=[], _mm_per_pixel=0.01,
        view_3d_box=SimpleNamespace(isChecked=lambda: False),
        _measure_anchor_xy=None, _measure_end_xy=None, _measure_cut=False,
        _layer_probes=[
            {"layer_index": li, "net": "+5V", "physical": phys,
             "prepared_shape": _comb_shape(), "tri_keep": None}
            for li, phys in ((0, "Top"), (1, "Bottom"))],
    )
    h._layer_geometry = lambda li: geoms[li]
    h.toasts = []
    h.statusBar = lambda: SimpleNamespace(
        showMessage=lambda text, ms=0: h.toasts.append((text, ms)))
    for name in ("_add_current_cut", "_clear_current_cuts",
                 "_refresh_current_cuts", "_current_cut_lines",
                 "_current_cut_rows", "_layer_cut_result",
                 "_layer_cut_arrays", "_on_shift_released",
                 "_place_measure_cut"):
        setattr(h, name, getattr(P, name).__get__(h))
    return h


def test_cut_sums_the_visible_layers_per_net(host):
    assert host._add_current_cut(*_FINGER_CUT)
    (row,) = host._current_cut_rows(host._current_cuts[0])
    assert row["net"] == "+5V" and not row["partial"]
    assert row["current_a"] == pytest.approx(-1.5, abs=1e-9)
    assert [p for p, _i in row["layers"]] == ["Top", "Bottom"]
    texts = [t for t, _w in host._gl_viewer.cuts[0]["lines"]]
    assert texts[0] == "Cut 1"
    assert texts[1] == "+5V  -1.5 A"
    assert texts[2] == "   Top -1 A, Bottom -500 mA"


def test_hidden_layer_drops_out(host):
    host._add_current_cut(*_FINGER_CUT)
    host._layer_probes = host._layer_probes[:1]
    host._refresh_current_cuts()
    texts = [t for t, _w in host._gl_viewer.cuts[0]["lines"]]
    assert texts == ["Cut 1", "+5V  -1 A"]


def test_end_on_copper_is_flagged_partial(host):
    host._add_current_cut((0.5, 5.0), (1.5, 5.0))
    lines = host._gl_viewer.cuts[0]["lines"]
    assert lines[1][0].endswith("(partial: line ends on copper)")
    assert lines[1][1] is True


def test_cut_off_copper_is_not_placed_and_toasts(host):
    """Nothing drawn - no line, arrow or label - just a toast."""
    assert not host._add_current_cut((3.0, 3.0), (4.0, 6.0))
    assert host._current_cuts == []
    assert host._gl_viewer.cuts == "unset"
    assert "crosses no visible solved copper" in host.toasts[-1][0]
    # The next real cut is still Cut 1.
    host._add_current_cut(*_FINGER_CUT)
    assert host._current_cuts[0]["n"] == 1


def test_cut_over_hidden_copper_is_kept_but_not_drawn(host):
    host._add_current_cut(*_FINGER_CUT)
    probes = host._layer_probes
    host._layer_probes = []
    host._refresh_current_cuts()
    assert host._gl_viewer.cuts is None and len(host._current_cuts) == 1
    host._layer_probes = probes
    host._refresh_current_cuts()
    assert host._gl_viewer.cuts[0]["lines"][0] == ("Cut 1", False)


def test_tiny_drag_places_nothing(host):
    assert not host._add_current_cut((1.0, 5.0), (1.02, 5.0))   # 2 px
    assert host._current_cuts == []


def test_shift_c_clears_every_cut_and_numbers_restart(host):
    host._add_current_cut(*_FINGER_CUT)
    host._add_current_cut((0.5, 4.0), (6.0, 4.0))
    assert [c["n"] for c in host._current_cuts] == [1, 2]
    host._clear_current_cuts()
    assert host._current_cuts == [] and host._gl_viewer.cuts is None
    host._add_current_cut(*_FINGER_CUT)
    assert host._current_cuts[0]["n"] == 1


def test_cuts_hidden_in_3d_and_kept(host):
    host._add_current_cut(*_FINGER_CUT)
    host.view_3d_box = SimpleNamespace(isChecked=lambda: True)
    host._refresh_current_cuts()
    assert host._gl_viewer.cuts is None and len(host._current_cuts) == 1


def test_new_solution_recomputes(host):
    host._add_current_cut(*_FINGER_CUT)
    assert host._current_cuts[0]["results"]
    host.solution = SimpleNamespace(**vars(host.solution))
    host._current_cuts[0]["results"][(0, None)] = None   # stale marker
    host._refresh_current_cuts()
    assert host._current_cuts[0]["results"] != {(0, None): None}
    assert (0, None) in host._current_cuts[0]["results"]


def test_shift_ctrl_release_places_the_cut(host):
    host._measure_anchor_xy = _FINGER_CUT[0]
    host._measure_end_xy = _FINGER_CUT[1]
    host._measure_cut = True
    host._place_measure_cut()
    assert host._measure_anchor_xy is None and host._gl_viewer.line is None
    assert not host._measure_cut
    assert len(host._current_cuts) == 1
    assert host._current_cuts[0]["a"] == _FINGER_CUT[0]


def test_measure_bits_hint_while_cutting():
    h = SimpleNamespace(
        metadata={}, _editor_mode=False, _measure_anchor_xy=(0.0, 0.0),
        _measure_cut=True, _gl_viewer=_GL(),
        view_3d_box=SimpleNamespace(isChecked=lambda: False),
        mode_combo=SimpleNamespace(currentText=lambda: "Voltage"))
    h._measure_allowed = lambda: P._measure_allowed(h)
    bits = P._measure_bits(h, 1.0, 2.0, 0.5)
    assert bits == ["dx +1.000  dy +2.000 mm",
                    "release to place a current cut (Shift+C clears)"]
    assert h._measure_end_xy == (1.0, 2.0)
    assert np.allclose(h._gl_viewer.line, (0.0, 0.0, 1.0, 2.0))
    # Drawn yellow as a cut in the making, not the measure's white.
    assert h._gl_viewer.cut_style is True
    h._measure_cut = False
    h.mode_combo = SimpleNamespace(currentText=lambda: "Current Density")
    P._measure_bits(h, 1.0, 2.0, 0.5)
    assert h._gl_viewer.cut_style is False


def test_label_rects_step_aside_and_stay_in_view():
    """Zoomed out, two cuts' labels land on each other: the second moves
    off it; one past the right edge is pulled back inside."""
    from PySide6.QtCore import QRectF

    from fypa.gl_mesh_viewer import _place_label_rect

    view = QRectF(0, 0, 400, 300)
    first = _place_label_rect([QRectF(100, 100, 120, 50)], [], [], view)
    assert first == QRectF(100, 100, 120, 50)
    second = _place_label_rect([QRectF(110, 120, 120, 50)], [first], [], view)
    assert not second.intersects(first)
    edge = _place_label_rect([QRectF(350, 10, 120, 50)], [], [], view)
    assert edge.right() <= 398 and edge.left() == 350 - 72


def test_label_rect_keeps_off_cut_lines():
    """A label over a cut's line moves until the line is clear; a later
    candidate (the line's other end) is used when the first spot and its
    neighbours are all blocked."""
    from PySide6.QtCore import QRectF

    from fypa.gl_mesh_viewer import _place_label_rect, _segment_hits_rect

    view = QRectF(0, 0, 400, 300)
    line = ((150.0, 0.0), (150.0, 300.0))          # straight through it
    r = _place_label_rect([QRectF(100, 100, 120, 50)], [], [line], view)
    assert not _segment_hits_rect(*line, r.adjusted(-4, -4, 4, 4))
    assert not _segment_hits_rect((0, 0), (10, 10), QRectF(20, 20, 5, 5))
    assert _segment_hits_rect((0, 0), (30, 30), QRectF(20, 20, 5, 5))
