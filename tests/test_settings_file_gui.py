"""Import Settings in a window: the preview lists only what differs, an
unticked row is kept, and the Settings tab shows the imported values at once.

Runs on the launcher window (offscreen; it has the real Settings tab and File
menu but no board). Preferences live in conftest's per-test INI store.
"""
from __future__ import annotations

import json

import pytest

pytest.importorskip("PySide6")


@pytest.fixture(scope="module")
def qapp():
    import os
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication
    yield QApplication.instance() or QApplication([])


@pytest.fixture
def launcher(qapp, monkeypatch):
    from fypa.viewer import prefs, settings_tab
    # The performance re-apply writes os.environ and pdnsolver's globals,
    # which outlive the test: count it instead.
    calls: list[int] = []
    monkeypatch.setattr(prefs, "_apply_performance_prefs", lambda: calls.append(1))
    monkeypatch.setattr(settings_tab, "_apply_performance_prefs", lambda: calls.append(1))
    from fypa.viewer.launcher import LauncherWindow
    w = LauncherWindow()
    w.perf_calls = calls
    yield w
    w.close()
    w.deleteLater()
    qapp.processEvents()


def test_settings_tab_and_file_menu_offer_export_and_import(launcher):
    from PySide6.QtGui import QAction
    from fypa.viewer.page_list import PagedTab
    pages = launcher.findChild(PagedTab)
    assert "share" in pages.page_keys()
    pages.show_page("share")
    assert pages.pages.currentItem().text() == "Share settings"
    texts = [a.text().replace("&", "") for a in launcher.findChildren(QAction)]
    assert "Export Settings…" in texts and "Import Settings…" in texts


def test_settings_pages_supply_the_only_outer_margin(launcher):
    pages = launcher._settings_pages
    assert pages.parentWidget().layout().contentsMargins().isNull()
    assert pages.pages.width() == 220
    status = launcher._prefs_status_label
    assert status.isHidden()
    status.setText("Settings saved")
    assert not status.isHidden()
    status.clear()
    assert status.isHidden()


def test_import_settings_preview_and_live_apply(launcher, tmp_path):
    from PySide6.QtCore import Qt

    from fypa.viewer import prefs
    from fypa.viewer import settings_file as sf
    from fypa.viewer.product_mode import stored_mode
    from fypa.viewer.settings_file_dialog import ImportSettingsDialog
    w = launcher
    before_popup = prefs.load_show_issues_popup()
    before_on_top = prefs.load_markers_always_on_top()
    before_gain = prefs.load_adaptive_regulator_gain()
    other_mode = "dc" if stored_mode() == "ac" else "ac"
    f = sf.export_settings(tmp_path / "team")
    assert f.suffix == ".json"
    doc = json.loads(f.read_text(encoding="utf-8"))
    s = doc["settings"]
    s["view"]["markers_always_on_top"] = not before_on_top
    s["notices"]["issues_popup"] = not before_popup
    s["capacitors"]["part_number_keys"] = ["MPN", "Part Name"]
    s["performance"]["fuse_backend"] = "shapely"
    s["solve"]["adaptive_regulator_gain"] = not before_gain
    s["appearance"]["product_mode"] = other_mode
    f.write_text(json.dumps(doc), encoding="utf-8")

    dlg = ImportSettingsDialog(sf.read_settings_file(f), w)
    assert dlg.table.rowCount() == 6
    names = [dlg.table.item(r, dlg.C_NAME).text() for r in range(6)]
    keep = names.index("Notices: pop-up for a design's errors and warnings")
    dlg.table.item(keep, dlg.C_TICK).setCheckState(Qt.Unchecked)
    assert len(dlg.chosen()) == 5
    ok = dlg.buttons.button(dlg.buttons.StandardButton.Ok)
    assert ok.text() == "Import 5 Setting(s)"
    dlg.deleteLater()

    done = sf.apply_changes(dlg.chosen())
    assert len(done) == 5
    w._after_settings_import(done)
    assert w._settings_markers_on_top_check.isChecked() is (not before_on_top)
    assert prefs.load_show_issues_popup() is before_popup             # unticked: kept
    assert w._settings_issues_popup_check.isChecked() is before_popup
    assert w._settings_pn_keys_editor.items() == ["MPN", "Part Name"]
    assert w._settings_fuse_combo.currentData() == "shapely"
    assert w.perf_calls                                                # the solver is told
    assert stored_mode() == other_mode
    # Said on the Settings tab, with what waits for the next solve.
    status = w._prefs_status_label.text()
    assert "Imported 5 setting(s)." in status
    assert "From the next solve: " in status and "adaptive SMPS gain" in status
    assert w.tabs.tabText(w.tabs.currentIndex()) == "Settings"
    # Only the unticked one still differs from the file.
    assert [c.setting.path for c in sf.read_settings_file(f).differing] == [
        "notices.issues_popup"]


class _FakeGL:
    def __init__(self):
        self.on_top, self.origin = True, False

    def markers_always_on_top(self) -> bool:
        return self.on_top

    def set_markers_always_on_top(self, on: bool) -> None:
        self.on_top = bool(on)

    def show_board_origin(self) -> bool:
        return self.origin

    def set_show_board_origin(self, on: bool) -> None:
        self.origin = bool(on)


def test_viewer_follows_imported_view_options_and_mode(qapp):
    """The viewer's own controls (View menu, relief axis box, mode chip)
    follow an import - on a stub viewer, as ``PdnViewer.__init__`` would
    open a whole board."""
    from PySide6.QtWidgets import QCheckBox, QComboBox, QMainWindow

    import fypa.altium_viewer as V
    from fypa.viewer import prefs
    from fypa.viewer.product_mode import store_mode
    v = V.PdnViewer.__new__(V.PdnViewer)
    QMainWindow.__init__(v)
    for name in ("view_3d_box", "heatmap_vias_box", "colour_stubs_box",
                 "show_mesh_box", "relief_axis_box"):
        setattr(v, name, QCheckBox())
    v.relief_combo = QComboBox()
    v.relief_combo.addItems(["off", "per layer", "ignoring layers"])
    v._gl_viewer = _FakeGL()
    v._product_mode_value = "ac"
    V.PdnViewer._build_view_menu(v)
    V.PdnViewer._build_product_mode_chip(v)
    try:
        prefs.save_show_board_origin(True)
        prefs.save_markers_always_on_top(False)
        prefs.save_show_relief_axis(True)
        store_mode("dc")
        assert v.apply_saved_prefs() is False                    # theme unchanged
        assert v._gl_viewer.origin is True and v._gl_viewer.on_top is False
        assert v._act_board_origin.text() == "Board origin (0, 0) [shown]"
        assert v.relief_axis_box.isChecked()
        assert v._product_mode() == "dc"
        assert v._product_mode_actions["dc"].isChecked()
    finally:
        v.close()
        v.deleteLater()
        qapp.processEvents()

def test_colour_scheme_is_independent_and_shareable(launcher, qapp, tmp_path):
    from fypa.viewer import prefs, settings_file, theme
    old_mode = theme.current_theme_mode()
    old_scheme = theme.current_colour_scheme()
    try:
        launcher._scheme_combo.setCurrentIndex(launcher._scheme_combo.findData("blue"))
        qapp.processEvents()
        assert theme.current_colour_scheme() == "blue"
        assert theme.current_theme_mode() == old_mode
        appearance = launcher._appearance_choices
        appearance["finish"].setCurrentIndex(appearance["finish"].findData("hasl"))
        path = settings_file.export_settings(tmp_path / "appearance")
        saved = json.loads(path.read_text(encoding="utf-8"))["settings"]["appearance"]
        assert saved["colour_scheme"] == "blue" and saved["finish"] == "hasl"
        launcher._scheme_combo.setCurrentIndex(launcher._scheme_combo.findData("original"))
        qapp.processEvents()
        prefs.save_view_option("finish", "enig")
        changes = settings_file.read_settings_file(path).differing
        launcher._after_settings_import(settings_file.apply_changes(changes))
        qapp.processEvents()
        assert theme.current_colour_scheme() == "blue"
        assert launcher._appearance_choices["finish"].currentData() == "hasl"
    finally:
        prefs.save_colour_scheme(old_scheme)
        theme.apply_app_theme(qapp, old_mode)
