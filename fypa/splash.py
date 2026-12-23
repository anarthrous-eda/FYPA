"""The panel shown while FYPA loads: the Copperhead logo and what it is doing.

:func:`show` puts it up before anything heavy is imported, :func:`step` changes
the words in the status pill between two imports, and :func:`close` takes it
down once a window is open. Each does nothing without PySide6, or when no
panel is up, so a caller never has to check.

Nothing here may import numpy, the solver or the viewer at module level.
"""
from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

_ASSETS = Path(__file__).resolve().parent.parent / "assets"

# The panel, in px at 100 %. The window is larger by _SHADOW on every side.
_WIDTH, _HEIGHT, _RADIUS, _SHADOW = 720, 343, 8, 24
_GEM = (160.0, 31.0)            # width, top
_WORDMARK = (399.0, 158.0)
_FYPA = (72.0, 301.0)
_PILL = (290.0, 251.0, 30.0)    # width, top, height

# FYPA's dark theme and the logo's copper. The panel is dark in both themes:
# the logo's lettering is white.
_PANEL, _BORDER = "#1f1f1f", "#444444"
_PILL_BG, _PILL_BORDER, _PILL_FILL = "#2b2b2b", "#4a4a4a", "#57402f"
_TEXT, _DOT = "#e6e6e6", "#F29455"

_app: Any = None
_window: Any = None


def is_open() -> bool:
    return _window is not None


def show(text: str) -> None:
    """Put the panel up, and make the QApplication it needs."""
    global _app, _window
    try:
        from PySide6.QtWidgets import QApplication

        from fypa.surface_format import _install_default_surface_format
        from fypa.viewer.assets import _set_windows_app_user_model_id
    except ImportError:
        return                  # the command line says what is missing
    if _window is not None or QApplication.instance() is not None:
        return
    # Both have to come before the first window.
    _install_default_surface_format()
    _set_windows_app_user_model_id()
    _app = QApplication(sys.argv)
    _window = _make_window()
    _window.text = text         # the first paint comes before step()
    _window.show()
    step(text, 0.0)


def step(text: str, done: float) -> None:
    """Say what is loading now, and how much is loaded (0 to 1)."""
    if _window is None:
        return
    _window.text, _window.done = text, done
    _window.repaint()
    from PySide6.QtCore import QEventLoop
    _app.processEvents(QEventLoop.ProcessEventsFlag.ExcludeUserInputEvents)


def close() -> None:
    global _window
    if _window is not None:
        _window.close()
        _window.deleteLater()
        _window = None


def _make_window() -> Any:
    from PySide6.QtCore import QPointF, QRectF, Qt
    from PySide6.QtGui import QColor, QCursor, QGuiApplication, QPainter, QPainterPath, QPixmap
    from PySide6.QtSvg import QSvgRenderer
    from PySide6.QtWidgets import QWidget

    panel = QRectF(_SHADOW, _SHADOW, _WIDTH, _HEIGHT)

    def centred(width: float, top: float, height: float) -> QRectF:
        return QRectF(panel.center().x() - width / 2, panel.top() + top, width, height)

    def background(dpr: float) -> QPixmap:
        """All that doesn't change: the shadow, the panel and the logo."""
        pixmap = QPixmap(round((_WIDTH + 2 * _SHADOW) * dpr),
                         round((_HEIGHT + 2 * _SHADOW) * dpr))
        pixmap.setDevicePixelRatio(dpr)
        pixmap.fill(Qt.GlobalColor.transparent)
        p = QPainter(pixmap)
        p.setRenderHints(QPainter.RenderHint.Antialiasing
                         | QPainter.RenderHint.SmoothPixmapTransform)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor(0, 0, 0, 7))
        for grow in range(_SHADOW - 6, 0, -1):
            p.drawRoundedRect(panel.adjusted(-grow, 6 - grow, grow, 6 + grow),
                              _RADIUS + grow, _RADIUS + grow)
        p.setPen(QColor(_BORDER))
        p.setBrush(QColor(_PANEL))
        p.drawRoundedRect(panel.adjusted(0.5, 0.5, -0.5, -0.5), _RADIUS, _RADIUS)
        for name, (width, top) in (("copperhead_gem.svg", _GEM),
                                   ("copperhead_wordmark.svg", _WORDMARK)):
            svg = QSvgRenderer(str(_ASSETS / name))
            size = svg.viewBoxF().size()
            if svg.isValid() and size.width() > 0:
                svg.render(p, centred(width, top, width * size.height() / size.width()))
        mark = QPixmap(str(_ASSETS / "fypa_text_only_no_triangles.png"))
        if not mark.isNull():
            tint = QPainter(mark)
            tint.setCompositionMode(QPainter.CompositionMode.CompositionMode_SourceIn)
            tint.fillRect(mark.rect(), QColor(_TEXT))
            tint.end()
            width, top = _FYPA
            mark = mark.scaledToWidth(round(width * dpr),
                                      Qt.TransformationMode.SmoothTransformation)
            p.setOpacity(0.6)
            box = centred(width, top, width * mark.height() / mark.width())
            p.drawPixmap(box, mark, QRectF(mark.rect()))
        p.end()
        return pixmap

    class SplashWindow(QWidget):
        def __init__(self) -> None:
            super().__init__(None, Qt.WindowType.SplashScreen
                             | Qt.WindowType.FramelessWindowHint)
            # For the rounded corners and the shadow.
            self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
            self.setWindowTitle("FYPA")
            self.text, self.done = "", 0.0
            self._background: QPixmap | None = None
            self.setFixedSize(_WIDTH + 2 * _SHADOW, _HEIGHT + 2 * _SHADOW)
            screen = (QGuiApplication.screenAt(QCursor.pos())
                      or QGuiApplication.primaryScreen())
            if screen is not None:
                box = self.rect()
                box.moveCenter(screen.availableGeometry().center())
                self.move(box.topLeft())

        def paintEvent(self, _event) -> None:  # noqa: N802
            dpr = self.devicePixelRatioF()
            if self._background is None or self._background.devicePixelRatio() != dpr:
                self._background = background(dpr)
            p = QPainter(self)
            p.setRenderHint(QPainter.RenderHint.Antialiasing)
            p.drawPixmap(0, 0, self._background)
            width, top, height = _PILL
            pill = centred(width, top, height).adjusted(0.5, 0.5, -0.5, -0.5)
            shape = QPainterPath()
            shape.addRoundedRect(pill, pill.height() / 2, pill.height() / 2)
            p.fillPath(shape, QColor(_PILL_BG))
            filled = QPainterPath()
            filled.addRect(QRectF(pill.left(), pill.top(),
                                  pill.width() * self.done, pill.height()))
            p.fillPath(shape.intersected(filled), QColor(_PILL_FILL))
            p.setPen(QColor(_PILL_BORDER))
            p.drawPath(shape)
            font = self.font()
            font.setPixelSize(13)
            p.setFont(font)
            text_width = p.fontMetrics().horizontalAdvance(self.text)
            left = pill.center().x() - (text_width + 18) / 2
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QColor(_DOT))
            p.drawEllipse(QPointF(left + 4, pill.center().y()), 4, 4)
            p.setPen(QColor(_TEXT))
            p.drawText(QRectF(left + 18, pill.top(), text_width + 2, pill.height()),
                       Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft, self.text)
            p.end()

    return SplashWindow()
