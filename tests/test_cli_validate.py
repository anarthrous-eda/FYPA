"""``FYPA.py validate``: the validation tables from the command line."""
from __future__ import annotations

import io
import math
import types

import pytest

from fypa import cli
from fypa.validation import coverage, current_density, report, shapes, via_current
from fypa.validation.core import REPORT_ONLY, Check


def _suite(*rows: Check):
    """A suite of one case that returns ``rows`` at either mesh, without
    solving anything."""
    def case(mesh_size):
        tag = "default mesh" if mesh_size is None else f"{mesh_size:g} mm mesh"
        return [Check(r.group, f"{r.case}, {tag}", r.got, r.exact, r.unit,
                      r.tol, r.absolute) for r in rows]
    return (types.SimpleNamespace(CASES=(case,)), 0.15)


GOOD = Check("Via current", "A via", 1.001, 1.0, "A", 0.005)
SHEET = Check("Planes", "A sheet", 0.4802, 0.4802, "mΩ/sq", 0.01)
NO_MARK = Check("Current density", "A peak", 1.5, 2.0, "A/mm²", REPORT_ONLY)
BAD = Check("Via current", "A bad via", 1.2, 1.0, "A", 0.005)


def _run(monkeypatch, capsys, *rows, argv=("validate",)):
    monkeypatch.setattr(report, "SUITES", (_suite(*rows),))
    code = cli.main(list(argv))
    return code, capsys.readouterr().out


def test_passing_cases_print_tables_and_exit_zero(monkeypatch, capsys):
    code, out = _run(monkeypatch, capsys, GOOD, SHEET, NO_MARK)
    assert code == 0
    assert "### Via current" in out and "### Planes" in out
    assert "| A via | 1.0010 A | 1.0000 A | +0.10% |" in out
    assert "mΩ/sq" in out and "A/mm²" in out
    # Two meshes x three rows; the row with no pass mark is not a check.
    assert out.rstrip().splitlines()[-1].startswith(
        "4 checks, 0 outside their pass mark (2 figures shown without a pass mark")
    assert "OUTSIDE ITS PASS MARK" not in out


def test_a_figure_outside_its_mark_fails_the_run(monkeypatch, capsys):
    code, out = _run(monkeypatch, capsys, GOOD, BAD)
    assert code == 1
    assert out.count("OUTSIDE ITS PASS MARK: Via current: A bad via") == 2
    assert out.rstrip().splitlines()[-1].startswith(
        "4 checks, 2 outside their pass mark")


def test_a_non_finite_figure_fails(monkeypatch, capsys):
    broken = Check("Via current", "No answer", math.nan, 1.0, "A", 0.005)
    code, _out = _run(monkeypatch, capsys, broken)
    assert code == 1


def test_output_file_gets_the_tables(monkeypatch, capsys, tmp_path):
    dest = tmp_path / "sub" / "validation.md"
    code, out = _run(monkeypatch, capsys, GOOD, SHEET,
                     argv=("validate", "--output", str(dest)))
    assert code == 0
    text = dest.read_text(encoding="utf-8")
    assert "### Planes" in text and "mΩ/sq" in text
    assert "### Planes" not in out
    assert "2 outside" not in out and "4 checks, 0 outside" in out
    assert str(dest) in out


def test_a_case_that_cannot_run_is_named(monkeypatch, capsys, tmp_path):
    """The Scenario rows need the Sandbox board. Without it the run says so
    after the count, in the file as well, rather than just counting fewer."""
    monkeypatch.setattr(coverage, "_sandbox_path", lambda: None)
    assert coverage.whatif_scaling() == []
    suite = types.SimpleNamespace(CASES=(coverage.whatif_scaling,),
                                  not_run=coverage.not_run)
    monkeypatch.setattr(report, "SUITES", (_suite(GOOD), (suite, None)))
    assert cli.main(["validate"]) == 0
    last = capsys.readouterr().out.rstrip().splitlines()[-2:]
    assert last[0].startswith("2 checks, 0 outside")
    assert last[1].startswith("NOT RUN: Scenario scaling (4 checks)")
    dest = tmp_path / "v.md"
    assert cli.main(["validate", "--output", str(dest)]) == 0
    assert "NOT RUN: Scenario" in capsys.readouterr().out
    assert "NOT RUN: Scenario" in dest.read_text(encoding="utf-8")


def test_everything_runs_when_the_example_is_present():
    if coverage._sandbox_path() is None:
        pytest.skip("the Sandbox example design is not present")
    assert report.not_run() == []


def test_log_falls_back_when_the_program_folder_is_read_only(monkeypatch, tmp_path):
    """FYPA unpacked under Program Files must still start."""
    import logging
    import tempfile

    blocked = tmp_path / "program"
    blocked.write_text("a file, so no folder can be made here", encoding="utf-8")
    monkeypatch.setattr(cli, "_LOG_FILE", blocked / "log" / "fypa.log")
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    root = logging.getLogger()
    before = list(root.handlers)
    try:
        cli._setup_logging(False)
        # In a new folder: others can write in the temp folder itself.
        assert cli._LOG_FILE.name == "fypa.log"
        assert cli._LOG_FILE.parent.parent == tmp_path
        assert cli._LOG_FILE.parent.name.startswith("fypa-log-")
        assert cli._LOG_FILE.is_file()
    finally:
        for h in [h for h in root.handlers if h not in before]:
            root.removeHandler(h)
            h.close()
        logging.captureWarnings(False)


def test_console_that_cannot_print_symbols_does_not_stop_the_run():
    """A cp1252 or ASCII console with no ``reconfigure``: unprintable
    characters come out as ``?``."""
    class Stream:
        encoding = "ascii"

        def __init__(self):
            self.buf = io.StringIO()

        def write(self, text):
            text.encode(self.encoding)        # raises like a real console
            self.buf.write(text)

        def flush(self):
            pass

    stream = Stream()
    cli._write_console("0.4802 mΩ/sq, 28.6 A/mm², 20 °C\n", stream)
    assert stream.buf.getvalue() == "0.4802 m?/sq, 28.6 A/mm?, 20 ?C\n"


def test_windowed_exe_without_output_file_refuses(monkeypatch):
    monkeypatch.setattr(report, "SUITES", (_suite(GOOD),))
    monkeypatch.setattr(cli.sys, "stdout", None)
    args = cli._build_parser().parse_args(["validate"])
    assert cli.do_validate(args) == 2


def test_real_suites_are_wired_in(monkeypatch):
    """The command runs every suite the report knows, and the report knows
    the current density, via current and published-shape cases, and the
    one-check-per-feature coverage cases (default mesh only)."""
    assert [m for m, _fine in report.SUITES] == [
        current_density, via_current, shapes, coverage]
    assert report.SUITES[-1][1] is None
    seen = []

    def fake_collect(suites=None):
        seen.append(suites)
        return {}

    monkeypatch.setattr(report, "collect", fake_collect)
    args = cli._build_parser().parse_args(["validate"])
    assert cli.do_validate(args) == 0
    assert seen == [report.SUITES]


@pytest.mark.parametrize("case", [via_current.via_through_three_layers])
def test_one_real_case_through_the_command(monkeypatch, capsys, case):
    """One real solve end to end, kept small for speed."""
    monkeypatch.setattr(
        report, "SUITES",
        ((types.SimpleNamespace(CASES=(case,)), 0.15),))
    assert cli.main(["validate"]) == 0
    out = capsys.readouterr().out
    assert "| Via through three layers, upper hop |" in out
    assert out.rstrip().splitlines()[-1].startswith(
        "4 checks, 0 outside their pass mark")
