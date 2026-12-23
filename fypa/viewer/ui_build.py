"""Builds the viewer's widget tree: sidebar, tab pages and the heatmap canvas."""
from __future__ import annotations

import time
from dataclasses import dataclass
from collections.abc import Callable

import matplotlib as _mpl
from fypa.gl_mesh_viewer import GLMeshViewer
from fypa.spacemouse_nav import SpaceMouseController
from PySide6.QtCore import Qt
from PySide6.QtGui import QFont, QFontMetrics
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QScrollArea,
    QSizePolicy,
    QSlider,
    QSplitter,
    QVBoxLayout,
    QWidget,
)

from fypa.viewer.display import _build_cmap_lut, _MODES
from fypa.viewer.scale_controls import ScaleController
from fypa.viewer.tab_strip import (
    GroupedTabWidget,
    TabGroup,
    TabStrip,
    tone_color,
)
from fypa.viewer.theme import _T
from fypa.viewer.widgets import (
    EyeButton,
    FillToggleButton,
    HelpBadge,
    OutlineToggleButton,
    SidebarToggleButton,
    TransparencyButton,
)



@dataclass(frozen=True)
class TabSpec:
    """One page of the main tab widget after the Board.

    ``resets`` are attributes set before the tab is built (its lazy-populate
    flags); ``after_init`` / ``after_rebuild`` run once it is added - at
    construction and after a theme rebuild respectively. ``modes`` lists the
    product modes the tab shows in (see fypa.viewer.product_mode)."""
    index_attr: str
    builder: str
    title: str
    resets: tuple[tuple[str, object], ...] = ()
    init_resets: tuple[tuple[str, object], ...] = ()
    rebuild_resets: tuple[tuple[str, object], ...] = ()
    after_init: Callable | None = None
    after_rebuild: Callable | None = None
    modes: tuple[str, ...] = ("dc", "ac")


_TAB_SPECS: tuple[TabSpec, ...] = (
    TabSpec("_topology_tab_index", "_build_topology_tab", "Topology",
            resets=(("_topology_populated", False),)),
    TabSpec("_sources_sinks_tab_index", "_build_sources_sinks_tab",
            "Sources && Sinks"),
    TabSpec("_properties_tab_index", "_build_properties_tab", "Properties"),
    TabSpec("_bridges_tab_index", "_build_bridges_tab", "Bridges",
            resets=(("_bridges_table_populated", False),),
            after_init=lambda w: w._update_bridges_tab_title(),
            after_rebuild=lambda w: w._update_bridges_tab_title()),
    TabSpec("_capmodels_tab_index", "_build_capmodels_tab", "Cap Models",
            resets=(("_capmodels_populated", False),), modes=("ac",)),
    TabSpec("_nodes_tab_index", "_build_nodes_tab", "Nodes",
            init_resets=(("_nodes_table_populated", False),),
            after_rebuild=lambda w: w._update_nodes_tab_title(
                getattr(w, "_nodes_warn_count", 0))),
    TabSpec("_fixes_tab_index", "_build_fixes_tab", "Fixes",
            resets=(("_fixes_populated", False),)),
    TabSpec("_vias_tab_index", "_build_vias_tab", "Vias",
            init_resets=(("_vias_table_populated", False),),
            after_rebuild=lambda w: w._update_vias_tab_title(
                getattr(w, "_vias_warn_count", 0))),
    TabSpec("_caps_tab_index", "_build_capacitors_tab", "Capacitors",
            resets=(("_caps_table_populated", False),),
            rebuild_resets=(("_caps_click_handler_wired", False),),
            after_init=lambda w: w._update_caps_tab_title(),
            after_rebuild=lambda w: w._update_caps_tab_title(
                getattr(w, "_caps_warn_count", 0)),
            modes=("ac",)),
    TabSpec("_impedance_tab_index", "_build_impedance_tab", "Impedance",
            resets=(("_impedance_populated", False),), modes=("ac",)),
    TabSpec("_scenarios_tab_index", "_build_scenarios_tab", "Scenarios"),
    TabSpec("_messages_tab_index", "_build_messages_tab", "Messages",
            rebuild_resets=(("_messages_signaller", None),
                            ("_messages_listener", None))),
    TabSpec("_settings_tab_index", "_build_settings_tab", "Settings"),
    TabSpec("_help_tab_index", "_build_help_tab", "Help"),
)


class _UiBuildMixin:
    """Builds the viewer's widget tree: sidebar, tab pages and the heatmap canvas."""

    # --- UI construction -----------------------------------------------------

    def _build_ui(self) -> None:
        # Top-level: a menubar over a tab widget. Tab 0 is the heatmap view
        # (everything that used to be the whole window); the Properties tab
        # holds the base properties and a report of what the FEM was given.
        self._build_menubar()
        # The pages live in a QTabWidget whose own bar is hidden; the grouped
        # strip above it (setup | results) does the navigating - see
        # fypa.viewer.tab_strip.
        shell = QWidget(self)
        shell_lay = QVBoxLayout(shell)
        shell_lay.setContentsMargins(0, 0, 0, 0)
        shell_lay.setSpacing(0)
        self.tabs = GroupedTabWidget(shell)
        self._tab_strip = TabStrip(self.tabs, shell)
        self.tabs.strip = self._tab_strip
        # Solve: one button for the window, at the right-hand end of the
        # tab row, in the same place whichever tab is open.
        self._tab_strip.set_corner_widget(self._build_solve_button())
        # Thin gold rule under the menu bar while Global Focus is on, so a
        # filtered window never passes for the whole board.
        self._global_focus_rule = QFrame(shell)
        self._global_focus_rule.setFixedHeight(2)
        self._global_focus_rule.hide()
        shell_lay.addWidget(self._global_focus_rule)
        shell_lay.addWidget(self._tab_strip)
        # The tab pages, with the Design issues panel under them: the same
        # strip along the bottom whichever tab is open (issues_panel).
        self._issues_split = QSplitter(Qt.Vertical, shell)
        self._issues_split.setChildrenCollapsible(False)
        self._issues_split.setHandleWidth(3)
        self._issues_split.addWidget(self.tabs)
        self._issues_split.addWidget(
            self._build_issues_panel(self._issues_split))
        self._issues_split.setStretchFactor(0, 1)
        self._issues_split.setStretchFactor(1, 0)
        shell_lay.addWidget(self._issues_split, 1)
        self.setCentralWidget(shell)

        heatmap_tab = QWidget(self.tabs)
        # "Board", not "Heatmap": the tab is where the board is set up as
        # well as where the heatmap is drawn over it after a solve.
        self._heatmap_tab_index = self.tabs.addTab(heatmap_tab, "Board")

        central = heatmap_tab
        outer = QHBoxLayout(central)
        outer.setContentsMargins(8, 8, 8, 8)

        # Side panel.
        side = QVBoxLayout()
        side.setSpacing(6)

        from fypa.viewer.sections import section
        # Altium-style layer list. Each row has a clickable eye icon (open
        # = visible, slashed grey = hidden), a colour swatch, and the layer
        # name. The first row is an "All Layers" toggle that mirrors
        # Altium's behaviour: clicking its eye shows or hides every layer.
        self.layer_list = QListWidget()
        self.layer_list.setSelectionMode(QAbstractItemView.NoSelection)
        self.layer_list.setFocusPolicy(Qt.NoFocus)
        _t = _T()
        self.layer_list.setStyleSheet(
            f"QListWidget {{ background-color: {_t['bg']}; color: {_t['fg']};"
            f"              border: 1px solid {_t['border']}; padding: 2px;"
            f"              alternate-background-color: {_t['bg_alt']}; }}"
            f"QListWidget::item:hover {{ background-color: {_t['bg_hover']}; }}"
        )
        self.layer_list.setAlternatingRowColors(True)

        # Each physical-layer row carries four controls: the primary eye
        # (layer in the heatmap), a second eye that shows ALL the copper on
        # that layer - every net, not just the analysed rails - a
        # transparency cycler and a wire-mesh / solid fill toggle for that
        # all-copper view.
        self._layer_eye_buttons: list[tuple[str, EyeButton]] = []
        self._layer_eye2_buttons: list[tuple[str, EyeButton]] = []
        self._layer_fill_buttons: list[tuple[str, FillToggleButton]] = []
        self._layer_transparency_buttons: list[
            tuple[str, TransparencyButton]] = []
        # phys-name → QListWidgetItem, used by the selected-layer click
        # handler and the row-background highlight.
        self._layer_list_items: dict[str, QListWidgetItem] = {}
        self._selected_layer: str | None = None
        # What the last Shift+click isolated, so a second Shift+click on the
        # same item inverts. "Is it the only thing visible?" cannot stand in
        # for this: the default rail visibility already leaves exactly one rail
        # showing, and narrowing to one layer by ordinary clicks is routine -
        # in both cases the FIRST Shift+click would invert instead of isolate.
        self._isolated_key: object | None = None

        self._all_layers_eye = EyeButton(
            visible=True,
            tip_show=(
                "Show the analysed rails on every layer.\n"
                "This first column controls rail copper only (the PDN "
                "heatmap) - use the second eye to show all copper."
            ),
            tip_hide=(
                "Hide the analysed rails on every layer.\n"
                "This first column controls rail copper only (the PDN "
                "heatmap) - use the second eye to show all copper."
            ),
        )
        self._all_layers_eye2 = EyeButton(
            visible=False,
            tip_show="Show all copper on every layer",
            tip_hide="Hide all copper on every layer",
        )
        self._all_layers_fill = FillToggleButton(solid=True)
        self._all_layers_transparency = TransparencyButton(step=0)
        # Layer-outline toggle - only meaningful for the visible rails'
        # copper (that's what the outline pass traces), so it lives on the
        # "All Rails" row below. Replaces the old "Show layer outlines (O)"
        # side-panel checkbox.
        self._outlines_btn = OutlineToggleButton(on=True)
        all_row = self._build_layer_row_widget(
            self._all_layers_eye, swatch_color=None,
            label_text="All Layers", bold=True,
            second_eye=self._all_layers_eye2, fill_btn=self._all_layers_fill,
            transparency_btn=self._all_layers_transparency,
        )
        all_item = QListWidgetItem()
        all_item.setFlags(Qt.ItemIsEnabled)
        self.layer_list.addItem(all_item)
        all_item.setSizeHint(all_row.sizeHint())
        self.layer_list.setItemWidget(all_item, all_row)
        self._all_layers_eye.toggled_visible.connect(self._on_all_layers_toggled)
        self._all_layers_eye2.toggled_visible.connect(
            self._on_all_layers_eye2_toggled)
        self._all_layers_fill.toggled_fill.connect(
            self._on_all_layers_fill_toggled)
        self._all_layers_transparency.toggled_transparency.connect(
            self._on_all_layers_transparency_toggled)
        self._outlines_btn.toggled_outline.connect(self._render)

        for phys in self._physicals:
            self._add_layer_row(phys)

        # Clicking a layer row (anywhere outside its eye/fill/transparency
        # buttons - those consume the click before itemClicked fires)
        # toggles that layer as the selected layer; clicking the already-
        # selected layer clears the selection back to none.
        self.layer_list.itemClicked.connect(self._on_layer_item_clicked)

        self._sync_all_layers_eye()
        self._ensure_default_copper_visibility()
        self._sync_all_layers_eye2()

        # Size the list to show every physical layer (plus the "All Layers"
        # header). When the full side panel ends up too tall for the window,
        # the outer side QScrollArea below scrolls the whole panel.
        approx_row_h = self.layer_list.sizeHintForRow(0) or 22
        self.layer_list.setFixedHeight(
            (len(self._physicals) + 1) * approx_row_h + 6
        )
        section(side, "Physical layers", "stack", self.layer_list, HelpBadge("Shift-click an eye to isolate a layer. Click a swatch to change its colour."))

        side.addSpacing(8)
        self.rail_help = HelpBadge(
            "PDN rails - click the eye on one or more to show their copper. "
            "Each rail groups together nets joined by bridges or series. "
            "Expand a rail to toggle individual subnet nets."
        )
        # Altium-style rail list - mirrors the physical-layer control above
        # so users can show any combination of rails at once. The first row
        # is an "All Rails" toggle that mirrors the same UX as "All Layers".
        # Rails are the PRIMARY names of bridge groups (e.g. "+3V3"), not
        # raw net names: ticking "+3V3" displays both +3V3 and any net
        # bridged to it (e.g. 3V3_SW via L2's RESISTOR directive).
        self.rail_list = QListWidget()
        self.rail_list.setSelectionMode(QAbstractItemView.NoSelection)
        self.rail_list.setFocusPolicy(Qt.NoFocus)
        self.rail_list.setStyleSheet(
            f"QListWidget {{ background-color: {_t['bg']}; color: {_t['fg']};"
            f"              border: 1px solid {_t['border']}; padding: 2px;"
            f"              alternate-background-color: {_t['bg_alt']}; }}"
            f"QListWidget::item:hover {{ background-color: {_t['bg_hover']}; }}"
        )
        self.rail_list.setAlternatingRowColors(True)

        self._init_rail_list_state()

        self._all_rails_eye = EyeButton(visible=False)
        all_rails_row = self._build_layer_row_widget(
            self._all_rails_eye, swatch_color=None,
            label_text="All Rails", bold=True,
            outline_btn=self._outlines_btn,
        )
        all_rails_item = QListWidgetItem()
        all_rails_item.setFlags(Qt.ItemIsEnabled)
        self.rail_list.addItem(all_rails_item)
        all_rails_item.setSizeHint(all_rails_row.sizeHint())
        self.rail_list.setItemWidget(all_rails_item, all_rails_row)
        self._all_rails_eye.toggled_visible.connect(self._on_all_rails_toggled)

        self._populate_rail_list()
        section(side, "Rails", "rails", self.rail_list, self.rail_help)

        side.addSpacing(8)
        self.mode_combo = QComboBox(self)
        self.mode_combo.hide()
        self.mode_combo.addItems([m[0] for m in _MODES])
        self.mode_combo.addItems(["Copper", "Temperature"])

        side.addSpacing(8)
        self.overlay_help = HelpBadge(
            "Non-copper overlays. Each row has two eyes - show on the "
            "selected rails only (left) or show everywhere (right) - a "
            "colour swatch that opens a picker for the overlay's colour, "
            "and a wire-mesh / solid fill toggle on the right. Overlay, "
            "pads, components and designators can be split into separate "
            "Top / Bottom rows with the split button. In Realistic the rows "
            "have settings of their own and one eye each: their colours follow "
            "Settings > Appearance until you pick one, and hiding Solder mask "
            "shows the copper and laminate under it."
        )
        # Non-copper display layers - silkscreen, pads, vias, components and
        # designators. Same QListWidget-of-rows control as the Physical
        # layers / Rails lists above, but each row carries two eyes (visible
        # on the selected rails only vs. visible everywhere - a mutually
        # exclusive pair) before the label, a wire-mesh / solid fill toggle
        # at the far right, and - for the layers that exist on both board
        # sides - a split toggle that breaks the row into Top / Bottom rows.
        self.overlay_list = QListWidget()
        self.overlay_list.setSelectionMode(QAbstractItemView.NoSelection)
        self.overlay_list.setFocusPolicy(Qt.NoFocus)
        self.overlay_list.setStyleSheet(
            f"QListWidget {{ background-color: {_t['bg']}; color: {_t['fg']};"
            f"              border: 1px solid {_t['border']}; padding: 2px;"
            f"              alternate-background-color: {_t['bg_alt']}; }}"
            f"QListWidget::item:hover {{ background-color: {_t['bg_hover']}; }}"
        )
        self.overlay_list.setAlternatingRowColors(True)
        self._init_overlay_state()
        self._build_overlay_list()
        from fypa.viewer.board_scene import build_scene_controls
        build_scene_controls(self, side)

        side.addSpacing(8)
        # Colour-scale controller: colour scheme + linear/log pickers and
        # Min/Max text-box entry. Editing the range clamps the heatmap
        # colours interactively without re-rasterising the mesh. Sits
        # directly under the Mode combo so the scale tracks the metric.
        # Its gradient strip is not shown here - it is reparented onto the
        # GL viewer as a bottom-left overlay (see below).
        self.scale_controller = ScaleController()
        self.scale_controller.rangeChanged.connect(self._on_scale_range_changed)
        self.scale_controller.colormapChanged.connect(self._on_colormap_changed)
        self.scale_controller.scaleTypeChanged.connect(self._on_scale_type_changed)
        side.addWidget(self.scale_controller, 0)
        # No rails → no PDN analysis to colour-map, so hide the side-panel
        # controls (Scheme / Scale / Min / Max). The bottom-left gradient
        # strip is hidden alongside it where the overlay is set up below.
        if not self._rails:
            self.scale_controller.setVisible(False)

        side.addSpacing(8)

        # The 2D/3D view, via-heatmap, no-current-copper-colour and
        # FEM-mesh-overlay toggles moved to the View menu (see
        # _build_view_menu). Their QCheckBox objects are kept as the
        # canonical state holders - so every isChecked() / setChecked() /
        # toggle() call site and the existing toggled-signal wiring stay
        # unchanged - but they are never added to a layout, so they remain
        # hidden. The View menu actions drive them and mirror their state
        # in the menu item labels via _refresh_view_menu_labels.
        self.show_mesh_box = QCheckBox("Show copper mesh")
        self.show_mesh_box.setChecked(False)
        self.colour_stubs_box = QCheckBox("Grey no current copper")
        self.colour_stubs_box.setChecked(False)
        self.view_3d_box = QCheckBox("3D view (3)")
        self.view_3d_box.setChecked(False)
        self.heatmap_vias_box = QCheckBox("Heatmap vias/PTH (V)")
        self.heatmap_vias_box.setChecked(False)

        self.src_ref_box = QCheckBox("Reference to source return")
        self.src_ref_box.setChecked(True)
        self.src_ref_box.setToolTip(
            "Applies to the Voltage heatmap, the Results bar and the Nodes "
            "tab. On: each net is referenced to its "
            "own SOURCE return pin, so it reads the net's true differential "
            "(≤ rail voltage). Off: shows absolute potential referenced "
            "to the single global 0 V point - which can read a fraction of a "
            "mV ABOVE the rail, because a source's return pin doesn't sit "
            "exactly at that global 0 V."
        )
        side.addWidget(self.src_ref_box)

        self.via_span_box = QCheckBox("Show via span")
        self.via_span_box.setChecked(False)
        self.via_span_box.setToolTip(
            "When on, each visible via is labelled with its copper-layer "
            "span (e.g. 1:8 = layer 1 → layer 8, 1:2 = blind/buried L1→L2). "
            "The label is drawn centred inside the via."
        )
        side.addWidget(self.via_span_box)

        self.cursor_tooltip_box = QCheckBox("Show cursor tooltip (T)")
        self.cursor_tooltip_box.setChecked(False)
        self.cursor_tooltip_box.setToolTip(
            "When on, a small tooltip follows the cursor showing the "
            "value of the current mode (Voltage / Voltage Drop / Current "
            "Density / Power Density) at that point, plus the net and "
            "layer. Same information as the bar at the bottom of the plot."
        )
        side.addWidget(self.cursor_tooltip_box)

        self.show_arrows_box = QCheckBox("Show current arrows (A)")
        self.show_arrows_box.setChecked(False)
        self.show_arrows_box.setToolTip(
            "Overlay white arrows showing the direction (and relative "
            "magnitude) of current flow at a regular grid of sample points. "
            "The arrow shaft length scales with sqrt(|J|) so weak and strong "
            "currents are both visible. Press A to toggle. Works in both "
            "2D and 3D - in 3D each arrow sits on its layer's copper top."
        )
        self.show_arrows_box.hide()

        self.arrow_spacing_label = QLabel("Arrow density: 30")
        self.arrow_spacing_label.setStyleSheet(
            f"QLabel {{ color: {_T()['fg_muted']}; font-size: 8pt; }}"
        )
        side.addWidget(self.arrow_spacing_label)
        self.arrow_spacing_slider = QSlider(Qt.Horizontal)
        self.arrow_spacing_slider.setRange(5, 300)
        self.arrow_spacing_slider.setValue(30)
        self.arrow_spacing_slider.setToolTip(
            "Approximate number of arrows along the shorter side of each "
            "layer. Arrows are placed at fixed world-space positions, so "
            "zooming pans through them instead of resampling - keeps the "
            "count bounded on very large designs."
        )
        self.arrow_spacing_slider.valueChanged.connect(
            self._on_arrow_density_changed,
        )
        side.addWidget(self.arrow_spacing_slider)
        # The density control only matters while arrows are shown - keep
        # the label + slider hidden until "Show current arrows" is ticked.
        self.arrow_spacing_label.setVisible(False)
        self.arrow_spacing_slider.setVisible(False)

        # Layer-spacing slider - drives both the per-layer z separation
        # and the via cylinder length in 3D mode (they share the same
        # vertical-exaggeration uniform, so dragging is instant - no
        # mesh rebuild). No-op in 2D mode.
        side.addSpacing(8)
        self.layer_spacing_label = QLabel("Layer spacing: 10×")
        self.layer_spacing_label.setStyleSheet(
            f"QLabel {{ color: {_T()['fg_muted']}; font-size: 8pt; }}"
        )
        side.addWidget(self.layer_spacing_label)
        self.layer_spacing_slider = QSlider(Qt.Horizontal)
        self.layer_spacing_slider.setRange(1, 100)
        self.layer_spacing_slider.setValue(10)
        self.layer_spacing_slider.setToolTip(
            "3D mode only. Higher = more visual separation between "
            "layers and longer via cylinders; 1× ≈ physical thickness."
        )
        self.layer_spacing_slider.valueChanged.connect(
            self._on_layer_spacing_changed,
        )
        side.addWidget(self.layer_spacing_slider)

        # Relief view (3D only) - lifts the copper by its heatmap value so
        # voltage drop reads as a slope (high voltage drawn high). Purely
        # shader uniforms, so switching / dragging re-uses the uploaded mesh.
        # Hidden in 2D; the height slider only shows while relief is on.
        # Visibility is driven by _sync_relief_controls. The combo index is
        # the relief mode: 0 Off, 1 Per layer, 2 Ignoring layers
        # (see viewport._RELIEF_* constants).
        self.relief_row = QWidget()
        _relief_lay = QHBoxLayout(self.relief_row)
        _relief_lay.setContentsMargins(0, 0, 0, 0)
        _relief_lay.addWidget(QLabel("Relief (Z):"))
        self.relief_combo = QComboBox()
        self.relief_combo.addItems(["Off", "Per layer", "Ignoring layers"])
        self.relief_combo.setItemData(
            1,
            "Relief view: each layer is raised from its own plane by its "
            "value, so layers keep their stackup order.",
            Qt.ToolTipRole,
        )
        self.relief_combo.setItemData(
            2,
            "Relief view ignoring layer positions: every layer is raised "
            "from the same base, so a higher voltage is always drawn higher "
            "whatever layer it is on.",
            Qt.ToolTipRole,
        )
        self.relief_combo.setToolTip(
            "3D mode only. Raise each point of the copper by its value on "
            "the colour scale, so the higher the voltage the higher it is "
            "drawn and voltage drop shows as a slope. Height follows the "
            "colour bar: values clamped by the scale's Min / Max clamp the "
            "height too."
            "\n\n"
            "Per layer: each layer rises from its own plane.\n"
            "Ignoring layers: all layers rise from one base (relief view "
            "ignoring layer positions), so height is the value alone."
            "\n\n"
            "Layer outlines follow the raised copper edge, so the outline "
            "colour still shows each copper's layer. Via barrels, current "
            "arrows and the mesh wireframe are hidden while relief is on."
            "\n\n"
            "Via Current mode: the copper stays flat and each via on the "
            "rail gets a pole as tall as its current, coloured to match. "
            "Per layer: the pole stands on top of the via's barrel. "
            "Ignoring layers: the barrels go and every pole rises from one "
            "base. Hover a pole to read the via."
        )
        _relief_lay.addWidget(self.relief_combo, 1)
        self.relief_row.setParent(self)
        self.relief_row.hide()
        self.relief_height_label = QLabel("Relief height: 25%")
        self.relief_height_label.setStyleSheet(
            f"QLabel {{ color: {_T()['fg_muted']}; font-size: 8pt; }}"
        )
        side.addWidget(self.relief_height_label)
        self.relief_height_slider = QSlider(Qt.Horizontal)
        self.relief_height_slider.setRange(1, 100)
        self.relief_height_slider.setValue(25)
        self.relief_height_slider.setToolTip(
            "Height of the top of the colour scale above the bottom, as a "
            "percentage of the board's larger side."
        )
        side.addWidget(self.relief_height_slider)
        # Relief axis - a vertical ruler beside the copper, so a height can
        # be read as a value. Only the ignoring-layers relief has one base
        # for every layer, so the box only shows there. Remembered.
        from fypa.viewer.prefs import load_show_relief_axis
        self.relief_axis_box = QCheckBox("Show relief axis")
        self.relief_axis_box.setChecked(load_show_relief_axis())
        self.relief_axis_box.setToolTip(
            "Stand a ruler beside the copper that shows what value each "
            "height is. It runs from the colour scale's Min to its Max in "
            "the colour bar's unit, and moves to whichever corner keeps it "
            "clear of the copper as you turn the board. Ignoring layers "
            "relief only. Remembered across launches."
        )
        side.addWidget(self.relief_axis_box)
        self.relief_axis_box.setVisible(False)
        self.relief_row.setVisible(False)
        self.layer_spacing_label.setVisible(False)
        self.layer_spacing_slider.setVisible(False)
        self.relief_height_label.setVisible(False)
        self.relief_height_slider.setVisible(False)

        side.addSpacing(12)
        self.summary_label = QLabel("")
        self.summary_label.setWordWrap(True)
        side.addWidget(self.summary_label)

        side.addStretch(1)

        # Wrap side layout in a width-adjustable container, then put that
        # inside a QScrollArea so the panel scrolls vertically when its
        # contents exceed the window height (e.g. many copper layers).
        # Width is user-draggable via the SidebarToggleButton splitter.
        self._SIDEBAR_DEFAULT_W = 260
        self._SIDEBAR_MIN_W = 180
        self._SIDEBAR_MAX_W = 520
        self._SIDEBAR_SCROLLBAR_W = 18
        self._sidebar_content_w = self._SIDEBAR_DEFAULT_W
        # What the user asked for, before clamping to the current window -
        # see _apply_sidebar_content_width.
        self._sidebar_requested_w = self._SIDEBAR_DEFAULT_W
        self._sidebar_drag_start_w = self._sidebar_content_w

        side_widget = QWidget()
        side_widget.setLayout(side)
        side_widget.setFixedWidth(self._sidebar_content_w)
        self._sidebar_widget = side_widget

        side_scroll = QScrollArea()
        side_scroll.setWidget(side_widget)
        # Resizable=True is essential: with =False, the inner widget uses its
        # width-agnostic sizeHint() for height, which under-estimates the
        # height of word-wrapped labels (e.g. summary_label) at the actual
        # panel width, and the controls below it overlap. =True makes the
        # layout reflow at the real width.
        side_scroll.setWidgetResizable(True)
        side_scroll.setFrameShape(QFrame.NoFrame)
        side_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        # Always-on vertical scrollbar so the inner viewport width is
        # constant regardless of whether scrolling is needed; without this,
        # adding/removing the scrollbar would shift content widths around.
        side_scroll.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOn)
        side_scroll.setFixedWidth(
            self._sidebar_content_w + self._SIDEBAR_SCROLLBAR_W,
        )
        outer.addWidget(side_scroll)
        self._sidebar_scroll = side_scroll
        self._apply_sidebar_scroll_theme()

        # Slim vertical splitter: click toggles collapse; drag resizes width.
        # Hotkey "B" mirrors the click.
        self._sidebar_toggle_btn = SidebarToggleButton()
        self._sidebar_toggle_btn.setToolTip(
            "Drag to resize the side panel · Click to collapse / expand (B)"
        )
        self._sidebar_toggle_btn.clicked.connect(self._toggle_sidebar)
        self._sidebar_toggle_btn.resizedBy.connect(self._on_sidebar_resized_by)
        self._sidebar_toggle_btn.pressed.connect(self._on_sidebar_resize_press)
        outer.addWidget(self._sidebar_toggle_btn)
        self._load_sidebar_width_from_project()

        # Plot area - custom QOpenGLWidget rendering the FEM mesh directly
        # via shaders (per-vertex colour interpolation, MVP transform on
        # GPU). Pan and zoom become single matrix uniforms; no rasterise,
        # no texture upload, always pixel-sharp.
        plot_layout = QVBoxLayout()
        plot_layout.setContentsMargins(0, 0, 0, 0)
        plot_layout.setSpacing(0)

        self._gl_viewer = GLMeshViewer()
        from fypa.viewer.prefs import load_markers_always_on_top
        self._gl_viewer.set_markers_always_on_top(load_markers_always_on_top())
        from fypa.viewer.prefs import load_show_board_origin
        self._gl_viewer.set_show_board_origin(load_show_board_origin())
        # Push the colormap LUT once - every render reuses it via uniform.
        self._gl_viewer.set_colormap(_build_cmap_lut(self._cmap_name))
        # Resize / pan / zoom all flow through this signal - we use it to
        # keep our cached mm-per-pixel in sync (so window resizes preserve
        # the user's zoom level CAD-style) and to schedule a re-fit on
        # the first render once Qt has settled the widget size.
        self._gl_viewer.viewChanged.connect(self._on_gl_view_changed)
        self._gl_viewer.mouseHoveredAt.connect(self._on_gl_mouse_hovered)
        self._gl_viewer.clicked.connect(self._on_gl_clicked)
        # Top-right legend chip: clicking a row toggles that marker
        # category's visibility (and slashes the row to mark it hidden).
        self._gl_viewer.legendRowClicked.connect(
            self._on_legend_row_clicked)
        # Editor-mode free-marker dragging: the hit-test lets the viewer
        # claim a press over a marker, and the editorDrag* signals drive
        # the constrained move (see _on_marker_drag_*).
        self._gl_viewer.set_editor_drag_hit_test(self._marker_drag_hit_test)
        self._gl_viewer.editorDragStarted.connect(self._on_marker_drag_started)
        self._gl_viewer.editorDragMoved.connect(self._on_marker_drag_moved)
        self._gl_viewer.editorDragReleased.connect(
            self._on_marker_drag_released)
        # Editor-mode rubber-band select: a left drag on empty 2D viewport.
        self._gl_viewer.editorMarqueeSelected.connect(self._on_editor_marquee)

        self._spacemouse = SpaceMouseController(
            self._gl_viewer,
            self._on_spacemouse_fit,
            self,
        )

        plot_layout.addWidget(self._gl_viewer, 1)

        # Heatmap colour-scale strip - overlaid on the GL viewer's
        # bottom-left corner rather than living in the side panel. It's a
        # live child widget (not a paintGL overlay) so the Min/Max handles
        # stay draggable (and double-click for a typed value). The ScaleController still owns it and
        # drives its colormap / range / title; only the parent + on-screen
        # position change here. _position_scale_overlay (called on every
        # GL-viewer resize via eventFilter) keeps it pinned bottom-left.
        self._scale_overlay = self.scale_controller.bar
        self._scale_overlay.setParent(self._gl_viewer)
        # Hidden when there are no rails, or no solve yet (an unsolved
        # stub) - the heatmap is empty so the scale strip has nothing
        # meaningful to display.
        self._sync_scale_overlay_visible()
        self._position_scale_overlay()

        # "3D" mode tag - pinned bottom-right (the only free corner: the
        # editor buttons own top-left, the legend top-right, the scale
        # strip bottom-left). 3D enters top-down at the 2D framing, so
        # without it the switch is barely visible. Shown in 3D only; mouse
        # events pass through to the viewport. _position_view_mode_tag
        # keeps it pinned (and clear of the right-hand panel).
        tag = QLabel(self._gl_viewer)
        tag.setTextFormat(Qt.RichText)
        tag.setText(
            "<b>3D view</b>&nbsp;&nbsp;Shift + right-drag to orbit"
            " &middot; 0 to reset &middot; 2 for 2D")
        tag.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        tag.hide()
        self._view_mode_tag = tag
        self._apply_view_mode_tag_theme()

        # Probe label: updated on every mouse move over the plot. Colours
        # pinned so the text stays readable under any system / Qt theme
        # (otherwise white-on-light-grey from the inherited dark theme).
        self.probe_label_widget = QLabel("Hover the plot to probe values")
        _t = _T()
        self.probe_label_widget.setStyleSheet(
            f"QLabel {{ font-family: Consolas, monospace; padding: 6px 10px;"
            f" color: {_t['fg']}; background-color: {_t['bg']};"
            f" border-top: 1px solid {_t['border']}; }}"
        )
        # Horizontal Ignored: a long hover readout must not set the plot's
        # minimum width - it would squeeze the What-If panel (or grow the
        # window) on every mouse move. Text past the plot edge is clipped.
        self.probe_label_widget.setSizePolicy(
            QSizePolicy.Ignored, QSizePolicy.Preferred)
        plot_layout.addWidget(self.probe_label_widget)

        # Editor-mode overlay buttons - live children of the GL viewer,
        # pinned top-left (the scale strip owns bottom-left). The editor
        # toggle is always visible; the resolve button only shows while
        # there are unsolved editor edits. _position_editor_overlays
        # (wired to GL-viewer resize via eventFilter) keeps them pinned.
        self._build_editor_overlay_buttons()
        self._refresh_solve_stale_overlay()

        plot_widget = QWidget()
        plot_widget.setLayout(plot_layout)
        outer.addWidget(plot_widget, 1)

        # What-If panel - right of the plot; shown / hidden by the What-If
        # button on the Board (or W), viewer mode only.
        self._build_whatif_panel(outer)

        # Right-hand panel - overlaid on the GL viewer's right edge
        # rather than added to the outer layout. Floating it as a child
        # widget (same pattern as ``_scale_overlay``) keeps the viewport's
        # pixel size and pan / zoom centre invariant when the panel
        # appears, so the visible copper doesn't shift sideways. Carries
        # the PDN editor form in editor mode and the copper-properties
        # form in viewer mode. Width is user-adjustable (drag its left
        # edge); seed it with the default before the panel is built.
        self._editor_panel_width = self._EDITOR_PANEL_DEFAULT_W
        self._editor_panel = self._build_editor_panel()
        self._editor_panel.setParent(self._gl_viewer)
        self._editor_panel.hide()
        # Collapse / resize handle on the panel's left edge - the mirror of
        # the left side panel's. Editor mode only (the viewer-mode copper
        # properties panel comes and goes with the selection instead); it
        # floats on the viewport like the panel it controls.
        # _position_editor_panel keeps it pinned and applies the collapse.
        self._editor_panel_collapsed = False
        self._editor_panel_drag_start_w = self._editor_panel_width
        self._editor_panel_toggle_btn = SidebarToggleButton(
            self._gl_viewer, mirrored=True)
        self._editor_panel_toggle_btn.setToolTip(
            "Drag to resize the editor panel · "
            "Click to collapse / expand (Shift+B)"
        )
        self._editor_panel_toggle_btn.clicked.connect(
            self._toggle_editor_panel)
        self._editor_panel_toggle_btn.pressed.connect(
            self._on_editor_panel_handle_press)
        self._editor_panel_toggle_btn.resizedBy.connect(
            self._on_editor_panel_handle_dragged)
        self._editor_panel_toggle_btn.hide()
        self._position_editor_panel()

        self._init_log.info(
            "PdnViewer init: pre-tabs done (%.2fs)",
            time.monotonic() - self._init_t0,
        )
        # Every tab after the Board, from one table (_TAB_SPECS) shared with
        # the theme rebuild, so the two can't drift apart. Order is the
        # strip's display order within each group.
        for spec in _TAB_SPECS:
            _t = time.monotonic()
            self._add_spec_tab(spec, rebuild=False)
            self._init_log.info("PdnViewer init: %s tab (%.2fs)", spec.title,
                                time.monotonic() - _t)
        self._rebuild_tab_strip()
        # The DC / AC + DC mode switch, at the menu bar's right-hand end.
        self._build_product_mode_chip()
        # The Global Focus control, on the menu bar just left of the mode
        # switch (which must exist first: the chip lines up with it).
        self._build_global_focus_chip()
        self._sync_global_focus()
        # Says, on the menu bar, when the Altium files changed on disk.
        self._init_design_watch()
        # The design's setup problems, along the bottom of every tab.
        self._refresh_design_issues()
        # A project last used in the other product mode says so.
        self._note_project_mode()
        self._init_log.info(
            "PdnViewer init: all tabs done (total %.2fs)",
            time.monotonic() - self._init_t0,
        )

        # Lazy-populate the Nodes/Vias tables on first activation. Done
        # this way (rather than on construction) so opening a viewer on a
        # large board is instant - the user lands on the Board tab and
        # only pays for the row builds if they actually navigate to the
        # table tabs.
        self.tabs.currentChanged.connect(self._on_tabs_current_changed)

        # Wire up signals.
        # layer_list.itemChanged is wired in _build_ui via
        # _on_layer_visibility_changed so we can pause-and-resume during
        # programmatic checks without spamming renders.
        # A mode pick turns the Fixes tab's value map off before re-rendering.
        self.mode_combo.currentTextChanged.connect(self._clear_roi_value_map)
        self.mode_combo.currentTextChanged.connect(self._render_with_busy_popup)
        # Before the render: it refreshes the Results bar from the node rows.
        self.src_ref_box.toggled.connect(self._on_source_ref_toggled)
        self.src_ref_box.toggled.connect(self._render_with_busy_popup)
        self.via_span_box.toggled.connect(
            lambda _checked: self._refresh_overlay_geometry(
                self._visible_rails()))
        self.show_mesh_box.toggled.connect(
            lambda checked: self._gl_viewer.set_show_mesh_edges(checked)
        )
        self.colour_stubs_box.toggled.connect(self._render_with_busy_popup)
        self.cursor_tooltip_box.toggled.connect(self._on_cursor_tooltip_toggled)
        self.view_3d_box.toggled.connect(self._on_view_3d_toggled)
        self.relief_combo.currentIndexChanged.connect(
            self._on_relief_mode_changed)
        self.relief_height_slider.valueChanged.connect(
            self._on_relief_height_changed)
        self._gl_viewer.set_relief_axis_visible(
            self.relief_axis_box.isChecked())
        self.relief_axis_box.toggled.connect(self._on_relief_axis_toggled)
        self.heatmap_vias_box.toggled.connect(self._render_with_busy_popup)
        self.show_arrows_box.toggled.connect(self._on_arrows_toggled)
        # Keep the View-menu item labels in step whenever one of their
        # backing checkboxes flips - whether from the menu action, a
        # keyboard hotkey, or a restored project setting.
        for _box in (self.view_3d_box, self.heatmap_vias_box,
                     self.colour_stubs_box, self.show_mesh_box):
            _box.toggled.connect(self._refresh_view_menu_labels)
        self._refresh_view_menu_labels()
        from fypa.viewer.canvas import CanvasControls
        self._canvas = CanvasControls(self, plot_layout)
        # Pan, wheel zoom, and resize handlers are wired to the GL viewer
        # via signals connected when the viewer was created.

    def _add_spec_tab(self, spec: TabSpec, *, rebuild: bool) -> int:
        """Build one registered tab, add it, and record its index."""
        for attr, value in spec.resets:
            setattr(self, attr, value)
        for attr, value in (spec.rebuild_resets if rebuild
                            else spec.init_resets):
            setattr(self, attr, value)
        index = self.tabs.addTab(getattr(self, spec.builder)(), spec.title)
        setattr(self, spec.index_attr, index)
        after = spec.after_rebuild if rebuild else spec.after_init
        if after is not None:
            after(self)
        return index

    # --- Grouped tab strip ---------------------------------------------------

    # (tab-index attribute, placeholder-stack attribute) for each results tab.
    _RESULT_TABS: tuple[tuple[str, str], ...] = (
        ("_nodes_tab_index", "_nodes_stack"),
        ("_vias_tab_index", "_vias_stack"),
        ("_fixes_tab_index", "_fixes_stack"),
        ("_caps_tab_index", "_caps_stack"),
        ("_impedance_tab_index", "_impedance_stack"),
    )

    @staticmethod
    def _section_header(title: str, help_badge: HelpBadge) -> QHBoxLayout:
        """Bold sidebar section title with an "ⓘ" help badge at the right edge.

        The help lives on the badge instead of a tooltip on the whole list,
        which popped up over every row and got in the way.
        """
        head = QHBoxLayout()
        # Right margin lines the ⓘ up with the rows' right-hand toggles.
        head.setContentsMargins(0, 0, 6, 0)
        head.setSpacing(3)
        label = QLabel(f"<b>{title}</b>")
        head.addWidget(label, 0, Qt.AlignBottom)
        head.addStretch(1)
        # Bottom of the ring level with the bottom of the title's letters:
        # both bottom-aligned, the badge lifted by the font's descent
        # (+1 px for the ring's anti-aliased edge).
        bold = QFont(label.font())
        bold.setBold(True)
        help_badge.set_baseline_lift(QFontMetrics(bold).descent() + 1)
        head.addWidget(help_badge, 0, Qt.AlignBottom)
        return head

    def _tab_pending_tip(self, stack_attr: str) -> str:
        """Tooltip for a results tab whose analysis runs on demand and
        hasn't run for the loaded design yet, else "". Those tabs carry the
        pending icon: until they run, a tab with no warning badge would read
        as "no warnings"."""
        if stack_attr == "_caps_stack" and self._caps_unchecked():
            return self._CAPS_UNCHECKED_TIP
        if stack_attr == "_impedance_stack" and self._caps_unchecked():
            return ("Needs the capacitor check, which hasn't run for this "
                    "design yet - open the tab to run it.")
        if stack_attr == "_fixes_stack" and self._fixes_unrun():
            return ("Not run for this solve yet - open the tab and press "
                    "Run fixes report.")
        return ""

    def _rebuild_tab_strip(self) -> None:
        """Lay the strip out over the current tab indices. Run after the tabs
        are built, and again whenever they are re-created (theme switch)."""
        strip = getattr(self, "_tab_strip", None)
        if strip is None:
            return

        def idx(attr: str) -> int:
            # A tab the product mode hides (fypa.viewer.product_mode) is left
            # out of the strip; its page stays built, so switching back is
            # instant and keeps its state.
            visible = getattr(self, "_tab_visible_in_mode", None)
            if visible is not None and not visible(attr):
                return -1
            return getattr(self, attr, -1)

        strip.rebuild([
            # The two canvases sit on both sides of the solve - setup is
            # done on them and results are read off them - so their bracket
            # shades from the setup colour into the results caption's
            # colour (kept in step by _refresh_tab_strip_state). The Board's
            # own bar follows the colour scale - see _sync_heatmap_tab_bar.
            TabGroup([idx("_heatmap_tab_index"),
                      idx("_topology_tab_index")],
                     caption="VIEWS", key="views", tone="accent",
                     tone_end="dim"),
            TabGroup([idx("_sources_sinks_tab_index"),
                      idx("_properties_tab_index"),
                      idx("_bridges_tab_index"),
                      idx("_capmodels_tab_index")],
                     caption="SETUP", key="setup", tone="accent"),
            TabGroup([idx(attr) for attr, _stack in self._RESULT_TABS]
                     + [idx("_scenarios_tab_index")],
                     caption="RESULTS", key="results", tone="dim"),
            # Straight after the results, one group gap along - not pushed
            # to the far right, where they were easy to miss.
            TabGroup([idx("_messages_tab_index"),
                      idx("_settings_tab_index"),
                      idx("_help_tab_index")],
                     caption="APP", key="app", tone="neutral"),
        ])
        self._refresh_tab_strip_state()
        self._sync_heatmap_tab_bar()

    def _sync_heatmap_tab_bar(self) -> None:
        """Draw the open Board tab's top bar in the active colour scale
        (e.g. viridis) rather than a flat accent colour."""
        strip = getattr(self, "_tab_strip", None)
        index = getattr(self, "_heatmap_tab_index", -1)
        if strip is None or index < 0:
            return
        cmap_name = getattr(self, "_cmap_name", None) or "viridis"
        try:
            cmap = _mpl.colormaps[cmap_name]
        except KeyError:
            strip.set_tab_bar_gradient(index, None)
            return
        n = 12
        colors = []
        for i in range(n):
            r, g, b, _a = cmap(i / (n - 1))
            colors.append(
                f"#{round(r * 255):02x}{round(g * 255):02x}"
                f"{round(b * 255):02x}")
        strip.set_tab_bar_gradient(index, colors)

    # Whether the Topology tab draws solve results yet. While False it gets
    # the VIEWS bracket but not the results marks, which would otherwise
    # promise numbers it doesn't show. Flip when its results layer lands.
    _TOPOLOGY_SHOWS_RESULTS = False

    def _refresh_view_tabs_state(self, strip: TabStrip, has_results: bool,
                                 stale: bool, results_tone: str) -> None:
        """Keep the VIEWS group in step with the results: its bracket ends
        in the results caption's colour, the Topology tab's open bar shades
        the same way, and a view that shows results is in italics while
        they are out of date. Never dimmed, and no pending icon before the
        first solve: that icon says a tab is no use until something is run,
        and a view is always usable for setup."""
        strip.set_group_caption("views", "VIEWS", "accent", results_tone)
        topo = getattr(self, "_topology_tab_index", -1)
        if topo >= 0:
            strip.set_tab_bar_gradient(
                topo, [tone_color("accent"), tone_color(results_tone)])
        views = [(getattr(self, "_heatmap_tab_index", -1),
                  "the voltage-drop heatmap is drawn over the board")]
        if self._TOPOLOGY_SHOWS_RESULTS:
            views.append((topo, "results are drawn on the diagram"))
        for index, what in views:
            if index < 0:
                continue
            strip.set_tab_pending(index, False)
            if not has_results:
                strip.set_tab_state(
                    index, "",
                    "Set up sources, sinks and regulators here now. "
                    f"After a solve, {what}.")
            elif stale:
                strip.set_tab_state(
                    index, "stale",
                    "Results shown are from the last solve. The setup has "
                    "changed since - press Run to bring them up to date.")
            else:
                strip.set_tab_state(index, "")

    def _refresh_tab_strip_state(self) -> None:
        """Bring the strip's results caption and results-tab marks in line
        with the viewer. Cheap; run on every staleness change and tab
        switch."""
        strip = getattr(self, "_tab_strip", None)
        if strip is None:
            return
        has_results = self._has_solve_results()
        stale = has_results and bool(getattr(self, "_solve_stale", False))
        if not has_results:
            failed = bool(
                (getattr(self, "metadata", None) or {}).get("mesh_failed"))
            caption = (("RESULTS - SOLVE FAILED", "err") if failed
                       else ("RESULTS - NOT SOLVED YET", "dim"))
        elif stale:
            caption = ("RESULTS - OUT OF DATE", "warn")
        else:
            caption = ("RESULTS", "ok")
        strip.set_group_caption("results", *caption)
        self._refresh_view_tabs_state(strip, has_results, stale, caption[1])

        for idx_attr, stack_attr in self._RESULT_TABS:
            index = getattr(self, idx_attr, -1)
            if index < 0:
                continue
            pending_tip = self._tab_pending_tip(stack_attr)
            strip.set_tab_pending(index, bool(pending_tip))
            if self._placeholder_text(stack_attr):
                strip.set_tab_state(
                    index, "empty",
                    "Nothing to show yet - open the tab to see what it needs.")
            elif pending_tip:
                strip.set_tab_state(index, "stale" if stale else "",
                                    pending_tip)
            elif stale:
                strip.set_tab_state(
                    index, "stale",
                    "From the last solve. The setup has changed since - "
                    "press Run to bring this up to date.")
            else:
                strip.set_tab_state(index, "")

