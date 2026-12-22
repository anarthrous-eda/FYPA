"""Via cylinders (3D) and the 2D via-current markers."""
from __future__ import annotations

import math

import numpy as np
from fypa.gl_mesh_viewer import LegendRow, MarkerGroup
from fypa.via_kinds import via_layer_span, via_record_kind

from fypa.viewer.display import _build_cmap_lut, _VIA_CURRENT_MODE, _VOLTAGE_DROP_MODE
from fypa.viewer.mesh_geometry import (
    _apply_alpha,
    _generate_disk_cap,
    _generate_via_cylinder,
    _generate_via_cylinder_gradient,
)
from fypa.viewer.overlays import (
    _EDITOR_SCHDOC,
    _MARKER_LAYER_RING_W,
    _N_NET_MARKER_EDGE,
    _N_SIDE_TERMINALS,
    _OVERLAY_DEFAULT_COLORS,
    _OVERLAY_DEFAULT_VIS,
    _rec_slot_tuple,
)
from fypa.viewer.prefs import _VIA_NO_CURRENT_OPACITY_DEFAULT
from fypa.viewer.widgets import _transparency_alpha


def _rgba_hex(rgb: tuple[float, float, float], alpha: float = 1.0) -> str:
    """``#AARRGGBB`` (Qt's alpha-first form, which QColor parses) for a 0..1
    RGB triple and alpha - the 2D markers are painted with QPainter."""
    r, g, b = (max(0, min(255, int(round(c * 255.0)))) for c in rgb)
    a = max(0, min(255, int(round(alpha * 255.0))))
    return f"#{a:02x}{r:02x}{g:02x}{b:02x}"


def _fade_chunk(col: np.ndarray, alpha: float) -> np.ndarray:
    """Copy of a cylinder colour chunk (RGB or RGBA rows) with its alpha
    scaled by ``alpha``. Returns RGBA. Never mutates ``col`` - solid chunks
    are cached and reused across pushes."""
    out = col.copy() if col.shape[1] == 4 else _apply_alpha(col, 1.0)
    out[:, 3] = out[:, 3] * alpha
    return out


def _centroid3(pts) -> tuple[float, float, float]:
    """Mean of ``(x, y, z, ...)`` points - the anchor of one side of a
    series link when that side has several pads."""
    n = len(pts)
    return (sum(float(p[0]) for p in pts) / n,
            sum(float(p[1]) for p in pts) / n,
            sum(float(p[2]) for p in pts) / n)


class _ViaRenderMixin:
    """Via cylinders (3D) and the 2D via-current markers."""

    def _push_series_links(self) -> None:
        """Push the dashed P-to-N links of series parts - solved ones (built
        with the solved markers) plus editor SERIES directives (built with
        the editor markers) - as one batch."""
        links = (list(getattr(self, "_solved_series_links", None) or [])
                 + list(getattr(self, "_editor_series_links", None) or []))
        self._gl_viewer.set_series_links(links)

    # --- Via cylinders (3D-mode only) --------------------------------------

    # Cylinder tessellation - 10 sides keeps the silhouette smooth at
    # typical zoom without flooding the GPU when there are 100+ vias.
    _VIA_CYL_SEGMENTS: int = 10
    # Minimum world-mm radius for vias whose ``diameter_mm`` is missing
    # or oddly small (we still want them to be visible cylinders).
    _VIA_CYL_MIN_RADIUS_MM: float = 0.2
    # Alpha applied to barrel sections that carry no rail current - the metal
    # stub ends outside the via's outermost current-carrying copper
    # connection, where the solved section current goes to zero (the same
    # "no current" condition the "Grey no current copper" plane toggle
    # greys). The current-carrying span keeps alpha 1.0 so it renders
    # unchanged. This is the built-in default; the live value is the
    # per-instance ``_via_dead_section_alpha``, set from the "No-current via
    # opacity" Settings knob (persisted via
    # :func:`load_via_no_current_opacity`). Which hops count as no-current is
    # decided in :meth:`_hop_live_flags`, reusing the plane classifier's
    # ``_NO_CURRENT_PD_*`` power floor.
    _VIA_DEAD_SECTION_ALPHA: float = _VIA_NO_CURRENT_OPACITY_DEFAULT
    # Via and plated-through-hole draw colours, visibility and transparency
    # come from their Board Features rows ("vias" / "pths", see
    # :meth:`_via_row_state`); the defaults are orange vias and light-grey
    # PTHs (_OVERLAY_DEFAULT_COLORS). PTHs span every enabled copper layer
    # (Altium pads have no blind/buried span) so their cylinders run the
    # full stack.

    def _via_row_state(self, key: str, kind: str | None = None
                       ) -> tuple[str | None, float,
                                  tuple[float, float, float]]:
        """``(vis, alpha, rgb)`` of the Vias (``"vias"``) or Plated TH
        (``"pths"``) Board Features row.

        ``vis`` is ``None`` (hidden), ``"rails"`` (layer-driven: a visible
        layer it crosses with its net on a visible rail, or a crossed layer
        with its all-copper eye on) or ``"all"`` (every one on the board).
        Falls back to the built-in defaults when the overlay state isn't
        built (a bare viewer in tests).

        ``kind`` (one of :data:`BOARD_VIA_KINDS`, Vias row only) asks for
        that via kind's sub-row: its own visibility and colour where it has
        them, the Vias row's otherwise. Transparency is always the row's."""
        default_rgb = _OVERLAY_DEFAULT_COLORS[key]
        st = (getattr(self, "_overlay_state", None) or {}).get(key)
        if not st:
            return _OVERLAY_DEFAULT_VIS.get(key), 1.0, default_rgb
        both = st.get("both") or {}
        rgb = (getattr(self, "_overlay_colors", None) or {}).get(
            key, default_rgb)
        vis = both.get("vis")
        if kind is not None and key == "vias":
            own = (st.get("kinds") or {}).get(kind)
            if own is not None and "vis" in own:
                vis = own["vis"]
            own_rgb = (getattr(self, "_via_kind_colors", None) or {}).get(kind)
            if own_rgb is not None:
                rgb = own_rgb
        return (vis,
                _transparency_alpha(both.get("alpha_step", 0) or 0),
                rgb)

    def _via_kind_states(self) -> dict[str, tuple[str | None,
                                                  tuple[float, float, float]]]:
        """``{kind: (vis, rgb)}`` for every via kind on the board - what
        each one's sub-row (or, failing that, the Vias row) says. A fully
        transparent Vias row reads as hidden."""
        out = {}
        for kind in self._via_kind_counts():
            vis, alpha, rgb = self._via_row_state("vias", kind)
            out[kind] = (vis if alpha > 0.0 else None, rgb)
        return out

    def _via_span_layer_ids(self, key: str) -> set[int]:
        """The distinct top-of-span layer ids of ``metadata[key]`` (``"vias"``
        / ``"pths"``). Asking the per-layer position collectors once per id
        with the rail filter off visits every site, since each site's span
        holds its own top layer - that is how a row's show-everywhere eye
        reaches every via / PTH regardless of the layer eyes."""
        out: set[int] = set()
        for rec in (self.metadata or {}).get(key) or []:
            ls = rec.get("layer_start")
            le = rec.get("layer_end")
            if ls is not None and le is not None:
                out.add(min(ls, le))
        return out

    def _push_via_cylinders(self, phys_list: list[str],
                            rail_names: list[str] | str,
                            *, mode: str | None = None) -> None:
        """Build cylinder triangle geometry for every visible via and
        push it as one batch to the GLMeshViewer. Empty input clears the
        cylinders.

        A via is visible if any layer it crosses (full span, not just
        the endpoint pair) is visible - either via the primary eye on
        the selected rail (the via must then be on a rail-member net),
        or via the second eye (all-copper), which shows every net on
        the layer and so bypasses the rail filter.

        When the "Heatmap vias" toggle is on, each via is split into one
        cylinder per inter-layer segment, coloured by the active mode's
        heatmap (voltage / drop interpolate top↔bottom along the via;
        current and power are constant per segment). Vias shown only via
        all-copper have no rail-mode data and fall back to solid orange.
        Otherwise vias are drawn solid orange to match the 2D marker.

        Hidden in the relief view: a barrel spans flat layer planes, while
        the copper it joins is lifted by its value, so it would float off
        both ends. Via Current mode is the exception: its copper stays flat
        and the relief is drawn as a pole on each via instead, as tall as
        the via's current is in the colour window (see
        :meth:`_via_pole_chunks`). In the per-layer relief the barrels stay
        and each pole stands on its via's top end; in the ignoring-layers
        relief the layers collapse to one base, so the barrels go and every
        pole rises from that base."""
        relief_on = self._gl_viewer.relief_z_span() > 0.0
        pole_mode = relief_on and mode == _VIA_CURRENT_MODE
        # Hover targets for the poles, rebuilt below (see _pick_via_pole).
        self._via_pole_pick = None
        if self.metadata is None or (relief_on and not pole_mode):
            self._gl_viewer.clear_cylinders()
            return
        # Ignoring-layers relief: the layer planes are squashed onto one
        # base, so a barrel has no length to draw - only the poles show.
        barrels_on = not (pole_mode
                          and self._gl_viewer.relief_ignores_layers())
        # Board Features rows: visibility, transparency and plain colour of
        # the via and PTH barrels.
        _row_vis, via_alpha, _row_rgb = self._via_row_state("vias")
        pth_vis, pth_alpha, pth_rgb = self._via_row_state("pths")
        # Each via kind (through / blind / buried / micro) carries its own
        # visibility and colour - see :meth:`_via_kind_states`.
        kind_state = self._via_kind_states()
        kind_vis = {vis for vis, _rgb in kind_state.values()}
        via_vis = ("all" if "all" in kind_vis
                   else "rails" if "rails" in kind_vis else None)
        if pth_alpha <= 0.0:
            pth_vis = None
        if via_vis is None and pth_vis is None:
            self._gl_viewer.clear_cylinders()
            return
        # Map layer_id → physical name → rank → z. Use the same rank-
        # based z as the heatmap meshes so cylinders connect cleanly.
        id_to_phys = {v: k for k, v in self._phys_name_to_layer_id.items()}
        visible_ids = {self._phys_name_to_layer_id.get(p)
                       for p in phys_list}
        visible_ids.discard(None)
        # All-copper (second eye) gives a via an independent visibility
        # path: a via is shown if its span touches a copper-eye layer
        # even when no rail/heatmap eye on its span is open. This branch
        # bypasses the rail filter since all-copper itself shows every
        # net on the layer, not just rail members.
        copper_visible_ids = set(self._visible_all_copper_layer_ids().keys())
        if (not visible_ids and not copper_visible_ids
                and "all" not in (via_vis, pth_vis)):
            self._gl_viewer.clear_cylinders()
            return
        rail_members = set(self._effective_rail_members(rail_names))

        # Via Current mode supersedes the "Heatmap vias" toggle - the
        # mode IS the heatmap, so we always colour every visible via /
        # PTH by its max-|segment-current| (looked up from
        # :attr:`_via_current_lookup`, populated in :meth:`_render`).
        via_current_on = (mode == _VIA_CURRENT_MODE)
        heatmap_on = via_current_on or (
            mode is not None
            and getattr(self, "heatmap_vias_box", None) is not None
            and self.heatmap_vias_box.isChecked()
        )
        lut: np.ndarray | None = None
        vmin = vmax = 0.0
        # Voltage Drop reference per net (each rail's own source voltage).
        drop_refs: dict[str, float] = {}
        # Stackup order + fallback via R are needed for the no-current
        # barrel-fade in *every* mode (not just the heatmap ones), so they're
        # computed unconditionally. Each via dict carries its own per-hop R;
        # the fallback only applies if that's missing (e.g. legacy pickle).
        stackup_ids: list[int] = [row["layer_id"]
                                  for row in self.metadata.get("stackup", [])]
        fallback_r_seg = float(
            (self.metadata.get("physics_constants", {}) or {})
            .get("fallback_via_resistance_ohm", 1.0e-3)
        )
        if heatmap_on:
            lut = _build_cmap_lut(self._cmap_name)
            vmin = float(self._vmin)
            vmax = float(self._vmax)
            if vmax <= vmin:
                vmax = vmin + 1e-30
            if mode == _VOLTAGE_DROP_MODE:
                drop_refs = self._last_drop_refs or {}

        # Plain (non-heatmap) barrels depend only on the solve, the stackup
        # z and the fade setting - not on which layers are showing - so each
        # via's cylinders are built once and reused. A layer toggle in 3D
        # then only re-selects which vias are in the batch.
        solid_sig = (
            id(self.solution), id(self.metadata),
            self._via_dead_section_alpha, self._VIA_CYL_SEGMENTS,
            self._VIA_CYL_MIN_RADIUS_MM,
            tuple((p, self._layer_z_for(p)) for p in id_to_phys.values()),
            tuple((k, tuple(rgb)) for k, (_vis, rgb) in kind_state.items()),
            tuple(pth_rgb),
        )
        solid_cached = getattr(self, "_via_cyl_cache", None)
        if solid_cached is None or solid_cached[0] != solid_sig:
            solid_cached = self._via_cyl_cache = (solid_sig, {})
        solid_cache: dict = solid_cached[1]

        pos_chunks: list[np.ndarray] = []
        col_chunks: list[np.ndarray] = []
        # Relief poles: centre-line vertex pairs + colours, and per pole
        # (x, y, z_low, z_tip, radius, lookup key) for the hover pick.
        pole_line_pos: list[tuple[float, float, float]] = []
        pole_line_col: list[tuple[float, float, float]] = []
        pole_pick: list[tuple[float, float, float, float, float, tuple]] = []

        def _take(chunks, alpha: float) -> None:
            for pos, col in chunks:
                pos_chunks.append(pos)
                col_chunks.append(col if alpha >= 1.0
                                  else _fade_chunk(col, alpha))

        def _site_shown(rec: dict, vis: str | None,
                        lo_id: int, hi_id: int) -> bool:
            # "all" (the row's show-everywhere eye): every site, whatever
            # its net or the layer eyes. "rails": any layer the site crosses
            # (full span, not just endpoints) being visible via either layer
            # eye lets it show. Primary eye (rail/heatmap) requires the
            # site's net to be on a rail member; second eye (all-copper)
            # bypasses that filter.
            if vis == "all":
                return True
            if vis != "rails":
                return False
            rail_ok = (
                bool(rail_members) and rec.get("net", "") in rail_members
                and any(lo_id <= lid <= hi_id for lid in visible_ids)
            )
            return rail_ok or any(lo_id <= lid <= hi_id
                                  for lid in copper_visible_ids)

        for v in (self.metadata.get("vias", []) if via_vis else []):
            ls_id = v.get("layer_start")
            le_id = v.get("layer_end")
            if ls_id is None or le_id is None:
                continue
            lo_id = min(ls_id, le_id)
            hi_id = max(ls_id, le_id)
            k_vis, via_rgb = kind_state.get(self._via_kind(v), (None, _row_rgb))
            if not _site_shown(v, k_vis, lo_id, hi_id):
                continue
            phys_top = id_to_phys.get(lo_id)
            phys_bot = id_to_phys.get(hi_id)
            if phys_top is None or phys_bot is None:
                continue
            z_top = self._layer_z_for(phys_top)
            z_bot = self._layer_z_for(phys_bot)
            if z_top == z_bot:
                continue
            x = float(v.get("x_mm", 0.0))
            y = float(v.get("y_mm", 0.0))
            # Draw at drill diameter - that's the actual barrel that carries
            # current between layers (and what the FEM uses for R). The
            # outer pad diameter belongs to the per-layer copper plane,
            # which is already drawn as part of the layer mesh. Fall back
            # to pad diameter if drill data is missing.
            drill_mm = float(v.get("hole_diameter_mm") or 0.0)
            outer_mm = float(v.get("diameter_mm") or 0.0)
            radius = (drill_mm if drill_mm > 0.0 else outer_mm) * 0.5
            radius = max(radius, self._VIA_CYL_MIN_RADIUS_MM)

            if pole_mode:
                cur = self._via_current_lookup.get((v.get("net", ""), x, y))
                if cur is not None and lut is not None:
                    c = self._shade(lut, cur, vmin, vmax)
                    z_base = self._gl_viewer.relief_layer_z(z_top)
                    z_tip = z_base + self._via_pole_height(cur)
                    _take(self._via_pole_chunks(x, y, z_base, z_tip,
                                                radius, c), via_alpha)
                    pole_line_pos.extend(((x, y, z_base), (x, y, z_tip)))
                    pole_line_col.extend((c, c))
                    # The barrel below the pole is part of the target too
                    # (per-layer relief), so hovering either reports the via.
                    z_low = (self._gl_viewer.relief_layer_z(z_bot)
                             if barrels_on else z_base)
                    pole_pick.append((x, y, z_low, z_tip, radius,
                                      (v.get("net", ""), x, y)))
                if not barrels_on:
                    continue

            # Heatmap path: per-segment cylinders coloured by mode. Falls
            # back to the solid-orange branch below when we can't sample
            # voltages on at least two of the via's spanned layers.
            heatmap_chunks: list[tuple[np.ndarray, np.ndarray]] = []
            if via_current_on and lut is not None:
                # Via Current mode: colour the barrel by the via's
                # max-|segment-current| (matches the Vias-tab value and the
                # scale-controller range), split into per-hop cylinders so
                # the no-current stub sections fade like every other mode.
                key = (v.get("net", ""), x, y)
                cur = self._via_current_lookup.get(key)
                if cur is not None:
                    c = self._shade(lut, cur, vmin, vmax)
                    heatmap_chunks = self._solid_via_chunks(
                        v, x, y, radius, lo_id, hi_id, z_top, z_bot,
                        stackup_ids, id_to_phys, c, fallback_r_seg,
                    )
            elif heatmap_on and lut is not None and mode is not None:
                heatmap_chunks = self._heatmap_via_chunks(
                    v, x, y, radius, lo_id, hi_id,
                    stackup_ids, id_to_phys,
                    mode, lut, vmin, vmax, fallback_r_seg,
                    drop_refs.get(v.get("net", ""), 0.0),
                )

            if heatmap_chunks:
                _take(heatmap_chunks, via_alpha)
            else:
                # Default (no heatmap) view: the row colour (orange unless
                # changed), with the no-current barrel sections faded.
                solid = solid_cache.get(id(v))
                if solid is None:
                    solid = solid_cache[id(v)] = self._solid_via_chunks(
                        v, x, y, radius, lo_id, hi_id, z_top, z_bot,
                        stackup_ids, id_to_phys, via_rgb,
                        fallback_r_seg,
                    )
                _take(solid, via_alpha)

        # Plated through-hole pads - same per-site gating as vias, from the
        # Plated TH row. Default to the row colour (light grey); when the
        # heatmap-vias/PTH toggle is on they're coloured the same way as via
        # cylinders via the shared :meth:`_heatmap_via_chunks` helper (PTH
        # dicts carry the same ``net`` + ``segments`` keys vias do).
        # PTHs have no via-current reading, so no pole: in the
        # ignoring-layers pole relief (no barrels) they are not drawn.
        for p in (self.metadata.get("pths", [])
                  if pth_vis and barrels_on else []):
            ls_id = p.get("layer_start")
            le_id = p.get("layer_end")
            if ls_id is None or le_id is None:
                continue
            lo_id = min(ls_id, le_id)
            hi_id = max(ls_id, le_id)
            if not _site_shown(p, pth_vis, lo_id, hi_id):
                continue
            phys_top = id_to_phys.get(lo_id)
            phys_bot = id_to_phys.get(hi_id)
            if phys_top is None or phys_bot is None:
                continue
            z_top = self._layer_z_for(phys_top)
            z_bot = self._layer_z_for(phys_bot)
            if z_top == z_bot:
                continue
            x = float(p.get("x_mm", 0.0))
            y = float(p.get("y_mm", 0.0))
            # Drill diameter, same reasoning as the via path above.
            drill_mm = float(p.get("hole_diameter_mm") or 0.0)
            outer_mm = float(p.get("diameter_mm") or 0.0)
            radius = (drill_mm if drill_mm > 0.0 else outer_mm) * 0.5
            radius = max(radius, self._VIA_CYL_MIN_RADIUS_MM)
            # Slotted PTH bore → obround barrel (only pads carry slots; vias
            # never do, so the via loop above passes no slot).
            slot = _rec_slot_tuple(p)

            heatmap_chunks: list[tuple[np.ndarray, np.ndarray]] = []
            if via_current_on:
                # Via Current mode: PTH pads aren't part of the cached
                # Vias-tab report (it iterates ``metadata['vias']``
                # only), so they have no entry in
                # ``_via_current_lookup``. Render them as the default
                # light-grey PTH colour to keep them visible without
                # implying a current reading we don't have.
                pass
            elif heatmap_on and lut is not None and mode is not None:
                heatmap_chunks = self._heatmap_via_chunks(
                    p, x, y, radius, lo_id, hi_id,
                    stackup_ids, id_to_phys,
                    mode, lut, vmin, vmax, fallback_r_seg,
                    drop_refs.get(p.get("net", ""), 0.0),
                    slot=slot,
                )

            if heatmap_chunks:
                _take(heatmap_chunks, pth_alpha)
            else:
                # Default / Via-Current view: the row colour (light grey
                # unless changed), with no-current barrel sections faded.
                # PTHs on the active net (their ``segments`` carry per-hop R
                # the same as vias) fade; those off the solution can't be
                # sampled and stay fully opaque.
                solid = solid_cache.get(id(p))
                if solid is None:
                    solid = solid_cache[id(p)] = self._solid_via_chunks(
                        p, x, y, radius, lo_id, hi_id, z_top, z_bot,
                        stackup_ids, id_to_phys, pth_rgb,
                        fallback_r_seg, slot=slot,
                    )
                _take(solid, pth_alpha)

        if pos_chunks:
            # Chunks mix RGB (opaque, current-carrying / unsampled) and RGBA
            # (faded no-current sections); unify to RGBA so the batch is one
            # array. set_cylinders alpha-blends it.
            col_all = np.concatenate(
                [c if c.shape[1] == 4 else _apply_alpha(c, 1.0)
                 for c in col_chunks], axis=0)
            self._gl_viewer.set_cylinders(
                np.concatenate(pos_chunks, axis=0),
                col_all,
            )
        else:
            self._gl_viewer.clear_cylinders()
        if pole_line_pos:
            self._gl_viewer.set_pole_lines(
                np.asarray(pole_line_pos, dtype=np.float32),
                np.asarray(pole_line_col, dtype=np.float32))
            self._via_pole_pick = {
                "xs": np.array([p[0] for p in pole_pick]),
                "ys": np.array([p[1] for p in pole_pick]),
                "z_lows": np.array([p[2] for p in pole_pick]),
                "z_tips": np.array([p[3] for p in pole_pick]),
                "radii": np.array([p[4] for p in pole_pick]),
                "keys": [p[5] for p in pole_pick],
            }
        else:
            self._gl_viewer.clear_pole_lines()

    # Shortest pole, as a fraction of the full relief height: a via at
    # (or below) the bottom of the colour window still gets a stub, so
    # every via on the rail is visible and can be hovered.
    _VIA_POLE_MIN_FRAC: float = 0.015

    def _via_pole_height(self, current: float) -> float:
        """Pre-exaggeration length of the relief pole for a via carrying
        ``current`` A: the relief height times the current's place in the
        colour window (log spaced on a log scale), like the copper relief
        in the other modes, floored at :data:`_VIA_POLE_MIN_FRAC`."""
        span = self._gl_viewer.relief_z_span()
        t = max(self._relief_fraction(current), self._VIA_POLE_MIN_FRAC)
        return span * t

    def _via_pole_chunks(self, x: float, y: float, z_base: float,
                         z_tip: float, radius: float,
                         rgb: tuple[float, float, float],
                         ) -> list[tuple[np.ndarray, np.ndarray]]:
        """One relief pole: an open barrel from ``z_base`` up to ``z_tip``
        plus a cap on top, so the tip reads from above."""
        if z_tip <= z_base:
            return []
        pos, col = _generate_via_cylinder(
            x, y, z_tip, z_base, radius, rgb,
            n_segments=self._VIA_CYL_SEGMENTS)
        cap_pos, cap_col = _generate_disk_cap(
            x, y, z_tip, radius, rgb, n_segments=self._VIA_CYL_SEGMENTS)
        return [(pos, col), (cap_pos, cap_col)]

    def _sample_via_barrel(
        self, via: dict, x: float, y: float,
        lo_id: int, hi_id: int,
        stackup_ids: list[int], id_to_phys: dict[int, str],
        fallback_r_seg: float,
    ) -> tuple[list[tuple[int, float, float]], list[float]] | None:
        """Sample the barrel of one via/PTH against the current solution.

        Returns ``(sampled, powers)`` where ``sampled`` is the list of
        ``(layer_id, z, voltage)`` for every layer in the via's span that
        has solved copper on the via's net, and ``powers[i]`` is the I^2 R
        dissipation of hop ``i`` (between ``sampled[i]`` and
        ``sampled[i+1]``), derived from the voltage drop and the per-hop
        barrel resistance. Power (not raw current) so the no-current test in
        :meth:`_hop_live_flags` matches the plane classifier, which also
        thresholds on power.

        Returns ``None`` when there is no solution, the net isn't
        sampleable, or fewer than two layers on the span carry solved
        copper - the caller then draws the barrel fully opaque (no current
        data to judge which sections are live). Shares the exact sampling
        the heatmap path uses so the fade lines up with the colouring.
        """
        if getattr(self, "solution", None) is None:
            return None
        net = via.get("net", "")
        if not net or net in ("?", "NO_NET"):
            return None
        try:
            i_start = stackup_ids.index(lo_id)
            i_end = stackup_ids.index(hi_id)
        except ValueError:
            return None
        span_ids = stackup_ids[i_start:i_end + 1]
        if len(span_ids) < 2:
            return None
        sampled: list[tuple[int, float, float]] = []
        for lid in span_ids:
            phys = id_to_phys.get(lid)
            if phys is None:
                continue
            v_at = self._sample_via_voltage(phys, net, x, y)
            if v_at is None:
                continue
            sampled.append((lid, self._layer_z_for(phys), v_at))
        if len(sampled) < 2:
            return None
        r_by_pair: dict[frozenset[int], float] = {}
        for seg in via.get("segments") or []:
            r_by_pair[frozenset((seg["layer_a"], seg["layer_b"]))] = (
                float(seg["resistance_ohm"])
            )
        powers: list[float] = []
        for (lid_a, _z_a, v_a), (lid_b, _z_b, v_b) in zip(
                sampled, sampled[1:]):
            r_seg = r_by_pair.get(frozenset((lid_a, lid_b)), fallback_r_seg)
            i_seg = abs((v_a - v_b) / r_seg) if r_seg > 0 else 0.0
            powers.append(i_seg * i_seg * r_seg)
        return sampled, powers

    @classmethod
    def _hop_live_flags(cls, powers: list[float]) -> list[bool]:
        """Classify each barrel hop as current-carrying (opaque) or
        no-current (faded), from each hop's I^2 R dissipation.

        A hop carries current when its power clears the same relative floor
        the "Grey no current copper" plane classifier
        (:meth:`_no_current_mesh_set`) uses - ``_NO_CURRENT_PD_REL`` of the
        via's peak hop, with the ``_NO_CURRENT_PD_ABS`` absolute floor. So a
        barrel fades exactly where its own section current goes to zero:
        the stub ends outside the via's outermost current-carrying copper
        connection. A hop that carries the via's series current (even past a
        grey no-current island between two live connections) stays opaque.
        A via with no current on any hop reads fully faded."""
        if not powers:
            return []
        p_max = max(powers)
        if p_max <= cls._NO_CURRENT_PD_ABS:
            return [False] * len(powers)
        thr = max(cls._NO_CURRENT_PD_ABS, cls._NO_CURRENT_PD_REL * p_max)
        return [p > thr for p in powers]

    def _solid_via_chunks(
        self, via: dict, x: float, y: float, radius: float,
        lo_id: int, hi_id: int, z_top: float, z_bot: float,
        stackup_ids: list[int], id_to_phys: dict[int, str],
        color_rgb: tuple[float, float, float], fallback_r_seg: float,
        slot: tuple[float, float, float, bool] | None = None,
    ) -> list[tuple[np.ndarray, np.ndarray]]:
        """Flat-colour barrel for a via/PTH, split so sections that carry no
        rail current fade to :attr:`_via_dead_section_alpha` (the "No-current
        via opacity" Settings knob).

        The metal stubs above the topmost / below the bottommost live copper
        carry no current and are always faded; each inter-layer hop is opaque
        only where it carries current (see :meth:`_hop_live_flags`). When the
        via's net can't be sampled on >=2 layers there's no current data, so a
        single full-span opaque cylinder is returned - the pre-fade behaviour.
        """
        sampled_powers = self._sample_via_barrel(
            via, x, y, lo_id, hi_id, stackup_ids, id_to_phys, fallback_r_seg)
        if sampled_powers is None:
            pos, col = _generate_via_cylinder(
                x, y, z_top, z_bot, radius, color_rgb,
                n_segments=self._VIA_CYL_SEGMENTS, slot=slot,
            )
            return [(pos, col)]
        sampled, powers = sampled_powers
        live = self._hop_live_flags(powers)
        dead = self._via_dead_section_alpha
        chunks: list[tuple[np.ndarray, np.ndarray]] = []

        def _cyl(za: float, zb: float, alpha: float) -> None:
            if za == zb:
                return
            pos, col = _generate_via_cylinder(
                x, y, za, zb, radius, color_rgb,
                n_segments=self._VIA_CYL_SEGMENTS, slot=slot,
            )
            chunks.append((pos, _apply_alpha(col, alpha)))

        # Faded metal stub above the topmost live copper.
        _cyl(z_top, sampled[0][1], dead)
        for i, ((_la, z_a, _va), (_lb, z_b, _vb)) in enumerate(
                zip(sampled, sampled[1:])):
            _cyl(z_a, z_b, 1.0 if live[i] else dead)
        # Faded metal stub below the bottommost live copper.
        _cyl(sampled[-1][1], z_bot, dead)
        # All hops collapsed to zero-length (degenerate stackup) - fall back
        # to a single opaque cylinder so the via never vanishes entirely.
        if not chunks:
            pos, col = _generate_via_cylinder(
                x, y, z_top, z_bot, radius, color_rgb,
                n_segments=self._VIA_CYL_SEGMENTS, slot=slot,
            )
            return [(pos, col)]
        return chunks

    def _barrel_wall_area_mm2(self, via: dict) -> float:
        """Copper cross-section (mm²) of a round plated barrel: an annulus
        of the solve's plating thickness inside the drill, or a solid rod
        when the plating closes the hole. Matches the wall the FEM's hop
        resistance is built from. 0 when the drill is unknown."""
        r_outer = 0.5 * float(via.get("hole_diameter_mm") or 0.0)
        if r_outer <= 0.0:
            return 0.0
        # The plating the solve used for this via's type (recorded on each
        # hop); older pickles carry only the one global value.
        segs = via.get("segments") or []
        plating = segs[0].get("plating_mm") if segs else None
        if plating is None:
            plating = float(
                ((self.metadata or {}).get("physics_constants") or {})
                .get("plating_thickness_mm", 0.025))
        plating = float(plating)
        r_inner = max(r_outer - max(plating, 0.0), 0.0)
        return math.pi * (r_outer * r_outer - r_inner * r_inner)

    def _heatmap_via_chunks(
        self, via: dict, x: float, y: float, radius: float,
        lo_id: int, hi_id: int,
        stackup_ids: list[int], id_to_phys: dict[int, str],
        mode: str, lut: np.ndarray, vmin: float, vmax: float,
        fallback_r_seg: float, drop_ref: float,
        slot: tuple[float, float, float, bool] | None = None,
    ) -> list[tuple[np.ndarray, np.ndarray]]:
        """Per-segment cylinder geometry for one via, coloured by mode.

        Voltage / Voltage Drop produce a smooth top↔bottom gradient on
        each segment; Current Density / Power Density produce a single
        colour per segment (the value is constant along the resistor).
        Current Density is |I| over the plated wall's cross-section
        (A/mm², the copper's own unit).
        Returns an empty list when the via has fewer than two sampleable
        layers, or in Current Density mode when the barrel area is unknown
        (no drill, or a slotted bore) - caller falls back to the
        solid-orange path.
        """
        net = via.get("net", "")
        if not net or net in ("?", "NO_NET"):
            return []
        wall_area_mm2 = 0.0
        if mode == "Current Density":
            wall_area_mm2 = (self._barrel_wall_area_mm2(via)
                             if slot is None else 0.0)
            if wall_area_mm2 <= 0.0:
                return []
        try:
            i_start = stackup_ids.index(lo_id)
            i_end = stackup_ids.index(hi_id)
        except ValueError:
            return []
        span_ids = stackup_ids[i_start:i_end + 1]
        if len(span_ids) < 2:
            return []
        # (layer_id, z, raw_voltage) for every layer in the span where copper
        # for this net exists. Layers without a sampleable voltage are dropped
        # - the resulting segment list matches the FEM coupling network.
        sampled: list[tuple[int, float, float]] = []
        for lid in span_ids:
            phys = id_to_phys.get(lid)
            if phys is None:
                continue
            v_at = self._sample_via_voltage(phys, net, x, y)
            if v_at is None:
                continue
            sampled.append((lid, self._layer_z_for(phys), v_at))
        if len(sampled) < 2:
            # Only one layer was sampleable. For Voltage / Voltage Drop we can
            # still colour the whole cylinder barrel with that one voltage -
            # via resistance is negligible so a solid shade is a good
            # approximation. Current / Power need at least two voltage samples
            # to compute a meaningful value, so those modes fall back.
            if len(sampled) == 1 and mode in ("Voltage", _VOLTAGE_DROP_MODE):
                phys_lo = id_to_phys.get(lo_id)
                phys_hi = id_to_phys.get(hi_id)
                if phys_lo is None or phys_hi is None:
                    return []
                z_lo = self._layer_z_for(phys_lo)
                z_hi = self._layer_z_for(phys_hi)
                if z_lo == z_hi:
                    return []
                val = sampled[0][2] - drop_ref
                c = self._shade(lut, val, vmin, vmax)
                pos, col = _generate_via_cylinder(
                    x, y, z_lo, z_hi, radius, c,
                    n_segments=self._VIA_CYL_SEGMENTS,
                    slot=slot,
                )
                # Single cap at the one layer we could sample.
                _, z_cap, v_cap = sampled[0]
                c_cap = self._shade(lut, v_cap - drop_ref, vmin, vmax)
                cap_pos, cap_col = _generate_disk_cap(
                    x, y, z_cap, radius, c_cap,
                    n_segments=self._VIA_CYL_SEGMENTS,
                    slot=slot,
                )
                return [(pos, col), (cap_pos, cap_col)]
            return []

        # Per-hop R lookup, keyed unordered so (a,b) and (b,a) both match.
        r_by_pair: dict[frozenset[int], float] = {}
        for seg in via.get("segments") or []:
            r_by_pair[frozenset((seg["layer_a"], seg["layer_b"]))] = (
                float(seg["resistance_ohm"])
            )

        # Per-hop I^2 R dissipation → which hops carry rail current.
        # No-current hops fade to _VIA_DEAD_SECTION_ALPHA while keeping their
        # heatmap colour, so the fade lines up hop-for-hop with the solid and
        # Via-Current paths (all three read _hop_live_flags off the same R).
        hop_powers: list[float] = []
        for (lid_a, _z_a, v_a), (lid_b, _z_b, v_b) in zip(
                sampled, sampled[1:]):
            r_seg = r_by_pair.get(frozenset((lid_a, lid_b)), fallback_r_seg)
            i_seg = abs((v_a - v_b) / r_seg) if r_seg > 0 else 0.0
            hop_powers.append(i_seg * i_seg * r_seg)
        live = self._hop_live_flags(hop_powers)
        dead = self._via_dead_section_alpha

        chunks: list[tuple[np.ndarray, np.ndarray]] = []
        for i, ((lid_a, z_a, v_a), (lid_b, z_b, v_b)) in enumerate(
                zip(sampled, sampled[1:])):
            if z_a == z_b:
                continue
            if mode in ("Voltage", _VOLTAGE_DROP_MODE):
                top_val = v_a - drop_ref
                bot_val = v_b - drop_ref
                ct = self._shade(lut, top_val, vmin, vmax)
                cb = self._shade(lut, bot_val, vmin, vmax)
                pos, col = _generate_via_cylinder_gradient(
                    x, y, z_a, z_b, radius, ct, cb,
                    n_segments=self._VIA_CYL_SEGMENTS,
                    slot=slot,
                )
            else:
                # Current / power are constant along each inter-layer barrel
                # resistor - colour the whole segment one shade. R is the
                # actual per-hop value the FEM used (varies with drill,
                # plating, and dielectric thickness traversed).
                r_seg = r_by_pair.get(
                    frozenset((lid_a, lid_b)), fallback_r_seg,
                )
                i_seg = (v_a - v_b) / r_seg if r_seg > 0 else 0.0
                if mode == "Current Density":
                    val = abs(i_seg) / wall_area_mm2
                else:  # Power Density (and any unexpected mode → power)
                    val = i_seg * i_seg * r_seg
                c = self._shade(lut, val, vmin, vmax)
                pos, col = _generate_via_cylinder(
                    x, y, z_a, z_b, radius, c,
                    n_segments=self._VIA_CYL_SEGMENTS,
                    slot=slot,
                )
            chunks.append(
                (pos, _apply_alpha(col, 1.0 if live[i] else dead)))

        # For Voltage / Voltage Drop add a filled disk cap at the top and
        # bottom of the via so the endpoint colour is clearly visible at each
        # copper-layer junction. The cap colour matches the sampled voltage at
        # that layer, which is the same value the copper-mesh shader draws at
        # (x, y) - so any z-fighting with the copper surface is invisible
        # (both surfaces are the same colour). Caps are omitted for
        # Current / Power Density because those modes assign per-segment values
        # rather than per-layer endpoint values.
        if chunks and mode in ("Voltage", _VOLTAGE_DROP_MODE):
            _, z_top_cap, v_top_cap = sampled[0]
            _, z_bot_cap, v_bot_cap = sampled[-1]
            ct_cap = self._shade(lut, v_top_cap - drop_ref, vmin, vmax)
            cb_cap = self._shade(lut, v_bot_cap - drop_ref, vmin, vmax)
            # Each end cap sits at the junction of the outermost hop, so it
            # fades with that hop's liveness - a cap on a dead stub end
            # shouldn't read as a bright solid disk.
            a_top = 1.0 if (live and live[0]) else dead
            a_bot = 1.0 if (live and live[-1]) else dead
            pos_t, col_t = _generate_disk_cap(
                x, y, z_top_cap, radius, ct_cap,
                n_segments=self._VIA_CYL_SEGMENTS,
                slot=slot,
            )
            pos_b, col_b = _generate_disk_cap(
                x, y, z_bot_cap, radius, cb_cap,
                n_segments=self._VIA_CYL_SEGMENTS,
                slot=slot,
            )
            chunks = ([(pos_t, _apply_alpha(col_t, a_top))] + chunks
                      + [(pos_b, _apply_alpha(col_b, a_bot))])

        return chunks

    def _via_voltage_kdtree(
        self, phys_name: str, net_name: str,
    ) -> tuple | None:
        """Lazily build (and cache for the viewer's lifetime) a nearest-
        vertex voltage lookup for the (physical layer, net) solution
        layer. Returns ``(cKDTree, potentials)`` - a kd-tree of mesh
        vertex (x, y) positions plus the matching per-vertex potentials -
        or ``None`` if no such layer exists / its mesh is empty.

        Padne adds via + directive-pin coupling sites to the Triangle
        mesher as Steiner points, so every point this samples (via
        centres, resistor pins) IS a mesh vertex - the nearest-vertex
        potential is then the exact mesh-side voltage there.

        This used to build a matplotlib ``LinearTriInterpolator``, whose
        implicit ``TrapezoidMapTriFinder`` build is O(seconds) on a large
        plane (e.g. GND) and froze the GUI for several seconds the first
        time a heavy rail was shown - the per-(phys, net) cache is why
        only the *first* toggle stalled. A ``cKDTree`` build is pure C and
        ~100x faster - the same swap the Vias / Nodes report tables
        already made (see :meth:`_compute_via_report`).

        Orphan vertices - those not referenced by any triangle, which the
        FEM pins to V=0 to keep the linear system non-singular - are
        excluded so an off-copper sample never snaps to a fake 0 V node.
        """
        key = (phys_name, net_name)
        if key in self._via_voltage_kdtree_cache:
            return self._via_voltage_kdtree_cache[key]
        li = self._index_by_pair.get(key)
        if li is None:
            self._via_voltage_kdtree_cache[key] = None
            return None
        ls = self.solution.layer_solutions[li]
        xs_parts: list[np.ndarray] = []
        ys_parts: list[np.ndarray] = []
        vs_parts: list[np.ndarray] = []
        for xys, tris_local, pot in zip(
            ls.vertex_xys, ls.triangles, ls.potentials,
        ):
            if xys.shape[0] == 0 or tris_local.size == 0:
                continue
            used = np.unique(tris_local.ravel())
            xs_parts.append(xys[used, 0])
            ys_parts.append(xys[used, 1])
            vs_parts.append(pot[used])
        if not xs_parts:
            self._via_voltage_kdtree_cache[key] = None
            return None
        from scipy.spatial import cKDTree
        pts = np.column_stack([
            np.concatenate(xs_parts), np.concatenate(ys_parts),
        ])
        entry = (cKDTree(pts), np.concatenate(vs_parts))
        self._via_voltage_kdtree_cache[key] = entry
        return entry

    def _sample_via_voltage(
        self, phys_name: str, net_name: str, x: float, y: float,
    ) -> float | None:
        """Sample the (phys, net) voltage at (x, y) via a nearest mesh-
        vertex lookup. ``None`` only if the (phys, net) layer doesn't
        exist or has no mesh.

        For via centres and directive pins the (x, y) IS a mesh vertex
        (a padne Steiner point), so the nearest vertex is an exact hit.
        For a point off the solved copper - a stub centroid, or a via in
        a clearance gap - the nearest mesh vertex on the same net is
        still the best estimate: the coupling node is always close by,
        and voltage is near-constant over copper carrying little current.
        """
        entry = self._via_voltage_kdtree(phys_name, net_name)
        if entry is None:
            return None
        tree, vs = entry
        _dist, idx = tree.query((x, y))
        f = float(vs[int(idx)])
        return f if np.isfinite(f) else None

    # Colour buckets used by the 2D Via Current marker overlay. 64 is
    # fine enough that adjacent buckets are visually indistinguishable
    # at typical zoom, while keeping the number of MarkerGroup draw
    # calls bounded no matter how many vias the board has.
    _VIA_CURRENT_BUCKETS: int = 128
    # Minimum pixel diameter for 2D Via Current markers. When the user
    # zooms out so far that a via's physical footprint would be
    # sub-pixel, the marker stays at this floor so vias never shrink
    # to invisible dots. At those zoom levels markers will overlap -
    # the user explicitly asked for this trade-off so the heatmap
    # remains readable.
    _VIA_MARKER_MIN_PX: float = 6.0
    # Fallback diameter (mm) for vias with no diameter / hole metadata.
    # 0.4 mm matches the conservative default used by the cylinder
    # path's ``_VIA_CYL_MIN_RADIUS_MM``.
    _VIA_MARKER_FALLBACK_DIAM_MM: float = 0.4

    def _build_via_current_marker_groups(
        self, target_layer_ids: set[int], rail_members: set[str],
        *, show_all: bool = False, alpha: float = 1.0,
        kind_vis: dict[str, str | None] | None = None,
    ) -> list[MarkerGroup]:
        """Build a list of MarkerGroups for the 2D Via Current overlay.

        Vias whose span includes a visible layer AND whose net is on
        the selected rails are looked up in :attr:`_via_current_lookup`
        for their max-|segment-current|, then bucketed into
        :data:`_VIA_CURRENT_BUCKETS` colour bins. One MarkerGroup per
        non-empty bucket gives a heatmap-coloured marker per via with
        a bounded number of draw calls. Each marker's drawn pixel
        diameter scales with the via's physical pad diameter (so
        zooming in reveals the real footprint), floored at
        :data:`_VIA_MARKER_MIN_PX` (so zooming out doesn't collapse
        vias into invisible dots).

        ``show_all`` (the Vias row's show-everywhere eye) skips the rail and
        layer filters; ``alpha`` is the row's transparency. ``kind_vis``
        (``{kind: vis}``) decides it per via kind instead: a hidden kind is
        left out and one on its show-everywhere eye skips the filters.
        """
        if not self._via_current_lookup or self.metadata is None:
            return []
        lut = _build_cmap_lut(self._cmap_name)
        vmin = float(self._vmin)
        vmax = float(self._vmax)
        if vmax <= vmin:
            vmax = vmin + 1e-12
        n_buckets = max(2, int(self._VIA_CURRENT_BUCKETS))
        # Drawn z per visible layer: a dot's z (for marker occlusion) is the
        # highest visible layer of its span, else its span top.
        id_to_phys = {v: k for k, v in self._phys_name_to_layer_id.items()}
        lid_z = {lid: self._layer_render_z(p) for lid, p in id_to_phys.items()}
        # bucket -> list of (x, y, diameter_mm, z)
        buckets: dict[int, list[tuple[float, float, float, float]]] = {}
        row_show_all = show_all
        for v in self.metadata.get("vias", []):
            net = v.get("net", "")
            if kind_vis is not None:
                k_vis = kind_vis.get(self._via_kind(v))
                if k_vis is None:
                    continue
                show_all = (k_vis == "all")
            else:
                show_all = row_show_all
            if not show_all and rail_members and net not in rail_members:
                continue
            ls_id = v.get("layer_start")
            le_id = v.get("layer_end")
            if ls_id is None or le_id is None:
                continue
            lo, hi = (ls_id, le_id) if ls_id <= le_id else (le_id, ls_id)
            if not show_all and not any(lo <= lid <= hi
                                        for lid in target_layer_ids):
                continue
            x = float(v.get("x_mm", 0.0))
            y = float(v.get("y_mm", 0.0))
            cur = self._via_current_lookup.get((net, x, y))
            if cur is None:
                continue
            t = (cur - vmin) / (vmax - vmin)
            t = max(0.0, min(1.0, t))
            bucket = int(round(t * (n_buckets - 1)))
            # Match the 3D cylinder convention: drill diameter is the
            # actual current-carrying barrel and the value the FEM
            # solved with, so the 2D marker tracks the same metric.
            # Pad diameter (the annular ring) varies more across via
            # classes - using it makes power vs signal vias look
            # noticeably different even when their drill bores are
            # similar. Fall back to pad diameter, then to a sane
            # default, if drill data is missing.
            drill = float(v.get("hole_diameter_mm") or 0.0)
            outer = float(v.get("diameter_mm") or 0.0)
            diameter_mm = drill if drill > 0.0 else (
                outer if outer > 0.0 else self._VIA_MARKER_FALLBACK_DIAM_MM
            )
            span_z = [lid_z[lid] for lid in target_layer_ids
                      if lo <= lid <= hi and lid in lid_z]
            z = max(span_z) if span_z else lid_z.get(lo, 0.0)
            buckets.setdefault(bucket, []).append((x, y, diameter_mm, z))
        groups: list[MarkerGroup] = []
        lut_max = lut.shape[0] - 1
        bucket_div = max(1, n_buckets - 1)
        for bucket, items in buckets.items():
            lut_idx = int(round(bucket / bucket_div * lut_max))
            r, g, b = int(lut[lut_idx, 0]), int(lut[lut_idx, 1]), int(lut[lut_idx, 2])
            hex_color = _rgba_hex((r / 255.0, g / 255.0, b / 255.0), alpha)
            n = len(items)
            xs_arr = np.fromiter((it[0] for it in items), dtype=np.float64,
                                  count=n)
            ys_arr = np.fromiter((it[1] for it in items), dtype=np.float64,
                                  count=n)
            diam_arr = np.fromiter((it[2] for it in items), dtype=np.float64,
                                    count=n)
            zs_arr = np.fromiter((it[3] for it in items), dtype=np.float64,
                                 count=n)
            groups.append(MarkerGroup(
                xs=xs_arr,
                ys=ys_arr,
                zs=zs_arr,
                color=hex_color,
                symbol="o",
                size=8,  # ignored when world_diameters_mm is set
                edge_color=_rgba_hex((0.0, 0.0, 0.0), alpha),
                edge_width=0.4,
                world_diameters_mm=diam_arr,
                min_pixel_diameter=self._VIA_MARKER_MIN_PX,
            ))
        return groups

    def _update_markers_and_legend(self, phys_list: list[str],
                                   rail_names: list[str] | str) -> None:
        """Build the marker overlay + legend for the current view and
        push both to the GL viewer.

        Role markers (SOURCE / SINK / SERIES / REGULATOR), the orange
        via dots, and the Vias-tab "Go" highlight (a yellow ring at
        :attr:`_highlight_via_xy`) are drawn whenever a layer and rail
        are selected.

        Each legend row is also a per-category visibility toggle: clicking
        a row sets :attr:`_hidden_legend_keys` and the matching marker
        groups are skipped on the next render (the row stays in the
        chip, slashed).
        """
        groups: list[MarkerGroup] = []
        # Structured legend rows pushed to the GL viewer's top-right
        # chip. A row marked hidden suppresses its MarkerGroup above but
        # still appears in the chip (slashed) so the toggle is
        # discoverable + reversible.
        legend_rows: list[LegendRow] = []
        legend_seen_keys: set[str] = set()

        def _add_legend(key: str, glyph_symbol: str, color: str,
                        label: str | None = None) -> None:
            if key in legend_seen_keys:
                return
            legend_seen_keys.add(key)
            legend_rows.append(LegendRow(
                key=key,
                label=label or key,
                glyph=self._LEGEND_GLYPHS.get(glyph_symbol, "●"),
                color=color,
                hidden=key in self._hidden_legend_keys,
            ))

        # Hover-index for SOURCE/SINK markers is rebuilt from the same
        # pin walk below, so drop the stale cache up-front. ``hover_rows``
        # collects the solved-directive entries; editor-directive rows are
        # appended once the editor markers are built (see below).
        self._marker_hover_index_cache = None
        hover_rows: list[dict] = []
        # Dashed P-to-N links of solved series parts (set_series_links).
        series_links: list[tuple] = []
        # Click targets for the SERIES / BRIDGE squares. Kept apart
        # from ``hover_rows``: those feed the SOURCE / SINK current
        # tooltip, which has nothing to say about a series part.
        series_click_rows: list[dict] = []

        target_layer_ids: set[int] = set()
        for phys in phys_list:
            lid = self._phys_name_to_layer_id.get(phys)
            if lid is not None:
                target_layer_ids.add(lid)

        # In 3D mode, each marker needs its layer's z so projection
        # through the MVP places it on the correct copper plane.
        in_3d = self.view_3d_box.isChecked()
        id_to_phys = {v: k for k, v in self._phys_name_to_layer_id.items()}
        mode = self.mode_combo.currentText()
        is_via_current = (mode == _VIA_CURRENT_MODE)

        # All-copper layers are an independent visibility source for via
        # markers (see :meth:`_push_via_cylinders`); we still want to
        # enter the block when only copper eyes are on so those vias get
        # emitted. The pin walk naturally produces nothing in that case
        # because every pin's layer_id falls outside ``target_layer_ids``.
        copper_layer_ids = set(self._visible_all_copper_layer_ids().keys())
        # Vias / Plated TH Board Features rows (visibility, alpha, colour).
        # A row on its show-everywhere eye draws even with no layer eye on.
        _row_vis, via_alpha, _row_rgb = self._via_row_state("vias")
        pth_vis, pth_alpha, pth_rgb = self._via_row_state("pths")
        # Per via kind (through / blind / buried / micro): each one's own
        # sub-row visibility and colour.
        kind_state = self._via_kind_states()
        kind_vis_set = {vis for vis, _rgb in kind_state.values()}
        via_vis = ("all" if "all" in kind_vis_set
                   else "rails" if "rails" in kind_vis_set else None)
        if pth_alpha <= 0.0:
            pth_vis = None
        any_all = "all" in (via_vis, pth_vis)
        if (self.metadata is not None
                and (target_layer_ids or copper_layer_ids or any_all)):
            rail_members = set(self._effective_rail_members(rail_names))
            # Solved SOURCE / SINK / SERIES markers follow the net focus the
            # same way the editor-directive ones do (see
            # :meth:`_directive_focus_visible`). ``None`` when no focus is
            # held, so the ordinary viewer is untouched.
            focus_marker_nets = (self._editor_focus_nets
                                 if self._editor_focus_active() else None)

            # Keyed (style key, is_n_side): the P side and N side of a
            # directive draw as separate groups so the N side can carry
            # the green outline. The style key is the role, except that a
            # regulator's output and input pins have one each (see
            # _marker_style_key).
            per_role: dict[tuple[str, bool],
                           tuple[list[float], list[float],
                                 list[float], list[str | None]]] = {}
            # Designators whose schematic directive an editor directive
            # overrides - their hover rows are suppressed so the bottom
            # bar reports the (pending) editor value, not the stale one.
            overridden = self._overridden_designators()
            # Free markers hover with their names, not their EDIT_<id> keys.
            from fypa.project_file import marker_names
            project = getattr(self, "_project", None)
            marker_name_of = (marker_names(project.editor_directives)
                              if project is not None else {})
            for d in self.metadata.get("directives", []):
                role = d.get("role")
                if role not in self._ROLE_MARKER_STYLE:
                    continue
                # In editor mode the placed editor directives draw their own
                # live markers (see _editor_marker_groups), so skip the solved
                # copies of them here - otherwise each free source / sink shows
                # twice (the editable marker plus a static solved one at the
                # same anchor). Outside editor mode the solved marker is the
                # only representation, so keep it.
                if self._editor_mode and d.get("schdoc") == _EDITOR_SCHDOC:
                    continue
                directive_overridden = d.get("designator") in overridden
                directive_current = self._directive_current_for_hover(d)
                directive_label = str(
                    marker_name_of.get(d.get("designator"))
                    or d.get("label") or d.get("designator") or "")
                # (P-side, N-side) marker points of a series part, joined
                # by a dashed link below so it's clear which two squares
                # belong together when several series parts sit close.
                link_sides: tuple[list, list] | None = (
                    ([], []) if role in ("RESISTOR", "AUTO_BRIDGE") else None)
                # An auto-bridge's pads both report the surviving net after
                # the merge, so it also counts as on a visible rail when
                # either of the nets it shorted is ("GND ↔ AGND").
                bridge_on_rail = role == "AUTO_BRIDGE" and any(
                    n.strip() in rail_members
                    for n in str(d.get("shorted_nets") or "").split("↔"))
                # A regulator's two returns usually resolve to the same
                # ground pins. Such a pin belongs to neither end, so it is
                # drawn once, as the plain regulator diamond (REG RETURN),
                # not as an up and a down triangle on top of each other.
                shared_return: set[tuple] = set()
                if role == "REGULATOR":
                    def _pin_keys(term_name: str) -> set[tuple]:
                        return {
                            (p.get("layer_id"), p.get("x_mm"), p.get("y_mm"))
                            for p in ((d.get("terminals") or {}).get(term_name)
                                      or {}).get("pins") or []}
                    shared_return = _pin_keys("OUT_N") & _pin_keys("IN_N")
                for term_name, term in (d.get("terminals") or {}).items():
                    term_pins = term.get("pins") or []
                    is_n_side = term_name in _N_SIDE_TERMINALS
                    drop_shared = bool(shared_return) and term_name == "IN_N"
                    style_key = self._marker_style_key(role, term_name)
                    # Per-pin current estimate for hover. Equal split when
                    # area weighting is off; I * A_i / ΣA when the solve used
                    # area-weighted star coupling (physics_constants flag).
                    # Same equal-potential approximation as the star model -
                    # FEM pin currents can still differ when copper access
                    # to the pads is unequal.
                    n_pins = len(term_pins)
                    area_weighted = bool(
                        ((self.metadata or {}).get("physics_constants") or {})
                        .get("area_weighted_pin_coupling")
                    )
                    per_pin_currents: list[float | None]
                    if (directive_current is not None
                            and np.isfinite(directive_current)
                            and n_pins > 0):
                        if area_weighted:
                            areas = [
                                float(p.get("area_mm2") or 0.0)
                                for p in term_pins
                            ]
                            positive = [a for a in areas if a > 0.0]
                            if positive:
                                a_mean = sum(positive) / len(positive)
                                weights = [
                                    a if a > 0.0 else a_mean for a in areas
                                ]
                                wsum = sum(weights) or 1.0
                                per_pin_currents = [
                                    directive_current * w / wsum
                                    for w in weights
                                ]
                            else:
                                per_pin_currents = [
                                    directive_current / n_pins
                                ] * n_pins
                        else:
                            per_pin_currents = [
                                directive_current / n_pins
                            ] * n_pins
                    else:
                        per_pin_currents = [None] * n_pins
                    for pin_i, pin in enumerate(term_pins):
                        lid = pin.get("layer_id")
                        if lid not in target_layer_ids:
                            continue
                        pin_style_key = style_key
                        if shared_return and is_n_side and (
                                lid, pin.get("x_mm"),
                                pin.get("y_mm")) in shared_return:
                            if drop_shared:
                                continue   # drawn with OUT_N
                            pin_style_key = "REGULATOR"
                        # A solved directive's markers - both the P side and
                        # the return (N) side - show only while their net is
                        # on a visible rail. This holds in editor mode as well
                        # as normal viewing, so hiding a rail also hides its
                        # source / sink / return markers instead of leaking
                        # every rail's directives in at once. No visible rail
                        # ⇒ no rail markers (don't fall through to "show
                        # everything").
                        # An auto-bridge follows the same rail test, matched
                        # on its shorted nets as well (see bridge_on_rail).
                        if (pin.get("net") not in rail_members
                                and not bridge_on_rail):
                            continue
                        # Net focus narrows this further to the focused net:
                        # the whole point of focusing is to see one net's
                        # sources and sinks without the neighbours'. Unlike
                        # the rail test above, this one also takes
                        # AUTO_BRIDGE - an inferred short on other copper is
                        # exactly the kind of clutter focus is clearing.
                        if focus_marker_nets is not None \
                                and pin.get("net") not in focus_marker_nets:
                            continue
                        xs, ys, zs, rcs = per_role.setdefault(
                            (pin_style_key, is_n_side), ([], [], [], []))
                        px = pin.get("x_mm", 0.0)
                        py = pin.get("y_mm", 0.0)
                        xs.append(px)
                        ys.append(py)
                        phys_for_pin = id_to_phys.get(lid)
                        # Relief view: seat the marker on the lifted copper.
                        zs.append(self._relief_surface_z(
                            phys_for_pin, px, py, pin.get("net"))
                            if phys_for_pin else 0.0)
                        rcs.append(self._layer_color_for(phys_for_pin)
                                   if phys_for_pin else None)
                        if link_sides is not None:
                            link_sides[1 if is_n_side else 0].append(
                                (px, py, zs[-1]))
                            series_click_rows.append({
                                "x_mm": float(px),
                                "y_mm": float(py),
                                "designator": d.get("designator"),
                                "legend_key":
                                    self._ROLE_MARKER_STYLE[role]["label"],
                                "size_px": int(
                                    self._ROLE_MARKER_STYLE[role]["size"]),
                            })
                        if role in ("SOURCE", "SINK") and not directive_overridden:
                            hover_rows.append({
                                "x_mm": float(px),
                                "y_mm": float(py),
                                "role": role,
                                "label": directive_label,
                                "terminal": term_name,
                                "net": pin.get("net", ""),
                                "physical": phys_for_pin or "",
                                "current_a": per_pin_currents[pin_i],
                                "directive_current_a": directive_current,
                                "terminal_pin_count": n_pins,
                                "size_px": int(
                                    self._ROLE_MARKER_STYLE[role]["size"]
                                ),
                            })
                if link_sides is not None and all(link_sides):
                    style = self._ROLE_MARKER_STYLE[role]
                    if style["label"] not in self._hidden_legend_keys:
                        series_links.append((
                            _centroid3(link_sides[0]),
                            _centroid3(link_sides[1]),
                            style["color"]))

            for (style_key, is_n_side), (xs, ys, zs, rcs) in per_role.items():
                if not xs:
                    continue
                style = self._ROLE_MARKER_STYLE[style_key]
                role_key = style["label"]
                # One legend row per role (a regulator has one for its
                # output, one for its input and one for the return pins
                # the two share) - the P / N split is a marker
                # detail, not a separate legend entry. Add the row even
                # when the user has hidden it (so the toggle stays
                # reachable) but skip emitting the MarkerGroup so the
                # markers themselves disappear from the canvas.
                _add_legend(role_key, style["symbol"], style["color"])
                if role_key in self._hidden_legend_keys:
                    continue
                groups.append(MarkerGroup(
                    xs=np.asarray(xs, dtype=np.float64),
                    ys=np.asarray(ys, dtype=np.float64),
                    zs=np.asarray(zs, dtype=np.float64),
                    color=style["color"],
                    symbol=style["symbol"],
                    size=int(style["size"]),
                    edge_color=(_N_NET_MARKER_EDGE if is_n_side
                                else "#000000"),
                    edge_width=1.6,
                    ring_colors=rcs,
                    ring_width=_MARKER_LAYER_RING_W,
                ))

            # Via *markers* (dots in the Vias row colour) - 2D only; in 3D
            # the cylinders drawn natively in GL take over the same role
            # (:meth:`_push_via_cylinders` reads the same row). Visibility,
            # transparency and colour come from the Vias / Plated TH Board
            # Features rows. Skipped entirely in Via Current mode - those
            # vias come via the per-bucket coloured marker batch below so
            # the 2D view shows the same heatmap the cylinders show in 3D.
            if not is_via_current and not in_3d:
                # (x, y) -> diameter_mm: dedup across visible layers while
                # keeping each via's physical diameter so the dot is sized
                # to the real footprint. The GL viewer floors the drawn
                # size at _VIA_MARKER_MIN_PX so vias stay visible when
                # zoomed out.
                # Each dot's z (for marker occlusion) is the drawn z of the
                # highest layer it was collected on: with the layer eyes
                # that is the highest visible layer of its span, so copper
                # hides it only above every layer it reaches. The
                # show-everywhere eye collects at the span top, then any
                # drawn layer in the span raises it (the 2D selected-layer
                # lift included).
                drawn_ids = target_layer_ids | copper_layer_ids
                lid_z = {lid: self._layer_render_z(id_to_phys[lid])
                         for lid in (drawn_ids
                                     | self._via_span_layer_ids("vias")
                                     | self._via_span_layer_ids("pths"))
                         if lid in id_to_phys}

                def _add_pts(pts: dict, lid, xs_, ys_, vals,
                             *, raise_only: bool = False) -> None:
                    z = lid_z.get(lid, 0.0)
                    for x_, y_, val in zip(xs_, ys_, vals):
                        cur = pts.get((x_, y_))
                        if cur is None:
                            if not raise_only:
                                pts[(x_, y_)] = (val, z)
                        elif z > cur[1]:
                            pts[(x_, y_)] = (cur[0], z)

                def _add_via_markers(via_pts, via_rgb, *, swipe_side=None):
                    if not via_pts:
                        return
                    n_via = len(via_pts)
                    via_xs = np.fromiter((p[0] for p in via_pts),
                                         dtype=np.float64, count=n_via)
                    via_ys = np.fromiter((p[1] for p in via_pts),
                                         dtype=np.float64, count=n_via)
                    via_ds = np.fromiter((v[0] for v in via_pts.values()),
                                         dtype=np.float64, count=n_via)
                    via_zs = np.fromiter((v[1] for v in via_pts.values()),
                                         dtype=np.float64, count=n_via)
                    groups.append(MarkerGroup(
                        swipe_side=swipe_side,
                        xs=via_xs,
                        ys=via_ys,
                        zs=via_zs,
                        color=_rgba_hex(via_rgb, via_alpha),
                        symbol="o",
                        size=6,  # ignored when world_diameters_mm set
                        edge_color=_rgba_hex((0.0, 0.0, 0.0), via_alpha),
                        edge_width=0.4,
                        world_diameters_mm=via_ds,
                        min_pixel_diameter=self._VIA_MARKER_MIN_PX,
                    ))

                # Kinds sharing a visibility and colour draw as one group.
                kind_groups: dict[tuple, set[str]] = {}
                for kind, (k_vis, k_rgb) in kind_state.items():
                    if k_vis is not None:
                        kind_groups.setdefault(
                            (k_vis, tuple(k_rgb)), set()).add(kind)
                for (g_vis, via_rgb), g_kinds in kind_groups.items():
                    # No kind filter needed when the group is every kind.
                    kinds = (None if len(g_kinds) == len(kind_state)
                             else g_kinds)
                    # (x, y) -> (diameter_mm, z)
                    via_pts: dict[tuple[float, float],
                                  tuple[float, float]] = {}
                    if g_vis == "all":
                        # Every via on the board: ask once per span end with
                        # the rail filter off (a via's span always holds its
                        # own start layer).
                        for lid in self._via_span_layer_ids("vias"):
                            vxs, vys, vds = self._collect_via_positions(
                                lid, set(), rail_scoped=False, kinds=kinds)
                            _add_pts(via_pts, lid, vxs, vys, vds)
                        for lid in drawn_ids:
                            vxs, vys, vds = self._collect_via_positions(
                                lid, set(), rail_scoped=False, kinds=kinds)
                            _add_pts(via_pts, lid, vxs, vys, vds,
                                     raise_only=True)
                    elif g_vis == "rails":
                        for lid in target_layer_ids:
                            vxs, vys, vds = self._collect_via_positions(
                                lid, rail_members, kinds=kinds)
                            _add_pts(via_pts, lid, vxs, vys, vds)
                        # All-copper (second eye) layers add their own vias
                        # without the rail filter - same rule as the 3D
                        # cylinder path in :meth:`_push_via_cylinders`.
                        for lid in copper_layer_ids:
                            vxs, vys, vds = self._collect_via_positions(
                                lid, set(), rail_scoped=False, kinds=kinds)
                            _add_pts(via_pts, lid, vxs, vys, vds)
                    if getattr(self, "_whatif_view", "base") == "swipe":
                        extra = {}
                        for via in self._whatif_selected().added_vias:
                            xy = (via.x_mm, via.y_mm)
                            if xy in via_pts:
                                extra[xy] = via_pts.pop(xy)
                        _add_via_markers(extra, via_rgb, swipe_side="right")
                        # The active via index has no records for the other
                        # run's additions. Use their own spans and drill sizes.
                        ref = self._board_reference_scenario()
                        if ref and ref.added_vias:
                            md = self._board_reference_pair()[1] or {}
                            layers = md.get("enabled_copper_layer_ids") or [
                                row["layer_id"] for row in md.get("stackup", [])]
                            left = {}
                            for via in ref.added_vias:
                                rec = via.to_dict()
                                if kinds and via_record_kind(rec, layers) not in kinds:
                                    continue
                                if self._focus_hides_net(via.net):
                                    continue
                                span = via_layer_span(via.layer_start, via.layer_end, layers)
                                show = set(span) & (drawn_ids if via.net in rail_members else copper_layer_ids)
                                if g_vis != "all" and not show:
                                    continue
                                z = max((lid_z.get(lid, 0.) for lid in show), default=0.)
                                left[via.x_mm, via.y_mm] = self._via_marker_diameter_mm(rec), z
                            _add_via_markers(left, via_rgb, swipe_side="left")
                    _add_via_markers(via_pts, via_rgb)

                # PTH (plated through-hole) markers - 2D only, like vias.
                # (x, y) -> (diameter_mm, slot) so a slotted PTH draws as a
                # capsule sized to its bore while round PTHs stay dots.
                # (x, y) -> ((diameter_mm, slot), z)
                pth_pts: dict[tuple[float, float],
                              tuple[tuple[float,
                                          tuple[float, float, float, bool]
                                          | None], float]] = {}
                if pth_vis == "all":
                    for lid in self._via_span_layer_ids("pths"):
                        pxs, pys, pds, psl = self._collect_pth_positions(
                            lid, set(), rail_scoped=False)
                        _add_pts(pth_pts, lid, pxs, pys, zip(pds, psl))
                    for lid in drawn_ids:
                        pxs, pys, pds, psl = self._collect_pth_positions(
                            lid, set(), rail_scoped=False)
                        _add_pts(pth_pts, lid, pxs, pys, zip(pds, psl),
                                 raise_only=True)
                elif pth_vis == "rails":
                    for lid in target_layer_ids:
                        pxs, pys, pds, psl = self._collect_pth_positions(
                            lid, rail_members)
                        _add_pts(pth_pts, lid, pxs, pys, zip(pds, psl))
                    # All-copper (second eye) layers add their own PTHs
                    # without the rail filter - same rule as vias above:
                    # a PTH shows whenever any layer within its span has
                    # its copper eye on, regardless of net / rail.
                    for lid in copper_layer_ids:
                        pxs, pys, pds, psl = self._collect_pth_positions(
                            lid, set(), rail_scoped=False)
                        _add_pts(pth_pts, lid, pxs, pys, zip(pds, psl))
                if pth_pts:
                    n_pth = len(pth_pts)
                    pth_xs = np.fromiter((p[0] for p in pth_pts),
                                         dtype=np.float64, count=n_pth)
                    pth_ys = np.fromiter((p[1] for p in pth_pts),
                                         dtype=np.float64, count=n_pth)
                    pth_ds = np.fromiter(
                        (v[0][0] for v in pth_pts.values()),
                        dtype=np.float64, count=n_pth)
                    pth_zs = np.fromiter(
                        (v[1] for v in pth_pts.values()),
                        dtype=np.float64, count=n_pth)
                    pth_slots = [v[0][1] for v in pth_pts.values()]
                    # Only attach the obround list when at least one PTH
                    # is slotted - keeps the common all-round board on the
                    # plain circular-marker path.
                    world_obrounds = (pth_slots
                                      if any(s is not None
                                             for s in pth_slots)
                                      else None)
                    groups.append(MarkerGroup(
                        xs=pth_xs,
                        ys=pth_ys,
                        zs=pth_zs,
                        color=_rgba_hex(pth_rgb, pth_alpha),
                        symbol="o",
                        size=6,  # ignored when world_diameters_mm set
                        edge_color=_rgba_hex((0.0, 0.0, 0.0), pth_alpha),
                        edge_width=0.4,
                        world_diameters_mm=pth_ds,
                        min_pixel_diameter=self._VIA_MARKER_MIN_PX,
                        world_obrounds=world_obrounds,
                    ))

        # Via Current mode (2D fallback): emit one MarkerGroup per
        # colour bucket so each via shows its current value. The
        # scale controller already explains the ramp, so we don't add
        # legend rows for the bucketed groups.
        # The Vias row gates it the same way: hidden hides them, the
        # show-everywhere eye drops the rail / layer filter (vias the solve
        # has no current for still have no reading, so they stay off) and
        # the row's transparency fades them.
        if (is_via_current and not in_3d and via_vis is not None
                and (target_layer_ids or via_vis == "all")
                and self.metadata is not None):
            rail_members = set(self._effective_rail_members(rail_names))
            groups.extend(self._build_via_current_marker_groups(
                target_layer_ids, rail_members,
                alpha=via_alpha,
                kind_vis={k: vis for k, (vis, _rgb) in kind_state.items()},
            ))

        # Jump-highlight ring - always shown, drawn last so it sits on
        # top of every other marker. In 3D place it on the top of the
        # stackup (z=0) so it's clearly visible above the via cylinder.
        if self._highlight_via_xy is not None:
            hx, hy = self._highlight_via_xy
            groups.append(MarkerGroup(
                xs=np.array([hx], dtype=np.float64),
                ys=np.array([hy], dtype=np.float64),
                zs=np.array([0.0], dtype=np.float64),
                color="#ffff00",
                symbol="o",
                size=28,
                edge_color="#000000",
                edge_width=2.5,
                occludable=False,
            ))

        # Editor-mode directive markers (placed sources / sinks) - only
        # populated while editor mode is active. The non-editor groups are
        # cached so a free-marker drag can refresh just the markers via
        # _refresh_editor_markers without re-walking every pin.
        self._non_editor_marker_groups = list(groups)
        groups.extend(self._editor_marker_groups())
        # What-If punched vias of the selected scenario (on top).
        groups.extend(self._whatif_punch_marker_groups())

        self._gl_viewer.set_markers(groups)
        self._solved_series_links = series_links
        # A legend row the user switched off hides its squares, so they
        # must stop being click targets too.
        self._solved_series_click_rows = [
            r for r in series_click_rows
            if r["legend_key"] not in self._hidden_legend_keys]
        self._push_series_links()
        # Parts set up as SERIES that no solve has included yet (a FET
        # modelled as switched on): a dashed link, so the connection is
        # visible before there is anything to solve.
        self._refresh_pending_links()

        # Hover index = solved-directive rows + editor-directive rows, so
        # the bottom bar reports pending editor edits before a Solve.
        self._metadata_marker_hover_rows = hover_rows
        self._set_marker_hover_rows(
            hover_rows + self._editor_marker_hover_rows())

        self._gl_viewer.set_overlay_top_right_legend(legend_rows)
