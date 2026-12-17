"""Saved FYPA links, explicit recovery and automatic retry without device hardware."""

from pathlib import Path

import pytest

from fypa import cli
from fypa.lean_solution import LeanProblem, LeanSolution
from fypa.project_file import ProjectFile


@pytest.mark.parametrize("fallback", ["pardiso", "cudss+cpu-adjoint"])
def test_saved_project_and_cpu_retry_round_trip(monkeypatch, tmp_path, fallback):
    pytest.importorskip("PySide6")
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    from fypa.viewer.project_open import _resolve_project_solution_path

    prj = tmp_path / "board.PrjPcb"
    pcb = tmp_path / "board.PcbDoc"
    saved = tmp_path / "board.fypa"
    linked = tmp_path / "explicit.pkl"
    prj.touch()
    pcb.touch()
    monkeypatch.setattr(cli, "_project_cache_dir", lambda *_: tmp_path / "local")
    project = ProjectFile(prjpcb_path=str(prj), pcbdoc_path=str(pcb), solve_pickle=str(linked))
    project.save(saved)

    def payload(tag, method):
        solution = LeanSolution(LeanProblem([], project_name=tag), [], {"method": method})
        meta = {"mesher_config": {"quality": "accurate"}, "prjpcb_path": str(prj)}
        return solution, meta

    def cache(fingerprint, tag, method):
        result, meta = payload(tag, method)
        assert cli._save_cached_solution(prj, fingerprint, result, meta, pcb)

    def check(expected, tag, method):
        reopened = ProjectFile.load(saved)
        assert reopened.solve_pickle and Path(reopened.solve_pickle) == linked
        viewer_path = _resolve_project_solution_path(reopened)
        export_path, _ = cli._export_z_solution(saved, None)
        assert viewer_path is not None and Path(viewer_path) == export_path == expected
        sol, meta = cli._load_solution_pickle(export_path)
        assert isinstance(sol, LeanSolution)
        assert sol.problem.project_name == tag and sol.solver_info["method"] == method
        assert meta is not None and meta["mesher_config"]["quality"] == "accurate"

    monkeypatch.setenv("FYPA_CUDSS", "0")
    plain = cli._project_fingerprint(prj, pcb)
    cache(plain, "original", "pardiso")
    original = cli._solve_cache_path(prj, pcb)
    backup = original.read_bytes()
    check(original, "original", "pardiso")

    monkeypatch.setenv("FYPA_CUDSS", "1")
    experimental = cli._project_fingerprint(prj, pcb)
    device_path = cli._solve_cache_path(prj, pcb)
    assert device_path != original
    assert cli._try_load_cached_solution(prj, experimental, pcb) is None
    check(original, "original", "pardiso")
    cache(experimental, "retry", fallback)
    check(device_path, "retry", fallback)
    assert cli._try_load_cached_solution(prj, experimental, pcb) is None
    cache(experimental, "accelerated", "cudss")
    assert cli._try_load_cached_solution(prj, experimental, pcb) is not None
    check(device_path, "accelerated", "cudss")
    monkeypatch.setenv("FYPA_CUDSS", "0")
    check(original, "original", "pardiso")
    assert cli._try_load_cached_solution(prj, plain, pcb) is not None
    assert original.read_bytes() == backup

    cli.save_solution_file(linked, *payload("explicit", "cudss-sym"))
    for flag in ("0", "1"):
        monkeypatch.setenv("FYPA_CUDSS", flag)
        check(linked, "explicit", "cudss-sym")
