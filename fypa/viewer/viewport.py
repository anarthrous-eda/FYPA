"""Fixed-scale viewport, mouse hover, 3D view toggle and keyboard hotkeys."""
from __future__ import annotations

import numpy as np
from PySide6.QtGui import QKeySequence, QShortcut

from fypa.via_kinds import BOARD_VIA_KINDS, via_record_kind
from fypa.viewer.diagnostics import _apply_mesh_failure_highlights
from fypa.viewer.display import _build_cmap_lut, _VIA_CURRENT_MODE, from_bottom
from fypa.viewer.overlays import _rec_slot_tuple


class _ViewportMixin:
    """Fixed-scale viewport, mouse hover, 3D view toggle and keyboard hotkeys."""

    # --- CAD-style fixed-scale viewport (via GLMeshViewer) -----------------

    def _sync_navlib_frame_bounds(self) -> None:
        """Keep NavLib Fit framing in sync with the board-outline box."""
        if self._gl_viewer is None:
            return
        self._gl_viewer.set_navlib_frame_bounds(
            self._board_outline_bounds() or self._data_bounds,
        )

    def _fit_board_to_view(self) -> None:
        """User-triggered fit - frames board outline (or mesh) with margin."""
        if self._gl_viewer is None or not self._gl_viewer.isVisible():
            return
        self._sync_navlib_frame_bounds()
        bounds = self._board_outline_bounds() or self._data_bounds
        if bounds is None:
            return
        if self.view_3d_box.isChecked():
            self._gl_viewer.fit_3d_view()
        else:
            self._gl_viewer.fit_to_bounds(*bounds, padding=1.08)

    def _fit_board_to_canvas(self) -> None:
        """Frame the board in the GL canvas, with a little margin, centred -
        the one-time fit applied when a design is first shown. No-op after
        it succeeds, so the user's pan/zoom is preserved thereafter.

        Frames the board *outline* when the design carries one, so the whole
        board edge is in view rather than just the copper that happens to be
        meshed (the outline usually sits a hair outside the copper, and
        gerber imports push no FEM mesh at all). Falls back to the mesh data
        bounds otherwise.

        Gated on the canvas actually being on-screen: the first ``_render``
        runs from ``__init__`` *before* the window is shown, when the GL
        widget still has its pre-layout default size - fitting then yields a
        wildly wrong (zoomed-out) scale. While not yet visible we leave
        ``_need_initial_fit`` set so the first real GL resize (from show /
        maximise) re-drives this via ``_on_gl_view_changed`` at the correct
        size. Guarded against re-entry from the synchronous ``viewChanged``
        signal that the fit emits.
        """
        if (not self._need_initial_fit or self._gl_viewer is None
                or not self._gl_viewer.isVisible()):
            return
        failures = (self.metadata or {}).get("mesh_failures") or []
        if failures:
            self._need_initial_fit = False
            if not getattr(self, "_mesh_failures_highlighted", False):
                self._mesh_failures_highlighted = True
                _apply_mesh_failure_highlights(self)
            return
        bounds = self._board_outline_bounds() or self._data_bounds
        if bounds is None:
            return
        self._suppress_view_changed = True
        try:
            self._sync_navlib_frame_bounds()
            self._gl_viewer.fit_to_bounds(*bounds, padding=1.08)
            _, _, self._mm_per_pixel = self._gl_viewer.view_center_scale()
        finally:
            self._suppress_view_changed = False
        self._need_initial_fit = False

    def _board_outline_bounds(
        self,
    ) -> tuple[float, float, float, float] | None:
        """Axis-aligned bounding box of the board-outline polyline, or
        ``None`` when the design has no usable outline."""
        points = (self.metadata or {}).get("board_outline") or []
        if len(points) < 3:
            return None
        ring = np.asarray(points, dtype=np.float64)
        if ring.ndim != 2 or ring.shape[1] < 2 or not np.isfinite(ring).all():
            return None
        return (float(ring[:, 0].min()), float(ring[:, 0].max()),
                float(ring[:, 1].min()), float(ring[:, 1].max()))

    def _on_gl_view_changed(self) -> None:
        """GLMeshViewer fired a view-change (pan/zoom/resize) signal.

        Two cases:

        * **Deferred initial fit**: ``_render`` ran before Qt had sized
          the widget, so the initial ``_fit_board_to_canvas`` used a
          stale size. The first real resize triggers this signal - we
          re-fit now that ``self.width()/height()`` are correct.
        * **User pan / zoom / window resize**: just cache the new
          mm-per-pixel so future code (e.g. window-resize handlers) can
          preserve the user's chosen zoom CAD-style.
        """
        if self._suppress_view_changed or self._gl_viewer is None:
            return
        if self._need_initial_fit:
            # Now that the canvas is on-screen at its real size, run (or
            # re-run) the one-time board fit. Self-guards on visibility and
            # available bounds, so this is a cheap no-op until both hold -
            # and gerber imports (no mesh ``_data_bounds``) still fit via
            # their board outline.
            self._fit_board_to_canvas()
            return
        _, _, mpp = self._gl_viewer.view_center_scale()
        if mpp > 0:
            self._mm_per_pixel = mpp
        # Arrows are anchored to layer bounds (not screen pixels), so
        # pan / zoom / 3D dolly don't change their world-space positions
        # - no rebuild needed on view change.

    def _on_arrows_toggled(self, checked: bool) -> None:
        """Arrow checkbox flipped - show/hide the density control and
        push the overlay (or clear it). Cheap; doesn't trigger a full
        _render."""
        self.arrow_spacing_label.setVisible(checked)
        self.arrow_spacing_slider.setVisible(checked)
        self._refresh_arrows()

    def _on_arrow_density_changed(self, value: int) -> None:
        """Live update of the arrow-density label, with a debounced
        rebuild so dragging the slider doesn't trigger a full meshgrid
        + trifinder pass on every intermediate value."""
        self.arrow_spacing_label.setText(f"Arrow density: {value}")
        if (not self.show_arrows_box.isChecked()
                or self._gl_viewer is None):
            return
        from PySide6.QtCore import QTimer
        timer = getattr(self, "_arrow_density_timer", None)
        if timer is None:
            timer = QTimer(self)
            timer.setSingleShot(True)
            timer.timeout.connect(self._refresh_arrows)
            self._arrow_density_timer = timer
        timer.start(80)

    def _via_marker_diameter_mm(self, entry: dict) -> float:
        """Physical diameter (mm) used to size a via / PTH marker dot.

        Drill diameter preferred - the same convention as the 3D via
        cylinders (:meth:`_push_via_cylinders`) and the Via Current
        overlay (the drill bore is the current-carrying barrel). Falls
        back to the outer pad diameter, then to
        :data:`_VIA_MARKER_FALLBACK_DIAM_MM` when neither is present."""
        drill = float(entry.get("hole_diameter_mm") or 0.0)
        if drill > 0.0:
            return drill
        outer = float(entry.get("diameter_mm") or 0.0)
        if outer > 0.0:
            return outer
        return self._VIA_MARKER_FALLBACK_DIAM_MM

    def _build_via_span_labels(self, rail_members: set[str]) -> list[dict]:
        """Per-via ``"1:8"`` / ``"1:2"`` text labels, anchored at the via's
        centre. Filters vias the same way the via markers do (span touches
        any visible layer, rail-member net), then formats the span using
        copper-layer ranks (1-based top→bottom). Text height is sized to
        sit inside the drill barrel so the label visually lives in the via.

        Returns label dicts in the format accepted by
        :meth:`gl_mesh_viewer.GLMeshViewer.set_overlay_labels`.
        """
        if self.metadata is None:
            return []
        visible_phys = self._visible_layers()
        target_layer_ids: set[int] = {
            lid for lid in
            (self._phys_name_to_layer_id.get(p) for p in visible_phys)
            if lid is not None
        }
        copper_layer_ids = set(self._visible_all_copper_layer_ids().keys())
        if not target_layer_ids and not copper_layer_ids:
            return []
        id_to_phys = {v: k for k, v in self._phys_name_to_layer_id.items()}
        labels: list[dict] = []
        seen: set[tuple[float, float]] = set()
        # A via kind whose Board Features sub-row is hidden draws no via,
        # so it gets no label either.
        kind_state = self._via_kind_states()
        for v in self.metadata.get("vias", []):
            ls = v.get("layer_start")
            le = v.get("layer_end")
            if ls is None or le is None:
                continue
            if kind_state.get(self._via_kind(v), (None,))[0] is None:
                continue
            lo, hi = (ls, le) if ls <= le else (le, ls)
            # Match the marker / cylinder rule: primary-eye visibility
            # requires the rail filter; all-copper (second eye) visibility
            # bypasses it. See :meth:`_push_via_cylinders`.
            net = v.get("net", "")
            rail_ok = (
                bool(rail_members) and net in rail_members
                and any(lo <= lid <= hi for lid in target_layer_ids)
            )
            copper_ok = any(lo <= lid <= hi for lid in copper_layer_ids)
            if not (rail_ok or copper_ok):
                continue
            x = float(v.get("x_mm", 0.0))
            y = float(v.get("y_mm", 0.0))
            key = (x, y)
            if key in seen:
                continue
            seen.add(key)
            start_phys = id_to_phys.get(ls)
            end_phys = id_to_phys.get(le)
            start_rank = self._phys_stackup_rank.get(start_phys, 0)
            end_rank = self._phys_stackup_rank.get(end_phys, 0)
            top_n = min(start_rank, end_rank) + 1
            bot_n = max(start_rank, end_rank) + 1
            text = f"{top_n}:{bot_n}"
            diam = self._via_marker_diameter_mm(v)
            # Height ≈ 55% of the drill barrel - comfortably inside the
            # marker dot / cylinder cap, with room for a 2-digit:2-digit
            # label on 10+ layer stacks.
            height_mm = max(0.05, 0.55 * diam)
            # Keep the span text in stack order while its anchor follows
            # the near end of the cylinder as the camera turns.
            top_phys, bottom_phys = start_phys, end_phys
            if start_rank > end_rank:
                top_phys, bottom_phys = end_phys, start_phys
            labels.append({
                "x": x,
                "y": y,
                "z": self._layer_z_for(top_phys) if top_phys else 0.0,
                "bottom_z": self._layer_z_for(bottom_phys) if bottom_phys else 0.0,
                "text": text,
                "color": "#ffffff",
                "height_mm": height_mm,
                "rotation_deg": 0.0,
                "center": True,
                "on_top": True,
            })
        return labels

    def _collect_via_positions(self, target_layer_id: int | None,
                               rail_members: set[str], *,
                               rail_scoped: bool = True,
                               kinds: set[str] | None = None,
                               ) -> tuple[list[float], list[float],
                                          list[float]]:
        """Vias whose span includes ``target_layer_id``. Returns parallel
        xs/ys lists plus each via's physical diameter (mm) so the marker
        overlay can size the orange dot to the real via footprint.

        ``kinds`` narrows it to those via kinds (through / blind / buried /
        micro); ``None`` takes every kind.

        ``rail_scoped`` selects which eye is asking:

        * ``True`` (first-column / heatmap eye) - only vias whose net is on
          a visible rail show. With no rail visible (``rail_members`` empty)
          nothing shows: the heatmap eye carries no rail to scope to, so it
          must not fall through to "show every via".
        * ``False`` (second-column / all-copper eye) - the rail filter is
          bypassed entirely; every via crossing the layer shows.
        """
        if target_layer_id is None or self.metadata is None:
            return [], [], []
        idx = self._via_position_index()
        if idx is None:
            return [], [], []
        mask = (idx["lo"] <= target_layer_id) & (target_layer_id <= idx["hi"])
        if rail_scoped:
            mask &= self._via_net_mask(idx, rail_members)
        if kinds is not None:
            mask &= np.isin(idx["kind"], [BOARD_VIA_KINDS.index(k)
                                          for k in kinds])
        if self._editor_focus_active():
            mask &= self._via_net_mask(idx, self._editor_focus_nets)
        return (idx["x"][mask].tolist(), idx["y"][mask].tolist(),
                idx["d"][mask].tolist())

    @staticmethod
    def _via_net_mask(idx: dict, members) -> np.ndarray:
        """Per-via "its net is in ``members``" mask. The marker pass asks
        once per visible layer with the same set, so the last answer is
        kept."""
        key = frozenset(members)
        memo = idx.get("_memo")
        if memo is None or memo[0] != key:
            nets = idx["nets"]
            per_net = np.fromiter((n in key for n in nets),
                                  dtype=bool, count=len(nets))
            memo = idx["_memo"] = (key, per_net[idx["net"]])
        return memo[1]

    def _via_kind_index(self) -> dict[int, str]:
        """``id(record) -> kind`` for every ``metadata["vias"]`` record.
        Rebuilt when the metadata's via list is replaced."""
        md = getattr(self, "metadata", None) or {}
        vias = md.get("vias") or []
        cached = getattr(self, "_via_kind_cache", None)
        if (cached is not None and cached[0] is vias
                and cached[1] == len(vias)):
            return cached[2]
        # Copper layer ids, top to bottom. A Gerber import carries no
        # enabled-layer list, but its stackup rows are the same thing.
        layers = list(md.get("enabled_copper_layer_ids")
                      or [row["layer_id"] for row in md.get("stackup", [])])
        index = {id(v): via_record_kind(v, layers) for v in vias}
        self._via_kind_cache = (vias, len(vias), index)
        return index

    def _via_kind(self, rec: dict) -> str:
        """Kind (through / blind / buried / micro) of one via record."""
        return self._via_kind_index().get(id(rec), "through")

    def _via_kind_counts(self) -> dict[str, int]:
        """How many vias of each kind the board has, in
        :data:`BOARD_VIA_KINDS` order; kinds it has none of are left out."""
        counts: dict[str, int] = {}
        for kind in self._via_kind_index().values():
            counts[kind] = counts.get(kind, 0) + 1
        return {k: counts[k] for k in BOARD_VIA_KINDS if k in counts}

    def _via_position_index(self) -> dict | None:
        """Column arrays over ``metadata['vias']`` (span, position, marker
        diameter, net) so the per-layer via filter is a few array masks
        rather than a Python loop over every via for every visible layer.
        Rebuilt when the metadata's via list is replaced."""
        vias = self.metadata.get("vias") or []
        cached = getattr(self, "_via_position_index_cache", None)
        if (cached is not None and cached[0] is vias
                and cached[1] == len(vias)):
            return cached[2]
        lo: list = []
        hi: list = []
        xs: list[float] = []
        ys: list[float] = []
        ds: list[float] = []
        kind_codes: list[int] = []
        net_ids: list[int] = []
        nets: list = []
        net_index: dict = {}
        for v in vias:
            ls = v.get("layer_start")
            le = v.get("layer_end")
            if ls is None or le is None:
                continue
            lo.append(min(ls, le))
            hi.append(max(ls, le))
            xs.append(v.get("x_mm", 0.0))
            ys.append(v.get("y_mm", 0.0))
            ds.append(self._via_marker_diameter_mm(v))
            kind_codes.append(BOARD_VIA_KINDS.index(self._via_kind(v)))
            net = v.get("net")
            ni = net_index.get(net)
            if ni is None:
                ni = net_index[net] = len(nets)
                nets.append(net)
            net_ids.append(ni)
        idx = {
            "lo": np.asarray(lo, dtype=np.float64),
            "hi": np.asarray(hi, dtype=np.float64),
            "x": np.asarray(xs, dtype=np.float64),
            "y": np.asarray(ys, dtype=np.float64),
            "d": np.asarray(ds, dtype=np.float64),
            "kind": np.asarray(kind_codes, dtype=np.int64),
            "net": np.asarray(net_ids, dtype=np.int64),
            "nets": nets,
        } if lo else None
        self._via_position_index_cache = (vias, len(vias), idx)
        return idx

    def _focus_hides_net(self, net: str | None) -> bool:
        """Net-name-only form of :meth:`_editor_focus_hides`, for the
        annotations that carry a net but no polygon to test by identity
        (via and PTH dots). A focus on synthetic copper holds no real net
        name, so it hides all of them - none of them is the copper the user
        asked to see."""
        if not self._editor_focus_active():
            return False
        return net not in self._editor_focus_nets

    def _collect_pth_positions(self, target_layer_id: int | None,
                               rail_members: set[str], *,
                               rail_scoped: bool = True,
                               ) -> tuple[list[float], list[float],
                                          list[float],
                                          list[tuple[float, float, float, bool]
                                               | None]]:
        """Plated-through-hole pads whose span includes ``target_layer_id``.
        Mirrors :meth:`_collect_via_positions` (xs/ys + physical diameter mm,
        and the same ``rail_scoped`` first-/second-eye semantics); PTHs span
        the full enabled stack so every visible copper layer hits the same
        set of pads (the marker-builder dedups across layers).

        Also returns a parallel ``slots`` list: each entry is the pad's
        ``(length_mm, width_mm, rotation_deg)`` obround drill, or ``None`` for
        a round bore - so the 2D marker can draw a slotted PTH as a capsule."""
        if target_layer_id is None or self.metadata is None:
            return [], [], [], []
        xs: list[float] = []
        ys: list[float] = []
        diams: list[float] = []
        slots: list[tuple[float, float, float, bool] | None] = []
        for p in self.metadata.get("pths", []):
            ls = p.get("layer_start")
            le = p.get("layer_end")
            if ls is None or le is None:
                continue
            lo, hi = (ls, le) if ls <= le else (le, ls)
            if not (lo <= target_layer_id <= hi):
                continue
            if rail_scoped and p.get("net") not in rail_members:
                continue
            if self._focus_hides_net(p.get("net")):
                continue
            xs.append(p.get("x_mm", 0.0))
            ys.append(p.get("y_mm", 0.0))
            diams.append(self._via_marker_diameter_mm(p))
            slots.append(_rec_slot_tuple(p))
        return xs, ys, diams, slots

    def _on_colormap_changed(self, cmap_name: str) -> None:
        """The colour-scale dropdown picked a new scheme. Recolour every
        heatmapped surface - *without* the full :meth:`_render` rebuild.

        A scheme change touches no geometry and no scalar values: the
        copper mesh recolours on the GPU straight from the 1-D LUT texture
        (the ``set_colormap`` push below), and the gradient strip is
        repainted by the ScaleController itself. The only CPU-side work
        left is re-baking the overlays that carry baked LUT colours - stub
        copper, series bars and (in 3D / Via Current) the via cylinders -
        which :meth:`_recolor_overlays` handles. Skipping ``_render`` here
        avoids rebuilding the rail mesh batch, re-uploading the vertex
        buffers and recomputing the colour-scale range on every toggle.

        In Via Current mode the copper keeps its flat-grey LUT
        (``_gl_cmap_kind == "neutral"``) - only the via overlays recolour.
        """
        if cmap_name == self._cmap_name:
            return
        self._cmap_name = cmap_name
        self._sync_heatmap_tab_bar()
        # Re-push the copper-mesh LUT when the data ramp is the live one.
        # _ensure_gl_cmap would no-op here (kind unchanged), so push direct.
        if self._gl_cmap_kind == "data" and self._gl_viewer is not None:
            self._gl_viewer.set_colormap(_build_cmap_lut(self._cmap_name))
        self._recolor_overlays()

    def _recolor_overlays(self) -> None:
        """Re-push only the overlays whose colours are baked CPU-side from
        the active colour scheme: stub copper, series-component bars and
        (in 3D / Via Current) the via cylinders.

        This is the colour-scheme counterpart of
        :meth:`_reshade_baked_via_overlays` (used by the scale-slider
        path); it additionally covers the stub and series-bar overlays,
        which also carry baked LUT colours. The copper mesh is *not*
        touched here - it recolours from the GPU LUT texture alone.
        """
        if self._gl_viewer is None:
            return
        phys_list, rails, mode = self._current_selection()
        if not phys_list or not rails:
            return
        is_via_current = (mode == _VIA_CURRENT_MODE)
        # 2D Via Current bakes its per-via colours into the marker
        # overlay, which only refreshes cleanly through the full render
        # path (same reason _reshade_baked_via_overlays falls back here).
        if is_via_current and not self.view_3d_box.isChecked():
            self._render()
            return
        drop_refs = self._last_drop_refs
        # Stub copper carries baked LUT colours only when "colour by V"
        # is active; otherwise it's flat grey and the scheme change can't
        # touch it - skip the (geometry-rebuilding) re-push in that case.
        if self._stubs_coloured_by_voltage(mode):
            self._push_stubs(phys_list, rails, mode=mode,
                             drop_refs=drop_refs)
        # Series-component bars always carry a baked LUT gradient.
        self._push_series_bars(phys_list, rails, mode,
                               drop_refs=drop_refs)
        # Via cylinders (3D) carry baked LUT colours only when the
        # heatmap is painted onto them - Via Current mode, or any mode
        # with the Heatmap-vias toggle on. Otherwise they're solid orange.
        heatmap_vias = (
            getattr(self, "heatmap_vias_box", None) is not None
            and self.heatmap_vias_box.isChecked()
        )
        if self.view_3d_box.isChecked() and (is_via_current or heatmap_vias):
            self._push_via_cylinders(phys_list, rails, mode=mode)

    def _on_scale_range_changed(self, vmin: float, vmax: float) -> None:
        """ScaleController emitted a new clamp - push it to the GL viewer
        as a uniform update. Instant for the copper mesh (just a uniform);
        the via overlays in Via Current mode and the cylinder heatmap in
        other modes hold per-vertex baked colours that *don't* react to
        the uniform, so when one of those is active we also re-bake the
        affected overlay against the new range."""
        if vmax <= vmin:
            vmax = vmin + 1e-12
        self._vmin, self._vmax = vmin, vmax
        if self._gl_viewer is not None:
            # GL values were uploaded in _gl_scale space - the level
            # clamp must travel through the same transform to match.
            self._gl_viewer.set_levels(float(self._gl_scale(vmin)),
                                        float(self._gl_scale(vmax)))
            # The relief height follows the colour window, so markers
            # sitting on the surface must follow it too - and so must the
            # values along the relief axis.
            if self._gl_viewer.relief_z_span() > 0.0:
                self._schedule_relief_marker_refresh()
                self._push_relief_axis()
        self._reshade_baked_via_overlays()

    def _apply_via_no_current_opacity(self, alpha: float) -> None:
        """Live-apply the "No-current via opacity" Settings knob: store the
        alpha and re-push the 3D via cylinders so the fade updates without a
        re-solve. The fade is a 3D-cylinder-only effect, so there's nothing
        to refresh in 2D."""
        self._via_dead_section_alpha = min(1.0, max(0.0, float(alpha)))
        if getattr(self, "_gl_viewer", None) is None:
            return
        view_box = getattr(self, "view_3d_box", None)
        if view_box is None or not view_box.isChecked():
            return
        phys_list, rails, _ = self._current_selection()
        if not phys_list or not rails:
            return
        self._push_via_cylinders(
            phys_list, rails, mode=self.mode_combo.currentText())

    def _reshade_baked_via_overlays(self) -> None:
        """Re-push the via cylinders / 2D markers when their colours
        come from a baked LUT lookup (Via Current mode, or any other
        mode with the Heatmap-vias toggle on). Called after the user
        manipulates the scale slider, since the GL viewer's levels
        uniform only re-shades the copper mesh.

        2D Via Current goes through the full :meth:`_render` so the
        marker overlay refreshes via the same path the 2D↔3D toggle
        uses - calling just :meth:`_update_markers_and_legend` in
        isolation wasn't enough on some Qt builds (the paint event
        coalesced behind the GL viewer's pending state and the
        markers stayed at their previous colours until something
        heavier kicked a full repaint).
        """
        mode = self.mode_combo.currentText()
        is_via_current = (mode == _VIA_CURRENT_MODE)
        heatmap_vias = (getattr(self, "heatmap_vias_box", None) is not None
                        and self.heatmap_vias_box.isChecked())
        if not (is_via_current or heatmap_vias):
            return
        phys_list, rails, _ = self._current_selection()
        if not phys_list or not rails:
            return
        if self.view_3d_box.isChecked():
            self._push_via_cylinders(phys_list, rails, mode=mode)
        elif is_via_current:
            self._render()

    # --- Mouse hover (GLMeshViewer signal) ----------------------------------

    # --- 3D view toggle ------------------------------------------------------

    # Fallback uniform spacing (mm) when the stackup metadata doesn't
    # carry per-layer thicknesses. Used only when ``_phys_z_mm`` lacks
    # an entry for the requested layer.
    _LAYER_Z_SPACING_MM: float = 0.4
    # How far (pre-exaggeration mm) board features (NPTH, pads, silk,
    # components, designators) hover above/below the outer copper in 3D.
    # Capped small so they hug the surface - on a 2-layer board the mean
    # layer pitch equals the whole board thickness, which would otherwise
    # float them a full board-thickness off each face.
    _FEATURE_LIFT_MM: float = 0.005
    # Copper "plate" thickness in 3D mode (pre-exaggeration mm). Picked
    # at ~25% of the layer spacing so the copper looks like a visible
    # plate from oblique angles without dominating the layer gaps.
    # Each layer's flat mesh is extruded into a prism of this thickness
    # in 3D; 2D mode renders the flat mesh untouched.
    _COPPER_THICKNESS_MM: float = 0.0025

    def _layer_z_for(self, phys: str) -> float:
        """World-z (in mm, pre-exaggeration) for a given physical layer.
        Top of the stackup is z=0; lower layers go negative. Prefers the
        cumulative copper + dielectric centreline from the stackup
        metadata; falls back to rank × ``_LAYER_Z_SPACING_MM`` only when
        the layer is missing from the stackup."""
        z = self._phys_z_mm.get(phys)
        if z is not None:
            return z
        rank = self._phys_stackup_rank.get(phys, 0)
        return -rank * self._LAYER_Z_SPACING_MM

    # Distance in front of the visible face for the selected layer in 2D.
    _SELECTED_LAYER_2D_LIFT_MM: float = 1.0

    def _layer_render_z(self, phys: str) -> float:
        """Effective world-z used for GL submission. In 2D mode the
        selected (active) physical layer is brought in front of the stack
        so the GL_LEQUAL depth test makes it paint above every
        other layer regardless of its real stackup position; everywhere
        else (3D mode, or no selection) this is identical to
        :meth:`_layer_z_for`. Keeping the physical z untouched in 3D is
        deliberate - vias and the per-layer cylinder spans rely on the
        real stackup z lining up across calls."""
        if (phys == getattr(self, "_selected_layer", None)
                and getattr(self, "view_3d_box", None) is not None
                and not self.view_3d_box.isChecked()):
            if from_bottom(self):
                bottom = self._layer_z_for(self._physicals[-1]) if self._physicals else 0.0
                return bottom - self._SELECTED_LAYER_2D_LIFT_MM
            top_z = (self._layer_z_for(self._physicals[0])
                     if self._physicals else 0.0)
            return top_z + self._SELECTED_LAYER_2D_LIFT_MM
        return self._layer_z_for(phys)

    def _on_view_3d_toggled(self, checked: bool) -> None:
        """Switch the GL viewer between 2D and 3D modes and re-render so
        the per-vertex z values get re-built for the new mode (zeros in
        2D, layer-rank-derived in 3D).

        The ``_preserve_view_on_toggle`` flag (set by the Ctrl+Alt+2/3
        hotkeys) tells us the GL viewer's mode has already been switched
        via :meth:`gl_mesh_viewer.set_view_mode_preserving` - skip the
        standard re-fit path so the preserved camera survives.
        """
        if checked:
            # What-If via punching is 2D only.
            disarm = getattr(self, "_whatif_punch_disarm", None)
            if disarm is not None:
                disarm()
        if not getattr(self, "_preserve_view_on_toggle", False):
            self._gl_viewer.set_view_mode("3d" if checked else "2d")
        self._sync_relief_controls()
        self._position_view_mode_tag()
        # _render rebuilds arrows internally so they get re-emitted with
        # (N, 3) z-lifted vertices in 3D or flat (N, 2) in 2D.
        self._render_with_busy_popup()

    def _on_layer_spacing_changed(self, value: int) -> None:
        """Live update of the 3D vertical-exaggeration uniform - affects
        both the mesh-layer separation and the via cylinder length.
        Cheap (one uniform), no mesh rebuild, so dragging stays smooth."""
        self._gl_viewer.set_vertical_exaggeration(float(value))
        self.layer_spacing_label.setText(f"Layer spacing: {value}×")
        # The relief lift is fixed in displayed mm, so its pre-exaggeration
        # span changes with the spacing - re-seat the markers on it.
        if self._gl_viewer.relief_z_span() > 0.0:
            self._schedule_relief_marker_refresh()

    # --- Relief view ----------------------------------------------------------
    #
    # The copper mesh is lifted in the vertex shader to
    # ``relief_layer_z(layer_z) + relief_z_span * clamp((v - lo)/(hi - lo))``
    # (see gl_mesh_viewer._VERTEX_SHADER_SRC). relief_layer_z is the layer's
    # own plane in the per-layer relief and (almost) one common base in the
    # ignoring-layers relief. Everything on the CPU side that has to agree
    # with that surface - the hover ray-pick and the SOURCE / SINK markers -
    # goes through _relief_surface_z / the GL viewer's relief_layer_z.
    #
    # "Relief in effect" is tested everywhere as
    # ``self._gl_viewer.relief_z_span() > 0`` - the single source of truth,
    # which is 0 in 2D, in Via Current mode and when there is no mesh.

    # relief_combo indices.
    _RELIEF_OFF = 0
    _RELIEF_PER_LAYER = 1
    _RELIEF_IGNORE_LAYERS = 2

    def _relief_mode(self) -> int:
        """Selected relief mode while in 3D (``_RELIEF_*``); Off in 2D."""
        combo = getattr(self, "relief_combo", None)
        if combo is None or not self.view_3d_box.isChecked() or getattr(self, "_plain_copper", False):
            return self._RELIEF_OFF
        return combo.currentIndex()

    def _relief_requested(self) -> bool:
        return self._relief_mode() != self._RELIEF_OFF

    def _sync_relief_controls(self) -> None:
        """Relief selector and layer spacing show only in 3D; the relief
        height slider only while a relief mode is on. Layer spacing has
        nothing to separate in the ignoring-layers relief, so it is hidden
        there too; the relief axis box shows only there (it needs the one
        common base)."""
        if getattr(self, "relief_combo", None) is None:
            return
        in_3d = self.view_3d_box.isChecked()
        self.relief_row.hide()
        mode = self._relief_mode()
        show_height = mode != self._RELIEF_OFF
        self.relief_height_label.setVisible(show_height)
        self.relief_height_slider.setVisible(show_height)
        show_spacing = in_3d and mode != self._RELIEF_IGNORE_LAYERS
        self.layer_spacing_label.setVisible(show_spacing)
        self.layer_spacing_slider.setVisible(show_spacing)
        axis_box = getattr(self, "relief_axis_box", None)
        if axis_box is not None:
            axis_box.setVisible(mode == self._RELIEF_IGNORE_LAYERS)
        if hasattr(self, "_act_relief"):
            self._refresh_view_menu_labels()

    def _relief_height_mm(self) -> float:
        """Displayed full-scale relief height (world mm) for the current
        board and slider, or 0 when relief shouldn't be applied."""
        if not self._relief_requested():
            return 0.0
        # Via Current mode lifts no copper (its values are zeroed, see
        # _relief_lift_for_value) - the height is the full-scale length of
        # the via-current poles instead (_push_via_cylinders).
        bounds = getattr(self, "_data_bounds", None)
        if not bounds:
            return 0.0
        span = max(bounds[1] - bounds[0], bounds[3] - bounds[2])
        if not np.isfinite(span) or span <= 0.0:
            return 0.0
        return span * self.relief_height_slider.value() / 100.0

    def _apply_relief(self) -> None:
        """Push the relief variant + height for the current state to the GL
        viewer. Called from _render_impl once the mesh, levels and data
        bounds are in place (and before the markers, which sit on the
        surface). In the ignoring-layers relief the common base is the top
        copper layer, so the surface rises above the board."""
        ignore = self._relief_mode() == self._RELIEF_IGNORE_LAYERS
        physicals = getattr(self, "_physicals", None) or []
        if ignore and physicals:
            z_top = self._layer_z_for(physicals[0])
            z_bot = self._layer_z_for(physicals[-1])
            self._gl_viewer.set_relief_layers_ignored(
                True, pivot_z=z_top, stack_depth=abs(z_top - z_bot))
        else:
            self._gl_viewer.set_relief_layers_ignored(False)
        self._gl_viewer.set_relief_height(self._relief_height_mm())

    def _push_relief_axis(self) -> None:
        """Hand the GL viewer the relief axis for the current colour window:
        round values between the scale's Min and Max, in the unit the colour
        bar's title names, standing beside the copper now drawn. Called
        whenever the window, the mode or the drawn copper changes; the GL
        viewer follows the relief height and the camera on its own. Cleared
        when the axis is off or the relief is not the ignoring-layers one."""
        gl = getattr(self, "_gl_viewer", None)
        if gl is None:
            return
        box = getattr(self, "relief_axis_box", None)
        bounds = getattr(self, "_data_bounds", None)
        if (box is None or not box.isChecked() or not bounds
                or self._relief_mode() != self._RELIEF_IGNORE_LAYERS):
            gl.clear_relief_axis()
            return
        from fypa.viewer.relief_axis import relief_axis_ticks
        from fypa.viewer.scale_controls import _GradientBar
        combo = getattr(self, "mode_combo", None)
        if combo is not None and combo.currentText() == _VIA_CURRENT_MODE:
            # The poles are what rises; the hover unit stays the copper's V.
            unit = self._mode_derive_fn(_VIA_CURRENT_MODE)[1] or "A"
        else:
            unit = getattr(self, "_probe_unit", "") or ""
        divisor, prefix = _GradientBar._si_scale(
            *self.scale_controller.bar.dataRange(), unit)
        ticks = relief_axis_ticks(
            float(self._vmin), float(self._vmax),
            log=bool(self._log_active), divisor=divisor)
        gl.set_relief_axis(ticks, prefix + unit, bounds)

    def _on_relief_axis_toggled(self, checked: bool) -> None:
        """Relief axis box / View menu: remember the choice and apply it."""
        from fypa.viewer.prefs import save_show_relief_axis
        save_show_relief_axis(bool(checked))
        self._gl_viewer.set_relief_axis_visible(bool(checked))
        self._push_relief_axis()
        if hasattr(self, "_act_relief"):
            self._refresh_view_menu_labels()

    def _relief_fraction(self, value: float) -> float:
        """Normalised 0..1 position of ``value`` in the colour window (log
        spaced on a log scale) - the ``t`` the relief lifts by. 0 for a
        missing or non-finite value."""
        if value is None or not np.isfinite(value):
            return 0.0
        lo = float(self._gl_scale(self._vmin))
        hi = float(self._gl_scale(self._vmax))
        t = (float(self._gl_scale(value)) - lo) / max(hi - lo, 1e-30)
        return min(1.0, max(0.0, t))

    def _relief_lift_for_value(self, value: float) -> float:
        """Pre-exaggeration z lift the shader applies to a vertex carrying
        ``value`` (in display units, i.e. after any drop / source-return
        shift) above its layer's base level. 0 when relief is off, and in
        Via Current mode, whose copper is drawn flat (its per-vertex values
        are zeroed; the relief is carried by the via poles)."""
        span = self._gl_viewer.relief_z_span()
        combo = getattr(self, "mode_combo", None)
        if span <= 0.0 or (combo is not None
                           and combo.currentText() == _VIA_CURRENT_MODE):
            return 0.0
        return span * self._relief_fraction(value)

    def _relief_lifts_for_values(self, values) -> np.ndarray:
        """Array form of :meth:`_relief_lift_for_value`, same mapping and
        clamp; a NaN or infinite value lifts by 0 (the hover's ray march
        lifts a whole ray of samples at once with it)."""
        v = np.asarray(values, dtype=np.float64)
        span = self._gl_viewer.relief_z_span()
        combo = getattr(self, "mode_combo", None)
        if span <= 0.0 or (combo is not None
                           and combo.currentText() == _VIA_CURRENT_MODE):
            return np.zeros(v.shape)
        lo = float(self._gl_scale(self._vmin))
        hi = float(self._gl_scale(self._vmax))
        with np.errstate(invalid="ignore", divide="ignore"):
            t = (self._gl_scale(v) - lo) / max(hi - lo, 1e-30)
        t = np.where(np.isfinite(v) & np.isfinite(t),
                     np.clip(t, 0.0, 1.0), 0.0)
        return span * t

    def _relief_surface_z(self, phys: str | None, x: float, y: float,
                          net: str | None = None) -> float:
        """z of the drawn copper surface on physical layer ``phys`` at
        (x, y): the layer plane when relief is off, else the relief surface
        (sampling the same field the heatmap shows; prefers the probe for
        ``net`` when several nets share the layer). Falls back to the
        layer's base level when there is no solved copper under the point."""
        if not phys:
            return 0.0
        layer_z = self._layer_z_for(phys)
        if self._gl_viewer.relief_z_span() <= 0.0:
            # The z the layer's copper is drawn at (the selected layer's
            # 2D lift included), so the marker depth-sorts with it.
            return self._layer_render_z(phys)
        base = self._gl_viewer.relief_layer_z(layer_z)
        probes = [lp for lp in (self._layer_probes or [])
                  if lp.get("physical") == phys]
        probes.sort(key=lambda lp: 0 if lp.get("net") == net else 1)
        for lp in probes:
            v = self._sample_layer_probe(lp, x, y)
            if v is not None:
                return base + self._relief_lift_for_value(v)
        return base

    def _on_relief_mode_changed(self, _index: int) -> None:
        self._sync_relief_controls()
        if not self.view_3d_box.isChecked():
            return
        # Full render: via barrels, arrows, copper outlines, stubs and
        # markers all change with the relief state.
        self._render_with_busy_popup()

    def _on_relief_height_changed(self, value: int) -> None:
        """Live relief-height drag: uniforms for the mesh; the markers
        that sit on the surface are re-seated once the drag settles."""
        self.relief_height_label.setText(f"Relief height: {value}%")
        if not self._relief_requested():
            return
        self._apply_relief()
        self._schedule_relief_marker_refresh()

    def _schedule_relief_marker_refresh(self) -> None:
        """Debounced marker re-push after a relief-height / scale / spacing
        change - the markers carry baked z, the mesh does not."""
        from PySide6.QtCore import QTimer
        timer = getattr(self, "_relief_marker_timer", None)
        if timer is None:
            timer = QTimer(self)
            timer.setSingleShot(True)
            timer.setInterval(120)
            timer.timeout.connect(self._refresh_relief_markers)
            self._relief_marker_timer = timer
        timer.start()

    def _refresh_relief_markers(self) -> None:
        phys_list, rails, mode = self._current_selection()
        if phys_list and rails:
            self._update_markers_and_legend(phys_list, rails)
            # Via Current relief poles carry baked z too (their length
            # follows the relief height and the layer spacing).
            if (mode == _VIA_CURRENT_MODE
                    and self.view_3d_box.isChecked()):
                self._push_via_cylinders(phys_list, rails, mode=mode)

    def _hotkey_toggle_relief(self) -> None:
        """Z / View menu: cycle Off → Per layer → Ignoring layers → Off.
        From 2D it switches to 3D with per-layer relief - relief is
        meaningless in 2D, so that's the only useful reading of the key
        there."""
        if not self.view_3d_box.isChecked():
            # Pick the mode first (no render while still 2D), then the 3D
            # toggle does the one render with relief already applied.
            self.relief_combo.setCurrentIndex(self._RELIEF_PER_LAYER)
            self.view_3d_box.setChecked(True)
            return
        n = self.relief_combo.count()
        self.relief_combo.setCurrentIndex(
            (self.relief_combo.currentIndex() + 1) % n)

    # --- Keyboard hotkeys ---------------------------------------------------

    def _install_hotkeys(self) -> None:
        """Window-scoped keyboard shortcuts. ``Qt.WindowShortcut`` so they
        fire whenever the viewer window has focus but defer to the text
        boxes (Min/Max scale, etc.) when one of them has focus."""
        bindings = (
            ("2", self._hotkey_2d_mode),
            ("3", self._hotkey_3d_mode),
            ("Ctrl+Alt+2", self._hotkey_2d_mode_preserving),
            ("Ctrl+Alt+3", self._hotkey_3d_mode_preserving),
            ("0", self._hotkey_reset_3d_view),
            ("Z", self._hotkey_toggle_relief),
            ("R", lambda: self._canvas.toggle_realistic()),
            ("O", self._hotkey_toggle_outlines),
            ("T", self._hotkey_toggle_cursor_tooltip),
            ("A", self._hotkey_toggle_arrows),
            ("V", self._hotkey_toggle_heatmap_vias),
            ("M", self._hotkey_cycle_mode),
            ("Shift+M", self._hotkey_cycle_mode_reverse),
            ("H", self._hotkey_cycle_colormap),
            ("Shift+H", self._hotkey_cycle_colormap_reverse),
            ("B", self._toggle_sidebar),
            # The editor-mode right-hand panel; no-op outside editor mode.
            ("Shift+B", self._toggle_editor_panel),
            # Show / hide the What-If panel (same as its viewport button;
            # no-op in editor mode).
            ("W", self._toggle_whatif_panel_visible),
            ("E", self._hotkey_toggle_editor),
            # Arm a free SOURCE / SINK placement - keyboard equivalents of
            # the viewport triangle buttons; no-ops outside editor mode.
            ("S", self._hotkey_arm_source_marker),
            ("L", self._hotkey_arm_sink_marker),
            # Focus / unfocus the selected net ("show only this net"); the
            # keyboard twin of the net table's crosshair column. No-op
            # outside editor mode.
            ("F", self._hotkey_toggle_net_focus),
            # Free-marker edit undo / redo (move + delete) - no-ops outside
            # editor mode.
            ("Ctrl+Z", self._undo_marker_action),
            ("Ctrl+Shift+Z", self._redo_marker_action),
            ("Ctrl+Y", self._redo_marker_action),
            # Delete the selected free marker (Ctrl+Z to restore).
            ("Delete", self._delete_selected_free_marker),
            ("Backspace", self._delete_selected_free_marker),
            # Find a part (fypa.viewer.find_bar) - Board tab only.
            ("Ctrl+F", self._open_find_bar),
            ("F3", lambda: self._find_step(1)),
            ("Shift+F3", lambda: self._find_step(-1)),
            # Remove every current cut (Shift+Ctrl drag on the 2D board).
            ("Shift+C", self._clear_current_cuts),
        )
        # Hold references so the shortcuts don't get garbage-collected.
        self._hotkey_shortcuts = []
        for key, slot in bindings:
            sc = QShortcut(QKeySequence(key), self)
            sc.activated.connect(slot)
            self._hotkey_shortcuts.append(sc)

    def _toggle_sidebar(self) -> None:
        """Show / hide the heatmap-tab side panel so the user can give the
        viewport the panel's horizontal real estate. The slim toggle /
        resize handle between the panel and the plot stays visible either
        way, and its triangle flips ▶ / ◀ to mirror the new state."""
        was_visible = self._sidebar_scroll.isVisible()
        self._sidebar_scroll.setVisible(not was_visible)
        self._sidebar_toggle_btn.setCollapsed(was_visible)

    def _on_sidebar_resize_press(self) -> None:
        """Remember content width at the start of a splitter drag."""
        self._sidebar_drag_start_w = getattr(
            self, "_sidebar_requested_w", self._SIDEBAR_DEFAULT_W,
        )

    def _on_sidebar_resized_by(self, delta_px: int) -> None:
        """Apply a drag delta from :class:`SidebarToggleButton`."""
        start = getattr(
            self, "_sidebar_drag_start_w", self._SIDEBAR_DEFAULT_W,
        )
        self._apply_sidebar_content_width(start + int(delta_px))
        # Cosmetic and solve-independent, so _display_dirty rather than
        # _mark_project_dirty: a panel drag must not light up Run, but it
        # does need to count as an unsaved change or the width the user just
        # set is silently lost on close.
        self._display_dirty = True

    def _apply_sidebar_content_width(
        self, content_w: int, *, remember: bool = True,
    ) -> None:
        """Apply the left side-panel content width (px), clamped to the window.

        ``_sidebar_requested_w`` is what the user asked for and is what gets
        persisted; ``_sidebar_content_w`` is that same width clamped to what
        currently fits beside the plot. Persisting the clamp instead would
        shrink a 400 px preference to the 180 px minimum the first time the
        project is opened on a narrow window - permanently, since the next
        save writes the shrunken value back.
        """
        scroll = getattr(self, "_sidebar_scroll", None)
        widget = getattr(self, "_sidebar_widget", None)
        if scroll is None or widget is None:
            return
        content_w = int(content_w)
        if remember:
            self._sidebar_requested_w = max(
                self._SIDEBAR_MIN_W, min(content_w, self._SIDEBAR_MAX_W),
            )
        max_w = getattr(self, "_SIDEBAR_MAX_W", 520)
        gl = getattr(self, "_gl_viewer", None)
        if gl is not None and gl.width() > 0:
            # Leave room for the plot + toggle handle.
            max_w = min(max_w, max(self._SIDEBAR_MIN_W, gl.width() - 80))
        w = max(self._SIDEBAR_MIN_W, min(content_w, max_w))
        if w == getattr(self, "_sidebar_content_w", None) and widget.width() == w:
            return
        self._sidebar_content_w = w
        widget.setFixedWidth(w)
        scroll.setFixedWidth(w + self._SIDEBAR_SCROLLBAR_W)

    def resizeEvent(self, event) -> None:  # noqa: N802 (Qt naming)
        # Re-assert the requested width against the new window size, so a
        # panel that had to be clamped narrow grows back when the window is
        # widened. ``remember=False``: the window changed, not the request.
        super().resizeEvent(event)
        requested = getattr(self, "_sidebar_requested_w", None)
        if requested is not None:
            self._apply_sidebar_content_width(requested, remember=False)

    def _load_sidebar_width_from_project(self) -> None:
        """Restore left side-panel width from ``viewer_settings``."""
        proj = getattr(self, "_project", None)
        if proj is None:
            return
        saved = (getattr(proj, "viewer_settings", None) or {}).get(
            "sidebar_content_w",
        )
        if isinstance(saved, (int, float)) and saved > 0:
            self._apply_sidebar_content_width(int(saved))

    def _hotkey_2d_mode(self) -> None:
        self.view_3d_box.setChecked(False)

    def _hotkey_3d_mode(self) -> None:
        self.view_3d_box.setChecked(True)

    def _hotkey_2d_mode_preserving(self) -> None:
        """Switch to 2D while keeping the same world region framed -
        the 3D look-at point becomes the 2D centre, camera distance
        becomes mm-per-pixel via the perspective FOV."""
        if not self.view_3d_box.isChecked():
            return
        self._gl_viewer.set_view_mode_preserving("2d")
        self._preserve_view_on_toggle = True
        try:
            self.view_3d_box.setChecked(False)
        finally:
            self._preserve_view_on_toggle = False

    def _hotkey_3d_mode_preserving(self) -> None:
        """Switch to 3D while keeping the same world region framed -
        the 2D centre becomes the look-at point and the camera enters
        top-down at a distance that matches the 2D mm-per-pixel."""
        if self.view_3d_box.isChecked():
            return
        self._gl_viewer.set_view_mode_preserving("3d")
        self._preserve_view_on_toggle = True
        try:
            self.view_3d_box.setChecked(True)
        finally:
            self._preserve_view_on_toggle = False

    def _hotkey_reset_3d_view(self) -> None:
        """No-op in 2D - '0' only resets the view when the user is
        actually looking at the 3D model."""
        if self.view_3d_box.isChecked():
            self._gl_viewer.reset_3d_view()

    def _hotkey_toggle_outlines(self) -> None:
        self._outlines_btn.toggle()

    def _hotkey_toggle_cursor_tooltip(self) -> None:
        self.cursor_tooltip_box.toggle()

    def _hotkey_toggle_arrows(self) -> None:
        self.show_arrows_box.toggle()

    def _hotkey_toggle_heatmap_vias(self) -> None:
        self.heatmap_vias_box.toggle()

    def _hotkey_cycle_mode(self) -> None:
        self._cycle_mode(+1)

    def _hotkey_cycle_mode_reverse(self) -> None:
        self._cycle_mode(-1)

    def _cycle_mode(self, step: int) -> None:
        count = self.mode_combo.count()
        if count == 0:
            return
        for offset in range(1, count + 1):
            idx = (self.mode_combo.currentIndex() + step * offset) % count
            if self.mode_combo.model().item(idx).isEnabled():
                self.mode_combo.setCurrentIndex(idx)
                break

    def _hotkey_cycle_colormap(self) -> None:
        self._cycle_colormap(+1)

    def _hotkey_cycle_colormap_reverse(self) -> None:
        self._cycle_colormap(-1)

    def _cycle_colormap(self, step: int) -> None:
        """Step the heatmap colour-scheme dropdown forward / backward,
        wrapping at the ends. Setting the index drives the same
        currentIndexChanged path a dropdown click uses, so the gradient
        strip and viewport recolour automatically."""
        combo = self.scale_controller.cmap_combo
        count = combo.count()
        if count == 0:
            return
        idx = (combo.currentIndex() + step) % count
        combo.setCurrentIndex(idx)
