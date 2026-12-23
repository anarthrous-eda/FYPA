"""An editable, ordered list of short strings: each row has an × to remove
it, rows drag to reorder, and a box below adds a new entry.

Used by Settings > Capacitor part number for the parameter names a part
number is read from; nothing in it is specific to that.
"""
from __future__ import annotations

from collections.abc import Sequence

from PySide6.QtCore import QEvent, QRect, QSize, Qt, Signal
from PySide6.QtGui import QColor, QKeySequence, QPainter, QPen, QShortcut
from PySide6.QtWidgets import (
    QAbstractItemView,
    QHBoxLayout,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QPushButton,
    QStyle,
    QStyledItemDelegate,
    QStyleOptionViewItem,
    QVBoxLayout,
    QWidget,
)

from fypa.viewer.theme import _T
from fypa.viewer.plain_text import plain

# Width of the clickable × area at the right of each row (px).
_X_W = 22


class _RemovableItemDelegate(QStyledItemDelegate):
    """Paints a row with an × at its right end; clicking the × asks for the
    row to be removed."""

    def __init__(self, on_remove, parent=None) -> None:
        super().__init__(parent)
        self._on_remove = on_remove

    @staticmethod
    def _x_rect(rect: QRect) -> QRect:
        return QRect(rect.right() - _X_W + 1, rect.top(), _X_W, rect.height())

    def sizeHint(self, option, index) -> QSize:
        s = super().sizeHint(option, index)
        return QSize(s.width() + _X_W, max(s.height(), 22))

    def paint(self, painter: QPainter, option, index) -> None:
        opt = QStyleOptionViewItem(option)
        self.initStyleOption(opt, index)
        # Background (selection / hover) over the whole row, text clear of the ×.
        style = opt.widget.style() if opt.widget is not None else None
        text = opt.text
        opt.text = ""
        if style is not None:
            style.drawControl(QStyle.CE_ItemViewItem, opt, painter, opt.widget)
        t = _T()
        text_rect = opt.rect.adjusted(6, 0, -_X_W, 0)
        painter.save()
        painter.setPen(QColor(t["fg"]))
        painter.drawText(text_rect, int(Qt.AlignVCenter | Qt.AlignLeft),
                         opt.fontMetrics.elidedText(text, Qt.ElideRight,
                                                    text_rect.width()))
        # The ×: muted, warning-coloured while the row is hovered.
        hovered = bool(opt.state & QStyle.State_MouseOver)
        xr = self._x_rect(opt.rect)
        c = xr.center()
        h = 4
        pen = QPen(QColor(t["warn_fg"] if hovered else t["fg_muted"]))
        pen.setWidthF(1.6)
        painter.setRenderHint(QPainter.Antialiasing, True)
        painter.setPen(pen)
        painter.drawLine(c.x() - h, c.y() - h, c.x() + h, c.y() + h)
        painter.drawLine(c.x() - h, c.y() + h, c.x() + h, c.y() - h)
        painter.restore()

    def editorEvent(self, event, model, option, index) -> bool:
        if (event.type() == QEvent.MouseButtonRelease
                and event.button() == Qt.LeftButton
                and self._x_rect(option.rect).contains(event.position().toPoint())):
            self._on_remove(index.row())
            return True
        return super().editorEvent(event, model, option, index)


class StringListEditor(QWidget):
    """Ordered list of unique (case-insensitive) strings with remove (×),
    drag-to-reorder, add, and an optional reset to ``defaults``.

    ``changed`` fires with the new list after every edit (not after
    :meth:`set_items`)."""

    changed = Signal(list)

    def __init__(self, items: Sequence[str] = (), *,
                 defaults: Sequence[str] | None = None,
                 placeholder: str = "Add…",
                 parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._defaults = list(defaults) if defaults is not None else None
        t = _T()
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(6)

        self.list = QListWidget(self)
        self.list.setItemDelegate(_RemovableItemDelegate(self._remove_row, self.list))
        self.list.setDragDropMode(QAbstractItemView.InternalMove)
        self.list.setDefaultDropAction(Qt.MoveAction)
        self.list.setSelectionMode(QAbstractItemView.SingleSelection)
        self.list.setMouseTracking(True)
        self.list.setStyleSheet(
            f"QListWidget {{ background-color: {t['bg_input']};"
            f"  border: 1px solid {t['border']}; }}"
            f"QListWidget::item:selected {{ background-color: {t['bg_selection']}; }}"
            f"QListWidget::item:hover {{ background-color: {t['bg_hover']}; }}")
        self.list.model().rowsMoved.connect(lambda *_: self._emit())
        # Delete / Backspace removes the selected row.
        for seq in (QKeySequence.Delete, QKeySequence(Qt.Key_Backspace)):
            sc = QShortcut(seq, self.list)
            sc.setContext(Qt.WidgetShortcut)
            sc.activated.connect(self._remove_selected)
        lay.addWidget(self.list)

        row = QHBoxLayout()
        row.setSpacing(6)
        self.add_edit = QLineEdit(self)
        self.add_edit.setPlaceholderText(placeholder)
        self.add_edit.returnPressed.connect(self._add_from_edit)
        self.add_btn = QPushButton("Add", self)
        self.add_btn.clicked.connect(self._add_from_edit)
        row.addWidget(self.add_edit, 1)
        row.addWidget(self.add_btn)
        lay.addLayout(row)
        self.reset_btn: QPushButton | None = None
        if self._defaults is not None:
            # On its own line so the add row stays as narrow as the list.
            self.reset_btn = QPushButton("Reset to defaults", self)
            self.reset_btn.clicked.connect(self._reset)
            lay.addWidget(self.reset_btn, 0, Qt.AlignLeft)
        self.set_items(items)

    # --- public -----------------------------------------------------------

    def items(self) -> list[str]:
        return [self.list.item(i).text() for i in range(self.list.count())]

    def set_items(self, items: Sequence[str]) -> None:
        """Replace the list without emitting ``changed``."""
        self.list.clear()
        seen: set[str] = set()
        for text in items:
            text = str(text).strip()
            if text and text.lower() not in seen:
                seen.add(text.lower())
                self._append(text)
        self._fit_width()

    # --- internals --------------------------------------------------------

    def _append(self, text: str) -> None:
        item = QListWidgetItem(text)
        item.setToolTip(plain(f"{text}\nDrag to change priority; × or Delete removes it."))
        item.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable | Qt.ItemIsDragEnabled)
        self.list.addItem(item)

    def _emit(self) -> None:
        self._fit_width()
        self.changed.emit(self.items())

    def _fit_width(self) -> None:
        """As wide as the longest entry (or the add box's placeholder) plus
        the ×, not the full width of whatever holds it, so the × sits near
        the text."""
        fm = self.list.fontMetrics()
        texts = [*self.items(), self.add_edit.placeholderText()]
        text_w = max((fm.horizontalAdvance(t) for t in texts), default=0)
        scroll_w = self.list.style().pixelMetric(QStyle.PM_ScrollBarExtent)
        list_w = (text_w + 6 + 16 + _X_W + scroll_w
                  + 2 * self.list.frameWidth() + 4)
        row_w = (fm.horizontalAdvance(self.add_edit.placeholderText()) + 24
                 + 6 + self.add_btn.sizeHint().width())
        self.setFixedWidth(max(list_w, row_w, 200))

    def _add_from_edit(self) -> None:
        text = self.add_edit.text().strip()
        if not text:
            return
        self.add_edit.clear()
        for i in range(self.list.count()):
            if self.list.item(i).text().lower() == text.lower():
                self.list.setCurrentRow(i)      # already there: point at it
                return
        self._append(text)
        self.list.setCurrentRow(self.list.count() - 1)
        self._emit()

    def _remove_row(self, row: int) -> None:
        if 0 <= row < self.list.count():
            self.list.takeItem(row)
            self._emit()

    def _remove_selected(self) -> None:
        self._remove_row(self.list.currentRow())

    def _reset(self) -> None:
        if self._defaults is None or self.items() == self._defaults:
            return
        self.set_items(self._defaults)
        self._emit()
