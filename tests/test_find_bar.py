"""Find (Ctrl+F): matching, the bar, and what a hit does on the board.

In editor mode a hit selects the part as a click does; outside it the
yellow jump ring marks it. Zoom to frames it (2D only)."""
from __future__ import annotations

import os
from types import SimpleNamespace

import pytest

pytest.importorskip("PySide6")
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import fypa.altium_viewer as V  # noqa: E402
from fypa.viewer.find_bar import (  # noqa: E402
    FindBar,
    Hit,
    _FindPartMixin,
    find_hits,
    find_matches,
    split_pad_name,
)


@pytest.fixture(scope="module")
def qapp():
    from PySide6.QtWidgets import QApplication
    yield QApplication.instance() or QApplication([])


def test_find_matches_ranks_and_wildcards():
    parts = [("R10", "RC0402-10K"), ("R1", "RC0402-1K"), ("CR1", ""), ("U1", "LM317"),
             ("U2", "R1-REG"), ("R2", "RC0402-1K")]
    assert find_matches("r1", parts) == ["R1", "R10", "U2", "CR1"]
    assert find_matches("RC0402-1K", parts) == ["R1", "R2"]
    assert find_matches("u*", parts) == ["U1", "U2"]
    assert find_matches("r?", parts) == ["R1", "R2"]
    assert find_matches("lm*", parts) == ["U1"]
    assert find_matches("u2, R1*", parts) == ["R1", "R10", "U2"]
    assert find_matches("", parts) == find_matches(" , ", parts) == []
    assert find_matches("zz", parts) == []
    assert find_matches("[", parts) == []           # no pattern syntax but * and ?


def _labels(hits):
    return [h.label for h in hits]


def test_pads_split_on_a_real_designator_only():
    parts = [("U1", ""), ("R63.4", ""), ("J1-A", ""), ("J1", ""), ("U12", "")]
    pads = [("U1", "1"), ("U1", "10"), ("U1", "2"), ("U1", "A1"), ("U1", "A2"),
            ("J1", "A"), ("J1-A", "1"), ("R63.4", "1"), ("R63.4", "2"), ("U12", "1"),
            ("U1", "1")]                            # a name shared by two pads: one match
    assert _labels(find_hits("u1-1", parts, pads)) == ["U1-1", "U1-10"]
    assert find_hits("U1.1", parts, pads) == find_hits("u1-1", parts, pads)
    assert find_hits("u1-1", parts, pads)[0] == Hit("U1", "1")
    # A channel part keeps its name: there is no R63 for the dot to split at.
    assert find_hits("r63.4", parts, pads) == [Hit("R63.4")]
    assert _labels(find_hits("r63.4-2", parts, pads)) == ["R63.4-2"]
    assert _labels(find_hits("r63.4.2", parts, pads)) == ["R63.4-2"]
    # A part and a pad that read the same: both, the part first.
    assert find_hits("j1-a", parts, pads) == [Hit("J1-A"), Hit("J1", "A")]
    # A pad name begun, every pad, and a plain designator.
    assert _labels(find_hits("U1-a", parts, pads)) == ["U1-A1", "U1-A2"]
    assert _labels(find_hits("u1-*", parts, pads)) == [
        "U1-1", "U1-2", "U1-10", "U1-A1", "U1-A2"]
    assert len(find_hits("u1-", parts, pads)) == 5
    assert find_hits("u1", parts, pads) == [Hit("U1"), Hit("U12")]
    assert _labels(find_hits("u*-1", parts, pads)) == ["U1-1", "U12-1", "U1-10"]
    assert find_hits("u7-1", parts, pads) == find_hits("-1", parts, pads) == []
    assert _labels(find_hits("u1-2, u12-1", parts, pads)) == ["U1-2", "U12-1"]


def test_split_pad_name():
    des = {"U1", "J1", "J1-A", "R63.4"}
    assert split_pad_name("U1-1", des) == ("U1", "1")
    assert split_pad_name("U1-A-1", des) == ("U1", "A-1")
    assert split_pad_name("J1-A-1", des) == ("J1-A", "1")     # the longer part wins
    assert split_pad_name("R63.4-1", des) == ("R63.4", "1")
    assert split_pad_name("5", des) is None                    # a free pad
    assert split_pad_name("U1-", des) is None
    assert split_pad_name("Q9-1", des) is None


class _GL:
    def __init__(self) -> None:
        self.framed: list[tuple] = []
        self.outline = None

    def fit_to_bounds(self, *bounds, padding=1.05):
        self.framed.append(bounds)

    def set_primitive_selection_outline(self, rings):
        self.outline = rings


class _Toasts:
    def __init__(self) -> None:
        self.said: list[str] = []

    def showMessage(self, text, _ms=0):  # noqa: N802 (Qt name)
        self.said.append(text)


class _Viewer(_FindPartMixin):
    """The slice of PdnViewer that Find touches."""

    _component_record = V.PdnViewer._component_record
    _primitive_outline_rings = V.PdnViewer._primitive_outline_rings

    def __init__(self, editor: bool) -> None:
        self._editor_mode = editor
        self._gl_viewer = _GL()
        self.view_3d_box = SimpleNamespace(isChecked=lambda: self.in_3d)
        self.in_3d = False
        self._highlight_via_xy = (1.0, 1.0)
        self._editor_multi = [{"kind": "component", "id": "R9"}]
        self._find_pn_cache = None
        self._find_pad_cache = None
        self._loaded_project = None
        self.hidden_sides: set[str] = set()
        self.selected: list[str] = []
        self.copper_picks: list[dict] = []
        self.renders = 0
        self.copper_cleared = 0
        self.toasts = _Toasts()
        self.visible_layers = {1: "Top", 32: "Bottom"}
        self._phys_stackup_rank = {"Top": 0, "Bottom": 1}
        self.pads_overlay_on = True
        self.focus_hides = False

        def pad(name, x, layers, net="VCC"):
            return {"designator": name, "x_mm": x, "y_mm": 22.0, "net": net,
                    "layer_ids": layers,
                    "outline": [[x - 0.2, 21.8], [x + 0.2, 21.8], [x + 0.2, 22.2],
                                [x - 0.2, 22.2], [x - 0.2, 21.8]]}

        self.metadata = {"components": [
            {"designator": "U1", "side": "top", "bbox": [10, 20, 14, 24], "nets": []},
            {"designator": "C7", "side": "bottom", "bbox": [0, 0, 1, 2], "nets": []},
        ], "pads": [
            pad("U1-1", 11.0, [1]),
            pad("U1-2", 12.0, [1, 32], net="GND"),
            pad("U1-2", 13.0, [1, 32], net="GND"),        # split: one match, both outlined
            pad("7", 30.0, [1]),                           # a free pad
        ]}

    def statusBar(self):  # noqa: N802 (Qt name)
        return self.toasts

    def _select_component(self, comp):
        self.selected.append(comp["designator"])

    def _component_side_visible(self, comp):
        return comp.get("side") not in self.hidden_sides

    def _clear_copper_selection(self):
        self.copper_cleared += 1

    def _render(self):
        self.renders += 1

    def _visible_all_copper_layer_ids(self):
        return dict(self.visible_layers)

    def _select_copper_primitive(self, hit):
        self.copper_picks.append(hit)
        self._gl_viewer.set_primitive_selection_outline(self._primitive_outline_rings(hit))

    def _select_copper(self, net, hit=None, anchor_xy=None, layer_id=None):
        self.copper_picks.append(dict(hit, net=net, anchor_xy=anchor_xy))
        self._gl_viewer.set_primitive_selection_outline(self._primitive_outline_rings(hit))

    def _pad_overlay_visible(self, rec):
        return self.pads_overlay_on

    def _focus_blocks_pick(self, net, x=None, y=None, layer_id=None):
        return self.focus_hides



def test_viewer_mode_hit_rings_the_part_and_zooms():
    v = _Viewer(editor=False)
    assert v.find_part("U1")
    assert v._highlight_via_xy == (12.0, 22.0) and v.renders == 1
    assert v.copper_cleared == 1 and not v.selected
    (x0, x1, y0, y1), = v._gl_viewer.framed
    assert x0 < 10 and x1 > 14 and y0 < 20 and y1 > 24
    assert v.find_part("C7", zoom=False) and v._highlight_via_xy == (0.5, 1.0)
    assert len(v._gl_viewer.framed) == 1
    v.in_3d = True                                   # no framing in 3D
    assert v.find_part("U1") and len(v._gl_viewer.framed) == 1
    assert not v.find_part("Q99")


def test_editor_mode_hit_is_a_click():
    v = _Viewer(editor=True)
    assert v.find_part("U1", zoom=False)
    assert v.selected == ["U1"] and v._editor_multi == []
    assert v._highlight_via_xy is None and not v.toasts.said
    # A part on a hidden side is selected all the same, and a note says why
    # it can't be seen.
    v.hidden_sides = {"bottom"}
    assert v.find_part("C7")
    assert v.selected == ["U1", "C7"]
    assert "hidden bottom side" in v.toasts.said[-1]
    assert len(v._gl_viewer.framed) == 1


def test_pad_candidates_split_and_dedupe():
    v = _Viewer(editor=False)
    assert v.find_pad_candidates() == [("U1", "1"), ("U1", "2")]   # no free pad
    assert v._find_pad_index()[("U1", "2")][1]["x_mm"] == 13.0
    assert v._find_pad_index() is v._find_pad_index()                # cached


def test_viewer_mode_pad_hit_is_a_click_and_a_ring():
    v = _Viewer(editor=False)
    assert v.find_pad("U1", "1", zoom=False)
    hit, = v.copper_picks
    assert hit["kind"] == "pad" and hit["layer_id"] == 1 and hit["net"] == "VCC"
    assert v._highlight_via_xy == (11.0, 22.0) and v.renders == 1
    assert len(v._gl_viewer.outline) == 1 and not v._gl_viewer.framed
    # A shared name: the first pad picked and ringed, both outlined, both framed.
    assert v.find_pad("U1", "2")
    assert v._highlight_via_xy == (12.0, 22.0) and len(v._gl_viewer.outline) == 2
    (x0, x1, y0, y1), = v._gl_viewer.framed
    assert x0 < 11.8 and x1 > 13.2 and y0 < 21.8 and y1 > 22.2
    # The topmost visible layer: Bottom when Top is hidden.
    del v.visible_layers[1]
    assert v.find_pad("U1", "2") and v.copper_picks[-1]["layer_id"] == 32
    v.visible_layers.clear()                         # on hidden copper: found anyway
    assert v.find_pad("U1", "2") and v.copper_picks[-1]["layer_id"] == 1
    assert not v.find_pad("U1", "9") and not v.find_pad("Q1", "1")


def test_editor_mode_pad_hit_selects_its_copper():
    v = _Viewer(editor=True)
    assert v.find_pad("U1", "1", zoom=False)
    pick, = v.copper_picks
    assert pick["net"] == "VCC" and pick["anchor_xy"] == (11.0, 22.0)
    assert v._editor_multi == [] and v._highlight_via_xy == (11.0, 22.0)
    assert not v.toasts.said
    v.pads_overlay_on = False
    assert v.find_pad("U1", "2", zoom=False)
    assert "U1-2 is selected but the Pads overlay hides it" in v.toasts.said[-1]
    assert len(v._gl_viewer.outline) == 2
    v.pads_overlay_on, v.focus_hides = True, True
    assert v.find_pad("U1", "1", zoom=False)
    assert "net focus hides it" in v.toasts.said[-1]


def test_part_numbers_come_from_the_schematic_then_the_board():
    v = _Viewer(editor=False)
    assert v.find_candidates() == [("U1", ""), ("C7", "")]   # no design data
    pcb = [SimpleNamespace(designator="U1", source_designator="U1", parameters={}),
           SimpleNamespace(designator="C7", source_designator="",
                           parameters={"Manufacturer Part Number": "GRM155"})]
    sch = [SimpleNamespace(designator="U1",
                           parameters={"Manufacturer Part Number": "LM317"})]
    v._loaded_project = SimpleNamespace(
        extracted=SimpleNamespace(pcb_components=pcb, sch_components=sch))
    assert v.find_candidates() == [("U1", "LM317"), ("C7", "GRM155")]


class _Host:
    """What the bar needs of its viewer."""

    def __init__(self) -> None:
        from PySide6.QtWidgets import QCheckBox, QWidget
        self._gl_viewer = QWidget()
        self._gl_viewer.resize(900, 600)
        self.view_3d_box = QCheckBox()
        self.parts = [("U1", "LM317"), ("U2", "LM317"), ("C7", "GRM155")]
        self.pads = [("U1", "1"), ("U1", "2")]
        self.hits: list[tuple[str, bool]] = []
        self.refuse: set[str] = set()

    def find_candidates(self):
        return self.parts

    def find_pad_candidates(self):
        return self.pads

    def find_part(self, des, zoom=True):
        if des in self.refuse:
            return False
        self.hits.append((des, zoom))
        return True

    def find_pad(self, des, pad, zoom=True):
        self.hits.append((f"{des}-{pad}", zoom))
        return True


def test_the_bar_steps_counts_and_remembers_zoom(qapp):
    from fypa.viewer.prefs import load_find_zoom
    h = _Host()
    bar = FindBar(h)
    h._gl_viewer.show()
    bar.open()
    assert bar.isVisible() and bar.zoom_box.isChecked() and bar.zoom_box.isEnabled()
    bar.edit.setText("lm317")
    assert bar.count.text() == "2 matches" and not h.hits       # typing selects nothing
    assert bar.step() and h.hits == [("U1", True)]
    assert bar.count.text() == "U1   1 of 2"
    assert bar.step() and bar.step(-1) and bar.step(-1)
    assert [d for d, _z in h.hits] == ["U1", "U2", "U1", "U2"]  # round and round
    bar.zoom_box.setChecked(False)
    assert not load_find_zoom()
    bar.edit.setText("c7")
    assert bar.step() and h.hits[-1] == ("C7", False)
    # A pad: reached through find_pad, shown as U1-2 however it was typed.
    bar.edit.setText("u1.2")
    assert bar.count.text() == "1 match"
    assert bar.step() and h.hits[-1] == ("U1-2", False)
    assert bar.count.text() == "U1-2   1 of 1"
    del h.hits[-1]
    # Greyed in 3D.
    h.view_3d_box.setChecked(True)
    bar.sync()
    assert not bar.zoom_box.isEnabled()
    # Nothing found: said in the bar, nothing reached.
    bar.edit.setText("zz")
    assert bar.count.text() == "No matches" and not bar.next_btn.isEnabled()
    assert not bar.step() and len(h.hits) == 5
    h.parts = []
    bar.edit.setText("u1")
    assert bar.count.text() == "This board has no parts"
    # A hit the viewer refuses leaves the current match where it was.
    h.parts = [("U1", ""), ("U2", "")]
    h.refuse = {"U1"}
    bar.edit.setText("u")
    assert not bar.step() and bar.current is None
    bar.close_bar()
    assert not bar.isVisible()
    h._gl_viewer.close()


def test_hotkeys_and_escape_are_wired():
    import inspect

    from fypa.viewer.probes import _ProbeMixin
    from fypa.viewer.viewport import _ViewportMixin
    src = inspect.getsource(_ViewportMixin._install_hotkeys)
    for key in ('"Ctrl+F"', '"F3"', '"Shift+F3"'):
        assert key in src
    assert "_find_bar.close_bar()" in inspect.getsource(_ProbeMixin.eventFilter)
    assert issubclass(V.PdnViewer, _FindPartMixin)
