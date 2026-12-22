"""Scenario workflow on a synthetic solved rail, with no desktop or CAD files."""
from __future__ import annotations

import numpy as np
import pytest

from fypa import whatif as W


def _result(voltage, *, remesh=False):
    from shapely.geometry import Polygon
    from fypa.lean_solution import LeanLayer, LeanLayerSolution, LeanProblem, LeanSolution

    xy = np.array([[0., 0.], [50., 0.], [50., 40.], [0., 40.]])
    shape = Polygon(xy)
    faces = [[0, 1, 2], [0, 2, 3]]
    v = [1., voltage, voltage, 1.]
    if remesh:
        xy = np.vstack([xy, [25., 20.]])
        faces = [[0, 1, 4], [1, 2, 4], [2, 3, 4], [3, 0, 4]]
        v.append((1 + voltage) / 2)
    layer = LeanLayerSolution([xy], [np.array(faces, np.int32)], [np.array(v)],
                              [np.ones(len(faces))], temperature_rises=[np.full(len(faces), 3.)])
    solution = LeanSolution(LeanProblem([LeanLayer("Top|VCC", 10., shape, 1)]),
                            [layer], {"thermal_ambient_c": 22.})
    meta = {"directives": [{"role": "SOURCE", "designator": "J1",
                            "terminals": {"P": {"requested_net": "VCC", "pins": []}}}],
            "stackup": [{"name": "Top", "layer_id": 1, "copper_thickness_mm": .035,
                         "copper_thickness_mil": 1.378, "copper_thickness_oz": 1.,
                         "sheet_conductance_S": 10., "sheet_resistance_milliohm_per_sq": 100.}]}
    return solution, meta


@pytest.fixture
def window(monkeypatch):
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    monkeypatch.setenv("FYPA_COPPER_BACKGROUND", "0")
    from PySide6.QtCore import QCoreApplication, QEvent
    from PySide6.QtWidgets import QApplication
    from fypa.viewer import prefs
    from fypa.viewer.window import PdnViewer

    app = QApplication.instance() or QApplication([])
    monkeypatch.setattr(prefs, "view_option", lambda name, default=False: default)
    monkeypatch.setattr(prefs, "save_view_option", lambda *args: None)
    sol, meta = _result(.8)
    w = PdnViewer(sol, metadata=meta)
    w._has_design_to_solve = lambda: True
    w._solve_stale = False
    w._refresh_whatif_panel()
    try:
        yield w
    finally:
        # Flush zero-delay layout and warning-count callbacks before deletion.
        app.processEvents()
        app.removeEventFilter(w)
        w.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)


def _solved(w):
    s = W.WhatIfScenario("Copper & vias", status=W.STATUS_OK, base_fingerprint=w._whatif_base_fp,
                         settings_overrides={"temperature_c": 64.})
    w._whatifs.append(s)
    w._whatif_loaded = (s.id, *_result(.9, remesh=True))
    w._select_scenario(s.id)
    return s


def test_new_edit_duplicate_reset_and_switch(window, monkeypatch):
    w = window
    monkeypatch.setattr(w, "_ask_scenario_name", lambda *_: "Trial")
    base = w._solve_settings.temperature_c
    w.tabs.setCurrentIndex(w._scenarios_tab_index)
    w._scenario_new.click()
    s = w._whatif_selected()
    assert s.name == "Trial"
    assert w.tabs.currentIndex() == w._properties_tab_index
    assert w._scenario_editing.currentText() == "Trial"
    assert w._scenario_form and w._scenario_inputs.currentWidget() == w._scenario_form
    assert w._scenario_form.window() == w
    w._scenario_form._edits["temperature_c"].setText("65")
    w._scenario_form._thk_edits[1].setText("70")
    assert s.settings_overrides == {"temperature_c": 65.}
    assert s.stackup_thickness_mm == {1: .07}
    assert w._solve_settings.temperature_c == base
    assert w._scenario_edits.rowCount() == 2
    assert w.mode_combo.currentText() == "Copper"
    assert not w._has_solve_results()
    assert w._solve_btn.text() == "Run Scenario"
    assert w._act_solve.isEnabled()
    calls = []
    monkeypatch.setattr(w, "_run_waits_for_design", lambda *_: False)
    monkeypatch.setattr(w, "_on_whatif_run", lambda: calls.append(w._whatif_selected_id))
    w._act_solve.trigger()
    assert calls == [s.id]
    monkeypatch.setattr(w, "_ask_scenario_name", lambda *_: "Second")
    w.tabs.setCurrentIndex(w._scenarios_tab_index)
    assert w._scenario_overview.rowCount() == 2
    w._scenario_copy.click()
    copy = w._whatif_selected()
    assert copy.name == "Second" and copy.status == W.STATUS_NOT_RUN
    w._scenario_edits.cellWidget(0, 1).click()
    assert not copy.settings_overrides and s.settings_overrides
    w._whatif_view_chip.base_button.click()
    assert w._whatif_selected() is None and w._has_solve_results()
    assert w._scenario_overview.currentRow() == 0
    assert w._scenario_inputs.currentIndex() == 0
    assert w._solve_btn.text() == "Run"
    w._scenario_overview.setCurrentCell(1, 0)
    assert w._whatif_selected() is s
    assert w._scenario_form._edits["temperature_c"].text() == "65"


def test_board_and_scenario_arrows_are_separate_from_the_labels(window):
    from PySide6.QtCore import Qt
    from fypa.viewer.chevrons import ChevronToolButton

    s = _solved(window)
    window.mode_combo.setCurrentText("Current Density")
    window._canvas.sync()
    mode = window._canvas.mode
    switch = window._whatif_view_chip.open_button
    assert mode.text() == "Current Density"
    assert mode.toolTip() == "Current Density  (M / Shift+M)"
    assert switch.text().replace("&&", "&") == "Scenario  ·  " + s.name
    for button in (mode, switch, window._whatif_more_btn, window._whatif_punch_export_btn):
        assert isinstance(button, ChevronToolButton)
        assert button.menu() is not None
        assert button.text() == button.text().strip()
    mode.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonIconOnly)
    assert mode.sizeHint().width() >= mode.iconSize().width() + 16


def _board_menu(w):
    from fypa.viewer.board_mode_menu import ComparisonGrid

    w._canvas.mode_menu()
    actions = w._canvas.mode.menu().actions()
    assert len(actions) == 1
    grid = actions[0].defaultWidget()
    assert isinstance(grid, ComparisonGrid)
    return grid


def _second_run(w, tmp_path, monkeypatch):
    from fypa import cli

    path = tmp_path / "cool.pkl"
    path.touch()
    second = W.WhatIfScenario("Cool board", status=W.STATUS_OK, base_fingerprint=w._whatif_base_fp,
                              result_pickle=str(path))
    pair = _result(.7)
    monkeypatch.setattr(cli, "_load_solution_pickle", lambda filename: pair)
    w._whatifs.append(second)
    return second, pair


def test_reference_popup_opens_below_for_either_selection(window, tmp_path, monkeypatch):
    from PySide6.QtCore import QPoint
    from fypa.viewer.theme import _build_app_stylesheet

    _solved(window)
    _second_run(window, tmp_path, monkeypatch)
    menu = window._canvas.mode.menu()
    menu.setStyleSheet(_build_app_stylesheet("dark"))
    menu.popup(QPoint(20, 20))
    picker = menu.actions()[0].defaultWidget().reference
    for index in (0, 1):
        picker.setCurrentIndex(index)
        picker.showPopup()
        assert picker.view().window().y() >= picker.mapToGlobal(QPoint(0, picker.height())).y() - 1
        picker.hidePopup()
    # With insufficient space under the picker Qt can still flip the list up.
    menu.move(20, picker.screen().availableGeometry().bottom() - menu.height())
    picker.showPopup()
    assert picker.view().window().geometry().bottom() <= picker.mapToGlobal(QPoint()).y()
    picker.hidePopup()
    menu.close()


def test_two_scenario_comparison_and_swap_keep_base_intact(window, tmp_path, monkeypatch):
    from fypa.whatif_vias import AddedVia

    w = window
    base = w.solution
    first = _solved(w)
    original = w.solution
    other, (cool, _) = _second_run(w, tmp_path, monkeypatch)
    other.added_vias = [AddedVia(5., 5., "VCC", 1, 32, .6, .3)]
    w._whatifs.append(W.WhatIfScenario("Not solved"))
    w._whatif_open["board"] = True
    w.tabs.setCurrentIndex(w._heatmap_tab_index)
    w.mode_combo.setCurrentText("Voltage")
    grid = _board_menu(w)
    picker = grid.reference
    assert [picker.itemText(i) for i in range(picker.count())] == ["Base design", "Cool board"]
    picker.setCurrentIndex(1)
    assert w.solution is original and w._whatif_loaded[0] == first.id
    assert w._whatif_view == "whatif" and w._board_reference_pair()[0] is cool
    grid.cells[w.mode_combo.currentIndex(), 1].click()
    w._swipe.setValue(6400)
    assert w._scenario_mesh._probe_at_point(25., 20.)[0] == pytest.approx(.85)
    assert w._probe_at_point(25., 20.)[0] == pytest.approx(.95)
    assert w._whatif_banner.text().startswith(other.name)
    assert not w._whatif_view_chip.swap_button.isHidden()
    assert len(w._gl_viewer._swipe_reference_markers) == 3
    assert not w._gl_viewer._swipe_markers
    w._whatif_view_chip.swap_button.click()
    assert w._whatif_selected() is other and w.solution is cool
    assert w._scenario_mesh.solution is original and w._swipe.fraction == .64
    assert len(w._gl_viewer._swipe_markers) == 3
    assert not w._gl_viewer._swipe_reference_markers
    grid = _board_menu(w)
    assert grid.reference.currentData() == first.id
    grid.cells[w.mode_combo.currentIndex(), 2].click()
    assert w._probe_at_point(25., 20.)[0] == pytest.approx(-.1)
    assert w._vmin < 0
    w._whatif_view_chip.swap_button.click()
    assert w._probe_at_point(25., 20.)[0] == pytest.approx(.1)
    assert w._vmax > 0 and w._vmin >= 0
    assert f"{first.name} − {other.name}" in w._whatif_banner.text()
    assert w._whatif_base_pair()[0] is base
    _board_menu(w).reference.setCurrentIndex(0)
    assert w._scenario_mesh.solution is base
    assert w._probe_at_point(25., 20.)[0] == pytest.approx(.05)
    assert w._whatif_view_chip.swap_button.isHidden()
    w._select_scenario(None)
    assert w.solution is base and w._board_reference is None


def test_reference_compatibility_and_temperature_require_both_runs(window, tmp_path, monkeypatch):
    w = window
    first = _solved(w)
    other, (cool, meta) = _second_run(w, tmp_path, monkeypatch)
    w._set_board_reference(first.id)
    assert w._board_reference is None
    meta["stackup"][0]["name"] = "Different"
    _board_menu(w).reference.setCurrentIndex(1)
    assert w._board_reference is None and w._whatif_loaded[0] == first.id
    meta["stackup"][0]["name"] = "Top"
    del cool.layer_solutions[0].temperature_rises
    w.mode_combo.setCurrentText("Temperature")
    w._show_scenario_board("swipe")
    grid = _board_menu(w)
    grid.reference.setCurrentIndex(1)
    assert w._whatif_view == "whatif" and w.mode_combo.currentText() == "Temperature"
    assert not grid.cells[w.mode_combo.currentIndex(), 2].isEnabled()
    assert w._board_reference_scenario() is other
    w._select_scenario(None)
    assert w._board_reference is None


def test_board_comparison_cells_select_field_and_view_together(window):
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest

    w = window
    _solved(w)
    w.tabs.setCurrentIndex(w._heatmap_tab_index)
    w.mode_combo.setCurrentText("Copper")
    w.view_3d_box.setChecked(True)
    index = w.mode_combo.findText
    for name, column, view in [
        ("Current Density", 1, "swipe"),
        ("Voltage", 1, "swipe"),
        ("Power Density", 2, "diff"),
        ("Voltage Drop", 2, "diff"),
        ("Voltage Drop", 0, "whatif"),
    ]:
        grid = _board_menu(w)
        row = index(name)
        QTest.mouseClick(grid.cells[row, column], Qt.LeftButton)
        assert w.mode_combo.currentText() == name
        assert w._whatif_view == view
        assert w._swipe.isHidden() == (view != "swipe")
        if name == "Voltage":
            assert w._swipe.fraction == .6
        assert not w.view_3d_box.isChecked()
        assert w._canvas.mode.text() == name
        assert (w._canvas.mode._trailing_icon is not None) == (column != 0)
        grid = _board_menu(w)
        assert [pos for pos, cell in grid.cells.items() if cell.isChecked()] == [(row, column)]
        if name == "Current Density":
            w._swipe.setValue(6000)


def test_board_menu_only_offers_supported_comparisons(window):
    w = window
    _solved(w)
    index = w.mode_combo.findText
    grid = _board_menu(w)
    for name in ("Via Current", "Copper"):
        assert grid.cells[index(name), 0].isEnabled()
        for col in (1, 2):
            button = grid.cells[index(name), col]
            assert not button.isEnabled() and "single view" in button.toolTip()
            button.click()
            assert w._whatif_view == "whatif"
    temp = index("Temperature")
    assert all(grid.cells[temp, col].isEnabled() for col in range(3))
    del w._whatif_base_pair()[0].layer_solutions[0].temperature_rises
    grid = _board_menu(w)
    assert grid.cells[temp, 0].isEnabled()
    for col in (1, 2):
        assert not grid.cells[temp, col].isEnabled()
        assert "both runs" in grid.cells[temp, col].toolTip()
    del w.solution.layer_solutions[0].temperature_rises
    w._render()
    assert not _board_menu(w).cells[temp, 0].isEnabled()
    w._select_scenario(None)
    w._canvas.mode_menu()
    assert [a.text() for a in w._canvas.mode.menu().actions()] == [
        w.mode_combo.itemText(i) for i in range(w.mode_combo.count())]


def test_board_menu_keyboard_navigation_and_dismissal(window):
    from PySide6.QtCore import QPoint, Qt
    from PySide6.QtTest import QTest

    w = window
    _solved(w)
    w.mode_combo.setCurrentText("Current Density")
    menu = w._canvas.mode.menu()
    menu.popup(QPoint(20, 20))
    grid = menu.actions()[0].defaultWidget()
    row = w.mode_combo.currentIndex()
    QTest.keyClick(menu, Qt.Key_Right)
    assert grid.cells[row, 1].hasFocus()
    QTest.keyClick(grid.cells[row, 1], Qt.Key_Return)
    assert not menu.isVisible() and w._whatif_view == "swipe"
    menu.popup(QPoint(20, 20))
    QTest.keyClick(menu, Qt.Key_Escape)
    assert not menu.isVisible() and w._whatif_view == "swipe"


def test_swipe_remeshed_and_change_views(window):
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest

    w = window
    original = w.solution
    s = _solved(w)
    assert w._whatif_view == "whatif" and w._whatif_base_pair()[0] is original
    w.tabs.setCurrentIndex(w._scenarios_tab_index)
    assert w._scenario_overview.currentRow() == 1
    assert w._scenario_compare.isEnabled()
    w._scenario_compare.click()
    assert w.tabs.currentIndex() == w._heatmap_tab_index
    assert w._whatif_view == "swipe"
    assert w._gl_viewer._swipe_runs == 1
    assert w._gl_viewer._mesh_ranges == ([0, 6], [6, 12])
    assert w._gl_viewer._n_vertices == 9
    assert not w._swipe.isHidden()
    assert w._scenario_mesh._probe_at_point(25., 20.)[0] == pytest.approx(.9)
    assert w._probe_at_point(25., 20.)[0] == pytest.approx(.95)
    assert w._vmin == pytest.approx(.8)
    assert w._vmax == pytest.approx(1.)
    QTest.keyClick(w._swipe, Qt.Key_Right, Qt.ShiftModifier)
    assert w._gl_viewer._swipe_fraction == .6
    QTest.keyClick(w._swipe, Qt.Key_Home)
    assert w._gl_viewer._swipe_fraction == 0
    QTest.keyClick(w._swipe, Qt.Key_End)
    assert w._gl_viewer._swipe_fraction == 1
    _board_menu(w).cells[w.mode_combo.currentIndex(), 2].click()
    assert w._whatif_view == "diff" and w._swipe.isHidden()
    assert w._gl_viewer._swipe_runs is None
    assert w._probe_at_point(25., 20.)[0] == pytest.approx(.05)
    assert w._whatif_selected() is s
    w._canvas.select(w.mode_combo.findText("Voltage"))
    assert w._whatif_view == "whatif"
    assert w._probe_at_point(25., 20.)[0] == pytest.approx(.95)
    w._show_scenario_board("swipe")
    w.view_3d_box.setChecked(True)
    assert w._whatif_view == "whatif" and w._swipe.isHidden()
    assert w._gl_viewer._swipe_runs is None
    w._select_scenario(None)
    assert w.solution is original


def test_two_scenarios_overview_and_edit_invalidation(window):
    w = window
    s = _solved(w)
    def sample(sol, meta):
        value = sol.layer_solutions[0].potentials[0][1]
        return [{"net": "VCC", "designator": "U1", "pad": "1", "role": "SINK",
                 "terminal": "P", "voltage": value, "drop": value - 1, "margin": value - .85}]

    w._whatif_node_rows_for = sample
    w._whatif_rows_cache = {}
    w.tabs.setCurrentIndex(w._scenarios_tab_index)
    w._scenario_node.setCurrentIndex(1)
    table = w._scenario_overview
    assert table.item(0, 2).text() == "-200"
    assert table.item(1, 2).text() == "-100"
    assert table.item(1, 3).text() == "+100"
    w._show_scenario_board("swipe")
    w.tabs.setCurrentIndex(w._properties_tab_index)
    w._scenario_form._edits["temperature_c"].setText("82")
    assert w._whatif_view == "base" and w._whatif_selected() is s
    assert s.status == W.STATUS_NOT_RUN and w._whatif_loaded is None
    assert w._swipe.isHidden()
    assert not w._has_solve_results()


def test_scenario_fingerprint_before_first_save_and_legacy_reopen(window):
    from fypa.project_file import ProjectFile

    w = window
    w._project = None
    current = w._whatif_compute_base_fp()
    legacy = w._whatif_compute_base_fp(legacy_default=True)
    assert legacy and current and legacy != current

    project = ProjectFile()
    project.what_ifs = [
        W.WhatIfScenario(name, status=W.STATUS_OK, base_fingerprint=fp).to_dict()
        for name, fp in [("Earlier FYPA", legacy), ("This version", current)]]
    w._project = project
    w._whatif_after_base_solve(project=project)
    assert w._whatif_base_fp == current
    assert all(not s.is_stale(w._whatif_base_fp) for s in w._whatifs)

    project.auto_series_max_ohm = .5
    w._whatif_after_base_solve(project=project)
    assert all(s.is_stale(w._whatif_base_fp) for s in w._whatifs)


def test_previous_result_requires_explicit_selection_and_warns(window):
    w = window
    s = _solved(w)
    w._select_scenario(None)
    s.base_fingerprint = "a different board"
    w.tabs.setCurrentIndex(w._scenarios_tab_index)
    w._select_scenario(s.id)
    assert not w._has_solve_results() and not w._scenario_compare.isEnabled()
    assert w._scenario_overview.item(1, 6).text() == "Out of date"
    assert w._scenario_show.text() == "Show previous run"
    w._scenario_show.click()
    assert w._whatif_view == "whatif"
    assert "Out of date" in w._whatif_view_chip.open_button.text()
    w._show_scenario_board("swipe")
    assert w._whatif_view == "swipe" and "Out of date" in w._whatif_banner.text()
    w._select_scenario(None)
    w._whatif_loaded = None
    w.tabs.setCurrentIndex(w._scenarios_tab_index)
    w._select_scenario(s.id)
    assert w._scenario_status(s) == "Missing result"
    assert not w._scenario_show.isEnabled()
    assert not w._scenario_change.isEnabled()


def test_form_keeps_precision_and_rejects_invalid_save(window, tmp_path, monkeypatch):
    from PySide6.QtWidgets import QMessageBox

    w = window
    s = W.WhatIfScenario("Layers", settings_overrides={"temperature_c": 57.123456789},
                         stackup_thickness_mm={1: .034823456789}, layer_resistivity={1: 1.72222229},
                         status=W.STATUS_OK, base_fingerprint=w._whatif_base_fp)
    w._whatifs.append(s)
    w._select_scenario(s.id)
    w._scenario_form.notes_edit.setPlainText("Retain full precision")
    assert s.status == W.STATUS_OK
    assert s.settings_overrides["temperature_c"] == 57.123456789
    assert s.stackup_thickness_mm[1] == .034823456789
    assert s.layer_resistivity[1] == 1.72222229
    w._scenario_form._thk_edits[1].setText("0")
    messages = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *args: messages.append(args[-1]))
    target = tmp_path / "invalid.fypa"
    assert not w._save_project(target)
    assert messages and not target.exists()
    assert w.tabs.currentIndex() == w._properties_tab_index
    w._scenario_form._thk_edits[1].setText("60")
    assert not w._scenario_form._error.text()
    monkeypatch.setattr(QMessageBox, "question", lambda *_: QMessageBox.Yes)
    w._scenario_reset.click()
    assert not s.has_changes()
    assert s.notes == "Retain full precision" and s.status == W.STATUS_NOT_RUN


def test_swipe_clipping_uses_framebuffer_pixels_and_only_new_vias(window, monkeypatch):
    from fypa.gl_mesh_viewer import GL
    from fypa.whatif_vias import AddedVia

    w = window
    s = _solved(w)
    s.added_vias = [AddedVia(10., 10., "VCC", 1, 32, .6, .3)]
    w._whatif_open["board"] = True
    w._show_scenario_board("swipe")
    g = w._gl_viewer
    groups = w._whatif_punch_marker_groups()
    assert len(groups) == 3
    g.set_markers(groups)
    assert not g._markers and g._swipe_markers == groups
    calls = []
    monkeypatch.setattr(GL, "glGetIntegerv", lambda _: (2, 5, 1700, 912))
    monkeypatch.setattr(GL, "glEnable", lambda *_: None)
    monkeypatch.setattr(GL, "glDisable", lambda _: calls.append("off"))
    monkeypatch.setattr(GL, "glScissor", lambda *args: calls.append(args))
    g.set_swipe_position(.3)
    g._swipe_passes(3, 7, lambda a, b: calls.append((a, b)))
    assert calls == [(2, 5, 510, 912), (0, 3), (512, 5, 1190, 912), (3, 7), "off"]
    w._show_scenario_board("whatif")
    g.set_markers(groups)
    assert not g._swipe_markers and g._markers == groups


def test_swipe_readouts_compare_only_the_same_copper():
    from fypa.viewer.scenario_mesh import swipe_readout

    left = (1., {"physical": "Top", "net": "VCC"})
    assert "Δ -0.1 V" in swipe_readout(left, (.9, left[1]), "V")
    for different in ({"physical": "Bottom", "net": "VCC"}, {"physical": "Top", "net": "GND"}):
        assert "Δ —" in swipe_readout(left, (.9, different), "V")
    assert "Scenario —" in swipe_readout(left, None, "V")


def test_theme_rebuild_keeps_active_comparison_and_base_inputs(window):
    from PySide6.QtCore import QCoreApplication, QEvent

    w = window
    s = _solved(w)
    w.metadata["stackup"][0].update(copper_thickness_mm=.07, extracted_copper_thickness_mm=.035)
    s.stackup_thickness_mm = {1: .07}
    w._show_scenario_board("swipe")
    w.tabs.setCurrentIndex(w._scenarios_tab_index)
    w._refresh_inline_theme()
    QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
    assert w._whatif_view == "swipe" and w._whatif_selected() is s
    assert w._scenario_overview.currentRow() == 1
    assert w._scenario_detail_layout.indexOf(w._scenario_tables) >= 0
    assert not w.tabs.widget(w._sources_sinks_tab_index).isEnabled()
    assert w._scenario_form._thk_edits[1].text() == "70"
    assert w._stackup_thickness_solved_mm[1] == .035
    w._select_scenario(None)
    assert w.tabs.widget(w._sources_sinks_tab_index).isEnabled()
    assert not w._project_stackup_overrides_for_save()


def test_report_includes_current_scenarios_only_when_requested(window, tmp_path, monkeypatch):
    import json
    from fypa import report
    from fypa.viewer import report_export

    w = window
    original = w.solution
    s = _solved(w)
    s.summary = {"worst_drop_v": -.1, "worst_margin_v": .05, "copper_loss_w": .2}
    w._whatifs.append(W.WhatIfScenario("Pending <trial>"))
    w._whatif_rows_cache = {}
    w._whatif_node_rows_for = lambda *_: [{"drop": -.2, "role": "SINK", "terminal": "P"}]
    dlg = report_export.ReportDialog(w, report.ReportSettings(), "html", True, False)
    assert dlg.scenarios_check.isEnabled() and not dlg.scenarios_check.isChecked()
    dlg.scenarios_check.setChecked(True)
    dlg._on_accept()
    settings = report.ReportSettings.from_dict(dlg.result_settings.to_dict())
    assert settings.include_scenarios

    def build(solution, metadata, settings, **kw):
        assert solution is original
        return report.Report("Test", "", "", "", "", settings, [], [])

    monkeypatch.setattr(report, "build_report", build)
    monkeypatch.setattr(report_export, "_run_background_load",
                        lambda parent, work, ok, fail, **kw: ok(work()))
    for fmt in ("html", "pdf"):
        w._write_report(tmp_path / f"report.{fmt}", fmt, settings, None, "", True, False)
    html = (tmp_path / "report.html").read_text(encoding="utf-8")
    assert 'id="scenarios"' in html and "Copper &amp; vias" in html
    assert "Pending &lt;trial&gt;" in html and "+100 mV" in html
    data = json.loads((tmp_path / "report.json").read_text(encoding="utf-8"))
    assert data["scenarios"][1]["delta_drop_v"] == pytest.approx(.1)
    assert data["scenarios"][2]["status"] == "Not run"
    assert data["scenarios"][2]["worst_drop_v"] is None
    assert (tmp_path / "report.pdf").read_bytes().startswith(b"%PDF")
    settings.include_scenarios = False
    w._write_report(tmp_path / "base.html", "html", settings, None, "", False, False)
    assert 'id="scenarios"' not in (tmp_path / "base.html").read_text(encoding="utf-8")


def test_unreadable_scenario_result_cannot_masquerade_as_solved(window, tmp_path):
    w = window
    corrupt = tmp_path / "broken.pkl"
    corrupt.write_bytes(b"")
    s = W.WhatIfScenario("Incomplete", status=W.STATUS_OK, result_pickle=str(corrupt),
                         base_fingerprint=w._whatif_base_fp)
    w._whatifs.append(s)
    w.tabs.setCurrentIndex(w._scenarios_tab_index)
    w._select_scenario(s.id)
    assert w._scenario_status(s) == "Missing result"
    assert not w._scenario_show.isEnabled() and not w._scenario_compare.isEnabled()
    assert not w._has_solve_results()
    assert w._scenario_report_rows()[1]["worst_drop_v"] is None


def test_temperature_and_missing_reference_field(window):
    w = window
    _solved(w)
    w.solution.solver_info["thermal_ambient_c"] = 47.
    w.mode_combo.setCurrentText("Temperature")
    w._show_scenario_board("swipe")
    assert w._scenario_mesh._probe_at_point(25., 20.)[0] == pytest.approx(25.)
    assert w._probe_at_point(25., 20.)[0] == pytest.approx(50.)
    w._show_scenario_board("diff")
    assert w._probe_at_point(25., 20.)[0] == pytest.approx(25.)
    w._scenario_mesh._layer_probes.clear()
    assert not w._scenario_mesh.difference(w, np.array([]))
