"""About dialog, log-file access, and the Design and Help menus."""
from __future__ import annotations

from pathlib import Path
from PySide6.QtCore import Qt, QUrl
from PySide6.QtGui import QAction, QDesktopServices
from PySide6.QtWidgets import (
    QDialog,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from fypa.viewer.assets import _load_app_icon, _load_fypa_fangs_pixmap
from fypa.viewer.theme import _T


# --- Help menu: shared handlers --------------------------------------------
#
# The launcher and the main viewer both expose a Help menu (Open Log /
# About) next to their File menu. _build_help_menu builds it; the two
# module-level handlers below back its actions so the behaviour is
# identical from either window.

# Project home page, shown as a clickable link in the About dialog.
_GITHUB_URL: str = "https://github.com/anarthrous-eda/FYPA"




def _open_log_file(parent: QWidget) -> None:
    """Help > Open Log - open FYPA's log file with the OS default handler.

    The path comes from :data:`fypa.cli._LOG_FILE`, which is in the
    user's own FYPA folder (``%LOCALAPPDATA%\\FYPA\\log``) in a PyInstaller
    build and in the source tree's ``log/`` folder in a dev checkout - so this
    works identically either way."""
    try:
        from fypa.cli import _LOG_FILE
        log_path = Path(_LOG_FILE)
    except Exception as e:  # pragma: no cover - defensive
        QMessageBox.warning(parent, "Open Log",
                            f"Couldn't locate the log file ({e}).")
        return
    if not log_path.is_file():
        QMessageBox.information(
            parent, "Open Log",
            "No log file has been written yet.\n\n"
            f"Expected location:\n{log_path}",
        )
        return
    if not QDesktopServices.openUrl(QUrl.fromLocalFile(str(log_path))):
        QMessageBox.warning(
            parent, "Open Log",
            "Couldn't open the log file in the default application.\n\n"
            f"It is located at:\n{log_path}",
        )




def _show_about_dialog(parent: QWidget) -> None:
    """Help > About - a small themed dialog showing the version and a
    clickable link to the project's GitHub page."""
    try:
        from fypa.cli import display_version
        fypa_version = display_version()
    except Exception:
        fypa_version = "unknown"
    t = _T()
    # QDialog background + text colour come from the app-wide stylesheet;
    # the Close button follows the Fusion palette like every other dialog.
    dlg = QDialog(parent)
    dlg.setWindowTitle("About FYPA")
    icon = _load_app_icon()
    if icon is not None:
        dlg.setWindowIcon(icon)

    layout = QVBoxLayout(dlg)
    layout.setContentsMargins(36, 28, 36, 24)
    layout.setSpacing(8)

    fangs = _load_fypa_fangs_pixmap(96)
    if fangs is not None:
        logo = QLabel()
        logo.setPixmap(fangs)
        logo.setAlignment(Qt.AlignCenter)
        layout.addWidget(logo)

    body = QLabel(
        "<div style='text-align:center;'>"
        f"<h2 style='color:{t['fg']}; margin:6px 0 0 0;'>FYPA</h2>"
        f"<p style='color:{t['accent']}; margin:2px 0;'>{product_title_html(t)}</p>"
        f"<p style='color:{t['fg_muted']}; margin:2px 0;'>Version {fypa_version}</p>"
        f"<p style='color:{t['fg_muted']}; margin:2px 0;'>"
        f"altium-monkey {altium_monkey_version()}</p>"
        f"<p style='margin:12px 0 2px 0;'>"
        f"<a href='{_GITHUB_URL}' style='color:{t['accent']};'>{_GITHUB_URL}</a>"
        "</p>"
        "</div>"
    )
    body.setTextFormat(Qt.RichText)
    body.setAlignment(Qt.AlignCenter)
    body.setOpenExternalLinks(True)
    layout.addWidget(body)

    layout.addSpacing(6)
    buttons = QHBoxLayout()
    buttons.addStretch(1)
    close_btn = QPushButton("Close")
    close_btn.setDefault(True)
    close_btn.clicked.connect(dlg.accept)
    buttons.addWidget(close_btn)
    buttons.addStretch(1)
    layout.addLayout(buttons)

    # Widen the dialog to roughly double its natural (content-driven) width
    # so the layout has more breathing room around the logo and text.
    hint = dlg.sizeHint()
    dlg.resize(hint.width() * 2, hint.height())
    dlg.exec()




def altium_monkey_version() -> str:
    """The installed altium-monkey version, for the About dialog.

    The package's own ``__version__`` comes first because it survives a
    PyInstaller build, which drops dist-info metadata unless the spec copies
    it. Package metadata is the fallback, then ``"not installed"``.
    """
    try:
        import altium_monkey
        version = getattr(altium_monkey, "__version__", None)
        if version:
            return str(version)
    except Exception:
        return "not installed"
    try:
        from importlib.metadata import version as _dist_version
        return _dist_version("altium-monkey")
    except Exception:
        return "unknown"




def product_title_html(t: dict) -> str:
    """The product name under the wordmark, ``FEM Y-parameter Power
    Analyser``, in the same form as FYTA's and FYSA's. Shared by the start
    window and About. *t* (the theme) is unused now that the "(beta)"
    qualifier is gone, but is kept so callers don't change.
    """
    del t
    return "FEM Y-parameter Power Analyser"




def _build_design_menu(window) -> None:
    """Add the viewer's Design menu (Set up sources and sinks / Review
    saved setup) to *window*'s menu bar. Viewer only: the routes it
    offers act on an open design."""
    design_menu = window.menuBar().addMenu("&Design")

    setup = QAction("&Set up sources and sinks…", window)
    setup.setStatusTip(
        "The ways to define where power enters the board and where it "
        "is drawn: in Altium, on the board, Auto setup or the Sources & "
        "Sinks tab.")

    def _open_setup() -> None:
        from fypa.viewer.setup_chooser import open_setup_chooser
        open_setup_chooser(window)

    setup.triggered.connect(_open_setup)
    design_menu.addAction(setup)

    review = QAction("&Review saved setup…", window)
    review.setStatusTip(
        "Decide what to do with saved setup entries this version of the "
        "design no longer matched: move each to a part, keep it for the "
        "next import, or remove it.")

    def _open_review() -> None:
        from fypa.viewer.setup_restore import open_setup_review
        open_setup_review(window)

    review.triggered.connect(_open_review)
    design_menu.addAction(review)


def _build_help_menu(window) -> None:
    """Add a Help menu (Open Log / Check for updates / About) to *window*'s menu bar.

    Shared by :class:`LauncherWindow` and :class:`PdnViewer` so both show
    the same Help entries immediately after their File menu."""
    help_menu = window.menuBar().addMenu("&Help")

    open_log = QAction("Open &Log", window)
    open_log.setStatusTip(
        "Open the FYPA log file in the system's default application."
    )
    open_log.triggered.connect(lambda: _open_log_file(window))
    help_menu.addAction(open_log)

    updates = QAction("Check for &updates…", window)
    updates.setStatusTip("See whether a newer version of FYPA is available.")

    def _check_updates() -> None:
        from fypa.viewer.update_ui import update_session
        update_session().check_now(window)

    updates.triggered.connect(_check_updates)
    help_menu.addAction(updates)

    about = QAction("&About", window)
    about.setStatusTip("Version information and a link to the project page.")
    about.triggered.connect(lambda: _show_about_dialog(window))
    help_menu.addAction(about)
