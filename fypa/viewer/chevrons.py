# Adapted from FYTA bench_widgets.py and fypa_copies/table_export.py at ee12e84.
# AGPL-3.0-or-later. See NOTICE.
"""Scalable menu and disclosure arrows, independent of the UI font."""

from PySide6.QtCore import QPointF, QRect, QSize, Qt
from PySide6.QtGui import QIcon, QPainter, QPen, QPolygonF
from PySide6.QtWidgets import (
    QComboBox, QPushButton, QStyle, QStyleOptionButton, QStyleOptionToolButton,
    QStylePainter, QToolButton,
)

_EXTRA = 16  # Eight logical pixels for the mark and eight for the gap.


def _draw(painter, button, x, *, right=False):
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    pen = QPen(button.palette().buttonText().color(), 1.6)
    pen.setCapStyle(Qt.PenCapStyle.RoundCap)
    pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
    painter.setPen(pen)
    painter.translate(x, button.height() / 2)
    if right:
        painter.rotate(-90)
    painter.drawPolyline(QPolygonF([QPointF(-4, -2), QPointF(0, 2), QPointF(4, -2)]))


class ChevronComboBox(QComboBox):
    """A picker with the same scalable mark as the Board menu button."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setStyleSheet("QComboBox::drop-down {border:none; width:22px;}"
                           "QComboBox::down-arrow {image:none; width:0; height:0;}")

    def paintEvent(self, event):
        super().paintEvent(event)
        with QPainter(self) as painter:
            _draw(painter, self, self.width() - 13)


class ChevronToolButton(QToolButton):
    """A menu button, or a disclosure when checkable. Keep the icon in compact mode."""

    _trailing_icon: QIcon | None = None

    def set_trailing_icon(self, icon: QIcon | None) -> None:
        """Optional state indicator between the button's label and chevron."""
        if self._trailing_icon is not icon:
            self._trailing_icon = icon
            self.updateGeometry()
            self.update()

    def _label_inset(self) -> int:
        return _EXTRA + (24 if self._trailing_icon is not None else 0)

    def sizeHint(self) -> QSize:
        return super().sizeHint() + QSize(self._label_inset(), 0)

    def paintEvent(self, event):
        opt = QStyleOptionToolButton()
        self.initStyleOption(opt)
        # Have Qt draw the full button with its usual hover/pressed state,
        # then centre its label in the remaining space without a second arrow.
        opt.features &= ~QStyleOptionToolButton.ToolButtonFeature.HasMenu
        bounds = self.style().subControlRect(
            QStyle.ComplexControl.CC_ToolButton, opt, QStyle.SubControl.SC_ToolButton, self)
        label = QStyleOptionToolButton(opt)
        opt.text = ""
        opt.icon = QIcon()
        with QStylePainter(self) as painter:
            painter.drawComplexControl(QStyle.ComplexControl.CC_ToolButton, opt)
            label.rect.adjust(0, 0, -self._label_inset(), 0)
            if label.toolButtonStyle == Qt.ToolButtonStyle.ToolButtonTextBesideIcon:
                # Qt left-aligns icon-and-text labels. Restore the style's inset.
                label.rect.setLeft(max(0, (label.rect.width() - self.iconSize().width()
                                           - self.fontMetrics().horizontalAdvance(self.text())) // 2 - 6))
            painter.drawControl(QStyle.ControlElement.CE_ToolButtonLabel, label)
            x = bounds.right() - 12 if self.text() else self.width() / 2
            if self._trailing_icon is not None:
                self._trailing_icon.paint(painter, QRect(int(x) - 32, (self.height() - 22) // 2, 22, 22))
            _draw(painter, self, x, right=self.isCheckable() and not self.isChecked())


class ChevronPushButton(QPushButton):
    """A push button whose click opens a menu built on demand."""

    def sizeHint(self) -> QSize:
        return super().sizeHint() + QSize(_EXTRA, 0)

    def paintEvent(self, event):
        opt = QStyleOptionButton()
        self.initStyleOption(opt)
        with QStylePainter(self) as painter:
            painter.drawControl(QStyle.ControlElement.CE_PushButtonBevel, opt)
            opt.rect.adjust(0, 0, -_EXTRA, 0)
            painter.drawControl(QStyle.ControlElement.CE_PushButtonLabel, opt)
            # Keep the mark beside the text even in a stretched layout.
            width = self.fontMetrics().horizontalAdvance(self.text())
            _draw(painter, self, (self.width() + width + _EXTRA) / 2 - 4)
