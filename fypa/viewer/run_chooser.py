"""The Run chooser: which loads to solve in this run, which regulators'
output copper to solve, and which loads get a copper-sensitivity field (the
Fixes tab's Copper ROI).

Shown by Run / F5 while Settings > Solver > Run and copper sensitivity > "Choose which
loads to solve when Run is pressed" is on. The loads are shown as the power
tree they sit in: each supply rail (a net a SOURCE drives) at the root, with
the loads on it, the regulators it feeds and the series parts (ferrites,
sense resistors) it passes through, each leading on to the rail beyond. A
rail with no source of its own and nothing feeding it is a root of its own.
Ticking any branch ticks every load beneath it.

An unticked load is left out of the run: it draws no current, and a rail
left with no load is left out too (see
``fypa.altium.loader._flag_open_loop_rails``) - so unticking a supply rail
leaves out it, its regulators and everything they feed.

A regulator with **Output copper** unticked is lumped: its output rail and
everything beyond it are not meshed, and the regulator is solved as a fixed
load on its input rail drawing what the ticked loads beyond it would (see
``fypa.altium.loader._run_choice_exclusions``). That is how a run solves
just the supply rails.

The choice is kept for the window's design and reaches the solve through
``SolveSettings.loads_off`` / ``regulators_lumped`` /
``sensitivity_loads_off``. It is stored as what is *off*, so a load or
regulator added since is solved (and ranked) until it is unticked.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field

from PySide6.QtCore import Qt
from PySide6.QtGui import QBrush, QPalette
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
from fypa.viewer.plain_text import plain

log = logging.getLogger(__name__)

_COL_NAME, _COL_CURRENT, _COL_ROI, _COL_COPPER = 0, 1, 2, 3

# Item data roles.
_ROLE_LOAD = Qt.UserRole              # a load row's label
_ROLE_KIND = Qt.UserRole + 1          # a branch row's kind
_ROLE_REG = Qt.UserRole + 2           # a regulator row's label
_ROLE_AMPS = Qt.UserRole + 3          # a load's current (A) or None
_ROLE_GAIN = Qt.UserRole + 4          # a regulator's (gain, quiescent A)


@dataclass(frozen=True)
class RunChoice:
    """For one design: loads (labels, "U5" / "U7#1") left out of the run,
    loads left without a copper-sensitivity field, and regulators whose
    output copper is left out (lumped into a load on their input)."""
    design: str = ""
    loads_off: frozenset[str] = field(default_factory=frozenset)
    sensitivity_off: frozenset[str] = field(default_factory=frozenset)
    lumped: frozenset[str] = field(default_factory=frozenset)


@dataclass(frozen=True)
class LoadRow:
    label: str
    rail: str
    current_a: float | None = None


@dataclass(frozen=True)
class SupplyRow:
    """A SOURCE: drives ``net`` at ``voltage``."""
    label: str
    net: str
    voltage: float | None = None


@dataclass(frozen=True)
class RegulatorRow:
    """A REGULATOR: draws from ``in_net``, drives ``out_net``. Its input
    draws ``gain`` x its output current plus ``quiescent_a``."""
    label: str
    in_net: str
    out_net: str
    voltage: float | None = None
    gain: float | None = None
    quiescent_a: float = 0.0


@dataclass(frozen=True)
class SeriesRow:
    """A conducting series part (ferrite, sense resistor) between two nets."""
    label: str
    p_net: str
    n_net: str


@dataclass
class PowerSetup:
    loads: list[LoadRow] = field(default_factory=list)
    supplies: list[SupplyRow] = field(default_factory=list)
    regulators: list[RegulatorRow] = field(default_factory=list)
    series: list[SeriesRow] = field(default_factory=list)


@dataclass
class TreeNode:
    """One row of the chooser: a ``"rail"``, a ``"regulator"`` or
    ``"series"`` link to the rail beyond, or a ``"load"``."""
    kind: str
    label: str
    detail: str = ""
    load: LoadRow | None = None
    children: list[TreeNode] = field(default_factory=list)
    reg: RegulatorRow | None = None

    def loads(self) -> list[LoadRow]:
        if self.load is not None:
            return [self.load]
        return [ld for c in self.children for ld in c.loads()]


# --- the design's power setup ----------------------------------------------------

def power_setup(view) -> PowerSetup:
    """The sources, regulators, series parts and loads a solve of ``view``'s
    design would have: the design's directives with the window's own
    (editor) setup applied, labelled as the solve labels them. Falls back to
    the last solve's list if that can't be built."""
    loaded = getattr(view, "_loaded_project", None)
    if loaded is not None:
        try:
            return _setup_from_loaded(view, loaded)
        except Exception:  # noqa: BLE001 - the metadata list will do
            log.debug("Run chooser: reading the design's setup failed",
                      exc_info=True)
    return _setup_from_metadata(getattr(view, "metadata", None) or {})


def run_loads(view) -> list[LoadRow]:
    """The loads alone (see :func:`power_setup`)."""
    return power_setup(view).loads


def _term_net(term, nets) -> str | None:
    for pin in getattr(term, "pins", ()) or ():
        idx = getattr(pin, "net_index", -1)
        if 0 <= idx < len(nets):
            return str(nets[idx].name)
    return None


def _rail_of(p_net: str | None, n_net: str | None) -> str | None:
    """The rail a part's + / - pair sits on: its + net, or its - net when
    the + side is ground (an inverting regulator's output, a load on a
    negative rail)."""
    from fypa.topology.net_aliases import is_gnd_alias
    if p_net and is_gnd_alias(p_net) and n_net:
        return n_net
    return p_net


def _num(v) -> float | None:
    return float(v) if isinstance(v, (int, float)) else None


def _setup_from_loaded(view, loaded) -> PowerSetup:
    from fypa.altium.annotations import (
        OPEN_SERIES_OHMS,
        RegulatorSpec,
        ResistorSpec,
        SinkSpec,
        SourceSpec,
    )
    from fypa.altium.loader import clone_loaded_for_edit, directive_label
    project = getattr(view, "_project", None)
    eds = list(getattr(project, "editor_directives", None) or [])
    if eds:
        from fypa.editor_directives import apply_editor_directives
        loaded = clone_loaded_for_edit(loaded)
        apply_editor_directives(loaded, eds)
    nets = loaded.extracted.nets
    out = PowerSetup()
    seen: set[str] = set()
    # Not filtered on solve_excluded: the last run's unticked loads carry it,
    # and they must still be listed to be ticked again.
    for d in loaded.annotations.directives:
        label = directive_label(d)
        if isinstance(d, SinkSpec):
            if label.upper() in seen:
                continue
            seen.add(label.upper())
            rail = _rail_of(_term_net(d.p, nets), _term_net(d.n, nets))
            out.loads.append(LoadRow(label, rail or "?", float(d.current)))
        elif isinstance(d, SourceSpec):
            net = _rail_of(_term_net(d.p, nets), _term_net(d.n, nets))
            if net:
                out.supplies.append(SupplyRow(label, net, float(d.voltage)))
        elif isinstance(d, RegulatorSpec):
            a = _rail_of(_term_net(d.in_p, nets), _term_net(d.in_n, nets))
            b = _rail_of(_term_net(d.out_p, nets), _term_net(d.out_n, nets))
            if a and b:
                out.regulators.append(RegulatorRow(
                    label, a, b, float(d.voltage), float(d.gain),
                    float(d.quiescent_current or 0.0)))
        elif isinstance(d, ResistorSpec):
            if (d.resistance >= OPEN_SERIES_OHMS
                    or getattr(d, "reverse_open", False)):
                continue
            a, b = _term_net(d.p, nets), _term_net(d.n, nets)
            if a and b and a != b:
                out.series.append(SeriesRow(label, a, b))
    return out


def _md_net(d: dict, terminal: str) -> str | None:
    pins = ((d.get("terminals") or {}).get(terminal) or {}).get("pins") or []
    return str(pins[0].get("net")) if pins and pins[0].get("net") else None


def _setup_from_metadata(metadata: dict) -> PowerSetup:
    out = PowerSetup()
    seen: set[str] = set()
    for d in metadata.get("directives") or []:
        role = d.get("role")
        label = str(d.get("label") or d.get("designator") or "?")
        value = _num(d.get("value"))
        if role == "SINK":
            if label.upper() in seen:
                continue
            seen.add(label.upper())
            rail = _rail_of(_md_net(d, "P"), _md_net(d, "N"))
            out.loads.append(LoadRow(label, rail or "?", value))
        elif role == "SOURCE":
            net = _rail_of(_md_net(d, "P"), _md_net(d, "N"))
            if net:
                out.supplies.append(SupplyRow(label, net, value))
        elif role == "REGULATOR":
            a = _rail_of(_md_net(d, "IN_P"), _md_net(d, "IN_N"))
            b = _rail_of(_md_net(d, "OUT_P"), _md_net(d, "OUT_N"))
            if a and b:
                out.regulators.append(RegulatorRow(
                    label, a, b, value, _num(d.get("gain")),
                    _num(d.get("quiescent_current")) or 0.0))
        elif role == "RESISTOR" and not d.get("is_open"):
            a, b = _md_net(d, "P"), _md_net(d, "N")
            if a and b and a != b:
                out.series.append(SeriesRow(label, a, b))
    return out


def _loads_from_metadata(metadata: dict) -> list[LoadRow]:
    return _setup_from_metadata(metadata).loads


# --- the tree ----------------------------------------------------------------------

def _fmt_v(v: float | None) -> str:
    return "" if v is None else f"{v:.4g} V"


def build_power_tree(setup: PowerSetup) -> list[TreeNode]:
    """The chooser's tree: supply rails first (by name), then any rail with
    loads that no source reaches. Each net appears once - a rail fed twice
    sits under the first feed found - and branches with no load beneath
    them are left out (they have nothing to tick)."""
    loads_by_net: dict[str, list[LoadRow]] = {}
    for ld in setup.loads:
        loads_by_net.setdefault(ld.rail, []).append(ld)
    regs_by_in: dict[str, list[RegulatorRow]] = {}
    for r in setup.regulators:
        regs_by_in.setdefault(r.in_net, []).append(r)
    series_adj: dict[str, list[tuple[str, str]]] = {}
    for s in setup.series:
        series_adj.setdefault(s.p_net, []).append((s.label, s.n_net))
        series_adj.setdefault(s.n_net, []).append((s.label, s.p_net))
    sources_by_net: dict[str, list[SupplyRow]] = {}
    for s in setup.supplies:
        sources_by_net.setdefault(s.net, []).append(s)
    placed: set[str] = set()

    def rail(net: str) -> TreeNode:
        placed.add(net)
        srcs = sources_by_net.get(net, [])
        detail = ", ".join(f"{s.label} {_fmt_v(s.voltage)}".strip()
                           for s in srcs)
        node = TreeNode("rail", net, detail)
        for ld in sorted(loads_by_net.get(net, []),
                         key=lambda x: x.label.upper()):
            node.children.append(TreeNode("load", ld.label, load=ld))
        for r in sorted(regs_by_in.get(net, []),
                        key=lambda x: x.label.upper()):
            if r.out_net in placed:
                continue        # its output already sits under another feed
            link = TreeNode("regulator", r.label,
                            f"{_fmt_v(r.voltage)} → {r.out_net}".strip(),
                            reg=r)
            link.children.append(rail(r.out_net))
            node.children.append(link)
        for label, other in sorted(series_adj.get(net, []),
                                   key=lambda x: x[0].upper()):
            if other in placed:
                continue
            link = TreeNode("series", label, f"→ {other}")
            link.children.append(rail(other))
            node.children.append(link)
        return node

    roots = [rail(net) for net in sorted(sources_by_net, key=str.upper)
             if net not in placed]
    for net in sorted(loads_by_net, key=str.upper):
        if net not in placed:
            orphan = rail(net)
            orphan.detail = (orphan.detail + "; " if orphan.detail else "") \
                + "no source reaches it"
            roots.append(orphan)

    def prune(node: TreeNode) -> TreeNode | None:
        if node.kind == "load":
            return node
        node.children = [c for c in (prune(c) for c in node.children)
                         if c is not None]
        return node if node.children else None

    return [r for r in (prune(r) for r in roots) if r is not None]


# --- comparing with the shown result -------------------------------------------------

def solved_choice(metadata: dict | None) -> tuple:
    """``(loads_off, sensitivity_loads_off, copper_sensitivity,
    sensitivity_per_rail, regulators_lumped)`` the shown result was solved
    with (labels upper-cased). A result from before the chooser solved every
    load and regulator, with a field per load."""
    rc = (metadata or {}).get("run_choice")
    if not isinstance(rc, dict):
        return (frozenset(), frozenset(), True, False, frozenset())
    return (frozenset(str(k).upper() for k in rc.get("loads_off") or ()),
            frozenset(str(k).upper()
                      for k in rc.get("sensitivity_loads_off") or ()),
            bool(rc.get("copper_sensitivity", True)),
            bool(rc.get("sensitivity_per_rail", False)),
            frozenset(str(k).upper()
                      for k in rc.get("regulators_lumped") or ()))


def wanted_choice(choice: RunChoice, sensitivity_on: bool,
                  per_rail: bool) -> tuple:
    """:func:`solved_choice`'s tuple for a solve run with ``choice`` and
    these Settings."""
    return (frozenset(k.upper() for k in choice.loads_off),
            frozenset(k.upper() for k in choice.sensitivity_off),
            bool(sensitivity_on), bool(per_rail),
            frozenset(k.upper() for k in choice.lumped))


def _fmt_amps(a: float | None) -> str:
    if a is None:
        return ""
    return f"{a:.3g} A" if abs(a) >= 1 else f"{a * 1000:.3g} mA"


# --- the dialog ----------------------------------------------------------------------

_KIND_PREFIX = {"regulator": "⤷ ", "series": "↔ "}


def _aggregate(states) -> Qt.CheckState:
    """A branch's tick from its children's: all ticked, none, or partly."""
    seen = set(states)
    if seen == {Qt.Checked}:
        return Qt.Checked
    if not seen or seen == {Qt.Unchecked}:
        return Qt.Unchecked
    return Qt.PartiallyChecked


class RunChooserDialog(QDialog):
    """Tick the loads to solve (the name column), the loads to rank copper
    for (the Copper ROI column) and the regulators whose output copper is
    solved (the Output copper column). A rail, regulator or series row's
    tick sets every load beneath it.

    The branch ticks are kept by this dialog, not by Qt's auto-tristate:
    that re-derived every branch from all the loads beneath it on each
    paint and fired a change signal per load and per branch above it, so on
    a board with hundreds of loads one click took seconds."""

    def __init__(self, parent, setup: PowerSetup | list[LoadRow],
                 choice: RunChoice, sensitivity_on: bool) -> None:
        super().__init__(parent)
        if not isinstance(setup, PowerSetup):
            setup = PowerSetup(loads=list(setup))
        self.setWindowTitle("Run: choose loads")
        self._sens_on = bool(sensitivity_on)
        self._syncing = False
        lay = QVBoxLayout(self)

        intro = QLabel(
            "Tick the loads to solve in this run. The tree follows the "
            "power: each supply rail, the loads on it, and the regulators "
            "and series parts it feeds. An unticked load draws no current; "
            "a rail left with no ticked load is left out too, and so is "
            "whatever feeds only it - so the run meshes and solves less "
            "copper. Untick a regulator's <b>Output copper</b> to solve it "
            "as a fixed load on its input instead: its output rail and "
            "everything beyond are not meshed, but their ticked loads still "
            "draw current through it. <b>Supply rails only</b> does that "
            "for every regulator, so only the rails a source drives are "
            "solved."
            + (" <b>Copper ROI</b> picks the loads that get a "
               "copper-sensitivity field for the Fixes tab - each one costs "
               "an extra solve." if self._sens_on else
               " Copper sensitivity is off in Settings > Solver > Run and copper "
               "sensitivity, so no Copper ROI is computed."))
        intro.setWordWrap(True)
        lay.addWidget(intro)

        self._filter = QLineEdit()
        self._filter.setPlaceholderText("Filter loads, rails or parts")
        self._filter.textChanged.connect(self._apply_filter)
        lay.addWidget(self._filter)

        tree = QTreeWidget()
        tree.setColumnCount(4)
        tree.setHeaderLabels(["Rail / part / load", "Load current",
                              "Copper ROI", "Output copper"])
        tree.setColumnHidden(_COL_ROI, not self._sens_on)
        tree.header().setSectionResizeMode(_COL_NAME, QHeaderView.Stretch)
        tree.header().setStretchLastSection(False)
        tree.setUniformRowHeights(True)
        self._tree = tree
        self._dim = QBrush(self.palette().color(QPalette.Disabled,
                                                QPalette.Text))
        self._off = {k.upper() for k in choice.loads_off}
        self._sens_off = {k.upper() for k in choice.sensitivity_off}
        self._lumped = {k.upper() for k in choice.lumped}
        roots = build_power_tree(setup)
        for node in roots:
            tree.addTopLevelItem(self._make_item(node))
        n_loads = len(setup.loads)
        if n_loads <= 60:
            tree.expandAll()
        else:
            for i in range(tree.topLevelItemCount()):
                tree.topLevelItem(i).setExpanded(True)
        for col in (_COL_CURRENT, _COL_ROI, _COL_COPPER):
            tree.resizeColumnToContents(col)
        tree.itemChanged.connect(self._on_item_changed)
        lay.addWidget(tree, 1)

        btns = QHBoxLayout()
        for text, fn, tip in (
                ("Select all", lambda: self._set_all(_COL_NAME, True), ""),
                ("Select none", lambda: self._set_all(_COL_NAME, False), "")):
            b = QPushButton(text)
            b.clicked.connect(fn)
            btns.addWidget(b)
        btns.addSpacing(16)
        for text, fn, tip in (
                ("Supply rails only", self._supply_rails_only,
                 "Untick Output copper on every regulator a supply rail "
                 "feeds: only the rails a source drives (and the series "
                 "parts on them) are meshed, and each regulator draws its "
                 "loads' current from them as a fixed load."),
                ("All copper", self._all_copper,
                 "Tick Output copper on every regulator: every rail with a "
                 "ticked load is solved.")):
            b = QPushButton(text)
            b.setToolTip(plain(tip))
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
        self._summary.setWordWrap(True)
        lay.addWidget(self._summary)
        self._dont_ask = QCheckBox(
            "Don't ask again - solve every load (turn back on in Settings > "
            "Solver > Run and copper sensitivity)")
        lay.addWidget(self._dont_ask)

        box = QDialogButtonBox(QDialogButtonBox.Cancel)
        self._run_btn = box.addButton("Run", QDialogButtonBox.AcceptRole)
        self._run_btn.setDefault(True)
        box.accepted.connect(self.accept)
        box.rejected.connect(self.reject)
        lay.addWidget(box)
        self._refresh()
        self.resize(760, 640)

    def _make_item(self, node: TreeNode) -> QTreeWidgetItem:
        if node.kind == "load":
            ld = node.load
            it = QTreeWidgetItem([ld.label, _fmt_amps(ld.current_a), "", ""])
            it.setData(_COL_NAME, _ROLE_LOAD, ld.label)
            it.setData(_COL_NAME, _ROLE_AMPS, ld.current_a)
            it.setFlags(it.flags() | Qt.ItemIsUserCheckable)
            it.setCheckState(_COL_NAME, Qt.Unchecked
                             if ld.label.upper() in self._off else Qt.Checked)
            it.setCheckState(_COL_ROI, Qt.Unchecked
                             if ld.label.upper() in self._sens_off
                             else Qt.Checked)
            return it
        n = len(node.loads())
        text = _KIND_PREFIX.get(node.kind, "") + node.label
        if node.detail:
            text += f"  ({node.detail})"
        if node.kind == "rail":
            text += f"  · {n} load{'s' if n != 1 else ''}"
        it = QTreeWidgetItem([text, "", "", ""])
        it.setData(_COL_NAME, _ROLE_KIND, node.kind)
        it.setToolTip(_COL_NAME, plain({
            "rail": "A rail. Unticking it unticks every load on it and "
                    "beyond it.",
            "regulator": "A regulator fed from the rail above. Unticking it "
                         "unticks every load on its output.",
            "series": "A series part (ferrite, sense resistor) to the net "
                      "beyond. Unticking it unticks every load past it.",
        }.get(node.kind, "")))
        it.setFlags(it.flags() | Qt.ItemIsUserCheckable)
        for child in node.children:
            it.addChild(self._make_item(child))
        # The branch's ticks follow the loads beneath (see _sync_up).
        for col in (_COL_NAME, _COL_ROI):
            it.setCheckState(col, _aggregate(
                it.child(j).checkState(col) for j in range(it.childCount())))
        if node.reg is not None:
            reg = node.reg
            it.setData(_COL_NAME, _ROLE_REG, reg.label)
            it.setData(_COL_NAME, _ROLE_GAIN, (reg.gain, reg.quiescent_a))
            it.setCheckState(_COL_COPPER, Qt.Unchecked
                             if reg.label.upper() in self._lumped
                             else Qt.Checked)
            it.setToolTip(_COL_COPPER, (
                "Ticked: this regulator's output rail and everything beyond "
                "it are meshed and solved.\nUnticked: they are not; the "
                "regulator is solved as a fixed load on its input rail, "
                "drawing gain x the current of the ticked loads beyond it "
                "(their copper losses are left out)."))
        return it

    # --- walking the tree ------------------------------------------------------

    def _items(self):
        stack = [self._tree.topLevelItem(i)
                 for i in range(self._tree.topLevelItemCount())]
        while stack:
            it = stack.pop()
            yield it
            stack.extend(it.child(j) for j in range(it.childCount()))

    def _leaves(self):
        return (it for it in self._items()
                if it.data(_COL_NAME, _ROLE_LOAD) is not None)

    def _regulators(self):
        return (it for it in self._items()
                if it.data(_COL_NAME, _ROLE_REG) is not None)

    # --- state ---------------------------------------------------------------

    def choice(self, design: str) -> RunChoice:
        off, sens_off = set(), set()
        for it in self._leaves():
            label = it.data(_COL_NAME, _ROLE_LOAD)
            if it.checkState(_COL_NAME) != Qt.Checked:
                off.add(label)
            if it.checkState(_COL_ROI) != Qt.Checked:
                sens_off.add(label)
        lumped = {it.data(_COL_NAME, _ROLE_REG) for it in self._regulators()
                  if it.checkState(_COL_COPPER) != Qt.Checked}
        return RunChoice(design, frozenset(off), frozenset(sens_off),
                         frozenset(lumped))

    def dont_ask_again(self) -> bool:
        return self._dont_ask.isChecked()

    # --- ticking -------------------------------------------------------------

    def _quiet(self):
        """Change ticks without each change re-entering _on_item_changed."""
        dlg = self

        class _Quiet:
            def __enter__(self):
                dlg._syncing = True
                dlg._tree.blockSignals(True)

            def __exit__(self, *exc):
                dlg._tree.blockSignals(False)
                dlg._syncing = False
                return False
        return _Quiet()

    def _set_all(self, col: int, on: bool) -> None:
        state = Qt.Checked if on else Qt.Unchecked
        with self._quiet():
            for it in self._items():
                it.setCheckState(col, state)
        self._refresh()

    def _set_copper(self, want) -> None:
        """Set each regulator's Output copper tick to ``want(item, nested)``,
        ``nested`` being whether another regulator sits above it."""
        with self._quiet():
            for it, nested in self._regulator_depths():
                it.setCheckState(_COL_COPPER, want(it, nested))
        self._refresh()

    def _regulator_depths(self):
        stack = [(self._tree.topLevelItem(i), False)
                 for i in range(self._tree.topLevelItemCount())]
        while stack:
            it, under = stack.pop()
            is_reg = it.data(_COL_NAME, _ROLE_REG) is not None
            if is_reg:
                yield it, under
            stack.extend((it.child(j), under or is_reg)
                         for j in range(it.childCount()))

    def _supply_rails_only(self) -> None:
        self._set_copper(
            lambda _it, nested: Qt.Checked if nested else Qt.Unchecked)

    def _all_copper(self) -> None:
        self._set_copper(lambda _it, _nested: Qt.Checked)

    def _on_item_changed(self, item: QTreeWidgetItem, col: int) -> None:
        if self._syncing:
            return
        if col in (_COL_NAME, _COL_ROI):
            with self._quiet():
                if item.childCount():
                    state = item.checkState(col)
                    if state == Qt.PartiallyChecked:
                        state = Qt.Checked
                    self._sync_down(item, col, state)
                self._sync_up(item.parent(), col)
        self._refresh()

    def _sync_down(self, item: QTreeWidgetItem, col: int,
                   state: Qt.CheckState) -> None:
        stack = [item]
        while stack:
            it = stack.pop()
            it.setCheckState(col, state)
            stack.extend(it.child(j) for j in range(it.childCount()))

    def _sync_up(self, parent: QTreeWidgetItem | None, col: int) -> None:
        while parent is not None:
            state = _aggregate(parent.child(j).checkState(col)
                               for j in range(parent.childCount()))
            if parent.checkState(col) == state:
                return              # nothing above changes either
            parent.setCheckState(col, state)
            parent = parent.parent()

    # --- the summary, lumped estimates and dimming -----------------------------

    def _refresh(self) -> None:
        """One pass over the tree: the counts, each lumped regulator's
        estimated input current, and the rows a lumped regulator leaves
        unmeshed dimmed."""
        counts = {"n": 0, "solved": 0, "roi": 0, "lumped": 0}

        def walk(it: QTreeWidgetItem, lumped_by: str | None) -> float | None:
            """The current ``it``'s branch draws from the rail above it
            (amps; None when a gain is unknown)."""
            it.setForeground(_COL_NAME, self._dim if lumped_by
                             else QBrush())
            label = it.data(_COL_NAME, _ROLE_LOAD)
            if label is not None:
                counts["n"] += 1
                on = it.checkState(_COL_NAME) == Qt.Checked
                if not on:
                    tip = "Not solved in this run, so no Copper ROI"
                elif lumped_by:
                    tip = (f"Its copper is not solved ({lumped_by} above is "
                           f"lumped), so no Copper ROI")
                else:
                    tip = ""
                it.setToolTip(_COL_ROI, plain(tip))
                it.setToolTip(_COL_NAME, (
                    plain(f"Not meshed: {lumped_by} above draws its current as a "
                    f"lumped load." if lumped_by and on else "")))
                if on:
                    counts["solved"] += 1
                    if not lumped_by and it.checkState(_COL_ROI) == Qt.Checked:
                        counts["roi"] += 1
                    return it.data(_COL_NAME, _ROLE_AMPS) or 0.0
                return 0.0
            reg = it.data(_COL_NAME, _ROLE_REG)
            lumps_here = (reg is not None and not lumped_by
                          and it.checkState(_COL_COPPER) != Qt.Checked)
            inner: float | None = 0.0
            for j in range(it.childCount()):
                got = walk(it.child(j), lumped_by or (reg if lumps_here
                                                      else None))
                inner = None if inner is None or got is None else inner + got
            if reg is None:
                return inner
            if lumped_by:
                it.setToolTip(_COL_COPPER, plain(f"Not meshed: {lumped_by} above "
                              f"is lumped."))
            gain, quiescent = it.data(_COL_NAME, _ROLE_GAIN) or (None, 0.0)
            if inner is None or gain is None:
                draw: float | None = None
            elif inner == 0.0:
                draw = 0.0                 # nothing ticked: left out
            else:
                draw = gain * inner + (quiescent or 0.0)
            if lumps_here and inner != 0.0:
                counts["lumped"] += 1
                it.setText(_COL_CURRENT, "lumped" if draw is None
                           else f"≈ {_fmt_amps(draw)} in")
                it.setToolTip(_COL_CURRENT, (
                    "Solved as a fixed load on its input rail drawing this "
                    "current: gain x the ticked loads beyond it, plus its "
                    "quiescent current. Copper losses beyond it are left "
                    "out."))
            else:
                it.setText(_COL_CURRENT, "")
                it.setToolTip(_COL_CURRENT, "")
            return draw

        with self._quiet():
            for i in range(self._tree.topLevelItemCount()):
                walk(self._tree.topLevelItem(i), None)

        n, solved = counts["n"], counts["solved"]
        text = f"{solved} of {n} load(s) ticked to solve"
        if counts["lumped"]:
            text += (f"; {counts['lumped']} regulator(s) lumped, so their "
                     f"output copper is not meshed")
        if self._sens_on:
            text += f"; {counts['roi']} load(s) with Copper ROI"
        if not solved:
            text += " - nothing to run."
        self._summary.setText(plain(text))
        self._run_btn.setEnabled(solved > 0)
        self._run_btn.setToolTip("" if solved else
                                 "No load is ticked, so there is nothing to run.")

    def _apply_filter(self, text: str) -> None:
        needle = text.strip().upper()

        def visit(it: QTreeWidgetItem, ancestor_hit: bool) -> bool:
            hit = ancestor_hit or not needle or needle in it.text(
                _COL_NAME).upper()
            any_child = False
            for j in range(it.childCount()):
                any_child = visit(it.child(j), hit) or any_child
            shown = hit or any_child
            it.setHidden(not shown)
            if needle and any_child:
                it.setExpanded(True)
            return shown

        for i in range(self._tree.topLevelItemCount()):
            visit(self._tree.topLevelItem(i), False)


def ask_run_choice(parent, setup: PowerSetup | list[LoadRow],
                   choice: RunChoice,
                   sensitivity_on: bool) -> tuple[RunChoice, bool] | None:
    """Show the chooser. ``(choice, don't ask again)`` on Run, None on
    Cancel."""
    dlg = RunChooserDialog(parent, setup, choice, sensitivity_on)
    if dlg.exec() != QDialog.Accepted:
        return None
    return dlg.choice(choice.design), dlg.dont_ask_again()
