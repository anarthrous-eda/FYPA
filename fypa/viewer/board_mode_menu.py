"""Choose a Board field and its comparison in a single menu selection."""
from __future__ import annotations

from PySide6.QtCore import QEvent, QRect, QSignalBlocker, QSize, Qt, Signal
from PySide6.QtGui import QIcon, QPainter
from PySide6.QtWidgets import (
    QFrame, QGridLayout, QLabel, QMenu, QSizePolicy, QToolButton, QWidget, QWidgetAction,
)

from fypa.viewer.chevrons import ChevronComboBox
from fypa.viewer.plain_text import plain
from fypa.viewer.theme import _T
from fypa.viewer.viewer_icons import MODE_ICONS, icon

COMPARISON_ICONS = {"swipe": "swipe", "diff": "delta"}
_VIEWS = ("whatif", "swipe", "diff")


def _comparison_icon(key, enabled, active):
    t = _T()
    glyph = COMPARISON_ICONS[key]
    if enabled:
        return icon(glyph, t["accent" if active else "fg_label"])
    # Fusion's automatic greyscale has almost no effect on a neutral line icon.
    muted = QIcon()
    muted.addPixmap(icon(glyph, t["separator"]).pixmap(72, 72), QIcon.Mode.Disabled)
    return muted


class _FieldButton(QToolButton):
    """Keep the field icon at the left and the selection tick at the right."""

    def paintEvent(self, event):
        super().paintEvent(event)
        if self.isChecked():
            with QPainter(self) as painter:
                bounds = QRect(self.width() - 21, (self.height() - 16) // 2, 16, 16)
                icon("tick", _T()["accent"]).paint(painter, bounds)


class ComparisonGrid(QWidget):
    """A single widget action keeps the three targets for each field aligned."""

    chosen = Signal(int, str)

    def __init__(self, menu: QMenu, window):
        super().__init__(menu)
        self._menu = menu
        self._viewer = window
        self.cells = {}
        combo = window.mode_combo
        t = _T()
        self.setStyleSheet("""
            QLabel {{color:{fg_label}; font-weight:600; padding:3px 2px;}}
            QToolButton {{background:transparent; color:{fg}; border:1px solid transparent;
                         border-radius:4px; padding:0;}}
            QToolButton#fieldName {{padding:0 21px 0 4px;}}
            QToolButton:hover {{background:{bg_hover_strong};}}
            QToolButton:checked {{background:{bg_selection}; border-color:{accent};}}
            QToolButton:focus {{border-color:{accent};}}
            QToolButton:disabled {{color:{fg_dim};}}
            QComboBox {{background:{bg_alt}; color:{fg}; padding:4px 6px;
                        border:1px solid {border}; border-radius:4px;}}
            QComboBox:hover, QComboBox:focus {{border-color:{accent};}}
            QComboBox:disabled {{color:{fg_dim};}}
        """.format(**t))
        layout = QGridLayout(self)
        layout.setContentsMargins(4, 3, 4, 4)
        layout.setSpacing(2)
        for col, text in enumerate(("Mode", "Swipe", "Change")):
            label = QLabel(text)
            font = label.font()
            font.setPointSizeF(max(8., font.pointSizeF() - 1))
            label.setFont(font)
            if col:
                label.setAlignment(Qt.AlignCenter)
                layout.setColumnMinimumWidth(col, 42)
            else:
                label.setIndent(6)
            layout.addWidget(label, 0, col)
        rule = QFrame()
        rule.setFixedHeight(1)
        rule.setStyleSheet(f"background:{t['border']};")
        layout.addWidget(rule, 1, 0, 1, 3)

        for row in range(combo.count()):
            name = combo.itemText(row)
            item = combo.model().item(row)
            for col, key in enumerate(_VIEWS):
                if col == 0:
                    button = _FieldButton()
                    button.setObjectName("fieldName")
                    button.setToolButtonStyle(Qt.ToolButtonTextBesideIcon)
                    button.setText(name)
                    button.setIcon(icon(MODE_ICONS[name], t["accent"]))
                    button.setIconSize(QSize(18, 18))
                    button.setAccessibleName(f"{name}, scenario alone")
                    button.setToolTip(item.toolTip())
                    button.setEnabled(item.isEnabled())
                else:
                    button = QToolButton()
                    size = 22 if key == "swipe" else 18
                    button.setIconSize(QSize(size, size))
                button.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
                button.setFixedHeight(max(30, button.fontMetrics().height() + 10))
                button.setCheckable(True)
                button.clicked.connect(lambda _on=False, i=row, k=key: self._choose(i, k))
                button.installEventFilter(self)
                layout.addWidget(button, row + 2, col)
                self.cells[row, col] = button
        footer = combo.count() + 2
        line = QFrame()
        line.setFixedHeight(1)
        line.setStyleSheet(f"background:{t['border']};")
        layout.addWidget(line, footer, 0, 1, 3)
        caption = QLabel("Compare against")
        caption.setFont(font)
        caption.setIndent(2)
        layout.addWidget(caption, footer + 1, 0, 1, 3)
        self.reference = ChevronComboBox()
        caption.setBuddy(self.reference)
        self.reference.setAccessibleName("Compare against")
        self.reference.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
        layout.addWidget(self.reference, footer + 2, 0, 1, 3)
        self._refresh()
        self.reference.currentIndexChanged.connect(self._pick_reference)
        menu.installEventFilter(self)
        action = QWidgetAction(menu)
        action.setDefaultWidget(self)
        menu.addAction(action)

    def _pick_reference(self, index):
        if index >= 0:
            self._viewer._set_board_reference(self.reference.itemData(index))
            self._refresh()

    def _refresh(self):
        """Keep the popup open so a reference and field can be picked together."""
        w = self._viewer
        ref = w._board_reference_scenario()
        left = ref.name if ref else "Base design"
        right = w._whatif_selected().name
        with QSignalBlocker(self.reference):
            self.reference.clear()
            self.reference.addItem("Base design")
            for s in w._board_reference_options():
                self.reference.addItem(s.name, s.id)
                self.reference.setItemData(self.reference.count() - 1, plain(s.name), Qt.ToolTipRole)
            self.reference.setCurrentIndex(self.reference.findData(ref.id) if ref else 0)
            self.reference.setEnabled(self.reference.count() > 1)
            self.reference.setToolTip(plain(left if self.reference.isEnabled()
                                      else "Solve another scenario to choose a different reference."))

        combo = w.mode_combo
        view = w._whatif_view
        self._active = (combo.currentIndex(), _VIEWS.index(view) if view in _VIEWS else 0)
        for (row, col), button in self.cells.items():
            active = self._active == (row, col) and not w._roi_value_map
            button.setChecked(active)
            if not col:
                continue
            key, name = _VIEWS[col], combo.itemText(row)
            item = combo.model().item(row)
            supported = w._scenario_field_supported(name, (w.solution, w.metadata))
            enabled = item.isEnabled() and supported
            button.setEnabled(enabled)
            button.setIcon(_comparison_icon(key, enabled, active))
            title = "Swipe" if key == "swipe" else f"Change from {left}"
            button.setAccessibleName(f"{title}, {name}")
            if not supported:
                tip = ("Temperature requires electrothermal results in both runs."
                       if name == "Temperature" else f"{name} is available as a single view only.")
            elif not item.isEnabled():
                tip = item.toolTip()
            elif key == "swipe":
                tip = f"Swipe · {name} (2D)\nLeft · {left}\nRight · {right}"
            else:
                tip = f"Change · {name}\n{right} − {left}"
            button.setToolTip(plain(tip))

    def _choose(self, row, view):
        self._menu.close()
        self.chosen.emit(row, view)

    def eventFilter(self, obj, event):
        # The popup initially owns the keyboard. Once a cell has focus it
        # receives the keys directly. Escape and outside clicks stay with Qt.
        if event.type() != QEvent.KeyPress or not self.isVisible():
            return False
        if self.reference.hasFocus():
            return False
        row, col = next((pos for pos, b in self.cells.items() if b.hasFocus()), self._active)
        key = event.key()
        if key in (Qt.Key_Return, Qt.Key_Enter, Qt.Key_Space):
            self.cells[row, col].click()
            return True
        step = {Qt.Key_Left: (0, -1), Qt.Key_Right: (0, 1),
                Qt.Key_Up: (-1, 0), Qt.Key_Down: (1, 0)}.get(key)
        if step is None:
            return False
        while True:
            row, col = row + step[0], col + step[1]
            cell = self.cells.get((row, col))
            if cell is None:
                if step[0] > 0 and self.reference.isEnabled():
                    self.reference.setFocus(Qt.TabFocusReason)
                return True
            if cell.isEnabled():
                cell.setFocus(Qt.TabFocusReason)
                return True
