"""The Impedance tab: where on the board impedance is read (probes), the
regulator model, cases, and Z(f) at three levels of model.

* **Lumped** - one shared board node with individual probe packages.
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

import numpy as np
from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QDialog,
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
    QMessageBox,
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

from fypa.viewer.chevrons import ChevronPushButton
from fypa.viewer.numeric import _numeric_validator, _NumericCellDelegate, \
    _parse_numeric_text
from fypa.limits import read_model_text
from fypa.viewer.plain_text import plain
from fypa.viewer.tabs.capacitors import _PKG_CANONICAL_ROLE
from fypa.viewer.theme import _T
from fypa.viewer.widgets import (
    _qt_widget_alive,
)

log = logging.getLogger(__name__)
from fypa.viewer.tabs.impedance_cases import _ImpedanceCasesMixin
from fypa.viewer.tabs.impedance_dialogs import (
    _AcWorker, _set_combo, _TargetDialog,
)
from fypa.viewer.tabs.impedance_ports import ImpedancePorts, probe_label
from fypa.viewer.tabs.impedance_views import (
    _ACCURACY, _ImpBranch,
    _ImpedanceViewsMixin, _LEVELS,
)

class _ImpedanceTabMixin(_ImpedanceCasesMixin, _ImpedanceViewsMixin):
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
            "Lumped: one board node with separate IC packages and no probe via inductance. "
            "Quasi-static: the plane pair's inductance between every "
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
            "An AC case: capacitors left off, groups on another candidate "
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
            "Ticked probes and their package loads are included in the solve. "
            "Double-click a probe to edit its target, measurement point and "
            "package. Compare plane, pad and die in Ports.")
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
                ("Edit probe…", self._on_imp_probe_target,
                 "Edit target, measurement point and package R, L and C.")):
            b = QPushButton(text)
            b.setToolTip(plain(tip))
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
        self.imp_transfer_check = QCheckBox("Overlay transfer selected in Ports")
        self.imp_transfer_check.setToolTip(
            "Set the excitation column and observation row in Ports. "
            "Enable this option to include that curve in the Impedance graph.")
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
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        scroll.setWidget(side_wrap)
        scroll.setMinimumWidth(min(400, max(320, side_wrap.minimumSizeHint().width() + 20)))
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
            e.setToolTip(plain(tip))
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
        self.imp_ports = ImpedancePorts(self)
        self.imp_views.addTab(self.imp_ports, "Ports")
        self.imp_views.setTabToolTip(
            self.imp_views.indexOf(self.imp_ports),
            "Inspect the transfer matrix, compare plane, pad and die, "
            "or plot the current supplied by each capacitor bank.")
        self.imp_views.currentChanged.connect(self._on_imp_view_changed)
        right.addWidget(self.imp_views, 1)

        bottom = QHBoxLayout()
        self.imp_summary_label = QLabel("")
        self.imp_summary_label.setWordWrap(True)
        self.imp_summary_label.setTextInteractionFlags(
            Qt.TextSelectableByMouse)
        # A verdict for every probe must not push the plot off screen.
        self.imp_summary_scroll = QScrollArea()
        self.imp_summary_scroll.setFrameShape(QFrame.NoFrame)
        self.imp_summary_scroll.setWidgetResizable(True)
        self.imp_summary_scroll.setWidget(self.imp_summary_label)
        self.imp_summary_scroll.setMinimumHeight(110)
        self.imp_summary_scroll.setMaximumHeight(150)
        bottom.addWidget(self.imp_summary_scroll, 1)
        export_btn = ChevronPushButton("Export")
        export_btn.setToolTip("Save impedance curves or bank currents as CSV, "
                              "a loaded or board-only Touchstone network and its "
                              "port map, or the case's BOM changes.")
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
                plain(f"{'ESL' if item.column() == 1 else 'ESR'} for {package}: "
                f"{bad!r} is not a non-negative number. Use a dot decimal "
                f"separator (0.5, not 0,5).")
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

    def _compute_rail_impedance(self, rail: str, lumped=None):
        """The lumped model for one rail (also what the design report
        uses). Its per-part branches, target and VRM feed the summary and
        the per-capacitor traces; the curve itself is the AC engine's lumped
        level (``lumped``, a result of :meth:`_imp_lumped_analyse`, run here
        when not given), which also has the dielectric-loss ESR, imported
        vendor models, virtual capacitors and the active case."""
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
        z = None
        try:
            if lumped is None or not lumped.curves:
                lumped = self._imp_lumped_analyse(rail, self._imp_case_for_run())
            if lumped.curves:
                z = lumped.curves[0].z
        except Exception:  # noqa: BLE001 - keep the classic curve
            log.debug("engine lumped curve failed", exc_info=True)
        if z is not None and z.shape == res.z_ohm.shape:
            from fypa.caploop.impedance import find_antiresonances
            res = dataclasses.replace(
                res, z_ohm=z, antiresonances=find_antiresonances(
                    freqs, np.abs(z), target))
        return res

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
        self.imp_vrm_table_label.setText(plain(v.table_name or "No file"))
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
        self.imp_vrm_status.setText(plain(txt))
        self.imp_vrm_status.setStyleSheet(f"QLabel {{ color: {color}; }}")

    def _fill_imp_probe_list(self, r) -> None:
        from fypa.acpdn.setup import PORT_KIND_LABELS

        lst = self.imp_probe_list
        selected = lst.currentItem().data(Qt.UserRole) if lst.currentItem() else None
        lst.blockSignals(True)
        lst.clear()
        for p in r.probes:
            item = QListWidgetItem(
                f"{probe_label(p)}  - {p.target.describe()}")
            item.setFlags(item.flags() | Qt.ItemIsUserCheckable)
            item.setCheckState(Qt.Checked if p.enabled else Qt.Unchecked)
            item.setData(Qt.UserRole, p.id)
            item.setToolTip(plain(PORT_KIND_LABELS.get(p.kind, p.kind)
                            + (f": {', '.join(p.pins)}" if p.pins else "")
                            + f"\nMeasure at {p.reference_plane}"
                            + f"\nPackage {p.package_r_ohm * 1e3:g} mΩ, "
                            + f"{p.package_l_h * 1e9:g} nH, "
                            + f"{p.package_c_f * 1e9:g} nF"))
            lst.addItem(item)
        lst.blockSignals(False)
        if lst.count():
            lst.setCurrentRow(next((i for i, p in enumerate(r.probes)
                                    if p.id == selected), 0))
        self._fill_imp_map_probes(r)

    def _fill_imp_map_probes(self, r) -> None:
        combo = self.imp_map_probe
        selected = combo.currentData()
        combo.blockSignals(True)
        combo.clear()
        for p in r.probes:
            if p.enabled:
                combo.addItem(probe_label(p), p.id)
        if selected is not None and combo.findData(selected) >= 0:
            combo.setCurrentIndex(combo.findData(selected))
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
            QMessageBox.warning(self, "Invalid value", plain(str(e)))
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
                self, "Series parts", plain(f"{rail} has no part in series inside "
                "it (a SERIES directive joining two of its nets)."))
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
                    read_model_text(path))
            except (OSError, ValueError) as e:
                QMessageBox.warning(self, "Import failed", plain(str(e)))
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
                                            plain(prompt), text=default)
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
                                    plain("Expected: " + prompt))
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
        self._refresh_imp_probes(rail, toggled=True)

    def _refresh_imp_probes(self, rail: str, *, toggled: bool = False) -> None:
        """Package and port changes affect every column, including other probes."""
        rerun = self._imp_result is not None and self.imp_level_combo.currentData() != "lumped"
        self._imp_result = None
        self._imp_compare = {}
        if toggled:
            # Avoid deleting the QListWidgetItem that emitted itemChanged.
            self._fill_imp_map_probes(self._imp_rail_ac(rail))
        else:
            self._fill_imp_probe_list(self._imp_rail_ac(rail))
        self._replot_impedance()
        if rerun:
            self._on_imp_run()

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
        self._refresh_imp_probes(rail)
        self.imp_probe_list.setCurrentRow(len(r.probes) - 1)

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
        self._refresh_imp_probes(rail)

    def _on_imp_probe_target(self) -> None:
        p = self._imp_selected_probe()
        if p is None:
            return
        if _TargetDialog(self, p).exec() == QDialog.Accepted:
            self._ac_setup_changed()
            self._refresh_imp_probes(self._imp_current_rail())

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
                read_model_text(path))
        except (OSError, ValueError) as e:
            QMessageBox.warning(self, "Import failed", plain(str(e)))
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
            QMessageBox.warning(self, "Invalid values", plain(str(e) or
                                "Expected droop, time, current."))
            return
        if r > 0:
            self.imp_vrm_r_edit.setText(self._fmt_settings_value(r * 1e3))
        self.imp_vrm_l_edit.setText(self._fmt_settings_value(l_h * 1e9))
        _set_combo(self.imp_vrm_kind_combo, "rl")
        self._on_impedance_apply()

    # --- cases ---------------------------------------------------------------------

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
        dlg = QProgressDialog(plain(f"Solving the plane pair for {rail}…"), "Cancel",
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
                            plain(f"The plane model did not complete:\n\n{message}"))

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
        """The engine's lumped result for the active case (probes, noise,
        effectiveness, exports) - synchronous, it is a parallel sum."""
        return self._imp_lumped_analyse(rail, self._imp_case_for_run(),
                                        with_effect=True)

    def _imp_lumped_analyse(self, rail: str, case, probes=None,
                            with_effect: bool = False):
        """Run the engine's lumped level for ``case`` (the active one, a
        compared one, or None for as designed). All probes share a board
        node, but their package paths can give different self-impedances."""
        from fypa.acpdn.rail import analyse

        rail_ac = self._imp_rail_ac(rail)
        inputs = self._imp_lumped_inputs(rail, case)
        if probes is not None:
            inputs.probes = [(p, None) for p in probes]
        lumped = type(rail_ac)(rail=rail_ac.rail, level="lumped",
                               vrm=rail_ac.vrm, sweep=rail_ac.sweep,
                               probes=list(probes) if probes is not None
                               else rail_ac.probes,
                               include_plane_c=self._imp_plane_on())
        return analyse(inputs, lumped, case, with_effect=with_effect)

    def _imp_plane_on(self) -> bool:
        check = getattr(self, "imp_plane_check", None)
        return check is None or check.isChecked()

    def _imp_lumped_inputs(self, rail: str, case):
        """The rail's capacitors (with the case's model swaps), virtual
        capacitors and plane capacitance as lumped inputs."""
        from fypa.acpdn.inputs import row_model_kwargs
        from fypa.acpdn.library import default_model
        from fypa.acpdn.rail import CapInput, RailInputs

        rail_ac = self._imp_rail_ac(rail)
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
                   if self._imp_plane_on() else 0.0)
        return RailInputs(rail=rail, voltage_v=voltage, caps=caps,
                          probes=[(p, None) for p in rail_ac.probes],
                          vrm_port=None, cavity=None, c_plane_f=c_plane)

    # --- empty state, tooltips, hover ------------------------------------------
