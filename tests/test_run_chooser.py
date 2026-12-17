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
