"""CSV export / copy of the viewer's tables (fypa.viewer.table_export)."""
from __future__ import annotations

import csv
import os
from contextlib import contextmanager

import pytest


@pytest.fixture(scope="module")
def qapp():
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication
    yield QApplication.instance() or QApplication([])


@pytest.fixture(autouse=True)
def _plain_pref(monkeypatch):
    """Keep the as-shown / plain choice out of the user's QSettings."""
    from fypa.viewer import prefs
    state = {"plain": False}
    monkeypatch.setattr(prefs, "load_table_export_plain_numbers",
                        lambda: state["plain"])
    monkeypatch.setattr(prefs, "save_table_export_plain_numbers",
                        lambda on: state.update(plain=bool(on)))
    state["excel"] = True
    monkeypatch.setattr(prefs, "load_table_export_excel_text",
                        lambda: state["excel"])
    monkeypatch.setattr(prefs, "save_table_export_excel_text",
                        lambda on: state.update(excel=bool(on)))
    return state


def _table(qapp, **kwargs):
    """Go cell, text, a decorated number with its value on UserRole (the
    Capacitors pattern), a number on the display role (the Nodes / Vias
    pattern), a number held only as text (Bridges' R), and a tick box."""
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QTableWidget, QTableWidgetItem

    from fypa.viewer.table_export import TableCsvExport
    from fypa.viewer.tabs.messages import _MessagesSortItem

    rows = [
        ("GND", 1.23456789, 3.0, "0.01", True),
        ("+3V3", 0.25, 1.5, "", False),
        ("GND, AGND", None, 2.0, "4.7", True),
        ("+5V", 3.0, 0.5, "-", True),
    ]
    t = QTableWidget(len(rows), 6)
    t.setHorizontalHeaderLabels(["", "Net", "L (nH)", "I (A)", "R", "Use"])
    for r, (net, ind, cur, res, use) in enumerate(rows):
        t.setItem(r, 0, QTableWidgetItem("Go ▶"))
        t.setItem(r, 1, QTableWidgetItem(net))
        if ind is None:
            t.setItem(r, 2, QTableWidgetItem("-"))
        else:
            it = _MessagesSortItem(f"~{ind:.4g} ✎")
            it.setData(Qt.UserRole, ind)
            t.setItem(r, 2, it)
        it = QTableWidgetItem()
        it.setData(Qt.EditRole, cur)
        t.setItem(r, 3, it)
        t.setItem(r, 4, QTableWidgetItem(res))
        chk = QTableWidgetItem("")
        chk.setFlags(Qt.ItemIsEnabled | Qt.ItemIsUserCheckable)
        chk.setCheckState(Qt.Checked if use else Qt.Unchecked)
        t.setItem(r, 5, chk)
    t.setSortingEnabled(True)
    t.sortByColumn(3, Qt.AscendingOrder)        # by I: +5V, +3V3, GND,AGND, GND
    kwargs.setdefault("numeric_cols", [2, 3, 4])
    return t, TableCsvExport(t, name="Test table", **kwargs)


def _hide_net(t, net):
    for r in range(t.rowCount()):
        t.setRowHidden(r, t.item(r, 1).text() == net)


def test_export_menu_has_a_painted_arrow_and_opens_at_the_button(qapp, monkeypatch):
    from fypa.viewer.chevrons import ChevronPushButton

    table, export = _table(qapp)
    anchors = []
    monkeypatch.setattr(export, "open_menu", anchors.append)
    button = export.make_button()
    assert isinstance(button, ChevronPushButton)
    assert button.text() == "Export table"
    button.click()
    assert anchors == [button]


def test_columns_skip_the_action_cell(qapp):
    t, exp = _table(qapp)
    assert exp.header_labels() == ["Net", "L (nH)", "I (A)", "R", "Use"]


def test_view_and_full_follow_the_sort(qapp):
    from PySide6.QtCore import Qt
    t, exp = _table(qapp)
    _hide_net(t, "+3V3")
    assert [r[0] for r in exp.rows()] == ["+5V", "GND, AGND", "GND"]
    assert [r[0] for r in exp.rows(full=True)] == [
        "+5V", "+3V3", "GND, AGND", "GND"]
    assert exp.counts() == (3, 4)
    t.sortByColumn(3, Qt.DescendingOrder)
    assert [r[0] for r in exp.rows(full=True)] == [
        "GND", "GND, AGND", "+3V3", "+5V"]


def test_as_shown_keeps_the_marks(qapp):
    t, exp = _table(qapp)
    by_net = {r[0]: r for r in exp.rows()}
    assert by_net["GND"][1:] == ["~1.235 ✎", "3", "0.01", "TRUE"]
    assert by_net["+3V3"][1:] == ["~0.25 ✎", "1.5", "", "FALSE"]
    assert by_net["GND, AGND"][1] == "-"


def test_plain_numbers(qapp):
    t, exp = _table(qapp, plain_headers={4: "R (Ω)"})
    assert exp.header_labels(plain=True) == [
        "Net", "L (nH)", "I (A)", "R (Ω)", "Use"]
    by_net = {r[0]: r for r in exp.rows(plain=True)}
    assert by_net["GND"][1:] == ["1.23456789", "3", "0.01", "TRUE"]
    # No value: blank, whether the cell showed "-" or nothing.
    assert by_net["GND, AGND"][1] == ""
    assert by_net["+5V"][3] == ""
    assert by_net["+3V3"][3] == ""
    # A column not named numeric is left as shown.
    t2, exp2 = _table(qapp, numeric_cols=[3])
    assert {r[0]: r for r in exp2.rows(plain=True)}["GND"][1] == "~1.235 ✎"


def test_csv_file_has_a_bom_and_quotes_commas(qapp, tmp_path):
    t, exp = _table(qapp)
    path = tmp_path / "out.csv"
    assert exp.write_csv(path, full=True) == 4
    raw = path.read_bytes()
    assert raw.startswith(b"\xef\xbb\xbf")
    with open(path, encoding="utf-8-sig", newline="") as f:
        got = list(csv.reader(f))
    assert got[0] == ["Net", "L (nH)", "I (A)", "R", "Use"]
    assert [r[0] for r in got[1:]] == ["+5V", "+3V3", "GND, AGND", "GND"]


def test_copy_is_tab_separated(qapp):
    from PySide6.QtGui import QGuiApplication
    said = []
    t, exp = _table(qapp, notify=said.append)
    _hide_net(t, "GND")
    assert exp.copy_view() == 3
    lines = QGuiApplication.clipboard().text().split("\n")
    assert lines[0] == "Net\tL (nH)\tI (A)\tR\tUse"
    assert [ln.split("\t")[0] for ln in lines[1:]] == [
        "+5V", "+3V3", "GND, AGND"]
    assert said and "3 row(s)" in said[0]


def test_header_and_cell_overrides(qapp):
    t, exp = _table(qapp, headers={0: "Action"},
                    cell_text={1: lambda item: item.text().lower()})
    assert exp.header_labels()[0] == "Action"
    assert exp.rows()[0][:2] == ["Go ▶", "+5v"]


def test_full_view_rebuild_keeps_the_sort(qapp):
    """A table whose filter rebuilds it: the full view is asked for, the
    user's sort is applied to it, and the view comes back afterwards."""
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QTableWidget, QTableWidgetItem

    from fypa.viewer.table_export import TableCsvExport

    data = ["b", "c", "a", "d"]
    t = QTableWidget(0, 1)
    t.setHorizontalHeaderLabels(["Name"])
    t.setSortingEnabled(True)

    def fill(names):
        t.setSortingEnabled(False)
        t.setRowCount(len(names))
        for r, n in enumerate(names):
            t.setItem(r, 0, QTableWidgetItem(n))
        t.setSortingEnabled(True)
        t.sortByColumn(0, Qt.AscendingOrder)     # a rebuild resets the sort

    @contextmanager
    def everything():
        fill(data)
        try:
            yield
        finally:
            fill(data[:2])

    fill(data[:2])
    t.sortByColumn(0, Qt.DescendingOrder)
    exp = TableCsvExport(t, name="Names", full_view=everything,
                         full_count=lambda: len(data))
    assert exp.counts() == (2, 4)
    assert exp.rows() == [["c"], ["b"]]
    assert exp.rows(full=True) == [["d"], ["c"], ["b"], ["a"]]
    assert exp.rows() == [["c"], ["b"]]          # view and sort restored


def test_menu_collapses_when_nothing_is_filtered(qapp, _plain_pref):
    t, exp = _table(qapp)
    labels = [a.text() for a in exp.build_menu().actions() if a.text()]
    assert labels == ["Export to CSV… (4 rows)", "Copy table",
                      "Numbers as shown", "Numbers as plain values",
                      "Keep text as text in Excel (+3V3, 0603)"]
    _hide_net(t, "+3V3")
    menu = exp.build_menu()
    labels = [a.text() for a in menu.actions() if a.text()]
    assert labels[:3] == ["Current view to CSV… (3 rows)",
                          "Full table to CSV… (4 rows)", "Copy current view"]
    # The numbers choice is remembered.
    plain = next(a for a in menu.actions()
                 if a.text() == "Numbers as plain values")
    assert not plain.isChecked()
    plain.trigger()
    assert _plain_pref["plain"] is True
    # No numeric columns: no numbers choice.
    t2, exp2 = _table(qapp, numeric_cols=[])
    menu2 = exp2.build_menu()
    assert [a.text() for a in menu2.actions() if a.text()] == [
        "Export to CSV… (4 rows)", "Copy table",
        "Keep text as text in Excel (+3V3, 0603)"]
    keep = menu2.actions()[-1]
    assert keep.isChecked()
    keep.trigger()
    assert _plain_pref["excel"] is False


@pytest.mark.parametrize("text, want", [
    ("+3V3", '="+3V3"'),            # a formula to Excel: #NAME?
    ("-12V", '="-12V"'),
    ("=A1", '="=A1"'),
    ("@net", '="@net"'),
    ("0603", '="0603"'),            # would lose its leading zero
    ("1-4", '="1-4"'),              # would become a date
    ("1/2", '="1/2"'),
    ("1E5", '="1E5"'),              # would become 100000
    ('+5V "aux"', '="+5V ""aux"""'),
    ("-", "-"),                     # the blank marker
    ("", ""),
    ("-0.5", "-0.5"),               # numbers stay numbers
    ("+5", "+5"),
    ("1210", "1210"),
    ("0.5", "0.5"),
    ("GND", "GND"),
    ("12P0V", "12P0V"),
    ("3 vias skipped", "3 vias skipped"),
])
def test_excel_text(text, want):
    from fypa.viewer.table_export import excel_text
    assert excel_text(text) == want


def test_excel_protection_applies_to_text_columns_only(qapp, tmp_path):
    t, exp = _table(qapp)
    by_net = {r[0]: r for r in exp.rows(excel=True)}
    assert '="+3V3"' in by_net and '="+5V"' in by_net and "GND" in by_net
    # Numeric columns are left alone, marks and all.
    assert by_net["GND"][1:] == ["~1.235 ✎", "3", "0.01", "TRUE"]
    path = tmp_path / "out.csv"
    exp.write_csv(path, excel=True)
    with open(path, encoding="utf-8-sig", newline="") as f:
        got = [r[0] for r in csv.reader(f)]
    assert got == ["Net", '="+5V"', '="+3V3"', "GND, AGND", "GND"]
    assert '="+5V"' in exp.tsv_text(excel=True)


def test_default_path(qapp, tmp_path):
    t, exp = _table(qapp, file_stem=lambda: "My/Board",
                    start_dir=lambda: str(tmp_path))
    assert exp.default_path() == str(tmp_path / "My_Board-test-table.csv")


def test_displayed_draft_labels_exports_without_changing_rows(
        qapp, tmp_path, monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import Mock

    from PySide6.QtGui import QGuiApplication
    from PySide6.QtWidgets import QFileDialog

    from fypa.viewer.table_export import viewer_table_export

    table, _ = _table(qapp)
    bar, clipboard = Mock(), Mock()
    viewer = SimpleNamespace(metadata={"project_name": "Board"},
                             statusBar=lambda: bar)
    export = viewer_table_export(viewer, table, "Nodes")
    assert export.default_path() == "Board-nodes.csv"
    original = export.csv_text()
    tsv = export.tsv_text()
    viewer.metadata["mesher_config"] = {"quality": "draft"}
    assert export.default_path() == "Board-draft-approximate-nodes.csv"
    target = tmp_path / "explicit.csv"
    monkeypatch.setattr(QFileDialog, "getSaveFileName",
                        lambda *a, **kw: (str(target), ""))
    assert export.export_dialog(plain=False, excel=False) == str(target)
    assert target.read_bytes() == original.encode("utf-8-sig")
    assert "Draft solve (approximate)" in bar.showMessage.call_args.args[0]

    # A comparison also carries the warning if only its other side is Draft.
    viewer._whatif_diff = {"metadata": viewer.metadata}
    viewer.metadata = {"project_name": "Board", "mesher_config": {"quality": "accurate"}}
    monkeypatch.setattr(QGuiApplication, "clipboard", lambda: clipboard)
    export.copy_view()
    clipboard.setText.assert_called_once_with(tsv)
    assert "Draft solve (approximate)" in bar.showMessage.call_args.args[0]
    viewer._whatif_diff = None
    export.copy_view()
    assert "Draft" not in bar.showMessage.call_args.args[0]
    assert export.default_path() == "Board-nodes.csv"
