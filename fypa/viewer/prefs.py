"""Persisted user preferences (QSettings) and the recent-projects list."""
from __future__ import annotations

import logging
import math
import os
from pathlib import Path


# QSettings keys. The org/app pair is also used by anything else in the
# project that wants a persistent preference.
_THEME_QS_ORG = "CopperTree"


_THEME_QS_APP = "FYPA"


_THEME_QS_KEY = "ui/theme"


# High-quality-zoom (supersampling / SSAA) preference for the heatmap
# canvas. Persisted so the choice survives a relaunch; defaults to on.
_SSAA_QS_KEY = "ui/supersampling"


# When enabled, File > Open Design (non-clean) runs extract + FEM
# solve (with solve-cache fast path). When disabled, only design info loads
# and the user presses Solve in the viewer.
_AUTO_SOLVE_IMPORT_QS_KEY = "import/auto_solve_on_altium"


# Opacity (0..1) of via-barrel sections that carry no rail current - the 3D
# cylinder fade. Persisted so the choice survives a relaunch; defaults to 0.4.
_VIA_NO_CURRENT_OPACITY_QS_KEY = "ui/via_no_current_opacity"


_VIA_NO_CURRENT_OPACITY_DEFAULT = 0.4


# Defaults for new designs (Settings > Solver). A design opened after this
# starts from them; from then on it keeps its own values in Properties >
# Analysis, and its result records what it was solved with. The adaptive
# SMPS key predates the others and keeps its name so old settings files
# and stores still read.
_ADAPTIVE_REGULATOR_GAIN_QS_KEY = "solve/adaptive_regulator_gain"
_DEFAULT_SOLVE_QUALITY_QS_KEY = "solve/default_quality"
_DEFAULT_ELECTROTHERMAL_QS_KEY = "solve/default_electrothermal"


# When enabled, the heavy mesh+solve+package runs in a child process so a cancel
# just kills the child (no QThread.terminate() that could orphan solver locks).
# Off by default; the env var FYPA_SOLVE_SUBPROCESS also forces it on.
_SOLVE_SUBPROCESS_QS_KEY = "solve/use_subprocess"


# Performance tunables that were previously env-var-only (see
# _apply_performance_prefs). fuse backend: "clipper" (default) / "shapely" /
# "verify". mesh workers: worker-process cap for meshing. minres budget:
# iterative-fallback wall-clock timeout (s).
_FUSE_BACKEND_QS_KEY = "perf/fuse_backend"


_MESH_WORKERS_QS_KEY = "perf/mesh_max_workers"


_MINRES_BUDGET_QS_KEY = "perf/minres_budget_s"


# Recent-projects list shown in the launcher's Recent panel.
# Entry kinds: ``altium`` (.PrjPcb import), ``gerber`` (Gerber file set + the
# layer mapping / stackup confirmed in the import dialogs, so it can be
# re-imported without them), ``fypa`` (project file) and ``solution``
# (a manually loaded solution ``.pkl``). Older builds skip kinds they don't
# know, so adding one is backward compatible.
_RECENT_PROJECTS_QS_KEY = "projects/recent"


_MAX_RECENT_PROJECTS = 10


# Whether the launcher's Recent side panel was left expanded. Collapsed until
# the user first opens it; remembered across launches after that.
_RECENT_PANEL_EXPANDED_QS_KEY = "ui/launcher_recent_panel_expanded"


# Whether the "Unannotated net bridges" notice pops up after a solve. On by
# default; the Bridges tab and the Messages tab list the parts either way.
_BRIDGE_NOTICE_QS_KEY = "ui/show_bridge_notice"


# Whether a design's errors and warnings are announced in a pop-up that has
# to be dismissed (on, the default) or in a toast. The Design issues panel
# lists them either way.
_ISSUES_POPUP_QS_KEY = "ui/show_design_issues_popup"


# Whether the "Set up sources and sinks" chooser opens by itself when a
# design loads with no PDN setup. On by default; Design > Set up sources and
# sinks… opens it either way.
_SETUP_CHOOSER_QS_KEY = "ui/show_setup_chooser"


# Whether importing a board without its schematic warns about what that
# leaves out: an Altium .PcbDoc with no .PrjPcb found for it, or a KiCad board
# with no .kicad_sch beside it. On by default. The prompt offering the
# Altium project FYPA found beside a board is always shown.
_BOARD_ONLY_WARNING_QS_KEY = "ui/show_board_only_warning"

# Updates of an installed Windows copy (fypa.updates): the channel, whether to
# look by itself, when it last did, and the version the user chose to skip.
# They belong to this computer's copy, so Export Settings leaves them out.
_UPDATE_CHANNEL_QS_KEY = "updates/channel"
_UPDATE_AUTO_CHECK_QS_KEY = "updates/check_automatically"
_UPDATE_OFFERED_QS_KEY = "updates/offered_version"
_UPDATE_OFFERED_AT_QS_KEY = "updates/offered_at"
_UPDATE_SKIPPED_QS_KEY = "updates/skipped_version"

# Parameter names a capacitor's manufacturer part number is read from, in
# priority order, stored as a JSON list. Unset = the built-in default
# (fypa.caploop.identify.DEFAULT_PART_NUMBER_KEYS).
_PART_NUMBER_KEYS_QS_KEY = "caps/part_number_keys"




def _recent_settings():
    from PySide6.QtCore import QSettings
    return QSettings(_THEME_QS_ORG, _THEME_QS_APP)




def _normalize_recent_path(path: str | None) -> str | None:
    if not path or not isinstance(path, str):
        return None
    path = path.strip()
    if not path:
        return None
    try:
        return str(Path(path).resolve())
    except (OSError, ValueError):
        # ValueError: malformed path from corrupt settings (e.g. embedded
        # NUL) - keep the raw string rather than crash menu population.
        return path




def _normalize_recent_gerber_entry(entry: dict) -> dict | None:
    """Validate a ``gerber`` recent entry. Any malformed field rejects the
    whole entry - a half-valid file set can't be re-imported anyway."""
    folder = _normalize_recent_path(entry.get("folder"))
    copper_raw = entry.get("copper")
    if not folder or not isinstance(copper_raw, list) or not copper_raw:
        return None
    copper: list[list] = []
    for item in copper_raw:
        if not isinstance(item, (list, tuple)) or len(item) != 2:
            return None
        try:
            lid = int(item[0])
        except (TypeError, ValueError):
            return None
        p = _normalize_recent_path(item[1])
        if not p:
            return None
        copper.append([lid, p])
    drill_raw = entry.get("drill") or []
    if not isinstance(drill_raw, list):
        return None
    drill: list[str] = []
    for d in drill_raw:
        p = _normalize_recent_path(d)
        if not p:
            return None
        drill.append(p)
    stackup_raw = entry.get("stackup")
    if not isinstance(stackup_raw, list) or not stackup_raw:
        return None
    stackup: list[dict] = []
    for row in stackup_raw:
        if not isinstance(row, dict):
            return None
        try:
            lid = int(row["layer_id"])
            cu = float(row["copper_thickness_mm"])
            diel = float(row["dielectric_thickness_mm"])
        except (KeyError, TypeError, ValueError):
            return None
        if not (math.isfinite(cu) and math.isfinite(diel)):
            return None
        stackup.append({
            "layer_id": lid,
            "name": str(row.get("name") or f"Layer {lid}"),
            "copper_thickness_mm": cu,
            "dielectric_thickness_mm": diel,
        })
    out: dict = {
        "kind": "gerber", "folder": folder,
        "copper": copper, "drill": drill, "stackup": stackup,
    }
    for key in ("outline", "silk_top", "silk_bot", "mask_top", "mask_bot"):
        p = _normalize_recent_path(entry.get(key))
        if p:
            out[key] = p
    return out




def _normalize_recent_entry(entry: dict) -> dict | None:
    kind = entry.get("kind")
    if kind in ("fypa", "solution"):
        path = _normalize_recent_path(entry.get("path"))
        if not path:
            return None
        return {"kind": kind, "path": path}
    if kind == "gerber":
        return _normalize_recent_gerber_entry(entry)
    if kind == "altium":
        prjpcb = _normalize_recent_path(entry.get("prjpcb_path"))
        if not prjpcb:
            return None
        out: dict[str, str] = {"kind": "altium", "prjpcb_path": prjpcb}
        pcbdoc = _normalize_recent_path(entry.get("pcbdoc_path"))
        if pcbdoc:
            out["pcbdoc_path"] = pcbdoc
        return out
    return None




def _recent_entry_key(entry: dict) -> tuple:
    kind = entry.get("kind")
    if kind in ("fypa", "solution"):
        return (kind, entry.get("path"))
    if kind == "altium":
        return ("altium", entry.get("prjpcb_path"))
    if kind == "gerber":
        # One entry per folder: the import's pseudo-PrjPcb (and so its cache
        # key) is derived from the folder, so a re-pick there replaces it.
        return ("gerber", entry.get("folder"))
    return (kind,)




# Callbacks run after every write to the recent list, so live views (the
# launcher's Recent panel) follow records, removals and Clear from any path.
_RECENT_LISTENERS: list = []




def add_recent_projects_listener(callback) -> None:
    if callback not in _RECENT_LISTENERS:
        _RECENT_LISTENERS.append(callback)




def remove_recent_projects_listener(callback) -> None:
    try:
        _RECENT_LISTENERS.remove(callback)
    except ValueError:
        pass




def _notify_recent_listeners() -> None:
    for cb in list(_RECENT_LISTENERS):
        try:
            cb()
        except RuntimeError:
            # The listening widget's C++ side is gone - forget it.
            remove_recent_projects_listener(cb)
        except Exception as e:
            logging.getLogger(__name__).debug(
                "Recent-projects listener failed (%s); ignoring.", e,
            )




def _save_recent_projects(entries: list[dict]) -> None:
    import json
    try:
        qs = _recent_settings()
        qs.setValue(_RECENT_PROJECTS_QS_KEY, json.dumps(entries))
    except Exception as e:
        logging.getLogger(__name__).debug(
            "Could not persist recent projects (%s); ignoring.", e,
        )
    _notify_recent_listeners()




def load_recent_projects() -> list[dict]:
    """Return the persisted recent-project list (newest first)."""
    import json
    try:
        qs = _recent_settings()
        raw = qs.value(_RECENT_PROJECTS_QS_KEY, "[]")
        if not isinstance(raw, str):
            return []
        data = json.loads(raw)
        if not isinstance(data, list):
            return []
        out: list[dict] = []
        for item in data:
            if not isinstance(item, dict):
                continue
            norm = _normalize_recent_entry(item)
            if norm is not None:
                out.append(norm)
        return out[:_MAX_RECENT_PROJECTS]
    except Exception as e:
        logging.getLogger(__name__).debug(
            "Could not read recent projects (%s); using empty list.", e,
        )
    return []




def record_recent_project(entry: dict) -> None:
    """Push *entry* to the front of the recent list, deduplicating by path."""
    norm = _normalize_recent_entry(entry)
    if norm is None:
        return
    entries = load_recent_projects()
    key = _recent_entry_key(norm)
    entries = [e for e in entries if _recent_entry_key(e) != key]
    entries.insert(0, norm)
    _save_recent_projects(entries[:_MAX_RECENT_PROJECTS])




def clear_recent_projects() -> None:
    _save_recent_projects([])




def _recent_entry_exists(entry: dict) -> bool:
    kind = entry.get("kind")
    if kind in ("fypa", "solution"):
        return Path(entry["path"]).exists()
    if kind == "altium":
        return Path(entry["prjpcb_path"]).exists()
    if kind == "gerber":
        return not recent_gerber_missing_files(entry)
    return False




def recent_gerber_missing_files(entry: dict) -> list[str]:
    """Files a ``gerber`` entry needs for a re-import that no longer exist.
    Silk layers are optional to the import, so they don't count."""
    needed = [p for _lid, p in entry.get("copper", [])]
    needed += list(entry.get("drill", []))
    if entry.get("outline"):
        needed.append(entry["outline"])
    return [p for p in needed if not Path(p).exists()]




def prune_missing_recent_projects() -> list[dict]:
    """Drop entries whose files no longer exist; persist the trimmed list."""
    entries = load_recent_projects()
    kept = [e for e in entries if _recent_entry_exists(e)]
    if len(kept) != len(entries):
        _save_recent_projects(kept)
    return kept




def _remove_recent_project_entry(entry: dict) -> None:
    _remove_recent_project_entries([entry])


def _remove_recent_project_entries(entries) -> None:
    """Drop several entries in one write (one listener refresh)."""
    keys = set()
    for entry in entries:
        norm = _normalize_recent_entry(entry)
        if norm is not None:
            keys.add(_recent_entry_key(norm))
    if not keys:
        return
    kept = [e for e in load_recent_projects() if _recent_entry_key(e) not in keys]
    _save_recent_projects(kept)




def recent_project_label(entry: dict) -> str:
    kind = entry.get("kind")
    if kind in ("fypa", "solution"):
        p = Path(entry["path"])
        parent = p.parent.name
        return f"{p.name} - {parent}" if parent else p.name
    if kind == "gerber":
        folder = Path(entry["folder"])
        parent = folder.parent.name
        label = f"{folder.name} - {parent}" if parent else folder.name
        n = len(entry.get("copper", []))
        return f"{label} [Gerber, {n} layer{'s' if n != 1 else ''}]"
    if kind == "altium":
        p = Path(entry["prjpcb_path"])
        parent = p.parent.name
        label = f"{p.name} - {parent}" if parent else p.name
        pcbdoc = entry.get("pcbdoc_path")
        from fypa.design_source import is_board_only_path
        from fypa.kicad import is_kicad_path
        if is_kicad_path(p):
            # One board per KiCad project, and it is the path itself.
            from fypa.design_source import is_kicad_without_schematic
            if is_kicad_without_schematic(p) and p.exists():
                return f"{label} [KiCad, no schematic]"
            return f"{label} [KiCad]"
        if p.suffix.lower() == ".brd":
            return f"{label} [Allegro]"
        if is_board_only_path(p):
            # A PcbDoc imported without its .PrjPcb: the path is the board.
            return f"{label} [board only]"
        if pcbdoc:
            label += f" [{Path(pcbdoc).name}]"
        return label
    return "?"




def recent_project_tooltip(entry: dict) -> str:
    kind = entry.get("kind")
    if kind in ("fypa", "solution"):
        return entry["path"]
    if kind == "altium":
        parts = [entry["prjpcb_path"]]
        from fypa.design_source import is_board_only_path
        if is_board_only_path(entry["prjpcb_path"]):
            parts.append("Board only - imported without its .PrjPcb, so no "
                         "schematic PDN parameters or variants.")
            return "\n".join(parts)
        pcbdoc = entry.get("pcbdoc_path")
        if pcbdoc:
            parts.append(pcbdoc)
        return "\n".join(parts)
    if kind == "gerber":
        parts = [entry["folder"]]
        parts += [Path(p).name for _lid, p in entry.get("copper", [])]
        parts += [Path(p).name for p in entry.get("drill", [])]
        if entry.get("outline"):
            parts.append(Path(entry["outline"]).name)
        return "\n".join(parts)
    return ""




def _record_recent_altium_from_metadata(metadata: dict | None) -> None:
    if not metadata:
        return
    prjpcb = metadata.get("prjpcb_path")
    if not prjpcb:
        return
    entry: dict[str, str] = {"kind": "altium", "prjpcb_path": str(prjpcb)}
    pcbdoc = metadata.get("pcbdoc_path")
    if pcbdoc:
        entry["pcbdoc_path"] = str(pcbdoc)
    record_recent_project(entry)




def recent_gerber_entry_from_result(result, pseudo_prjpcb: Path) -> dict:
    """Build a ``gerber`` recent entry from a ``GerberImportResult`` (duck-
    typed so this module stays free of the Gerber/Qt-dialog imports)."""
    def _opt(p) -> str | None:
        return str(p) if p else None
    entry: dict = {
        "kind": "gerber",
        "folder": str(Path(pseudo_prjpcb).parent),
        "copper": [[int(lid), str(p)] for lid, p in result.copper_files.items()],
        "drill": [str(p) for p in result.drill_files],
        "stackup": [
            {
                "layer_id": int(s.layer_id),
                "name": s.name,
                "copper_thickness_mm": float(s.copper_thickness_mm),
                "dielectric_thickness_mm": float(s.dielectric_thickness_mm),
            }
            for s in result.stackup
        ],
    }
    for key, val in (("outline", result.outline_file),
                     ("silk_top", result.silk_top_file),
                     ("silk_bot", result.silk_bot_file),
                     ("mask_top", getattr(result,"mask_top_file",None)),
                     ("mask_bot", getattr(result,"mask_bot_file",None))):
        if _opt(val):
            entry[key] = _opt(val)
    return entry




def record_recent_gerber(result, pseudo_prjpcb: Path) -> None:
    """Record a finished Gerber import so it can be re-run from Recent."""
    try:
        record_recent_project(recent_gerber_entry_from_result(result, pseudo_prjpcb))
    except Exception as e:
        # Never let bookkeeping break a successful import.
        logging.getLogger(__name__).debug(
            "Could not record recent Gerber import (%s); ignoring.", e,
        )




def load_recent_panel_expanded() -> bool:
    """Whether the launcher's Recent side panel was left expanded."""
    try:
        val = _recent_settings().value(_RECENT_PANEL_EXPANDED_QS_KEY, False)
        if isinstance(val, str):
            return val.strip().lower() in ("1", "true", "yes", "on")
        return bool(val)
    except Exception:
        return False




def save_recent_panel_expanded(expanded: bool) -> None:
    try:
        _recent_settings().setValue(_RECENT_PANEL_EXPANDED_QS_KEY, bool(expanded))
    except Exception as e:
        logging.getLogger(__name__).debug(
            "Could not persist recent-panel state (%s); ignoring.", e,
        )




def load_supersampling_enabled() -> bool:
    """Read the persisted high-quality-zoom (SSAA) preference.

    Defaults to ``True`` - the supersampled canvas is the better
    experience and its cost is only paid while a viewer window is open.
    QSettings round-trips a bool as a native string on some backends, so
    accept ``"true"`` / ``1`` etc. as well as a real bool."""
    try:
        from PySide6.QtCore import QSettings
        qs = QSettings(_THEME_QS_ORG, _THEME_QS_APP)
        val = qs.value(_SSAA_QS_KEY, True)
        if isinstance(val, bool):
            return val
        if isinstance(val, str):
            return val.strip().lower() in ("1", "true", "yes", "on")
        return bool(int(val))
    except Exception as e:
        logging.getLogger(__name__).debug(
            "Could not read saved supersampling preference (%s); using "
            "default.", e,
        )
    return True




def save_supersampling_enabled(enabled: bool) -> None:
    """Persist the high-quality-zoom (SSAA) preference for next launch."""
    try:
        from PySide6.QtCore import QSettings
        qs = QSettings(_THEME_QS_ORG, _THEME_QS_APP)
        qs.setValue(_SSAA_QS_KEY, bool(enabled))
    except Exception as e:
        logging.getLogger(__name__).debug(
            "Could not persist supersampling preference (%s); ignoring.", e,
        )




def load_auto_solve_on_import() -> bool:
    """Read whether Open Design should run the solver automatically.

    Defaults to ``False`` - import loads the design info only and the user
    presses Run. Only a value the user saved (Settings tab tick, or a settings
    file they import) turns it on.
    """
    try:
        from PySide6.QtCore import QSettings
        qs = QSettings(_THEME_QS_ORG, _THEME_QS_APP)
        val = qs.value(_AUTO_SOLVE_IMPORT_QS_KEY, False)
        if isinstance(val, bool):
            return val
        if isinstance(val, str):
            return val.strip().lower() in ("1", "true", "yes", "on")
        return bool(int(val))
    except Exception as e:
        logging.getLogger(__name__).debug(
            "Could not read auto-solve-on-import preference (%s); using "
            "default.", e,
        )
    return False




def save_auto_solve_on_import(enabled: bool) -> None:
    """Persist the auto-solve-on-import preference for next launch."""
    try:
        from PySide6.QtCore import QSettings
        qs = QSettings(_THEME_QS_ORG, _THEME_QS_APP)
        qs.setValue(_AUTO_SOLVE_IMPORT_QS_KEY, bool(enabled))
    except Exception as e:
        logging.getLogger(__name__).debug(
            "Could not persist auto-solve-on-import preference (%s); ignoring.",
            e,
        )




def load_show_bridge_notice() -> bool:
    """Read whether the unannotated-bridges notice pops up. Defaults to
    ``True``."""
    try:
        from PySide6.QtCore import QSettings
        qs = QSettings(_THEME_QS_ORG, _THEME_QS_APP)
        val = qs.value(_BRIDGE_NOTICE_QS_KEY, True)
        if isinstance(val, bool):
            return val
        if isinstance(val, str):
            return val.strip().lower() in ("1", "true", "yes", "on")
        return bool(int(val))
    except Exception as e:
        logging.getLogger(__name__).debug(
            "Could not read bridge-notice preference (%s); using default.", e,
        )
    return True




def save_show_bridge_notice(enabled: bool) -> None:
    """Persist whether the unannotated-bridges notice pops up."""
    try:
        from PySide6.QtCore import QSettings
        qs = QSettings(_THEME_QS_ORG, _THEME_QS_APP)
        qs.setValue(_BRIDGE_NOTICE_QS_KEY, bool(enabled))
    except Exception as e:
        logging.getLogger(__name__).debug(
            "Could not persist bridge-notice preference (%s); ignoring.", e,
        )


def load_show_issues_popup() -> bool:
    """Read whether a design's errors and warnings are announced in a pop-up
    (``True``, the default) or in a toast that needs no click."""
    try:
        from PySide6.QtCore import QSettings
        qs = QSettings(_THEME_QS_ORG, _THEME_QS_APP)
        val = qs.value(_ISSUES_POPUP_QS_KEY, True)
        if isinstance(val, bool):
            return val
        if isinstance(val, str):
            return val.strip().lower() in ("1", "true", "yes", "on")
        return bool(int(val))
    except Exception as e:
        logging.getLogger(__name__).debug(
            "Could not read design-issues-popup preference (%s); using "
            "default.", e,
        )
    return True


def save_show_issues_popup(enabled: bool) -> None:
    """Persist whether design issues are announced in a pop-up."""
    try:
        from PySide6.QtCore import QSettings
        qs = QSettings(_THEME_QS_ORG, _THEME_QS_APP)
        qs.setValue(_ISSUES_POPUP_QS_KEY, bool(enabled))
    except Exception as e:
        logging.getLogger(__name__).debug(
            "Could not persist design-issues-popup preference (%s); "
            "ignoring.", e,
        )


def load_show_board_only_warning() -> bool:
    """Read whether a board-only Altium import (a .PcbDoc with no .PrjPcb
    found for it) shows its warning first. Defaults to ``True``."""
    try:
        from PySide6.QtCore import QSettings
        qs = QSettings(_THEME_QS_ORG, _THEME_QS_APP)
        val = qs.value(_BOARD_ONLY_WARNING_QS_KEY, True)
        if isinstance(val, bool):
            return val
        if isinstance(val, str):
            return val.strip().lower() in ("1", "true", "yes", "on")
        return bool(int(val))
    except Exception as e:
        logging.getLogger(__name__).debug(
            "Could not read board-only-warning preference (%s); using "
            "default.", e,
        )
    return True


def save_show_board_only_warning(enabled: bool) -> None:
    """Persist whether a board-only Altium import shows its warning."""
    try:
        from PySide6.QtCore import QSettings
        qs = QSettings(_THEME_QS_ORG, _THEME_QS_APP)
        qs.setValue(_BOARD_ONLY_WARNING_QS_KEY, bool(enabled))
    except Exception as e:
        logging.getLogger(__name__).debug(
            "Could not persist board-only-warning preference (%s); ignoring.",
            e,
        )


def _clean_part_number_keys(keys) -> list[str]:
    """Trimmed, non-empty names with case-insensitive duplicates dropped
    (the first spelling wins), order kept."""
    out: list[str] = []
    seen: set[str] = set()
    for k in keys or ():
        text = str(k).strip()
        if text and text.lower() not in seen:
            seen.add(text.lower())
            out.append(text)
    return out


def load_part_number_keys() -> list[str]:
    """Read the parameter names a capacitor part number is taken from, in
    priority order. Defaults to the built-in list. An empty saved list is
    honoured (the user removed every name: no part numbers are read)."""
    from fypa.caploop.identify import DEFAULT_PART_NUMBER_KEYS
    try:
        import json

        from PySide6.QtCore import QSettings
        qs = QSettings(_THEME_QS_ORG, _THEME_QS_APP)
        raw = qs.value(_PART_NUMBER_KEYS_QS_KEY, None)
        if raw is not None:
            val = json.loads(str(raw))
            if isinstance(val, list):
                return _clean_part_number_keys(val)
    except Exception as e:
        logging.getLogger(__name__).debug(
            "Could not read part-number-keys preference (%s); using "
            "default.", e)
    return list(DEFAULT_PART_NUMBER_KEYS)


def save_part_number_keys(keys) -> None:
    """Persist the part-number parameter names (``None`` = forget the saved
    list, so the built-in default applies again)."""
    try:
        import json

        from PySide6.QtCore import QSettings
        qs = QSettings(_THEME_QS_ORG, _THEME_QS_APP)
        if keys is None:
            qs.remove(_PART_NUMBER_KEYS_QS_KEY)
        else:
            qs.setValue(_PART_NUMBER_KEYS_QS_KEY,
                        json.dumps(_clean_part_number_keys(keys)))
    except Exception as e:
        logging.getLogger(__name__).debug(
            "Could not persist part-number-keys preference (%s); ignoring.",
            e)


# Whether a table's "Export table" menu writes numbers as plain values (the
# value behind the cell, unrounded, no ~ / ≥ / ✎ marks) rather than as shown.
_TABLE_EXPORT_PLAIN_QS_KEY = "ui/table_export_plain_numbers"


def load_table_export_plain_numbers() -> bool:
    """Read whether table exports write plain numbers. Defaults to
    ``False`` (numbers as shown)."""
    try:
        from PySide6.QtCore import QSettings
        qs = QSettings(_THEME_QS_ORG, _THEME_QS_APP)
        val = qs.value(_TABLE_EXPORT_PLAIN_QS_KEY, False)
        if isinstance(val, bool):
            return val
        if isinstance(val, str):
            return val.strip().lower() in ("1", "true", "yes", "on")
        return bool(int(val))
    except Exception as e:
        logging.getLogger(__name__).debug(
            "Could not read table-export preference (%s); using default.", e)
    return False


def save_table_export_plain_numbers(enabled: bool) -> None:
    """Persist whether table exports write plain numbers."""
    try:
        from PySide6.QtCore import QSettings
        qs = QSettings(_THEME_QS_ORG, _THEME_QS_APP)
        qs.setValue(_TABLE_EXPORT_PLAIN_QS_KEY, bool(enabled))
    except Exception as e:
        logging.getLogger(__name__).debug(
            "Could not persist table-export preference (%s); ignoring.", e)


# Whether a table export writes a cell Excel would mangle (+3V3 read as a
# formula, 0603 as 603, 1-4 as a date) as ="+3V3" so Excel keeps the text.
_TABLE_EXPORT_EXCEL_QS_KEY = "ui/table_export_excel_text"


def load_table_export_excel_text() -> bool:
    """Read whether table exports protect text from Excel. Defaults to
    ``True``."""
    try:
        from PySide6.QtCore import QSettings
        qs = QSettings(_THEME_QS_ORG, _THEME_QS_APP)
        val = qs.value(_TABLE_EXPORT_EXCEL_QS_KEY, True)
        if isinstance(val, bool):
            return val
        if isinstance(val, str):
            return val.strip().lower() in ("1", "true", "yes", "on")
        return bool(int(val))
    except Exception as e:
        logging.getLogger(__name__).debug(
            "Could not read table-export Excel preference (%s); using "
            "default.", e)
    return True


def save_table_export_excel_text(enabled: bool) -> None:
    """Persist whether table exports protect text from Excel."""
    try:
        from PySide6.QtCore import QSettings
        qs = QSettings(_THEME_QS_ORG, _THEME_QS_APP)
        qs.setValue(_TABLE_EXPORT_EXCEL_QS_KEY, bool(enabled))
    except Exception as e:
        logging.getLogger(__name__).debug(
            "Could not persist table-export Excel preference (%s); "
            "ignoring.", e)


def load_show_setup_chooser() -> bool:
    """Read whether the setup chooser opens when a design loads with no PDN
    setup. Defaults to ``True``."""
    try:
        from PySide6.QtCore import QSettings
        qs = QSettings(_THEME_QS_ORG, _THEME_QS_APP)
        val = qs.value(_SETUP_CHOOSER_QS_KEY, True)
        if isinstance(val, bool):
            return val
        if isinstance(val, str):
            return val.strip().lower() in ("1", "true", "yes", "on")
        return bool(int(val))
    except Exception as e:
        logging.getLogger(__name__).debug(
            "Could not read setup-chooser preference (%s); using default.", e,
        )
    return True


def save_show_setup_chooser(enabled: bool) -> None:
    """Persist whether the setup chooser opens on an unconfigured load."""
    try:
        from PySide6.QtCore import QSettings
        qs = QSettings(_THEME_QS_ORG, _THEME_QS_APP)
        qs.setValue(_SETUP_CHOOSER_QS_KEY, bool(enabled))
    except Exception as e:
        logging.getLogger(__name__).debug(
            "Could not persist setup-chooser preference (%s); ignoring.", e,
        )


# Topology tab: whether the rows layout lists auto-bridges that sit off the
# power tree.
_TOPOLOGY_BRIDGES_QS_KEY = "ui/topology_show_bridges"


def load_topology_show_bridges() -> bool:
    """Read whether the rows layout lists off-tree auto-bridges. Defaults to ``False``."""
    try:
        from PySide6.QtCore import QSettings
        qs = QSettings(_THEME_QS_ORG, _THEME_QS_APP)
        val = qs.value(_TOPOLOGY_BRIDGES_QS_KEY, False)
        if isinstance(val, bool):
            return val
        if isinstance(val, str):
            return val.strip().lower() in ("1", "true", "yes", "on")
        return bool(int(val))
    except Exception as e:
        logging.getLogger(__name__).debug(
            "Could not read topology bridges preference (%s); using default.", e,
        )
    return False


def save_topology_show_bridges(enabled: bool) -> None:
    """Persist whether the rows layout lists off-tree auto-bridges."""
    try:
        from PySide6.QtCore import QSettings
        qs = QSettings(_THEME_QS_ORG, _THEME_QS_APP)
        qs.setValue(_TOPOLOGY_BRIDGES_QS_KEY, bool(enabled))
    except Exception as e:
        logging.getLogger(__name__).debug(
            "Could not persist topology bridges preference (%s); ignoring.", e,
        )


_TOPOLOGY_ADD_HANDLES_QS_KEY = "ui/topology_show_add_handles"


def load_topology_show_add_handles() -> bool:
    """Read whether the rows layout draws "+ SINK" handles. Defaults to ``True``."""
    try:
        from PySide6.QtCore import QSettings
        qs = QSettings(_THEME_QS_ORG, _THEME_QS_APP)
        val = qs.value(_TOPOLOGY_ADD_HANDLES_QS_KEY, True)
        if isinstance(val, bool):
            return val
        if isinstance(val, str):
            return val.strip().lower() in ("1", "true", "yes", "on")
        return bool(int(val))
    except Exception as e:
        logging.getLogger(__name__).debug(
            "Could not read topology add-handles preference (%s); using default.", e,
        )
    return True


def save_topology_show_add_handles(enabled: bool) -> None:
    """Persist whether the rows layout draws "+ SINK" handles."""
    try:
        from PySide6.QtCore import QSettings
        qs = QSettings(_THEME_QS_ORG, _THEME_QS_APP)
        qs.setValue(_TOPOLOGY_ADD_HANDLES_QS_KEY, bool(enabled))
    except Exception as e:
        logging.getLogger(__name__).debug(
            "Could not persist topology add-handles preference (%s); ignoring.", e,
        )


_TOPOLOGY_GAUGES_QS_KEY = "ui/topology_show_gauges"


def load_topology_show_gauges() -> bool:
    """Read whether load blocks show voltage gauges. Defaults to ``True``."""
    try:
        from PySide6.QtCore import QSettings
        qs = QSettings(_THEME_QS_ORG, _THEME_QS_APP)
        val = qs.value(_TOPOLOGY_GAUGES_QS_KEY, True)
        if isinstance(val, bool):
            return val
        if isinstance(val, str):
            return val.strip().lower() in ("1", "true", "yes", "on")
        return bool(int(val))
    except Exception as e:
        logging.getLogger(__name__).debug(
            "Could not read topology gauges preference (%s); using default.", e,
        )
    return True


def save_topology_show_gauges(enabled: bool) -> None:
    """Persist whether load blocks show voltage gauges."""
    try:
        from PySide6.QtCore import QSettings
        qs = QSettings(_THEME_QS_ORG, _THEME_QS_APP)
        qs.setValue(_TOPOLOGY_GAUGES_QS_KEY, bool(enabled))
    except Exception as e:
        logging.getLogger(__name__).debug(
            "Could not persist topology gauges preference (%s); ignoring.", e,
        )


_TOPOLOGY_PORT_V_QS_KEY = "ui/topology_port_voltages"


def load_topology_port_voltages() -> bool:
    """Read whether ports show their solved voltage. Defaults to ``True``."""
    try:
        from PySide6.QtCore import QSettings
        qs = QSettings(_THEME_QS_ORG, _THEME_QS_APP)
        val = qs.value(_TOPOLOGY_PORT_V_QS_KEY, True)
        if isinstance(val, bool):
            return val
        if isinstance(val, str):
            return val.strip().lower() in ("1", "true", "yes", "on")
        return bool(int(val))
    except Exception as e:
        logging.getLogger(__name__).debug(
            "Could not read topology port-voltage preference (%s); using "
            "default.", e,
        )
    return True


def save_topology_port_voltages(enabled: bool) -> None:
    """Persist whether ports show their solved voltage."""
    try:
        from PySide6.QtCore import QSettings
        qs = QSettings(_THEME_QS_ORG, _THEME_QS_APP)
        qs.setValue(_TOPOLOGY_PORT_V_QS_KEY, bool(enabled))
    except Exception as e:
        logging.getLogger(__name__).debug(
            "Could not persist topology port-voltage preference (%s); "
            "ignoring.", e,
        )


_TOPOLOGY_GAUGE_STYLE_QS_KEY = "ui/topology_gauge_style"


def load_topology_gauge_style() -> str:
    """Read how load blocks show their voltage: ``"bar"`` (default) or
    ``"text"``."""
    try:
        from PySide6.QtCore import QSettings
        qs = QSettings(_THEME_QS_ORG, _THEME_QS_APP)
        val = str(qs.value(_TOPOLOGY_GAUGE_STYLE_QS_KEY, "bar")).strip().lower()
        if val in ("bar", "text"):
            return val
    except Exception as e:
        logging.getLogger(__name__).debug(
            "Could not read topology gauge style (%s); using default.", e,
        )
    return "bar"


def save_topology_gauge_style(style: str) -> None:
    """Persist how load blocks show their voltage (``"bar"`` / ``"text"``)."""
    try:
        from PySide6.QtCore import QSettings
        qs = QSettings(_THEME_QS_ORG, _THEME_QS_APP)
        qs.setValue(_TOPOLOGY_GAUGE_STYLE_QS_KEY,
                    "text" if style == "text" else "bar")
    except Exception as e:
        logging.getLogger(__name__).debug(
            "Could not persist topology gauge style (%s); ignoring.", e,
        )


_TOPOLOGY_CASCADE_QS_KEY = "ui/topology_cascade"


def load_topology_cascade() -> bool:
    """Read whether the rows layout draws regulators inline. Defaults to ``False``."""
    try:
        from PySide6.QtCore import QSettings
        qs = QSettings(_THEME_QS_ORG, _THEME_QS_APP)
        val = qs.value(_TOPOLOGY_CASCADE_QS_KEY, False)
        if isinstance(val, bool):
            return val
        if isinstance(val, str):
            return val.strip().lower() in ("1", "true", "yes", "on")
        return bool(int(val))
    except Exception as e:
        logging.getLogger(__name__).debug(
            "Could not read topology cascade preference (%s); using default.", e,
        )
    return False


def save_topology_cascade(enabled: bool) -> None:
    """Persist whether the rows layout draws regulators inline."""
    try:
        from PySide6.QtCore import QSettings
        qs = QSettings(_THEME_QS_ORG, _THEME_QS_APP)
        qs.setValue(_TOPOLOGY_CASCADE_QS_KEY, bool(enabled))
    except Exception as e:
        logging.getLogger(__name__).debug(
            "Could not persist topology cascade preference (%s); ignoring.", e,
        )


_AUTOSETUP_DIR_QS_KEY = "autosetup/datasheet_dir"


def load_autosetup_datasheet_dir() -> str:
    """Last datasheet folder used by the Topology tab's Auto setup ("" if none)."""
    try:
        from PySide6.QtCore import QSettings
        qs = QSettings(_THEME_QS_ORG, _THEME_QS_APP)
        return str(qs.value(_AUTOSETUP_DIR_QS_KEY, "") or "")
    except Exception as e:
        logging.getLogger(__name__).debug(
            "Could not read auto-setup datasheet folder (%s); using none.", e)
    return ""


def save_autosetup_datasheet_dir(path: str) -> None:
    try:
        from PySide6.QtCore import QSettings
        qs = QSettings(_THEME_QS_ORG, _THEME_QS_APP)
        qs.setValue(_AUTOSETUP_DIR_QS_KEY, path or "")
    except Exception as e:
        logging.getLogger(__name__).debug(
            "Could not persist auto-setup datasheet folder (%s); ignoring.", e)



def load_via_no_current_opacity() -> float:
    """Read the persisted opacity (0..1) for no-current via-barrel sections.

    Defaults to :data:`_VIA_NO_CURRENT_OPACITY_DEFAULT`. Clamped to [0, 1] so
    a corrupt / out-of-range stored value can't produce an invalid alpha."""
    try:
        from PySide6.QtCore import QSettings
        qs = QSettings(_THEME_QS_ORG, _THEME_QS_APP)
        val = qs.value(_VIA_NO_CURRENT_OPACITY_QS_KEY,
                       _VIA_NO_CURRENT_OPACITY_DEFAULT)
        f = float(val)
        if not math.isfinite(f):
            return _VIA_NO_CURRENT_OPACITY_DEFAULT
        return min(1.0, max(0.0, f))
    except Exception as e:
        logging.getLogger(__name__).debug(
            "Could not read via no-current opacity preference (%s); using "
            "default.", e,
        )
    return _VIA_NO_CURRENT_OPACITY_DEFAULT




def save_via_no_current_opacity(opacity: float) -> None:
    """Persist the no-current via-barrel opacity for next launch."""
    try:
        from PySide6.QtCore import QSettings
        qs = QSettings(_THEME_QS_ORG, _THEME_QS_APP)
        qs.setValue(_VIA_NO_CURRENT_OPACITY_QS_KEY,
                    min(1.0, max(0.0, float(opacity))))
    except Exception as e:
        logging.getLogger(__name__).debug(
            "Could not persist via no-current opacity preference (%s); "
            "ignoring.", e,
        )




_MARKERS_ALWAYS_ON_TOP_QS_KEY = "ui/markers_always_on_top"


def load_markers_always_on_top() -> bool:
    """Read whether viewport markers (sources, sinks, series parts, vias…)
    paint over every layer. ``True`` (the default); ``False`` hides a
    marker where copper drawn above its layer covers it, in 2D and 3D."""
    try:
        from PySide6.QtCore import QSettings
        qs = QSettings(_THEME_QS_ORG, _THEME_QS_APP)
        val = qs.value(_MARKERS_ALWAYS_ON_TOP_QS_KEY, True)
        if isinstance(val, bool):
            return val
        if isinstance(val, str):
            return val.strip().lower() in ("1", "true", "yes", "on")
        return bool(int(val))
    except Exception as e:
        logging.getLogger(__name__).debug(
            "Could not read markers-always-on-top preference (%s); using "
            "default.", e,
        )
    return True


def save_markers_always_on_top(enabled: bool) -> None:
    """Persist the markers-always-on-top preference for next launch."""
    try:
        from PySide6.QtCore import QSettings
        qs = QSettings(_THEME_QS_ORG, _THEME_QS_APP)
        qs.setValue(_MARKERS_ALWAYS_ON_TOP_QS_KEY, bool(enabled))
    except Exception as e:
        logging.getLogger(__name__).debug(
            "Could not persist markers-always-on-top preference (%s); "
            "ignoring.", e,
        )


_SHOW_BOARD_ORIGIN_QS_KEY = "ui/show_board_origin"


def load_show_board_origin() -> bool:
    """Read whether the board view shows the origin glyph at
    (0 mm, 0 mm). ``False`` (the default)."""
    try:
        from PySide6.QtCore import QSettings
        qs = QSettings(_THEME_QS_ORG, _THEME_QS_APP)
        val = qs.value(_SHOW_BOARD_ORIGIN_QS_KEY, False)
        if isinstance(val, bool):
            return val
        if isinstance(val, str):
            return val.strip().lower() in ("1", "true", "yes", "on")
        return bool(int(val))
    except Exception as e:
        logging.getLogger(__name__).debug(
            "Could not read show-board-origin preference (%s); using "
            "default.", e,
        )
    return False


def save_show_board_origin(enabled: bool) -> None:
    """Persist the show-board-origin preference for next launch."""
    try:
        from PySide6.QtCore import QSettings
        qs = QSettings(_THEME_QS_ORG, _THEME_QS_APP)
        qs.setValue(_SHOW_BOARD_ORIGIN_QS_KEY, bool(enabled))
    except Exception as e:
        logging.getLogger(__name__).debug(
            "Could not persist show-board-origin preference (%s); "
            "ignoring.", e,
        )


_FIND_ZOOM_QS_KEY = "ui/find_zoom_to"


def load_find_zoom() -> bool:
    """Read whether Find (:mod:`fypa.viewer.find_bar`) zooms to the part
    it finds. ``True`` (the default)."""
    try:
        from PySide6.QtCore import QSettings
        qs = QSettings(_THEME_QS_ORG, _THEME_QS_APP)
        val = qs.value(_FIND_ZOOM_QS_KEY, True)
        if isinstance(val, bool):
            return val
        if isinstance(val, str):
            return val.strip().lower() in ("1", "true", "yes", "on")
        return bool(int(val))
    except Exception as e:
        logging.getLogger(__name__).debug(
            "Could not read find-zoom preference (%s); using default.", e,
        )
    return True


def save_find_zoom(enabled: bool) -> None:
    """Persist the find-zoom preference for next launch."""
    try:
        from PySide6.QtCore import QSettings
        qs = QSettings(_THEME_QS_ORG, _THEME_QS_APP)
        qs.setValue(_FIND_ZOOM_QS_KEY, bool(enabled))
    except Exception as e:
        logging.getLogger(__name__).debug(
            "Could not persist find-zoom preference (%s); ignoring.", e,
        )


_SHOW_RELIEF_AXIS_QS_KEY = "ui/show_relief_axis"


def load_show_relief_axis() -> bool:
    """Read whether the ignoring-layers relief view shows its axis (the
    vertical ruler beside the copper). ``False`` (the default)."""
    try:
        from PySide6.QtCore import QSettings
        qs = QSettings(_THEME_QS_ORG, _THEME_QS_APP)
        val = qs.value(_SHOW_RELIEF_AXIS_QS_KEY, False)
        if isinstance(val, bool):
            return val
        if isinstance(val, str):
            return val.strip().lower() in ("1", "true", "yes", "on")
        return bool(int(val))
    except Exception as e:
        logging.getLogger(__name__).debug(
            "Could not read show-relief-axis preference (%s); using "
            "default.", e,
        )
    return False


def save_show_relief_axis(enabled: bool) -> None:
    """Persist the show-relief-axis preference for next launch."""
    try:
        from PySide6.QtCore import QSettings
        qs = QSettings(_THEME_QS_ORG, _THEME_QS_APP)
        qs.setValue(_SHOW_RELIEF_AXIS_QS_KEY, bool(enabled))
    except Exception as e:
        logging.getLogger(__name__).debug(
            "Could not persist show-relief-axis preference (%s); "
            "ignoring.", e,
        )


def load_adaptive_regulator_gain() -> bool:
    """Read whether a new design starts with adaptive SMPS gain on."""
    try:
        from PySide6.QtCore import QSettings
        qs = QSettings(_THEME_QS_ORG, _THEME_QS_APP)
        val = qs.value(_ADAPTIVE_REGULATOR_GAIN_QS_KEY, False)
        if isinstance(val, bool):
            return val
        if isinstance(val, str):
            return val.strip().lower() in ("1", "true", "yes", "on")
        return bool(int(val))
    except Exception as e:
        logging.getLogger(__name__).debug(
            "Could not read adaptive-regulator-gain preference (%s); "
            "using default (off).", e,
        )
    return False




def save_adaptive_regulator_gain(enabled: bool) -> None:
    """Persist the new-design default for adaptive SMPS gain."""
    try:
        from PySide6.QtCore import QSettings
        qs = QSettings(_THEME_QS_ORG, _THEME_QS_APP)
        qs.setValue(_ADAPTIVE_REGULATOR_GAIN_QS_KEY, bool(enabled))
    except Exception as e:
        logging.getLogger(__name__).debug(
            "Could not persist adaptive-regulator-gain preference (%s); "
            "ignoring.", e,
        )


def load_default_solve_quality() -> str:
    """Read the solve quality a new design starts with (``standard`` when
    unset or not a known quality)."""
    from fypa.solve_quality import QUALITY_NOTES
    try:
        from PySide6.QtCore import QSettings
        qs = QSettings(_THEME_QS_ORG, _THEME_QS_APP)
        val = qs.value(_DEFAULT_SOLVE_QUALITY_QS_KEY, "standard")
        if isinstance(val, str) and val in QUALITY_NOTES:
            return val
    except Exception as e:
        logging.getLogger(__name__).debug(
            "Could not read default solve quality (%s); using standard.", e)
    return "standard"


def save_default_solve_quality(quality: str) -> None:
    """Persist the solve quality a new design starts with."""
    from fypa.solve_quality import QUALITY_NOTES
    if quality not in QUALITY_NOTES:
        raise ValueError(f"unknown solve quality {quality!r}")
    try:
        from PySide6.QtCore import QSettings
        qs = QSettings(_THEME_QS_ORG, _THEME_QS_APP)
        qs.setValue(_DEFAULT_SOLVE_QUALITY_QS_KEY, quality)
    except Exception as e:
        logging.getLogger(__name__).debug(
            "Could not persist default solve quality (%s); ignoring.", e)


def load_default_electrothermal() -> bool:
    """Read whether a new design starts with the coupled electro-thermal
    solve on (off when unset)."""
    try:
        from PySide6.QtCore import QSettings
        qs = QSettings(_THEME_QS_ORG, _THEME_QS_APP)
        val = qs.value(_DEFAULT_ELECTROTHERMAL_QS_KEY, False)
        if isinstance(val, bool):
            return val
        if isinstance(val, str):
            return val.strip().lower() in ("1", "true", "yes", "on")
        return bool(int(val))
    except Exception as e:
        logging.getLogger(__name__).debug(
            "Could not read default electro-thermal preference (%s); "
            "using default (off).", e)
    return False


def save_default_electrothermal(enabled: bool) -> None:
    """Persist whether a new design starts with electro-thermal on."""
    try:
        from PySide6.QtCore import QSettings
        qs = QSettings(_THEME_QS_ORG, _THEME_QS_APP)
        qs.setValue(_DEFAULT_ELECTROTHERMAL_QS_KEY, bool(enabled))
    except Exception as e:
        logging.getLogger(__name__).debug(
            "Could not persist default electro-thermal preference (%s); "
            "ignoring.", e)


def new_design_solve_defaults() -> dict:
    """The SolveSettings fields a newly opened design takes from Settings >
    Solver (adaptive SMPS gain is not a SolveSettings field: see
    :func:`load_adaptive_regulator_gain`)."""
    return {"quality": load_default_solve_quality(),
            "electrothermal": load_default_electrothermal()}




def load_solve_in_subprocess() -> bool:
    """Read the persisted "run the solve in a subprocess" preference.

    Defaults to ``False`` (the in-process QThread solve). The env var
    ``FYPA_SOLVE_SUBPROCESS`` is an independent override checked alongside this
    at worker construction, so a power user can force it on without the UI."""
    try:
        from PySide6.QtCore import QSettings
        qs = QSettings(_THEME_QS_ORG, _THEME_QS_APP)
        val = qs.value(_SOLVE_SUBPROCESS_QS_KEY, False)
        if isinstance(val, bool):
            return val
        if isinstance(val, str):
            return val.strip().lower() in ("1", "true", "yes", "on")
        return bool(int(val))
    except Exception as e:
        logging.getLogger(__name__).debug(
            "Could not read solve-in-subprocess preference (%s); using "
            "default (off).", e,
        )
    return False




def save_solve_in_subprocess(enabled: bool) -> None:
    """Persist the solve-in-subprocess preference for next launch."""
    try:
        from PySide6.QtCore import QSettings
        qs = QSettings(_THEME_QS_ORG, _THEME_QS_APP)
        qs.setValue(_SOLVE_SUBPROCESS_QS_KEY, bool(enabled))
    except Exception as e:
        logging.getLogger(__name__).debug(
            "Could not persist solve-in-subprocess preference (%s); ignoring.",
            e,
        )




_FUSE_BACKENDS = ("clipper", "shapely", "verify")


# Subset offered in the Settings dialog. "verify" stays a valid backend for the
# env var / tools/bench_fuse.py qualification path, but is not a user-facing
# runtime choice (it runs both engines every bucket - a validation mode, not a
# setting to leave on).
_FUSE_BACKENDS_UI = ("clipper", "shapely")




def load_fuse_backend() -> str:
    """Read the persisted geometry-fusion backend preference.

    Defaults to the current ``FYPA_FUSE_BACKEND`` env value (or ``clipper``) so
    an externally-set env var is reflected until the user overrides it in the
    UI."""
    default = (os.environ.get("FYPA_FUSE_BACKEND", "clipper").strip().lower()
               or "clipper")
    if default not in _FUSE_BACKENDS:
        default = "clipper"
    try:
        from PySide6.QtCore import QSettings
        qs = QSettings(_THEME_QS_ORG, _THEME_QS_APP)
        val = str(qs.value(_FUSE_BACKEND_QS_KEY, default)).strip().lower()
        if val in _FUSE_BACKENDS:
            return val
    except Exception as e:
        logging.getLogger(__name__).debug(
            "Could not read fuse-backend preference (%s); using default.", e)
    return default




def save_fuse_backend(mode: str) -> None:
    """Persist the geometry-fusion backend preference."""
    try:
        from PySide6.QtCore import QSettings
        qs = QSettings(_THEME_QS_ORG, _THEME_QS_APP)
        qs.setValue(_FUSE_BACKEND_QS_KEY, str(mode).strip().lower())
    except Exception as e:
        logging.getLogger(__name__).debug(
            "Could not persist fuse-backend preference (%s); ignoring.", e)




def load_mesh_max_workers() -> int:
    """Read the persisted mesh worker-process cap. Defaults to pdnsolver's
    physical-core heuristic.

    The QSettings read is done first, and ``pdnsolver.solver`` (which drags in
    the whole scipy/pdnsolver stack) is imported only when there is no stored
    value to fall back on. This keeps launcher cold-start off the heavy import
    for every returning user who has already picked a worker count."""
    try:
        from PySide6.QtCore import QSettings
        qs = QSettings(_THEME_QS_ORG, _THEME_QS_APP)
        raw = qs.value(_MESH_WORKERS_QS_KEY, None)
        if raw is not None:
            val = int(raw)
            if val >= 1:
                return val
    except Exception as e:
        logging.getLogger(__name__).debug(
            "Could not read mesh-workers preference (%s); using default.", e)
    # No usable stored value → fall back to pdnsolver's heuristic. This is the
    # only branch that pays the heavy import (first launch, or a cleared pref).
    try:
        from pdnsolver.solver import default_mesh_max_workers
        return default_mesh_max_workers()
    except Exception as e:
        logging.getLogger(__name__).debug(
            "Could not compute default mesh workers (%s); using 1.", e)
        return 1




def save_mesh_max_workers(n: int) -> None:
    """Persist the mesh worker-process cap."""
    try:
        from PySide6.QtCore import QSettings
        qs = QSettings(_THEME_QS_ORG, _THEME_QS_APP)
        qs.setValue(_MESH_WORKERS_QS_KEY, int(n))
    except Exception as e:
        logging.getLogger(__name__).debug(
            "Could not persist mesh-workers preference (%s); ignoring.", e)




def load_minres_budget_s() -> int:
    """Read the persisted iterative-fallback timeout (seconds). Default 180."""
    try:
        from PySide6.QtCore import QSettings
        qs = QSettings(_THEME_QS_ORG, _THEME_QS_APP)
        val = int(qs.value(_MINRES_BUDGET_QS_KEY, 180))
        if val > 0:
            return val
    except Exception as e:
        logging.getLogger(__name__).debug(
            "Could not read solver-timeout preference (%s); using default.", e)
    return 180




def save_minres_budget_s(seconds: int) -> None:
    """Persist the iterative-fallback timeout (seconds)."""
    try:
        from PySide6.QtCore import QSettings
        qs = QSettings(_THEME_QS_ORG, _THEME_QS_APP)
        qs.setValue(_MINRES_BUDGET_QS_KEY, int(seconds))
    except Exception as e:
        logging.getLogger(__name__).debug(
            "Could not persist solver-timeout preference (%s); ignoring.", e)




def _load_bool_pref(key: str, default: bool) -> bool:
    try:
        from PySide6.QtCore import QSettings
        val = QSettings(_THEME_QS_ORG, _THEME_QS_APP).value(key, default)
        if isinstance(val, bool):
            return val
        if isinstance(val, str):
            return val.strip().lower() in ("1", "true", "yes", "on")
        return bool(int(val))
    except Exception as e:
        logging.getLogger(__name__).debug(
            "Could not read preference %s (%s); using default.", key, e)
    return default


def _save_pref(key: str, value) -> None:
    try:
        from PySide6.QtCore import QSettings
        QSettings(_THEME_QS_ORG, _THEME_QS_APP).setValue(key, value)
    except Exception as e:
        logging.getLogger(__name__).debug(
            "Could not persist preference %s (%s); ignoring.", key, e)


# CUDA setup belongs to this machine. Never import an instruction to
# download libraries from a project or a shared settings file.
def load_cuda_enabled() -> bool:
    return _load_bool_pref("perf/cuda_enabled", False)


def save_cuda_enabled(enabled: bool) -> None:
    _save_pref("perf/cuda_enabled", bool(enabled))


# --- Run chooser + copper sensitivity ----------------------------------------

# Ask which loads to solve (and rank copper for) each time Run is pressed.
_RUN_ASK_LOADS_QS_KEY = "run/ask_loads"
# Copper sensitivity (the Fixes tab's Copper ROI): on at all; one field per
# rail instead of per load; share fields between loads on the same pads; keep
# fields only where they vary; adjoint right-hand sides per batch.
_SENS_ENABLED_QS_KEY = "sens/enabled"
_SENS_PER_RAIL_QS_KEY = "sens/per_rail"
_SENS_SHARE_QS_KEY = "sens/share_same_pads"
_SENS_TRIM_QS_KEY = "sens/trim_flat_meshes"
_SENS_BATCH_QS_KEY = "sens/batch"
SENS_BATCH_DEFAULT = 16
SENS_BATCH_MAX = 256
# Where a subprocess solve leaves its result: "app" (FYPA's own folder),
# "temp" (the system temp folder) or "custom" (_RESULT_DIR_CUSTOM_QS_KEY).
_RESULT_DIR_MODE_QS_KEY = "solve/result_dir_mode"
_RESULT_DIR_CUSTOM_QS_KEY = "solve/result_dir_custom"
RESULT_DIR_MODES = ("app", "temp", "custom")


def load_run_ask_loads() -> bool:
    """Show the Run chooser (which loads to solve) when Run is pressed. On
    by default."""
    return _load_bool_pref(_RUN_ASK_LOADS_QS_KEY, True)


def save_run_ask_loads(enabled: bool) -> None:
    _save_pref(_RUN_ASK_LOADS_QS_KEY, bool(enabled))


def load_sensitivity_enabled() -> bool:
    """Compute copper sensitivity (Copper ROI) at all. On by default, as
    FYPA always has."""
    return _load_bool_pref(_SENS_ENABLED_QS_KEY, True)


def save_sensitivity_enabled(enabled: bool) -> None:
    _save_pref(_SENS_ENABLED_QS_KEY, bool(enabled))


def load_sensitivity_per_rail() -> bool:
    """One copper-sensitivity field per rail instead of per load. Off by
    default (per load, as before)."""
    return _load_bool_pref(_SENS_PER_RAIL_QS_KEY, False)


def save_sensitivity_per_rail(enabled: bool) -> None:
    _save_pref(_SENS_PER_RAIL_QS_KEY, bool(enabled))


def load_sensitivity_share() -> bool:
    return _load_bool_pref(_SENS_SHARE_QS_KEY, True)


def save_sensitivity_share(enabled: bool) -> None:
    _save_pref(_SENS_SHARE_QS_KEY, bool(enabled))


def load_sensitivity_trim() -> bool:
    return _load_bool_pref(_SENS_TRIM_QS_KEY, True)


def save_sensitivity_trim(enabled: bool) -> None:
    _save_pref(_SENS_TRIM_QS_KEY, bool(enabled))


def load_sensitivity_batch() -> int:
    try:
        from PySide6.QtCore import QSettings
        val = int(QSettings(_THEME_QS_ORG, _THEME_QS_APP).value(
            _SENS_BATCH_QS_KEY, SENS_BATCH_DEFAULT))
        if 1 <= val <= SENS_BATCH_MAX:
            return val
    except Exception as e:
        logging.getLogger(__name__).debug(
            "Could not read sensitivity batch preference (%s); using "
            "default.", e)
    return SENS_BATCH_DEFAULT


def save_sensitivity_batch(n: int) -> None:
    _save_pref(_SENS_BATCH_QS_KEY, int(n))


def load_result_dir_mode() -> str:
    try:
        from PySide6.QtCore import QSettings
        val = str(QSettings(_THEME_QS_ORG, _THEME_QS_APP).value(
            _RESULT_DIR_MODE_QS_KEY, "app")).strip().lower()
        if val in RESULT_DIR_MODES:
            return val
    except Exception as e:
        logging.getLogger(__name__).debug(
            "Could not read result folder preference (%s); using default.", e)
    return "app"


def save_result_dir_mode(mode: str) -> None:
    _save_pref(_RESULT_DIR_MODE_QS_KEY, str(mode))


def load_result_dir_custom() -> str:
    try:
        from PySide6.QtCore import QSettings
        return str(QSettings(_THEME_QS_ORG, _THEME_QS_APP).value(
            _RESULT_DIR_CUSTOM_QS_KEY, "") or "")
    except Exception:
        return ""


def save_result_dir_custom(path: str) -> None:
    _save_pref(_RESULT_DIR_CUSTOM_QS_KEY, str(path or ""))


# When the solve self-check runs (fypa.selfcheck): "always", "normal" (skip
# value-only re-solves; the default) or "off". A machine preference: it
# trades solve time for a check, and changes no answer.
_SELF_CHECK_QS_KEY = "solve/self_check"


def load_self_check_mode() -> str:
    from fypa.selfcheck import DEFAULT_MODE, MODES
    try:
        from PySide6.QtCore import QSettings
        val = str(QSettings(_THEME_QS_ORG, _THEME_QS_APP).value(
            _SELF_CHECK_QS_KEY, DEFAULT_MODE)).strip().lower()
        if val in MODES:
            return val
    except Exception as e:
        logging.getLogger(__name__).debug(
            "Could not read self-check preference (%s); using default.", e)
    return DEFAULT_MODE


def save_self_check_mode(mode: str) -> None:
    from fypa.selfcheck import MODES
    if mode in MODES:
        _save_pref(_SELF_CHECK_QS_KEY, str(mode))


def _apply_performance_prefs() -> None:
    """Apply the persisted Performance preferences to both execution paths:

    * ``os.environ`` - so a spawned subprocess solve (which reads these at
      import) inherits them; and, for the fuse backend, so ``_clipper_fuse``
      picks it up per call.
    * pdnsolver module globals via its setters - for the in-process solve.

    Called once at startup and again whenever a Performance control changes."""
    fb = load_fuse_backend()
    os.environ["FYPA_FUSE_BACKEND"] = fb

    mw = load_mesh_max_workers()
    os.environ["PDNSOLVER_MESH_MAX_WORKERS"] = str(mw)

    mb = load_minres_budget_s()
    os.environ["PDNSOLVER_MINRES_BUDGET_S"] = str(mb)

    # Copper-sensitivity solver knobs (Settings > Copper sensitivity).
    sb, sh, tr = (load_sensitivity_batch(), load_sensitivity_share(),
                  load_sensitivity_trim())
    os.environ["PDNSOLVER_ADJOINT_BATCH"] = str(sb)
    os.environ["PDNSOLVER_ADJOINT_SHARE"] = "1" if sh else "0"
    os.environ["PDNSOLVER_ADJOINT_TRIM"] = "1" if tr else "0"

    # Where a subprocess solve leaves its result (fypa.solve_subprocess).
    mode = load_result_dir_mode()
    custom = load_result_dir_custom().strip()
    os.environ["FYPA_SOLVE_RESULT_DIR"] = (
        custom if mode == "custom" and custom
        else ("temp" if mode == "temp" else "app"))

    # When the solve self-check runs (Settings > Solver). FYPA_SELFCHECK=0
    # in the environment still wins (fypa.selfcheck.mode_and_source).
    from fypa.selfcheck import MODE_ENV
    os.environ[MODE_ENV] = load_self_check_mode()

    try:
        from pdnsolver import solver as _solver
        _solver.set_mesh_max_workers(mw)
        _solver.set_minres_time_budget(mb)
        _solver.set_adjoint_options(batch=sb, share=sh, trim=tr)
    except Exception as e:
        logging.getLogger(__name__).debug(
            "Could not apply performance prefs to pdnsolver (%s); ignoring.", e)


def load_colour_scheme() -> str:
    return "blue" if _recent_settings().value("ui/colour_scheme") == "blue" else "original"


def save_colour_scheme(value: str) -> None:
    if value in ("original", "blue"):
        _save_pref("ui/colour_scheme", value)


def view_option(name: str, default=False):
    return _recent_settings().value("viewer/" + name, default, type=type(default))


def save_view_option(name: str, value) -> None:
    _save_pref("viewer/" + name, value)


def load_update_channel() -> str:
    """The update channel's key; Stable unless another valid one was saved."""
    from fypa.updates import CHANNELS, DEFAULT_CHANNEL
    value = str(_recent_settings().value(_UPDATE_CHANNEL_QS_KEY, DEFAULT_CHANNEL))
    return value if value in CHANNELS else DEFAULT_CHANNEL


def save_update_channel(key: str) -> None:
    _recent_settings().setValue(_UPDATE_CHANNEL_QS_KEY, key)


def load_update_auto_check() -> bool:
    """Whether an installed FYPA looks for updates by itself. On by default."""
    value = _recent_settings().value(_UPDATE_AUTO_CHECK_QS_KEY, True)
    return str(value).strip().lower() in ("1", "true", "yes", "on")


def save_update_auto_check(enabled: bool) -> None:
    _recent_settings().setValue(_UPDATE_AUTO_CHECK_QS_KEY, bool(enabled))


def load_offered_update() -> tuple[str, float]:
    """The version last offered, and when (seconds since 1970); 0 for never."""
    settings = _recent_settings()
    version = str(settings.value(_UPDATE_OFFERED_QS_KEY, "") or "")
    try:
        return version, float(str(settings.value(_UPDATE_OFFERED_AT_QS_KEY, 0)))
    except ValueError:
        return version, 0.0


def save_offered_update(version: str, when: float) -> None:
    settings = _recent_settings()
    settings.setValue(_UPDATE_OFFERED_QS_KEY, version)
    settings.setValue(_UPDATE_OFFERED_AT_QS_KEY, float(when))


def load_skipped_update() -> str:
    return str(_recent_settings().value(_UPDATE_SKIPPED_QS_KEY, "") or "")


def save_skipped_update(version: str) -> None:
    _recent_settings().setValue(_UPDATE_SKIPPED_QS_KEY, version)
