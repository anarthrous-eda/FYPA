# Copied from FYTA (github.com/anarthrous-eda/FYTA) tests/test_ci_passed.py at commit b2ab0a4.
# AGPL-3.0-or-later; see NOTICE.
"""packaging/ci_passed.py: a release skips its own tests only for a CI pass on
exactly the released commit."""
from __future__ import annotations

import importlib.util
import json
import subprocess
from pathlib import Path

import pytest

_FILE = Path(__file__).resolve().parents[1] / "packaging" / "ci_passed.py"
_spec = importlib.util.spec_from_file_location("ci_passed", _FILE)
assert _spec is not None and _spec.loader is not None
C = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(C)

SHA = "a" * 40


def _run(status="completed", conclusion="success", **other) -> dict:
    return {"head_sha": SHA, "event": "push", "head_branch": "main", "status": status,
            "conclusion": conclusion, "html_url": "https://example.test/run"} | other


def _ask(*answers, required=False) -> tuple[bool, float]:
    """The verdict on *answers* (the last one repeats), and the seconds waited."""
    now = [0.0]
    left = list(answers)

    def fetch():
        a = left.pop(0) if len(left) > 1 else left[0]
        if isinstance(a, Exception):
            raise a
        return a

    def sleep(s: float) -> None:
        now[0] += s
    return C.ci_passed(SHA, fetch, sleep, lambda: now[0], required), now[0]


def test_a_pass_counts():
    assert _ask([_run()]) == (True, 0)


@pytest.mark.parametrize("conclusion", ["failure", "cancelled", "timed_out", "skipped",
                                        "neutral", "action_required", None])
def test_anything_but_success_does_not(conclusion):
    assert _ask([_run(conclusion=conclusion)]) == (False, 0)


@pytest.mark.parametrize("other", [{"head_sha": "b" * 40}, {"event": "pull_request"},
                                   {"head_branch": "feature/x"}])
def test_nor_does_a_pass_of_something_else(other):
    assert _ask([_run(**other)]) == (False, C.APPEAR_S)


def test_a_running_ci_is_waited_for():
    busy = [_run("in_progress", None)]
    assert _ask([_run("queued", None)], busy, busy, [_run()]) == (True, 3 * C.POLL_S)
    assert _ask(busy, [_run(conclusion="failure")]) == (False, C.POLL_S)
    assert _ask(busy) == (False, C.WAIT_S)


def test_a_missing_run_is_given_a_moment_to_appear():
    assert _ask([]) == (False, C.APPEAR_S)
    assert _ask([], [_run("in_progress", None)], [_run()]) == (True, 2 * C.POLL_S)


@pytest.mark.parametrize("error", [
    subprocess.CalledProcessError(1, "gh"), subprocess.TimeoutExpired("gh", 60),
    FileNotFoundError("gh"), json.JSONDecodeError("bad", "", 0), KeyError("workflow_runs")])
def test_an_error_means_testing_here(error):
    assert _ask(error) == (False, 0)
    assert _ask([_run("in_progress", None)], error) == (False, C.POLL_S)


def test_an_answer_of_another_shape_means_testing_here():
    assert _ask([{"id": 1}]) == (False, 0)
    assert _ask(None) == (False, 0)


def test_a_required_pass_is_asked_for_again_after_an_error():
    error = subprocess.CalledProcessError(1, "gh")
    assert _ask(error, error, [_run()], required=True) == (True, 2 * C.POLL_S)
    assert _ask(error, [_run(conclusion="failure")], required=True) == (False, C.POLL_S)
    assert _ask(error, required=True) == (False, C.WAIT_S)
    assert _ask([], required=True) == (False, C.APPEAR_S)


@pytest.mark.parametrize(("conclusion", "code"), [("success", 0), ("failure", 1),
                                                  ("cancelled", 1)])
def test_without_a_required_pass_the_step_fails(monkeypatch, conclusion, code):
    def run(cmd, **kwargs):
        out = SHA + "\n" if cmd[0] == "git" else json.dumps(
            {"workflow_runs": [_run(conclusion=conclusion)]})
        return subprocess.CompletedProcess(cmd, 0, out, "")
    monkeypatch.setattr(C.subprocess, "run", run)
    monkeypatch.setenv("GITHUB_REPOSITORY", "owner/name")
    assert C.main(required=True) == code


@pytest.mark.parametrize(("runs", "said"), [([_run()], "true"),
                                            ([_run(conclusion="failure")], "false")])
def test_the_step_output(monkeypatch, tmp_path, runs, said):
    asked = []

    def run(cmd, **kwargs):
        asked.append(cmd)
        out = SHA + "\n" if cmd[0] == "git" else json.dumps({"workflow_runs": runs})
        return subprocess.CompletedProcess(cmd, 0, out, "")
    monkeypatch.setattr(C.subprocess, "run", run)
    monkeypatch.setenv("GITHUB_REPOSITORY", "owner/name")
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "output"))
    assert C.main() == 0
    assert (tmp_path / "output").read_text() == f"passed={said}\n"
    assert asked[1][:2] == ["gh", "api"]
    assert f"head_sha={SHA}&event=push&branch=main" in asked[1][2]
