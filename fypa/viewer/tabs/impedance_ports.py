"""Multiport inspection of a solved rail, without rerunning the plane solver."""
from __future__ import annotations

import numpy as np
from PySide6.QtCore import QAbstractTableModel, QModelIndex, QSignalBlocker, Qt
from PySide6.QtWidgets import (
    QAbstractItemView, QComboBox, QHBoxLayout, QLabel, QLineEdit, QSlider,
    QSplitter, QTableView, QVBoxLayout, QWidget,
)

from fypa.viewer.numeric import _numeric_validator
from fypa.viewer.plain_text import plain
from fypa.viewer.theme import _T


def probe_label(probe) -> str:
    return f"{probe.name or probe.label} · {probe.reference_plane}"


def _phasor(value, suffix=""):
    if not np.isfinite(value):
        return "Open / undefined"
    if not value:
        return "0" + suffix
    return f"{abs(value):.5g}{suffix}  ({np.angle(value, deg=True):.1f}°)"


def _milliohms(values):
    # An electrically open rail has infinite Z. Avoid invalid complex
    # products and keep these gaps in the graph and the phasor readout.
    with np.errstate(invalid="ignore"):
        return values * 1e3


class _Phasors(QAbstractTableModel):
    """Only format the visible cells of a potentially large transfer matrix."""

    def __init__(self, parent):
        super().__init__(parent)
        self.rows = []
        self.columns = []
        self.values = np.empty((0, 0), complex)
        self.unit = ""

    def set_labels(self, rows, columns, unit):
        if (self.rows, self.columns, self.unit) == (rows, columns, unit):
            return
        self.beginResetModel()
        self.rows, self.columns, self.unit = rows, columns, unit
        self.values = np.empty((0, 0), complex)
        self.endResetModel()

    def show_sample(self, values):
        self.values = values
        if self.rows and self.columns:
            self.dataChanged.emit(self.index(0, 0), self.index(
                len(self.rows) - 1, len(self.columns) - 1))

    def rowCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self.rows)

    def columnCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self.columns)

    def headerData(self, section, orientation, role=Qt.ItemDataRole.DisplayRole):
        if role in (Qt.ItemDataRole.DisplayRole, Qt.ItemDataRole.ToolTipRole):
            return (self.rows if orientation == Qt.Orientation.Vertical else self.columns)[section]

    def data(self, index, role=Qt.ItemDataRole.DisplayRole):
        if not index.isValid() or not self.values.size:
            return None
        if role == Qt.ItemDataRole.TextAlignmentRole:
            return Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
        v = self.values[index.row(), index.column()]
        if role == Qt.ItemDataRole.DisplayRole:
            return _phasor(v)
        if role == Qt.ItemDataRole.ToolTipRole and np.isfinite(v):
            return f"{v.real:.8g} {v.imag:+.8g}j {self.unit}"


class ImpedancePorts(QWidget):
    """Rows are observation ports, columns are excitation ports."""

    def __init__(self, viewer):
        from matplotlib.backends.backend_qtagg import FigureCanvasQTAgg
        from matplotlib.figure import Figure

        super().__init__()
        self._viewer = viewer
        self._result = None
        self._diagonals = {}
        self._sample_hz = 100e6
        self._marker = None
        self._lines = []
        self._traces = {}
        layout = QVBoxLayout(self)
        layout.setContentsMargins(4, 6, 4, 4)
        top = QHBoxLayout()
        self.mode = QComboBox()
        self.mode.addItem("Transfer matrix", "matrix")
        self.mode.addItem("Plane / pad / die", "compare")
        self.mode.addItem("Bank currents", "banks")
        top.addWidget(self.mode)
        self.drive, self.sense = QComboBox(), QComboBox()
        self._sense_label = QLabel("Observe")
        for label, combo in ((QLabel("Excite"), self.drive),
                             (self._sense_label, self.sense)):
            label.setBuddy(combo)
            combo.setSizeAdjustPolicy(
                QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
            combo.setMinimumContentsLength(7)
            top.addWidget(label)
            top.addWidget(combo, 1)
        layout.addLayout(top)
        self.note = QLabel()
        self.note.setWordWrap(True)
        layout.addWidget(self.note)

        split = QSplitter(Qt.Orientation.Vertical)
        split.setChildrenCollapsible(False)
        chart = QWidget()
        box = QVBoxLayout(chart)
        box.setContentsMargins(0, 0, 0, 2)
        self.figure = Figure(figsize=(6, 3), layout="constrained")
        self.canvas = FigureCanvasQTAgg(self.figure)
        self.axes = self.figure.add_subplot(111)
        self.canvas.mpl_connect("button_press_event", self._inspect)
        box.addWidget(self.canvas, 1)
        row = QHBoxLayout()
        row.addWidget(QLabel("Frequency (MHz)"))
        self.freq = QLineEdit()
        self.freq.setValidator(_numeric_validator(self.freq, top=1e7))
        self.freq.setMaximumWidth(116)
        self.freq.setToolTip("Jump to the nearest solved sample, or click the graph.")
        self.freq.editingFinished.connect(self._jump)
        row.addWidget(self.freq)
        self.slider = QSlider(Qt.Orientation.Horizontal)
        self.slider.setAccessibleName("Frequency sample")
        self.slider.valueChanged.connect(self._sample)
        row.addWidget(self.slider, 1)
        self.readout = QLabel()
        self.readout.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        row.addWidget(self.readout)
        box.addLayout(row)
        split.addWidget(chart)
        self.table = QTableView()
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setAlternatingRowColors(True)
        self.table.horizontalHeader().setDefaultSectionSize(176)
        self.table.horizontalHeader().setStretchLastSection(True)
        self.table.verticalHeader().setMaximumWidth(240)
        self.model = _Phasors(self.table)
        self.table.setModel(self.model)
        self.table.selectionModel().currentChanged.connect(self._choose_cell)
        split.addWidget(self.table)
        split.setSizes([310, 145])
        layout.addWidget(split, 1)
        for combo in (self.mode, self.drive, self.sense):
            combo.currentIndexChanged.connect(self._plot)

    def pair(self, result):
        """Resolve by id so disabled or missing probes cannot shift a selection."""
        ids = [cv.probe.id for cv in result.curves]

        def find(combo, default):
            key = combo.currentData()
            return ids.index(key) if key in ids else default

        return find(self.drive, 0), find(self.sense, min(1, len(ids) - 1))

    def set_result(self, result):
        valid = result is not None and bool(result.curves) and result.transfer is not None
        if self._result is not result:
            self._diagonals.clear()
        self._result = result if valid else None
        self._marker = None
        self._traces = {}
        self._lines = []
        indices = self.pair(result) if valid else (0, 0)
        for combo, index in zip((self.drive, self.sense), indices):
            with QSignalBlocker(combo):
                # Keep each id across a distributed solve when there is no
                # result to display, without showing obsolete port labels.
                if not valid:
                    key = combo.currentData()
                    combo.clear()
                    combo.addItem("", key)
                    continue
                combo.clear()
                for i, cv in enumerate(result.curves, 1):
                    combo.addItem(f"{i}  {probe_label(cv.probe)}", cv.probe.id)
                combo.setCurrentIndex(index)
        self.setEnabled(valid)
        if not valid:
            self.axes.clear()
            self.axes.set_axis_off()
            self._viewer._style_impedance_axes(self.axes, self.figure)
            self.canvas.draw_idle()
            self.model.set_labels([], [], "")
            self.note.setText("Run the selected rail model with at least one probe.")
            self.readout.clear()
            self.freq.clear()
            return
        f = result.freqs_hz
        with QSignalBlocker(self.slider):
            self.slider.setRange(0, len(f) - 1)
            self.slider.setValue(int(np.argmin(abs(f - self._sample_hz))))
        self._plot()

    def _plot(self):
        res = self._result
        if res is None:
            return
        src, dst = self.pair(res)
        mode = self.mode.currentData()
        matrix = mode == "matrix"
        self._sense_label.setVisible(matrix)
        self.sense.setVisible(matrix)
        self.drive.setToolTip(plain(self.drive.currentText()))
        self.sense.setToolTip(plain(self.sense.currentText()))
        self._traces = {}
        self._lines = []
        ax = self.axes
        ax.clear()
        level = {"lumped": "Lumped omits probe via inductance. ",
                 "quasi": "Quasi-static. ", "plane": "Plane solve. "}[res.level]
        unit = "A" if mode == "banks" else "mΩ"
        if matrix:
            self.note.setText(
                level + "Select a cell to plot |Z| in mΩ. Rows observe voltage, columns "
                "inject current. The diagonal gives self-impedance.")
            names = [self.drive.itemText(i) for i in range(len(res.curves))]
            self.model.set_labels(names, names, unit)
            self._traces[f"Z[{dst + 1}, {src + 1}]"] = _milliohms(res.transfer[:, dst, src])
        elif mode == "compare":
            self.note.setText(
                level + "Self-impedance at three points on the same loaded network. "
                "Traces coincide where there is no intervening impedance.")
            try:
                for location in ("plane", "pad", "die"):
                    # Cache just F × P, so changing probe does not re-solve
                    # the network or retain three extra F × P × P matrices.
                    if location not in self._diagonals:
                        self._diagonals[location] = _milliohms(np.diagonal(
                            res.matrix(reference_plane=location), axis1=1, axis2=2))
                    self._traces[location.title()] = self._diagonals[location][:, src]
            except (ValueError, np.linalg.LinAlgError) as exc:
                self._traces.clear()
                self.note.setText(f"Could not compare measurement points. {exc}")
        else:
            self.note.setText(
                level + "Current delivered for a 1 A load at the selected port. "
                "Opposing phases can produce magnitudes above 1 A. Select a row to highlight.")
            self._traces = res.bank_currents(excite=src)
            if not self._traces:
                self.note.setText("No modelled capacitor banks at this rail.")
        if not matrix:
            self.model.set_labels(list(self._traces), [f"Magnitude ({unit}) and phase"], unit)

        # Show zero banks in the table but avoid log(0) when every trace is zero.
        if any(np.any(np.isfinite(values) & (abs(values) > 0))
               for values in self._traces.values()):
            ax.set_yscale("log")
        for j, (name, values) in enumerate(self._traces.items()):
            style = ("-", "--", ":")[j] if mode == "compare" else "-"
            ln, = ax.semilogx(res.freqs_hz, np.abs(values), style, label=name, lw=1.6)
            self._lines.append(ln)
        ax.set_xlim(res.freqs_hz[0], res.freqs_hz[-1])
        ax.set_xlabel("Frequency (Hz)")
        ax.set_ylabel("|I| (A)" if mode == "banks" else "|Z| (mΩ)")
        ax.grid(True, which="both", alpha=0.22)
        if 0 < len(self._lines) <= 6 and all(len(key) < 38 for key in self._traces):
            ax.legend(fontsize=8, ncol=2 if len(self._lines) > 3 else 1)
        self._viewer._style_impedance_axes(ax, self.figure)
        self._marker = ax.axvline(self._sample_hz, ls=":", lw=1.2, color=_T()["fg"])
        if matrix:
            self.table.setCurrentIndex(self.model.index(dst, src))
        self._sample(self.slider.value())

    def _choose_cell(self, current, previous):
        if not current.isValid() or self._result is None:
            return
        if self.mode.currentData() == "matrix":
            src, dst = current.column(), current.row()
            if (src, dst) != self.pair(self._result):
                with QSignalBlocker(self.drive), QSignalBlocker(self.sense):
                    self.drive.setCurrentIndex(src)
                    self.sense.setCurrentIndex(dst)
                self._plot()
        else:
            for j, artist in enumerate(self._lines):
                artist.set_alpha(1.0 if current.row() == j else 0.35)
                artist.set_linewidth(2.3 if current.row() == j else 1.2)
                artist.set_zorder(3 if current.row() == j else 2)
            self.canvas.draw_idle()

    def _inspect(self, event):
        if event.inaxes is self.axes and event.xdata is not None:
            self._nearest(event.xdata)

    def _jump(self):
        if self._result is not None:
            try:
                self._nearest(float(self.freq.text()) * 1e6)
            except ValueError:
                self._sample(self.slider.value())

    def _nearest(self, hz):
        if self._result is not None:
            i = int(np.argmin(abs(self._result.freqs_hz - hz)))
            if self.slider.value() == i:
                self._sample(i)
            else:
                self.slider.setValue(i)

    def _sample(self, i):
        if self._result is None or self._marker is None:
            return
        self._sample_hz = self._result.freqs_hz[i]
        self.freq.setText(f"{self._sample_hz * 1e-6:.8g}")
        self._marker.set_xdata([self._sample_hz] * 2)
        if self.mode.currentData() == "matrix":
            data = _milliohms(self._result.transfer[i])
            src, dst = self.pair(self._result)
            self.readout.setText(_phasor(data[dst, src], " mΩ"))
        else:
            data = np.array([trace[i] for trace in self._traces.values()])[:, None]
            self.readout.clear()
        self.model.show_sample(data)
        self.canvas.draw_idle()
