"""The Sources & Sinks tab (fypa.viewer.tabs.sources_sinks).

* rows come from the project, and each committed edit goes straight back
  into it - no Apply;
* rows the tab doesn't own (series elements) keep their place; edited rows
  keep theirs, new ones go at the end;
* a row with an error stays in the project, is listed in the issues panel,
  badges the tab and holds Solve up;
* Undo / Redo step through the tab's own changes; an edit made elsewhere
  refreshes the rows and starts a fresh history;
* a row carried over from the Topology add panel opens the tab on it;
* the Topology tab's click-to-add fills one new row in a panel beside the
  diagram: nothing reaches the project until Add (off while the row has an
  error), Cancel / Esc leave nothing behind, and an Add is one step of the
  tab's Undo history.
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


def test_the_phase_fields_show_for_a_switcher_and_reach_the_project(qapp):
    reg = _ldo_u2()
    v = _Viewer([reg])
    page = v.open()
    ed = page.supplies.editor
    assert ed.phase_in.isHidden()           # an LDO has no phases
    M.set_supply_type(ed.entry.directive, "Switcher")
    ed._edited(reload=True)
    assert not ed.phase_in.isHidden() and not ed.phase_out.isHidden()
    ed.phase_in.setText("U10, U11")
    ed._on_phases()
    ed.phase_out.setText("L10 L11")
    ed._on_phases()
    saved = v._project.editor_directives[0]
    assert saved.phase_in_des == ["U10", "U11"]
    assert saved.phase_out_des == ["L10", "L11"]
    assert not ed.phase_ret.isHidden()
    ed.phase_ret.setText("Q11, Q21")
    ed._on_phases()
    assert v._project.editor_directives[0].phase_ret_des == ["Q11", "Q21"]
    ed.phase_ret.setText("")
    # Cleared again: a single-phase regulator.
    ed.phase_in.setText("")
    ed.phase_out.setText("")
    ed._on_phases()
    assert v._project.editor_directives[0].phase_in_des is None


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
    enabled, _up_to_date, blocked, tip = v._solve_button_state()
    # Grey, but a Ctrl+click still solves (the row is left out).
    assert enabled and blocked and "Sources & Sinks" in tip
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


def test_a_carried_over_row_opens_the_tab_on_it(qapp):
    v = _Viewer([_ldo_u2()])
    v._topology_parts_on_net = lambda _net: set()
    _view, _entries, d = v._ss_new_row("+1V8", "SINK")
    v._open_sources_sinks(preset=d)
    assert v.tabs.currentIndex() == v._sources_sinks_tab_index
    page = v._ss_page
    assert page.tabs.currentWidget() is page.loads
    new = page.loads.editor.entry.directive
    assert new.role == "SINK" and new.p_net == "+1V8"
    assert v._project.editor_directives[-1].id == new.id


# --- the Topology tab's add panel -------------------------------------------

def _topology_viewer(directives=()):
    """The test viewer with the Topology tab's add-panel host (the rest of
    that tab isn't needed to open, fill and commit the panel)."""
    v = _Viewer(directives)
    v._topology_parts_on_net = lambda _net: set()
    v._topology_add_side = v._build_topology_add_side()
    return v


def test_the_add_panel_holds_the_row_until_add(qapp):
    reg = _ldo_u2()
    v = _topology_viewer([reg])
    before = [d.id for d in v._project.editor_directives]
    v._topology_open_add("+3V3_SW", "SINK")
    panel = v._topology_add_panel
    assert panel is not None and not v._topology_add_side.isHidden()
    assert v.tabs.currentIndex() != v._sources_sinks_tab_index   # no jump
    d = panel.directive
    assert (d.role, d.p_net, d.designator) == ("SINK", "+3V3_SW", "U5")
    # Nothing is written while it is being filled in.
    panel._on_value_typed("")
    assert not panel.add_btn.isEnabled()
    assert any("current" in e for e in panel.errors())
    assert [x.id for x in v._project.editor_directives] == before
    # Typing the value lights Add up without leaving the field.
    panel._on_value_typed("250 mA")
    assert panel.add_btn.isEnabled()
    panel.add_btn.click()
    assert v._topology_add_panel is None and v._topology_add_side.isHidden()
    added = v._project.editor_directives[-1]
    assert (added.designator, added.current) == ("U5", 0.25)
    assert v.changes == 1                      # the diagram etc. refreshed


def test_cancel_and_esc_leave_nothing_behind(qapp):
    v = _topology_viewer([_ldo_u2()])
    before = [d.to_dict() for d in v._project.editor_directives]
    v._topology_open_add("+3V3_SW", "SINK")
    v._topology_add_panel.cancel_btn.click()
    assert v._topology_add_panel is None
    v._topology_open_add("+1V8", "SINK")
    v._topology_add_panel.cancelled.emit()      # Esc / the ✕
    assert v._topology_add_panel is None
    assert [d.to_dict() for d in v._project.editor_directives] == before
    assert v.changes == 0


def test_an_add_from_topology_is_one_undo_step_on_the_tab(qapp):
    reg = _ldo_u2()
    v = _topology_viewer([reg])
    v._topology_open_add("+3V3_SW", "SINK")
    panel = v._topology_add_panel
    panel._on_value_typed("0.1")
    panel._on_add()
    new_id = v._project.editor_directives[-1].id
    page = v.open()
    assert page.loads.entry_by_id(new_id) is not None
    assert page.undo_btn.isEnabled()
    v._sources_sinks_undo()
    assert [d.id for d in v._project.editor_directives] == [reg.id]
    v._sources_sinks_undo(redo=True)
    assert v._project.editor_directives[-1].id == new_id


def test_open_in_sources_and_sinks_carries_the_unsaved_row(qapp):
    v = _topology_viewer([_ldo_u2()])
    v._topology_open_add("+12V", "SOURCE")
    panel = v._topology_add_panel
    d = panel.directive
    panel.open_table.emit()
    assert v._topology_add_panel is None
    assert v.tabs.currentIndex() == v._sources_sinks_tab_index
    assert v._ss_page.supplies.editor.entry.directive.id == d.id


def test_gerber_design_shows_the_placeholder(qapp):
    v = _Viewer()
    v._autosetup_last = None
    v.metadata = {"source_kind": "gerber"}
    v.open()
    assert v._ss_stack.currentIndex() == 1
    assert "Gerber" in v._ss_placeholder_label.text()
    assert v._ss_placeholder_btn.text() == "Go to the Board"


# --- Show on Sources & Sinks (the Topology sidebar) -------------------------

def _sidebar_on(v, role, designator, sel):
    from types import SimpleNamespace

    v._topology_side_node = SimpleNamespace(role=role, designator=designator,
                                            label=designator)
    v._editor_selection = sel


def test_show_on_sources_and_sinks_selects_the_parts_row(qapp):
    reg, sink = _ldo_u2(), _sink_u3()
    v = _topology_viewer([reg, sink])
    _sidebar_on(v, "SINK", "U3", {"kind": "component", "designator": "U3"})
    v._topology_side_ss_clicked()
    assert v.tabs.currentIndex() == v._sources_sinks_tab_index
    page = v._ss_page
    assert page.tabs.currentWidget() is page.loads
    assert page.current_id() == sink.id


def test_show_on_sources_and_sinks_takes_the_picked_directive(qapp):
    # U3 is a sink on +1V8 and another on +3V3_MCU; the picker chose the second.
    first, second = _sink_u3(), _sink_u3()
    second.p_net = "+3V3_MCU"
    v = _topology_viewer([first, second])
    _sidebar_on(v, "SINK", "U3", {"kind": "component", "designator": "U3",
                                  "directive_id": second.id})
    v._topology_side_ss_clicked()
    assert v._ss_page.current_id() == second.id


def test_show_on_sources_and_sinks_falls_back_to_the_part(qapp):
    # The picked directive has no row there (a series one): the part's row.
    reg, series = _ldo_u2(), _series_r9()
    series.designator = "U2"
    v = _topology_viewer([reg, series])
    _sidebar_on(v, "REGULATOR", "U2", {"kind": "component", "designator": "U2",
                                       "directive_id": series.id})
    v._topology_side_ss_clicked()
    page = v._ss_page
    assert page.tabs.currentWidget() is page.supplies
    assert page.current_id() == reg.id


def test_part_list_offers_parts_on_a_shorted_net_and_moves_the_sink(qapp):
    """R9 (SERIES) shorts +3V3 to +3V3_SW: a +3V3 sink's Part list also
    offers U5, which only has pins on +3V3_SW - after a separator, in the
    accent colour - and picking it puts the sink on +3V3_SW."""
    from PySide6.QtCore import Qt

    v = _Viewer([_series_r9()])
    page = v.open()
    page.loads._add()
    ed = page.loads.editor
    ed._on_net("+3V3")
    d = ed.entry.directive
    i = ed.part.findData("U5")
    assert i >= 0 and "on +3V3_SW (shorted)" in ed.part.itemText(i)
    assert ed.part.itemData(i, Qt.ForegroundRole) is not None
    assert ed.part.itemData(ed.part.findData("U4"), Qt.ForegroundRole) is None
    ed.part.setCurrentIndex(i)
    ed._on_part(i)
    assert (d.designator, d.p_net) == ("U5", "+3V3_SW")
    # Now on +3V3_SW, U5 is a part of the net and +3V3's parts are the
    # shorted ones.
    i = ed.part.findData("U5")
    assert "shorted" not in ed.part.itemText(i)
    assert ed.part.itemData(i, Qt.ForegroundRole) is None
    assert ed.part.findData("U2") >= 0
    assert "on +3V3 (shorted)" in ed.part.itemText(ed.part.findData("U2"))


def test_show_on_sources_and_sinks_does_nothing_for_a_series_part(qapp):
    v = _topology_viewer([_series_r9()])
    _sidebar_on(v, "SERIES", "R9", {"kind": "component", "designator": "R9"})
    v._topology_side_ss_clicked()
    assert v.tabs.currentIndex() != v._sources_sinks_tab_index
