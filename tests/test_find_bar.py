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
from fypa.viewer.find_bar import FindBar, _FindPartMixin, find_matches  # noqa: E402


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


class _GL:
    def __init__(self) -> None:
        self.framed: list[tuple] = []

    def fit_to_bounds(self, *bounds, padding=1.05):
        self.framed.append(bounds)


class _Toasts:
    def __init__(self) -> None:
        self.said: list[str] = []

    def showMessage(self, text, _ms=0):  # noqa: N802 (Qt name)
        self.said.append(text)


class _Viewer(_FindPartMixin):
    """The slice of PdnViewer that Find touches."""

    _component_record = V.PdnViewer._component_record

    def __init__(self, editor: bool) -> None:
        self._editor_mode = editor
        self._gl_viewer = _GL()
        self.view_3d_box = SimpleNamespace(isChecked=lambda: self.in_3d)
        self.in_3d = False
        self._highlight_via_xy = (1.0, 1.0)
        self._editor_multi = [{"kind": "component", "id": "R9"}]
        self._find_pn_cache = None
        self._loaded_project = None
        self.hidden_sides: set[str] = set()
        self.selected: list[str] = []
        self.renders = 0
        self.copper_cleared = 0
        self.toasts = _Toasts()
        self.metadata = {"components": [
            {"designator": "U1", "side": "top", "bbox": [10, 20, 14, 24], "nets": []},
            {"designator": "C7", "side": "bottom", "bbox": [0, 0, 1, 2], "nets": []},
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
        self.hits: list[tuple[str, bool]] = []
        self.refuse: set[str] = set()

    def find_candidates(self):
        return self.parts

    def find_part(self, des, zoom=True):
        if des in self.refuse:
            return False
        self.hits.append((des, zoom))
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
