"""Heat for FYTA (``.fyheat``): the part rows agree with the report, the
copper heat keeps its watts, and the file is laid out as FYTA reads it."""
from __future__ import annotations

import csv
import io
import json
import zipfile
from pathlib import Path

import numpy as np
import pytest

from fypa.fyta_export import (
    COLUMNS,
    CopperHeat,
    HeatExport,
    PartRow,
    copper_heat,
    part_rows,
)
from fypa.report.collect import _Context
from fypa.report.model import RailReport, ReportSettings

REPO_ROOT = Path(__file__).resolve().parent.parent
PRJPCB = REPO_ROOT / "ExampleDesigns" / "Sandbox" / "Sandbox.PrjPcb"


# --- a hand-built design: a supply, a two-channel regulator, loads, a resistor, a diode

def _pins(net: str) -> dict:
    return {"pins": [{"net": net, "pad": "1"}]}


def _ctx():
    directives = [
        {"role": "SOURCE", "designator": "J1", "value": 12.0,
         "terminals": {"P": _pins("VIN"), "N": _pins("GND")}},
        {"role": "REGULATOR", "designator": "U1", "label": "U1#1", "value": 3.3,
         "gain": 0.3, "quiescent_current": 0.002,
         "switch_path_legs": [{"designator": "Q1", "kind": "ls_out", "coeff": 0.7,
                               "resistance_ohm": 0.01}],
         "terminals": {"IN_P": _pins("VIN"), "IN_N": _pins("GND"),
                       "OUT_P": _pins("V3V3"), "OUT_N": _pins("GND")}},
        {"role": "REGULATOR", "designator": "U1", "label": "U1#2", "value": 1.8,
         "gain": 0.17,
         "terminals": {"IN_P": _pins("VIN"), "IN_N": _pins("GND"),
                       "OUT_P": _pins("V1V8"), "OUT_N": _pins("GND")}},
        {"role": "SINK", "designator": "U2", "value": 1.5,
         "terminals": {"P": _pins("V3V3"), "N": _pins("GND")}},
        {"role": "SINK", "designator": "U3", "value": 0.4,
         "terminals": {"P": _pins("V1V8"), "N": _pins("GND")}},
        {"role": "RESISTOR", "designator": "R1", "value": 0.02,
         "terminals": {"P": _pins("V3V3"), "N": _pins("V3V3F")}},
        {"role": "RESISTOR", "designator": "D1", "value": 0.05, "forward_v": 0.4,
         "terminals": {"P": _pins("VIN"), "N": _pins("VINP")}},
        {"role": "RESISTOR", "designator": "R9", "value": 1e9, "is_open": True,
         "terminals": {"P": _pins("VIN"), "N": _pins("GND")}},
    ]
    volts = {
        (0, "P"): 12.0, (0, "N"): 0.0,
        (1, "IN_P"): 11.95, (1, "IN_N"): 0.01, (1, "OUT_P"): 3.31, (1, "OUT_N"): 0.01,
        (2, "IN_P"): 11.94, (2, "IN_N"): 0.01, (2, "OUT_P"): 1.80, (2, "OUT_N"): 0.0,
        (3, "P"): 3.25, (3, "N"): 0.02,
        (4, "P"): 1.78, (4, "N"): 0.01,
        (5, "P"): 3.28, (5, "N"): 3.27,
        (6, "P"): 11.95, (6, "N"): 11.50,
        (7, "P"): 12.0, (7, "N"): 0.0,
    }
    pin_v = {k: [({"net": "x"}, v)] for k, v in volts.items()}
    nets = ["VIN", "VINP", "V3V3", "V3V3F", "V1V8", "GND"]
    rail_to_members = {n: [n] for n in nets}
    net_to_rail = {n: n for n in nets}
    return _Context(None, {}, directives, pin_v, rail_to_members, net_to_rail,
                    ReportSettings())


def _by(rows, des):
    return [r for r in rows if r.designator == des]


def test_regulator_rows_book_the_reports_loss():
    ctx = _ctx()
    rows, _supplies, skipped = part_rows(ctx)
    assert skipped == []
    report_loss = 0.0
    for rail_name in ("V3V3", "V1V8"):
        rail = RailReport(name=rail_name, kind="supply", members=[rail_name],
                          nominal_v=None, source_label="", load_a=None)
        ctx._series_and_regulators(rail)
        report_loss += sum(r.loss_w for r in rail.regulators if r.loss_w is not None)
    u1 = _by(rows, "U1")
    # Both channels draw on VIN: one input row, the channels' powers added.
    assert sorted((r.rail, r.output) for r in u1) == [
        ("V1V8", True), ("V3V3", True), ("VIN", False)]
    assert sum(r.watts for r in u1) == pytest.approx(report_loss, rel=1e-12)
    assert all("Q1" in r.note for r in u1 if r.rail in ("VIN", "V3V3"))
    # The switch-path FET's loss is the regulator's: no row of its own.
    assert _by(rows, "Q1") == []


def test_loads_series_parts_and_diodes():
    rows, supplies, _skipped = part_rows(_ctx())
    (u2,) = _by(rows, "U2")
    assert (u2.kind, u2.rail, u2.output) == ("load", "V3V3", False)
    assert u2.voltage_v == pytest.approx(3.23)
    assert u2.current_a == pytest.approx(1.5)
    (r1,) = _by(rows, "R1")
    assert r1.kind == "series" and r1.rail == ""
    assert r1.power_w == pytest.approx(0.01 ** 2 / 0.02)
    (d1,) = _by(rows, "D1")
    # A conducting diode: I = (V - Vf) / R, loss V x I.
    assert d1.kind == "diode"
    assert d1.power_w == pytest.approx(0.45 * (0.45 - 0.4) / 0.05)
    assert _by(rows, "R9") == []
    # The supply delivers its rail's whole load.
    i_vin = 0.3 * 1.5 + 0.002 + 0.17 * 0.4
    assert supplies == pytest.approx(12.0 * i_vin)


def test_a_series_loss_on_a_part_with_rails_stays_a_rail_row():
    ctx = _ctx()
    ctx.directives.append({"role": "RESISTOR", "designator": "U2", "value": 0.1,
                           "terminals": {"P": _pins("V3V3"), "N": _pins("V3V3F")}})
    ctx.pin_v[(8, "P")] = [({}, 3.3)]
    ctx.pin_v[(8, "N")] = [({}, 3.2)]
    rows, _s, _k = part_rows(ctx)
    u2 = _by(rows, "U2")
    assert all(r.power_w is None for r in u2)
    # On the rail it draws from already, so one row: V x I gives both.
    (row,) = u2
    assert row.rail == "V3V3" and row.current_a == pytest.approx(1.5 + 1.0)
    assert row.watts == pytest.approx(3.23 * 1.5 + 0.1 * 1.0)
    # On a net it does not draw from, a rail row of its own.
    ctx.directives[-1]["terminals"]["P"] = _pins("V3V3F")
    rows, _s, _k = part_rows(ctx)
    extra = [r for r in _by(rows, "U2") if r.rail == "V3V3F"]
    assert len(extra) == 1 and extra[0].voltage_v == pytest.approx(0.1)
    assert extra[0].current_a == pytest.approx(1.0)


def test_one_row_per_part_and_rail():
    """A part with several elements (a resistor network) is one total row, or
    one row per rail when it has rails, never one per element: FYTA reads a
    part's total from one row only."""
    ctx = _ctx()
    for i in (8, 9):
        ctx.directives.append({"role": "RESISTOR", "designator": "RN1", "value": 0.1,
                               "terminals": {"P": _pins("V3V3"), "N": _pins("V3V3F")}})
        ctx.pin_v[(i, "P")] = [({}, 3.3)]
        ctx.pin_v[(i, "N")] = [({}, 3.2)]
    for i in (10, 11):
        ctx.directives.append({"role": "RESISTOR", "designator": "U3", "value": 0.1,
                               "terminals": {"P": _pins("V3V3"), "N": _pins("V3V3F")}})
        ctx.pin_v[(i, "P")] = [({}, 3.3)]
        ctx.pin_v[(i, "N")] = [({}, 3.2)]
    rows, _s, _k = part_rows(ctx)
    (rn1,) = _by(rows, "RN1")
    assert rn1.rail == "" and rn1.power_w == pytest.approx(2 * 0.1 * 1.0)
    u3 = _by(rows, "U3")
    assert sorted(r.rail for r in u3) == ["V1V8", "V3V3"]
    (series,) = [r for r in u3 if r.rail == "V3V3"]
    assert series.watts == pytest.approx(2 * 0.1 * 1.0)
    keys = [(r.designator, r.rail, r.output) for r in rows]
    assert len(keys) == len(set(keys))


# --- copper heat --------------------------------------------------------------------

def _lean_solution():
    from fypa.lean_solution import (
        LeanLayer,
        LeanLayerSolution,
        LeanProblem,
        LeanSolution,
    )
    xy = np.array([[0.0, 0.0], [2.0, 0.0], [0.0, 2.0], [2.0, 2.0]])
    tris = np.array([[0, 1, 2], [1, 3, 2]], dtype=np.int32)
    layers = [LeanLayer("Top Layer|VDD", 1.0, None, layer_id=1),
              LeanLayer("Bottom Layer|VDD", 1.0, None, layer_id=32)]
    sols = [LeanLayerSolution([xy], [tris], [np.zeros(4)], [np.array([0.5, 0.0])]),
            LeanLayerSolution([xy], [tris], [np.zeros(4)], [None])]
    return LeanSolution(LeanProblem(layers), sols)


def test_copper_heat_keeps_watts_and_maps_layers_and_vias():
    layers = [{"id": 1, "name": "Top Layer"}, {"id": 15, "name": "Mid"},
              {"id": 32, "name": "Bottom Layer"}]
    vias = [{"layer_ids": [1, 15, 32], "power": 0.25, "x_mm": 1.0, "y_mm": 2.0},
            {"layer_ids": [1, 99], "power": 1.0, "x_mm": 0.0, "y_mm": 0.0},
            {"layer_ids": [15, 32], "power": 0.0, "x_mm": 0.0, "y_mm": 0.0}]
    heat = copper_heat(_lean_solution(), {}, layers, via_rows=vias)
    # Area 2 mm² at 0.5 W/mm²; the zero-heat triangle and the empty layer drop out.
    assert list(heat.layers) == [0]
    xy, w = heat.layers[0]
    assert xy.dtype == np.float32 and xy.shape == (1, 3, 2)
    assert w.tolist() == [pytest.approx(1.0)]
    assert heat.via_layers.tolist() == [[0, 2]]
    assert heat.vias_w == pytest.approx(0.25)


# --- the file ------------------------------------------------------------------------

def _export():
    heat = CopperHeat(layers={0: (np.zeros((2, 3, 2), np.float32),
                                  np.array([0.25, 0.5], np.float32))},
                      via_xy=np.array([[1.0, 2.0]], np.float32),
                      via_layers=np.array([[0, 1]], np.int32),
                      via_w=np.array([0.125], np.float32))
    rows = [PartRow("U1", "regulator", rail="VIN", voltage_v=12.0, current_a=0.5),
            PartRow("U1", "regulator", rail="V3V3", voltage_v=3.3, current_a=1.5,
                    output=True, note="a, \"b\""),
            PartRow("R1", "series", power_w=0.2)]
    return HeatExport(design_name="Board.PcbDoc", design_sha256="ab" * 32,
                      board_bounds_mm=[0.0, 0.0, 50.0, 40.0], run="Board",
                      rails=["VIN", "V3V3"], copper_temperature_c=25.0,
                      layers=[{"id": 1, "name": "Top Layer"},
                              {"id": 32, "name": "Bottom Layer"}],
                      parts=rows, copper=heat, supplies_w=1.2, producer="FYPA test")


def test_file_layout_columns_and_dtypes(tmp_path):
    path = _export().write(tmp_path / "b.fyheat")
    with zipfile.ZipFile(path) as zf:
        assert zf.namelist() == ["manifest.json", "parts.csv", "copper.npz"]
        m = json.loads(zf.read("manifest.json"))
        text = zf.read("parts.csv").decode("utf-8")
        npz = np.load(io.BytesIO(zf.read("copper.npz")))
    assert (m["format"], m["version"]) == ("fyheat", 1)
    assert m["contents"] == {"parts": True, "copper": True}
    assert m["design"] == {"name": "Board.PcbDoc", "sha256": "ab" * 32}
    assert set(m) >= {"producer", "created", "board_bounds_mm", "run", "rails",
                      "copper_temperature_c", "layers", "totals_w"}
    t = m["totals_w"]
    assert t["parts"] == pytest.approx(12 * 0.5 - 3.3 * 1.5 + 0.2)
    assert t["copper"] == pytest.approx(0.75) and t["vias"] == pytest.approx(0.125)
    assert t["supplies"] == pytest.approx(1.2)
    table = list(csv.reader(io.StringIO(text)))
    assert tuple(table[0]) == COLUMNS
    assert table[2] == ["U1", "V3V3", "3.3", "1.5", "yes", "", "regulator", 'a, "b"']
    assert table[3] == ["R1", "", "", "", "", "0.2", "series", ""]
    assert sorted(npz.files) == ["layer0_tri_w", "layer0_tri_xy", "via_layers",
                                 "via_w", "via_xy"]
    assert npz["layer0_tri_xy"].dtype == np.float32
    assert npz["layer0_tri_xy"].shape == (2, 3, 2)
    assert npz["via_layers"].dtype == np.int32
    assert npz["via_w"].dtype == np.float32


def test_writing_only_what_is_ticked(tmp_path):
    ex = _export()
    with zipfile.ZipFile(ex.write(tmp_path / "p.fyheat", copper=False)) as zf:
        assert zf.namelist() == ["manifest.json", "parts.csv"]
        assert json.loads(zf.read("manifest.json"))["contents"] == {
            "parts": True, "copper": False}
    with zipfile.ZipFile(ex.write(tmp_path / "c.fyheat", parts=False)) as zf:
        assert zf.namelist() == ["manifest.json", "copper.npz"]
    with pytest.raises(ValueError):
        ex.write(tmp_path / "n.fyheat", parts=False, copper=False)
    assert not (tmp_path / "n.fyheat").exists()


# --- end to end on Sandbox -----------------------------------------------------------

@pytest.fixture(scope="module")
def sandbox_solve(tmp_path_factory):
    pytest.importorskip("altium_monkey")
    if not PRJPCB.exists():
        pytest.skip(f"example design not present: {PRJPCB}")
    from fypa.cli import _load_solution_pickle, main

    out = tmp_path_factory.mktemp("fyheat") / "sandbox.pkl"
    assert main(["solve", str(PRJPCB), str(out)]) == 0
    return _load_solution_pickle(out)


def test_sandbox_energy_balance_and_loads(sandbox_solve, tmp_path):
    from fypa.fyta_export import build_export
    from fypa.report import build_report
    from fypa.whatif import total_copper_loss_w

    solution, metadata = sandbox_solve
    ex = build_export(solution, metadata)
    assert ex.design_name == "Sandbox.PcbDoc" and ex.design_sha256
    assert [la["name"] for la in ex.layers][0] == "Top Layer"
    assert ex.copper is not None
    assert ex.copper.planes_w == pytest.approx(total_copper_loss_w(solution), rel=1e-5)
    # Every watt the supplies deliver is in a part, the copper or a via
    # (less the small pad couplings FYPA does not list).
    assert ex.supplies_w is not None
    booked = ex.parts_w + ex.copper.planes_w + ex.copper.vias_w
    assert booked == pytest.approx(ex.supplies_w, rel=0.01)
    report = build_report(solution, metadata, render_figures=False, topology=False)
    loads = {ld.label: ld for r in report.rails for ld in r.loads}
    for row in ex.parts:
        assert row.kind == "load" and row.designator in loads
        assert row.current_a == pytest.approx(loads[row.designator].current_a)
    path = ex.write(tmp_path / "sandbox.fyheat")
    with zipfile.ZipFile(path) as zf:
        assert json.loads(zf.read("manifest.json"))["contents"]["copper"] is True


# --- the dialog -----------------------------------------------------------------------

@pytest.fixture(scope="module")
def qapp():
    import os
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication
    yield QApplication.instance() or QApplication([])


def test_dialog_ticks_and_totals(qapp):
    from fypa.viewer.fyta_export_dialog import FytaHeatDialog

    dlg = FytaHeatDialog(None, _export())
    assert dlg.include_parts and dlg.include_copper
    assert "2 parts" in dlg.parts_check.text()
    assert "0.75 W" in dlg.copper_check.text()
    dlg.parts_check.setChecked(False)
    dlg.copper_check.setChecked(False)
    assert not dlg.ok_btn.isEnabled()
    dlg.copper_check.setChecked(True)
    assert dlg.ok_btn.isEnabled()


def test_dialog_without_copper_heat_greys_it_out(qapp):
    from fypa.viewer.fyta_export_dialog import FytaHeatDialog

    ex = _export()
    ex.copper = None
    dlg = FytaHeatDialog(None, ex)
    assert not dlg.copper_check.isEnabled() and not dlg.include_copper
    assert dlg.include_parts


def test_a_drivers_load_is_booked_on_the_load_part():
    """A driver's channel is a gain-1 regulator on the driver and a load at the
    part it drives, both under the driver's designator. The load's heat is in
    the driven part (its pads), so its row is that part's; the driver keeps
    its input and output rows, its loss their difference."""
    ctx = _ctx()
    ctx.directives += [
        {"role": "REGULATOR", "designator": "U7", "value": 2.0, "gain": 1.0,
         "terminals": {"IN_P": _pins("V3V3"), "IN_N": _pins("GND"),
                       "OUT_P": _pins("LD_A"), "OUT_N": _pins("GND")}},
        {"role": "SINK", "designator": "U7", "value": 0.2,
         "terminals": {"P": {"pins": [{"net": "LD_A", "pad": "1", "component": "D5"}]},
                       "N": {"pins": [{"net": "GND", "pad": "2", "component": "D5"}]}}},
    ]
    for term, v in (("IN_P", 3.28), ("IN_N", 0.0), ("OUT_P", 2.0), ("OUT_N", 0.0)):
        ctx.pin_v[(8, term)] = [({}, v)]
    ctx.pin_v[(9, "P")] = [({}, 2.0)]
    ctx.pin_v[(9, "N")] = [({}, 0.0)]
    ctx.rail_to_members["LD_A"] = ["LD_A"]
    ctx.net_to_rail["LD_A"] = "LD_A"
    # The context works rail loads out as it is made: make it again.
    ctx = _Context(None, {}, ctx.directives, ctx.pin_v, ctx.rail_to_members,
                   ctx.net_to_rail, ReportSettings())
    rows, _s, _k = part_rows(ctx)
    (d5,) = _by(rows, "D5")
    assert (d5.kind, d5.rail, d5.output) == ("load", "LD_A", False)
    assert d5.watts == pytest.approx(2.0 * 0.2)
    u7 = _by(rows, "U7")
    assert sorted((r.rail, r.output) for r in u7) == [("LD_A", True), ("V3V3", False)]
    assert sum(r.watts for r in u7) == pytest.approx((3.28 - 2.0) * 0.2, rel=1e-6)
