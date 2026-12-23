"""Export Settings… / Import Settings… (File menu and the Settings tab's
Share settings box): the file dialogs and the import preview
(:mod:`fypa.viewer.settings_file` does the work)."""
from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QHeaderView,
    QLabel,
    QMessageBox,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from fypa.viewer import settings_file as sf
from fypa.viewer.plain_text import plain
from fypa.viewer.theme import _T, _file_dialog_options


class ImportSettingsDialog(QDialog):
    """The settings in the file that differ from the current ones, each with
    a tick: OK saves the ticked ones. Nothing changes before that."""

    C_TICK, C_NAME, C_NOW, C_FILE = range(4)

    def __init__(self, parsed: sf.SettingsFile, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.parsed = parsed
        self._changes = parsed.differing
        self.setWindowTitle("Import Settings")
        self.resize(820, 460)
        lay = QVBoxLayout(self)
        src = parsed.path.name
        if parsed.app or parsed.exported:
            src += " (" + ", ".join(x for x in (parsed.app, parsed.exported) if x) + ")"
        same = len(parsed.changes) - len(self._changes)
        head = QLabel(plain(f"From {src}. {len(self._changes)} setting(s) differ from yours"
                      + (f"; {same} are the same and are left as they are." if same else ".")
                      + " Untick any you want to keep."))
        head.setWordWrap(True)
        lay.addWidget(head)

        t = self.table = QTableWidget(len(self._changes), 4)
        t.setHorizontalHeaderLabels(["", "Setting", "Yours", "In the file"])
        t.verticalHeader().setVisible(False)
        t.setEditTriggers(QTableWidget.NoEditTriggers)
        t.setSelectionMode(QTableWidget.NoSelection)
        hh = t.horizontalHeader()
        hh.setSectionResizeMode(self.C_TICK, QHeaderView.ResizeToContents)
        hh.setSectionResizeMode(self.C_NAME, QHeaderView.ResizeToContents)
        hh.setSectionResizeMode(self.C_NOW, QHeaderView.Stretch)
        hh.setSectionResizeMode(self.C_FILE, QHeaderView.Stretch)
        for r, c in enumerate(self._changes):
            tick = QTableWidgetItem("")
            tick.setFlags(Qt.ItemIsUserCheckable | Qt.ItemIsEnabled)
            tick.setCheckState(Qt.Checked)
            t.setItem(r, self.C_TICK, tick)
            t.setItem(r, self.C_NAME, QTableWidgetItem(c.setting.label))
            for col, value in ((self.C_NOW, c.current), (self.C_FILE, c.incoming)):
                text = c.setting.show(value)
                item = QTableWidgetItem(text)
                item.setToolTip(plain(text))
                t.setItem(r, col, item)
        t.itemChanged.connect(self._refresh_ok)
        lay.addWidget(t, 1)

        if parsed.notes:
            notes = QLabel(plain("\n".join(parsed.notes)))
            notes.setWordWrap(True)
            notes.setStyleSheet(f"QLabel {{ color: {_T()['fg_muted']}; }}")
            lay.addWidget(notes)

        self.buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        self.buttons.accepted.connect(self.accept)
        self.buttons.rejected.connect(self.reject)
        lay.addWidget(self.buttons)
        self._refresh_ok()

    def chosen(self) -> list[sf.Change]:
        return [c for r, c in enumerate(self._changes)
                if self.table.item(r, self.C_TICK).checkState() == Qt.Checked]

    def _refresh_ok(self, *_args) -> None:
        n = len(self.chosen())
        ok = self.buttons.button(QDialogButtonBox.Ok)
        ok.setText(f"Import {n} Setting(s)")
        ok.setEnabled(n > 0)


def export_settings_interactive(parent: QWidget, start_dir: str = "") -> Path | None:
    """Ask where, then write the settings file. Returns the path written."""
    start = str(Path(start_dir) / sf.DEFAULT_NAME) if start_dir else sf.DEFAULT_NAME
    path, _ = QFileDialog.getSaveFileName(parent, "Export Settings", start, sf.FILE_FILTER,
                                          options=_file_dialog_options())
    if not path:
        return None
    try:
        return sf.export_settings(path)
    except OSError as e:
        QMessageBox.warning(parent, "Export Settings",
                            plain(f"Could not write {Path(path).name}: {e.strerror or e}."))
        return None


def import_settings_interactive(parent: QWidget, start_dir: str = "") -> list[str] | None:
    """Ask for a file, preview it, save the settings chosen. Returns the
    labels of the settings saved (None when nothing was imported)."""
    path, _ = QFileDialog.getOpenFileName(parent, "Import Settings", start_dir,
                                          sf.FILE_FILTER, options=_file_dialog_options())
    if not path:
        return None
    try:
        parsed = sf.read_settings_file(path)
    except sf.SettingsFileError as e:
        QMessageBox.warning(parent, "Import Settings", plain(str(e)))
        return None
    if not parsed.differing:
        extra = ("\n\n" + "\n".join(parsed.notes)) if parsed.notes else ""
        QMessageBox.information(parent, "Import Settings",
                                plain(f"Every setting in {parsed.path.name} is the same as "
                                f"yours already; nothing to import.{extra}"))
        return None
    dlg = ImportSettingsDialog(parsed, parent)
    if dlg.exec() != QDialog.Accepted:
        return None
    return sf.apply_changes(dlg.chosen())
