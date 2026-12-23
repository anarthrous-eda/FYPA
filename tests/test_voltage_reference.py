"""The Board hover, the Results bar and the Nodes tab read the same voltage.

"Reference to source return" shifts each net's Voltage heatmap to its own
source's return pin. The Results bar and the Nodes tab used to stay on the
global 0 V point, so one pin read two voltages.
"""
from __future__ import annotations

import numpy as np
import pytest

from fypa.solution_sampling import SolutionSampler, compute_node_rows

# The source return sits 0.5 mV above the global 0 V point.
RETURN_V = 0.0005


def _pin(net, x, layer_id):
    return {"net": net, "x_mm": x, "y_mm": 20.0, "layer_id": layer_id, "pad": "1",
            "component": "J1" if x < 25 else "J2"}


def _result(load_v=0.9):
    """A 1 V source at x = 5 on VCC (Top) / GND (Bottom), a load at x = 45."""
    from shapely.geometry import Polygon
    from fypa.lean_solution import LeanLayer, LeanLayerSolution, LeanProblem, LeanSolution

    xy = np.array([[0., 0.], [50., 0.], [50., 40.], [0., 40.], [5., 20.], [45., 20.]])
    tris = np.array([[0, 1, 4], [1, 5, 4], [1, 2, 5], [2, 3, 5], [3, 4, 5], [3, 0, 4]], np.int32)

    def solved(source, load):
        return LeanLayerSolution(
            [xy], [tris], [np.array([source, load, load, source, source, load])],
            [np.ones(len(tris))])

    solution = LeanSolution(
        LeanProblem([LeanLayer("Top|VCC", 10., Polygon(xy[:4]), 1),
                     LeanLayer("Bottom|GND", 10., Polygon(xy[:4]), 32)]),
        [solved(1. + RETURN_V, load_v + RETURN_V), solved(RETURN_V, .002)], {})

    def directive(role, designator, x, **extra):
        return {"role": role, "designator": designator, "label": designator, "value": 1.,
                "terminals": {"P": {"requested_net": "VCC", "pins": [_pin("VCC", x, 1)]},
                              "N": {"requested_net": "GND", "pins": [_pin("GND", x, 32)]}},
                **extra}

    meta = {"directives": [directive("SOURCE", "J1", 5.),
                           # Passes on the absolute voltage alone.
                           directive("SINK", "J2", 45., min_voltage=.9002)],
            "stackup": [{"name": name, "layer_id": lid, "copper_thickness_mm": .035,
                         "copper_thickness_mil": 1.378, "copper_thickness_oz": 1.,
                         "sheet_conductance_S": 10., "sheet_resistance_milliohm_per_sq": 100.}
                        for name, lid in (("Top", 1), ("Bottom", 32))]}
    return solution, meta


def _load(rows, net="VCC"):
    return next(r for r in rows if r["designator"] == "J2" and r["net"] == net)


def test_offsets_move_voltages_and_margins_but_not_the_drop():
    sampler = SolutionSampler(*_result())
    members = {"VCC": ["VCC"], "GND": ["GND"]}
    plain = compute_node_rows(sampler, members)
    shifted = compute_node_rows(sampler, members, {"VCC": RETURN_V})
    a, b = _load(plain), _load(shifted)
    assert a["voltage"] == pytest.approx(.9005)
    assert b["voltage"] == pytest.approx(.9)
    assert a["drop"] == b["drop"] == pytest.approx(-.1)
    assert (a["status"], b["status"]) == ("PASS", "FAIL")
    for row in (a, b):
        assert row["margin"] == pytest.approx(row["voltage"] - .9002)
    # A net with no source of its own (GND) stays where it was.
    assert _load(plain, "GND") == _load(shifted, "GND")


def test_offsets_do_not_leak_into_the_drop_between_two_nets_of_a_rail():
    """Only the net a SOURCE sits on has an offset, so a rail's nets can
    differ. The drop is still the solved difference."""
    sampler = SolutionSampler(*_result())
    rail = {"VCC": ["VCC", "GND"]}
    plain = compute_node_rows(sampler, rail)
    shifted = compute_node_rows(sampler, rail, {"VCC": RETURN_V})
    assert [r["drop"] for r in plain] == [r["drop"] for r in shifted]


@pytest.fixture
def window(monkeypatch):
    pytest.importorskip("PySide6")
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    monkeypatch.setenv("FYPA_COPPER_BACKGROUND", "0")
    from PySide6.QtCore import QCoreApplication, QEvent
    from PySide6.QtWidgets import QApplication
    from fypa.viewer import prefs
    from fypa.viewer.window import PdnViewer

    app = QApplication.instance() or QApplication([])
    monkeypatch.setattr(prefs, "view_option", lambda name, default=False: default)
    monkeypatch.setattr(prefs, "save_view_option", lambda *args: None)
    solution, meta = _result()
    w = PdnViewer(solution, metadata=meta)
    w._solve_stale = False
    w._render()
    try:
        yield w
    finally:
        app.processEvents()
        app.removeEventFilter(w)
        w.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)


def _pick_load(w):
    results = w._canvas.results
    i = next(i for i, r in enumerate(results.rows)
             if r["label"] == "J2" and r["net"] == "VCC")
    results.choice.setCurrentIndex(i)
    return results


def _table_voltage(w):
    cols = [c[0] for c in w._NODES_TABLE_COLUMNS]
    t = w.nodes_table
    for r in range(t.rowCount()):
        if (t.item(r, cols.index("Designator")).text() == "J2"
                and t.item(r, cols.index("Net")).text() == "VCC"):
            return float(t.item(r, cols.index("Voltage (V)")).text())
    raise AssertionError("no J2 row")


def test_hover_results_bar_and_nodes_tab_agree(window):
    w = window
    results = _pick_load(w)
    w.tabs.setCurrentIndex(w._nodes_tab_index)
    # On (the default), off, and back on.
    for on, volts, fails in ((True, .9, 1), (False, .9005, 0), (True, .9, 1)):
        w.src_ref_box.setChecked(on)
        w._render()
        assert w._voltage_at_world(45., 20.) == pytest.approx(volts)
        assert f"{volts:.5g} V  ·  -0.1 V drop" in results.summary.text()
        assert _table_voltage(w) == pytest.approx(volts, abs=1e-6)
        assert w._nodes_warn_count == fails


def test_results_bar_compares_both_scenarios_on_the_same_reference(window, monkeypatch):
    from types import SimpleNamespace

    w = window
    results = _pick_load(w)
    pair = _result(.8)
    earlier = compute_node_rows(SolutionSampler(*pair), w._rail_to_members)
    monkeypatch.setattr(w, "_board_reference_scenario", lambda: None)
    monkeypatch.setattr(w, "_scenario_base_rows", lambda: earlier)
    w._whatif_view = "diff"
    w._scenario_mesh = SimpleNamespace(_source_return_offsets=lambda: {"VCC": RETURN_V})
    try:
        results.describe()
        assert "Base 0.8 V  ·  Scenario 0.9 V  ·  Δ +100 mV" in results.summary.text()
    finally:
        w._whatif_view = "base"
        w._scenario_mesh = None
