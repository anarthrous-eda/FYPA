"""The Sources & Sinks tab's page: sources, regulators and sinks as a table.

A *Sources & regulators* sub-tab and a
*Sinks* sub-tab, each a table with Add / Duplicate / Remove and a form for
the selected row. Each pin field is a net → part → pins picker: a
searchable net (rails first), the parts on it (busiest first), and an
optional pin list (blank = every pin of that part on that net). Empty
fields fill themselves from the design (voltage from the net name, ground
from the part, a regulator's input from its one other rail). Schematic
directives appear locked, with **Override** to take them over.

There is no Apply: every committed change goes straight into the project
(see :mod:`fypa.viewer.tabs.sources_sinks`). A row with an error stays,
marked in its Issues column; Solve waits until it is fixed. Warnings (a
load on a rail nothing supplies yet) don't hold anything up. Series
elements stay on the Bridges tab.

:class:`AddEntryPanel` is the same form for one new row, beside the Topology
diagram, with Add / Cancel instead of live edits.
"""
from __future__ import annotations

import dataclasses
from collections.abc import Callable

from PySide6.QtCore import QSignalBlocker, Qt, Signal
from PySide6.QtGui import QColor, QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QCompleter,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QInputDialog,
    QLabel,
    QLineEdit,
    QProxyStyle,
    QPushButton,
    QScrollArea,
    QSplitter,
    QStyle,
    QTableWidget,
    QTableWidgetItem,
    QStackedWidget,
    QTabBar,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from fypa.autosetup import manual as M
from fypa.project_file import (
    MARKER_NAME_MAX,
    EditorDirective,
    clean_marker_name,
    ensure_marker_names,
)
from fypa.viewer.autosetup_dialog import format_value, parse_value
from fypa.viewer.pin_picker import PinPicker as _PinPicker
from fypa.viewer.plain_text import plain
from fypa.viewer.table_filter import TableColumnFilter
from fypa.viewer.theme import _T
from fypa.viewer.widgets import HelpBadge, _esc

_TOPOLOGIES = ("-", "BUCK", "BOOST", "BUCKBOOST", "INVERTER")

# Component-bound roles the tab owns (with the listed free markers); SERIES
# elements belong to the Bridges tab.
OWNED_ROLES = ("SOURCE", "SINK", "REGULATOR")


class _ListPopupStyle(QProxyStyle):
    """App style, but combo popups are scrolling lists that honour
    ``maxVisibleItems`` instead of Fusion's show-every-item menu."""

    def styleHint(self, hint, option=None, widget=None, returnData=None):
        if hint == QStyle.SH_ComboBox_Popup:
            return 0
        return super().styleHint(hint, option, widget, returnData)


class _NetCombo(QComboBox):
    """Editable, searchable net picker. ``picked(net)`` fires on a choice."""

    picked = Signal(str)

    def __init__(self, nets: list[str], *, allow_none: str | None = None) -> None:
        super().__init__()
        self.setEditable(True)
        self.setInsertPolicy(QComboBox.NoInsert)
        items = ([allow_none] if allow_none else []) + list(nets)
        self.addItems(items)
        comp = QCompleter(items, self)
        comp.setCaseSensitivity(Qt.CaseInsensitive)
        comp.setFilterMode(Qt.MatchContains)
        self.setCompleter(comp)
        self.lineEdit().setPlaceholderText("type to search")
        self._valid = set(items)
        self.activated.connect(lambda _i: self._emit())
        self.lineEdit().editingFinished.connect(self._emit)

    def _emit(self) -> None:
        text = self.currentText().strip()
        match = next((n for n in self._valid if n.lower() == text.lower()), None)
        if match is not None:
            if match != text:
                self.setEditText(match)
            self.picked.emit(match)

    def set_net(self, net: str | None) -> None:
        with QSignalBlocker(self):
            self.setEditText(net or "")

    def set_choices(self, nets: list[str], *, placeholder: str = "type to search") -> None:
        """Replace the offered nets (e.g. only the selected part's nets)."""
        with QSignalBlocker(self):
            cur = self.currentText()
            self.clear()
            self.addItems(nets)
            self.completer().model().setStringList(nets)
            self._valid = set(nets)
            self.setEditText(cur)
        self.lineEdit().setPlaceholderText(placeholder)


class _Editor(QWidget):
    """Fields for one supply or load. Emits ``changed`` after any edit."""

    changed = Signal()
    override = Signal()
    locate = Signal()

    def __init__(self, mode: str, view) -> None:
        super().__init__()
        self.mode = mode                    # "supply" | "load"
        self.view = view
        self.entry: M.Entry | None = None
        # Designators already a load on a directive's net (set by the page).
        self.taken: Callable[[EditorDirective], set[str]] = lambda _d: set()
        # Designators already on a directive's net in any role (load, source,
        # regulator): the load picker hides them unless "Show all parts".
        self.used: Callable[[EditorDirective], set[str]] = lambda _d: set()
        # Designator (upper) -> its net, for the Part list's parts on a net
        # shorted to the entry's (see _add_bridged_parts).
        self._bridged_on: dict[str, str] = {}
        t = _T()
        lay = QVBoxLayout(self)
        lay.setContentsMargins(8, 0, 0, 0)
        self._banner = QLabel("")
        self._banner.setWordWrap(True)
        self._banner.setTextFormat(Qt.RichText)
        lay.addWidget(self._banner)
        self._override_btn = QPushButton("🔓  Override - edit in FYPA")
        self._override_btn.setToolTip(
            "Copy this schematic directive into an editable FYPA one that "
            "replaces it on the next solve.")
        self._override_btn.clicked.connect(self.override.emit)
        lay.addWidget(self._override_btn)

        form = QFormLayout()
        nets = M.net_choices(view)
        self.type = QComboBox()
        self.type.addItems(M.SUPPLY_TYPES)
        self.type.setToolTip(
            "Source: an ideal supply (a connector, a bench supply).\n"
            "LDO: input current = output current.\n"
            "Switcher: input power = output power / efficiency.")
        self.type.currentTextChanged.connect(self._on_type)
        if mode == "supply":
            form.addRow("Type", self.type)
        self.net = _NetCombo(nets)
        self.net.picked.connect(self._on_net)
        form.addRow("Output net" if mode == "supply" else "Supply net", self.net)
        self.part = QComboBox()
        # Cap the popup at 20 rows with a scroll bar. Fusion ignores
        # maxVisibleItems for non-editable combos (it shows every item and
        # runs off screen), so give this combo the plain list popup the
        # editable net combos get. (A "combobox-popup: 0" stylesheet does
        # the same but draws the popup without a visible scroll bar.)
        self._part_style = _ListPopupStyle()
        self._part_style.setParent(self)
        self.part.setStyle(self._part_style)
        self.part.setMaxVisibleItems(20)
        self.part.activated.connect(self._on_part)
        # Loads: only the likely loads still free on the net (the Topology
        # tab's "+ SINK (n)" parts) unless "Show all parts" is ticked.
        self.show_all = QCheckBox("Show all parts")
        self.show_all.setToolTip(
            "Unticked: only ICs and connectors on this net that aren't already "
            "set up on it (the parts counted by the Topology tab's + SINK (n)).\n"
            "Ticked: every part with a pin on the net, e.g. a resistor as a sink.")
        self.show_all.toggled.connect(self._on_show_all)
        self.part_label = QLabel("Part")
        if mode == "load":
            # In a widget, not a bare layout, so the row can be hidden.
            self.part_row = QWidget()
            row = QHBoxLayout(self.part_row)
            row.setContentsMargins(0, 0, 0, 0)
            row.addWidget(self.part, 1)
            row.addWidget(self.show_all)
            form.addRow(self.part_label, self.part_row)
        else:
            self.part_row = self.part
            form.addRow(self.part_label, self.part)
        # Free markers: a name, and where it sits instead of a part (moved
        # on the Board).
        self.name = QLineEdit()
        self.name.setMaxLength(MARKER_NAME_MAX)
        self.name.setToolTip(
            "What this marker is called on the Topology tab, in the report "
            "and on the Board. Leave blank for an automatic name (SRC1, SNK2).")
        self.name.editingFinished.connect(self._on_name)
        self.name_label = QLabel("Name")
        form.addRow(self.name_label, self.name)
        self.location = QLabel("")
        self.location.setToolTip("Set on the Board: drag the marker there to "
                                 "move it, or onto other copper to change its net.")
        self.location_label = QLabel("Location")
        form.addRow(self.location_label, self.location)
        self.pins = _PinPicker()
        self.pins.setToolTip("Which of the part's pins on the net carry the "
                             "current: all of them, or a hand-picked set.")
        self.pins.changed.connect(self._on_pins)
        self.pins_label = QLabel("Output pins" if mode == "supply" else "Pins")
        form.addRow(self.pins_label, self.pins)
        self.value = QLineEdit()
        self.value.setPlaceholderText("e.g. 3.3 V" if mode == "supply" else "e.g. 250 mA")
        self.value.editingFinished.connect(self._on_value)
        self.value_label = QLabel("Voltage" if mode == "supply" else "Current")
        form.addRow(self.value_label, self.value)
        # Supplies: optional output range (PDN_V_TOL, or PDN_V_MIN / _MAX).
        self.v_range = QLineEdit()
        self.v_range.setPlaceholderText(
            "optional - 5%, 50 mV, +3/-5% or 3.1 to 3.5 V")
        self.v_range.setToolTip(
            "How far the output can sit from its voltage: a tolerance, or "
            "the lowest and highest output. Sinks are then checked at the "
            "nominal and at the ends of this range.")
        self.v_range.editingFinished.connect(self._on_v_range)
        self.v_range_label = QLabel("Output range")
        if mode == "supply":
            form.addRow(self.v_range_label, self.v_range)
        self.gnd = QComboBox()
        self.gnd.activated.connect(self._on_gnd)
        self.gnd.setToolTip(plain(f"The return path. {M.IDEAL_RETURN}: an ideal 0 V "
                            "return instead of copper (sources and sinks only)."))
        form.addRow("Ground", self.gnd)
        # Supplies: remote sense (PDN_SENSE_DES / _PINS, and the _N_ pair
        # on the ground net) - the part(s) whose pins the supply regulates at.
        self._sense_rows: list[tuple[QLabel, QComboBox, QLabel, _PinPicker]] = []
        for side, label, pins_label, tip in (
                ("p", "Sense at", "Sense pins",
                 "Where the supply holds its voltage. At its own pins (local "
                 "sense), or at a part on the output net - usually the load, "
                 "or the top resistor of a feedback divider tapped at the far "
                 "end. The supply's pins then rise by whatever the copper "
                 "drops on the way."),
                ("n", "Sense return at", "Return sense pins",
                 "Where the supply senses its return. At its own ground pins "
                 "(local), or at a part's pins on the ground net - the − "
                 "line of a remote-sense pair.")):
            combo = QComboBox()
            combo.setStyle(self._part_style)
            combo.setMaxVisibleItems(20)
            combo.setToolTip(plain(tip))
            combo.activated.connect(lambda _i, s=side: self._on_sense(s))
            lab = QLabel(label)
            picker = _PinPicker()
            picker.setToolTip("Which of the sense part's pins on the net are "
                              "the sense point: all of them, or a hand-picked set.")
            picker.changed.connect(lambda s=side: self._on_sense_pins(s))
            pins_lab = QLabel(pins_label)
            if mode == "supply":
                form.addRow(lab, combo)
                form.addRow(pins_lab, picker)
            self._sense_rows.append((lab, combo, pins_lab, picker))
        # The input net is one of the regulator's own nets - filled per part
        # in load(), so it can't be pointed at a net the part isn't on.
        self.in_net = _NetCombo([])
        self.in_net.setToolTip("The regulator's input: one of the selected "
                               "part's nets (its rails listed first).")
        self.in_net.picked.connect(self._on_in_net)
        self.in_net_label = QLabel("Input net")
        form.addRow(self.in_net_label, self.in_net)
        self.in_pins = _PinPicker()
        self.in_pins.changed.connect(self._on_in_pins)
        self.in_pins_label = QLabel("Input pins")
        form.addRow(self.in_pins_label, self.in_pins)
        self.eff = QLineEdit()
        self.eff.setPlaceholderText("90")
        self.eff.editingFinished.connect(self._on_eff)
        self.eff_label = QLabel("Efficiency (%)")
        form.addRow(self.eff_label, self.eff)
        self.topo = QComboBox()
        self.topo.addItems(_TOPOLOGIES)
        self.topo.activated.connect(self._on_topo)
        self.topo_label = QLabel("Topology")
        form.addRow(self.topo_label, self.topo)
        # A multi-phase switcher: per phase a power stage and an inductor,
        # as two comma-separated lists in phase order.
        self.phase_in = QLineEdit()
        self.phase_in.setPlaceholderText("optional - e.g. U10, U11, U12")
        self.phase_in.setToolTip(
            "Multi-phase only: each phase's power stage (DrMOS, or the "
            "controller itself for integrated FETs), in phase order. Its pins "
            "on the input net draw that phase's input current, its pins on "
            "GND carry the returns. With discrete FETs, each phase's "
            "high-side FET (and its low-side FET below). Leave empty for a "
            "single-phase regulator.")
        self.phase_in.editingFinished.connect(self._on_phases)
        self.phase_in_label = QLabel("Phase stages")
        form.addRow(self.phase_in_label, self.phase_in)
        self.phase_out = QLineEdit()
        self.phase_out.setPlaceholderText("optional - e.g. L10, L11, L12")
        self.phase_out.setToolTip(
            "Multi-phase only: each phase's inductor, in the same order. Its "
            "pins on the output net deliver that phase's share. The phases "
            "share the output current equally, as the controller's current "
            "balancing does, under the one output voltage.")
        self.phase_out.editingFinished.connect(self._on_phases)
        self.phase_out_label = QLabel("Phase inductors")
        form.addRow(self.phase_out_label, self.phase_out)
        self.phase_ret = QLineEdit()
        self.phase_ret.setPlaceholderText("discrete FETs only - e.g. Q11, Q21")
        self.phase_ret.setToolTip(
            "Discrete FETs only: each phase's low-side FET, same order. Its "
            "pins on GND carry that phase's returns, and Phase stages then "
            "lists the high-side FETs. Leave empty for DrMOS stages or a "
            "controller with integrated FETs.")
        self.phase_ret.editingFinished.connect(self._on_phases)
        self.phase_ret_label = QLabel("Phase low-side FETs")
        form.addRow(self.phase_ret_label, self.phase_ret)
        self.min_v = QLineEdit()
        self.min_v.setPlaceholderText("optional - flags the sink if its pins sag below")
        self.min_v.editingFinished.connect(self._on_min_v)
        self.min_v_label = QLabel("Min voltage")
        self.max_v = QLineEdit()
        self.max_v.setPlaceholderText("optional - flags the sink if its pins can rise above")
        self.max_v.editingFinished.connect(self._on_max_v)
        self.max_v_label = QLabel("Max voltage")
        if mode == "load":
            form.addRow(self.min_v_label, self.min_v)
            form.addRow(self.max_v_label, self.max_v)
        # Regulators: optional input limits (PDN_DROPOUT / PDN_VIN_MIN / _MAX),
        # checked against the solved input voltage.
        self._limit_edits: dict[str, QLineEdit] = {}
        self._limit_labels: list[QLabel] = []
        for attr, label, hint in (
                ("dropout", "Dropout",
                 "optional - input headroom above the output"),
                ("vin_min", "Input min", "optional - lowest input it accepts"),
                ("vin_max", "Input max", "optional - highest input it accepts")):
            edit = QLineEdit()
            edit.setPlaceholderText(hint)
            edit.editingFinished.connect(
                lambda a=attr: self._on_limit(a))
            lab = QLabel(label)
            self._limit_edits[attr] = edit
            self._limit_labels.append(lab)
            if mode == "supply":
                form.addRow(lab, edit)
        lay.addLayout(form)
        self.locate_btn = QPushButton("⌖  Show on Board")
        self.locate_btn.setToolTip(
            "Switch to the Board in editor mode, zoomed to this marker with "
            "it selected - move it or change its net there.")
        self.locate_btn.clicked.connect(self.locate.emit)
        lay.addWidget(self.locate_btn)
        self._filled = QLabel("")
        self._filled.setStyleSheet(f"color: {t['fg_muted']}; font-size: 8pt;")
        self._filled.setWordWrap(True)
        lay.addWidget(self._filled)
        lay.addStretch(1)
        self.load(None)

    # --- show an entry ---------------------------------------------------------

    def load(self, entry: M.Entry | None, filled: list[str] | None = None) -> None:
        self.entry = entry
        t = _T()
        has = entry is not None
        editable = has and not (entry and entry.locked)
        for w in (self.type, self.net, self.part, self.show_all, self.pins, self.value,
                  self.name,
                  self.gnd, self.in_net, self.in_pins, self.eff, self.topo, self.min_v,
                  self.max_v, self.v_range, *self._limit_edits.values(),
                  *(w for row in self._sense_rows for w in (row[1], row[3]))):
            w.setEnabled(editable)
        self._override_btn.setVisible(bool(entry and entry.locked))
        free = bool(entry and entry.is_free)
        # A free marker's net and location are the copper it sits on, and
        # it can't become a regulator: those stay on the Board.
        self.type.setEnabled(editable and not free)
        self.net.setEnabled(editable and not free)
        self.locate_btn.setVisible(free)
        if entry is None:
            self._banner.setText(f"<span style='color:{t['fg_muted']};'>Nothing "
                                 "selected - use Add.</span>")
            self._filled.setText("")
            self._sync_visibility()
            return
        if entry.locked:
            banner = "Defined in the schematic."
        elif free:
            banner = ("Free marker placed on the Board. Its net and location "
                      "are set there; its values can be edited here.")
        else:
            banner = ""
        self._banner.setText(
            f"<span style='color:{t['fg_muted']};'>{banner}</span>" if banner else "")
        d = entry.directive
        with QSignalBlocker(self.type):
            self.type.setCurrentText(M.supply_type(d) if self.mode == "supply" else "Source")
        self.net.set_net(d.p_net)
        self.location.setText(plain(M.free_marker_where(d, layer=True) if free else ""))
        with QSignalBlocker(self.name):
            self.name.setText((d.name or "") if free else "")
        if free:
            with QSignalBlocker(self.part):
                self.part.clear()
        else:
            self._fill_parts(d)
        part = self.view.part(d.designator) if d.designator else None
        self.pins.set_pins(M.pins_of(part, d.p_net), d.p_pins, d.p_net)
        self.in_net.set_choices(
            M.input_net_choices(self.view, part, d.p_net),
            placeholder="pick the part first" if part is None else "type to search")
        val = d.voltage if self.mode == "supply" else d.current
        self.value.setText(format_value(val, "voltage" if self.mode == "supply"
                                        else "current") if val is not None else "")
        self._fill_ground(d)
        self.in_net.set_net(d.in_p_net)
        self.in_pins.set_pins(M.pins_of(part, d.in_p_net), d.in_p_pins, d.in_p_net)
        self.eff.setText(f"{d.efficiency * 100:g}" if d.efficiency else "")
        with QSignalBlocker(self.topo):
            self.topo.setCurrentText(d.smps_topology or "-")
        self.phase_in.setText(", ".join(d.phase_in_des or []))
        self.phase_out.setText(", ".join(d.phase_out_des or []))
        self.phase_ret.setText(", ".join(d.phase_ret_des or []))
        self.min_v.setText(format_value(d.min_voltage, "voltage")
                           if d.min_voltage is not None else "")
        self.max_v.setText(format_value(d.max_voltage, "voltage")
                           if d.max_voltage is not None else "")
        self.v_range.setText(M.output_range_text(d))
        for attr, edit in self._limit_edits.items():
            v = getattr(d, attr)
            edit.setText(format_value(v, "voltage") if v is not None else "")
        if self.mode == "supply" and not free:
            self._fill_sense(d)
        self._sync_visibility()
        self._filled.setText(
            plain(f"Filled in from the design: {', '.join(filled)}." if filled else ""))

    def _add_bridged_parts(self, d, prefer: str) -> None:
        """After the parts on ``d``'s net, the ones on a net shorted to it
        (a SERIES element or an auto-bridge), under a separator and in
        another colour. Picking one moves the entry onto that part's net
        (:meth:`_on_part`): the solve finds a part's pads by net, and the
        short carries the current to the rest of the rail."""
        rows = M.parts_on_bridged_nets(self.view, d.p_net, prefer=prefer)
        if self.mode == "load" and not self.show_all.isChecked():
            # The same "likely load, not set up there yet" cut as the main
            # list, judged on the part's own net.
            ok: dict[str, set[str]] = {}
            for _des, _label, on in rows:
                if on not in ok:
                    there = dataclasses.replace(d, p_net=on)
                    ok[on] = M.load_candidates(self.view, on, self.used(there))
            cur = (d.designator or "").upper()
            rows = [r for r in rows if r[0].upper() in ok[r[2]] or r[0].upper() == cur]
        if self.mode == "load":
            taken: dict[str, set[str]] = {}
            for _des, _label, on in rows:
                if on not in taken:
                    taken[on] = self.taken(dataclasses.replace(d, p_net=on))
            rows = [(des, label + (", already a sink there"
                                   if des.upper() in taken[on] else ""), on)
                    for des, label, on in rows]
        if not rows:
            return
        color = QColor(_T()["accent"])
        if self.part.count():
            self.part.insertSeparator(self.part.count())
        for des, label, on in rows:
            self.part.addItem(label, des)
            i = self.part.count() - 1
            self.part.setItemData(i, color, Qt.ForegroundRole)
            self.part.setItemData(
                i, plain(f"{des} has no pin on {d.p_net}, but is on {on}, which is "
                         f"shorted to it. Picking it moves this entry to {on}."),
                Qt.ToolTipRole)
            self._bridged_on[des.upper()] = on

    def _fill_parts(self, d) -> None:
        pick = "- pick the part -"
        self._bridged_on: dict[str, str] = {}
        with QSignalBlocker(self.part):
            self.part.clear()
            if d.p_net:
                prefer = "supply" if self.mode == "supply" else "load"
                rows = M.parts_on_net(self.view, d.p_net, prefer=prefer,
                                      taken=self.taken(d))
                if self.mode == "load" and not self.show_all.isChecked():
                    ok = M.load_candidates(self.view, d.p_net, self.used(d))
                    cur = (d.designator or "").upper()
                    short = [r for r in rows if r[0].upper() in ok or r[0].upper() == cur]
                    if short:
                        rows = short
                    elif rows:
                        pick = "- pick the part (no free ICs / connectors: all parts shown) -"
                for des, label in rows:
                    self.part.addItem(label, des)
                self._add_bridged_parts(d, prefer)
            if d.designator and self.part.findData(d.designator) < 0:
                part = self.view.part(d.designator)
                via = (M.reach_through_series(self.view, part, d.p_net)
                       if part is not None and d.p_net else None)
                note = f"through {via}" if via else "not on this net"
                self.part.addItem(f"{d.designator}  ({note})", d.designator)
            idx = self.part.findData(d.designator) if d.designator else -1
            if idx < 0 and self.part.count():
                self.part.insertItem(0, pick, None)
                idx = 0
            self.part.setCurrentIndex(idx)

    def _sense_side(self, d, side: str):
        """``(net, designators, pins, attr names)`` of one remote-sense side."""
        if side == "p":
            return d.p_net, d.sense_des, d.sense_pins, ("sense_des", "sense_pins")
        return d.n_net, d.sense_n_des, d.sense_n_pins, ("sense_n_des", "sense_n_pins")

    def _fill_sense(self, d) -> None:
        """List the parts on each sense side's net (the supply itself
        aside: sensing there is local sense), and their pins."""
        for side, (_lab, combo, _plab, picker) in zip("pn", self._sense_rows):
            net, des, pins, _attrs = self._sense_side(d, side)
            with QSignalBlocker(combo):
                combo.clear()
                combo.addItem("at its own pins (local sense)", "")
                host = (d.designator or "").upper()
                if net:
                    for part_des, label in M.parts_on_net(self.view, net, prefer="load"):
                        if part_des.upper() != host:
                            combo.addItem(label, part_des)
                cur = ",".join(des or [])
                idx = combo.findData(cur) if cur else 0
                if idx < 0:
                    # Several parts (from the schematic), or one off the net.
                    combo.addItem(", ".join(des or []), cur)
                    idx = combo.count() - 1
                combo.setCurrentIndex(idx)
            choices = M.sense_pin_choices(self.view, des, net)
            picker.set_pins(choices, pins, net,
                            whose="their" if des and len(des) > 1 else "its")

    def _on_sense(self, side: str) -> None:
        if (d := self._d()) is None:
            return
        combo = self._sense_rows[0 if side == "p" else 1][1]
        data = combo.currentData() or ""
        des = [x for x in data.split(",") if x] or None
        _net, _des, _pins, (des_attr, pins_attr) = self._sense_side(d, side)
        setattr(d, des_attr, des)
        setattr(d, pins_attr, None)
        self._edited(reload=True)

    def _on_sense_pins(self, side: str) -> None:
        if (d := self._d()) is None:
            return
        picker = self._sense_rows[0 if side == "p" else 1][3]
        _net, des, _pins, (_des_attr, pins_attr) = self._sense_side(d, side)
        setattr(d, pins_attr, picker.value() if des else None)
        self._edited()

    def _on_show_all(self, _checked: bool) -> None:
        if self.entry is not None:
            self._fill_parts(self.entry.directive)

    def _fill_ground(self, d) -> None:
        part = self.view.part(d.designator) if d.designator else None
        with QSignalBlocker(self.gnd):
            self.gnd.clear()
            choices = M.ground_choices(self.view, part)
            if d.role != "REGULATOR":
                choices = choices + [M.IDEAL_RETURN]
            cur = M.ground_of(d)
            if cur and cur not in choices:
                choices.insert(0, cur)
            self.gnd.addItems(choices)
            if cur:
                self.gnd.setCurrentText(cur)
            else:
                self.gnd.setCurrentIndex(-1)

    def _sync_visibility(self) -> None:
        d = self.entry.directive if self.entry else None
        free = bool(self.entry and self.entry.is_free)
        for w in (self.part_label, self.part_row, self.pins_label, self.pins):
            w.setVisible(not free)
        for w in (self.name_label, self.name, self.location_label, self.location):
            w.setVisible(free)
        reg = bool(d and d.role == "REGULATOR")
        smps = reg and (d.regulator_type or "") == "SMPS"
        for w in (self.in_net, self.in_net_label, self.in_pins, self.in_pins_label):
            w.setVisible(reg)
        for w in (self.eff, self.eff_label, self.topo, self.topo_label,
                  self.phase_in, self.phase_in_label, self.phase_out,
                  self.phase_out_label, self.phase_ret, self.phase_ret_label):
            w.setVisible(smps)
        for w in (*self._limit_edits.values(), *self._limit_labels):
            w.setVisible(reg)
        # Remote sense: component-bound supplies; the return side needs a
        # copper ground, and the pin list a sense part.
        for side, (lab, combo, plab, picker) in zip("pn", self._sense_rows):
            show = has_part = False
            if d is not None and self.mode == "supply" and not free:
                show = side == "p" or (bool(d.n_net) and (reg or not d.single_net))
                has_part = show and bool(self._sense_side(d, side)[1])
            for w in (lab, combo):
                w.setVisible(show)
            for w in (plab, picker):
                w.setVisible(has_part)
        if self.mode == "supply":
            self.value_label.setText("Output voltage" if reg else "Voltage")

    # --- edits ---------------------------------------------------------------------

    def _edited(self, *, reload: bool = False) -> None:
        if self.entry is None:
            return
        d = self.entry.directive
        filled = M.autofill(d, self.view, taken=self.used(d))
        if reload or filled:
            self.load(self.entry, filled)
        else:
            self._sync_visibility()
        self.changed.emit()

    def _d(self):
        return self.entry.directive if self.entry and not self.entry.locked else None

    def _on_type(self, kind: str) -> None:
        if (d := self._d()) is not None:
            M.set_supply_type(d, kind)
            if kind != "Source" and d.n_net:
                d.in_n_net = d.n_net
            self._edited(reload=True)

    def _on_net(self, net: str) -> None:
        if (d := self._d()) is None or net == d.p_net:
            return
        d.p_net = net
        if d.in_p_net == net:
            d.in_p_net = d.in_p_pins = None
        part = self.view.part(d.designator) if d.designator else None
        if part is None or not part.pins_on(net):
            d.designator = None
            d.p_pins = None
        M.drop_stale_sense(d, self.view)
        self._edited(reload=True)

    def _on_part(self, _i: int) -> None:
        if (d := self._d()) is None:
            return
        des = self.part.currentData()
        on = self._bridged_on.get(des.upper()) if des else None
        if des and (des != d.designator or on):
            d.designator = des
            d.p_pins = d.in_p_pins = None
            if on:
                # A part on a shorted net: the entry goes onto its net.
                d.p_net = on
                if d.in_p_net == on:
                    d.in_p_net = None
                M.drop_stale_sense(d, self.view)
            # The input net must be one of the new part's nets.
            part = self.view.part(des)
            if d.in_p_net and (part is None or not part.pins_on(d.in_p_net)):
                d.in_p_net = None
            self._edited(reload=True)

    def _on_pins(self) -> None:
        if (d := self._d()) is not None:
            d.p_pins = self.pins.value()
            self._edited()

    def _on_name(self) -> None:
        if (d := self._d()) is None or not (self.entry and self.entry.is_free):
            return
        name = clean_marker_name(self.name.text())
        if name == d.name:
            return
        d.name = name      # blank: the list gives it its automatic name
        self._edited()

    def _on_value(self) -> None:
        if (d := self._d()) is None:
            return
        v = parse_value(self.value.text())
        if self.mode == "supply":
            d.voltage = v
        else:
            d.current = v
        self._edited()

    def _on_gnd(self, _i: int) -> None:
        if (d := self._d()) is not None:
            M.set_ground(d, self.gnd.currentText() or None)
            M.drop_stale_sense(d, self.view)
            # The return-sense rows follow the ground: refill them.
            self._edited(reload=True)

    def _on_in_net(self, net: str) -> None:
        if (d := self._d()) is not None:
            d.in_p_net = net
            d.in_p_pins = None
            self._edited(reload=True)

    def _on_in_pins(self) -> None:
        if (d := self._d()) is not None:
            d.in_p_pins = self.in_pins.value()
            self._edited()

    def _on_eff(self) -> None:
        if (d := self._d()) is None:
            return
        txt = self.eff.text().strip().rstrip("%")
        try:
            v = float(txt) if txt else None
        except ValueError:
            v = None
        d.efficiency = (v / 100.0 if v and v > 1 else v) if v is not None else None
        self._edited()

    def _on_topo(self, _i: int) -> None:
        if (d := self._d()) is not None:
            t = self.topo.currentText()
            d.smps_topology = None if t == "-" else t
            self._edited()

    def _on_phases(self) -> None:
        if (d := self._d()) is None:
            return
        stages = _designator_list(self.phase_in.text())
        inductors = _designator_list(self.phase_out.text())
        lows = _designator_list(self.phase_ret.text())
        if (stages, inductors, lows) == (d.phase_in_des, d.phase_out_des,
                                         d.phase_ret_des):
            return
        d.phase_in_des, d.phase_out_des = stages, inductors
        d.phase_ret_des = lows
        self._edited()

    def _on_min_v(self) -> None:
        if (d := self._d()) is not None:
            d.min_voltage = parse_value(self.min_v.text())
            self._edited()

    def _on_max_v(self) -> None:
        if (d := self._d()) is not None:
            d.max_voltage = parse_value(self.max_v.text())
            self._edited()

    def _on_v_range(self) -> None:
        if (d := self._d()) is not None:
            M.set_output_range(d, self.v_range.text(), parse_value)
            self._edited()

    def _on_limit(self, attr: str) -> None:
        if (d := self._d()) is not None:
            setattr(d, attr, parse_value(self._limit_edits[attr].text()))
            self._edited()

def _designator_list(text: str) -> list[str] | None:
    """``"U10, U11 U12"`` -> ``["U10", "U11", "U12"]``; ``None`` when empty."""
    out = [x for x in text.replace(",", " ").split() if x]
    return out or None


# --- the table of entries --------------------------------------------------------

# Columns per sub-tab: (title, tooltip). Column 0 is the row's mark; the
# entry id rides on it (Qt.UserRole).
_MARK_TIP = ("🔒 defined in the schematic - select it and Override to edit it "
             "here · ◎ a free marker placed on the Board")
_ISSUES_TIP = ("✖ an error: Solve waits until it is fixed · ⚠ a warning: the "
               "solve runs, but check it")
_SUPPLY_COLUMNS: tuple[tuple[str, str], ...] = (
    ("", _MARK_TIP),
    ("Type", "Source: an ideal supply. LDO / Switcher: a regulator fed from "
             "its input net."),
    ("Net", "The net it supplies."),
    ("Part", "The part it sits on; a free marker shows where it is."),
    ("Voltage", "Output voltage. Click a cell to type it (3.3, 3.3 V, 1800m)."),
    ("Issues", _ISSUES_TIP),
)
_LOAD_COLUMNS: tuple[tuple[str, str], ...] = (
    ("", _MARK_TIP),
    ("Net", "The net it draws from."),
    ("Part", "The part it sits on; a free marker shows where it is."),
    ("Current", "Current drawn. Click a cell to type it (0.25, 250 mA, 250m)."),
    ("Issues", _ISSUES_TIP),
)


def _scrolling(widget: QWidget) -> QScrollArea:
    """``widget`` in a frameless, vertical-only scroll area. The page's
    minimum height would otherwise be the tallest form (a regulator's) plus
    every listed problem, and in a maximised window that pushes the Design
    issues panel off the bottom when it opens."""
    area = QScrollArea()
    area.setWidget(widget)
    area.setWidgetResizable(True)
    area.setFrameShape(QFrame.NoFrame)
    area.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
    area.setStyleSheet("QScrollArea { background: transparent; }")
    area.viewport().setAutoFillBackground(False)
    widget.setAutoFillBackground(False)
    return area


class _SortItem(QTableWidgetItem):
    """Sorts by its ``Qt.UserRole + 1`` value when it has one (a number for
    the value column), else by text."""

    def __lt__(self, other) -> bool:  # noqa: D105 - Qt sort hook
        a = self.data(Qt.UserRole + 1)
        b = other.data(Qt.UserRole + 1)
        if a is not None and b is not None:
            return float(a) < float(b)
        if (a is None) != (b is None):
            return a is None          # blank values first
        return self.text().lower() < other.text().lower()


class _RolePage(QWidget):
    """Table + Add / Duplicate / Remove + form, for supplies or loads."""

    changed = Signal()
    locate = Signal(str)      # a free marker's directive id

    def __init__(self, mode: str, view, entries: list[M.Entry]) -> None:
        super().__init__()
        self.mode = mode
        self.view = view
        self.entries = entries
        self._issues: dict[str, tuple[str, str]] = {}   # id -> (level, text)
        self.columns = _SUPPLY_COLUMNS if mode == "supply" else _LOAD_COLUMNS
        self._col = {name: i for i, (name, _tip) in enumerate(self.columns)}
        lay = QHBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        split = QSplitter(Qt.Horizontal)
        left = QWidget()
        ll = QVBoxLayout(left)
        ll.setContentsMargins(0, 0, 0, 0)
        self.table = QTableWidget(0, len(self.columns))
        for i, (name, tip) in enumerate(self.columns):
            item = QTableWidgetItem(name)
            item.setToolTip(plain(tip))
            self.table.setHorizontalHeaderItem(i, item)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SingleSelection)
        # Only the value cell of a FYPA row is editable (its item flags): a
        # single click opens it (cellClicked below), as do F2, typing on the
        # selected row and a double-click.
        self.table.setEditTriggers(QAbstractItemView.DoubleClicked
                                   | QAbstractItemView.EditKeyPressed
                                   | QAbstractItemView.AnyKeyPressed)
        self.table.cellClicked.connect(self._on_cell_clicked)
        self.table.itemChanged.connect(self._on_item_changed)
        self.table.verticalHeader().hide()
        self.table.setWordWrap(False)
        self.table.currentCellChanged.connect(
            lambda row, _c, prev, _pc: self._on_row(row) if row != prev else None)
        self.col_filter = TableColumnFilter(self.table, skip_cols=[0])
        self.col_filter.changed.connect(self._apply_filter)
        head = self.table.horizontalHeader()
        head.setSectionResizeMode(QHeaderView.Interactive)
        head.setStretchLastSection(True)
        ll.addWidget(self.table, 1)
        btns = QHBoxLayout()
        for text, slot, tip in (
                ("Add", self._add, "New entry"),
                ("Duplicate", self._dup, "Copy the selected entry (e.g. the "
                                         "same part on another rail)"),
                ("Remove", self._remove, "Remove the selected FYPA entry")):
            b = QPushButton(text)
            b.setToolTip(plain(tip))
            b.clicked.connect(slot)
            btns.addWidget(b)
            setattr(self, f"_{text.lower()}_btn", b)
        ll.addLayout(btns)
        if mode == "load":
            split_btn = QPushButton("Split across nets…")
            split_btn.setToolTip(
                "Share one part's total current over all its supply rails, by "
                "how many supply pins each rail has.")
            split_btn.clicked.connect(self._split)
            ll.addWidget(split_btn)
        split.addWidget(left)
        self.editor = _Editor(mode, view)
        if mode == "load":
            self.editor.taken = self._loads_on_net
            self.editor.used = self._used_on_net
        self.editor.changed.connect(self._on_edit)
        self.editor.override.connect(self._override)
        self.editor.locate.connect(self._locate)
        split.addWidget(_scrolling(self.editor))
        split.setStretchFactor(0, 3)
        split.setStretchFactor(1, 2)
        split.setSizes([560, 460])
        lay.addWidget(split)
        self.refresh()

    def set_view(self, view) -> None:
        """Same design, new bridges (a series element changed): the form's
        net lists stay, its checks use the new view."""
        self.view = view
        self.editor.view = view

    def _loads_on_net(self, d: EditorDirective) -> set[str]:
        """Parts of the *other* loads on ``d``'s net (the same part twice on
        one rail is almost always a slip; a channel on another rail is fine)."""
        if not d.p_net:
            return set()
        return {x.directive.designator.upper() for x in self.entries
                if x.directive is not d and x.directive.role == "SINK"
                and x.directive.p_net == d.p_net and x.directive.designator}

    def _used_on_net(self, d: EditorDirective) -> set[str]:
        """Parts of the *other* entries on ``d``'s net in any role: a load, a
        source, or a regulator's output or input (what the Topology tab draws
        on that rail, so the free parts match its ``+ SINK (n)``)."""
        net = d.p_net
        if not net:
            return set()
        out: set[str] = set()
        for x in self.entries:
            o = x.directive
            if o is d or not o.designator:
                continue
            if o.p_net == net or (o.role == "REGULATOR" and o.in_p_net == net):
                out.add(o.designator.upper())
        return out

    def mine(self) -> list[M.Entry]:
        want_supply = self.mode == "supply"
        return [e for e in self.entries if e.is_supply == want_supply]

    def entry_by_id(self, eid: str | None) -> M.Entry | None:
        return next((e for e in self.entries if e.directive.id == eid), None)

    def row_of(self, eid: str | None) -> int:
        for r in range(self.table.rowCount()):
            it = self.table.item(r, 0)
            if it is not None and it.data(Qt.UserRole) == eid:
                return r
        return -1

    def _id_at(self, row: int) -> str | None:
        it = self.table.item(row, 0) if row >= 0 else None
        return it.data(Qt.UserRole) if it is not None else None

    def refresh(self, select_id: str | None = None) -> None:
        rows = self.mine()
        cur = select_id or (self.editor.entry.directive.id if self.editor.entry else None)
        sort_col = self.table.horizontalHeader().sortIndicatorSection()
        sort_order = self.table.horizontalHeader().sortIndicatorOrder()
        with QSignalBlocker(self.table):
            self.table.setSortingEnabled(False)
            self.table.setRowCount(len(rows))
            for r, e in enumerate(rows):
                for c in range(len(self.columns)):
                    self.table.setItem(r, c, _SortItem(""))
                self._fill_row(r, e)
            self.table.setSortingEnabled(True)
            if 0 <= sort_col < len(self.columns):
                self.table.sortByColumn(sort_col, sort_order)
        self._fit_columns()
        self._apply_filter()
        row = self.row_of(cur)
        if row < 0:
            row = next((r for r in range(self.table.rowCount())
                        if not self.table.isRowHidden(r)), -1)
        if row >= 0:
            with QSignalBlocker(self.table):
                self.table.setCurrentCell(row, 0)
            self._on_row(row)
        else:
            self.editor.load(None)
        self._update_buttons()

    def _fill_row(self, r: int, e: M.Entry) -> None:
        """Write entry ``e`` into table row ``r`` (its items exist)."""
        d = e.directive
        t = _T()
        mark = "🔒" if e.locked else ("◎" if e.is_free else "")
        cells: dict[str, tuple[str, float | None]] = {
            "": (mark, None),
            "Type": (M.supply_type(d) if e.is_supply else "Sink", None),
            "Net": (d.p_net or "?", None),
            "Part": ((f"{d.name}  " if d.name else "") + M.free_marker_where(d)
                     if e.is_free else (d.designator or "?"), None),
        }
        val = d.voltage if self.mode == "supply" else d.current
        kind = "voltage" if self.mode == "supply" else "current"
        cells["Voltage" if self.mode == "supply" else "Current"] = (
            format_value(val, kind) if val is not None else "", val)
        level, text = self._issues.get(d.id, ("", ""))
        cells["Issues"] = ((("✖ " if level == "error" else "⚠ ") + text)
                           if level else "", None)
        if e.locked:
            tip = "Defined in the schematic - select it and Override to edit it here"
        elif e.is_free:
            tip = (f"Free marker on {M.free_marker_where(d, layer=True)} - its "
                   "values are edited here, its place and net on the Board")
        else:
            tip = ""
        color = (QColor(t["err"]) if level == "error"
                 else QColor(t["fg_dim"]) if e.locked else None)
        value_col = self._value_col()
        for name, (text_, num) in cells.items():
            c = self._col.get(name)
            if c is None:
                continue
            it = self.table.item(r, c)
            flags = Qt.ItemIsSelectable | Qt.ItemIsEnabled
            if c == value_col and not e.locked:
                flags |= Qt.ItemIsEditable
            it.setFlags(flags)
            it.setText(text_)
            it.setData(Qt.UserRole + 1, num)
            it.setToolTip(plain(text if name == "Issues" and text else tip))
            if color is not None:
                it.setForeground(color)
            else:
                it.setData(Qt.ForegroundRole, None)
        self.table.item(r, 0).setData(Qt.UserRole, d.id)

    def _value_col(self) -> int:
        return self._col["Voltage" if self.mode == "supply" else "Current"]

    def _on_cell_clicked(self, row: int, col: int) -> None:
        """A single click on a FYPA row's value cell starts typing in it."""
        it = self.table.item(row, col)
        if col == self._value_col() and it is not None and it.flags() & Qt.ItemIsEditable:
            self.table.editItem(it)

    def _on_item_changed(self, item: QTableWidgetItem) -> None:
        """A value typed into the table: commit it through the form, so it
        fills in and applies exactly as the form's own field does."""
        if item.column() != self._value_col():
            return
        e = self.entry_by_id(self._id_at(item.row()))
        if e is None or e.locked:
            return
        text = item.text().strip()
        if text and parse_value(text) is None:
            # Not a value: put the old one back.
            self.update_entry_row(e)
            return
        if self.editor.entry is not e:
            self.editor.load(e)
            self._update_buttons()
        self.editor.value.setText(text)
        self.editor._on_value()

    def update_entry_row(self, e: M.Entry) -> None:
        r = self.row_of(e.directive.id)
        if r >= 0:
            with QSignalBlocker(self.table):
                sorting = self.table.isSortingEnabled()
                self.table.setSortingEnabled(False)
                self._fill_row(r, e)
                self.table.setSortingEnabled(sorting)
            self._fit_columns()

    def _fit_columns(self) -> None:
        """Widen any column too narrow for its text (a new row's long net or
        part name), never narrowing one the user widened. The last column,
        Issues, takes the rest of the width."""
        head = self.table.horizontalHeader()
        for c in range(self.table.columnCount() - 1):
            need = max(self.table.sizeHintForColumn(c), head.sectionSizeHint(c))
            if head.sectionSize(c) < need:
                head.resizeSection(c, need)

    def mark_issues(self, issues: dict[str, tuple[str, str]]) -> None:
        """``issues``: entry id -> (level, text) of its first problem.

        Rewrites every row in one pass: one sort and one column fit for the
        whole table. Row by row (:meth:`update_entry_row`) each row re-sorted
        and re-measured the whole table, ~10 s for 600 rows on a big board,
        and this runs every time the tab is shown."""
        self._issues = issues
        rows: dict[str, int] = {}
        for r in range(self.table.rowCount()):
            it = self.table.item(r, 0)
            if it is not None:
                rows.setdefault(it.data(Qt.UserRole), r)
        with QSignalBlocker(self.table):
            sorting = self.table.isSortingEnabled()
            self.table.setSortingEnabled(False)
            for e in self.mine():
                r = rows.get(e.directive.id, -1)
                if r >= 0:
                    self._fill_row(r, e)
            self.table.setSortingEnabled(sorting)
        self._fit_columns()
        self._apply_filter()

    def _apply_filter(self) -> None:
        for r in range(self.table.rowCount()):
            self.table.setRowHidden(r, not self.col_filter.accepts(r))

    def _on_row(self, row: int) -> None:
        self.editor.load(self.entry_by_id(self._id_at(row)))
        self._update_buttons()

    def _update_buttons(self) -> None:
        e = self.editor.entry
        # A copy of a free marker would need a place of its own: drop
        # another marker on the Board instead.
        self._duplicate_btn.setEnabled(e is not None and not e.is_free)
        self._duplicate_btn.setToolTip(
            "Place another free marker on the Board instead"
            if e is not None and e.is_free else
            "Copy the selected entry (e.g. the same part on another rail)")
        self._remove_btn.setEnabled(e is not None and not e.locked)

    def _locate(self) -> None:
        if self.editor.entry is not None:
            self.locate.emit(self.editor.entry.directive.id)

    def _on_edit(self) -> None:
        ensure_marker_names([x.directive for x in self.entries])
        e = self.editor.entry
        if e is not None:
            self.update_entry_row(e)
        self.changed.emit()

    def _add(self) -> None:
        d = M.new_supply() if self.mode == "supply" else M.new_load()
        self.add_entry(M.Entry(directive=d))
        self.editor.net.setFocus()

    def add_entry(self, e: M.Entry) -> None:
        self.entries.append(e)
        self.col_filter.clear_all()      # so the new row is in view
        self.refresh(select_id=e.directive.id)
        self.changed.emit()

    def _dup(self) -> None:
        e = self.editor.entry
        if e is None or e.is_free:
            return
        d = M.duplicate(e.directive)
        if e.locked:
            d.overrides_designator = None
        self.add_entry(M.Entry(directive=d))

    def _remove(self) -> None:
        e = self.editor.entry
        if e is None or e.locked:
            return
        self.entries.remove(e)
        if e.directive.overrides_designator and e.schematic is not None:
            # Dropping an override brings the schematic row back.
            self.entries.append(M.Entry(
                directive=M.from_schematic(e.schematic, self.view),
                locked=True, schematic=e.schematic))
        self.refresh()
        self.changed.emit()

    def _override(self) -> None:
        e = self.editor.entry
        if e is None or not e.locked:
            return
        i = self.entries.index(e)
        self.entries[i] = M.Entry(directive=e.directive, locked=False, schematic=e.schematic)
        self.refresh(select_id=e.directive.id)
        self.changed.emit()

    def _split(self) -> None:
        e = self.editor.entry
        des = e.directive.designator if e else None
        if not des:
            des, ok = QInputDialog.getText(self, "Split across nets", "Part designator:")
            if not ok or not des.strip():
                return
            des = des.strip()
        part = self.view.part(des)
        if part is None:
            return
        cur = sum((x.directive.current or 0) for x in self.entries
                  if x.directive.designator == des and x.directive.role == "SINK")
        text, ok = QInputDialog.getText(
            self, "Split across nets",
            plain(f"Total current drawn by {des} (shared over its supply rails by "
            "supply-pin count):"), text=format_value(cur, "current") if cur else "")
        if not ok:
            return
        total = parse_value(text)
        if not total or total <= 0:
            return
        loads = M.split_load(self.view, des, total)
        if not loads:
            return
        self.entries[:] = [x for x in self.entries
                           if x.locked or not (x.directive.designator == des
                                               and x.directive.role == "SINK")]
        self.entries.extend(M.Entry(directive=d) for d in loads)
        self.refresh(select_id=loads[0].id)
        self.changed.emit()


# --- the whole page ----------------------------------------------------------------


def entries_from_directives(editor_directives, metadata, view) -> list[M.Entry]:
    """The rows for ``editor_directives``: working copies of the FYPA ones
    (component-bound sources, regulators and sinks, and the listed free
    markers), then the schematic directives no FYPA row overrides, locked."""
    entries: list[M.Entry] = [
        M.Entry(directive=M.duplicate_keep_id(d))
        for d in editor_directives
        if (d.kind == "component" and d.role in OWNED_ROLES)
        or M.is_listed_free_marker(d)
    ]
    for e in entries:
        e.schematic = next(
            (m for m in (metadata or {}).get("directives") or []
             if m.get("designator") == e.directive.overrides_designator
             and m.get("schdoc") not in ("(editor)", "(auto-bridge)")), None)
    return entries + M.schematic_entries(metadata, editor_directives, view)


def tab_view(view, editor_directives):
    """The view the tab works on: the nets as drawn, like the auto-setup
    classifier. After the loader's 0 Ω merge a module's output (VOUT_PS1V8)
    and the rail it feeds (+PS_1V8) are one net, so the directives auto setup
    wrote would read as "no pin on VOUT_PS1V8". The absorbed links come back
    as bridges, and so do the project's SERIES elements (auto setup's accepted
    ferrites / sense resistors, the Bridges tab's)."""
    out = view.schematic_view()
    series = [(d.p_net.upper(), d.n_net.upper()) for d in editor_directives
              if d.role == "SERIES" and d.p_net and d.n_net]
    if series:
        out = dataclasses.replace(out, bridges=list(out.bridges) + series)
    return out


# What the page is for: on the (i) after the sub-tabs, not as a paragraph
# over the table.
PAGE_HELP = (
    "Every source, regulator and sink as a table. Pick a row's net, then the "
    "part on that net, then (optionally) its pins; empty fields fill in from "
    "the design. Click a row's Voltage / Current cell to type the value "
    "straight in.<br><br>"
    "<b>Changes apply as you make them.</b> A row with an error is kept, "
    "marked &#10006;, and Solve waits until it is fixed.<br><br>"
    "Schematic directives are shown locked; <b>Override</b> takes one over. "
    "Free markers (&#9678;) are placed on the Board - their values can be "
    "edited here. Series elements (sense resistors, ferrites, links) are on "
    "the <b>Bridges</b> tab.")


class _SubTabs(QWidget):
    """A tab bar over stacked pages, with room on the bar's row for more
    widgets (:attr:`header`) - a QTabWidget only has its two corners."""

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)
        self.header = QHBoxLayout()
        self.header.setContentsMargins(0, 0, 0, 0)
        self.header.setSpacing(6)
        self.bar = QTabBar()
        self.bar.setExpanding(False)
        self.bar.setDrawBase(False)
        self.header.addWidget(self.bar, 0, Qt.AlignBottom)
        lay.addLayout(self.header)
        self.stack = QStackedWidget()
        self.stack.setFrameShape(QFrame.StyledPanel)
        lay.addWidget(self.stack, 1)
        self.bar.currentChanged.connect(self.stack.setCurrentIndex)

    def addTab(self, widget: QWidget, text: str) -> int:  # noqa: N802 - Qt name
        self.stack.addWidget(widget)
        return self.bar.addTab(text)

    def currentWidget(self) -> QWidget | None:  # noqa: N802 - Qt name
        return self.stack.currentWidget()

    def setCurrentWidget(self, widget: QWidget) -> None:  # noqa: N802 - Qt name
        i = self.stack.indexOf(widget)
        if i >= 0:
            self.bar.setCurrentIndex(i)


class SourcesSinksPage(QWidget):
    """The Sources & Sinks tab's content: a *Sources & regulators* and a
    *Sinks* sub-tab, each a table with the selected row's form beside it.

    There is no Apply: ``edited`` fires after every committed change to the
    rows (a field left, a pick, Add, Duplicate, Remove, Override) and the
    owner writes :meth:`result_directives` into the project."""

    edited = Signal()
    locate = Signal(str)          # a free marker's directive id
    undo_requested = Signal()
    redo_requested = Signal()

    def __init__(self, view, entries: list[M.Entry], parent=None) -> None:
        super().__init__(parent)
        self.view = view
        self.entries: list[M.Entry] = entries
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        # One row: the two sub-tabs, the (i) with what the page is for, and
        # Undo / Redo at the right - no paragraph over the table.
        self.tabs = _SubTabs()
        self.supplies = _RolePage("supply", view, self.entries)
        self.loads = _RolePage("load", view, self.entries)
        self.tabs.addTab(self.supplies, "Sources && regulators")
        self.tabs.addTab(self.loads, "Sinks")
        head = self.tabs.header
        self.help_badge = HelpBadge(PAGE_HELP)
        head.addSpacing(2)
        head.addWidget(self.help_badge, 0, Qt.AlignVCenter)
        head.addStretch(1)
        self.undo_btn = QPushButton("Undo")
        self.undo_btn.setToolTip("Undo the last change made on this tab (Ctrl+Z)")
        self.undo_btn.clicked.connect(self.undo_requested.emit)
        self.redo_btn = QPushButton("Redo")
        self.redo_btn.setToolTip("Redo the last undone change (Ctrl+Y)")
        self.redo_btn.clicked.connect(self.redo_requested.emit)
        for b in (self.undo_btn, self.redo_btn):
            b.setEnabled(False)
            head.addWidget(b, 0, Qt.AlignVCenter)
        head.addSpacing(2)
        for page in (self.supplies, self.loads):
            page.changed.connect(self._on_changed)
            page.locate.connect(self.locate.emit)
        lay.addWidget(self.tabs, 1)
        self.issues = QLabel("")
        self.issues.setAlignment(Qt.AlignLeft | Qt.AlignTop)
        self.issues.setWordWrap(True)
        self.issues.setTextFormat(Qt.RichText)
        # A few lines, then it scrolls: a long list here must not stop the
        # page shrinking when the Design issues panel opens.
        issues_box = _scrolling(self.issues)
        issues_box.setMaximumHeight(self.issues.fontMetrics().lineSpacing() * 5 + 6)
        lay.addWidget(issues_box)
        self.last_issues: list[M.Issue] = []
        self.revalidate()

    def pages(self) -> tuple[_RolePage, _RolePage]:
        return (self.supplies, self.loads)

    def set_view(self, view) -> None:
        self.view = view
        for page in self.pages():
            page.set_view(view)

    def set_entries(self, entries: list[M.Entry], select_id: str | None = None) -> None:
        """Swap in fresh rows (the project changed elsewhere, or an undo),
        keeping the selected row where it still exists."""
        keep = select_id or self.current_id()
        self.entries[:] = entries
        for page in self.pages():
            page.refresh(select_id=keep if page.entry_by_id(keep) else None)
        self.revalidate()

    def current_id(self) -> str | None:
        page = self.tabs.currentWidget()
        e = page.editor.entry if page is not None else None
        return e.directive.id if e is not None else None

    def select(self, directive_id: str) -> bool:
        """Show the row of ``directive_id`` on its sub-tab."""
        for page in self.pages():
            if page.entry_by_id(directive_id) is not None and any(
                    e.directive.id == directive_id for e in page.mine()):
                self.tabs.setCurrentWidget(page)
                if page.row_of(directive_id) >= 0 and page.table.isRowHidden(
                        page.row_of(directive_id)):
                    page.col_filter.clear_all()
                page.refresh(select_id=directive_id)
                return True
        return False

    def select_part(self, designator: str, role: str | None = None) -> bool:
        """Show the row of part ``designator`` (``role`` first, when it has
        rows in several roles), FYPA or schematic alike."""
        want = designator.upper()
        hits = [e for e in self.entries
                if (e.directive.designator or "").upper() == want]
        hits.sort(key=lambda e: e.directive.role != role)
        return bool(hits) and self.select(hits[0].directive.id)

    def add_preset(self, d: EditorDirective) -> None:
        """Add the new row ``d`` (one carried over from the Topology tab's add
        panel) and open it, with focus on whatever is still to fill in: the
        part, else the value."""
        page = self.loads if d.role == "SINK" else self.supplies
        self.tabs.setCurrentWidget(page)
        page.add_entry(M.Entry(directive=d))
        ed = page.editor
        (ed.part if not d.designator else ed.value).setFocus()

    def set_undo_state(self, can_undo: bool, can_redo: bool) -> None:
        self.undo_btn.setEnabled(can_undo)
        self.redo_btn.setEnabled(can_redo)

    def _on_changed(self) -> None:
        self.revalidate()
        self.edited.emit()

    def revalidate(self) -> list[M.Issue]:
        issues = M.validate(self.entries, self.view)
        self.last_issues = issues
        errs = [i for i in issues if i.level == "error"]
        warns = [i for i in issues if i.level == "warning"]
        t = _T()
        lines = [f"<span style='color:{t['err']};'>✖ {_esc(i.text)}</span>" for i in errs[:8]]
        lines += [f"<span style='color:{t['warn']};'>⚠ {_esc(i.text)}</span>"
                  for i in warns[:6]]
        more = len(errs) + len(warns) - len(lines)
        if more > 0:
            lines.append(f"… and {more} more")
        self.issues.setText("<br>".join(lines))
        first: dict[str, tuple[str, str]] = {}
        for i in errs + warns:
            first.setdefault(i.entry_id, (i.level, _short_issue(i.text)))
        for page in self.pages():
            page.mark_issues(first)
        return issues

    def result_directives(self) -> list[EditorDirective]:
        """The FYPA-owned rows' directives (locked schematic rows aside)."""
        return [e.directive for e in self.entries if not e.locked]


class AddEntryPanel(QWidget):
    """One new source, regulator or sink, filled in beside the Topology
    diagram (its click-to-add): the tab's form for a single row, with
    **Add** / **Cancel**.

    Unlike the tab nothing is live: the row reaches the project only on
    Add, which stays off while the row has an error, so a click that is
    walked away from leaves nothing behind. ``entries`` are the project's
    rows (:func:`entries_from_directives`); the new one is checked against
    them, as on the tab (duplicates, a rail nothing supplies)."""

    add_requested = Signal()
    cancelled = Signal()
    open_table = Signal()        # carry on with the row on the tab

    def __init__(self, view, entries: list[M.Entry], directive: EditorDirective,
                 title: str, parent=None) -> None:
        super().__init__(parent)
        t = _T()
        self.view = view
        self.entry = M.Entry(directive=directive)
        self.entries: list[M.Entry] = list(entries) + [self.entry]
        self.issues: list[M.Issue] = []
        lay = QVBoxLayout(self)
        lay.setContentsMargins(10, 8, 10, 10)
        lay.setSpacing(8)
        head = QHBoxLayout()
        self.title = QLabel(f"<b>{_esc(title)}</b>")
        self.title.setTextFormat(Qt.RichText)
        self.title.setWordWrap(True)
        head.addWidget(self.title, 1)
        close = QToolButton()
        close.setText("✕")
        close.setToolTip("Cancel (Esc)")
        close.setAutoRaise(True)
        close.clicked.connect(self.cancelled.emit)
        head.addWidget(close, 0, Qt.AlignTop)
        lay.addLayout(head)
        mode = "load" if directive.role == "SINK" else "supply"
        self.editor = _Editor(mode, view)
        self.editor.layout().setContentsMargins(0, 0, 0, 0)
        if mode == "load":
            self.editor.taken = self._loads_on_net
        self.editor.used = self._used_on_net
        self.editor.changed.connect(self.revalidate)
        # The form takes a value when its field is left; follow the typing
        # too, so Add lights up without having to Tab out first.
        self.editor.value.textEdited.connect(self._on_value_typed)
        lay.addWidget(_scrolling(self.editor), 1)
        self.issue_label = QLabel("")
        self.issue_label.setWordWrap(True)
        self.issue_label.setTextFormat(Qt.RichText)
        lay.addWidget(self.issue_label)
        btns = QHBoxLayout()
        self.add_btn = QPushButton("Add")
        self.add_btn.clicked.connect(self._on_add)
        self.cancel_btn = QPushButton("Cancel")
        self.cancel_btn.setToolTip("Close without adding anything (Esc)")
        self.cancel_btn.clicked.connect(self.cancelled.emit)
        btns.addWidget(self.add_btn)
        btns.addWidget(self.cancel_btn)
        btns.addStretch(1)
        lay.addLayout(btns)
        link = QLabel(f"<a href='table' style='color:{t['accent']};'>"
                      "Open in Sources &amp; Sinks</a>")
        link.setTextFormat(Qt.RichText)
        link.setToolTip("Carry on with this row on the Sources & Sinks tab, "
                        "where Duplicate and Split across nets are")
        link.linkActivated.connect(lambda _href: self.open_table.emit())
        lay.addWidget(link)
        esc = QShortcut(QKeySequence(Qt.Key_Escape), self)
        esc.setContext(Qt.WidgetWithChildrenShortcut)
        esc.activated.connect(self.cancelled.emit)
        self.editor.load(self.entry)
        self.revalidate()
        self.focus_first()

    def focus_first(self) -> None:
        """Focus on whatever is still to fill in: the part, else the value."""
        ed = self.editor
        (ed.part if not self.entry.directive.designator else ed.value).setFocus()

    def _others(self) -> list[EditorDirective]:
        return [e.directive for e in self.entries if e is not self.entry]

    def _loads_on_net(self, d: EditorDirective) -> set[str]:
        """Parts already a load on ``d``'s net (as on the tab)."""
        if not d.p_net:
            return set()
        return {o.designator.upper() for o in self._others()
                if o.role == "SINK" and o.p_net == d.p_net and o.designator}

    def _used_on_net(self, d: EditorDirective) -> set[str]:
        """Parts already on ``d``'s net in any role (as on the tab)."""
        net = d.p_net
        if not net:
            return set()
        return {o.designator.upper() for o in self._others()
                if o.designator
                and (o.p_net == net or (o.role == "REGULATOR" and o.in_p_net == net))}

    @property
    def directive(self) -> EditorDirective:
        return self.entry.directive

    def errors(self) -> list[str]:
        return [i.text for i in self.issues if i.level == "error"]

    def revalidate(self) -> list[M.Issue]:
        """Check the new row; Add waits until it has no error."""
        mine = self.entry.directive.id
        self.issues = [i for i in M.validate(self.entries, self.view)
                       if i.entry_id == mine]
        t = _T()
        lines = [f"<span style='color:{t['err' if i.level == 'error' else 'warn']};'>"
                 f"{'✖' if i.level == 'error' else '⚠'} {_esc(i.text)}</span>"
                 for i in self.issues]
        self.issue_label.setText("<br>".join(lines))
        self.issue_label.setVisible(bool(lines))
        ok = not self.errors()
        self.add_btn.setEnabled(ok)
        self.add_btn.setToolTip(
            plain("Add it to the setup; Solve then updates the results" if ok
            else "Fix the row first: " + "; ".join(self.errors())))
        return self.issues

    def _on_value_typed(self, text: str) -> None:
        d = self.entry.directive
        v = parse_value(text)
        if self.editor.mode == "supply":
            d.voltage = v
        else:
            d.current = v
        self.revalidate()

    def _on_add(self) -> None:
        # A field still being typed in commits on focus-out, which the
        # button click has already caused; check again before handing over.
        self.revalidate()
        if not self.errors():
            self.add_requested.emit()


def _short_issue(text: str) -> str:
    """The table's Issues cell: the message without the row's own name,
    which the Part column already shows ("U3: pick the net" -> "pick the
    net")."""
    head, sep, rest = text.partition(": ")
    return rest if sep and rest else text


__all__ = ["OWNED_ROLES", "SourcesSinksPage", "entries_from_directives", "tab_view"]
