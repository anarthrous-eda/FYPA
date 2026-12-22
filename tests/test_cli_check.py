"""Numerical reports can omit viewer work without changing electrical results."""
from __future__ import annotations

import ctypes
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from fypa import altium_geometry, cli, setup_sidecar
from fypa.altium import loader
from pdnsolver import solver


BOARD = "ExampleDesigns/KiCad_Sandbox/KiCad_Sandbox.kicad_pcb"


@pytest.fixture(autouse=True)
def _self_check_every_solve(monkeypatch):
    """These tests compare a report from a reused mesh with one from a fresh
    solve, field by field. By default the first skips the solve self-check
    (tests/test_selfcheck_mode.py), so run it on both."""
    monkeypatch.delenv("FYPA_SELFCHECK", raising=False)
    monkeypatch.setenv("FYPA_SELFCHECK_MODE", "always")


@pytest.fixture(autouse=True)
def _one_solver_thread():
    """These tests ask for the same figures to the last digit from two
    solves. With several threads PARDISO adds up in an order that varies, and
    the 14th digit with it (seen on this board, not on every mesh), so solve
    on one."""
    if solver._pypardiso is None:
        yield
        return
    solver._configure_mkl_threads()     # else the first solve sets its own
    mkl = solver._pypardiso.ps.libmkl
    before = mkl.MKL_Get_Max_Threads()
    mkl.MKL_Set_Num_Threads(ctypes.c_int(1))
    try:
        yield
    finally:
        mkl.MKL_Set_Num_Threads(ctypes.c_int(before))


def _without_time(text):
    report = json.loads(text)
    report.pop("generated")
    return report


@pytest.mark.parametrize("quality", ("standard", "draft", "accurate"))
def test_direct_check_matches_saved_report_and_skips_display(monkeypatch, capsys, tmp_path, quality):
    parser = cli._build_parser()
    saved = tmp_path / "saved.pkl"
    options = ["--quality", quality]
    limits = ["--drop-budget-pct", "0.001", "--via-limit", "0.125", "--fail-on", "warn"]
    assert cli.do_solve(parser.parse_args(["solve", BOARD, str(saved), *options])) == 0
    solution, md = cli._load_solution_pickle(saved)
    assert solution.sensitivity and md["all_copper"] and md["primitives"]
    capsys.readouterr()
    result = cli.do_report(parser.parse_args(["report", str(saved), "--json", *limits]))
    expected = _without_time(capsys.readouterr().out)
    assert expected["solve_quality"] == quality

    def unexpected(*args, **kwargs):
        pytest.fail("viewer or sensitivity work in a numerical check")

    monkeypatch.setattr(loader, "_viewer_records", unexpected)
    monkeypatch.setattr(cli, "_dump_solution_pickle", unexpected)
    monkeypatch.setattr(solver, "_solve_transposed_multi", unexpected)
    original = altium_geometry._build_net_layer_buckets
    groups = []

    def capture(*args, **kwargs):
        groups.append(kwargs)
        return original(*args, **kwargs)

    monkeypatch.setattr(altium_geometry, "_build_net_layer_buckets", capture)
    check = parser.parse_args(["check", BOARD, *options, *limits])
    assert cli.do_solve(check) == result
    output = capsys.readouterr()
    assert _without_time(output.out) == expected
    assert ("indicative only" in output.err) == (quality == "draft")
    assert groups and all(g.get("only_nets") for g in groups)


@pytest.mark.parametrize("local", (False, True))
def test_check_reports_solved_temperature_and_preserves_spreading(monkeypatch, local):
    from fypa.report import build_report
    from fypa.report.html import _sec_thermal

    parser = cli._build_parser()
    calls = []
    build = loader.build_board_thermal_model

    def capture(loaded, problem, layers, heat_transfer, **kwargs):
        calls.append(len(layers))
        return build(loaded, problem, layers, heat_transfer, **kwargs)

    monkeypatch.setattr(loader, "build_board_thermal_model", capture)
    args = parser.parse_args(["check", BOARD, "--electrothermal", "--heat-transfer", "40"])
    args.thermal_local = local
    solution, md = cli._solve_loaded(loader.load_project(Path(BOARD)), args)
    if local:
        assert not calls
    else:
        assert calls and calls[0] > 0
    assert md["thermal_config"]["spreading"] is not local
    assert solution.solver_info["thermal_iterations"] > 0
    assert md["thermal_config"]["enabled"]
    assert md["thermal_config"]["heat_transfer_w_per_m2k"] == 40.0
    assert not solution.sensitivity and "all_copper" not in md
    peak = max(s.max_temperature_rise_c for s in solution.layer_solutions
               if s.max_temperature_rise_c is not None)
    assert peak > 0
    assert peak == solution.solver_info["max_temperature_rise_c"]
    report = build_report(solution, md, render_figures=False, topology=False)
    findings = {f.code for f in report.design_findings}
    assert ("thermal" in findings) == (not solution.solver_info["thermal_converged"])
    assert ("thermal-clamp" in findings) == solution.solver_info["thermal_clamped"]
    measured = [r for r in report.rails if r.max_temp_rise_c is not None]
    assert measured
    expected = "local cooling" if local else "board heat spreading"
    for rail in measured:
        assert 0 <= rail.max_temp_rise_c <= peak
        assert expected in rail.thermal_note
        assert "percentile" not in _sec_thermal(rail, report)
        assert rail.max_temp_rise_c in [
            s.max_temperature_rise_c for s in solution.layer_solutions
        ]


def test_explicit_saved_setup_stops_on_missing_or_unresolved_inputs(monkeypatch, capsys):
    args = cli._build_parser().parse_args(["check", BOARD, "--saved-setup"])
    monkeypatch.setattr(setup_sidecar, "load_setup", lambda *a, **kw: None)
    assert cli.do_solve(args) == 2
    assert "No saved" in capsys.readouterr().err
    monkeypatch.setattr(setup_sidecar, "load_setup",
                        lambda *a, **kw: SimpleNamespace(is_empty=lambda: False))
    monkeypatch.setattr(setup_sidecar, "match_saved",
                        lambda *a: SimpleNamespace(held=[object()], applied=[]))
    assert cli.do_solve(args) == 2
    captured = capsys.readouterr()
    assert not captured.out
    assert "needs review" in captured.err


def test_saved_setup_stops_on_an_unresolved_copper_name(monkeypatch):
    from fypa import editor_directives

    loaded = loader.load_project(Path(BOARD))
    monkeypatch.setattr(setup_sidecar, "load_setup",
                        lambda *a, **kw: SimpleNamespace(is_empty=lambda: False, path="test"))
    monkeypatch.setattr(setup_sidecar, "match_saved", lambda *a: SimpleNamespace(
        held=[], applied=[], superseded=[], copper_names=[object()]))
    monkeypatch.setattr(editor_directives, "apply_copper_names",
                        lambda *a: ["copper anchor missing"])
    with pytest.raises(ValueError, match="copper anchor missing"):
        cli._restore_cli_setup(loaded)


def test_check_flags_thermal_limit_in_json():
    from fypa.report import build_report, report_to_json

    args = cli._build_parser().parse_args(["check", BOARD])
    solution, md = cli._solve_loaded(loader.load_project(Path(BOARD)), args)
    solution.solver_info.update(thermal_iterations=2, thermal_converged=False, thermal_clamped=True)
    report = build_report(solution, md, render_figures=False, topology=False)
    findings = json.loads(report_to_json(report))["design_findings"]
    assert {"thermal", "thermal-clamp"} <= {f["code"] for f in findings if f["severity"] == "WARN"}


@pytest.mark.parametrize("contents", (
    "{",
    '{"kind":"fypa-setup","copper_names":[null]}',
    '{"kind":"fypa-setup","directives":[{"role":"SINK"},false]}',
    '{"kind":"fypa-setup","held":"invalid"}',
    '{"kind":"unrelated","directives":[]}',
))
def test_check_never_substitutes_older_setup_for_damaged_sidecar(
        tmp_path, monkeypatch, capsys, contents):
    local = tmp_path / "board.fypa-setup.json"
    old = tmp_path / "cached.json"
    local.write_text(contents, encoding="utf-8")
    old.write_text(json.dumps({
        "kind": "fypa-setup",
        "directives": [{"kind": "component", "role": "SINK", "designator": "U1"}],
    }), encoding="utf-8")
    monkeypatch.setattr(setup_sidecar, "sidecar_path", lambda *a: local)
    monkeypatch.setattr(setup_sidecar, "fallback_path", lambda *a: old)
    args = cli._build_parser().parse_args(["check", BOARD, "--saved-setup"])
    assert cli.do_solve(args) == 2
    captured = capsys.readouterr()
    assert not captured.out
    assert "Cannot use saved setup" in captured.err and local.name in captured.err
    if contents == "{":
        # The GUI may still recover after ignoring a file it cannot read.
        assert setup_sidecar.load_setup(Path(BOARD), None).path == old


def test_saved_setup_applies_names_before_directives_on_a_private_copy(monkeypatch):
    from fypa import editor_directives

    original = loader.load_project(Path(BOARD))
    calls = []

    def trace(loaded, entries):
        assert loaded is not original and loaded.annotations is not original.annotations
        calls.extend(entries)
        return []

    def read(*a, strict=False):
        assert strict
        return SimpleNamespace(is_empty=lambda: False, path="test")

    monkeypatch.setattr(setup_sidecar, "load_setup", read)
    monkeypatch.setattr(setup_sidecar, "match_saved", lambda *a: SimpleNamespace(
        held=[], applied=["directive"], superseded=[], copper_names=["name"]))
    monkeypatch.setattr(editor_directives, "stranded_ideal_sinks", lambda *a: {})
    monkeypatch.setattr(editor_directives, "apply_copper_names", trace)
    monkeypatch.setattr(editor_directives, "apply_editor_directives", trace)
    restored = cli._restore_cli_setup(original)
    assert restored is not original and calls == ["name", "directive"]


def test_check_file_matches_stdout_and_preserves_status_without_console(monkeypatch, tmp_path, capsys):
    parser = cli._build_parser()
    args = ["check", BOARD, "--drop-budget-pct", "0.0001", "--fail-on", "fail"]
    expected = cli.do_solve(parser.parse_args(args))
    assert expected == 1
    console = _without_time(capsys.readouterr().out)
    dest = tmp_path / "reports" / "Check 2.json"
    with monkeypatch.context() as patch:
        patch.setattr(cli.sys, "stdout", None)
        assert cli.do_solve(parser.parse_args(args)) == 2
        assert cli.do_solve(parser.parse_args([*args, "-o", str(dest)])) == expected
    assert _without_time(dest.read_text(encoding="utf-8")) == console
    assert list(dest.parent.iterdir()) == [dest]
    assert not capsys.readouterr().out


def test_check_file_cannot_replace_design_inputs(monkeypatch, tmp_path):
    parser = cli._build_parser()

    def unexpected(*args, **kwargs):
        pytest.fail("input/output collision should be rejected up front")

    monkeypatch.setattr(cli, "load_project", unexpected)
    tree = tmp_path / "inputs.json"
    for name in ("design.PcbDoc", "power.pdn.json", "input.fypa-setup.json", tree.name):
        dest = tmp_path / name
        dest.write_bytes(b"preserved")
        args = ["check", BOARD, "--output", str(dest), "--pdn-json", str(tree)]
        assert cli.do_solve(parser.parse_args(args)) == 2
        assert dest.read_bytes() == b"preserved"


@pytest.mark.parametrize("invalid", [
    {"single_net": "false"}, {"p_pins": "10"}, {"sense_des": ["A", 2]},
    {"n_pins": [None]}, {"current": float("nan")}, {"current": True},
    {"kind": "free", "anchor_xy": "45"}, {"kind": "free", "anchor_xy": [1, 2], "layer_id": 1.5},
])
def test_strict_setup_never_coerces_ambiguous_values(invalid, tmp_path, monkeypatch):
    local = tmp_path / "board.fypa-setup.json"
    monkeypatch.setattr(setup_sidecar, "sidecar_path", lambda *a: local)
    command = {"kind": "component", "role": "SINK", "designator": "U1", "current": 2.0,
               "p_net": "VDD", "p_pins": ["10"], "single_net": False}
    doc = {"kind": "fypa-setup", "directives": [command]}
    local.write_text(json.dumps(doc), encoding="utf-8")
    saved = setup_sidecar.load_setup(Path(BOARD), None, strict=True)
    assert saved is not None
    assert saved.directives[0].p_pins == ["10"] and not saved.directives[0].single_net
    command.update(invalid)
    local.write_text(json.dumps(doc), encoding="utf-8")
    with pytest.raises(ValueError, match="Cannot use saved setup"):
        setup_sidecar.load_setup(Path(BOARD), None, strict=True)


def test_check_protects_user_setup_and_rejects_unreadable_local(tmp_path, monkeypatch, capsys):
    local = tmp_path / "board.fypa-setup.json"
    cache = tmp_path / "setup.json"
    saved = '{"kind":"fypa-setup","directives":[]}'
    cache.write_text(saved, encoding="utf-8")
    monkeypatch.setattr(setup_sidecar, "sidecar_path", lambda *a: local)
    monkeypatch.setattr(setup_sidecar, "fallback_path", lambda *a: cache)
    args = cli._build_parser().parse_args(["check", BOARD, "-o", str(cache)])
    assert cli.do_solve(args) == 2
    assert "separate from the saved setup" in capsys.readouterr().err
    assert cache.read_text(encoding="utf-8") == saved
    local.mkdir()
    with pytest.raises(ValueError, match="expected a readable setup file"):
        setup_sidecar.load_setup(Path(BOARD), None, strict=True)
    assert setup_sidecar.load_setup(Path(BOARD), None).path == cache


@pytest.mark.parametrize("option, message", [
    ("--variant", "Unknown assembly variant"),
    ("--pdn-json", "Cannot apply power tree"),
])
def test_check_requires_the_requested_input(option, message, tmp_path, capsys):
    args = cli._build_parser().parse_args(["check", BOARD, option, str(tmp_path / "missing")])
    assert cli.do_solve(args) == 2
    output = capsys.readouterr()
    assert not output.out and message in output.err


def _loads(report):
    return [v["current_a"] for rail in report["rails"] for v in rail["loads"]]


def test_check_multiple_loads_keep_one_geometry_and_independent_currents(
        monkeypatch, tmp_path, capsys):
    parser = cli._build_parser()
    calls = []
    original = loader.build_per_net_geometry_layers_split

    def count(*args, **kwargs):
        calls.append(kwargs)
        return original(*args, **kwargs)

    monkeypatch.setattr(loader, "build_per_net_geometry_layers_split", count)
    out = tmp_path / "sweep.json"
    options = ["--drop-budget-pct", "0.4", "--fail-on", "fail"]
    factors = [1.25, 0.75, 1, 0.75]
    flags = [v for x in factors for v in ["--load-scale", str(x)]]
    args = parser.parse_args(["check", BOARD, *options, *flags, "--output", str(out)])
    assert cli.do_solve(args) == 1  # An earlier fail remains visible after the last case.
    assert not capsys.readouterr().out
    assert len(calls) == 1 and calls[0]["include_inactive"] is False
    cases = json.loads(out.read_text(encoding="utf-8"))["cases"]
    assert [r["load_scale"] for r in cases] == factors
    assert all(r["solve_quality"] == "standard" and r["scaled_sinks"] == 1 for r in cases)
    assert cases[0]["verdict"]["severity"] == "FAIL"
    assert cases[-1]["verdict"]["severity"] != "FAIL"
    nominal = _loads(cases[2])
    assert len(nominal) == 1 and nominal[0] > 0
    for factor, case in zip(factors, cases, strict=True):
        assert _loads(case) == pytest.approx([factor * nominal[0]])
        solver.free_pardiso_cache()
        solver.free_mesh_assembly_cache()
        args = parser.parse_args(["check", BOARD, *options, "--load-scale", str(factor)])
        assert cli.do_solve(args) == int(case["verdict"]["severity"] == "FAIL")
        case.pop("generated")
        assert _without_time(capsys.readouterr().out) == case


def test_sweep_preserves_display_quality_and_original_directives(monkeypatch, capsys):
    from dataclasses import replace

    from fypa.altium.annotations import SinkSpec

    board = loader.load_project(Path(BOARD))
    sink = next(d for d in board.annotations.directives if isinstance(d, SinkSpec))
    skipped = replace(sink, solve_excluded=True)
    board.annotations.directives.append(skipped)
    for scale in (2, 0, 0.5):
        result, count = loader.scaled_current_sinks(board, scale)
        assert count == 1 and result.extracted is board.extracted
        assert result.annotations is not board.annotations
        assert result.annotations.directives[-1] is skipped
        assert sink in board.annotations.directives
        other = next(d for d in result.annotations.directives if isinstance(d, SinkSpec))
        assert other.current == sink.current * scale
    board.annotations.directives.pop()
    before = list(board.annotations.directives)
    monkeypatch.setattr(cli, "load_project", lambda *a, **kw: board)
    args = cli._build_parser().parse_args(
        ["check", BOARD, "--quality", "draft", "--load-scale", "1", "--load-scale", "0.9"])
    assert cli.do_solve(args) == 0
    captured = capsys.readouterr()
    assert captured.err.count("indicative only") == 1
    for case in json.loads(captured.out)["cases"]:
        assert case["solve_quality"] == "draft" and "indicative" in case["quality_note"]
    assert board.annotations.directives == before


@pytest.mark.parametrize("scale", ("-0.5", "inf", "nan"))
def test_invalid_load_factor_stops_without_partial_output(monkeypatch, tmp_path, scale):
    out = tmp_path / "data.json"
    out.write_bytes(b"prior")

    def fail(*args, **kwargs):
        pytest.fail("Solver should not run")

    monkeypatch.setattr(cli, "load_project", fail)
    monkeypatch.setattr(cli, "_solve_case", fail)
    args = cli._build_parser().parse_args(
        ["check", BOARD, "-o", str(out), "--load-scale", "1", "--load-scale", scale])
    assert cli.do_solve(args) == 2
    assert out.read_bytes() == b"prior"


def test_sweep_does_not_publish_a_partial_mesh_failure(tmp_path, monkeypatch):
    out = tmp_path / "data.json"
    out.write_bytes(b"prior")
    run = cli._solve_case

    def fail_second(loaded, args, previous_layers):
        if previous_layers is not None:
            return None, {"mesh_failed": True}, None
        return run(loaded, args, previous_layers)

    monkeypatch.setattr(cli, "_solve_case", fail_second)
    args = cli._build_parser().parse_args(
        ["check", BOARD, "-o", str(out), "--load-scale", "1.05", "--load-scale", "1.1"])
    assert cli.do_solve(args) == 1
    assert out.read_bytes() == b"prior"


def test_scaling_requires_an_active_load_and_finite_currents():
    from dataclasses import replace

    from fypa.altium.annotations import SinkSpec

    board = loader.load_project(Path(BOARD))
    sink = next(d for d in board.annotations.directives if isinstance(d, SinkSpec))
    for factor in (-1, float("nan"), float("inf")):
        with pytest.raises(ValueError, match="nonnegative finite"):
            loader.scaled_current_sinks(board, factor)
    board.annotations.directives[:] = [replace(sink, current=1e308)]
    with pytest.raises(ValueError, match="current must be finite"):
        loader.scaled_current_sinks(board, 2.0)
    assert board.annotations.directives[0].current == 1e308
    board.annotations.directives[:] = [replace(sink, solve_excluded=True)]
    with pytest.raises(ValueError, match="No active SINK"):
        loader.scaled_current_sinks(board, 1.0)



def test_solve_and_check_use_the_extract_caches(monkeypatch, tmp_path):
    seen = []

    def capture(*args, **kwargs):
        seen.append(kwargs)
        raise RuntimeError("stop after the load arguments")

    monkeypatch.setattr(cli, "load_project", capture)
    project = Path("ExampleDesigns/Sandbox/Sandbox.PrjPcb")
    parser = cli._build_parser()
    for argv in (["check", str(project)], ["check", str(project), "--no-cache"],
                 ["solve", str(project), str(tmp_path / "out.pkl")]):
        with pytest.raises(RuntimeError, match="stop after"):
            cli.do_solve(parser.parse_args(argv))
    folder = cli._project_cache_dir(project, project.with_suffix(".PcbDoc").resolve())
    assert [k["cache_dir"] for k in seen] == [folder] * 3
    assert [k["read_cache"] for k in seen] == [True, False, True]
    # KiCad designs are read without the Altium extract caches.
    assert cli._extract_cache_dir(Path(BOARD), None) is None
