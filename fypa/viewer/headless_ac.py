"""The Impedance tab's AC analysis without a window, for ``FYPA.py export-z``.

The capacitor rows, rail setup, probes and VRM preset are built by the
viewer's own mixins (``_compute_cap_report``, ``_imp_rail_ac``,
``_imp_inputs_builder``...), so a headless export gives exactly what the
Impedance tab shows. :class:`HeadlessAc` is a :class:`PdnViewer` that skips
the window's ``__init__`` (no GL canvas, no tabs) and carries only the state
those mixins read. Nothing is written back: the setup is used as saved.

Needs a ``QApplication`` (the mixins live on a ``QMainWindow``); the caller
creates one with ``QT_QPA_PLATFORM=offscreen``.
"""
from __future__ import annotations

import json
import logging
from pathlib import Path

from PySide6.QtWidgets import QMainWindow, QTabWidget

from fypa.viewer.window import PdnViewer

log = logging.getLogger(__name__)

LEVELS = ("lumped", "quasi", "plane")


class HeadlessAc(PdnViewer):
    """A viewer with a loaded design and solve metadata, and no UI."""

    def __init__(self, solution, metadata: dict, loaded, project) -> None:
        from fypa.rail_groups import compute_rail_groups

        QMainWindow.__init__(self)
        self.tabs = QTabWidget()
        self.solution = solution
        self.metadata = metadata
        self._loaded_project = loaded
        self._project = project
        self._rails, self._rail_to_members = compute_rail_groups(metadata)
        self._caploop_settings_obj = None
        self._caploop_package_lib = None
        self._caps_rows_cache = None
        self._caps_identity_cache = None
        self._caps_shapes_cache = None
        self._imp_plane_cache = {}
        self._display_dirty = False

    def _render(self) -> None:          # no canvas
        pass

    def _ac_setup_changed(self, *, models: bool = False) -> None:
        """Headless runs never save the setup back."""

    def rails(self) -> list[str]:
        return list(self._rails)

    def analyse_rail(self, rail: str, level: str = "lumped",
                     case_name: str | None = None):
        """The rail's :class:`~fypa.acpdn.rail.RailResult` at ``level`` for
        the named case (``None``: as designed)."""
        from fypa.acpdn.rail import analyse

        if level not in LEVELS:
            raise ValueError(f"level must be one of {', '.join(LEVELS)}")
        self._get_or_compute_cap_rows()
        setup = self._ac_setup()
        case = None
        if case_name:
            case = setup.case(case_name) or next(
                (c for c in setup.cases if c.name == case_name), None)
            if case is None:
                names = [c.name for c in setup.cases]
                raise ValueError(f"no case {case_name!r}; the project has: "
                                 + (", ".join(names) or "none"))
        if level == "lumped":
            return self._imp_lumped_analyse(rail, case)
        rail_ac = self._imp_rail_ac(rail)
        rail_ac.level = level
        inputs = self._imp_inputs_builder(rail, case)()
        return analyse(inputs, rail_ac, case, self._ac_cavity_cache())


def port_map(result) -> dict:
    """What each Touchstone port is: the probe's name, the part it sits on
    and its pins, so another tool (TYSA's supply-noise path) can map ports
    to parts."""
    ports = []
    for k, cv in enumerate(result.curves):
        p = cv.probe
        ports.append({
            "port": k + 1,
            "name": p.name or p.label or f"port{k + 1}",
            "designator": p.label,
            "kind": p.kind,
            "terminal": p.terminal,
            "pins": list(p.pins),
            "x_mm": p.x_mm,
            "y_mm": p.y_mm,
            "package_l_h": p.package_l_h,
            "package_c_f": p.package_c_f,
        })
    return {"rail": result.rail, "level": result.level,
            "case": result.case_name, "parameter": "Z", "unit": "ohm",
            "ports": ports}


def write_export(result, output: Path) -> tuple[Path, Path]:
    """Write ``output`` (Touchstone Z) and ``<output stem>.ports.json``
    beside it. Returns both paths."""
    from fypa.acpdn.exports import touchstone_z

    text, _ext = touchstone_z(result)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(text, encoding="utf-8")
    sidecar = output.with_suffix(".ports.json")
    sidecar.write_text(json.dumps(port_map(result), indent=2) + "\n",
                       encoding="utf-8")
    return output, sidecar
