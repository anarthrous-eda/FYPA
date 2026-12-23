# Copied from FYTA (github.com/anarthrous-eda/FYTA) fyta/viewer/title_bar.py at commit 2b5ca36,
# with FYPA's icon colour, and FYTA's white-flash fixes (86dafc9). AGPL-3.0-or-later; see NOTICE.
"""A VS Code-style title bar: the menu bar shares one row with the window buttons.

Built on PySide6-Frameless-Window (``qframelesswindow``, LGPLv3). The library
gives the window its shadow, edge hit tests and window buttons; this module
adds FYPA's row (app icon, menu bar, centred title, minimise / maximise /
close) and takes only the caption away from Windows' frame, so Windows still
resizes, snaps and maximises the window with its own (invisible) borders.
"""
from __future__ import annotations

import sys

from PySide6.QtCore import QEvent, QPoint, QRect, Qt, QTimer
from PySide6.QtGui import QColor, QGuiApplication, QIcon, QPalette
from PySide6.QtWidgets import QLabel, QMenu, QMenuBar, QSizePolicy, QWidget
from qframelesswindow import FramelessMainWindow, TitleBar
from qframelesswindow.utils import startSystemMove, toggleMaxState
from fypa.viewer.plain_text import plain


_HEIGHT = 32
#: The app icon's tile colour (assets/icon.svg), the title bar's in both themes.
BRAND = "#376C4B"


class _DragMenuBar(QMenuBar):
    """The menu bar's empty space acts as title bar: drag moves the window,
    double-click maximises / restores it."""

    def __init__(self, parent) -> None:
        super().__init__(parent)
        self._drag = False

    def _on_empty(self, e) -> bool:
        return (e.button() == Qt.MouseButton.LeftButton
                and self.actionAt(e.position().toPoint()) is None)

    def mousePressEvent(self, e) -> None:  # noqa: N802 (Qt override)
        self._drag = self._on_empty(e)
        super().mousePressEvent(e)

    def mouseMoveEvent(self, e) -> None:  # noqa: N802 (Qt override)
        # Started on move, not press, so a double-click still arrives.
        if self._drag and e.buttons() & Qt.MouseButton.LeftButton:
            self._drag = False
            startSystemMove(self.window(), e.globalPosition().toPoint())
            return
        super().mouseMoveEvent(e)

    def mouseReleaseEvent(self, e) -> None:  # noqa: N802 (Qt override)
        self._drag = False
        super().mouseReleaseEvent(e)

    def mouseDoubleClickEvent(self, e) -> None:  # noqa: N802 (Qt override)
        if self._on_empty(e):
            toggleMaxState(self.window())
            return
        super().mouseDoubleClickEvent(e)


class AppTitleBar(TitleBar):
    """Icon, menu bar, centred title and the window buttons, in the theme's colours."""

    def __init__(self, parent) -> None:
        super().__init__(parent)
        self.setObjectName("appTitleBar")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setFixedHeight(_HEIGHT)

        self.icon_label = QLabel(self)
        self.icon_label.setFixedSize(16, 16)
        self.menu_bar = _DragMenuBar(self)
        self.menu_bar.setSizePolicy(QSizePolicy.Policy.Expanding,
                                    QSizePolicy.Policy.Preferred)
        self.menu_bar.installEventFilter(self)
        # The title floats centred over the row and lets clicks through to it.
        self.title_label = QLabel(self)
        self.title_label.setObjectName("appTitleText")
        self.title_label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)

        # TitleBar's layout is [stretch, min, max, close]: the menu bar takes the stretch.
        lay = self.hBoxLayout
        lay.takeAt(0)
        lay.insertSpacing(0, 10)
        lay.insertWidget(1, self.icon_label, 0, Qt.AlignmentFlag.AlignVCenter)
        lay.insertSpacing(2, 4)
        lay.insertWidget(3, self.menu_bar, 1, Qt.AlignmentFlag.AlignVCenter)

        window = self.window()
        window.windowTitleChanged.connect(self._set_title)
        window.windowIconChanged.connect(self._set_icon)
        self._set_title(window.windowTitle())
        self._set_icon(window.windowIcon())
        self._sheet = ""
        self.restyle()

    def _set_title(self, title: str) -> None:
        self.title_label.setText(plain(title))
        self.title_label.adjustSize()
        self._place_title()

    def _set_icon(self, icon: QIcon) -> None:
        self.icon_label.setPixmap(QIcon(icon).pixmap(16, 16))

    def _place_title(self) -> None:
        """Centred on the window; hidden when it would run into the menus, a
        chip or corner button on the menu bar, or the window buttons."""
        lab = self.title_label
        lab.move((self.width() - lab.width()) // 2, (self.height() - lab.height()) // 2)
        mb = self.menu_bar
        menus_right = max((mb.actionGeometry(a).right() for a in mb.actions()), default=0)
        room = lab.geometry().adjusted(-16, 0, 16, 0)
        clear = (room.left() > mb.x() + menus_right
                 and room.right() < self.minBtn.x())
        for w in self._menu_bar_widgets():
            if w.isVisible() and room.intersects(QRect(w.mapTo(self, QPoint(0, 0)), w.size())):
                clear = False
        lab.setVisible(clear)

    def _menu_bar_widgets(self) -> list[QWidget]:
        """What the app puts on the menu bar besides the menus (chips, a
        corner button); not the menus' own popups."""
        direct = Qt.FindChildOption.FindDirectChildrenOnly
        return [w for w in self.menu_bar.findChildren(QWidget, options=direct)
                if not isinstance(w, QMenu) and not w.isWindow()]

    def eventFilter(self, obj, e) -> bool:  # noqa: N802 (Qt override)
        # A chip shown, hidden or moved on the menu bar places the title again.
        if obj is self.menu_bar and e.type() == QEvent.Type.ChildAdded:
            child = e.child()
            if isinstance(child, QWidget) and not isinstance(child, QMenu):
                child.installEventFilter(self)
        elif isinstance(obj, QWidget) and obj.parent() is self.menu_bar and e.type() in (
                QEvent.Type.Move, QEvent.Type.Resize, QEvent.Type.Show, QEvent.Type.Hide):
            QTimer.singleShot(0, self, self._place_title)
        return super().eventFilter(obj, e)

    def resizeEvent(self, e) -> None:  # noqa: N802 (Qt override)
        super().resizeEvent(e)
        self._place_title()

    def showEvent(self, e) -> None:  # noqa: N802 (Qt override)
        super().showEvent(e)
        self._place_title()     # the menus have their sizes now

    def restyle(self) -> None:
        """The app icon's tile colour in both themes, white on it. Only the
        menu bar row: the menus that drop from it keep the theme's look."""
        sheet = (f"#appTitleBar {{ background-color: {BRAND}; }}"
                 "#appTitleText { background: transparent; color: #ffffff; }")
        if sheet == self._sheet:
            return
        self._sheet = sheet
        self.setStyleSheet(sheet)
        self.menu_bar.setStyleSheet(
            "QMenuBar { background: transparent; color: #ffffff; }"
            "QMenuBar::item { background: transparent; padding: 4px 10px; }"
            "QMenuBar::item:selected, QMenuBar::item:pressed {"
            " background-color: rgba(0, 0, 0, 0.18); }")
        fg = QColor("#ffffff")
        hover, pressed = QColor(fg), QColor(fg)
        hover.setAlpha(40)
        pressed.setAlpha(70)
        for btn in (self.minBtn, self.maxBtn):
            btn.setNormalColor(fg)
            btn.setHoverColor(fg)
            btn.setPressedColor(fg)
            btn.setHoverBackgroundColor(hover)
            btn.setPressedBackgroundColor(pressed)
        self.closeBtn.setNormalColor(fg)        # hover stays white on Windows red


class TitledWindow(FramelessMainWindow):
    """A QMainWindow without the Windows frame, with :class:`AppTitleBar` on top.

    ``menuBar()`` returns the bar's menu bar: QMainWindow's own would make a
    second one and put it in the title bar's place."""

    def __init__(self) -> None:
        super().__init__()
        self._title_bar = AppTitleBar(self)
        self.setTitleBar(self._title_bar)
        self.setMenuWidget(self._title_bar)
        if sys.platform == "win32":
            # Frameless to Windows only: Windows keeps its own (invisible)
            # resize borders on the left, right and bottom (see nativeEvent),
            # and Qt, not told the window is frameless, measures them, so its
            # geometry is the client area's. A window the library leaves
            # frameless to Qt and Windows alike judders and flickers when
            # dragged by its left or top edge.
            self.setWindowFlags(self.windowFlags() & ~Qt.WindowType.FramelessWindowHint)

    def menuBar(self) -> QMenuBar:  # noqa: N802 (Qt override)
        # Qt's own when there is no title bar: a test stub that runs only
        # QMainWindow.__init__.
        bar = getattr(self, "_title_bar", None)
        return bar.menu_bar if bar is not None else super().menuBar()

    def showEvent(self, e) -> None:  # noqa: N802 (Qt override)
        super().showEvent(e)
        self._showing = True
        QTimer.singleShot(0, self, self._shown)

    def _shown(self) -> None:
        self._showing = False

    def showMaximized(self) -> None:  # noqa: N802 (Qt override)
        # Maximised from inside a showEvent, a frameless
        # window loses its normal size: Restore then leaves it maximised, or
        # full screen in size. One event-loop pass later it keeps it.
        if getattr(self, "_showing", False):
            maximise = super().showMaximized
            QTimer.singleShot(0, self, maximise)
            return
        super().showMaximized()

    def nativeEvent(self, event_type, message):  # noqa: N802 (Qt override)
        if sys.platform == "win32":
            result = _client_area(int(message))
            if result is not None:
                return True, result
            if self._first_erase(int(message)):
                return True, 1
        return super().nativeEvent(event_type, message)

    def _first_erase(self, message: int) -> bool:
        """A new native window's first WM_ERASEBKGND: clear it (see
        :func:`_clear_client`). Qt's own fills it with Windows' palette
        colour, which lands on top of the frame colour: white in either
        theme. Later erases go to Qt, which ignores them (as Qt does its own
        first one only), so a resize does not flash a colour over the window."""
        from ctypes import wintypes
        msg = wintypes.MSG.from_address(message)
        if (msg.message != _WM_ERASEBKGND or msg.hWnd is None
                or msg.hWnd == getattr(self, "_erased_hwnd", None)):
            return False
        self._erased_hwnd = msg.hWnd
        _clear_client(msg.hWnd, msg.wParam)
        return True

    def setVisible(self, visible: bool) -> None:  # noqa: N802 (Qt override)
        """Clear the window the moment it is on screen. Windows sends the
        first WM_ERASEBKGND only when the event loop next runs, and a design
        window is built and its load started before then: until Qt's first
        paint Windows would show the bare window white."""
        super().setVisible(visible)
        hwnd = _native_hwnd(self) if visible else None
        if hwnd is not None:
            import ctypes
            from ctypes import wintypes
            user32 = ctypes.windll.user32
            user32.GetDC.argtypes = (wintypes.HWND,)
            user32.GetDC.restype = wintypes.HDC
            user32.ReleaseDC.argtypes = (wintypes.HWND, wintypes.HDC)
            hdc = user32.GetDC(hwnd)
            if hdc:
                _clear_client(hwnd, hdc)
                user32.ReleaseDC(hwnd, hdc)

    def event(self, e) -> bool:
        # A rebuilt native window (Qt makes a new one when the window flags
        # change) has lost the styles the library set: without WS_THICKFRAME /
        # WS_CAPTION Windows will not resize, snap or Win+arrow it. Put them
        # back (and the shadow) on every rebuild. Not updateFrameless(): its
        # setWindowFlags would hide a window that is on screen.
        if sys.platform == "win32":
            if e.type() == QEvent.Type.WinIdChange:
                self._restore_frame()
                QTimer.singleShot(0, self, self._restore_frame)
            elif (e.type() in (QEvent.Type.PaletteChange,
                               QEvent.Type.ApplicationPaletteChange)
                  and self.internalWinId()):
                self._paint_frame()     # a theme switch
        return super().event(e)

    def _restore_frame(self) -> None:
        effect = getattr(self, "windowEffect", None)    # None: a test stub, never framed
        hwnd = _native_hwnd(self)
        if effect is None or hwnd is None:
            return
        effect.addWindowAnimation(hwnd)
        effect.addShadowEffect(hwnd)
        self._paint_frame()

    def _paint_frame(self) -> None:
        """The shadow effect makes the whole window Windows' own frame, and
        that frame shows wherever Qt has not painted yet: the whole window
        before its first paint, and the strip a fast resize uncovers. Windows
        draws it white; give it the theme's window colour so it blends in."""
        hwnd = _native_hwnd(self)
        if hwnd is None:
            return
        bg = self.palette().color(QPalette.ColorRole.Window)
        _set_frame_colour(hwnd, bg, dark=bg.lightness() < 128)


def _native_hwnd(widget) -> int | None:
    """*widget*'s Win32 window handle, without making one: None off the
    Windows platform (the offscreen one in tests numbers its windows 1, 2,
    3..., which must never reach a Win32 call), before Qt has created the
    native window, or once Windows no longer knows it."""
    if sys.platform != "win32" or QGuiApplication.platformName() != "windows":
        return None
    hwnd = int(widget.internalWinId())
    if not hwnd:
        return None
    import ctypes
    from ctypes import wintypes
    is_window = ctypes.WinDLL("user32").IsWindow
    is_window.argtypes = (wintypes.HWND,)
    is_window.restype = wintypes.BOOL
    return hwnd if is_window(hwnd) else None


_WM_NCCALCSIZE = 0x0083
_WM_ERASEBKGND = 0x0014
_BLACK_BRUSH = 4


def _clear_client(hwnd: int, hdc: int) -> None:
    """Fill *hwnd*'s client area on the device context *hdc* with black.

    The shadow effect makes the whole window Windows' frame, and the window
    manager adds what GDI draws to the frame colour (GDI leaves alpha at
    zero, so the pixels count as premultiplied and transparent). Black adds
    nothing, so the frame colour, the theme's window colour (see
    ``_paint_frame``), is what shows until Qt paints; a fill in that colour
    would show it doubled."""
    import ctypes
    from ctypes import wintypes

    user32, gdi32 = ctypes.windll.user32, ctypes.windll.gdi32
    gdi32.GetStockObject.restype = wintypes.HGDIOBJ
    user32.FillRect.argtypes = (wintypes.HDC, wintypes.LPRECT, wintypes.HBRUSH)
    rect = wintypes.RECT()
    user32.GetClientRect(wintypes.HWND(hwnd), ctypes.byref(rect))
    user32.FillRect(hdc, ctypes.byref(rect), gdi32.GetStockObject(_BLACK_BRUSH))


# Windows' DWM attributes: the frame's caption colour (Windows 11) fills the
# whole frame; dark mode (Windows 10 2004 on, 19 before) darkens it where the
# caption colour is not offered.
_DWMWA_USE_IMMERSIVE_DARK_MODE = 20
_DWMWA_USE_IMMERSIVE_DARK_MODE_OLD = 19
_DWMWA_CAPTION_COLOR = 35


def _set_frame_colour(hwnd: int, color: QColor, *, dark: bool) -> None:
    import ctypes
    from ctypes import wintypes

    def put(attr: int, value: int) -> bool:
        val = wintypes.DWORD(value)
        return ctypes.windll.dwmapi.DwmSetWindowAttribute(
            wintypes.HWND(hwnd), attr, ctypes.byref(val), ctypes.sizeof(val)) == 0

    if not put(_DWMWA_USE_IMMERSIVE_DARK_MODE, int(dark)):
        put(_DWMWA_USE_IMMERSIVE_DARK_MODE_OLD, int(dark))
    put(_DWMWA_CAPTION_COLOR,
        color.red() | (color.green() << 8) | (color.blue() << 16))


def _client_area(message: int) -> int | None:
    """WM_NCCALCSIZE for :class:`TitledWindow`: Windows' own frame less its
    caption, so the title bar row is ours and the resize borders stay
    Windows'. Returns the message's result, or None for any other message."""
    import ctypes
    from ctypes import wintypes

    from qframelesswindow.utils import win32_utils as wu
    from qframelesswindow.windows.c_structures import LPNCCALCSIZE_PARAMS

    msg = wintypes.MSG.from_address(message)
    if msg.message != _WM_NCCALCSIZE:
        return None
    hwnd = msg.hWnd
    rect = (ctypes.cast(msg.lParam, LPNCCALCSIZE_PARAMS).contents.rgrc[0] if msg.wParam
            else ctypes.cast(msg.lParam, wintypes.LPRECT).contents)
    if wu.isFullScreen(hwnd):
        return 0                                # all of it, as the library does
    top = rect.top
    user32 = ctypes.windll.user32
    user32.DefWindowProcW.argtypes = (wintypes.HWND, wintypes.UINT,
                                      wintypes.WPARAM, wintypes.LPARAM)
    user32.DefWindowProcW.restype = ctypes.c_ssize_t
    user32.DefWindowProcW(hwnd, msg.message, msg.wParam, msg.lParam)
    rect.top = top                              # no caption
    if wu.isMaximized(hwnd):
        # Maximised, the frame hangs off the screen: the top one too.
        rect.top += wu.getResizeBorderThickness(hwnd, False)
        if wu.Taskbar.isAutoHide():
            # Leave the hidden taskbar a strip to pop up from.
            edge = wu.Taskbar.getPosition(hwnd)
            gap = wu.Taskbar.AUTO_HIDE_THICKNESS
            if edge == wu.Taskbar.TOP:
                rect.top += gap
            elif edge == wu.Taskbar.BOTTOM:
                rect.bottom -= gap
            elif edge == wu.Taskbar.LEFT:
                rect.left += gap
            elif edge == wu.Taskbar.RIGHT:
                rect.right -= gap
    return 0
