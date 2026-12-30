"""Port editing, AC readouts and export choices on the viewer's synthetic board."""
from __future__ import annotations

import json

import numpy as np
import pytest

from tests import test_acpdn_viewer as acviewer

qapp = acviewer.qapp
viewer = acviewer.viewer


def _ports(viewer):
    viewer.imp_views.setCurrentWidget(viewer.imp_ports)
    return viewer.imp_ports


def test_probe_dialog_applies_package_and_measurement_to_lumped_solve(viewer, monkeypatch):
    from fypa.acpdn.setup import AcSetup
    from fypa.viewer.tabs.impedance_dialogs import _TargetDialog

    viewer.imp_probe_list.setCurrentRow(1)
    before = viewer._imp_lumped.transfer.copy()

    def edit(dialog):
        assert dialog.plane.currentData() == "die"
        dialog.plane.setCurrentIndex(dialog.plane.findData("pad"))
        dialog.pkg_r.setText("8.5")
        dialog.pkg_l.setText("0.42")
        dialog.pkg_c.setText("120")
        dialog._accept()
        return dialog.result()

    monkeypatch.setattr(_TargetDialog, "exec", edit)
    viewer._on_imp_probe_target()
    rail = AcSetup.from_dict(viewer._project.ac_setup).rail("+3V3")
    p = rail.probes[1]
    assert p.reference_plane == "pad"
    assert p.package_r_ohm == pytest.approx(8.5e-3)
    assert p.package_l_h == pytest.approx(0.42e-9)
    assert p.package_c_f == pytest.approx(120e-9)
    assert viewer._imp_selected_probe().id == p.id
    assert "pad" in viewer.imp_probe_list.currentItem().text()
    assert "U9" in viewer.imp_summary_label.text()
    assert not np.allclose(before[:, 0, 0], viewer._imp_lumped.transfer[:, 0, 0])
    assert "via" in _ports(viewer).note.text()


def test_invalid_probe_edit_preserves_package(viewer, monkeypatch):
    from fypa.viewer.tabs.impedance_dialogs import QMessageBox, _TargetDialog

    p = viewer._imp_selected_probe()
    before = p.to_dict()
    warnings = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *args: warnings.append(args[-1]))
    dialog = _TargetDialog(viewer, p)
    dialog.pkg_r.setText("-1")
    dialog.pkg_l.setText("0.1")
    dialog.plane.setCurrentIndex(dialog.plane.findData("plane"))
    dialog._accept()
    assert warnings and not dialog.result()
    assert before == p.to_dict()


def test_matrix_cell_selects_arbitrary_transfer_and_overlay(viewer):
    from fypa.acpdn.setup import Probe

    rail = viewer._imp_rail_ac("+3V3")
    rail.probes.append(Probe(name="U33", package_r_ohm=0.016, package_c_f=1e-8))
    viewer._refresh_imp_probes("+3V3")
    res = viewer._imp_active_result()
    ports = _ports(viewer)
    assert ports.model.rowCount() == ports.model.columnCount() == 3
    ports.table.setCurrentIndex(ports.model.index(1, 2))
    assert ports.pair(res) == (2, 1)
    np.testing.assert_allclose(ports._lines[0].get_ydata(), abs(res.transfer[:, 1, 2]) * 1e3)
    ports.freq.setText(str(res.freqs_hz[12] / 1e6))
    ports.freq.editingFinished.emit()
    assert ports.slider.value() == 12
    np.testing.assert_allclose(ports.model.values, res.transfer[12] * 1e3)
    ports.slider.setValue(14)
    np.testing.assert_allclose(ports.model.values, res.transfer[14] * 1e3)
    viewer.imp_transfer_check.setChecked(True)
    viewer.imp_views.setCurrentIndex(0)
    trace = next(line for line in viewer._imp_axes.lines if "Z[2, 3]" in line.get_label())
    np.testing.assert_allclose(trace.get_ydata(), abs(res.transfer[:, 1, 2]))


def test_compare_points_and_bank_currents_use_selected_excitation(viewer, tmp_path, monkeypatch):
    from fypa.acpdn import exports
    from fypa.viewer.tabs.impedance_views import QFileDialog

    probe = viewer._imp_rail_ac("+3V3").probes[1]
    probe.package_r_ohm = 0.015
    probe.package_l_h = 0.32e-9
    probe.package_c_f = 25e-9
    res = acviewer._run(viewer, "quasi")
    ports = _ports(viewer)
    ports.drive.setCurrentIndex(1)
    ports.mode.setCurrentIndex(ports.mode.findData("compare"))
    assert len(ports._lines) == 3
    for line, location in zip(ports._lines, ("plane", "pad", "die")):
        z = res.matrix(reference_plane=location)
        np.testing.assert_allclose(line.get_ydata(), abs(z[:, 1, 1]) * 1e3)
    ports.mode.setCurrentIndex(ports.mode.findData("banks"))
    currents = res.bank_currents(excite=1)
    assert ports.model.unit == "A" and ports.model.rows == list(currents)
    ports.slider.setValue(9)
    np.testing.assert_allclose(ports.model.values[:, 0], [v[9] for v in currents.values()])
    ports.table.setCurrentIndex(ports.model.index(1, 0))
    assert ports._lines[1].get_alpha() > ports._lines[0].get_alpha()
    path = tmp_path / "banks.csv"
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *args: (str(path), ""))
    viewer._imp_export("banks")
    assert path.read_text(encoding="utf-8") == exports.bank_currents_csv(res, excite=1)


def test_probe_toggle_invalidates_distributed_results_and_keeps_selection(viewer, monkeypatch):
    from PySide6.QtCore import Qt

    acviewer._run(viewer, "quasi")
    ports = _ports(viewer)
    ports.drive.setCurrentIndex(1)
    selected = ports.drive.currentData()
    runs = []
    monkeypatch.setattr(viewer, "_on_imp_run", lambda: runs.append(True))
    viewer.imp_probe_list.item(0).setCheckState(Qt.Unchecked)
    assert runs == [True] and viewer._imp_active_result() is None
    assert not ports.isEnabled() and ports.model.rowCount() == 0
    result = acviewer._run(viewer, "quasi")
    assert ports.model.rowCount() == 1
    assert ports.drive.currentData() == selected == result.curves[0].probe.id


def test_export_menu_binds_each_reference_and_board_choice(viewer, monkeypatch):
    from fypa.viewer.tabs import impedance_views

    choices = []

    class SimulateMenu(impedance_views.QMenu):
        def addMenu(self, *args):
            self.submenu = super().addMenu(*args)
            return self.submenu

        def exec(self, *_args):
            for action in self.submenu.actions():
                if not action.isSeparator():
                    action.trigger()

    monkeypatch.setattr(impedance_views, "QMenu", SimulateMenu)
    monkeypatch.setattr(viewer, "_imp_export",
                        lambda what, **kw: choices.append((what, kw["reference_plane"],
                                                           kw["board_only"])))
    viewer._on_imp_export_menu()
    assert choices == [("touchstone", ref, board_only)
                       for board_only, refs in [(False, ("selected", "plane", "pad", "die")),
                                                (True, ("plane", "pad"))] for ref in refs]


def test_board_only_export_and_error_handling(viewer, tmp_path, monkeypatch):
    from fypa.acpdn import exports
    from fypa.viewer.tabs.impedance_views import QFileDialog, QMessageBox

    viewer._imp_rail_ac("+3V3").probes[0].package_r_ohm = 0.05
    res = acviewer._run(viewer, "quasi")
    path = tmp_path / "board.s2p"
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *args: (str(path), ""))
    viewer._imp_export("touchstone", reference_plane="pad", board_only=True)
    info = json.loads(exports.ports_json_path(path).read_text(encoding="utf-8"))
    assert info["model"] == "board_only"
    assert info["ports"][0]["package_r_ohm"] == 0
    text, _ = exports.touchstone_z(res, reference_plane="pad", board_only=True)
    assert path.read_text(encoding="utf-8") == text
    warnings = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *a: warnings.append(a[-1]))
    res.board_z[:] = np.inf
    path = tmp_path / "open.s2p"
    viewer._imp_export("touchstone", reference_plane="plane", board_only=True)
    assert not path.exists() and "return path" in warnings[0]
