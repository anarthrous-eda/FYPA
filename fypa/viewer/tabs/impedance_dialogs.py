"""Dialogs and worker threads of the Impedance tab."""
from __future__ import annotations

import logging
import math
import threading

from PySide6.QtCore import QThread, Qt, Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from fypa.viewer.numeric import _numeric_validator
from fypa.limits import read_model_text
from fypa.viewer.plain_text import plain

log = logging.getLogger(__name__)


class _AcWorker(QThread):
    """Builds a rail's inputs and runs the distributed analysis off the GUI
    thread - the cavity mesh and eigen-decomposition take seconds on a real
    board. Cases to compare are run after the main one (the cavity is
    cached, so each is a few dense solves)."""

    progress = Signal(str)
    finished_ok = Signal(object, object)       # main RailResult, {case: res}
    failed = Signal(str)

    def __init__(self, build_inputs, rail_ac, case, compare, cache,
                 parent=None) -> None:
        super().__init__(parent)
        self._build_inputs = build_inputs
        self._rail_ac = rail_ac
        self._case = case
        self._compare = compare
        self._cache = cache
        self._cancel = threading.Event()

    def cancel(self) -> None:
        self._cancel.set()

    def run(self) -> None:
        from fypa.acpdn.cavity import CavityError
        from fypa.acpdn.rail import analyse
        try:
            self.progress.emit("Gathering the rail's capacitors and probes")
            inputs = self._build_inputs()
            res = analyse(inputs, self._rail_ac, self._case, self._cache,
                          progress=self.progress.emit,
                          cancel=self._cancel.is_set, with_effect=True)
            others = {}
            for c in self._compare:
                if self._cancel.is_set():
                    break
                others[c.id] = analyse(inputs, self._rail_ac, c, self._cache)
            self.finished_ok.emit(res, others)
        except CavityError as e:
            self.failed.emit("Cancelled." if str(e) == "cancelled" else str(e))
        except Exception as e:  # noqa: BLE001 - report, never kill the app
            log.exception("AC analysis failed")
            self.failed.emit(f"{type(e).__name__}: {e}")


def _set_combo(combo: QComboBox, data) -> None:
    combo.blockSignals(True)
    idx = combo.findData(data)
    if idx >= 0:
        combo.setCurrentIndex(idx)
    combo.blockSignals(False)


class _FuncWorker(QThread):
    """Run ``fn(progress, cancel)`` off the GUI thread."""
    progress = Signal(str)
    finished_ok = Signal(object)
    failed = Signal(str)

    def __init__(self, fn, parent=None) -> None:
        super().__init__(parent)
        self._fn = fn
        self._cancel = threading.Event()

    def cancel(self) -> None:
        self._cancel.set()

    def run(self) -> None:
        try:
            out = self._fn(self.progress.emit, self._cancel.is_set)
            self.finished_ok.emit(out)
        except Exception as e:  # noqa: BLE001 - report, never kill the app
            log.exception("Background task failed")
            self.failed.emit(f"{type(e).__name__}: {e}")


class _OptimiseDialog(QDialog):
    """Objective, margin, tolerance and the capacitors to keep."""

    def __init__(self, viewer, designators: list[str], setup,
                 near_regulators: set[str] | None = None) -> None:
        super().__init__(viewer)
        self.setWindowTitle("Optimise decoupling")
        o = setup.opt_settings or {}
        lay = QVBoxLayout(self)
        note = QLabel(
            "Finds the fewest capacitors that still meet every probe's "
            "target, by leaving parts off and swapping groups to their "
            "candidate models (Capacitor Models). Nothing in the layout "
            "moves; the result is a new case to review.")
        note.setWordWrap(True)
        lay.addWidget(note)
        form = QFormLayout()
        fmt = viewer._fmt_settings_value

        def _edit(v, tip):
            e = QLineEdit(fmt(v))
            e.setValidator(_numeric_validator(viewer, top=1e9))
            e.setToolTip(plain(tip))
            return e
        self._viewer = viewer
        self.margin = _edit(100 * float(o.get("margin", 0.10)),
                            "Stay this far under each target (%).")
        self.w_cost = _edit(float(o.get("w_cost", 0.0)),
                            "Weight of total cost against capacitor count: "
                            "1 = one unit of cost is worth one capacitor. 0 "
                            "ignores cost.")
        self.w_unique = _edit(float(o.get("w_unique", 0.0)),
                              "Weight of each distinct part number against "
                              "capacitor count. 0 ignores it.")
        form.addRow("Target margin (%)", self.margin)
        form.addRow("Cost weight", self.w_cost)
        form.addRow("Part-number weight", self.w_unique)
        self.tol = QCheckBox("The tolerance envelope must pass too")
        self.tol.setChecked(bool(o.get("tolerance", False)))
        form.addRow(self.tol)
        lay.addLayout(form)
        keep_note = QLabel(
            "Capacitors to keep (never left off). Parts within 5 mm of a "
            "regulator or source are ticked the first time: they serve the "
            "converter's own ripple and stability, which a target "
            "impedance does not see.")
        keep_note.setWordWrap(True)
        lay.addWidget(keep_note)
        self.keep = QListWidget()
        locked = set(setup.locked)
        if not (locked & set(designators)):
            locked |= set(near_regulators or ())
        for d in designators:
            it = QListWidgetItem(d)
            it.setFlags(it.flags() | Qt.ItemIsUserCheckable)
            it.setCheckState(Qt.Checked if d in locked else Qt.Unchecked)
            self.keep.addItem(it)
        lay.addWidget(self.keep, 1)
        bb = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        bb.button(QDialogButtonBox.Ok).setText("Optimise")
        bb.accepted.connect(self.accept)
        bb.rejected.connect(self.reject)
        lay.addWidget(bb)
        self.resize(420, 520)

    def values(self):
        from fypa.acpdn.optimise import OptSettings
        p = self._viewer._parse_settings_value

        def _num(e, default):
            try:
                return p(e.text())
            except ValueError:
                return default
        s = OptSettings(
            w_cost=max(_num(self.w_cost, 0.0), 0.0),
            w_unique=max(_num(self.w_unique, 0.0), 0.0),
            margin=min(max(_num(self.margin, 10.0), 0.0), 90.0) / 100.0,
            tolerance=self.tol.isChecked())
        locked = {self.keep.item(i).text() for i in range(self.keep.count())
                  if self.keep.item(i).checkState() == Qt.Checked}
        return s, locked


class _ChecklistDialog(QDialog):
    def __init__(self, parent, title: str,
                 items: list[tuple[str, str, bool]]) -> None:
        super().__init__(parent)
        self.setWindowTitle(title)
        lay = QVBoxLayout(self)
        self._list = QListWidget()
        for key, label, checked in items:
            it = QListWidgetItem(label)
            it.setFlags(it.flags() | Qt.ItemIsUserCheckable)
            it.setCheckState(Qt.Checked if checked else Qt.Unchecked)
            it.setData(Qt.UserRole, key)
            self._list.addItem(it)
        lay.addWidget(self._list)
        row = QHBoxLayout()
        for text, state in (("All", Qt.Checked), ("None", Qt.Unchecked)):
            b = QPushButton(text)
            b.clicked.connect(lambda _c=False, s=state: self._set_all(s))
            row.addWidget(b)
        row.addStretch(1)
        lay.addLayout(row)
        bb = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        bb.accepted.connect(self.accept)
        bb.rejected.connect(self.reject)
        lay.addWidget(bb)
        self.resize(420, 480)

    def _set_all(self, state) -> None:
        for i in range(self._list.count()):
            self._list.item(i).setCheckState(state)

    def checked(self) -> list[str]:
        return [self._list.item(i).data(Qt.UserRole)
                for i in range(self._list.count())
                if self._list.item(i).checkState() == Qt.Checked]


class _TargetDialog(QDialog):
    """A probe's target: flat (from the calculator, or typed), bands or
    points, with a cut-off."""

    def __init__(self, viewer, probe) -> None:
        super().__init__(viewer)
        self._viewer = viewer
        self._probe = probe
        m = probe.target
        self.setWindowTitle(f"Probe settings — {probe.name}")
        outer = QVBoxLayout(self)
        tabs = QTabWidget()
        outer.addWidget(tabs)
        target = QWidget()
        tabs.addTab(target, "Target")
        lay = QVBoxLayout(target)
        form = QFormLayout()
        self.kind = QComboBox()
        self.kind.addItem("Flat", "flat")
        self.kind.addItem("Frequency bands", "bands")
        self.kind.addItem("Points (log-interpolated)", "points")
        self.kind.setCurrentIndex(max(self.kind.findData(m.kind), 0))
        form.addRow("Shape", self.kind)
        fmt = viewer._fmt_settings_value

        def _edit(value, tip):
            e = QLineEdit(fmt(value))
            e.setValidator(_numeric_validator(viewer, top=1e12))
            e.setToolTip(plain(tip))
            return e
        self.v = _edit(m.voltage_v, "Rail voltage")
        self.ripple = _edit(m.ripple_pct, "Allowed ripple, % of the voltage")
        self.i = _edit(m.transient_current_a, "Transient current (A)")
        self.factor = QComboBox()
        self.factor.addItem("I (classic)", 1.0)
        self.factor.addItem("0.5 · I (TI SWPA222A)", 0.5)
        self.factor.setCurrentIndex(0 if m.current_factor >= 0.99 else 1)
        self.dc = _edit(m.dc_share_pct, "Share of the ripple budget kept for "
                        "DC drop (%)")
        self.z = _edit(m.z_ohm * 1e3 if math.isfinite(m.z_ohm) else 0.0,
                       "Flat target (mΩ). Typed = no longer derived.")
        self.cut = _edit(m.f_cutoff_hz / 1e6, "Cut-off (MHz)")
        form.addRow("Voltage (V)", self.v)
        form.addRow("Ripple (%)", self.ripple)
        form.addRow("Transient current (A)", self.i)
        form.addRow("Current", self.factor)
        dc_row = QHBoxLayout()
        dc_row.addWidget(self.dc)
        dc_btn = QPushButton("From the DC solve")
        dc_btn.setToolTip("Fill the DC share from the IR drop FYPA solved at "
                          "this device.")
        dc_btn.clicked.connect(self._fill_dc)
        dc_row.addWidget(dc_btn)
        form.addRow("DC share (%)", dc_row)
        calc = QPushButton("Calculate the flat target")
        calc.clicked.connect(self._calculate)
        form.addRow(calc)
        form.addRow("Flat target (mΩ)", self.z)
        form.addRow("Cut-off (MHz)", self.cut)
        lay.addLayout(form)
        lay.addWidget(QLabel("Bands (f_low_Hz, f_high_Hz, mΩ per line) or "
                             "points (f_Hz, mΩ per line):"))
        self.table = QPlainTextEdit()
        if m.kind == "bands":
            self.table.setPlainText("\n".join(
                f"{lo:g}, {hi:g}, {z * 1e3:g}" for lo, hi, z in m.bands))
        elif m.kind == "points":
            self.table.setPlainText("\n".join(
                f"{f:g}, {z * 1e3:g}" for f, z in m.points))
        lay.addWidget(self.table)
        load = QPushButton("Load points from CSV…")
        load.clicked.connect(self._load_csv)
        lay.addWidget(load)
        package = QWidget()
        tabs.addTab(package, "Measurement and package")
        pkg = QFormLayout(package)
        self.plane = QComboBox()
        self.plane.addItem("PCB plane", "plane")
        self.plane.addItem("IC supply pad", "pad")
        self.plane.addItem("IC die", "die")
        self.plane.setCurrentIndex(self.plane.findData(probe.reference_plane))
        pkg.addRow("Measure at", self.plane)
        note = QLabel(
            "The selected point sets the target check and load injection. "
            "The pad includes the via path in distributed models. Lumped omits "
            "the probe via inductance. The die is beyond the package "
            "resistance and inductance. The die capacitance loads the whole "
            "rail at all three measurement points.")
        note.setWordWrap(True)
        pkg.addRow(note)
        self.pkg_r = _edit(probe.package_r_ohm * 1e3,
                           "IC package series resistance (mΩ), optional")
        self.pkg_l = _edit(probe.package_l_h * 1e9,
                           "IC package series inductance (nH), optional")
        self.pkg_c = _edit(probe.package_c_f * 1e9,
                           "On-package / die capacitance (nF), optional")
        pkg.addRow("Package R (mΩ)", self.pkg_r)
        pkg.addRow("Package L (nH)", self.pkg_l)
        pkg.addRow("Package / die C (nF)", self.pkg_c)
        tip = QLabel(
            "Enter each physical package once. Set unused values to zero. "
            "Use Ports to compare all three points without adding probes.")
        tip.setWordWrap(True)
        pkg.addRow(tip)
        bb = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        bb.accepted.connect(self._accept)
        bb.rejected.connect(self.reject)
        outer.addWidget(bb)
        self.resize(470, 550)

    def _num(self, e) -> float:
        return self._viewer._parse_settings_value(e.text())

    def _calculate(self) -> None:
        from fypa.acpdn.targets import calculate
        try:
            z = calculate(self._num(self.v), self._num(self.ripple),
                          self._num(self.i), float(self.factor.currentData()),
                          self._num(self.dc))
        except ValueError:
            return
        self.z.setText(self._viewer._fmt_settings_value(
            z * 1e3 if math.isfinite(z) else 0.0))
        self._derived = True

    def _fill_dc(self) -> None:
        from fypa.acpdn.targets import dc_share_from_drop
        drop = _dc_drop_at(self._viewer, self._probe.label)
        if drop is None:
            QMessageBox.information(self, "DC share", "No DC solve result for "
                                    "this device.")
            return
        try:
            share = dc_share_from_drop(self._num(self.v),
                                       self._num(self.ripple), drop)
        except ValueError:
            return
        self.dc.setText(self._viewer._fmt_settings_value(share))
        self._calculate()

    def _load_csv(self) -> None:

        from fypa.acpdn.targets import parse_points_text
        path, _ = QFileDialog.getOpenFileName(self, "Target points", "",
                                              "CSV (*.csv *.txt)")
        if not path:
            return
        try:
            pts = parse_points_text(read_model_text(path))
        except (OSError, ValueError) as e:
            QMessageBox.warning(self, "Load failed", plain(str(e)))
            return
        self.kind.setCurrentIndex(self.kind.findData("points"))
        # The file is in ohms; the box shows mΩ.
        self.table.setPlainText("\n".join(f"{f:g}, {z * 1e3:g}"
                                          for f, z in pts))

    def _accept(self) -> None:
        m = self._probe.target
        try:
            v, ripple, i = (self._num(self.v), self._num(self.ripple),
                            self._num(self.i))
            dc = self._num(self.dc)
            z = self._num(self.z) * 1e-3
            cut = self._num(self.cut) * 1e6
            pkg_r = self._num(self.pkg_r) * 1e-3
            pkg_l = self._num(self.pkg_l) * 1e-9
            pkg_c = self._num(self.pkg_c) * 1e-9
            if any(not math.isfinite(x) or x < 0 for x in (pkg_r, pkg_l, pkg_c)):
                raise ValueError("Package R, L and C must be finite and non-negative.")
        except ValueError as e:
            QMessageBox.warning(self, "Invalid value", plain(str(e)))
            return
        kind = self.kind.currentData()
        rows = []
        for line in self.table.toPlainText().splitlines():
            parts = [p for p in line.replace(";", ",").replace(" ", ",")
                     .split(",") if p]
            try:
                rows.append([float(p) for p in parts])
            except ValueError:
                continue
        if kind == "bands":
            bands = [(r[0], r[1], r[2] * 1e-3) for r in rows if len(r) >= 3]
            if not bands:
                QMessageBox.warning(self, "Bands", "Enter at least one band.")
                return
            m.bands = bands
        elif kind == "points":
            pts = [(r[0], r[1] * 1e-3) for r in rows if len(r) >= 2]
            if not pts:
                QMessageBox.warning(self, "Points", "Enter at least one point.")
                return
            m.points = pts
        from fypa.acpdn.targets import calculate
        calc = calculate(v, ripple, i, float(self.factor.currentData()), dc)
        m.kind = kind
        m.voltage_v, m.ripple_pct, m.transient_current_a = v, ripple, i
        m.current_factor = float(self.factor.currentData())
        m.dc_share_pct = dc
        m.f_cutoff_hz = cut
        m.derived = math.isfinite(calc) and abs(calc - z) <= 1e-9 * max(
            calc, 1e-12) * 1e3
        m.z_ohm = z if z > 0 else math.inf
        self._probe.reference_plane = self.plane.currentData()
        self._probe.package_r_ohm = pkg_r
        self._probe.package_l_h = pkg_l
        self._probe.package_c_f = pkg_c
        self._probe.auto = False
        self.accept()


def _dc_drop_at(viewer, label: str) -> float | None:
    """Worst DC drop (V) at a SINK's pins from the loaded solve, if any."""
    md = getattr(viewer, "metadata", None) or {}
    for d in md.get("directives") or []:
        if d.get("label") != label:
            continue
        for key in ("worst_drop_v", "drop_v", "ir_drop_v"):
            if d.get(key) is not None:
                try:
                    return float(d[key])
                except (TypeError, ValueError):
                    return None
    rows = getattr(viewer, "_nodes_rows_cache", None) or []
    drops = [r.get("drop_v") for r in rows
             if str(r.get("label") or r.get("directive") or "") == label
             and r.get("drop_v") is not None]
    return max(drops) if drops else None


class _VirtualCapsDialog(QDialog):
    """Add or remove virtual capacitors on a rail and pick which case holds
    them."""

    def __init__(self, viewer, setup, rail: str) -> None:
        super().__init__(viewer)
        self._viewer = viewer
        self._setup = setup
        self._rail = rail
        self.setWindowTitle(f"Virtual capacitors - {rail}")
        lay = QVBoxLayout(self)
        note = QLabel(
            "Candidate capacitors that are not in the layout: a position on "
            "the plane pair, a value and package (library parasitics), and "
            "an assumed mounting inductance. They take part only in the "
            "cases that list them; adding one re-meshes the plane pair "
            "(a new port).")
        note.setWordWrap(True)
        lay.addWidget(note)
        self.table = QTableWidget()
        self.table.setColumnCount(7)
        self.table.setHorizontalHeaderLabels(
            ["Name", "x (mm)", "y (mm)", "C (µF)", "Package", "Mount L (nH)",
             "In active case"])
        self.table.verticalHeader().setVisible(False)
        lay.addWidget(self.table, 1)
        row = QHBoxLayout()
        add = QPushButton("Add…")
        add.clicked.connect(self._add)
        grid = QPushButton("Add a grid…")
        grid.clicked.connect(self._grid)
        rem = QPushButton("Remove selected")
        rem.clicked.connect(self._remove)
        for b in (add, grid, rem):
            row.addWidget(b)
        row.addStretch(1)
        lay.addLayout(row)
        bb = QDialogButtonBox(QDialogButtonBox.Ok)
        bb.accepted.connect(self.accept)
        lay.addWidget(bb)
        self.resize(640, 420)
        self._fill()

    def _mine(self):
        return [v for v in self._setup.virtual_caps if v.rail == self._rail]

    def _fill(self) -> None:
        case = self._setup.case(self._setup.active_case)
        vs = self._mine()
        self.table.setRowCount(len(vs))
        for r, v in enumerate(vs):
            vals = (v.name, f"{v.x_mm:g}", f"{v.y_mm:g}",
                    f"{v.capacitance_f * 1e6:g}", v.package,
                    f"{v.mount_l_h * 1e9:g}",
                    "yes" if case is not None and v.id in case.virtual
                    else "no")
            for c, text in enumerate(vals):
                it = QTableWidgetItem(text)
                it.setData(Qt.UserRole, v.id)
                self.table.setItem(r, c, it)

    def _ensure_case(self):
        from fypa.acpdn.setup import Case
        case = self._setup.case(self._setup.active_case)
        if case is None:
            case = Case(name=f"With virtual capacitors "
                             f"{len(self._setup.cases) + 1}")
            self._setup.cases.append(case)
            self._setup.active_case = case.id
        return case

    def _ask(self) -> tuple | None:
        text, ok = QInputDialog.getText(
            self, "Virtual capacitor",
            "x (mm), y (mm), capacitance (µF), package [, mount L nH]:",
            text="0, 0, 0.1, 0402, 0.5")
        if not ok or not text.strip():
            return None
        parts = [p.strip() for p in text.split(",")]
        try:
            x, y = float(parts[0]), float(parts[1])
            c = float(parts[2]) * 1e-6
            pkg = parts[3] if len(parts) > 3 and parts[3] else "0402"
            mount = float(parts[4]) * 1e-9 if len(parts) > 4 else 0.5e-9
        except (IndexError, ValueError):
            QMessageBox.warning(self, "Invalid", "Expected x, y, µF, package "
                                "[, nH].")
            return None
        return x, y, c, pkg, mount

    def _add(self) -> None:
        from fypa.acpdn.setup import VirtualCap
        got = self._ask()
        if got is None:
            return
        x, y, c, pkg, mount = got
        n = len(self._mine()) + 1
        v = VirtualCap(name=f"V{n}", rail=self._rail, x_mm=x, y_mm=y,
                       capacitance_f=c, package=pkg, mount_l_h=mount)
        self._setup.virtual_caps.append(v)
        self._ensure_case().virtual.append(v.id)
        self._fill()

    def _grid(self) -> None:
        from fypa.acpdn.setup import VirtualCap
        text, ok = QInputDialog.getText(
            self, "Grid of virtual capacitors",
            "x0, y0, x1, y1 (mm), columns, rows, capacitance (µF), package:",
            text="0, 0, 50, 50, 4, 4, 0.1, 0402")
        if not ok or not text.strip():
            return
        try:
            p = [s.strip() for s in text.split(",")]
            x0, y0, x1, y1 = (float(v) for v in p[:4])
            nx, ny = int(p[4]), int(p[5])
            c = float(p[6]) * 1e-6
            pkg = p[7] if len(p) > 7 else "0402"
        except (IndexError, ValueError):
            QMessageBox.warning(self, "Invalid", "Expected x0, y0, x1, y1, "
                                "columns, rows, µF, package.")
            return
        case = self._ensure_case()
        base = len(self._mine())
        k = 0
        for i in range(max(nx, 1)):
            for j in range(max(ny, 1)):
                x = x0 + (x1 - x0) * (i / max(nx - 1, 1))
                y = y0 + (y1 - y0) * (j / max(ny - 1, 1))
                k += 1
                v = VirtualCap(name=f"V{base + k}", rail=self._rail, x_mm=x,
                               y_mm=y, capacitance_f=c, package=pkg)
                self._setup.virtual_caps.append(v)
                case.virtual.append(v.id)
        self._fill()

    def _remove(self) -> None:
        ids = {self.table.item(r.row(), 0).data(Qt.UserRole)
               for r in self.table.selectionModel().selectedRows()}
        if not ids:
            ids = {self.table.item(i.row(), 0).data(Qt.UserRole)
                   for i in self.table.selectedIndexes()}
        self._setup.virtual_caps = [v for v in self._setup.virtual_caps
                                    if v.id not in ids]
        for c in self._setup.cases:
            c.virtual = [x for x in c.virtual if x not in ids]
        self._fill()
