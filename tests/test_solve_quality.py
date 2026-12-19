"""A quality preset must affect the mesh, cache key and every report."""
import json
from dataclasses import replace
from pathlib import Path

import pytest
from shapely.geometry import box

from fypa import cli
from fypa.altium.loader import ADAPTIVE_MESH_MIN_SAVING, SolveSettings, load_project
from fypa.report import ReportSettings, build_report, report_to_json
from fypa.report.html import render_html
from pdnsolver.mesh import Mesher


def test_standard_keeps_manual_settings_and_presets_leave_them_intact():
    assert SolveSettings().mesher_config() == Mesher.Config()
    original = SolveSettings(mesh_min_angle_deg=22, mesh_max_size_mm=0.45, adaptive_mesh=True)
    accurate = replace(original, quality="accurate")
    draft = replace(original, quality="draft")
    # Adaptive meshing grades only the pours worth it (see
    # tests/test_variable_density_selection.py).
    assert original.mesher_config() == Mesher.Config(
        minimum_angle=22, maximum_size=0.45, variable_size_maximum_factor=3,
        variable_density_min_saving=ADAPTIVE_MESH_MIN_SAVING)
    assert accurate.mesher_config() == Mesher.Config(maximum_size=0.3)
    assert not draft.mesher_config().is_variable_density
    assert draft.mesher_config().polygon_size(box(0, 0, 100, 100)) == 1.2
    assert draft.mesher_config().polygon_size(box(0, 0, 10, 10)) == 0.6
    trace = box(0, 0, 10, 0.5)
    assert draft.mesher_config().polygon_size(trace) == Mesher.polygon_adaptive_max_size(
        trace, 0.6, 3)
    assert replace(draft, quality="standard") == original
    assert cli._settings_fingerprint(original) != cli._settings_fingerprint(draft)
    assert cli._settings_fingerprint(draft) != cli._settings_fingerprint(accurate)
    with pytest.raises(ValueError, match="quality"):
        SolveSettings(quality="unrecognised").mesher_config()


def test_legacy_solution_keeps_manual_mesh():
    settings = SolveSettings.from_metadata({"mesher_config": {
        "minimum_angle_deg": 19, "maximum_size_mm": 0.4, "adaptive_mesh": True}})
    assert settings.quality == "standard"
    assert settings.mesher_config() == Mesher.Config(
        minimum_angle=19, maximum_size=0.4, variable_size_maximum_factor=3,
        variable_density_min_saving=ADAPTIVE_MESH_MIN_SAVING)


def test_cli_quality_options(capsys):
    parser = cli._build_parser()
    assert parser.parse_args(["gui", "test.PrjPcb"]).quality is None
    assert parser.parse_args(["gui", "test.PrjPcb", "--quality", "Accurate"]).quality == "accurate"
    assert parser.parse_args(["solve", "test.PrjPcb", "out.pkl"]).quality == "standard"
    with pytest.raises(SystemExit) as exc:
        cli.main(["solve", "test.PrjPcb", "out.pkl", "--quality", "draft",
                  "--mesh-size", "0.8"])
    assert exc.value.code == 2
    assert "--quality standard" in capsys.readouterr().err


@pytest.mark.parametrize(("quality", "maximum"), [
    ("standard", 0.6), ("accurate", 0.3), ("draft", 1.2),
])
def test_cli_to_report_round_trip(quality, maximum, capsys):
    board = Path("ExampleDesigns/KiCad_Sandbox/KiCad_Sandbox.kicad_pcb")
    args = cli._build_parser().parse_args(["solve", str(board), "x.pkl", "--quality", quality])
    solution, metadata = cli._solve_loaded(load_project(board), args)
    assert solution.sensitivity
    assert metadata["mesher_config"]["quality"] == quality
    assert metadata["mesher_config"]["maximum_size_mm"] == maximum
    settings = SolveSettings.from_metadata(metadata)
    assert settings.quality == quality
    assert settings.mesh_max_size_mm == 0.6
    assert settings.mesher_config().maximum_size == maximum
    report = build_report(
        solution, metadata, ReportSettings(include_appendix=False),
        decoupling_note="", render_figures=False, topology=False)
    data = json.loads(report_to_json(report))
    assert data["solve_quality"] == quality
    assert "peak current density" in data["quality_note"].lower()
    html = render_html(report)
    assert "Solve quality" in html and quality.title() in html
    if quality == "draft":
        assert "Approximate" in capsys.readouterr().err
        assert "indicative only" in html
        assert metadata["mesher_config"]["width_refinement_factor"] == 3.0
        assert metadata["mesher_config"]["small_polygon_maximum_size_mm"] == 0.6


def test_gui_solve_cache_reads_use_the_requested_quality(tmp_path, monkeypatch):
    pytest.importorskip("PySide6")
    from fypa.viewer.solve_worker import _try_solve_cache

    monkeypatch.setattr(cli, "_CACHE_DIR", tmp_path)
    project = Path("ExampleDesigns/Sandbox/Sandbox.PrjPcb").resolve()
    pcb = project.with_suffix(".PcbDoc")
    settings = SolveSettings(quality="draft")
    board = Path("ExampleDesigns/KiCad_Sandbox/KiCad_Sandbox.kicad_pcb")
    args = cli._build_parser().parse_args(["solve", str(board), "x.pkl", "--quality", "draft"])
    solution, metadata = cli._solve_loaded(load_project(board), args)
    fp = cli._project_fingerprint(project, pcb, settings=settings)
    assert cli._save_cached_solution(project, fp, solution, metadata, pcb)
    assert _try_solve_cache(project, pcb, settings=SolveSettings()) is None
    assert _try_solve_cache(project, pcb, settings=SolveSettings(quality="accurate")) is None
    hit = _try_solve_cache(project, pcb, settings=settings)
    assert hit is not None and hit[1]["mesher_config"]["quality"] == "draft"


def test_launcher_and_viewer_quality_controls(monkeypatch):
    pytest.importorskip("PySide6")
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    monkeypatch.setenv("FYPA_COPPER_BACKGROUND", "0")
    from PySide6.QtCore import QCoreApplication, QEvent
    from PySide6.QtWidgets import QApplication
    from fypa.viewer import project_open
    from fypa.viewer.launcher import LauncherWindow
    from fypa.viewer.window import PdnViewer

    from fypa.viewer import prefs

    app = QApplication.instance() or QApplication([])
    launcher = LauncherWindow()
    try:
        # Settings > Solver > Defaults for new designs, first in the launcher.
        assert launcher._settings_pages.page_keys()[0] == "solver"
        assert not hasattr(launcher, "_solve_quality_combo")
        combo = launcher._default_quality_combo
        assert combo.currentData() == "standard"
        combo.setCurrentIndex(combo.findData("draft"))
        assert prefs.load_default_solve_quality() == "draft"
        assert launcher._solve_settings.quality == "draft"
        assert launcher._gerber_initial_settings({}).quality == "draft"
        assert "indicative only" in launcher._default_quality_note.text()
        launcher._settings_default_electrothermal_check.setChecked(True)
        assert prefs.load_default_electrothermal()
        assert launcher._solve_settings.electrothermal
        assert launcher._gerber_initial_settings({}).electrothermal
        launcher._settings_default_electrothermal_check.setChecked(False)
    finally:
        launcher.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)

    board = Path("ExampleDesigns/KiCad_Sandbox/KiCad_Sandbox.kicad_pcb")
    args = cli._build_parser().parse_args(["solve", str(board), "x.pkl", "--quality", "draft"])
    solution, metadata = cli._solve_loaded(load_project(board), args)
    viewer = PdnViewer(solution, metadata=metadata)
    try:
        assert "Draft - approximate" in viewer.windowTitle()
        combo = viewer._solve_quality_combo
        viewer._show_solve_quality()
        assert viewer.tabs.currentIndex() == viewer._properties_tab_index
        size = viewer.settings_edit_mesh_max_size_mm
        assert combo.currentData() == "draft" and not size.isEnabled()
        combo.setCurrentIndex(combo.findData("standard"))
        assert size.isEnabled() and viewer._settings_dirty
        size.setText("0.47")
        combo.setCurrentIndex(combo.findData("accurate"))
        requested = viewer._gather_settings_from_form()[0]
        assert requested.quality == "accurate"
        assert requested.mesher_config().maximum_size == 0.3
        assert requested.mesh_max_size_mm == 0.47
        # A new board starts from the Settings > Solver default, not from the
        # design on screen.
        assert viewer._gerber_initial_settings({}).quality == "draft"
        assert viewer._default_quality_combo.currentData() == "draft"
        assert not viewer._settings_adaptive_check.isEnabled()
        # Properties: Board holds what the board is, Analysis how it's solved.
        from PySide6.QtWidgets import QGroupBox

        def group_of(widget):
            parent = widget.parentWidget()
            while parent is not None and not isinstance(parent, QGroupBox):
                parent = parent.parentWidget()
            return parent.title() if parent is not None else None

        assert group_of(viewer.settings_edit_temperature_c) == "Thermal"
        assert group_of(viewer.settings_edit_heat_transfer_w_per_m2k) == "Thermal"
        assert group_of(viewer.settings_edit_plating_thickness_mm) == "Copper and via plating"
        assert group_of(viewer._settings_electrothermal_check) == "Electro-thermal"
        assert group_of(viewer.settings_edit_coupling_resistance_ohm) == "Model"
        assert group_of(viewer._adaptive_gain_check) == "Model"
        cap_field = getattr(viewer, "settings_edit_cl_cap_l_warn_nh", None)
        if cap_field is not None:      # the Capacitors tab is built (AC mode)
            assert viewer.caps_table.parentWidget().isAncestorOf(cap_field)
        # Adaptive SMPS gain is the design's own: toggling it leaves the
        # new-design default alone, and a result's record sets it.
        gain = viewer._adaptive_gain_check
        default = prefs.load_adaptive_regulator_gain()
        gain.setChecked(not gain.isChecked())
        assert prefs.load_adaptive_regulator_gain() is default
        record = {"regulator_adaptive_gain": {"enabled": not default}}
        viewer._show_design_adaptive_gain(record, new_design=False)
        assert gain.isChecked() is (not default)
        viewer._show_design_adaptive_gain({}, new_design=False)   # nothing recorded: kept
        assert gain.isChecked() is (not default)
        viewer._show_design_adaptive_gain({}, new_design=True)    # just opened: the default
        assert gain.isChecked() is default
        assert "Draft - approximate" in viewer.windowTitle()  # displayed result
        combo.setCurrentIndex(combo.findData("draft"))
        assert not viewer._settings_dirty  # unsolved Standard edits are inactive
        viewer._whatif_diff = {"metadata": metadata}
        viewer.metadata = {**metadata, "mesher_config": {"quality": "accurate"}}
        viewer._init_solution_indices()
        assert "Draft - approximate" in viewer.windowTitle()
        viewer._whatif_diff = None
        viewer._init_solution_indices()
        assert "Draft - approximate" not in viewer.windowTitle()
        viewer._solve_settings = project_open._opened_mesh_settings(viewer, metadata)
        viewer._restore_mesh_controls()
        assert combo.currentData() == "draft" and float(size.text()) == 0.6
        assert not viewer._update_settings_field_styles()
        thermal = {**metadata, "thermal_config": {
            "enabled": True, "spreading": False, "heat_transfer_w_per_m2k": 42.5}}
        viewer._solve_settings = project_open._opened_mesh_settings(viewer, thermal)
        viewer._restore_mesh_controls()
        assert viewer._settings_electrothermal_check.isChecked()
        assert not viewer._settings_thermal_spreading_check.isChecked()
        assert viewer.settings_edit_heat_transfer_w_per_m2k.isEnabled()
        assert float(viewer.settings_edit_heat_transfer_w_per_m2k.text()) == 42.5
        assert not viewer._update_settings_field_styles()
        viewer._solve_settings = project_open._opened_mesh_settings(viewer, metadata)
        viewer._restore_mesh_controls()
        assert not viewer._settings_electrothermal_check.isChecked()
        assert not viewer.settings_edit_heat_transfer_w_per_m2k.isEnabled()
    finally:
        viewer._shutdown_copper_layers()
        app.removeEventFilter(viewer)
        viewer.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)


@pytest.mark.parametrize(("extra", "quality", "micro", "thermal", "spread", "coefficient"), [
    (["--micro-scale"], "draft", True, False, True, 20),
    (["--electrothermal", "--heat-transfer", "45"], "draft", False, True, True, 45),
    (["--quality", "accurate", "--micro-scale", "--electrothermal", "--thermal-local"],
     "accurate", True, True, False, 20),
])
def test_gui_forwards_requested_physics_to_import(
        monkeypatch, extra, quality, micro, thermal, spread, coefficient):
    pytest.importorskip("PySide6")
    from types import SimpleNamespace

    from fypa import altium_viewer
    from fypa.viewer import project_open

    settings = SolveSettings(quality="draft")
    window = SimpleNamespace(_solve_settings=settings)
    calls = []

    def open_at(win, project, board, **kwargs):
        assert win is window and project == board.resolve()
        calls.append(kwargs)

    def start(solution, *, altium_import_target):
        assert solution is None
        project_open._schedule_cli_altium_import(window, altium_import_target)

    monkeypatch.setattr(project_open, "_open_altium_project_at", open_at)
    monkeypatch.setattr(altium_viewer, "main", start)
    args = cli._build_parser().parse_args(["gui", "sample.kicad_pcb", *extra])
    assert cli.do_gui(args) == 0
    assert len(calls) == 1 and calls[0]["force_solve"]
    assert settings.quality == quality
    assert settings.micro_scale is micro
    assert settings.electrothermal is thermal and settings.thermal_spreading is spread
    assert settings.heat_transfer_w_per_m2k == coefficient
