"""Project saves and cache recovery must keep the displayed solve's quality."""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from fypa import cli
from fypa.lean_solution import LeanProblem, LeanSolution
from fypa.project_file import ProjectFile


def _run(tmp_path, quality):
    return (LeanSolution(LeanProblem([], project_name=quality), []),
            {"mesher_config": {"quality": quality},
             "prjpcb_path": str(tmp_path / "board.PrjPcb")})


@pytest.fixture
def board_cache(tmp_path, monkeypatch):
    pytest.importorskip("PySide6")
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    (tmp_path / "board.PrjPcb").touch()
    shared = tmp_path / "shared" / "solve.pkl"
    cli.save_solution_file(shared, *_run(tmp_path, "draft"))
    monkeypatch.setattr(cli, "_solve_cache_path", lambda *_: shared)
    return shared


@pytest.mark.parametrize(("linked", "displayed", "expected"), [
    (None, "accurate", "accurate"),       # Standalone solution, other cache.
    ("missing", "accurate", "accurate"),  # Broken link, displayed solve.
    ("standard", "accurate", "standard"),  # Project-only Save As keeps link.
    (None, None, "draft"),                 # No displayed run, legacy fallback.
])
def test_portable_project_keeps_intended_run(
        tmp_path, board_cache, linked, displayed, expected):
    from fypa.viewer.file_menu import _FileMenuMixin

    link = tmp_path / "original.pkl"
    if linked == "standard":
        cli.save_solution_file(link, *_run(tmp_path, linked))
    project = ProjectFile(solve_pickle=str(link) if linked else None)
    saved = tmp_path / "copy.fypa"
    info = board_cache.with_name("design-info.pkl")
    info.write_bytes(b"design info")
    original = board_cache.read_bytes()
    result, meta = _run(tmp_path, displayed) if displayed else (None, None)
    _FileMenuMixin._bundle_caches_beside_project(
        None, project, saved, caches=(str(info), str(board_cache)),
        solution=result, metadata=meta)
    project.save(saved)
    doc = json.loads(saved.read_text(encoding="utf-8"))
    assert doc["solve_pickle"] == "copy_solve.pkl"
    assert doc["design_info_pickle"] == "copy_design-info.pkl"
    loaded = ProjectFile.load(saved)
    solution, metadata = cli._load_solution_pickle(loaded.solve_pickle)
    assert solution.problem.project_name == expected
    assert metadata["mesher_config"]["quality"] == expected
    assert Path(loaded.design_info_pickle).read_bytes() == b"design info"
    assert board_cache.read_bytes() == original
    if linked == "standard":
        assert Path(loaded.solve_pickle).read_bytes() == link.read_bytes()


def test_save_failure_cannot_silently_link_another_quality(
        tmp_path, board_cache, monkeypatch):
    from fypa.viewer.file_menu import _FileMenuMixin, _SaveStageError

    original = board_cache.read_bytes()
    monkeypatch.setattr(cli, "save_solution_file", Mock(side_effect=OSError("full")))
    project = ProjectFile()
    result, meta = _run(tmp_path, "accurate")
    with pytest.raises(_SaveStageError, match="full") as exc:
        _FileMenuMixin._bundle_caches_beside_project(
            None, project, tmp_path / "board.fypa",
            caches=(None, str(board_cache)), solution=result, metadata=meta)
    assert exc.value.target == tmp_path / "board_solve.pkl"
    assert project.solve_pickle is None
    assert board_cache.read_bytes() == original


def _project(tmp_path, missing):
    link = tmp_path / "linked.pkl"
    if not missing:
        cli.save_solution_file(link, *_run(tmp_path, "accurate"))
    path = tmp_path / "board.fypa"
    ProjectFile(prjpcb_path=str(tmp_path / "board.PrjPcb"),
                solve_pickle=str(link)).save(path)
    return path


@pytest.mark.parametrize("missing", [True, False])
@pytest.mark.parametrize("launcher", [True, False])
def test_gui_recovery_flags_only_the_unverified_solve(
        tmp_path, board_cache, monkeypatch, missing, launcher):
    from fypa.altium.loader import SolveSettings
    from fypa.viewer import project_open as po

    viewer = SimpleNamespace(
        _solve_settings=SolveSettings(), _via_current_warn_a=1.0,
        _display_percentile_high=99.5, _set_solve_stale=Mock(),
        _refresh_design_issues=Mock(), _apply_solve_result=Mock(return_value=True))
    launch = Mock(return_value=viewer)
    window = SimpleNamespace(_open_viewer_and_close=launch) if launcher else viewer
    for name, result in [
        ("_reject_if_solve_running", False),
        ("_reject_if_background_load_running", False),
        ("_confirm_replace_project", True),
        ("_restore_bundled_design_info", None),
        ("record_recent_project", None),
        ("_headless_platform", False),
    ]:
        monkeypatch.setattr(po, name, Mock(return_value=result))
    monkeypatch.setattr(po, "_run_background_load",
                        lambda win, work, ok, err, **kw: ok(work()))
    warning = Mock()
    monkeypatch.setattr(po.QMessageBox, "warning", warning)
    po._open_project_file_at(window, _project(tmp_path, missing))
    args = (launch if launcher else viewer._apply_solve_result).call_args.args
    expected = "draft" if missing else "accurate"
    assert args[1]["mesher_config"]["quality"] == expected
    if not launcher:
        assert args[3].quality == expected
    if missing:
        viewer._set_solve_stale.assert_called_once_with(True)
        assert "Draft (approximate)" in warning.call_args.args[2]
    else:
        viewer._set_solve_stale.assert_not_called()
        warning.assert_not_called()


@pytest.mark.parametrize("missing", [True, False])
def test_export_z_warns_only_on_project_cache_recovery(
        tmp_path, board_cache, monkeypatch, capsys, missing):
    from fypa.viewer import headless_ac

    monkeypatch.setattr(cli, "load_design_info", Mock())
    ac = Mock()
    ac.return_value.rails.return_value = ["VCC"]
    monkeypatch.setattr(headless_ac, "HeadlessAc", ac)
    args = cli._build_parser().parse_args(
        ["export-z", str(_project(tmp_path, missing))])
    assert cli.do_export_z(args) == 0
    output = capsys.readouterr()
    assert "Rails: VCC" in output.out
    assert ("Draft (approximate)" in output.err) == missing
    assert ("saved solution is unavailable" in output.err) == missing


def test_legacy_unlinked_project_recovers_with_unknown_quality(tmp_path):
    legacy = tmp_path / "old.fypa"
    legacy.write_text('{"schema_version": 1}', encoding="utf-8")
    project = ProjectFile.load(legacy)
    assert "quality unknown" in project.recovered_solve_warning("cache.pkl", None)


@pytest.mark.parametrize("micro", [False, True])
def test_reopened_micro_scale_matches_saved_geometry(monkeypatch, micro):
    pytest.importorskip("PySide6")
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    monkeypatch.setenv("FYPA_COPPER_BACKGROUND", "0")
    from PySide6.QtCore import QCoreApplication, QEvent
    from PySide6.QtWidgets import QApplication

    from fypa.viewer.project_open import _opened_mesh_settings
    from fypa.viewer.window import PdnViewer

    app = QApplication.instance() or QApplication([])
    old = {"mesher_config": {"quality": "accurate", "micro_scale": not micro}}
    opened = {"mesher_config": {"quality": "draft", "micro_scale": micro}}
    viewer = PdnViewer(LeanSolution(LeanProblem([]), []), metadata=old)
    try:
        viewer._solve_settings = _opened_mesh_settings(viewer, opened)
        viewer._restore_mesh_controls()
        assert viewer._solve_settings.micro_scale is micro
        assert viewer._settings_micro_scale_check.isChecked() is micro
        assert viewer._gather_settings_from_form()[0].micro_scale is micro
        assert not viewer._update_settings_field_styles()
    finally:
        viewer._shutdown_copper_layers()
        app.removeEventFilter(viewer)
        viewer.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)


@pytest.mark.parametrize("quality", ["accurate", "draft"])
def test_cli_report_and_paraview_preserve_stdout_and_warn_on_draft(
        tmp_path, capsys, quality):
    pytest.importorskip("lxml.etree")
    from fypa.solve_quality import QUALITY_NOTES

    source = tmp_path / "run.pkl"
    cli.save_solution_file(source, *_run(tmp_path, quality))
    parser = cli._build_parser()
    expected = f"Draft quality. {QUALITY_NOTES['draft']}"

    args = parser.parse_args(["report", str(source), "--json"])
    assert cli.do_report(args) == 0
    output = capsys.readouterr()
    assert json.loads(output.out)["solve_quality"] == quality
    assert (expected in output.err) == (quality == "draft")

    args = parser.parse_args(["paraview", str(source), str(tmp_path)])
    assert cli.do_paraview(args) == 0
    output = capsys.readouterr()
    assert output.out.startswith("ParaView export complete")
    assert expected not in output.out
    assert (expected in output.err) == (quality == "draft")


@pytest.mark.parametrize("source, reload_design, missing", [
    ("draft", False, False),
    ("accurate", True, False),
    ("draft", False, True),
])
def test_linked_project_keeps_quality_through_resolve_and_report(
        tmp_path, board_cache, monkeypatch, source, reload_design, missing):
    monkeypatch.setenv("FYPA_COPPER_BACKGROUND", "0")
    from PySide6.QtCore import QCoreApplication, QEvent
    from PySide6.QtWidgets import QApplication, QMessageBox

    from fypa.altium.loader import SolveSettings
    from fypa.report import build_report
    from fypa.report.html import render_html
    from fypa.report.model import design_rows
    from fypa.viewer import project_open, save_progress
    from fypa.viewer.session import _viewer_has_unsaved_changes
    from fypa.viewer.window import PdnViewer

    app = QApplication.instance() or QApplication([])
    new = "accurate" if source == "draft" else "draft"
    link = tmp_path / "linked.pkl"
    if not missing:
        cli.save_solution_file(link, *_run(tmp_path, source))
    project = tmp_path / "board.fypa"
    ProjectFile(prjpcb_path=str(tmp_path / "board.PrjPcb"),
                solve_pickle=str(link)).save(project)

    def run_sync(window, work, done, failed, **kwargs):
        done(work())

    monkeypatch.setattr(project_open, "_run_background_load", run_sync)
    monkeypatch.setattr(project_open, "_headless_platform", lambda: True)
    monkeypatch.setattr(project_open, "record_recent_project", Mock())
    monkeypatch.setattr(project_open, "_restore_bundled_design_info", Mock())
    monkeypatch.setattr(SolveSettings, "apply_to_modules", lambda self: None)
    for method in ("critical", "warning", "information"):
        monkeypatch.setattr(QMessageBox, method, Mock(side_effect=AssertionError(method)))
    solution, metadata = _run(tmp_path, new)
    viewer = PdnViewer(solution, metadata=metadata)

    def assert_displayed(quality, stale):
        report = build_report(viewer.solution, viewer.metadata, solve_stale=viewer._solve_stale,
                              render_figures=False, topology=False)
        assert report.solve_quality == quality
        assert report.solve_stale is stale
        assert ("Results may differ from the current project" in render_html(report)) is stale
        assert any(f.code == "stale" for f in report.design_findings) is stale
        assert ("Draft - approximate" in viewer.windowTitle()) == (quality == "draft")
        assert ("Approximate" in dict(design_rows(report))["Solve quality"]) == (quality == "draft")

    try:
        project_open._open_project_file_at(viewer, project)
        assert viewer._solve_quality_combo.currentData() == source
        assert_displayed(source, missing)
        viewer._solve_quality_combo.setCurrentIndex(viewer._solve_quality_combo.findData(new))
        assert_displayed(source, True)
        viewer._start_solve_worker = Mock()
        if reload_design:
            viewer._solve_setup_or_none = lambda: ([], [])
            viewer._on_reload_design_info(ask_if_unchanged=False)
        else:
            viewer._solve_setup_or_none = lambda: None
            viewer._on_rerun_solver()
            viewer._start_solve_worker.assert_not_called()
            viewer._loaded_project = object()
            viewer._solve_setup_or_none = lambda: (["edited"], ["alias"])
            viewer._on_rerun_solver()
        args, kw = viewer._start_solve_worker.call_args
        assert args[1].quality == new
        if reload_design:
            assert not kw["use_design_cache"] and kw["refresh_design_cache"]
            assert not kw.get("loaded_project")
        else:
            assert kw["loaded_project"] is viewer._loaded_project
            assert kw["editor_directives"] == ["edited"]
            assert kw["copper_names"] == ["alias"]
        assert kw["is_resolve"]
        solved, meta = _run(tmp_path, new)
        viewer._on_resolve_finished(solved, meta, None, args[2], args[3], args[1])
        assert_displayed(new, False)
        assert _viewer_has_unsaved_changes(viewer)
        assert viewer._solved_since_save
        assert viewer._project_path == project

        def save_sync(owner, title, work):
            return work(save_progress.SaveStatus()), None

        monkeypatch.setattr(save_progress, "run_save_with_progress", save_sync)
        before = board_cache.read_bytes()
        assert viewer._save_project_and_solution()
        saved = ProjectFile.load(project)
        _, metadata = cli._load_solution_pickle(saved.solve_pickle)
        assert metadata["mesher_config"]["quality"] == new
        assert not viewer._solved_since_save
        assert board_cache.read_bytes() == before
    finally:
        # Applying a result queues zero-delay tab warning updates. Let
        # them run while this viewer's widgets still exist.
        app.processEvents()
        viewer._shutdown_copper_layers()
        app.removeEventFilter(viewer)
        viewer.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
