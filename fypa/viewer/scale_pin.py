# Adapted from FYTA fyta/viewer/bench_widgets.py at be1b92b for FYPA display and controls.
# AGPL-3.0-or-later. See NOTICE.
from PySide6.QtCore import QEvent, Qt
from PySide6.QtGui import QColor, QPainter, QPen
from PySide6.QtWidgets import QWidget


class Pin(QWidget):
    """A transparent marker above the live gradient, leaving range editing intact."""

    def __init__(self, win):
        self.bar = win.scale_controller.bar
        super().__init__(self.bar)
        self.win = win
        self.setGeometry(self.bar.rect())
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.value = None
        self.pinned = False
        self.dragging = False
        self.bar.setToolTip(
            self.bar.toolTip() + "\nShift+drag to pin a value. Right-click to release."
        )
        self.bar.installEventFilter(self)

    def clear(self):
        self.pinned = self.dragging = False
        self.value = None
        self.update()

    def follow(self, value):
        if not self.pinned and self.isVisible():
            self.value = value
            self.update()

    def eventFilter(self, obj, event):
        if event.type() == QEvent.Type.Resize:
            self.setGeometry(obj.rect())
        if event.type() == QEvent.Type.MouseButtonPress:
            if event.button() == Qt.MouseButton.RightButton:
                self.clear()
                return True
            if (
                event.button() == Qt.MouseButton.LeftButton
                and event.modifiers() & Qt.KeyboardModifier.ShiftModifier
            ):
                self.dragging = True
        if self.dragging and event.type() in (
            QEvent.Type.MouseButtonPress,
            QEvent.Type.MouseMove,
            QEvent.Type.MouseButtonRelease,
        ):
            self.pinned = True
            self.value = self.bar._x_to_value(event.position().x())
            self.dragging = event.type() != QEvent.Type.MouseButtonRelease
            self.update()
            return True
        return False

    def paintEvent(self, event):
        if self.value is None:
            return
        lo, hi = self.bar.dataRange()
        if not lo <= self.value <= hi:
            return
        x = round(self.bar._value_to_x(self.value))
        strip = self.bar._strip_rect()
        with QPainter(self) as p:
            for colour, width in [("#101b2c", 4), ("#ffffff", 2)]:
                p.setPen(QPen(QColor(colour), width))
                p.drawLine(x, int(strip.top()) - 3, x, int(strip.bottom()) + 3)
            if self.pinned:
                divisor, unit = self.bar._display_unit()
                text = f"{self.value / divisor:.4g} {unit}"
                tw = p.fontMetrics().horizontalAdvance(text) + 10
                p.fillRect(self.width() - tw - 5, 4, tw, 20, QColor("#cbe3ff"))
                p.setPen(QColor("#132131"))
                p.drawText(self.width() - tw, 18, text)
