# Copied from FYSA (github.com/anarthrous-eda/FYSA) tests/test_ci_part.py at commit
# 0468bec, with a check of the order added. AGPL-3.0-or-later; see NOTICE.
"""packaging/ci_part.py: CI's parallel jobs together run every test file once."""
from __future__ import annotations

import importlib.util
import re
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
_FILE = REPO / "packaging" / "ci_part.py"
_spec = importlib.util.spec_from_file_location("ci_part", _FILE)
assert _spec is not None and _spec.loader is not None
P = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(P)


@pytest.mark.parametrize("parts", [1, 2, 3, 4, 5, 6])
def test_every_file_is_in_exactly_one_part(parts):
    files = P.test_files()
    assert "tests/test_ci_part.py" in files
    split = P.split(files, parts)
    assert len(split) == parts and all(split)
    assert sorted(f for part in split for f in part) == files


def test_a_file_without_a_time_is_still_run():
    assert sorted(sum(P.split(["tests/test_new.py", *P.SECONDS], 3), [])) \
        == sorted(["tests/test_new.py", *P.SECONDS])


def test_each_part_lists_its_longest_files_first():
    for part in P.split(P.test_files(), 3):
        times = [P.SECONDS.get(f, P.DEFAULT_SECONDS) for f in part]
        assert times == sorted(times, reverse=True)


def test_the_command_prints_the_files_of_its_part():
    out = subprocess.run([sys.executable, str(_FILE), "2", "3"], capture_output=True,
                         encoding="utf-8", check=True).stdout
    assert out.split() == P.split(P.test_files(), 3)[1]


def test_the_times_of_a_run_are_summed_per_file(tmp_path):
    report = tmp_path / "times.xml"
    report.write_text(
        '<testsuites><testsuite>'
        '<testcase classname="tests.test_a" name="test_1" time="1.5"/>'
        '<testcase classname="tests.test_b" name="test_2" time="9"/>'
        '<testcase classname="tests.test_a.TestX" name="test_3" time="2"/>'
        '</testsuite></testsuites>', encoding="utf-8")
    assert list(P.file_times(str(report)).items()) \
        == [("tests/test_b.py", 9.0), ("tests/test_a.py", 3.5)]


def test_the_times_name_files_that_exist():
    assert set(P.SECONDS) <= set(P.test_files())


def test_the_workflow_runs_every_part():
    text = (REPO / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    listed = re.search(r"part: \[([\d, ]+)\]", text)
    assert listed is not None
    parts = [int(n) for n in listed[1].split(",")]
    assert parts == list(range(1, len(parts) + 1))
    assert f"ci_part.py ${{{{ matrix.part }}}} {len(parts)})" in text
