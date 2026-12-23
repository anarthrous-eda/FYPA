# Adapted from FYTA fyta/viewer/view_toolbar.py and bench_overlay.py at be1b92b for FYPA display and controls.
# AGPL-3.0-or-later. See NOTICE.
"""Floating controls for FYPA's existing menu, shortcut and render state."""

from __future__ import annotations

import math
import numpy as np
from PySide6.QtCore import QEvent, QObject, QPointF, QRectF, QSize, Qt, QTimer, QSignalBlocker
from PySide6.QtGui import QColor, QPen
from PySide6.QtWidgets import QFrame, QHBoxLayout, QLabel, QMenu, QToolButton
from fypa.viewer import prefs
from fypa.viewer.backdrop import Backdrop
from fypa.viewer.board_mode_menu import COMPARISON_ICONS, ComparisonGrid
from fypa.viewer.chevrons import ChevronToolButton
from fypa.viewer.display import has_temperature_field
from fypa.viewer.scale_pin import Pin
from fypa.viewer.theme import _T
from fypa.viewer.view_cube import ViewCube
from fypa.viewer.viewer_icons import MODE_ICONS, icon
from fypa.viewer.board_results import BoardResults
from fypa.viewer.board_scene import BoardScene
from fypa.viewer.plain_text import plain


class CanvasControls(QObject):
    def __init__(self, win, plot):
        super().__init__(win)
        self.w = win
        self.gl = gl = win._gl_viewer
        self.backdrop = Backdrop(gl)
        self.cube = ViewCube(win)
        self.pin = Pin(win)
        self.results = BoardResults(win)
        plot.addWidget(self.results)
        self.scene = BoardScene(win)
        self.real = prefs.view_option("realistic")
        self.tags = prefs.view_option("callouts", True)
        self.iso = prefs.view_option("contours", True)
        self.bodies = prefs.view_option("bodies", True)
        gl.set_projection("orthographic" if prefs.view_option("ortho") else "perspective")
        self.mode = self.button(gl, ChevronToolButton)
        self.more = self.button(gl)
        self.mode.setAccessibleName("Board mode")
        for btn, fill in [(self.mode, self.mode_menu), (self.more, self.more_menu)]:
            btn.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
            menu = QMenu(btn)
            btn.setMenu(menu)
            menu.aboutToShow.connect(fill)
        self.bar = QFrame(gl)
        row = QHBoxLayout(self.bar)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(4)
        self.buttons = {}
        for key, callback in [
            ("dimension", win.view_3d_box.toggle),
            ("style", self.toggle_realistic),
            ("iso", self.toggle_iso),
            ("tags", self.toggle_tags),
            ("arrows", win.show_arrows_box.toggle),
            ("via", win.heatmap_vias_box.toggle),
            ("relief", win._hotkey_toggle_relief),
            ("bodies", self.toggle_bodies),
            ("projection", self.toggle_projection),
            ("fit", win._fit_board_to_view),
        ]:
            btn = self.buttons[key] = self.button(self.bar)
            btn.clicked.connect(callback)
            row.addWidget(btn)
        self.bar.show()
        self.mode.show()
        self.more.hide()
        self.ranges = {}
        self._signature = None
        self.was_solved = None
        self.gl.draw_callouts = self.draw_tags
        self.timer = QTimer(self)
        self.timer.setSingleShot(True)
        self.timer.timeout.connect(self.place)
        for widget in [gl, win._editor_toggle_btn, win._editor_panel, win._sidebar_scroll]:
            widget.installEventFilter(self)
        for box in [win.show_arrows_box, win.heatmap_vias_box, win.view_3d_box]:
            box.toggled.connect(self.sync)
        win.relief_combo.currentIndexChanged.connect(self.sync)
        self.restore()
        self.prepare()
        self.sync()

    def button(self, parent, button_type=QToolButton):
        b = button_type(parent)
        b.setObjectName("canvasAction")
        b.setIconSize(QSize(22, 22))
        b.setFixedHeight(34)
        b.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        return b

    def eventFilter(self, obj, event):
        if event.type() in (
            QEvent.Type.Resize,
            QEvent.Type.Move,
            QEvent.Type.Show,
            QEvent.Type.Hide,
        ):
            self.timer.start(0)
        if obj is self.gl and event.type() == QEvent.Type.Leave:
            self.pin.follow(None)
        return False

    def toggle_realistic(self):
        if self.w._plain_copper and not self.w._editor_mode:
            self.real = not self.real
            prefs.save_view_option("realistic", self.real)
            self.w._render()

    def toggle_iso(self):
        self.iso = not self.iso
        prefs.save_view_option("contours", self.iso)
        self.sync()

    def toggle_tags(self):
        self.tags = not self.tags
        prefs.save_view_option("callouts", self.tags)
        self.sync()
        self.gl.update()

    def toggle_bodies(self):
        self.bodies = not self.bodies
        prefs.save_view_option("bodies", self.bodies)
        self.sync()

    def toggle_projection(self):
        on = self.gl.projection() != "orthographic"
        self.gl.set_projection("orthographic" if on else "perspective")
        prefs.save_view_option("ortho", on)
        self.sync()

    def state(self):
        return {
            "mode": self.w.mode_combo.currentText(),
            "three": self.w.view_3d_box.isChecked(),
            "relief": self.w.relief_combo.currentIndex(),
            "style": self.real,
            "projection": self.gl.projection(),
            "bodies": self.bodies,
            "contours": self.iso,
            "callouts": self.tags,
        }

    def restore(self):
        w = self.w
        saved = (getattr(w._project, "viewer_settings", None) or {}).get("canvas") or {}
        if not isinstance(saved, dict):
            return
        for key, attr in (
            ("style", "real"),
            ("bodies", "bodies"),
            ("contours", "iso"),
            ("callouts", "tags"),
        ):
            if isinstance(saved.get(key), bool):
                setattr(self, attr, saved[key])
        if saved.get("projection") in ("perspective", "orthographic"):
            self.gl.set_projection(saved["projection"])
        with (
            QSignalBlocker(w.view_3d_box),
            QSignalBlocker(w.relief_combo),
            QSignalBlocker(w.mode_combo),
        ):
            three = saved.get("three")
            if isinstance(three, bool) and w.view_3d_box.isChecked() != three:
                w.view_3d_box.setChecked(three)
                self.gl.set_view_mode("3d" if three else "2d")
                self.cube.sync()
            if saved.get("relief") in (0, 1, 2):
                w.relief_combo.setCurrentIndex(saved["relief"])
            if isinstance(saved.get("mode"), str) and w.mode_combo.findText(saved["mode"]) >= 0:
                w.mode_combo.setCurrentText(saved["mode"])
                self.was_solved = None

    def prepare(self):
        w = self.w
        combo = w.mode_combo
        solved = w._has_solve_results() and bool(w._rails)
        thermal = solved and has_temperature_field(w.solution)
        with QSignalBlocker(combo):
            for i in range(combo.count()):
                name = combo.itemText(i)
                item = combo.model().item(i)
                item.setEnabled(name == "Copper" or (thermal if name == "Temperature" else solved))
                if name == "Temperature":
                    item.setToolTip(
                        "" if thermal else "Run an electrothermal solve to display temperatures"
                    )
            if not solved:
                combo.setCurrentText("Copper")
            elif self.was_solved is False or (combo.currentText() == "Temperature" and not thermal):
                combo.setCurrentText("Voltage")
        self.was_solved = solved
        w._plain_copper = combo.currentText() == "Copper" and not w._roi_value_map
        # Board Features' rows follow the picture before the overlays are
        # built: the realistic board's while it is drawn.
        self.scene.sync_panel(self.real and w._plain_copper and not w._editor_mode)
        w.scale_controller.setVisible(solved and not w._plain_copper)
        w._sync_scale_overlay_visible()
        self.ranges.clear()
        signature = (id(w.solution), w._whatif_view, id(w._board_reference_pair()[0]),
                     w._current_selection(), w._roi_key, w.src_ref_box.isChecked())
        if signature != self._signature:
            self.pin.clear()
            self._signature = signature

    def set_field(self, blocks, values, unit):
        self.unit = unit
        for b in blocks:
            part = values[b["v0"] : b["v0"] + b["n_vertices"]][b["used"]]
            if not part.size:
                continue
            name = b["physical"]
            old = self.ranges.get(name, (math.inf, -math.inf, 0))
            self.ranges[name] = (
                min(old[0], float(np.min(part))),
                max(old[1], float(np.max(part))),
                b["z"],
            )

    def mode_menu(self):
        menu = self.mode.menu()
        menu.clear()
        menu.setToolTipsVisible(True)
        w = self.w
        combo = w.mode_combo
        scenario = w._whatif_selected()
        if (w._whatif_view != "base" and w._scenario_comparable(scenario)
                and getattr(w, "_solve_worker", None) is None):
            from fypa.viewer.scenario_mesh import comparable_layers

            if comparable_layers(w._board_reference_pair(), (w.solution, w.metadata)):
                grid = ComparisonGrid(menu, w)
                grid.chosen.connect(self.select)
                return
        for i in range(combo.count()):
            name = combo.itemText(i)
            act = menu.addAction(icon(MODE_ICONS[name], _T()["accent"]), name)
            item = combo.model().item(i)
            act.setEnabled(item.isEnabled())
            act.setToolTip(item.toolTip())
            act.setCheckable(True)
            act.setChecked(i == combo.currentIndex() and not w._roi_value_map)
            act.triggered.connect(lambda checked=False, n=i: self.select(n))

    def select(self, i, view="whatif"):
        current = self.w._whatif_view
        if current != view and (current in COMPARISON_ICONS or view in COMPARISON_ICONS):
            # Change both together. Rendering the intermediate field could
            # leave Swipe or trigger the fallback to Voltage Drop.
            with QSignalBlocker(self.w.mode_combo):
                self.w.mode_combo.setCurrentIndex(i)
            self.w._whatif_set_view(view)
            return
        if self.w._roi_value_map and i == self.w.mode_combo.currentIndex():
            self.w._clear_roi_value_map()
            self.w._render()
        else:
            self.w.mode_combo.setCurrentIndex(i)

    def more_menu(self):
        menu = self.more.menu()
        menu.clear()
        for b in self.buttons.values():
            if not b.isHidden():
                a = menu.addAction(b.icon(), b.text())
                a.setEnabled(b.isEnabled())
                a.triggered.connect(b.click)

    def sync(self, *_):
        w = self.w
        mode = w._current_selection()[2]
        three = w.view_3d_box.isChecked()
        copper = w._plain_copper
        editing = w._editor_mode
        solved = self.was_solved and not copper
        t = _T()
        sheet = """
        QToolButton#canvasAction {{background:{bg_alt};color:{fg};border:1px solid {border};
          padding:3px 7px;border-radius:7px;}}
        QToolButton#canvasAction:hover {{background:{bg_hover_strong};border-color:{accent};}}
        QToolButton#canvasAction:checked {{background:{bg_selection};border-color:{accent_btn};}}
        QToolButton#canvasAction:disabled {{color:{fg_dim};}}
        QToolButton#canvasAction::menu-indicator {{width:0;}}
        """.format(**t)
        if self.mode.styleSheet() != sheet:
            for widget in (self.mode, self.more, self.bar):
                widget.setStyleSheet(sheet)
        ref = w._board_reference_scenario()
        against = ref.name if ref else "Base design"
        prefix = {"swipe": f"Swipe against {against} · ",
                  "diff": f"Change from {against} · "}.get(w._whatif_view, "")
        self.mode.setText(mode + ((" · " + str(w._roi_key)) if w._roi_value_map else ""))
        self.mode.setToolTip(plain(prefix + self.mode.text() + "  (M / Shift+M)"))
        self.mode.setAccessibleName("Board mode, " + prefix + self.mode.text())
        self.mode.setIcon(icon(MODE_ICONS[mode], t["accent"]))
        marker = COMPARISON_ICONS.get(w._whatif_view)
        self.mode.set_trailing_icon(icon(marker, t["accent"]) if marker else None)
        self.more.setIcon(icon("more", t["fg_muted"]))
        self.more.setToolTip("More canvas controls")
        self.more.setAccessibleName("More canvas controls")

        def show(key, glyph, name, visible=True, checked=None, tip=None):
            b = self.buttons[key]
            b.setVisible(bool(visible))
            b.setText(name)
            b.setAccessibleName(name)
            b.setToolTip(plain(tip or name))
            b.setCheckable(checked is not None)
            b.setChecked(bool(checked))
            b.setIcon(icon(glyph, t["accent" if checked else "fg_muted"]))

        show(
            "dimension",
            "cube" if three else "square",
            "3D" if three else "2D",
            tip="Switch to 2D (2)" if three else "Switch to 3D (3)",
        )
        show(
            "style",
            "plated_board" if self.real else "offset_layers",
            "Realistic" if self.real else "Layers",
            copper and not editing,
            tip="Switch between Layers and Realistic (R)",
        )
        active = w._selected_layer or next(iter(self.ranges), None)
        fill = dict(w._layer_fill_buttons).get(active)
        limits = self.ranges.get(active) if fill is None or fill.isSolid() else None
        can_trace = mode in ("Voltage", "Voltage Drop", "Temperature") and not editing
        valid = bool(
            can_trace and limits and limits[1] > limits[0] and all(math.isfinite(x) for x in limits)
        )
        if valid and self.iso:
            self.gl.set_isotherms(limits[2], limits[:2])
        else:
            self.gl.set_isotherms()
        show(
            "iso",
            "contours" if self.iso else "contours_off",
            "Isotherms" if mode == "Temperature" else "Contours",
            can_trace,
            self.iso,
            "Ten contours on the active layer"
            if valid
            else "Choose a filled layer with varying values",
        )
        self.buttons["iso"].setEnabled(valid)
        show(
            "tags",
            "tag" if self.tags else "tag_off",
            "Callouts",
            solved and not three and not editing,
            self.tags,
        )
        can_arrow = solved and not editing and self.gl.relief_z_span() == 0.0
        show(
            "arrows",
            "arrows",
            "Current arrows",
            can_arrow,
            w.show_arrows_box.isChecked(),
            "Current arrows (A)",
        )
        for widget in (w.arrow_spacing_label, w.arrow_spacing_slider):
            widget.setVisible(bool(can_arrow and w.show_arrows_box.isChecked()))
        show(
            "via",
            "barrel",
            "Via heatmap",
            three and solved,
            w.heatmap_vias_box.isChecked(),
            "Via heatmap (V)",
        )
        relief = w.relief_combo.currentIndex()
        show(
            "relief",
            ("relief_flat", "relief_layers", "relief_shared")[relief],
            ("Relief off", "Layer relief", "Full relief")[relief],
            three and solved,
            tip="Cycle relief (Z)",
        )
        parts = bool(
            (w.metadata or {}).get("components")
            or getattr(
                getattr(getattr(w, "_loaded_project", None), "extracted", None),
                "component_bodies",
                (),
            )
        )
        show(
            "bodies",
            "chip" if self.bodies else "chip_hidden",
            "Bodies",
            three and parts and not editing,
            self.bodies,
        )
        ortho = self.gl.projection() == "orthographic"
        show(
            "projection",
            "focus_parallel" if ortho else "focus_fan",
            "Orthographic" if ortho else "Perspective",
            three,
        )
        show("fit", "fit", "Fit")
        self.scene.update(self.real and copper and not editing, three, self.bodies and not editing)
        self.results.refresh(bool(solved and not editing), mode)
        self.place()

    def place(self):
        w = self.w
        width = self.gl.width() - int(self.gl._legend_right_inset)
        legend = self.gl._overlay_top_right_legend
        right = width - 8
        if legend:
            right -= max(self.gl.fontMetrics().horizontalAdvance(r.label) for r in legend) + 55
        left = (
            max(
                (
                    b.geometry().right()
                    for b in (
                        w._editor_toggle_btn,
                        w._editor_add_source_btn,
                        w._editor_add_sink_btn,
                    )
                    if not b.isHidden()
                ),
                default=4,
            )
            + 8
        )
        captions = prefs.view_option("captions") and width > 680
        text, image = (
            Qt.ToolButtonStyle.ToolButtonTextBesideIcon,
            Qt.ToolButtonStyle.ToolButtonIconOnly,
        )
        for b in self.buttons.values():
            b.setToolButtonStyle(text if captions and b is not self.buttons["dimension"] else image)
        self.mode.setToolButtonStyle(text)
        room = right - left
        if self.bar.sizeHint().width() + self.mode.sizeHint().width() + 6 > room:
            for b in self.buttons.values():
                b.setToolButtonStyle(image)
        if self.bar.sizeHint().width() + self.mode.sizeHint().width() + 6 > room:
            self.mode.setToolButtonStyle(image)
        self.mode.adjustSize()
        self.mode.move(left, 12)
        self.mode.raise_()
        start = self.mode.geometry().right() + 6
        self.bar.adjustSize()
        overflow = self.bar.width() > right - start
        self.bar.setVisible(not overflow)
        self.more.setVisible(overflow)
        self.more.adjustSize()
        tool = self.more if overflow else self.bar
        x = max(start, min((width - tool.width()) // 2, right - tool.width()))
        tool.move(left, 54) if x + tool.width() > right else tool.move(x, 12)
        tool.raise_()
        self.cube.sync()
        for name, item in w._layer_list_items.items():
            row = w.layer_list.itemWidget(item)
            peak = row.findChild(QLabel, "layerPeak") if row else None
            if peak is None:
                continue
            values = self.ranges.get(name)
            visible = bool(
                values
                and not w._solve_stale
                and w.layer_list.width() >= 280
                and w.mode_combo.currentText() != "Via Current"
            )
            if visible:
                val = values[0 if w.mode_combo.currentText() == "Voltage Drop" else 1]
                peak.setText(f"{val:.4g} {self.unit}")
            peak.setVisible(visible)

    def draw_tags(self, p):
        if not self.tags or self.buttons["tags"].isHidden() or self.w._solve_stale:
            return
        bounds = QRectF(self.gl.rect()).adjusted(12, 65, -12, -48)
        used = [
            QRectF(widget.geometry()).adjusted(-6, -6, 6, 6)
            for widget in (
                self.w._scale_overlay,
                getattr(self.w, "_find_bar", None),
                getattr(self.w, "_whatif_banner", None),
                self.w._whatif_btn,
                getattr(self.w, "_cursor_tooltip_label", None),
                self.more,
            )
            if widget and widget.isVisible()
        ]
        if self.gl._overlay_top_right_legend:
            used.append(
                QRectF(
                    bounds.right() - 230, 0, 250, 60 + 24 * len(self.gl._overlay_top_right_legend)
                )
            )
        labels = set()
        p.save()
        try:
            for row in self.results.markers():
                text = row["label"]
                if not text or text in labels:
                    continue
                x, y = self.gl.world_to_screen(row["x_mm"], row["y_mm"])
                if not bounds.contains(QPointF(x, y)):
                    continue
                width = p.fontMetrics().horizontalAdvance(text) + 16
                for dx, dy in [(48, -38), (-48, -38), (48, 38), (-48, 38)]:
                    box = QRectF(x + dx - (width if dx < 0 else 0), y + dy - 12, width, 24)
                    if bounds.contains(box) and not any(box.intersects(b) for b in used):
                        break
                else:
                    continue
                labels.add(text)
                used.append(box.adjusted(-4, -4, 4, 4))
                p.setPen(QPen(QColor(_T()["fg"]), 1))
                p.drawLine(QPointF(x, y), box.center())
                p.setBrush(QColor(_T()["bg_alt"]))
                p.drawRoundedRect(box, 5, 5)
                p.drawText(box, Qt.AlignmentFlag.AlignCenter, text)
                if len(labels) >= 12:
                    break
        finally:
            p.restore()
