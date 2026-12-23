# From FYTA fyta/viewer/swipe.py at ee12e84, adapted for FYPA fields.
# AGPL-3.0-or-later, see NOTICE.
"""A vertical field divider in logical canvas pixels."""
from __future__ import annotations

from PySide6.QtCore import QEvent, QPointF, QRect, Qt
from PySide6.QtGui import QColor, QPainter, QPen, QRegion
from PySide6.QtWidgets import QAbstractSlider

from fypa.gl_mesh_viewer import GLMeshViewer
from fypa.viewer.plain_text import plain


class SwipeHandle(QAbstractSlider):
    """Only the line and handle take mouse input. Pan and zoom elsewhere as usual."""

    def __init__(self, canvas: GLMeshViewer) -> None:
        super().__init__(canvas)
        self.canvas = canvas
        self.setOrientation(Qt.Orientation.Horizontal)
        self.setRange(0, 10000)
        self.setSingleStep(100)
        self.setPageStep(1000)
        self.setValue(5000)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setCursor(Qt.CursorShape.SplitHCursor)
        self.set_runs("Base design", "Scenario")
        self.valueChanged.connect(self._move)
        self.hide()
        canvas.installEventFilter(self)

    def set_runs(self, left: str, right: str) -> None:
        self.setAccessibleName(f"{left} on the left, {right} on the right")
        self.setToolTip(plain(f"Left · {left}\nRight · {right}\nDrag to compare. Double-click to centre. "
                        "Left and Right move 1%, Shift moves 10%. Home shows the right, End the left."))

    @property
    def fraction(self) -> float:
        return self.value() / self.maximum()

    def show_split(self, active: bool) -> None:
        if active:
            self._place()
        self.setVisible(active)

    def _move(self) -> None:
        self._place()
        self.canvas.set_swipe_position(self.fraction)

    def _place(self) -> None:
        # Keep the whole grip reachable at both ends while revealing 100% of a run.
        h = self.canvas.height()
        w = self.canvas.width()
        x = round(w * self.fraction)
        cx = max(21, min(w - 21, x))
        self.setGeometry(cx - 43, 0, 86, h)
        self._line = x - self.x()
        self._y = round(0.69 * h)
        self.setMask(QRegion(QRect(self._line - 5, 80, 11, max(0, h - 130)))
                     | QRegion(QRect(22, self._y - 21, 42, 42), QRegion.RegionType.Ellipse))
        self.update()

    def eventFilter(self, obj, event) -> bool:  # noqa: N802
        if obj is self.canvas and event.type() == QEvent.Type.Resize and not self.isHidden():
            self._place()
        return False

    def event(self, event) -> bool:
        if event.type() == QEvent.Type.ShortcutOverride and event.key() in (
                Qt.Key.Key_Left, Qt.Key.Key_Right, Qt.Key.Key_Home, Qt.Key.Key_End):
            event.accept()  # Home normally fits the board.
            return True
        return super().event(event)

    def keyPressEvent(self, event) -> None:  # noqa: N802
        if event.key() in (Qt.Key.Key_Left, Qt.Key.Key_Right):
            big = event.modifiers() & Qt.KeyboardModifier.ShiftModifier
            step = self.pageStep() if big else self.singleStep()
            self.setValue(self.value() + (step if event.key() == Qt.Key.Key_Right else -step))
        else:
            super().keyPressEvent(event)

    def mousePressEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.MouseButton.LeftButton:
            self.setSliderDown(True)
            self._start = self.value()
            self._origin = event.globalPosition().x()
            event.accept()
        else:
            event.ignore()

    def mouseMoveEvent(self, event) -> None:  # noqa: N802
        if self.isSliderDown():
            dx = event.globalPosition().x() - self._origin
            self.setValue(self._start + round(dx * self.maximum() / max(1, self.canvas.width())))
        elif event.buttons():
            event.ignore()  # A pan or zoom: the canvas had the press.

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.MouseButton.LeftButton:
            self.mouseMoveEvent(event)
            self.setSliderDown(False)
            event.accept()
        else:
            event.ignore()  # Or the canvas's pan or zoom never ends.

    def mouseDoubleClickEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.MouseButton.LeftButton:
            self.setSliderDown(False)
            self.setValue(self.maximum() // 2)

    def wheelEvent(self, event) -> None:  # noqa: N802
        event.ignore()  # Zoom belongs to the canvas.

    def paintEvent(self, event) -> None:  # noqa: N802
        with QPainter(self) as p:
            p.setRenderHint(QPainter.RenderHint.Antialiasing)
            dark = QColor("#17263c")
            white = QColor("#fafcff")
            if 0 < self.value() < self.maximum():
                for colour, width in ((QColor(12, 24, 40, 145), 4), (white, 1.8)):
                    p.setPen(QPen(colour, width))
                    p.drawLine(self._line, 80, self._line, self.height() - 50)
            p.translate(43, self._y)
            p.setPen(QPen(dark, 1.6))
            p.setBrush(QColor("#ffca90") if self.hasFocus() else white)
            p.drawEllipse(QPointF(), 18, 18)
            p.setPen(QPen(dark, 2.2))
            for side in (-1, 1):
                p.drawLine(4 * side, -5, 9 * side, 0)
                p.drawLine(4 * side, 5, 9 * side, 0)
