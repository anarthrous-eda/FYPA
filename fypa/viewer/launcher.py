"""The launcher window shown before a project is open."""
from __future__ import annotations

import logging
import time
from pathlib import Path
from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QAction, QKeySequence
from PySide6.QtWidgets import (
    QApplication,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QProgressDialog,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from fypa import startup
from fypa.viewer.title_bar import TitledWindow
from fypa.viewer.app_menus import _build_help_menu, product_title_html
from fypa.viewer.assets import (
    _force_native_window_icon,
    _load_app_icon,
    _load_fypa_fangs_pixmap,
    _set_window_aumid,
    fypa_wordmark_pixmap,
)
from fypa.viewer.display_defaults import _DISPLAY_PERCENTILE_HIGH, _VIA_CURRENT_WARN_A
from fypa.viewer.prefs import (
    _record_recent_altium_from_metadata,
    load_auto_solve_on_import,
    record_recent_gerber,
)
from fypa.viewer.project_open import (
    OPEN_DESIGN_CLEAN_LABEL,
    OPEN_DESIGN_CLEAN_SHORTCUT,
    OPEN_DESIGN_LABEL,
    _headless_platform,
    _open_altium_project_at,
    _open_solution_at,
    open_design_at,
    open_design_status_tip,
    pick_design,
)
from fypa.viewer.session import (
    _any_gerber_import_running,
    _clear_pending_altium_recent,
    _drop_pending_altium_recent,
    _register_viewer,
)
from fypa.viewer.settings_tab import _SettingsTabMixin
from fypa.viewer.solve_worker import _abort_solve_worker, _SolveProgressUpdater
from fypa.viewer.theme import _file_dialog_options, _T, current_theme_mode
from fypa.viewer.widgets import _esc

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from fypa.altium.loader import SolveSettings
    from fypa.viewer.solve_worker import _SolveWorker
    from fypa.viewer.window import PdnViewer


class LauncherWindow(_SettingsTabMixin, TitledWindow):
    """Minimal launcher window shown when FYPA is invoked with no project.

    Has just a File menu (Open Design / Load Solution / Exit), a centred welcome label, and a collapsible
    Recent panel down the left edge (:mod:`fypa.viewer.recent_panel`). Picking a project runs the same solve worker the main
    viewer uses; on success, a real :class:`PdnViewer` opens and this
    launcher closes itself.

    This module imports nothing heavy at the top: the window opens before the
    solver and the viewer are loaded (:mod:`fypa.startup`).
    """

    def __init__(self, *, defer_settings: bool = False) -> None:
        """*defer_settings*: leave the Settings tab, which needs the solver's
        modules, empty until :meth:`fill_settings_tab`."""
        super().__init__()
        self.setWindowTitle("FYPA")
        icon = _load_app_icon()
        if icon is not None:
            self.setWindowIcon(icon)
        # Wide enough for the welcome text beside the expanded Recent panel;
        # tall enough for the mode cards and their buttons under the logo.
        self.resize(1000, 650)

        # --- State the shared Settings-tab builder (_SettingsTabMixin) reads.
        # The launcher has no loaded design, so these are placeholders /
        # defaults; ``_settings_launcher_mode`` makes the builder skip the
        # design-only sections (Project/PcbDoc labels, stackup, Re-run /
        # Reload actions). The next import starts from Settings > Solver's
        # defaults for new designs, kept in step as they change there.
        self._settings_launcher_mode = True
        self._solve_settings: SolveSettings | None = None
        self.metadata = None
        self._loaded_project = None
        self._gl_viewer = None
        self._via_current_warn_a = _VIA_CURRENT_WARN_A
        self._display_percentile_high = _DISPLAY_PERCENTILE_HIGH
        self._settings_dirty = False

        # Two tabs: the welcome screen (Home) and a Settings tab that mirrors
        # the design-loaded viewer's Settings tab minus its design-only
        # sections (see _SettingsTabMixin._build_settings_tab, launcher mode).
        self.tabs = QTabWidget(self)
        self.tabs.addTab(self._build_home_tab(), "Home")
        self._settings_placeholder: QWidget | None = QWidget(self)
        self.tabs.addTab(self._settings_placeholder, "Settings")
        if not defer_settings:
            self.fill_settings_tab()
        self.tabs.currentChanged.connect(self._on_tab_changed)
        self._style_launcher_tabs()
        self.setCentralWidget(self.tabs)

        self._build_menubar()

        # Held across the async solve so Qt + Python keep them alive.
        self._solve_worker: _SolveWorker | None = None
        self._solve_progress_dlg: QProgressDialog | None = None
        self._solve_progress_updater: _SolveProgressUpdater | None = None

    def fill_settings_tab(self) -> None:
        """Build the Settings tab, once."""
        placeholder = self._settings_placeholder
        if placeholder is None:
            return
        self._settings_placeholder = None
        from fypa.altium.loader import SolveSettings
        from fypa.viewer.prefs import new_design_solve_defaults
        self._solve_settings = SolveSettings(**new_design_solve_defaults())
        page = self._build_settings_tab()
        index = self.tabs.indexOf(placeholder)
        current = self.tabs.currentIndex()
        self.tabs.removeTab(index)
        placeholder.deleteLater()
        self.tabs.insertTab(index, page, "Settings")
        self.tabs.setCurrentIndex(current)

    def _on_tab_changed(self, index: int) -> None:
        if (self._settings_placeholder is not None
                and self.tabs.widget(index) is self._settings_placeholder):
            startup.finish_loading()

    def _style_launcher_tabs(self) -> None:
        """Open-tab bar in the neutral APP-group colour, as Settings / Help
        have in the main window's strip - not the app-wide accent blue,
        which there marks the SETUP tabs."""
        self.tabs.setStyleSheet(
            "QTabBar::tab:selected { border-top-color: "
            f"{_T()['tab_bar_neutral']}; }}")

    def _build_home_tab(self) -> QWidget:
        """Build the Home (welcome) tab. Rebuilt wholesale on a theme change
        (see :meth:`_refresh_inline_theme`) so its inline-styled label, logo
        and background pick up the new colours - hence the auto-solve
        checkbox is created *and wired* here, not in ``_build_menubar``."""
        t = _T()
        centre = QWidget(self)
        layout = QVBoxLayout(centre)
        layout.setContentsMargins(40, 40, 40, 40)
        # The product title sits under the wordmark, above the mode cards; as
        # in FYTA and FYSA, an <h3> in the theme's text colour.
        title = QLabel(
            f"<h3 style='color:{t['fg']}; text-align:center; margin-top:2px; "
            f"margin-bottom:0;'>{product_title_html(t)}</h3>")
        title.setTextFormat(Qt.RichText)
        title.setAlignment(Qt.AlignCenter)
        label = QLabel(
            f"<p style='color:{t['fg_dim']}; font-size:smaller; font-style:italic; "
            "text-align:center;'>"
            "FYPA is a design-aid tool. Treat its results as guidance "
            "and validate against measurement."
            "</p>"
        )
        label.setTextFormat(Qt.RichText)
        label.setAlignment(Qt.AlignCenter)
        layout.setSpacing(0)
        layout.addStretch(1)
        # Smaller than before: the mode cards share the screen with it.
        fangs_pm = _load_fypa_fangs_pixmap(150)
        if fangs_pm is not None:
            fangs_label = QLabel()
            fangs_label.setPixmap(fangs_pm)
            fangs_label.setAlignment(Qt.AlignCenter)
            layout.addWidget(fangs_label)
        text_pm = fypa_wordmark_pixmap(
            50, dark=current_theme_mode() == "dark", text_colour=t["fg"])
        if text_pm is not None:
            text_label = QLabel()
            text_label.setPixmap(text_pm)
            text_label.setAlignment(Qt.AlignCenter)
            layout.addWidget(text_label)
        layout.addWidget(title)
        # DC or AC + DC: the product mode the next design opens in. Each
        # card's buttons (FYTA's launcher cards) open a design in its mode.
        from fypa.viewer.product_mode import build_mode_cards
        layout.addWidget(build_mode_cards(
            centre,
            buttons=[
                ("Open Design…", "Ctrl+O: an Altium .PrjPcb / .PcbDoc, a "
                 "KiCad .kicad_pro / .kicad_pcb or a .fypa project",
                 lambda _b: self._on_menu_open_design(clean=False)),
                ("Open (Clean)…", "Ctrl+Shift+L: read the design again, "
                 "without the caches or the saved setup (kept as a .bak)",
                 lambda _b: self._on_menu_open_design(clean=True)),
            ],
            more=("Try an example board…", "Open one of the boards that "
                  "ship with FYPA", self._example_menu)))
        layout.addWidget(label)
        # "Solve automatically on Altium import" now lives on the Settings tab
        # (General options); the import path reads the persisted pref directly.
        layout.addStretch(1)
        centre.setStyleSheet(f"background-color: {t['bg']};")

        # Collapsible Recent list down the left edge (its own theme-styled
        # widget, so it sits beside - not inside - the styled welcome area).
        from fypa.viewer.recent_panel import RecentPanel
        home = QWidget(self)
        row = QHBoxLayout(home)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(0)
        self._recent_panel = RecentPanel(self, home)
        row.addWidget(self._recent_panel)
        row.addWidget(centre, 1)
        return home

    def _refresh_inline_theme(self) -> None:
        """Launcher-side theme refresh, invoked by the shared Settings-tab
        theme picker (:meth:`_SettingsTabMixin._on_theme_combo_changed`).

        Rebuilds both launcher tabs so their inline-styled widgets and pinned
        backgrounds repaint in the new theme (the app-level palette + base
        stylesheet were already swapped by ``_on_theme_combo_changed``). The
        Settings tab is rebuilt last so its theme picker / status label are
        the ones left standing for the confirmation message below.
        """
        tabs = getattr(self, "tabs", None)
        if tabs is None:
            return
        keep_current = tabs.currentIndex()
        builders = {"Home": self._build_home_tab,
                    "Settings": self._build_settings_tab}
        for i in range(tabs.count()):
            builder = builders.get(tabs.tabText(i))
            if builder is None:
                continue
            title = tabs.tabText(i)
            old = tabs.widget(i)
            tabs.removeTab(i)
            if old is not None:
                old.setParent(None)
                old.deleteLater()
            tabs.insertTab(i, builder(), title)
        tabs.setCurrentIndex(keep_current)
        self._style_launcher_tabs()
        status = getattr(self, "_theme_status_label", None)
        if status is not None:
            t = _T()
            status.setText(
                f"<span style='color:{t['ok']};'>"
                f"Theme set to <b>{_esc(current_theme_mode().capitalize())}</b>."
                "</span>"
            )

    def _refresh_home_tab(self) -> None:
        """Rebuild the Home tab, so its mode cards show the stored product
        mode after Import Settings changed it underneath."""
        tabs = getattr(self, "tabs", None)
        if tabs is None:
            return
        for i in range(tabs.count()):
            if tabs.tabText(i) != "Home":
                continue
            keep_current = tabs.currentIndex()
            old = tabs.widget(i)
            tabs.removeTab(i)
            if old is not None:
                old.setParent(None)
                old.deleteLater()
            tabs.insertTab(i, self._build_home_tab(), "Home")
            tabs.setCurrentIndex(keep_current)
            return

    def _build_menubar(self) -> None:
        mb = self.menuBar()
        file_menu = mb.addMenu("&File")

        open_design = QAction(OPEN_DESIGN_LABEL, self)
        open_design.setShortcut(QKeySequence.Open)         # Ctrl+O
        open_design.setStatusTip(
            open_design_status_tip(load_auto_solve_on_import()))
        open_design.triggered.connect(
            lambda: self._on_menu_open_design(clean=False))
        file_menu.addAction(open_design)
        self._act_open_design = open_design

        open_design_clean = QAction(OPEN_DESIGN_CLEAN_LABEL, self)
        open_design_clean.setShortcut(OPEN_DESIGN_CLEAN_SHORTCUT)
        open_design_clean.setStatusTip(
            open_design_status_tip(load_auto_solve_on_import(), clean=True))
        open_design_clean.triggered.connect(
            lambda: self._on_menu_open_design(clean=True))
        file_menu.addAction(open_design_clean)

        open_gerber = QAction("Import &Gerber Files…", self)
        open_gerber.setShortcut("Ctrl+G")
        open_gerber.setStatusTip(
            "Pick a set of Gerber (RS-274X) + Excellon drill files; "
            "FYPA imports them and opens the editor so you can add "
            "sources / sinks."
        )
        open_gerber.triggered.connect(self._on_menu_import_gerber)
        file_menu.addAction(open_gerber)

        from fypa.viewer.tomachie_menu import add_load_custom_menu
        add_load_custom_menu(self, file_menu)

        file_menu.addSeparator()

        open_sol = QAction("&Load Solution…", self)
        open_sol.setShortcut("Ctrl+Shift+O")
        open_sol.setStatusTip(
            "Open a previously-saved solution pickle (no re-solve)."
        )
        open_sol.triggered.connect(self._on_menu_open_solution)
        file_menu.addAction(open_sol)

        file_menu.addSeparator()
        self._add_settings_file_actions(file_menu)

        file_menu.addSeparator()
        quit_act = QAction("E&xit", self)
        quit_act.setShortcut(QKeySequence.Quit)
        quit_act.triggered.connect(self.close)
        file_menu.addAction(quit_act)

        _build_help_menu(self)

    def _on_menu_import_gerber(self) -> None:
        """File > Import Gerber Files…  -  opens the import window (files
        and roles, stackup, review). The window runs the heavy per-layer
        render + geometry build on a background worker with its progress
        on the Review step; on success the viewer opens and the launcher
        closes."""
        startup.finish_loading()
        from fypa.viewer.gerber_import_wizard import run_gerber_import_wizard
        if _any_gerber_import_running():
            QMessageBox.information(
                self, "Import already running",
                "A previous Gerber import is still finishing in the "
                "background. Please wait a moment before starting another.",
            )
            return
        out = run_gerber_import_wizard(self)
        if out is None:
            return
        res, result, pseudo = out
        self._open_gerber_result(res, result, pseudo)

    def _start_gerber_import(self, result, pseudo) -> None:
        """Run the off-thread half of a Gerber import for already-chosen
        inputs (replayed from a Recent entry) behind a progress dialog."""
        startup.finish_loading()
        from fypa.viewer.gerber_import import run_gerber_import_with_progress
        if _any_gerber_import_running():
            QMessageBox.information(
                self, "Import already running",
                "A previous Gerber import is still finishing in the "
                "background. Please wait a moment before starting another.",
            )
            return
        run_gerber_import_with_progress(
            self, result, pseudo,
            lambda res: self._open_gerber_result(res, result, pseudo))

    def _open_gerber_result(self, res, result, pseudo) -> None:
        """Open the viewer on a finished Gerber import, close the launcher
        and record the import in the recent list."""
        stub_solution, metadata, loaded, pf = res
        new_win = self._open_viewer_and_close(
            stub_solution, metadata,
            initial_settings=self._gerber_initial_settings(metadata),
            loaded_project=loaded, project=pf,
        )
        if new_win is not None:
            record_recent_gerber(result, pseudo)

    def _on_menu_open_design(self, *, clean: bool = False) -> None:
        """File > Open Design[ (Clean)] and the mode cards' buttons: pick an
        Altium or KiCad design (or, not clean, a .fypa project); the file
        type picks the importer."""
        path = pick_design(self, "", clean=clean)
        if path is not None:
            open_design_at(self, path, clean=clean)

    def _example_menu(self, button=None) -> None:
        """The mode cards' "Try an example board…": a menu of the examples
        present (:mod:`fypa.examples`) below *button*."""
        from PySide6.QtWidgets import QMenu

        from fypa.examples import example_designs, working_copy
        examples = example_designs()
        if not examples:
            QMessageBox.information(
                self, "Examples", "The example designs (the ExampleDesigns "
                "folder) are not in this copy of FYPA.")
            return
        menu = QMenu(self)
        for label, path, desc in examples:
            a = menu.addAction(label)
            a.setToolTip(desc)
            a.setData(str(path))
        menu.setToolTipsVisible(True)
        pos = (button.mapToGlobal(button.rect().bottomLeft())
               if button is not None else self.mapToGlobal(self.rect().center()))
        chosen = menu.exec(pos)
        if chosen is not None:
            try:
                path = working_copy(Path(str(chosen.data())))
            except OSError as e:
                QMessageBox.warning(
                    self, "Examples",
                    f"Couldn't make a copy of the example to open:\n\n{e}")
                return
            _open_altium_project_at(self, path, None)

    def _on_solve_cancelled(self) -> None:
        """User clicked Cancel on the solve progress dialog. Forcibly kill
        the worker - the launcher is already the "home" state, so just stay
        here once the dialog is gone."""
        _clear_pending_altium_recent(self)
        _abort_solve_worker(self)

    def _cleanup_solve_worker(self) -> None:
        if self._solve_progress_updater is not None:
            self._solve_progress_updater.stop()
            self._solve_progress_updater.deleteLater()
            self._solve_progress_updater = None
        if self._solve_progress_dlg is not None:
            # QProgressDialog.close() routes through reject() → cancel(),
            # which emits canceled - and our canceled handler tears down
            # the in-flight solve. Drop the connection first so closing a
            # dialog whose worker finished naturally doesn't get treated
            # as a user cancel.
            try:
                self._solve_progress_dlg.canceled.disconnect(self._on_solve_cancelled)
            except (RuntimeError, TypeError):
                pass
            self._solve_progress_dlg.close()
            self._solve_progress_dlg = None
        if self._solve_worker is not None:
            self._solve_worker.deleteLater()
            self._solve_worker = None

    def _on_solve_failed(self, message: str) -> None:
        logging.getLogger(__name__).error("Solve failed: %s", message)
        _drop_pending_altium_recent(self)
        if getattr(self, "_cli_import_pending", False):
            # Drives main()'s exit code - see the tail of main().
            self._cli_import_failed = True
            if _headless_platform():
                # A modal here has no one to dismiss it: a CI job running
                # `FYPA gui` under the offscreen platform would block forever.
                # The message is already on stderr via the log above.
                self.close()
                return
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Critical)
        box.setWindowTitle("Solve failed")
        lines = message.splitlines()
        if len(lines) > 10 or len(message) > 500:
            box.setText(lines[0] if lines else "Solve failed")
            box.setDetailedText(message)
        else:
            box.setText(message)
        box.exec()

    def _on_solve_finished(self, new_solution, metadata: dict,
                           loaded_project, new_settings) -> None:
        new_win = self._open_viewer_and_close(
            new_solution, metadata,
            initial_settings=new_settings,
            loaded_project=loaded_project,
        )
        if new_win is not None:
            _record_recent_altium_from_metadata(metadata)
        _clear_pending_altium_recent(self)
        # Skipped directives, unsolved rails, disconnected copper, a failed
        # mesh: listed in the viewer's Design issues panel, with one pop-up
        # to say they are there.
        if new_win is not None:
            new_win._refresh_design_issues(announce=True, new_design=True)
        # An Altium project with no SOURCE/REGULATOR loads as an editor-mode
        # stub instead of failing - offer the ways to set it up. Last, so a
        # wizard the user picks doesn't open underneath the notices above.
        # A setup restored from beside the design (or one that couldn't be)
        # replaces the chooser.
        from fypa.viewer.diagnostics import _maybe_warn_needs_directives
        from fypa.viewer.setup_restore import adopt_restored_setup
        if not (new_win is not None
                and adopt_restored_setup(new_win, metadata, new_solution)):
            _maybe_warn_needs_directives(new_win or self, new_solution)

    def _on_menu_open_solution(self) -> None:
        path_str, _ = QFileDialog.getOpenFileName(
            self, "Open solution pickle", "",
            "Solution pickle (*.pkl);;All files (*)",
            options=_file_dialog_options(),
        )
        if not path_str:
            return
        _open_solution_at(self, Path(path_str))

    def _open_viewer_and_close(self, solution, metadata: dict | None,
                               *, initial_settings=None,
                               loaded_project=None,
                               project=None,
                               project_path=None) -> PdnViewer | None:
        from fypa.viewer.window import PdnViewer
        try:
            kwargs = {"metadata": metadata}
            if initial_settings is not None:
                kwargs["initial_settings"] = initial_settings
            if loaded_project is not None:
                kwargs["loaded_project"] = loaded_project
            if project is not None:
                kwargs["project"] = project
            if project_path is not None:
                kwargs["project_path"] = project_path
            _t = time.monotonic()
            new_win = PdnViewer(solution, **kwargs)
            logging.getLogger(__name__).info(
                "PdnViewer __init__ took %.2fs", time.monotonic() - _t,
            )
        except Exception as e:
            logging.getLogger(__name__).exception("Failed to open viewer")
            QMessageBox.critical(
                self, "Couldn't open viewer",
                f"Solution loaded but the viewer failed to open:\n\n"
                f"{type(e).__name__}: {e}",
            )
            return None
        new_win._tomachie_pdn = getattr(self, "_tomachie_pdn", None)
        if project is not None and getattr(project, "editor_directives", None):
            new_win._set_solve_stale(True)
        elif (loaded_project is not None
              and bool(getattr(solution, "solver_info", {}).get("stub"))):
            new_win._mark_awaiting_first_solve()
        _register_viewer(new_win)
        app = QApplication.instance()
        # The new viewer's GL widget show() is processed asynchronously,
        # so there's a one-tick window where visible_windows == 0 if we
        # hide/close the launcher synchronously - that trips
        # quitOnLastWindowClosed and the whole process exits. Disable
        # the auto-quit, hide the launcher, then restore the flag on the
        # next event-loop tick (by which time new_win is fully shown).
        prev_quit = app.quitOnLastWindowClosed()
        app.setQuitOnLastWindowClosed(False)
        new_win.show()
        _force_native_window_icon(new_win)
        _set_window_aumid(new_win)
        self.hide()
        QTimer.singleShot(
            0, lambda: app.setQuitOnLastWindowClosed(prev_quit)
        )
        return new_win
