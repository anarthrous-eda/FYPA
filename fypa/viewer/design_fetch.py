"""Fetch the design behind a solve when the viewer holds none in memory.

A viewer opened through the solve cache (a non-clean import of a project
that was solved before), or from a bare solve pickle, never ran the extract,
so ``_loaded_project`` is ``None``. The window then loads it in the
background as soon as it opens (:meth:`_DesignFetchMixin._start_background_design_load`,
shown on a progress toast), so Sources & Sinks, the Run button's checks and
the open-loop warnings work on the real design without a click. Features
that need it before that load is done - Auto setup, the Capacitors /
Impedance tabs, the report's decoupling section, Run - wait for it, or load
it themselves the same way: the project's design-info cache, else a fresh
extract.
"""
from __future__ import annotations

import logging
import threading
from pathlib import Path

from PySide6.QtCore import QEventLoop, QObject, Qt, QTimer, Signal
from PySide6.QtWidgets import (
    QApplication,
    QFileDialog,
    QMessageBox,
    QProgressDialog,
)

from fypa.design_source import ALTIUM_DESIGN_FILTER
from fypa.viewer.plain_text import plain
from fypa.viewer.theme import _file_dialog_options

log = logging.getLogger(__name__)

#: The progress toast's key (fypa.viewer.toast.ToastBar.progress).
DESIGN_TOAST = "design-load"
#: A design that loads sooner than this shows no toast.
_DESIGN_TOAST_DELAY_MS = 300


class _DesignLoadJob:
    """One load of the design behind a result, on a thread of its own."""

    def __init__(self, metadata, prj: Path, pcb: Path | None,
                 no_bridge, variant) -> None:
        self.metadata = metadata
        self.prj = prj
        self.pcb = pcb
        self.no_bridge = no_bridge
        self.variant = variant
        self.loaded = None
        self.error = ""
        self.thread: threading.Thread | None = None

    def run(self, on_stage=None) -> None:
        try:
            from fypa.cli import load_design_info
            self.loaded = load_design_info(
                self.prj, self.pcb, self.no_bridge, self.variant,
                on_stage=on_stage)
        except Exception as e:  # noqa: BLE001 - reported to the user
            log.exception("Loading %s failed", self.prj)
            self.error = f"{type(e).__name__}: {e}"

    def alive(self) -> bool:
        return self.thread is not None and self.thread.is_alive()


class _DesignLoadSignals(QObject):
    """Hands a background load's progress and end to the GUI thread."""

    #: (job, text, done, total)
    stage = Signal(object, str, int, int)
    #: (job)
    finished = Signal(object)


class _DesignFetchMixin:

    def _design_in_memory(self):
        """The in-memory LoadedProject when it carries an extract, else None."""
        loaded = getattr(self, "_loaded_project", None)
        if loaded is None or getattr(loaded, "extracted", None) is None:
            return None
        return loaded

    def _fetch_design_info(self, title: str, purpose: str):
        """Load the design behind this solve and keep it on the viewer.

        ``title`` heads any dialog shown; ``purpose`` finishes the sentence
        "... reads the design itself - <purpose>." when the project has to be
        located by hand. Returns the LoadedProject, or ``None`` if this is a
        Gerber import, the user cancels, or it can't be read (in which case
        the user has been told why)."""
        md = getattr(self, "metadata", None) or {}
        if md.get("source_kind") == "gerber":
            return None
        prj = Path(md["prjpcb_path"]) if md.get("prjpcb_path") else None
        pcb = Path(md["pcbdoc_path"]) if md.get("pcbdoc_path") else None
        if prj is None or not prj.is_file():
            prj, pcb = self._ask_for_altium_project(prj, pcb, title, purpose)
            if prj is None:
                return None
        loaded, error = self._load_design_busy(prj, pcb, title)
        if loaded is None:
            QMessageBox.warning(
                self, title,
                plain(f"Could not load the Altium project\n{prj}\n\n{error}"))
            return None
        # Keep it: the next Solve reuses it instead of reloading (it still
        # checks the bridge / auto-SERIES settings and reloads on a change).
        self._loaded_project = loaded
        # The Run button's checks can now see the design.
        refresh = getattr(self, "_refresh_solve_stale_overlay", None)
        if refresh is not None:
            refresh()
        return loaded

    def _ask_for_altium_project(self, prj: Path | None, pcb: Path | None,
                                title: str, purpose: str):
        """Ask for the .PrjPcb (or, for a KiCad design, the .kicad_pro /
        .kicad_pcb, for an Allegro one the .brd) when the solve's own path is missing or gone. Returns
        ``(prjpcb, pcbdoc)``; ``(None, None)`` if cancelled."""
        from fypa.design_source import tool_name
        tool = tool_name(getattr(self, "metadata", None))
        file_word = {"KiCad": "board or .kicad_pro",
                     "Allegro": ".brd file"}.get(tool, ".PrjPcb file")
        filters = [ALTIUM_DESIGN_FILTER,
                   "KiCad project or board (*.kicad_pro *.kicad_pcb)",
                   "Allegro board (*.brd)"]
        first = {"KiCad": 1, "Allegro": 2}.get(tool, 0)
        filters.insert(0, filters.pop(first))
        where = (f"The {tool} project this solve was made from isn't at\n{prj}\n"
                 "(moved, renamed, or on another machine)." if prj is not None
                 else f"This solve doesn't record which {tool} project it came from.")
        answer = QMessageBox.question(
            self, f"Locate the {tool} project",
            plain(f"{where}\n\n{title} reads the design itself - {purpose}. "
            f"Locate the project's {file_word}?"),
            QMessageBox.Open | QMessageBox.Cancel, QMessageBox.Open)
        if answer != QMessageBox.Open:
            return None, None
        start = (str(prj.parent) if prj is not None and prj.parent.is_dir()
                 else self._menu_start_dir())
        path_str, _ = QFileDialog.getOpenFileName(
            self, f"Locate the {tool} project", start,
            ";;".join([*filters, "All files (*)"]),
            options=_file_dialog_options())
        if not path_str:
            return None, None
        new_prj = Path(path_str)
        if new_prj.suffix.lower() == ".kicad_pro":
            new_prj = new_prj.with_suffix(".kicad_pcb")
        # Keep the same board in a multi-PCB project when it's beside it
        # (a KiCad or Allegro design has one board, the file just picked).
        new_pcb = None
        from fypa.design_source import is_board_only_path
        if new_prj.suffix.lower() in (".kicad_pcb", ".brd") or is_board_only_path(new_prj):
            new_pcb = new_prj
        elif pcb is not None and (new_prj.parent / pcb.name).is_file():
            new_pcb = new_prj.parent / pcb.name
        return new_prj, new_pcb

    def _load_design_busy(self, prj: Path, pcb: Path | None, title: str):
        """Design-info cache, else a full extract, on a worker thread behind a
        busy dialog. Returns ``(loaded | None, error text)``. A background
        load of the same design already running is waited for, not
        repeated."""
        job = getattr(self, "_design_job", None)
        if not (job is not None and job.alive() and job.prj == prj
                and job.pcb == pcb):
            job = self._new_design_job(prj, pcb)
            job.thread = threading.Thread(target=job.run, name="design-load",
                                          daemon=True)
            job.thread.start()
        dlg = QProgressDialog(plain(f"Reading the design…\n{prj.name}"), None, 0, 0, self)
        dlg.setWindowTitle(title)
        dlg.setWindowModality(Qt.WindowModal)
        dlg.setMinimumDuration(300)
        dlg.setValue(0)
        QApplication.setOverrideCursor(Qt.WaitCursor)
        try:
            while job.thread is not None and job.thread.is_alive():
                QApplication.processEvents(QEventLoop.AllEvents, 50)
                job.thread.join(0.05)
        finally:
            QApplication.restoreOverrideCursor()
            dlg.close()
        return job.loaded, job.error

    # --- the background load ------------------------------------------------

    def _new_design_job(self, prj: Path, pcb: Path | None) -> _DesignLoadJob:
        project = getattr(self, "_project", None)
        no_bridge = set(getattr(project, "no_auto_bridge", None) or ()) or None
        return _DesignLoadJob(getattr(self, "metadata", None), prj, pcb,
                              no_bridge, getattr(project, "variant", None))

    def _design_source_paths(self) -> tuple[Path, Path | None] | None:
        """``(project, board)`` the design behind this result can be loaded
        from without asking, or ``None`` (a Gerber import, no recorded
        project, or one that isn't there any more)."""
        md = getattr(self, "metadata", None) or {}
        if md.get("source_kind") == "gerber" or not md.get("prjpcb_path"):
            return None
        prj = Path(md["prjpcb_path"])
        if not prj.is_file():
            return None
        pcb = Path(md["pcbdoc_path"]) if md.get("pcbdoc_path") else None
        return prj, pcb

    def _design_loading(self) -> bool:
        """True while a background load of the design is running."""
        job = getattr(self, "_design_job", None)
        return job is not None and job.alive()

    def _start_background_design_load(self, *, automatic: bool = True) -> bool:
        """Load the design behind this result on a worker thread, shown on
        a progress toast, and keep it on the window when done. True when a
        load is running (started now or already). *automatic*: started by
        the window itself (on opening a result), which isn't retried for a
        result whose load failed before."""
        if self._design_in_memory() is not None:
            return False
        if self._design_loading():
            return True
        md = getattr(self, "metadata", None)
        if automatic and getattr(self, "_design_load_failed_for", None) is md:
            return False
        paths = self._design_source_paths()
        if paths is None:
            return False
        signals = getattr(self, "_design_load_signals", None)
        if signals is None:
            signals = self._design_load_signals = _DesignLoadSignals(self)
            signals.stage.connect(self._on_design_load_stage)
            signals.finished.connect(self._on_design_load_finished)
        job = self._design_job = self._new_design_job(*paths)

        def report(text: str, done: int, total: int) -> None:
            try:
                signals.stage.emit(job, text, done, total)
            except RuntimeError:
                pass  # The window has closed.

        def work() -> None:
            job.run(report)
            try:
                signals.finished.emit(job)
            except RuntimeError:
                pass

        self._show_design_load_progress("Reading the saved design info", 0, 0)
        job.thread = threading.Thread(target=work, name="design-load",
                                      daemon=True)
        job.thread.start()
        log.info("Loading the design behind this result in the background: "
                 "%s", paths[0])
        return True

    def _show_design_load_progress(self, text: str, done: int,
                                   total: int) -> None:
        self._design_load_stage = (text, done, total)
        head = "Loading the design's parts and pins"
        if getattr(self, "_run_after_design_load", None) is not None:
            head += " - Run starts when it's ready"
        value = (done, total) if total > 0 else (None, None)
        self.statusBar().progress(
            DESIGN_TOAST, f"{head}\n{text}…", *value,
            delay_ms=_DESIGN_TOAST_DELAY_MS)

    def _on_design_load_stage(self, job, text: str, done: int,
                              total: int) -> None:
        if job is getattr(self, "_design_job", None):
            self._show_design_load_progress(text, done, total)

    def _on_design_load_finished(self, job) -> None:
        if job is not getattr(self, "_design_job", None):
            return
        self._design_job = None
        attached = False
        if job.loaded is not None:
            # Still the result it was loaded for, and nothing (a solve, a
            # Load parts and pins) has put a design on the window meanwhile.
            if (job.metadata is getattr(self, "metadata", None)
                    and self._design_in_memory() is None):
                self._loaded_project = job.loaded
                attached = True
            self.statusBar().end_progress(
                DESIGN_TOAST, "Parts and pins loaded.", 4000)
        else:
            self._design_load_failed_for = job.metadata
            self.statusBar().end_progress(
                DESIGN_TOAST,
                f"Couldn't load the design's parts and pins: {job.error}",
                20000, always=True)
            # The board's own artwork load waited for this one.
            scene = getattr(getattr(self, "_canvas", None), "scene", None)
            if scene is not None:
                scene.pending.discard("design")
        if attached:
            self._after_design_attached()
        elif job.loaded is not None and self._design_in_memory() is None:
            # Loaded for a result that has since been replaced: load the
            # one on screen now.
            self._schedule_background_design_load()
        run = getattr(self, "_run_after_design_load", None)
        self._run_after_design_load = None
        if run is not None:
            # Run was pressed while it loaded: carry on with it now. On a
            # failed load the solve reads the design itself, as before.
            self._on_solve_requested(forced=run, design_wait=False)

    def _after_design_attached(self) -> None:
        """Everything that reads the design in memory, now that there is one."""
        refresh = getattr(self, "_refresh_solve_stale_overlay", None)
        if refresh is not None:
            refresh()                      # Run's checks and the SMPS box
        ss = getattr(self, "_sync_sources_sinks", None)
        if ss is not None and getattr(self, "_ss_stack", None) is not None:
            try:
                ss()
            except Exception:  # noqa: BLE001 - the tab shows its placeholder
                log.warning("Sources & Sinks refresh after the design load "
                            "failed", exc_info=True)
        if getattr(self, "_topology_view", None) is not None:
            self._topology_populated = False
            tabs = getattr(self, "tabs", None)
            if (tabs is not None and tabs.currentIndex()
                    == getattr(self, "_topology_tab_index", -1)):
                self._populate_topology()
        render = getattr(self, "_render", None)
        if render is not None:
            render()                       # the board's artwork and bodies

    def _schedule_background_design_load(self) -> None:
        """Start the background load once the window has painted."""
        QTimer.singleShot(0, self._start_background_design_load)

    def _run_waits_for_design(self, forced: bool) -> bool:
        """Run was pressed with no design in memory: load it first (or wait
        for the load already running) and run when it is ready, so the
        checks see the real design. True when Run now waits."""
        if self._design_in_memory() is not None:
            return False
        if not self._start_background_design_load(automatic=False):
            return False
        pending = getattr(self, "_run_after_design_load", None)
        self._run_after_design_load = bool(forced or pending)
        self._show_design_load_progress(*getattr(
            self, "_design_load_stage", ("Reading the design", 0, 0)))
        return True
