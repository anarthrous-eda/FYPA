"""The Impedance tab: where on the board impedance is read (probes), the
regulator model, cases, and Z(f) at three levels of model.

* **Lumped** - every element in parallel (:mod:`fypa.caploop.impedance`).
  Instant, the same for every probe: it says nothing about *where*.
* **Quasi-static** - the plane pair's static inductance between every port
  plus its capacitance (:mod:`fypa.acpdn.cavity`): each probe gets its own
  curve. Valid below the first plane resonance.
* **Plane solve** - the plane pair as a lossy cavity: resonances, a spatial
  map, the resonant modes.

The two distributed levels run on a worker thread (the cavity is meshed and
decomposed once and cached, so cases, capacitor models and targets replay in
milliseconds). Every plot says which level made it and where it is read.
"""
from __future__ import annotations

import dataclasses
import logging
import math
import threading
from typing import NamedTuple

import matplotlib
import matplotlib.colors
import numpy as np
from PySide6.QtCore import QThread, Qt, Signal
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QFrame,
    QGroupBox,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMenu,
    QMessageBox,
    QPlainTextEdit,
    QProgressDialog,
    QPushButton,
    QScrollArea,
    QSlider,
    QSpinBox,
    QStackedWidget,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from fypa.viewer.numeric import _numeric_validator, _NumericCellDelegate, \
    _parse_numeric_text
from fypa.viewer.tabs.capacitors import _PKG_CANONICAL_ROLE
from fypa.viewer.theme import _T
from fypa.viewer.widgets import (
    _esc,
    _make_floating_tooltip,
    _move_tooltip_to_cursor,
    _qt_widget_alive,
)

log = logging.getLogger(__name__)

# Capacitor traces beyond this many carry no legend label. A rail with dozens
# of decoupling caps otherwise produces a legend taller than the axes, hiding
# the |Z| trace and the anti-resonance markers the tab exists to show; the
# unlabelled traces stay identifiable by colour and the hover tooltip.
_IMP_MAX_LEGEND_BRANCHES = 8

_LEVELS = (("lumped", "Lumped - instant, no position"),
           ("quasi", "Quasi-static - per probe, below resonances"),
           ("plane", "Plane solve - resonances and maps"))
_ACCURACY = (("speed", "Speed"), ("balanced", "Balanced"),
             ("accuracy", "Accuracy"))


class _ImpBranch(NamedTuple):
    """One capacitor's |Z| trace, plus everything the hover hit-test needs.

    ``log_f`` / ``log_z`` are precomputed per replot: the hit-test runs on
    every mouse-move, and recomputing ``log10`` over the whole sweep there made
    each event O(branches x samples) on the GUI thread. ``color`` is kept so
    the highlight can be undone without re-deriving the palette.
    """

    line: object
    designator: str
    freqs: object
    z: object
    log_f: object
    log_z: object
    color: str


def _branch_colors(n: int) -> list[str]:
    """Distinct colours for the per-capacitor traces (tab20 reads on both
    themes)."""
    cmap = matplotlib.colormaps["tab20"]
    return [matplotlib.colors.to_hex(cmap(i % cmap.N)) for i in range(n)]


def _probe_colors(n: int) -> list[str]:
    cmap = matplotlib.colormaps["tab10"]
    return [matplotlib.colors.to_hex(cmap(i % cmap.N)) for i in range(n)]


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


class _ImpedanceTabMixin:
    """The Impedance tab."""

    # --- construction -----------------------------------------------------------

    def _build_impedance_tab(self) -> QWidget:
        from matplotlib.backends.backend_qtagg import (
            FigureCanvasQTAgg,
            NavigationToolbar2QT,
        )
        from matplotlib.figure import Figure

        widget = QWidget(self.tabs)
        outer = QHBoxLayout(widget)
        outer.setContentsMargins(8, 8, 8, 8)
        t = _T()

        side = QVBoxLayout()
        side.setSpacing(8)

        rail_row = QHBoxLayout()
        self.imp_rail_label = QLabel("Rail:")
        rail_row.addWidget(self.imp_rail_label)
        self.imp_rail_combo = QComboBox()
        self.imp_rail_combo.setToolTip(
            "Rails carrying at least one included decoupling capacitor.")
        self.imp_rail_combo.currentTextChanged.connect(
            self._on_impedance_rail_changed)
        rail_row.addWidget(self.imp_rail_combo, 1)
        side.addLayout(rail_row)

        # --- analysis level, sweep, case
        an_box = QGroupBox("Analysis")
        an = QFormLayout(an_box)
        self.imp_level_combo = QComboBox()
        for key, label in _LEVELS:
            self.imp_level_combo.addItem(label, key)
        self.imp_level_combo.setToolTip(
            "Lumped: every part in parallel, the same everywhere on the "
            "rail. Quasi-static: the plane pair's inductance between every "
            "part and each probe, so each probe gets its own curve; valid "
            "below the first plane resonance. Plane solve: adds the plane "
            "pair's resonances, losses and the spatial map.")
        self.imp_level_combo.currentIndexChanged.connect(
            self._on_imp_level_changed)
        an.addRow("Level", self.imp_level_combo)
        self.imp_accuracy_combo = QComboBox()
        for key, label in _ACCURACY:
            self.imp_accuracy_combo.addItem(label, key)
        self.imp_accuracy_combo.setToolTip(
            "Mesh density of the plane solve. Speed for a first look, "
            "Accuracy for sign-off.")
        an.addRow("Accuracy", self.imp_accuracy_combo)
        self.imp_fmin_edit = QLineEdit()
        self.imp_fmaxsweep_edit = QLineEdit()
        for e in (self.imp_fmin_edit, self.imp_fmaxsweep_edit):
            e.setValidator(_numeric_validator(self, top=1e12))
            e.setMaximumWidth(120)
        self.imp_fmin_edit.setToolTip("Lowest swept frequency (kHz).")
        self.imp_fmaxsweep_edit.setToolTip("Highest swept frequency (MHz).")
        an.addRow("Sweep from (kHz)", self.imp_fmin_edit)
        an.addRow("Sweep to (MHz)", self.imp_fmaxsweep_edit)
        case_row = QHBoxLayout()
        self.imp_case_combo = QComboBox()
        self.imp_case_combo.setToolTip(
            "A what-if: capacitors left off, groups on another candidate "
            "model, virtual capacitors added. Switching needs no plane "
            "re-solve unless it adds a virtual capacitor.")
        self.imp_case_combo.currentIndexChanged.connect(
            self._on_imp_case_changed)
        case_row.addWidget(self.imp_case_combo, 1)
        cases_btn = QPushButton("Cases…")
        cases_btn.clicked.connect(self._on_imp_cases_menu)
        case_row.addWidget(cases_btn)
        an.addRow("Case", case_row)
        self.imp_run_btn = QPushButton("Run plane model")
        self.imp_run_btn.setToolTip(
            "Mesh and solve the plane pair for this rail (quasi-static and "
            "plane levels). Cached: cases and model edits replay at once.")
        self.imp_run_btn.clicked.connect(self._on_imp_run)
        an.addRow(self.imp_run_btn)
        side.addWidget(an_box)

        # --- probes
        pr_box = QGroupBox("Probes - where impedance is read")
        pl = QVBoxLayout(pr_box)
        self.imp_probe_list = QListWidget()
        self.imp_probe_list.setMaximumHeight(110)
        self.imp_probe_list.setToolTip(
            "Each probe is a device's power pins (or a point on the plane). "
            "Ticked probes are plotted; each has its own target. Made from "
            "every SINK on the rail - add, remove or edit them here.")
        self.imp_probe_list.itemChanged.connect(self._on_imp_probe_toggled)
        self.imp_probe_list.itemDoubleClicked.connect(
            lambda _i: self._on_imp_probe_target())
        pl.addWidget(self.imp_probe_list)
        pb = QHBoxLayout()
        for text, slot, tip in (
                ("Add…", self._on_imp_probe_add,
                 "Add a probe at a device, a pin group, a pin pair or a "
                 "point."),
                ("Remove", self._on_imp_probe_remove, "Remove the probe."),
                ("Target…", self._on_imp_probe_target,
                 "Edit this probe's target: flat, bands or points, cut-off, "
                 "and the calculator.")):
            b = QPushButton(text)
            b.setToolTip(tip)
            b.clicked.connect(slot)
            pb.addWidget(b)
        pl.addLayout(pb)
        side.addWidget(pr_box)

        # --- rail default target (calculator inputs)
        mask_box = QGroupBox("Target impedance (rail default)")
        mask_form = QFormLayout(mask_box)
        self.imp_ripple_edit = QLineEdit()
        self.imp_ripple_edit.setToolTip(
            "Allowed rail ripple as a percentage of the nominal voltage.")
        self.imp_itran_edit = QLineEdit()
        self.imp_itran_edit.setToolTip(
            "Transient (step) current the device draws. Z_target = "
            "V · ripple% / I_transient.")
        self.imp_fmax_edit = QLineEdit()
        self.imp_fmax_edit.setToolTip(
            "Cut-off frequency up to which the mask is checked. Beyond it, "
            "package and die decoupling take over and board capacitors no "
            "longer help (Intel's F_EFFECTIVE, TI's F_MAX).")
        for e in (self.imp_ripple_edit, self.imp_itran_edit,
                  self.imp_fmax_edit):
            e.setValidator(_numeric_validator(self, top=1e12))
            e.setMaximumWidth(120)
        mask_form.addRow("Ripple (%)", self.imp_ripple_edit)
        mask_form.addRow("Transient current (A)", self.imp_itran_edit)
        mask_form.addRow("Cut-off (MHz)", self.imp_fmax_edit)
        self.imp_ztarget_label = QLabel("-")
        self.imp_ztarget_label.setStyleSheet(
            f"QLabel {{ color: {t['fg_muted']}; }}")
        mask_form.addRow("Z_target", self.imp_ztarget_label)
        side.addWidget(mask_box)

        # --- VRM
        vrm_box = QGroupBox("Voltage regulator")
        vf = QFormLayout(vrm_box)
        self.imp_vrm_status = QLabel("-")
        self.imp_vrm_status.setWordWrap(True)
        vf.addRow(self.imp_vrm_status)
        self.imp_vrm_kind_combo = QComboBox()
        self.imp_vrm_kind_combo.addItem("R-L", "rl")
        self.imp_vrm_kind_combo.addItem("Open loop (no VRM)", "open")
        self.imp_vrm_kind_combo.setToolTip(
            "R-L: resistive up to the loop bandwidth, inductive above. Open "
            "loop leaves the regulator out; the mask is then only checked "
            "above the loop bandwidth.")
        vf.addRow("Model", self.imp_vrm_kind_combo)
        self.imp_vrm_r_edit = QLineEdit()
        self.imp_vrm_r_edit.setToolTip(
            "Closed-loop output resistance of the regulator - the floor "
            "|Z| settles to at low frequency.")
        self.imp_vrm_l_edit = QLineEdit()
        self.imp_vrm_l_edit.setToolTip(
            "Output inductance: stands in for the control loop running out "
            "of gain above its bandwidth, plus the path to the plane.")
        self.imp_vrm_bw_edit = QLineEdit()
        self.imp_vrm_bw_edit.setToolTip(
            "Loop bandwidth. While the model is assumed, the mask is not "
            "judged below it and that band is shaded on the plot.")
        for e in (self.imp_vrm_r_edit, self.imp_vrm_l_edit,
                  self.imp_vrm_bw_edit):
            e.setValidator(_numeric_validator(self, top=1e12))
            e.setMaximumWidth(120)
        vf.addRow("R (mΩ)", self.imp_vrm_r_edit)
        vf.addRow("L (nH)", self.imp_vrm_l_edit)
        vf.addRow("Loop bandwidth (kHz)", self.imp_vrm_bw_edit)
        self.imp_vrm_adv_check = QCheckBox("Advanced")
        self.imp_vrm_adv_check.setToolTip(
            "Four-element model, an imported output impedance, phase count "
            "and output-capacitor handling.")
        self.imp_vrm_adv_check.toggled.connect(self._on_imp_vrm_advanced)
        vf.addRow(self.imp_vrm_adv_check)
        self.imp_vrm_adv = QWidget()
        af = QFormLayout(self.imp_vrm_adv)
        af.setContentsMargins(0, 0, 0, 0)
        self.imp_vrm_adv_kind = QComboBox()
        self.imp_vrm_adv_kind.addItem("Basic model above", "")
        self.imp_vrm_adv_kind.addItem("Four-element", "four")
        self.imp_vrm_adv_kind.addItem("Imported impedance", "table")
        af.addRow("Model", self.imp_vrm_adv_kind)
        self.imp_vrm_four_edits = {}
        for key, label in (("r0_ohm", "R0 (mΩ)"), ("lout_h", "Lout (nH)"),
                           ("rflat_ohm", "Rflat (mΩ)"),
                           ("lslew_h", "Lslew (nH)")):
            e = QLineEdit()
            e.setValidator(_numeric_validator(self, top=1e12))
            e.setMaximumWidth(120)
            self.imp_vrm_four_edits[key] = e
            af.addRow(label, e)
        imp_row = QHBoxLayout()
        self.imp_vrm_table_label = QLabel("No file")
        imp_btn = QPushButton("Import…")
        imp_btn.setToolTip("Output impedance from a bench measurement or the "
                           "vendor's simulation: a 1-port Touchstone file, or "
                           "CSV columns frequency, real, imaginary (or "
                           "frequency, |Z|, phase with a header).")
        imp_btn.clicked.connect(self._on_imp_vrm_import)
        imp_row.addWidget(self.imp_vrm_table_label, 1)
        imp_row.addWidget(imp_btn)
        af.addRow("Impedance", imp_row)
        self.imp_vrm_phases = QSpinBox()
        self.imp_vrm_phases.setRange(1, 64)
        self.imp_vrm_phases.setToolTip("Phases in parallel: R and L divide "
                                       "by this count.")
        af.addRow("Phases", self.imp_vrm_phases)
        self.imp_vrm_outcaps_check = QCheckBox("Model includes output caps")
        self.imp_vrm_outcaps_check.setToolTip(
            "Tick when the entered impedance already contains the "
            "regulator's output capacitors; the parts listed below are then "
            "left out so they are not counted twice.")
        af.addRow(self.imp_vrm_outcaps_check)
        self.imp_vrm_outcaps_edit = QLineEdit()
        self.imp_vrm_outcaps_edit.setPlaceholderText("C10, C11, …")
        af.addRow("Output caps", self.imp_vrm_outcaps_edit)
        step_btn = QPushButton("R-L from a load step…")
        step_btn.setToolTip("Derive R and L from the datasheet's load-step "
                            "plot: droop, response time and step current.")
        step_btn.clicked.connect(self._on_imp_vrm_from_step)
        af.addRow(step_btn)
        self.imp_vrm_adv.setVisible(False)
        vf.addRow(self.imp_vrm_adv)
        side.addWidget(vrm_box)

        plane_box = QGroupBox("Display")
        plane_layout = QVBoxLayout(plane_box)
        self.imp_plane_check = QCheckBox("Plane-pair capacitance (lumped)")
        self.imp_plane_check.setChecked(True)
        self.imp_plane_check.setToolTip(
            "ε0·εr·A/h over the rail's reference cavity, using the stackup's "
            "extracted Dk. Small, but it sets the high-frequency tail. The "
            "distributed levels always include the plane pair.")
        self.imp_plane_check.toggled.connect(self._replot_impedance)
        plane_layout.addWidget(self.imp_plane_check)
        self.imp_plane_label = QLabel("-")
        self.imp_plane_label.setStyleSheet(
            f"QLabel {{ color: {t['fg_muted']}; }}")
        self.imp_plane_label.setWordWrap(True)
        plane_layout.addWidget(self.imp_plane_label)
        self.imp_show_branches = QCheckBox("Show individual capacitors")
        self.imp_show_branches.setToolTip(
            "Draw each capacitor's own |Z| faintly (lumped level). Hover a "
            "trace to highlight it and show its designator.")
        self.imp_show_branches.toggled.connect(self._replot_impedance)
        plane_layout.addWidget(self.imp_show_branches)
        self.imp_open_loop_check = QCheckBox("Overlay without the VRM")
        self.imp_open_loop_check.setToolTip(
            "Also draw each curve with the regulator removed, to show what "
            "the VRM model contributes.")
        self.imp_open_loop_check.toggled.connect(self._replot_impedance)
        plane_layout.addWidget(self.imp_open_loop_check)
        self.imp_transfer_check = QCheckBox("Transfer impedance between the "
                                            "first two probes")
        self.imp_transfer_check.toggled.connect(self._replot_impedance)
        plane_layout.addWidget(self.imp_transfer_check)
        self.imp_tol_check = QCheckBox("Tolerance envelope")
        self.imp_tol_check.setToolTip(
            "Shade the spread of |Z| at the first probe with every capacitor "
            "drawn within its tolerance (and ESR within ±20 %).")
        self.imp_tol_check.toggled.connect(self._on_imp_model_options)
        plane_layout.addWidget(self.imp_tol_check)

        model_box = QGroupBox("Capacitor model depth")
        ml_ = QVBoxLayout(model_box)
        self.imp_derate_check = QCheckBox(
            "Derate capacitance (DC bias, temperature, ageing)")
        self.imp_derate_check.setToolTip(
            "Class-II ceramics lose capacitance under DC bias - a 0.1 µF "
            "10 V X7R at 10 V keeps about 75 % in 0402 and 30 % in 0201. "
            "FYPA estimates the loss at the rail voltage; set the vendor's "
            "figure per group on Capacitor Models (double-click C eff).")
        self.imp_derate_check.toggled.connect(self._on_imp_model_options)
        ml_.addWidget(self.imp_derate_check)
        self.imp_freq_esr_check = QCheckBox(
            "Frequency-dependent ESR (dielectric loss)")
        self.imp_freq_esr_check.setToolTip(
            "Adds the dielectric's loss, DF/(ωC), to each ceramic's ESR: "
            "large at low frequency, negligible near resonance. Typical DF: "
            "X7R/X5R 1.5-2 %, C0G 0.1 %.")
        self.imp_freq_esr_check.toggled.connect(self._on_imp_model_options)
        ml_.addWidget(self.imp_freq_esr_check)
        series_btn = QPushButton("Series parts…")
        series_btn.setToolTip(
            "AC models for parts in series in this rail - ferrite beads, "
            "sense resistors, inductors. Used by the quasi-static and plane "
            "levels.")
        series_btn.clicked.connect(self._imp_series_parts)
        ml_.addWidget(series_btn)
        side.addWidget(model_box)
        side.addWidget(plane_box)

        apply_btn = QPushButton("Apply && Recompute")
        apply_btn.setToolTip(
            "Apply the target, VRM and sweep values above and redraw. They "
            "persist in the .fypa project file and the design's setup "
            "sidecar, per rail.")
        apply_btn.clicked.connect(self._on_impedance_apply)
        side.addWidget(apply_btn)
        side.addStretch(1)

        side_wrap = QWidget()
        side_wrap.setLayout(side)
        side_wrap.setMaximumWidth(380)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        scroll.setWidget(side_wrap)
        scroll.setMaximumWidth(400)
        outer.addWidget(scroll)

        # ----- right: views
        right = QVBoxLayout()
        self.imp_views = QTabWidget()
        # Impedance
        zpage = QWidget()
        zl = QVBoxLayout(zpage)
        zl.setContentsMargins(0, 0, 0, 0)
        self._imp_figure = Figure(figsize=(7, 5), layout="constrained")
        self._imp_canvas = FigureCanvasQTAgg(self._imp_figure)
        self._imp_axes = self._imp_figure.add_subplot(111)
        self._imp_branch_artists: list[_ImpBranch] = []
        self._imp_branch_highlighted = None
        # This tab is destroyed and rebuilt on every theme change, taking the
        # canvas and the tooltip parented to it. Drop the stale reference here
        # or the next hover resolves a deleted C++ object.
        self._imp_branch_tooltip = None
        self._imp_canvas.mpl_connect(
            "motion_notify_event", self._on_imp_branch_hover)
        self._imp_canvas.mpl_connect(
            "figure_leave_event", self._on_imp_branch_leave)
        self._imp_canvas.mpl_connect(
            "axes_leave_event", self._on_imp_branch_leave)
        zl.addWidget(NavigationToolbar2QT(self._imp_canvas, widget))
        zl.addWidget(self._imp_canvas, 1)
        self.imp_views.addTab(zpage, "Impedance")
        # Map
        mpage = QWidget()
        ml = QVBoxLayout(mpage)
        ml.setContentsMargins(0, 0, 0, 0)
        mrow = QHBoxLayout()
        mrow.addWidget(QLabel("From probe:"))
        self.imp_map_probe = QComboBox()
        self.imp_map_probe.currentIndexChanged.connect(self._redraw_imp_map)
        mrow.addWidget(self.imp_map_probe)
        mrow.addWidget(QLabel("Frequency:"))
        self.imp_map_slider = QSlider(Qt.Horizontal)
        self.imp_map_slider.setRange(0, 400)
        self.imp_map_slider.setValue(250)
        self.imp_map_slider.valueChanged.connect(self._on_imp_map_slider)
        self.imp_map_slider.sliderReleased.connect(self._redraw_imp_map)
        mrow.addWidget(self.imp_map_slider, 1)
        self.imp_map_freq_label = QLabel("-")
        mrow.addWidget(self.imp_map_freq_label)
        ml.addLayout(mrow)
        self._imp_map_figure = Figure(figsize=(7, 5), layout="constrained")
        self._imp_map_canvas = FigureCanvasQTAgg(self._imp_map_figure)
        self._imp_map_axes = self._imp_map_figure.add_subplot(111)
        ml.addWidget(self._imp_map_canvas, 1)
        self.imp_map_note = QLabel(
            "|Z| from the chosen probe to every point of the plane pair "
            "(the voltage there for 1 A at the probe), with every capacitor "
            "and the regulator attached. Needs the plane solve.")
        self.imp_map_note.setWordWrap(True)
        self.imp_map_note.setStyleSheet(f"QLabel {{ color: {t['fg_muted']}; }}")
        ml.addWidget(self.imp_map_note)
        self.imp_views.addTab(mpage, "Map")
        # Resonances
        rpage = QWidget()
        rl = QVBoxLayout(rpage)
        rl.setContentsMargins(0, 0, 0, 0)
        rnote = QLabel(
            "Plane-pair resonant modes (bare plane pair: no capacitors) and "
            "the anti-resonance peaks of each probe's curve. Click a mode to "
            "show its shape on the Map.")
        rnote.setWordWrap(True)
        rl.addWidget(rnote)
        self.imp_modes_table = QTableWidget()
        self.imp_modes_table.setColumnCount(4)
        self.imp_modes_table.setHorizontalHeaderLabels(
            ["What", "Frequency (MHz)", "|Z| or Q", "Note"])
        self.imp_modes_table.verticalHeader().setVisible(False)
        self.imp_modes_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.imp_modes_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.imp_modes_table.horizontalHeader().setStretchLastSection(True)
        self.imp_modes_table.cellClicked.connect(self._on_imp_mode_clicked)
        rl.addWidget(self.imp_modes_table, 1)
        self.imp_views.addTab(rpage, "Resonances")
        # Capacitors
        cpage = QWidget()
        cl = QVBoxLayout(cpage)
        cl.setContentsMargins(0, 0, 0, 0)
        crow = QHBoxLayout()
        crow.addWidget(QLabel("Loop inductance limit (nH):"))
        self.imp_loop_limit_edit = QLineEdit()
        self.imp_loop_limit_edit.setValidator(_numeric_validator(self,
                                                                 top=1e6))
        self.imp_loop_limit_edit.setMaximumWidth(80)
        self.imp_loop_limit_edit.setToolTip(
            "TI specifies a maximum loop inductance per capacitor (1.5 nH in "
            "SPRAC76 / SPRABJ7). Also sets the Rating column on Capacitors.")
        self.imp_loop_limit_edit.editingFinished.connect(
            self._on_imp_loop_limit)
        crow.addWidget(self.imp_loop_limit_edit)
        self.imp_loop_esl_check = QCheckBox("Count the part's own ESL")
        self.imp_loop_esl_check.setToolTip(
            "TI's documents use both definitions: with the capacitor's ESL "
            "and without it ('loop ESL excluding the intrinsic decap ESL').")
        self.imp_loop_esl_check.toggled.connect(self._on_imp_loop_limit)
        crow.addWidget(self.imp_loop_esl_check)
        crow.addSpacing(12)
        crow.addWidget(QLabel("ESR window (mΩ):"))
        self.imp_esr_min_edit = QLineEdit()
        self.imp_esr_max_edit = QLineEdit()
        for e, tip in ((self.imp_esr_min_edit,
                        "Lowest ESR for this rail's capacitors (empty = no "
                        "limit). Too low leaves a high-Q anti-resonance."),
                       (self.imp_esr_max_edit,
                        "Highest ESR (empty = no limit). AMD/Xilinx "
                        "specify windows such as 1-20 mΩ.")):
            e.setValidator(_numeric_validator(self, top=1e9))
            e.setMaximumWidth(60)
            e.setToolTip(tip)
            e.editingFinished.connect(self._on_imp_esr_window)
        crow.addWidget(self.imp_esr_min_edit)
        crow.addWidget(QLabel("to"))
        crow.addWidget(self.imp_esr_max_edit)
        crow.addStretch(1)
        cl.addLayout(crow)
        self.imp_caps_table = QTableWidget()
        self.imp_caps_table.setColumnCount(7)
        self.imp_caps_table.setHorizontalHeaderLabels(
            ["Capacitor", "Loop to probe (nH)", "Within limit",
             "Peak rise if removed (mΩ)", "|Z| change at cut-off (mΩ)",
             "ESR window", "Model"])
        self.imp_caps_table.verticalHeader().setVisible(False)
        self.imp_caps_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.imp_caps_table.horizontalHeader().setStretchLastSection(True)
        self.imp_caps_table.setSortingEnabled(True)
        cl.addWidget(self.imp_caps_table, 1)
        self.imp_caps_note = QLabel("")
        self.imp_caps_note.setWordWrap(True)
        cl.addWidget(self.imp_caps_note)
        self.imp_views.addTab(cpage, "Capacitors")
        # Noise
        npage = QWidget()
        nl = QVBoxLayout(npage)
        nl.setContentsMargins(0, 0, 0, 0)
        nrow = QHBoxLayout()
        nrow.addWidget(QLabel("Step rise time (ns):"))
        self.imp_rise_edit = QLineEdit("1")
        self.imp_rise_edit.setValidator(_numeric_validator(self, top=1e9))
        self.imp_rise_edit.setMaximumWidth(80)
        self.imp_rise_edit.editingFinished.connect(self._redraw_imp_noise)
        nrow.addWidget(self.imp_rise_edit)
        nrow.addStretch(1)
        nl.addLayout(nrow)
        self._imp_noise_figure = Figure(figsize=(7, 4), layout="constrained")
        self._imp_noise_canvas = FigureCanvasQTAgg(self._imp_noise_figure)
        self._imp_noise_axes = self._imp_noise_figure.add_subplot(111)
        nl.addWidget(self._imp_noise_canvas, 1)
        self.imp_noise_label = QLabel("")
        self.imp_noise_label.setWordWrap(True)
        self.imp_noise_label.setTextInteractionFlags(Qt.TextSelectableByMouse)
        nl.addWidget(self.imp_noise_label)
        self.imp_views.addTab(npage, "Noise")
        self.imp_views.currentChanged.connect(self._on_imp_view_changed)
        right.addWidget(self.imp_views, 1)

        bottom = QHBoxLayout()
        self.imp_summary_label = QLabel("")
        self.imp_summary_label.setWordWrap(True)
        self.imp_summary_label.setTextInteractionFlags(
            Qt.TextSelectableByMouse)
        bottom.addWidget(self.imp_summary_label, 1)
        export_btn = QPushButton("Export ▾")
        export_btn.setToolTip("Curves as CSV, the probes' impedance matrix "
                              "as Touchstone, or the case's BOM changes.")
        export_btn.clicked.connect(self._on_imp_export_menu)
        bottom.addWidget(export_btn, 0, Qt.AlignTop)
        right.addLayout(bottom)
        outer.addLayout(right, 1)

        self._imp_result = None
        self._imp_compare = {}
        self._impedance_pages = QStackedWidget(self.tabs)
        self._impedance_pages.addWidget(self._build_cap_check_run_page(
            "Each rail's impedance is built from the mounted loop inductance "
            "of its decoupling capacitors, which comes from the capacitor "
            "check. It hasn't run for this design yet - run it here and the "
            "Capacitors tab fills in at the same time.",
            self._run_impedance_cap_check))
        self._impedance_pages.addWidget(widget)
        self._sync_impedance_page()
        self._impedance_stack = self._wrap_placeholder(self._impedance_pages)
        self._sync_placeholder_tabs()
        return self._impedance_stack

    def _sync_impedance_page(self) -> None:
        pages = getattr(self, "_impedance_pages", None)
        if pages is not None and _qt_widget_alive(pages):
            pages.setCurrentIndex(
                0 if getattr(self, "_caps_rows_cache", None) is None else 1)

    def _run_impedance_cap_check(self) -> None:
        if self._placeholder_text("_impedance_stack"):
            return
        self._impedance_populated = True
        self._populate_impedance_tab()

    # --- package library (shown on the Capacitor Models tab) ---------------------

    def _build_package_library_box(self) -> QWidget:
        """The editable MLCC case-size table: typical ESL and the reference
        ESR per package. An edited ESR applies that flat value to every part
        of the size; unedited, ESR comes from the by-value table."""
        box = QGroupBox("MLCC package table (edit to change a whole size)")
        layout = QVBoxLayout(box)
        note = QLabel(
            "ESL per case size, and ESR at 100 nF for reference. While a "
            "size's ESR is unedited, each part's ESR comes from the "
            "by-value table; editing it here applies that one value to "
            "every part of the size. Override a single part on the "
            "Capacitors tab, or a whole group on the Groups page.")
        note.setWordWrap(True)
        note.setStyleSheet(f"QLabel {{ color: {_T()['fg_muted']}; }}")
        layout.addWidget(note)

        conv_row = QHBoxLayout()
        conv_row.addWidget(QLabel("Case size convention:"))
        self.imp_footprint_conv_combo = self._build_footprint_convention_combo()
        conv_row.addWidget(self.imp_footprint_conv_combo, 1)
        layout.addLayout(conv_row)

        self.imp_pkg_table = QTableWidget()
        self.imp_pkg_table.setColumnCount(3)
        self.imp_pkg_table.setHorizontalHeaderLabels(
            ["Package", "ESL (nH)", "ESR (mΩ)"])
        self.imp_pkg_table.verticalHeader().setVisible(False)
        self.imp_pkg_table.setAlternatingRowColors(True)
        self.imp_pkg_table.horizontalHeader().setStretchLastSection(True)
        self.imp_pkg_table.setEditTriggers(
            QAbstractItemView.DoubleClicked | QAbstractItemView.EditKeyPressed)
        self.imp_pkg_table.setMinimumHeight(180)
        self._populate_package_table()
        self.imp_pkg_table.setItemDelegate(_NumericCellDelegate(self.imp_pkg_table))
        self.imp_pkg_table.itemChanged.connect(self._on_package_item_changed)
        layout.addWidget(self.imp_pkg_table)

        reset = QPushButton("Reset to defaults")
        reset.clicked.connect(self._on_package_reset)
        layout.addWidget(reset)
        return box

    def _populate_package_table(self) -> None:
        lib = self._caploop_package_library()
        table = self.imp_pkg_table
        convention = self._footprint_convention()
        self._imp_pkg_populating = True
        try:
            self._fill_package_rows(table, lib, convention)
        finally:
            self._imp_pkg_populating = False
        table.resizeColumnsToContents()

    def _fill_package_rows(self, table, lib, convention: str) -> None:
        from fypa.caploop.packages import format_package_label

        table.setRowCount(len(lib))
        for r, model in enumerate(lib):
            name = QTableWidgetItem(
                format_package_label(model.name, convention))
            name.setData(_PKG_CANONICAL_ROLE, model.name)
            name.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable)
            table.setItem(r, 0, name)
            for c, value in ((1, model.esl_nh), (2, model.esr_mohm)):
                item = QTableWidgetItem(f"{value:.4g}")
                item.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
                table.setItem(r, c, item)

    def _on_footprint_convention_changed(self, _index: int = 0) -> None:
        sender = self.sender()
        if isinstance(sender, QComboBox):
            value = sender.currentData()
        else:
            combo = getattr(self, "imp_footprint_conv_combo", None)
            value = combo.currentData() if combo else None
        if not value:
            return
        self._set_footprint_convention(str(value))
        for attr in ("caps_footprint_conv_combo", "imp_footprint_conv_combo"):
            combo = getattr(self, attr, None)
            if combo is not None and combo is not sender:
                combo.blockSignals(True)
                idx = combo.findData(value)
                if idx >= 0:
                    combo.setCurrentIndex(idx)
                combo.blockSignals(False)
        if getattr(self, "imp_pkg_table", None) is not None:
            self._populate_package_table()
        self._invalidate_caps_cache(heavy=False)
        if getattr(self, "_impedance_populated", False):
            self._replot_impedance()
        refresh = getattr(self, "_capm_refresh_if_shown", None)
        if refresh is not None:
            refresh()

    def _on_package_item_changed(self, item) -> None:
        if getattr(self, "_imp_pkg_populating", False) or item.column() == 0:
            return
        table = self.imp_pkg_table
        name_item = table.item(item.row(), 0)
        package = name_item.data(_PKG_CANONICAL_ROLE) if name_item else None
        if not package:
            return
        lib = self._caploop_package_library()
        model = lib.get(package)
        if model is None:
            return
        try:
            value = _parse_numeric_text(item.text())
            if value < 0.0:
                raise ValueError
        except ValueError:
            bad = item.text().strip()
            self._imp_pkg_populating = True
            item.setText(f"{(model.esl_nh if item.column() == 1 else model.esr_mohm):.4g}")
            self._imp_pkg_populating = False
            QMessageBox.warning(
                self, "Invalid value",
                f"{'ESL' if item.column() == 1 else 'ESR'} for {package}: "
                f"{bad!r} is not a non-negative number. Use a dot decimal "
                f"separator (0.5, not 0,5)."
            )
            return
        esl_h = value * 1e-9 if item.column() == 1 else model.esl_h
        esr_ohm = value * 1e-3 if item.column() == 2 else model.esr_ohm
        lib.set_values(package, esl_h, esr_ohm)

        proj = self._ensure_project()
        proj.viewer_settings["caploop_packages"] = lib.to_dict()
        self._display_dirty = True
        self._invalidate_caps_cache()
        self._replot_impedance()
        refresh = getattr(self, "_capm_refresh_if_shown", None)
        if refresh is not None:
            refresh()

    def _on_package_reset(self) -> None:
        lib = self._caploop_package_library()
        lib.reset()
        proj = self._ensure_project()
        proj.viewer_settings["caploop_packages"] = lib.to_dict()
        self._display_dirty = True
        self._populate_package_table()
        self._invalidate_caps_cache()
        self._replot_impedance()
        refresh = getattr(self, "_capm_refresh_if_shown", None)
        if refresh is not None:
            refresh()

    # --- rails, the AC setup -----------------------------------------------------

    def _impedance_rails(self) -> list[str]:
        rows = getattr(self, "_caps_rows_cache", None) or []
        seen: list[str] = []
        for row in rows:
            if (row.get("included", True) and row["rail"] not in seen
                    and self._cap_row_in_focus(row)):
                seen.append(row["rail"])
        return seen

    def _imp_members(self, rail: str) -> set[str]:
        return set(getattr(self, "_rail_to_members", {}).get(rail, [rail])) \
            | {rail}

    def _imp_rail_ac(self, rail: str):
        """The rail's AC setup with its probes and VRM preset filled in."""
        from fypa.acpdn.inputs import default_probes, ensure_vrm
        from fypa.caploop.identify import design_voltage_for_rail

        setup = self._ac_setup()
        r = setup.rail(rail)
        directives = (getattr(self, "metadata", None) or {}).get(
            "directives") or []
        members = self._imp_members(rail)
        ensure_vrm(r, directives, members)
        if not r.probes:
            voltage = design_voltage_for_rail(members, directives)
            r.probes = default_probes(rail, r, directives, members, voltage)
        return r

    def _rail_plane_capacitance_f(self, rail: str) -> tuple[float, str]:
        """(C_plane, explanation) for the rail's dominant reference cavity."""
        cache = getattr(self, "_imp_plane_cache", None)
        if cache is None:
            cache = self._imp_plane_cache = {}
        if rail in cache:
            return cache[rail]

        from fypa.caploop.impedance import DEFAULT_DK, plane_capacitance_f
        from fypa.caploop.tier2_fem import Tier2Error, build_cavity_sheet

        rows = [r for r in (getattr(self, "_caps_rows_cache", None) or [])
                if r["rail"] == rail and r.get("included", True)
                and r["cap"].cavity is not None]
        extracted = getattr(getattr(self, "_loaded_project", None),
                            "extracted", None)
        if not rows or extracted is None:
            cache[rail] = (0.0, "No reference cavity on this rail.")
            return cache[rail]

        counts: dict[tuple[int, int], int] = {}
        for r in rows:
            cav = r["cap"].cavity
            key = (cav.layer_rail, cav.layer_return)
            counts[key] = counts.get(key, 0) + 1
        (layer_rail, layer_return) = max(counts, key=counts.get)
        cap = next(r["cap"] for r in rows
                   if (r["cap"].cavity.layer_rail,
                       r["cap"].cavity.layer_return) == (layer_rail,
                                                         layer_return))
        cav = cap.cavity

        net_index = {n.name: i for i, n in enumerate(extracted.nets)}
        members = self._rail_to_members.get(rail, [rail])
        rail_idx = {net_index[m] for m in members if m in net_index}
        return_idx = ({net_index[cap.return_net]}
                      if cap.return_net in net_index else set())
        try:
            sheet = build_cavity_sheet(
                layer_rail, layer_return, rail_idx, return_idx,
                self._cap_net_layer_shapes(extracted), cav.h_cav_mm, "plane")
        except Tier2Error as e:
            cache[rail] = (0.0, f"No plane-pair capacitance: {e}.")
            return cache[rail]

        stackup = {s.layer_id: s for s in extracted.stackup}
        upper = (layer_rail if cav.z_rail_mm <= cav.z_return_mm
                 else layer_return)
        dk = getattr(stackup.get(upper), "dielectric_dk", None)
        area = sheet.shape.area
        c = plane_capacitance_f(area, cav.h_cav_mm, dk)
        note = (
            f"{c * 1e9:.3g} nF - {cav.name_rail} ↔ {cav.name_return}, "
            f"{area:.0f} mm² at {cav.h_cav_mm:.3f} mm, "
            f"Dk {dk:.2f}" if dk else
            f"{c * 1e9:.3g} nF - {cav.name_rail} ↔ {cav.name_return}, "
            f"{area:.0f} mm² at {cav.h_cav_mm:.3f} mm, "
            f"Dk {DEFAULT_DK} (not in the stackup)")
        cache[rail] = (c, note)
        return cache[rail]

    def _compute_rail_impedance(self, rail: str):
        """The lumped model for one rail (also what the design report
        uses)."""
        from fypa.caploop.impedance import (
            RailTarget,
            VrmModel,
            cap_branch,
            rail_impedance,
        )

        rows = [r for r in (getattr(self, "_caps_rows_cache", None) or [])
                if r["rail"] == rail and r.get("included", True)]
        library = self._caploop_package_library()
        cfg = self._caploop_rail_config(rail)
        rail_ac = self._imp_rail_ac(rail)

        voltage = next((r["design_voltage_v"] for r in rows
                        if r.get("design_voltage_v")), None)
        branches, skipped = [], []
        for row in rows:
            l_mount_nh = self._cap_l_best_nh(row)
            # The resolved model (override > group > library) is always
            # passed as an explicit value, so types the MLCC package table
            # does not know (tantalum, aluminium) take part too.
            known = row.get("esl_h") is not None and \
                row.get("esr_ohm") is not None
            branch, reason = cap_branch(
                row["designator"],
                row.get("capacitance_eff_f", row.get("capacitance_f")),
                None if l_mount_nh is None else l_mount_nh * 1e-9,
                row.get("package"), library,
                esr_override=row["esr_ohm"] if known else None,
                esl_override=row["esl_h"] if known else None,
            )
            if branch is None:
                skipped.append((row["designator"], reason))
            else:
                branches.append(branch)

        target = RailTarget(
            rail=rail, voltage_v=voltage or 0.0,
            ripple_pct=cfg["ripple_pct"],
            transient_current_a=cfg["transient_current_a"],
            f_max_hz=cfg["f_max_hz"])
        vrm_ac = rail_ac.vrm
        if vrm_ac.kind == "open":
            vrm = None
        elif vrm_ac.kind == "rl" and max(int(vrm_ac.phases), 1) == 1:
            vrm = VrmModel(r_ohm=cfg["vrm_r_ohm"], l_h=cfg["vrm_l_h"])
        else:
            vrm = vrm_ac       # same .impedance(omega) interface

        c_plane = 0.0
        if getattr(self, "imp_plane_check", None) is None \
                or self.imp_plane_check.isChecked():
            c_plane = self._rail_plane_capacitance_f(rail)[0]

        freqs = rail_ac.sweep.freqs()
        res = rail_impedance(rail, freqs, branches, target, vrm, c_plane,
                             skipped)
        # The curve itself comes from the AC engine's lumped level, which
        # also has the dielectric-loss ESR, imported vendor models and the
        # active case; the classic branches above stay for the per-part
        # traces and the summary.
        try:
            z = self._imp_engine_lumped_z(rail)
        except Exception:  # noqa: BLE001 - keep the classic curve
            log.debug("engine lumped curve failed", exc_info=True)
            z = None
        if z is not None and z.shape == res.z_ohm.shape:
            from fypa.caploop.impedance import find_antiresonances
            res = dataclasses.replace(
                res, z_ohm=z, antiresonances=find_antiresonances(
                    freqs, np.abs(z), target))
        return res

    def _imp_engine_lumped_z(self, rail: str):
        from fypa.acpdn.rail import analyse
        from fypa.acpdn.setup import Probe

        case = self._imp_case_for_run()
        inputs = self._imp_lumped_inputs_for_compare(rail, case)
        inputs.probes = [(Probe(name=rail), None)]
        rail_ac = self._imp_rail_ac(rail)
        plane = (getattr(self, "imp_plane_check", None) is None
                 or self.imp_plane_check.isChecked())
        if not plane:
            inputs.c_plane_f = 0.0
        lumped = type(rail_ac)(rail=rail, level="lumped", vrm=rail_ac.vrm,
                               sweep=rail_ac.sweep, include_plane_c=plane)
        res = analyse(inputs, lumped, case)
        return res.curves[0].z if res.curves else None

    # --- tab lifecycle ------------------------------------------------------

    def _populate_impedance_tab(self) -> None:
        def _ready() -> None:
            rails = self._impedance_rails()
            combo = self.imp_rail_combo
            combo.blockSignals(True)
            combo.clear()
            combo.addItems(rails)
            combo.blockSignals(False)
            if rails:
                self._load_impedance_rail_config(rails[0])
            self._sync_footprint_convention_ui()
            self._replot_impedance()

        self._ensure_cap_rows_async(_ready)

    def _load_impedance_rail_config(self, rail: str) -> None:
        cfg = self._caploop_rail_config(rail)
        self.imp_ripple_edit.setText(
            self._fmt_settings_value(cfg["ripple_pct"]))
        self.imp_itran_edit.setText(
            self._fmt_settings_value(cfg["transient_current_a"]))
        self.imp_fmax_edit.setText(
            self._fmt_settings_value(cfg["f_max_hz"] / 1e6))
        self.imp_vrm_r_edit.setText(
            self._fmt_settings_value(cfg["vrm_r_ohm"] * 1e3))
        self.imp_vrm_l_edit.setText(
            self._fmt_settings_value(cfg["vrm_l_h"] * 1e9))
        self._imp_result = None
        self._imp_compare = {}
        self._load_imp_ac_widgets(rail)

    def _load_imp_ac_widgets(self, rail: str) -> None:
        r = self._imp_rail_ac(rail)
        setup = self._ac_setup()
        _set_combo(self.imp_level_combo, r.level)
        _set_combo(self.imp_accuracy_combo, r.sweep.accuracy)
        self.imp_fmin_edit.setText(self._fmt_settings_value(
            r.sweep.f_min_hz / 1e3))
        self.imp_fmaxsweep_edit.setText(self._fmt_settings_value(
            r.sweep.f_max_hz / 1e6))
        v = r.vrm
        _set_combo(self.imp_vrm_kind_combo,
                   v.kind if v.kind in ("rl", "open") else "rl")
        self.imp_vrm_bw_edit.setText(self._fmt_settings_value(
            v.bandwidth_hz / 1e3))
        self.imp_vrm_adv_check.blockSignals(True)
        self.imp_vrm_adv_check.setChecked(v.advanced)
        self.imp_vrm_adv_check.blockSignals(False)
        self.imp_vrm_adv.setVisible(v.advanced)
        _set_combo(self.imp_vrm_adv_kind,
                   v.kind if v.kind in ("four", "table") else "")
        for key, e in self.imp_vrm_four_edits.items():
            val = getattr(v, key)
            e.setText(self._fmt_settings_value(
                val * (1e3 if key.endswith("_ohm") else 1e9)))
        self.imp_vrm_table_label.setText(v.table_name or "No file")
        self.imp_vrm_phases.setValue(max(int(v.phases), 1))
        self.imp_vrm_outcaps_check.setChecked(v.includes_output_caps)
        self.imp_vrm_outcaps_edit.setText(", ".join(v.output_caps))
        self._sync_imp_vrm_status(r)
        self.imp_open_loop_check.blockSignals(True)
        self.imp_open_loop_check.setChecked(r.show_open_loop)
        self.imp_open_loop_check.blockSignals(False)
        self.imp_loop_limit_edit.setText(self._fmt_settings_value(
            setup.loop_l_limit_nh))
        self.imp_esr_min_edit.setText(
            "" if r.esr_min_ohm is None
            else self._fmt_settings_value(r.esr_min_ohm * 1e3))
        self.imp_esr_max_edit.setText(
            "" if r.esr_max_ohm is None
            else self._fmt_settings_value(r.esr_max_ohm * 1e3))
        for box, value in ((self.imp_derate_check, setup.derating),
                           (self.imp_freq_esr_check, setup.freq_esr),
                           (self.imp_tol_check, setup.show_tolerance)):
            box.blockSignals(True)
            box.setChecked(bool(value))
            box.blockSignals(False)
        self.imp_loop_esl_check.blockSignals(True)
        self.imp_loop_esl_check.setChecked(setup.loop_l_includes_esl)
        self.imp_loop_esl_check.blockSignals(False)
        self._fill_imp_probe_list(r)
        self._fill_imp_cases()
        self._sync_imp_run_button()

    def _sync_imp_vrm_status(self, r) -> None:
        t = _T()
        v = r.vrm
        where = f" at {v.label}" if v.label else " (no regulator found)"
        if v.kind == "open":
            txt = ("Open loop - the regulator is left out; the mask is "
                   f"checked above {v.bandwidth_hz / 1e3:.3g} kHz only.")
            color = t["fg_muted"]
        elif v.assumed:
            txt = (f"Assumed{where}: {v.describe()}. Below "
                   f"{v.bandwidth_hz / 1e3:.3g} kHz the curve depends on "
                   "this guess, so it is shaded and not judged. Enter the "
                   "regulator's values to make it yours.")
            color = t["warn_fg"]
        else:
            txt = f"User model{where}: {v.describe()}."
            color = t["ok"]
        self.imp_vrm_status.setText(txt)
        self.imp_vrm_status.setStyleSheet(f"QLabel {{ color: {color}; }}")

    def _fill_imp_probe_list(self, r) -> None:
        from fypa.acpdn.setup import PORT_KIND_LABELS
        lst = self.imp_probe_list
        lst.blockSignals(True)
        lst.clear()
        for p in r.probes:
            item = QListWidgetItem(
                f"{p.name}  - {p.target.describe()}")
            item.setFlags(item.flags() | Qt.ItemIsUserCheckable)
            item.setCheckState(Qt.Checked if p.enabled else Qt.Unchecked)
            item.setData(Qt.UserRole, p.id)
            item.setToolTip(PORT_KIND_LABELS.get(p.kind, p.kind)
                            + (f": {', '.join(p.pins)}" if p.pins else ""))
            lst.addItem(item)
        lst.blockSignals(False)
        if lst.count():
            lst.setCurrentRow(0)
        combo = self.imp_map_probe
        combo.blockSignals(True)
        combo.clear()
        for p in r.probes:
            combo.addItem(p.name, p.id)
        combo.blockSignals(False)

    def _fill_imp_cases(self) -> None:
        setup = self._ac_setup()
        combo = self.imp_case_combo
        combo.blockSignals(True)
        combo.clear()
        combo.addItem("As designed", "")
        for c in setup.cases:
            combo.addItem(c.name, c.id)
        idx = combo.findData(setup.active_case)
        combo.setCurrentIndex(max(idx, 0))
        combo.blockSignals(False)

    def _sync_imp_run_button(self) -> None:
        level = self.imp_level_combo.currentData()
        self.imp_run_btn.setEnabled(level in ("quasi", "plane"))
        self.imp_accuracy_combo.setEnabled(level in ("quasi", "plane"))

    def _on_impedance_rail_changed(self, rail: str) -> None:
        if not rail:
            return
        self._load_impedance_rail_config(rail)
        self._replot_impedance()

    def _imp_current_rail(self) -> str:
        return self.imp_rail_combo.currentText()

    def _on_impedance_apply(self) -> None:
        """Read the setup fields, persist them for this rail, and redraw."""
        rail = self._imp_current_rail()
        if not rail:
            return

        def _f(edit, name, scale=1.0):
            text = edit.text()
            try:
                value = self._parse_settings_value(text)
            except ValueError:
                raise ValueError(f"{name}: {text.strip()!r} is not a number")
            if value < 0.0:
                raise ValueError(f"{name} must be zero or positive")
            return value * scale

        try:
            cfg = {
                "ripple_pct": _f(self.imp_ripple_edit, "Ripple"),
                "transient_current_a": _f(self.imp_itran_edit,
                                          "Transient current"),
                "f_max_hz": _f(self.imp_fmax_edit, "Cut-off", 1e6),
                "vrm_r_ohm": _f(self.imp_vrm_r_edit, "VRM R", 1e-3),
                "vrm_l_h": _f(self.imp_vrm_l_edit, "VRM L", 1e-9),
            }
            ac = {
                "bw": _f(self.imp_vrm_bw_edit, "Loop bandwidth", 1e3),
                "fmin": _f(self.imp_fmin_edit, "Sweep from", 1e3),
                "fmax": _f(self.imp_fmaxsweep_edit, "Sweep to", 1e6),
            }
            four = {k: _f(e, k, 1e-3 if k.endswith("_ohm") else 1e-9)
                    for k, e in self.imp_vrm_four_edits.items()}
        except ValueError as e:
            QMessageBox.warning(self, "Invalid value", str(e))
            return
        if ac["fmax"] <= ac["fmin"] or ac["fmin"] <= 0:
            QMessageBox.warning(self, "Invalid value",
                                "The sweep must run from a positive "
                                "frequency up to a higher one.")
            return
        r = self._imp_rail_ac(rail)
        v = r.vrm
        kind = self.imp_vrm_kind_combo.currentData()
        adv_kind = (self.imp_vrm_adv_kind.currentData()
                    if self.imp_vrm_adv_check.isChecked() else "")
        new_kind = adv_kind or kind
        changed = (new_kind != v.kind
                   or abs(cfg["vrm_r_ohm"] - v.r_ohm) > 1e-15
                   or abs(cfg["vrm_l_h"] - v.l_h) > 1e-18
                   or abs(ac["bw"] - v.bandwidth_hz) > 1e-6
                   or int(self.imp_vrm_phases.value()) != int(v.phases)
                   or (new_kind == "four"
                       and any(abs(four[k] - getattr(v, k)) > 1e-18
                               for k in four)))
        v.kind = new_kind
        v.bandwidth_hz = ac["bw"]
        v.advanced = self.imp_vrm_adv_check.isChecked()
        v.phases = int(self.imp_vrm_phases.value())
        for k, val in four.items():
            setattr(v, k, val)
        v.includes_output_caps = self.imp_vrm_outcaps_check.isChecked()
        v.output_caps = [x.strip() for x in
                         self.imp_vrm_outcaps_edit.text().replace(";", ",")
                         .split(",") if x.strip()]
        if changed:
            v.assumed = False
            r.vrm_from_preset = False
        r.level = self.imp_level_combo.currentData() or "lumped"
        r.sweep.accuracy = self.imp_accuracy_combo.currentData() or "balanced"
        r.sweep.f_min_hz = ac["fmin"]
        r.sweep.f_max_hz = ac["fmax"]
        r.show_open_loop = self.imp_open_loop_check.isChecked()
        # Writes the rail default target (and the R-L values) - see
        # _set_caploop_rail_config.
        self._set_caploop_rail_config(rail, cfg)
        self._sync_imp_vrm_status(r)
        self._fill_imp_probe_list(r)
        self._imp_result = None
        self._imp_compare = {}
        self._replot_impedance()

    def _on_imp_level_changed(self, _i: int = 0) -> None:
        rail = self._imp_current_rail()
        self._sync_imp_run_button()
        if not rail:
            return
        r = self._imp_rail_ac(rail)
        level = self.imp_level_combo.currentData() or "lumped"
        if level != r.level:
            r.level = level
            self._ac_setup_changed()
        self._replot_impedance()

    def _on_imp_case_changed(self, _i: int = 0) -> None:
        setup = self._ac_setup()
        cid = self.imp_case_combo.currentData() or ""
        if cid != setup.active_case:
            setup.active_case = cid
            self._ac_setup_changed()
            # Cases replay on the cached cavity, except one adding virtual
            # capacitors, which adds ports (the cache key catches that).
            if self._imp_result is not None and \
                    self._imp_result.level != "lumped":
                self._on_imp_run()
                return
        self._replot_impedance()

    def _on_imp_model_options(self, *_a) -> None:
        """Derating / frequency-dependent ESR / tolerance switches."""
        setup = self._ac_setup()
        derate = self.imp_derate_check.isChecked()
        fesr = self.imp_freq_esr_check.isChecked()
        tol = self.imp_tol_check.isChecked()
        models = (derate != setup.derating) or (fesr != setup.freq_esr)
        setup.derating, setup.freq_esr, setup.show_tolerance = derate, fesr, \
            tol
        self._ac_setup_changed(models=models)
        if models:
            self._get_or_compute_cap_rows()
        if models and self._imp_result is not None \
                and self._imp_result.level != "lumped":
            self._on_imp_run()
            return
        self._replot_impedance()

    def _imp_series_parts(self) -> None:
        """Edit the AC model of each series part in the rail."""
        from fypa.acpdn.inputs import is_probably_bead, series_model_for
        from fypa.acpdn.network import SeriesModel

        rail = self._imp_current_rail()
        if not rail:
            return
        members = self._imp_members(rail)
        directives = (getattr(self, "metadata", None) or {}).get(
            "directives") or []
        from fypa.caploop.identify import _terminal_nets
        parts = []
        for d in directives:
            if d.get("role") != "RESISTOR" or d.get("is_open"):
                continue
            t = d.get("terminals") or {}
            if _terminal_nets(t.get("P") or {}) & members and \
                    _terminal_nets(t.get("N") or {}) & members:
                parts.append(d)
        if not parts:
            QMessageBox.information(
                self, "Series parts", f"{rail} has no part in series inside "
                "it (a SERIES directive joining two of its nets).")
            return
        setup = self._ac_setup()
        labels = []
        for d in parts:
            des = str(d.get("designator") or d.get("label"))
            m = series_model_for(des, d, setup)
            flag = (" - bead? set its datasheet values" if
                    is_probably_bead(des) and not m.user else "")
            labels.append(f"{des}: {m.describe()}{flag}")
        choice, ok = QInputDialog.getItem(self, "Series parts",
                                          "Part to edit:", labels, 0, False)
        if not ok:
            return
        d = parts[labels.index(choice)]
        des = str(d.get("designator") or d.get("label"))
        m = series_model_for(des, d, setup)
        kinds = ["R + L (resistor / inductor)",
                 "Ferrite bead: Rdc + (L ∥ Rac ∥ C)",
                 "Import impedance (Touchstone / CSV)…",
                 "Back to its DC resistance + 1 nH"]
        kind, ok = QInputDialog.getItem(self, f"Series part {des}",
                                        "Model:", kinds, 0, False)
        if not ok:
            return
        if kind == kinds[3]:
            setup.series_models.pop(des, None)
        elif kind == kinds[2]:
            from pathlib import Path

            from fypa.acpdn.vrm import parse_impedance_text
            path, _ = QFileDialog.getOpenFileName(
                self, f"Impedance of {des}", "",
                "Impedance (*.s1p *.csv *.txt);;All files (*)")
            if not path:
                return
            try:
                f, re_, im_ = parse_impedance_text(
                    Path(path).read_text(encoding="utf-8", errors="replace"))
            except (OSError, ValueError) as e:
                QMessageBox.warning(self, "Import failed", str(e))
                return
            m = SeriesModel(designator=des, kind="table", r_ohm=m.r_ohm,
                            table_f=f, table_re=re_, table_im=im_,
                            table_name=Path(path).name, user=True)
            setup.series_models[des] = m.to_dict()
        else:
            bead = kind == kinds[1]
            prompt = ("Rdc (mΩ), L (nH), Rac at resonance (Ω), C (pF):"
                      if bead else "R (mΩ), L (nH):")
            default = (f"{m.r_ohm * 1e3:g}, {m.l_h * 1e9:g}, "
                       f"{m.r_ac_ohm:g}, {m.c_par_f * 1e12:g}" if bead else
                       f"{m.r_ohm * 1e3:g}, {m.l_h * 1e9:g}")
            text, ok = QInputDialog.getText(self, f"Series part {des}",
                                            prompt, text=default)
            if not ok or not text.strip():
                return
            try:
                v = [self._parse_settings_value(x) for x in text.split(",")]
                m = SeriesModel(designator=des, kind="bead" if bead else "rl",
                                r_ohm=v[0] * 1e-3, l_h=v[1] * 1e-9,
                                r_ac_ohm=v[2] if bead else m.r_ac_ohm,
                                c_par_f=v[3] * 1e-12 if bead else m.c_par_f,
                                user=True)
            except (ValueError, IndexError):
                QMessageBox.warning(self, "Invalid values",
                                    "Expected: " + prompt)
                return
            setup.series_models[des] = m.to_dict()
        self._ac_setup_changed()
        if self._imp_result is not None and self._imp_result.level != \
                "lumped":
            self._on_imp_run()
        else:
            self._replot_impedance()

    def _on_imp_vrm_advanced(self, checked: bool) -> None:
        self.imp_vrm_adv.setVisible(bool(checked))

    def _on_imp_esr_window(self, *_a) -> None:
        rail = self._imp_current_rail()
        if not rail:
            return
        r = self._imp_rail_ac(rail)

        def _v(e):
            t = e.text().strip()
            if not t:
                return None
            try:
                return self._parse_settings_value(t) * 1e-3
            except ValueError:
                return None
        lo, hi = _v(self.imp_esr_min_edit), _v(self.imp_esr_max_edit)
        if (lo, hi) == (r.esr_min_ohm, r.esr_max_ohm):
            return
        r.esr_min_ohm, r.esr_max_ohm = lo, hi
        self._ac_setup_changed()
        self._imp_result = None
        self._replot_impedance()

    def _on_imp_loop_limit(self, *_a) -> None:
        setup = self._ac_setup()
        try:
            value = self._parse_settings_value(self.imp_loop_limit_edit.text())
        except ValueError:
            return
        if value > 0:
            setup.loop_l_limit_nh = value
        setup.loop_l_includes_esl = self.imp_loop_esl_check.isChecked()
        self._ac_setup_changed()
        # The Rating column reads the limit.
        rows = getattr(self, "_caps_rows_cache", None) or []
        from fypa.acpdn.inputs import rating
        for row in rows:
            row["rating"], row["rating_reason"] = rating(row, value)
        if getattr(self, "_caps_table_populated", False) and \
                _qt_widget_alive(getattr(self, "caps_table", None)):
            self._populate_caps_table()
        self._fill_imp_caps_view()

    # --- probes ----------------------------------------------------------------

    def _imp_selected_probe(self):
        rail = self._imp_current_rail()
        item = self.imp_probe_list.currentItem()
        if not rail or item is None:
            return None
        pid = item.data(Qt.UserRole)
        for p in self._imp_rail_ac(rail).probes:
            if p.id == pid:
                return p
        return None

    def _on_imp_probe_toggled(self, item) -> None:
        rail = self._imp_current_rail()
        if not rail:
            return
        pid = item.data(Qt.UserRole)
        for p in self._imp_rail_ac(rail).probes:
            if p.id == pid:
                p.enabled = item.checkState() == Qt.Checked
        self._ac_setup_changed()
        self._replot_impedance()

    def _on_imp_probe_add(self) -> None:
        from fypa.acpdn.inputs import rail_directives
        from fypa.acpdn.setup import PORT_KIND_LABELS, Probe
        from fypa.acpdn.targets import TargetMask

        rail = self._imp_current_rail()
        if not rail:
            return
        r = self._imp_rail_ac(rail)
        directives = (getattr(self, "metadata", None) or {}).get(
            "directives") or []
        members = self._imp_members(rail)
        devices = [d.get("label") for d in
                   rail_directives(directives, members, "SINK")
                   + rail_directives(directives, members, "REGULATOR")
                   if d.get("label")]
        kinds = list(PORT_KIND_LABELS.items())
        kind_label, ok = QInputDialog.getItem(
            self, "Add probe", "Port type:", [v for _k, v in kinds], 0, False)
        if not ok:
            return
        kind = next(k for k, v in kinds if v == kind_label)
        p = Probe(kind=kind, auto=False)
        if kind == "point":
            text, ok = QInputDialog.getText(
                self, "Add probe", "Point on the plane, x, y in mm:")
            if not ok:
                return
            try:
                x, y = (self._parse_settings_value(s)
                        for s in text.replace(";", ",").split(",")[:2])
            except (ValueError, TypeError):
                QMessageBox.warning(self, "Invalid point",
                                    "Expected x, y in mm.")
                return
            p.x_mm, p.y_mm = x, y
            p.name = f"Point ({x:g}, {y:g})"
        else:
            if not devices:
                QMessageBox.information(
                    self, "Add probe", "No SINK or REGULATOR on this rail to "
                    "place a probe at - add a point probe instead.")
                return
            dev, ok = QInputDialog.getItem(self, "Add probe", "Device:",
                                           devices, 0, False)
            if not ok:
                return
            p.label = dev
            p.name = dev
            if kind in ("pin_group", "pin_pair"):
                text, ok = QInputDialog.getText(
                    self, "Add probe",
                    "Pads to include, comma separated (e.g. A1, A2, B3) - a "
                    "pin pair takes one rail pad and one return pad:")
                if not ok or not text.strip():
                    return
                p.pins = [s.strip() for s in text.split(",") if s.strip()]
                p.name = f"{dev} [{', '.join(p.pins)}]"
        cfg = self._caploop_rail_config(rail)
        from fypa.caploop.identify import design_voltage_for_rail
        p.target = TargetMask(
            voltage_v=float(design_voltage_for_rail(members, directives)
                            or 0.0),
            ripple_pct=cfg["ripple_pct"],
            transient_current_a=cfg["transient_current_a"],
            f_cutoff_hz=cfg["f_max_hz"])
        p.target.recompute()
        r.probes.append(p)
        self._ac_setup_changed()
        self._fill_imp_probe_list(r)
        self._imp_result = None
        self._replot_impedance()

    def _on_imp_probe_remove(self) -> None:
        rail = self._imp_current_rail()
        p = self._imp_selected_probe()
        if not rail or p is None:
            return
        r = self._imp_rail_ac(rail)
        r.probes = [q for q in r.probes if q.id != p.id]
        if not r.probes:
            # An empty list would be refilled from the SINKs; keep the user's
            # choice by leaving one disabled probe.
            p.enabled = False
            r.probes = [p]
        self._ac_setup_changed()
        self._fill_imp_probe_list(r)
        self._imp_result = None
        self._replot_impedance()

    def _on_imp_probe_target(self) -> None:
        p = self._imp_selected_probe()
        if p is None:
            return
        if _TargetDialog(self, p).exec() == QDialog.Accepted:
            self._ac_setup_changed()
            self._fill_imp_probe_list(self._imp_rail_ac(
                self._imp_current_rail()))
            self._replot_impedance()

    # --- VRM helpers ---------------------------------------------------------------

    def _on_imp_vrm_import(self) -> None:
        from pathlib import Path

        from fypa.acpdn.vrm import parse_impedance_text

        rail = self._imp_current_rail()
        if not rail:
            return
        path, _ = QFileDialog.getOpenFileName(
            self, "Import regulator output impedance", "",
            "Impedance (*.s1p *.csv *.txt);;All files (*)")
        if not path:
            return
        try:
            f, re_, im_ = parse_impedance_text(
                Path(path).read_text(encoding="utf-8", errors="replace"))
        except (OSError, ValueError) as e:
            QMessageBox.warning(self, "Import failed", str(e))
            return
        v = self._imp_rail_ac(rail).vrm
        v.table_f, v.table_re, v.table_im = f, re_, im_
        v.table_name = Path(path).name
        v.kind = "table"
        v.advanced = True
        v.assumed = False
        self._imp_rail_ac(rail).vrm_from_preset = False
        self._ac_setup_changed()
        self._load_imp_ac_widgets(rail)
        self._imp_result = None
        self._replot_impedance()

    def _on_imp_vrm_from_step(self) -> None:
        from fypa.acpdn.vrm import rl_from_step

        text, ok = QInputDialog.getText(
            self, "R-L from a load step",
            "From the datasheet's load-step plot: peak droop (mV), response "
            "time to recover (µs), step current (A), settled droop (mV, "
            "optional) - comma separated:")
        if not ok or not text.strip():
            return
        try:
            vals = [self._parse_settings_value(s) for s in text.split(",")]
            r, l_h = rl_from_step(vals[0] * 1e-3, vals[1] * 1e-6, vals[2],
                                  vals[3] * 1e-3 if len(vals) > 3 else None)
        except (ValueError, IndexError) as e:
            QMessageBox.warning(self, "Invalid values", str(e) or
                                "Expected droop, time, current.")
            return
        if r > 0:
            self.imp_vrm_r_edit.setText(self._fmt_settings_value(r * 1e3))
        self.imp_vrm_l_edit.setText(self._fmt_settings_value(l_h * 1e9))
        _set_combo(self.imp_vrm_kind_combo, "rl")
        self._on_impedance_apply()

    # --- cases ---------------------------------------------------------------------

    def _on_imp_cases_menu(self) -> None:
        from fypa.acpdn.setup import CASE_PRESETS

        menu = QMenu(self)
        menu.addAction("New case from the current one…").triggered.connect(
            self._imp_new_case)
        sub = menu.addMenu("New preset case")
        for key, label in CASE_PRESETS.items():
            sub.addAction(label).triggered.connect(
                lambda _c=False, k=key, lab=label: self._imp_new_case(k, lab))
        setup = self._ac_setup()
        case = setup.case(setup.active_case)
        menu.addSeparator()
        edit = menu.addAction("Choose capacitors in this case…")
        edit.setEnabled(case is not None)
        edit.triggered.connect(self._imp_edit_case)
        virt = menu.addAction("Virtual capacitors…")
        virt.triggered.connect(self._imp_virtual_caps)
        swap = menu.addAction("Group models in this case…")
        swap.setEnabled(case is not None)
        swap.triggered.connect(self._imp_case_groups)
        opt = menu.addAction("Optimise decoupling…")
        opt.setToolTip("Find the fewest (or cheapest) capacitors that still "
                       "meet every probe's target, by leaving parts off and "
                       "swapping groups to their candidate models. The "
                       "result is a new case.")
        opt.triggered.connect(self._imp_optimise)
        comp = menu.addAction("Compare cases on the plot…")
        comp.triggered.connect(self._imp_compare_cases)
        menu.addSeparator()
        rename = menu.addAction("Rename this case…")
        rename.setEnabled(case is not None)
        rename.triggered.connect(self._imp_rename_case)
        delete = menu.addAction("Delete this case")
        delete.setEnabled(case is not None)
        delete.triggered.connect(self._imp_delete_case)
        from PySide6.QtGui import QCursor
        menu.exec(QCursor.pos())

    def _imp_new_case(self, preset: str = "", label: str = "") -> None:
        from fypa.acpdn.setup import Case

        setup = self._ac_setup()
        base = setup.case(setup.active_case)
        name, ok = QInputDialog.getText(
            self, "New case", "Name:",
            text=label or f"Case {len(setup.cases) + 1}")
        if not ok or not name.strip():
            return
        c = Case(name=name.strip(), preset=preset)
        if base is not None and not preset:
            c.disabled = list(base.disabled)
            c.group_active = dict(base.group_active)
            c.virtual = list(base.virtual)
        setup.cases.append(c)
        setup.active_case = c.id
        self._ac_setup_changed()
        self._fill_imp_cases()
        self._on_imp_case_changed()

    def _imp_edit_case(self) -> None:
        setup = self._ac_setup()
        case = setup.case(setup.active_case)
        rail = self._imp_current_rail()
        if case is None or not rail:
            return
        rows = [r for r in (getattr(self, "_caps_rows_cache", None) or [])
                if r.get("rail") == rail and r.get("included", True)]
        dlg = _ChecklistDialog(
            self, f"Capacitors fitted in {case.name!r}",
            [(r["designator"],
              f"{r['designator']}  {(r.get('capacitance_f') or 0) * 1e6:.3g} "
              f"µF {r.get('package') or r.get('lib_package') or ''}",
              r["designator"] not in set(case.disabled)) for r in rows])
        if dlg.exec() != QDialog.Accepted:
            return
        fitted = set(dlg.checked())
        others = [d for d in case.disabled if d not in {r["designator"]
                                                        for r in rows}]
        case.disabled = others + [r["designator"] for r in rows
                                  if r["designator"] not in fitted]
        self._ac_setup_changed()
        self._on_imp_case_changed()
        self._replot_impedance()
        if self._imp_result is not None and self._imp_result.level != \
                "lumped":
            self._on_imp_run()

    def _imp_case_groups(self) -> None:
        setup = self._ac_setup()
        case = setup.case(setup.active_case)
        if case is None:
            return
        choices = [(k, g) for k, g in setup.groups.items() if g.models]
        if not choices:
            QMessageBox.information(
                self, "Group models", "No group has candidate models yet - "
                "add them on the Capacitor Models tab.")
            return
        keys = [k for k, _g in choices]
        key, ok = QInputDialog.getItem(self, "Group models",
                                       "Group:", keys, 0, False)
        if not ok:
            return
        g = setup.groups[key]
        names = ["(as in the group)"] + [m.name for m in g.models]
        cur = case.group_active.get(key, -2) + 1
        name, ok = QInputDialog.getItem(self, "Group models",
                                        "Model in this case:", names,
                                        max(cur, 0), False)
        if not ok:
            return
        if name == names[0]:
            case.group_active.pop(key, None)
        else:
            case.group_active[key] = names.index(name) - 1
        self._ac_setup_changed(models=True)
        self._imp_result = None
        self._replot_impedance()

    def _imp_compare_cases(self) -> None:
        setup = self._ac_setup()
        if not setup.cases:
            QMessageBox.information(self, "Compare cases",
                                    "Make a case first (Cases… > New).")
            return
        dlg = _ChecklistDialog(
            self, "Cases to overlay on the plot",
            [(c.id, c.name, c.id in set(setup.compare_cases))
             for c in setup.cases])
        if dlg.exec() != QDialog.Accepted:
            return
        setup.compare_cases = dlg.checked()
        self._ac_setup_changed()
        self._imp_compare = {}
        if self._imp_result is not None and self._imp_result.level != \
                "lumped":
            self._on_imp_run()
        else:
            self._replot_impedance()

    def _imp_optimise(self) -> None:
        """Run the decoupling optimiser on the rail's current result."""
        from fypa.acpdn import optimise as _opt

        rail = self._imp_current_rail()
        if not rail:
            return
        level = self.imp_level_combo.currentData() or "lumped"
        res = self._imp_result if level != "lumped" else \
            getattr(self, "_imp_lumped", None)
        if res is None or res.rail != rail or res.opt_base is None:
            QMessageBox.information(
                self, "Optimise decoupling",
                "Run the rail first (Run plane model for the quasi-static or "
                "plane level). The optimiser works on that result.")
            return
        if self._imp_case_for_run() is not None:
            QMessageBox.information(
                self, "Optimise decoupling",
                "The optimiser starts from the layout as designed - choose "
                "'As designed' in the Case list, run, then optimise.")
            return
        setup = self._ac_setup()
        rows = {r["designator"]: r for r in
                (getattr(self, "_caps_rows_cache", None) or [])
                if r.get("rail") == rail}
        dlg = _OptimiseDialog(self, sorted(rows), setup,
                              self._imp_near_regulators(rows))
        if dlg.exec() != QDialog.Accepted:
            return
        settings, locked = dlg.values()
        setup.locked = sorted({x for x in setup.locked
                               if x not in rows} | locked)
        setup.opt_settings = {"w_cost": settings.w_cost,
                              "w_unique": settings.w_unique,
                              "margin": settings.margin,
                              "tolerance": settings.tolerance}
        prob = _opt.build_problem(res, rows, setup, locked)
        if prob is None:
            QMessageBox.information(self, "Optimise decoupling",
                                    "No capacitor on this rail can be "
                                    "varied.")
            return
        if not any(np.isfinite(prob.limits).any(axis=1)):
            QMessageBox.information(self, "Optimise decoupling",
                                    "No probe has a target to meet - set "
                                    "one first.")
            return
        worker = _FuncWorker(lambda prog, cancel: _opt.optimise(
            prob, settings, progress=prog, cancel=cancel), parent=self)
        pd = QProgressDialog("Optimising decoupling…", "Stop", 0, 0, self)
        pd.setWindowTitle("Optimise decoupling")
        pd.setWindowModality(Qt.ApplicationModal)
        pd.setMinimumDuration(200)
        pd.canceled.connect(worker.cancel)
        worker.progress.connect(pd.setLabelText)
        worker.finished_ok.connect(
            lambda out: self._imp_optimise_done(out, res))
        worker.failed.connect(lambda msg: QMessageBox.warning(
            self, "Optimise decoupling", msg))
        worker.finished.connect(pd.close)
        worker.finished.connect(worker.deleteLater)
        self._imp_opt_worker = worker
        worker.start()

    def _imp_near_regulators(self, rows: dict, within_mm: float = 5.0
                             ) -> set[str]:
        """Capacitors within ``within_mm`` of a regulator's pins: its input
        and output capacitors, which serve the converter's own ripple and
        stability - something a target impedance does not see."""
        pins = []
        for d in (getattr(self, "metadata", None) or {}).get(
                "directives") or []:
            if d.get("role") not in ("REGULATOR", "SOURCE"):
                continue
            for term in (d.get("terminals") or {}).values():
                for p in (term or {}).get("pins", []) or []:
                    if "x_mm" in p and "y_mm" in p:
                        pins.append((float(p["x_mm"]), float(p["y_mm"])))
        out = set()
        for name, r in rows.items():
            x, y = r.get("x_mm"), r.get("y_mm")
            if x is None or y is None:
                continue
            if any(math.hypot(x - px, y - py) <= within_mm
                   for px, py in pins):
                out.add(name)
        return out

    def _imp_optimise_done(self, out, res) -> None:
        from fypa.acpdn.setup import Case

        setup = self._ac_setup()
        lvl = {"lumped": "lumped", "quasi": "quasi-static",
               "plane": "plane solve"}.get(res.level, res.level)
        lines = [
            f"Capacitors: {out.n_before} → {out.n_after}",
            f"Part numbers: {out.unique_before} → {out.unique_after}",
        ]
        if out.cost_before is not None and out.cost_after is not None:
            lines.append(f"Cost: {out.cost_before:.4g} → "
                         f"{out.cost_after:.4g}")
        lines.append(f"Worst |Z| against the allowed limit: "
                     f"{out.worst_ratio_before:.2f}× → {out.worst_ratio:.2f}×"
                     " (≤ 1 meets every target with the margin)")
        lines.append(f"Judged on the {lvl} result, {out.evaluations} trials.")
        lines += out.notes
        if not out.feasible:
            QMessageBox.warning(
                self, "Optimise decoupling",
                "No set of the available capacitors and candidate models "
                "meets every target.\n\n" + "\n".join(lines))
            return
        if not out.removed and not out.group_active:
            QMessageBox.information(
                self, "Optimise decoupling",
                "Nothing can be left off or swapped without missing a "
                "target.\n\n" + "\n".join(lines))
            return
        name = (f"Optimised {res.rail} ({out.n_after} caps)")
        case = Case(name=name, disabled=list(out.removed),
                    group_active=dict(out.group_active))
        setup.cases.append(case)
        setup.active_case = case.id
        if case.id not in setup.compare_cases:
            setup.compare_cases = [case.id]
        self._ac_setup_changed(models=bool(out.group_active))
        self._fill_imp_cases()
        swaps = ", ".join(f"{k.split('|')[1]} {k.split('|')[-1]} → model "
                          f"{v + 1 if v >= 0 else 'library'}"
                          for k, v in out.group_active.items())
        QMessageBox.information(
            self, "Optimise decoupling",
            f"New case {name!r}: leaves off {len(out.removed)} capacitor(s)"
            + (f" and swaps {swaps}" if swaps else "") + ".\n\n"
            + "\n".join(lines)
            + "\n\nIt is now the active case; re-run to see it, and "
            "Export → BOM change list writes the changes.")
        self._imp_result = None
        if res.level != "lumped":
            self._on_imp_run()
        else:
            self._replot_impedance()

    def _imp_rename_case(self) -> None:
        setup = self._ac_setup()
        case = setup.case(setup.active_case)
        if case is None:
            return
        name, ok = QInputDialog.getText(self, "Rename case", "Name:",
                                        text=case.name)
        if ok and name.strip():
            case.name = name.strip()
            self._ac_setup_changed()
            self._fill_imp_cases()

    def _imp_delete_case(self) -> None:
        setup = self._ac_setup()
        setup.cases = [c for c in setup.cases if c.id != setup.active_case]
        setup.compare_cases = [c for c in setup.compare_cases
                               if c != setup.active_case]
        setup.active_case = ""
        self._ac_setup_changed()
        self._fill_imp_cases()
        self._on_imp_case_changed()

    def _imp_virtual_caps(self) -> None:
        rail = self._imp_current_rail()
        if not rail:
            return
        dlg = _VirtualCapsDialog(self, self._ac_setup(), rail)
        if dlg.exec() == QDialog.Accepted:
            self._ac_setup_changed()
            self._imp_result = None
            self._replot_impedance()

    # --- running the distributed levels -------------------------------------------

    def _imp_case_for_run(self):
        setup = self._ac_setup()
        return setup.case(setup.active_case)

    def _imp_effective_rows(self, rail: str, case) -> list[dict]:
        """Capacitor rows with the case's group-model swaps applied."""
        rows = getattr(self, "_caps_rows_cache", None) or []
        if case is None or not case.group_active:
            return rows
        setup = self._ac_setup()
        out = []
        for r in rows:
            key = r.get("group_key")
            if key in case.group_active and r.get("model_origin") != \
                    "override":
                g = setup.groups.get(key)
                idx = case.group_active[key]
                if g is not None and 0 <= idx < len(g.models):
                    m = g.models[idx]
                    r = dict(r, esl_h=m.esl_h, esr_ohm=m.esr_ohm,
                             cost=m.cost, includes_mounting=m.includes_mounting,
                             model_table=m if m.is_table else None)
            out.append(r)
        return out

    def _imp_inputs_builder(self, rail: str, case):
        """A zero-argument callable that builds the rail's inputs - run on
        the worker thread."""
        from fypa.acpdn import inputs as _inputs

        extracted = getattr(getattr(self, "_loaded_project", None),
                            "extracted", None)
        rows = self._imp_effective_rows(rail, case)
        rail_ac = self._imp_rail_ac(rail)
        setup = self._ac_setup()
        directives = (getattr(self, "metadata", None) or {}).get(
            "directives") or []
        settings = self._caploop_settings()
        members = dict(getattr(self, "_rail_to_members", {}) or {})

        def _build():
            shapes = self._cap_net_layer_shapes(extracted)
            return _inputs.build(rail, rows, extracted, shapes, members,
                                 directives, settings, rail_ac, setup)
        return _build

    def _on_imp_run(self) -> None:
        """Run the selected distributed level for the current rail."""
        if getattr(self, "_imp_worker", None) is not None:
            return
        rail = self._imp_current_rail()
        if not rail:
            return
        extracted = getattr(getattr(self, "_loaded_project", None),
                            "extracted", None)
        if extracted is None:
            QMessageBox.information(
                self, "Plane model", "The plane model needs the design's "
                "copper, which is not loaded - choose File > Reload Design.")
            return
        rail_ac = self._imp_rail_ac(rail)
        level = self.imp_level_combo.currentData() or "lumped"
        if level == "lumped":
            self._replot_impedance()
            return
        rail_ac.level = level
        self._imp_run_level = level
        rail_ac.sweep.accuracy = self.imp_accuracy_combo.currentData() or \
            "balanced"
        setup = self._ac_setup()
        case = self._imp_case_for_run()
        compare = [setup.case(c) for c in setup.compare_cases
                   if setup.case(c) is not None and c != setup.active_case]
        worker = _AcWorker(self._imp_inputs_builder(rail, case), rail_ac,
                           case, compare, self._ac_cavity_cache(), parent=self)
        dlg = QProgressDialog(f"Solving the plane pair for {rail}…", "Cancel",
                              0, 0, self)
        dlg.setWindowTitle("Plane model")
        dlg.setWindowModality(Qt.ApplicationModal)
        dlg.setMinimumDuration(300)
        dlg.setAutoClose(False)
        dlg.setAutoReset(False)
        dlg.canceled.connect(worker.cancel)
        worker.progress.connect(dlg.setLabelText)
        worker.finished_ok.connect(self._on_imp_run_done)
        worker.failed.connect(self._on_imp_run_failed)
        worker.finished.connect(self._on_imp_run_cleanup)
        self._imp_worker = worker
        self._imp_progress_dlg = dlg
        self.imp_run_btn.setEnabled(False)
        worker.start()

    def _on_imp_run_done(self, result, others) -> None:
        self._imp_result = result
        # The level asked for (a rail with no plane pair falls back to the
        # lumped model, and still counts as having run).
        self._imp_result_level = getattr(self, "_imp_run_level", None)
        self._imp_compare = others or {}
        self._ac_setup_changed()      # auto probes / VRM preset persisted
        self._replot_impedance(from_run=True)

    def _on_imp_run_failed(self, message: str) -> None:
        if message == "Cancelled.":
            return
        QMessageBox.warning(self, "Plane model failed",
                            f"The plane model did not complete:\n\n{message}")

    def _on_imp_run_cleanup(self) -> None:
        dlg = getattr(self, "_imp_progress_dlg", None)
        if dlg is not None:
            try:
                dlg.canceled.disconnect()
            except (RuntimeError, TypeError):
                pass
            dlg.close()
            dlg.deleteLater()
        self._imp_progress_dlg = None
        worker = getattr(self, "_imp_worker", None)
        if worker is not None:
            worker.deleteLater()
        self._imp_worker = None
        if _qt_widget_alive(getattr(self, "imp_run_btn", None)):
            self._sync_imp_run_button()

    def _imp_lumped_result(self, rail: str):
        """The engine's lumped result (probes, noise, effectiveness,
        exports) - synchronous, it is a parallel sum."""
        from fypa.acpdn.inputs import row_model_kwargs
        from fypa.acpdn.rail import CapInput, RailInputs, analyse

        rail_ac = self._imp_rail_ac(rail)
        case = self._imp_case_for_run()
        rows = [r for r in self._imp_effective_rows(rail, case)
                if r.get("rail") == rail and r.get("included", True)]
        caps = []
        for r in rows:
            l_best = self._cap_l_best_nh(r)
            caps.append(CapInput(
                designator=r["designator"], **row_model_kwargs(r),
                esl_h=r.get("esl_h"),
                esr_ohm=r.get("esr_ohm"), cap_type=r.get("cap_type"),
                package=r.get("lib_package"),
                includes_mounting=bool(r.get("includes_mounting")),
                cost=r.get("cost"), group_key=r.get("group_key", ""),
                l_lumped_h=None if l_best is None else l_best * 1e-9))
        for v in self._ac_setup().virtual_caps:
            if v.rail != rail:
                continue
            from fypa.acpdn.library import default_model
            dm = default_model(v.cap_type, v.package, v.capacitance_f)
            caps.append(CapInput(
                designator=v.name or v.id, capacitance_f=v.capacitance_f,
                esl_h=v.esl_h if v.esl_h is not None else dm.esl_h,
                esr_ohm=v.esr_ohm if v.esr_ohm is not None else dm.esr_ohm,
                l_lumped_h=v.mount_l_h, virtual=True, virtual_id=v.id,
                count=v.count))
        voltage = next((r.get("design_voltage_v") for r in rows
                        if r.get("design_voltage_v")), None)
        c_plane = (self._rail_plane_capacitance_f(rail)[0]
                   if self.imp_plane_check.isChecked() else 0.0)
        inputs = RailInputs(rail=rail, voltage_v=voltage, caps=caps,
                            probes=[(p, None) for p in rail_ac.probes],
                            vrm_port=None, cavity=None, c_plane_f=c_plane)
        lumped = type(rail_ac)(rail=rail_ac.rail, level="lumped",
                               vrm=rail_ac.vrm, sweep=rail_ac.sweep,
                               probes=rail_ac.probes,
                               include_plane_c=self.imp_plane_check
                               .isChecked())
        return analyse(inputs, lumped, case, with_effect=True)

    # --- empty state, tooltips, hover ------------------------------------------

    def _impedance_empty_reason(self) -> str:
        rows = getattr(self, "_caps_rows_cache", None)
        if rows is None:
            return ("Open the Capacitors tab to analyse this design, then "
                    "come back to plot its impedance.")
        if not rows:
            return (getattr(self, "_caps_empty_reason", "")
                    or "No decoupling capacitors were found on this design.")
        focus = self._global_focus_rail()
        if focus is not None:
            return (f"{focus} has no included decoupling capacitor.\n"
                    "Tick Use on the Capacitors tab to include one, or exit "
                    "Global Focus to plot another rail.")
        return (f"All {len(rows)} detected capacitor(s) are excluded from the "
                f"analysis.\nTick Use on the Capacitors tab to include one.")

    def _ensure_imp_branch_tooltip(self) -> QLabel:
        label = getattr(self, "_imp_branch_tooltip", None)
        if label is not None and _qt_widget_alive(label):
            return label
        label = _make_floating_tooltip(
            self._imp_canvas, font_size="8pt", padding="3px 6px")
        self._imp_branch_tooltip = label
        return label

    def _hide_imp_branch_tooltip(self) -> None:
        label = getattr(self, "_imp_branch_tooltip", None)
        if label is not None and _qt_widget_alive(label):
            label.hide()

    def _reset_imp_branch_highlight(self) -> None:
        for entry in self._imp_branch_artists:
            entry.line.set_linewidth(0.9)
            entry.line.set_alpha(0.55)
            entry.line.set_color(entry.color)
            entry.line.set_zorder(2)
        self._imp_branch_highlighted = None
        self._hide_imp_branch_tooltip()

    def _pick_impedance_branch(self, event):
        if (event.inaxes is not self._imp_axes
                or event.xdata is None or event.ydata is None
                or not self._imp_branch_artists):
            return None
        try:
            ex = math.log10(event.xdata)
            ey = math.log10(event.ydata)
        except ValueError:
            return None
        best = None
        best_d2 = float("inf")
        for entry in self._imp_branch_artists:
            hit, info = entry.line.contains(event)
            if not hit:
                continue
            for i in info.get("ind", ()):
                if not 0 <= i < len(entry.log_f):
                    continue
                d2 = ((entry.log_f[i] - ex) ** 2
                      + (entry.log_z[i] - ey) ** 2)
                if d2 < best_d2:
                    best_d2 = d2
                    best = entry
        return best

    def _highlight_impedance_branch(self, entry, event) -> None:
        restyle = self._imp_branch_highlighted is not entry.line
        if restyle:
            self._reset_imp_branch_highlight()
            entry.line.set_linewidth(2.4)
            entry.line.set_alpha(1.0)
            entry.line.set_zorder(6)
            self._imp_branch_highlighted = entry.line

        idx = int(np.argmin(np.abs(entry.log_f - math.log10(event.xdata))))
        label = self._ensure_imp_branch_tooltip()
        label.setText(
            f"{entry.designator}  |Z|={entry.z[idx] * 1e3:.3g} mΩ @ "
            f"{entry.freqs[idx] / 1e6:.3g} MHz")
        label.adjustSize()
        _move_tooltip_to_cursor(label)
        label.show()
        label.raise_()
        if restyle:
            self._imp_canvas.draw_idle()

    def _on_imp_branch_leave(self, _event=None) -> None:
        if self._imp_branch_highlighted is not None:
            self._reset_imp_branch_highlight()
            self._imp_canvas.draw_idle()
        else:
            self._hide_imp_branch_tooltip()

    def _on_imp_branch_hover(self, event) -> None:
        if not getattr(self, "imp_show_branches", None):
            return
        if not self.imp_show_branches.isChecked():
            if self._imp_branch_highlighted is not None:
                self._reset_imp_branch_highlight()
                self._imp_canvas.draw_idle()
            return
        entry = self._pick_impedance_branch(event)
        if entry is None:
            if self._imp_branch_highlighted is not None:
                self._reset_imp_branch_highlight()
                self._imp_canvas.draw_idle()
            return
        self._highlight_impedance_branch(entry, event)

    # --- plotting -----------------------------------------------------------------

    def _replot_impedance(self, *_args, from_run: bool = False) -> None:
        """Redraw for the selected rail and level."""
        if getattr(self, "_imp_axes", None) is None:
            return
        rail = self.imp_rail_combo.currentText()
        ax = self._imp_axes
        ax.clear()
        self._imp_branch_artists = []
        self._imp_branch_highlighted = None
        self._hide_imp_branch_tooltip()
        t = _T()

        if not rail:
            ax.set_axis_off()
            self._style_impedance_axes(ax)
            ax.text(0.5, 0.5, self._impedance_empty_reason(),
                    ha="center", va="center", transform=ax.transAxes,
                    color=t["fg"], fontsize=9, wrap=True)
            self.imp_summary_label.setText("")
            self.imp_ztarget_label.setText("-")
            self.imp_plane_label.setText("-")
            self._imp_canvas.draw_idle()
            return

        level = (self.imp_level_combo.currentData()
                 if getattr(self, "imp_level_combo", None) is not None
                 else "lumped") or "lumped"
        res = self._imp_result
        if level != "lumped" and (
                res is None or res.rail != rail
                or getattr(self, "_imp_result_level", None) != level):
            self._draw_imp_needs_run(ax, rail, level)
            return
        if level == "lumped" or res is None:
            self._replot_impedance_lumped(rail)
        else:
            self._replot_impedance_distributed(rail, res)
        self._redraw_imp_secondary()

    def _draw_imp_needs_run(self, ax, rail: str, level: str) -> None:
        t = _T()
        ax.set_axis_off()
        self._style_impedance_axes(ax)
        name = dict(_LEVELS).get(level, level).split(" - ")[0]
        ax.text(0.5, 0.5,
                f"{name}: press Run plane model to mesh and solve the plane "
                f"pair for {rail}.\nThe result is cached - cases and model "
                "edits then update at once.",
                ha="center", va="center", transform=ax.transAxes,
                color=t["fg"], fontsize=9, wrap=True)
        self.imp_summary_label.setText("")
        self._imp_canvas.draw_idle()

    def _replot_impedance_lumped(self, rail: str) -> None:
        ax = self._imp_axes
        t = _T()
        result = self._compute_rail_impedance(rail)
        try:
            self._imp_lumped = self._imp_lumped_result(rail)
        except Exception:  # noqa: BLE001 - the classic plot still shows
            log.debug("lumped engine result failed", exc_info=True)
            self._imp_lumped = None
        self.imp_ztarget_label.setText(
            "-" if not math.isfinite(result.target.z_target_ohm)
            else f"{result.target.z_target_ohm * 1e3:.4g} mΩ")
        self.imp_plane_label.setText(self._rail_plane_capacitance_f(rail)[1])

        freqs = result.freqs_hz
        unlabelled_branches = 0
        if self.imp_show_branches.isChecked():
            from fypa.caploop.impedance import branch_impedance
            omega = 2.0 * math.pi * freqs
            log_f = np.log10(freqs)
            colors = _branch_colors(len(result.branches))
            for i, branch in enumerate(result.branches):
                z_branch = np.abs(branch_impedance(branch, omega))
                labelled = i < _IMP_MAX_LEGEND_BRANCHES
                (line,) = ax.loglog(
                    freqs, z_branch, lw=0.9, alpha=0.55, color=colors[i],
                    label=branch.designator if labelled else "_nolegend_",
                    zorder=2)
                line.set_picker(8)
                self._imp_branch_artists.append(_ImpBranch(
                    line, branch.designator, freqs, z_branch,
                    log_f, np.log10(z_branch), colors[i]))
            unlabelled_branches = max(
                0, len(result.branches) - _IMP_MAX_LEGEND_BRANCHES)

        ax.loglog(freqs, result.z_mag, lw=1.8, color=t["accent"],
                  label=f"|Z| - {rail}", zorder=3)
        lumped = getattr(self, "_imp_lumped", None)
        if self.imp_open_loop_check.isChecked() and lumped is not None \
                and lumped.curves:
            zo = lumped.open_loop.get(lumped.curves[0].probe.id)
            if zo is not None:
                ax.loglog(freqs, np.abs(zo), lw=1.0, ls=":",
                          color=t["fg_muted"], label="without the VRM",
                          zorder=2)
        self._shade_assumed_vrm(ax, rail, freqs)
        self._draw_compare_lumped(ax, rail, freqs)
        if lumped is not None:
            self._draw_tolerance(ax, lumped)

        z_t = result.target.z_target_ohm
        if math.isfinite(z_t):
            f_max = result.target.f_max_hz
            ax.hlines(z_t, freqs[0], f_max, colors=t["err"], linestyles="--",
                      lw=1.4, zorder=4,
                      label=f"Z_target {z_t * 1e3:.3g} mΩ to "
                            f"{f_max / 1e6:.3g} MHz")
            ax.axvline(f_max, color=t["err"], ls=":", lw=1.0, alpha=0.6)

        peaks = [a for a in result.antiresonances
                 if a.freq_hz <= result.target.f_max_hz]
        for peak in sorted(peaks, key=lambda a: -a.z_ohm)[:3]:
            ax.plot([peak.freq_hz], [peak.z_ohm], "v", ms=7, zorder=5,
                    color=t["err"] if peak.exceeds_target else t["warn_fg"])
            ax.annotate(f"{peak.freq_hz / 1e6:.3g} MHz\n"
                        f"{peak.z_ohm * 1e3:.3g} mΩ",
                        (peak.freq_hz, peak.z_ohm),
                        textcoords="offset points", xytext=(6, 6),
                        fontsize=7, color=t["fg"])

        ax.set_xlabel("Frequency (Hz)")
        ax.set_ylabel("|Z| (Ω)")
        ax.set_title(f"PDN impedance - {rail} (lumped: every part in "
                     "parallel, not tied to a location)", fontsize=9)
        ax.set_xlim(freqs[0], freqs[-1])
        ax.grid(True, which="both", alpha=0.25)
        legend_ncol = 1
        if self.imp_show_branches.isChecked() and len(result.branches) > 5:
            legend_ncol = 2
        # The target entry last: the legend reads trace, overlays, mask.
        handles, labels = ax.get_legend_handles_labels()
        order = sorted(range(len(labels)),
                       key=lambda i: labels[i].startswith("Z_target"))
        ax.legend([handles[i] for i in order], [labels[i] for i in order],
                  loc="upper left", fontsize=8, ncol=legend_ncol)
        self._style_impedance_axes(ax)
        self._imp_canvas.draw_idle()
        summary = self._impedance_summary_html(result)
        if unlabelled_branches:
            summary += (
                f"<br><span style='color:{t['fg_muted']};'>Legend names the "
                f"first {_IMP_MAX_LEGEND_BRANCHES} capacitors; "
                f"{unlabelled_branches} more are drawn unlabelled - hover any "
                f"trace to identify it.</span>"
            )
        summary += self._imp_level_note("lumped")
        self.imp_summary_label.setText(summary)

    def _draw_compare_lumped(self, ax, rail: str, freqs) -> None:
        """Overlay the compared cases (lumped)."""
        setup = self._ac_setup()
        if not setup.compare_cases:
            return
        from fypa.acpdn.rail import analyse
        colors = _probe_colors(len(setup.compare_cases) + 2)[2:]
        base = getattr(self, "_imp_lumped", None)
        if base is None:
            return
        for k, cid in enumerate(setup.compare_cases):
            c = setup.case(cid)
            if c is None or cid == setup.active_case:
                continue
            try:
                inputs = self._imp_lumped_inputs_for_compare(rail, c)
                rail_ac = self._imp_rail_ac(rail)
                lumped = type(rail_ac)(rail=rail, level="lumped",
                                       vrm=rail_ac.vrm, sweep=rail_ac.sweep,
                                       probes=rail_ac.probes,
                                       include_plane_c=self.imp_plane_check
                                       .isChecked())
                res = analyse(inputs, lumped, c)
            except Exception:  # noqa: BLE001
                log.debug("compare case failed", exc_info=True)
                continue
            if res.curves:
                ax.loglog(res.freqs_hz, np.abs(res.curves[0].z), lw=1.2,
                          ls="--", color=colors[k % len(colors)],
                          label=f"case {c.name}", zorder=3)

    def _imp_lumped_inputs_for_compare(self, rail: str, case):
        from fypa.acpdn.inputs import row_model_kwargs
        from fypa.acpdn.rail import CapInput, RailInputs
        rows = [r for r in self._imp_effective_rows(rail, case)
                if r.get("rail") == rail and r.get("included", True)]
        caps = []
        for r in rows:
            l_best = self._cap_l_best_nh(r)
            caps.append(CapInput(
                designator=r["designator"], **row_model_kwargs(r),
                esl_h=r.get("esl_h"),
                esr_ohm=r.get("esr_ohm"),
                includes_mounting=bool(r.get("includes_mounting")),
                l_lumped_h=None if l_best is None else l_best * 1e-9))
        plane = (getattr(self, "imp_plane_check", None) is None
                 or self.imp_plane_check.isChecked())
        c_plane = self._rail_plane_capacitance_f(rail)[0] if plane else 0.0
        return RailInputs(rail=rail, voltage_v=None, caps=caps,
                          probes=[(p, None) for p in
                                  self._imp_rail_ac(rail).probes],
                          vrm_port=None, cavity=None, c_plane_f=c_plane)

    def _draw_tolerance(self, ax, res) -> None:
        tol = getattr(res, "tolerance", None)
        if tol is None or not self._ac_setup().show_tolerance:
            return
        f, lo, hi = tol
        name = res.curves[0].probe.name if res.curves else ""
        ax.fill_between(f, lo, hi, color=_T()["accent"], alpha=0.15,
                        zorder=1, label=f"tolerance envelope {name}".strip())

    def _shade_assumed_vrm(self, ax, rail: str, freqs) -> None:
        from fypa.acpdn.rail import check_from
        t = _T()
        v = self._imp_rail_ac(rail).vrm
        lo = check_from(v)
        if lo > freqs[0]:
            ax.axvspan(freqs[0], min(lo, freqs[-1]), color=t["warn_fg"],
                       alpha=0.08, zorder=0,
                       label=("not judged: assumed VRM" if v.kind != "open"
                              else "not judged: below loop bandwidth"))

    def _imp_level_note(self, level: str) -> str:
        t = _T()
        txt = {
            "lumped": "Lumped model: one curve for the whole rail - choose "
                      "Quasi-static or Plane solve for impedance at each "
                      "probe.",
            "quasi": "Quasi-static: static plane inductance and "
                     "capacitance between every port; no plane resonances.",
            "plane": "Plane solve: lossy plane-pair cavity with its "
                     "resonant modes.",
        }[level]
        return f"<br><span style='color:{t['fg_muted']};'>{txt}</span>"

    def _replot_impedance_distributed(self, rail: str, res) -> None:
        ax = self._imp_axes
        t = _T()
        freqs = res.freqs_hz
        colors = _probe_colors(max(len(res.curves), 1))
        self.imp_plane_label.setText(
            f"{res.c_plane_f * 1e9:.3g} nF plane pair (from the mesh)")
        shown = 0
        for k, cv in enumerate(res.curves):
            col = colors[k % len(colors)]
            ax.loglog(freqs, np.abs(cv.z), lw=1.8, color=col,
                      label=f"|Z| at {cv.probe.name}", zorder=3)
            shown += 1
            if self.imp_open_loop_check.isChecked():
                zo = res.open_loop.get(cv.probe.id)
                if zo is not None:
                    ax.loglog(freqs, np.abs(zo), lw=1.0, ls=":", color=col,
                              alpha=0.8, label=f"{cv.probe.name} without "
                                               "the VRM", zorder=2)
            m = cv.mask
            if np.isfinite(m).any():
                mm = np.where(np.isfinite(m), m, np.nan)
                ax.loglog(freqs, mm, ls="--", lw=1.2, color=col, alpha=0.9,
                          label=f"target {cv.probe.target.describe()}",
                          zorder=4)
            inband = [p for p in cv.peaks
                      if p.freq_hz <= cv.probe.target.f_cutoff_hz]
            for peak in sorted(inband, key=lambda p: -p.z_ohm)[:3]:
                ax.plot([peak.freq_hz], [peak.z_ohm], "v", ms=7, zorder=5,
                        color=t["err"] if peak.exceeds_target
                        else t["warn_fg"])
                q = f", Q {peak.q:.2g}" if peak.q else ""
                ax.annotate(f"{peak.freq_hz / 1e6:.3g} MHz\n"
                            f"{peak.z_ohm * 1e3:.3g} mΩ{q}",
                            (peak.freq_hz, peak.z_ohm),
                            textcoords="offset points", xytext=(6, 6),
                            fontsize=7, color=t["fg"])
        if self.imp_transfer_check.isChecked() and res.transfer is not None \
                and res.transfer.shape[1] >= 2:
            ax.loglog(freqs, np.abs(res.transfer[:, 0, 1]), lw=1.2,
                      color=t["fg_muted"], ls="-.",
                      label=f"transfer {res.curves[0].probe.name} → "
                            f"{res.curves[1].probe.name}", zorder=3)
        ccolors = _probe_colors(len(self._imp_compare) + 3)[3:]
        setup = self._ac_setup()
        for k, (cid, other) in enumerate(self._imp_compare.items()):
            c = setup.case(cid)
            if other.curves:
                ax.loglog(freqs, np.abs(other.curves[0].z), lw=1.2, ls="--",
                          color=ccolors[k % len(ccolors)],
                          label=f"case {c.name if c else cid} at "
                                f"{other.curves[0].probe.name}", zorder=3)
        self._draw_tolerance(ax, res)
        if res.check_from_hz > freqs[0]:
            ax.axvspan(freqs[0], min(res.check_from_hz, freqs[-1]),
                       color=t["warn_fg"], alpha=0.08, zorder=0,
                       label="not judged: assumed VRM")
        if res.level == "plane":
            for f, _q in res.modes[:8]:
                if freqs[0] <= f <= freqs[-1]:
                    ax.axvline(f, color=t["fg_dim"], lw=0.6, alpha=0.5,
                               zorder=1)
        ax.set_xlabel("Frequency (Hz)")
        ax.set_ylabel("|Z| (Ω)")
        lvl = "quasi-static" if res.level == "quasi" else "plane solve"
        where = ", ".join(cv.probe.name for cv in res.curves[:3])
        ax.set_title(f"PDN impedance - {rail} ({lvl}; self-impedance at "
                     f"{where}{'…' if len(res.curves) > 3 else ''}; "
                     f"case {res.case_name})", fontsize=9)
        ax.set_xlim(freqs[0], freqs[-1])
        ax.grid(True, which="both", alpha=0.25)
        if shown:
            ax.legend(loc="upper left", fontsize=7,
                      ncol=2 if len(ax.lines) > 8 else 1)
        else:
            ax.text(0.5, 0.5, "No probe lands on the plane pair - see the "
                    "notes below.", ha="center", va="center",
                    transform=ax.transAxes, color=t["fg"], fontsize=9)
        self._style_impedance_axes(ax)
        self._imp_canvas.draw_idle()
        if res.curves:
            z_t = res.curves[0].probe.target.z_ohm
            self.imp_ztarget_label.setText(
                "-" if not math.isfinite(z_t) else f"{z_t * 1e3:.4g} mΩ "
                f"({res.curves[0].probe.name})")
        self.imp_summary_label.setText(self._imp_distributed_summary(res))

    def _imp_distributed_summary(self, res) -> str:
        t = _T()
        parts = []
        for cv in res.curves:
            v = cv.verdict
            name = _esc(cv.probe.name)
            if not v.has_target:
                parts.append(f"<b>{name}</b>: no target set.")
            elif v.passes:
                parts.append(
                    f"<b>{name}</b>: <span style='color:{t['ok']};'>meets "
                    f"target</span> to {cv.probe.target.f_cutoff_hz / 1e6:.3g}"
                    f" MHz (worst {v.worst_ratio:.2f}× the mask).")
            else:
                parts.append(
                    f"<b>{name}</b>: <span style='color:{t['err']};'>misses "
                    f"target</span> - first breach "
                    f"{(v.first_breach_hz or 0) / 1e6:.3g} MHz, "
                    f"{v.worst_ratio:.2f}× the mask at worst.")
            robust = [p for p in cv.peaks if p.over_robust
                      and p.freq_hz <= cv.probe.target.f_cutoff_hz]
            if robust:
                p = max(robust, key=lambda x: x.z_ohm)
                parts.append(
                    f"<span style='color:{t['warn_fg']};'>{name}: a peak of "
                    f"{p.z_ohm * 1e3:.3g} mΩ at {p.freq_hz / 1e6:.3g} MHz is "
                    "over 1.57× the target - a resonant load can exceed the "
                    "noise budget even though a step does not.</span>")
            if cv.note:
                parts.append(f"<span style='color:{t['fg_muted']};'>{name}: "
                             f"{_esc(cv.note)}</span>")
        extra = []
        extra.append(f"{res.n_caps} capacitor(s)")
        if res.cost_total is not None:
            extra.append(f"cost {res.cost_total:.4g}")
        if res.level == "plane" and res.modes:
            extra.append(f"first plane resonance "
                         f"{res.modes[0][0] / 1e6:.3g} MHz")
        parts.append(" · ".join(extra))
        if res.skipped:
            grouped: dict[str, list[str]] = {}
            for des, reason in res.skipped:
                grouped.setdefault(reason, []).append(des)
            groups = list(grouped.items())
            shown = "; ".join(f"{', '.join(d)} ({r})" for r, d in groups[:3])
            hidden = sum(len(d) for _, d in groups[3:])
            more = f" +{hidden} more" if hidden else ""
            parts.append(f"<span style='color:{t['warn_fg']};'>Excluded: "
                         f"{_esc(shown)}{more}.</span>")
        for n in res.notes[:5]:
            parts.append(f"<span style='color:{t['fg_muted']};'>"
                         f"{_esc(n)}</span>")
        return "<br>".join(parts) + self._imp_level_note(res.level)

    def _style_impedance_axes(self, ax, fig=None) -> None:
        t = _T()
        (fig or self._imp_figure).set_facecolor(t["bg"])
        ax.set_facecolor(t["bg"])
        for spine in ax.spines.values():
            spine.set_color(t["border"])
        ax.tick_params(colors=t["fg"], which="both")
        ax.xaxis.label.set_color(t["fg"])
        ax.yaxis.label.set_color(t["fg"])
        ax.title.set_color(t["fg_strong"])

    def _impedance_summary_html(self, result) -> str:
        t = _T()
        parts: list[str] = []
        if not result.branches:
            parts.append(
                f"<span style='color:{t['warn_fg']};'>No capacitor on this "
                f"rail could be modelled.</span>")
        elif not math.isfinite(result.target.z_target_ohm):
            parts.append(
                f"<span style='color:{t['fg_muted']};'>Set a transient "
                f"current to get a target mask.</span>")
        elif result.meets_target():
            parts.append(
                f"<span style='color:{t['ok']};'><b>Meets target</b></span> - "
                f"|Z| stays below {result.target.z_target_ohm * 1e3:.3g} mΩ "
                f"to {result.target.f_max_hz / 1e6:.3g} MHz.")
        else:
            reached = result.reached_frequency_hz()
            parts.append(
                f"<span style='color:{t['err']};'><b>Misses target</b></span> "
                f"- |Z| first breaches "
                f"{result.target.z_target_ohm * 1e3:.3g} mΩ at "
                f"{reached / 1e6:.3g} MHz "
                f"(needed to {result.target.f_max_hz / 1e6:.3g} MHz).")

        peak = result.worst_peak
        if peak is not None:
            parts.append(
                f"Worst anti-resonance {peak.z_ohm * 1e3:.3g} mΩ at "
                f"{peak.freq_hz / 1e6:.3g} MHz.")
        parts.append(f"{len(result.branches)} capacitor(s) modelled"
                     + (f", plane-pair {result.c_plane_f * 1e9:.3g} nF"
                        if result.c_plane_f > 0 else ""))
        if result.skipped:
            grouped: dict[str, list[str]] = {}
            for des, reason in result.skipped:
                grouped.setdefault(reason, []).append(des)
            groups = list(grouped.items())
            shown = "; ".join(f"{', '.join(d)} ({r})" for r, d in groups[:3])
            hidden = sum(len(d) for _, d in groups[3:])
            more = f" +{hidden} more" if hidden else ""
            parts.append(
                f"<span style='color:{t['warn_fg']};'>Excluded: "
                f"{_esc(shown)}{more}.</span>")
        return "<br>".join(parts)

    # --- secondary views -------------------------------------------------------------

    def _imp_active_result(self):
        level = self.imp_level_combo.currentData() or "lumped"
        if level == "lumped":
            return getattr(self, "_imp_lumped", None)
        return self._imp_result

    def _on_imp_view_changed(self, _i: int) -> None:
        self._redraw_imp_secondary()

    def _redraw_imp_secondary(self) -> None:
        idx = self.imp_views.currentIndex() if _qt_widget_alive(
            getattr(self, "imp_views", None)) else 0
        if idx == 1:
            self._redraw_imp_map()
        elif idx == 2:
            self._fill_imp_modes()
        elif idx == 3:
            self._fill_imp_caps_view()
        elif idx == 4:
            self._redraw_imp_noise()

    def _imp_map_freq(self) -> float:
        res = self._imp_result
        f_hi = res.freqs_hz[-1] if res is not None else 1e9
        f_lo = max(res.freqs_hz[0], 1e5) if res is not None else 1e5
        x = self.imp_map_slider.value() / 400.0
        return 10 ** (math.log10(f_lo) + x * (math.log10(f_hi)
                                              - math.log10(f_lo)))

    def _on_imp_map_slider(self, _v: int) -> None:
        self.imp_map_freq_label.setText(f"{self._imp_map_freq() / 1e6:.3g} MHz")
        if not self.imp_map_slider.isSliderDown():
            self._redraw_imp_map()

    def _redraw_imp_map(self, *_a, mode_index: int | None = None) -> None:
        from fypa.acpdn.rail import map_field

        ax = self._imp_map_axes
        fig = self._imp_map_figure
        fig.clear()
        ax = self._imp_map_axes = fig.add_subplot(111)
        t = _T()
        res = self._imp_result
        self.imp_map_freq_label.setText(f"{self._imp_map_freq() / 1e6:.3g} MHz")
        if res is None or res.cavity is None:
            ax.set_axis_off()
            ax.text(0.5, 0.5, "Run the quasi-static or plane model to see "
                    "the map.", ha="center", va="center",
                    transform=ax.transAxes, color=t["fg"], fontsize=9)
            self._style_impedance_axes(ax, fig)
            self._imp_map_canvas.draw_idle()
            return
        model = res.cavity
        mesh = model.mesh
        if mode_index is not None and 0 <= mode_index < model.lam.size:
            vals = model.mode_shape(mode_index)
            title = (f"Plane-pair mode {mode_index + 1} at "
                     f"{model.modes()[mode_index][0] / 1e6:.4g} MHz "
                     "(bare plane pair)")
            cmap = "coolwarm"
            norm = None
        else:
            pid = self.imp_map_probe.currentData()
            if pid is None and res.curves:
                pid = res.curves[0].probe.id
            f = self._imp_map_freq()
            vals = map_field(res, pid, f) if pid is not None else None
            if vals is None:
                ax.set_axis_off()
                ax.text(0.5, 0.5, "That probe is not on the plane pair.",
                        ha="center", va="center", transform=ax.transAxes,
                        color=t["fg"])
                self._style_impedance_axes(ax, fig)
                self._imp_map_canvas.draw_idle()
                return
            name = next((cv.probe.name for cv in res.curves
                         if cv.probe.id == pid), "")
            title = (f"|Z| from {name} at {f / 1e6:.3g} MHz "
                     f"({'plane solve' if res.level == 'plane' else 'quasi-static'}"
                     f", case {res.case_name})")
            cmap = "viridis"
            finite = vals[np.isfinite(vals)]
            norm = matplotlib.colors.LogNorm(
                vmin=max(float(np.nanmin(finite)), 1e-6),
                vmax=max(float(np.nanmax(finite)), 1e-5)) \
                if finite.size else None
        tri_ok = np.all(np.isfinite(vals[mesh.tris]), axis=1)
        tris = mesh.tris[tri_ok]
        if tris.size:
            pc = ax.tripcolor(mesh.xy[:, 0], mesh.xy[:, 1], tris,
                              np.nan_to_num(vals), shading="gouraud",
                              cmap=cmap, norm=norm)
            cb = fig.colorbar(pc, ax=ax, shrink=0.85)
            cb.set_label("|Z| (Ω)" if mode_index is None else "mode shape",
                         color=t["fg"])
            cb.ax.tick_params(colors=t["fg"])
        # Ports: capacitors as dots, probes as triangles, the VRM as a square.
        for spec_label, d in model.alias.items():
            node = np.flatnonzero(model.node_dof == model.port_dof[d])
            if not node.size:
                continue
            x, y = mesh.xy[node].mean(axis=0)
            kind = model.kinds[d]
            if kind == "probe":
                ax.plot(x, y, "^", ms=8, color=t["err"], mec="white")
            elif kind == "vrm":
                ax.plot(x, y, "s", ms=8, color=t["accent"], mec="white")
            else:
                ax.plot(x, y, ".", ms=4, color="white", alpha=0.8)
        ax.set_aspect("equal")
        # Board coordinates follow the Board view (y up).
        ax.set_title(title, fontsize=9)
        ax.set_xlabel("x (mm)")
        ax.set_ylabel("y (mm)")
        self._style_impedance_axes(ax, fig)
        self._imp_map_canvas.draw_idle()

    def _fill_imp_modes(self) -> None:
        table = self.imp_modes_table
        res = self._imp_active_result()
        rows: list[tuple[str, str, str, str, int | None]] = []
        if res is not None:
            for i, (f, q) in enumerate(getattr(res, "modes", []) or []):
                rows.append((f"Plane mode {i + 1}", f"{f / 1e6:.4g}",
                             f"Q {q:.3g}", "click to show its shape", i))
            for cv in res.curves:
                for p in sorted(cv.peaks, key=lambda p: -p.z_ohm)[:8]:
                    note = []
                    if p.exceeds_target:
                        note.append("over target")
                    if p.over_robust:
                        note.append("over 1.57× target")
                    if p.freq_hz > cv.probe.target.f_cutoff_hz:
                        note.append("above cut-off")
                    rows.append((f"Peak at {cv.probe.name}",
                                 f"{p.freq_hz / 1e6:.4g}",
                                 f"{p.z_ohm * 1e3:.3g} mΩ"
                                 + (f", Q {p.q:.2g}" if p.q else ""),
                                 ", ".join(note) or "-", None))
        table.setRowCount(len(rows))
        for r, (a, b, c, d, mode) in enumerate(rows):
            for col, text in enumerate((a, b, c, d)):
                item = QTableWidgetItem(text)
                item.setData(Qt.UserRole, mode)
                table.setItem(r, col, item)
        table.resizeColumnsToContents()

    def _on_imp_mode_clicked(self, row: int, _col: int) -> None:
        item = self.imp_modes_table.item(row, 0)
        mode = item.data(Qt.UserRole) if item is not None else None
        if isinstance(mode, int):
            self.imp_views.setCurrentIndex(1)
            self._redraw_imp_map(mode_index=mode)

    def _fill_imp_caps_view(self) -> None:
        if not _qt_widget_alive(getattr(self, "imp_caps_table", None)):
            return
        from fypa.viewer.tabs.messages import _MessagesSortItem

        res = self._imp_active_result()
        table = self.imp_caps_table
        setup = self._ac_setup()
        limit = setup.loop_l_limit_nh
        rows_by = {r["designator"]: r for r in
                   (getattr(self, "_caps_rows_cache", None) or [])}
        table.setSortingEnabled(False)
        if res is None:
            table.setRowCount(0)
            self.imp_caps_note.setText("")
            return
        effect = {e.designator: e for e in res.effect}
        names = sorted(set(res.loop_l) | set(effect) | set(res.esr_window))
        table.setRowCount(len(names))
        for r, name in enumerate(names):
            row = rows_by.get(name, {})
            loop = res.loop_l.get(name)
            if loop is not None and setup.loop_l_includes_esl:
                pass                      # branch L already contains ESL
            elif loop is not None:
                loop = loop - (row.get("esl_h") or 0.0)
            e = effect.get(name)
            values = (
                name,
                None if loop is None else loop * 1e9,
                "-" if loop is None else ("yes" if loop * 1e9 <= limit
                                          else "no"),
                None if e is None else e.peak_change_ohm * 1e3,
                None if e is None or e.z_at_cutoff_change_ohm is None
                else e.z_at_cutoff_change_ohm * 1e3,
                {"low": "below", "high": "above"}.get(
                    res.esr_window.get(name, ""), "ok"
                    if (self._imp_rail_ac(res.rail).esr_min_ohm is not None
                        or self._imp_rail_ac(res.rail).esr_max_ohm
                        is not None) else "-"),
                row.get("model_source") or "-",
            )
            for c, v in enumerate(values):
                if isinstance(v, (int, float)) and not isinstance(v, bool):
                    item = _MessagesSortItem(f"{v:.3g}")
                    item.setData(Qt.UserRole, float(v))
                    item.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
                else:
                    item = QTableWidgetItem("-" if v is None else str(v))
                table.setItem(r, c, item)
        table.setSortingEnabled(True)
        table.sortByColumn(3, Qt.DescendingOrder)
        table.resizeColumnsToContents()
        if res.level == "lumped":
            self.imp_caps_note.setText(
                "Lumped level: loop inductance through the plane pair needs "
                "the quasi-static or plane model. The peak rise is what the "
                "first probe's worst in-band |Z| does when that capacitor is "
                "left off - near zero means it is not pulling its weight.")
        else:
            self.imp_caps_note.setText(
                "Loop to probe: low-frequency loop inductance from the "
                "capacitor through the plane pair to the first probe "
                "(TI SWPA222A §3 extracts this at 50 MHz). Peak rise: how "
                "much the first probe's worst in-band |Z| grows when the "
                "capacitor is left off (a rank-one update, no re-solve).")

    def _redraw_imp_noise(self, *_a) -> None:
        from fypa.acpdn import timedomain

        if not _qt_widget_alive(getattr(self, "_imp_noise_canvas", None)):
            return
        fig = self._imp_noise_figure
        fig.clear()
        ax = self._imp_noise_axes = fig.add_subplot(111)
        t = _T()
        res = self._imp_active_result()
        if res is None or not res.curves:
            ax.set_axis_off()
            ax.text(0.5, 0.5, "No curve yet.", ha="center", va="center",
                    transform=ax.transAxes, color=t["fg"])
            self._style_impedance_axes(ax, fig)
            self._imp_noise_canvas.draw_idle()
            self.imp_noise_label.setText("")
            return
        try:
            rise = self._parse_settings_value(self.imp_rise_edit.text()) * 1e-9
        except ValueError:
            rise = 1e-9
        lines = []
        colors = _probe_colors(len(res.curves))
        for k, cv in enumerate(res.curves):
            i_step = cv.probe.target.transient_current_a or 1.0
            inband = [p for p in cv.peaks
                      if p.freq_hz <= cv.probe.target.f_cutoff_hz]
            worst = max(inband, key=lambda p: p.z_ohm) if inband else None
            est = timedomain.estimate(res.freqs_hz, cv.z, i_step,
                                      rise_s=max(rise, 1e-12),
                                      worst_peak=worst)
            ax.plot(est.times_s * 1e6, -est.response_v * 1e3,
                    color=colors[k % len(colors)], lw=1.4,
                    label=f"{cv.probe.name}: {i_step:g} A step")
            v = cv.probe.target.voltage_v
            budget = v * cv.probe.target.ripple_pct / 100.0 if v else None
            line = (f"<b>{_esc(cv.probe.name)}</b>: {i_step:g} A step "
                    f"({rise * 1e9:.3g} ns) → droop "
                    f"{est.step_droop_v * 1e3:.3g} mV, recovery overshoot "
                    f"{est.step_overshoot_v * 1e3:.3g} mV")
            if est.resonant_v is not None:
                line += (f"; a square-wave load at the "
                         f"{est.resonant_freq_hz / 1e6:.3g} MHz peak → about "
                         f"{est.resonant_v * 1e3:.3g} mV")
            if budget:
                line += f" (budget {budget * 1e3:.3g} mV)"
            lines.append(line + ".")
        ax.set_xlabel("Time after the step (µs)")
        ax.set_ylabel("Rail deviation (mV)")
        ax.set_title("Load-step response from Z(f)", fontsize=9)
        ax.grid(True, alpha=0.25)
        ax.legend(fontsize=8)
        self._style_impedance_axes(ax, fig)
        self._imp_noise_canvas.draw_idle()
        self.imp_noise_label.setText(
            "<br>".join(lines) + f"<br><span style='color:{t['fg_muted']};'>"
            "Estimates: an inverse FFT of Z(f)·I(f), and the fundamental of "
            "a square-wave load at the worst peak (Smith, Sandler and "
            "Bogatin: a flat target misses this case).</span>")

    # --- export ------------------------------------------------------------------

    def _on_imp_export_menu(self) -> None:
        menu = QMenu(self)
        menu.addAction("Curves as CSV…").triggered.connect(
            lambda: self._imp_export("csv"))
        menu.addAction("Probe impedance as Touchstone…").triggered.connect(
            lambda: self._imp_export("touchstone"))
        menu.addAction("BOM change list for this case…").triggered.connect(
            lambda: self._imp_export("bom"))
        menu.addAction("Copy the summary").triggered.connect(
            lambda: self._imp_export("copy"))
        from PySide6.QtGui import QCursor
        menu.exec(QCursor.pos())

    def _imp_export(self, what: str) -> None:
        from pathlib import Path

        from fypa.acpdn import exports

        res = self._imp_active_result()
        if what == "copy":
            from PySide6.QtGui import QGuiApplication
            from PySide6.QtGui import QTextDocument
            doc = QTextDocument()
            doc.setHtml(self.imp_summary_label.text())
            QGuiApplication.clipboard().setText(doc.toPlainText())
            return
        if what == "bom":
            setup = self._ac_setup()
            case = setup.case(setup.active_case)
            if case is None:
                QMessageBox.information(self, "BOM change list",
                                        "Choose a case first - 'As designed' "
                                        "has no changes.")
                return
            rail = self._imp_current_rail()
            from fypa.acpdn.rail import CapInput
            caps = {r["designator"]: CapInput(
                designator=r["designator"],
                capacitance_f=r.get("capacitance_f"), esl_h=None,
                esr_ohm=None, package=r.get("package")
                or r.get("lib_package"), group_key=r.get("group_key", ""))
                for r in (getattr(self, "_caps_rows_cache", None) or [])
                if r.get("rail") == rail}
            text = exports.bom_change(case, caps, setup.groups,
                                      setup.virtual_caps)
            path, _ = QFileDialog.getSaveFileName(
                self, "Save BOM change list", f"{case.name}-bom-changes.txt",
                "Text (*.txt)")
            if path:
                Path(path).write_text(text, encoding="utf-8")
            return
        if res is None or not res.curves:
            QMessageBox.information(self, "Export", "Nothing to export yet.")
            return
        if what == "csv":
            text, ext, filt = exports.curves_csv(res), ".csv", "CSV (*.csv)"
        else:
            text, ext = exports.touchstone_z(res)
            filt = f"Touchstone (*{ext})"
        path, _ = QFileDialog.getSaveFileName(
            self, "Export", f"{res.rail}-impedance{ext}", filt)
        if path:
            Path(path).write_text(text, encoding="utf-8")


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
            e.setToolTip(tip)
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
        self.setWindowTitle(f"Target - {probe.name}")
        lay = QVBoxLayout(self)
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
            e.setToolTip(tip)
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
        pkg = QFormLayout()
        self.pkg_l = _edit(probe.package_l_h * 1e9,
                           "IC package series inductance (nH), optional")
        self.pkg_c = _edit(probe.package_c_f * 1e9,
                           "On-package / die capacitance (nF), optional")
        pkg.addRow("Package L (nH)", self.pkg_l)
        pkg.addRow("Package / die C (nF)", self.pkg_c)
        lay.addLayout(pkg)
        bb = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        bb.accepted.connect(self._accept)
        bb.rejected.connect(self.reject)
        lay.addWidget(bb)
        self.resize(460, 620)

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
        from pathlib import Path

        from fypa.acpdn.targets import parse_points_text
        path, _ = QFileDialog.getOpenFileName(self, "Target points", "",
                                              "CSV (*.csv *.txt)")
        if not path:
            return
        try:
            pts = parse_points_text(Path(path).read_text(encoding="utf-8"))
        except (OSError, ValueError) as e:
            QMessageBox.warning(self, "Load failed", str(e))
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
            pkg_l = self._num(self.pkg_l) * 1e-9
            pkg_c = self._num(self.pkg_c) * 1e-9
        except ValueError as e:
            QMessageBox.warning(self, "Invalid value", str(e))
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
