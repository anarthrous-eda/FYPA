"""CPU-only guards and an explicit opt-in CUDA smoke test."""
from __future__ import annotations

import multiprocessing as mp
import os
from concurrent.futures import CancelledError
from threading import Thread
from types import SimpleNamespace

import numpy as np
import pytest
from scipy.sparse import csc_matrix

from fypa import _cudss as gpu
from pdnsolver import solver


def _system(symmetric):
    a = np.array([
        [3, -1, 0, 1, 0],
        [-1, 4, -1, 0, 1],
        [0, -1, 2, -1, 0],
        [1, 0, -1, 0, 0],
        [0, 1, 0, 0, 0],
    ], dtype=np.float64)
    if not symmetric:
        a[0, 1] = -2
        a[4, 2] = -.1
    return csc_matrix(a), np.array([1., 0., 0., 2., 0.])


def _run(a, b, symmetric=True):
    return gpu.forward(a, b, symmetric, False, solver._csr_fingerprint,
                       solver._available_memory, 1e-6, 1e-9)


@pytest.fixture(autouse=True)
def _clean_worker():
    gpu.close(force=True)
    yield
    gpu.close(force=True)


def test_small_thermal_and_incompatible_requests_do_not_start_a_process(monkeypatch):
    a, b = _system(True)
    assert _run(a, b) is None
    monkeypatch.setattr(gpu, "_MIN_DOF", 1)
    assert gpu._eligible(a, thermal=True)
    assert gpu._eligible(a.tocsr(), thermal=False)
    assert gpu._eligible(a.astype(np.float32), thermal=False)
    assert gpu._active is None


def test_missing_files_and_memory_pressure(monkeypatch, tmp_path):
    monkeypatch.setenv("FYPA_CUDSS_ROOT", str(tmp_path))
    with pytest.raises(FileNotFoundError):
        gpu._root()
    needed = (2 << 30) + 4 * 4096
    with pytest.raises(MemoryError):
        gpu._ensure_host_memory(4096, lambda: needed)
    assert gpu._ensure_host_memory(4096, lambda: needed + 1) == 1


def test_normal_cache_reset_defers_retirement_during_a_request(monkeypatch):
    calls = []
    monkeypatch.setattr(gpu, "_active", SimpleNamespace(
        close=lambda force=False: calls.append(force)))
    prior = solver._pardiso_generation
    with gpu._request_guard():
        reset = Thread(target=solver.free_pardiso_cache, daemon=True)
        reset.start()
        reset.join(timeout=1)
        assert not reset.is_alive()
        assert solver._pardiso_generation == prior + 1
        assert gpu._reset_pending
        assert calls == []
    assert calls == [False]
    assert gpu._active is None
    assert not gpu._reset_pending


def test_retiring_large_factor_remains_protected_after_interruption(monkeypatch):
    calls = []
    worker = object.__new__(gpu._Client)
    worker.keep = False
    monkeypatch.setattr(worker, "close", lambda force=False: calls.append("closed"))
    monkeypatch.setattr(gpu, "_active", worker)
    result = gpu.Result(np.zeros(1), 0.0, worker, "", False, (1e-6, 1e-9))
    with gpu.interruptible(lambda: True, calls.append):
        result.finish()
    assert calls == [True, "closed", False]
    assert gpu._active is None


@pytest.mark.parametrize("force", [False, True])
def test_cpu_reset_survives_worker_cleanup_failure(monkeypatch, force, caplog):
    calls = []

    def fail(**kwargs):
        calls.append(kwargs["force"])
        raise OSError("simulated pipe failure")

    prior = solver._pardiso_generation
    monkeypatch.setattr(solver, "_adjoint_cache", object())
    with monkeypatch.context() as temporary:
        temporary.setattr(gpu, "close", fail)
        if force:
            solver.force_reset_caches_after_terminate()
        else:
            solver.free_pardiso_cache()
    assert calls == [force]
    assert solver._pardiso_generation == prior + 1
    assert solver._adjoint_cache is None
    assert "simulated pipe failure" in caplog.text


def test_solve_cache_distinguishes_opt_in_while_preserving_design_cache(monkeypatch, tmp_path):
    from fypa import cli

    project = tmp_path / "circuit.PrjPcb"
    project.write_text("", encoding="utf8")
    monkeypatch.delenv("FYPA_CUDSS", raising=False)
    design = cli._design_info_fingerprint(project)
    original = cli._project_fingerprint(project)
    monkeypatch.setenv("FYPA_CUDSS", "1")
    accelerated = cli._project_fingerprint(project)
    assert accelerated != original
    assert len(accelerated.pop("experimental_cudss")) == 2
    assert accelerated == original
    assert cli._design_info_fingerprint(project) == design
    monkeypatch.setenv("FYPA_CUDSS", "0")
    assert cli._project_fingerprint(project) == original


def test_experimental_cache_retries_cpu_fallback_and_preserves_linked_projects(
        monkeypatch, tmp_path):
    from fypa import cli
    from fypa.lean_solution import LeanProblem, LeanSolution

    project = tmp_path / "circuit.PrjPcb"
    project.write_text("", encoding="utf8")
    monkeypatch.setattr(cli, "_project_cache_dir", lambda *_: tmp_path)
    monkeypatch.delenv("FYPA_CUDSS", raising=False)
    original = cli._project_fingerprint(project)
    cpu = LeanSolution(LeanProblem([]), [], {"method": "pardiso"})
    assert cli._save_cached_solution(project, original, cpu, {})
    original_file = cli._solve_cache_path(project)
    assert original_file.name == "solve.pkl"
    contents = original_file.read_bytes()

    monkeypatch.setenv("FYPA_CUDSS", "1")
    opt_in = cli._project_fingerprint(project)
    assert cli._recover_solve_path(project) == original_file
    assert cli._try_load_cached_solution(project, opt_in) is None
    for method, skipped, hit in (
        ("pardiso", "", False), ("cudss+cpu-adjoint", "", False),
        ("pardiso", "thermal", True), ("pardiso-sym", "small", True),
        ("cudss", "", True), ("cudss-sym", "", True),
    ):
        result = LeanSolution(LeanProblem([]), [], {
            "method": method, "cudss_skipped": skipped})
        assert cli._save_cached_solution(project, opt_in, result, {})
        assert "cpu_fallback" not in opt_in
        assert cli._recover_solve_path(project) == tmp_path / "solve-cudss.pkl"
        cached = cli._try_load_cached_solution(project, opt_in)
        assert (cached is not None) == hit
        if cached is not None:
            assert isinstance(cached[0], LeanSolution)
            assert cached[0].solver_info["method"] == method
    monkeypatch.setenv("FYPA_CUDSS", "0")
    assert cli._recover_solve_path(project) == original_file
    assert original_file.read_bytes() == contents
    assert cli._try_load_cached_solution(project, original) is not None


def test_check_all_original_columns():
    a, b = _system(False)
    g = np.column_stack((b, -b, b / 2))
    solution = np.linalg.solve(a.T.toarray(), g)
    assert gpu._verify(a.T, solution, g, 1e-6, 1e-9) < 1e-14
    bad = solution.copy()
    bad[-1, -1] += 2e-7
    with pytest.raises(ArithmeticError, match="residual"):
        gpu._verify(a.T, bad, g, 1e-6, 1e-9)
    bad[-1, -1] = np.nan
    with pytest.raises(ArithmeticError, match="Non-finite"):
        gpu._verify(a.T, bad, g, 1e-6, 1e-9)


@pytest.mark.parametrize("failure", ["forward", "adjoint", "runtime", "cancel"])
def test_worker_recovery(monkeypatch, tmp_path, failure):
    a, b = _system(False)
    monkeypatch.setattr(gpu, "_eligible", lambda matrix, thermal: None)
    monkeypatch.setattr(gpu, "_root", lambda: tmp_path)
    monkeypatch.setattr(solver, "_available_memory", lambda: 8 << 30)
    closed = []
    protected = []

    class Simulated:
        keep = True

        def __init__(self, root):
            self.root = root
            self.process = SimpleNamespace(is_alive=lambda: True)

        def solve(self, original, rhs, *args, transpose=False):
            if failure == "runtime":
                raise OSError("simulated unavailable driver")
            if failure == "cancel":
                raise CancelledError
            matrix = original.T if transpose else original
            answer = np.linalg.solve(matrix.toarray(), rhs)
            if failure == "forward" or transpose:
                answer.flat[-1] += 1
            return answer

        def close(self, force=False):
            closed.append(force)

    monkeypatch.setattr(gpu, "_Client", Simulated)
    with gpu.interruptible(lambda: False, protected.append):
        if failure == "cancel":
            with pytest.raises(CancelledError):
                _run(a, b, False)
        elif failure == "adjoint":
            result = _run(a, b, False)
            assert result is not None
            assert result.adjoint(a, b[:, None], result.digest, solver._available_memory) is None
            assert result.failed
        else:
            assert _run(a, b, False) is None
    assert gpu._active is None
    assert closed == [True]
    assert protected == [True, False] * (2 if failure == "adjoint" else 1)


def test_sensitivity_fields_do_not_mix_solver_backends_or_failed_retries(monkeypatch):
    matrix, _ = _system(False)
    columns = (((0, 1.), (1, -1.)), ((0, .25), (3, .75), (4, -1.)))
    offsets = np.array([0, 2, 5], dtype=np.int64)
    calls = []

    def cpu(a, g, *args, **kwargs):
        calls.append("cpu")
        return np.linalg.solve(a.T.toarray(), g), True

    def device(a, g, digest, available):
        calls.append("gpu")
        np.testing.assert_array_equal(g[:, 1], [.25, 0., 0., .75, -1.])
        assert digest == solver._csr_fingerprint(a)
        return np.linalg.solve(a.T.toarray(), g)

    def read(backend):
        return solver._adjoint_fields(
            matrix, columns, False, None, offsets, cache=True, gpu_result=backend)

    monkeypatch.setattr(solver, "_adjoint_cache", None)
    monkeypatch.setattr(solver, "_solve_transposed_multi", cpu)
    ok = SimpleNamespace(adjoint=device)
    fail = SimpleNamespace(adjoint=lambda *args: None)
    first = read(None)
    assert read(None) is first
    second = read(ok)
    assert second is not first and read(ok) is second
    assert read(None) is not second
    monkeypatch.setattr(solver, "_adjoint_cache", None)
    read(fail)
    assert solver._adjoint_cache is None
    read(ok)
    assert calls == ["cpu", "gpu", "cpu", "cpu", "gpu"]


@pytest.mark.skipif(os.getenv("FYPA_CUDSS") != "1", reason="requires opt-in NVIDIA runtime")
@pytest.mark.parametrize("symmetric", [True, False])
def test_real_device_forward_adjoint_factor_reuse_and_refactor(monkeypatch, symmetric):
    monkeypatch.setattr(gpu, "_MIN_DOF", 1)
    before = {p.pid for p in mp.active_children()}
    a, b = _system(symmetric)
    g = np.arange(15, dtype=np.float64).reshape(5, 3)
    for op in ("new", "forward", "refactor"):
        if op == "refactor":
            a.data[0] += .125
        b[0] += .03125
        result = _run(a, b, symmetric)
        assert result is not None
        assert result.client.last.operation == op
        np.testing.assert_allclose(result.x, np.linalg.solve(a.toarray(), b), atol=1e-10)
        lam = result.adjoint(a, g, solver._csr_fingerprint(a), solver._available_memory)
        assert lam is not None
        np.testing.assert_allclose(lam, np.linalg.solve(a.T.toarray(), g), atol=1e-10)
        result.finish()
    solver.free_pardiso_cache()
    assert not gpu._active
    assert {p.pid for p in mp.active_children()} <= before


@pytest.mark.parametrize(("which", "old"), [("cuda", None), ("cpu", "1"), ("cuda", "0")])
def test_cli_backend_applies_to_session_and_restores_on_failure(monkeypatch, which, old):
    from fypa import cli

    if old is None:
        monkeypatch.delenv("FYPA_CUDSS", raising=False)
    else:
        monkeypatch.setenv("FYPA_CUDSS", old)
    monkeypatch.setattr(cli, "_setup_logging", lambda *args: None)

    def dispatch(args):
        assert os.getenv("FYPA_CUDSS") == ("1" if which == "cuda" else "0")
        assert args.quality == "accurate"
        raise RuntimeError("abort launch")

    for name in ("check", "gui", "solve"):
        monkeypatch.setitem(cli._DISPATCH, name, dispatch)
        command = [name, "x.PrjPcb", "--backend", which, "--quality", "accurate"]
        if name == "solve":
            command.append("result.pkl")
        with pytest.raises(RuntimeError, match="abort launch"):
            cli.main(command)
        assert os.getenv("FYPA_CUDSS") == old


@pytest.mark.parametrize(("reason", "phrase"), [
    ("small", "below the CUDA size threshold"),
    ("thermal", "coupled thermal"),
    ("retry", "could not complete"),
])
def test_report_explains_cpu_selection_after_cuda_request(
        tmp_path, monkeypatch, capsys, reason, phrase):
    import json

    from fypa import cli

    monkeypatch.setattr(cli, "_setup_logging", lambda *args: None)
    monkeypatch.setenv("FYPA_CUDSS_ROOT", str(tmp_path))
    if reason == "retry":
        monkeypatch.setattr(gpu, "_MIN_DOF", 1)
    args = ["check", "ExampleDesigns/KiCad_Sandbox/KiCad_Sandbox.kicad_pcb"]
    if reason == "thermal":
        args += ["--electrothermal", "--thermal-local"]
    assert cli.main([*args, "--backend", "cuda"]) == 0
    data = json.loads(capsys.readouterr().out)
    details = dict(data["setup_rows"])
    assert phrase in details["CUDA"] and "CPU" in details["CUDA"]
    assert "cudss" not in details["Solver"]
    assert gpu._active is None
    assert cli.main([*args, "--backend", "cpu"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert "CUDA" not in dict(data["setup_rows"])


def test_cuda_explanation_describes_recorded_result(monkeypatch):
    from fypa.solve_quality import cuda_note

    monkeypatch.setenv("FYPA_CUDSS", "0")
    assert cuda_note({}) == ""
    assert "double precision" in cuda_note({"method": "cudss-sym"})
    assert "CPU" in cuda_note({"method": "cudss+cpu-adjoint"})
