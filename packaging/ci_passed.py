# Copied from FYTA (github.com/anarthrous-eda/FYTA) packaging/ci_passed.py at commit b2ab0a4.
# AGPL-3.0-or-later; see NOTICE.
# The rule (which CI run counts, and testing here in every other case) and the
# wait for a run still going are from FYPA (github.com/anarthrous-eda/FYPA)
# .github/workflows/release.yml, the "Look for a CI pass on this commit" step, on
# its faster-tests branch at commit 09d93c1. Changes: from PowerShell to Python
# so it can be tested, the run found is checked again here, a short wait for a
# run that has not started, a time limit of its own, and --required.
# AGPL-3.0-or-later; see NOTICE.
"""Has CI passed on the commit being released?

    uv run python packaging/ci_passed.py              # for a release (FYTA, FYSA)
    uv run python packaging/ci_passed.py --required   # for a latest-commit build

The first is for a release. FYPA's release.yml still has its own step for that,
so only the second is used here. A tag normally sits on a commit pushed
to main, which ci.yml has checked and tested or is still testing. Writes
``passed=true`` to the step's output only for a successful ci.yml run, from a
push to main, of exactly this commit. In every other case, errors included, it
writes ``passed=false`` and the release runs the checks and tests itself.

With ``--required``, for .github/workflows/latest-commit.yml, which runs no such
tests, everything but that success is a failure (exit code 1), so nothing is
published. Trouble reading the result is then tried again until the time limit.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from collections.abc import Callable

#: How long to wait for a CI run that is still going, seconds.
WAIT_S = 45 * 60
#: How long to wait for one to appear: main and its tag are often pushed
#: together, and the two workflows then start at about the same time.
APPEAR_S = 60
POLL_S = 30


def fetch_runs(repo: str, sha: str) -> list[dict]:
    """The runs of ci.yml for pushes of *sha* to main, newest first."""
    url = (f"repos/{repo}/actions/workflows/ci.yml/runs"
           f"?head_sha={sha}&event=push&branch=main&per_page=1")
    p = subprocess.run(["gh", "api", url], capture_output=True, encoding="utf-8",
                       timeout=60, check=True)
    return json.loads(p.stdout)["workflow_runs"]


def ci_passed(sha: str, fetch: Callable[[], list[dict]],
              sleep: Callable[[float], None] = time.sleep,
              clock: Callable[[], float] = time.monotonic, required: bool = False) -> bool:
    """Whether CI passed on *sha*, waiting for a run that has not finished and,
    if *required*, for an answer that can be read."""
    otherwise = "not publishing" if required else "testing here"
    start = clock()
    while True:
        try:
            runs = [r for r in fetch() if r["head_sha"] == sha
                    and r["event"] == "push" and r["head_branch"] == "main"]
            run = runs[0] if runs else None
            done = run is not None and run["status"] == "completed"
            passed = done and run["conclusion"] == "success"
        except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError) as e:
            if required and clock() - start < WAIT_S:
                print(f"Could not read CI's result ({e}): trying again.", flush=True)
                sleep(POLL_S)
                continue
            print(f"Could not read CI's result ({e}): {otherwise}.", flush=True)
            return False
        if done:
            print(f"CI finished with '{run['conclusion']}': {run.get('html_url')}", flush=True)
            return passed
        if clock() - start >= (APPEAR_S if run is None else WAIT_S):
            print(f"No CI run for this commit on main: {otherwise}." if run is None
                  else f"CI is taking too long: {otherwise}.", flush=True)
            return False
        print("Waiting for CI to start." if run is None
              else f"CI is still running: {run.get('html_url')}", flush=True)
        sleep(POLL_S)


def main(required: bool = False) -> int:
    repo = os.environ["GITHUB_REPOSITORY"]
    # The commit checked out, not GITHUB_SHA: a tag can be an object of its own.
    sha = subprocess.run(["git", "rev-parse", "HEAD"], capture_output=True, encoding="utf-8",
                         check=True).stdout.strip()
    passed = ci_passed(sha, lambda: fetch_runs(repo, sha), required=required)
    if required:
        return 0 if passed else 1
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as f:
        f.write(f"passed={'true' if passed else 'false'}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main(required=sys.argv[1:] == ["--required"]))
