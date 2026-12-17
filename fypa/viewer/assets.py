"""Application icons, logo pixmaps and Windows taskbar identity."""
from __future__ import annotations

import os
import sys
from pathlib import Path
from PySide6.QtCore import QEvent, QObject, QPointF, QRectF, Qt
from PySide6.QtGui import (
    QColor,
    QIcon,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
    QPolygonF,
)


# Application icon - shown in the title bar AND Windows taskbar.
#
# Two source files live in ``assets/``: ``icon.svg`` (master, scalable)
# and ``icon.ico`` (pre-rendered multi-resolution Windows-native, built
# from the SVG by ``tools/build_icon_ico.py``). We prefer the .ico on
# Windows because Qt's setWindowIcon → WM_SETICON path uses native
# Windows icon resources to populate the taskbar; an SVG-derived
# QPixmap doesn't always make that round-trip reliably.
# assets/ sits at the repo root - and at the bundle root when frozen by
# PyInstaller (the spec maps it there) - i.e. one level up from the fypa/
# package this fypa/viewer/ module sits in, hence ``.parents[2]``.
_ICON_DIR: Path = Path(__file__).resolve().parents[2] / "assets"


_ICON_PATH_ICO: Path = _ICON_DIR / "icon.ico"


_ICON_PATH_SVG: Path = _ICON_DIR / "icon.svg"


# Title-bar icon (ICON_SMALL, and the Qt-side icon every dialog inherits).
# Since 4 Dec 2026 this is the same PA tile as the taskbar, as in FYTA and
# FYSA; the old text-only wordmark (icon_titlebar.ico) read as dots at 16 px.
_ICON_PATH_ICO_TITLE: Path = _ICON_PATH_ICO


# Cache the multi-resolution QIcon once we've built it.
_ICON_CACHE: QIcon | None = None




def _load_app_icon() -> QIcon | None:
    """Return a multi-resolution :class:`QIcon` for use in
    ``QApplication.setWindowIcon`` / ``QMainWindow.setWindowIcon``.

    Loads ``assets/icon.ico`` (the PA tile), so the main window and the
    QDialog / QMessageBox popups - which aren't routed through
    :func:`_force_native_window_icon` - all show the PA tile. Falls back
    to rendering ``icon.svg`` directly when the .ico is missing.
    """
    global _ICON_CACHE
    if _ICON_CACHE is not None:
        return _ICON_CACHE
    # Preferred: the pre-built .ico - covers all dialogs and the main
    # window's Qt-side icon. Main windows additionally call
    # _force_native_window_icon to push it through WM_SETICON.
    for candidate in (_ICON_PATH_ICO_TITLE, _ICON_PATH_ICO):
        if candidate.is_file():
            icon = QIcon(str(candidate))
            if not icon.isNull():
                _ICON_CACHE = icon
                return icon
    # Fallback: render the SVG into a multi-resolution QIcon ourselves.
    if not _ICON_PATH_SVG.is_file():
        return None
    try:
        from PySide6.QtSvg import QSvgRenderer
    except ImportError:
        return None
    renderer = QSvgRenderer(str(_ICON_PATH_SVG))
    if not renderer.isValid():
        return None
    icon = QIcon()
    for size in (16, 24, 32, 48, 64, 128, 256):
        pm = QPixmap(size, size)
        pm.fill(Qt.transparent)
        painter = QPainter(pm)
        renderer.render(painter)
        painter.end()
        icon.addPixmap(pm)
    _ICON_CACHE = icon
    return icon




_EDITMODE_ICON_CACHE: dict[str, QIcon] = {}



# Tint for the editor-mode toggle icon when the button is CHECKED - the
# checked state shows a light accent background that washes a light glyph
# out, so the checked (On) state uses a near-black glyph instead.
_EDITMODE_ICON_CHECKED_COLOR = "#101010"




def _load_editmode_icon(color: str = "#d8dee9") -> QIcon | None:
    """Return the editor-mode toggle icon (``assets/icon_editmode.svg``).

    The icon carries two states: ``color`` tints the unchecked (Off) glyph
    so it reads against the dark / bluish viewport; the checked (On) glyph
    is tinted near-black so it stays legible against the light accent
    background the button shows while editor mode is active. Qt swaps the
    two automatically with the QToolButton's checked state. Cached per
    ``color``."""
    if color in _EDITMODE_ICON_CACHE:
        return _EDITMODE_ICON_CACHE[color]
    svg_path = _ICON_DIR / "icon_editmode.svg"
    if not svg_path.is_file():
        return None
    try:
        from PySide6.QtSvg import QSvgRenderer
    except ImportError:
        return None
    renderer = QSvgRenderer(str(svg_path))
    if not renderer.isValid():
        return None
    def _tinted(size: int, tint: str) -> QPixmap:
        pm = QPixmap(size, size)
        pm.fill(Qt.transparent)
        painter = QPainter(pm)
        renderer.render(painter)
        # Tint: paint the colour through the rendered glyph's alpha mask.
        painter.setCompositionMode(QPainter.CompositionMode_SourceIn)
        painter.fillRect(pm.rect(), QColor(tint))
        painter.end()
        return pm

    # Two states: ``color`` for the unchecked (Off) button on the dark
    # viewport; a near-black glyph for the checked (On) state, whose light
    # accent background would otherwise wash a light glyph out. Qt swaps
    # them automatically with the QToolButton's checked state.
    icon = QIcon()
    for size in (16, 24, 32, 48, 64):
        icon.addPixmap(_tinted(size, color), QIcon.Normal, QIcon.Off)
        icon.addPixmap(_tinted(size, _EDITMODE_ICON_CHECKED_COLOR),
                       QIcon.Normal, QIcon.On)
    _EDITMODE_ICON_CACHE[color] = icon
    return icon




def _triangle_icon(color: str, up: bool = True) -> QIcon:
    """A small filled-triangle :class:`QIcon` - an up triangle for SOURCE,
    a down triangle for SINK - tinted to ``color`` to match the viewport's
    directive markers (see ``PdnViewer._ROLE_MARKER_STYLE``)."""
    pm = QPixmap(20, 20)
    pm.fill(Qt.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.Antialiasing, True)
    p.setBrush(QColor(color))
    p.setPen(QColor("#101010"))
    if up:
        pts = [QPointF(10, 3), QPointF(17.5, 16.5), QPointF(2.5, 16.5)]
    else:
        pts = [QPointF(2.5, 3.5), QPointF(17.5, 3.5), QPointF(10, 17)]
    p.drawPolygon(QPolygonF(pts))
    p.end()
    return QIcon(pm)




def _question_badge_pixmap(badge: str, mark: str) -> QPixmap:
    """A filled circle with a question mark knocked out of it, drawn as
    strokes (no font needed) at 2x for crisp HiDPI rendering. 20 x 20
    logical px."""
    scale = 2
    pm = QPixmap(20 * scale, 20 * scale)
    pm.setDevicePixelRatio(scale)
    pm.fill(Qt.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.Antialiasing, True)
    p.setPen(Qt.NoPen)
    p.setBrush(QColor(badge))
    p.drawEllipse(QRectF(1.5, 1.5, 17.0, 17.0))
    # The hook: an arc over the top and down the right, then the stem.
    hook = QPainterPath()
    oval = QRectF(6.6, 4.6, 6.8, 6.0)
    hook.arcMoveTo(oval, 165.0)
    hook.arcTo(oval, 165.0, -255.0)
    hook.lineTo(10.0, 11.9)
    pen = QPen(QColor(mark), 2.1)
    pen.setCapStyle(Qt.RoundCap)
    pen.setJoinStyle(Qt.RoundJoin)
    p.setPen(pen)
    p.setBrush(Qt.NoBrush)
    p.drawPath(hook)
    # The dot.
    p.setPen(Qt.NoPen)
    p.setBrush(QColor(mark))
    p.drawEllipse(QPointF(10.0, 14.9), 1.35, 1.35)
    p.end()
    return pm


# --- the Run button's icon ---------------------------------------------------
# Copied from FYSA (github.com/anarthrous-eda/FYSA) fysa/viewer/prelayout/window.py at
# commit 4999f4b (_shape_icon, run_icon), as FYTA's Run button uses it.
# AGPL-3.0-or-later; see NOTICE.

#: The Run button's colour: a green play.
SOLVE_GREEN = "#2fb344"


def _shape_icon(colour: str, draw) -> QIcon:
    """A small icon of one shape, drawn at 16, 24 and 32 px: shaded from a
    lighter top to *colour*, with a thin near-black outline."""
    from PySide6.QtGui import QBrush, QLinearGradient

    icon = QIcon()
    base = QColor(colour)
    for size in (16, 24, 32):
        pm = QPixmap(size, size)
        pm.fill(Qt.GlobalColor.transparent)
        p = QPainter(pm)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        grad = QLinearGradient(QPointF(0, size * 0.2), QPointF(0, size * 0.8))
        grad.setColorAt(0.0, base.lighter(135))
        grad.setColorAt(1.0, base.darker(110))
        p.setBrush(QBrush(grad))
        pen = QPen(QColor("#111111"), max(1.0, size / 22))
        pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        p.setPen(pen)
        draw(p, size)
        p.end()
        icon.addPixmap(pm)
    return icon


def _solve_icon() -> QIcon:
    """Run: a green play triangle (FYTA's Run icon)."""
    def draw(p, n):
        p.drawPolygon(QPolygonF([QPointF(n * 0.28, n * 0.21), QPointF(n * 0.80, n * 0.5),
                                 QPointF(n * 0.28, n * 0.79)]))
    return _shape_icon(SOLVE_GREEN, draw)


def _sparkle_badge_pixmap(badge: str, mark: str) -> QPixmap:
    """A filled circle with a four-point sparkle (plus a small one) knocked
    out of it - the Auto setup icon, drawn in the same style as the
    Solve / What-If badges. 20 x 20 logical px at 2x."""
    scale = 2
    pm = QPixmap(20 * scale, 20 * scale)
    pm.setDevicePixelRatio(scale)
    pm.fill(Qt.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.Antialiasing, True)
    p.setPen(Qt.NoPen)
    p.setBrush(QColor(badge))
    p.drawEllipse(QRectF(1.5, 1.5, 17.0, 17.0))

    def star(cx: float, cy: float, r: float, w: float) -> QPolygonF:
        return QPolygonF([
            QPointF(cx, cy - r), QPointF(cx + w, cy - w),
            QPointF(cx + r, cy), QPointF(cx + w, cy + w),
            QPointF(cx, cy + r), QPointF(cx - w, cy + w),
            QPointF(cx - r, cy), QPointF(cx - w, cy - w),
        ])

    p.setBrush(QColor(mark))
    p.drawPolygon(star(9.0, 11.0, 5.2, 1.3))
    p.drawPolygon(star(13.6, 6.4, 2.4, 0.7))
    p.end()
    return pm


def _autosetup_icon(accent: str, bg: str) -> QIcon:
    """Icon for the Topology tab's Auto setup button: an accent sparkle
    badge."""
    icon = QIcon()
    icon.addPixmap(_sparkle_badge_pixmap(accent, bg), QIcon.Normal)
    return icon


def _whatif_icon(accent: str, bg: str) -> QIcon:
    """Icon for the viewport's What-If button: an accent badge with the
    question mark in the background colour, inverted for the checked
    (panel open) state, when the button itself turns accent."""
    icon = QIcon()
    icon.addPixmap(_question_badge_pixmap(accent, bg), QIcon.Normal, QIcon.Off)
    icon.addPixmap(_question_badge_pixmap(bg, accent), QIcon.Normal, QIcon.On)
    return icon




# FYPA branding assets - stacked above the H2 on the welcome window.
# Both are pre-rendered PNGs because Qt's QSvgRenderer can't handle the
# clipPaths in the master SVGs (the red/blue arrow triangles are
# supposed to be clipped to inside the FYPA letters). The PNGs are
# produced by tools/build_icon_ico.py via Inkscape.
_FYPA_FANGS_PATH_PNG: Path = _ICON_DIR / "fypa_fangs_only.png"


_FYPA_TEXT_PATH_PNG: Path = _ICON_DIR / "fypa_text_only_no_triangles.png"


_FYPA_FANGS_CACHE: dict[int, QPixmap] = {}


_FYPA_TEXT_CACHE: dict[int, QPixmap] = {}




def _load_fypa_fangs_pixmap(height: int) -> QPixmap | None:
    """Return ``assets/fypa_fangs_only.png`` scaled to ``height`` px,
    aspect-preserved. Cached by height. ``None`` if the file is missing.
    """
    cached = _FYPA_FANGS_CACHE.get(height)
    if cached is not None:
        return cached
    if not _FYPA_FANGS_PATH_PNG.is_file():
        return None
    pm = QPixmap(str(_FYPA_FANGS_PATH_PNG))
    if pm.isNull():
        return None
    pm = pm.scaledToHeight(height, Qt.SmoothTransformation)
    _FYPA_FANGS_CACHE[height] = pm
    return pm




def _load_fypa_text_pixmap(height: int) -> QPixmap | None:
    """Return ``assets/fypa_text_only_no_triangles.png`` scaled to
    ``height`` px, aspect-preserved. Cached by height. ``None`` if the
    file is missing.

    The PNG is the Inkscape-rendered, alpha-cropped form of
    ``fypa_text only_no_triangles.svg`` - see ``tools/build_icon_ico.py``.
    We don't render the SVG at runtime because Qt's QSvgRenderer
    silently drops clipPaths.
    """
    cached = _FYPA_TEXT_CACHE.get(height)
    if cached is not None:
        return cached
    if not _FYPA_TEXT_PATH_PNG.is_file():
        return None
    pm = QPixmap(str(_FYPA_TEXT_PATH_PNG))
    if pm.isNull():
        return None
    pm = pm.scaledToHeight(height, Qt.SmoothTransformation)
    _FYPA_TEXT_CACHE[height] = pm
    return pm




def fypa_wordmark_pixmap(height: int, dark: bool,
                         text_colour: str = "#e6e6e6",
                         outline_px: float = 1.5) -> QPixmap | None:
    """The launcher wordmark, as FYTA and FYSA draw theirs: black letters on
    a light theme; on a dark one the letters in *text_colour* with an
    *outline_px* black edge.

    The PNG's letters are pure black on transparent, so the light-theme form
    is the PNG itself. For the dark form the letters are recoloured
    (SourceIn) and stamped over a black copy offset round a small circle,
    which gives an even edge everywhere. The PNG is cropped tight to the
    letters, so the result is padded by *outline_px* (rounded up) on every
    side to keep the edge from being clipped; the letters stay *height* px.
    """
    from math import ceil, cos, pi, sin

    from PySide6.QtCore import QPointF
    from PySide6.QtGui import QColor, QGuiApplication, QPainter

    if not dark:
        return _load_fypa_text_pixmap(height)
    if not _FYPA_TEXT_PATH_PNG.is_file():
        return None
    src = QPixmap(str(_FYPA_TEXT_PATH_PNG))
    if src.isNull():
        return None
    app = QGuiApplication.instance()
    dpr = app.devicePixelRatio() if isinstance(app, QGuiApplication) else 1.0
    pad = ceil(outline_px)
    letters = src.scaledToHeight(round(height * dpr), Qt.SmoothTransformation)

    def _tinted(colour: str) -> QPixmap:
        pm = QPixmap(letters.size())
        pm.fill(Qt.transparent)
        p = QPainter(pm)
        p.drawPixmap(0, 0, letters)
        p.setCompositionMode(QPainter.CompositionMode_SourceIn)
        p.fillRect(pm.rect(), QColor(colour))
        p.end()
        return pm

    edge = letters  # already black
    face = _tinted(text_colour)
    out = QPixmap(letters.width() + round(2 * pad * dpr),
                  letters.height() + round(2 * pad * dpr))
    out.fill(Qt.transparent)
    p = QPainter(out)
    p.setRenderHint(QPainter.Antialiasing)
    p.setRenderHint(QPainter.SmoothPixmapTransform)
    origin = QPointF(pad * dpr, pad * dpr)
    rad = outline_px * dpr
    for k in range(16):
        a = 2.0 * pi * k / 16
        p.drawPixmap(origin + QPointF(rad * cos(a), rad * sin(a)), edge)
    p.drawPixmap(origin, face)
    p.end()
    out.setDevicePixelRatio(dpr)
    return out




_AUMID: str = "cutreedesigns.fypa.viewer"
_HICONS: dict[tuple[str, int], int] = {}




def _set_windows_app_user_model_id() -> None:
    """Tell Windows we are our own app (not python.exe).

    Without an explicit AppUserModelID, Windows groups the taskbar
    entry under the host interpreter (``python.exe``) and shows its
    icon there. Must be called BEFORE the first window appears.

    Silent no-op on non-Windows platforms. Logs to stderr on failure
    so the icon-not-changing case is debuggable instead of mysterious.
    """
    if sys.platform != "win32":
        return
    try:
        import ctypes
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(_AUMID)
    except Exception as e:
        sys.stderr.write(
            f"[altium_viewer] AppUserModelID setup failed ({e}); "
            "taskbar may show python.exe's icon.\n"
        )




def _force_native_window_icon(window) -> None:
    """Push the native icon now, again once the window is up, and whenever
    Qt recreates the native window.

    Callers run this around ``show()`` and then set the per-window AUMID,
    which makes the taskbar regroup the window. Now and then the taskbar
    builds its button after our ``WM_SETICON``, finds no icon and shows a
    generic one for the life of the window, so the push is repeated after
    the window is up. A new HWND has neither icon nor AUMID, so both are
    applied again when Qt recreates it.
    """
    _push_native_icon(window)
    if sys.platform != "win32":
        return
    from PySide6.QtCore import QTimer
    for ms in (0, 300, 1500):
        # The window as context: a timer for a closed window is dropped.
        QTimer.singleShot(ms, window, lambda w=window: _push_native_icon(w))
    if not getattr(window, "_fypa_winid_filter", None):
        window._fypa_winid_filter = _WinIdWatcher(window)
        window.installEventFilter(window._fypa_winid_filter)


class _WinIdWatcher(QObject):
    """Re-applies the native icon and AUMID when the window gets a new HWND."""

    def eventFilter(self, obj, event) -> bool:  # noqa: N802 (Qt override)
        if event.type() == QEvent.Type.WinIdChange:
            from PySide6.QtCore import QTimer
            QTimer.singleShot(0, obj, lambda w=obj: _reapply_native(w))
        return False


def _reapply_native(window) -> None:
    _set_window_aumid(window)
    _push_native_icon(window)


def _push_native_icon(window) -> None:
    """Push the ``assets/icon.ico`` file straight into the window via
    Win32 ``WM_SETICON`` - bypasses Qt's ``setWindowIcon`` path entirely.

    Qt's setWindowIcon does the equivalent on most setups, but in some
    Python-host configurations it ends up sending an empty/wrong icon
    handle and the taskbar falls back to python.exe's snake. Calling
    ``LoadImageW(.ico)`` + ``WM_SETICON`` ourselves is the documented
    Win32 way and is bulletproof.

    Sizing strategy: load *larger* frames than the bare system metrics
    suggest (256×256 for ICON_BIG). ICON_SMALL, the title bar's, is loaded
    at exactly the size Windows draws it, so its hinted .ico frame is used.
    The taskbar in Windows 10/11 paints icons in slots that are bigger
    than the legacy ICON_SMALL metric (~16px) - pulling a 256/64 frame
    from our multi-res .ico lets Windows scale **down** (sharp) instead
    of scaling our 32/16 frame up (blurry). Override with the env var
    ``FYPA_ICON_BIG`` / ``FYPA_ICON_SMALL`` if needed.

    Must be called AFTER ``window.show()`` so ``winId()`` returns a
    valid HWND.
    """
    if sys.platform != "win32" or not _ICON_PATH_ICO.is_file():
        return
    debug = bool(os.environ.get("FYPA_ICON_DEBUG"))
    try:
        import ctypes
        from ctypes import wintypes
        user32 = ctypes.windll.user32
        user32.LoadImageW.restype = wintypes.HANDLE
        user32.LoadImageW.argtypes = [
            wintypes.HINSTANCE, wintypes.LPCWSTR, wintypes.UINT,
            ctypes.c_int, ctypes.c_int, wintypes.UINT,
        ]
        user32.SendMessageW.restype = ctypes.c_ssize_t
        user32.SendMessageW.argtypes = [
            wintypes.HWND, wintypes.UINT, ctypes.c_size_t, ctypes.c_ssize_t,
        ]
        LR_LOADFROMFILE = 0x0010
        IMAGE_ICON = 1
        WM_SETICON = 0x0080
        ICON_SMALL = 0
        ICON_BIG = 1
        ICON_SMALL2 = 2

        # Default to the largest frame in the .ico for ICON_BIG and a
        # comfortable mid-size for ICON_SMALL. Windows scales down
        # smoothly; scaling up from 32×32 is what produced the blocky
        # taskbar icon users were seeing.
        try:
            big_size = int(os.environ.get("FYPA_ICON_BIG", "256"))
        except ValueError:
            big_size = 256
        hwnd = int(window.winId())
        # ICON_SMALL is the title bar's icon: loaded at the size Windows
        # draws it (SM_CXSMICON at the window's DPI, 20 px at 125 %), so it
        # uses the .ico frame drawn for that size (bolder, its letters on the
        # pixel grid) instead of Windows shrinking the 64 px frame, which
        # left the A thin and lopsided.
        try:
            small_size = int(os.environ.get("FYPA_ICON_SMALL", "0"))
        except ValueError:
            small_size = 0
        if small_size <= 0:
            SM_CXSMICON = 49
            try:
                user32.GetDpiForWindow.restype = wintypes.UINT
                user32.GetDpiForWindow.argtypes = [wintypes.HWND]
                user32.GetSystemMetricsForDpi.restype = ctypes.c_int
                user32.GetSystemMetricsForDpi.argtypes = [ctypes.c_int, wintypes.UINT]
                small_size = user32.GetSystemMetricsForDpi(
                    SM_CXSMICON, user32.GetDpiForWindow(hwnd) or 96)
            except AttributeError:  # before Windows 10 1607
                small_size = user32.GetSystemMetrics(SM_CXSMICON)
            if small_size <= 0:
                small_size = 16
        ico_big = str(_ICON_PATH_ICO)
        # ICON_SMALL drives the title bar bitmap; ICON_BIG the taskbar.
        # Both are the PA tile.
        ico_small = (str(_ICON_PATH_ICO_TITLE)
                     if _ICON_PATH_ICO_TITLE.is_file() else ico_big)
        # Loaded once and kept: the icon is pushed to each window several
        # times, and the window does not own (or free) the handles.
        def load(path: str, size: int):
            key = (path, size)
            if not _HICONS.get(key):
                _HICONS[key] = user32.LoadImageW(
                    None, path, IMAGE_ICON, size, size, LR_LOADFROMFILE,
                )
            return _HICONS[key]
        hicon_big = load(ico_big, big_size)
        hicon_small = load(ico_small, small_size)
        if debug:
            sys.stderr.write(
                f"[altium_viewer] icon: hwnd=0x{hwnd:x} "
                f"big={big_size}px (hicon={hicon_big!r}) "
                f"small={small_size}px (hicon={hicon_small!r})\n"
            )
        if hicon_big:
            user32.SendMessageW(hwnd, WM_SETICON, ICON_BIG, hicon_big)
        if hicon_small:
            user32.SendMessageW(hwnd, WM_SETICON, ICON_SMALL, hicon_small)
        # ICON_SMALL2 keeps the 64 px frame: the taskbar draws it larger than
        # the title bar (about 30 px at 125 %), so it must scale down from a
        # big frame to stay sharp, not up from the title bar's 20 px one.
        hicon_small2 = load(ico_small, 64)
        if hicon_small2:
            user32.SendMessageW(hwnd, WM_SETICON, ICON_SMALL2, hicon_small2)
        _set_class_icon(user32, hwnd, hicon_big, hicon_small2)
    except Exception as e:
        sys.stderr.write(
            f"[altium_viewer] native WM_SETICON failed ({e}); "
            "taskbar icon may not update.\n"
        )




def _set_class_icon(user32, hwnd: int, hicon_big, hicon_small) -> None:
    """Make the PA tile the icon of the window's *class*, not just the window.

    When the taskbar builds a button it asks the window for its icon
    (``WM_GETICON``) with a timeout. If the UI thread is busy just then, for
    example drawing a large board for the first time, the request times out
    and the taskbar uses the class icon instead, for the life of the button.
    Qt registers its window classes (``Qt6…QWindowIcon``, and
    ``Qt6…QWindowOwnDCIcon`` for the GL-backed viewer) with the host exe's
    ``IDI_ICON1`` resource. python.exe and our PyInstaller exe have none, so
    Qt falls back to the stock ``IDI_APPLICATION`` icon, which is the generic
    taskbar icon you sometimes see. The class icon is read straight from the
    class with no message round trip, so setting it here makes that fallback
    the PA tile too. It applies to every window of the class in this process,
    and those are all ours.
    """
    import ctypes
    from ctypes import wintypes
    GCLP_HICON = -14
    GCLP_HICONSM = -34
    setter = getattr(user32, "SetClassLongPtrW", None) or user32.SetClassLongW
    setter.restype = ctypes.c_size_t
    setter.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_size_t]
    if hicon_big:
        setter(hwnd, GCLP_HICON, hicon_big)
    if hicon_small:
        setter(hwnd, GCLP_HICONSM, hicon_small)


def _set_window_aumid(window) -> None:
    """Bind the window's :data:`_AUMID` via ``SHGetPropertyStoreForWindow``
    + ``PKEY_AppUserModel_ID``. Per-window AUMID overrides the process
    AUMID for taskbar grouping; some Windows versions need this for the
    icon override to take effect for non-pinned launches.

    Must run AFTER ``window.show()`` - needs a valid HWND.
    """
    if sys.platform != "win32":
        return
    try:
        import ctypes
        from ctypes import wintypes, POINTER, byref, c_void_p

        # COM constants and types ---------------------------------------
        # IPropertyStore IID  886D8EEB-8CF2-4446-8D02-CDBA1DBDCF99
        IID_IPropertyStore = (ctypes.c_ubyte * 16)(
            0xEB, 0x8E, 0x6D, 0x88,
            0xF2, 0x8C, 0x46, 0x44,
            0x8D, 0x02, 0xCD, 0xBA,
            0x1D, 0xBD, 0xCF, 0x99,
        )
        # PROPERTYKEY: fmtid (GUID) + pid (DWORD). For
        # System.AppUserModel.ID the fmtid is
        # 9F4C2855-9F79-4B39-A8D0-E1D42DE1D5F3, pid = 5
        class PROPERTYKEY(ctypes.Structure):
            _fields_ = [
                ("fmtid", ctypes.c_ubyte * 16),
                ("pid", wintypes.DWORD),
            ]
        pkey = PROPERTYKEY()
        pkey.fmtid[:] = (
            0x55, 0x28, 0x4C, 0x9F,
            0x79, 0x9F, 0x39, 0x4B,
            0xA8, 0xD0, 0xE1, 0xD4,
            0x2D, 0xE1, 0xD5, 0xF3,
        )
        pkey.pid = 5

        # PROPVARIANT for VT_LPWSTR. The struct is 16 bytes total; we
        # just need the first 8 to encode the discriminator and pad,
        # then a pointer to the wide-string.
        VT_LPWSTR = 31
        class PROPVARIANT(ctypes.Structure):
            _fields_ = [
                ("vt", wintypes.USHORT),
                ("wReserved1", wintypes.USHORT),
                ("wReserved2", wintypes.USHORT),
                ("wReserved3", wintypes.USHORT),
                ("pwszVal", wintypes.LPWSTR),
                ("padding", wintypes.LARGE_INTEGER),
            ]

        SHGetPropertyStoreForWindow = ctypes.windll.shell32.SHGetPropertyStoreForWindow
        SHGetPropertyStoreForWindow.argtypes = [
            wintypes.HWND, c_void_p, POINTER(c_void_p),
        ]
        SHGetPropertyStoreForWindow.restype = ctypes.HRESULT

        store_ptr = c_void_p()
        hwnd = int(window.winId())
        hr = SHGetPropertyStoreForWindow(
            hwnd, ctypes.cast(IID_IPropertyStore, c_void_p), byref(store_ptr),
        )
        if hr != 0 or not store_ptr:
            return
        # IPropertyStore vtable layout:
        #   0: QueryInterface  1: AddRef  2: Release
        #   3: GetCount  4: GetAt  5: GetValue
        #   6: SetValue(REFPROPERTYKEY, REFPROPVARIANT)  7: Commit
        try:
            vtable = ctypes.cast(
                store_ptr.value, POINTER(POINTER(c_void_p)),
            )[0]
            SetValue = ctypes.WINFUNCTYPE(
                ctypes.HRESULT, c_void_p,
                POINTER(PROPERTYKEY), POINTER(PROPVARIANT),
            )(vtable[6])
            Commit = ctypes.WINFUNCTYPE(ctypes.HRESULT, c_void_p)(vtable[7])
            Release = ctypes.WINFUNCTYPE(ctypes.c_ulong, c_void_p)(vtable[2])
            pv = PROPVARIANT()
            pv.vt = VT_LPWSTR
            pv.pwszVal = _AUMID
            SetValue(store_ptr, byref(pkey), byref(pv))
            Commit(store_ptr)
            Release(store_ptr)
        except Exception as e:
            sys.stderr.write(
                f"[altium_viewer] per-window AUMID setup failed ({e}); "
                "ignoring.\n"
            )
    except Exception as e:
        sys.stderr.write(
            f"[altium_viewer] SHGetPropertyStoreForWindow lookup failed "
            f"({e}); ignoring.\n"
        )


def _menu_check_indicator_qss(border: str, dot: str, dim: str) -> str:
    """``QMenu::indicator`` rules drawing checkable menu items as a box:
    empty when off, a filled dot inside when on, greyed when disabled.

    Qt's stock tick is a low-res bitmap; these are SVGs written once per
    colour set to the temp folder (stylesheets need a file URL), which Qt
    renders crisply at any scale."""
    import hashlib
    import tempfile

    key = hashlib.md5(f"{border}{dot}{dim}".encode()).hexdigest()[:10]
    folder = Path(tempfile.gettempdir()) / "fypa_indicators"
    folder.mkdir(exist_ok=True)

    def _svg(name: str, box: str, fill: str | None) -> str:
        path = folder / f"{name}_{key}.svg"
        if not path.exists():
            circle = (f'<circle cx="8" cy="8" r="3.5" fill="{fill}"/>'
                      if fill else "")
            path.write_text(
                '<svg xmlns="http://www.w3.org/2000/svg" width="16" '
                'height="16" viewBox="0 0 16 16">'
                f'<rect x="1.5" y="1.5" width="13" height="13" rx="2.5" '
                f'fill="none" stroke="{box}" stroke-width="1.2"/>'
                f"{circle}</svg>",
                encoding="utf-8")
        return path.as_posix()

    rules = (
        ("unchecked", _svg("off", border, None)),
        ("checked", _svg("on", border, dot)),
        ("unchecked:disabled", _svg("off_dim", dim, None)),
        ("checked:disabled", _svg("on_dim", dim, dim)),
    )
    return (
        "QMenu::item { padding: 4px 16px 4px 28px; }"
        "QMenu::indicator { width: 14px; height: 14px; left: 7px; }"
    ) + "".join(
        f'QMenu::indicator:{state} {{ image: url("{url}"); }}'
        for state, url in rules)
