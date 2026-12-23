# Layout and editing workflow adapted from FYTA's scenarios_tab.py and
# scenario_setup.py at ee12e84 for electrical results. AGPL-3.0-or-later, see NOTICE.
"""One design selection shared by Properties, Scenarios, the menu bar and Board."""
from __future__ import annotations

import logging

from PySide6.QtCore import QSignalBlocker, Qt
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QAbstractItemView, QComboBox, QHBoxLayout, QHeaderView, QInputDialog, QLabel,
    QMessageBox, QPushButton, QSizePolicy, QSplitter, QStackedWidget, QTableWidget,
    QTableWidgetItem, QVBoxLayout, QWidget,
)

from fypa import whatif as W
from fypa.viewer.plain_text import plain
from fypa.viewer.table_export import viewer_table_export
from fypa.viewer.theme import _T

_log = logging.getLogger(__name__)


def _button(row, title, callback):
    button = QPushButton(title)
    button.clicked.connect(lambda: callback())
    row.addWidget(button)
    return button


class ScenariosMixin:
    def _build_scenarios_tab(self):
        page = QWidget()
        layout = QVBoxLayout(page)
        actions = QHBoxLayout()
        actions.addWidget(QLabel("<b>Compare node</b>"))
        self._scenario_node = QComboBox()
        self._scenario_node.setMinimumWidth(130)
        self._scenario_node.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self._scenario_node.currentIndexChanged.connect(self._refresh_scenario_overview)
        actions.addWidget(self._scenario_node, 1)
        self._scenario_new = _button(actions, "New scenario…", self._on_whatif_new)
        self._scenario_copy = _button(actions, "Duplicate…", self._on_whatif_duplicate)
        self._scenario_rename = _button(actions, "Rename…", self._rename_scenario)
        self._scenario_delete = _button(actions, "Delete", self._on_whatif_delete)
        layout.addLayout(actions)
        split = QSplitter(Qt.Vertical)
        split.setChildrenCollapsible(False)
        layout.addWidget(split, 1)
        table = self._scenario_overview = QTableWidget(0, 7)
        table.setHorizontalHeaderLabels([
            "Design", "Changes from base", "Drop (mV)", "Δ (mV)", "Margin (mV)", "Loss (W)", "Status"])
        table.setSelectionBehavior(QAbstractItemView.SelectRows)
        table.setSelectionMode(QAbstractItemView.SingleSelection)
        table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        table.setWordWrap(False)
        table.setAlternatingRowColors(True)
        table.verticalHeader().hide()
        table.verticalHeader().setDefaultSectionSize(38)
        header = table.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.ResizeToContents)
        header.setMinimumSectionSize(95)
        header.setSectionResizeMode(0, QHeaderView.Interactive)
        header.setSectionResizeMode(1, QHeaderView.Stretch)
        table.setColumnWidth(0, 175)
        table.currentCellChanged.connect(self._pick_scenario_row)
        split.addWidget(table)

        detail = QWidget()
        body = QVBoxLayout(detail)
        body.setContentsMargins(0, 6, 0, 0)
        row = QHBoxLayout()
        self._scenario_description = QLabel()
        self._scenario_description.setTextFormat(Qt.PlainText)
        self._scenario_description.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        row.addWidget(self._scenario_description, 1)
        _button(row, "Properties", self._show_scenario_properties)
        self._scenario_punch = _button(row, "Punch vias…", self._scenario_show_vias)
        self._scenario_promote = _button(row, "Make this the base…", self._on_whatif_apply)
        body.addLayout(row)
        row = QHBoxLayout()
        self._scenario_run = _button(row, "Run Scenario", self._on_solve_requested)
        self._scenario_show = _button(row, "Show on Board", self._show_scenario_board)
        self._scenario_compare = _button(row, "Compare on Board", lambda: self._show_scenario_board("swipe"))
        self._scenario_change = _button(row, "Change from design", lambda: self._show_scenario_board("diff"))
        row.addStretch(1)
        self._scenario_export = viewer_table_export(self, self._whatif_table, "Scenario")
        row.addWidget(self._scenario_export.make_button())
        body.addLayout(row)
        self._scenario_detail_layout = body
        split.addWidget(detail)
        split.setSizes([180, 420])
        return page

    def _scenario_status(self, s):
        if s is None:
            if not self._whatif_base_is_solved():
                return "Not run"
            return "Out of date" if getattr(self, "_solve_stale", False) else "Solved"
        if s.id == self._whatif_running_id:
            return "Running…"
        if s.status == W.STATUS_FAILED:
            return "Failed"
        if s.status != W.STATUS_OK:
            return "Not run"
        if not self._whatif_has_result(s):
            return "Missing result"
        if s.is_stale(self._whatif_base_fp) or self._scenario_status(None) != "Solved":
            return "Out of date"
        return "Solved"

    def _scenario_comparable(self, s):
        """Only compare an older solve after explicitly opening that result."""
        if s is None or not self._whatif_base_is_solved():
            return False
        status = self._scenario_status(s)
        return status == "Solved" or (status == "Out of date"
                                      and s is self._whatif_selected()
                                      and self._whatif_view != "base")

    def _board_reference_scenario(self):
        return self._whatif_by_id(self._board_reference[0]) if self._board_reference else None

    def _board_reference_pair(self):
        """Only Board's left mesh and signed changes use the alternate reference."""
        if self._board_reference is not None:
            return self._board_reference[1:]
        return self._whatif_base_pair()

    def _board_reference_options(self):
        """Filter on saved status. Check the actual mesh only when a run is chosen."""
        active = self._whatif_selected()
        if active and self._scenario_status(active) == "Solved":
            return [s for s in self._whatifs if s is not active and self._scenario_status(s) == "Solved"]
        return []

    def _set_board_reference(self, sid):
        """Switch the reference without replacing the active solve or the project base."""
        if self._whatif_running_id or getattr(self, "_solve_worker", None) is not None:
            return
        selected = self._whatif_selected()
        if not self._scenario_comparable(selected):
            return
        reference = None
        if sid is not None:
            from fypa.viewer.scenario_mesh import comparable_layers

            other = next((s for s in self._board_reference_options() if s.id == sid), None)
            if other is None:
                self.statusBar().showMessage("Choose another solved scenario.", 6000)
                return
            pair = self._whatif_read_result(other)
            if pair is None:
                self.statusBar().showMessage(f"Could not open {other.name}. Run the scenario again.", 6000)
                return
            if not comparable_layers((self.solution, self.metadata), pair):
                self.statusBar().showMessage("These results have different layers or nets.", 6000)
                return
            reference = (sid, *pair)
        self._board_reference = reference
        view = self._whatif_view
        if view in ("swipe", "diff"):
            if not self._scenario_field_supported(self.mode_combo.currentText(), (self.solution, self.metadata)):
                view = "whatif"
                self.statusBar().showMessage(
                    "The reference has no temperature results. Showing the scenario alone.", 6000)
            self._whatif_set_view(view, force=True)
        else:
            self._refresh_whatif_panel()

    def _swap_board_comparison(self):
        ref = self._board_reference_scenario()
        if ref is not None and self._whatif_view in ("swipe", "diff"):
            self._select_scenario(ref.id)

    def _scenario_changes(self, s):
        return W.describe_changes(s, self._solve_settings,
                                  (self._whatif_base_pair()[1] or {}).get("stackup"))

    def _scenario_base_rows(self):
        sol, meta = self._whatif_base_pair()
        cache = self._whatif_rows_cache
        key = ("__base__", id(sol))
        if key not in cache:
            rows = self._whatif_node_rows_for(sol, meta)
            cache[key] = rows
            cache[("__base_summary__", id(sol))] = W.summarise(rows, sol)
        return cache[key]

    def _scenario_report_rows(self):
        """Snapshot whole-board results before the report worker starts."""
        if not self._whatifs:
            return []
        rows = []
        base_drop = None
        for s in (None, *self._whatifs):
            status = self._scenario_status(s)
            summary = {}
            if status == "Solved":
                if s is None:
                    self._scenario_base_rows()
                    key = ("__base_summary__", id(self._whatif_base_pair()[0]))
                    summary = self._whatif_rows_cache[key]
                    base_drop = summary.get("worst_drop_v")
                else:
                    summary = s.summary
                    if not summary:
                        # Earlier project files can lack summary fields.
                        previous = self._whatif_loaded
                        try:
                            pair = self._whatif_load(s)
                            if pair:
                                summary = W.summarise(self._whatif_node_rows_for(*pair), pair[0])
                            else:
                                status = "Missing result"
                        finally:
                            self._whatif_loaded = previous
            drop = summary.get("worst_drop_v")
            delta = drop - base_drop if s and drop is not None and base_drop is not None else None
            rows.append({
                "name": s.name if s else "Base design", "status": status,
                "changes": self._scenario_changes(s) if s else [],
                "worst_drop_v": drop, "delta_drop_v": delta,
                "worst_margin_v": summary.get("worst_margin_v"),
                "copper_loss_w": summary.get("copper_loss_w"),
            })
        return rows

    def _scenario_focus_rows(self, rows):
        nets = self._global_focus_nets()
        if nets is None:
            return rows
        return [r for r in rows if r.get("net") in nets or self._global_focus_allows_rail(r.get("rail"))]

    def _scenario_reading(self, s, base_rows, node):
        if self._scenario_status(s) != "Solved":
            return {}
        if s is None:
            rows = base_rows
            summary = self._whatif_rows_cache.get(("__base_summary__", id(self._whatif_base_pair()[0])), {})
        else:
            summary = s.summary
            # The default whole-board overview needs only the saved headlines.
            # Sample each full result lazily when a node or rail is requested.
            if node is None and self._global_focus_nets() is None and summary:
                return summary
            selected = self._whatif_loaded
            try:
                pair = self._whatif_rows(s)
            finally:
                self._whatif_loaded = selected
            if pair is None:
                return {}
            rows = self._scenario_focus_rows(pair[1])
        if self._global_focus_nets() is not None or not summary:
            summary = W.summarise(rows)
        if node is None:
            return summary
        pin = next((r for r in rows if W.node_key(r) == node), {})
        return dict(summary, worst_drop_v=pin.get("drop"), worst_margin_v=pin.get("margin"),
                    voltage=pin.get("voltage"))

    def _refresh_scenario_overview(self, *_):
        if (not hasattr(self, "_scenarios_tab_index")
                or self.tabs.currentIndex() != self._scenarios_tab_index):
            return
        from fypa.viewer.whatif_panel import _fmt, _fmt_delta
        active = self._whatif_selected()
        busy = self._whatif_running_id is not None
        active_status = self._scenario_status(active)
        old_run = active is not None and active_status == "Out of date"
        for b in (self._scenario_copy, self._scenario_rename, self._scenario_delete,
                  self._scenario_promote):
            b.setEnabled(active is not None and not busy)
        self._scenario_new.setEnabled(self._whatif_new_btn.isEnabled())
        self._scenario_punch.setEnabled(self._whatif_base_is_solved() and not busy)
        self._scenario_run.setText("Run Scenario" if active else "Run")
        self._scenario_run.setEnabled(not busy and self._has_design_to_solve())
        self._scenario_show.setText("Show previous run" if old_run else "Show on Board")
        self._scenario_show.setEnabled(not busy and (active_status == "Solved" or old_run))
        comparable = self._scenario_comparable(active)
        ref = self._board_reference_scenario()
        against = ref.name if ref else "Base design"
        self._scenario_compare.setToolTip(plain(f"Swipe between {against} and this scenario in 2D"))
        self._scenario_change.setText("Change" if ref else "Change from design")
        self._scenario_change.setToolTip(plain(f"Show the signed change from {against} on Board"))
        for btn in (self._scenario_compare, self._scenario_change):
            btn.setEnabled(comparable and not busy)
        desc = "Base design"
        if active:
            desc = " · ".join(filter(None, [active.name, active.notes, active.error]))
        if old_run:
            desc += " · Out of date. Run Scenario to include this result in the overview."
        self._scenario_description.setText(desc)
        self._scenario_description.setToolTip(plain(desc))
        rows = []
        if self._whatif_base_is_solved():
            try:
                rows = self._scenario_focus_rows(self._scenario_base_rows())
            except Exception:
                _log.warning("Could not sample base design", exc_info=True)
        combo = self._scenario_node
        keep = combo.currentData()
        with QSignalBlocker(combo):
            combo.clear()
            combo.addItem("Worst cases", None)
            for r in rows:
                label = f"{r.get('designator')}.{r.get('pad') or '?'} ({r.get('terminal')}) · {r.get('net')}"
                combo.addItem(label, W.node_key(r))
                if W.node_key(r) == keep:
                    combo.setCurrentIndex(combo.count() - 1)
        node = combo.currentData()
        table = self._scenario_overview
        t = _T()
        with QSignalBlocker(table):
            table.setHorizontalHeaderLabels([
                "Design", "Changes from base", "Drop (mV)", "Δ (mV)", "Margin (mV)",
                "Voltage (V)" if node else "Loss (W)", "Status"])
            table.setRowCount(len(self._whatifs) + 1)
            reference = None
            for i, s in enumerate([None, *self._whatifs]):
                status = self._scenario_status(s)
                try:
                    values = self._scenario_reading(s, rows, node)
                except Exception:
                    _log.warning("Could not sample scenario", exc_info=True)
                    values = {}
                drop = values.get("worst_drop_v")
                if s is None:
                    reference = drop
                delta = drop - reference if s and drop is not None and reference is not None else None
                cells = [s.name if s else "Base design",
                         " · ".join(self._scenario_changes(s)) if s else "—",
                         _fmt(drop, 1e3), _fmt_delta(delta, 1e3),
                         _fmt(values.get("worst_margin_v"), 1e3),
                         _fmt(values.get("voltage" if node else "copper_loss_w")), status]
                for col, value in enumerate(cells):
                    item = QTableWidgetItem(value or "—")
                    item.setToolTip(plain(value))
                    if col == 0:
                        item.setData(Qt.UserRole, s.id if s else None)
                        font = item.font()
                        font.setBold(True)
                        item.setFont(font)
                    if 2 <= col <= 5:
                        item.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
                    if col == 6:
                        colour = {"Solved": "ok", "Failed": "err", "Out of date": "warn_fg"}.get(status, "fg_hint")
                        item.setForeground(QColor(t[colour]))
                    table.setItem(i, col, item)
                if s is active:
                    table.setCurrentCell(i, 0)

    def _pick_scenario_row(self, row, *_):
        if row >= 0:
            self._select_scenario(self._scenario_overview.item(row, 0).data(Qt.UserRole))

    def _select_scenario(self, sid):
        if self._whatif_running_id or getattr(self, "_solve_worker", None) is not None:
            return
        s = self._whatif_by_id(sid)
        if s is not None and getattr(self, "_editor_mode", False):
            self._editor_toggle_btn.setChecked(False)
        self._whatif_punch_disarm()
        if self._board_reference and s is self._board_reference_scenario():
            # Selecting the other side in the title bar is the same as Swap.
            # Keep both live results, including runs held only in memory.
            previous = self._whatif_selected()
            self._whatif_loaded = self._board_reference
            self._board_reference = ((previous.id, self.solution, self.metadata)
                                     if previous and self._whatif_view != "base" else None)
        if s is None or self._scenario_status(s) != "Solved":
            self._board_reference = None
        self._whatif_selected_id = s.id if s else None
        view = "base"
        if s and self._scenario_status(s) == "Solved":
            view = self._whatif_view if self._whatif_view in ("swipe", "diff") else "whatif"
        self._whatif_set_view(view, force=view != "base")

    def _ask_scenario_name(self, title, initial, old=None):
        while True:
            value, ok = QInputDialog.getText(self, title, "Name", text=initial)
            if not ok:
                return None
            initial = value.strip()
            taken = {"base design", *(s.name.casefold() for s in self._whatifs if s is not old)}
            if initial and initial.casefold() not in taken:
                return initial
            QMessageBox.warning(self, title, "Choose a unique name for this scenario.")

    def _rename_scenario(self):
        s = self._whatif_selected()
        if s:
            name = self._ask_scenario_name("Rename scenario", s.name, s)
            if name:
                s.name = name
                self._whatif_mark_unsaved()
                self._refresh_whatif_panel()

    def _scenario_show_vias(self):
        if getattr(self, "_editor_mode", False):
            self._editor_toggle_btn.setChecked(False)
        self.tabs.setCurrentIndex(self._heatmap_tab_index)
        self._set_whatif_panel_visible(True, where="board")
        self._set_whatif_punch_armed(True)

    def _show_scenario_board(self, view="whatif"):
        self._whatif_set_view(view if self._whatif_selected() else "base")
        self.tabs.setCurrentIndex(self._heatmap_tab_index)

    def _show_scenario_properties(self):
        self.tabs.setCurrentIndex(self._properties_tab_index)

    def _scenario_properties(self, base):
        pane = QWidget()
        layout = QVBoxLayout(pane)
        layout.setContentsMargins(6, 6, 0, 0)
        row = QHBoxLayout()
        row.addWidget(QLabel("<b>Editing</b>"))
        self._scenario_editing = QComboBox()
        self._scenario_editing.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self._scenario_editing.activated.connect(
            lambda i: self._select_scenario(self._scenario_editing.itemData(i)))
        row.addWidget(self._scenario_editing, 1)
        self._scenario_add = _button(row, "New scenario…", self._on_whatif_new)
        self._scenario_count = _button(row, "Changes", self._toggle_scenario_changes)
        self._scenario_count.setCheckable(True)
        layout.addLayout(row)
        self._scenario_edits = QTableWidget(0, 2)
        self._scenario_edits.setHorizontalHeaderLabels(["Changes from base", ""])
        self._scenario_edits.verticalHeader().hide()
        self._scenario_edits.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self._scenario_edits.horizontalHeader().setSectionResizeMode(0, QHeaderView.Stretch)
        self._scenario_edits.setColumnWidth(1, 38)
        self._scenario_edits.cellClicked.connect(self._focus_scenario_change)
        self._scenario_edits.verticalHeader().setDefaultSectionSize(28)
        layout.addWidget(self._scenario_edits)
        self._scenario_reset = _button(row, "Reset all", self._reset_scenario)
        self._scenario_inputs = QStackedWidget()
        self._scenario_inputs.addWidget(base)
        self._scenario_form = None
        layout.addWidget(self._scenario_inputs, 1)
        self._sync_scenario_properties()
        return pane

    def _sync_scenario_properties(self):
        if not hasattr(self, "_scenario_inputs"):
            return
        combo = self._scenario_editing
        with QSignalBlocker(combo):
            combo.clear()
            combo.addItem("Base design", None)
            for s in self._whatifs:
                combo.addItem(s.name, s.id)
                if s.id == self._whatif_selected_id:
                    combo.setCurrentIndex(combo.count() - 1)
        self._scenario_add.setEnabled(self._whatif_new_btn.isEnabled())
        s = self._whatif_selected()
        form = self._scenario_form
        if form and (form._scenario is not s or form._base is not self._solve_settings
                     or form.snapshot != self._scenario_snapshot(s)):
            self._scenario_inputs.removeWidget(form)
            form.deleteLater()
            self._scenario_form = None
        if s is not None and self._scenario_form is None:
            form = self._whatif_edit_dialog(s, inline=True)
            form.snapshot = self._scenario_snapshot(s)
            self._scenario_inputs.addWidget(form)
            self._scenario_form = form
        self._scenario_inputs.setCurrentIndex(int(s is not None))
        self._toggle_scenario_changes()
        self._fill_scenario_changes()

    @staticmethod
    def _scenario_snapshot(s):
        return (s.name, s.notes, dict(s.settings_overrides), dict(s.stackup_thickness_mm),
                dict(s.layer_resistivity))

    def _toggle_scenario_changes(self):
        active = self._whatif_selected() is not None
        self._scenario_count.setVisible(active)
        self._scenario_reset.setVisible(active)
        self._scenario_edits.setVisible(active and self._scenario_count.isChecked())

    def _fill_scenario_changes(self):
        s = self._whatif_selected()
        if not s:
            return
        form = self._scenario_form
        controls = [form._edits[k] for k, *_ in W.TUNABLE_FIELDS if k in s.settings_overrides]
        controls.extend(form._thk_edits.get(k) for k in sorted(s.stackup_thickness_mm))
        controls.extend(form._rho_edits.get(k) for k in sorted(s.layer_resistivity))
        lines = self._scenario_changes(s)
        self._scenario_reset.setEnabled(bool(lines))
        self._scenario_count.setText(f"{len(lines)} change" + ("" if len(lines) == 1 else "s"))
        table = self._scenario_edits
        table.setRowCount(len(lines))
        table.setFixedHeight(table.horizontalHeader().sizeHint().height() + 3 + 28 * min(len(lines), 5))
        self._scenario_targets = controls
        for row, line in enumerate(lines):
            item = QTableWidgetItem(line)
            item.setToolTip(plain(line))
            table.setItem(row, 0, item)
            if table.cellWidget(row, 1) is not None:
                continue
            reset = QPushButton("↺")
            reset.setAccessibleName("Restore the base value")
            reset.setToolTip("Restore the base value")
            reset.clicked.connect(lambda checked=False, r=row: self._reset_scenario_change(r))
            table.setCellWidget(row, 1, reset)

    def _focus_scenario_change(self, row, col):
        if col != 0:
            return
        if row >= len(self._scenario_targets):
            self.tabs.setCurrentIndex(self._heatmap_tab_index)
            self._set_whatif_panel_visible(True, where="board")
        elif (widget := self._scenario_targets[row]) is not None:
            widget.setFocus()
            self._scenario_form.scroll.ensureWidgetVisible(widget)

    def _reset_scenario_change(self, row):
        if row >= len(self._scenario_targets):
            self._reset_scenario(vias_only=True)
            return
        widget = self._scenario_targets[row]
        if isinstance(widget, QComboBox):
            widget.setCurrentIndex(0)
        elif widget is not None:
            widget.clear()

    def _reset_scenario(self, vias_only=False):
        s = self._whatif_selected()
        if not s:
            return
        question = "Remove all added vias" if vias_only else "Reset all changes"
        if QMessageBox.question(self, "Changes from base", plain(f"{question} in “{s.name}”?")) != QMessageBox.Yes:
            return
        if not vias_only:
            s.settings_overrides.clear()
            s.stackup_thickness_mm.clear()
            s.layer_resistivity.clear()
            self._whatif_punch_stacks(s)[0].clear()
            self._whatif_punch_stacks(s)[1].clear()
        else:
            self._whatif_punch_record(s)
        s.added_vias.clear()
        s.via_clearance_mm = None
        self._whatif_punch_changed(s)

    def _scenario_form_valid(self):
        form = getattr(self, "_scenario_form", None)
        if form is None or not form._error.text():
            return True
        self._show_scenario_properties()
        QMessageBox.warning(self, "Invalid scenario", plain(form._error.text()))
        return False

    def _scenario_edited(self, form):
        if form is not self._scenario_form:
            return
        try:
            form._apply()
        except ValueError as exc:
            form._error.setText(plain(str(exc)))
            return
        form._error.clear()
        form.snapshot = self._scenario_snapshot(form._scenario)
        self._scenario_inputs_changed(form)

    def _scenario_inputs_changed(self, form):
        if form.inputs_changed:
            # A via undo must never restore a solve for different physics.
            for stack in self._whatif_punch_stacks(form._scenario):
                for snapshot in stack:
                    snapshot["status"] = W.STATUS_NOT_RUN
                    snapshot["summary"] = {}
                    snapshot["base_fingerprint"] = None
            self._whatif_loaded = None
            self._whatif_rows_cache = {}
            if self._whatif_view != "base":
                self._whatif_set_view("base")
        self._whatif_mark_unsaved()
        self._refresh_whatif_panel()
