"""The Sources & Sinks tab (fypa.viewer.tabs.sources_sinks).

* rows come from the project, and each committed edit goes straight back
  into it - no Apply;
* rows the tab doesn't own (series elements) keep their place; edited rows
  keep theirs, new ones go at the end;
* a row with an error stays in the project, is listed in the issues panel,
  badges the tab and holds Solve up;
* Undo / Redo step through the tab's own changes; an edit made elsewhere
  refreshes the rows and starts a fresh history;
* the click-to-add preset opens the tab on a new row.
"""
from __future__ import annotations

import os

import pytest

pytest.importorskip("PySide6")

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication, QLabel, QMainWindow  # noqa: E402

import fypa.altium_viewer as av  # noqa: E402
from fypa.autosetup import manual as M  # noqa: E402
from fypa.project_file import ProjectFile  # noqa: E402
from fypa.viewer.tab_strip import GroupedTabWidget, TabStrip  # noqa: E402
from fypa.viewer.tabs.sources_sinks import (  # noqa: E402
    SETUP_ROW_ERROR,
    merge_owned,
    quick_row_errors,
)
from tests.test_autosetup import _board  # noqa: E402


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance() or QApplication([])
    yield app


def _ldo_u2() -> M.EditorDirective:
    d = M.new_supply()
    M.set_supply_type(d, "LDO")
    d.p_net, d.designator, d.voltage, d.in_p_net = "+1V8", "U2", 1.8, "+3V3"
    M.set_ground(d, "GND")
    return d


def _sink_u3() -> M.EditorDirective:
    d = M.new_load()
    d.p_net, d.designator, d.current = "+1V8", "U3", 0.1
    M.set_ground(d, "GND")
    return d


def _series_r9() -> M.EditorDirective:
    return M.EditorDirective(kind="component", role="SERIES", designator="R9",
                             p_net="+3V3", n_net="+3V3_SW", resistance=0.01)


class _Viewer(av.PdnViewer):
    """PdnViewer with the tab and just the state it reads. The design view
    comes from a stand-in auto-setup run, so no design has to be loaded."""

    def __init__(self, directives=()):
        QMainWindow.__init__(self)
        self.tabs = GroupedTabWidget()
        self._tab_strip = TabStrip(self.tabs)
        self.tabs.strip = self._tab_strip
        self.metadata = {"prjpcb_path": "board.PrjPcb"}
        self._project = ProjectFile()
        self._project.editor_directives = list(directives)
        self._autosetup_last = (None, _board())
        self.changes = 0
        self._heatmap_tab_index = self.tabs.addTab(QLabel(""), "Board")
        self._sources_sinks_tab_index = self.tabs.addTab(
            self._build_sources_sinks_tab(), "Sources && Sinks")
        self._topology_tab_index = self.tabs.addTab(QLabel(""), "Topology")
        self.tabs.currentChanged.connect(self._on_tabs_current_changed)

    # What a Topology edit refreshes - counted, not run.
    def _topology_directives_changed(self):
        self.changes += 1

    def _refresh_design_issues(self, **_kw):
        pass

    def _refresh_solve_button(self):
        pass

    def _sync_placeholder_tabs(self):
        pass

    def open(self):
        self.tabs.setCurrentIndex(self._sources_sinks_tab_index)
        return self._ss_page


def test_merge_keeps_unowned_rows_and_order():
    reg, sink, series = _ldo_u2(), _sink_u3(), _series_r9()
    new = _sink_u3()
    edited_reg = M.duplicate_keep_id(reg)
    edited_reg.voltage = 1.2
    out = merge_owned([reg, series, sink], [edited_reg, new])
    assert [d.id for d in out] == [reg.id, series.id, new.id]
    assert out[0].voltage == 1.2           # the edited copy, in place
    assert sink not in out                 # removed on the tab


def test_quick_check_finds_plainly_incomplete_rows():
    good, blank = _sink_u3(), M.new_load()
    no_part = M.new_supply()
    no_part.p_net = "+3V3"
    errs = dict(quick_row_errors([good, blank, no_part, _series_r9()]))
    assert set(errs) == {blank.id, no_part.id}
    assert errs[blank.id].endswith("pick a net")
    assert errs[no_part.id].endswith("pick the part")


def test_rows_come_from_the_project(qapp):
    reg, series = _ldo_u2(), _series_r9()
    v = _Viewer([reg, series])
    page = v.open()
    assert v._ss_stack.currentIndex() == 0
    assert [e.directive.id for e in page.supplies.mine()] == [reg.id]
    # The tab's rows are copies: nothing reaches the project until an edit.
    assert page.supplies.editor.entry.directive is not reg


def test_an_edit_goes_straight_into_the_project_and_can_be_undone(qapp):
    reg, series = _ldo_u2(), _series_r9()
    v = _Viewer([reg, series])
    page = v.open()
    ed = page.supplies.editor
    ed.value.setText("1.2 V")
    ed._on_value()
    assert v._project.editor_directives[0].voltage == 1.2
    assert v._project.editor_directives[1].id == series.id
    assert v.changes == 1
    assert page.undo_btn.isEnabled() and not page.redo_btn.isEnabled()
    # Leaving a field unchanged commits nothing.
    ed._on_value()
    assert v.changes == 1 and len(v._ss_undo) == 1

    v._sources_sinks_undo()
    assert v._project.editor_directives[0].voltage == 1.8
    assert page.supplies.editor.entry.directive.voltage == 1.8
    assert page.redo_btn.isEnabled()
    v._sources_sinks_undo(redo=True)
    assert v._project.editor_directives[0].voltage == 1.2


def test_ctrl_z_on_the_tab_undoes_the_tab(qapp):
    reg = _ldo_u2()
    v = _Viewer([reg])
    page = v.open()
    page.supplies._add()
    assert len(v._project.editor_directives) == 2
    v._undo_marker_action()            # the window's Ctrl+Z
    assert len(v._project.editor_directives) == 1


def test_a_row_with_an_error_is_kept_and_holds_solve_up(qapp):
    v = _Viewer([_ldo_u2()])
    page = v.open()
    page.loads._add()
    new = v._project.editor_directives[-1]
    assert new.role == "SINK" and new.p_net is None     # in the project
    errs = v._sources_sinks_errors()
    assert [e[0] for e in errs] == [new.id]
    # The tab's name stays plain.
    assert v.tabs.tabText(v._sources_sinks_tab_index) == "Sources && Sinks"
    issues = v._sources_sinks_design_issues()
    assert [(i.kind, i.ref) for i in issues] == [(SETUP_ROW_ERROR, new.id)]
    enabled, tip = v._solve_button_state()
    assert not enabled and "Sources & Sinks" in tip
    # Fixed: the badge and the hold go.
    ed = page.loads.editor
    ed._on_net("+1V8")
    ed.part.setCurrentIndex(ed.part.findData("U3"))
    ed._on_part(0)
    ed.value.setText("50 mA")
    ed._on_value()
    assert v._sources_sinks_errors() == []
    assert v.tabs.tabText(v._sources_sinks_tab_index) == "Sources && Sinks"


def test_saved_half_filled_row_holds_solve_before_the_tab_is_opened(qapp):
    blank = M.new_load()
    v = _Viewer([_ldo_u2(), blank])
    assert [e[0] for e in v._sources_sinks_errors()] == [blank.id]


def test_an_edit_made_elsewhere_refreshes_the_rows_and_the_history(qapp):
    reg = _ldo_u2()
    v = _Viewer([reg])
    page = v.open()
    page.supplies._add()
    assert v._ss_undo
    v.tabs.setCurrentIndex(v._topology_tab_index)
    # e.g. the Topology form changes the regulator's voltage
    v._project.editor_directives[0].voltage = 2.5
    page = v.open()
    assert page.supplies.entry_by_id(reg.id).directive.voltage == 2.5
    assert not v._ss_undo and not page.undo_btn.isEnabled()


def test_click_to_add_opens_the_tab_on_a_new_row(qapp):
    v = _Viewer([_ldo_u2()])
    v._topology_parts_on_net = lambda _net: set()
    v._open_sources_sinks(net="+1V8", role="SINK")
    assert v.tabs.currentIndex() == v._sources_sinks_tab_index
    page = v._ss_page
    assert page.tabs.currentWidget() is page.loads
    new = page.loads.editor.entry.directive
    assert new.role == "SINK" and new.p_net == "+1V8"
    assert v._project.editor_directives[-1].id == new.id


def test_gerber_design_shows_the_placeholder(qapp):
    v = _Viewer()
    v._autosetup_last = None
    v.metadata = {"source_kind": "gerber"}
    v.open()
    assert v._ss_stack.currentIndex() == 1
    assert "Gerber" in v._ss_placeholder_label.text()
    assert v._ss_placeholder_btn.text() == "Go to the Board"
