"""Scenario via punching: add vias to the selected scenario by clicking copper.

Viewer mode, 2D Board, Scenarios panel open, base result on screen. The
"Punch vias" button in the panel arms the tool:

* a click on copper adds one via on that copper's net, sized and spanned
  like the nearest via already on that net;
* a drag adds a grid of them over the swept box at the panel's pitch, all
  on the net under the drag's starting corner;
* a click on a via the scenario already added removes it.

A via may land in another net's pour or plane: the solve repours it with a
clearance hole (the panel's Clearance, per scenario, starting at the board's
PlaneClearance rule). A via that would carry no current (its net has copper
on fewer than two of its layers), touch another net's tracks, pads or fixed
regions, or overlap another via is refused with the reason in a toast - see
:func:`fypa.whatif_vias.punch_problem` for the rules. The vias exist only in
the scenario: :mod:`fypa.whatif_vias` adds them for its solve.
"""
from __future__ import annotations

import dataclasses

import numpy as np
import shapely.geometry as _sg
from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QComboBox,
    QDoubleSpinBox,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QMenu,
    QPushButton,
    QTableWidgetItem,
    QToolButton,
)

from fypa import whatif as W
from fypa import whatif_vias as WV
from fypa.viewer.chevrons import ChevronToolButton
from fypa.viewer.plain_text import plain
from fypa.viewer.prefs import load_table_export_excel_text


class _WhatIfPunchMixin:
    """Punch-vias tool for the Scenarios panel (see the module docstring)."""

    # Badge, marker fill and button accent: the Scenario orange.
    _PUNCH_COLOR = "#ff9a3c"
    _PUNCH_DRILL_COLOR = "#1a1a1a"
    # Smallest on-screen size of a punched-via marker (px) when zoomed out.
    _PUNCH_MIN_PX = 9.0
    _PUNCH_DEFAULT_PITCH_MM = 1.0

    _PUNCH_TIP = (
        "Add vias to the selected scenario by clicking copper on the Board "
        "(2D). Click: one via. Drag: a grid of vias at the pitch below. "
        "Click a via you added to remove it. Esc stops. Each via copies the "
        "nearest via on that net.")

    # --- panel ---------------------------------------------------------------

    def _build_whatif_punch_row(self, lay) -> None:
        """Punch vias / Pitch / Clear, added to the Scenarios panel."""
        self._whatif_punch_armed = False
        self._whatif_punch_drawn_sig = ()
        row = QHBoxLayout()
        btn = QPushButton("Punch vias")
        btn.setCheckable(True)
        btn.setToolTip(plain(self._PUNCH_TIP))
        btn.toggled.connect(self._set_whatif_punch_armed)
        self._whatif_punch_btn = btn
        row.addWidget(btn)
        row.addWidget(QLabel("Pitch"))
        pitch = QDoubleSpinBox()
        pitch.setDecimals(2)
        pitch.setRange(0.2, 20.0)
        pitch.setSingleStep(0.1)
        pitch.setSuffix(" mm")
        pitch.setValue(self._PUNCH_DEFAULT_PITCH_MM)
        pitch.setToolTip("Spacing of the vias a drag places.")
        self._whatif_punch_pitch = pitch
        row.addWidget(pitch)
        clear = QPushButton("Clear")
        clear.setToolTip("Remove every via this scenario added.")
        clear.clicked.connect(self._on_whatif_punch_clear)
        self._whatif_punch_clear_btn = clear
        row.addWidget(clear)
        row.addStretch(1)
        lay.addLayout(row)

        # Via type: the board's own via types (drill / pad), or "copy the
        # nearest via on the net". A type that doesn't run through every
        # layer gets a Span sub-choice: the spans the board uses it with.
        trow = QHBoxLayout()
        trow.addWidget(QLabel("Via"))
        tcombo = QComboBox()
        tcombo.setToolTip(
            "Which of the board's via types to punch. Nearest on net copies "
            "the via nearest the click on the same net.")
        tcombo.currentIndexChanged.connect(
            lambda _i: self._on_whatif_punch_type_changed())
        self._whatif_punch_type_combo = tcombo
        trow.addWidget(tcombo, 1)
        self._whatif_punch_span_label = QLabel("Span")
        trow.addWidget(self._whatif_punch_span_label)
        scombo = QComboBox()
        scombo.setToolTip(
            "Which layers the via joins. Only the spans this via type is "
            "used with on the board are offered.")
        scombo.currentIndexChanged.connect(
            lambda _i: self._update_whatif_punch_type_info())
        self._whatif_punch_span_combo = scombo
        trow.addWidget(scombo, 1)
        lay.addLayout(trow)
        self._whatif_punch_type_info = QLabel("")
        self._whatif_punch_type_info.setWordWrap(True)
        lay.addWidget(self._whatif_punch_type_info)
        self._whatif_punch_types: list[WV.ViaType] = []
        self._whatif_punch_types_md = False      # never listed yet
        self._whatif_punch_refresh_types()

        # Repour clearance: the hole each added via cuts in other nets'
        # pours and planes. Per scenario; defaults to the board's rule.
        row2 = QHBoxLayout()
        row2.addWidget(QLabel("Clearance"))
        clr = QDoubleSpinBox()
        clr.setDecimals(3)
        clr.setRange(0.0, 5.0)
        clr.setSingleStep(0.05)
        clr.setSuffix(" mm")
        clr.setValue(WV.DEFAULT_CLEARANCE_MM)
        clr.setToolTip(
            "Gap between an added via's pad and other nets' copper. Pours "
            "and planes the via passes through are repoured with a hole "
            "this much larger than the pad. Starts at the board's "
            "PlaneClearance rule; changing it clears the scenario's result. "
            "On an internal plane the hole is never smaller than that rule.")
        clr.valueChanged.connect(self._on_whatif_punch_clearance_changed)
        self._whatif_punch_clearance_spin = clr
        row2.addWidget(clr)
        board_btn = QPushButton("Board rule")
        board_btn.setToolTip("Use the board's PlaneClearance rule.")
        board_btn.clicked.connect(self._on_whatif_punch_clearance_reset)
        self._whatif_punch_clearance_reset_btn = board_btn
        row2.addWidget(board_btn)
        row2.addStretch(1)
        lay.addLayout(row2)

        # Undo / Redo (also Ctrl+Z / Ctrl+Y) and Export of the added vias.
        row3 = QHBoxLayout()
        self._whatif_punch_undo_btn = QPushButton("Undo")
        self._whatif_punch_undo_btn.setToolTip(
            "Undo the last change to this scenario's vias (Ctrl+Z).")
        self._whatif_punch_undo_btn.clicked.connect(
            lambda: self._whatif_punch_undo())
        self._whatif_punch_redo_btn = QPushButton("Redo")
        self._whatif_punch_redo_btn.setToolTip("Redo (Ctrl+Y).")
        self._whatif_punch_redo_btn.clicked.connect(
            lambda: self._whatif_punch_undo(redo=True))
        exp = ChevronToolButton()
        exp.setText("Export")
        exp.setPopupMode(QToolButton.InstantPopup)
        exp.setToolTip(
            "The added vias with their net, X / Y (as the design tool shows "
            "them: Altium from the board origin, KiCad with Y down the page), "
            "drill, pad, layers and fill - to place them in the layout.")
        exp_menu = QMenu(exp)
        exp_menu.addAction("Copy to clipboard",
                           self._on_whatif_punch_copy)
        exp_menu.addAction("Save as CSV…", self._on_whatif_punch_save_csv)
        exp.setMenu(exp_menu)
        self._whatif_punch_export_btn = exp
        for b in (self._whatif_punch_undo_btn, self._whatif_punch_redo_btn,
                  exp):
            row3.addWidget(b)
        row3.addStretch(1)
        lay.addLayout(row3)

        # The added vias: click a row to go to it; X / Y are editable.
        # Net and Via give way (elide) on a narrow panel; the numbers - and
        # the current column, last - always stay in view.
        from fypa.viewer.whatif_panel import FitColumnsTable
        table = FitColumnsTable(0, len(self._PUNCH_TABLE_COLUMNS),
                                elide_cols=(1, 4))
        table.setHorizontalHeaderLabels(list(self._PUNCH_TABLE_COLUMNS))
        table.verticalHeader().setVisible(False)
        table.setSelectionBehavior(QAbstractItemView.SelectRows)
        table.setSelectionMode(QAbstractItemView.SingleSelection)
        table.setWordWrap(False)
        table.verticalHeader().setDefaultSectionSize(20)
        table.setToolTip(
            "This scenario's added vias. Click a row to show it on the "
            "Board; double-click X or Y to type a new position (it must "
            "still pass the placement rules). I is the via's current from "
            "the last run.")
        table.itemChanged.connect(self._on_whatif_punch_table_edited)
        table.cellClicked.connect(self._on_whatif_punch_table_clicked)
        self._whatif_punch_table = table
        self._whatif_punch_table_sig = None
        lay.addWidget(table)
        table.setVisible(False)          # shown once there are vias
        gl = getattr(self, "_gl_viewer", None)
        sig = getattr(gl, "punchBandSwept", None)
        if sig is not None:
            sig.connect(self._on_whatif_punch_band)

    # --- from the Fixes tab: "Try as scenario" -------------------------------
    #
    # An "Add via" fix names an existing via another one beside it would
    # help. Trying it makes a scenario with that via punched beside it - a copy
    # of it (size, span, fill), at the first spot on rings around it that
    # passes the same rules as a hand-placed via - and runs it, so the real
    # change at the load sits next to the tab's first-order estimate.

    def _whatif_vias_beside(self, opps, s) -> tuple[list, list[str]]:
        """``(placed, problems)``: ``(fix, via)`` for each "Add via" fix in
        ``opps`` a via could be punched beside (checked against each other
        and the board; appended to ``s``), and a line for each fix no free
        spot was found for."""
        board = self._whatif_punch_board()
        placed: list = []
        problems: list[str] = []
        for o in opps:
            tmpl = WV.via_template(board["vias"], o.net, o.x_mm, o.y_mm,
                                   board["enabled"])
            last = ""
            for px, py in WV.beside_points(o.x_mm, o.y_mm, tmpl.diameter_mm):
                via, why, _rp = self._whatif_punch_try(
                    px, py, o.net, board, s, tmpl)
                if via is not None:
                    s.added_vias.append(via)   # later fixes check against it
                    placed.append((o, via))
                    break
                last = why
            else:
                problems.append(
                    f"No free spot beside the {o.net} via at ({o.x_mm:.1f}, "
                    f"{o.y_mm:.1f}){': ' + last if last else ''}")
        return placed, problems

    def _whatif_try_fixes(self, opps, load_label: str = "") -> bool:
        """Make (and run) a scenario from the Fixes tab's selected "Add via"
        fixes. Returns True when one was made."""
        opps = [o for o in opps if getattr(o, "kind", "") == "via"]
        if not opps:
            return False
        if getattr(self, "_editor_mode", False):
            self.statusBar().showMessage(
                "Leave Edit Mode to try a fix as a scenario.", 5000)
            return False
        if getattr(self, "_whatif_running_id", None) is not None:
            self.statusBar().showMessage(
                "Wait for the scenario solve to finish.", 5000)
            return False
        if getattr(self, "_whatif_view", "base") != "base":
            # The fixes were ranked for the scenario's result; one may sit
            # beside a via only that scenario has. A scenario builds on base.
            self.statusBar().showMessage(
                "These fixes are for the scenario's result - show Base and "
                "run the fixes report again to try one.", 7000)
            return False
        self._init_whatif_state()
        self._whatif_ensure_base()
        if len(opps) == 1:
            o = opps[0]
            name = f"Via beside {o.net} ({o.x_mm:.1f}, {o.y_mm:.1f})"
        else:
            nets = sorted({o.net for o in opps})
            name = f"{len(opps)} vias on {', '.join(nets)}"
        s = W.WhatIfScenario(name=W.unique_name(
            [x.name for x in self._whatifs], stem=name)
            if name in {x.name for x in self._whatifs} else name)
        placed, problems = self._whatif_vias_beside(opps, s)
        if not placed:
            self.statusBar().showMessage(
                "No scenario made: " + "; ".join(problems) + ".", 8000)
            return False
        # Summed first-order estimates: optimistic when fixes share a path.
        est = sum(float(o.value_v) for o, _v in placed)
        for_load = f" for {load_label}" if load_label else ""
        s.notes = (f"From the Fixes tab{for_load}: estimated "
                   f"+{est * 1e3:.2g} mV from {len(placed)} via(s) beside "
                   "the suggested ones. Compare with the run below.")
        self._whatifs.append(s)
        self._whatif_selected_id = s.id
        self._whatif_mark_unsaved()
        tabs = getattr(self, "tabs", None)
        if tabs is not None and hasattr(self, "_heatmap_tab_index"):
            tabs.setCurrentIndex(self._heatmap_tab_index)
        self._set_whatif_panel_visible(True, where="board")
        self._refresh_whatif_panel()
        self._refresh_whatif_punch_markers()
        msg = f"Made “{s.name}” with {len(placed)} via(s); running it"
        if problems:
            msg += " - " + "; ".join(problems)
        self.statusBar().showMessage(msg + ".", 8000)
        self._on_whatif_run()
        return True

    # --- the list of added vias, and export ---------------------------------

    _PUNCH_TABLE_COLUMNS = ("#", "Net", "X (mm)", "Y (mm)", "Via", "I (A)")
    _PUNCH_COL_X, _PUNCH_COL_Y = 2, 3

    def _whatif_punch_currents(self, s) -> dict[int, float]:
        """``{via index: current (A)}`` from ``s``'s result when it is in
        memory and still belongs to these vias (status OK)."""
        if s is None or s.status != W.STATUS_OK or not s.added_vias:
            return {}
        pair = None
        loaded = getattr(self, "_whatif_loaded", None)
        if loaded is not None and loaded[0] == s.id:
            pair = (loaded[1], loaded[2])
        if pair is None:
            return {}
        cache = getattr(self, "_whatif_punch_current_cache", None)
        key = (s.id, s.run_at)
        if cache is None or cache[0] != key:
            rows = self._whatif_added_via_rows(pair[0], pair[1])
            cache = self._whatif_punch_current_cache = (key, rows)
        out: dict[int, float] = {}
        for r in cache[1]:
            cur = r.get("current")
            if cur is None:
                continue
            for i, v in enumerate(s.added_vias):
                if (abs(v.x_mm - float(r["x_mm"])) < 1e-6
                        and abs(v.y_mm - float(r["y_mm"])) < 1e-6):
                    out[i] = float(cur)
                    break
        return out

    def _fill_whatif_punch_table(self) -> None:
        """List the selected scenario's added vias (refilled only when they,
        or their currents, changed - so an edit in progress isn't lost)."""
        table = getattr(self, "_whatif_punch_table", None)
        if table is None:
            return
        s = self._whatif_selected()
        vias = list(s.added_vias) if s is not None else []
        currents = self._whatif_punch_currents(s)
        sig = (s.id if s is not None else None, tuple(vias),
               tuple(sorted(currents.items())))
        if sig == self._whatif_punch_table_sig:
            return
        self._whatif_punch_table_sig = sig
        board = self._whatif_punch_board()
        table.blockSignals(True)
        table.setRowCount(len(vias))
        for i, v in enumerate(vias):
            cur = currents.get(i)
            props = WV.via_props_text(v, board["enabled"], board["names"])
            cells = [str(i + 1), v.net, f"{v.x_mm:.4f}",
                     f"{v.y_mm * self._whatif_punch_y_sign():.4f}",
                     WV.via_short_text(v, board["enabled"]),
                     "-" if cur is None else f"{cur:.4g}"]
            for col, text in enumerate(cells):
                item = QTableWidgetItem(text)
                item.setToolTip(plain(props))
                flags = item.flags() & ~Qt.ItemIsEditable
                if col in (self._PUNCH_COL_X, self._PUNCH_COL_Y):
                    flags |= Qt.ItemIsEditable
                item.setFlags(flags)
                table.setItem(i, col, item)
        table.blockSignals(False)
        table.setVisible(bool(vias))
        table.fit_columns()
        # As tall as its rows (up to 6 before it scrolls), no empty space.
        rows_h = table.verticalHeader().defaultSectionSize() * min(
            len(vias), 6)
        table.setFixedHeight(table.horizontalHeader().sizeHint().height()
                             + rows_h + 2 * table.frameWidth() + 2)

    def _on_whatif_punch_table_edited(self, item) -> None:
        """A typed X or Y: move the via there if it passes the rules."""
        col = item.column()
        s = self._whatif_selected()
        if (s is None or col not in (self._PUNCH_COL_X, self._PUNCH_COL_Y)
                or not 0 <= item.row() < len(s.added_vias)):
            return
        idx = item.row()
        old = s.added_vias[idx]
        try:
            value = float(item.text().strip().replace(",", "."))
        except ValueError:
            value = None
        why = "" if value is not None else f"{item.text()!r} isn't a number"
        cand = None
        if value is not None:
            # Typed as the design tool shows it (KiCad: Y down the page).
            cand = dataclasses.replace(
                old, **({"x_mm": value} if col == self._PUNCH_COL_X
                        else {"y_mm": value * self._whatif_punch_y_sign()}))
            why = self._whatif_punch_move_problem(
                s, idx, cand, self._whatif_punch_board())
        if why:
            self.statusBar().showMessage(f"Via not moved: {why}.", 6000)
            self._whatif_punch_table_sig = None      # put the old value back
            self._fill_whatif_punch_table()
            return
        if cand == old:
            return
        self._whatif_punch_record(s)
        s.added_vias[idx] = cand
        self._whatif_punch_changed(s)
        self.statusBar().showMessage(
            f"Moved the via on {cand.net} to ({cand.x_mm:.4f}, "
            f"{cand.y_mm * self._whatif_punch_y_sign():.4f}) mm.", 4000)

    def _on_whatif_punch_table_clicked(self, row: int, _col: int) -> None:
        """Show the clicked via on the Board (zoom in, yellow ring)."""
        s = self._whatif_selected()
        if s is None or not 0 <= row < len(s.added_vias):
            return
        v = s.added_vias[row]
        jump = getattr(self, "_jump_to_xy", None)
        if jump is not None:
            jump(v.x_mm, v.y_mm, WV.span_layer_ids(
                v.layer_start, v.layer_end,
                self._whatif_punch_board()["enabled"]))

    def _whatif_punch_tool(self) -> str:
        from fypa.design_source import tool_name
        return tool_name(getattr(self, "metadata", None))

    def _whatif_punch_y_sign(self) -> float:
        """-1 on a KiCad design (Y shown down the page, as KiCad does)."""
        from fypa.design_source import display_y_sign
        return display_y_sign(getattr(self, "metadata", None))

    def _whatif_punch_export_text(self, sep: str) -> str:
        s = self._whatif_selected()
        board = self._whatif_punch_board()
        return WV.export_text(list(s.added_vias) if s else [],
                              board["enabled"], board["names"], sep,
                              y_sign=self._whatif_punch_y_sign(),
                              excel=load_table_export_excel_text())

    def _on_whatif_punch_copy(self) -> None:
        s = self._whatif_selected()
        if s is None or not s.added_vias:
            return
        QApplication.clipboard().setText(self._whatif_punch_export_text("\t"))
        self.statusBar().showMessage(
            f"Copied {len(s.added_vias)} via(s) - paste into a spreadsheet; "
            f"X / Y are as {self._whatif_punch_tool()} shows them.", 5000)

    def _on_whatif_punch_save_csv(self) -> None:
        from pathlib import Path

        from fypa.viewer.theme import _file_dialog_options
        s = self._whatif_selected()
        if s is None or not s.added_vias:
            return
        _sol, md = self._whatif_base_pair()
        folder = Path(str((md or {}).get("prjpcb_path") or ".")).parent
        safe = "".join(c if c.isalnum() or c in " -_" else "_"
                       for c in s.name).strip() or "scenario"
        path_str, _ = QFileDialog.getSaveFileName(
            self, "Save added vias", str(folder / f"{safe} vias.csv"),
            "CSV (*.csv);;All files (*)", options=_file_dialog_options())
        if not path_str:
            return
        try:
            with open(path_str, "w", encoding="utf-8", newline="") as f:
                f.write(self._whatif_punch_export_text(","))
        except OSError as e:
            self.statusBar().showMessage(f"Couldn't save: {e}", 8000)
            return
        self.statusBar().showMessage(
            f"Saved {len(s.added_vias)} via(s) to {path_str}.", 5000)

    # --- via type choice -----------------------------------------------------

    def _whatif_punch_refresh_types(self) -> None:
        """(Re)list the board's via types when the base result changed,
        keeping the chosen type / span where they still exist."""
        _sol, md = self._whatif_base_pair()
        if md is self._whatif_punch_types_md:
            return
        self._whatif_punch_types_md = md
        board = self._whatif_punch_board()
        keep = self._whatif_punch_choice()
        self._whatif_punch_types = WV.board_via_types(
            board["vias"], board["enabled"])
        combo = self._whatif_punch_type_combo
        combo.blockSignals(True)
        combo.clear()
        combo.addItem("Nearest on net (auto)", None)
        sel = 0
        for i, t in enumerate(self._whatif_punch_types):
            combo.addItem(WV.via_type_label(t), i)
            if keep is not None and t.key == keep[0].key:
                sel = i + 1
        combo.setCurrentIndex(sel)
        combo.blockSignals(False)
        self._on_whatif_punch_type_changed(
            keep_span=None if keep is None else
            (keep[1].layer_start, keep[1].layer_end))

    def _whatif_punch_type(self) -> WV.ViaType | None:
        i = self._whatif_punch_type_combo.currentData()
        if i is None or not 0 <= i < len(self._whatif_punch_types):
            return None
        return self._whatif_punch_types[i]

    def _whatif_punch_choice(self):
        """``(ViaType, ViaSpan)`` chosen in the panel, or ``None`` for
        "Nearest on net"."""
        if not getattr(self, "_whatif_punch_types", None):
            return None
        t = self._whatif_punch_type()
        if t is None:
            return None
        j = self._whatif_punch_span_combo.currentData()
        if j is None or not 0 <= j < len(t.spans):
            j = 0
        return t, t.spans[j]

    def _on_whatif_punch_type_changed(self, keep_span=None) -> None:
        """Fill the Span sub-choice for the chosen type - shown only when
        the type doesn't run through every layer."""
        t = self._whatif_punch_type()
        names = self._whatif_punch_board()["names"]
        combo = self._whatif_punch_span_combo
        combo.blockSignals(True)
        combo.clear()
        sel = 0
        for j, sp in enumerate(t.spans if t is not None else ()):
            combo.addItem(
                f"{WV.span_label(sp.layer_start, sp.layer_end, names)} "
                f"({sp.kind}, {sp.count})", j)
            if keep_span == (sp.layer_start, sp.layer_end):
                sel = j
        combo.setCurrentIndex(sel)
        combo.blockSignals(False)
        show = t is not None and t.needs_span_choice
        combo.setVisible(show)
        self._whatif_punch_span_label.setVisible(show)
        self._update_whatif_punch_type_info()

    def _update_whatif_punch_type_info(self) -> None:
        """One line saying exactly what the next punched via will be."""
        choice = self._whatif_punch_choice()
        if choice is None:
            text = ("Each via copies the drill, pad and layers of the "
                    "nearest via on the net you click.")
        else:
            t, sp = choice
            board = self._whatif_punch_board()
            sample = t.template(sp).make(0.0, 0.0, "-")
            text = ("Drill / pad " + WV.via_props_text(
                sample, board["enabled"], board["names"]))
        self._whatif_punch_type_info.setText(plain(text))

    def _whatif_punch_template(self, board: dict, net: str, x: float,
                               y: float) -> WV.ViaTemplate:
        choice = self._whatif_punch_choice()
        if choice is not None:
            return choice[0].template(choice[1])
        return WV.via_template(board["vias"], net, x, y, board["enabled"])

    def _whatif_punch_blocker(self) -> str:
        """Why the tool can't be used right now, or ``""``."""
        if getattr(self, "_editor_mode", False):
            return "Leave Edit Mode to punch vias into a scenario."
        # No scenario selected is fine: arming makes one ("Vias 1").
        if getattr(self, "_whatif_running_id", None) is not None:
            return "Wait for the scenario solve to finish."
        if not self._whatif_base_is_solved():
            return "Solve the design first."
        if self._whatif_context() != "board":
            return "Vias are punched on the Board tab."
        return ""

    def _sync_whatif_punch_controls(self) -> None:
        """Enable / label the punch row; disarm when the tool stops being
        usable. Called from every panel refresh."""
        btn = getattr(self, "_whatif_punch_btn", None)
        if btn is None:
            return
        self._whatif_punch_refresh_types()
        blocker = self._whatif_punch_blocker()
        if blocker and self._whatif_punch_armed:
            self._set_whatif_punch_armed(False)
        btn.setEnabled(not blocker)
        btn.setToolTip(plain(self._PUNCH_TIP if not blocker
                       else f"{self._PUNCH_TIP}\n\n{blocker}"))
        s = self._whatif_selected()
        n = len(s.added_vias) if s is not None else 0
        self._whatif_punch_clear_btn.setEnabled(n > 0 and not blocker)
        self._whatif_punch_clear_btn.setText(f"Clear ({n})" if n else "Clear")
        spin = self._whatif_punch_clearance_spin
        spin.blockSignals(True)
        spin.setValue(self._whatif_punch_clearance(s))
        spin.blockSignals(False)
        editable = s is not None and getattr(
            self, "_whatif_running_id", None) is None
        spin.setEnabled(editable)
        self._whatif_punch_clearance_reset_btn.setEnabled(
            editable and s.via_clearance_mm is not None)
        self._whatif_punch_export_btn.setEnabled(n > 0)
        self._sync_whatif_punch_undo_buttons()
        self._sync_whatif_punch_drag()
        self._fill_whatif_punch_table()
        # Panel opened / closed, another scenario selected or deleted: the
        # markers on the Board follow.
        if self._whatif_punch_marker_sig() != getattr(
                self, "_whatif_punch_drawn_sig", None):
            self._refresh_whatif_punch_markers()

    # --- arming --------------------------------------------------------------

    def _set_whatif_punch_armed(self, on: bool) -> None:
        on = bool(on)
        if on:
            blocker = self._whatif_punch_blocker()
            if blocker:
                self.statusBar().showMessage(blocker, 5000)
                on = False
        if on and self._whatif_selected() is None:
            # Nothing to punch into yet: a vias-only scenario.
            s = W.WhatIfScenario(name=W.unique_name(
                [x.name for x in self._whatifs], stem="Vias"))
            self._whatifs.append(s)
            self._whatif_selected_id = s.id
            self._whatif_mark_unsaved()
            self._refresh_whatif_panel()
        if on:
            # Punching works on the base copper in 2D: put both on screen.
            self._whatif_ensure_base(keep_selection=True)
            box = getattr(self, "view_3d_box", None)
            if box is not None and box.isChecked():
                box.setChecked(False)
        if not on:
            self._whatif_punch_cancel_drag()
        self._whatif_punch_armed = on
        btn = getattr(self, "_whatif_punch_btn", None)
        if btn is not None and btn.isChecked() != on:
            btn.blockSignals(True)
            btn.setChecked(on)
            btn.blockSignals(False)
        gl = getattr(self, "_gl_viewer", None)
        if gl is not None:
            if hasattr(gl, "set_punch_mode"):
                gl.set_punch_mode(on)
            if hasattr(gl, "set_armed_marker"):
                gl.set_armed_marker("VIA" if on else None,
                                    self._PUNCH_COLOR if on else None)
        if on:
            s = self._whatif_selected()
            self.statusBar().showMessage(
                f"Punching vias into “{s.name}”: click copper for one via, "
                "drag for a grid, click an added via to remove it. "
                "Esc stops.", 8000)
        self._refresh_whatif_punch_markers()
        if getattr(self, "_whatif_view_chip", None) is not None:
            self._update_whatif_banner()

    def _whatif_punch_disarm(self) -> None:
        if getattr(self, "_whatif_punch_armed", False):
            self._set_whatif_punch_armed(False)

    # --- the board facts the rules need --------------------------------------

    def _whatif_punch_board(self) -> dict:
        """Layers, planes, names and existing vias of the BASE design."""
        _sol, md = self._whatif_base_pair()
        md = md or {}
        enabled = [int(x) for x in md.get("enabled_copper_layer_ids") or []]
        planes = {int(r["layer_id"]) for r in md.get("stackup") or []
                  if r.get("is_plane") and r.get("layer_id") is not None}
        names = {int(r["layer_id"]): str(r.get("name") or "")
                 for r in md.get("stackup") or []
                 if r.get("layer_id") is not None}
        return {"enabled": enabled, "planes": planes, "names": names,
                "vias": list(md.get("vias") or []),
                "pths": list(md.get("pths") or [])}

    def _whatif_punch_survey(self, x: float, y: float, net: str,
                             radius: float, layer_ids) -> dict:
        """``{layer_id: (own, fixed, pour)}``: whether ``net``'s copper
        covers ``(x, y)`` on the layer, the other nets whose fixed copper
        (tracks, pads, fixed regions) the pad of ``radius`` would touch
        there, and the other nets whose pour it lands in (repoured with a
        clearance hole by the solve)."""
        trees = self._layer_strtrees()
        pt = _sg.Point(x, y)
        disc = pt.buffer(radius, 16)
        out: dict[int, tuple[bool, set, set]] = {}
        for lid in layer_ids:
            data = trees.get(int(lid))
            own, fixed, pour = False, set(), set()
            if data is not None:
                touched: set = set()
                for j in data["tree"].query(disc):
                    i = int(j)
                    shp, cnet = data["shapes"][i], data["nets"][i]
                    if cnet == net:
                        if not own and shp.contains(pt):
                            own = True
                    elif shp.intersects(disc):
                        touched.add(cnet or "(none)")
                for cnet in touched:
                    label = (cnet if cnet != "(none)" else "unnamed copper")
                    if self._whatif_punch_fixed_touch(int(lid), cnet, disc):
                        fixed.add(label)
                    else:
                        pour.add(label)
            out[int(lid)] = (own, fixed, pour)
        return out

    def _whatif_punch_fixed_touch(self, layer_id: int, net: str,
                                  disc) -> bool:
        """True when ``disc`` touches ``net``'s FIXED copper on the layer:
        a track, arc, fill, a region that isn't part of a pour, or a pad.
        Pour regions and internal-plane sheets aren't fixed - a repour
        clears them. On a Gerber import, where nothing records which
        regions are pours, every region counts as pour."""
        gerber = (self.metadata or {}).get("source_kind") == "gerber"
        for prim in self._primitives_index().get((layer_id, net), ()):
            kind = prim.get("kind")
            if kind == "plane" or prim.get("is_keepout"):
                continue
            if kind in ("region", "shape_based_region") and (
                    gerber or self._is_pour_fragment(prim)):
                continue
            shp = self._primitive_prepared_shape(prim)
            try:
                if shp is not None and shp.intersects(disc):
                    return True
            except Exception:
                continue
        for lids, poly in self._whatif_punch_pads().get(net, ()):
            if layer_id in lids and poly.intersects(disc):
                return True
        return False

    def _whatif_punch_pads(self) -> dict:
        """``{net: [(layer_ids, Polygon)]}`` of the SMD / pad outlines in
        the metadata, built once per metadata."""
        md = self.metadata or {}
        cached = getattr(self, "_whatif_punch_pads_cache", None)
        if cached is not None and cached[0] is md:
            return cached[1]
        out: dict[str, list] = {}
        for rec in md.get("pads") or []:
            outline = rec.get("outline") or []
            if len(outline) < 3:
                continue
            try:
                poly = _sg.Polygon(outline)
            except Exception:
                continue
            if poly.is_empty:
                continue
            out.setdefault(str(rec.get("net") or "(none)"), []).append(
                ({int(i) for i in rec.get("layer_ids") or []}, poly))
        self._whatif_punch_pads_cache = (md, out)
        return out

    def _whatif_punch_clearance(self, s=None) -> float:
        """Repour clearance (mm) for ``s`` (default: the selected scenario):
        its own value, else the board's PlaneClearance rule."""
        s = s if s is not None else self._whatif_selected()
        if s is not None and s.via_clearance_mm is not None:
            return float(s.via_clearance_mm)
        _sol, md = self._whatif_base_pair()
        return WV.board_clearance_mm(md or {})

    def _on_whatif_punch_clearance_changed(self, value: float) -> None:
        s = self._whatif_selected()
        if s is None:
            return
        _sol, md = self._whatif_base_pair()
        board = WV.board_clearance_mm(md or {})
        new = None if abs(float(value) - board) < 5e-4 else float(value)
        if new == s.via_clearance_mm:
            return
        s.via_clearance_mm = new
        if s.added_vias:
            self._whatif_punch_changed(s)    # its result is now stale
        else:
            self._whatif_mark_unsaved()
            self._refresh_whatif_panel()

    def _on_whatif_punch_clearance_reset(self) -> None:
        _sol, md = self._whatif_base_pair()
        self._whatif_punch_clearance_spin.setValue(
            WV.board_clearance_mm(md or {}))

    def _whatif_punch_net_at(self, x: float, y: float) -> str | None:
        """Net of the copper the user clicked: topmost visible, else any."""
        pick = self._all_copper_at_point(x, y) or self._copper_at_point(x, y)
        return pick.get("net") if pick else None

    def _whatif_punch_other_vias(self, board: dict, s,
                                 skip: int | None = None) -> list[tuple]:
        """Vias and through-hole pads already on the board, plus the
        scenario's added vias (all but index ``skip``, the one being
        moved), as ``(x, y, net, diameter_mm)``."""
        out = []
        for r in list(board["vias"]) + list(board.get("pths") or []):
            try:
                out.append((float(r["x_mm"]), float(r["y_mm"]),
                            str(r.get("net") or ""),
                            float(r.get("diameter_mm") or 0.0)))
            except (KeyError, TypeError, ValueError):
                continue
        out.extend((v.x_mm, v.y_mm, v.net, v.diameter_mm)
                   for i, v in enumerate(s.added_vias) if i != skip)
        return out

    def _whatif_punch_move_problem(self, s, idx: int, via: WV.AddedVia,
                                   board: dict) -> str:
        """Why the scenario's via ``idx`` can't sit where ``via`` puts it
        (same net, size and span), or ``""``. Same rules as placing one."""
        span = WV.span_layer_ids(via.layer_start, via.layer_end,
                                 board["enabled"])
        survey = self._whatif_punch_survey(via.x_mm, via.y_mm, via.net,
                                           via.diameter_mm / 2.0, span)
        return WV.punch_problem(via, survey, board["enabled"],
                                board["planes"], board["names"],
                                self._whatif_punch_other_vias(board, s, idx))

    # --- moving an added via (drag) ------------------------------------------
    #
    # While punching, a press on an added via drags it (the GL viewer's marker
    # drag, as for an editor SOURCE / SINK). It keeps its net, size and span;
    # it follows the cursor while the spot passes the placement rules and
    # holds at the last spot that did. A press released without moving is a
    # click, which removes the via. A move clears the scenario's result.

    # Cursor travel (px) before a press on a via counts as a drag.
    _PUNCH_DRAG_PX = 3.0

    def _whatif_punch_drag_available(self) -> bool:
        """Punched vias can be dragged whenever they're shown on the 2D
        Board's base view - the Scenarios panel open there, outside Edit
        Mode, no scenario solve running - whether or not Punch vias is on,
        just as an editor SOURCE / SINK marker can always be dragged."""
        if getattr(self, "_editor_mode", False):
            return False
        if getattr(self, "_whatif_view", "base") != "base":
            return False
        if getattr(self, "_whatif_running_id", None) is not None:
            return False
        return self._whatif_punch_shown() is not None

    def _sync_whatif_punch_drag(self) -> None:
        gl = getattr(self, "_gl_viewer", None)
        setter = getattr(gl, "set_punch_drag_enabled", None)
        if setter is not None:
            setter(self._whatif_punch_drag_available())

    def _whatif_punch_drag_hit_test(self, x: float, y: float) -> bool:
        s = self._whatif_selected()
        return (s is not None
                and self._whatif_punched_index_at(s, x, y) is not None)

    def _whatif_punch_drag_started(self, x: float, y: float) -> None:
        s = self._whatif_selected()
        idx = self._whatif_punched_index_at(s, x, y) if s else None
        if idx is None:
            self._whatif_punch_drag = None
            return
        v = s.added_vias[idx]
        self._whatif_punch_drag = {
            "sid": s.id, "idx": idx, "start": v, "last_valid": v,
            "press": (float(x), float(y)), "moved": False, "why": "",
            "board": self._whatif_punch_board(),
            # Undo point: taken before the drag touches the via.
            "snap": self._whatif_punch_snapshot(s),
        }

    def _whatif_punch_drag_moved(self, x: float, y: float) -> None:
        d = getattr(self, "_whatif_punch_drag", None)
        s = self._whatif_by_id(d["sid"]) if d else None
        if s is None or d["idx"] >= len(s.added_vias):
            return
        dx, dy = float(x) - d["press"][0], float(y) - d["press"][1]
        if not d["moved"]:
            mpp = 0.0
            try:
                mpp = float(self._gl_viewer.view_center_scale()[2])
            except Exception:
                pass
            if (dx * dx + dy * dy) ** 0.5 < self._PUNCH_DRAG_PX * mpp:
                return
            d["moved"] = True
        # The grab offset is kept, so the via doesn't jump to the cursor.
        start = d["start"]
        cand = dataclasses.replace(start, x_mm=start.x_mm + dx,
                                   y_mm=start.y_mm + dy)
        why = self._whatif_punch_move_problem(s, d["idx"], cand, d["board"])
        if why:
            d["why"] = why
        else:
            d["last_valid"], d["why"] = cand, ""
        s.added_vias[d["idx"]] = d["last_valid"]
        self._refresh_whatif_punch_markers()

    def _whatif_punch_drag_released(self, x: float, y: float) -> None:
        d = getattr(self, "_whatif_punch_drag", None)
        self._whatif_punch_drag = None
        s = self._whatif_by_id(d["sid"]) if d else None
        if s is None or d["idx"] >= len(s.added_vias):
            return
        if not d["moved"]:
            if getattr(self, "_whatif_punch_armed", False):
                # A click on the via while punching: remove it.
                self._whatif_punch_record(s, d["snap"])
                v = s.added_vias.pop(d["idx"])
                self._whatif_punch_changed(s)
                self.statusBar().showMessage(
                    f"Removed the added via on {v.net}.", 3000)
            else:
                # Not punching: a click just picks it out in the list.
                v = s.added_vias[d["idx"]]
                table = getattr(self, "_whatif_punch_table", None)
                if table is not None and d["idx"] < table.rowCount():
                    table.selectRow(d["idx"])
                board = d["board"]
                self.statusBar().showMessage(
                    f"Added via #{d['idx'] + 1} on {v.net}: "
                    + WV.via_props_text(v, board["enabled"], board["names"])
                    + " - drag to move it; Punch vias to add or remove.",
                    5000)
            return
        start, final = d["start"], d["last_valid"]
        s.added_vias[d["idx"]] = final
        if final == start:
            self._refresh_whatif_punch_markers()
            self.statusBar().showMessage(
                f"Via not moved: {d['why'] or 'no valid spot'}.", 6000)
            return
        self._whatif_punch_record(s, d["snap"])
        self._whatif_punch_changed(s)
        msg = (f"Moved the via on {final.net} to ({final.x_mm:.3f}, "
               f"{final.y_mm:.3f}) mm")
        if d["why"]:
            msg += f" - held at the last spot it fits ({d['why']})"
        self.statusBar().showMessage(msg + ".", 6000)

    def _whatif_punch_cancel_drag(self) -> None:
        """Put a via being dragged back where it started."""
        d = getattr(self, "_whatif_punch_drag", None)
        self._whatif_punch_drag = None
        s = self._whatif_by_id(d["sid"]) if d else None
        if s is not None and d["idx"] < len(s.added_vias):
            s.added_vias[d["idx"]] = d["start"]

    # --- hover in the Difference view ----------------------------------------

    def _whatif_added_via_hover(self, x: float, y: float):
        """``(distance², text)`` for an added via under ``(x, y)``, else
        ``None`` - the base result on screen has no such via.

        Base view (Scenarios panel open): the via's net, size and span.
        Difference view: its current and voltage from the scenario's own
        result (only its added vias are sampled), then its size and span."""
        box = getattr(self, "view_3d_box", None)
        if box is not None and box.isChecked():
            return None
        view = getattr(self, "_whatif_view", "base")
        if view == "base":
            s = self._whatif_punch_shown()
            if s is None:
                return None
            idx = self._whatif_punched_index_at(s, x, y)
            if idx is None:
                return None
            v = s.added_vias[idx]
            board = self._whatif_punch_board()
            d2 = (v.x_mm - x) ** 2 + (v.y_mm - y) ** 2
            return d2, (f"added via {v.net}, "
                        + WV.via_props_text(v, board["enabled"],
                                            board["names"]))
        diff = getattr(self, "_whatif_diff", None)
        if diff is None or view != "diff":
            return None
        rows = diff.get("added_via_rows")
        if rows is None:
            rows = diff["added_via_rows"] = self._whatif_added_via_rows(
                diff["solution"], diff["metadata"])
        best = None
        for r in rows:
            rad = max(float(r.get("diameter_mm") or 0.0) * 0.5, 0.15)
            d2 = (float(r["x_mm"]) - x) ** 2 + (float(r["y_mm"]) - y) ** 2
            if d2 <= rad * rad and (best is None or d2 < best[0]):
                best = (d2, r)
        if best is None:
            return None
        text = self._format_via_hover_text(best[1])
        if not text:
            return None
        text = "added via (scenario) " + text.removeprefix("via ")
        md = diff.get("metadata") or {}
        r = best[1]
        if md.get("vias"):
            names = {int(row["layer_id"]): str(row.get("name") or "")
                     for row in md.get("stackup") or []
                     if row.get("layer_id") is not None}
            src = next((v for v in md.get("vias") or []
                        if abs(float(v.get("x_mm", 0)) - float(r["x_mm"])) < 1e-6
                        and abs(float(v.get("y_mm", 0)) - float(r["y_mm"])) < 1e-6),
                       None)
            if src is not None:
                via = WV.AddedVia(
                    float(src["x_mm"]), float(src["y_mm"]), str(src["net"]),
                    int(src["layer_start"]), int(src["layer_end"]),
                    float(src["diameter_mm"]), float(src["hole_diameter_mm"]),
                    int(src.get("ipc4761_via_type") or 0),
                    str(src.get("fill_material") or ""))
                text += " (" + WV.via_props_text(
                    via, [int(i) for i in md.get(
                        "enabled_copper_layer_ids") or []], names) + ")"
        return best[0], text

    @staticmethod
    def _whatif_added_via_rows(solution, metadata) -> list[dict]:
        """Via rows (as the Vias tab computes them) for the vias the
        scenario added - the last ``count`` entries of its ``vias``."""
        md = metadata or {}
        n = int((md.get(WV.METADATA_KEY) or {}).get("count") or 0)
        vias = list(md.get("vias") or [])
        if n <= 0 or n > len(vias):
            return []
        from fypa.solution_sampling import SolutionSampler, compute_via_rows
        sub = dict(md)
        sub["vias"] = vias[-n:]
        try:
            return compute_via_rows(SolutionSampler(solution, sub))
        except Exception:
            return []

    def _whatif_punch_try(self, x: float, y: float, net: str, board: dict,
                          s, tmpl: WV.ViaTemplate | None = None
                          ) -> tuple[WV.AddedVia | None, str, set]:
        """``(via, "", repoured_nets)`` when a via may go at ``(x, y)`` on
        ``net``, else ``(None, reason, set())``. ``repoured_nets`` are the
        other nets whose pour (or plane) the solve will cut a clearance
        hole in. ``tmpl`` (default: the panel's Via choice) sets its size,
        span and fill."""
        if tmpl is None:
            tmpl = self._whatif_punch_template(board, net, x, y)
        via = tmpl.make(x, y, net)
        span = WV.span_layer_ids(via.layer_start, via.layer_end,
                                 board["enabled"])
        survey = self._whatif_punch_survey(x, y, net, via.diameter_mm / 2.0,
                                           span)
        why = WV.punch_problem(via, survey, board["enabled"], board["planes"],
                               board["names"],
                               self._whatif_punch_other_vias(board, s))
        if why:
            return None, why, set()
        repoured = set()
        for _own, _fixed, pour in survey.values():
            repoured |= pour
        return via, "", repoured

    # --- gestures ------------------------------------------------------------

    def _whatif_punched_index_at(self, s, x: float, y: float) -> int | None:
        """Index of the scenario's added via under ``(x, y)`` (its pad, or
        the marker's minimum size when zoomed out)."""
        floor = 0.0
        gl = getattr(self, "_gl_viewer", None)
        try:
            floor = 0.5 * self._PUNCH_MIN_PX * float(gl.view_center_scale()[2])
        except Exception:
            pass
        best, best_d2 = None, None
        for i, v in enumerate(s.added_vias):
            r = max(v.diameter_mm / 2.0, floor)
            d2 = (v.x_mm - x) ** 2 + (v.y_mm - y) ** 2
            if d2 <= r * r and (best_d2 is None or d2 < best_d2):
                best, best_d2 = i, d2
        return best

    def _whatif_punch_click(self, x: float, y: float) -> None:
        s = self._whatif_selected()
        if s is None:
            self._whatif_punch_disarm()
            return
        hit = self._whatif_punched_index_at(s, x, y)
        if hit is not None:
            self._whatif_punch_record(s)
            v = s.added_vias.pop(hit)
            self._whatif_punch_changed(s)
            self.statusBar().showMessage(
                f"Removed the added via on {v.net}.", 3000)
            return
        net = self._whatif_punch_net_at(x, y)
        if not net:
            self.statusBar().showMessage(
                "No copper there - click on copper to add a via.", 4000)
            return
        if net == "(none)":
            self.statusBar().showMessage(
                "This copper has no net name, so a via on it joins nothing "
                "the solve knows about.", 5000)
            return
        board = self._whatif_punch_board()
        via, why, repoured = self._whatif_punch_try(x, y, net, board, s)
        if via is None:
            self.statusBar().showMessage(f"No via added: {why}.", 6000)
            return
        self._whatif_punch_record(s)
        s.added_vias.append(via)
        self._whatif_punch_changed(s)
        tmpl = self._whatif_punch_template(board, net, x, y)
        msg = (f"Added a {WV.via_props_text(via, board['enabled'], board['names'])}"
               f" via on {net} ({tmpl.source})")
        if repoured:
            msg += (f"; {', '.join(sorted(repoured))} repoured around it "
                    f"with {self._whatif_punch_clearance(s):.3g} mm "
                    "clearance")
        self.statusBar().showMessage(msg + ".", 5000)

    def _on_whatif_punch_band(self, x0: float, y0: float,
                              x1: float, y1: float,
                              remove: bool = False) -> None:
        """A drag in punch mode: a grid of vias over the swept box, on the
        net under the corner the drag started from (else the first copper
        a grid point lands on). With Shift held (``remove``), the added
        vias inside the box are removed instead."""
        if not getattr(self, "_whatif_punch_armed", False):
            return
        s = self._whatif_selected()
        if s is None:
            return
        if remove:
            hits = WV.vias_in_box(s.added_vias, x0, y0, x1, y1)
            if not hits:
                self.statusBar().showMessage(
                    "No added vias in that box.", 4000)
                return
            self._whatif_punch_record(s)
            for i in reversed(hits):
                s.added_vias.pop(i)
            self._whatif_punch_changed(s)
            self.statusBar().showMessage(
                f"Removed {len(hits)} added via(s) - Ctrl+Z to restore.",
                5000)
            return
        pitch = float(self._whatif_punch_pitch.value())
        try:
            pts = WV.grid_points(x0, y0, x1, y1, pitch)
        except ValueError as e:
            self.statusBar().showMessage(f"No vias added: {e}.", 6000)
            return
        net = self._whatif_punch_net_at(x0, y0)
        if not net or net == "(none)":
            net = next((n for n in (self._whatif_punch_net_at(px, py)
                                    for px, py in pts)
                        if n and n != "(none)"), None)
        if not net:
            self.statusBar().showMessage(
                "No vias added: no named copper under the box.", 5000)
            return
        board = self._whatif_punch_board()
        added, skipped = 0, 0
        repoured: set = set()
        before = self._whatif_punch_snapshot(s)
        for px, py in pts:
            via, _why, rp = self._whatif_punch_try(px, py, net, board, s)
            if via is None:
                skipped += 1
                continue
            # Appended as it goes, so the next point checks against it.
            s.added_vias.append(via)
            repoured |= rp
            added += 1
        if added:
            self._whatif_punch_record(s, before)     # one undo step
            self._whatif_punch_changed(s)
        msg = (f"Added {added} via(s) on {net} at {pitch:g} mm pitch"
               if added else f"No vias added on {net}")
        if repoured:
            msg += f"; {', '.join(sorted(repoured))} repoured around them"
        if skipped:
            msg += (f"; {skipped} spot(s) skipped (off {net}'s copper, "
                    "touching another net's tracks or pads, or too close "
                    "to a via)")
        self.statusBar().showMessage(msg + ".", 7000)

    def _on_whatif_punch_clear(self) -> None:
        s = self._whatif_selected()
        if s is None or not s.added_vias:
            return
        n = len(s.added_vias)
        self._whatif_punch_record(s)
        s.added_vias.clear()
        self._whatif_punch_changed(s)
        self.statusBar().showMessage(
            f"Removed {n} added via(s) - Ctrl+Z to restore.", 4000)

    # --- undo / redo ---------------------------------------------------------
    #
    # Per scenario: each change to its added vias (place, grid, move, remove,
    # clear, a typed X / Y) is one step. A step restores the vias AND, when
    # nothing was run or re-tuned since, the result state they had - so
    # undoing a slip after a run brings the run back rather than "not run".

    _PUNCH_UNDO_LIMIT = 200

    @staticmethod
    def _whatif_punch_snapshot(s) -> dict:
        return {"vias": list(s.added_vias), "status": s.status,
                "summary": dict(s.summary),
                "base_fingerprint": s.base_fingerprint, "error": s.error,
                "run_at": s.run_at, "clearance": s.via_clearance_mm}

    def _whatif_punch_stacks(self, s) -> tuple[list, list]:
        hist = getattr(self, "_whatif_punch_history", None)
        if hist is None:
            hist = self._whatif_punch_history = {}
        return hist.setdefault(s.id, ([], []))

    def _whatif_punch_record(self, s, snapshot: dict | None = None) -> None:
        """Remember ``s``'s vias (and result state) before a change."""
        undo, redo = self._whatif_punch_stacks(s)
        undo.append(snapshot or self._whatif_punch_snapshot(s))
        del undo[:-self._PUNCH_UNDO_LIMIT]
        redo.clear()

    def _whatif_punch_restore(self, s, snap: dict) -> None:
        s.added_vias = list(snap["vias"])
        # The old result fits only if nothing ran and the clearance is the
        # same as when the snapshot was taken.
        if (snap["run_at"] == s.run_at
                and snap["clearance"] == s.via_clearance_mm):
            s.status = snap["status"]
            s.summary = dict(snap["summary"])
            s.base_fingerprint = snap["base_fingerprint"]
            s.error = snap["error"]
        else:
            s.status, s.summary = W.STATUS_NOT_RUN, {}
            s.base_fingerprint, s.error = None, ""
        loaded = getattr(self, "_whatif_loaded", None)
        if loaded is not None and loaded[0] == s.id:
            self._whatif_loaded = None
        self._whatif_rows_cache = {}
        self._whatif_mark_unsaved()
        self._refresh_whatif_panel()
        self._refresh_whatif_punch_markers()

    def _whatif_punch_undo_available(self) -> bool:
        """Ctrl+Z / Ctrl+Y act on punched vias while the Scenarios panel is
        open on the Board outside Edit Mode."""
        return (not getattr(self, "_editor_mode", False)
                and getattr(self, "_whatif_open", {}).get("board", False)
                and self._whatif_selected() is not None
                and getattr(self, "_whatif_running_id", None) is None)

    def _whatif_punch_undo(self, redo: bool = False) -> bool:
        """Undo (or redo) the selected scenario's last via change. Returns
        False when there was nothing to do."""
        if not self._whatif_punch_undo_available():
            return False
        s = self._whatif_selected()
        self._whatif_punch_cancel_drag()
        undo, redo_stack = self._whatif_punch_stacks(s)
        src, dst = (redo_stack, undo) if redo else (undo, redo_stack)
        if not src:
            self.statusBar().showMessage(
                "Nothing to redo." if redo else "Nothing to undo.", 2500)
            return False
        if self._whatif_view != "base":
            self._whatif_set_view("base")
        dst.append(self._whatif_punch_snapshot(s))
        self._whatif_punch_restore(s, src.pop())
        self.statusBar().showMessage(
            f"{'Redone' if redo else 'Undone'}: {len(s.added_vias)} added "
            f"via(s) on “{s.name}”.", 3000)
        self._sync_whatif_punch_undo_buttons()
        return True

    def _sync_whatif_punch_undo_buttons(self) -> None:
        s = self._whatif_selected()
        ok = s is not None and self._whatif_punch_undo_available()
        undo, redo = self._whatif_punch_stacks(s) if s else ([], [])
        for attr, stack in (("_whatif_punch_undo_btn", undo),
                            ("_whatif_punch_redo_btn", redo)):
            b = getattr(self, attr, None)
            if b is not None:
                b.setEnabled(ok and bool(stack))

    def _whatif_punch_changed(self, s) -> None:
        """The scenario's vias changed: its result no longer belongs to it."""
        if getattr(self, "_whatif_base", None) is not None:
            self._whatif_set_view("base")
        if s.status != W.STATUS_NOT_RUN:
            s.status = W.STATUS_NOT_RUN
            s.summary = {}
            s.base_fingerprint = None
            s.error = ""
        loaded = getattr(self, "_whatif_loaded", None)
        if loaded is not None and loaded[0] == s.id:
            self._whatif_loaded = None
        self._whatif_rows_cache = {}
        self._whatif_mark_unsaved()
        self._refresh_whatif_panel()
        self._refresh_whatif_punch_markers()

    # --- drawing -------------------------------------------------------------

    def _whatif_punch_shown(self):
        """The scenario whose added vias the Board shows, or ``None``:
        the selected one, while the Scenarios panel is open on the Board."""
        if not getattr(self, "_whatif_open", {}).get("board", False):
            return None
        if getattr(self, "_editor_mode", False):
            return None
        s = self._whatif_selected() if hasattr(self, "_whatifs") else None
        return s if s is not None and s.added_vias else None

    def _punch_marker_runs(self):
        if (getattr(self, "_whatif_view", "base") == "swipe"
                and self._whatif_open.get("board") and not getattr(self, "_editor_mode", False)):
            ref = self._board_reference_scenario()
            if ref and ref.added_vias:
                yield ref, "left"
        s = self._whatif_punch_shown()
        if s:
            yield s, "right"

    def _whatif_punch_marker_sig(self) -> tuple:
        return tuple((side, s.id, self._whatif_punch_clearance(s),
                      tuple((v.x_mm, v.y_mm, v.diameter_mm) for v in s.added_vias))
                     for s, side in self._punch_marker_runs())

    def _whatif_punch_marker_groups(self) -> list:
        """Show each scenario's added pads and drills on its side of Swipe."""
        self._whatif_punch_drawn_sig = self._whatif_punch_marker_sig()
        return [group for s, side in self._punch_marker_runs()
                for group in self._punch_markers_for(s, side)]

    def _punch_markers_for(self, s, side):
        from fypa.gl_mesh_viewer import MarkerGroup
        xs = np.array([v.x_mm for v in s.added_vias], dtype=np.float64)
        ys = np.array([v.y_mm for v in s.added_vias], dtype=np.float64)
        zs = np.zeros_like(xs)
        pads = np.array([v.diameter_mm for v in s.added_vias])
        holes = np.array([v.hole_diameter_mm for v in s.added_vias])
        keep = pads + 2.0 * self._whatif_punch_clearance(s)
        return [
            # The repour clearance: a hollow ring where other nets' copper
            # is cut back to.
            MarkerGroup(xs=xs, ys=ys, zs=zs, color="#00000000",
                        symbol="o", size=14, edge_color=self._PUNCH_COLOR,
                        edge_width=1.2, world_diameters_mm=keep,
                        min_pixel_diameter=self._PUNCH_MIN_PX * 1.4,
                        occludable=False, swipe_side=side),
            MarkerGroup(xs=xs, ys=ys, zs=zs, color=self._PUNCH_COLOR,
                        symbol="o", size=10, edge_color="#000000",
                        edge_width=1.0, world_diameters_mm=pads,
                        min_pixel_diameter=self._PUNCH_MIN_PX,
                        occludable=False, swipe_side=side),
            MarkerGroup(xs=xs, ys=ys, zs=zs, color=self._PUNCH_DRILL_COLOR,
                        symbol="o", size=4, edge_color=self._PUNCH_DRILL_COLOR,
                        edge_width=0.0, world_diameters_mm=holes,
                        min_pixel_diameter=self._PUNCH_MIN_PX * 0.4,
                        occludable=False, swipe_side=side),
        ]

    def _refresh_whatif_punch_markers(self) -> None:
        """Re-push the markers without rebuilding the heatmap. Before the
        first render there is nothing to add to - that render draws them."""
        gl = getattr(self, "_gl_viewer", None)
        cached = getattr(self, "_non_editor_marker_groups", None)
        if gl is None or not hasattr(gl, "set_markers") or cached is None:
            return
        gl.set_markers(list(cached) + self._editor_marker_groups()
                       + self._whatif_punch_marker_groups())
