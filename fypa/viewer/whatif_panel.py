"""Scenario editor, Board and Topology sidebar, solve and result switching.

The selected ID is the editing target even without a result. A solved
scenario parks the base in _whatif_base and supplies all the result tabs.
Only Board changes its rendering when comparing the two runs. The internal
whatif names preserve the original project and result format.
"""
from __future__ import annotations

import logging
import math
from pathlib import Path

import numpy as np
from PySide6.QtCore import QEvent, QSize, Qt, QTimer
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QButtonGroup,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QFrame,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMenu,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QTableWidget,
    QTableWidgetItem,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from fypa import whatif as W
from fypa.viewer.chevrons import ChevronToolButton
from fypa.viewer.editor.pending import RESOLVE_DIALOG_TEXT
from fypa.viewer.numeric import _numeric_validator, _parse_numeric_text
from fypa.viewer.plain_text import plain
from fypa.viewer.scenarios_tab import ScenariosMixin
from fypa.viewer.theme import _T
from fypa.viewer.widgets import _ClickAbsorbingPanel, _esc

_log = logging.getLogger(__name__)

# Heatmap modes that can be drawn as a difference.
_DIFF_MODES = frozenset(
    {"Voltage", "Voltage Drop", "Current Density", "Power Density", "Temperature"})
# Modes where a HIGHER value is better (so red must mean "went down").
_HIGHER_IS_BETTER_MODES = frozenset({"Voltage", "Voltage Drop"})


def _default_board_rho() -> float:
    """FYPA's default copper resistivity at 20 °C in µΩ·cm, for a base that
    carries no settings of its own."""
    from fypa.altium.loader import DEFAULT_COPPER_RESISTIVITY_20C_MICROOHM_CM
    return DEFAULT_COPPER_RESISTIVITY_20C_MICROOHM_CM


def _fmt(v, scale: float = 1.0, unit: str = "") -> str:
    if v is None:
        return "-"
    try:
        f = float(v) * scale
    except (TypeError, ValueError):
        return str(v)
    if not math.isfinite(f):
        return "-"
    txt = f"{f:.4g}"
    return f"{txt} {unit}".rstrip() if unit else txt


def _fmt_delta(v, scale: float = 1.0) -> str:
    if v is None:
        return "-"
    f = float(v) * scale
    if not math.isfinite(f):
        return "-"
    return f"{f:+.3g}"


# ---------------------------------------------------------------------------
# Scenario editor dialog
# ---------------------------------------------------------------------------

def _edit_number(value):
    """Keep every significant digit when a user edits another field or just the notes."""
    return str(float(value)).removesuffix(".0")


class WhatIfDialog(QDialog):
    """Create / edit one scenario. Every field shows the base value as its
    placeholder; a blank field means "same as base"."""

    def __init__(self, parent, scenario: W.WhatIfScenario, base_settings,
                 stackup_rows: list[dict], existing_names: list[str], *, inline: bool = False) -> None:
        super().__init__(parent)
        self.setWindowTitle("Scenario")
        if inline:
            self.setWindowFlags(Qt.Widget)
        self._inline = inline
        self._scenario = scenario
        self._base = base_settings
        self._rows = stackup_rows
        self._existing = [n for n in existing_names if n != scenario.name]
        t = _T()
        root = QVBoxLayout(self)

        top = QFormLayout()
        self.name_edit = QLineEdit(scenario.name)
        if inline:
            self.name_edit.setParent(self)
            self.name_edit.hide()
        else:
            top.addRow("Name", self.name_edit)
        self.notes_edit = QPlainTextEdit(scenario.notes)
        self.notes_edit.setPlaceholderText(
            "Why: e.g. \"cost-down: 1 oz inner layers\" or \"hot enclosure\"")
        self.notes_edit.setFixedHeight(52)
        top.addRow("Notes", self.notes_edit)
        root.addLayout(top)

        hint = QLabel(
            "Change only what you want to try - blank fields keep the base "
            "design's value (shown greyed). The scenario is solved with the "
            "same design, directives and mesh as the base.")
        hint.setWordWrap(True)
        hint.setStyleSheet(f"QLabel {{ color: {t['fg_label']}; }}")
        if inline:
            hint.setParent(self)
            hint.hide()
        else:
            root.addWidget(hint)

        body = QWidget()
        body_layout = QVBoxLayout(body)
        body_layout.setContentsMargins(0, 0, 0, 0)

        # ----- Physics -----
        phys_box = QGroupBox("Physics and vias")
        phys = QFormLayout(phys_box)
        self._edits: dict[str, object] = {}
        ov = scenario.settings_overrides
        for key, label, unit, kind in W.TUNABLE_FIELDS:
            base_val = getattr(base_settings, key, None)
            if kind == "float":
                w = QLineEdit(
                    "" if key not in ov else _edit_number(ov[key]))
                w.setValidator(_numeric_validator(self))
                w.setPlaceholderText(f"{float(base_val):.6g}"
                                     if base_val is not None else "")
                w.setMaximumWidth(140)
                row = QHBoxLayout()
                row.addWidget(w)
                row.addWidget(QLabel(unit))
                row.addStretch(1)
                holder = QWidget()
                holder.setLayout(row)
                phys.addRow(label, holder)
            else:
                w = QComboBox()
                base_txt = (W.FILL_MODE_LABELS.get(str(base_val), str(base_val))
                            if kind == "fill_mode"
                            else ("on" if base_val else "off"))
                w.addItem(f"Same as base ({base_txt})", None)
                if kind == "fill_mode":
                    for code, txt in W.FILL_MODE_LABELS.items():
                        w.addItem(txt, code)
                else:
                    w.addItem("On", True)
                    w.addItem("Off", False)
                if key in ov:
                    idx = w.findData(ov[key])
                    if idx >= 0:
                        w.setCurrentIndex(idx)
                phys.addRow(label, w)
            self._edits[key] = w
        body_layout.addWidget(phys_box)

        # ----- Stackup -----
        stack_box = QGroupBox("Stackup - copper thickness and resistivity")
        stack = QFormLayout(stack_box)
        self._thk_edits: dict[int, QLineEdit] = {}
        self._rho_edits: dict[int, QLineEdit] = {}
        base_rho = dict(getattr(
            base_settings, "layer_copper_resistivity_20c_microohm_cm",
            None) or {})
        board_rho = float(getattr(
            base_settings, "copper_resistivity_20c_microohm_cm",
            _default_board_rho()))
        if not stackup_rows:
            stack.addRow(QLabel("No copper layers in this design's stackup."))
        all_row = QHBoxLayout()
        all_combo = QComboBox()
        all_combo.addItem("Set every layer to…", None)
        for txt, um in W.COPPER_WEIGHT_PRESETS_UM:
            all_combo.addItem(txt, um)
        all_combo.activated.connect(
            lambda i, c=all_combo: self._set_all_thickness(c.itemData(i)))
        if stackup_rows:
            all_row.addWidget(all_combo)
            all_row.addStretch(1)
            holder = QWidget()
            holder.setLayout(all_row)
            stack.addRow("", holder)
        for row in stackup_rows:
            try:
                lid = int(row.get("layer_id"))
            except (TypeError, ValueError):
                continue
            name = str(row.get("name") or f"L{lid}")
            base_um = float(row.get("copper_thickness_mm") or 0.0) * 1000.0
            thk = QLineEdit(
                "" if lid not in scenario.stackup_thickness_mm
                else _edit_number(scenario.stackup_thickness_mm[lid] * 1000.0))
            thk.setValidator(_numeric_validator(self))
            thk.setPlaceholderText(f"{base_um:g}")
            thk.setMaximumWidth(90)
            thk.setToolTip(
                plain(f"Copper thickness of {name} in µm (base {base_um:g} µm ≈ "
                f"{base_um / 34.8:.2g} oz). Blank = same as base."))
            preset = QComboBox()
            preset.addItem("oz…", None)
            for txt, um in W.COPPER_WEIGHT_PRESETS_UM:
                preset.addItem(txt, um)
            preset.activated.connect(
                lambda i, c=preset, e=thk: (
                    e.setText(f"{c.itemData(i):g}")
                    if c.itemData(i) is not None else None,
                    c.setCurrentIndex(0)))
            rho = QLineEdit(
                "" if lid not in scenario.layer_resistivity
                else _edit_number(scenario.layer_resistivity[lid]))
            rho.setValidator(_numeric_validator(self))
            rho.setPlaceholderText(f"{base_rho.get(lid, board_rho):g}")
            rho.setMaximumWidth(80)
            rho.setToolTip(
                plain(f"Resistivity of {name} at 20 °C in µΩ·cm. Blank = same as "
                "base."))
            line = QHBoxLayout()
            line.addWidget(thk)
            line.addWidget(QLabel("µm"))
            line.addWidget(preset)
            line.addSpacing(10)
            line.addWidget(QLabel("ρ"))
            line.addWidget(rho)
            line.addWidget(QLabel("µΩ·cm"))
            line.addStretch(1)
            holder = QWidget()
            holder.setLayout(line)
            stack.addRow(plain(f"L{lid}  {name}"), holder)
            self._thk_edits[lid] = thk
            self._rho_edits[lid] = rho
        body_layout.addWidget(stack_box)
        body_layout.addStretch(1)

        self.scroll = scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        scroll.setWidget(body)
        root.addWidget(scroll, 1)

        self._error = QLabel("")
        self._error.setStyleSheet(f"QLabel {{ color: {t['err']}; }}")
        self._error.setWordWrap(True)
        root.addWidget(self._error)
        buttons = QDialogButtonBox(
            QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        self._run_btn = buttons.addButton(
            "Save and Run", QDialogButtonBox.AcceptRole)
        self.run_requested = False
        self._run_btn.clicked.connect(
            lambda: setattr(self, "run_requested", True))
        buttons.button(QDialogButtonBox.Ok).setText("Save")
        buttons.accepted.connect(self._on_accept)
        buttons.rejected.connect(self.reject)
        if inline:
            buttons.hide()
            buttons.setParent(self)
            self.notes_edit.textChanged.connect(lambda: parent._scenario_edited(self))
            for field in (*self._edits.values(), *self._thk_edits.values(), *self._rho_edits.values()):
                signal = field.textChanged if isinstance(field, QLineEdit) else field.currentIndexChanged
                signal.connect(lambda *_: parent._scenario_edited(self))
        else:
            root.addWidget(buttons)
            self.resize(640, 680)

        # Changed fields get the same outline as an edited field on the
        # Properties tab (the ``dirty`` property, styled below).
        self.setStyleSheet(
            f"QLineEdit, QPlainTextEdit {{ placeholder-text-color: {t['fg_hint']}; }}"
            f"QLineEdit[dirty=\"true\"] {{ border: 1px solid {t['warn_fg']}; }}"
            f"QLineEdit[dirty=\"true\"]:focus {{ border: 1px solid "
            f"{t['warn_fg']}; }}"
            f"QComboBox[dirty=\"true\"] {{ border: 1px solid {t['warn_fg']}; }}"
        )
        self._base_thk_mm = {}
        for row in stackup_rows:
            try:
                self._base_thk_mm[int(row["layer_id"])] = float(
                    row.get("copper_thickness_mm") or 0.0)
            except (KeyError, TypeError, ValueError):
                continue
        self._base_rho = {lid: base_rho.get(lid, board_rho)
                          for lid in self._rho_edits}
        for w in self._edits.values():
            if isinstance(w, QLineEdit):
                w.textChanged.connect(self._update_dirty)
            else:
                w.currentIndexChanged.connect(self._update_dirty)
        for edit in (*self._thk_edits.values(), *self._rho_edits.values()):
            edit.textChanged.connect(self._update_dirty)
        self._update_dirty()

    def keyPressEvent(self, event):
        # A form embedded in Properties must not close on Escape or Return.
        if self._inline:
            QWidget.keyPressEvent(self, event)
        else:
            super().keyPressEvent(event)

    @staticmethod
    def _mark(widget, dirty: bool) -> None:
        val = "true" if dirty else "false"
        if widget.property("dirty") == val:
            return
        widget.setProperty("dirty", val)
        widget.style().unpolish(widget)
        widget.style().polish(widget)

    @staticmethod
    def _text_differs(text: str, base, tol: float) -> bool:
        """Non-blank and not the base value (bad input counts as changed,
        as on the Properties tab, so the outline stays up mid-edit)."""
        text = text.strip()
        if not text:
            return False
        try:
            val = _parse_numeric_text(text)
        except ValueError:
            return True
        if base is None:
            return True
        return abs(val - float(base)) > tol * max(1.0, abs(float(base)))

    def _update_dirty(self, *_args) -> None:
        """Outline every field whose value differs from the base."""
        for key, _label, _unit, kind in W.TUNABLE_FIELDS:
            w = self._edits[key]
            base = getattr(self._base, key, None)
            if kind == "float":
                self._mark(w, self._text_differs(w.text(), base, 1e-12))
            else:
                data = w.currentData()
                self._mark(w, data is not None and data != base)
        for lid, edit in self._thk_edits.items():
            base_mm = self._base_thk_mm.get(lid)
            base_um = None if base_mm is None else base_mm * 1000.0
            self._mark(edit, self._text_differs(edit.text(), base_um, 1e-7))
        for lid, edit in self._rho_edits.items():
            self._mark(edit, self._text_differs(
                edit.text(), self._base_rho.get(lid), 1e-12))

    def _set_all_thickness(self, um) -> None:
        if um is None:
            return
        for edit in self._thk_edits.values():
            edit.setText(f"{float(um):g}")

    def _on_accept(self) -> None:
        try:
            self._apply()
        except ValueError as e:
            self.run_requested = False
            self._error.setText(plain(str(e)))
            return
        self.accept()

    def _apply(self) -> None:
        name = self.name_edit.text().strip()
        if not name:
            raise ValueError("Give the scenario a name.")
        if name != self._scenario.name and name.casefold() in {
                "base design", *(n.casefold() for n in self._existing)}:
            raise ValueError(f"There is already a scenario called {name!r}.")
        overrides: dict[str, object] = {}
        for key, label, _unit, kind in W.TUNABLE_FIELDS:
            w = self._edits[key]
            if kind == "float":
                text = w.text().strip()
                if not text:
                    continue
                try:
                    val = _parse_numeric_text(text)
                except ValueError:
                    raise ValueError(f"{label}: not a number ({text!r}).")
                if key != "temperature_c" and val < 0:
                    raise ValueError(f"{label} must not be negative.")
                if key in ("copper_resistivity_20c_microohm_cm",
                           "conductive_fill_resistivity_ohm_mm",
                           "heat_transfer_w_per_m2k") and val <= 0:
                    raise ValueError(f"{label} must be greater than 0.")
                base = getattr(self._base, key, None)
                # The base's value as the greyed placeholder shows it (six
                # figures) is the base's value, not a change to it.
                if base is not None and (abs(val - float(base)) <= 1e-12
                                         or text == f"{float(base):.6g}"):
                    continue
                overrides[key] = float(val)
            else:
                data = w.currentData()
                if data is None:
                    continue
                if data == getattr(self._base, key, None):
                    continue
                overrides[key] = data
        thick: dict[int, float] = {}
        base_thk = {int(r["layer_id"]): float(r.get("copper_thickness_mm")
                                              or 0.0)
                    for r in self._rows if r.get("layer_id") is not None}
        for lid, edit in self._thk_edits.items():
            text = edit.text().strip()
            if not text:
                continue
            try:
                um = _parse_numeric_text(text)
            except ValueError:
                raise ValueError(
                    f"Layer {lid} thickness: not a number ({text!r}).")
            if um <= 0:
                raise ValueError(f"Layer {lid} thickness must be > 0 µm.")
            if abs(um / 1000.0 - base_thk.get(lid, -1.0)) > 1e-7:
                old = self._scenario.stackup_thickness_mm.get(lid)
                thick[lid] = old if old is not None and old * 1000.0 == um else um / 1000.0
        rho: dict[int, float] = {}
        base_rho = dict(getattr(
            self._base, "layer_copper_resistivity_20c_microohm_cm",
            None) or {})
        board_rho = float(getattr(
            self._base, "copper_resistivity_20c_microohm_cm",
            _default_board_rho()))
        for lid, edit in self._rho_edits.items():
            text = edit.text().strip()
            if not text:
                continue
            try:
                val = _parse_numeric_text(text)
            except ValueError:
                raise ValueError(
                    f"Layer {lid} resistivity: not a number ({text!r}).")
            if val <= 0:
                raise ValueError(f"Layer {lid} resistivity must be > 0.")
            layer_base = base_rho.get(lid, board_rho)
            # As above: the placeholder's text is the base, not a change.
            if abs(val - layer_base) > 1e-12 and text != f"{layer_base:g}":
                rho[lid] = val
        s = self._scenario
        # A scenario may be saved with nothing changed here: its change can
        # be vias punched on the Board afterwards. It can't be RUN with
        # nothing to compare, though.
        if (self.run_requested
                and not (overrides or thick or rho or s.added_vias)):
            raise ValueError(
                "Nothing is changed from the base yet - set a value to run "
                "it, or press Save and add vias with Punch vias.")
        changed = (overrides != s.settings_overrides
                   or thick != s.stackup_thickness_mm
                   or rho != s.layer_resistivity)
        s.name = name
        s.notes = self.notes_edit.toPlainText().strip()
        s.settings_overrides = overrides
        s.stackup_thickness_mm = thick
        s.layer_resistivity = rho
        if changed and s.status != W.STATUS_NOT_RUN:
            # Different inputs: the stored result no longer belongs to it.
            s.status = W.STATUS_NOT_RUN
            s.summary = {}
            s.base_fingerprint = None
            s.error = ""
        self.inputs_changed = changed


# ---------------------------------------------------------------------------
# Viewer mixin
# ---------------------------------------------------------------------------

class FitColumnsTable(QTableWidget):
    """A table whose columns always fit its width - no sideways scroll, so
    the right-hand columns (Δ, current) never slide off a narrow panel.

    Number columns get the width their contents need; the ``elide_cols``
    (labels: Headline, Rail, Node, Net, …) share what is left, in proportion
    to what they'd like, and elide ("P1V_PLAN…") when it is short. Only when
    even the numbers don't fit do they shrink too. Re-fitted whenever the
    viewport changes size (panel resized, vertical scrollbar appearing) and
    after the caller refills it (:meth:`fit_columns`)."""

    _MIN_TEXT_COL = 36

    def __init__(self, rows: int, cols: int, elide_cols, parent=None):
        super().__init__(rows, cols, parent)
        self._elide_cols = tuple(int(c) for c in elide_cols)
        hdr = self.horizontalHeader()
        hdr.setStretchLastSection(False)
        hdr.setMinimumSectionSize(12)
        hdr.setSectionResizeMode(QHeaderView.Fixed)
        self.setTextElideMode(Qt.ElideRight)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)

    def _want(self, col: int) -> int:
        hdr = self.horizontalHeader()
        return max(self.sizeHintForColumn(col), hdr.sectionSizeHint(col)) + 2

    def fit_columns(self) -> None:
        vw = self.viewport().width()
        n = self.columnCount()
        if vw <= 0 or n == 0:
            return
        want = [self._want(c) for c in range(n)]
        text = [c for c in range(n) if c in self._elide_cols]
        nums = [c for c in range(n) if c not in self._elide_cols]
        widths = list(want)
        num_w = sum(want[c] for c in nums)
        text_want = sum(want[c] for c in text) or 1
        avail = vw - num_w
        floor = self._MIN_TEXT_COL * len(text)
        if text and avail >= text_want:
            # The full-width Scenarios tab has room to separate the readings.
            extra = avail - text_want
            share = extra // (n + 1)
            for c in range(n):
                widths[c] += share
            widths[text[0]] += extra - n * share
        elif text and avail >= floor:
            for c in text:
                widths[c] = max(self._MIN_TEXT_COL,
                                int(avail * want[c] / text_want))
        else:
            # Very narrow: labels at their floor, numbers squeezed to fit.
            for c in text:
                widths[c] = self._MIN_TEXT_COL
            room = max(vw - floor, 12 * max(len(nums), 1))
            for c in nums:
                widths[c] = max(12, int(room * want[c] / (num_w or 1)))
        # Rounding: the last column takes up the slack so the row is exact.
        widths[-1] = max(12, widths[-1] + vw - sum(widths))
        for c, w in enumerate(widths):
            if self.columnWidth(c) != w:
                self.setColumnWidth(c, w)
            # A squeezed header reads from its start ("Headli") rather than
            # being clipped on both sides ("eadlir").
            item = self.horizontalHeaderItem(c)
            if item is not None:
                item.setTextAlignment(int(
                    (Qt.AlignLeft if w < want[c] else Qt.AlignHCenter)
                    | Qt.AlignVCenter))

    def viewportEvent(self, event) -> bool:
        if event.type() == QEvent.Resize:
            self.fit_columns()
        return super().viewportEvent(event)


class _WhatIfSidePanel(_ClickAbsorbingPanel):
    """The Scenarios panel: left edge drag-resizable, and its width is a
    preference rather than a fixed size.

    Why not setFixedWidth: a fixed width is also the panel's minimum, so
    the heatmap row's minimum width grows with it. Dragging past what the
    plot could give up then made Qt grow the whole window, which gave the
    next drag more room - the window kept expanding - and a wide panel
    stopped the window being made narrower. Here only ``min_w`` is a hard
    minimum; the dragged width is the size hint (and maximum), so the panel
    gets it when there is room and shrinks towards ``min_w`` when not.
    """

    def __init__(self, preferred_w: int, min_w: int) -> None:
        super().__init__()
        self._preferred_w = int(preferred_w)
        self.setMinimumWidth(int(min_w))
        self.setMaximumWidth(self._preferred_w)

    def preferred_width(self) -> int:
        return self._preferred_w

    def set_preferred_width(self, w: int) -> None:
        w = max(self.minimumWidth(), int(w))
        if w == self._preferred_w:
            return
        self._preferred_w = w
        self.setMaximumWidth(w)
        self.updateGeometry()

    def sizeHint(self) -> QSize:  # noqa: N802 (Qt naming)
        return QSize(self._preferred_w, super().sizeHint().height())


class _WhatIfMixin(ScenariosMixin):
    """Scenarios panel, runner and view switching for :class:`PdnViewer`."""

    # Default width (px); the user can drag the panel's left edge between
    # the min and "whatever leaves the plot this wide" (see
    # _on_whatif_panel_resized). Not remembered between sessions.
    _WHATIF_PANEL_W = 360
    _WHATIF_PANEL_MIN_W = 280
    _WHATIF_PANEL_PLOT_RESERVE = 200

    # --- state ---------------------------------------------------------------

    def _init_whatif_state(self) -> None:
        if getattr(self, "_whatif_state_ready", False):
            return
        self._whatif_state_ready = True
        self._whatifs: list[W.WhatIfScenario] = []
        self._whatif_selected_id: str | None = None
        self._whatif_view = "base"  # base, whatif, swipe or diff
        self._scenario_mesh = None
        # (base_solution, base_metadata) while a scenario is swapped in.
        self._whatif_base: tuple | None = None
        # Live difference context (dict) or None - see _whatif_set_view.
        self._whatif_diff: dict | None = None
        # The same, but only while the current heatmap mode supports it;
        # set at the start of every render (render.py reads this one).
        self._whatif_diff_live: dict | None = None
        # Keep at most the selected result and the optional Board reference
        # loaded as (id, solution, metadata). Neither replaces the saved base.
        self._whatif_loaded: tuple | None = None
        self._board_reference: tuple | None = None
        self._whatif_base_fp: str | None = None
        self._whatif_rows_cache: dict = {}
        self._whatif_running_id: str | None = None
        self._unreadable_scenario_results: set[str] = set()
        # Deleted since the last save, which removes their results.
        self._whatif_deleted: set[str] = set()

    # --- panel ---------------------------------------------------------------

    def _build_whatif_panel(self, outer_layout) -> None:
        """Add the panel to the heatmap tab's outer row, right of the plot.
        Shown / hidden by the Scenarios button on the Board (or W)."""
        self._init_whatif_state()
        t = _T()
        # Left edge is a drag-to-resize grip (same as the editor panel).
        panel = _WhatIfSidePanel(self._WHATIF_PANEL_W, self._WHATIF_PANEL_MIN_W)
        self._whatif_panel = panel
        panel.leftEdgeResized.connect(self._on_whatif_panel_resized)
        # The panel-wide text colour would otherwise also paint disabled
        # buttons (Run / Edit / More / New with nothing to act on) in normal
        # text; grey them like the Show buttons so they read as unusable.
        panel.setStyleSheet(
            f"QWidget {{ background-color: {t['bg']}; color: {t['fg']}; }}"
            f"QPushButton:disabled, QToolButton:disabled "
            f"{{ color: {t['fg_hint']}; }}")
        lay = QVBoxLayout(panel)
        lay.setContentsMargins(8, 8, 8, 8)
        lay.setSpacing(6)

        head = QHBoxLayout()
        title = QLabel("<b>Scenarios</b>")
        title.setStyleSheet(f"QLabel {{ color: {t['fg_strong']}; }}")
        head.addWidget(title)
        head.addStretch(1)
        overview = QPushButton("Overview")
        overview.clicked.connect(lambda: self.tabs.setCurrentIndex(self._scenarios_tab_index))
        head.addWidget(overview)
        self._whatif_new_btn = QPushButton("New scenario…")
        self._whatif_new_btn.setToolTip(
            "Make a scenario: change copper weight, temperature, via plating "
            "or fill, then solve it alongside the base.")
        self._whatif_new_btn.clicked.connect(self._on_whatif_new)
        head.addWidget(self._whatif_new_btn)
        lay.addLayout(head)

        self._whatif_list = QListWidget()
        self._whatif_list.setSelectionMode(QAbstractItemView.SingleSelection)
        self._whatif_list.setMinimumHeight(54)
        self._whatif_list.setMaximumHeight(104)
        self._whatif_list.setContextMenuPolicy(Qt.CustomContextMenu)
        self._whatif_list.customContextMenuRequested.connect(
            self._on_whatif_context_menu)
        self._whatif_list.currentItemChanged.connect(
            lambda *_a: self._on_whatif_selection_changed())
        self._whatif_list.itemDoubleClicked.connect(
            lambda _it: self._on_whatif_edit())
        lay.addWidget(self._whatif_list)

        btns = QHBoxLayout()
        self._whatif_run_btn = QPushButton("Run")
        self._whatif_run_btn.setToolTip(
            "Solve the selected scenario. The base result is kept.")
        self._whatif_run_btn.clicked.connect(lambda: self._on_solve_requested())
        self._whatif_edit_btn = QPushButton("Edit…")
        self._whatif_edit_btn.clicked.connect(self._on_whatif_edit)
        more = ChevronToolButton()
        more.setText("More")
        more.setPopupMode(QToolButton.InstantPopup)
        more_menu = QMenu(more)
        more_menu.addAction("Properties", self._show_scenario_properties)
        more_menu.addAction("Duplicate…", self._on_whatif_duplicate)
        more_menu.addAction("Rename…", self._rename_scenario)
        more_menu.addAction("Delete", self._on_whatif_delete)
        more_menu.addSeparator()
        more_menu.addAction("Make this the base…", self._on_whatif_apply)
        more.setMenu(more_menu)
        self._whatif_more_btn = more
        for b in (self._whatif_run_btn, self._whatif_edit_btn):
            btns.addWidget(b)
        btns.addWidget(more)
        btns.addStretch(1)
        lay.addLayout(btns)
        # Punch vias / Pitch / Clear (fypa.viewer.whatif_punch).
        self._build_whatif_punch_row(lay)

        self._whatif_changes = QLabel("")
        self._whatif_changes.setWordWrap(True)
        self._whatif_changes.setMaximumHeight(100)
        self._whatif_changes.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self._whatif_changes.setStyleSheet(
            f"QLabel {{ color: {t['fg']}; background-color: {t['bg_alt']};"
            f" border: 1px solid {t['border']}; padding: 4px; }}")
        lay.addWidget(self._whatif_changes)

        # Show: Base | Scenario | Swipe | Change
        show_row = QHBoxLayout()
        show_row.addWidget(QLabel("Show"))
        self._whatif_view_group = QButtonGroup(panel)
        self._whatif_view_buttons: dict[str, QPushButton] = {}
        for key, text, tip in (
            ("base", "Base", "Return to the base design."),
            ("whatif", "Scenario", "Show this scenario on every tab."),
            ("swipe", "Swipe", "Compare the two runs in 2D on Board."),
            ("diff", "Change", "Map the change from the base design on Board."),
        ):
            b = QPushButton(text)
            b.setCheckable(True)
            b.setToolTip(plain(tip))
            b.setStyleSheet(
                f"QPushButton {{ padding: 3px 8px; border: 1px solid "
                f"{t['border']}; background-color: {t['bg_hover']}; }}"
                f"QPushButton:checked {{ background-color: {t['accent_btn']};"
                f" color: {t['fg_strong']}; font-weight: 600; }}"
                f"QPushButton:disabled {{ color: {t['fg_hint']}; }}")
            b.clicked.connect(lambda _c=False, k=key: (
                self._select_scenario(None) if k == "base" else
                self._show_scenario_board(k) if k in ("swipe", "diff") else
                self._whatif_set_view(k)))
            self._whatif_view_group.addButton(b)
            self._whatif_view_buttons[key] = b
            show_row.addWidget(b)
        show_row.addStretch(1)
        lay.addLayout(show_row)

        # Reparent the same tables when the Scenarios tab opens. Both
        # views keep the same metric, filters, sampled values and export.
        self._scenario_side_layout = lay
        self._scenario_tables = QWidget()
        lay.addWidget(self._scenario_tables, 1)
        lay = QVBoxLayout(self._scenario_tables)
        lay.setContentsMargins(0, 0, 0, 0)
        self._whatif_summary_table = FitColumnsTable(0, 5, elide_cols=(0, 1))
        self._whatif_summary_table.setHorizontalHeaderLabels(
            ["Headline", "Rail", "Base", "Scenario", "Δ"])
        self._setup_compare_table(self._whatif_summary_table)
        self._fit_table_height(self._whatif_summary_table, 6)
        lay.addWidget(self._whatif_summary_table)

        metric_row = QHBoxLayout()
        metric_row.addWidget(QLabel("Nodes by"))
        self._whatif_metric_combo = QComboBox()
        for key, label, unit, _scale, _d in W.COMPARE_METRICS:
            self._whatif_metric_combo.addItem(
                f"{label} ({unit})" if unit else label, key)
        self._whatif_metric_combo.currentIndexChanged.connect(
            lambda _i: self._refresh_whatif_compare())
        metric_row.addWidget(self._whatif_metric_combo, 1)
        self._whatif_changed_only = QCheckBox("Changed only")
        self._whatif_changed_only.setChecked(True)
        self._whatif_changed_only.toggled.connect(
            lambda _c: self._refresh_whatif_compare())
        metric_row.addWidget(self._whatif_changed_only)
        lay.addLayout(metric_row)

        self._whatif_table = FitColumnsTable(0, 5, elide_cols=(0, 1))
        self._whatif_table.setHorizontalHeaderLabels(
            ["Node", "Net", "Base", "Scenario", "Δ"])
        self._setup_compare_table(self._whatif_table)
        lay.addWidget(self._whatif_table, 1)

        self._whatif_status = QLabel("")
        self._whatif_status.setWordWrap(True)
        self._whatif_status.setStyleSheet(
            f"QLabel {{ color: {t['fg_hint']}; }}")
        lay.addWidget(self._whatif_status)
        outer_layout.addWidget(panel)
        # One panel, two homes: the Board's row (here) and the Topology
        # tab's row. Open / closed is remembered per tab; the panel moves to
        # whichever of the two is showing (see _whatif_place_panel).
        self._whatif_board_layout = outer_layout
        self._whatif_open = {"board": False, "topology": False}

        from fypa.viewer.swipe import SwipeHandle
        self._swipe = SwipeHandle(self._gl_viewer)
        self._sync_whatif_view_chip()

        # Always starts hidden when a design loads (not remembered); opened
        # only by the Scenarios button / W. Never open in editor mode.
        panel.setVisible(False)
        self._refresh_whatif_panel()

    @staticmethod
    def _setup_compare_table(table: QTableWidget) -> None:
        table.verticalHeader().setVisible(False)
        table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        table.setSelectionBehavior(QAbstractItemView.SelectRows)
        table.setWordWrap(False)
        # Column widths: FitColumnsTable (numbers fit, labels give way).
        # Before, every column fitted its contents and the LAST (Δ)
        # stretched: Δ sat far right of a wide blank, and a narrower panel
        # scrolled it off the edge.
        table.verticalHeader().setDefaultSectionSize(20)

    @staticmethod
    def _fit_table_height(table: QTableWidget, max_rows: int) -> None:
        """Make ``table`` as tall as its rows (up to ``max_rows``, then it
        scrolls) - no empty band under a short table."""
        rows = min(table.rowCount(), max_rows)
        table.setFixedHeight(
            table.horizontalHeader().sizeHint().height()
            + table.verticalHeader().defaultSectionSize() * max(rows, 1)
            + 2 * table.frameWidth() + 2)

    def _on_whatif_panel_resized(self, proposed_w: int) -> None:
        """Apply a user-dragged Scenarios panel width, clamped to the min
        width and to what the plot can give up while staying at least
        _WHATIF_PANEL_PLOT_RESERVE wide. The cap is measured from the
        plot's current width - never the row's - so the drag can only take
        space from the plot, not grow the window (see _WhatIfSidePanel)."""
        panel = getattr(self, "_whatif_panel", None)
        if not isinstance(panel, _WhatIfSidePanel):
            return
        lo = self._WHATIF_PANEL_MIN_W
        w = max(lo, int(proposed_w))
        # The plot it takes space from: the GL viewer on the Board, the
        # diagram (and part sidebar) on the Topology tab.
        plot = (getattr(self, "_topology_split", None)
                if self._whatif_context() == "topology"
                else getattr(self, "_gl_viewer", None))
        if plot is not None and plot.width() > 0:
            room = panel.width() + plot.width() - self._WHATIF_PANEL_PLOT_RESERVE
            w = min(w, max(lo, room))
        panel.set_preferred_width(w)

    def _whatif_context(self) -> str:
        """``"topology"`` while the Topology tab is showing, else
        ``"board"`` - the tab whose Scenarios panel state applies."""
        tabs = getattr(self, "tabs", None)
        if (tabs is not None
                and getattr(self, "_topology_whatif_layout", None) is not None
                and tabs.currentIndex()
                == getattr(self, "_topology_tab_index", -1)):
            return "topology"
        return "board"

    def _toggle_whatif_panel_visible(self) -> None:
        """W hotkey: same as clicking the showing tab's Scenarios button."""
        if getattr(self, "_whatif_panel", None) is None:
            return
        where = self._whatif_context()
        self._set_whatif_panel_visible(
            not self._whatif_open.get(where, False), where=where)

    def _set_whatif_panel_visible(self, visible: bool,
                                  where: str | None = None) -> None:
        """Open / close the Scenarios panel on one tab (``"board"`` or
        ``"topology"``; default the one showing) and keep the buttons in
        step. On the Board the panel is viewer-mode only, so a show request
        in editor mode is refused. On the Topology tab it shares the
        right-hand side with the part sidebar - opening it closes the
        sidebar - and opening it leaves editor mode (the scenario views swap
        the design on screen, which the editor must not edit)."""
        panel = getattr(self, "_whatif_panel", None)
        if panel is None:
            return
        where = where or self._whatif_context()
        visible = bool(visible)
        if where == "topology":
            if visible:
                close = getattr(self, "_topology_close_sidebar", None)
                if close is not None:
                    close()
                toggle = getattr(self, "_editor_toggle_btn", None)
                if toggle is not None and toggle.isChecked():
                    toggle.setChecked(False)
        else:
            visible = visible and not bool(getattr(self, "_editor_mode", False))
        self._whatif_open[where] = visible
        for attr, key in (("_whatif_btn", "board"),
                          ("_topology_whatif_btn", "topology")):
            btn = getattr(self, attr, None)
            want = bool(self._whatif_open.get(key, False))
            if btn is not None and btn.isChecked() != want:
                btn.blockSignals(True)
                btn.setChecked(want)
                btn.blockSignals(False)
        self._whatif_place_panel()

    def _whatif_place_panel(self) -> None:
        """Move the panel into the showing tab's row (Board or Topology)
        and show it there if that tab has it open. Called on every tab
        switch and on every open / close."""
        panel = getattr(self, "_whatif_panel", None)
        if panel is None:
            return
        where = self._whatif_context()
        in_tab = self.tabs.currentIndex() == getattr(self, "_scenarios_tab_index", -1)
        layout = self._scenario_detail_layout if in_tab else self._scenario_side_layout
        if layout.indexOf(self._scenario_tables) < 0:
            layout.addWidget(self._scenario_tables, 1)
            self._scenario_tables.show()
        board = getattr(self, "_whatif_board_layout", None)
        topo = getattr(self, "_topology_whatif_layout", None)
        target = topo if where == "topology" else board
        visible = bool(self._whatif_open.get(where, False))
        was_visible = panel.isVisible()
        if target is not None and target.indexOf(panel) < 0:
            # Hide explicitly before the move: a reparented widget that
            # wasn't explicitly hidden gets a deferred show from its new
            # layout, which would open it on a tab that has it closed.
            panel.hide()
            was_visible = False
            other = board if target is topo else topo
            if other is not None:
                other.removeWidget(panel)
            target.addWidget(panel)
        panel.setVisible(visible)
        if visible and not was_visible:
            self._refresh_whatif_compare()
        # Punching needs the panel open on the Board; its markers show
        # only then too.
        if not (visible and self.tabs.currentIndex() == self._heatmap_tab_index):
            self._whatif_punch_disarm()
        self._sync_whatif_punch_controls()

    def _position_whatif_banner(self) -> None:
        banner = getattr(self, "_whatif_banner", None)
        gl = getattr(self, "_gl_viewer", None)
        if banner is None or gl is None or not self._whatifs:
            return
        self._whatif_view_chip.place_banner(56, gl.width() - 56, gl.width() // 2,
                                           54 if getattr(self, "_canvas", None) else 8)

    # --- helpers -------------------------------------------------------------

    def _whatif_by_id(self, sid: str | None) -> W.WhatIfScenario | None:
        for s in getattr(self, "_whatifs", []):
            if s.id == sid:
                return s
        return None

    def _whatif_selected(self) -> W.WhatIfScenario | None:
        return self._whatif_by_id(getattr(self, "_whatif_selected_id", None))

    def _whatif_base_pair(self) -> tuple:
        """``(solution, metadata)`` of the base, whatever is on screen."""
        if getattr(self, "_whatif_base", None) is not None:
            return self._whatif_base
        return self.solution, self.metadata

    def _whatif_base_is_solved(self) -> bool:
        sol, meta = self._whatif_base_pair()
        if sol is None or not meta:
            return False
        return not bool(getattr(sol, "solver_info", {}).get("stub"))

    def _whatif_compute_base_fp(self, *, legacy_default=False) -> str | None:
        """Fingerprint of the base the current result was solved from.

        Uses the settings the metadata records (not the live form), so the
        same base gives the same fingerprint after a save / reopen."""
        _sol, meta = self._whatif_base_pair()
        if not meta:
            return None
        from fypa.altium.annotations import DEFAULT_AUTO_SERIES_MAX_OHM
        from fypa.altium.loader import SolveSettings
        proj = getattr(self, "_project", None)
        # The worker uses the same default before and after the first Save.
        # Older results fingerprinted that limit as None before a project existed.
        limit = getattr(proj, "auto_series_max_ohm", DEFAULT_AUTO_SERIES_MAX_OHM)
        if legacy_default and limit == DEFAULT_AUTO_SERIES_MAX_OHM:
            limit = None
        extra = {
            "prjpcb": str(meta.get("prjpcb_path") or ""),
            "pcbdoc": str(meta.get("pcbdoc_path") or ""),
            "editor_directives": [d.to_dict() for d in (
                getattr(proj, "editor_directives", None) or [])],
            "copper_names": [c.to_dict() for c in (
                getattr(proj, "copper_names", None) or [])],
            "no_auto_bridge": sorted(
                str(d).upper() for d in (
                    getattr(proj, "no_auto_bridge", None) or [])),
            "pdn_json": str(getattr(proj, "pdn_json", "") or ""),
            "pdn_corner": str(getattr(proj, "pdn_corner", "typ") or "typ"),
            "auto_series": limit,
            "variant": getattr(proj, "variant", None),
        }
        return W.base_fingerprint(
            SolveSettings.from_metadata(meta),
            meta.get("stackup_overrides") or {}, extra)

    def _whatif_results_dir(self) -> Path:
        path = getattr(self, "_project_path", None)
        if path is not None:
            p = Path(path)
            return p.with_name(p.stem + "_whatifs")
        cache = self._project_cache_dir_str()
        if cache:
            return Path(cache) / "whatifs"
        global _temp_results
        if _temp_results is None:
            import tempfile
            _temp_results = Path(tempfile.mkdtemp(prefix="fypa_whatifs-"))
        return _temp_results

    def _whatif_mark_unsaved(self) -> None:
        # Cosmetic for the solve (so no Solve prompt) but an unsaved change.
        self._display_dirty = True

    # --- base changes / project load ------------------------------------------

    def _whatif_drop_view_state(self) -> None:
        """Forget any swapped-in scenario without re-rendering - called at the
        start of a base result swap, which re-renders itself."""
        self._init_whatif_state()
        base = self._whatif_base
        if base is not None:
            self.solution, self.metadata = base
        self._whatif_base = None
        self._board_reference = None
        self._whatif_diff = None
        self._whatif_diff_live = None
        self._scenario_mesh = None
        self._whatif_view = "base"
        banner = getattr(self, "_whatif_banner", None)
        if banner is not None:
            banner.hide()
        if getattr(self, "_whatif_view_chip", None) is not None:
            self._sync_whatif_view_chip()

    def _whatif_after_base_solve(self, *, project=None,
                                 is_import: bool = False) -> None:
        """A new base result landed: reload the scenarios when a project file
        was opened, drop them on an import of another design, and re-check
        which ones are out of date."""
        self._init_whatif_state()
        self._board_reference = None
        if project is not None or is_import:
            self._unreadable_scenario_results.clear()
            self._whatif_deleted.clear()
            self._whatif_punch_history = {}
        if project is not None:
            self._whatifs = [
                W.WhatIfScenario.from_dict(d)
                for d in (getattr(project, "what_ifs", None) or [])
                if isinstance(d, dict)]
            self._whatif_selected_id = None
            self._whatif_loaded = None
        elif is_import:
            self._whatifs = []
            self._whatif_selected_id = None
            self._whatif_loaded = None
        self._whatif_rows_cache = {}
        self._whatif_base_fp = self._whatif_compute_base_fp()
        if project and self._whatifs:
            old = self._whatif_compute_base_fp(legacy_default=True)
            for s in self._whatifs:
                if old and s.base_fingerprint == old:
                    s.base_fingerprint = self._whatif_base_fp
        self._refresh_whatif_panel()

    def _whatifs_for_save(self, target_fypa: Path) -> list[dict]:
        """Scenario dicts for the ``.fypa``, copying each result pickle into
        ``<stem>_whatifs/`` beside it first (so the folder stays portable).
        Runs on the save worker thread: file work only."""
        import shutil
        out: list[dict] = []
        dest_dir = target_fypa.with_name(target_fypa.stem + "_whatifs")
        from fypa.cli import _CACHE_DIR
        from fypa.safe_paths import is_inside
        own_folders = [target_fypa.parent, _CACHE_DIR, self._whatif_results_dir()]
        if getattr(self, "_project_path", None):
            own_folders.append(Path(self._project_path).parent)
        for s in list(getattr(self, "_whatifs", [])):
            d = s.to_dict()
            src = s.result_pickle
            if src and not is_inside(src, *own_folders):
                # The project file can name any file on this PC. Only FYPA's
                # own results are copied into a folder that may be shared.
                _log.warning("Not copying scenario result %s: it is outside "
                             "the project folder and FYPA's cache", src)
                d["result_pickle"] = None
                out.append(d)
                continue
            if src and Path(src).exists():
                dest = dest_dir / f"{s.id}.pkl"
                try:
                    if Path(src).resolve() != dest.resolve():
                        dest_dir.mkdir(parents=True, exist_ok=True)
                        shutil.copyfile(src, dest)
                    d["result_pickle"] = str(dest)
                except OSError:
                    _log.warning("Couldn't copy scenario result %s", src,
                                 exc_info=True)
            out.append(d)
        return out

    def _whatif_drop_deleted_results(self, fypa: Path) -> None:
        """After a save: remove the results of the scenarios deleted since."""
        folder = fypa.with_name(fypa.stem + "_whatifs")
        kept = {s.id for s in self._whatifs}
        for scenario_id in self._whatif_deleted - kept:
            try:
                (folder / f"{scenario_id}.pkl").unlink(missing_ok=True)
            except OSError:
                _log.warning("Couldn't remove the result of a deleted scenario",
                             exc_info=True)
        self._whatif_deleted.clear()

    def _whatif_adopt_saved_paths(self, saved: list[dict]) -> None:
        by_id = {d.get("id"): d for d in saved}
        for s in getattr(self, "_whatifs", []):
            d = by_id.get(s.id)
            if d and d.get("result_pickle"):
                s.result_pickle = d["result_pickle"]

    def _whatif_ensure_base(self, *, keep_selection=False) -> None:
        """Base-only operations leave scenario editing unless working on its behalf."""
        if not keep_selection and getattr(self, "_whatif_selected_id", None):
            self._select_scenario(None)
            return
        if getattr(self, "_whatif_view", "base") != "base":
            self._whatif_set_view("base")

    # --- list / buttons -------------------------------------------------------

    def _refresh_whatif_panel(self) -> None:
        lst = getattr(self, "_whatif_list", None)
        if lst is None:
            return
        t = _T()
        lst.blockSignals(True)
        lst.clear()
        sel_row = 0
        lst.addItem(QListWidgetItem("Base design"))
        for i, s in enumerate(self._whatifs, start=1):
            badge = self._scenario_status(s)
            color = {"Running…": "accent", "Failed": "err", "Solved": "ok",
                     "Out of date": "warn_fg"}.get(badge, "fg_hint")
            item = QListWidgetItem(f"{s.name}    ·    {badge}")
            item.setData(Qt.UserRole, s.id)
            item.setForeground(_qcolor(t[color]))
            item.setToolTip(plain("\n".join(self._scenario_changes(s)) or "No changes"))
            lst.addItem(item)
            if s.id == self._whatif_selected_id:
                sel_row = i
        lst.setCurrentRow(sel_row)
        lst.blockSignals(False)
        s = self._whatif_selected()
        busy = self._whatif_running_id is not None
        self._whatif_new_btn.setEnabled(not busy and (
            self._whatif_base_is_solved() or self._has_design_to_solve()))
        self._whatif_run_btn.setEnabled(s is not None and not busy and self._has_design_to_solve())
        self._whatif_run_btn.setText("Run Scenario")
        self._whatif_edit_btn.setEnabled(s is not None and not busy)
        self._whatif_more_btn.setEnabled(s is not None and not busy)
        if s is None:
            self._whatif_changes.setToolTip("")
            self._whatif_changes.setText(
                f"<span style='color:{t['fg_hint']};'>Base design"
                "</span>")
        else:
            lines = W.describe_changes(
                s, self._solve_settings,
                (self._whatif_base_pair()[1] or {}).get("stackup"))
            parts = [_esc(x) for x in lines] or ["(no changes)"]
            text = "<br>".join(parts)
            if s.notes:
                text = (f"<i style='color:{t['fg_label']};'>"
                        f"{_esc(s.notes)}</i><br>" + text)
            if s.status == W.STATUS_FAILED and s.error:
                text += (f"<br><span style='color:{t['err']};'>Failed: "
                         f"{_esc(s.error.splitlines()[0])}</span>")
            elif s.is_stale(self._whatif_base_fp):
                text += (f"<br><span style='color:{t['warn_fg']};'>Out of "
                         "date: the base changed since this ran. Run it "
                         "again to compare against the current base.</span>")
            self._whatif_changes.setText(text)
            self._whatif_changes.setToolTip(text)
        has_result = s is not None and self._whatif_has_result(s)
        comparable = self._scenario_comparable(s)
        for key, b in self._whatif_view_buttons.items():
            enabled = has_result if key == "whatif" else comparable
            b.setEnabled(key == "base" or (enabled and not busy))
            b.blockSignals(True)
            b.setChecked(key == self._whatif_view)
            b.blockSignals(False)
        ref = self._board_reference_scenario()
        against = ref.name if ref else "Base design"
        self._whatif_view_buttons["swipe"].setToolTip(plain(f"Compare with {against} in 2D on Board."))
        self._whatif_view_buttons["diff"].setToolTip(plain(f"Map the change from {against} on Board."))
        self._sync_whatif_punch_controls()
        self._update_whatif_banner()
        self._sync_scenario_properties()
        self._refresh_whatif_compare()
        self._refresh_solve_button()
        # Source placement and net bridging change the shared circuit.
        for attr in ("_sources_sinks_tab_index", "_bridges_tab_index"):
            idx = getattr(self, attr, -1)
            if idx >= 0 and (page := self.tabs.widget(idx)) is not None:
                page.setEnabled(s is None)
                page.setToolTip("Choose Base design to edit the circuit." if s else "")

    def _whatif_has_result(self, s: W.WhatIfScenario) -> bool:
        if s.status != W.STATUS_OK:
            return False
        if any(entry is not None and entry[0] == s.id
               for entry in (self._whatif_loaded, self._board_reference)):
            return True
        return (s.id not in self._unreadable_scenario_results
                and bool(s.result_pickle) and Path(s.result_pickle).is_file())

    def _on_whatif_selection_changed(self) -> None:
        item = self._whatif_list.currentItem()
        sid = item.data(Qt.UserRole) if item is not None else None
        if sid == self._whatif_selected_id:
            return
        self._select_scenario(sid)

    def _on_whatif_context_menu(self, pos) -> None:
        item = self._whatif_list.itemAt(pos)
        if item is None:
            return
        self._whatif_list.setCurrentItem(item)
        if not self._whatif_selected():
            return
        menu = QMenu(self)
        menu.addAction("Run Scenario", lambda: self._on_solve_requested())
        menu.addAction("Edit…", self._on_whatif_edit)
        menu.addAction("Duplicate…", self._on_whatif_duplicate)
        menu.addAction("Delete", self._on_whatif_delete)
        menu.addSeparator()
        menu.addAction("Make this the base…", self._on_whatif_apply)
        menu.exec(self._whatif_list.viewport().mapToGlobal(pos))

    def _whatif_edit_dialog(self, scenario: W.WhatIfScenario, *, inline=False) -> WhatIfDialog:
        _sol, meta = self._whatif_base_pair()
        return WhatIfDialog(
            self, scenario, self._solve_settings,
            list((meta or {}).get("stackup") or []),
            [s.name for s in self._whatifs], inline=inline)

    def _on_whatif_new(self) -> None:
        name = self._ask_scenario_name("New scenario", W.unique_name([s.name for s in self._whatifs]))
        if not name:
            return
        scen = W.WhatIfScenario(name=name)
        self._whatifs.append(scen)
        self._whatif_mark_unsaved()
        self._select_scenario(scen.id)
        self._show_scenario_properties()

    def _on_whatif_edit(self) -> None:
        s = self._whatif_selected()
        if s is None:
            return
        dlg = self._whatif_edit_dialog(s)
        if dlg.exec() != QDialog.Accepted:
            return
        self._scenario_inputs_changed(dlg)
        if dlg.run_requested:
            QTimer.singleShot(0, self._on_solve_requested)

    def _on_whatif_duplicate(self) -> None:
        s = self._whatif_selected()
        if s is None:
            return
        name = self._ask_scenario_name("Duplicate scenario", W.unique_name(
            [x.name for x in self._whatifs], stem=f"{s.name} copy"))
        if not name:
            return
        copy = s.copy_as(name)
        self._whatifs.append(copy)
        self._whatif_mark_unsaved()
        self._select_scenario(copy.id)

    def _on_whatif_delete(self) -> None:
        s = self._whatif_selected()
        if s is None:
            return
        if QMessageBox.question(
                self, "Delete scenario",
                plain(f"Delete the scenario “{s.name}” and its result?"),
        ) != QMessageBox.Yes:
            return
        if self._whatif_view != "base":
            self._whatif_set_view("base")
        self._whatifs = [x for x in self._whatifs if x.id != s.id]
        if self._whatif_loaded and self._whatif_loaded[0] == s.id:
            self._whatif_loaded = None
        # The result file is removed only if it is our own scratch copy; a
        # copy saved beside a .fypa is left for the next Save to drop.
        self._whatif_deleted.add(s.id)
        try:
            if s.result_pickle and Path(s.result_pickle).parent == (
                    self._whatif_results_dir()) and getattr(
                    self, "_project_path", None) is None:
                Path(s.result_pickle).unlink(missing_ok=True)
        except OSError:
            pass
        self._whatif_selected_id = None
        self._whatif_rows_cache.pop((s.id, "rows"), None)
        getattr(self, "_whatif_punch_history", {}).pop(s.id, None)
        self._whatif_mark_unsaved()
        self._refresh_whatif_panel()

    def _on_whatif_apply(self) -> None:
        """Make the selected scenario the base: copy its changes into the
        Properties tab's Base properties, then either adopt its result as the
        base result (when it is current - no re-solve) or re-solve."""
        s = self._whatif_selected()
        if s is None:
            return
        if s.added_vias:
            # The base is the board as designed; a punched via only exists
            # in the scenario until it is added in the layout tool.
            QMessageBox.information(
                self, "Make this the base",
                plain(f"“{s.name}” adds {len(s.added_vias)} via(s) that aren't on "
                "the board, so it can't become the base. Add them to the "
                "layout and re-import, or duplicate the scenario and clear "
                "its vias to make the rest of its changes the base."))
            return
        fresh = self._scenario_status(s) == "Solved"
        how = ("Its result becomes the base result (no re-solve)."
               if fresh else
               "The design is then re-solved with them.")
        if QMessageBox.question(
                self, "Make this the base",
                plain(f"Make “{s.name}” the base?\n\nIts changes are "
                f"copied into the Properties tab's Base properties. {how}\n\n"
                "The current base result is replaced."),
        ) != QMessageBox.Yes:
            return
        self._select_scenario(None)
        new_settings = W.scenario_settings(self._solve_settings, s)
        fmt = self._fmt_settings_value
        for key, value in s.settings_overrides.items():
            edit = getattr(self, f"settings_edit_{key}", None)
            if edit is not None:
                edit.setText(fmt(value))
            elif key == "conductive_fill_mode":
                combo = getattr(self, "_fill_mode_combo", None)
                if combo is not None:
                    idx = combo.findData(value)
                    if idx >= 0:
                        combo.setCurrentIndex(idx)
            else:
                chk = {
                    "electrothermal": "_settings_electrothermal_check",
                    "thermal_spreading": "_settings_thermal_spreading_check",
                }.get(key)
                box = getattr(self, chk, None) if chk else None
                if box is not None:
                    box.setChecked(bool(value))
        for lid, mm in s.stackup_thickness_mm.items():
            entry = getattr(self, "_stackup_thickness_edits", {}).get(lid)
            if entry is not None:
                entry[0].setText(fmt(mm * 1000.0))
        for lid, rho in s.layer_resistivity.items():
            edit = getattr(self, "_stackup_resistivity_edits", {}).get(lid)
            if edit is not None:
                edit.setText(fmt(rho))
        self._on_settings_field_changed()
        pair = self._whatif_load(s) if fresh else None
        if pair is not None:
            # Same design, directives and mesh as the base, so the scenario's
            # result IS the base result for these properties.
            new_settings.apply_to_modules()
            self._apply_solve_result(
                pair[0], pair[1], getattr(self, "_loaded_project", None),
                new_settings, self._via_current_warn_a,
                self._display_percentile_high,
                mark_solved_since_save=True,
                status_done=f"“{s.name}” is now the base.")
            self.statusBar().showMessage(
                f"“{s.name}” is now the base.", 5000)
        else:
            self._on_resolve_clicked()

    # --- running --------------------------------------------------------------

    def _on_whatif_run(self) -> None:
        s = self._whatif_selected()
        if s is None or self._whatif_running_id is not None:
            return
        if not self._scenario_form_valid():
            return
        if not s.has_changes():
            QMessageBox.information(
                self, "Nothing to run",
                plain(f"“{s.name}” doesn't change anything yet. Edit it to change "
                "a value, or add vias with Punch vias."))
            return
        if getattr(self, "_solve_worker", None) is not None:
            QMessageBox.information(
                self, "Solver busy", "Another solve is running - wait for "
                "it to finish.")
            return
        if self._scenario_status(None) != "Solved":
            # Reuse the ordinary setup checks, progress and cancellation.
            # Continue only after this particular base worker succeeded.
            self._whatif_ensure_base(keep_selection=True)
            if not self._whatif_base_is_solved() and not self._awaiting_first_solve:
                self._mark_awaiting_first_solve()
            self._scenario_after_base = s.id
            self._on_resolve_clicked()
            if getattr(self, "_solve_worker", None) is None:
                self._scenario_after_base = None
            return
        self._whatif_ensure_base(keep_selection=True)
        meta = self.metadata or {}
        prjpcb = meta.get("prjpcb_path")
        if not prjpcb or not Path(prjpcb).exists():
            QMessageBox.warning(
                self, "Can't run scenario",
                "This result isn't linked to an Altium, KiCad or Allegro project on disk, so "
                "the design can't be re-solved.")
            return
        settings = W.scenario_settings(self._solve_settings, s)
        design_thk: dict[int, float] = {}
        for row in meta.get("stackup") or []:
            try:
                lid = int(row.get("layer_id"))
            except (TypeError, ValueError):
                continue
            val = row.get("extracted_copper_thickness_mm")
            if val is None:
                val = row.get("copper_thickness_mm")
            if val is not None:
                design_thk[lid] = float(val)
        base_overrides = {int(k): float(v) for k, v in (
            meta.get("stackup_overrides") or {}).items()}
        stack = W.scenario_stackup_overrides(base_overrides, s, design_thk)
        proj = getattr(self, "_project", None)
        editor_directives = list(getattr(proj, "editor_directives", None)
                                 or [])
        copper_names = list(getattr(proj, "copper_names", None) or [])
        adaptive = (getattr(self, "_adaptive_gain_check", None) is not None
                    and self._adaptive_gain_check.isEnabled()
                    and self._adaptive_gain_check.isChecked())
        pcbdoc = meta.get("pcbdoc_path")
        fp = self._whatif_base_fp or self._whatif_compute_base_fp()
        settings.apply_to_modules()
        self._whatif_running_id = s.id
        self._refresh_whatif_panel()
        sid = s.id
        self._start_solve_worker(
            Path(prjpcb), settings,
            self._via_current_warn_a, self._display_percentile_high,
            stackup_overrides=stack,
            pcbdoc_selector=str(pcbdoc) if pcbdoc else None,
            use_design_cache=True,
            editor_directives=editor_directives,
            copper_names=copper_names,
            loaded_project=getattr(self, "_loaded_project", None),
            is_resolve=True,
            adaptive_regulator_gain=adaptive,
            dialog_title="Running scenario",
            dialog_text=(f"Solving scenario “{s.name}”…\n"
                         "The base result is kept."),
            # Same width as the Solve pop-up (see _on_resolve_clicked), so
            # the per-stage status lines aren't cut off.
            dialog_width_scale=3.199392,
            dialog_width_text=RESOLVE_DIALOG_TEXT,
            on_finished=lambda sol, md, _loaded: self._on_whatif_finished(
                sid, fp, sol, md),
            on_failed=lambda msg: self._on_whatif_failed(sid, msg),
            on_cancelled=lambda: self._on_whatif_cancelled(sid),
            write_solve_cache=False,
            added_vias=list(s.added_vias),
            via_clearance_mm=s.via_clearance_mm,
        )
        # _start_solve_worker may refuse (another solve running).
        if getattr(self, "_solve_worker", None) is None:
            self._whatif_running_id = None
            self._solve_settings.apply_to_modules()
            self._refresh_whatif_panel()

    def _whatif_after_worker(self, fn, tries: int = 200) -> None:
        """Run ``fn`` once no solve worker is attached (polls every 50 ms,
        up to ~10 s)."""
        if getattr(self, "_solve_worker", None) is None:
            fn()
        elif tries > 0:
            QTimer.singleShot(
                50, self, lambda: self._whatif_after_worker(fn, tries - 1))

    def _whatif_restore_base_modules(self) -> None:
        # The scenario pushed its physics into the module globals; put the
        # base's back so nothing downstream reads the scenario's values.
        try:
            self._solve_settings.apply_to_modules()
        except Exception:
            _log.warning("Couldn't restore base solve settings",
                         exc_info=True)

    def _on_whatif_finished(self, sid: str, fp, solution, metadata) -> None:
        self._whatif_running_id = None
        self._whatif_restore_base_modules()
        s = self._whatif_by_id(sid)
        if s is None:
            return
        if bool(getattr(solution, "solver_info", {}).get("stub")):
            self._on_whatif_failed(
                sid, "The scenario solve produced no result (meshing failed "
                "or no closed rail).")
            return
        target = self._whatif_results_dir() / f"{s.id}.pkl"
        from fypa.cli import save_solution_file
        from fypa.viewer.save_progress import run_save_with_progress
        _, err = run_save_with_progress(
            self, "Saving scenario result",
            lambda status: save_solution_file(target, solution, metadata,
                                              status=status))
        if err is not None:
            _log.error("Couldn't save scenario result %s: %s", target, err)
            QMessageBox.warning(
                self, "Scenario result not saved",
                plain(f"The scenario solved but its result couldn't be written to "
                f"{target}:\n\n{err}\n\nIt is shown for this session only."))
            s.result_pickle = None
        else:
            s.result_pickle = str(target)
        self._unreadable_scenario_results.discard(s.id)
        s.status = W.STATUS_OK
        s.error = ""
        s.base_fingerprint = fp
        s.run_at = W.now()
        self._whatif_loaded = (s.id, solution, metadata)
        self._whatif_rows_cache.pop((s.id, "rows"), None)
        try:
            rows = self._whatif_node_rows_for(solution, metadata)
            s.summary = W.summarise(rows, solution)
            self._whatif_rows_cache[(s.id, "rows")] = (self._scenario_base_rows(), rows)
        except Exception:
            _log.warning("Scenario summary failed", exc_info=True)
            s.summary = {}
        self._whatif_mark_unsaved()
        self._whatif_selected_id = s.id
        self._refresh_whatif_panel()
        # The finishing worker is only released on QThread.finished, a beat
        # after this slot. Show the selected scenario once it has gone.
        self._whatif_after_worker(lambda: self._whatif_set_view("whatif")
                                  if self._whatif_selected() is s else None)
        self.statusBar().showMessage(f"Scenario “{s.name}” solved.",
                                     5000)

    def _on_whatif_failed(self, sid: str, message: str) -> None:
        self._whatif_running_id = None
        self._whatif_restore_base_modules()
        s = self._whatif_by_id(sid)
        if s is not None:
            s.status = W.STATUS_FAILED
            s.error = message or "Solve failed"
            self._whatif_mark_unsaved()
        self._refresh_whatif_panel()
        first = (message or "Solve failed").splitlines()[0]
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Critical)
        box.setWindowTitle("Scenario failed")
        box.setText(plain(f"The scenario couldn't be solved: {first}"))
        if message and message != first:
            box.setDetailedText(message)
        box.exec()

    def _on_whatif_cancelled(self, sid: str) -> None:
        from fypa.viewer.solve_worker import _abort_solve_worker
        _abort_solve_worker(self)
        self._whatif_running_id = None
        self._whatif_restore_base_modules()
        self._refresh_whatif_panel()
        self._whatif_after_worker(lambda: self._select_scenario(sid)
                                  if self._whatif_selected_id == sid else None)
        self.statusBar().showMessage("Scenario cancelled. Previous results kept.", 5000)

    # --- loading results ---------------------------------------------------

    def _whatif_load(self, s: W.WhatIfScenario) -> tuple | None:
        """Load a scenario into the active slot, keeping Board's reference separate."""
        pair = self._whatif_read_result(s)
        if pair and s is not self._board_reference_scenario():
            self._whatif_loaded = (s.id, *pair)
        return pair

    def _whatif_read_result(self, s: W.WhatIfScenario) -> tuple | None:
        """Read a result without evicting either side of the Board comparison."""
        for entry in (self._whatif_loaded, self._board_reference):
            if entry is not None and entry[0] == s.id:
                return entry[1:]
        if not s.result_pickle or not Path(s.result_pickle).exists():
            return None
        from fypa.cli import _load_solution_pickle
        QApplication.setOverrideCursor(Qt.WaitCursor)
        try:
            sol, meta = _load_solution_pickle(Path(s.result_pickle))
        except Exception as e:
            self._unreadable_scenario_results.add(s.id)
            _log.error("Couldn't load scenario result %s: %s",
                       s.result_pickle, e)
            return None
        finally:
            QApplication.restoreOverrideCursor()
        return sol, meta

    # --- view switching -----------------------------------------------------

    def _whatif_set_view(self, view: str, *, force: bool = False) -> None:
        """Keep every tab on the active solve. Only Board has comparison modes."""
        self._init_whatif_state()
        s = self._whatif_selected()
        if view == "whatif" and (not s or not self._whatif_has_result(s)):
            view = "base"
        elif view in ("swipe", "diff") and not self._scenario_comparable(s):
            view = "base"
        if view == self._whatif_view and not force:
            self._refresh_whatif_panel()
            if view == "base" and getattr(self, "_canvas", None):
                self._render()
                self._sync_placeholder_tabs()
            return
        pair = None
        if view != "base":
            if getattr(self, "_solve_worker", None) is not None:
                return
            self._whatif_punch_disarm()
            pair = self._whatif_load(s)
            if pair is None:
                self.statusBar().showMessage("Could not open this result. Run Scenario again.", 6000)
                view = "base"
        if view in ("swipe", "diff"):
            from fypa.viewer.scenario_mesh import comparable_layers
            if not comparable_layers(self._board_reference_pair(), pair):
                self.statusBar().showMessage(
                    "The runs have different board layers. Showing the scenario alone.", 8000)
                self._board_reference = None
                view = "whatif"
            else:
                self._clear_roi_value_map()
                if view == "swipe":
                    self.view_3d_box.setChecked(False)
                if not self._scenario_field_supported(self.mode_combo.currentText(), pair):
                    from PySide6.QtCore import QSignalBlocker
                    with QSignalBlocker(self.mode_combo):
                        self.mode_combo.setCurrentText("Voltage Drop")
        previous = self.solution
        if view == "base":
            self._board_reference = None
        self.solution, self.metadata = self._whatif_base_pair()
        self._whatif_base = None
        self._whatif_diff = self._whatif_diff_live = None
        self._scenario_mesh = None
        if pair is not None:
            self._whatif_base = (self.solution, self.metadata)
            self.solution, self.metadata = pair
        if view in ("swipe", "diff"):
            from fypa.viewer.scenario_mesh import ReferenceMesh
            self._scenario_mesh = ReferenceMesh(self, self._board_reference_pair())
            if view == "diff":
                self._whatif_diff = {"id": s.id, "solution": pair[0], "metadata": pair[1]}
        self._whatif_view = view
        if previous is not self.solution:
            self._whatif_refresh_derived()
        else:
            self._render()
        self._refresh_whatif_panel()

    def _scenario_field_supported(self, mode, pair):
        if mode == "Temperature":
            from fypa.viewer.display import has_temperature_field
            return has_temperature_field(pair[0]) and has_temperature_field(self._board_reference_pair()[0])
        return mode in _DIFF_MODES

    def _whatif_refresh_derived(self) -> None:
        """Re-point every solution-derived view at ``self.solution`` /
        ``self.metadata`` (the subset of _apply_solve_result that doesn't
        touch the project, settings or editor state)."""
        QApplication.setOverrideCursor(Qt.WaitCursor)
        try:
            self._init_solution_indices()
            self._clear_solution_derived_caches()
            self._rebuild_layer_rail_lists(preserve_visibility=True)
            if getattr(self, "properties_browser", None) is not None:
                self._refresh_properties_html()
            if getattr(self, "_topology_view", None) is not None:
                self._topology_populated = False
            for flag in ("_nodes_table_populated", "_vias_table_populated",
                         "_bridges_table_populated", "_caps_table_populated",
                         "_impedance_populated", "_fixes_populated"):
                setattr(self, flag, False)
            try:
                self._invalidate_caps_cache(repopulate=False, heavy=True)
            except Exception:
                pass
            self._caps_shapes_cache = None
            self._sync_placeholder_tabs()
            self._update_bridges_tab_title()
            # Tab-title warning counts: deferred like after a solve (the via
            # rows take seconds on a big board).
            QTimer.singleShot(0, self._init_nodes_warn_count)
            QTimer.singleShot(0, self._init_vias_warn_count)
        finally:
            QApplication.restoreOverrideCursor()
        self._render()
        idx = self.tabs.currentIndex()
        if idx != getattr(self, "_heatmap_tab_index", 0):
            if idx == getattr(self, "_topology_tab_index", -1):
                self._populate_topology()
            self._on_tabs_current_changed(idx)
        self._update_whatif_banner()

    def _sync_whatif_view_chip(self) -> None:
        """Persistent design selector, including scenarios awaiting a run."""
        chip = getattr(self, "_whatif_view_chip", None)
        if chip is None:
            from fypa.viewer.whatif_chip import ScenarioIndicator
            chip = ScenarioIndicator(self.menuBar(), self._gl_viewer)
            self._whatif_view_chip = chip
            self._whatif_banner = chip.banner
            chip.menu.aboutToShow.connect(lambda: chip.fill_menu(
                self._whatifs, self._whatif_selected(), self._scenario_status))
            chip.menu.triggered.connect(lambda action: self._select_scenario(action.data()))
            chip.base_button.clicked.connect(lambda: self._select_scenario(None))
            chip.swap_button.clicked.connect(self._swap_board_comparison)
        s = self._whatif_selected()
        view = self._whatif_view
        ref = self._board_reference_scenario() if view in ("swipe", "diff") else None
        pending = ""
        status = self._scenario_status(s) if s else ""
        if s and view == "base":
            if getattr(self, "_whatif_punch_armed", False):
                pending = "Editing vias on base"
            elif status == "Solved":
                pending = "Base preview"
            else:
                pending = status + " · Run Scenario (F5)"
        chip.set_result(bool(self._whatifs), s.name if s else None, on_board=True,
                        reference=ref.name if ref else None,
                        change=view == "diff", swipe=view == "swipe", pending=pending,
                        stale=status == "Out of date" and view != "base")
        if view == "swipe" and s and hasattr(self, "_swipe"):
            self._swipe.set_runs(ref.name if ref else "Base design", s.name)
        positioner = getattr(self, "_global_focus_positioner", None)
        if positioner is not None:
            positioner.schedule()
        else:
            self._position_whatif_view_chip()

    def _position_whatif_view_chip(self, anchor=None) -> None:
        """Just left of the Global Focus chip (or of the mode button)."""
        chip = getattr(self, "_whatif_view_chip", None)
        if chip is None or chip.isHidden():
            return
        try:
            mb = self.menuBar()
            chip.adjustSize()
            h = min(chip.sizeHint().height(), max(1, mb.height() - 2))
            w = chip.sizeHint().width()
            chip.resize(w, h)
            if anchor is not None and not anchor.isHidden():
                x = anchor.x() - w - 10
            else:
                from fypa.viewer.global_focus import menu_bar_chip_right_edge
                x = menu_bar_chip_right_edge(mb) - w
            x = max(0, min(x, mb.width() - w - 4))
            from fypa.viewer.global_focus import menu_bar_chip_y
            chip.move(x, menu_bar_chip_y(mb, h))
            chip.raise_()
        except RuntimeError:  # a widget went away mid-rebuild
            pass

    def _update_whatif_banner(self) -> None:
        self._sync_whatif_view_chip()
        self._position_whatif_banner()

    def _whatif_begin_render(self, mode: str) -> dict | None:
        if self._whatif_view in ("swipe", "diff") and (
                not self._scenario_field_supported(mode, (self.solution, self.metadata))
                or (self._whatif_view == "swipe" and self.view_3d_box.isChecked())):
            self._whatif_view = "whatif"
            self._scenario_mesh = None
            self._whatif_diff = None
            self._whatif_view_buttons["whatif"].setChecked(True)
        self._swipe.show_split(False)
        self._whatif_diff_live = self._whatif_diff
        return self._whatif_diff_live

    def _whatif_diff_cmap(self, mode: str) -> str:
        # Red always means "worse": for voltages a fall is worse.
        return "RdBu" if mode in _HIGHER_IS_BETTER_MODES else "RdBu_r"

    @staticmethod
    def _whatif_half_cmap(name: str, half: str) -> str:
        """Name of one half of a diverging colormap, registered on first
        use: ``"low"`` runs from the low end to the white centre, ``"high"``
        from the centre to the high end. Used when every change has the
        same sign, so 0 (white) sits at one end of the key."""
        import matplotlib
        reg_name = f"fypa_{name}_{half}"
        if reg_name not in matplotlib.colormaps:
            from matplotlib.colors import LinearSegmentedColormap
            base = matplotlib.colormaps[name]
            span = (np.linspace(0.0, 0.5, 256) if half == "low"
                    else np.linspace(0.5, 1.0, 256))
            matplotlib.colormaps.register(
                LinearSegmentedColormap.from_list(reg_name, base(span), N=256),
                name=reg_name)
        return reg_name

    # --- comparison table ---------------------------------------------------

    def _whatif_node_rows_for(self, solution, metadata) -> list[dict]:
        from fypa.solution_sampling import SolutionSampler, compute_node_rows
        _names, rail_to_members = self._compute_rail_groups(metadata)
        rows = compute_node_rows(SolutionSampler(solution, metadata),
                                 rail_to_members)
        net_to_rail = {n: rail for rail, members in rail_to_members.items()
                       for n in members}
        for r in rows:
            r["rail"] = net_to_rail.get(r.get("net"))
        return rows

    def _whatif_rows(self, s: W.WhatIfScenario) -> tuple | None:
        key = (s.id, "rows")
        cached = self._whatif_rows_cache.get(key)
        if cached is not None:
            return cached
        pair = self._whatif_load(s)
        if pair is None:
            return None
        base_rows = self._scenario_base_rows()
        scen_rows = self._whatif_node_rows_for(*pair)
        out = (base_rows, scen_rows)
        self._whatif_rows_cache[key] = out
        return out

    def _refresh_whatif_compare(self) -> None:
        table = getattr(self, "_whatif_table", None)
        if table is None:
            return
        t = _T()
        self._refresh_scenario_overview()
        s = self._whatif_selected()
        summ = self._whatif_summary_table
        table.setRowCount(0)
        summ.setRowCount(0)
        self._fit_table_height(summ, 6)
        status = ""
        if s is None or s.status != W.STATUS_OK or not self._whatif_base_is_solved():
            if s is not None and s.status == W.STATUS_NOT_RUN:
                status = "Run the scenario to compare it with the base."
            self._whatif_status.setText(plain(status))
            return
        if not self._scenario_comparable(s):
            self._whatif_status.setText(plain(self._scenario_status(s) + " · Run Scenario to compare."))
            return
        if (not self._scenario_tables.isVisible()
                and self.tabs.currentIndex() != getattr(self, "_scenarios_tab_index", -1)):
            # Comparing samples every node; skip while nobody can see it.
            return
        try:
            rows = self._whatif_rows(s)
        except Exception:
            _log.warning("Scenario comparison failed", exc_info=True)
            rows = None
        if rows is None:
            self._whatif_status.setText(
                "The result file for this scenario is missing - press Run.")
            return
        base_rows, scen_rows = rows
        base_sol, _bm = self._whatif_base_pair()
        focus_nets = self._global_focus_nets()
        if focus_nets is not None:
            # Global Focus: the focused rail's nodes, and headline numbers
            # worked out from those alone. Copper loss and temperature rise
            # are whole-board figures, so they drop out of the summary.
            base_rows = self._scenario_focus_rows(base_rows)
            scen_rows = self._scenario_focus_rows(scen_rows)
            base_summary = W.summarise(base_rows)
            scen_summary = W.summarise(scen_rows)
        else:
            base_summary = self._whatif_rows_cache.get(
                ("__base_summary__", id(base_sol))) or {}
            # The stored summary has the copper loss (needs the full
            # solution); where each worst case sits is re-read from the rows,
            # so results saved before rails were recorded still name them.
            scen_summary = {**(s.summary or {}), **W.summarise(scen_rows)}
        colors = {"better": t["ok"], "worse": t["err"], "same": t["fg_hint"]}

        def _cell(text, verdict="", align=Qt.AlignRight, sort=None):
            # Rows are ordered worst change first; no click-to-sort (a
            # Python __lt__ on table items crashes PySide6).
            it = QTableWidgetItem(text)
            it.setTextAlignment(int(align | Qt.AlignVCenter))
            if verdict in colors:
                it.setForeground(_qcolor(colors[verdict]))
            return it

        heads = W.compare_summaries(base_summary, scen_summary)
        summ.setRowCount(len(heads))
        self._fit_table_height(summ, 6)
        for r, h in enumerate(heads):
            head = _cell(h["label"], align=Qt.AlignLeft)
            head.setToolTip(plain(h["label"]))        # it may be elided
            summ.setItem(r, 0, head)
            rail_item = _cell(h["rail"], align=Qt.AlignLeft)
            if h["rail_tip"]:
                rail_item.setToolTip(plain(h["rail_tip"]))
            summ.setItem(r, 1, rail_item)
            summ.setItem(r, 2, _cell(_fmt(h["base"], 1.0, h["unit"])))
            summ.setItem(r, 3, _cell(_fmt(h["whatif"], 1.0, h["unit"]),
                                     h["verdict"]))
            arrow = {"better": " ▲", "worse": " ▼"}.get(h["verdict"], "")
            summ.setItem(r, 4, _cell(_fmt_delta(h["delta"]) + arrow,
                                     h["verdict"]))
        summ.fit_columns()

        metric = self._whatif_metric_combo.currentData() or "drop"
        _key, _label, unit, scale, _d = next(
            m for m in W.COMPARE_METRICS if m[0] == metric)
        cmp_rows = W.compare_node_rows(base_rows, scen_rows, metric)
        if self._whatif_changed_only.isChecked():
            cmp_rows = [r for r in cmp_rows if r["verdict"] in
                        ("better", "worse") or (r["base"] is None)
                        != (r["whatif"] is None)]
        # Worst change first.
        cmp_rows.sort(key=lambda r: (
            0 if r["verdict"] == "worse" else 1 if r["verdict"] == "better"
            else 2, -abs(r["delta"] or 0.0)))
        table.setRowCount(len(cmp_rows))
        hdr = table.horizontalHeaderItem(2)
        if hdr is not None:
            table.setHorizontalHeaderLabels(
                ["Node", "Net", f"Base ({unit})" if unit else "Base",
                 f"Scenario ({unit})" if unit else "Scenario", "Δ"])
        n_better = n_worse = 0
        for r, row in enumerate(cmp_rows):
            v = row["verdict"]
            n_better += v == "better"
            n_worse += v == "worse"
            node = f"{row['designator']}.{row['pad'] or '?'}"
            if row.get("terminal") and row["terminal"] != "P":
                node += f" ({row['terminal']})"
            node_item = _cell(node, align=Qt.AlignLeft)
            node_item.setToolTip(plain(node))         # it may be elided
            table.setItem(r, 0, node_item)
            table.setItem(r, 1, _cell(str(row.get("net") or ""),
                                      align=Qt.AlignLeft))
            table.setItem(r, 2, _cell(_fmt(row["base"], scale),
                                      sort=(row["base"] or 0.0) * scale))
            table.setItem(r, 3, _cell(_fmt(row["whatif"], scale), v,
                                      sort=(row["whatif"] or 0.0) * scale))
            arrow = {"better": " ▲", "worse": " ▼"}.get(v, "")
            table.setItem(r, 4, _cell(_fmt_delta(row["delta"], scale) + arrow,
                                      v, sort=(row["delta"] or 0.0) * scale))
        # New contents, new widths (the vertical scrollbar may have come or
        # gone too - a deferred pass catches that).
        for tbl in (summ, table):
            tbl.fit_columns()
            QTimer.singleShot(0, tbl, tbl.fit_columns)
        stale = self._scenario_status(s) == "Out of date"
        status = (f"{n_better} node(s) better, {n_worse} worse "
                  f"(of {len(base_rows)}).")
        if stale:
            status += " Out of date - run again for the current base."
        self._whatif_status.setText(plain(status))


def _qcolor(hex_or_name: str):
    from PySide6.QtGui import QColor
    return QColor(hex_or_name)
