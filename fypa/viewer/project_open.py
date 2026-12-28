"""Opening projects, solutions and Altium / KiCad / Allegro imports into a viewer window.

A KiCad design goes through the same import path as an Altium one
(:func:`_open_altium_project_at`): the solve worker, the caches, the setup saved
beside the board and the recent list all key on the design's path, which for
KiCad is its ``.kicad_pcb`` (see :mod:`fypa.kicad`).
"""
from __future__ import annotations

import logging
from pathlib import Path
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication, QMessageBox, QProgressDialog

from fypa import log_buffer
from fypa.viewer.plain_text import plain
from fypa.viewer.prefs import (
    _remove_recent_project_entry,
    load_adaptive_regulator_gain,
    load_auto_solve_on_import,
    record_recent_project,
)
from fypa.viewer.session import (
    _confirm_replace_project,
    _drop_failed_fypa_recent_entry,
    _reject_if_background_load_running,
    _reject_if_solve_running,
    _restore_bundled_design_info,
    _run_background_load,
    _stash_pending_altium_recent,
)
from fypa.viewer.settings_tab import _SettingsTabMixin
from fypa.viewer.solve_worker import _choose_pcbdoc, _SolveProgressUpdater, _SolveWorker


# One Open Design for every design FYPA reads, as in FYTA: the file type
# picks the importer. A .fypa project is offered too, except for a clean open
# (a project file has no caches of its own to ignore).
OPEN_DESIGN_LABEL = "&Open Design…"
OPEN_DESIGN_CLEAN_LABEL = "Open Design (&Clean)…"
OPEN_DESIGN_CLEAN_SHORTCUT = "Ctrl+Shift+L"

_DESIGN_TYPES = ("Altium project or board (*.PrjPcb *.PcbDoc);;"
                 "KiCad project or board (*.kicad_pro *.kicad_pcb);;"
                 "Allegro board (*.brd)")
DESIGN_FILTER = ("Designs (*.PrjPcb *.PcbDoc *.kicad_pro *.kicad_pcb *.brd "
                 "*.fypa);;"
                 f"{_DESIGN_TYPES};;FYPA project (*.fypa);;All files (*)")
CLEAN_DESIGN_FILTER = ("Designs (*.PrjPcb *.PcbDoc *.kicad_pro *.kicad_pcb *.brd);;"
                       f"{_DESIGN_TYPES};;All files (*)")


def pick_design(parent, start_dir: str = "", *,
                clean: bool = False) -> Path | None:
    """File dialog for File > Open Design[ (Clean)] and the launcher cards:
    an Altium ``.PrjPcb`` or ``.PcbDoc``, a KiCad ``.kicad_pro`` or
    ``.kicad_pcb``, an Allegro ``.brd``, or (not clean) a ``.fypa`` project. ``None`` when
    cancelled."""
    from PySide6.QtWidgets import QFileDialog

    from fypa.viewer.theme import _file_dialog_options
    path_str, _ = QFileDialog.getOpenFileName(
        parent,
        "Open design (clean)" if clean else "Open design",
        start_dir,
        CLEAN_DESIGN_FILTER if clean else DESIGN_FILTER,
        options=_file_dialog_options(),
    )
    return Path(path_str) if path_str else None


def open_design_at(window, path: Path, *, clean: bool = False) -> None:
    """Open what :func:`pick_design` returned: a ``.fypa`` as a project
    file, anything else through the Altium / KiCad / Allegro import."""
    if path.suffix.lower() == ".fypa":
        _open_project_file_at(window, path)
    else:
        _open_altium_project_at(window, path, None, clean=clean)


def open_design_status_tip(auto_solve: bool, *, clean: bool = False) -> str:
    """Status tip for File > Open Design[ (Clean)]."""
    if clean:
        pick = ("Pick an Altium .PrjPcb or .PcbDoc, a KiCad .kicad_pro or "
                ".kicad_pcb, or an Allegro .brd")
        then = ("ignore any cached design info or solution and the setup "
                "saved beside the board (kept as a .bak), and read it again "
                "from scratch")
        then += " and solve" if auto_solve else " (press Run when ready)"
    else:
        pick = ("Pick an Altium .PrjPcb or .PcbDoc, a KiCad .kicad_pro or "
                ".kicad_pcb, an Allegro .brd, or a .fypa project")
        then = ("reuse the cached solution if the design is unchanged, "
                "otherwise read and solve" if auto_solve else
                "load the design info, then press Run to run the simulation")
    return f"{pick}; {then}. For KiCad, fill all zones and save first."


def _altium_import_worker_options(
    prjpcb_name: str, *, clean: bool,
    auto_solve: bool | None = None,
) -> dict:
    """Worker flags + progress-dialog copy for File > Open Design."""
    if auto_solve is None:
        auto_solve = load_auto_solve_on_import()
    if clean:
        if auto_solve:
            return {
                "use_design_cache": False,
                "try_solve_cache_first": False,
                "load_only": False,
                "dialog_title": "Loading project (clean)",
                "dialog_text": (
                    f"Loading {prjpcb_name} and solving…\n"
                    "This can take 10-60 s depending on board size and mesh "
                    "density."
                ),
            }
        return {
            "use_design_cache": False,
            "try_solve_cache_first": False,
            "load_only": True,
            "dialog_title": "Loading project (clean)",
            "dialog_text": (
                f"Loading design info for {prjpcb_name} (ignoring cache)…\n"
                "Press Run in the viewer when you're ready to run the "
                "simulation."
            ),
        }
    if auto_solve:
        return {
            "use_design_cache": True,
            "try_solve_cache_first": True,
            "load_only": False,
            "dialog_title": "Loading project",
            "dialog_text": (
                f"Checking solve cache for {prjpcb_name}…\n"
                "On a cache miss this falls through to a full extract + solve "
                "(10-60 s depending on board size)."
            ),
        }
    return {
        "use_design_cache": True,
        "try_solve_cache_first": False,
        "load_only": True,
        "dialog_title": "Loading project",
        "dialog_text": (
            f"Loading design info for {prjpcb_name}…\n"
            "Press Run in the viewer when you're ready to run the "
            "simulation."
        ),
    }




def _canonical_design_path(path: Path) -> Path:
    """A KiCad ``.kicad_pro`` becomes the ``.kicad_pcb`` beside it (FYPA's key
    for a KiCad design); anything else is returned unchanged."""
    if path.suffix.lower() == ".kicad_pro":
        return path.with_suffix(".kicad_pcb")
    return path


def _resolve_project_solution_path(proj) -> str | None:
    """Return a readable solution-pickle path for *proj*, or ``None``."""
    sol_path = proj.solve_pickle
    if not sol_path or not Path(sol_path).exists():
        sol_path = None
        if proj.prjpcb_path:
            try:
                from fypa.cli import _recover_solve_path
                cand = _recover_solve_path(
                    Path(proj.prjpcb_path),
                    Path(proj.pcbdoc_path) if proj.pcbdoc_path else None,
                )
                if cand.exists():
                    sol_path = str(cand)
            except Exception:
                sol_path = None
    return sol_path




def _allow_other_computer(window, path: Path, error) -> bool:
    """Ask before a project's links make Windows sign in to a server."""
    if _headless_platform():
        logging.getLogger(__name__).error("%s", error)
        return False
    return QMessageBox.question(
        window, "Files on another computer",
        plain(f"{path.name} links to files on this server:\n\n"
        f"{error.share}\n\n"
        "Windows signs in to it with your account when the project opens. "
        "Open the project only if you know this server.\n\nOpen it?"),
        QMessageBox.Yes | QMessageBox.No, QMessageBox.No) == QMessageBox.Yes


def _open_project_file_at(window, path: Path, *, from_recent: bool = False) -> None:
    """Open a ``.fypa`` at *path* without a file dialog."""
    from fypa.project_file import ProjectFile
    from fypa.safe_paths import OtherComputerError

    def _drop_failed_fypa_recent() -> None:
        _drop_failed_fypa_recent_entry(path, from_recent=from_recent)

    if _reject_if_solve_running(window, title="Load already running"):
        return
    if _reject_if_background_load_running(window, title="Load already running"):
        return
    if not _confirm_replace_project(window):
        return
    log_buffer.start_design(path)

    if not path.exists():
        QMessageBox.critical(
            window, "Couldn't open project",
            plain(f"Project file not found:\n{path}"),
        )
        _drop_failed_fypa_recent()
        return
    try:
        try:
            proj = ProjectFile.load(path)
        except OtherComputerError as e:
            if not _allow_other_computer(window, path, e):
                return
            proj = ProjectFile.load(path, allow_shares=True)
    except Exception as e:
        QMessageBox.critical(
            window, "Couldn't open project",
            plain(f"Failed to load {path}:\n\n{type(e).__name__}: {e}"),
        )
        _drop_failed_fypa_recent()
        return
    _restore_bundled_design_info(proj)
    sol_path = _resolve_project_solution_path(proj)
    if not sol_path:
        QMessageBox.critical(
            window, "Couldn't open project",
            "The project file doesn't point to a readable solution "
            "pickle, and no cached solve was found.",
        )
        _drop_failed_fypa_recent()
        return

    def _work():
        from fypa.cli import _load_solution_pickle
        return _load_solution_pickle(Path(sol_path))

    def _opened(viewer, metadata):
        record_recent_project({"kind": "fypa", "path": str(path)})
        warning = proj.recovered_solve_warning(sol_path, metadata)
        if warning:
            viewer._set_solve_stale(True)
            logging.getLogger(__name__).warning("%s", warning)
            if not _headless_platform():
                QMessageBox.warning(viewer, "Recovered cached solution", plain(warning))

    def _ok(result):
        solution, metadata = result
        if hasattr(window, "_open_viewer_and_close"):
            new_win = window._open_viewer_and_close(
                solution, metadata, project=proj, project_path=path,
            )
            if new_win is not None:
                _opened(new_win, metadata)
                new_win._refresh_design_issues(announce=True,
                                               new_design=True)
            return
        ok = window._apply_solve_result(
            solution, metadata, None,
            _opened_mesh_settings(window, metadata),
            window._via_current_warn_a, window._display_percentile_high,
            project=proj, project_path=path,
        )
        if ok:
            _opened(window, metadata)

    def _err(exc_type, message):
        QMessageBox.critical(
            window, "Couldn't open project",
            plain(f"Failed to load the linked solution {sol_path}:\n\n"
            f"{exc_type}: {message}"),
        )
        _drop_failed_fypa_recent()

    _run_background_load(
        window, _work, _ok, _err,
        title="Loading", label="Loading solution…",
    )




def _open_solution_at(window, path: Path, *, from_recent: bool = False) -> None:
    """Open a solution ``.pkl`` at *path* without a file dialog.

    A successful load is recorded in the recent list; a failed one opened
    *from* that list drops its entry (same rule as ``.fypa`` files)."""
    recent_entry = {"kind": "solution", "path": str(path)}

    def _drop_failed_recent() -> None:
        if from_recent:
            _remove_recent_project_entry(recent_entry)

    if _reject_if_solve_running(window, title="Load already running"):
        return
    if _reject_if_background_load_running(window, title="Load already running"):
        return
    if not _confirm_replace_project(window):
        return
    log_buffer.start_design(path)

    if not path.exists():
        QMessageBox.critical(
            window, "Couldn't open solution",
            plain(f"Solution file not found:\n{path}"),
        )
        _drop_failed_recent()
        return

    def _work():
        from fypa.cli import _load_solution_pickle
        return _load_solution_pickle(path)

    def _ok(result):
        solution, metadata = result
        if hasattr(window, "_open_viewer_and_close"):
            if window._open_viewer_and_close(solution, metadata) is not None:
                record_recent_project(recent_entry)
            return
        ok = window._apply_solve_result(
            solution, metadata, None,
            _opened_mesh_settings(window, metadata),
            window._via_current_warn_a, window._display_percentile_high,
            is_import=True,
            status_done="Solution loaded.",
        )
        if ok:
            record_recent_project(recent_entry)

    def _err(exc_type, message):
        QMessageBox.critical(
            window, "Couldn't open solution",
            plain(f"Failed to load {path}:\n\n{exc_type}: {message}"),
        )
        _drop_failed_recent()

    _run_background_load(
        window, _work, _ok, _err,
        title="Loading", label="Loading solution…",
    )




def _headless_platform() -> bool:
    """True when Qt has no interactive display (``offscreen`` / ``minimal``).

    A modal dialog on such a platform can never be dismissed, so a CI job
    invoking ``FYPA gui`` would block indefinitely rather than fail.
    """
    app = QApplication.instance()
    name = app.platformName() if app is not None else ""
    return name in ("offscreen", "minimal", "")




def _consume_cli_adaptive_flag(window) -> bool:
    """Resolve the adaptive-gain setting for one import, then clear it.

    A CLI ``--adaptive-regulator-gain`` / ``--no-adaptive-regulator-gain``
    value belongs to the import it was passed with. A failed or cancelled CLI
    import leaves the launcher open, and latching the value there would
    override the user's Settings-tab choice for every later File > Import in
    the session. Unset falls back to the persisted preference.
    """
    adaptive = getattr(window, "_cli_adaptive_regulator_gain", None)
    if adaptive is None:
        return load_adaptive_regulator_gain()
    window._cli_adaptive_regulator_gain = None
    return bool(adaptive)




def _start_launcher_altium_solve(
    window, prjpcb_path: Path, pcbdoc_path: Path | None, *, clean: bool,
    from_recent: bool = False, force_solve: bool = False,
) -> None:
    """Launcher-only: run :class:`_SolveWorker` for an Altium import.

    Uses the launcher's :attr:`_solve_settings` (Settings tab / CLI ``gui``
    overrides) and the persisted adaptive-gain preference - same inputs as
    File > Import from an already-open viewer.
    """
    if _reject_if_solve_running(window):
        return
    if _reject_if_background_load_running(window):
        return
    from fypa.altium.loader import SolveSettings

    settings = getattr(window, "_solve_settings", None)
    if settings is None:
        settings = SolveSettings()
        window._solve_settings = settings
    settings.apply_to_modules()
    imp = _altium_import_worker_options(
        prjpcb_path.name, clean=clean,
        auto_solve=True if force_solve else load_auto_solve_on_import(),
    )
    dlg = QProgressDialog(plain(imp["dialog_text"]), "Cancel", 0, 0, window)
    dlg.setWindowTitle(imp["dialog_title"])
    dlg.setWindowModality(Qt.ApplicationModal)
    dlg.setMinimumDuration(0)
    dlg.setAutoClose(False)
    dlg.setAutoReset(False)
    dlg.setWindowFlags(dlg.windowFlags() & ~Qt.WindowContextHelpButtonHint)
    dlg.canceled.connect(window._on_solve_cancelled)
    dlg.show()
    QApplication.processEvents()
    _sz = dlg.size()
    dlg.setFixedSize(int(_sz.width() * 1.44), _sz.height())

    adaptive = _consume_cli_adaptive_flag(window)

    from fypa.viewer.tomachie_menu import pdn_choice
    pdn_json, pdn_corner = pdn_choice(window, prjpcb_path)
    worker = _SolveWorker(
        prjpcb_path, settings,
        pcbdoc_selector=str(pcbdoc_path) if pcbdoc_path else None,
        use_design_cache=imp["use_design_cache"],
        try_solve_cache_first=imp["try_solve_cache_first"],
        load_only=imp["load_only"],
        adaptive_regulator_gain=bool(adaptive),
        pdn_json=pdn_json,
        pdn_corner=pdn_corner,
        # A fresh import follows Altium's current variant unless the command
        # line picked one; never the previous project's choice.
        variant=window.__dict__.pop("_cli_variant", None),
        # Bring back the setup saved beside this design (setup_sidecar);
        # a clean import sets it aside as .bak instead.
        restore_setup=not clean,
        set_aside_setup=clean,
        parent=window,
    )
    _stash_pending_altium_recent(
        window, prjpcb_path, pcbdoc_path, from_recent=from_recent,
    )
    window._solve_worker = worker
    window._solve_progress_dlg = dlg
    window._solve_progress_updater = _SolveProgressUpdater(dlg, worker, window)
    worker.finished_ok.connect(
        lambda sol, meta, loaded: window._on_solve_finished(
            sol, meta, loaded, settings,
        )
    )
    worker.failed.connect(window._on_solve_failed)
    worker.finished.connect(window._cleanup_solve_worker)
    worker.start()




def _opened_mesh_settings(window, metadata):
    """Restore the recorded mesh when reusing a window for a saved solve."""
    from dataclasses import replace
    from fypa.altium.loader import SolveSettings

    saved = SolveSettings.from_metadata(metadata)
    return replace(window._solve_settings, quality=saved.quality,
                   mesh_min_angle_deg=saved.mesh_min_angle_deg,
                   mesh_max_size_mm=saved.mesh_max_size_mm,
                   adaptive_mesh=saved.adaptive_mesh,
                   micro_scale=saved.micro_scale,
                   electrothermal=saved.electrothermal,
                   thermal_spreading=saved.thermal_spreading,
                   heat_transfer_w_per_m2k=saved.heat_transfer_w_per_m2k,
                   electrothermal_max_iterations=saved.electrothermal_max_iterations,
                   electrothermal_tolerance_c=saved.electrothermal_tolerance_c)


def _resync_settings_fields(window, values: dict) -> None:
    """Push ``{settings_attr: value}`` into the matching Settings-tab edits."""
    for key, value in values.items():
        edit = getattr(window, f"settings_edit_{key}", None)
        if edit is None:
            continue
        edit.setText(_SettingsTabMixin._fmt_settings_value(value))
    refresh = getattr(window, "_update_settings_field_styles", None)
    if callable(refresh):
        refresh()




def _schedule_cli_altium_import(window, target: dict) -> None:
    """Apply CLI ``gui`` overrides, then import like File > Open Design."""
    settings = getattr(window, "_solve_settings", None)
    overrides = {
        key: target[key]
        for key in ("mesh_min_angle_deg", "mesh_max_size_mm")
        if target.get(key) is not None
    }
    # Only the two manual mesh fields select Standard. Geometry precision
    # and thermal options are independent of the chosen mesh preset.
    quality = target.get("quality") or ("standard" if overrides else None)
    if target.get("heat_transfer_w_per_m2k") is not None:
        overrides["heat_transfer_w_per_m2k"] = target["heat_transfer_w_per_m2k"]
    if settings is not None:
        for key in ("micro_scale", "electrothermal", "thermal_spreading"):
            if target.get(key) is None:
                continue
            value = bool(target[key])
            setattr(settings, key, value)
            box = getattr(window, f"_settings_{key}_check", None)
            if box is not None:
                box.setChecked(value)
    if quality and settings is not None:
        settings.quality = quality
        combo = getattr(window, "_solve_quality_combo", None)
        if combo is not None:
            combo.setCurrentIndex(combo.findData(quality))
    if overrides and settings is None:
        logging.getLogger(__name__).warning(
            "Ignoring CLI mesh override(s) %s: this window has no solve "
            "settings to apply them to.", ", ".join(sorted(overrides)),
        )
    elif overrides:
        for key, value in overrides.items():
            setattr(settings, key, float(value))
        # The Settings tab was populated from ``settings`` during __init__, so
        # its line edits still show the pre-override values - they would read
        # as user edits (dirty red outline) and would overwrite the CLI values
        # if the user pressed Apply. Push the new values into the widgets.
        _resync_settings_fields(window, overrides)
    adaptive = target.get("adaptive_regulator_gain")
    if adaptive is not None:
        window._cli_adaptive_regulator_gain = bool(adaptive)
    if target.get("variant") is not None:
        # --variant / --no-variant: the build the import loads. The solve
        # metadata records it, and the project is seeded from that.
        window._cli_variant = target["variant"]
    if target.get("pdn_json"):
        # The power tree the import loads (what Tomachie > Use pdn.json would set).
        window._tomachie_pdn = (Path(target["pdn_json"]).resolve(),
                                target.get("pdn_corner") or "typ",
                                Path(target["prjpcb_path"]))
    pcbdoc = target.get("pcbdoc_path")
    window._cli_import_pending = True
    _open_altium_project_at(
        window,
        Path(target["prjpcb_path"]),
        Path(pcbdoc) if pcbdoc else None,
        clean=bool(target.get("clean", False)),
        force_solve=bool(target.get("force_solve", False)),
        # The command line logged what a board-only import leaves out.
        ask_board_only=False,
    )




def _open_altium_project_at(
    window,
    prjpcb_path: Path,
    pcbdoc_path: Path | None = None,
    *,
    clean: bool = False,
    from_recent: bool = False,
    force_solve: bool = False,
    ask_board_only: bool = True,
) -> None:
    """Import an Altium ``.PrjPcb`` or ``.PcbDoc``, a KiCad board or an Allegro
    ``.brd``, without a file dialog when possible.

    ``force_solve`` overrides the persisted "Solve automatically on Altium
    import" preference. The CLI sets it when the user passed a mesh or
    adaptive-gain flag: those mean nothing without a solve, so deferring to a
    GUI checkbox there parses the flags and silently discards them.

    A ``.PcbDoc`` on its own is a board-only import
    (:mod:`fypa.viewer.board_only_prompt`): the user is offered the board's
    project first. A KiCad board with no ``.kicad_sch`` beside it gets the
    no-schematic warning. ``ask_board_only=False`` skips both - the command
    line, which logs the same warnings and must never block on a prompt.
    """
    if _reject_if_solve_running(window):
        return
    if _reject_if_background_load_running(window):
        return
    prjpcb_path = _canonical_design_path(prjpcb_path)
    if not prjpcb_path.exists():
        QMessageBox.critical(
            window, "Couldn't open project",
            plain(f"Project file not found:\n{prjpcb_path}"),
        )
        entry: dict[str, str] = {
            "kind": "altium", "prjpcb_path": str(prjpcb_path),
        }
        if pcbdoc_path is not None:
            entry["pcbdoc_path"] = str(pcbdoc_path)
        _remove_recent_project_entry(entry)
        return

    from fypa.design_source import is_board_only_path
    if is_board_only_path(prjpcb_path):
        if ask_board_only:
            from fypa.viewer.board_only_prompt import resolve_board_only_import
            picked = resolve_board_only_import(window, prjpcb_path)
            if picked is None:
                return
            prjpcb_path, pcbdoc_path = picked
        else:
            pcbdoc_path = prjpcb_path
    elif ask_board_only:
        # A KiCad board with no .kicad_sch beside it (no-op otherwise).
        from fypa.viewer.board_only_prompt import confirm_kicad_without_schematic
        if not confirm_kicad_without_schematic(window, prjpcb_path):
            return

    selected_pcbdoc = pcbdoc_path
    if selected_pcbdoc is not None and not selected_pcbdoc.exists():
        selected_pcbdoc = None
    if selected_pcbdoc is None:
        proceed, selected_pcbdoc = _choose_pcbdoc(
            window, prjpcb_path, default=pcbdoc_path,
        )
        if not proceed:
            return

    if hasattr(window, "_open_viewer_and_close"):
        _start_launcher_altium_solve(
            window, prjpcb_path, selected_pcbdoc, clean=clean,
            from_recent=from_recent, force_solve=force_solve,
        )
        return

    if not _confirm_replace_project(window):
        return

    from dataclasses import replace
    from fypa.viewer.prefs import new_design_solve_defaults
    try:
        # A design opened here is new to this window: it starts from the
        # Settings > Solver defaults, not the previous design's choices.
        settings = replace(window._solve_settings,
                           **{**window._mesh_form_values(),
                              **new_design_solve_defaults()})
    except ValueError as exc:
        QMessageBox.warning(window, "Check mesh settings", plain(str(exc)))
        return
    settings.apply_to_modules()
    imp = _altium_import_worker_options(
        prjpcb_path.name, clean=clean,
        auto_solve=True if force_solve else load_auto_solve_on_import(),
    )
    if clean:
        # A setup edit still waiting to be saved lands in the file now, so
        # it is in the backup - not written back after the clean import.
        from fypa.viewer.setup_restore import flush_setup_save
        flush_setup_save(window)
    window._start_solve_worker(
        prjpcb_path, settings,
        window._via_current_warn_a, window._display_percentile_high,
        pcbdoc_selector=str(selected_pcbdoc) if selected_pcbdoc else None,
        use_design_cache=imp["use_design_cache"],
        try_solve_cache_first=imp["try_solve_cache_first"],
        load_only=imp["load_only"],
        adaptive_regulator_gain=load_adaptive_regulator_gain(),
        is_import=True,
        restore_setup=not clean,
        set_aside_setup=clean,
        dialog_title=imp["dialog_title"],
        dialog_text=imp["dialog_text"],
        pending_altium_recent_pcbdoc=selected_pcbdoc,
        pending_altium_from_recent=from_recent,
    )




def _gerber_import_inputs_from_recent(entry: dict):
    """Rebuild ``(GerberImportResult, pseudo_prjpcb)`` from a ``gerber``
    recent entry - the same inputs the import dialogs produced last time,
    so the re-import skips the picker / mapping / stackup dialogs."""
    from fypa.gerber.extract import GerberStackupLayer
    from fypa.gerber.import_ui import GerberImportResult

    def _opt(key: str) -> Path | None:
        val = entry.get(key)
        return Path(val) if val else None

    result = GerberImportResult(
        copper_files={int(lid): Path(p) for lid, p in entry["copper"]},
        drill_files=[Path(p) for p in entry.get("drill", [])],
        outline_file=_opt("outline"),
        silk_top_file=_opt("silk_top"),
        silk_bot_file=_opt("silk_bot"),
        mask_top_file=_opt("mask_top"),
        mask_bot_file=_opt("mask_bot"),
        ignored_files=[],
        stackup=[
            GerberStackupLayer(
                layer_id=int(s["layer_id"]),
                name=s["name"],
                copper_thickness_mm=float(s["copper_thickness_mm"]),
                dielectric_thickness_mm=float(s["dielectric_thickness_mm"]),
            )
            for s in entry["stackup"]
        ],
    )
    folder = Path(entry["folder"])
    return result, folder / f"{folder.name}.fypa-gerber"




def _open_recent_gerber(window, entry: dict) -> None:
    """Re-run a recorded Gerber import with its stored layer mapping and
    stackup. Missing files drop the entry (like a missing ``.PrjPcb``)."""
    from fypa.viewer.prefs import recent_gerber_missing_files
    missing = recent_gerber_missing_files(entry)
    if missing:
        shown = "\n".join(missing[:8])
        more = f"\n…and {len(missing) - 8} more" if len(missing) > 8 else ""
        QMessageBox.critical(
            window, "Couldn't re-import Gerber files",
            plain(f"These files are no longer there:\n{shown}{more}\n\n"
            "Use File > Import Gerber Files… to pick the set again."),
        )
        _remove_recent_project_entry(entry)
        return
    starter = getattr(window, "_start_gerber_import", None)
    if starter is None:
        return
    result, pseudo = _gerber_import_inputs_from_recent(entry)
    starter(result, pseudo)




def _open_recent_project(window, entry: dict, *, clean: bool = False) -> None:
    """Re-open a persisted recent-project entry.

    *clean* only affects Altium entries; the launcher's Recent panel passes
    it from whichever of its two icons (Load / Clean) was clicked.
    """
    kind = entry.get("kind")
    if kind == "fypa":
        _open_project_file_at(window, Path(entry["path"]), from_recent=True)
    elif kind == "solution":
        _open_solution_at(window, Path(entry["path"]), from_recent=True)
    elif kind == "gerber":
        _open_recent_gerber(window, entry)
    elif kind == "altium":
        pcbdoc = entry.get("pcbdoc_path")
        _open_altium_project_at(
            window,
            Path(entry["prjpcb_path"]),
            Path(pcbdoc) if pcbdoc else None,
            clean=bool(clean),
            from_recent=True,
        )
