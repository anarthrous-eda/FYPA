"""The Settings tab, shared by the launcher and the viewer."""
from __future__ import annotations

import logging
import os
from PySide6.QtCore import QSignalBlocker, Qt, QTimer
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QFormLayout,
    QFrame,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from fypa.viewer import prefs
from fypa.viewer.heap import all_widgets, top_level_widgets
from fypa.viewer.page_list import PagedTab
from fypa.viewer.theme import current_colour_scheme
from fypa.viewer.display import _DISPLAY_PERCENTILE_HIGH, _VIA_CURRENT_WARN_A
from fypa.solve_quality import QUALITY_NOTES
from fypa.viewer.numeric import _numeric_validator, _parse_numeric_text
from fypa.viewer.plain_text import plain
from fypa.viewer.prefs import (
    _apply_performance_prefs,
    _FUSE_BACKENDS_UI,
    load_adaptive_regulator_gain,
    load_auto_solve_on_import,
    load_fuse_backend,
    load_markers_always_on_top,
    load_mesh_max_workers,
    load_part_number_keys,
    load_minres_budget_s,
    load_show_board_only_warning,
    load_show_bridge_notice,
    load_show_issues_popup,
    load_show_setup_chooser,
    load_solve_in_subprocess,
    load_supersampling_enabled,
    load_via_no_current_opacity,
    save_auto_solve_on_import,
    save_fuse_backend,
    save_markers_always_on_top,
    save_mesh_max_workers,
    save_part_number_keys,
    save_minres_budget_s,
    save_show_board_only_warning,
    save_show_bridge_notice,
    save_show_issues_popup,
    save_show_setup_chooser,
    save_solve_in_subprocess,
    save_supersampling_enabled,
    save_via_no_current_opacity,
)
from fypa.viewer.session import _viewer_has_adaptive_smps
from fypa.viewer.theme import (
    _T,
    _THEME_PRESETS,
    apply_app_theme,
    current_theme_mode,
    save_theme_mode,
)
from fypa.viewer.widgets import _esc


class _SettingsStatus(QLabel):
    """Only reserve space below the settings pages while a message is present."""

    def __init__(self):
        super().__init__()
        self.hide()

    def setText(self, text: str) -> None:
        super().setText(text)
        self.setVisible(bool(text))

    def clear(self) -> None:
        self.setText("")


class _SettingsTabMixin:
    """Shared construction of the Settings tab.

    Inherited by :class:`PdnViewer` (full tab, design loaded) and by
    :class:`LauncherWindow` (no design - a subset built in launcher mode).
    Launcher mode is signalled by ``self._settings_launcher_mode`` being
    truthy; the design-only sections (Project/PcbDoc labels, stackup, the
    Re-run Solver / Reload Design actions) are skipped in that mode.
    """

    # --- Settings tab --------------------------------------------------------

    # Form-field schema: each entry is
    #   (attr_name, label, unit, getter_from_settings, default_text, tooltip)
    # The attr_name doubles as the QLineEdit's instance-attribute name on
    # the viewer (``self.settings_edit_<attr_name>``) and as a key in the
    # SolveSettings dataclass. ``getter_from_settings`` extracts the
    # current value from a SolveSettings instance, formatted for display.
    # ``default_text`` is the static "(default: …)" hint shown beside the
    # field so users always know the unmodified value.
    _SETTINGS_FIELDS: tuple[tuple[str, str, str, str], ...] = (
        # (key, label, unit, tooltip)
        ("temperature_c",
         "Board temperature",
         "°C",
         "Operating temperature of the copper. Drives the temperature-"
         "corrected sheet conductivity used by every layer in the FEM."),
        ("copper_resistivity_20c_microohm_cm",
         "Copper resistivity (at 20 °C)",
         "µΩ·cm",
         "Bulk copper resistivity at the 20 °C reference. Default 1.68067 "
         "µΩ·cm is a conductivity of 5.95 × 10⁷ S/m, the same copper a "
         "command line solve uses. Lower for rolled / ED copper, higher "
         "for thin plated foil."),
        ("copper_temp_coefficient_per_c",
         "Copper temperature coefficient α",
         "1/°C",
         "Linear temperature coefficient of resistivity. Default 0.00393 "
         "/°C is the standard value for annealed copper."),
        ("heat_transfer_w_per_m2k",
         "Board heat transfer coefficient",
         "W/(m²·K)",
         "Only used when 'Coupled electro-thermal solve' (Analysis > "
         "Electro-thermal) is ticked. How "
         "readily the board sheds heat to ambient, counting both faces. "
         "~20 is a bare board in still air; 50-100 with forced air or a "
         "chassis heatsink; lower for a conformally coated board in a "
         "sealed box. Lower values mean hotter copper and a larger IR "
         "drop."),
        ("plating_thickness_mm",
         "Via plating: through / PTH",
         "mm",
         "Barrel copper wall thickness of through vias and component "
         "plated holes. Default 0.025 mm is the IPC-6012 Class 3 minimum "
         "average (Class 2: 0.020 mm). Use the value your fabricator "
         "states; heavy-copper builds run 0.030-0.050 mm."),
        ("plating_blind_mm",
         "Via plating: blind",
         "mm",
         "Wall thickness of blind vias (one end on an outer layer, more "
         "than one dielectric deep or a drill over 0.15 mm). Default "
         "0.025 mm is IPC-6012 Class 3 (Class 2: 0.020 mm)."),
        ("plating_buried_mm",
         "Via plating: buried",
         "mm",
         "Wall thickness of buried vias (neither end on an outer layer), "
         "plated with their core before lamination. Default 0.015 mm is "
         "IPC-6012 Class 3 (Class 2: 0.013 mm)."),
        ("plating_microvia_mm",
         "Via plating: microvia",
         "mm",
         "Wall thickness of microvias: a blind or buried via over one "
         "dielectric with a drill of 0.15 mm or less (IPC-2226). Default "
         "0.012 mm is the IPC-6012 minimum average for Class 2 and 3."),
        ("coupling_resistance_ohm",
         "Multi-pin coupling resistance",
         "Ω",
         "Small star-topology resistor used to tie each pin of a multi-pin "
         "terminal back to its main NodeID. Should stay << any real trace "
         "resistance - change only if you know why."),
        ("fallback_via_resistance_ohm",
         "Fallback via resistance",
         "Ω",
         "Per-hop resistance assigned to vias whose drill geometry is "
         "missing or degenerate. Most boards never hit this fallback."),
        ("conductive_fill_resistivity_ohm_mm",
         "Conductive fill resistivity",
         "Ω·mm",
         "Bulk resistivity of IPC-4761 conductive via-fill (copper / silver "
         "paste). Default 5e-3 Ω·mm matches typical silver-loaded epoxy. "
         "Lower for pure electroplated-copper fills. Only used when Altium "
         "marks the via as filled AND the FILLING row's material classifies "
         "as conductive - non-conductive fills leave the resistance "
         "unchanged."),
        ("mesh_min_angle_deg",
         "Mesh minimum angle",
         "°",
         "Triangle quality constraint passed to the Triangle mesher (0-34 "
         "is safe; higher values can stall on tight features). Smaller "
         "values mesh faster but yield poorer-conditioned FEM matrices."),
        ("mesh_max_size_mm",
         "Mesh maximum edge size",
         "mm",
         "Cap on triangle edge length (and area). Smaller = denser mesh, "
         "slower solve, finer-resolution voltage maps. 0 disables the cap."),
    )

    # Display-only knobs (no re-solve needed; applied immediately).
    _SETTINGS_DISPLAY_FIELDS: tuple[tuple[str, str, str, str], ...] = (
        ("via_current_warn_a",
         "Via current warning level |I|",
         "A",
         "Vias whose worst-segment current is at or above this threshold "
         "are highlighted red in the Vias tab and contribute to the tab-title "
         "warning count."),
        ("display_percentile_high",
         "Heatmap colour-scale clip percentile",
         "%",
         "Default upper clamp for Current Density / Power Density modes. "
         "Set to e.g. 99 to suppress single-vertex FEM singularity spikes "
         "and let the rest of the board use the full colour scale."),
    )

    # Capacitor loop-inductance knobs (Capacitors tab; no re-solve -
    # applied by the group's "Re-run Capacitor Check" button). Keys map
    # 1:1 onto fypa.caploop.constants.CapLoopSettings fields.
    _SETTINGS_CAPLOOP_FIELDS: tuple[tuple[str, str, str, str], ...] = (
        ("escape_via_search_mm",
         "Escape-via search radius",
         "mm",
         "Radius around a capacitor pad searched for candidate same-net "
         "escape vias."),
        ("escape_via_max_dist_mm",
         "Escape-via cluster limit",
         "mm",
         "Vias beyond this distance don't join the local escape cluster; "
         "if nothing is closer, the single nearest via (within the search "
         "radius) is used and the cap is flagged long-escape."),
        ("escape_cluster_slack",
         "Escape-cluster slack factor",
         "×",
         "Cluster membership window as a multiple of the nearest "
         "candidate's distance - rejects stitching fields that fall inside "
         "the search radius."),
        ("tier1_r_far_default_mm",
         "Default spreading radius",
         "mm",
         "Closed-form spreading-term outer radius used when a capacitor "
         "has no target device."),
        ("fallback_via_loop_nh",
         "Fallback loop inductance",
         "nH",
         "Assigned when geometry is too degenerate for the closed forms "
         "(no escape via / no reference cavity). Shown with a ~ prefix."),
        ("long_escape_warn_mm",
         "Long-escape warning distance",
         "mm",
         "Pad-to-via escape runs longer than this raise the long-escape "
         "flag."),
        ("far_plane_warn_mm",
         "Far-plane warning depth",
         "mm",
         "Depth of dielectric between the outer copper and the nearest "
         "reference plane beyond which the far-plane flag is raised."),
        ("cap_l_warn_nh",
         "Loop inductance warning level",
         "nH",
         "Capacitors whose best-available loop inductance is at or above "
         "this are highlighted red and counted in the tab-title badge."),
        ("plane_antipad_clearance_mm",
         "Cavity anti-pad clearance",
         "mm",
         "Size of a part's port on the plane pair: the drill's radius plus "
         "this, at every via. The holes in the planes come from the design "
         "and are not changed by it."),
    )

    # How the Properties tab groups _SETTINGS_FIELDS. Board: what the real
    # board is. Analysis: how FYPA solves it (model knobs and mesh). The
    # conductive-fill resistivity is built with its mode picker instead.
    _BOARD_COPPER_FIELD_KEYS: frozenset[str] = frozenset({
        "copper_resistivity_20c_microohm_cm", "copper_temp_coefficient_per_c",
        "plating_thickness_mm", "plating_blind_mm", "plating_buried_mm",
        "plating_microvia_mm"})
    _THERMAL_FIELD_KEYS: frozenset[str] = frozenset(
        {"temperature_c", "heat_transfer_w_per_m2k"})
    _MODEL_FIELD_KEYS: frozenset[str] = frozenset(
        {"coupling_resistance_ohm", "fallback_via_resistance_ohm"})
    # Mesh fields: accuracy knobs, not physics - shown in their own group.
    _MESH_FIELD_KEYS: frozenset[str] = frozenset(
        {"mesh_min_angle_deg", "mesh_max_size_mm"})

    def _settings_page(self, inner: QWidget) -> QWidget:
        """Wrap a form page in the shared scroll area + group-box styling
        used by the Settings tab and the Properties tab's inputs pane."""
        t = _T()
        widget = QWidget(self.tabs)
        scroll = QScrollArea(widget)
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        scroll.setStyleSheet(
            f"QScrollArea {{ background-color: {t['bg']}; }}"
        )
        scroll.setWidget(inner)
        wrap_layout = QVBoxLayout(widget)
        wrap_layout.setContentsMargins(0, 0, 0, 0)
        wrap_layout.addWidget(scroll)
        widget.setStyleSheet(
            f"QWidget {{ background-color: {t['bg']}; color: {t['fg']}; }}"
            f"QGroupBox {{ border: 1px solid {t['border']}; border-radius: 4px;"
            f"            margin-top: 14px; padding: 12px;"
            f"            background-color: {t['bg']}; }}"
            f"QGroupBox::title {{ subcontrol-origin: margin; left: 12px;"
            f"                   padding: 0 6px; color: {t['fg_strong']};"
            f"                   font-weight: 600; }}"
            f"QLineEdit {{ background-color: {t['bg_input']}; color: {t['fg']};"
            f"            border: 1px solid {t['border']}; padding: 3px 6px;"
            f"            selection-background-color: {t['bg_selection']}; }}"
            f"QLineEdit:focus {{ border: 1px solid {t['accent']}; }}"
            # Out-of-date field outline / colour: the dynamic ``dirty``
            # property is toggled by _update_settings_field_styles when
            # the field diverges from / matches the current solve.
            f"QLineEdit[dirty=\"true\"] {{ border: 1px solid {t['warn_fg']}; }}"
            f"QLineEdit[dirty=\"true\"]:focus {{ border: 1px solid {t['warn_fg']}; }}"
            f"QCheckBox[dirty=\"true\"] {{ color: {t['warn_fg']}; }}"
            f"QComboBox[dirty=\"true\"] {{ border: 1px solid {t['warn_fg']}; }}"
        )
        return widget

    def _on_bridge_notice_toggled(self, checked: bool) -> None:
        save_show_bridge_notice(bool(checked))
        # Warnings <-> notes in the Design issues panel (viewer only).
        refresh = getattr(self, "_refresh_design_issues", None)
        if refresh is not None:
            refresh()

    def _secondary_button_qss(self) -> str:
        t = _T()
        return (
            f"QPushButton {{ background-color: {t['bg_hover']}; color: {t['fg']};"
            f"              border: 1px solid {t['border']}; padding: 6px 14px; }}"
            f"QPushButton:hover {{ background-color: {t['bg_hover_strong']}; }}"
            f"QPushButton:disabled {{ background-color: {t['bg_hover']}; color: {t['fg_hint']}; }}"
        )

    def _build_settings_tab(self) -> QWidget:
        """Build the Settings tab: preferences saved on this computer. Its
        Solver page holds the defaults a newly opened design starts with,
        the Run and copper sensitivity choices, performance and GPU, and
        the experimental options; the launcher opens on it.

        A design's own inputs (Board: physics, via fill, stackup; Analysis:
        solve quality, model, electro-thermal, mesh) live on the Properties
        tab - see :meth:`_build_design_inputs_widget`. In launcher mode
        (``self._settings_launcher_mode`` truthy, no design loaded) the
        Re-run Via Check button is left out."""
        launcher = bool(getattr(self, "_settings_launcher_mode", False))
        t = _T()
        inner = QWidget()
        outer = QVBoxLayout(inner)
        # PagedTab already supplies the platform's layout margin on every side.
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)
        tab = self._settings_pages = PagedTab()
        outer.addWidget(tab, 1)
        pages = {}
        names = [("appearance", "Appearance"), ("display", "Display"),
                 ("general", "General"), ("solver", "Solver"),
                 ("part", "Capacitor part number"), ("updates", "Updates"),
                 ("share", "Share settings")]
        if launcher:
            # Before a design is open, the defaults it will start from are
            # the first thing to choose.
            names.insert(0, names.pop(3))
        for key, title in names:
            pages[key] = tab.add_page(key, title)

        def add(key, box):
            # The page heading and scrolling body provide the title and inset.
            box.setTitle("")
            box.setStyleSheet("QGroupBox { border: none; margin: 0; padding: 0; }")
            box.layout().setContentsMargins(0, 0, 0, 0)
            pages[key].addWidget(box)

        def section(key, box):
            # A page holding several groups: each keeps its title as a
            # heading over the borderless group.
            heading = QLabel(box.title())
            heading.setStyleSheet(
                f"QLabel {{ color: {t['fg_strong']}; font-weight: 600; }}")
            if pages[key].count():
                pages[key].addSpacing(12)
            pages[key].addWidget(heading)
            add(key, box)

        intro = QLabel(
            "Saved on this computer. A design you open starts from the "
            "defaults below, then keeps its own values in <b>Properties</b> "
            "under <i>Analysis</i>. Run, copper sensitivity and performance "
            "settings apply from the next solve."
            if launcher else
            "Saved on this computer. A design you open starts from the "
            "defaults below, then keeps its own values: change this "
            'design\'s <a href="quality">solve quality and model</a> in '
            "<b>Properties</b> under <i>Analysis</i>. Run, copper sensitivity "
            "and performance settings apply from the next solve. To try "
            "changes without replacing the result, use <b>Scenarios</b> on "
            "the board.")
        intro.setWordWrap(True)
        if not launcher:
            intro.linkActivated.connect(self._show_solve_quality)
        intro.setStyleSheet(f"QLabel {{ color: {t['fg_label']}; }}")
        pages["solver"].addWidget(intro)
        section("solver", self._build_new_design_defaults_box())

        # ----- Share settings (export / import a settings file) -----
        add("share", self._build_settings_file_box())

        # ----- Updates (channel, automatic check) -----
        from fypa.viewer.update_ui import build_update_settings_box
        add("updates", build_update_settings_box(self))

        # ----- Appearance group -----
        add("appearance", self._build_appearance_settings_box())

        # ----- Display parameters group -----
        # Build a tiny ad-hoc object exposing the same attribute names as
        # the field schema so the same _make_settings_group helper works.
        class _DisplayValues:
            pass
        display_src = _DisplayValues()
        display_src.via_current_warn_a = self._via_current_warn_a
        display_src.display_percentile_high = self._display_percentile_high
        display_box = self._make_settings_group(
            "Display options",
            self._SETTINGS_DISPLAY_FIELDS,
            source=display_src,
            attr_prefix="settings_edit_",
        )
        # Markers always on top - a live, persisted preference (no re-solve).
        self._settings_markers_on_top_check = QCheckBox(
            "Markers always on top")
        self._settings_markers_on_top_check.setChecked(
            load_markers_always_on_top())
        self._settings_markers_on_top_check.setToolTip(
            "When checked (the default), source, sink, series and via "
            "markers paint over every layer, so a marker on a lower layer "
            "shows through the copper above it. When unchecked, the part of a "
            "marker that copper drawn above its layer covers is hidden, in "
            "2D and 3D; copper with some transparency shows the marker "
            "through it. Applies immediately; persists across launches."
        )
        self._settings_markers_on_top_check.toggled.connect(
            self._on_markers_on_top_toggled)
        display_box.layout().addRow(self._settings_markers_on_top_check)
        add("display", display_box)

        # ----- General options group -----
        # App-behaviour preferences, persisted immediately (not part of the
        # re-solve field schema).
        gen_box = QGroupBox("General options")
        gen_layout = QVBoxLayout(gen_box)
        self._settings_auto_solve_check = QCheckBox(
            "Solve automatically on Altium / KiCad / Allegro import")
        self._settings_auto_solve_check.setChecked(load_auto_solve_on_import())
        self._settings_auto_solve_check.setToolTip(
            "When checked, Open Design runs the FEM solver immediately on an Altium, "
            "KiCad or Allegro design "
            "(reusing the solve cache when possible). When unchecked, only "
            "design info is loaded - press Run in the viewer. Persists "
            "across launches."
        )
        self._settings_auto_solve_check.toggled.connect(
            lambda checked: save_auto_solve_on_import(bool(checked)))
        gen_layout.addWidget(self._settings_auto_solve_check)


        self._settings_bridge_notice_check = QCheckBox(
            "Count unannotated net bridges as design warnings")
        self._settings_bridge_notice_check.setChecked(load_show_bridge_notice())
        self._settings_bridge_notice_check.setToolTip(
            "When checked, the parts that join a solved rail to copper "
            "outside the solve are warnings in the Design issues panel. "
            "Unchecked, they are listed there as notes. The Bridges tab "
            "lists them either way. Persists across launches."
        )
        self._settings_bridge_notice_check.toggled.connect(
            self._on_bridge_notice_toggled)
        gen_layout.addWidget(self._settings_bridge_notice_check)

        self._settings_issues_popup_check = QCheckBox(
            "Show a pop-up message when a design has errors or warnings")
        self._settings_issues_popup_check.setChecked(load_show_issues_popup())
        self._settings_issues_popup_check.setToolTip(
            "When checked, a pop-up says how many errors and warnings a "
            "design has after a load, and after a solve that turned up new "
            "ones. Unchecked, the same message shows as a toast in the "
            "corner of the window, which goes away by itself. The Design "
            "issues panel lists them either way. Persists across launches."
        )
        self._settings_issues_popup_check.toggled.connect(
            lambda checked: save_show_issues_popup(bool(checked)))
        gen_layout.addWidget(self._settings_issues_popup_check)

        self._settings_setup_chooser_check = QCheckBox(
            "Show the setup chooser when a design has no sources or sinks")
        self._settings_setup_chooser_check.setChecked(load_show_setup_chooser())
        self._settings_setup_chooser_check.setToolTip(
            "When checked, loading a design with no PDN setup opens the "
            "chooser of ways to add sources and sinks. Design > Set up sources "
            "and sinks… opens it either way. Persists across launches."
        )
        self._settings_setup_chooser_check.toggled.connect(
            lambda checked: save_show_setup_chooser(bool(checked)))
        gen_layout.addWidget(self._settings_setup_chooser_check)

        self._settings_board_only_check = QCheckBox(
            "Warn when importing a board without its schematic")
        self._settings_board_only_check.setChecked(load_show_board_only_warning())
        self._settings_board_only_check.setToolTip(
            "When checked, FYPA first explains what is left out when it "
            "imports a board without its schematic: an Altium .PcbDoc it "
            "finds no .PrjPcb for (schematic PDN parameters, assembly "
            "variants), or a KiCad board with no .kicad_sch beside it. When "
            "FYPA does find an Altium board's .PrjPcb it always offers it, "
            "whatever this is set to. Persists across launches."
        )
        self._settings_board_only_check.toggled.connect(
            lambda checked: save_show_board_only_warning(bool(checked)))
        gen_layout.addWidget(self._settings_board_only_check)

        # No-current via opacity - fade level (3D) of via-barrel sections that
        # carry no current on the selected rail. Persisted immediately and
        # live-applied to an open viewer (no re-solve).
        self._settings_via_opacity_spin = QSpinBox()
        self._settings_via_opacity_spin.setRange(0, 100)
        self._settings_via_opacity_spin.setSuffix(" %")
        self._settings_via_opacity_spin.setValue(
            int(round(load_via_no_current_opacity() * 100)))
        self._settings_via_opacity_spin.setToolTip(
            "Opacity of via-barrel sections carrying no current on the "
            "selected rail - the 3D cylinder stub ends outside the via's "
            "current-carrying copper. 100% = fully solid; lower fades them so "
            "the current-carrying span stands out. 3D view only; persists "
            "across launches."
        )

        def _on_via_opacity_changed(pct: int) -> None:
            alpha = int(pct) / 100.0
            save_via_no_current_opacity(alpha)
            apply = getattr(self, "_apply_via_no_current_opacity", None)
            if callable(apply):
                apply(alpha)

        self._settings_via_opacity_spin.valueChanged.connect(
            _on_via_opacity_changed)

        via_op_row = QHBoxLayout()
        via_op_row.addWidget(QLabel("No-current via opacity"))
        via_op_row.addSpacing(8)
        via_op_row.addWidget(self._settings_via_opacity_spin)
        via_op_row.addStretch(1)
        gen_layout.addLayout(via_op_row)

        add("general", gen_box)

        # ----- Capacitor part number group -----
        add("part", self._build_part_number_keys_box())

        # ----- Run and copper sensitivity group -----
        section("solver", self._build_run_sensitivity_box())

        # ----- Performance group -----
        # Tunables previously reachable only via env vars. Persisted and applied
        # (to os.environ + pdnsolver) immediately; they affect the NEXT solve /
        # load, not the current result - no re-solve needed to persist them.
        perf_box = QGroupBox("Performance and GPU")
        perf_form = QFormLayout(perf_box)

        # Display label per backend; the stored value stays the bare backend
        # id (kept in item data) so ``save_fuse_backend`` still sees "clipper".
        _fuse_labels = {"clipper": "clipper (recommended)", "shapely": "shapely"}
        self._settings_fuse_combo = QComboBox()
        for _fb in _FUSE_BACKENDS_UI:
            self._settings_fuse_combo.addItem(_fuse_labels.get(_fb, _fb), _fb)
        _cur_fb = load_fuse_backend()
        self._settings_fuse_combo.setCurrentIndex(
            _FUSE_BACKENDS_UI.index(_cur_fb) if _cur_fb in _FUSE_BACKENDS_UI
            else 0)
        self._settings_fuse_combo.setToolTip(
            "Geometry-fusion backend used when building copper polygons.\n"
            "• clipper - Clipper2, the fast default (recommended).\n"
            "• shapely - the legacy GEOS path (slower; reference)."
        )
        self._fit_combo_width(self._settings_fuse_combo)

        self._settings_mesh_workers_spin = QSpinBox()
        self._settings_mesh_workers_spin.setRange(1, max(1, os.cpu_count() or 1))
        self._settings_mesh_workers_spin.setValue(load_mesh_max_workers())
        self._settings_mesh_workers_spin.setToolTip(
            "Number of worker processes used for meshing. Higher can be faster "
            "on many-core machines but adds memory + spawn overhead; the "
            "default is a physical-core estimate."
        )
        self._fit_field_width(self._settings_mesh_workers_spin)

        self._settings_minres_spin = QSpinBox()
        self._settings_minres_spin.setRange(10, 3600)
        self._settings_minres_spin.setSingleStep(30)
        self._settings_minres_spin.setSuffix(" s")
        self._settings_minres_spin.setValue(load_minres_budget_s())
        self._settings_minres_spin.setToolTip(
            "Wall-clock budget for the iterative fallback solver (only reached "
            "when the direct solve can't be used). On timeout the best iterate "
            "so far is kept. Raise this for very large boards."
        )
        self._fit_field_width(self._settings_minres_spin)

        # Connect AFTER setting initial values so seeding them doesn't fire a
        # spurious save/apply.
        def _on_fuse_changed(_idx: int) -> None:
            save_fuse_backend(self._settings_fuse_combo.currentData())
            _apply_performance_prefs()

        def _on_workers_changed(val: int) -> None:
            save_mesh_max_workers(int(val))
            _apply_performance_prefs()

        def _on_minres_changed(val: int) -> None:
            save_minres_budget_s(int(val))
            _apply_performance_prefs()

        self._settings_fuse_combo.currentIndexChanged.connect(_on_fuse_changed)
        self._settings_mesh_workers_spin.valueChanged.connect(_on_workers_changed)
        self._settings_minres_spin.valueChanged.connect(_on_minres_changed)

        perf_form.addRow("Fusion backend", self._settings_fuse_combo)
        perf_form.addRow("Mesh worker processes", self._settings_mesh_workers_spin)
        perf_form.addRow("Iterative-solver timeout", self._settings_minres_spin)
        perf_form.addRow("Solve self-check", self._build_self_check_combo())
        section("solver", perf_box)

        # ----- Experimental group -----
        # Settings here are persisted immediately (not part of the re-solve
        # field schema) and take effect on the NEXT solve.
        exp_box = QGroupBox("Experimental")
        exp_layout = QVBoxLayout(exp_box)
        self._settings_subprocess_check = QCheckBox("Run solve in a subprocess")
        self._settings_subprocess_check.setChecked(load_solve_in_subprocess())
        self._settings_subprocess_check.setToolTip(
            "Run the mesh + solve in a separate process, so Cancel becomes a "
            "clean kill of that process (no risk of a stuck solve leaving the "
            "app locked). Trade-off: a fresh process per solve does not reuse "
            "the warm mesh / factorisation caches, so repeated re-solves are "
            "slower. Applies to the next solve; persists across launches. "
            "Off by default."
        )
        self._settings_subprocess_check.toggled.connect(
            lambda checked: save_solve_in_subprocess(bool(checked)))
        exp_layout.addWidget(self._settings_subprocess_check)
        from fypa.viewer.cuda_settings import CudaSettings
        self._settings_cuda = CudaSettings(self._settings_subprocess_check)
        perf_form.addRow(self._settings_cuda)
        exp_layout.addLayout(self._build_result_dir_row())
        section("solver", exp_box)

        # ----- Status line + reset -----
        self._prefs_status_label = _SettingsStatus()
        self._prefs_status_label.setWordWrap(True)
        self._prefs_status_label.setStyleSheet(
            f"QLabel {{ color: {t['accent']}; padding: 4px 0; }}"
        )
        margins = tab.layout().contentsMargins()
        self._prefs_status_label.setContentsMargins(margins.left(), 0, margins.right(), 0)
        outer.addWidget(self._prefs_status_label)
        if launcher:
            # No Properties tab in the launcher: status messages land here.
            self._settings_status_label = self._prefs_status_label

        button_row = QHBoxLayout()
        reset_btn = QPushButton("Reset display options")
        reset_btn.setToolTip(
            "Restore the Display options above to their built-in defaults.")
        reset_btn.setStyleSheet(self._secondary_button_qss())
        reset_btn.clicked.connect(self._on_display_settings_reset)
        button_row.addWidget(reset_btn)
        button_row.addStretch(1)
        pages["display"].addLayout(button_row)
        for layout in pages.values():
            layout.addStretch(1)
        def summary(*_):
            tab.set_status({
                "appearance": current_theme_mode().title() + " · " + current_colour_scheme().title(),
                "general": "Auto solve" if self._settings_auto_solve_check.isChecked() else "Manual",
                "part": str(len(load_part_number_keys() or [])) + " keys" if load_part_number_keys() else "Default keys",
                "display": "Markers on top" if self._settings_markers_on_top_check.isChecked() else "Depth tested",
                "solver": str(self._default_quality_combo.currentData()).title(),
                "share":"Import or export",
            })
        for check in (self._settings_auto_solve_check, self._settings_markers_on_top_check):
            check.toggled.connect(summary)
        self._default_quality_combo.currentIndexChanged.connect(summary)
        summary()
        tab.show_page(getattr(self, "_settings_page_key", names[0][0]))
        tab.pages.currentRowChanged.connect(
            lambda i: setattr(self, "_settings_page_key", names[i][0]) if i >= 0 else None)
        return inner

    # --- Defaults for new designs -------------------------------------------------

    @staticmethod
    def _quality_label(key: str) -> str:
        return "Draft (approximate)" if key == "draft" else key.title()

    def _build_new_design_defaults_box(self) -> QGroupBox:
        """Settings > Solver > Defaults for new designs: the solve quality,
        electro-thermal and adaptive SMPS choices a design starts with when
        it is opened. Saved at once. An open design keeps its own values
        (Properties > Analysis), which its result records, so changing a
        default never changes a result already on screen."""
        t = _T()
        box = QGroupBox("Defaults for new designs")
        form = QFormLayout(box)
        combo = self._default_quality_combo = QComboBox()
        combo.setAccessibleName("Default solve quality")
        for key in QUALITY_NOTES:
            combo.addItem(self._quality_label(key), key)
        combo.setCurrentIndex(combo.findData(prefs.load_default_solve_quality()))
        combo.setToolTip(
            "The solve quality a design starts with when you open it. Change "
            "an open design's quality in Properties under Analysis.")
        self._fit_combo_width(combo)
        form.addRow("Solve quality", combo)
        note = self._default_quality_note = QLabel(
            QUALITY_NOTES[combo.currentData()])
        note.setWordWrap(True)
        note.setStyleSheet(f"QLabel {{ color: {t['fg_label']}; }}")
        form.addRow(note)
        combo.currentIndexChanged.connect(self._on_default_quality_changed)

        et = self._settings_default_electrothermal_check = QCheckBox(
            "Coupled electro-thermal solve (self-heating)")
        et.setChecked(prefs.load_default_electrothermal())
        et.setToolTip(
            "Whether a design starts with the coupled electro-thermal solve "
            "on when you open it. Its heat transfer coefficient is a board "
            "property, set in Properties under Board > Thermal. Off by "
            "default.")
        et.toggled.connect(self._on_default_electrothermal_toggled)
        form.addRow(et)

        ag = self._settings_default_adaptive_gain_check = QCheckBox(
            "Adaptive SMPS gain")
        ag.setChecked(load_adaptive_regulator_gain())
        ag.setToolTip(
            "Whether a design starts with adaptive SMPS gain on when you open "
            "it. It applies only to a REGULATOR with PDN_REGULATOR_TYPE=SMPS "
            "and no PDN_GAIN. Off by default.")
        ag.toggled.connect(
            lambda checked: prefs.save_adaptive_regulator_gain(bool(checked)))
        form.addRow(ag)
        return box

    def _on_default_quality_changed(self, _idx: int = 0) -> None:
        quality = self._default_quality_combo.currentData()
        prefs.save_default_solve_quality(quality)
        self._default_quality_note.setText(QUALITY_NOTES[quality])
        if getattr(self, "_settings_launcher_mode", False):
            # No design yet: the launcher's settings are the next import's.
            self._solve_settings.quality = quality

    def _on_default_electrothermal_toggled(self, checked: bool) -> None:
        prefs.save_default_electrothermal(bool(checked))
        if getattr(self, "_settings_launcher_mode", False):
            self._solve_settings.electrothermal = bool(checked)

    # --- Run and copper sensitivity -----------------------------------------------

    def _build_run_sensitivity_box(self) -> QGroupBox:
        """Settings > Solver > Run and copper sensitivity: the Run chooser, and how
        much copper-sensitivity work (the Fixes tab's Copper ROI) a solve
        does. Persisted at once; they act from the next solve."""
        from fypa.viewer import prefs

        box = QGroupBox("Run and copper sensitivity")
        form = QFormLayout(box)

        def _check(attr: str, text: str, on: bool, tip: str, save) -> QCheckBox:
            chk = QCheckBox(text)
            chk.setChecked(on)
            chk.setToolTip(plain(tip))

            def _toggled(checked: bool) -> None:
                save(bool(checked))
                _apply_performance_prefs()
                self._sync_sensitivity_controls()
            chk.toggled.connect(_toggled)
            setattr(self, attr, chk)
            form.addRow(chk)
            return chk

        _check(
            "_settings_run_ask_check",
            "Choose which loads to solve when Run is pressed",
            prefs.load_run_ask_loads(),
            "When checked, Run (and F5) first lists the design's loads by "
            "rail. Untick a load to leave it out of that run: it draws no "
            "current, and a rail left with no load is left out too, so the "
            "mesh and the solve shrink. Untick a regulator's Output copper "
            "to solve it as a fixed load on its input instead, leaving its "
            "output rail unmeshed; Supply rails only does that for every "
            "regulator. The Copper ROI column picks which loads get a "
            "copper-sensitivity field. Select all / Select none are there; "
            "with nothing ticked nothing runs. Unchecked, Run "
            "solves every load at once, as before. Persists across launches.",
            prefs.save_run_ask_loads)
        _check(
            "_settings_sens_enabled_check",
            "Compute copper sensitivity (Fixes tab, Copper ROI)",
            prefs.load_sensitivity_enabled(),
            "One extra solve per load (or per rail, below) ranks where more "
            "copper would raise that load's voltage the most: the Fixes tab "
            "and the Copper ROI map. On a large board with hundreds of loads "
            "it is most of the solve time and most of the result's size. "
            "Unchecked, the solve skips it and the Fixes tab has nothing to "
            "rank. Applies to the next solve; persists across launches.",
            prefs.save_sensitivity_enabled)
        _check(
            "_settings_sens_per_rail_check",
            "One field per rail instead of per load",
            prefs.load_sensitivity_per_rail(),
            "Unchecked (as before): each load gets its own field - where "
            "copper helps that load. Checked: the loads on one rail (the "
            "net a load's + pin is on) share one field - where copper helps "
            "the rail's loads together, weighted by their current. Far "
            "fewer solves on a board with many loads per rail; the Fixes "
            "tab then shows the rail's field for each of its loads.",
            prefs.save_sensitivity_per_rail)
        _check(
            "_settings_sens_share_check",
            "Share fields between loads on the same pads",
            prefs.load_sensitivity_share(),
            "Loads whose terminals land on the same pads (channels of one "
            "part, say) have exactly the same field: solve it once and give "
            "it to each of them. Exact - unchecking it only repeats the "
            "same solves. On by default.",
            prefs.save_sensitivity_share)
        _check(
            "_settings_sens_trim_check",
            "Keep fields only where they vary",
            prefs.load_sensitivity_trim(),
            "A load's field is flat on copper its current never reaches "
            "(other rails), and the Copper ROI there is zero. Checked, only "
            "that copper's constant is kept, which can shrink the result "
            "several times on a board with many rails. Unchecked keeps every "
            "vertex of every field, as before. On by default.",
            prefs.save_sensitivity_trim)

        self._settings_sens_batch_spin = QSpinBox()
        self._settings_sens_batch_spin.setRange(1, prefs.SENS_BATCH_MAX)
        self._settings_sens_batch_spin.setValue(prefs.load_sensitivity_batch())
        self._settings_sens_batch_spin.setToolTip(
            "Copper-sensitivity systems solved together in one pass over the "
            "factorised matrix. Larger is faster, but each one takes "
            "2 × 8 bytes per unknown: 64 on a 12-million-unknown board is "
            "about 12 GB. Default 16. Applies to the next solve; persists "
            "across launches (not shared in a settings file: it depends on "
            "this computer's memory).")
        self._fit_field_width(self._settings_sens_batch_spin)

        def _on_batch(val: int) -> None:
            prefs.save_sensitivity_batch(int(val))
            _apply_performance_prefs()
        self._settings_sens_batch_spin.valueChanged.connect(_on_batch)
        form.addRow("Systems solved together", self._settings_sens_batch_spin)
        self._sync_sensitivity_controls()
        return box

    def _sync_sensitivity_controls(self) -> None:
        """Grey the copper-sensitivity details while it is off."""
        on_box = getattr(self, "_settings_sens_enabled_check", None)
        on = on_box is None or on_box.isChecked()
        for name in ("_settings_sens_per_rail_check",
                     "_settings_sens_share_check",
                     "_settings_sens_trim_check",
                     "_settings_sens_batch_spin"):
            w = getattr(self, name, None)
            if w is not None:
                w.setEnabled(on)
        # The Run button's click and tooltip follow the chooser setting.
        refresh = getattr(self, "_refresh_solve_button", None)
        if callable(refresh):
            refresh()

    # Settings > Solver > Solve self-check: (stored value, label).
    _SELF_CHECK_CHOICES = (
        ("always", "Every solve"),
        ("normal", "Skip value-only re-solves (default)"),
        ("off", "Off"),
    )

    def _build_self_check_combo(self) -> QComboBox:
        """Settings > Solver > Performance: when the solve self-check runs
        (fypa.selfcheck). Saved at once; acts from the next solve, in this
        process and in a solve subprocess."""
        from fypa import selfcheck

        combo = self._settings_self_check_combo = QComboBox()
        combo.setAccessibleName("Solve self-check")
        for key, label in self._SELF_CHECK_CHOICES:
            combo.addItem(label, key)
        combo.setCurrentIndex(max(0, combo.findData(prefs.load_self_check_mode())))
        tip = (
            "After a solve, the self-check confirms that current and power "
            "balance at every vertex, load, via and series part and over the "
            "whole board. It takes 0.3 to 0.5 s per million mesh triangles, "
            "a little more on a board with many thousands of vias: 3 to 19 % of a "
            "first solve on the boards measured, but up to 2.4 times the "
            "solve itself on a value-only re-solve.\n"
            "- Every solve: run it after every solve.\n"
            "- Skip value-only re-solves (default): run it after every solve "
            "that meshes - a design's first solve, or one with new copper, "
            "vias or mesh size - and skip it when a solve reuses the previous "
            "mesh and only values change (a scenario, a load-scale case, a "
            "Re-run after changing a current, voltage or resistance).\n"
            "- Off: never run it.\n"
            "A skipped check is not a pass: the report says \"Skipped\" and "
            "why, and has no self-check figures for that solve. Applies to "
            "the next solve; persists across launches.")
        if selfcheck.legacy_off():
            combo.setEnabled(False)
            tip += (f"\n\n{selfcheck.LEGACY_ENV}=0 is set in the environment, "
                    "so the check is off in this session whatever is chosen "
                    "here.")
        combo.setToolTip(plain(tip))
        self._fit_combo_width(combo)

        def _on_changed(_idx: int) -> None:
            prefs.save_self_check_mode(combo.currentData())
            _apply_performance_prefs()

        combo.currentIndexChanged.connect(_on_changed)
        return combo

    def _build_result_dir_row(self) -> QHBoxLayout:
        """Settings > Experimental: where a subprocess solve leaves its
        result for the window to read (fypa.solve_subprocess)."""
        from fypa.solve_subprocess import default_result_root
        from fypa.viewer import prefs

        row = QHBoxLayout()
        row.addWidget(QLabel("Solve result folder"))
        row.addSpacing(8)
        combo = QComboBox()
        combo.addItem("FYPA's own folder (recommended)", "app")
        combo.addItem("System temp folder", "temp")
        combo.addItem("Another folder…", "custom")
        idx = combo.findData(prefs.load_result_dir_mode())
        combo.setCurrentIndex(max(0, idx))
        path_label = QLabel()
        path_label.setStyleSheet(f"QLabel {{ color: {_T()['fg_label']}; }}")
        combo.setToolTip(
            plain("Where a solve run in a subprocess writes its result for this "
            "window to read back. FYPA's own folder (" + default_result_root()
            + ") is the default: temp-file cleaners can empty the system "
            "temp folder during a long solve, which loses the result. If "
            "the folder can't be written the result goes to the other one. "
            "Applies to the next solve; persists across launches."))
        self._fit_combo_width(combo)
        self._settings_result_dir_combo = combo

        def _show() -> None:
            mode = combo.currentData()
            if mode == "custom":
                path_label.setText(plain(prefs.load_result_dir_custom() or "(none)"))
            elif mode == "temp":
                import tempfile
                path_label.setText(plain(tempfile.gettempdir()))
            else:
                path_label.setText(plain(default_result_root()))

        def _on_mode(_i: int) -> None:
            mode = combo.currentData()
            if mode == "custom":
                from PySide6.QtWidgets import QFileDialog
                start = prefs.load_result_dir_custom() or default_result_root()
                chosen = QFileDialog.getExistingDirectory(
                    self, "Solve result folder", start)
                if not chosen:
                    with QSignalBlocker(combo):
                        combo.setCurrentIndex(
                            max(0, combo.findData(prefs.load_result_dir_mode())))
                    _show()
                    return
                prefs.save_result_dir_custom(chosen)
            prefs.save_result_dir_mode(mode)
            _apply_performance_prefs()
            _show()

        combo.currentIndexChanged.connect(_on_mode)
        _show()
        row.addWidget(combo)
        row.addSpacing(8)
        row.addWidget(path_label, 1)
        return row

    # --- Share settings: Export Settings / Import Settings ---------------------

    def _build_settings_file_box(self) -> QGroupBox:
        """Export Settings / Import Settings, to use the same preferences on
        another computer or across a team (also on the File menu). What is
        shared is :data:`fypa.viewer.settings_file.SETTINGS`."""
        t = _T()
        box = QGroupBox("Share settings")
        lay = QVBoxLayout(box)
        note = QLabel(
            "Save these preferences to a file, or read them from one, to use "
            "the same settings on another computer or across a team: theme "
            "and mode, view options, notices, capacitor part number names, "
            "table export, Topology view options and the solve choices. Not "
            "recent projects, the update channel or the settings tuned to this computer (mesh "
            "workers, solver timeout, high-quality zoom). You see what an "
            "import changes before it does.")
        note.setWordWrap(True)
        note.setStyleSheet(f"QLabel {{ color: {t['fg_label']}; }}")
        lay.addWidget(note)
        row = QHBoxLayout()
        export_btn = QPushButton("Export Settings…")
        export_btn.setToolTip(
            "Save FYPA's settings to a file, to use them on another computer "
            "or share them with a team.")
        export_btn.setStyleSheet(self._secondary_button_qss())
        export_btn.clicked.connect(self._on_export_settings)
        row.addWidget(export_btn)
        import_btn = QPushButton("Import Settings…")
        import_btn.setToolTip(
            "Read FYPA's settings from a file made by Export Settings; you "
            "see what changes first.")
        import_btn.setStyleSheet(self._secondary_button_qss())
        import_btn.clicked.connect(self._on_import_settings)
        row.addWidget(import_btn)
        row.addStretch(1)
        lay.addLayout(row)
        return box

    def _add_settings_file_actions(self, menu) -> None:
        """File > Export Settings… / Import Settings… (the launcher's File
        menu and the viewer's)."""
        from PySide6.QtGui import QAction
        act = QAction("Exp&ort Settings…", self)
        act.setStatusTip(
            "Save FYPA's settings to a file, to use them on another computer "
            "or share them with a team.")
        act.triggered.connect(self._on_export_settings)
        menu.addAction(act)
        act = QAction("I&mport Settings…", self)
        act.setStatusTip(
            "Read FYPA's settings from a file made by Export Settings; you "
            "see what changes first.")
        act.triggered.connect(self._on_import_settings)
        menu.addAction(act)

    def _settings_start_dir(self) -> str:
        start = getattr(self, "_menu_start_dir", None)
        return start() if callable(start) else ""

    def _on_export_settings(self) -> None:
        from fypa.viewer.settings_file_dialog import export_settings_interactive
        path = export_settings_interactive(self, self._settings_start_dir())
        if path is not None:
            self._show_prefs_message(f"Settings exported to {path}.")
            logging.getLogger(__name__).info("Settings exported to %s", path)

    def _on_import_settings(self) -> None:
        from fypa.viewer.settings_file_dialog import import_settings_interactive
        done = import_settings_interactive(self, self._settings_start_dir())
        if done is None:
            return
        self._after_settings_import(done)

    def _after_settings_import(self, done: list[str]) -> None:
        """Show the imported settings in this window and say what was done
        (and which ones wait for the next solve or import)."""
        from fypa.viewer.settings_file import later_note
        theme_changed = self.apply_saved_prefs()
        msg = f"Imported {len(done)} setting(s)."
        later = later_note(done)
        if later:
            msg += " " + later
        logging.getLogger(__name__).info(
            "Imported %d setting(s): %s", len(done), ", ".join(done))
        if theme_changed:
            # The theme change rebuilds the tabs on the next tick (see
            # _on_theme_combo_changed): write the message to the new ones.
            QTimer.singleShot(0, lambda: self._show_prefs_message(msg))
        else:
            self._show_prefs_message(msg)

    def _show_prefs_message(self, text: str) -> None:
        """Put ``text`` on the Settings tab's status line, and on the
        viewer's status toast. The launcher has no status bar, so its
        Settings tab is brought forward instead."""
        label = getattr(self, "_prefs_status_label", None)
        if label is not None:
            try:
                label.setText(
                    f"<span style='color:{_T()['accent']};'>{_esc(text)}</span>")
            except RuntimeError:  # the tab was rebuilt under us
                pass
        if getattr(self, "_settings_launcher_mode", False):
            tabs = getattr(self, "tabs", None)
            if tabs is not None:
                for i in range(tabs.count()):
                    if tabs.tabText(i) == "Settings":
                        tabs.setCurrentIndex(i)
                        break
        else:
            self.statusBar().showMessage(text, 8000)

    def apply_saved_prefs(self) -> bool:
        """Show the saved preferences again after they changed underneath
        (Import Settings). Each control is set through its own handler, so
        the board view, Topology diagram and Design issues panel follow as
        they do when the user clicks it; a control already showing the
        saved value is left alone. Returns whether the theme changed (its
        refresh rebuilds the tabs on the next tick)."""
        from fypa.viewer import prefs
        from fypa.viewer.product_mode import stored_mode
        from fypa.viewer.theme import load_saved_theme_mode

        def _check(name: str, on: bool) -> None:
            box = getattr(self, name, None)
            if box is not None and box.isChecked() != on:
                box.setChecked(on)        # toggled -> its handler saves + applies

        # View options.
        self._set_markers_always_on_top(prefs.load_markers_always_on_top())
        set_origin = getattr(self, "_set_show_board_origin", None)
        if callable(set_origin) and getattr(self, "_gl_viewer", None) is not None:
            set_origin(prefs.load_show_board_origin())
        _check("relief_axis_box", prefs.load_show_relief_axis())
        spin = getattr(self, "_settings_via_opacity_spin", None)
        if spin is not None:
            pct = int(round(prefs.load_via_no_current_opacity() * 100))
            if spin.value() != pct:
                spin.setValue(pct)        # valueChanged -> saves + applies to the 3D vias

        # General options and notices.
        _check("_settings_auto_solve_check", prefs.load_auto_solve_on_import())
        _check("_settings_bridge_notice_check", prefs.load_show_bridge_notice())
        _check("_settings_issues_popup_check", prefs.load_show_issues_popup())
        _check("_settings_setup_chooser_check", prefs.load_show_setup_chooser())
        _check("_settings_board_only_check", prefs.load_show_board_only_warning())

        # Capacitor part-number names: drop the cached capacitor rows too.
        editor = getattr(self, "_settings_pn_keys_editor", None)
        keys = prefs.load_part_number_keys()
        if editor is not None and editor.items() != keys:
            editor.set_items(keys)        # quiet: no ``changed``, so no re-save
            invalidate = getattr(self, "_invalidate_caps_cache", None)
            if callable(invalidate):
                invalidate(repopulate=False, heavy=True)
                sync = getattr(self, "_sync_capmodels_page", None)
                if callable(sync):
                    sync()

        # Topology diagram's View options (built with the Topology tab).
        for name, on in (
                ("_topology_cascade_act", prefs.load_topology_cascade()),
                ("_topology_bridges_act", prefs.load_topology_show_bridges()),
                ("_topology_add_act", prefs.load_topology_show_add_handles()),
                ("_topology_gauges_act", prefs.load_topology_show_gauges()),
                ("_topology_gauge_text_act", prefs.load_topology_gauge_style() == "text"),
                ("_topology_port_v_act", prefs.load_topology_port_voltages())):
            _check(name, on)

        # Defaults for new designs (an open design keeps its own values).
        combo = getattr(self, "_default_quality_combo", None)
        if combo is not None:
            idx = combo.findData(prefs.load_default_solve_quality())
            if idx >= 0 and idx != combo.currentIndex():
                combo.setCurrentIndex(idx)
        _check("_settings_default_electrothermal_check",
               prefs.load_default_electrothermal())
        _check("_settings_default_adaptive_gain_check",
               prefs.load_adaptive_regulator_gain())

        # Solve and performance choices (they act from the next solve).
        _check("_settings_subprocess_check", prefs.load_solve_in_subprocess())
        if hasattr(self, "_settings_cuda"):
            self._settings_cuda.refresh()
        _check("_settings_run_ask_check", prefs.load_run_ask_loads())
        _check("_settings_sens_enabled_check", prefs.load_sensitivity_enabled())
        _check("_settings_sens_per_rail_check",
               prefs.load_sensitivity_per_rail())
        _check("_settings_sens_share_check", prefs.load_sensitivity_share())
        _check("_settings_sens_trim_check", prefs.load_sensitivity_trim())
        combo = getattr(self, "_settings_fuse_combo", None)
        if combo is not None:
            idx = combo.findData(prefs.load_fuse_backend())
            if idx >= 0 and idx != combo.currentIndex():
                combo.setCurrentIndex(idx)
        combo = getattr(self, "_settings_self_check_combo", None)
        if combo is not None:
            idx = combo.findData(prefs.load_self_check_mode())
            if idx >= 0 and idx != combo.currentIndex():
                combo.setCurrentIndex(idx)

        # Product mode: the viewer's menu-bar chip and tabs follow; the
        # launcher's mode cards are redrawn with its Home tab.
        mode = stored_mode()
        if callable(getattr(self, "_set_product_mode", None)):
            if mode != self._product_mode():
                self._set_product_mode(mode)
        else:
            refresh_home = getattr(self, "_refresh_home_tab", None)
            if callable(refresh_home):
                refresh_home()

        # Theme last: its refresh rebuilds the tabs, from the values above.
        theme = load_saved_theme_mode()
        combo = getattr(self, "_theme_combo", None)
        scheme = prefs.load_colour_scheme()
        if hasattr(self, "_scheme_combo"):
            with QSignalBlocker(self._scheme_combo):
                self._scheme_combo.setCurrentIndex(self._scheme_combo.findData(scheme))
            self._toolbar_labels.setChecked(prefs.view_option("captions"))
            self._view_3d_hint.setChecked(prefs.view_option("view_3d_hint", True))
            for key, box in self._appearance_choices.items():
                box.setCurrentIndex(max(0, box.findData(prefs.view_option(key, ""))))
        if combo is None or (theme == current_theme_mode() and scheme == current_colour_scheme()):
            return False
        idx = combo.findData(theme)
        if idx < 0:
            return False
        with QSignalBlocker(combo):
            combo.setCurrentIndex(idx)
        self._on_theme_combo_changed(idx)
        return True

    # --- Capacitor part-number parameter names --------------------------------

    def _build_part_number_keys_box(self) -> QGroupBox:
        """Which component parameters a capacitor's manufacturer part number
        is read from, in priority order. Persisted immediately; the capacitor
        rows are rebuilt (on the next caps run) with the new list."""
        from fypa.caploop.identify import DEFAULT_PART_NUMBER_KEYS
        from fypa.viewer.string_list_editor import StringListEditor

        t = _T()
        box = QGroupBox("Capacitor part number")
        lay = QVBoxLayout(box)
        note = QLabel(
            "Component parameters the part number is read from. Case "
            "insensitive, first match wins.")
        note.setWordWrap(True)
        note.setStyleSheet(f"QLabel {{ color: {t['fg_label']}; }}")
        lay.addWidget(note)
        editor = StringListEditor(
            load_part_number_keys(), defaults=DEFAULT_PART_NUMBER_KEYS,
            placeholder="Parameter name, e.g. Part Name", parent=box)
        editor.list.setMinimumHeight(150)
        editor.list.setMaximumHeight(220)
        for b in (editor.add_btn, editor.reset_btn):
            if b is not None:
                b.setStyleSheet(self._secondary_button_qss())
        editor.changed.connect(self._on_part_number_keys_changed)
        self._settings_pn_keys_editor = editor
        lay.addWidget(editor, 0, Qt.AlignLeft)
        return box

    def _on_part_number_keys_changed(self, keys: list) -> None:
        from fypa.caploop.identify import DEFAULT_PART_NUMBER_KEYS
        # Back on the defaults: forget the saved list so a later change to
        # the built-in list reaches this user too.
        save_part_number_keys(
            None if list(keys) == list(DEFAULT_PART_NUMBER_KEYS) else keys)
        # Part numbers are read when the capacitors are identified: drop the
        # cached rows so the next caps run re-reads them (none in the launcher).
        invalidate = getattr(self, "_invalidate_caps_cache", None)
        if callable(invalidate):
            invalidate(repopulate=False, heavy=True)
            sync = getattr(self, "_sync_capmodels_page", None)
            if callable(sync):
                sync()

    # --- Assembly variant picker ------------------------------------------------

    def _build_variant_picker(self) -> QGroupBox:
        """Which Altium assembly variant the design loads. Its Not Fitted
        parts are left open - never bridged or merged - and its alternate
        parts' values replace the base ones. Saved in the project; applied
        on the next Solve (it acts while the design is read, so the
        design reloads)."""
        t = _T()
        box = QGroupBox("Assembly variant")
        form = QFormLayout(box)
        self.variant_combo = QComboBox()
        self.variant_combo.setToolTip(
            "The assembly variant to analyse (Altium, or KiCad 10 design "
            "variants). 'Altium default' uses "
            "whichever variant was last selected in Altium (the project's "
            "CurrentVariant); a KiCad design records no selection, so "
            "'KiCad default' is the base design. Not Fitted parts are left "
            "open - a 0 Ω link "
            "or option strap that isn't fitted never joins two nets. "
            "Applied on the next Solve.")
        self.variant_combo.activated.connect(self._on_variant_chosen)
        form.addRow("Variant:", self.variant_combo)
        self.variant_status_label = QLabel("")
        self.variant_status_label.setWordWrap(True)
        self.variant_status_label.setStyleSheet(f"QLabel {{ color: {t['fg']}; }}")
        form.addRow(self.variant_status_label)
        self._refresh_variant_picker()
        return box

    def _refresh_variant_picker(self) -> None:
        """Fill the picker from the loaded metadata and the project's
        request. Called on build and whenever new metadata arrives."""
        combo = getattr(self, "variant_combo", None)
        if combo is None:
            return
        from fypa.viewer import variant_ui as V

        var = V.loaded_variant(self.metadata)
        request = V.requested_variant(getattr(self, "_project", None), self.metadata)
        combo.blockSignals(True)
        try:
            combo.clear()
            for label, data in V.combo_entries(var):
                combo.addItem(label, data)
            want = V.request_to_data(request)
            idx = combo.findData(want)
            if idx < 0 and want not in (V.FOLLOW_ALTIUM, ""):
                # A saved name the project no longer defines: show it, so the
                # user can see why the load fell back.
                combo.addItem(f"{want} (not in project)", want)
                idx = combo.count() - 1
            combo.setCurrentIndex(max(idx, 0))
        finally:
            combo.blockSignals(False)
        combo.setEnabled(var is not None)
        self.variant_status_label.setText(
            V.picker_status_html(var, request, _T()))

    def _on_variant_chosen(self, index: int) -> None:
        from fypa.viewer import variant_ui as V

        request = V.data_to_request(self.variant_combo.itemData(index))
        project = self._ensure_project()
        if getattr(project, "variant", None) == request:
            return
        project.variant = request
        self._mark_project_dirty()
        self._refresh_variant_picker()
        refresh = getattr(self, "_refresh_bridges_variant_banner", None)
        if refresh is not None:
            refresh()

    def _build_design_inputs_widget(self) -> QWidget:
        """The Properties tab's editable half: every input that changes the
        solve result for THIS design, in two sections, plus Re-run Solver /
        Reload Design / Reset:

        * *Board* - what the real board is: assembly variant, copper and via
          plating, the thermal environment, conductive via fill, stackup.
        * *Analysis* - how FYPA solves it: solve quality, model options,
          electro-thermal coupling and adaptive SMPS gain, mesh. A newly
          opened design starts from Settings > Solver > Defaults for new
          designs; from then on these are the design's own, and its result
          records them.

        The capacitor loop-inductance knobs are on the Capacitors tab.

        Editing a field does NOT immediately re-solve; the field is outlined
        as out of date and the Run button appears. Widget attribute
        names are unchanged from when these lived on the Settings tab, so
        the shared reset / dirty / gather code finds them as before."""
        t = _T()
        inner = QWidget()
        outer = QVBoxLayout(inner)
        outer.setContentsMargins(16, 16, 16, 16)
        outer.setSpacing(12)

        heading = QLabel("Base properties")
        heading.setStyleSheet(
            f"QLabel {{ color: {t['fg_strong']}; font-size: 15px;"
            f" font-weight: 600; }}")
        outer.addWidget(heading)
        intro = QLabel(
            "The base result is solved with these. Change a value, then "
            "press <b>Re-run Solver</b> (or Run). To try alternatives "
            "without changing the base, use the <b>Scenarios</b> button on "
            "the board."
        )
        intro.setWordWrap(True)
        intro.setStyleSheet(f"QLabel {{ color: {t['fg_label']}; }}")
        outer.addWidget(intro)

        def section_heading(title: str, note: str) -> None:
            head = QLabel(title)
            head.setStyleSheet(
                f"QLabel {{ color: {t['fg_strong']}; font-size: 14px;"
                f" font-weight: 600; padding: 8px 0 2px 0;"
                f" border-bottom: 1px solid {t['border']}; }}")
            outer.addWidget(head)
            text = QLabel(note)
            text.setWordWrap(True)
            text.setStyleSheet(f"QLabel {{ color: {t['fg_label']}; }}")
            outer.addWidget(text)

        def fields(keys) -> tuple:
            return tuple(f for f in self._SETTINGS_FIELDS if f[0] in keys)

        prjpcb = ""
        pcbdoc = ""
        if self.metadata:
            prjpcb = str(self.metadata.get("prjpcb_path") or "")
            pcbdoc = str(self.metadata.get("pcbdoc_path") or "")
        for caption, value in (("Project:", prjpcb), ("PcbDoc:", pcbdoc)):
            lbl = QLabel(
                f"<span style='color:{t['fg_dim']};'>{caption}</span> "
                f"<code style='color:{t['code']};'>"
                f"{_esc(value) or '(not in metadata)'}</code>"
            )
            lbl.setStyleSheet(f"QLabel {{ color: {t['fg']}; }}")
            lbl.setTextInteractionFlags(Qt.TextSelectableByMouse)
            lbl.setWordWrap(True)
            outer.addWidget(lbl)

        # ================= Board: what the real board is =================
        section_heading(
            "Board",
            "What the real board is. Set these to match your fabrication "
            "and operating conditions.")

        # ----- Assembly variant (Altium) -----
        outer.addWidget(self._build_variant_picker())

        # ----- Copper and via plating -----
        outer.addWidget(self._make_settings_group(
            "Copper and via plating",
            fields(self._BOARD_COPPER_FIELD_KEYS),
            source=self._solve_settings,
            attr_prefix="settings_edit_",
        ))

        # ----- Thermal environment -----
        # The board's operating temperature and how readily it sheds heat.
        # The heat transfer coefficient is used only by the electro-thermal
        # solve (Analysis below), which greys it while off.
        outer.addWidget(self._make_settings_group(
            "Thermal",
            fields(self._THERMAL_FIELD_KEYS),
            source=self._solve_settings,
            attr_prefix="settings_edit_",
        ))

        # ----- Conductive via fill group -----
        outer.addWidget(self._build_conductive_fill_box())

        # ----- Stackup copper-thickness group -----
        outer.addWidget(self._build_stackup_settings_box())

        # ================= Analysis: how FYPA solves it =================
        section_heading(
            "Analysis",
            "How FYPA solves this design. A design you open starts from "
            "<i>Settings &gt; Solver &gt; Defaults for new designs</i>; "
            "changes here apply to this design only.")
        outer.addWidget(self._build_quality_box())

        # ----- Model options -----
        model_box = self._make_settings_group(
            "Model",
            fields(self._MODEL_FIELD_KEYS),
            source=self._solve_settings,
            attr_prefix="settings_edit_",
        )
        self._settings_area_weighted_check = QCheckBox(
            "Weight multi-pin coupling by pad area")
        self._settings_area_weighted_check.setChecked(
            bool(getattr(
                self._solve_settings, "area_weighted_pin_coupling", False)))
        self._settings_area_weighted_check.setToolTip(
            "Scale each multi-pin star coupling resistor inversely with that "
            "pin's pad area (R ∝ 1/A), so larger pads - including QFN thermal "
            "pads on GND - take a larger share of supply and return current "
            "when copper access is similar. Off = equal R per pin (default)."
        )
        self._settings_area_weighted_check.toggled.connect(
            self._on_settings_field_changed)
        # Adaptive SMPS regulator-gain iteration. Same attribute name +
        # handler as before, so the solve-time reads and resolve-enable logic
        # are unchanged. Enabled only for designs with an auto-gain SMPS
        # regulator; _refresh_solve_stale_overlay keeps the enabled state in
        # sync as the design changes. The design's own choice: its result
        # records it, and a design opened without one starts from the
        # Settings > Solver default.
        self._adaptive_gain_check = QCheckBox("Adaptive SMPS gain")
        _ag_on = self._design_adaptive_gain(getattr(self, "metadata", None))
        self._adaptive_gain_check.setChecked(
            load_adaptive_regulator_gain() if _ag_on is None else _ag_on)
        _ag_has_smps = _viewer_has_adaptive_smps(
            getattr(self, "metadata", None),
            getattr(self, "_loaded_project", None),
        )
        self._adaptive_gain_check.setEnabled(_ag_has_smps)
        self._adaptive_gain_check.setToolTip(
            "When checked, re-solve iterates SMPS regulator gain using the "
            "solved input voltage (includes SERIES and copper IR drop). LDO "
            "regulators are unaffected. Adds extra solve time."
            if _ag_has_smps else
            "Requires a REGULATOR with PDN_REGULATOR_TYPE=SMPS and no PDN_GAIN "
            "(auto-gain). LDO regulators and manual PDN_GAIN are not iterated."
        )
        self._adaptive_gain_check.toggled.connect(self._on_adaptive_gain_toggled)
        _model_layout = model_box.layout()
        if _model_layout is not None:
            _model_layout.addRow(self._settings_area_weighted_check)
            _model_layout.addRow(self._adaptive_gain_check)
        outer.addWidget(model_box)

        # ----- Electro-thermal coupling -----
        thermal_box = QGroupBox("Electro-thermal")
        thermal_form = QFormLayout(thermal_box)
        # Coupled electro-thermal solve. Off by default: with it off the
        # solve is bit-identical to an isothermal run, so every existing
        # result is reproduced exactly.
        self._settings_electrothermal_check = QCheckBox(
            "Coupled electro-thermal solve (self-heating)")
        self._settings_electrothermal_check.setChecked(
            bool(getattr(self._solve_settings, "electrothermal", False)))
        self._settings_electrothermal_check.setToolTip(
            "Iterate self-heating: copper that dissipates power gets hotter, "
            "so more resistive, so it drops more and heats further. Copper "
            "rises ~0.39 %/K, so a heavily loaded rail can read 10-20 % "
            "optimistic without this.\n\n"
            "Heat leaves the board through both faces at the 'Board heat "
            "transfer coefficient' (Board > Thermal); with 'Spread heat "
            "across the board' it first spreads through every net's copper, "
            "the laminate and the vias. Costs one extra factorisation per "
            "iteration (typically 3-8).\n\n"
            "Off = isothermal at the board temperature (the default)."
        )
        self._settings_electrothermal_check.toggled.connect(
            self._on_settings_field_changed)
        self._settings_electrothermal_check.toggled.connect(
            self._on_electrothermal_toggled)
        # Lateral heat spreading (the layered board thermal model) - only
        # meaningful with the coupled solve, so greyed without it.
        self._settings_thermal_spreading_check = QCheckBox(
            "Spread heat across the board")
        self._settings_thermal_spreading_check.setChecked(
            bool(getattr(self._solve_settings, "thermal_spreading", True)))
        self._settings_thermal_spreading_check.setToolTip(
            "Model the board's heat flow: every net's copper on every layer "
            "spreads heat sideways, the laminate and plated vias carry it "
            "between layers, and the two outer faces shed it. A hot neck "
            "then warms its surroundings and a pour acts as a heatsink, as "
            "on the real board. Regulator conversion loss, series parts and "
            "via barrels heat the board too.\n\n"
            "Off = each piece of copper sheds its own heat on the spot (no "
            "spreading): an upper bound on small hot features."
        )
        self._settings_thermal_spreading_check.toggled.connect(
            self._on_settings_field_changed)
        thermal_form.addRow(self._settings_electrothermal_check)
        thermal_form.addRow(self._settings_thermal_spreading_check)
        outer.addWidget(thermal_box)
        self._apply_electrothermal_enabled()

        # ----- Mesh (collapsed): accuracy, mostly set by Solve quality -----
        mesh_box = self._make_settings_group(
            "Standard mesh settings and geometry precision",
            fields(self._MESH_FIELD_KEYS),
            source=self._solve_settings,
            attr_prefix="settings_edit_",
        )
        self._settings_adaptive_check = QCheckBox(
            "Adaptive (variable-density) mesh")
        self._settings_adaptive_check.setChecked(
            bool(getattr(self._solve_settings, "adaptive_mesh", False)))
        self._settings_adaptive_check.setToolTip(
            "Variable-density meshing - a faster approximation. Fine near "
            "pins, vias and copper edges; coarser elsewhere, which slightly "
            "reduces accuracy on current-carrying copper away from "
            "terminals. Best for boards with large low-current pours; "
            "little benefit on densely via-stitched planes. "
            "Off = uniform mesh (most accurate - the default)."
        )
        self._settings_adaptive_check.toggled.connect(
            self._on_settings_field_changed)
        self._settings_micro_scale_check = QCheckBox(
            "Micro-scale geometry (thin films)")
        self._settings_micro_scale_check.setChecked(
            bool(getattr(self._solve_settings, "micro_scale", False)))
        self._settings_micro_scale_check.setToolTip(
            "For copper (or a resistive film) only a few microns wide, such "
            "as an on-chip heater. Copper snaps to a 0.1 µm grid instead of "
            "1 µm, and each source or sink pad ties together only the copper "
            "within 0.1 µm of it instead of 5 µm. At the PCB defaults a "
            "3.8 µm strip meshes as 4 µm and each terminal shorts 5 µm of "
            "it. Draw such geometry on a 0.1 µm grid. Off for PCBs (the "
            "default): the coarser grid absorbs more float noise."
        )
        self._settings_micro_scale_check.toggled.connect(
            self._on_settings_field_changed)
        _mesh_layout = mesh_box.layout()
        if _mesh_layout is not None:
            _mesh_layout.addRow(self._settings_adaptive_check)
            _mesh_layout.addRow(self._settings_micro_scale_check)
        self._sync_solve_quality()
        mesh_section, _mesh_header = self._make_collapsible_section(
            "Mesh settings", mesh_box, expanded=False)
        outer.addWidget(mesh_section)

        # ----- Status line + buttons -----
        self._settings_status_label = QLabel("")
        self._settings_status_label.setWordWrap(True)
        self._settings_status_label.setStyleSheet(
            f"QLabel {{ color: {t['accent']}; padding: 4px 0; }}"
        )
        outer.addWidget(self._settings_status_label)

        button_row = QHBoxLayout()
        self._settings_rerun_btn = QPushButton("Re-run Solver")
        self._settings_rerun_btn.setToolTip(
            "Re-solve the current project with the inputs above. "
            "Updates the heatmap in this window when the solve finishes."
        )
        self._settings_rerun_btn.setStyleSheet(
            f"QPushButton {{ background-color: {t['accent_btn']}; color: {t['fg_strong']};"
            f"              border: 1px solid {t['accent_btn_hov']}; padding: 6px 14px;"
            f"              font-weight: 600; }}"
            f"QPushButton:hover {{ background-color: {t['accent_btn_hov']}; }}"
            f"QPushButton:disabled {{ background-color: {t['bg_hover']}; color: {t['fg_hint']}; }}"
        )
        self._settings_rerun_btn.clicked.connect(self._on_rerun_solver)
        button_row.addWidget(self._settings_rerun_btn)

        self._settings_reload_design_btn = QPushButton("Reload Design")
        self._settings_reload_design_btn.setToolTip(
            "Read the Altium / KiCad / Allegro design from disk again (geometry + "
            "annotations, ignoring the design-info cache), then solve with "
            "the same setup and the current inputs. Use this after editing "
            "the design. Also File > Reload Design (Ctrl+R)."
        )
        self._settings_reload_design_btn.setStyleSheet(
            self._secondary_button_qss())
        self._settings_reload_design_btn.clicked.connect(
            lambda _checked=False: self._on_reload_design_info())
        button_row.addWidget(self._settings_reload_design_btn)

        reset_btn = QPushButton("Reset to defaults")
        reset_btn.setToolTip(
            "Restore every input above to its built-in default value "
            "(does NOT re-solve - press Re-run Solver to commit)."
        )
        reset_btn.setStyleSheet(self._secondary_button_qss())
        reset_btn.clicked.connect(self._on_settings_reset)
        button_row.addWidget(reset_btn)
        button_row.addStretch(1)
        outer.addLayout(button_row)
        outer.addStretch(1)
        return self._settings_page(inner)

    def _on_markers_on_top_toggled(self, checked: bool) -> None:
        """Settings tab: persist + live-apply "Markers always on top"."""
        self._set_markers_always_on_top(bool(checked))

    def _set_markers_always_on_top(self, on: bool) -> None:
        """Persist + live-apply "Markers always on top" and keep both of its
        controls in step - the Settings checkbox and the View menu item."""
        on = bool(on)
        save_markers_always_on_top(on)
        gl = getattr(self, "_gl_viewer", None)
        if gl is not None:
            gl.set_markers_always_on_top(on)
        check = getattr(self, "_settings_markers_on_top_check", None)
        if check is not None and check.isChecked() != on:
            check.blockSignals(True)
            check.setChecked(on)
            check.blockSignals(False)
        refresh = getattr(self, "_refresh_view_menu_labels", None)
        if refresh is not None:
            refresh()

    def _on_display_settings_reset(self) -> None:
        """Settings tab: restore the Display options to their defaults."""
        display_defaults = {
            "via_current_warn_a": _VIA_CURRENT_WARN_A,
            "display_percentile_high": _DISPLAY_PERCENTILE_HIGH,
        }
        for key, *_ in self._SETTINGS_DISPLAY_FIELDS:
            edit = getattr(self, f"settings_edit_{key}", None)
            if edit is not None:
                edit.setText(self._fmt_settings_value(display_defaults[key]))
        on_top = getattr(self, "_settings_markers_on_top_check", None)
        if on_top is not None:
            on_top.setChecked(True)    # toggled → saves + applies
        label = getattr(self, "_prefs_status_label", None)
        if label is not None and not getattr(
                self, "_settings_launcher_mode", False):
            label.setText(
                f"<span style='color:{_T()['accent']};'>Display options "
                "reset - they apply on the next Re-run Solver (or Re-run Via "
                "Check for the via warning level).</span>"
            )

    @staticmethod
    def _fit_field_width(widget: QWidget, margin: float = 0.1) -> None:
        """Cap a Settings-tab field to its content width (+ ~``margin``)
        rather than letting the QFormLayout stretch it the full panel width.

        A full-width combo/spin box is an easy accidental target while
        scrolling the Settings tab - a stray wheel tick lands on it and
        silently changes the value. Sizing to content keeps the hit area
        small. Populate/configure the widget (items, range, suffix) before
        calling this - the width comes from its ``sizeHint``."""
        width = int(widget.sizeHint().width() * (1.0 + margin))
        widget.setMaximumWidth(width)
        # Maximum (not Expanding) so the form layout can't grow it past the
        # hint; it may still shrink on a very narrow window.
        widget.setSizePolicy(QSizePolicy.Maximum, QSizePolicy.Fixed)

    @classmethod
    def _fit_combo_width(cls, combo: QComboBox, margin: float = 0.1) -> None:
        """As ``_fit_field_width`` but first makes the combo size to its
        widest item (``AdjustToContents``) instead of a fixed default."""
        combo.setSizeAdjustPolicy(QComboBox.AdjustToContents)
        cls._fit_field_width(combo, margin)

    def _make_settings_group(
        self, title: str,
        fields: tuple[tuple[str, str, str, str], ...],
        source: object,
        attr_prefix: str,
        skip_keys: frozenset[str] | set[str] | None = None,
    ) -> QGroupBox:
        """Build a QGroupBox containing one labelled QLineEdit per field
        in ``fields``. The current value is pulled from ``source`` via
        ``getattr``; default-value hints come from a fresh SolveSettings.

        ``skip_keys`` lets a caller omit specific fields from this box (so
        they can be rebuilt elsewhere) while keeping them in the shared
        ``_SETTINGS_FIELDS`` schema that reset / dirty / gather iterate."""
        from fypa.altium.loader import SolveSettings as _SolveSettings
        from dataclasses import fields as _dc_fields
        defaults = _SolveSettings()
        # The display-only fields aren't in SolveSettings - fall back to
        # the module-level constants for their default-value hint. The
        # caploop fields likewise hint from their own dataclass defaults.
        from fypa.caploop.constants import CapLoopSettings as _CapLoopSettings
        import dataclasses as _dc
        display_defaults = {
            "via_current_warn_a": _VIA_CURRENT_WARN_A,
            "display_percentile_high": _DISPLAY_PERCENTILE_HIGH,
            **_dc.asdict(_CapLoopSettings()),
        }
        defaults_attrs = {f.name for f in _dc_fields(defaults)}

        box = QGroupBox(title)
        form = QFormLayout(box)
        form.setLabelAlignment(Qt.AlignRight | Qt.AlignVCenter)
        form.setFormAlignment(Qt.AlignLeft | Qt.AlignTop)
        form.setHorizontalSpacing(12)
        form.setVerticalSpacing(8)

        for key, label, unit, tooltip in fields:
            if skip_keys and key in skip_keys:
                continue
            current = getattr(source, key, None)
            if current is None:
                continue
            default_val = (
                getattr(defaults, key) if key in defaults_attrs
                else display_defaults.get(key)
            )

            edit = QLineEdit(self._fmt_settings_value(current))
            edit.setValidator(_numeric_validator(self))
            edit.setMinimumWidth(110)
            edit.setMaximumWidth(160)
            edit.setToolTip(plain(tooltip))
            setattr(self, f"{attr_prefix}{key}", edit)
            edit.textChanged.connect(self._on_settings_field_changed)

            _t = _T()
            row = QHBoxLayout()
            row.setSpacing(6)
            row.addWidget(edit)
            unit_lbl = QLabel(unit)
            unit_lbl.setStyleSheet(f"QLabel {{ color: {_t['fg_muted']}; }}")
            row.addWidget(unit_lbl)
            row.addSpacing(8)
            hint = QLabel(f"<span style='color:{_t['fg_hint']};'>"
                          f"(default: {self._fmt_settings_value(default_val)})</span>"
                          if default_val is not None else "")
            row.addWidget(hint)
            if key == "via_current_warn_a" and not getattr(
                    self, "_settings_launcher_mode", False):
                # In-place re-check button: applies the new threshold to
                # the Vias tab without a full re-solve. Hidden until the
                # field diverges from the currently-applied level. Omitted in
                # launcher mode - it re-checks a loaded design's Vias tab, and
                # its handlers live on the viewer, not the mixin.
                row.addSpacing(12)
                btn = QPushButton("Re-run Via Check")
                btn.setToolTip(
                    "Re-check vias against the new warning level (no "
                    "re-solve). Refreshes the Vias tab title, summary, "
                    "and warning highlights in place."
                )
                btn.setStyleSheet(
                    f"QPushButton {{ background-color: {_t['accent_btn']};"
                    f"              color: {_t['fg_strong']};"
                    f"              border: 1px solid {_t['accent_btn_hov']};"
                    f"              padding: 3px 10px; font-weight: 600; }}"
                    f"QPushButton:hover {{ background-color: {_t['accent_btn_hov']}; }}"
                )
                btn.clicked.connect(self._on_rerun_via_check)
                btn.setVisible(False)
                self._settings_rerun_via_check_btn = btn
                row.addWidget(btn)
                edit.textChanged.connect(
                    lambda _t=None: self._update_via_check_btn_visibility()
                )
            row.addStretch(1)
            row_widget = QWidget()
            row_widget.setLayout(row)

            label_widget = QLabel(label)
            label_widget.setToolTip(plain(tooltip))
            label_widget.setStyleSheet(f"QLabel {{ color: {_t['fg']}; }}")
            form.addRow(label_widget, row_widget)

        return box

    # Fill-material presets for the Conductive via fill picker. Each entry is
    # (label, resistivity_ohm_mm | None, tooltip). ``None`` marks the Custom
    # entry, which leaves the resistivity field free for manual entry. Values
    # are bulk resistivities converted to Ω·mm (1 Ω·cm = 10 Ω·mm):
    #   silver-loaded epoxy paste ~5e-4 Ω·cm, copper-loaded paste ~5e-3 Ω·cm,
    #   solid electroplated copper ~ bulk Cu (1.68 µΩ·cm).
    _FILL_MATERIAL_PRESETS: tuple[tuple[str, float | None, str], ...] = (
        ("Silver-filled epoxy paste", 5.0e-3,
         "Silver-loaded thermoset paste - the most common IPC-4761 "
         "conductive via fill (~5×10⁻⁴ Ω·cm bulk resistivity)."),
        ("Copper-filled paste / epoxy", 5.0e-2,
         "Copper-loaded paste/epoxy fill (~5×10⁻³ Ω·cm) - cheaper than "
         "silver but ~10× more resistive."),
        ("Solid electroplated copper", 1.7e-5,
         "Type-VII copper-filled via - the centre void is closed with "
         "electroplated copper, approaching bulk copper resistivity "
         "(~1.7×10⁻⁶ Ω·cm). The lowest-resistance fill."),
        ("Custom (enter value)", None,
         "Enter the fill resistivity directly in the field below - e.g. "
         "from the fab's via-fill paste data sheet."),
    )

    def _build_conductive_fill_box(self) -> QGroupBox:
        """Build the "Conductive via fill" group: an Auto/All/None override
        mode, a fill-material preset picker, and the fill-resistivity field.

        The resistivity QLineEdit is built here (instead of in the generic
        solve box) but keeps its ``settings_edit_conductive_fill_resistivity_
        ohm_mm`` attribute name, so the shared reset / dirty / gather loops
        - which walk ``_SETTINGS_FIELDS`` and resolve widgets by attribute -
        still pick it up unchanged."""
        fill_fields = tuple(
            f for f in self._SETTINGS_FIELDS
            if f[0] == "conductive_fill_resistivity_ohm_mm"
        )
        box = self._make_settings_group(
            "Conductive via fill",
            fill_fields,
            source=self._solve_settings,
            attr_prefix="settings_edit_",
        )
        form = box.layout()   # QFormLayout: row 0 is the resistivity field
        t = _T()

        # ----- Mode combo (Auto / force All / force None) -----
        self._fill_mode_combo = QComboBox()
        self._fill_mode_combo.addItem("Auto (from the design's IPC-4761 data)", "auto")
        self._fill_mode_combo.addItem("Force: treat all vias as filled", "all")
        self._fill_mode_combo.addItem("Force: treat no vias as filled", "none")
        self._fill_mode_combo.setToolTip(
            "Whether a via's centre is modelled as a conductive fill-rod in "
            "parallel with the plated barrel wall (lowering its resistance).\n"
            "• Auto - decide per via from the design's IPC-4761 FILLING "
            "material string (the default).\n"
            "• Force all - treat every coupled via/through-hole as filled "
            "(use the fab's fill spec when the design has no IPC-4761 data - "
            "KiCad records that a via is filled, not with what).\n"
            "• Force none - ignore any fill; the plated wall is the only path."
        )
        cur_mode = getattr(self._solve_settings, "conductive_fill_mode", "auto")
        idx = self._fill_mode_combo.findData(cur_mode)
        if idx >= 0:
            self._fill_mode_combo.setCurrentIndex(idx)
        self._fit_combo_width(self._fill_mode_combo)
        self._fill_mode_combo.currentIndexChanged.connect(
            self._on_fill_mode_changed)
        self._fill_mode_combo.currentIndexChanged.connect(
            self._on_settings_field_changed)
        mode_label = QLabel("Fill mode")
        mode_label.setStyleSheet(f"QLabel {{ color: {t['fg']}; }}")

        # ----- Material preset combo -----
        self._fill_material_combo = QComboBox()
        for label, _rho, tip in self._FILL_MATERIAL_PRESETS:
            self._fill_material_combo.addItem(label)
            self._fill_material_combo.setItemData(
                self._fill_material_combo.count() - 1, tip, Qt.ToolTipRole)
        self._fill_material_combo.setToolTip(
            "Pick a fill material to populate the resistivity field below "
            "with a typical value, or choose Custom to type your own."
        )
        self._fit_combo_width(self._fill_material_combo)
        self._fill_material_combo.currentIndexChanged.connect(
            self._on_fill_material_changed)
        mat_label = QLabel("Fill material")
        mat_label.setStyleSheet(f"QLabel {{ color: {t['fg']}; }}")

        # Insert mode (row 0) and material (row 1) above the resistivity row.
        form.insertRow(0, mode_label, self._fill_mode_combo)
        form.insertRow(1, mat_label, self._fill_material_combo)

        # Initialise the material combo from the current resistivity, and
        # keep the two in sync when the user edits the resistivity directly.
        edit = getattr(self, "settings_edit_conductive_fill_resistivity_ohm_mm",
                       None)
        if edit is not None:
            edit.textChanged.connect(self._sync_material_combo_from_resistivity)
        self._sync_material_combo_from_resistivity()
        self._apply_fill_mode_enabled()
        return box

    def _apply_fill_mode_enabled(self) -> None:
        """Grey out the material + resistivity controls when the mode is
        "Force none" (no fill, so the value is irrelevant)."""
        mode = self._fill_mode_combo.currentData()
        enabled = mode != "none"
        self._fill_material_combo.setEnabled(enabled)
        edit = getattr(self, "settings_edit_conductive_fill_resistivity_ohm_mm",
                       None)
        if edit is not None:
            edit.setEnabled(enabled)

    def _on_fill_mode_changed(self, _idx: int) -> None:
        self._apply_fill_mode_enabled()

    def _on_fill_material_changed(self, idx: int) -> None:
        """Material picker → write the preset resistivity into the field.
        The Custom entry (resistivity None) leaves the field untouched."""
        if idx < 0 or idx >= len(self._FILL_MATERIAL_PRESETS):
            return
        _label, rho, _tip = self._FILL_MATERIAL_PRESETS[idx]
        if rho is None:
            return
        edit = getattr(self, "settings_edit_conductive_fill_resistivity_ohm_mm",
                       None)
        if edit is None:
            return
        new_text = self._fmt_settings_value(rho)
        if edit.text().strip() != new_text:
            # Guard against the textChanged → _sync → material-combo loop:
            # setText fires _sync, which would re-select this same preset.
            edit.setText(new_text)

    def _sync_material_combo_from_resistivity(self, *_args) -> None:
        """Resistivity field → select the matching material preset, or fall
        back to Custom when the value matches none of them."""
        combo = getattr(self, "_fill_material_combo", None)
        edit = getattr(self, "settings_edit_conductive_fill_resistivity_ohm_mm",
                       None)
        if combo is None or edit is None:
            return
        try:
            val = self._parse_settings_value(edit.text())
        except ValueError:
            return
        target = len(self._FILL_MATERIAL_PRESETS) - 1   # Custom by default
        for i, (_label, rho, _tip) in enumerate(self._FILL_MATERIAL_PRESETS):
            if rho is not None and abs(val - rho) <= abs(rho) * 1e-6:
                target = i
                break
        if combo.currentIndex() != target:
            combo.blockSignals(True)
            combo.setCurrentIndex(target)
            combo.blockSignals(False)

    def _build_appearance_settings_box(self) -> QGroupBox:
        """Theme picker (Dark / Light). The choice is persisted via
        :func:`save_theme_mode` and applied to the running QApplication
        immediately - the viewer window is rebuilt so the inline-styled
        widgets (layer list, tables, side panel) pick up the new colours.
        """
        t = _T()
        box = QGroupBox()
        form = QFormLayout(box)
        form.setLabelAlignment(Qt.AlignLeft | Qt.AlignVCenter)

        self._theme_combo = QComboBox()
        self._theme_combo.addItem("Dark", "dark")
        self._theme_combo.addItem("Light", "light")
        current_mode = current_theme_mode()
        for i in range(self._theme_combo.count()):
            if self._theme_combo.itemData(i) == current_mode:
                self._theme_combo.setCurrentIndex(i)
                break
        self._theme_combo.setToolTip(
            "Switch the viewer colour theme. Dark is the default and "
            "matches the rest of the tooling; Light is friendlier in "
            "bright rooms. The choice is remembered for the next launch."
        )
        self._theme_combo.currentIndexChanged.connect(self._on_theme_combo_changed)

        label_widget = QLabel("Theme")
        label_widget.setStyleSheet(f"QLabel {{ color: {t['fg']}; }}")
        form.addRow(label_widget, self._theme_combo)
        self._scheme_combo = QComboBox()
        for scheme in ("original", "blue"):
            self._scheme_combo.addItem(scheme.title(), scheme)
        self._scheme_combo.setCurrentIndex(self._scheme_combo.findData(current_colour_scheme()))
        self._scheme_combo.currentIndexChanged.connect(self._on_theme_combo_changed)
        form.addRow("Colour scheme", self._scheme_combo)
        self._toolbar_labels = QCheckBox("Show toolbar captions")
        self._toolbar_labels.setChecked(prefs.view_option("captions"))
        self._toolbar_labels.toggled.connect(lambda on: self._view_pref("captions", on))
        form.addRow("Canvas", self._toolbar_labels)
        self._view_3d_hint = QCheckBox("Show the 3D view controls hint")
        self._view_3d_hint.setChecked(prefs.view_option("view_3d_hint", True))
        self._view_3d_hint.setToolTip(
            "When checked, the 3D view shows a small box in the bottom-right "
            "corner of the canvas with its mouse and key controls. Applies "
            "immediately; persists across launches.")
        self._view_3d_hint.toggled.connect(
            lambda on: self._view_pref("view_3d_hint", bool(on)))
        form.addRow("3D view", self._view_3d_hint)
        from fypa.viewer.realistic import MASK_COLOURS, FINISHES, SILK_COLOURS
        self._appearance_choices = {}
        for key, title, choices in (("mask", "Solder mask", MASK_COLOURS),
                                    ("finish", "Surface finish", FINISHES),
                                    ("silk", "Silkscreen", SILK_COLOURS)):
            picker = QComboBox()
            for value, label, _colour in choices:
                picker.addItem(label, value)
            picker.setCurrentIndex(max(0, picker.findData(prefs.view_option(key, ""))))
            picker.currentIndexChanged.connect(
                lambda i, name=key, widget=picker: self._view_pref(name, widget.itemData(i)))
            form.addRow(title, picker)
            self._appearance_choices[key] = picker

        # High-quality zoom (supersampling / SSAA). When on, the heatmap
        # canvas renders oversized and downsamples, so thin copper and
        # outlines stay visible when zoomed far out instead of breaking
        # up or vanishing. Costs GPU memory + fill while a viewer is open,
        # hence a toggle; defaults on. Applied to the live canvas right
        # here (the GL viewer already exists by the time this tab builds)
        # so the setting takes effect without waiting for the next launch.
        self._ssaa_check = QCheckBox("High-quality zoom (supersampling)")
        self._ssaa_check.setChecked(load_supersampling_enabled())
        self._ssaa_check.setToolTip(
            "Render the heatmap canvas oversized and downsample it so thin "
            "copper and outlines stay visible when zoomed far out, instead "
            "of breaking up or vanishing. Uses more GPU memory while a "
            "viewer window is open. The choice is remembered for the next "
            "launch."
        )
        self._ssaa_check.toggled.connect(self._on_ssaa_toggled)
        if self._gl_viewer is not None:
            self._gl_viewer.set_supersampling(self._ssaa_check.isChecked())
        ssaa_label = QLabel("High-quality zoom")
        ssaa_label.setStyleSheet(f"QLabel {{ color: {t['fg']}; }}")
        form.addRow(ssaa_label, self._ssaa_check)

        self._theme_status_label = QLabel(
            "The theme and colour scheme apply immediately. Board colours are independent."
        )
        self._theme_status_label.setWordWrap(True)
        form.addRow(QLabel(""), self._theme_status_label)
        return box

    def _on_ssaa_toggled(self, checked: bool) -> None:
        """Persist and apply the High-quality-zoom (supersampling) toggle.
        Takes effect on the live canvas immediately - no relaunch."""
        save_supersampling_enabled(bool(checked))
        if self._gl_viewer is not None:
            self._gl_viewer.set_supersampling(bool(checked))

    def _view_pref(self, key, value):
        prefs.save_view_option(key, value)
        for window in top_level_widgets():
            if getattr(window, "_canvas", None) is not None:
                window._canvas.sync()
                window._gl_viewer.update()
            position_tag = getattr(window, "_position_view_mode_tag", None)
            if callable(position_tag):
                position_tag()

    def _on_theme_combo_changed(self, _idx: int) -> None:
        """Handle the user picking a different theme from the combobox.

        Persists the choice and updates the QApplication-level palette
        and base stylesheet immediately. The heavy widget refresh (re-
        styling the side panel + rebuilding the non-heatmap tabs) is
        deferred to the next event-loop tick so we're not destroying
        our own QComboBox in the middle of its currentIndexChanged
        emission. The Board tab's OpenGL viewer can't be rebuilt
        safely - its context tear-down kills the process - so we re-
        style the side-panel widgets in place instead and leave the
        canvas alone.
        """
        mode = self._theme_combo.currentData()
        if not isinstance(mode, str) or mode not in _THEME_PRESETS:
            return
        scheme = self._scheme_combo.currentData()
        if mode == current_theme_mode() and scheme == current_colour_scheme():
            return
        prefs.save_colour_scheme(scheme)
        save_theme_mode(mode)
        app = QApplication.instance()
        if app is not None:
            apply_app_theme(app, mode)
        label = getattr(self, "_theme_status_label", None)
        if label is not None:
            t = _T()
            label.setText(
                f"<span style='color:{t['accent']};'>"
                f"Theme set to <b>{_esc(mode.capitalize())}</b>. "
                "Refreshing widgets…</span>"
            )
        for window in top_level_widgets():
            refresh = getattr(window, "_refresh_inline_theme", None)
            # A second viewer can still be under construction while the event
            # loop is running. Its board and tab indices must already exist.
            if callable(refresh) and getattr(window,"_settings_pages",None) is not None:
                QTimer.singleShot(0, window, refresh)
        for widget in all_widgets():
            sheet = getattr(widget, "_theme_sheet", None)
            if sheet is not None:
                widget.setStyleSheet(sheet(_T()))

    @staticmethod
    def _fmt_settings_value(v) -> str:
        """Format a numeric setting for display in a QLineEdit. Uses %g
        to drop trailing zeros without losing precision for the long-
        tail values (1e-3, 0.00393, etc.)."""
        try:
            f = float(v)
        except (TypeError, ValueError):
            return ""
        if f == 0.0:
            return "0"
        # %g picks fixed or scientific automatically; clamp to 6 sig figs.
        return f"{f:.6g}"

    _parse_settings_value = staticmethod(_parse_numeric_text)

    def _settings_field_value(self, key: str, text: str) -> float:
        """The number a Properties solve field stands for.

        A field shows six significant figures, and a value can carry more:
        the default copper resistivity is 1e5 / 5.95e4 = 1.680672... µΩ·cm,
        shown as 1.68067. Text that is exactly what FYPA shows for the
        value this design was solved with, or for the built-in default,
        stands for that value in full. So a field nobody typed in is never
        a pending change, and Re-run solves with the same number as before
        (and as the command line), not with its rounded display. Anything
        else is read as typed. Raises ``ValueError`` on bad input."""
        text = text.strip()
        from fypa.altium.loader import SolveSettings as _SolveSettings
        for source in (getattr(self, "_solve_settings", None), _SolveSettings):
            exact = getattr(source, key, None)
            if (isinstance(exact, (int, float)) and not isinstance(exact, bool)
                    and text == self._fmt_settings_value(exact)):
                return float(exact)
        return self._parse_settings_value(text)

    def _on_settings_reset(self) -> None:
        """Restore every Properties-tab solve input to the value a newly
        opened design starts with: the built-in defaults, and Settings >
        Solver > Defaults for new designs for solve quality, electro-thermal
        and adaptive SMPS gain. The user still has to press Re-run Solver
        to commit. (The Settings tab's Display options have their own
        reset.)"""
        from fypa.altium.loader import SolveSettings as _SolveSettings
        defaults = _SolveSettings(**prefs.new_design_solve_defaults())
        ag = getattr(self, "_adaptive_gain_check", None)
        if ag is not None:
            ag.setChecked(prefs.load_adaptive_regulator_gain())
        quality = getattr(self, "_solve_quality_combo", None)
        if quality is not None:
            quality.setCurrentIndex(quality.findData(defaults.quality))
        for key, *_ in self._SETTINGS_FIELDS:
            edit = getattr(self, f"settings_edit_{key}", None)
            if edit is not None:
                edit.setText(self._fmt_settings_value(getattr(defaults, key)))
        chk = getattr(self, "_settings_adaptive_check", None)
        if chk is not None:
            chk.setChecked(bool(defaults.adaptive_mesh))
        ms = getattr(self, "_settings_micro_scale_check", None)
        if ms is not None:
            ms.setChecked(bool(defaults.micro_scale))
        et = getattr(self, "_settings_electrothermal_check", None)
        if et is not None:
            et.setChecked(bool(defaults.electrothermal))
            self._apply_electrothermal_enabled()
        ts = getattr(self, "_settings_thermal_spreading_check", None)
        if ts is not None:
            ts.setChecked(bool(defaults.thermal_spreading))
        aw = getattr(self, "_settings_area_weighted_check", None)
        if aw is not None:
            aw.setChecked(bool(defaults.area_weighted_pin_coupling))
        mode_combo = getattr(self, "_fill_mode_combo", None)
        if mode_combo is not None:
            idx = mode_combo.findData(defaults.conductive_fill_mode)
            if idx >= 0:
                mode_combo.setCurrentIndex(idx)
            self._apply_fill_mode_enabled()
        # Restore stackup copper-thickness fields to metadata defaults.
        for (edit, original_mm) in getattr(
                self, "_stackup_thickness_edits", {}).values():
            edit.setText(self._fmt_settings_value(original_mm * 1000.0))
        # Per-layer resistivity: blank = the board-wide copper value.
        for edit in getattr(
                self, "_stackup_resistivity_edits", {}).values():
            edit.setText("")
        self._settings_status_label.setText(
            f"<span style='color:{_T()['accent']};'>Fields reset - press "
            "<b>Re-run Solver</b> to commit.</span>"
        )

    @staticmethod
    def _mark_field_dirty(widget, dirty: bool) -> None:
        """Set / clear the ``dirty`` dynamic property on a Settings-tab
        widget and re-polish so the parent stylesheet's
        ``[dirty="true"]`` selector kicks in (red outline / text)."""
        new_val = "true" if dirty else "false"
        if widget.property("dirty") == new_val:
            return
        widget.setProperty("dirty", new_val)
        widget.style().unpolish(widget)
        widget.style().polish(widget)

    def _update_settings_field_styles(self) -> bool:
        """Walk every Settings-tab field, mark each one's ``dirty``
        property True when it differs from the current solve baseline,
        False otherwise. Bad input counts as dirty so the red outline
        stays up while the user is mid-edit. Returns True iff any
        field is dirty."""
        any_dirty = False
        mark = self._mark_field_dirty
        quality = getattr(self, "_solve_quality_combo", None)
        manual = quality is None or quality.currentData() == "standard"
        if quality is not None:
            any_dirty = quality.currentData() != self._solve_settings.quality
            mark(quality, any_dirty)

        for key, *_ in self._SETTINGS_FIELDS:
            edit = getattr(self, f"settings_edit_{key}", None)
            if edit is None:
                continue
            baseline = getattr(self._solve_settings, key, None)
            if baseline is None or (not manual and key in self._MESH_FIELD_KEYS):
                mark(edit, False)
                continue
            try:
                val = self._settings_field_value(key, edit.text())
                dirty = abs(val - float(baseline)) > 1e-12
            except ValueError:
                dirty = True
            mark(edit, dirty)
            any_dirty = any_dirty or dirty

        chk = getattr(self, "_settings_adaptive_check", None)
        if chk is not None:
            dirty = manual and bool(chk.isChecked()) != bool(
                getattr(self._solve_settings, "adaptive_mesh", False))
            mark(chk, dirty)
            any_dirty = any_dirty or dirty

        ms = getattr(self, "_settings_micro_scale_check", None)
        if ms is not None:
            dirty = bool(ms.isChecked()) != bool(
                getattr(self._solve_settings, "micro_scale", False))
            mark(ms, dirty)
            any_dirty = any_dirty or dirty

        aw = getattr(self, "_settings_area_weighted_check", None)
        if aw is not None:
            dirty = bool(aw.isChecked()) != bool(
                getattr(
                    self._solve_settings, "area_weighted_pin_coupling", False))
            mark(aw, dirty)
            any_dirty = any_dirty or dirty

        et = getattr(self, "_settings_electrothermal_check", None)
        if et is not None:
            dirty = bool(et.isChecked()) != bool(
                getattr(self._solve_settings, "electrothermal", False))
            mark(et, dirty)
            any_dirty = any_dirty or dirty

        ts = getattr(self, "_settings_thermal_spreading_check", None)
        if ts is not None:
            dirty = bool(ts.isChecked()) != bool(
                getattr(self._solve_settings, "thermal_spreading", True))
            mark(ts, dirty)
            any_dirty = any_dirty or dirty

        mode_combo = getattr(self, "_fill_mode_combo", None)
        if mode_combo is not None:
            dirty = mode_combo.currentData() != getattr(
                self._solve_settings, "conductive_fill_mode", "auto")
            mark(mode_combo, dirty)
            any_dirty = any_dirty or dirty

        for key, baseline in (
            ("via_current_warn_a", self._via_current_warn_a),
            ("display_percentile_high", self._display_percentile_high),
        ):
            edit = getattr(self, f"settings_edit_{key}", None)
            if edit is None:
                continue
            try:
                val = self._parse_settings_value(edit.text())
                dirty = abs(val - float(baseline)) > 1e-12
            except ValueError:
                dirty = True
            mark(edit, dirty)
            any_dirty = any_dirty or dirty

        # Dirty = differs from what the current solution was SOLVED with,
        # not from the design value: an override that is already solved in
        # is not a pending change.
        solved = getattr(self, "_stackup_thickness_solved_mm", {})
        for lid, (edit, original_mm) in getattr(
                self, "_stackup_thickness_edits", {}).items():
            text = edit.text().strip()
            if not text:
                mark(edit, False)
                continue
            baseline_mm = solved.get(lid, original_mm)
            try:
                new_um = self._parse_settings_value(text)
                dirty = abs(new_um / 1000.0 - baseline_mm) > 1.0e-6
            except ValueError:
                dirty = True
            mark(edit, dirty)
            any_dirty = any_dirty or dirty

        layer_rho = dict(getattr(
            self._solve_settings,
            "layer_copper_resistivity_20c_microohm_cm", None) or {})
        for lid, edit in getattr(
                self, "_stackup_resistivity_edits", {}).items():
            text = edit.text().strip()
            baseline = layer_rho.get(lid)
            if not text:
                dirty = baseline is not None
            else:
                try:
                    val = self._parse_settings_value(text)
                    dirty = (val <= 0.0 or baseline is None
                             or abs(val - float(baseline)) > 1e-12)
                except ValueError:
                    dirty = True
            mark(edit, dirty)
            any_dirty = any_dirty or dirty

        return any_dirty

    def _show_solve_quality(self) -> None:
        self.tabs.setCurrentIndex(self._properties_tab_index)
        self._solve_quality_combo.setFocus(Qt.ShortcutFocusReason)

    def _mesh_form_values(self) -> dict:
        """The Properties tab's solve quality and mesh fields, for a
        re-solve (a new import replaces the quality with the Settings >
        Solver default). The launcher has no Properties tab: its quality is
        that default, kept in its settings."""
        if getattr(self, "_settings_launcher_mode", False):
            return {"quality": self._solve_settings.quality}
        quality = self._solve_quality_combo.currentData()
        values = {"quality": quality, "adaptive_mesh": self._settings_adaptive_check.isChecked()}
        for key, label, *_ in self._SETTINGS_FIELDS:
            if key not in self._MESH_FIELD_KEYS:
                continue
            text = getattr(self, f"settings_edit_{key}").text().strip()
            try:
                values[key] = self._settings_field_value(key, text)
            except ValueError:
                if quality == "standard":
                    raise ValueError(f"{label!r}: not a number ({text!r})")
                # An unfinished Standard edit must not block a fixed preset.
                values[key] = getattr(self._solve_settings, key)
        return values

    def _gerber_initial_settings(self, metadata):
        """Use the new Gerber board's own physics with the selected mesh,
        starting from the Settings > Solver defaults for new designs."""
        from dataclasses import replace
        from fypa.altium.loader import SolveSettings

        return replace(SolveSettings.from_metadata(metadata),
                       **{**self._mesh_form_values(),
                          **prefs.new_design_solve_defaults()})

    def _build_quality_box(self) -> QGroupBox:
        box = QGroupBox("Solve quality")
        layout = QVBoxLayout(box)
        combo = self._solve_quality_combo = QComboBox()
        combo.setAccessibleName("Solve quality")
        for key in QUALITY_NOTES:
            combo.addItem(self._quality_label(key), key)
        combo.setCurrentIndex(combo.findData(self._solve_settings.quality))
        self._fit_combo_width(combo)
        layout.addWidget(combo, 0, Qt.AlignLeft)
        self._solve_quality_note = QLabel()
        self._solve_quality_note.setWordWrap(True)
        layout.addWidget(self._solve_quality_note)
        self._solve_quality_note.setText(QUALITY_NOTES[combo.currentData()])
        combo.currentIndexChanged.connect(self._sync_solve_quality)
        combo.currentIndexChanged.connect(self._on_settings_field_changed)
        return box

    def _sync_solve_quality(self) -> None:
        quality = self._solve_quality_combo.currentData()
        self._solve_quality_note.setText(QUALITY_NOTES[quality])
        manual = quality == "standard"
        for key in self._MESH_FIELD_KEYS:
            edit = getattr(self, f"settings_edit_{key}", None)
            if edit is not None:
                edit.setEnabled(manual)
        self._settings_adaptive_check.setEnabled(manual)

    def _restore_mesh_controls(self) -> None:
        """Reopening a saved solution may replace another board in place."""
        from PySide6.QtCore import QSignalBlocker

        settings = self._solve_settings
        combo = self._solve_quality_combo
        with QSignalBlocker(combo):
            combo.setCurrentIndex(combo.findData(settings.quality))
        for key in self._MESH_FIELD_KEYS:
            edit = getattr(self, f"settings_edit_{key}")
            with QSignalBlocker(edit):
                edit.setText(self._fmt_settings_value(getattr(settings, key)))
        with QSignalBlocker(self._settings_adaptive_check):
            self._settings_adaptive_check.setChecked(settings.adaptive_mesh)
        for key in ("micro_scale", "electrothermal", "thermal_spreading"):
            box = getattr(self, f"_settings_{key}_check")
            with QSignalBlocker(box):
                box.setChecked(bool(getattr(settings, key)))
        edit = self.settings_edit_heat_transfer_w_per_m2k
        with QSignalBlocker(edit):
            edit.setText(self._fmt_settings_value(settings.heat_transfer_w_per_m2k))
        self._apply_electrothermal_enabled()
        self._sync_solve_quality()
        self._update_settings_field_styles()

    @staticmethod
    def _design_adaptive_gain(metadata) -> bool | None:
        """Whether *metadata*'s solve iterated adaptive SMPS gain, or None
        when it doesn't say (a load-only stub, or an older result)."""
        info = metadata.get("regulator_adaptive_gain") if isinstance(
            metadata, dict) else None
        enabled = info.get("enabled") if isinstance(info, dict) else None
        return enabled if isinstance(enabled, bool) else None

    def _show_design_adaptive_gain(self, metadata, *, new_design: bool) -> None:
        """Set the Adaptive SMPS gain box to the design now in this window:
        what its result was solved with, else - for a design just opened -
        the Settings > Solver default. The same design with nothing
        recorded (a load-only reload) keeps the box as it is."""
        chk = getattr(self, "_adaptive_gain_check", None)
        if chk is None:
            return
        on = self._design_adaptive_gain(metadata)
        if on is None:
            if not new_design:
                return
            on = prefs.load_adaptive_regulator_gain()
        if chk.isChecked() != on:
            with QSignalBlocker(chk):
                chk.setChecked(on)

    def _on_electrothermal_toggled(self, _checked: bool) -> None:
        """Grey the heat-transfer field when the coupled solve is off - it
        has no effect there, and a live-looking field that does nothing is
        worse than a disabled one."""
        self._apply_electrothermal_enabled()

    def _apply_electrothermal_enabled(self) -> None:
        chk = getattr(self, "_settings_electrothermal_check", None)
        on = bool(chk.isChecked()) if chk is not None else False
        ts = getattr(self, "_settings_thermal_spreading_check", None)
        if ts is not None:
            ts.setEnabled(on)
        edit = getattr(self, "settings_edit_heat_transfer_w_per_m2k", None)
        if edit is None:
            return
        edit.setEnabled(on)
        edit.setToolTip(
            "How readily the board sheds heat to ambient, both faces "
            "combined. Lower = hotter copper = larger IR drop."
            if on else
            "Enabled by 'Coupled electro-thermal solve (self-heating)' under "
            "Analysis > Electro-thermal."
        )

    def _on_settings_field_changed(self, *_args) -> None:
        """Slot wired to every Settings-tab editor's change signal:
        refresh per-field dirty outlines and update ``_settings_dirty``
        against the current solve baseline, then refresh the Solve
        overlay button.

        In launcher mode there is no committed solve to be stale against and
        no editor overlay, so only the per-field dirty outlines are updated."""
        new_dirty = self._update_settings_field_styles()
        if getattr(self, "_settings_launcher_mode", False):
            return
        if new_dirty == self._settings_dirty:
            return
        self._settings_dirty = new_dirty
        self._refresh_solve_stale_overlay()
