"""The mouse wheel changes a value control only when that control has focus.

Scrolling a page with the wheel used to change whichever spin box, combo box
or slider passed under the pointer (the Conditions tab's altitude and ambient,
the default dielectric). One application-wide filter stops that:

* such a control no longer takes focus from the wheel (``WheelFocus`` becomes
  ``StrongFocus``), so a wheel turn over it cannot make it active;
* a wheel turn over one that has no focus is passed up, unchanged, to its
  parents, so the page under it scrolls as if the control were not there.

Click a control (or Tab to it) and the wheel steps it as before. Scroll bars
are not value controls here: they still scroll under the pointer.
"""
from __future__ import annotations

from typing import TypeGuard

from PySide6.QtCore import QCoreApplication, QEvent, QObject, Qt
from PySide6.QtWidgets import (
    QAbstractSlider,
    QAbstractSpinBox,
    QApplication,
    QComboBox,
    QScrollBar,
    QWidget,
)

from fypa.viewer.heap import all_widgets

_GUARDED = (QAbstractSpinBox, QComboBox, QAbstractSlider)


def _is_guarded(obj: QObject) -> TypeGuard[QWidget]:
    return isinstance(obj, _GUARDED) and not isinstance(obj, QScrollBar)


def _no_wheel_focus(w: QWidget) -> None:
    if w.focusPolicy() == Qt.FocusPolicy.WheelFocus:
        w.setFocusPolicy(Qt.FocusPolicy.StrongFocus)


class WheelGuard(QObject):
    """Application event filter; see the module docstring."""

    def eventFilter(self, obj: QObject, ev: QEvent) -> bool:  # noqa: N802 (Qt naming)
        t = ev.type()
        if t == QEvent.Type.Wheel:
            if _is_guarded(obj) and not obj.hasFocus():
                # Ignored and filtered: Qt then offers the same event to the
                # parent widget, and so on up to the scroll area.
                ev.ignore()
                return True
        elif t == QEvent.Type.Polish:
            # Before the widget is first shown, so before any wheel reaches it.
            if _is_guarded(obj):
                _no_wheel_focus(obj)
        return False


_guard: WheelGuard | None = None


def install_wheel_guard(app: QCoreApplication | None = None) -> WheelGuard | None:
    """Install the guard on *app* (default: the running one), once."""
    global _guard
    app = app or QApplication.instance()
    if app is None:
        return None
    if _guard is not None and _guard.parent() is app:
        return _guard
    _guard = WheelGuard(app)
    app.installEventFilter(_guard)
    # Controls already polished before the guard was installed. Not
    # QApplication.allWidgets(): with the guard now on the application, a
    # garbage collection while PySide builds that list can free widgets still
    # in it (see fypa/viewer/heap.py).
    for w in all_widgets():
        if _is_guarded(w):
            _no_wheel_focus(w)
    return _guard
