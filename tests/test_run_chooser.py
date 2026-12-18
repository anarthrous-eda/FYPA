"""The Run chooser (fypa.viewer.run_chooser): which loads a run solves, and
which get a copper-sensitivity field."""
from __future__ import annotations

import os

import pytest


@pytest.fixture(scope="module")
def qapp():
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication
    app = QApplication.instance() or QApplication([])
    yield app


def _loads():
    from fypa.viewer.run_chooser import LoadRow
    return [LoadRow("U1", "+3V3", 1.0), LoadRow("U2", "+3V3", 0.5),
            LoadRow("U3", "+1V8", 2.0)]


def _dialog(choice=None, sens=True):
    from fypa.viewer.run_chooser import RunChoice, RunChooserDialog
    return RunChooserDialog(None, _loads(), choice or RunChoice("d"), sens)


def test_everything_ticked_by_default(qapp):
    dlg = _dialog()
    c = dlg.choice("d")
    assert c.loads_off == frozenset() and c.sensitivity_off == frozenset()
    assert dlg._run_btn.isEnabled()


def test_select_none_runs_nothing(qapp):
    dlg = _dialog()
    dlg._set_all(0, False)
    assert dlg.choice("d").loads_off == {"U1", "U2", "U3"}
    assert not dlg._run_btn.isEnabled()
    dlg._set_all(0, True)
    assert dlg._run_btn.isEnabled()


def test_previous_choice_is_shown_and_kept(qapp):
    from fypa.viewer.run_chooser import RunChoice
    prev = RunChoice("d", frozenset({"U3"}), frozenset({"U1"}))
    c = _dialog(prev).choice("d")
    assert c.loads_off == {"U3"} and c.sensitivity_off == {"U1"}


def test_unticking_a_rail_unticks_its_loads(qapp):
    from PySide6.QtCore import Qt
    dlg = _dialog()
    rails = {dlg._tree.topLevelItem(i).text(0).split()[0]:
             dlg._tree.topLevelItem(i)
             for i in range(dlg._tree.topLevelItemCount())}
    rails["+3V3"].setCheckState(0, Qt.Unchecked)
    assert dlg.choice("d").loads_off == {"U1", "U2"}
    rails["+1V8"].setCheckState(2, Qt.Unchecked)       # Copper ROI column
    assert dlg.choice("d").sensitivity_off == {"U3"}


def test_copper_roi_column_hidden_when_sensitivity_is_off(qapp):
    assert _dialog(sens=False)._tree.isColumnHidden(2)
    assert not _dialog(sens=True)._tree.isColumnHidden(2)


def test_filter_hides_other_rails(qapp):
    dlg = _dialog()
    dlg._apply_filter("1V8")
    shown = [dlg._tree.topLevelItem(i).text(0)
             for i in range(dlg._tree.topLevelItemCount())
             if not dlg._tree.topLevelItem(i).isHidden()]
    assert len(shown) == 1 and shown[0].startswith("+1V8")


def test_loads_from_metadata():
    from fypa.viewer.run_chooser import _loads_from_metadata
    md = {"directives": [
        {"role": "SOURCE", "label": "J1"},
        {"role": "SINK", "label": "U7#1", "value": 0.25,
         "terminals": {"P": {"pins": [{"net": "+1V0"}]}}},
        {"role": "SINK", "label": "U7#1"},                 # repeated: once
    ]}
    rows = _loads_from_metadata(md)
    assert [(r.label, r.rail, r.current_a) for r in rows] == [
        ("U7#1", "+1V0", 0.25)]


def test_solved_choice_compares_with_settings():
    from fypa.viewer.run_chooser import RunChoice, solved_choice, wanted_choice
    md = {"run_choice": {"loads_off": ["u3"], "sensitivity_loads_off": [],
                         "copper_sensitivity": True,
                         "sensitivity_per_rail": False}}
    same = RunChoice("d", frozenset({"U3"}), frozenset())
    assert wanted_choice(same, True, False) == solved_choice(md)
    assert wanted_choice(same, True, True) != solved_choice(md)
    # A result from before the chooser solved every load, per load.
    assert solved_choice({}) == wanted_choice(RunChoice("d"), True, False)


# --- the power tree ---------------------------------------------------------------

def _setup():
    from fypa.viewer.run_chooser import (
        LoadRow, PowerSetup, RegulatorRow, SeriesRow, SupplyRow)
    return PowerSetup(
        supplies=[SupplyRow("J1", "+12V", 12.0)],
        regulators=[RegulatorRow("U10", "+12V", "+3V3", 3.3),
                    RegulatorRow("U11", "+3V3", "+1V0", 1.0),
                    RegulatorRow("U12", "+12V", "+5V_SPARE", 5.0)],
        series=[SeriesRow("FB1", "+3V3", "+3V3_A")],
        loads=[LoadRow("U1", "+3V3", 1.0), LoadRow("U2", "+3V3_A", 0.1),
               LoadRow("U3", "+1V0", 2.0), LoadRow("U4", "+12V", 0.5),
               LoadRow("U9", "+2V5_LOST", 0.2)])


def _shape(node, depth=0):
    out = [("  " * depth) + f"{node.kind}:{node.label}"]
    for c in node.children:
        out += _shape(c, depth + 1)
    return out


def test_supply_rail_is_the_root_with_what_it_feeds_beneath():
    from fypa.viewer.run_chooser import build_power_tree
    roots = build_power_tree(_setup())
    assert _shape(roots[0]) == [
        "rail:+12V",
        "  load:U4",
        "  regulator:U10",
        "    rail:+3V3",
        "      load:U1",
        "      regulator:U11",
        "        rail:+1V0",
        "          load:U3",
        "      series:FB1",
        "        rail:+3V3_A",
        "          load:U2",
    ]                     # U12 feeds a rail with no load: left out
    assert roots[0].detail == "J1 12 V"


def test_a_rail_no_source_reaches_is_its_own_root():
    from fypa.viewer.run_chooser import build_power_tree
    roots = build_power_tree(_setup())
    assert [r.label for r in roots] == ["+12V", "+2V5_LOST"]
    assert "no source reaches it" in roots[1].detail


def test_a_rail_fed_twice_is_listed_once():
    from fypa.viewer.run_chooser import RegulatorRow, build_power_tree
    s = _setup()
    s.regulators.append(RegulatorRow("U13", "+12V", "+1V0", 1.0))
    roots = build_power_tree(s)
    labels = [ld.label for r in roots for ld in r.loads()]
    assert sorted(labels) == ["U1", "U2", "U3", "U4", "U9"]


def test_unticking_the_supply_rail_unticks_everything_it_feeds(qapp):
    from PySide6.QtCore import Qt
    from fypa.viewer.run_chooser import RunChoice, RunChooserDialog
    dlg = RunChooserDialog(None, _setup(), RunChoice("d"), True)
    top = dlg._tree.topLevelItem(0)
    assert top.text(0).startswith("+12V")
    top.setCheckState(0, Qt.Unchecked)
    assert dlg.choice("d").loads_off == {"U1", "U2", "U3", "U4"}
    # A regulator row ticks its output's loads back.
    reg = next(top.child(j) for j in range(top.childCount())
               if "U10" in top.child(j).text(0))
    reg.setCheckState(0, Qt.Checked)
    assert dlg.choice("d").loads_off == {"U4"}


def test_setup_from_metadata_reads_the_power_tree():
    from fypa.viewer.run_chooser import _setup_from_metadata, build_power_tree

    def term(net):
        return {"pins": [{"net": net}]}
    md = {"directives": [
        {"role": "SOURCE", "label": "J1", "value": 12.0,
         "terminals": {"P": term("+12V"), "N": term("GND")}},
        {"role": "REGULATOR", "label": "U10", "value": 3.3,
         "terminals": {"IN_P": term("+12V"), "OUT_P": term("+3V3")}},
        {"role": "RESISTOR", "label": "R1", "is_open": True,
         "terminals": {"P": term("+3V3"), "N": term("SIG")}},
        {"role": "SINK", "label": "U1", "value": 1.0,
         "terminals": {"P": term("+3V3")}},
    ]}
    s = _setup_from_metadata(md)
    assert s.series == []                       # the open part is no link
    roots = build_power_tree(s)
    assert _shape(roots[0]) == ["rail:+12V", "  regulator:U10",
                                "    rail:+3V3", "      load:U1"]


# --- Output copper: lumping a regulator into a load on its input -------------------

def _gain_setup():
    from fypa.viewer.run_chooser import (
        LoadRow, PowerSetup, RegulatorRow, SupplyRow)
    return PowerSetup(
        supplies=[SupplyRow("J1", "+12V", 12.0)],
        regulators=[RegulatorRow("U10", "+12V", "+3V3", 3.3, 0.3, 0.01),
                    RegulatorRow("U11", "+3V3", "+1V0", 1.0, 0.5)],
        loads=[LoadRow("U1", "+3V3", 1.0), LoadRow("U3", "+1V0", 2.0),
               LoadRow("U4", "+12V", 0.5)])


def _reg_item(dlg, label):
    return next(it for it in dlg._regulators()
                if it.text(0).split()[1] == label)


def test_every_regulator_solves_its_output_copper_by_default(qapp):
    from fypa.viewer.run_chooser import RunChoice, RunChooserDialog
    dlg = RunChooserDialog(None, _gain_setup(), RunChoice("d"), False)
    assert dlg.choice("d").lumped == frozenset()
    assert dlg._tree.headerItem().text(3) == "Output copper"


def test_supply_rails_only_lumps_the_first_regulators(qapp):
    from fypa.viewer.run_chooser import RunChoice, RunChooserDialog
    dlg = RunChooserDialog(None, _gain_setup(), RunChoice("d"), False)
    dlg._supply_rails_only()
    c = dlg.choice("d")
    assert c.lumped == {"U10"}             # U11 sits beyond it anyway
    assert c.loads_off == frozenset()      # its loads still draw current
    u10 = _reg_item(dlg, "U10")
    # 0.3 x (1 A + 0.5 x 2 A) + 10 mA
    assert u10.text(1) == "≈ 610 mA in"
    assert "1 regulator(s) lumped" in dlg._summary.text()
    dlg._all_copper()
    assert dlg.choice("d").lumped == frozenset()
    assert u10.text(1) == ""


def test_lumped_estimate_follows_the_load_ticks(qapp):
    from PySide6.QtCore import Qt
    from fypa.viewer.run_chooser import RunChoice, RunChooserDialog
    dlg = RunChooserDialog(None, _gain_setup(), RunChoice("d"), False)
    u10 = _reg_item(dlg, "U10")
    u10.setCheckState(3, Qt.Unchecked)            # the Output copper box
    assert dlg.choice("d").lumped == {"U10"}
    _reg_item(dlg, "U11").setCheckState(0, Qt.Unchecked)
    assert dlg.choice("d").loads_off == {"U3"}
    assert u10.text(1) == "≈ 310 mA in"           # 0.3 x 1 A + 10 mA


def test_lumped_choice_is_shown_again_and_compared(qapp):
    from fypa.viewer.run_chooser import (
        RunChoice, RunChooserDialog, solved_choice, wanted_choice)
    prev = RunChoice("d", lumped=frozenset({"U10"}))
    dlg = RunChooserDialog(None, _gain_setup(), prev, False)
    assert dlg.choice("d").lumped == {"U10"}
    md = {"run_choice": {"loads_off": [], "sensitivity_loads_off": [],
                         "copper_sensitivity": True,
                         "sensitivity_per_rail": False,
                         "regulators_lumped": ["u10"]}}
    assert wanted_choice(prev, True, False) == solved_choice(md)
    assert wanted_choice(RunChoice("d"), True, False) != solved_choice(md)


def test_branch_ticks_follow_their_loads(qapp):
    from PySide6.QtCore import Qt
    from fypa.viewer.run_chooser import RunChoice, RunChooserDialog
    dlg = RunChooserDialog(None, _gain_setup(), RunChoice("d"), False)
    top = dlg._tree.topLevelItem(0)
    _reg_item(dlg, "U11").setCheckState(0, Qt.Unchecked)
    assert top.checkState(0) == Qt.PartiallyChecked
    assert _reg_item(dlg, "U10").checkState(0) == Qt.PartiallyChecked
    _reg_item(dlg, "U11").setCheckState(0, Qt.Checked)
    assert top.checkState(0) == Qt.Checked


def test_unticking_a_big_tree_is_quick(qapp):
    import time
    from PySide6.QtCore import Qt
    from fypa.viewer.run_chooser import (
        LoadRow, PowerSetup, RegulatorRow, RunChoice, RunChooserDialog,
        SupplyRow)
    regs = [RegulatorRow(f"U{i}", "+12V", f"R{i}", 1.0, 0.1)
            for i in range(40)]
    regs += [RegulatorRow(f"U{i}_{j}", f"R{i}", f"R{i}_{j}", 1.0, 0.5)
             for i in range(40) for j in range(4)]
    rails = [r.out_net for r in regs]
    setup = PowerSetup(
        supplies=[SupplyRow("J1", "+12V", 12.0)], regulators=regs,
        loads=[LoadRow(f"L{k}", rails[k % len(rails)], 0.01)
               for k in range(600)])
    dlg = RunChooserDialog(None, setup, RunChoice("d"), True)
    t0 = time.perf_counter()
    dlg._tree.topLevelItem(0).setCheckState(0, Qt.Unchecked)
    took = time.perf_counter() - t0
    assert len(dlg.choice("d").loads_off) == 600
    # Was ~O(loads^2) - seconds on a board this size.
    assert took < 0.5
