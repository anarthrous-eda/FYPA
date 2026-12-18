"""Toast notifications for the main window, in place of a status bar.

A ``QStatusBar`` keeps its strip along the bottom of the window once it has
been shown, message or not, taking that height from the board for good. The
window's ``statusBar()`` returns a :class:`ToastBar` instead: the same
``showMessage`` / ``clearMessage`` calls float a small card in the bottom-right
corner of the board view, which goes away after its timeout or when its × is
clicked, and takes no room in the layout.

Cards stack upward from that corner: the status message keeps the bottom slot
(a new one replaces it, as on a status bar) and :meth:`ToastBar.notify` adds
further cards above it. :meth:`ToastBar.progress` shows a card with a progress
bar for a long job, updated in place, and :meth:`ToastBar.end_progress`
turns it into a closing message.
"""
from __future__ import annotations

import html

from PySide6.QtCore import QEvent, QObject, QPoint, Qt, QTimer
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QProgressBar,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from fypa.viewer.theme import _T

_TEXT_WIDTH_PX = 300   # widest a card's text gets before it wraps
_EDGE_GAP_PX = 14      # gap to the right and bottom edges of the anchor
_STACK_GAP_PX = 8      # gap between stacked cards
_CLOSE_PX = 22
_STRIPE_PX = 4         # the stripe down a card's left edge
_PROGRESS_WIDTH_PX = 240  # a progress card's text width: fixed, so the card
                          # does not change size as its count goes up
_BAR_PX = 4            # a progress card's bar height


class _Toast(QFrame):
    """One card: wrapped text, an optional progress bar under it and a ×
    button."""

    def __init__(self, window, on_close) -> None:
        super().__init__(window)
        self.setObjectName("fypaToast")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        #: The :meth:`ToastBar.progress` key of a progress card, else None.
        self.key: str | None = None
        row = QHBoxLayout(self)
        row.setContentsMargins(12, 8, 6, 8)
        row.setSpacing(8)
        # Its own size is cached apart from the row's: see _resize.
        column = self._column = QVBoxLayout()
        column.setContentsMargins(0, 0, 0, 0)
        column.setSpacing(6)
        self.label = QLabel(self)
        self.label.setTextFormat(Qt.TextFormat.PlainText)
        self.label.setWordWrap(True)
        self.label.linkActivated.connect(self._on_link_clicked)
        self._on_link = None
        self._on_close = on_close
        column.addWidget(self.label)
        self.bar = QProgressBar(self)
        self.bar.setTextVisible(False)
        self.bar.setFixedHeight(_BAR_PX)
        self.bar.hide()
        column.addWidget(self.bar)
        row.addLayout(column, 1)
        close = QToolButton(self)
        close.setText("✕")
        close.setToolTip("Dismiss")
        close.setCursor(Qt.CursorShape.PointingHandCursor)
        close.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        close.setFixedSize(_CLOSE_PX, _CLOSE_PX)
        close.clicked.connect(lambda: on_close(self))
        row.addWidget(close, 0, Qt.AlignmentFlag.AlignTop)
        self.timer = QTimer(self)
        self.timer.setSingleShot(True)
        self.timer.timeout.connect(lambda: on_close(self))
        self.hide()

    def _on_link_clicked(self, _href: str) -> None:
        on_link = self._on_link
        self._on_close(self)
        if on_link is not None:
            on_link()

    def _restyle(self) -> dict:
        t = _T()
        self.setStyleSheet(
            f"QFrame#fypaToast {{ background: {t['toast_bg']}; "
            f"border: 1px solid {t['toast_border']}; "
            f"border-left: {_STRIPE_PX}px solid {t['toast_stripe']}; "
            "border-radius: 6px; }"
            f"QFrame#fypaToast QLabel {{ color: {t['toast_fg']}; "
            "background: transparent; border: none; }"
            "QFrame#fypaToast QToolButton { background: transparent; "
            f"border: none; border-radius: 4px; color: {t['toast_close']}; }}"
            "QFrame#fypaToast QToolButton:hover { "
            f"background: {t['toast_hover']}; color: {t['toast_fg']}; }}"
            f"QFrame#fypaToast QProgressBar {{ background: {t['toast_hover']}; "
            "border: none; border-radius: 2px; }"
            "QFrame#fypaToast QProgressBar::chunk { "
            f"background: {t['toast_stripe']}; border-radius: 2px; }}"
        )
        return t

    def _resize(self) -> None:
        """Fit the card to its text: the text's column is a layout of its
        own, whose cached size a change of the text's width does not clear,
        so a short message after a long one would keep the long one's width."""
        self._column.invalidate()
        self.adjustSize()

    def set_progress(self, text: str, value: int | None, maximum: int | None) -> None:
        """Show ``text`` over a bar ``value`` of ``maximum`` full, or a busy
        bar when either is None. No timeout: the card stays until it is
        ended or closed."""
        if not self.bar.isVisibleTo(self):  # becoming a progress card: not each update
            self._restyle()
            self._on_link = None
            self.label.setTextFormat(Qt.TextFormat.PlainText)
            self.label.setFixedWidth(_PROGRESS_WIDTH_PX)
        self.label.setText(text)
        if value is None or maximum is None or maximum <= 0:
            self.bar.setRange(0, 0)
        else:
            self.bar.setRange(0, int(maximum))
            self.bar.setValue(max(0, min(int(value), int(maximum))))
        self.bar.show()
        self.timer.stop()
        self._resize()

    def set_message(self, text: str, timeout_ms: int, *,
                    link: str = "", on_link=None) -> None:
        """``link``: a part of ``text`` to show as an underlined link;
        clicking it closes the card and calls ``on_link``."""
        t = self._restyle()
        self.bar.hide()
        before, found, after = text.partition(link) if link else (text, "", "")
        if found and on_link is not None:
            self._on_link = on_link
            self.label.setTextFormat(Qt.TextFormat.RichText)
            self.label.setText(
                f"{html.escape(before)}<a href='#' style='color: "
                f"{t['toast_fg']}; text-decoration: underline;'>"
                f"{html.escape(found)}</a>{html.escape(after)}")
        else:
            self._on_link = None
            self.label.setTextFormat(Qt.TextFormat.PlainText)
            self.label.setText(text)
        # A short message keeps its own width; a long one wraps into a card.
        text_w = self.label.fontMetrics().horizontalAdvance(text) + 4
        self.label.setFixedWidth(max(40, min(text_w, _TEXT_WIDTH_PX)))
        self._resize()
        if timeout_ms and timeout_ms > 0:
            self.timer.start(int(timeout_ms))
        else:
            self.timer.stop()


class ToastBar(QObject):
    """The slice of ``QStatusBar`` the viewer uses, shown as toasts.

    ``showMessage`` behaves as on a status bar - one message, a new one
    replacing the one showing. ``timeout_ms`` of 0 keeps it until it is
    cleared, replaced or closed by the user."""

    def __init__(self, window) -> None:
        super().__init__(window)
        self._window = window
        self._status: _Toast | None = None
        self._extra: list[_Toast] = []     # oldest first; stacked above
        self._progress: dict[str, _Toast] = {}  # progress cards, by key
        self._dismissed: set[str] = set()       # progress cards closed by ×
        window.installEventFilter(self)

    # --- QStatusBar look-alikes ---------------------------------------------

    def showMessage(self, text: str, timeout_ms: int = 0) -> None:  # noqa: N802
        if not text:
            self.clearMessage()
            return
        if self._status is None:
            self._status = _Toast(self._window, self._close)
        self._status.set_message(text, timeout_ms)
        self._status.show()
        self._place()

    def clearMessage(self) -> None:  # noqa: N802
        if self._status is not None and self._status.isVisible():
            self._close(self._status)

    def currentMessage(self) -> str:  # noqa: N802
        if self._status is None or not self._status.isVisible():
            return ""
        return self._status.label.text()

    # --- further cards ------------------------------------------------------

    def notify(self, text: str, timeout_ms: int = 15000, *,
               link: str = "", on_link=None) -> None:
        """Show ``text`` on a card of its own, stacked above the others, so
        it is not replaced by the next status message. ``link`` / ``on_link``:
        a part of the text to show as a link, and what clicking it does."""
        if not text:
            return
        toast = _Toast(self._window, self._close)
        self._extra.append(toast)
        toast.set_message(text, timeout_ms, link=link, on_link=on_link)
        toast.show()
        self._place()

    # --- progress cards -----------------------------------------------------

    def progress(self, key: str, text: str, value: int | None = None,
                 maximum: int | None = None, *, delay_ms: int = 0) -> None:
        """Show or update the progress card for ``key``: ``text`` over a bar
        ``value`` of ``maximum`` full (a busy bar without them). A new card
        appears only after ``delay_ms``, so a job that ends sooner shows
        nothing. A card closed with its × stays closed until
        :meth:`end_progress` is called for its key."""
        if key in self._dismissed:
            return
        toast = self._progress.get(key)
        if toast is None:
            toast = _Toast(self._window, self._close)
            toast.key = key
            self._progress[key] = toast
            self._extra.append(toast)
            toast.set_progress(text, value, maximum)
            if delay_ms > 0:
                QTimer.singleShot(int(delay_ms), toast, lambda: self._reveal(toast))
                return
            toast.show()
        else:
            toast.set_progress(text, value, maximum)
        if toast.isVisible():
            self._place()

    def end_progress(self, key: str, text: str = "", timeout_ms: int = 6000, *,
                     always: bool = False) -> None:
        """End the progress card for ``key``: show ``text`` on it for
        ``timeout_ms`` instead, or close it when ``text`` is empty. When the
        card never appeared (it was still within its delay) the text is
        shown only if ``always``; when it was closed with its ×, never."""
        dismissed = key in self._dismissed
        self._dismissed.discard(key)
        toast = self._progress.pop(key, None)
        if toast is not None and not toast.isVisible():
            self._extra.remove(toast)
            toast.deleteLater()
            toast = None
            shown = False
        else:
            shown = toast is not None
        if not text or dismissed or not (shown or always):
            if toast is not None:
                self._close(toast)
            return
        if toast is None:
            self.notify(text, timeout_ms)
            return
        toast.key = None
        toast.set_message(text, timeout_ms)
        self._place()

    def progress_text(self, key: str) -> str:
        """The text on the progress card for ``key``, "" without one."""
        toast = self._progress.get(key)
        return toast.label.text() if toast is not None else ""

    def _reveal(self, toast: _Toast) -> None:
        if toast.key is not None and self._progress.get(toast.key) is toast:
            toast.show()
            self._place()

    # --- internals ----------------------------------------------------------

    def _close(self, toast: _Toast) -> None:
        toast.timer.stop()
        toast.hide()
        if toast.key is not None and self._progress.get(toast.key) is toast:
            # Closed with its ×: the job goes on, its card stays away.
            del self._progress[toast.key]
            self._dismissed.add(toast.key)
        if toast in self._extra:
            self._extra.remove(toast)
            toast.deleteLater()
        self._place()

    def _corner(self) -> QPoint:
        """Bottom-right corner to stack from, in window coordinates: the
        board view's when it is showing, so the cards sit clear of the
        readout strip under it and the panels beside it; else the window's
        central area."""
        win = self._window
        # The tab pages rather than the whole central area: the Design
        # issues panel sits under them.
        for anchor in (getattr(win, "_gl_viewer", None),
                       getattr(win, "tabs", None), win.centralWidget()):
            if isinstance(anchor, QWidget) and anchor.isVisible():
                return anchor.mapTo(win, anchor.rect().bottomRight())
        return win.rect().bottomRight()

    def _place(self) -> None:
        corner = self._corner()
        right = corner.x() - _EDGE_GAP_PX
        y = corner.y() - _EDGE_GAP_PX
        stack = ([self._status] if self._status is not None else []) \
            + self._extra
        for toast in stack:
            if not toast.isVisible():
                continue
            y -= toast.height()
            toast.move(max(0, right - toast.width()), max(0, y))
            toast.raise_()
            y -= _STACK_GAP_PX

    def eventFilter(self, obj, event):  # noqa: N802 (Qt override)
        if obj is self._window and event.type() in (
                QEvent.Type.Resize, QEvent.Type.LayoutRequest):
            self._place()
        return False


__all__ = ["ToastBar"]
