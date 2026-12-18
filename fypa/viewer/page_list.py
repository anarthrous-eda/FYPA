# Adapted from FYTA fyta/viewer/page_list.py at be1b92b for FYPA display and controls.
# AGPL-3.0-or-later. See NOTICE.
"""A tab of pages behind a list on the left (the Conditions and Settings
tabs): each row of the list names its page and, at the right and dimmed,
says in a word how the page is set, so a page need not be opened to see it.
"""
from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QScrollArea,
    QStackedWidget,
    QStyle,
    QStyledItemDelegate,
    QVBoxLayout,
    QWidget,
)

from fypa.viewer.theme import _T
from fypa.viewer.theme import themed_style

#: On a row of the page list: the page's key, and a word on how it is set.
PAGE_ROLE = int(Qt.ItemDataRole.UserRole)
STATUS_ROLE = PAGE_ROLE + 1


class PageDelegate(QStyledItemDelegate):
    """A row of the page list: the page's name and, at the right and dimmed,
    a word on how it is set."""

    def paint(self, painter, option, index) -> None:
        super().paint(painter, option, index)
        status = index.data(STATUS_ROLE)
        if not status:
            return
        fm = option.fontMetrics
        name_w = fm.horizontalAdvance(str(index.data(Qt.ItemDataRole.DisplayRole))) + 18
        rect = option.rect.adjusted(name_w, 0, -8, 0)
        if rect.width() <= 0:
            return
        selected = bool(option.state & QStyle.StateFlag.State_Selected)
        painter.save()
        painter.setPen(QColor(_T()["fg" if selected else "fg_dim"]))
        painter.drawText(rect, int(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter),
                         fm.elidedText(str(status), Qt.TextElideMode.ElideRight, rect.width()))
        painter.restore()

    def sizeHint(self, option, index):
        size = super().sizeHint(option, index)
        size.setHeight(max(size.height(), 28))
        return size


class PagedTab(QWidget):
    """The list of pages on the left (``pages``), the chosen page on the
    right (``stack``). :meth:`add_page` adds one; :meth:`show_page` opens
    one by its key; :meth:`set_status` puts the words beside the names."""

    LIST_WIDTH = 220

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        outer = QHBoxLayout(self)
        outer.setSpacing(8)
        self.pages = QListWidget()
        self.pages.setFixedWidth(self.LIST_WIDTH)
        self.pages.setItemDelegate(PageDelegate(self.pages))
        self.pages.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        themed_style(self.pages, lambda t: (
            f"QListWidget {{ background-color: {t['bg_input']}; color: {t['fg']};"
            f"              border: 1px solid {t['border']}; outline: 0; }}"
            f"QListWidget::item {{ padding: 0 6px; }}"
            f"QListWidget::item:hover {{ background-color: {t['bg_hover']}; }}"
            f"QListWidget::item:selected {{ background-color: {t['bg_selection']};"
            f"                              color: {t['fg']}; }}"))
        outer.addWidget(self.pages)
        self.stack = QStackedWidget()
        outer.addWidget(self.stack, 1)
        self.pages.currentRowChanged.connect(self.stack.setCurrentIndex)

    def add_page(self, key: str, title: str) -> QVBoxLayout:
        """A page: its row in the list on the left and, on the right, a title
        bar over a scrolling body, whose layout is returned."""
        page = QWidget()
        pl = QVBoxLayout(page)
        pl.setContentsMargins(0, 0, 0, 0)
        pl.setSpacing(4)
        bar = QLabel(title)
        font = bar.font()
        font.setBold(True)
        font.setPointSizeF(font.pointSizeF() + 1)
        bar.setFont(font)
        themed_style(bar, lambda t: (
            f"QLabel {{ background-color: {t['bg_header']}; color: {t['fg']};"
            f"          border: 1px solid {t['border']}; padding: 6px 10px; }}"))
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        body = QWidget()
        lay = QVBoxLayout(body)
        scroll.setWidget(body)
        m = lay.contentsMargins()
        head = QHBoxLayout()
        head.setContentsMargins(m.left(), 0, m.right(), 0)    # lined up with the form
        head.addWidget(bar)
        pl.addLayout(head)
        pl.addWidget(scroll, 1)
        self.stack.addWidget(page)
        item = QListWidgetItem(title)
        item.setData(PAGE_ROLE, key)
        self.pages.addItem(item)
        if self.pages.count() == 1:
            self.pages.setCurrentRow(0)
        return lay

    def page_keys(self) -> list[str]:
        return [self.pages.item(i).data(PAGE_ROLE) for i in range(self.pages.count())]

    def show_page(self, key: str) -> None:
        """Open the page called *key*."""
        for i in range(self.pages.count()):
            if self.pages.item(i).data(PAGE_ROLE) == key:
                self.pages.setCurrentRow(i)
                return

    def set_status(self, status: dict[str, str]) -> None:
        """The word beside each page's name; a page not in *status* keeps
        its word."""
        for i in range(self.pages.count()):
            item = self.pages.item(i)
            key = item.data(PAGE_ROLE)
            if key in status:
                item.setData(STATUS_ROLE, status[key])
