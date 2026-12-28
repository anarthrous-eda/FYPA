"""Export and import FYPA's settings as a file, so they can be shared with
another computer or another user.

Only the settings worth sharing are written, from the list below
(:data:`SETTINGS`): theme and product mode, the board view options, the
import and notice choices, the capacitor part-number names, table export,
the Topology diagram's view options and the solve choices. Recent projects,
the launcher's panel state, the last datasheet folder and the settings tuned
to one machine (mesh worker count, solver timeout, high-quality zoom) stay
out. Each setting has a stable name in the file (``view.show_board_origin``),
not the QSettings key it is stored under, so the store can change without
breaking an old file.

The file is JSON::

    {"format": "fypa-settings", "version": 1, "app": "FYPA 2.1.0",
     "exported": "2026-12-05T10:00:00", "settings": {"view": {...}}}

Importing is two steps: :func:`read_settings_file` checks the file and
compares it with the current settings (nothing changes yet), then
:func:`apply_changes` saves the ones the user chose. Unknown names are
skipped and reported; a bad value is reported and never saved.
"""
from __future__ import annotations

import json
import logging
import math
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from fypa.solve_quality import QUALITY_NOTES
from fypa.viewer import prefs
from fypa.viewer.realistic import MASK_COLOURS, FINISHES, SILK_COLOURS

FORMAT = "fypa-settings"
VERSION = 1
SUFFIX = ".json"
DEFAULT_NAME = "FYPA settings.json"
FILE_FILTER = "FYPA settings (*.json);;All files (*)"
# A settings file is a few kB; anything this big is not one.
MAX_BYTES = 1_000_000

# When a setting that doesn't show at once takes effect (Setting.applies).
NEXT_SOLVE = "the next solve"
NEXT_IMPORT = "the next import"

log = logging.getLogger(__name__)


class SettingsFileError(ValueError):
    """The file cannot be read as FYPA settings (the message says why)."""


# --- value checks ------------------------------------------------------------------

def _bool(v: Any) -> bool:
    if isinstance(v, bool):
        return v
    raise ValueError("expected true or false")


def _choice(*allowed: str) -> Callable[[Any], str]:
    def check(v: Any) -> str:
        if isinstance(v, str) and v in allowed:
            return v
        raise ValueError("expected one of " + ", ".join(allowed))
    return check


def _fraction(v: Any) -> float:
    # Whole percent, as the Settings tab's spin box keeps it, so a value
    # read back from the store compares equal to the one in the file.
    if isinstance(v, (int, float)) and not isinstance(v, bool) \
            and math.isfinite(v) and 0.0 <= v <= 1.0:
        return round(float(v), 2)
    raise ValueError("expected a number from 0 to 1")


def _str_list(v: Any) -> list[str]:
    # Trimmed, blanks and repeats dropped. Spellings that differ only in case
    # stay: the built-in part-number list has some (MFR_PN, Mfr_PN), and a
    # file holding it must compare equal to it.
    if isinstance(v, list) and all(isinstance(s, str) for s in v):
        return list(dict.fromkeys(s.strip() for s in v if s.strip()))
    raise ValueError("expected a list of text")


def _on_off(v: bool) -> str:
    return "On" if v else "Off"


def _percent(v: float) -> str:
    return f"{round(v * 100)} %"


def _list_text(v: list[str]) -> str:
    return ", ".join(v) if v else "(none)"


# --- what is shared ----------------------------------------------------------------

@dataclass(frozen=True)
class Setting:
    """One shareable setting: where it lives in the file, how it is shown in
    the import preview, and how it is read, checked and saved. ``applies``
    names when a setting that doesn't show at once takes effect (``""``:
    the open window shows it straight away)."""
    group: str
    name: str
    label: str
    read: Callable[[], Any]
    write: Callable[[Any], None]
    check: Callable[[Any], Any]
    show: Callable[[Any], str] = str
    applies: str = ""

    @property
    def path(self) -> str:
        return f"{self.group}.{self.name}"


def _show_self_check(v: str) -> str:
    return {"always": "Every solve", "normal": "Skip value-only re-solves",
            "off": "Off"}.get(v, v)


def _read_theme() -> str:
    # Through the theme module: it keeps the choice in the same
    # QSettings(org, app) store as every other preference here.
    from fypa.viewer.theme import load_saved_theme_mode
    return load_saved_theme_mode()


def _write_theme(mode: str) -> None:
    from fypa.viewer.theme import save_theme_mode
    save_theme_mode(mode)


def _read_product_mode() -> str:
    from fypa.viewer.product_mode import stored_mode
    return stored_mode()


def _write_product_mode(mode: str) -> None:
    from fypa.viewer.product_mode import store_mode
    store_mode(mode)


def _show_product_mode(mode: str) -> str:
    from fypa.viewer.product_mode import MODE_LABELS
    return MODE_LABELS.get(mode, mode)


def _write_part_number_keys(v: list[str]) -> None:
    # Back on the defaults: forget the saved list, as the Settings tab does,
    # so a later change to the built-in list reaches this user too.
    from fypa.caploop.identify import DEFAULT_PART_NUMBER_KEYS
    prefs.save_part_number_keys(
        None if list(v) == list(DEFAULT_PART_NUMBER_KEYS) else v)


def _flag(group: str, name: str, label: str, load, save, applies: str = "") -> Setting:
    return Setting(group, name, label, load, save, _bool, _on_off, applies)


def _surface_setting(key, title, choices, default):
    return Setting("appearance", key, title, lambda: prefs.view_option(key,default),
                   lambda x: prefs.save_view_option(key,x),
                   _choice(*(k for k, _, _ in choices)), str.capitalize)


SETTINGS: tuple[Setting, ...] = (
    _surface_setting("mask", "Solder mask",MASK_COLOURS,"green"),
    _surface_setting("finish", "Surface finish",FINISHES,"enig"),
    _surface_setting("silk", "Silkscreen",SILK_COLOURS,"white"),
    Setting("appearance", "theme", "Appearance: colour theme", _read_theme,
            _write_theme, _choice("dark", "light"), lambda v: v.capitalize()),
    Setting("appearance", "colour_scheme", "Appearance: colour scheme", prefs.load_colour_scheme,
            prefs.save_colour_scheme, _choice("original", "blue"), str.capitalize),
    _flag("appearance", "toolbar_captions", "Canvas captions",
          lambda: prefs.view_option("captions"), lambda x: prefs.save_view_option("captions", x)),
    _flag("appearance", "view_3d_hint", "3D view controls hint",
          lambda: prefs.view_option("view_3d_hint", True),
          lambda x: prefs.save_view_option("view_3d_hint", x)),
    Setting("appearance", "product_mode", "Appearance: product mode",
            _read_product_mode, _write_product_mode, _choice("dc", "ac"),
            _show_product_mode),
    _flag("view", "markers_always_on_top", "View: markers always on top",
          prefs.load_markers_always_on_top, prefs.save_markers_always_on_top),
    _flag("view", "show_board_origin", "View: board origin (0, 0)",
          prefs.load_show_board_origin, prefs.save_show_board_origin),
    _flag("view", "show_relief_axis", "View: relief axis",
          prefs.load_show_relief_axis, prefs.save_show_relief_axis),
    Setting("view", "via_no_current_opacity", "View: no-current via opacity",
            prefs.load_via_no_current_opacity, prefs.save_via_no_current_opacity,
            _fraction, _percent),
    _flag("import", "auto_solve", "Import: solve automatically on Altium / KiCad / Allegro import",
          prefs.load_auto_solve_on_import, prefs.save_auto_solve_on_import,
          NEXT_IMPORT),
    _flag("notices", "bridges_as_warnings",
          "Notices: count unannotated net bridges as design warnings",
          prefs.load_show_bridge_notice, prefs.save_show_bridge_notice),
    _flag("notices", "issues_popup", "Notices: pop-up for a design's errors and warnings",
          prefs.load_show_issues_popup, prefs.save_show_issues_popup),
    _flag("notices", "setup_chooser",
          "Notices: setup chooser when a design has no sources or sinks",
          prefs.load_show_setup_chooser, prefs.save_show_setup_chooser),
    _flag("notices", "board_only_warning",
          "Notices: warn when importing a board without its schematic",
          prefs.load_show_board_only_warning, prefs.save_show_board_only_warning),
    Setting("capacitors", "part_number_keys", "Capacitors: part number parameters",
            prefs.load_part_number_keys, _write_part_number_keys, _str_list,
            _list_text),
    _flag("table_export", "plain_numbers", "Table export: numbers as plain values",
          prefs.load_table_export_plain_numbers, prefs.save_table_export_plain_numbers),
    _flag("table_export", "excel_text", "Table export: keep text as text in Excel",
          prefs.load_table_export_excel_text, prefs.save_table_export_excel_text),
    _flag("topology", "cascade", "Topology: cascade",
          prefs.load_topology_cascade, prefs.save_topology_cascade),
    _flag("topology", "show_bridges", "Topology: bridges",
          prefs.load_topology_show_bridges, prefs.save_topology_show_bridges),
    _flag("topology", "show_add_handles", "Topology: add handles",
          prefs.load_topology_show_add_handles, prefs.save_topology_show_add_handles),
    _flag("topology", "show_gauges", "Topology: voltage gauges",
          prefs.load_topology_show_gauges, prefs.save_topology_show_gauges),
    Setting("topology", "gauge_style", "Topology: gauge style",
            prefs.load_topology_gauge_style, prefs.save_topology_gauge_style,
            _choice("bar", "text"), lambda v: v.capitalize()),
    _flag("topology", "port_voltages", "Topology: port voltages",
          prefs.load_topology_port_voltages, prefs.save_topology_port_voltages),
    # Defaults for new designs: an open design keeps its own values, so they
    # act from the next design opened. The adaptive SMPS name predates the
    # other two and is kept so older files still import.
    Setting("solve", "default_quality", "New designs: solve quality",
            prefs.load_default_solve_quality, prefs.save_default_solve_quality,
            _choice(*QUALITY_NOTES), str.capitalize, NEXT_IMPORT),
    _flag("solve", "default_electrothermal",
          "New designs: coupled electro-thermal solve",
          prefs.load_default_electrothermal, prefs.save_default_electrothermal,
          NEXT_IMPORT),
    _flag("solve", "adaptive_regulator_gain", "New designs: adaptive SMPS gain",
          prefs.load_adaptive_regulator_gain, prefs.save_adaptive_regulator_gain,
          NEXT_IMPORT),
    _flag("solve", "in_subprocess", "Solve: run in a subprocess (experimental)",
          prefs.load_solve_in_subprocess, prefs.save_solve_in_subprocess, NEXT_SOLVE),
    Setting("performance", "fuse_backend", "Performance: fusion backend",
            prefs.load_fuse_backend, prefs.save_fuse_backend,
            _choice(*prefs._FUSE_BACKENDS_UI), applies=NEXT_SOLVE),
    Setting("performance", "self_check", "Performance: solve self-check",
            prefs.load_self_check_mode, prefs.save_self_check_mode,
            _choice("always", "normal", "off"), _show_self_check,
            applies=NEXT_SOLVE),
    _flag("solve", "ask_loads", "Solve: choose loads when Run is pressed",
          prefs.load_run_ask_loads, prefs.save_run_ask_loads, NEXT_SOLVE),
    # The batch size and the result folder stay out: they are tuned to one
    # machine's memory and disks.
    _flag("sensitivity", "enabled", "Copper sensitivity: compute it",
          prefs.load_sensitivity_enabled, prefs.save_sensitivity_enabled,
          NEXT_SOLVE),
    _flag("sensitivity", "per_rail", "Copper sensitivity: one field per rail",
          prefs.load_sensitivity_per_rail, prefs.save_sensitivity_per_rail,
          NEXT_SOLVE),
    _flag("sensitivity", "share_same_pads",
          "Copper sensitivity: share fields between loads on the same pads",
          prefs.load_sensitivity_share, prefs.save_sensitivity_share,
          NEXT_SOLVE),
    _flag("sensitivity", "trim_flat_meshes",
          "Copper sensitivity: keep fields only where they vary",
          prefs.load_sensitivity_trim, prefs.save_sensitivity_trim,
          NEXT_SOLVE),
)


# --- export ------------------------------------------------------------------------

def current_settings() -> dict[str, dict[str, Any]]:
    """The shareable settings as the file holds them, by group."""
    out: dict[str, dict[str, Any]] = {}
    for s in SETTINGS:
        out.setdefault(s.group, {})[s.name] = s.read()
    return out


def export_settings(path: str | Path) -> Path:
    """Write the shareable settings to *path* (``.json`` added when it has
    no suffix). Returns the path written."""
    from fypa.cli import display_version
    p = Path(path)
    if not p.suffix:
        p = p.with_suffix(SUFFIX)
    doc = {"format": FORMAT, "version": VERSION, "app": f"FYPA {display_version()}",
           "exported": datetime.now().isoformat(timespec="seconds"),
           "settings": current_settings()}
    p.write_text(json.dumps(doc, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return p


# --- import ------------------------------------------------------------------------

@dataclass
class Change:
    """One setting in the file, beside its current value."""
    setting: Setting
    current: Any
    incoming: Any

    @property
    def differs(self) -> bool:
        return self.current != self.incoming


@dataclass
class SettingsFile:
    """A settings file read and compared with the current settings."""
    path: Path
    app: str = ""
    exported: str = ""
    changes: list[Change] = field(default_factory=list)
    # Things in the file that are skipped: unknown names, bad values.
    notes: list[str] = field(default_factory=list)

    @property
    def differing(self) -> list[Change]:
        return [c for c in self.changes if c.differs]


def read_settings_file(path: str | Path) -> SettingsFile:
    """Read *path* and compare it with the current settings. Saves nothing.
    Raises :class:`SettingsFileError` when it is not a FYPA settings file."""
    p = Path(path)
    try:
        if p.stat().st_size > MAX_BYTES:
            raise SettingsFileError(f"{p.name} is too big to be a settings file.")
        doc = json.loads(p.read_text(encoding="utf-8-sig"))
    except SettingsFileError:
        raise
    except OSError as e:
        raise SettingsFileError(f"Could not read {p.name}: {e.strerror or e}.") from e
    except (ValueError, UnicodeDecodeError) as e:
        raise SettingsFileError(f"{p.name} is not a settings file (not valid JSON).") from e
    if not isinstance(doc, dict) or not isinstance(doc.get("settings"), dict):
        raise SettingsFileError(f"{p.name} is not a FYPA settings file.")
    fmt = doc.get("format")
    if fmt != FORMAT:
        other = (f" It is a {str(fmt).split('-')[0].upper()} settings file: import it in "
                 f"that tool." if isinstance(fmt, str) and fmt.endswith("-settings") else "")
        raise SettingsFileError(f"{p.name} is not a FYPA settings file.{other}")
    out = SettingsFile(p, app=str(doc.get("app", "")), exported=str(doc.get("exported", "")))
    version = doc.get("version")
    if isinstance(version, int) and version > VERSION:
        out.notes.append(f"Written by a newer FYPA (file version {version}); settings this "
                         "FYPA doesn't know are skipped.")
    known = {s.path: s for s in SETTINGS}
    given: dict = doc["settings"]
    for group, values in given.items():
        if not isinstance(values, dict):
            out.notes.append(f"Skipped '{group}': not a group of settings.")
            continue
        for name, value in values.items():
            s = known.get(f"{group}.{name}")
            if s is None:
                out.notes.append(f"Skipped '{group}.{name}': not a FYPA setting.")
                continue
            try:
                incoming = s.check(value)
            except ValueError as e:
                out.notes.append(f"Skipped {s.label}: {e}.")
                continue
            out.changes.append(Change(s, s.read(), incoming))
    order = {s.path: i for i, s in enumerate(SETTINGS)}
    out.changes.sort(key=lambda c: order[c.setting.path])
    return out


def apply_changes(changes: list[Change]) -> list[str]:
    """Save each change's incoming value. Returns the labels of those saved.
    The open windows show them when told (:meth:`_SettingsTabMixin.
    apply_saved_prefs`); the performance choice reaches the solver here, as
    the Settings tab's own controls do."""
    done: list[str] = []
    for c in changes:
        try:
            c.setting.write(c.incoming)
            done.append(c.setting.label)
        except Exception as e:  # noqa: BLE001 - one bad setting must not stop the rest
            log.warning("Could not save %s: %s", c.setting.label, e)
    if any(c.setting.group == "performance" for c in changes):
        prefs._apply_performance_prefs()
    return done


def later_note(labels: list[str]) -> str:
    """One sentence per moment for the imported settings that don't show at
    once ("" when every one does), e.g. "From the next import: New
    designs: adaptive SMPS gain." """
    by_label = {s.label: s for s in SETTINGS}
    when: dict[str, list[str]] = {}
    for label in labels:
        s = by_label.get(label)
        if s is not None and s.applies:
            when.setdefault(s.applies, []).append(label)
    return " ".join(f"From {moment}: {', '.join(names)}." for moment, names in when.items())
