"""When the solve self-check runs (Settings > Solver, ``--self-check``).

Every solve, every solve but a value-only re-solve (the default), or never;
on the command line, in the viewer's own solve and in a solve subprocess. A
check that was skipped has to say so and why: never "ok", never a warning,
never the figures of an earlier solve.
"""
from __future__ import annotations

import dataclasses
import json
import logging
from pathlib import Path
from types import SimpleNamespace

import pytest

from fypa import cli, selfcheck
from fypa.altium import loader as L
from fypa.lean_solution import to_lean_solution
from pdnsolver import solver as S

REPO_ROOT = Path(__file__).resolve().parent.parent
BOARD = REPO_ROOT / "ExampleDesigns" / "KiCad_Sandbox" / "KiCad_Sandbox.kicad_pcb"
VALUE_ONLY = selfcheck.skipped(selfcheck.SKIP_VALUE_ONLY).to_dict()


@pytest.fixture(autouse=True)
def _fresh(monkeypatch):
    """No mesh from an earlier test, and nothing chosen. The environment
    the viewer's preferences write is put back afterwards."""
    # setenv first, so that a value the code under test writes is undone.
    monkeypatch.setenv(selfcheck.MODE_ENV, "normal")
    monkeypatch.delenv(selfcheck.MODE_ENV)
    monkeypatch.delenv(selfcheck.LEGACY_ENV, raising=False)
    monkeypatch.setattr(selfcheck, "_override", None)
    S.free_pardiso_cache()
    S.free_mesh_assembly_cache()
    yield
    S.free_mesh_assembly_cache()


@pytest.fixture(scope="module")
def loaded():
    if not BOARD.exists():
        pytest.skip(f"example design not present: {BOARD}")
    return L.load_project(BOARD)


def _config(size: float = 0.6):
    settings = L.SolveSettings()
    settings.mesh_max_size_mm = size
    return settings.mesher_config()


def _solve(loaded, scale: float = 1.0, size: float = 0.6) -> dict:
    """One solve's stored self-check."""
    case, _count = L.scaled_current_sinks(loaded, scale)
    solution, *_ = L.solve_problem_adaptive(case, _config(size))
    return to_lean_solution(solution).solver_info["self_check"]


# --- which choice wins ---------------------------------------------------------------

def test_the_default_skips_only_value_only_re_solves():
    assert selfcheck.DEFAULT_MODE == selfcheck.NORMAL
    assert selfcheck.mode() == selfcheck.NORMAL


def test_command_line_then_legacy_switch_then_setting(monkeypatch):
    monkeypatch.setenv(selfcheck.MODE_ENV, "always")
    assert selfcheck.mode_and_source() == ("always", selfcheck.SOURCE_SETTINGS)
    monkeypatch.setenv(selfcheck.LEGACY_ENV, "0")
    assert selfcheck.mode_and_source() == ("off", selfcheck.SOURCE_LEGACY)
    selfcheck.set_mode("normal")
    assert selfcheck.mode_and_source() == ("normal", selfcheck.SOURCE_CLI)
    selfcheck.set_mode(None)
    assert selfcheck.mode() == "off"
    # On is not a choice of its own: the setting decides.
    monkeypatch.setenv(selfcheck.LEGACY_ENV, "1")
    assert selfcheck.mode() == "always"
    monkeypatch.setenv(selfcheck.MODE_ENV, "sometimes")
    assert selfcheck.mode() == selfcheck.DEFAULT_MODE
    with pytest.raises(ValueError):
        selfcheck.set_mode("sometimes")


# --- what counts as a value-only re-solve -----------------------------------------------

def test_only_a_solve_that_reuses_the_mesh_is_skipped(loaded):
    first = _solve(loaded)
    assert first["status"] == selfcheck.OK and first["triangles"] > 0
    # New current, same mesh. No figure of the first solve is left in it.
    assert _solve(loaded, 0.5) == VALUE_ONLY
    # Another mesh size meshes again, so it is checked again.
    assert _solve(loaded, 0.5, size=0.9)["status"] == selfcheck.OK
    assert _solve(loaded, 0.7, size=0.9) == VALUE_ONLY


@pytest.mark.parametrize("available, reuse", [(8 << 30, True), ((8 << 30) - 1, False)])
def test_new_sheet_conductance_on_the_same_mesh_is_value_only(loaded, monkeypatch, available, reuse):
    """A copper thickness scenario can reuse the mesh with sufficient memory.
    The solver deliberately remeshes below its 8 GiB threshold."""
    monkeypatch.setattr(S, "_available_memory", lambda: available)
    problem, *_ = L.build_problem(loaded)
    assert not S.solve(problem, mesher_config=_config()).solver_info.mesh_reused
    thicker = dataclasses.replace(problem, layers=[
        dataclasses.replace(layer, conductance=2 * layer.conductance)
        for layer in problem.layers])
    conn = {id(a): b for a, b in zip(problem.layers, thicker.layers)}
    thicker = dataclasses.replace(thicker, networks=[
        dataclasses.replace(net, connections=[
            dataclasses.replace(c, layer=conn.get(id(c.layer), c.layer))
            for c in net.connections]) for net in problem.networks])
    # Same nodes in both: the elements refer to the connections' node ids.
    assert S.solve(thicker, mesher_config=_config()).solver_info.mesh_reused is reuse


def test_every_solve_and_off(loaded, monkeypatch):
    monkeypatch.setenv(selfcheck.MODE_ENV, "always")
    assert [_solve(loaded, x)["status"] for x in (1.0, 0.5)] == ["ok", "ok"]
    monkeypatch.setenv(selfcheck.MODE_ENV, "off")
    assert _solve(loaded, 0.7) == selfcheck.skipped(
        "turned off in Settings > Solver").to_dict()


@pytest.mark.parametrize("first", (False, True))
def test_iterations_of_one_solve_answer_for_its_first(monkeypatch, first):
    """An adaptive solve's later passes reuse its own first pass's mesh.
    That does not make a design's first solve a value-only one."""
    from unittest.mock import patch

    from fypa.altium.annotations import AnnotationResult, RegulatorSpec, TerminalSpec

    term = TerminalSpec(pins=())
    regulator = RegulatorSpec(
        designator="U2", schdoc_name="Pwr.SchDoc", voltage=3.3, gain=0.73,
        out_p=term, out_n=term, in_p=term, in_n=term, regulator_type="SMPS",
        efficiency=0.9, adaptive_gain_eligible=True)
    design = SimpleNamespace(extracted=SimpleNamespace(),
                             annotations=AnnotationResult(directives=[regulator]))
    reused = iter([first, True, True, True])
    calls = []

    def solve(*_a, **_k):
        calls.append(1)
        return SimpleNamespace(solver_info=S.SolverInfo(
            0.0, 0.0, mesh_reused=next(reused)))

    problem = SimpleNamespace(layers=[], networks=[], sensitivity_targets=())
    with (patch.object(L, "build_problem", return_value=(problem, [], {}, [])),
          patch.object(S, "solve", solve),
          patch.object(L, "_retune_problem_regulator_gains", return_value=True),
          patch.object(L, "_measured_regulator_vin", return_value=4.8)):
        solution, *_ = L.solve_problem_adaptive(
            design, None, adaptive_regulator_gain=True)
    assert len(calls) > 1
    assert solution.solver_info.mesh_reused is first


# --- the command line -------------------------------------------------------------------

def _check(capsys, *flags) -> list[dict]:
    """``FYPA check`` at two load levels: each level's self-check."""
    if not BOARD.exists():
        pytest.skip(f"example design not present: {BOARD}")
    assert cli.main(["check", str(BOARD), "--load-scale", "1",
                     "--load-scale", "0.5", *flags]) == 0
    return [case["self_check"] for case in json.loads(capsys.readouterr().out)["cases"]]


@pytest.mark.parametrize(("flags", "legacy", "want"), [
    ((), None, ("ok", "skipped")),
    (("--self-check", "normal"), None, ("ok", "skipped")),
    (("--self-check", "always"), None, ("ok", "ok")),
    (("--self-check", "off"), None, ("skipped", "skipped")),
    ((), "0", ("skipped", "skipped")),
    # Asked for on this command line: it wins over the environment.
    (("--self-check", "always"), "0", ("ok", "ok")),
])
def test_check_command(capsys, monkeypatch, flags, legacy, want):
    if legacy is not None:
        monkeypatch.setenv(selfcheck.LEGACY_ENV, legacy)
    got = _check(capsys, *flags)
    assert tuple(c["status"] for c in got) == want
    if want == ("ok", "skipped"):
        assert got[1] == VALUE_ONLY
    if want == ("skipped", "skipped"):
        by = "--self-check off" if flags else "FYPA_SELFCHECK=0"
        assert {c["reason"] for c in got} == {f"turned off by {by}"}
    assert selfcheck._override is None          # this run only


def test_solve_command(tmp_path):
    if not BOARD.exists():
        pytest.skip(f"example design not present: {BOARD}")
    out = tmp_path / "s.pkl"
    for flags, status in (([], "ok"), (["--self-check", "off"], "skipped")):
        assert cli.main(["solve", str(BOARD), str(out), *flags]) == 0
        solution, _md = cli._load_solution_pickle(out)
        assert solution.solver_info["self_check"]["status"] == status


# --- the viewer ------------------------------------------------------------------------------

def _gui_solve(loaded, monkeypatch, *, subprocess: bool = False):
    pytest.importorskip("PySide6")
    from fypa.viewer import solve_worker as sw

    monkeypatch.setenv("FYPA_SOLVE_SUBPROCESS", "1" if subprocess else "0")
    settings = L.SolveSettings()
    settings.apply_to_modules()
    worker = sw._SolveWorker(BOARD, settings, loaded_project=loaded,
                             write_solve_cache=False)
    assert worker._use_subprocess is subprocess
    done, failed = [], []
    worker.finished_ok.connect(lambda *a: done.append(a))
    worker.failed.connect(failed.append)
    worker.run()
    assert not failed, failed
    solution, metadata, _loaded = done[0]
    return solution, metadata


def test_viewer_solve_follows_the_setting(loaded, monkeypatch):
    pytest.importorskip("PySide6")
    from fypa.viewer import prefs

    assert prefs.load_self_check_mode() == "normal"          # the default

    def status() -> str:
        monkeypatch.setenv(selfcheck.MODE_ENV, prefs.load_self_check_mode())
        solution, _md = _gui_solve(loaded, monkeypatch)
        return solution.solver_info["self_check"]["status"]

    assert status() == "ok"
    assert status() == "skipped"
    prefs.save_self_check_mode("always")
    assert status() == "ok"
    prefs.save_self_check_mode("off")
    assert status() == "skipped"
    prefs.save_self_check_mode("nonsense")                    # not stored
    assert prefs.load_self_check_mode() == "off"


def test_solve_subprocess_follows_the_setting(loaded, monkeypatch, caplog):
    """A fresh process always meshes, so the default checks there; its
    verdict reaches this process's log, and with it the Messages tab."""
    with caplog.at_level(logging.INFO):
        solution, _md = _gui_solve(loaded, monkeypatch, subprocess=True)
    assert solution.solver_info["self_check"]["status"] == "ok"
    said = [r for r in caplog.records if r.name == "fypa.solve_child.fypa.selfcheck"]
    assert any("Solve self-check: ok" in r.getMessage() for r in said)

    monkeypatch.setenv(selfcheck.MODE_ENV, "off")
    solution, _md = _gui_solve(loaded, monkeypatch, subprocess=True)
    assert solution.solver_info["self_check"] == selfcheck.skipped(
        "turned off in Settings > Solver").to_dict()


def test_a_warning_in_the_subprocess_is_sent_back_as_one(loaded, monkeypatch):
    from fypa import solve_subprocess as sub

    issue = "Current is not conserved in the copper."
    monkeypatch.setattr(selfcheck, "check_solution", lambda _s: selfcheck.SelfCheck(
        status=selfcheck.WARN, issues=[issue]))
    # The child sets these in its own process; put them back here.
    monkeypatch.setattr(S, "_MESH_POOL_PERSIST", S._MESH_POOL_PERSIST)
    levels = {name: logging.getLogger(name).level
              for name in ("pdnsolver.solver", "pdnsolver.mesh")}
    sent: list = []
    job = sub.SolveJob(loaded=loaded, mesher_config=_config(),
                       settings=L.SolveSettings())
    try:
        sub._child_entry(job, SimpleNamespace(put=sent.append))  # type: ignore[arg-type]
    finally:
        for name, level in levels.items():
            logging.getLogger(name).setLevel(level)
    assert sent[-1][0] == "ok"
    warned = [m for m in sent if m[0] == "substage" and m[2] == logging.WARNING]
    assert ("substage", f"Solve self-check: {issue}", logging.WARNING,
            "fypa.selfcheck") in warned
    assert not logging.getLogger("fypa.selfcheck").handlers


def test_settings_page_offers_the_three_choices(monkeypatch):
    pytest.importorskip("PySide6")
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication

    from fypa.viewer import prefs, settings_tab
    _app = QApplication.instance() or QApplication([])
    applied: list = []
    monkeypatch.setattr(settings_tab, "_apply_performance_prefs",
                        lambda: applied.append(prefs.load_self_check_mode()))
    from fypa.viewer.launcher import LauncherWindow

    window = LauncherWindow()
    try:
        combo = window._settings_self_check_combo
        assert [combo.itemData(i) for i in range(combo.count())] == \
            list(selfcheck.MODES)
        assert combo.currentData() == "normal" and combo.isEnabled()
        assert "(default)" in combo.currentText()
        assert "\u2014" not in combo.toolTip()
        combo.setCurrentIndex(combo.findData("off"))
        assert prefs.load_self_check_mode() == "off" and applied == ["off"]
        # An import of shared settings shows in the open window.
        prefs.save_self_check_mode("always")
        window.apply_saved_prefs()
        assert combo.currentData() == "always"
    finally:
        window.close()
        window.deleteLater()

    # With the environment switch set, the page says why it has no say.
    monkeypatch.setenv(selfcheck.LEGACY_ENV, "0")
    window = LauncherWindow()
    try:
        combo = window._settings_self_check_combo
        assert not combo.isEnabled() and "FYPA_SELFCHECK=0" in combo.toolTip()
    finally:
        window.close()
        window.deleteLater()


def test_the_setting_reaches_the_solver_process_environment(monkeypatch):
    pytest.importorskip("PySide6")
    import os

    from fypa.viewer import prefs
    # Its other effects outlive the test: put the environment back and keep
    # the solver's own knobs out of it.
    monkeypatch.setattr(os, "environ", dict(os.environ))
    for name in ("set_mesh_max_workers", "set_minres_time_budget",
                 "set_adjoint_options"):
        monkeypatch.setattr(S, name, lambda *a, **k: None)
    prefs.save_self_check_mode("off")
    prefs._apply_performance_prefs()
    assert os.environ[selfcheck.MODE_ENV] == "off"
    assert selfcheck.mode_and_source() == ("off", selfcheck.SOURCE_SETTINGS)


# --- the report -------------------------------------------------------------------------------

def test_report_says_skipped_and_why(loaded, monkeypatch):
    pytest.importorskip("PySide6")
    from fypa.report import build_report, report_to_json
    from fypa.report.html import render_html
    from fypa.report.pdf import render_pdf

    first, _md = _gui_solve(loaded, monkeypatch)
    assert first.solver_info["self_check"]["status"] == "ok"
    solution, metadata = _gui_solve(loaded, monkeypatch)
    report = build_report(solution, metadata, render_figures=False, topology=False)
    assert report.self_check.status == selfcheck.SKIPPED
    assert not [f for f in report.design_findings if f.code == "self-check"]

    html = render_html(report)
    block = html[html.index('id="self-check"'):]
    block = block[:block.index("</table>")]
    assert "Skipped (value-only re-solve)." in block
    assert "OK." not in block and "Warning" not in block
    assert block.count("<tr>") == 1             # no figures
    assert "\u2014" not in block

    stored = json.loads(report_to_json(report))["self_check"]
    assert stored == VALUE_ONLY
    assert stored["status"] == "skipped" and stored["reason"] == "value-only re-solve"
    assert render_pdf(report)[:5] == b"%PDF-"
