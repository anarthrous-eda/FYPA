"""The Run chooser: which loads to solve in this run, and which get a
copper-sensitivity field (the Fixes tab's Copper ROI).

Shown by Run / F5 while Settings > Run and copper sensitivity > "Choose which
loads to solve when Run is pressed" is on. The loads are listed by rail (the
net a load's + pin is on). An unticked load is left out of the run: it draws
no current, and a rail left with no load is left out too (see
``fypa.altium.loader._flag_open_loop_rails``), so a run of one rail meshes
and solves that rail and its return only. The choice is kept for the window's
design and reaches the solve through ``SolveSettings.loads_off`` /
``sensitivity_loads_off``.

The choice is stored as what is *off*, so a load added since is solved (and
ranked) until it is unticked.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QCheckBox,
    QDialog,
    QDialogButtonBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QPushButton,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
)

log = logging.getLogger(__name__)

_COL_NAME, _COL_CURRENT, _COL_ROI = 0, 1, 2


@dataclass(frozen=True)
class RunChoice:
    """Loads (labels, "U5" / "U7#1") left out of the run, and left without
    a copper-sensitivity field, for one design."""
    design: str = ""
    loads_off: frozenset[str] = field(default_factory=frozenset)
    sensitivity_off: frozenset[str] = field(default_factory=frozenset)


@dataclass(frozen=True)
class LoadRow:
    label: str
    rail: str
    current_a: float | None = None


def run_loads(view) -> list[LoadRow]:
    """The loads a solve of ``view``'s design would have: the design's SINKs
    with the window's own (editor) setup applied, labelled as the solve
    labels them. Falls back to the last solve's list if that can't be
    built."""
    loaded = getattr(view, "_loaded_project", None)
    if loaded is not None:
        try:
            return _loads_from_loaded(view, loaded)
        except Exception:  # noqa: BLE001 - the metadata list will do
            log.debug("Run chooser: listing loads from the design failed",
                      exc_info=True)
    return _loads_from_metadata(getattr(view, "metadata", None) or {})


def _loads_from_loaded(view, loaded) -> list[LoadRow]:
    from fypa.altium.annotations import SinkSpec
    from fypa.altium.loader import (
        _sink_rail_name,
        clone_loaded_for_edit,
        directive_label,
    )
    project = getattr(view, "_project", None)
    eds = list(getattr(project, "editor_directives", None) or [])
    if eds:
        from fypa.editor_directives import apply_editor_directives
        loaded = clone_loaded_for_edit(loaded)
        apply_editor_directives(loaded, eds)
    nets = loaded.extracted.nets
    rows, seen = [], set()
    for d in loaded.annotations.directives:
        if not isinstance(d, SinkSpec):
            continue
        label = directive_label(d)
        if label.upper() in seen:
            continue
        seen.add(label.upper())
        rows.append(LoadRow(label, _sink_rail_name(d, nets),
                            float(d.current)))
    return rows


def _loads_from_metadata(metadata: dict) -> list[LoadRow]:
    rows, seen = [], set()
    for d in metadata.get("directives") or []:
        if d.get("role") != "SINK":
            continue
        label = str(d.get("label") or d.get("designator") or "?")
        if label.upper() in seen:
            continue
        seen.add(label.upper())
        pins = ((d.get("terminals") or {}).get("P") or {}).get("pins") or []
        rail = str(pins[0].get("net")) if pins else "?"
        value = d.get("value")
        rows.append(LoadRow(label, rail,
                            float(value) if value is not None else None))
    return rows


def solved_choice(metadata: dict | None) -> tuple:
    """``(loads_off, sensitivity_loads_off, copper_sensitivity,
    sensitivity_per_rail)`` the shown result was solved with (labels
    upper-cased). A result from before the chooser solved every load with a
    field per load."""
    rc = (metadata or {}).get("run_choice")
    if not isinstance(rc, dict):
        return (frozenset(), frozenset(), True, False)
    return (frozenset(str(k).upper() for k in rc.get("loads_off") or ()),
            frozenset(str(k).upper()
                      for k in rc.get("sensitivity_loads_off") or ()),
            bool(rc.get("copper_sensitivity", True)),
            bool(rc.get("sensitivity_per_rail", False)))


def wanted_choice(choice: RunChoice, sensitivity_on: bool,
                  per_rail: bool) -> tuple:
    """:func:`solved_choice`'s tuple for a solve run with ``choice`` and
    these Settings."""
    return (frozenset(k.upper() for k in choice.loads_off),
            frozenset(k.upper() for k in choice.sensitivity_off),
            bool(sensitivity_on), bool(per_rail))


def _fmt_amps(a: float | None) -> str:
    if a is None:
        return ""
    return f"{a:.3g} A" if abs(a) >= 1 else f"{a * 1000:.3g} mA"


class RunChooserDialog(QDialog):
    """Tick the loads to solve (the name column) and the loads to rank copper
    for (the Copper ROI column). Rails tick all their loads at once."""

    def __init__(self, parent, loads: list[LoadRow], choice: RunChoice,
                 sensitivity_on: bool) -> None:
        super().__init__(parent)
        self.setWindowTitle("Run: choose loads")
        self._sens_on = bool(sensitivity_on)
        self._syncing = False
        lay = QVBoxLayout(self)

        intro = QLabel(
            "Tick the loads to solve in this run. An unticked load draws no "
            "current, and a rail left with no ticked load is left out "
            "too, so the run meshes and solves less copper."
            + (" <b>Copper ROI</b> picks the loads that get a "
               "copper-sensitivity field for the Fixes tab - each one costs "
               "an extra solve." if self._sens_on else
               " Copper sensitivity is off in Settings > Run and copper "
               "sensitivity, so no Copper ROI is computed."))
        intro.setWordWrap(True)
        lay.addWidget(intro)

        self._filter = QLineEdit()
        self._filter.setPlaceholderText("Filter loads or rails")
        self._filter.textChanged.connect(self._apply_filter)
        lay.addWidget(self._filter)

        tree = QTreeWidget()
        tree.setColumnCount(3)
        tree.setHeaderLabels(["Load (by rail)", "Current", "Copper ROI"])
        tree.setColumnHidden(_COL_ROI, not self._sens_on)
        tree.header().setSectionResizeMode(_COL_NAME, QHeaderView.Stretch)
        tree.setUniformRowHeights(True)
        self._tree = tree
        by_rail: dict[str, list[LoadRow]] = {}
        for row in loads:
            by_rail.setdefault(row.rail, []).append(row)
        off = {k.upper() for k in choice.loads_off}
        sens_off = {k.upper() for k in choice.sensitivity_off}
        for rail in sorted(by_rail, key=str.upper):
            members = by_rail[rail]
            total = sum(r.current_a or 0.0 for r in members)
            top = QTreeWidgetItem([f"{rail}  ({len(members)})",
                                   _fmt_amps(total), ""])
            top.setFlags(top.flags() | Qt.ItemIsUserCheckable
                         | Qt.ItemIsAutoTristate)
            for r in sorted(members, key=lambda r: r.label.upper()):
                it = QTreeWidgetItem([r.label, _fmt_amps(r.current_a), ""])
                it.setData(_COL_NAME, Qt.UserRole, r.label)
                it.setFlags(it.flags() | Qt.ItemIsUserCheckable)
                it.setCheckState(_COL_NAME, Qt.Unchecked
                                 if r.label.upper() in off else Qt.Checked)
                it.setCheckState(_COL_ROI, Qt.Unchecked
                                 if r.label.upper() in sens_off
                                 else Qt.Checked)
                top.addChild(it)
            # No explicit tick on the rail: Qt's auto-tristate derives it
            # from the loads (in every column), and setting one would push
            # it down onto them.
            tree.addTopLevelItem(top)
            self._sync_rail_roi(top)
            self._sync_roi_enabled(top)
        if len(loads) <= 60:
            tree.expandAll()
        tree.resizeColumnToContents(_COL_CURRENT)
        tree.itemChanged.connect(self._on_item_changed)
        lay.addWidget(tree, 1)

        btns = QHBoxLayout()
        for text, fn in (("Select all", lambda: self._set_all(_COL_NAME, True)),
                         ("Select none", lambda: self._set_all(_COL_NAME, False))):
            b = QPushButton(text)
            b.clicked.connect(fn)
            btns.addWidget(b)
        if self._sens_on:
            btns.addSpacing(16)
            for text, fn in (
                    ("Copper ROI for all",
                     lambda: self._set_all(_COL_ROI, True)),
                    ("Copper ROI for none",
                     lambda: self._set_all(_COL_ROI, False))):
                b = QPushButton(text)
                b.clicked.connect(fn)
                btns.addWidget(b)
        btns.addStretch(1)
        lay.addLayout(btns)

        self._summary = QLabel()
        lay.addWidget(self._summary)
        self._dont_ask = QCheckBox(
            "Don't ask again - solve every load (turn back on in Settings > "
            "Run and copper sensitivity)")
        lay.addWidget(self._dont_ask)

        box = QDialogButtonBox(QDialogButtonBox.Cancel)
        self._run_btn = box.addButton("Run", QDialogButtonBox.AcceptRole)
        self._run_btn.setDefault(True)
        box.accepted.connect(self.accept)
        box.rejected.connect(self.reject)
        lay.addWidget(box)
        self._update_summary()
        self.resize(560, 560)

    # --- state ---------------------------------------------------------------

    def _leaves(self):
        for i in range(self._tree.topLevelItemCount()):
            top = self._tree.topLevelItem(i)
            for j in range(top.childCount()):
                yield top, top.child(j)

    def choice(self, design: str) -> RunChoice:
        off, sens_off = set(), set()
        for _top, it in self._leaves():
            label = it.data(_COL_NAME, Qt.UserRole)
            if it.checkState(_COL_NAME) != Qt.Checked:
                off.add(label)
            if it.checkState(_COL_ROI) != Qt.Checked:
                sens_off.add(label)
        return RunChoice(design, frozenset(off), frozenset(sens_off))

    def dont_ask_again(self) -> bool:
        return self._dont_ask.isChecked()

    # --- ticking -------------------------------------------------------------

    def _set_all(self, col: int, on: bool) -> None:
        state = Qt.Checked if on else Qt.Unchecked
        self._syncing = True
        try:
            for top, it in self._leaves():
                it.setCheckState(col, state)
            for i in range(self._tree.topLevelItemCount()):
                top = self._tree.topLevelItem(i)
                self._sync_rail_roi(top)
                self._sync_roi_enabled(top)
        finally:
            self._syncing = False
        self._update_summary()

    def _on_item_changed(self, item: QTreeWidgetItem, col: int) -> None:
        if self._syncing:
            return
        self._syncing = True
        try:
            if col == _COL_ROI:
                if item.parent() is None:      # a rail: all its loads
                    state = item.checkState(_COL_ROI)
                    if state == Qt.PartiallyChecked:
                        state = Qt.Checked
                    for j in range(item.childCount()):
                        item.child(j).setCheckState(_COL_ROI, state)
                    self._sync_rail_roi(item)
                else:
                    self._sync_rail_roi(item.parent())
            top = item if item.parent() is None else item.parent()
            self._sync_roi_enabled(top)
        finally:
            self._syncing = False
        self._update_summary()

    def _sync_rail_roi(self, top: QTreeWidgetItem) -> None:
        states = {top.child(j).checkState(_COL_ROI)
                  for j in range(top.childCount())}
        top.setCheckState(_COL_ROI, states.pop() if len(states) == 1
                          else Qt.PartiallyChecked)

    def _sync_roi_enabled(self, top: QTreeWidgetItem) -> None:
        """A load left out of the run has no field to compute: say so on its
        Copper ROI tick, which is kept for when the load is ticked again
        (and not counted in the summary meanwhile)."""
        for j in range(top.childCount()):
            it = top.child(j)
            solved = it.checkState(_COL_NAME) == Qt.Checked
            it.setToolTip(_COL_ROI, "" if solved else
                          "Not solved in this run, so no Copper ROI")

    def _update_summary(self) -> None:
        n = solved = roi = 0
        for _top, it in self._leaves():
            n += 1
            if it.checkState(_COL_NAME) == Qt.Checked:
                solved += 1
                if it.checkState(_COL_ROI) == Qt.Checked:
                    roi += 1
        text = f"{solved} of {n} load(s) ticked to solve"
        if self._sens_on:
            text += f"; {roi} of them with Copper ROI"
        if not solved:
            text += " - nothing to run."
        self._summary.setText(text)
        self._run_btn.setEnabled(solved > 0)
        self._run_btn.setToolTip("" if solved else
                                 "No load is ticked, so there is nothing to run.")

    def _apply_filter(self, text: str) -> None:
        needle = text.strip().upper()
        for i in range(self._tree.topLevelItemCount()):
            top = self._tree.topLevelItem(i)
            rail_hit = not needle or needle in top.text(_COL_NAME).upper()
            any_child = False
            for j in range(top.childCount()):
                it = top.child(j)
                hit = rail_hit or needle in it.text(_COL_NAME).upper()
                it.setHidden(not hit)
                any_child = any_child or hit
            top.setHidden(not any_child)
            if needle and any_child:
                top.setExpanded(True)


def ask_run_choice(parent, loads: list[LoadRow], choice: RunChoice,
                   sensitivity_on: bool) -> tuple[RunChoice, bool] | None:
    """Show the chooser. ``(choice, don't ask again)`` on Run, None on
    Cancel."""
    dlg = RunChooserDialog(parent, loads, choice, sensitivity_on)
    if dlg.exec() != QDialog.Accepted:
        return None
    return dlg.choice(choice.design), dlg.dont_ask_again()
