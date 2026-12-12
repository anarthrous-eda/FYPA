"""The wheel steps a spin box, combo box or slider only once it has focus."""
from __future__ import annotations

import os

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")


@pytest.fixture(scope="module")
def qapp():
    from PySide6.QtWidgets import QApplication

    from fypa.viewer.wheel_guard import install_wheel_guard
    app = QApplication.instance() or QApplication([])
    install_wheel_guard(app)
    return app


def _wheel(widget, steps: int = 1) -> None:
    from PySide6.QtCore import QPoint, QPointF, Qt
    from PySide6.QtGui import QWheelEvent
    from PySide6.QtWidgets import QApplication
    pos = QPointF(widget.rect().center())
    ev = QWheelEvent(pos, QPointF(widget.mapToGlobal(pos.toPoint())), QPoint(),
                     QPoint(0, 120 * steps), Qt.MouseButton.NoButton,
                     Qt.KeyboardModifier.NoModifier, Qt.ScrollPhase.NoScrollPhase, False)
    QApplication.sendEvent(widget, ev)


def _controls():
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QComboBox, QDoubleSpinBox, QSlider, QSpinBox
    spin = QSpinBox()
    spin.setRange(0, 100)
    spin.setValue(50)
    dspin = QDoubleSpinBox()
    dspin.setRange(0, 100)
    dspin.setValue(50)
    combo = QComboBox()
    combo.addItems(["a", "b", "c"])
    combo.setCurrentIndex(1)
    slider = QSlider(Qt.Orientation.Horizontal)
    slider.setRange(0, 100)
    slider.setValue(50)
    return [(spin, spin.value), (dspin, dspin.value),
            (combo, combo.currentIndex), (slider, slider.value)]


def test_unfocused_controls_ignore_the_wheel(qapp):
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QLineEdit, QVBoxLayout, QWidget
    page = QWidget()
    lay = QVBoxLayout(page)
    other = QLineEdit()
    lay.addWidget(other)
    controls = _controls()
    for w, _ in controls:
        lay.addWidget(w)
    page.show()
    qapp.processEvents()
    page.activateWindow()
    other.setFocus()
    qapp.processEvents()
    for w, value in controls:
        assert w.focusPolicy() != Qt.FocusPolicy.WheelFocus, type(w).__name__
        before = value()
        _wheel(w)
        assert value() == before, type(w).__name__
    page.close()


def test_focused_controls_take_the_wheel(qapp):
    from PySide6.QtWidgets import QVBoxLayout, QWidget
    page = QWidget()
    lay = QVBoxLayout(page)
    controls = _controls()
    for w, _ in controls:
        lay.addWidget(w)
    page.show()
    qapp.processEvents()
    page.activateWindow()
    for w, value in controls:
        w.setFocus()
        qapp.processEvents()
        if not w.hasFocus():
            pytest.skip("no keyboard focus on this platform")
        before = value()
        _wheel(w)
        assert value() != before, type(w).__name__
    page.close()


def test_scroll_bars_still_scroll_under_the_pointer(qapp):
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QScrollBar
    bar = QScrollBar(Qt.Orientation.Vertical)
    bar.setRange(0, 100)
    bar.setValue(50)
    bar.show()
    qapp.processEvents()
    _wheel(bar)
    assert bar.value() != 50
    bar.close()
