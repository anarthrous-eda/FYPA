"""CSV export and clipboard copy for the viewer's QTableWidgets.

A :class:`TableCsvExport` reads one table and offers, from an "Export table"
button in the tab's filter bar:

* **Current view** - every row the current filters let through (scrolled out
  of sight or not), or **Full table** - every row, filters ignored. Both come
  out in the table's current sort order.
* Numbers **as shown** (the cell text, with its ``~`` / ``≥`` / ``✎`` marks
  and the rounding on screen) or as **plain numbers** (the value behind the
  cell, unrounded, marks dropped, ``.`` decimal point, blank when there is
  none) - the choice a spreadsheet needs. The units are in the column
  headings either way.
* **Copy** - the current view as tab-separated text, for pasting.
* **Keep text as text in Excel** (on by default) - Excel reads ``+3V3`` as
  a formula (``#NAME?``), ``0603`` as the number 603 and ``1-4`` as a date.
  A cell it would change is written as ``="+3V3"``, which Excel shows as the
  text. Turn it off for a file another program will read: that one sees the
  ``="…"`` literally.

Most tabs filter by hiding rows, so both row sets are already in the table.
A table whose filter *rebuilds* it instead (Messages, Design issues,
Capacitor Models' rail) passes ``full_view``: a context manager that puts
every row in the table for the length of the export and restores the view
after. The sort is re-applied on the way in and out.

Columns with an empty heading (the "Go ▶" action cells) are left out.
Ticked cells export as TRUE / FALSE.
"""
from __future__ import annotations

import csv
import io
import math
import re
from collections.abc import Callable
from contextlib import AbstractContextManager
from pathlib import Path

from PySide6.QtCore import QObject, QPoint, Qt
from PySide6.QtGui import QActionGroup, QGuiApplication
from PySide6.QtWidgets import (
    QComboBox,
    QFileDialog,
    QMenu,
    QPushButton,
    QStyledItemDelegate,
    QTableWidget,
    QTableWidgetItem,
    QWidget,
)

from fypa.viewer.chevrons import ChevronPushButton

BUTTON_TEXT = "Export table"

# Marks the tables put round a number: fallback (~), lower bound (≥), set by
# hand (✎). Dropped in plain-number mode.
_MARKS = str.maketrans("", "", "~≥≤✎")


# Text Excel would turn into a number, a date or a time: a leading zero
# (0603), or digits joined by - / : or an exponent (1-4, 1/2, 10:30, 1E5).
_EXCEL_COERCED = re.compile(r"0\d[\d.]*|\d[\d.]*(?:[-/:eE][\d.]+)+")


def excel_text(text: str) -> str:
    """``text`` as Excel will keep it. A cell Excel would read as a formula
    (a leading = + - @, as in the net +3V3) or coerce (0603, 1-4) becomes
    the formula ``="…"``, whose value is the text; a number, and anything
    Excel leaves alone, is returned unchanged."""
    t = text.strip()
    if len(t) < 2:
        return text         # "", "-", a single digit: all safe
    coerced = _EXCEL_COERCED.fullmatch(t) is not None
    if not coerced:
        try:
            float(t)
            return text     # a number stays a number
        except ValueError:
            pass
    if coerced or t[0] in "=+-@":
        return '="' + text.replace('"', '""') + '"'
    return text


def _plain(value: float) -> str:
    """A number for a spreadsheet: no rounding to the display's 4 digits,
    no float noise (0.30000000000000004)."""
    if not math.isfinite(value):
        return ""
    return f"{value:.12g}"


class TableCsvExport(QObject):
    """CSV export / copy for one QTableWidget. See the module doc.

    ``numeric_cols``: columns exported as plain numbers in that mode.
    ``skip_cols``: columns never exported (empty-heading ones are skipped
    anyway). ``headers``: heading overrides by column, which also keep an
    empty-heading column in. ``plain_headers``: headings used in plain-number
    mode only (to carry a unit the cell text held). ``cell_text``: per-column
    function of the item, for a cell that shows an icon or a glyph.
    ``full_view`` / ``full_count``: for a table whose filter rebuilds it -
    a context manager that shows every row, and the number of rows that
    would be (``None`` = not known without doing it).
    """

    def __init__(self, table: QTableWidget, *, name: str,
                 numeric_cols=(), skip_cols=(),
                 headers: dict[int, str] | None = None,
                 plain_headers: dict[int, str] | None = None,
                 cell_text: dict[int, Callable[[QTableWidgetItem], str]]
                 | None = None,
                 full_view: Callable[[], AbstractContextManager] | None = None,
                 full_count: Callable[[], int | None] | None = None,
                 file_stem: Callable[[], str] | None = None,
                 start_dir: Callable[[], str] | None = None,
                 notify: Callable[[str], None] | None = None) -> None:
        super().__init__(table)
        self._table = table
        self._name = name
        self._numeric = set(numeric_cols)
        self._skip = set(skip_cols)
        self._headers = dict(headers or {})
        self._plain_headers = dict(plain_headers or {})
        self._cell_text = dict(cell_text or {})
        self._full_view = full_view
        self._full_count = full_count
        self._file_stem = file_stem
        self._start_dir = start_dir
        self._notify = notify or (lambda _msg: None)

    # --- what is exported --------------------------------------------------

    def columns(self) -> list[int]:
        """Exported columns, left to right as on screen."""
        table = self._table
        header = table.horizontalHeader()
        cols = []
        for visual in range(table.columnCount()):
            col = header.logicalIndex(visual)
            if col in self._skip or table.isColumnHidden(col):
                continue
            if col not in self._headers and not self._header_text(col):
                continue
            cols.append(col)
        return cols

    def _header_text(self, col: int) -> str:
        item = self._table.horizontalHeaderItem(col)
        return item.text().strip() if item is not None else ""

    def header_labels(self, *, plain: bool = False) -> list[str]:
        out = []
        for col in self.columns():
            if plain and col in self._plain_headers:
                out.append(self._plain_headers[col])
            else:
                out.append(self._headers.get(col) or self._header_text(col))
        return out

    def _shown_text(self, item: QTableWidgetItem) -> str:
        """The cell as painted. A number stored on the display role (the
        Nodes / Vias pattern) is formatted by the delegate, not by
        ``item.text()``, so ask the delegate."""
        value = item.data(Qt.DisplayRole)
        if value is None or isinstance(value, str):
            return item.text()
        delegate = self._table.itemDelegate()
        if isinstance(delegate, QStyledItemDelegate):
            return delegate.displayText(value, self._table.locale())
        return item.text()

    def _cell(self, row: int, col: int, plain: bool) -> str:
        table = self._table
        widget = table.cellWidget(row, col)
        if isinstance(widget, QComboBox):
            return widget.currentText()
        item = table.item(row, col)
        if item is None:
            return ""
        if col in self._cell_text:
            return self._cell_text[col](item)
        # A check state is only present once setCheckState was called - the
        # ItemIsUserCheckable flag is on for every QTableWidgetItem.
        if item.data(Qt.CheckStateRole) is not None:
            return "TRUE" if item.checkState() == Qt.Checked else "FALSE"
        if not (plain and col in self._numeric):
            return self._shown_text(item)
        # The value behind the cell: the sort key (UserRole) or a number on
        # the display role.
        for role in (Qt.UserRole, Qt.DisplayRole):
            v = item.data(role)
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                return _plain(float(v))
        text = item.text().translate(_MARKS).strip()
        if text in ("", "-"):
            return ""
        try:
            float(text)
        except ValueError:
            return item.text()      # not a number after all: leave it be
        return text

    def _rows(self, *, plain: bool, hidden_too: bool,
              excel: bool = False) -> list[list[str]]:
        table = self._table
        cols = self.columns()

        def cell(r: int, c: int) -> str:
            text = self._cell(r, c, plain)
            # Numeric columns hold numbers (or marked numbers, already
            # text); it is the names and labels Excel mangles.
            if excel and c not in self._numeric:
                return excel_text(text)
            return text

        return [[cell(r, c) for c in cols]
                for r in range(table.rowCount())
                if hidden_too or not table.isRowHidden(r)]

    def _sort_state(self):
        table = self._table
        if not table.isSortingEnabled():
            return None
        header = table.horizontalHeader()
        col = header.sortIndicatorSection()
        if not 0 <= col < table.columnCount():
            return None
        return col, header.sortIndicatorOrder()

    def rows(self, *, full: bool = False, plain: bool = False,
             excel: bool = False) -> list[list[str]]:
        """Data rows (no heading row) of the current view or the full table,
        in the table's sort order."""
        if not full:
            return self._rows(plain=plain, hidden_too=False, excel=excel)
        if self._full_view is None:
            return self._rows(plain=plain, hidden_too=True, excel=excel)
        # A rebuild may reset the sort (Messages goes back to newest first);
        # put the user's back, both for the export and for what they see
        # afterwards.
        sort = self._sort_state()
        try:
            with self._full_view():
                if sort is not None:
                    self._table.sortByColumn(*sort)
                return self._rows(plain=plain, hidden_too=True,
                                  excel=excel)
        finally:
            if sort is not None:
                self._table.sortByColumn(*sort)

    def counts(self) -> tuple[int, int | None]:
        """(rows in the current view, rows in the full table or ``None``
        when that is not known without building it)."""
        table = self._table
        shown = sum(not table.isRowHidden(r) for r in range(table.rowCount()))
        if self._full_view is None:
            return shown, table.rowCount()
        return shown, (self._full_count() if self._full_count else None)

    # --- output ------------------------------------------------------------

    def csv_text(self, *, full: bool = False, plain: bool = False,
                 excel: bool = False) -> str:
        buf = io.StringIO(newline="")
        writer = csv.writer(buf, lineterminator="\r\n")
        writer.writerow(self.header_labels(plain=plain))
        writer.writerows(self.rows(full=full, plain=plain, excel=excel))
        return buf.getvalue()

    def write_csv(self, path, *, full: bool = False, plain: bool = False,
                  excel: bool = False) -> int:
        """Write the CSV; returns the number of data rows. UTF-8 with a BOM,
        so Excel reads Ω and µ rather than mojibake."""
        rows = self.rows(full=full, plain=plain, excel=excel)
        with open(path, "w", encoding="utf-8-sig", newline="") as f:
            writer = csv.writer(f)
            writer.writerow(self.header_labels(plain=plain))
            writer.writerows(rows)
        return len(rows)

    def tsv_text(self, *, plain: bool = False, excel: bool = False) -> str:
        """The current view as tab-separated text, heading row first."""
        def clean(cell: str) -> str:
            return " ".join(cell.replace("\t", " ").split())
        lines = [self.header_labels(plain=plain)] + self.rows(
            plain=plain, excel=excel)
        return "\n".join("\t".join(clean(c) for c in line) for line in lines)

    def copy_view(self, *, plain: bool = False, excel: bool = False) -> int:
        text = self.tsv_text(plain=plain, excel=excel)
        QGuiApplication.clipboard().setText(text)
        n = text.count("\n")
        self._notify(f"Copied {n} row(s) of {self._name} - paste into a "
                     "spreadsheet.")
        return n

    def default_path(self) -> str:
        def safe(text: str) -> str:
            return "".join(c if c.isalnum() or c in " -_." else "_"
                           for c in text).strip()
        stem = safe(self._file_stem() if self._file_stem else "") or "design"
        folder = (self._start_dir() if self._start_dir else "") or ""
        table = safe(self._name).lower().replace(" ", "-")
        return str(Path(folder) / f"{stem}-{table}.csv")

    def export_dialog(self, *, full: bool = False,
                      plain: bool | None = None,
                      excel: bool | None = None) -> str | None:
        """Ask where to save and write the file. Returns the path, or
        ``None`` when cancelled or the write failed."""
        from fypa.viewer.theme import _file_dialog_options
        if plain is None:
            plain = self._plain_pref()
        if excel is None:
            excel = self._excel_pref()
        path, _ = QFileDialog.getSaveFileName(
            self._table.window(), f"Export {self._name}", self.default_path(),
            "CSV (*.csv);;All files (*)", options=_file_dialog_options())
        if not path:
            return None
        if not Path(path).suffix:
            path += ".csv"
        try:
            n = self.write_csv(path, full=full, plain=plain, excel=excel)
        except OSError as e:
            self._notify(f"Couldn't save: {e}")
            return None
        self._notify(f"Saved {n} row(s) of {self._name} to {path}.")
        return path

    # --- the button and its menu -------------------------------------------

    def _plain_pref(self) -> bool:
        if not self._numeric:
            return False
        from fypa.viewer.prefs import load_table_export_plain_numbers
        return load_table_export_plain_numbers()

    @staticmethod
    def _excel_pref() -> bool:
        from fypa.viewer.prefs import load_table_export_excel_text
        return load_table_export_excel_text()

    def build_menu(self, parent: QWidget | None = None) -> QMenu:
        menu = QMenu(parent or self._table)
        shown, total = self.counts()

        def n_rows(n: int) -> str:
            return f"{n} row" if n == 1 else f"{n} rows"

        if total is not None and total == shown:
            act = menu.addAction(f"Export to CSV… ({n_rows(shown)})")
            act.setEnabled(shown > 0)
            act.triggered.connect(lambda: self.export_dialog(full=False))
            copy_label = "Copy table"
        else:
            act = menu.addAction(f"Current view to CSV… ({n_rows(shown)})")
            act.setToolTip("Every row the current filters let through, "
                           "scrolled into sight or not.")
            act.setEnabled(shown > 0)
            act.triggered.connect(lambda: self.export_dialog(full=False))
            label = "Full table to CSV…"
            if total is not None:
                label += f" ({n_rows(total)})"
            act = menu.addAction(label)
            act.setToolTip("Every row, filters ignored.")
            act.setEnabled(total is None or total > 0)
            act.triggered.connect(lambda: self.export_dialog(full=True))
            copy_label = "Copy current view"
        menu.addSeparator()
        act = menu.addAction(copy_label)
        act.setToolTip("Tab-separated, heading row first - pastes straight "
                       "into a spreadsheet.")
        act.setEnabled(shown > 0)
        act.triggered.connect(
            lambda: self.copy_view(plain=self._plain_pref(),
                                   excel=self._excel_pref()))
        if self._numeric:
            from fypa.viewer.prefs import save_table_export_plain_numbers
            menu.addSeparator()
            plain = self._plain_pref()
            group = QActionGroup(menu)
            as_shown = menu.addAction("Numbers as shown")
            as_shown.setToolTip("The cell text: rounded as on screen, with "
                                "its ~ / ≥ / ✎ marks.")
            plain_act = menu.addAction("Numbers as plain values")
            plain_act.setToolTip("The value behind each cell: unrounded, no "
                                 "marks, blank where there is none. Units "
                                 "are in the column headings.")
            for a, on in ((as_shown, not plain), (plain_act, plain)):
                a.setCheckable(True)
                a.setChecked(on)
                group.addAction(a)
            plain_act.toggled.connect(save_table_export_plain_numbers)
        from fypa.viewer.prefs import save_table_export_excel_text
        menu.addSeparator()
        keep = menu.addAction("Keep text as text in Excel (+3V3, 0603)")
        keep.setToolTip(
            "Excel reads +3V3 as a formula (#NAME?), 0603 as 603 and 1-4 "
            "as a date. On: such cells are written as =\"+3V3\", which "
            "Excel shows as the text. Off: written as they are - for a "
            "file another program will read.")
        keep.setCheckable(True)
        keep.setChecked(self._excel_pref())
        keep.toggled.connect(save_table_export_excel_text)
        menu.setToolTipsVisible(True)
        return menu

    def open_menu(self, anchor: QWidget) -> None:
        menu = self.build_menu(anchor)
        menu.exec(anchor.mapToGlobal(QPoint(0, anchor.height())))
        menu.deleteLater()

    def make_button(self) -> QPushButton:
        btn = ChevronPushButton(BUTTON_TEXT)
        btn.setToolTip(
            f"Save the {self._name} table as CSV - the rows the filters "
            "show or all of them, in the current sort order - or copy it "
            "for pasting into a spreadsheet.")
        btn.clicked.connect(lambda: self.open_menu(btn))
        return btn


def viewer_table_export(viewer, table: QTableWidget, name: str,
                        **kwargs) -> TableCsvExport:
    """A :class:`TableCsvExport` wired to the viewer window: files default
    to ``<project>-<table>.csv`` in the design's folder, and the outcome is
    reported on the status bar."""
    from fypa.solve_quality import has_draft_result

    def draft() -> bool:
        comparison = (getattr(viewer, "_whatif_diff", None) or {}).get("metadata")
        return has_draft_result(getattr(viewer, "metadata", None), comparison)

    def stem() -> str:
        # Keep machine-readable headers and rows intact. Only the suggested
        # filename and the status message carry the approximation warning.
        metadata = getattr(viewer, "metadata", None) or {}
        name = str(metadata.get("project_name") or "design")
        return name + ("-draft-approximate" if draft() else "")

    def start_dir() -> str:
        fn = getattr(viewer, "_menu_start_dir", None)
        return fn() if fn is not None else ""

    def notify(msg: str) -> None:
        bar = getattr(viewer, "statusBar", None)
        if bar is not None:
            if draft():
                msg = f"Draft solve (approximate). {msg}"
            bar().showMessage(msg, 6000)

    return TableCsvExport(table, name=name, file_stem=stem,
                          start_dir=start_dir, notify=notify, **kwargs)
