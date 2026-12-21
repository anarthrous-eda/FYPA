"""Design report: rules, verdicts, and an end-to-end run on the Sandbox board.

The rule tests build :class:`RailReport` objects by hand, so they pin the
pass / fail logic without a solve. The Sandbox tests solve the example design
once and check the report against numbers that can be read straight off the
solution - the report must agree with the viewer's Nodes / Vias tables, which
share :mod:`fypa.solution_sampling` with it.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from fypa.report import checks
from fypa.report.model import (
    FAIL,
    PASS,
    UNCHECKED,
    WARN,
    DecouplingResult,
    LoadResult,
    RailReport,
    Report,
    ReportSettings,
    ViaResult,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
PRJPCB = REPO_ROOT / "ExampleDesigns" / "Sandbox" / "Sandbox.PrjPcb"


# --- rule tests (no solve) --------------------------------------------------------

def _load(v_load, min_v=None, kind="sink", label="U1"):
    return LoadResult(
        label=label, kind=kind, net="VDD", pin_count=1, current_a=1.0,
        v_load=v_load, drop_v=None if v_load is None else 1.0 - v_load,
        return_drop_v=0.0, min_v=min_v,
        margin_v=None if min_v is None or v_load is None else v_load - min_v,
        status=PASS, worst_pin="U1-1", worst_layer="Top")


def _rail(loads, **kw):
    rail = RailReport(name="VDD", kind="supply", members=["VDD"],
                      nominal_v=1.0, source_label="U9 (source)", load_a=1.0,
                      loads=loads)
    for k, v in kw.items():
        setattr(rail, k, v)
    return rail


def test_load_below_min_v_fails():
    rail = _rail([_load(0.94, min_v=0.95)])
    checks.rail_findings(rail, ReportSettings())
    assert rail.status == FAIL
    assert rail.loads[0].status == FAIL
    assert [f.code for f in rail.findings] == ["below-min-v"]


def test_small_margin_warns_at_the_configured_share_of_nominal():
    # 5 mV margin on a 1 V rail: under 1 % warns, under 0.4 % does not.
    rail = _rail([_load(0.955, min_v=0.95)])
    checks.rail_findings(rail, ReportSettings(margin_warn_pct=1.0))
    assert rail.status == WARN
    rail = _rail([_load(0.955, min_v=0.95)])
    checks.rail_findings(rail, ReportSettings(margin_warn_pct=0.4))
    assert rail.status == PASS


def test_no_limit_is_unchecked_not_a_pass():
    rail = _rail([_load(0.99)])
    checks.rail_findings(rail, ReportSettings())
    # The rail has nothing wrong with it, but its load was never compared
    # against anything - that must be visible, not folded into PASS.
    assert rail.status == PASS
    assert rail.loads[0].status == UNCHECKED
    assert [f.severity for f in rail.findings] == [UNCHECKED]


def test_drop_budget_fails_even_without_min_v():
    rail = _rail([_load(0.96)])
    checks.rail_findings(rail, ReportSettings(drop_budget_pct=3.0))
    assert rail.status == FAIL
    assert any(f.code == "drop-budget" for f in rail.findings)


def test_via_over_limit_fails():
    via = ViaResult(x_mm=1, y_mm=2, net="VDD", span="Top → Bottom",
                    drill_mm=0.2, fill="-", current_a=1.4, delta_v=1e-3,
                    power_w=1e-3, over_limit=True)
    rail = _rail([_load(0.99, min_v=0.9)], vias=[via], vias_over=1,
                 max_via_a=1.4)
    checks.rail_findings(rail, ReportSettings())
    assert rail.status == FAIL
    assert any(f.code == "via-current" for f in rail.findings)


def test_impedance_miss_fails_and_flagged_caps_warn():
    dec = DecouplingResult(analysed=True, target_ohm=0.012, f_max_hz=40e6,
                           meets_target=False, worst_z_ohm=0.021,
                           worst_f_hz=18e6, n_modelled=11, n_under_1nh=4,
                           flagged=[("C17", "single-via", 2.4)])
    rail = _rail([_load(0.99, min_v=0.9)], decoupling=dec)
    checks.rail_findings(rail, ReportSettings())
    codes = {f.code: f.severity for f in rail.findings}
    assert codes == {"impedance": FAIL, "cap-flags": WARN}


def test_decoupling_that_never_ran_raises_no_finding():
    dec = DecouplingResult(analysed=False, reason="Not run.")
    rail = _rail([_load(0.99, min_v=0.9)], decoupling=dec)
    checks.rail_findings(rail, ReportSettings())
    assert rail.findings == []
    dec = DecouplingResult(analysed=False, reason="None found.",
                           flag_missing=True)
    rail = _rail([_load(0.99, min_v=0.9)], decoupling=dec)
    checks.rail_findings(rail, ReportSettings())
    assert [f.code for f in rail.findings] == ["no-impedance"]


def _report(rails, design=()):
    return Report(project_name="P", prjpcb_path="", pcbdoc_path="",
                  generated="", fypa_version="", settings=ReportSettings(),
                  rails=rails, design_findings=list(design))


def test_peak_is_the_mean_over_the_hottest_fixed_area():
    import numpy as np

    from fypa.report.collect import _peak_marker, hottest_area, peak_density
    from fypa.report.model import PEAK_AREA_MM2

    assert PEAK_AREA_MM2 == 0.05
    # 0.02 mm² at 10 and 0.02 mm² at 8 in a pour at 1: the hottest 0.05 mm²
    # is both of them and 0.01 mm² of the pour.
    j = np.array([1.0, 10.0, 8.0, 1.0])
    a = np.array([5.0, 0.02, 0.02, 5.0])
    assert peak_density(j, a) == pytest.approx(
        (10 * 0.02 + 8 * 0.02 + 1 * 0.01) / 0.05)
    idx, counted = hottest_area(j, a)
    assert list(idx[:2]) == [1, 2]
    assert counted.sum() == pytest.approx(PEAK_AREA_MM2)
    # One triangle larger than the area: its own value.
    assert peak_density(np.array([3.0, 7.0]), np.array([1.0, 1.0])) == 7.0
    # Copper smaller than the area: the mean over all of it.
    assert peak_density(np.array([2.0, 4.0]),
                        np.array([0.01, 0.01])) == pytest.approx(3.0)
    assert peak_density(np.array([]), np.array([])) == 0.0
    # A value that is not a number counts as zero.
    assert peak_density(np.array([np.nan, 2.0]), np.array([1.0, 1.0])) == 2.0

    # Refining the mesh without changing the field does not move it: every
    # triangle cut in four, and a large cool pour meshed 16 times finer.
    rng = np.random.default_rng(0)
    j = rng.uniform(0.0, 5.0, 5000)
    a = rng.uniform(1e-4, 1e-2, 5000)
    p = peak_density(j, a)
    assert peak_density(np.repeat(j, 4), np.repeat(a / 4, 4)) == pytest.approx(
        p, rel=1e-12)
    # A 0.05 mm² hot spot at 10 in a pour at 1: refining the pour alone
    # leaves it at 10. The 99.9th percentile by count, which this replaced,
    # falls to the pour's value.
    hot_j, hot_a = np.full(20, 10.0), np.full(20, 0.0025)
    for cut in (1, 16):
        jj = np.r_[hot_j, np.ones(10000 * cut)]
        aa = np.r_[hot_a, np.full(10000 * cut, 0.16 / cut)]
        assert peak_density(jj, aa) == pytest.approx(10.0)
        assert np.percentile(jj, 99.9) == (10.0 if cut == 1 else 1.0)

    # A sliver whose value is round-off holds no area: it moves neither the
    # peak nor the marker.
    j2, a2 = np.r_[j, 1e6], np.r_[a, 1e-28]
    assert peak_density(j2, a2) == pytest.approx(p, rel=1e-9)
    idx, counted = hottest_area(j2, a2)
    assert idx[0] == j.size
    marker = _peak_marker(j2, idx, counted)
    assert marker != j.size and j[marker] > 4.9


def test_peak_audit_zeroes_flat_triangles_and_preserves_the_field():
    import numpy as np

    from fypa.report.collect import _check_peak_density, peak_density

    def part(n, equal):
        tri = np.tile(np.arange(3), (n, 1))
        pot = np.array([3.0, 3.0, 3.0 if equal else 3.1])
        return None, tri, pot

    # A spurious value on a flat face that holds no area cannot move the
    # peak, so the check agrees with it.
    current = np.r_[np.ones(1001), 500.0]
    areas = np.r_[np.full(1001, 0.01), 1e-20]
    p = peak_density(current, areas)
    assert p == pytest.approx(1.0)
    assert _check_peak_density([part(1001, False), part(1, True)], current,
                               areas, p) == pytest.approx(p)
    # A flat face that holds real area does move it: the check gives the
    # peak with that face at zero.
    current = np.r_[np.ones(100), 500.0]
    areas = np.r_[np.full(100, 0.01), 0.02]
    p = peak_density(current, areas)
    assert p == pytest.approx((500 * 0.02 + 1 * 0.03) / 0.05)
    assert _check_peak_density([part(100, False), part(1, True)], current,
                               areas, p) == pytest.approx(1.0)
    # The same face with a real gradient is left alone.
    assert _check_peak_density([part(101, False)], current, areas, p) == p
    assert current[-1] == 500.0


def test_current_density_limit_says_what_the_peak_is():
    from fypa.report.html import render_html
    from fypa.report.model import LayerResult, report_to_json

    def rail_at(peak):
        return _rail([_load(0.99, min_v=0.9)], peak_j_a_per_mm2=peak, layers=[
            LayerResult("Top", ["VDD"], "1 oz", 0.01, peak, (1.0, 2.0), 0.1,
                        1.0)])

    rail = rail_at(9.9)
    checks.rail_findings(rail, ReportSettings(j_limit_a_per_mm2=10.0))
    assert rail.status == PASS
    rail = rail_at(12.0)
    checks.rail_findings(rail, ReportSettings(j_limit_a_per_mm2=10.0))
    assert rail.status == WARN
    (found,) = [f for f in rail.findings if f.code == "current-density"]
    assert "(1.00, 2.00) mm" in found.detail
    assert "mean over the hottest 0.05 mm²" in found.detail
    # The reader of any output is told the peak is not the highest triangle.
    report = _report([rail])
    assert json.loads(report_to_json(report))["peak_j_area_mm2"] == 0.05
    page = render_html(report)
    assert page.count("not the highest triangle") >= 3
    assert "percentile" not in page


@pytest.mark.parametrize("other_peak", [0.2, 0.999, 2.0])
def test_peak_warning_checks_the_whole_rail_without_changing_verdict(other_peak):
    from types import SimpleNamespace

    import numpy as np

    from fypa.report.collect import _Context
    from fypa.report.html import render_html
    from fypa.report.model import design_rows, report_to_json

    def layer(equal, peak):
        return SimpleNamespace(
            vertex_xys=[np.array([[0.0, 0.0], [1.0, 0.0], [0.0, 1.0]])],
            triangles=[np.array([[0, 1, 2]])],
            potentials=[np.array([3.0, 3.0, 3.0 if equal else 3.1])],
            power_densities=[np.array([peak * peak])],
        )

    solution = SimpleNamespace(
        layer_solutions=[layer(True, 1.0), layer(False, other_peak)],
        problem=SimpleNamespace(layers=[SimpleNamespace(conductance=1.0)] * 2))
    sampler = SimpleNamespace(solution=solution,
                              index_by_pair={("Top", "VDD"): 0, ("Bottom", "VDD"): 1})
    ctx = _Context(sampler, {}, [], {}, {"VDD": ["VDD"]}, {}, ReportSettings())
    rail = _rail([])
    report = _report([rail])
    before = report.verdict()
    ctx._copper(rail)
    assert report.verdict() == before
    assert rail.peak_j_a_per_mm2 == max(r.peak_j_a_per_mm2 for r in rail.layers)
    expected = other_peak < 0.99
    assert bool(rail.peak_j_note) is expected
    assert ("Peak current density" in dict(design_rows(report))) is expected
    assert ("Roundoff may inflate" in render_html(report)) is expected
    encoded = json.loads(report_to_json(report))
    assert encoded["rails"][0]["peak_j_note"] == rail.peak_j_note
    top, bottom = encoded["rails"][0]["layers"]
    assert top["checked_peak_j_a_per_mm2"] == 0.0
    assert bottom["checked_peak_j_a_per_mm2"] is None
    report.settings.detail = "all"
    assert "The layer check gives Top 0 A/mm²" in render_html(report)


@pytest.mark.parametrize("loads, severity, headline", [
    ([_load(0.99, min_v=0.9)], PASS, "All 1 rail passed"),
    ([_load(0.99)], UNCHECKED, "1 rail assessed, 1 result not checked "
                               "against a limit"),
    ([_load(0.905, min_v=0.9)], WARN, "1 of 1 rail passed, 1 with warnings"),
    ([_load(0.85, min_v=0.9)], FAIL, "1 of 1 rail failed"),
])
def test_verdict_states_the_outcome_plainly(loads, severity, headline):
    rail = _rail(loads)
    checks.rail_findings(rail, ReportSettings())
    sev, head, _why = _report([rail]).verdict()
    assert (sev, head) == (severity, headline)


def test_settings_round_trip_drops_unknown_values():
    s = ReportSettings.from_dict({"detail": "bogus", "sections": ["dc", "x"],
                                  "via_limit_a": 2.0, "format": "pdf"})
    assert s.detail == "failing"
    assert s.sections == ["dc"]
    assert s.via_limit_a == 2.0
    assert ReportSettings.from_dict(s.to_dict()) == s


# --- end to end on Sandbox ---------------------------------------------------------

@pytest.fixture(scope="module")
def sandbox_solve(tmp_path_factory):
    pytest.importorskip("altium_monkey")
    if not PRJPCB.exists():
        pytest.skip(f"example design not present: {PRJPCB}")
    from fypa.cli import _load_solution_pickle, main

    out = tmp_path_factory.mktemp("report") / "sandbox.pkl"
    assert main(["solve", str(PRJPCB), str(out)]) == 0
    return _load_solution_pickle(out)


@pytest.fixture(scope="module")
def sandbox_report(sandbox_solve):
    from fypa.report import build_report
    solution, metadata = sandbox_solve
    return build_report(solution, metadata, ReportSettings(detail="all"))


def test_sandbox_verdict(sandbox_report):
    # P1V_ARC carries the only PDN_MIN_V (0.95 V) and misses it.
    sev, head, why = sandbox_report.verdict()
    assert sev == FAIL
    assert head == f"1 of {len(sandbox_report.rails)} rails failed"
    assert "P1V_ARC" in why
    assert sandbox_report.rails[0].name == "P1V_ARC"


def test_sandbox_rail_kinds(sandbox_report):
    kinds = {r.name: r.kind for r in sandbox_report.rails}
    assert kinds["GND"] == "return"
    assert kinds["P1V_1W100L"] == "supply"
    assert sandbox_report.rails[-1].kind == "return"


def test_load_voltage_matches_the_solved_pins(sandbox_solve, sandbox_report):
    """V at load = sink P pin minus sink N pin, as the Nodes tab samples them;
    drop = setpoint minus that."""
    from fypa.rail_groups import compute_rail_groups
    from fypa.solution_sampling import SolutionSampler, compute_node_rows

    solution, metadata = sandbox_solve
    _names, members = compute_rail_groups(metadata)
    rows = compute_node_rows(SolutionSampler(solution, metadata), members)
    by_term = {(r["designator"], r["terminal"]): r["voltage"] for r in rows}
    rail = next(r for r in sandbox_report.rails if r.name == "P1V_1W100L")
    (load,) = rail.loads
    expected = by_term[("J2", "P")] - by_term[("J2", "N")]
    assert load.v_load == pytest.approx(expected, abs=1e-12)
    assert load.drop_v == pytest.approx(1.0 - expected, abs=1e-12)
    # 100 squares of ~0.47 mΩ/□ copper at 1 A, plus the return path.
    assert 0.045 < load.drop_v < 0.06
    # Every bit of the rail's loss is on the one layer it's drawn on.
    assert sum(lr.share for lr in rail.layers) == pytest.approx(1.0)


def test_load_results_agree_with_the_full_report(sandbox_solve, sandbox_report):
    """The Topology gauges' light-weight path gives the report's numbers."""
    from fypa.report.collect import load_results

    solution, metadata = sandbox_solve
    quick = {ld.key: ld for ld, _rail in load_results(solution, metadata)}
    full = {ld.key: ld for r in sandbox_report.rails for ld in r.loads}
    assert quick.keys() == full.keys() and "SINK:J2" in quick
    for key, ld in full.items():
        assert quick[key].v_load == ld.v_load
        assert quick[key].limiting_margin_v == ld.limiting_margin_v
    # A sink's port voltage is its voltage at load.
    from fypa.report.collect import topology_results

    _loads, ports = topology_results(solution, metadata)
    assert ports["SINK:J2:P"] == pytest.approx(full["SINK:J2"].v_load)
    assert ports["SOURCE:J1:P"] == pytest.approx(1.0, abs=1e-6)


def test_sandbox_single_via_at_exactly_the_limit_is_not_over(sandbox_report):
    # P1V_VIA pushes its whole 1 A load through one via: at the 1 A limit,
    # not above it.
    rail = next(r for r in sandbox_report.rails if r.name == "P1V_VIA")
    assert rail.max_via_a == pytest.approx(1.0, rel=1e-4)
    assert rail.vias_over == 0


def test_sandbox_writes_html_pdf_and_json(sandbox_report, tmp_path):
    from fypa.report import write_report

    html_path, json_path = write_report(sandbox_report, tmp_path / "r.html",
                                        json_sidecar=True)
    text = html_path.read_text(encoding="utf-8")
    assert "1 of 13 rails failed" in text
    assert 'id="rail-p1v-arc"' in text
    assert "data:image/png;base64," in text

    data = json.loads(json_path.read_text(encoding="utf-8"))
    assert data["verdict"]["severity"] == FAIL
    arc = next(r for r in data["rails"] if r["name"] == "P1V_ARC")
    assert arc["status"] == FAIL and "figures" not in arc

    (pdf_path,) = write_report(sandbox_report, tmp_path / "r.pdf")
    assert pdf_path.read_bytes()[:5] == b"%PDF-"


def test_pdf_diagram_leaves_an_application_widgets_can_be_built_on(tmp_path):
    """The PDF's power-tree diagram needs a Qt application for its text and
    makes one when the process has none. A process keeps its first
    application for life, so it has to be one widgets can be built on: on a
    QGuiApplication the first QWidget ends the process, which is how this
    file followed by any widget test used to die.

    In a child process: "no application yet" cannot be arranged in this one
    once any test has made one, and the fault is a hard exit."""
    pytest.importorskip("PySide6")
    import os
    import subprocess
    import sys
    import textwrap

    script = tmp_path / "repro.py"
    script.write_text(textwrap.dedent("""
        import sys
        sys.path.insert(0, sys.argv[1])
        from PySide6.QtCore import QCoreApplication
        from fypa.report.pdf import _svg_to_png
        assert QCoreApplication.instance() is None
        png = _svg_to_png(
            '<svg xmlns="http://www.w3.org/2000/svg" width="60" height="20">'
            '<text x="2" y="14">3V3</text></svg>')
        assert png and png[:4] == b"\\x89PNG", png
        from PySide6.QtWidgets import QApplication, QSpinBox
        app = QApplication.instance() or QApplication([])
        assert isinstance(app, QApplication), type(app)
        QSpinBox()
        print("widget built")
    """), encoding="utf-8")
    run = subprocess.run(
        [sys.executable, str(script), str(REPO_ROOT)],
        env=dict(os.environ, QT_QPA_PLATFORM="offscreen"),
        capture_output=True, text=True, timeout=120, check=False)
    assert run.returncode == 0, (
        f"exit code {run.returncode & 0xFFFFFFFF:#010x}: {run.stderr[-600:]}")
    assert "widget built" in run.stdout


def test_sandbox_supply_tolerance_adds_the_worst_case(sandbox_solve, tmp_path):
    """A range on a rail's source is applied to the solve at nominal: the
    report, its HTML / PDF and the Nodes rows all shift by the same amount."""
    import copy

    from fypa.rail_groups import compute_rail_groups
    from fypa.report import build_report, write_report
    from fypa.solution_sampling import SolutionSampler, compute_node_rows

    solution, base = sandbox_solve
    metadata = copy.deepcopy(base)
    _names, members = compute_rail_groups(metadata)
    rail_nets = set(members["P1V_1W100L"])

    def on_rail(d, term):
        return any(p.get("net") in rail_nets
                   for p in d["terminals"].get(term, {}).get("pins", []))

    source = next(d for d in metadata["directives"]
                  if d["role"] == "SOURCE" and on_rail(d, "P"))
    sink = next(d for d in metadata["directives"]
                if d["role"] == "SINK" and on_rail(d, "P"))
    source["v_min"], source["v_max"] = 0.97, 1.05      # 1 V, +5 / -3 %
    # ~50 mV of drop: passes 0.93 V at nominal, not with the source 30 mV low.
    sink["min_voltage"], sink["max_voltage"] = 0.93, 1.04

    report = build_report(solution, metadata, ReportSettings(detail="all"),
                          render_figures=False, topology=False)
    rail = next(r for r in report.rails if r.name == "P1V_1W100L")
    (load,) = rail.loads
    assert (rail.source_min_v, rail.source_max_v) == (0.97, 1.05)
    assert load.margin_v > 0                                  # fine at nominal
    assert load.v_low == pytest.approx(load.v_load - 0.03)
    assert load.v_high == pytest.approx(1.05)                 # unloaded rail
    assert load.status == FAIL
    assert {f.code for f in rail.findings} >= {"below-min-v-worst",
                                               "above-max-v"}

    # The Nodes rows agree: same shift, and the pin fails.
    rows = compute_node_rows(SolutionSampler(solution, metadata), members)
    pin = next(r for r in rows if r["role"] == "SINK" and r["terminal"] == "P"
               and r["net"] in rail_nets)
    assert pin["voltage_low"] == pytest.approx(pin["voltage"] - 0.03)
    assert pin["voltage_high"] == pytest.approx(1.05)
    assert pin["status"] == "FAIL" and pin["margin"] < 0 < pin["margin_typical"]

    (html_path,) = write_report(report, tmp_path / "t.html")
    text = html_path.read_text(encoding="utf-8")
    assert "Worst case" in text and "fails in the worst case" in text
    (pdf_path,) = write_report(report, tmp_path / "t.pdf")
    assert pdf_path.read_bytes()[:5] == b"%PDF-"


def test_cli_report_fail_on(sandbox_solve, tmp_path):
    import pickle

    from fypa.cli import main

    solution, metadata = sandbox_solve
    pkl = tmp_path / "s.pkl"
    with open(pkl, "wb") as f:
        pickle.dump({"solution": solution, "metadata": metadata}, f)
    out = tmp_path / "r.html"
    assert main(["report", str(pkl), str(out), "--detail", "summary"]) == 0
    assert out.exists()
    assert main(["report", str(pkl), str(out), "--detail", "summary",
                 "--fail-on", "fail"]) == 1


def test_cli_report_json_to_stdout(sandbox_solve, tmp_path, capsys):
    import pickle

    from fypa.cli import main

    solution, metadata = sandbox_solve
    pkl = tmp_path / "s.pkl"
    with open(pkl, "wb") as f:
        pickle.dump({"solution": solution, "metadata": metadata}, f)

    assert main(["report", str(pkl), str(tmp_path / "r.html"), "--json"]) == 0
    sidecar = json.loads((tmp_path / "r.json").read_text(encoding="utf-8"))
    before = set(tmp_path.iterdir())
    capsys.readouterr()

    # stdout is one JSON document, with the numbers the report's file has.
    assert main(["report", str(pkl), "--json"]) == 0
    printed = json.loads(capsys.readouterr().out)
    for doc in (printed, sidecar):
        doc.pop("generated")
        for rail in doc["rails"]:
            rail.pop("captions")    # of the figures, which stdout leaves out
    assert printed == sidecar
    assert set(tmp_path.iterdir()) == before

    # --fail-on still sets the exit status, and the JSON is still printed.
    assert main(["report", str(pkl), "--json", "--fail-on", "fail"]) == 1
    assert json.loads(capsys.readouterr().out)["verdict"]["severity"] == FAIL


@pytest.mark.parametrize("extra", [[], ["--json", "--format", "pdf"]])
def test_cli_report_without_a_file_needs_json_alone(extra, tmp_path, capsys):
    from fypa.cli import main

    assert main(["report", str(tmp_path / "s.pkl"), *extra]) == 2
    out = capsys.readouterr()
    assert out.out == "" and out.err


# --- viewer adapter: capacitor / impedance rows → DecouplingResult -------------------

def test_viewer_decoupling_maps_cap_rows_and_impedance():
    """The Capacitors / Impedance tab data becomes one DecouplingResult per
    rail: a single 100 nF cap can't hold a 1 mΩ target, so it misses."""
    import types

    from fypa.caploop.impedance import (
        CapBranch,
        RailTarget,
        VrmModel,
        log_freqs,
        rail_impedance,
    )
    from fypa.viewer.report_export import _ReportExportMixin

    rows = [
        {"rail": "VDD", "designator": "C1", "capacitance_f": 100e-9,
         "package": "0402", "l1_nh": 0.8, "l2_nh": None, "l3_nh": None,
         "flags": [], "included": True},
        {"rail": "VDD", "designator": "C2", "capacitance_f": 10e-6,
         "package": "0805", "l1_nh": 2.6, "l2_nh": None, "l3_nh": None,
         "flags": ["long-escape"], "included": True},
        {"rail": "VDD", "designator": "C3", "capacitance_f": 1e-6,
         "package": "0603", "l1_nh": 0.5, "l2_nh": None, "l3_nh": None,
         "flags": [], "included": False},
    ]

    def impedance(rail):
        branches = [CapBranch("C1", 100e-9, 0.02, 0.3e-9, 0.8e-9),
                    CapBranch("C2", 10e-6, 0.005, 0.5e-9, 2.6e-9)]
        target = RailTarget(rail, 1.0, ripple_pct=0.1,
                            transient_current_a=1.0, f_max_hz=40e6)
        return rail_impedance(rail, log_freqs(), branches, target,
                              VrmModel(), 0.0, [("C9", "no value")])

    fake = types.SimpleNamespace(
        _caps_rows_cache=rows, _caploop_rollup={},
        _impedance_rails=lambda: ["VDD"],
        _compute_rail_impedance=impedance,
        _cap_l_best_nh=lambda r: r["l3_nh"] or r["l2_nh"] or r["l1_nh"],
        _cap_row_is_warn=lambda r: bool(r["flags"]) or r["l1_nh"] >= 2.0,
    )
    results, note = _ReportExportMixin._report_decoupling(fake)
    assert note == ""
    dec = results["VDD"]
    assert dec.analysed and dec.meets_target is False
    assert dec.target_ohm == pytest.approx(1e-3)
    assert dec.worst_z_ohm > dec.target_ohm and dec.worst_f_hz <= 40e6
    assert (dec.n_caps, dec.n_modelled, dec.n_under_1nh) == (3, 2, 1)
    assert [d for d, _why, _l in dec.flagged] == ["C2"]
    assert dec.skipped == [("C9", "no value")]
    assert [c["tier"] for c in dec.cap_rows] == ["Tier 1", "Tier 1",
                                                 "excluded"]
    assert dec.z_png and dec.z_png[:4] == b"\x89PNG"
    assert "Tier 1" in dec.tier_note


def test_viewer_decoupling_without_caps_passes_the_reason_on():
    import types

    from fypa.viewer.report_export import _ReportExportMixin

    fake = types.SimpleNamespace(
        _caps_rows_cache=[],
        _caps_empty_reason="Gerber imports carry no component data.")
    assert _ReportExportMixin._report_decoupling(fake) == (
        None, "Gerber imports carry no component data.")
