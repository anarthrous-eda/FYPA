"""File menu, and project file save / open."""
from __future__ import annotations

import logging
from pathlib import Path

from fypa.viewer.tomachie_menu import pdn_choice as _tomachie_pdn_choice
from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QAction, QKeySequence
from PySide6.QtWidgets import (
    QApplication,
    QDialog,
    QFileDialog,
    QLabel,
    QMessageBox,
    QProgressDialog,
    QPushButton,
    QVBoxLayout,
)

from fypa.viewer.assets import _force_native_window_icon, _set_window_aumid
from fypa.viewer.plain_text import plain
from fypa.viewer.prefs import _record_recent_altium_from_metadata, load_auto_solve_on_import
from fypa.viewer.session import (
    _any_gerber_import_running,
    _clear_pending_altium_recent,
    _drop_pending_altium_recent,
    _register_viewer,
    _reject_if_background_load_running,
    _reject_if_solve_running,
    _retire_viewer,
    _stash_pending_altium_recent,
)
from fypa.viewer.solve_worker import _abort_solve_worker, _SolveProgressUpdater, _SolveWorker
from fypa.viewer.theme import _file_dialog_options, _T
from fypa.viewer.widgets import _esc


class _SaveStageError(Exception):
    """A save step failed; carries the dialog title and the file it was
    writing so the error box names the right one."""

    def __init__(self, title: str, target, error: BaseException) -> None:
        super().__init__(f"{title}: {target}: {error}")
        self.title = title
        self.target = target
        self.error = error


class _ProjectSaveDialog(QDialog):
    """The Ctrl+S popup. Two choices: save the project file only, or save
    the project file plus the latest solver run. ``choice`` is ``"project"``,
    ``"all"``, or ``None`` (cancelled) after :meth:`exec`.

    Keyboard: ``S`` (or a second ``Ctrl+S``) picks project-only; ``A`` picks
    save-all when it's available, falling back to project-only otherwise.
    """

    def __init__(self, parent, allow_all: bool) -> None:
        super().__init__(parent)
        self.setWindowTitle("Save project")
        self.setModal(True)
        self.choice: str | None = None
        self._allow_all = bool(allow_all)
        lay = QVBoxLayout(self)
        lay.addWidget(QLabel("Save the FYPA project?"))

        self._save_btn = QPushButton("Save project  (S)")
        self._save_btn.clicked.connect(lambda: self._pick("project"))
        lay.addWidget(self._save_btn)

        self._all_btn = QPushButton("Save project + latest solver run  (A)")
        self._all_btn.setEnabled(self._allow_all)
        if not self._allow_all:
            self._all_btn.setToolTip(
                "No solver run since the last save."
            )
        self._all_btn.clicked.connect(lambda: self._pick("all"))
        lay.addWidget(self._all_btn)

        cancel = QPushButton("Cancel")
        cancel.clicked.connect(self.reject)
        lay.addWidget(cancel)
        self._save_btn.setDefault(True)

    def _pick(self, choice: str) -> None:
        self.choice = choice
        self.accept()

    def keyPressEvent(self, event) -> None:
        key = event.key()
        if key == Qt.Key_S:          # S or Ctrl+S → project-only save
            self._pick("project")
        elif key == Qt.Key_A:        # A → save-all (or project-only if N/A)
            self._pick("all" if self._allow_all else "project")
        else:
            super().keyPressEvent(event)


def _ask_reload_unchanged(parent, project_name: str) -> bool:
    """Reload Design with nothing changed on disk: True to reload anyway."""
    box = QMessageBox(parent)
    box.setIcon(QMessageBox.Icon.Question)
    box.setWindowTitle("Reload Design")
    box.setText(plain(f"No changes found in {project_name} or its schematic and "
                "board files since FYPA read them."))
    box.setInformativeText(
        "Reloading reads the design again and solves it, which gives the "
        "result already on screen. If you changed the design in Altium, "
        "KiCad or Allegro, save it there first.")
    reload_btn = box.addButton("Reload Anyway",
                               QMessageBox.ButtonRole.AcceptRole)
    cancel = box.addButton(QMessageBox.StandardButton.Cancel)
    box.setDefaultButton(cancel)
    box.setEscapeButton(cancel)
    box.exec()
    return box.clickedButton() is reload_btn


class _FileMenuMixin:
    """File menu, and project file save / open."""

    # --- File menu ----------------------------------------------------------

    def _build_menubar(self) -> None:
        """File menu so the viewer can be used standalone - pick a .PrjPcb
        to solve and view, save the current solution, or open a
        previously-pickled solution."""
        from fypa.viewer.app_menus import _build_design_menu, _build_help_menu
        from fypa.viewer.project_open import (
            OPEN_DESIGN_CLEAN_LABEL,
            OPEN_DESIGN_CLEAN_SHORTCUT,
            OPEN_DESIGN_LABEL,
            open_design_status_tip,
        )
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

        reload_design = QAction("Reload &Design", self)
        reload_design.setShortcut("Ctrl+R")
        reload_design.setStatusTip(
            "Read the Altium, KiCad or Allegro design from disk again and solve it "
            "with the same setup - for a design edited since FYPA read it."
        )
        reload_design.triggered.connect(
            lambda: self._on_reload_design_info())
        file_menu.addAction(reload_design)
        self._act_reload_design = reload_design

        solve = QAction("R&un", self)
        solve.setShortcut("F5")
        solve.setStatusTip(
            "Run the solver with the current setup and settings - the Solve "
            "button at the right-hand end of the tab row."
        )
        solve.triggered.connect(lambda: self._on_solve_requested())
        file_menu.addAction(solve)
        self._act_solve = solve

        # "Solve automatically on import" is set in Settings > General options,
        # not the File menu; the import flow reads the persisted pref directly.

        from fypa.viewer.tomachie_menu import add_load_custom_menu
        add_load_custom_menu(self, file_menu)

        # Main window only (the launcher has the Recent side panel): one
        # item, no submenu - it pops up the same list the launcher shows.
        open_recent = QAction("Open &Recent…", self)
        open_recent.setStatusTip(
            "Pick a recent design, project or solution - the same list as "
            "the start window's Recent panel."
        )
        open_recent.triggered.connect(self._on_menu_open_recent)
        file_menu.addAction(open_recent)

        file_menu.addSeparator()
        import_setup = QAction("Import Se&tup from Another Design…", self)
        import_setup.setStatusTip(
            "Copy the sources, sinks and regulators set up on another design "
            "(or another version of this one) onto this design, matching "
            "each to a part here - from its .fypa-setup.json, .fypa or "
            ".PcbDoc.")

        def _import_setup() -> None:
            from fypa.viewer.setup_import import import_setup_from_design
            import_setup_from_design(self)

        import_setup.triggered.connect(_import_setup)
        file_menu.addAction(import_setup)

        file_menu.addSeparator()

        save_proj = QAction("Save &Project", self)
        save_proj.setShortcut("Ctrl+S")
        save_proj.setStatusTip(
            "Save the .fypa project file (editor changes, net renames, and "
            "links to the design-info / solution pickles)."
        )
        save_proj.triggered.connect(self._on_ctrl_s)
        file_menu.addAction(save_proj)

        save_proj_as = QAction("Save Project &As…", self)
        save_proj_as.setStatusTip(
            "Save the project to a new .fypa file."
        )
        save_proj_as.triggered.connect(self._on_menu_save_project_as)
        file_menu.addAction(save_proj_as)

        save_sol = QAction("&Save Solution…", self)
        save_sol.setStatusTip(
            "Save just the current solution to a .pkl file (remembers the "
            "design it came from so it can be re-solved)."
        )
        save_sol.triggered.connect(self._on_menu_save_solution)
        file_menu.addAction(save_sol)

        open_sol = QAction("&Load Solution…", self)
        open_sol.setShortcut("Ctrl+Shift+O")
        open_sol.setStatusTip(
            "Open a previously-saved solution pickle (no re-solve)."
        )
        open_sol.triggered.connect(self._on_menu_open_solution)
        file_menu.addAction(open_sol)

        file_menu.addSeparator()
        export_menu = file_menu.addMenu("&Export")

        export_paraview = QAction("&ParaView…", self)
        export_paraview.setStatusTip(
            "Write the current solution as VTK files (one .vtu per copper "
            "layer, with per-vertex voltage) into a directory of your choice "
            "for opening in ParaView."
        )
        export_paraview.triggered.connect(self._on_menu_export_paraview)
        export_menu.addAction(export_paraview)

        export_topology = QAction("&Topology Debug Files…", self)
        export_topology.setStatusTip(
            "Write topology.pkl, wiring.json and topology.svg (the Topology "
            "tab's diagram and wiring) into a folder of your choice, for "
            "offline debugging."
        )
        export_topology.triggered.connect(self._topology_dump_debug)
        export_menu.addAction(export_topology)

        export_fyta = QAction("Heat for &FYTA…", self)
        export_fyta.setStatusTip(
            "Write the solved part powers and copper heat as a .fyheat file "
            "for FYTA, the thermal analyser (File > Import FYPA Results…)."
        )
        export_fyta.triggered.connect(self._on_menu_export_fyta_heat)
        export_menu.addAction(export_fyta)

        file_menu.addSeparator()
        self._add_settings_file_actions(file_menu)

        file_menu.addSeparator()
        close_proj = QAction("&Close Project", self)
        close_proj.setShortcut("Ctrl+W")
        close_proj.setStatusTip(
            "Close the current project and return to the launcher window"
        )
        close_proj.triggered.connect(self._on_menu_close_project)
        file_menu.addAction(close_proj)

        file_menu.addSeparator()
        quit_act = QAction("E&xit", self)
        quit_act.setShortcut(QKeySequence.Quit)          # Ctrl+Q
        quit_act.triggered.connect(self.close)
        file_menu.addAction(quit_act)

        # Menu bar order: File, View, Design, Reports, Help.
        self._build_view_menu()
        _build_design_menu(self)
        self._build_reports_menu()
        _build_help_menu(self)

    def _build_reports_menu(self) -> None:
        """Reports menu - its own top-level entry (rather than buried under
        File > Export) so the design report is easy to find."""
        reports_menu = self.menuBar().addMenu("&Reports")

        generate = QAction("&Generate Report…", self)
        generate.setShortcut("Ctrl+Shift+R")
        generate.setStatusTip(
            "Write a design report (HTML or PDF) documenting the solved "
            "rails: an executive summary of every rail's pass / fail status, "
            "then each rail's voltage at loads, heatmaps, vias and "
            "decoupling."
        )
        generate.triggered.connect(self._on_menu_export_report)
        reports_menu.addAction(generate)

    def _build_view_menu(self) -> None:
        """View menu - the display toggles that used to be side-panel
        checkboxes (2D/3D view, via heatmap, no-current copper colour, FEM
        mesh overlay).

        Each action drives its hidden backing checkbox via ``toggle()`` so
        the rest of the viewer's logic is untouched, and carries no
        ``QShortcut`` of its own - the existing window hotkeys (see
        :meth:`_install_hotkeys`) still own the keys, and the menu labels
        merely echo them. Labels flip with state; see
        :meth:`_refresh_view_menu_labels`."""
        view_menu = self.menuBar().addMenu("&View")

        self._act_view_3d = QAction(self)
        self._act_view_3d.setStatusTip(
            "Switch between the 2D top-down heatmap and the 3D perspective "
            "view of the stacked copper layers."
        )
        self._act_view_3d.triggered.connect(
            lambda: self.view_3d_box.toggle())
        view_menu.addAction(self._act_view_3d)

        self._act_relief = QAction(self)
        self._act_relief.setStatusTip(
            "3D mode: raise the copper by its heatmap value so voltage drop "
            "reads as a slope (the higher the voltage, the higher it is "
            "drawn). Cycles Off → Per layer → Ignoring layers. From 2D, "
            "switches to 3D with per-layer relief."
        )
        self._act_relief.triggered.connect(self._hotkey_toggle_relief)
        view_menu.addAction(self._act_relief)

        # Same remembered choice as the side panel's "Show relief axis".
        self._act_relief_axis = QAction(self)
        self._act_relief_axis.setStatusTip(
            "Ignoring layers relief: stand a ruler beside the copper that "
            "shows what value each height is, from the colour scale's Min "
            "to its Max. Remembered across launches."
        )
        self._act_relief_axis.triggered.connect(
            lambda: self.relief_axis_box.toggle())
        view_menu.addAction(self._act_relief_axis)

        self._act_heatmap_vias = QAction(self)
        self._act_heatmap_vias.setStatusTip(
            "Colour via and plated-through-hole cylinders by the active "
            "heatmap mode instead of solid orange / grey (3D mode only)."
        )
        self._act_heatmap_vias.triggered.connect(
            lambda: self.heatmap_vias_box.toggle())
        view_menu.addAction(self._act_heatmap_vias)

        self._act_colour_stubs = QAction(self)
        self._act_colour_stubs.setStatusTip(
            "Draw copper that carries no current as flat dim grey instead "
            "of its approximate (voltage-sampled) heatmap colour."
        )
        self._act_colour_stubs.triggered.connect(
            lambda: self.colour_stubs_box.toggle())
        view_menu.addAction(self._act_colour_stubs)

        self._act_show_mesh = QAction(self)
        self._act_show_mesh.setStatusTip(
            "Overlay the FEM triangulation on the heatmap as a fine dark "
            "wireframe - useful for judging local mesh density."
        )
        self._act_show_mesh.triggered.connect(
            lambda: self.show_mesh_box.toggle())
        view_menu.addAction(self._act_show_mesh)

        # Same preference as Settings > Display options (persisted there).
        self._act_markers_on_top = QAction(self)
        self._act_markers_on_top.setStatusTip(
            "Paint source, sink, series and via markers over every layer, "
            "or let copper drawn above a marker's layer hide it (copper "
            "with some transparency shows the marker through it). "
            "Remembered across launches."
        )
        self._act_markers_on_top.triggered.connect(
            lambda: self._set_markers_always_on_top(
                not self._gl_viewer.markers_always_on_top()))
        view_menu.addAction(self._act_markers_on_top)

        self._act_board_origin = QAction(self)
        self._act_board_origin.setStatusTip(
            "Mark the board origin (0 mm, 0 mm) - the design's user origin, "
            "which every coordinate shown is measured from - with a circle "
            "and cross. Remembered across launches."
        )
        self._act_board_origin.triggered.connect(
            lambda: self._set_show_board_origin(
                not self._gl_viewer.show_board_origin()))
        view_menu.addAction(self._act_board_origin)

        view_menu.addSeparator()
        fit_act = QAction("Fit to board", self)
        fit_act.setStatusTip(
            "Reset the heatmap view so the whole board fills the viewport "
            "- use it after panning or zooming far away from the board. "
            "In 3D, also resets the camera angle."
        )
        fit_act.triggered.connect(self._fit_board_to_view)
        view_menu.addAction(fit_act)

        # Ctrl+F is the window hotkey's (see _install_hotkeys); the label
        # echoes it, as the other View entries do.
        find_act = QAction("Find part or pad… (Ctrl+F)", self)
        find_act.setStatusTip(
            "Find a part on the board by its designator or part number, or a "
            "pad as U1-1 (Board tab). In editor mode a part is selected as if "
            "clicked; otherwise the yellow ring marks it. A pad is selected "
            "as if clicked and ringed. Zoom to frames it too."
        )
        find_act.triggered.connect(self._open_find_bar)
        view_menu.addAction(find_act)

    def _refresh_view_menu_labels(self) -> None:
        """Update the View menu item labels to track the current display
        state. Wired to each backing checkbox's ``toggled`` signal, so it
        fires whether the toggle came from the menu, a hotkey, or a
        restored project setting."""
        if not hasattr(self, "_act_view_3d"):
            return
        self._act_view_3d.setText(
            "2D View (2)" if self.view_3d_box.isChecked()
            else "3D View (3)")
        relief_mode = (self.relief_combo.currentIndex()
                       if self.view_3d_box.isChecked() else 0)
        self._act_relief.setText(
            "Relief View [{}] (Z)".format(
                ("off", "per layer", "ignoring layers")[relief_mode]))
        axis_act = getattr(self, "_act_relief_axis", None)
        axis_box = getattr(self, "relief_axis_box", None)
        if axis_act is not None and axis_box is not None:
            axis_act.setText(
                "Relief axis [shown]" if axis_box.isChecked()
                else "Relief axis [hidden]")
            # Only that relief has one base for every layer to measure from.
            axis_act.setEnabled(relief_mode == 2)
        self._act_heatmap_vias.setText(
            "Heatmap vias / PTH [enabled] (V)"
            if self.heatmap_vias_box.isChecked()
            else "Heatmap vias / PTH [disabled] (V)")
        self._act_colour_stubs.setText(
            "No current copper colour [heatmap]"
            if self.colour_stubs_box.isChecked()
            else "No current copper colour [grey]")
        self._act_show_mesh.setText(
            "Hide Mesh" if self.show_mesh_box.isChecked()
            else "Show Mesh")
        act = getattr(self, "_act_markers_on_top", None)
        gl = getattr(self, "_gl_viewer", None)
        if act is not None and gl is not None:
            act.setText(
                "Markers always on top [enabled]"
                if gl.markers_always_on_top()
                else "Markers always on top [disabled]")
        act = getattr(self, "_act_board_origin", None)
        if act is not None and gl is not None:
            act.setText(
                "Board origin (0, 0) [shown]"
                if gl.show_board_origin()
                else "Board origin (0, 0) [hidden]")

    def _set_show_board_origin(self, on: bool) -> None:
        """View > Board origin: persist + live-apply the origin glyph."""
        from fypa.viewer.prefs import save_show_board_origin
        on = bool(on)
        save_show_board_origin(on)
        gl = getattr(self, "_gl_viewer", None)
        if gl is not None:
            gl.set_show_board_origin(on)
        self._refresh_view_menu_labels()

    def _menu_start_dir(self) -> str:
        """Best-effort starting directory for the file dialogs: the folder
        of the currently-loaded project if we have one, else CWD."""
        if self.metadata:
            current = self.metadata.get("prjpcb_path")
            if current:
                parent = Path(current).parent
                if parent.exists():
                    return str(parent)
        return ""

    def _project_cache_dir_str(self) -> str:
        """Best-effort cache subfolder for the currently-loaded project,
        as a string suitable for QFileDialog. Empty string if we don't
        know enough to compute one - the dialog will then default to the
        user's CWD."""
        if not self.metadata:
            return ""
        prjpcb = self.metadata.get("prjpcb_path")
        pcbdoc = self.metadata.get("pcbdoc_path")
        if not prjpcb:
            return ""
        try:
            from fypa.cli import _project_cache_dir
            cache_dir = _project_cache_dir(
                Path(prjpcb), Path(pcbdoc) if pcbdoc else None,
            )
            cache_dir.mkdir(parents=True, exist_ok=True)
            return str(cache_dir)
        except Exception:
            return ""

    def _on_menu_import_gerber(self) -> None:
        """File > Import Gerber Files…  -  opens the import window (files
        and roles, stackup, review), which runs the import itself; the
        resulting viewer replaces this one.

        PdnViewer doesn't share LauncherWindow's ``_open_viewer_and_close``
        helper, so :meth:`_open_gerber_result` opens the new viewer directly
        and retires this one (the same pattern ``_on_solve_finished`` /
        ``_on_resolve_finished`` use)."""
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
        inputs (a replayed Recent entry) behind a progress dialog; the
        resulting viewer replaces this one."""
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
        """Open a viewer on a finished Gerber import, record it as recent
        and retire this window."""
        from fypa.viewer.prefs import record_recent_gerber
        from fypa.viewer.window import PdnViewer
        log = logging.getLogger(__name__)
        stub_solution, metadata, loaded, pf = res
        prev_geometry = self.geometry()
        prev_maximized = self.isMaximized()
        prev_fullscreen = self.isFullScreen()
        try:
            new_win = PdnViewer(
                stub_solution,
                metadata=metadata,
                initial_settings=self._gerber_initial_settings(metadata),
                loaded_project=loaded,
                project=pf,
            )
            new_win._mark_awaiting_first_solve()
            _register_viewer(new_win)
            new_win.setGeometry(prev_geometry)
            if prev_fullscreen:
                new_win.showFullScreen()
            elif prev_maximized:
                new_win.showMaximized()
            else:
                new_win.show()
            _force_native_window_icon(new_win)
            _set_window_aumid(new_win)
        except Exception as e:
            log.exception("Failed to open viewer after Gerber import")
            QMessageBox.critical(
                self, "Couldn't open viewer",
                plain("Gerber import succeeded but the viewer failed to "
                f"open:\n\n{type(e).__name__}: {e}"),
            )
            return
        record_recent_gerber(result, pseudo)
        QTimer.singleShot(0, lambda: _retire_viewer(self))

    def _on_menu_open_design(self, *, clean: bool = False) -> None:
        """File > Open Design[ (Clean)]: pick an Altium, KiCad or Allegro design (or,
        not clean, a .fypa project); the file type picks the importer.
        Clean ignores caches; both honour the auto-solve preference."""
        from fypa.viewer.project_open import open_design_at, pick_design
        path = pick_design(self, self._menu_start_dir(), clean=clean)
        if path is not None:
            open_design_at(self, path, clean=clean)

    def _on_menu_save_solution(self) -> None:
        """File > Save Solution…  →  prompt for a path (defaulting to this
        project's cache folder) and write the current solution there. The
        embedded metadata still carries ``prjpcb_path`` + ``pcbdoc_path``
        so the saved file can drive a later Re-run / Reload Design."""
        self._whatif_ensure_base()
        if self.solution is None:
            QMessageBox.information(
                self, "Nothing to save",
                "There's no solution loaded in this window to save.",
            )
            return
        start_dir = self._project_cache_dir_str() or self._menu_start_dir()
        project_name = "solution"
        if self.metadata:
            prjpcb = self.metadata.get("prjpcb_path")
            if prjpcb:
                project_name = Path(prjpcb).stem
        default_name = f"{project_name}.pkl"
        default_path = str(Path(start_dir) / default_name) if start_dir else default_name
        path_str, _ = QFileDialog.getSaveFileName(
            self, "Save solution",
            default_path,
            "Solution pickle (*.pkl);;All files (*)",
            options=_file_dialog_options(),
        )
        if not path_str:
            return
        from fypa.cli import save_solution_file
        from fypa.viewer.save_progress import run_save_with_progress
        solution, metadata = self.solution, self.metadata
        _, e = run_save_with_progress(
            self, "Saving solution",
            lambda status: save_solution_file(
                Path(path_str), solution, metadata, status=status),
        )
        if e is not None:
            QMessageBox.critical(
                self, "Couldn't save solution",
                plain(f"Failed to write {path_str}:\n\n{type(e).__name__}: {e}"),
            )
            return
        label = getattr(self, "_settings_status_label", None)
        if label is not None:
            label.setText(
                f"<span style='color:{_T()['ok']};'>Saved solution to "
                f"{_esc(path_str)}</span>"
            )

    def _export_drop_references(self) -> dict[int, float]:
        """Voltage Drop reference for each solved layer of the whole board,
        keyed by its index in the solution: its rail's own source voltage,
        the same reference the Voltage Drop heatmap uses (every net of
        every rail, whatever is showing)."""
        refs = self._drop_references(
            list(self._rail_to_members), all_members=True)
        return {index: refs[net]
                for (_phys, net), index in self._index_by_pair.items()
                if net in refs}

    def _on_menu_export_paraview(self) -> None:
        """File > Export > ParaView…  →  prompt for an output directory and
        write one ``.vtu`` per copper layer there (per-vertex voltage scalar
        field). The files open natively in ParaView for 3-D stackup views,
        slicing, contours, etc. - see docs/user-guide/06-paraview-export.md.

        On any failure we surface a short modal and leave the full traceback
        in the Messages tab / log file (via ``logger.exception``) so the
        user has somewhere to look without us dumping a wall of text into
        the popup."""
        log = logging.getLogger(__name__)
        if self.solution is None:
            QMessageBox.information(
                self, "Nothing to export",
                "There's no solution loaded in this window to export.",
            )
            return
        start_dir = self._project_cache_dir_str() or self._menu_start_dir()
        out_dir_str = QFileDialog.getExistingDirectory(
            self, "Export to ParaView - pick output directory", start_dir,
            options=_file_dialog_options() | QFileDialog.Option.ShowDirsOnly,
        )
        if not out_dir_str:
            return
        n_files: int | None = None
        try:
            from fypa.altium_geometry import solve_copper_conductivity
            from fypa.paraview_export import export_lean_solution
            via_rows: list[dict] | None = None
            try:
                via_rows = self._get_or_compute_via_rows()
            except Exception:
                log.warning(
                    "Via report unavailable for ParaView export", exc_info=True)
            n_files = export_lean_solution(
                self.solution,
                Path(out_dir_str),
                via_rows=via_rows,
                voltage_drop_references=self._export_drop_references(),
                copper_conductivity=solve_copper_conductivity(self.metadata),
                metadata=self.metadata,
            )
        except Exception:
            log.exception(
                "ParaView export to %s failed", out_dir_str)
            QMessageBox.critical(
                self, "Export Failed",
                "Export Failed, see Messages tab or log file",
            )
            return
        log.info("ParaView export wrote %d VTU file(s) to %s",
                 n_files, out_dir_str)
        label = getattr(self, "_settings_status_label", None)
        if label is not None:
            label.setText(
                f"<span style='color:{_T()['ok']};'>Exported {n_files} "
                f"ParaView VTU file(s) to {_esc(out_dir_str)}</span>"
            )
        self.statusBar().showMessage(
            f"Exported {n_files} ParaView VTU file(s) to {out_dir_str}", 5000)
        QMessageBox.information(
            self, "Export Successful",
            plain(f"Export Successful - wrote {n_files} VTU file(s) to:\n\n"
            f"{out_dir_str}"),
        )

    def _on_menu_export_fyta_heat(self) -> None:
        """File > Export > Heat for FYTA…: work out the run's part powers and
        copper heat off the GUI thread, let the user tick what to include,
        then write the ``.fyheat`` (:mod:`fypa.fyta_export`)."""
        log = logging.getLogger(__name__)
        # The base design's run, as the report documents, not a scenario.
        ensure_base = getattr(self, "_whatif_ensure_base", None)
        if ensure_base is not None:
            ensure_base()
        if self.solution is None or not self._has_solve_results():
            QMessageBox.information(
                self, "Nothing to export",
                "Run the design first - the heat for FYTA comes from the "
                "solved results.")
            return
        from fypa.fyta_export import FILE_FILTER, SUFFIX, build_export
        from fypa.viewer.fyta_export_dialog import FytaHeatDialog
        from fypa.viewer.session import _run_background_load

        solution, metadata = self.solution, self.metadata or {}
        # The Vias tab's rows when it has worked them out; else the worker does.
        via_rows = getattr(self, "_vias_rows_cache", None)

        def _work():
            try:
                return build_export(solution, metadata, via_rows=via_rows)
            except Exception:
                log.exception("Heat for FYTA: working out the export failed")
                raise

        def _fail(exc_type: str, message: str) -> None:
            QMessageBox.critical(
                self, "Export Failed",
                plain(f"Couldn't work out the heat for FYTA:\n\n{exc_type}: {message}"
                "\n\nSee the Messages tab for details."))

        def _chosen(export) -> None:
            dlg = FytaHeatDialog(self, export)
            if dlg.exec() != QDialog.Accepted:
                return
            parts, copper = dlg.include_parts, dlg.include_copper
            stem = (Path(export.design_name).stem
                    or str(metadata.get("project_name") or "design"))
            start = Path(self._menu_start_dir()) / f"{stem}{SUFFIX}"
            path_str, _ = QFileDialog.getSaveFileName(
                self, "Save Heat for FYTA", str(start), FILE_FILTER,
                options=_file_dialog_options())
            if not path_str:
                return
            path = Path(path_str)
            if path.suffix.lower() != SUFFIX:
                path = path.with_name(path.name + SUFFIX)

            def _write():
                try:
                    return export.write(path, parts=parts, copper=copper)
                except Exception:
                    log.exception("Heat for FYTA: writing %s failed", path)
                    raise

            def _written(_p) -> None:
                log.info("Heat for FYTA written to %s", path)
                label = getattr(self, "_settings_status_label", None)
                if label is not None:
                    label.setText(f"<span style='color:{_T()['ok']};'>Saved "
                                  f"heat for FYTA to {_esc(str(path))}</span>")
                self.statusBar().showMessage(f"Saved heat for FYTA to {path}", 5000)

            _run_background_load(self, _write, _written, _fail,
                                 title="Heat for FYTA", label="Writing the file…")

        _run_background_load(
            self, _work, _chosen, _fail, title="Heat for FYTA",
            label="Working out the part powers and the copper heat…")

    # --- Project file save / open -------------------------------------------

    def _project_pickle_paths(self) -> tuple[str | None, str | None]:
        """Best-effort ``(design_info_pkl, solve_pkl)`` cache paths for the
        loaded project. The design-info path is returned only if the file
        actually exists; the solve path is the standard cache location."""
        prjpcb = self.metadata.get("prjpcb_path") if self.metadata else None
        pcbdoc = self.metadata.get("pcbdoc_path") if self.metadata else None
        if not prjpcb:
            return None, None
        try:
            from fypa.cli import _design_info_cache_path, _solve_cache_path
            di = _design_info_cache_path(
                Path(prjpcb), Path(pcbdoc) if pcbdoc else None)
            sv = _solve_cache_path(
                Path(prjpcb), Path(pcbdoc) if pcbdoc else None)
            return (str(di) if di.exists() else None, str(sv))
        except Exception:
            return None, None

    def _prompt_project_path(self) -> Path | None:
        """Ask the user where to write the ``.fypa`` project file."""
        start = self._menu_start_dir()
        name = "project.fypa"
        if self.metadata and self.metadata.get("prjpcb_path"):
            name = Path(self.metadata["prjpcb_path"]).stem + ".fypa"
        default = str(Path(start) / name) if start else name
        path_str, _ = QFileDialog.getSaveFileName(
            self, "Save project as", default,
            "FYPA project (*.fypa);;All files (*)",
            options=_file_dialog_options(),
        )
        if not path_str:
            return None
        if not path_str.lower().endswith(".fypa"):
            path_str += ".fypa"
        return Path(path_str)

    def _store_viewer_settings(self, proj) -> None:
        """Fold persistable viewer state into ``proj.viewer_settings`` so the
        next :meth:`fypa.project_file.ProjectFile.save` writes it: the
        capacitor loop-inductance knobs and the Board Features overlay
        colours and visibility.

        Each entry is ``{"primary": [r, g, b]}``, stored in full so a
        reopened project shows exactly the colours the user left even if a
        built-in default later changes. A ``"bottom"`` key is added only
        when the user pinned a distinct Bottom-side colour for a split
        layer - i.e. the bottom colour is written only once changed."""
        # Capacitor loop-inductance knobs - persisted whenever they've been
        # materialised (reading them is what the Capacitors tab / Settings
        # group does on first use). Overlay visibility is stored even when
        # overlay colours are not yet initialised.
        canvas = getattr(self, "_canvas", None)
        if canvas is not None:
            proj.viewer_settings["canvas"] = canvas.state()
        caploop = getattr(self, "_caploop_settings_obj", None)
        if caploop is not None:
            proj.viewer_settings["caploop"] = caploop.to_dict()

        # No footprint_convention here: _set_footprint_convention already
        # writes it into the project's viewer_settings the moment the user
        # picks one, and this method does not clear the dict. Repeating it
        # read from self._project while writing into the PASSED proj (the
        # wrong project for any future Save-As), and stamped "auto" into
        # every saved .fypa for users who never touched the setting.

        sidebar_w = getattr(self, "_sidebar_requested_w", None)
        if isinstance(sidebar_w, int) and sidebar_w > 0:
            proj.viewer_settings["sidebar_content_w"] = int(sidebar_w)

        # Board Features: the layer views' rows and colours, and the
        # realistic board's (see fypa.viewer.panels.overlays).
        settings = getattr(self, "_overlay_settings", None)
        if callable(settings):
            proj.viewer_settings.update(settings())

    def _save_project(self, path: Path | None = None, *,
                      solution_target: Path | None = None) -> bool:
        """Write the ``.fypa`` project file. Falls back to a Save-As prompt
        when no path is known yet. Returns True on success.

        With ``solution_target`` the current solution is pickled there first
        and the project points at it (Save project + latest solver run).

        The file work - copying the cache pickles beside the ``.fypa`` and
        pickling the solution, hundreds of MB on a large design - runs on a
        worker thread behind a progress dialog, so the window doesn't freeze.
        Everything that reads viewer state happens here on the GUI thread
        first; the worker only sees plain values."""
        if getattr(self, "_project_save_running", False):
            return False
        if getattr(self, "_scenario_form", None) and not self._scenario_form_valid():
            return False
        # Save the base pair even while inspecting a scenario or a comparison.
        # All editable base inputs stay in their own Properties page.
        solution, metadata = self._whatif_base_pair()
        proj = self._ensure_project()
        if path is None:
            path = self._project_path
        if path is None:
            path = self._prompt_project_path()
            if path is None:
                return False
        path = Path(path)
        if metadata:
            proj.prjpcb_path = proj.prjpcb_path or metadata.get("prjpcb_path")
            proj.pcbdoc_path = proj.pcbdoc_path or metadata.get("pcbdoc_path")
        self._store_viewer_settings(proj)
        stackup_entries = self._project_stackup_overrides_for_save()
        if stackup_entries is not None:
            proj.stackup_overrides = stackup_entries

        caches = self._project_pickle_paths()
        saved_whatifs: list[dict] = []

        def _work(status):
            if solution_target is not None:
                from fypa.cli import save_solution_file
                try:
                    save_solution_file(solution_target, solution, metadata,
                                       status=status)
                except Exception as e:
                    raise _SaveStageError(
                        "Couldn't save solution", solution_target, e) from e
                proj.solve_pickle = str(solution_target)
            # Copy the solve + design-info cache pickles into the project
            # folder so the .fypa references its own sidecars (relative
            # paths) and the folder can be shared as a unit - see
            # _bundle_caches_beside_project.
            self._bundle_caches_beside_project(
                proj, path, status=status, caches=caches,
                solution=solution, metadata=metadata)
            # Scenarios: copy each result beside the .fypa, then record them.
            status.begin("Saving scenarios…")
            saved_whatifs[:] = self._whatifs_for_save(path)
            proj.what_ifs = list(saved_whatifs)
            status.begin(f"Writing project file ({path.name})…")
            try:
                proj.save(path)
            except Exception as e:
                raise _SaveStageError("Couldn't save project", path, e) from e

        from fypa.viewer.save_progress import run_save_with_progress
        self._project_save_running = True
        self.statusBar().showMessage(f"Saving project to {path}…")
        try:
            _, exc = run_save_with_progress(self, "Saving project", _work)
        finally:
            self._project_save_running = False
        if exc is not None:
            self.statusBar().clearMessage()
            if isinstance(exc, _SaveStageError):
                title, target, err = exc.title, exc.target, exc.error
            else:
                title, target, err = "Couldn't save project", path, exc
            logging.getLogger(__name__).error(
                "%s: %s: %s", title, target, err)
            QMessageBox.critical(
                self, title,
                plain(f"Failed to write {target}:\n\n{type(err).__name__}: {err}"),
            )
            return False
        self._project_path = path
        self._project_dirty = False
        self._display_dirty = False
        self._whatif_adopt_saved_paths(saved_whatifs)
        self._whatif_drop_deleted_results(path)
        self.statusBar().showMessage(f"Saved project to {path}", 5000)
        return True

    def _bundle_caches_beside_project(self, proj, path: Path, *,
                                      status=None, caches=None,
                                      solution=None, metadata=None) -> None:
        """Copy the solve + design-info cache pickles into the ``.fypa``'s
        own folder and re-point ``proj`` at those sidecars.

        Without this, a saved project only *references* the per-machine
        solve cache (``_solve_cache_path``), whose directory is keyed to the
        original ``.PrjPcb`` location and does not exist on any other
        machine. Sharing just the ``.fypa`` then fails to open with "doesn't
        point to a readable solution pickle". Copying the pickles beside the
        ``.fypa`` (stored relative on save) makes the whole project folder
        portable.

        Best-effort: a failed copy leaves ``proj`` pointing at the original
        source so saving still succeeds (just non-portable), rather than
        aborting the save.

        May run on the save worker thread: pass ``caches`` (from
        :meth:`_project_pickle_paths`), ``solution`` and ``metadata`` read on
        the GUI thread so nothing here touches viewer state. ``status`` (a
        :class:`~fypa.viewer.save_progress.SaveStatus`) gets per-file progress.
        """
        from fypa.viewer.save_progress import copy_with_progress

        if caches is None:
            caches = self._project_pickle_paths()
            solution = self.solution
            metadata = self.metadata
        di_cache, sv_cache = caches

        from fypa.cli import _CACHE_DIR
        from fypa.safe_paths import is_inside
        own_folders = [path.parent, _CACHE_DIR]
        if getattr(self, "_project_path", None):
            own_folders.append(Path(self._project_path).parent)

        def _adopt(current: str | None, cache: str | None,
                   suffix: str, label: str) -> str | None:
            target = path.with_name(path.stem + suffix)
            src = None
            if label == "design info" and current and not is_inside(
                    current, *own_folders):
                # The project file can name any file on this PC, and unlike
                # the solution this one was not read when the project opened.
                # Only FYPA's own go into a folder that may be shared.
                logging.getLogger(__name__).warning(
                    "Not copying %s (%s): it is outside the project folder "
                    "and FYPA's cache", current, label)
                current = None
            if current and Path(current).exists():
                src = Path(current)
            elif cache and Path(cache).exists():
                src = Path(cache)
            if src is None:
                return current
            try:
                if src.resolve() != target.resolve():
                    copy_with_progress(
                        src, target, status,
                        f"Copying {label} ({target.name})…")
                return str(target)
            except OSError:
                return str(src)

        # A project-only save keeps its linked solve. With no link, save
        # the displayed result: the shared board cache may hold another
        # mesh quality or a different run of the same board.
        proj.solve_pickle = _adopt(
            proj.solve_pickle, sv_cache if solution is None else None,
            "_solve.pkl", "solution")
        if (not proj.solve_pickle
                or not Path(proj.solve_pickle).exists()) \
                and solution is not None:
            solve_target = path.with_name(path.stem + "_solve.pkl")
            try:
                from fypa.cli import save_solution_file
                save_solution_file(solve_target, solution, metadata,
                                   status=status)
                proj.solve_pickle = str(solve_target)
            except Exception as exc:
                raise _SaveStageError(
                    "Couldn't save solution", solve_target, exc) from exc

        proj.design_info_pickle = _adopt(
            proj.design_info_pickle, di_cache, "_design-info.pkl",
            "design info")

    def _save_project_and_solution(self) -> bool:
        """Write the ``.fypa`` plus the current solution. The solution goes
        to a pickle beside the ``.fypa`` (not the shared design cache, whose
        solve.pkl must stay the un-edited on-disk-project solve)."""
        path = self._project_path or self._prompt_project_path()
        if path is None:
            return False
        path = Path(path)
        solve_path = path.with_name(path.stem + "_solve.pkl")
        if not self._save_project(path, solution_target=solve_path):
            return False
        self._solved_since_save = False
        self.statusBar().showMessage(
            f"Saved project + solution to {path}", 5000)
        return True

    def _on_ctrl_s(self) -> None:
        """Ctrl+S → the save popup. ``S`` saves the project only; ``A``
        also writes the latest solver run (when there is an unsaved one)."""
        dlg = _ProjectSaveDialog(self, allow_all=self._solved_since_save)
        if dlg.exec() != QDialog.Accepted or dlg.choice is None:
            return
        if dlg.choice == "all" and self._solved_since_save:
            self._save_project_and_solution()
        else:
            self._save_project()

    def _on_menu_save_project_as(self) -> None:
        """File > Save Project As… → pick a new ``.fypa`` path and save."""
        path = self._prompt_project_path()
        if path is not None:
            self._save_project(path)

    def _on_menu_open_recent(self) -> None:
        """File > Open Recent…  →  pop up the recent list; picking an entry
        closes it and opens that entry in this window."""
        from fypa.viewer.recent_panel import RecentDialog
        RecentDialog(self).exec()

    def _on_menu_open_solution(self) -> None:
        """File > Load Solution…  →  load a pickled LeanSolution + metadata
        in place (no re-solve)."""
        from fypa.viewer.project_open import _open_solution_at
        start_dir = self._project_cache_dir_str() or self._menu_start_dir()
        path_str, _ = QFileDialog.getOpenFileName(
            self, "Open solution pickle",
            start_dir,
            "Solution pickle (*.pkl);;All files (*)",
            options=_file_dialog_options(),
        )
        if not path_str:
            return
        _open_solution_at(self, Path(path_str))

    def _on_menu_close_project(self) -> None:
        """File > Close Project  →  open a fresh launcher window and close
        this viewer. Uses the same quitOnLastWindowClosed dance as the
        launcher's _open_viewer_and_close: there's a one-tick window where
        no window is visible, which would otherwise trip the auto-quit and
        kill the whole process."""
        from fypa.viewer.launcher import LauncherWindow
        app = QApplication.instance()
        launcher = LauncherWindow()
        _register_viewer(launcher)
        prev_quit = app.quitOnLastWindowClosed()
        app.setQuitOnLastWindowClosed(False)
        launcher.show()
        _force_native_window_icon(launcher)
        _set_window_aumid(launcher)
        self.close()
        QTimer.singleShot(
            0, lambda: app.setQuitOnLastWindowClosed(prev_quit)
        )


    def _on_rerun_solver(self) -> None:
        """Re-solve the current project with the values in the Settings
        tab. The actual solve runs on a :class:`_SolveWorker` QThread so
        the UI stays responsive and the progress dialog can spin; the
        heatmap refreshes in place via :meth:`_apply_solve_result` once the
        worker emits its result."""
        # 1. Validate the project path is still in metadata + on disk.
        prjpcb_str = ""
        if self.metadata:
            prjpcb_str = str(self.metadata.get("prjpcb_path") or "")
        prjpcb_path = Path(prjpcb_str) if prjpcb_str else None
        if prjpcb_path is None or not prjpcb_path.exists():
            self._settings_status_label.setText(
                f"<span style='color:{_T()['err']};'>Can't re-solve: this pickle has "
                "no project path, or the .PrjPcb is no longer on disk. Open "
                "the project via <code>FYPA.py gui &lt;.PrjPcb&gt;</code> "
                "to enable Re-run.</span>"
            )
            return

        # Use the same base design and pending setup as Run. Otherwise a
        # mesh-only re-solve can silently lose the project's sources or loads.
        self._whatif_ensure_base()
        setup = self._solve_setup_or_none()
        if setup is None:
            return
        editor_directives, copper_names = setup

        # 2. Read the form fields into a SolveSettings + display values
        # + stackup overrides.
        try:
            (new_settings, warn_a, pct,
             stackup_overrides) = self._gather_settings_from_form()
        except ValueError as e:
            self._settings_status_label.setText(
                f"<span style='color:{_T()['err']};'>Invalid input - {_esc(str(e))}</span>"
            )
            return

        # 3. Apply the new physics constants on the MAIN thread before
        # the worker starts - keeps the monkey-patch ordering unambiguous
        # (any later main-thread code looking at module constants sees
        # the new values immediately).
        new_settings.apply_to_modules()

        # 4. Lock the button so a double-click can't kick off two solves.
        self._settings_rerun_btn.setEnabled(False)
        self._settings_status_label.setText(
            f"<span style='color:{_T()['accent']};'>Re-solving with new parameters…</span>"
        )

        # 5-6. Spawn the progress dialog + worker. Both the Re-run button
        # and the File > Open Project menu share this plumbing.
        # Pin the PcbDoc to whichever one this pickle was solved with so
        # re-runs of a multi-PCB project don't silently switch boards or
        # re-prompt the user.
        pcbdoc_selector = None
        if self.metadata:
            pinned = self.metadata.get("pcbdoc_path")
            if pinned:
                pcbdoc_selector = str(pinned)
        adaptive_gain = (
            getattr(self, "_adaptive_gain_check", None) is not None
            and self._adaptive_gain_check.isEnabled()
            and self._adaptive_gain_check.isChecked()
        )
        self._start_solve_worker(
            prjpcb_path, new_settings, warn_a, pct,
            stackup_overrides=stackup_overrides,
            pcbdoc_selector=pcbdoc_selector,
            editor_directives=editor_directives,
            copper_names=copper_names,
            loaded_project=self._loaded_project,
            is_resolve=True,
            dialog_title="Re-running solver",
            dialog_text=("Re-solving with new parameters…\n"
                         "This can take 10-60 s depending on board size "
                         "and mesh density."),
            adaptive_regulator_gain=adaptive_gain,
        )

    def _reload_would_change_nothing(self, prjpcb_path: Path) -> bool:
        """True when FYPA can tell that a reload would read the design it
        already has: the files match the record the design carries, and no
        Bridges / variant change is waiting for a rebuild. False when
        something changed - and when it can't be told (no record)."""
        md = self.metadata if isinstance(self.metadata, dict) else {}
        record = md.get("design_files")
        if not record:
            return False
        try:
            if self._design_reload_pending():
                return False
            from fypa.viewer.design_watch import changed_design_files
            return not changed_design_files(record, prjpcb_path)
        except Exception:  # noqa: BLE001 - when in doubt, don't ask
            logging.getLogger(__name__).debug(
                "couldn't compare the design files", exc_info=True)
            return False

    # Keyword-only: a button's clicked(bool) must not land on the flag.
    def _on_reload_design_info(self, *, ask_if_unchanged: bool = True) -> None:
        """File > Reload Design, the design-changed chip and the Properties
        tab's Reload Design button: read the Altium / KiCad / Allegro design from disk again
        (ignoring the design-info cache) and solve it with the setup and
        settings this window has now. For a design edited in Altium since
        FYPA read it - a Solve alone keeps working from the design as read.

        The editor setup (sources, sinks, regulators, copper names) is kept
        and applied to the new design; an entry whose part or net is gone is
        left out of the solve with a warning in the Messages tab. A design
        still waiting for its first solve is solved only when "Solve
        automatically on import" is on, as on import.

        When the files are known to be unchanged since they were read, the
        user is asked first (``ask_if_unchanged``): the reload would cost a
        full read and solve for the result already on screen.

        Pinned to the same PcbDoc this result was solved with, so multi-PCB
        projects don't silently switch boards or re-prompt the user."""
        prjpcb_str = ""
        if self.metadata:
            prjpcb_str = str(self.metadata.get("prjpcb_path") or "")
        prjpcb_path = Path(prjpcb_str) if prjpcb_str else None
        from fypa.design_source import is_live_design_path
        if prjpcb_path is None or not is_live_design_path(prjpcb_path):
            self._reload_design_refused(
                "Can't reload: this design didn't come from an Altium, "
                "KiCad or Allegro project, so there is nothing to read again.")
            return
        if not prjpcb_path.exists():
            self._reload_design_refused(
                f"Can't reload: {prjpcb_path} is no longer on disk.")
            return
        if _reject_if_solve_running(self):
            return
        # Nothing to pick up: a reload costs a full read and solve for the
        # result already on screen, so ask first. (A caller that reloads
        # for another reason - a newly chosen pdn.json - passes False.)
        if (ask_if_unchanged
                and self._reload_would_change_nothing(prjpcb_path)
                and not _ask_reload_unchanged(self, prjpcb_path.name)):
            return
        # Before the setup is read: a Scenario view parks the base aside.
        self._whatif_ensure_base()
        setup = self._solve_setup_or_none()
        if setup is None:
            return
        editor_directives, copper_names = setup

        try:
            (new_settings, warn_a, pct,
             stackup_overrides) = self._gather_settings_from_form()
        except ValueError as e:
            self._reload_design_refused(f"Invalid input - {e}")
            return

        new_settings.apply_to_modules()

        self._settings_rerun_btn.setEnabled(False)
        self._settings_reload_design_btn.setEnabled(False)
        self._settings_status_label.setText(
            f"<span style='color:{_T()['accent']};'>Reading the design again and solving…</span>"
        )

        pcbdoc_selector = None
        if self.metadata:
            pinned = self.metadata.get("pcbdoc_path")
            if pinned:
                pcbdoc_selector = str(pinned)
        load_only = (bool(self._awaiting_first_solve)
                     and not load_auto_solve_on_import())
        adaptive_gain = (
            getattr(self, "_adaptive_gain_check", None) is not None
            and self._adaptive_gain_check.isEnabled()
            and self._adaptive_gain_check.isChecked()
        )
        self._start_solve_worker(
            prjpcb_path, new_settings, warn_a, pct,
            stackup_overrides=stackup_overrides,
            pcbdoc_selector=pcbdoc_selector,
            use_design_cache=False,
            refresh_design_cache=True,
            is_resolve=not load_only,
            editor_directives=editor_directives,
            copper_names=copper_names,
            load_only=load_only,
            adaptive_regulator_gain=adaptive_gain and not load_only,
            dialog_title="Reloading design",
            dialog_text=(f"Reading {prjpcb_path.name} again"
                         + ("…" if load_only else " and solving…")
                         + "\nThis can take 10-60 s depending on "
                         "board size and mesh density."),
        )

    def _reload_design_refused(self, message: str) -> None:
        """Say why Reload Design did nothing: on the Properties tab's status
        line and, for whoever asked from the menu or the chip, the status
        bar."""
        label = getattr(self, "_settings_status_label", None)
        if label is not None:
            label.setText(
                f"<span style='color:{_T()['err']};'>{_esc(message)}</span>")
        try:
            self.statusBar().showMessage(message, 10000)
        except RuntimeError:
            pass

    def _start_solve_worker(
        self, prjpcb_path: Path, settings, warn_a: float, pct: float,
        *,
        sink_overrides: dict | None = None,
        stackup_overrides: dict | None = None,
        pcbdoc_selector: str | None = None,
        use_design_cache: bool = True,
        try_solve_cache_first: bool = False,
        editor_directives: list | None = None,
        copper_names: list | None = None,
        loaded_project: object | None = None,
        is_resolve: bool | None = None,
        is_import: bool = False,
        restore_setup: bool = False,
        set_aside_setup: bool = False,
        load_only: bool = False,
        adaptive_regulator_gain: bool = False,
        dialog_title: str = "Running solver",
        dialog_text: str | None = None,
        dialog_width_scale: float = 1.44,
        pending_altium_recent_pcbdoc: Path | None = None,
        pending_altium_from_recent: bool = False,
        on_finished=None,
        on_failed=None,
        on_cancelled=None,
        write_solve_cache: bool = True,
        refresh_design_cache: bool = False,
        dialog_width_text: str | None = None,
        added_vias: list | None = None,
        via_clearance_mm: float | None = None,
    ) -> None:
        """Show an indeterminate progress dialog and run :class:`_SolveWorker`
        off-thread; on success, refresh this viewer in place via
        :meth:`_apply_solve_result`. Called by the Re-run button (with the
        Settings-tab form values) and by File > Open Design (with
        defaults from the current viewer). Set ``use_design_cache=False`` for
        the "Clean" / Reload Design flows that must re-extract.

        ``on_finished(solution, metadata, loaded)`` / ``on_failed(message)``
        / ``on_cancelled()`` replace the default handlers (which swap the
        result into this viewer, or on Cancel return to the launcher). The
        Scenario runner uses them to keep the base result in place.

        With ``dialog_width_text`` the pop-up is sized as if it showed that
        text and then shows ``dialog_text``, so it can match another pop-up's
        width (the Scenario runner matches the Solve pop-up)."""
        if _reject_if_solve_running(self):
            return
        if getattr(self, "_whatif_running_id", None) or getattr(self, "_scenario_after_base", None):
            self._whatif_ensure_base(keep_selection=True)
        else:
            self._whatif_ensure_base()
        if _reject_if_background_load_running(self):
            return
        if dialog_text is None:
            dialog_text = (f"Loading {prjpcb_path.name} and solving…\n"
                           "This can take 10-60 s depending on board size "
                           "and mesh density.")
        # Indeterminate (min == max == 0) - the C++ Triangle mesher doesn't
        # expose a progress hook, so we show a spinning barber-pole.
        dlg = QProgressDialog(plain(dialog_width_text or dialog_text), "Cancel",
                              0, 0, self)
        dlg.setWindowTitle(dialog_title)
        dlg.setWindowModality(Qt.ApplicationModal)
        dlg.setMinimumDuration(0)
        dlg.setAutoClose(False)
        dlg.setAutoReset(False)
        dlg.setWindowFlags(dlg.windowFlags() & ~Qt.WindowContextHelpButtonHint)
        cancel_slot = (self._on_solve_cancelled if on_cancelled is None
                       else on_cancelled)
        dlg.canceled.connect(cancel_slot)
        self._solve_cancel_slot = cancel_slot
        dlg.show()
        QApplication.processEvents()
        # 44% wider than Qt's auto-sized width so the longer per-stage
        # status messages ("Packaging solution: building metadata…",
        # "Opening viewer…", etc.) aren't truncated. Callers can widen
        # further via ``dialog_width_scale``.
        _sz = dlg.size()
        dlg.setFixedSize(int(_sz.width() * dialog_width_scale), _sz.height())
        if dialog_width_text:
            dlg.setLabelText(plain(dialog_text))

        # Stash refs on ``self`` so the QThread + dialog survive past this
        # handler returning - Qt + Python both need them alive until the
        # signals fire.
        worker = _SolveWorker(
            prjpcb_path, settings,
            sink_overrides=sink_overrides,
            stackup_overrides=stackup_overrides,
            pcbdoc_selector=pcbdoc_selector,
            use_design_cache=use_design_cache,
            try_solve_cache_first=try_solve_cache_first,
            editor_directives=editor_directives,
            copper_names=copper_names,
            loaded_project=loaded_project,
            load_only=load_only,
            adaptive_regulator_gain=adaptive_regulator_gain,
            # Bridges-tab opt-outs. Read from the live project rather than
            # passed in: every solve path (Run button, Re-run, import) must
            # honour them, and they live with the editor directives.
            no_auto_bridge={
                d.strip().upper()
                for d in (getattr(getattr(self, "_project", None),
                                  "no_auto_bridge", []) or [])
            },
            pdn_json=_tomachie_pdn_choice(self, prjpcb_path)[0],
            pdn_corner=_tomachie_pdn_choice(self, prjpcb_path)[1],
            auto_series_max_ohm=getattr(
                getattr(self, "_project", None), "auto_series_max_ohm", None),
            write_solve_cache=write_solve_cache,
            refresh_design_cache=refresh_design_cache,
            # Assembly variant (Properties tab); None follows Altium.
            variant=getattr(getattr(self, "_project", None), "variant", None),
            # An Altium import brings back the setup saved beside the design.
            restore_setup=restore_setup,
            set_aside_setup=set_aside_setup,
            # Scenario punched vias (this solve only).
            added_vias=added_vias,
            via_clearance_mm=via_clearance_mm,
            parent=self,
        )
        if is_import:
            pcbdoc = pending_altium_recent_pcbdoc
            if pcbdoc is None and pcbdoc_selector:
                pcbdoc = Path(pcbdoc_selector)
            _stash_pending_altium_recent(
                self, prjpcb_path, pcbdoc, from_recent=pending_altium_from_recent,
            )
        self._solve_worker = worker
        self._solve_progress_dlg = dlg
        # Wires stage_changed / substage_changed to the dialog, with a
        # live elapsed-time counter for the current stage so the user can
        # see the opaque "Meshing + solving" step is still progressing.
        self._solve_progress_updater = _SolveProgressUpdater(dlg, worker, self)

        # A resolve opens the fresh viewer bound to the same project file so
        # the editor state carries over. Default heuristic: editor directives
        # present ⇒ resolve. Callers can pin it explicitly via ``is_resolve``
        # for the Settings-tab-only case (no editor directives but project
        # context still must be preserved).
        if is_resolve is None:
            is_resolve = bool(editor_directives)
        if on_finished is not None:
            worker.finished_ok.connect(on_finished)
        elif is_resolve:
            worker.finished_ok.connect(
                lambda sol, meta, loaded: self._on_resolve_finished(
                    sol, meta, loaded, warn_a, pct, settings,
                )
            )
        else:
            worker.finished_ok.connect(
                lambda sol, meta, loaded: self._on_solve_finished(
                    sol, meta, loaded, warn_a, pct, settings,
                    is_import=is_import,
                )
            )
        worker.failed.connect(
            self._on_solve_failed if on_failed is None else on_failed)
        worker.finished.connect(self._cleanup_solve_worker)
        worker.start()

    def _cleanup_solve_worker(self) -> None:
        """Close the progress dialog and drop worker references.

        Fires from ``QThread.finished``, which is guaranteed regardless of
        success/failure, so this is the safe place to free both."""
        self._scenario_after_base = None
        updater = getattr(self, "_solve_progress_updater", None)
        if updater is not None:
            updater.stop()
            updater.deleteLater()
            self._solve_progress_updater = None
        dlg = getattr(self, "_solve_progress_dlg", None)
        if dlg is not None:
            # QProgressDialog.close() routes through reject() → cancel(),
            # which emits canceled - and our canceled handler spawns a
            # launcher window. Drop the connection first so closing a
            # dialog whose worker finished naturally doesn't pop the
            # launcher on top of the new viewer.
            try:
                dlg.canceled.disconnect(
                    getattr(self, "_solve_cancel_slot", None)
                    or self._on_solve_cancelled)
            except (RuntimeError, TypeError):
                pass
            self._solve_cancel_slot = None
            dlg.close()
            # close() only hides the dialog; it stays alive parented to the
            # window, leaking one QProgressDialog per solve/import. Schedule
            # its destruction.
            dlg.deleteLater()
            self._solve_progress_dlg = None
        worker = getattr(self, "_solve_worker", None)
        if worker is not None:
            # Detach later - deleteLater is safer than direct del while
            # Qt is still emitting the finished() chain.
            worker.deleteLater()
            self._solve_worker = None

    def _on_solve_cancelled(self) -> None:
        """User clicked Cancel on the solve progress dialog. Kill the
        worker, then return to a fresh launcher window (same dance as
        File > Close Project)."""
        from fypa.viewer.launcher import LauncherWindow
        # _abort_solve_worker retires the worker via _retire_thread, which
        # reparents it off ``self`` if it couldn't be reaped (the GIL-holding
        # packaging case). That MUST happen before self.close() below -
        # otherwise destroying the viewer with the QThread still parented and
        # running would qFatal the process.
        _clear_pending_altium_recent(self)
        _abort_solve_worker(self)
        app = QApplication.instance()
        launcher = LauncherWindow()
        _register_viewer(launcher)
        prev_quit = app.quitOnLastWindowClosed()
        app.setQuitOnLastWindowClosed(False)
        launcher.show()
        _force_native_window_icon(launcher)
        _set_window_aumid(launcher)
        self.close()
        QTimer.singleShot(
            0, lambda: app.setQuitOnLastWindowClosed(prev_quit)
        )

    def _on_solve_failed(self, message: str) -> None:
        """Worker emitted ``failed``. Show the error inline in the Settings
        tab + as a modal dialog so the user can't miss it."""
        logging.getLogger(__name__).error("Solve failed: %s", message)
        _drop_pending_altium_recent(self)
        # Compact one-line version for the status label; full traceback
        # in the dialog for copy-pasting.
        first_line = message.splitlines()[0] if message else "Solve failed"
        self._settings_status_label.setText(
            f"<span style='color:{_T()['err']};'>Solve failed: {_esc(first_line)}</span>"
        )
        self._settings_rerun_btn.setEnabled(True)
        reload_btn = getattr(self, "_settings_reload_design_btn", None)
        if reload_btn is not None:
            reload_btn.setEnabled(True)
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Critical)
        box.setWindowTitle("Solve failed")
        lines = message.splitlines()
        if len(lines) > 10 or len(message) > 500:
            box.setText(plain(lines[0] if lines else "Solve failed"))
            box.setDetailedText(message)
        else:
            box.setText(plain(message))
        box.exec()

    def _on_solve_finished(
        self, new_solution, metadata: dict, loaded_project,
        warn_a: float, pct: float, new_settings,
        *, is_import: bool = False,
    ) -> None:
        """Worker emitted ``finished_ok`` - refresh this viewer in place."""
        ok = self._apply_solve_result(
            new_solution, metadata, loaded_project, new_settings,
            warn_a, pct, is_import=is_import,
        )
        if is_import:
            if ok:
                _record_recent_altium_from_metadata(metadata)
            _clear_pending_altium_recent(self)

    def _on_resolve_finished(
        self, new_solution, metadata: dict, loaded_project,
        warn_a: float, pct: float, new_settings,
    ) -> None:
        """Solve worker finished - refresh this viewer in place."""
        sid = getattr(self, "_scenario_after_base", None)
        applied = self._apply_solve_result(
            new_solution, metadata, loaded_project, new_settings,
            warn_a, pct, mark_solved_since_save=True,
        )
        if sid and applied and self._scenario_status(None) == "Solved":
            self._whatif_after_worker(lambda: self._on_whatif_run()
                                      if sid == self._whatif_selected_id else None)
