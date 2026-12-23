"""Editor-mode PDN form, free markers and marker moves with undo."""
from __future__ import annotations

import logging

import numpy as np
import shapely.geometry as _sg
from fypa.gl_mesh_viewer import MarkerGroup
from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QButtonGroup,
    QComboBox,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QRadioButton,
)

from fypa.viewer.numeric import _numeric_validator, _parse_numeric_text
from fypa.viewer.overlays import (
    _EDITOR_MARKER_EDGE_W,
    _EDITOR_MARKER_SELECT_SCALE,
    _EDITOR_SCHDOC,
    _MARKER_LAYER_RING_W,
    _N_NET_MARKER_EDGE,
)
from fypa.viewer.pin_picker import PinPicker
from fypa.viewer.plain_text import plain
from fypa.viewer.theme import _T
from fypa.viewer.vias import _centroid3
from fypa.viewer.widgets import _esc


# Choices of the "Output range" selector on a SOURCE / REGULATOR.
_RANGE_NONE = "None"
_RANGE_TOLERANCE = "Tolerance"
_RANGE_MIN_MAX = "Min / max"
_RANGE_MODES = (_RANGE_NONE, _RANGE_TOLERANCE, _RANGE_MIN_MAX)


class _EditorFormMixin:
    """Editor-mode PDN form, free markers and marker moves with undo."""

    # --- Editor mode: PDN form + free markers -------------------------------

    def _ensure_project(self):
        """Return the in-memory :class:`ProjectFile`, creating an empty one
        (seeded from the loaded metadata) the first time an editor edit
        needs somewhere to live. Pickle paths stay blank until a save."""
        if self._project is None:
            from fypa.project_file import ProjectFile
            self._project = ProjectFile()
            if self.metadata:
                self._project.prjpcb_path = self.metadata.get("prjpcb_path")
                self._project.pcbdoc_path = self.metadata.get("pcbdoc_path")
                # Keep the variant the design was loaded with, so the next
                # Solve doesn't switch builds behind the user's back.
                var = self.metadata.get("variant")
                if isinstance(var, dict):
                    self._project.variant = var.get("requested")
        return self._project

    def _all_net_names(self) -> list[str]:
        """Sorted list of every net name known to this viewer - solved
        per-net layers, rail-group members, metadata copper / pads /
        vias, and any user-supplied :class:`CopperName` renames. Used
        to populate the N-net picker. Cached; invalidate by setting
        ``_all_net_names_cache`` to ``None`` after edits."""
        cached = getattr(self, "_all_net_names_cache", None)
        if cached is not None:
            return cached
        nets: set[str] = set()
        for (_phys, net) in self._index_by_pair:
            nets.add(net)
        for members in self._rail_to_members.values():
            nets.update(members)
        md = self.metadata or {}
        for rec in md.get("components", []):
            nets.update(rec.get("nets", []) or [])
        for key in ("pads", "vias", "pths", "all_copper"):
            for rec in md.get(key, []):
                n = rec.get("net")
                if n:
                    nets.add(n)
        if self._project is not None:
            for c in self._project.copper_names:
                if c.name:
                    nets.add(c.name)
        out = sorted(n for n in nets if n)
        self._all_net_names_cache = out
        return out

    def _component_center(self, designator: str | None
                          ) -> tuple[float, float] | None:
        """Centre of the named component's bounding box, or ``None``."""
        if not designator or not self.metadata:
            return None
        for rec in self.metadata.get("components", []):
            if rec.get("designator") == designator:
                bbox = rec.get("bbox")
                if bbox and len(bbox) == 4:
                    return (0.5 * (bbox[0] + bbox[2]),
                            0.5 * (bbox[1] + bbox[3]))
        return None

    def _component_pad_points(
        self, designator: str | None, nets,
        visible_layer_ids: set[int] | None = None,
        with_layer_color: bool = False,
        pin_filter=None,
    ) -> list[tuple[float, float]]:
        """Centres of the named component's pads that sit on any net in
        ``nets`` - one point per matching pin.

        Lets an editor directive draw a marker on every pin it couples to
        (mirroring the solved-directive pin markers) instead of one glyph
        at the component centre. Pad records are keyed ``"<comp>-<pad>"``
        in the metadata, so the component prefix isolates this component's
        pads. Returns ``[]`` when no pad matches, so the caller can fall
        back to :meth:`_component_center`.

        When ``visible_layer_ids`` is given, only pads sitting on at least
        one of those layers are returned - used to hide editor markers whose
        copper layer the user has turned off.

        With ``with_layer_color`` each point becomes ``(x, y, colour, z)``,
        where ``colour`` is the swatch colour of the pad's copper layer
        (preferring a visible one when filtering) - drives the layer-colour
        ring on editor markers - and ``z`` is that layer's world-z (mm) so
        the marker sits at the right depth in 3D. ``None`` / ``0.0`` when the
        pad's layer is unknown.

        ``pin_filter`` is an optional set/list of pad designators (the
        directive's PDN_PINS restriction); when given, only those pads are
        returned so a single-pin source draws one marker, not one per pad on
        the net."""
        if not designator or not self.metadata:
            return []
        want = {n for n in (nets or ()) if n}
        if not want:
            return []
        wanted_pins = ({str(p).upper() for p in pin_filter}
                       if pin_filter else None)
        id_to_phys = ({v: k for k, v in self._phys_name_to_layer_id.items()}
                      if with_layer_color else {})
        prefix = f"{designator}-"
        pts: list[tuple] = []
        for rec in self.metadata.get("pads", []):
            des = rec.get("designator") or ""
            if not des.startswith(prefix):
                continue
            if wanted_pins is not None and \
                    des[len(prefix):].upper() not in wanted_pins:
                continue
            if rec.get("net") not in want:
                continue
            lids = rec.get("layer_ids") or []
            if visible_layer_ids is not None and not any(
                    lid in visible_layer_ids for lid in lids):
                continue
            ring = rec.get("outline")
            if not ring:
                continue
            arr = np.asarray(ring, dtype=np.float64)
            if arr.ndim != 2 or arr.shape[0] < 1:
                continue
            cx = 0.5 * (float(arr[:, 0].min()) + float(arr[:, 0].max()))
            cy = 0.5 * (float(arr[:, 1].min()) + float(arr[:, 1].max()))
            if with_layer_color:
                # Colour by the pad's copper layer - favour a currently
                # visible one so a multi-layer pad rings in the layer the
                # user is actually looking at.
                lid = next((l for l in lids
                            if visible_layer_ids and l in visible_layer_ids),
                           lids[0] if lids else None)
                phys = id_to_phys.get(lid)
                color = self._layer_color_for(phys) if phys else None
                # Drawn z (2D selected-layer lift included) so the marker
                # depth-sorts with its copper.
                z = self._layer_render_z(phys) if phys else 0.0
                pts.append((cx, cy, color, z))
            else:
                pts.append((cx, cy))
        return pts

    def _pending_series_directives(self) -> list:
        """Editor SERIES directives no solve has included yet - e.g. a FET
        just set up as switched on in the Bridges tab. Once solved, the part
        is a RESISTOR directive in the metadata and drawn as a solved bar
        instead. Cheap (no pad walk), so the hover can ask on every move."""
        project = getattr(self, "_project", None)
        if project is None:
            return []
        solved = {
            str(d.get("designator") or "").strip().upper()
            for d in ((self.metadata or {}).get("directives") or [])
            if d.get("role") == "RESISTOR"
        }
        return [
            d for d in (project.editor_directives or [])
            if d.role == "SERIES" and d.kind == "component" and d.designator
            and d.p_net and d.n_net and d.resistance and d.resistance > 0
            and d.designator.strip().upper() not in solved
        ]

    def _pending_series_links(self) -> list[dict]:
        """``set_pending_links`` records for :meth:`_pending_series_directives`
        whose pads sit on a visible layer: each side's pads (pin-filtered, as
        the solve will couple them) and a label."""
        links: list[dict] = []
        directives = self._pending_series_directives()
        if not directives:
            return links
        visible = self._visible_layer_ids()
        for d in directives:
            a = self._component_pad_points(
                d.designator, [d.p_net], visible, with_layer_color=True,
                pin_filter=d.p_pins)
            b = self._component_pad_points(
                d.designator, [d.n_net], visible, with_layer_color=True,
                pin_filter=d.n_pins)
            if not a or not b:
                continue
            links.append({
                "designator": d.designator,
                "a": [(p[0], p[1], p[3]) for p in a],
                "b": [(p[0], p[1], p[3]) for p in b],
                "label": f"{d.designator} (unsolved)",
            })
        return links

    def _refresh_pending_links(self) -> None:
        gl = getattr(self, "_gl_viewer", None)
        if gl is None:
            return
        try:
            gl.set_pending_links(self._pending_series_links())
        except Exception:  # noqa: BLE001 - a missing overlay is cosmetic
            logging.getLogger(__name__).debug(
                "pending SERIES links not drawn", exc_info=True)

    def _directive_for_selection(self):
        """Return the :class:`EditorDirective` matching the current
        selection (component designator or free-marker id), or ``None``."""
        sel = self._editor_selection
        if not sel or self._project is None:
            return None
        if sel.get("kind") == "component":
            # A part can carry several editor directives (a load on two
            # rails); the Topology sidebar names the one it is editing.
            did = sel.get("directive_id")
            if did:
                d = self._project.directive_by_id(did)
                if d is not None:
                    return d
            des = sel.get("designator")
            for d in self._project.editor_directives:
                if d.kind == "component" and d.designator == des:
                    return d
        elif sel.get("kind") == "free":
            return self._project.directive_by_id(sel.get("id") or "")
        return None

    @staticmethod
    def _clear_layout(layout) -> None:
        """Remove and delete every widget / nested layout in ``layout``."""
        from fypa.viewer.window import PdnViewer
        while layout.count():
            item = layout.takeAt(0)
            w = item.widget()
            if w is not None:
                w.deleteLater()
            else:
                child = item.layout()
                if child is not None:
                    PdnViewer._clear_layout(child)

    @staticmethod
    def _set_combo(combo: QComboBox, value: str) -> None:
        """Select ``value`` in ``combo``, adding it first if absent."""
        if value is None:
            return
        if combo.findText(value) < 0:
            combo.addItem(value)
        combo.setCurrentText(value)

    def _focus_restrict_net_pickers(self) -> None:
        """Global Focus: the P (OUT) and IN net pickers list only the focused
        rail's nets. A picker already set to another rail's net (a
        regulator's far end) keeps that one entry, read-only. The N net
        picker is left alone - a return net is never on the rail itself."""
        nets = getattr(self, "_global_focus_nets", lambda: None)()
        if nets is None:
            return
        rail = self._global_focus_rail()
        for attr in ("_ef_pnet", "_ef_innet"):
            combo = getattr(self, attr, None)
            if combo is None:
                continue
            current = combo.currentText()
            inside = current in nets or not current
            combo.blockSignals(True)
            try:
                for i in range(combo.count() - 1, -1, -1):
                    text = combo.itemText(i)
                    keep = (text in nets) if inside else (text == current)
                    if not keep:
                        combo.removeItem(i)
                if inside and current and combo.findText(current) >= 0:
                    combo.setCurrentText(current)
            finally:
                combo.blockSignals(False)
            combo.setEnabled(inside)
            combo.setToolTip(
                plain("" if inside else
                f"On another rail - exit Global Focus ({rail}) to change it."))

    def _form_p_nets(self, sel: dict) -> list[str]:
        """Candidate P-net names for the form's P picker, given the
        selection: a component offers its pins' nets; a free marker offers
        the connected-copper group it sits on."""
        if sel.get("kind") == "component":
            return list(sel.get("nets", []) or []) or self._all_net_names()
        d = self._directive_for_selection()
        if d is not None and d.p_net:
            return sorted(self._connected_nets(d.p_net)) or [d.p_net]
        return self._all_net_names()

    def _form_n_nets(self, sel: dict, role: str) -> list[str]:
        """Candidate N-net names for the form's N picker. A component SERIES
        element bridges two of its own pads, so it offers only the
        component's pin nets; SOURCE / SINK keep every board net because
        their N terminal can sit on another part (PDN_N_DES)."""
        if role in ("SERIES", "REGULATOR") and sel.get("kind") == "component":
            nets = [n for n in (sel.get("nets", []) or [])
                    if n and n != "(none)"]
            if nets:
                return nets
        return self._all_net_names()

    def _refresh_nnet_items(self, role: str) -> None:
        """Repopulate the N picker for ``role``, keeping the current pick
        when it is still offered (or is the loaded directive's own N net).
        When a SERIES pick would land on the P net, move it to the
        component's other net."""
        combo = getattr(self, "_ef_nnet", None)
        sel = self._editor_selection
        if combo is None or not sel:
            return
        items = self._form_n_nets(sel, role)
        cur = combo.currentText()
        keep = getattr(self, "_ef_nnet_keep", None)
        combo.blockSignals(True)
        try:
            combo.clear()
            combo.addItems(items)
            if role == "REGULATOR" and not keep:
                gnd = next((n for n in items if "GND" in n.upper()), None)
                if gnd is not None:
                    combo.setCurrentText(gnd)
                elif cur and cur in items:
                    self._set_combo(combo, cur)
            elif cur and (cur in items or cur == keep):
                self._set_combo(combo, cur)
            elif role == "SERIES" and len(items) > 1:
                p = self._ef_pnet.currentText()
                combo.setCurrentText(next((n for n in items if n != p),
                                          items[0]))
        finally:
            combo.blockSignals(False)

    @staticmethod
    def _terminal_net_label(term: dict | None) -> str:
        """Human label for a metadata directive terminal - its named net,
        else its pins' nets, else an ideal-return / dash placeholder."""
        if not term:
            return "-"
        if term.get("ideal_return"):
            return "ideal 0 V return"
        rn = term.get("requested_net")
        if rn:
            return rn
        nets = sorted({p.get("net") for p in term.get("pins", []) or []
                       if p.get("net")})
        return ", ".join(nets) if nets else "-"

    def _schematic_directives_for(self, sel: dict) -> list[dict]:
        """Schematic PDN directives (from the solve metadata) belonging to
        the selected component - matched by designator, or by a directive
        terminal pin landing inside the component's bounding box (robust to
        multi-channel designator re-basing)."""
        if not self.metadata:
            return []
        des = sel.get("designator")
        bbox = sel.get("bbox")
        out: list[dict] = []
        # Nobody wrote an auto-bridge or an auto-SERIES - they are FYPA's,
        # shown by the series block instead of as schematic directives.
        auto = self._auto_series_designators()
        for d in self.metadata.get("directives", []):
            if (d.get("role") == "AUTO_BRIDGE"
                    or str(d.get("designator") or "").strip().upper()
                    in auto):
                continue
            # Skip directives the editor itself synthesised: a free marker's
            # solved directive carries a synthetic pin at the marker's anchor,
            # which can land inside some component's bbox and would otherwise
            # be reported (and Unlock-able) as that component's "schematic"
            # directive - duplicating the free marker onto a component.
            if d.get("schdoc") == _EDITOR_SCHDOC:
                continue
            if des and d.get("designator") == des:
                out.append(d)
                continue
            if bbox and len(bbox) == 4:
                x0, y0, x1, y1 = bbox
                hit = False
                for term in (d.get("terminals") or {}).values():
                    for pin in term.get("pins", []) or []:
                        px, py = pin.get("x_mm"), pin.get("y_mm")
                        if (px is not None and py is not None
                                and x0 <= px <= x1 and y0 <= py <= y1):
                            hit = True
                            break
                    if hit:
                        break
                if hit:
                    out.append(d)
        return out

    def _build_schematic_info(self, lay, directives: list[dict]) -> None:
        """Read-only panel block describing a component's existing Altium
        schematic PDN directives (PDN_ROLE / PDN_V / PDN_I / PDN_*_NET)."""
        t = _T()
        blocks: list[str] = []
        for d in directives:
            # A ResistorSpec carries the role "RESISTOR" in solve metadata;
            # show the user-facing "SERIES" name to match the editor form.
            role = d.get("role", "?")
            if role == "RESISTOR":
                role = "SERIES"
            # Same wording as the Topology block (10 A, 5 mΩ, BUCK · 1 V),
            # not the raw value_str ("1e+04 mA").
            from fypa.topology.rows import directive_value_text
            val = directive_value_text(d)
            terms = d.get("terminals") or {}
            tparts = [
                f"{tname}&nbsp;=&nbsp;"
                f"{_esc(self._terminal_net_label(terms[tname]))}"
                for tname in ("P", "N", "OUT_P", "OUT_N", "IN_P", "IN_N")
                if tname in terms
            ]
            head = f"<b>{_esc(role)}</b>"
            if val:
                head += f" &middot; {_esc(val)}"
            blocks.append(head + "<br>" + " &nbsp; ".join(tparts))
        box = QLabel(
            f"<span style='color:{t['fg_muted']};'>Defined in the "
            f"schematic</span><br>{'<br><br>'.join(blocks)}"
        )
        box.setWordWrap(True)
        box.setTextFormat(Qt.RichText)
        box.setStyleSheet(
            f"QLabel {{ border: 1px solid {t['border']}; border-radius: 4px;"
            f" padding: 6px; background-color: {t['bg_alt']}; }}"
        )
        lay.addWidget(box)
        note = QLabel(
            "This rail is set up in the schematic. Unlock it to "
            "override these values in FYPA for a re-solve."
        )
        note.setWordWrap(True)
        note.setStyleSheet(f"color: {t['fg_muted']}; font-size: 8pt;")
        lay.addWidget(note)
        # Unlock button - for editable roles (SOURCE / SINK / SERIES /
        # REGULATOR). A schematic SERIES carries the RESISTOR role name in
        # solve metadata.
        if any(d.get("role") in ("SOURCE", "SINK", "RESISTOR", "REGULATOR")
               for d in directives):
            unlock = QPushButton("🔓  Unlock to edit")
            unlock.setToolTip(
                "Edit these PDN values in FYPA - the edited directive "
                "overrides the schematic one on the next solve."
            )
            unlock.clicked.connect(self._on_editor_unlock)
            lay.addWidget(unlock)

    def _unlockable_schematic_directive(self, sel: dict) -> dict | None:
        """The first SOURCE / SINK / SERIES / REGULATOR schematic directive
        on the selected component - the one the Unlock button / form edits.
        A schematic SERIES carries the ``RESISTOR`` role in solve metadata
        (named after its ResistorSpec)."""
        for d in self._schematic_directives_for(sel):
            if d.get("role") in ("SOURCE", "SINK", "RESISTOR", "REGULATOR"):
                return d
        return None

    @staticmethod
    def _terminal_primary_net(term: dict | None) -> str | None:
        """One representative net for a metadata directive terminal - its
        named net, else its first pin's net. ``None`` for an ideal return."""
        if not term or term.get("ideal_return"):
            return None
        rn = term.get("requested_net")
        if rn:
            return rn
        for p in term.get("pins", []) or []:
            if p.get("net"):
                return p["net"]
        return None

    @staticmethod
    def _terminal_pin_pads(term: dict | None) -> list[str]:
        """Pad designators of a metadata directive terminal's pins - the
        PDN_PINS set the schematic resolved to. ``[]`` for an ideal return or
        a terminal with no pins.

        Uses the raw ``pad`` field (not a compound ``J2-1`` label). Dedupes
        case-insensitively so multi-DES terminals with the same pad number on
        several connectors seed a single PDN_PINS entry.
        """
        if not term or term.get("ideal_return"):
            return []
        seen: set[str] = set()
        out: list[str] = []
        for p in term.get("pins", []) or []:
            pad = p.get("pad")
            if pad in (None, ""):
                continue
            pad_s = str(pad)
            # Legacy metadata prefixed pad as ``COMP-PAD``; strip when the
            # component field matches the prefix so Unlock stays resolvable.
            comp = p.get("component")
            if (comp and pad_s.upper().startswith(str(comp).upper() + "-")):
                pad_s = pad_s[len(str(comp)) + 1:]
            key = pad_s.upper()
            if key in seen:
                continue
            seen.add(key)
            out.append(pad_s)
        return out

    @staticmethod
    def _terminal_des_list(term: dict | None,
                           host: str | None) -> list[str]:
        """Unique component designators that contributed pins to ``term``.

        Used to seed P DES / N DES on Unlock. Host-only terminals return
        ``[]`` (blank DES ⇒ host component). Multi-connector terminals return
        every unique ``component`` that contributed a pin (order preserved).
        """
        if not term or term.get("ideal_return"):
            return []
        seen: set[str] = set()
        out: list[str] = []
        for p in term.get("pins", []) or []:
            c = p.get("component")
            if not c:
                continue
            key = str(c).upper()
            if key in seen:
                continue
            seen.add(key)
            out.append(str(c))
        if not out:
            return []
        if host and len(out) == 1 and out[0].upper() == str(host).upper():
            return []
        return out

    @staticmethod
    def _pin_display_pad(pin: dict | None) -> str:
        """Display label for a metadata pin - prefer compound ``pad_label``."""
        if not pin:
            return ""
        label = pin.get("pad_label")
        if label:
            return str(label)
        pad = pin.get("pad", "")
        comp = pin.get("component")
        if comp and pad:
            return f"{comp}-{pad}"
        return "" if pad is None else str(pad)

    @staticmethod
    def _parse_pin_field(text: str | None) -> list[str] | None:
        """Parse a comma-separated 'Pins' field into a pad-designator list,
        or ``None`` when blank (⇒ every pad of the component on the net)."""
        if not text:
            return None
        pins = [p.strip() for p in text.replace(";", ",").split(",")
                if p.strip()]
        return pins or None

    def _on_editor_unlock(self) -> None:
        """Unlock a schematic-defined component for editing - the read-only
        info is replaced by the editable form, seeded from the schematic
        directive. Applying it overrides the schematic directive."""
        sel = self._editor_selection
        if sel and sel.get("kind") == "component":
            sel["unlocked"] = True
            self._populate_editor_form()

    def _build_free_marker_location(self, lay, directive) -> None:
        """Location block for a selected free marker: a layer picker plus
        editable X / Y boxes and marker-edit undo / redo buttons (covering
        both moves and deletes). The layer is offered as a drop-down listing
        only the copper layers that carry the marker's net at its current
        X / Y - so the marker can be re-pinned to another layer of the same
        rail at the same spot (a stacked plane / pour). When the net exists on
        just one layer there, the picker collapses to a read-only label."""
        t = _T()
        lay.addWidget(QLabel("Location"))
        form = QFormLayout()
        form.setContentsMargins(0, 0, 0, 0)

        ax, ay = directive.anchor_xy or (0.0, 0.0)
        net = getattr(directive, "p_net", None) or None
        cur_lid = self._free_marker_layer_id(directive)
        options = self._layers_with_net_at(float(ax), float(ay), net)
        # Guarantee the marker's current layer is always selectable, even if a
        # boundary-point containment test happened to miss it.
        if cur_lid is not None and not any(lid == cur_lid for lid, _ in options):
            options.insert(0, (cur_lid, directive.layer or "?"))

        self._ef_layer_combo = None
        if len(options) > 1:
            combo = QComboBox()
            for lid, phys in options:
                combo.addItem(phys, lid)
            sel_idx = next(
                (i for i, (lid, _) in enumerate(options) if lid == cur_lid),
                0,
            )
            combo.setCurrentIndex(sel_idx)
            combo.setToolTip(
                "Move this marker to another copper layer that carries the "
                "same net at this X / Y (e.g. a stacked plane or pour).")
            combo.currentIndexChanged.connect(
                self._on_free_marker_layer_changed)
            self._ef_layer_combo = combo
            form.addRow("Layer", combo)
        else:
            layer_lbl = QLabel(plain(directive.layer or "?"))
            layer_lbl.setToolTip(
                "This net only exists on one copper layer at this location.")
            layer_lbl.setStyleSheet(f"color: {t['fg_muted']};")
            form.addRow("Layer", layer_lbl)

        self._ef_loc_x = QLineEdit(f"{float(ax):.4f}")
        self._ef_loc_x.setValidator(
            _numeric_validator(self, bottom=-1e9, top=1e9))
        self._ef_loc_x.setToolTip("X position (mm) - must stay on copper")
        self._ef_loc_x.editingFinished.connect(
            self._on_free_marker_coord_edited)
        form.addRow("X (mm)", self._ef_loc_x)
        self._ef_loc_y = QLineEdit(f"{float(ay):.4f}")
        self._ef_loc_y.setValidator(
            _numeric_validator(self, bottom=-1e9, top=1e9))
        self._ef_loc_y.setToolTip("Y position (mm) - must stay on copper")
        self._ef_loc_y.editingFinished.connect(
            self._on_free_marker_coord_edited)
        form.addRow("Y (mm)", self._ef_loc_y)
        lay.addLayout(form)

        hint = QLabel(
            "Drag the marker, or edit X / Y - the location must stay on "
            "copper of its layer, or it reverts.")
        hint.setWordWrap(True)
        hint.setStyleSheet(f"color: {t['fg_muted']}; font-size: 8pt;")
        lay.addWidget(hint)

        moves = QHBoxLayout()
        self._ef_undo_move = QPushButton("↶ Undo")
        self._ef_undo_move.setToolTip(
            "Undo the last free-marker edit (move or delete)")
        self._ef_undo_move.clicked.connect(self._undo_marker_action)
        self._ef_redo_move = QPushButton("↷ Redo")
        self._ef_redo_move.setToolTip(
            "Redo the last undone free-marker edit (move or delete)")
        self._ef_redo_move.clicked.connect(self._redo_marker_action)
        moves.addWidget(self._ef_undo_move)
        moves.addWidget(self._ef_redo_move)
        lay.addLayout(moves)
        self._update_marker_undo_buttons()

    def _populate_copper_name_form(self, sel: dict) -> None:
        """Populate the right-hand form with a single-field form for
        naming a copper piece that has no Altium net name. The click
        anchor + layer pin the rename to one specific polygon - other
        disjoint unnamed copper on the board is unaffected. When the
        same polygon already carries a :class:`CopperName`, the form
        title flips to "Named copper" and the field is pre-filled with
        the saved name so the user can review / edit / re-apply."""
        t = _T()
        lay = self._editor_form_layout
        ax, ay = sel.get("anchor_xy") or (0.0, 0.0)
        layer_id = sel.get("layer_id")
        phys = None
        if layer_id is not None:
            id_to_phys = {v: k
                          for k, v in self._phys_name_to_layer_id.items()}
            phys = id_to_phys.get(int(layer_id))

        # Polygon-based lookup (NOT a strict anchor match) so a re-click
        # at any point on the named piece restores the saved name.
        existing = self._copper_name_at(
            float(ax), float(ay), int(layer_id))

        if existing is not None:
            lay.addWidget(QLabel("<b>Named copper</b>"))
            hint = QLabel(
                "This copper is named <b>" + _esc(existing.name)
                + "</b> - edit the name below and Apply to rename it, or "
                "leave it as-is. Other disjoint unnamed copper is "
                "unaffected."
            )
        else:
            lay.addWidget(QLabel("<b>Unnamed copper</b>"))
            hint = QLabel(
                "This copper has no net name in the design. Give it a name "
                "here to make it solvable - only this piece is named, "
                "other disjoint unnamed copper stays as <b>(none)</b>."
            )
        hint.setWordWrap(True)
        hint.setStyleSheet(f"color: {t['fg_muted']}; font-size: 8pt;")
        lay.addWidget(hint)

        info = QFormLayout()
        info.setContentsMargins(0, 0, 0, 0)
        layer_lbl = QLabel(plain(phys or "?"))
        layer_lbl.setStyleSheet(f"color: {t['fg_muted']};")
        info.addRow("Layer", layer_lbl)
        loc_lbl = QLabel(f"({float(ax):.4f}, {float(ay):.4f}) mm")
        loc_lbl.setStyleSheet(f"color: {t['fg_muted']};")
        info.addRow("At", loc_lbl)
        lay.addLayout(info)

        form = QFormLayout()
        form.setContentsMargins(0, 0, 0, 0)
        self._ef_copper_name = QLineEdit()
        self._ef_copper_name.setPlaceholderText("e.g. STAR_GND_PAD")
        if existing is not None:
            self._ef_copper_name.setText(existing.name)
        self._ef_copper_name.returnPressed.connect(self._on_apply_copper_name)
        form.addRow("Net name", self._ef_copper_name)
        lay.addLayout(form)

        btns = QHBoxLayout()
        self._ef_copper_name_apply = QPushButton("Apply")
        self._ef_copper_name_apply.clicked.connect(self._on_apply_copper_name)
        btns.addWidget(self._ef_copper_name_apply)
        lay.addLayout(btns)

        self._ef_copper_name_status = QLabel("")
        self._ef_copper_name_status.setWordWrap(True)
        self._ef_copper_name_status.setStyleSheet(
            f"color: {t['fg_muted']}; font-size: 8pt;")
        lay.addWidget(self._ef_copper_name_status)

    def _on_apply_copper_name(self) -> None:
        """Validate the entered name, save it as a :class:`CopperName`
        rename, and retroactively re-derive ``p_net`` for any free
        markers already placed on the same polygon (their ``"(none)"``
        becomes the new name so the resolve guard accepts them)."""
        sel = self._editor_selection
        if (not sel or sel.get("kind") != "copper"
                or sel.get("anchor_xy") is None
                or sel.get("layer_id") is None):
            return
        edit = getattr(self, "_ef_copper_name", None)
        status = getattr(self, "_ef_copper_name_status", None)
        if edit is None:
            return
        raw = edit.text().strip()
        t = _T()

        def _err(msg: str) -> None:
            if status is not None:
                status.setText(f"<span style='color:{t['warn']};'>"
                               f"{_esc(msg)}</span>")

        if not raw:
            _err("Enter a net name.")
            return
        if raw == "(none)" or raw.lower() in {"none", "(none)"}:
            _err("'(none)' is the unnamed-copper sentinel - pick a real name.")
            return
        # Disallow reusing an existing named net - that would let the user
        # silently merge this unnamed copper onto another rail without the
        # connectivity to support it (and confuse the FEM matrix).
        existing_nets = {n for n in self._all_net_names() if n != "(none)"}
        anchor = (float(sel["anchor_xy"][0]), float(sel["anchor_xy"][1]))
        layer_id = int(sel["layer_id"])
        # Find an existing rename via polygon containment so a re-click at
        # a different point on the same piece updates the same record
        # instead of creating a duplicate CopperName.
        prev = self._copper_name_at(anchor[0], anchor[1], layer_id)
        if raw in existing_nets and (prev is None or prev.name != raw):
            _err(f"'{raw}' is already a net on this board - pick a "
                 "different name.")
            return

        from fypa.project_file import CopperName
        proj = self._ensure_project()
        if prev is not None:
            prev.name = raw
        else:
            proj.upsert_copper_name(CopperName(
                anchor_xy=anchor, layer_id=layer_id, name=raw,
            ))
        # Net-name cache is stale now - the new name needs to appear in
        # dropdowns and connectivity probes immediately.
        self._all_net_names_cache = None
        # Retroactively update any free marker already placed on the same
        # piece of unnamed copper so the resolve guard accepts it.
        updated = 0
        for d in proj.editor_directives:
            if (d.kind == "free" and d.p_net == "(none)"
                    and d.anchor_xy is not None):
                pick = self._editor_copper_pick(
                    float(d.anchor_xy[0]), float(d.anchor_xy[1]))
                if pick and pick.get("net") == raw:
                    d.p_net = raw
                    updated += 1
        self._mark_project_dirty()
        # Promote the selection to the now-named net so the connectivity
        # highlight tracks it. Keep the form widgets in place (don't call
        # _populate_editor_form) - that preserves the user's text in the
        # field and keeps the success status visible until the next
        # interaction. The metadata still holds the renamed pieces as
        # ``"(none)"`` until the next solve, so we keep the polygon-based
        # highlight set to light them up.
        sel["net"] = raw
        highlight_polys: set[tuple[int, int]] = set()
        seed_poly = self._copper_poly_under_point(anchor[0], anchor[1], layer_id)
        if seed_poly is not None:
            highlight_polys = self._connected_copper_polys(layer_id, seed_poly)
        self._apply_editor_highlight(
            self._connected_nets(raw), polys=highlight_polys)
        msg = f"Named - this copper is now <b>{_esc(raw)}</b>."
        if updated:
            msg += (f" Updated {updated} existing marker"
                    f"{'s' if updated != 1 else ''}.")
        if status is not None:
            status.setText(f"<span style='color:{t['ok']};'>{msg}</span>")
        # Naming the first piece of copper enables the SOURCE / SINK
        # free-marker buttons - without this refresh they'd stay greyed
        # out (and tooltipped as "no named copper") until the next event
        # nudged a marker-button sync.
        self._sync_marker_buttons()
        # The newly-named copper changes the net inventory - refresh the
        # table so the new name appears (or an old "(none)" row shrinks).
        self._refresh_net_table()

    def _populate_editor_form(self) -> None:
        """(Re)build the form for the current selection: the PDN-role
        form for a component / free-marker, the copper-naming form for
        unnamed copper (``net == "(none)"``), or nothing for a plain
        named-copper selection."""
        if not hasattr(self, "_editor_form_layout"):
            return
        self._clear_layout(self._editor_form_layout)
        if self._editor_multi:
            self._populate_multi_editor_form()
            return
        self._clear_layout(self._multi_form_layout)
        sel = self._editor_selection
        if self._is_copper_name_selection(sel):
            self._populate_copper_name_form(sel)
            self._update_editor_panel()
            return
        if not sel or sel.get("kind") not in ("component", "free"):
            self._update_editor_panel()
            return
        t = _T()
        lay = self._editor_form_layout
        existing = self._directive_for_selection()

        if sel["kind"] == "component":
            title = f"Component <b>{_esc(sel.get('designator') or '?')}</b>"
        else:
            title = "<b>Free marker</b>"
        lay.addWidget(QLabel(plain(title)))

        # Free markers are moveable - a fixed-layer label, editable X / Y
        # boxes, and dedicated move undo / redo. Attributes are reset here
        # so the rest of the form (and the drag path) never touches a
        # QLineEdit left dangling by the _clear_layout above.
        self._ef_loc_x = None
        self._ef_loc_y = None
        self._ef_undo_move = None
        self._ef_redo_move = None
        self._ef_layer_combo = None
        self._ef_name = None
        if sel["kind"] == "free" and existing is not None:
            from fypa.project_file import MARKER_NAME_MAX

            name_form = QFormLayout()
            name_form.setContentsMargins(0, 0, 0, 0)
            self._ef_name = QLineEdit(existing.name or "")
            self._ef_name.setMaxLength(MARKER_NAME_MAX)
            self._ef_name.setPlaceholderText("automatic (SRC1, SNK2 ...)")
            self._ef_name.setToolTip(
                "What this marker is called on the Topology tab, in Manual "
                "setup, in the report and on the Board. Leave blank for an "
                "automatic name. Saved with Apply.")
            name_form.addRow("Name", self._ef_name)
            lay.addLayout(name_form)
            self._build_free_marker_location(lay, existing)

        # A component carrying PDN_* directives in the Altium schematic is
        # shown read-only with an Unlock button - until the user unlocks it
        # (or an editor override already exists), no editable form appears.
        sch_unlock: dict | None = None
        if sel["kind"] == "component":
            series = self._series_info(sel.get("designator"))
            sch = self._schematic_directives_for(sel)
            locked = bool(sch) and existing is None and not sel.get("unlocked")
            if series is not None:
                # The schematic box below repeats the value and nets.
                self._build_series_block(lay, series, show_terms=not locked)
            if locked:
                self._build_schematic_info(lay, sch)
                self._update_editor_panel()
                return
            if (series is not None and existing is None
                    and series["source"] in ("auto", "merged")):
                # FYPA's own model - the buttons above are the way to change
                # it, so no blank SOURCE form under them.
                self._update_editor_panel()
                return
            sch_unlock = self._unlockable_schematic_directive(sel)

        form = QFormLayout()
        form.setContentsMargins(0, 0, 0, 0)
        self._ef_role = QComboBox()
        # SERIES is component-bound only - it bridges two real pads, so a
        # single-anchor free marker can't express it. Offer SERIES for a
        # component selection (or when editing a directive that is already
        # SERIES), never for a fresh free marker.
        role_items = ["SOURCE", "SINK"]
        if sel["kind"] == "component" or (
                existing is not None and existing.role == "SERIES"):
            role_items.append("SERIES")
        # REGULATOR is a real part with input and output pins - component
        # selections only.
        if sel["kind"] == "component":
            role_items.append("REGULATOR")
        self._ef_role.addItems(role_items)
        self._ef_role.currentTextChanged.connect(self._on_editor_role_changed)
        form.addRow("PDN role", self._ef_role)
        self._ef_value = QLineEdit()
        # No floor: a SOURCE / REGULATOR may sit on a negative rail (-15 V).
        # A load's current and a resistance are checked on Apply instead.
        self._ef_value.setValidator(
            _numeric_validator(self, bottom=None, top=1e12))
        self._ef_value_label = QLabel("Voltage (V)")
        form.addRow(self._ef_value_label, self._ef_value)
        # SINK-only optional minimum acceptable rail voltage (PDN_MIN_V
        # equivalent). Blank disables the per-pin pass/fail check. Visibility
        # is toggled by _on_editor_role_changed below.
        self._ef_min_v = QLineEdit()
        self._ef_min_v.setValidator(_numeric_validator(self, top=1e12))
        self._ef_min_v.setToolTip(
            "Optional: minimum acceptable rail voltage at this sink's pins. "
            "Leave blank to skip the check. Sinks below this voltage are "
            "flagged red in the Nodes table. On a negative rail it is a size: "
            "14.5 for a -15 V load that needs at least 14.5 V."
        )
        self._ef_min_v_label = QLabel("Min V (V)")
        form.addRow(self._ef_min_v_label, self._ef_min_v)
        self._ef_max_v = QLineEdit()
        self._ef_max_v.setValidator(_numeric_validator(self, top=1e12))
        self._ef_max_v.setToolTip(
            "Optional: maximum acceptable voltage at this sink's pins "
            "(PDN_MAX_V). Checked with the rail lightly loaded and its "
            "source at the top of its range. Leave blank to skip the check. "
            "On a negative rail it is a size, like Min V."
        )
        self._ef_max_v_label = QLabel("Max V (V)")
        form.addRow(self._ef_max_v_label, self._ef_max_v)
        # SOURCE / REGULATOR: optional output range, as a tolerance or as
        # explicit limits (PDN_V_TOL, or PDN_V_MIN / PDN_V_MAX). The solve
        # runs at the nominal; the checks use the ends of the range.
        self._ef_range_mode = QComboBox()
        self._ef_range_mode.addItems(list(_RANGE_MODES))
        self._ef_range_mode.setToolTip(
            "Optional: how far the output can sit from the voltage above. "
            "Loads are then checked at the nominal and at the ends of this "
            "range."
        )
        self._ef_range_mode.currentTextChanged.connect(
            lambda _t: self._on_editor_role_changed(self._ef_role.currentText()))
        self._ef_range_mode_label = QLabel("Output range")
        form.addRow(self._ef_range_mode_label, self._ef_range_mode)
        self._ef_tol = QLineEdit()
        self._ef_tol.setPlaceholderText("5%, 50mV or +3/-5%")
        self._ef_tol.setToolTip(
            "Tolerance on the output voltage (PDN_V_TOL): a percentage of "
            "the nominal, or volts with a unit. +3/-5% gives different "
            "amounts above and below."
        )
        self._ef_tol_label = QLabel("Tolerance")
        form.addRow(self._ef_tol_label, self._ef_tol)
        self._ef_vmin = QLineEdit()
        # The supply's range is written like its voltage: signed.
        self._ef_vmin.setValidator(
            _numeric_validator(self, bottom=None, top=1e12))
        self._ef_vmin.setToolTip(
            "Lowest output voltage (PDN_V_MIN). Blank = the nominal.")
        self._ef_vmin_label = QLabel("Output min (V)")
        form.addRow(self._ef_vmin_label, self._ef_vmin)
        self._ef_vmax = QLineEdit()
        # The supply's range is written like its voltage: signed.
        self._ef_vmax.setValidator(
            _numeric_validator(self, bottom=None, top=1e12))
        self._ef_vmax.setToolTip(
            "Highest output voltage (PDN_V_MAX). Blank = the nominal.")
        self._ef_vmax_label = QLabel("Output max (V)")
        form.addRow(self._ef_vmax_label, self._ef_vmax)
        # REGULATOR-only: converter type, efficiency and SMPS topology
        # (PDN_REGULATOR_TYPE / PDN_REGULATOR_EFFICIENCY / PDN_SMPS_TOPOLOGY).
        self._ef_reg_type = QComboBox()
        self._ef_reg_type.addItems(["LDO", "SMPS"])
        self._ef_reg_type.setToolTip(
            "LDO: input current equals output current. SMPS: input current "
            "is Vout·Iout / (Vin·η).")
        self._ef_reg_type.currentTextChanged.connect(
            lambda _t: self._on_editor_role_changed(self._ef_role.currentText()))
        self._ef_reg_type_label = QLabel("Type")
        form.addRow(self._ef_reg_type_label, self._ef_reg_type)
        self._ef_eff = QLineEdit()
        self._ef_eff.setValidator(_numeric_validator(self, top=100))
        self._ef_eff.setPlaceholderText("100")
        self._ef_eff.setToolTip("SMPS efficiency in percent (blank = 100 %).")
        self._ef_eff_label = QLabel("Efficiency (%)")
        form.addRow(self._ef_eff_label, self._ef_eff)
        self._ef_topo = QComboBox()
        self._ef_topo.addItems(["-", "BUCK", "BOOST", "BUCKBOOST", "INVERTER"])
        self._ef_topo.setToolTip("Optional SMPS topology (PDN_SMPS_TOPOLOGY).")
        self._ef_topo_label = QLabel("Topology")
        form.addRow(self._ef_topo_label, self._ef_topo)
        # Multi-phase SMPS: per phase a power stage and an inductor, as two
        # designator lists in phase order (blank for a single phase).
        self._ef_phase_in = QLineEdit()
        self._ef_phase_in.setPlaceholderText("optional - e.g. U10, U11")
        self._ef_phase_in.setToolTip(
            "Multi-phase only: each phase's power stage, in phase order. Its "
            "pins on the IN net draw that phase's input current, its pins on "
            "GND carry the returns. Blank for a single-phase regulator.")
        self._ef_phase_in_label = QLabel("Phase stages")
        form.addRow(self._ef_phase_in_label, self._ef_phase_in)
        self._ef_phase_out = QLineEdit()
        self._ef_phase_out.setPlaceholderText("optional - e.g. L10, L11")
        self._ef_phase_out.setToolTip(
            "Multi-phase only: each phase's inductor, same order. Its pins on "
            "the OUT net deliver that phase's share; the phases share the "
            "output current equally under the one output voltage.")
        self._ef_phase_out_label = QLabel("Phase inductors")
        form.addRow(self._ef_phase_out_label, self._ef_phase_out)
        self._ef_phase_ret = QLineEdit()
        self._ef_phase_ret.setPlaceholderText("discrete FETs only - e.g. Q11, Q21")
        self._ef_phase_ret.setToolTip(
            "Discrete FETs only: each phase's low-side FET, same order. Its "
            "pins on GND carry that phase's returns, and Phase stages then "
            "lists the high-side FETs. Blank for DrMOS stages or a controller "
            "with integrated FETs.")
        self._ef_phase_ret_label = QLabel("Phase low-side FETs")
        form.addRow(self._ef_phase_ret_label, self._ef_phase_ret)
        # REGULATOR-only optional input limits (PDN_DROPOUT / PDN_VIN_MIN /
        # PDN_VIN_MAX), checked against the solved input voltage.
        self._ef_dropout = QLineEdit()
        self._ef_dropout.setValidator(_numeric_validator(self, top=1e12))
        self._ef_dropout.setToolTip(
            "Optional: how far the input must stay above the output "
            "(PDN_DROPOUT), in volts. The input is checked at the nominal "
            "and with its supply at the bottom of its range.")
        self._ef_dropout_label = QLabel("Dropout (V)")
        form.addRow(self._ef_dropout_label, self._ef_dropout)
        self._ef_vin_min = QLineEdit()
        self._ef_vin_min.setValidator(_numeric_validator(self, top=1e12))
        self._ef_vin_min.setToolTip(
            "Optional: lowest input voltage the regulator accepts "
            "(PDN_VIN_MIN), e.g. its undervoltage lockout.")
        self._ef_vin_min_label = QLabel("IN min (V)")
        form.addRow(self._ef_vin_min_label, self._ef_vin_min)
        self._ef_vin_max = QLineEdit()
        self._ef_vin_max.setValidator(_numeric_validator(self, top=1e12))
        self._ef_vin_max.setToolTip(
            "Optional: highest input voltage the regulator accepts "
            "(PDN_VIN_MAX).")
        self._ef_vin_max_label = QLabel("IN max (V)")
        form.addRow(self._ef_vin_max_label, self._ef_vin_max)
        lay.addLayout(form)

        lay.addWidget(QLabel("Current model"))
        self._ef_single = QRadioButton("Single net (point-to-point)")
        self._ef_two = QRadioButton("Two nets (full current-path loop)")
        self._ef_btngroup = QButtonGroup(self._editor_form_host)
        self._ef_btngroup.addButton(self._ef_single)
        self._ef_btngroup.addButton(self._ef_two)
        self._ef_single.setChecked(True)
        self._ef_single.toggled.connect(self._on_editor_model_changed)
        lay.addWidget(self._ef_single)
        lay.addWidget(self._ef_two)

        form2 = QFormLayout()
        form2.setContentsMargins(0, 0, 0, 0)
        self._ef_pnet = QComboBox()
        self._ef_pnet.addItems(self._form_p_nets(sel))
        self._ef_pnet_label = QLabel("Net")
        form2.addRow(self._ef_pnet_label, self._ef_pnet)
        self._ef_nnet = QComboBox()
        # Filled per role by _refresh_nnet_items (via _on_editor_role_changed).
        self._ef_nnet_keep = None
        self._ef_nnet.addItems(self._all_net_names())
        self._ef_nnet_label = QLabel("N net")
        form2.addRow(self._ef_nnet_label, self._ef_nnet)
        # Optional pin restriction (PDN_PINS equivalent): a checkbox list of
        # the component's pads on the picked net, as in Manual setup. Only
        # meaningful for a component-bound directive - a free marker is a
        # single anchor point, so the pickers are hidden for it. "All" stores
        # None (every pad of the component on the net, the placement default).
        # Each picker's net / selection lives in _ef_pin_state so a net change
        # resets it to All while a re-fill on the same net keeps the ticks.
        self._ef_pin_fill_ready = False
        self._ef_pin_state = {k: {"net": None, "sel": None}
                              for k in ("p", "n", "in", "sp", "sn")}
        self._ef_pins = PinPicker()
        self._ef_pins.setToolTip(
            "Which of the component's pads on the net this terminal couples "
            "to (the PDN_PINS equivalent). All = every pad on the net.")
        self._ef_pins_label = QLabel("Pins")
        form2.addRow(self._ef_pins_label, self._ef_pins)
        self._ef_npins = PinPicker()
        self._ef_npins.setToolTip(
            "Which of the component's pads on the N net the N terminal "
            "couples to. All = every pad on the N net.")
        self._ef_npins_label = QLabel("N pins")
        form2.addRow(self._ef_npins_label, self._ef_npins)
        # REGULATOR input pair (PDN_IN_P_NET / PDN_IN_P_PINS). The return is
        # shared with the output's (the N/GND net picker above).
        self._ef_innet = QComboBox()
        self._ef_innet.addItems(self._form_p_nets(sel))
        self._ef_innet_label = QLabel("IN net")
        form2.addRow(self._ef_innet_label, self._ef_innet)
        self._ef_inpins = PinPicker()
        self._ef_inpins.setToolTip(
            "Which of the regulator's pads on the IN net are its input "
            "(PDN_IN_P_PINS). All = every pad on the IN net.")
        self._ef_inpins_label = QLabel("IN pins")
        form2.addRow(self._ef_inpins_label, self._ef_inpins)
        for _key, _picker, _combo in (("p", self._ef_pins, self._ef_pnet),
                                      ("n", self._ef_npins, self._ef_nnet),
                                      ("in", self._ef_inpins, self._ef_innet)):
            _picker.changed.connect(
                lambda k=_key, w=_picker: self._ef_pin_state[k].update(
                    sel=w.value()))
            _combo.currentTextChanged.connect(
                lambda _t, k=_key: self._refresh_pin_picker(k))
        # Multi-connector designator lists (PDN_P_DES / PDN_N_DES) - CSV of
        # other component designators whose pads feed this terminal. Two-net
        # SOURCE/SINK only; host is not auto-included when set.
        self._ef_pdes = QLineEdit()
        self._ef_pdes.setPlaceholderText("host only")
        self._ef_pdes.setToolTip(
            "Optional: comma-separated designators for the P terminal "
            "(PDN_P_DES). Pads come only from those parts - the host is "
            "not auto-included. Leave blank to use the host component."
        )
        self._ef_pdes_label = QLabel("P DES")
        form2.addRow(self._ef_pdes_label, self._ef_pdes)
        self._ef_ndes = QLineEdit()
        self._ef_ndes.setPlaceholderText("host only")
        self._ef_ndes.setToolTip(
            "Optional: comma-separated designators for the N terminal "
            "(PDN_N_DES). Pads come only from those parts - the host is "
            "not auto-included. Leave blank to use the host component."
        )
        self._ef_ndes_label = QLabel("N DES")
        form2.addRow(self._ef_ndes_label, self._ef_ndes)
        # The P / N pin lists come from the DES parts when those are set.
        self._ef_pdes.editingFinished.connect(
            lambda: self._refresh_pin_picker("p"))
        self._ef_ndes.editingFinished.connect(
            lambda: self._refresh_pin_picker("n"))
        # Remote sense of a SOURCE / REGULATOR output (PDN_SENSE_DES /
        # PDN_SENSE_PINS, and the _N_ pair on the return net).
        self._ef_sense = QLineEdit()
        self._ef_sense.setPlaceholderText("local (at its own pins)")
        self._ef_sense.setToolTip(
            "Optional remote sense (PDN_SENSE_DES): comma-separated "
            "designators whose pads on the P / OUT net are where the supply "
            "holds its voltage - usually the load, or the top resistor of a "
            "feedback divider tapped at the far end. The supply's own pins "
            "then rise by whatever the copper drops on the way. Blank = "
            "sense locally."
        )
        self._ef_sense_label = QLabel("Sense DES")
        form2.addRow(self._ef_sense_label, self._ef_sense)
        self._ef_spins = PinPicker()
        self._ef_spins.setToolTip(
            "Which of the sense parts' pads on the net are the sense point "
            "(PDN_SENSE_PINS). All = every one of their pads on the net.")
        self._ef_spins_label = QLabel("Sense pins")
        form2.addRow(self._ef_spins_label, self._ef_spins)
        self._ef_nsense = QLineEdit()
        self._ef_nsense.setPlaceholderText("local (at its own pins)")
        self._ef_nsense.setToolTip(
            "Optional remote sense of the return (PDN_SENSE_N_DES): "
            "designators whose pads on the N / GND net are the − sense "
            "point. Two-net only. Blank = sense the return locally."
        )
        self._ef_nsense_label = QLabel("Sense N DES")
        form2.addRow(self._ef_nsense_label, self._ef_nsense)
        self._ef_snpins = PinPicker()
        self._ef_snpins.setToolTip(
            "Which of the return-sense parts' pads on the N net are the − "
            "sense point (PDN_SENSE_N_PINS). All = every one of their pads "
            "on the net.")
        self._ef_snpins_label = QLabel("Sense N pins")
        form2.addRow(self._ef_snpins_label, self._ef_snpins)
        for _key, _picker, _combo, _field in (
                ("sp", self._ef_spins, self._ef_pnet, self._ef_sense),
                ("sn", self._ef_snpins, self._ef_nnet, self._ef_nsense)):
            _picker.changed.connect(
                lambda k=_key, w=_picker: self._ef_pin_state[k].update(
                    sel=w.value()))
            _combo.currentTextChanged.connect(
                lambda _t, k=_key: self._refresh_pin_picker(k))
            # A new sense part: list its pads (from All) and show the list.
            _field.editingFinished.connect(
                lambda k=_key: self._on_sense_des_edited(k))
        # Into the panel before any of its widgets is shown: a widget shown
        # while it has no parent yet opens as a window of its own, which
        # flashes on screen until the layout takes it.
        lay.addLayout(form2)
        # Pins / DES apply to a real component's pads only.
        self._ef_pins_apply = sel["kind"] == "component"
        for _w in (self._ef_pins, self._ef_pins_label,
                   self._ef_npins, self._ef_npins_label,
                   self._ef_pdes, self._ef_pdes_label,
                   self._ef_ndes, self._ef_ndes_label,
                   self._ef_sense, self._ef_sense_label,
                   self._ef_spins, self._ef_spins_label,
                   self._ef_nsense, self._ef_nsense_label,
                   self._ef_snpins, self._ef_snpins_label):
            _w.setVisible(self._ef_pins_apply)

        btns = QHBoxLayout()
        self._ef_apply = QPushButton("Apply")
        self._ef_apply.clicked.connect(self._on_editor_apply)
        self._ef_remove = QPushButton("Remove")
        self._ef_remove.clicked.connect(self._on_editor_remove)
        btns.addWidget(self._ef_apply)
        btns.addWidget(self._ef_remove)
        lay.addLayout(btns)

        self._ef_status = QLabel("")
        self._ef_status.setWordWrap(True)
        self._ef_status.setStyleSheet(
            f"color: {t['fg_muted']}; font-size: 8pt;")
        lay.addWidget(self._ef_status)

        if existing is not None:
            role = (existing.role
                    if existing.role in ("SOURCE", "SINK", "SERIES", "REGULATOR")
                    else "SINK")
            self._ef_role.setCurrentText(role)
            if role == "REGULATOR":
                self._seed_regulator_fields(
                    reg_type=existing.regulator_type,
                    efficiency=existing.efficiency,
                    topology=existing.smps_topology,
                    in_net=existing.in_p_net,
                    in_pins=existing.in_p_pins,
                    phase_in=existing.phase_in_des,
                    phase_out=existing.phase_out_des,
                    phase_ret=existing.phase_ret_des,
                )
            val = {"SINK": existing.current,
                   "SERIES": existing.resistance}.get(role, existing.voltage)
            self._ef_value.setText("" if val is None else f"{val:g}")
            mv = getattr(existing, "min_voltage", None)
            self._ef_min_v.setText("" if mv is None else f"{mv:g}")
            self._seed_limit_fields(
                max_v=getattr(existing, "max_voltage", None),
                v_tol=getattr(existing, "v_tol", None),
                v_min=getattr(existing, "v_min", None),
                v_max=getattr(existing, "v_max", None),
                dropout=getattr(existing, "dropout", None),
                vin_min=getattr(existing, "vin_min", None),
                vin_max=getattr(existing, "vin_max", None))
            self._ef_single.setChecked(existing.single_net)
            self._ef_two.setChecked(not existing.single_net)
            if existing.p_net:
                self._set_combo(self._ef_pnet, existing.p_net)
            if existing.n_net:
                self._set_combo(self._ef_nnet, existing.n_net)
                self._ef_nnet_keep = existing.n_net
            self._seed_pin_picker("p", existing.p_net, existing.p_pins)
            self._seed_pin_picker("n", existing.n_net, existing.n_pins)
            self._ef_pdes.setText(", ".join(
                getattr(existing, "p_des", None) or []))
            self._ef_ndes.setText(", ".join(
                getattr(existing, "n_des", None) or []))
            self._seed_sense_fields(
                existing.p_net, existing.sense_des, existing.sense_pins,
                existing.n_net, existing.sense_n_des, existing.sense_n_pins)
            self._ef_remove.setEnabled(True)
            if existing.overrides_designator:
                self._ef_status.setText(
                    f"<span style='color:{t['warn']};'>Overrides the "
                    "schematic directive.</span>"
                )
        elif sch_unlock is not None:
            # Just unlocked, no editor override yet - seed the form from the
            # schematic directive so the user adjusts its actual values. A
            # schematic SERIES carries the RESISTOR role name in metadata.
            raw_role = sch_unlock.get("role")
            role = {"RESISTOR": "SERIES"}.get(raw_role, raw_role)
            if role not in ("SOURCE", "SINK", "SERIES", "REGULATOR"):
                role = "SINK"
            self._ef_role.setCurrentText(role)
            val = sch_unlock.get("value")
            self._ef_value.setText("" if val is None else f"{val:g}")
            mv = sch_unlock.get("min_voltage")
            self._ef_min_v.setText("" if mv is None else f"{mv:g}")
            # The metadata carries the resolved range, so a schematic
            # PDN_V_TOL arrives here as explicit limits.
            self._seed_limit_fields(
                max_v=sch_unlock.get("max_voltage"),
                v_min=sch_unlock.get("v_min"), v_max=sch_unlock.get("v_max"),
                dropout=sch_unlock.get("dropout"),
                vin_min=sch_unlock.get("vin_min"),
                vin_max=sch_unlock.get("vin_max"))
            terms = sch_unlock.get("terminals") or {}
            if role == "REGULATOR":
                # Present the regulator's OUT pair as P / N so the shared
                # code below seeds the OUT net, return and pins.
                terms = {"P": terms.get("OUT_P"), "N": terms.get("OUT_N"),
                         "IN_P": terms.get("IN_P")}
                self._seed_regulator_fields(
                    reg_type=sch_unlock.get("regulator_type"),
                    efficiency=sch_unlock.get("efficiency"),
                    topology=sch_unlock.get("smps_topology"),
                    in_net=self._terminal_primary_net(terms.get("IN_P")),
                    in_pins=self._terminal_pin_pads(terms.get("IN_P")),
                )
            n_term = terms.get("N")
            single = (n_term is None) or bool(n_term.get("ideal_return"))
            self._ef_single.setChecked(single)
            self._ef_two.setChecked(not single)
            p_net = self._terminal_primary_net(terms.get("P"))
            if p_net:
                self._set_combo(self._ef_pnet, p_net)
            n_net = self._terminal_primary_net(n_term)
            if n_net:
                self._set_combo(self._ef_nnet, n_net)
                self._ef_nnet_keep = n_net
            # Seed the pin restriction from the schematic directive's pads so
            # an Altium PDN_PINS source (e.g. J23 pin 1 only) stays on those
            # pins through the override - instead of spreading to every pad on
            # the net once it resolves as an editor directive.
            self._seed_pin_picker(
                "p", p_net, self._terminal_pin_pads(terms.get("P")) or None)
            self._seed_pin_picker(
                "n", n_net, self._terminal_pin_pads(n_term) or None)
            # Seed P/N DES from the components that actually contributed pins
            # (multi-connector PDN_*_DES). Host-only → leave blank.
            host_des = sel.get("designator")
            self._ef_pdes.setText(
                ", ".join(self._terminal_des_list(terms.get("P"), host_des)))
            self._ef_ndes.setText(
                ", ".join(self._terminal_des_list(n_term, host_des)))
            # Remote sense comes across as the parts and pads it landed on.
            from fypa.autosetup.manual import sense_from_terminal

            sense = sch_unlock.get("remote_sense") or {}
            s_des, s_pins = sense_from_terminal(
                sense.get("P"), self._all_pads_on(p_net))
            sn_des, sn_pins = ((None, None) if single else sense_from_terminal(
                sense.get("N"), self._all_pads_on(n_net)))
            self._seed_sense_fields(p_net, s_des, s_pins, n_net, sn_des, sn_pins)
            self._ef_remove.setEnabled(False)
            self._ef_status.setText(
                f"<span style='color:{t['warn']};'>Unlocked - Apply "
                "replaces the schematic directive on the next solve.</span>"
            )
        else:
            self._ef_remove.setEnabled(False)
        # A regulator the form was opened on (editor or schematic); Global
        # Focus refuses to add a new one - it joins a second rail.
        self._ef_loaded_regulator = (
            (existing is not None and existing.role == "REGULATOR")
            or (sch_unlock is not None
                and sch_unlock.get("role") == "REGULATOR"))
        self._focus_restrict_net_pickers()
        # Pickers fill from here on: the seeding above set their nets and
        # ticks without each combo change rebuilding a list half-way.
        self._ef_pin_fill_ready = True
        self._on_editor_role_changed(self._ef_role.currentText())
        self._on_editor_model_changed()
        self._update_editor_panel()

    def _seed_sense_fields(self, p_net, sense_des, sense_pins,
                           n_net, sense_n_des, sense_n_pins) -> None:
        """Fill the remote-sense DES fields and record their pin picks."""
        self._ef_sense.setText(", ".join(sense_des or []))
        self._ef_nsense.setText(", ".join(sense_n_des or []))
        self._seed_pin_picker("sp", p_net, sense_pins)
        self._seed_pin_picker("sn", n_net, sense_n_pins)
        for key, des in (("sp", sense_des), ("sn", sense_n_des)):
            self._ef_pin_state[key]["parts"] = list(des) if des else None

    def _all_pads_on(self, net: str | None):
        """``all_pads`` for :func:`fypa.autosetup.manual.sense_from_terminal`:
        every pad the given parts have on ``net``, from the board's pads."""
        def every(designators: list[str]) -> list[str]:
            return [pad for pad, _label in self._net_pins_of(designators, net)[0]]
        return every

    def _on_sense_des_edited(self, key: str) -> None:
        """A sense DES field changed: list the new parts' pads, from All."""
        state = self._ef_pin_state.get(key)
        field = self._ef_sense if key == "sp" else self._ef_nsense
        parts = self._parse_pin_field(field.text())
        if state is not None and parts != state.get("parts"):
            state["sel"] = None
        if state is not None:
            state["parts"] = parts
        self._refresh_pin_picker(key)
        self._on_editor_model_changed()

    def _seed_regulator_fields(self, *, reg_type=None, efficiency=None,
                               topology=None, in_net=None, in_pins=None,
                               phase_in=None, phase_out=None,
                               phase_ret=None) -> None:
        """Fill the REGULATOR-only widgets (type, η, topology, IN net/pins,
        phases)."""
        if not hasattr(self, "_ef_reg_type"):
            return
        rt = (reg_type or "").upper()
        if rt in ("LDO", "SMPS"):
            self._ef_reg_type.setCurrentText(rt)
        elif efficiency or topology:
            self._ef_reg_type.setCurrentText("SMPS")
        if efficiency:
            self._ef_eff.setText(f"{float(efficiency) * 100:g}")
        topo = (topology or "").upper()
        self._ef_topo.setCurrentText(topo if topo else "-")
        self._ef_phase_in.setText(", ".join(phase_in or []))
        self._ef_phase_out.setText(", ".join(phase_out or []))
        self._ef_phase_ret.setText(", ".join(phase_ret or []))
        if in_net:
            self._set_combo(self._ef_innet, in_net)
        self._seed_pin_picker("in", in_net, in_pins or None)

    # --- Pin pickers -----------------------------------------------------------

    def _seed_pin_picker(self, key: str, net: str | None,
                         pins: list[str] | None) -> None:
        """Record the saved pin selection of picker ``key`` ("p" / "n" /
        "in") on ``net``; ``None`` = all pins. The list fills later, in
        :meth:`_refresh_pin_picker`."""
        state = getattr(self, "_ef_pin_state", None)
        if state is not None:
            state[key] = {"net": net or None,
                          "sel": list(pins) if pins else None}

    def _pin_picker_parts(self, key: str) -> list[str]:
        """Designators whose pads picker ``key`` lists: the P / N DES parts
        when set and in use (two-net SOURCE / SINK - the solve applies the
        pin filter to them, not the host), else the selected component."""
        sel = self._editor_selection or {}
        host = sel.get("designator")
        if key in ("sp", "sn"):
            # Sense pins are the sense parts' pads, never the host's.
            field = getattr(self, "_ef_sense" if key == "sp" else "_ef_nsense",
                            None)
            return (self._parse_pin_field(field.text()) or []) if field else []
        if key in ("p", "n") and hasattr(self, "_ef_pdes"):
            role = self._ef_role.currentText()
            if role in ("SOURCE", "SINK") and self._ef_two.isChecked():
                field = self._ef_pdes if key == "p" else self._ef_ndes
                des = self._parse_pin_field(field.text())
                if des:
                    return des
        return [host] if host else []

    def _pin_names_by_pad(self, designator: str) -> dict[str, str]:
        """Pad (upper) -> schematic pin name for ``designator``, from the
        design view when one is in memory; ``{}`` otherwise (the list then
        shows pad numbers alone)."""
        fn = getattr(self, "_topology_view_in_memory", None)
        try:
            view = fn() if fn is not None else None
        except Exception:  # noqa: BLE001 - names are a nicety
            logging.getLogger(__name__).debug(
                "No design view for pin names", exc_info=True)
            view = None
        if view is None:
            return {}
        want = designator.upper()
        for part in getattr(view, "parts", ()) or ():
            if (part.designator or "").upper() == want:
                return {str(p.pad).upper(): p.name for p in part.pins
                        if p.pad and p.name}
        return {}

    def _net_pins_of(self, designators: list[str], net: str | None
                     ) -> tuple[list[tuple[str, str]], bool]:
        """``([(pad, label)], several)`` - the pads of ``designators`` on
        ``net`` in natural pad order, from the board's pad records (what the
        solve couples to). One part labels each pad with its pin name; several
        label it with the parts carrying that pad number, since the pin
        filter applies to all of them."""
        import re

        if not net or not designators or not self.metadata:
            return [], False
        several = len(designators) > 1
        owners: dict[str, list[str]] = {}
        pad_text: dict[str, str] = {}
        for des in designators:
            prefix = f"{des}-"
            for rec in self.metadata.get("pads", []):
                full = rec.get("designator") or ""
                if not full.startswith(prefix) or rec.get("net") != net:
                    continue
                pad = full[len(prefix):]
                key = pad.upper()
                pad_text.setdefault(key, pad)
                who = owners.setdefault(key, [])
                if des not in who:
                    who.append(des)

        def order(pad: str) -> list:
            return [(0, int(t)) if t.isdigit() else (1, t)
                    for t in re.split(r"(\d+)", pad) if t]

        names = {} if several else self._pin_names_by_pad(designators[0])
        out = []
        for key in sorted(pad_text, key=order):
            label = (", ".join(owners[key]) if several
                     else names.get(key, ""))
            out.append((pad_text[key], label))
        return out, several

    def _refresh_pin_picker(self, key: str) -> None:
        """Re-list picker ``key`` for its net combo's current net. A new net
        starts at All; the same net keeps the ticks. A net with none of the
        part's pads shows All (nothing to pick from)."""
        if not getattr(self, "_ef_pin_fill_ready", False):
            return
        picker, combo = {
            "p": (getattr(self, "_ef_pins", None),
                  getattr(self, "_ef_pnet", None)),
            "n": (getattr(self, "_ef_npins", None),
                  getattr(self, "_ef_nnet", None)),
            "in": (getattr(self, "_ef_inpins", None),
                   getattr(self, "_ef_innet", None)),
            "sp": (getattr(self, "_ef_spins", None),
                   getattr(self, "_ef_pnet", None)),
            "sn": (getattr(self, "_ef_snpins", None),
                   getattr(self, "_ef_nnet", None)),
        }[key]
        if picker is None or combo is None:
            return
        state = self._ef_pin_state[key]
        net = combo.currentText() or None
        if state["net"] is not None and net != state["net"]:
            state["sel"] = None
        state["net"] = net
        pins, several = self._net_pins_of(self._pin_picker_parts(key), net)
        if not pins:
            state["sel"] = None
        picker.set_pins(pins, state["sel"], net,
                        whose="their" if several else "its")

    def _refresh_pin_pickers(self) -> None:
        for key in ("p", "n", "in", "sp", "sn"):
            self._refresh_pin_picker(key)

    def _picked_pins(self, picker, label: str) -> tuple[list[str] | None,
                                                         str | None]:
        """A picker's value, or an error when it has nothing ticked."""
        value = picker.value()
        if value is not None and not value:
            return None, (f"Tick at least one of the {label}, or tick "
                          "All.")
        return value, None

    def _seed_limit_fields(self, *, max_v=None, v_tol=None, v_min=None,
                           v_max=None, dropout=None, vin_min=None,
                           vin_max=None) -> None:
        """Fill the optional check-limit widgets: a SINK's Max V, a SOURCE /
        REGULATOR's output range and a REGULATOR's input limits."""
        if not hasattr(self, "_ef_range_mode"):
            return

        def _num(v) -> str:
            return "" if v is None else f"{float(v):g}"

        self._ef_max_v.setText(_num(max_v))
        self._ef_tol.setText(str(v_tol or ""))
        self._ef_vmin.setText(_num(v_min))
        self._ef_vmax.setText(_num(v_max))
        if v_tol:
            mode = _RANGE_TOLERANCE
        elif v_min is not None or v_max is not None:
            mode = _RANGE_MIN_MAX
        else:
            mode = _RANGE_NONE
        self._ef_range_mode.setCurrentText(mode)
        self._ef_dropout.setText(_num(dropout))
        self._ef_vin_min.setText(_num(vin_min))
        self._ef_vin_max.setText(_num(vin_max))

    def _limit_form_fields(self, role: str, value: float
                           ) -> tuple[dict, str | None]:
        """Read and check the optional check-limit fields for ``role``.

        Returns ``(fields, None)`` - every limit attribute of an
        :class:`EditorDirective`, ``None`` for the ones that don't apply to
        the role - or ``({}, error message)``."""
        from fypa.altium.annotations import resolve_voltage_range

        fields: dict = dict.fromkeys(
            ("max_voltage", "v_tol", "v_min", "v_max", "dropout", "vin_min",
             "vin_max"))

        def _read(widget, name: str) -> float | None:
            txt = widget.text().strip()
            if not txt:
                return None
            try:
                return float(txt)
            except ValueError:
                raise ValueError(
                    f"{name} must be numeric (or blank to skip it).") from None

        try:
            if role == "SINK":
                fields["max_voltage"] = _read(self._ef_max_v, "Max V")
            if role in ("SOURCE", "REGULATOR"):
                mode = self._ef_range_mode.currentText()
                if mode == _RANGE_TOLERANCE:
                    fields["v_tol"] = self._ef_tol.text().strip() or None
                elif mode == _RANGE_MIN_MAX:
                    fields["v_min"] = _read(self._ef_vmin, "Output min")
                    fields["v_max"] = _read(self._ef_vmax, "Output max")
                try:
                    resolve_voltage_range(value, fields["v_tol"],
                                          fields["v_min"], fields["v_max"])
                except ValueError as e:
                    text = str(e)
                    raise ValueError(
                        "Output range: " + text[:1].upper() + text[1:] + "."
                    ) from None
            if role == "REGULATOR":
                for key, widget, name in (
                        ("dropout", self._ef_dropout, "Dropout"),
                        ("vin_min", self._ef_vin_min, "IN min"),
                        ("vin_max", self._ef_vin_max, "IN max")):
                    fields[key] = _read(widget, name)
                    if fields[key] is not None and fields[key] < 0:
                        raise ValueError(
                            f"{name} is a size (distance from 0 V): leave "
                            "out the minus sign, also on a negative rail.")
                if (fields["vin_min"] is not None
                        and fields["vin_max"] is not None
                        and fields["vin_max"] < fields["vin_min"]):
                    raise ValueError("IN max is below IN min.")
        except ValueError as e:
            return {}, str(e)
        return fields, None

    def _on_editor_role_changed(self, role: str) -> None:
        """Swap the value field between voltage (SOURCE / REGULATOR output),
        current (SINK) and resistance (SERIES). SERIES and REGULATOR always
        sit on two real nets, so their current model is forced to two-net
        and the radios are locked. The optional Min V (PDN_MIN_V) field is
        only shown for SINK; type / η / topology and the IN net only for
        REGULATOR."""
        if not hasattr(self, "_ef_value_label"):
            return
        self._ef_value_label.setText(
            {"SINK": "Current (A)", "SERIES": "Resistance (Ω)",
             "REGULATOR": "Output (V)"}.get(role, "Voltage (V)")
        )
        if hasattr(self, "_ef_reg_type"):
            is_reg = role == "REGULATOR"
            smps = is_reg and self._ef_reg_type.currentText() == "SMPS"
            for w in (self._ef_reg_type, self._ef_reg_type_label,
                      self._ef_innet, self._ef_innet_label,
                      self._ef_inpins, self._ef_inpins_label):
                w.setVisible(is_reg)
            for w in (self._ef_eff, self._ef_eff_label,
                      self._ef_topo, self._ef_topo_label,
                      self._ef_phase_in, self._ef_phase_in_label,
                      self._ef_phase_out, self._ef_phase_out_label,
                      self._ef_phase_ret, self._ef_phase_ret_label):
                w.setVisible(smps)
        if hasattr(self, "_ef_min_v"):
            is_sink = role == "SINK"
            self._ef_min_v.setVisible(is_sink)
            self._ef_min_v_label.setVisible(is_sink)
            if not is_sink:
                self._ef_min_v.clear()
        if hasattr(self, "_ef_range_mode"):
            is_sink = role == "SINK"
            is_reg = role == "REGULATOR"
            has_out = role in ("SOURCE", "REGULATOR")
            mode = self._ef_range_mode.currentText()
            for widgets, show in (
                    ((self._ef_max_v, self._ef_max_v_label), is_sink),
                    ((self._ef_range_mode, self._ef_range_mode_label),
                     has_out),
                    ((self._ef_tol, self._ef_tol_label),
                     has_out and mode == _RANGE_TOLERANCE),
                    ((self._ef_vmin, self._ef_vmin_label,
                      self._ef_vmax, self._ef_vmax_label),
                     has_out and mode == _RANGE_MIN_MAX),
                    ((self._ef_dropout, self._ef_dropout_label,
                      self._ef_vin_min, self._ef_vin_min_label,
                      self._ef_vin_max, self._ef_vin_max_label), is_reg)):
                for w in widgets:
                    w.setVisible(show)
        if hasattr(self, "_ef_two"):
            forced_two = role in ("SERIES", "REGULATOR")
            if forced_two and not self._ef_two.isChecked():
                self._ef_two.setChecked(True)
            self._ef_single.setEnabled(not forced_two)
            self._ef_two.setEnabled(not forced_two)
            self._refresh_nnet_items(role)
            self._on_editor_model_changed()

    def _on_editor_model_changed(self, *_args) -> None:
        """Two-net shows both the 'P net' and 'N net' pickers; single-net
        hides the N-net row entirely and relabels the P picker just 'Net'."""
        if not hasattr(self, "_ef_two"):
            return
        two = self._ef_two.isChecked()
        self._ef_nnet.setVisible(two)
        self._ef_nnet.setEnabled(two)
        self._ef_nnet_label.setVisible(two)
        self._ef_pnet_label.setText("P net" if two else "Net")
        # The N-pin restriction only exists in two-net mode (single-net's N
        # terminal is an ideal return with no pads). Keep it in step with the
        # N-net picker, and only for a component selection. P/N DES likewise
        # apply only to two-net SOURCE/SINK (SERIES ignores them).
        if hasattr(self, "_ef_npins"):
            show_npins = two and getattr(self, "_ef_pins_apply", False)
            self._ef_npins.setVisible(show_npins)
            self._ef_npins_label.setVisible(show_npins)
            self._ef_pins_label.setText("P pins" if two else "Pins")
        if hasattr(self, "_ef_pdes"):
            role = (self._ef_role.currentText()
                    if hasattr(self, "_ef_role") else "")
            show_des = (two and getattr(self, "_ef_pins_apply", False)
                        and role in ("SOURCE", "SINK"))
            self._ef_pdes.setVisible(show_des)
            self._ef_pdes_label.setVisible(show_des)
            self._ef_ndes.setVisible(show_des)
            self._ef_ndes_label.setVisible(show_des)
        if hasattr(self, "_ef_sense"):
            role = (self._ef_role.currentText()
                    if hasattr(self, "_ef_role") else "")
            show_sense = (getattr(self, "_ef_pins_apply", False)
                          and role in ("SOURCE", "REGULATOR"))
            show_n = show_sense and two
            # Each pin list only once its side names a sense part.
            show_sp = show_sense and bool(self._ef_sense.text().strip())
            show_sn = show_n and bool(self._ef_nsense.text().strip())
            for widgets, show in (
                    ((self._ef_sense, self._ef_sense_label), show_sense),
                    ((self._ef_nsense, self._ef_nsense_label), show_n),
                    ((self._ef_spins, self._ef_spins_label), show_sp),
                    ((self._ef_snpins, self._ef_snpins_label), show_sn)):
                for w in widgets:
                    w.setVisible(show)
        if hasattr(self, "_ef_role") and self._ef_role.currentText() == "REGULATOR":
            self._ef_pnet_label.setText("OUT net")
            self._ef_nnet_label.setText("GND net")
            self._ef_pins_label.setText("OUT pins")
            self._ef_npins_label.setText("GND pins")
            if hasattr(self, "_ef_nsense_label"):
                self._ef_nsense_label.setText("Sense GND DES")
                self._ef_snpins_label.setText("Sense GND pins")
        elif hasattr(self, "_ef_nnet_label"):
            self._ef_nnet_label.setText("N net")
            if hasattr(self, "_ef_npins_label"):
                self._ef_npins_label.setText("N pins")
            if hasattr(self, "_ef_nsense_label"):
                self._ef_nsense_label.setText("Sense N DES")
                self._ef_snpins_label.setText("Sense N pins")
        # A role / model change can move a net combo with its signals blocked
        # (the N picker's repopulate) or switch the DES lists in or out.
        if getattr(self, "_ef_pins_apply", False):
            self._refresh_pin_pickers()

    def _on_editor_apply(self) -> None:
        """Commit the form into an :class:`EditorDirective` on the project,
        flag the project dirty + the solve stale, and refresh markers."""
        from fypa.project_file import EditorDirective
        sel = self._editor_selection
        if not sel or sel.get("kind") not in ("component", "free"):
            return
        role = self._ef_role.currentText()
        txt = self._ef_value.text().strip()
        quantity = {"SINK": "current", "SERIES": "resistance"}.get(
            role, "voltage")
        try:
            value = float(txt)
        except ValueError:
            self._ef_status.setText(
                f"<span style='color:{_T()['err']};'>Enter a numeric "
                f"{quantity} value.</span>"
            )
            return
        if role == "SERIES" and value <= 0:
            self._ef_status.setText(
                f"<span style='color:{_T()['err']};'>SERIES resistance "
                "must be greater than zero.</span>"
            )
            return
        if role == "SINK" and value < 0:
            # The value field takes a minus sign for a negative rail's
            # voltage; a load's current is always its size, turned round by
            # the solve when the load sits on a negative rail.
            self._ef_status.setText(
                f"<span style='color:{_T()['err']};'>Enter the load current "
                "as a positive value, also on a negative rail.</span>"
            )
            return
        # SERIES and REGULATOR always sit on two real nets - never single-net.
        single = (self._ef_single.isChecked()
                  and role not in ("SERIES", "REGULATOR"))
        p_net = self._ef_pnet.currentText() or None
        n_net = self._ef_nnet.currentText() if not single else None
        if not p_net:
            self._ef_status.setText(
                f"<span style='color:{_T()['err']};'>"
                "Pick a P net.</span>"
            )
            return
        reg_fields: dict = {}
        if role == "REGULATOR":
            reg_fields, reg_err = self._regulator_form_fields(value, p_net, n_net)
            if reg_err:
                self._ef_status.setText(
                    f"<span style='color:{_T()['err']};'>{_esc(reg_err)}</span>")
                return
        if role == "SERIES" and not n_net:
            self._ef_status.setText(
                f"<span style='color:{_T()['err']};'>Pick an N net - a "
                "SERIES element bridges two nets.</span>"
            )
            return

        # SINK-only optional minimum-rail-voltage check. Blank disables it;
        # any non-numeric text is rejected so a stray keystroke can't silently
        # drop the check.
        min_v: float | None = None
        if role == "SINK":
            mv_txt = self._ef_min_v.text().strip()
            if mv_txt:
                try:
                    min_v = float(mv_txt)
                except ValueError:
                    self._ef_status.setText(
                        f"<span style='color:{_T()['err']};'>Min V must be "
                        "numeric (or blank to skip the check).</span>"
                    )
                    return
        limit_fields, limit_err = self._limit_form_fields(role, value)
        if limit_err:
            self._ef_status.setText(
                f"<span style='color:{_T()['err']};'>{_esc(limit_err)}</span>")
            return
        if (min_v is not None and limit_fields["max_voltage"] is not None
                and limit_fields["max_voltage"] < min_v):
            self._ef_status.setText(
                f"<span style='color:{_T()['err']};'>Max V is below Min V."
                "</span>")
            return
        p_pins = n_pins = None
        # Remote sense (PDN_SENSE_*): SOURCE / REGULATOR only; N side
        # two-net only; pins only with a sense part.
        sense: dict[str, list[str] | None] = dict.fromkeys(
            ("sense_des", "sense_pins", "sense_n_des", "sense_n_pins"))
        if sel["kind"] == "component":
            p_pins, pin_err = self._picked_pins(
                self._ef_pins, self._ef_pins_label.text())
            if pin_err is None and not single:
                n_pins, pin_err = self._picked_pins(
                    self._ef_npins, self._ef_npins_label.text())
            if pin_err is None and role in ("SOURCE", "REGULATOR"):
                for des_key, pins_key, field, picker, label, on in (
                        ("sense_des", "sense_pins", self._ef_sense,
                         self._ef_spins, self._ef_spins_label, True),
                        ("sense_n_des", "sense_n_pins", self._ef_nsense,
                         self._ef_snpins, self._ef_snpins_label, not single)):
                    des = self._parse_pin_field(field.text()) if on else None
                    if not des:
                        continue
                    sense[des_key] = des
                    sense[pins_key], pin_err = self._picked_pins(
                        picker, label.text())
                    if pin_err:
                        break
            if pin_err:
                self._ef_status.setText(
                    f"<span style='color:{_T()['err']};'>{_esc(pin_err)}</span>")
                return

        existing = self._directive_for_selection()
        focus = getattr(self, "_global_focus_rail", lambda: None)()
        if (focus is not None and role == "REGULATOR"
                and not getattr(self, "_ef_loaded_regulator", False)):
            self._ef_status.setText(
                f"<span style='color:{_T()['err']};'>A regulator joins two "
                f"rails - exit Global Focus ({_esc(focus)}) to add one.</span>")
            return
        if role == "SINK" and single:
            stranded = self._ideal_return_stranded(existing, sel, p_net, value)
            if stranded is not None:
                hint = (f"pick {' or '.join(stranded)} as its N net"
                        if stranded else "pick its N net")
                self._ef_status.setText(
                    f"<span style='color:{_T()['err']};'>{_esc(p_net)} is supplied "
                    "through copper, so a sink with an ideal return there has "
                    f"no way back for its current - switch to two nets and "
                    f"{_esc(hint)}.</span>")
                return
        d = existing if existing is not None else EditorDirective()
        d.role = role
        d.single_net = single
        d.p_net = p_net
        d.n_net = n_net
        d.voltage = value if role in ("SOURCE", "REGULATOR") else None
        d.current = value if role == "SINK" else None
        d.resistance = value if role == "SERIES" else None
        d.min_voltage = min_v
        for _name, _limit in limit_fields.items():
            setattr(d, _name, _limit)
        # REGULATOR-only fields; cleared for every other role so a role
        # change doesn't leave a stale input pair behind.
        d.in_p_net = reg_fields.get("in_p_net")
        d.in_n_net = reg_fields.get("in_n_net")
        d.in_p_pins = reg_fields.get("in_p_pins")
        d.in_n_pins = None
        d.regulator_type = reg_fields.get("regulator_type")
        d.efficiency = reg_fields.get("efficiency")
        d.smps_topology = reg_fields.get("smps_topology")
        d.phase_in_des = reg_fields.get("phase_in_des")
        d.phase_out_des = reg_fields.get("phase_out_des")
        d.phase_ret_des = reg_fields.get("phase_ret_des")
        if sel["kind"] == "component":
            d.kind = "component"
            d.designator = sel.get("designator")
            # Pin restriction (PDN_PINS equivalent). All ⇒ None ⇒ every pad
            # on the net. The N picker only applies in two-net mode.
            d.p_pins = p_pins
            d.n_pins = None if single else n_pins
            # Multi-connector DES lists (PDN_*_DES). Two-net SOURCE/SINK only.
            if single or role not in ("SOURCE", "SINK"):
                d.p_des = None
                d.n_des = None
            else:
                d.p_des = self._parse_pin_field(self._ef_pdes.text())
                d.n_des = self._parse_pin_field(self._ef_ndes.text())
            for _name, _value in sense.items():
                setattr(d, _name, _value)
            # If this component has a schematic directive, mark the editor
            # directive as its override so the re-solve drops the schematic
            # one instead of stamping both.
            sch_unlock = self._unlockable_schematic_directive(sel)
            d.overrides_designator = (
                sch_unlock.get("designator") if sch_unlock else None
            )
        else:
            d.kind = "free"
            if getattr(self, "_ef_name", None) is not None:
                from fypa.project_file import clean_marker_name

                # Blank: upsert_directive gives it its automatic name.
                d.name = clean_marker_name(self._ef_name.text())
            d.p_pins = None
            d.n_pins = None
            d.p_des = None
            d.n_des = None
            for _name, _value in sense.items():
                setattr(d, _name, _value)
            self._editor_selection = {"kind": "free", "id": d.id}

        self._ensure_project().upsert_directive(d)
        if d.kind == "free" and getattr(self, "_ef_name", None) is not None:
            self._ef_name.setText(d.name or "")   # show the automatic one
        self._mark_project_dirty()
        self._apply_editor_highlight(self._connected_nets(p_net))
        self._update_pending_rails()
        self._render()
        self._ef_status.setText(
            f"<span style='color:{_T()['ok']};'>Applied - press Run "
            "to update the results.</span>"
        )

    def _ideal_return_stranded(self, existing, sel: dict, p_net: str,
                               current: float) -> list[str] | None:
        """``None`` when an ideal-return SINK on ``p_net`` can close its
        loop; otherwise the return nets of the rail's supplies (``["GND"]``,
        maybe empty) - the rail is supplied only through copper returns, so
        the solve would skip the sink (:data:`fypa.open_loop.NO_RETURN`).
        ``None`` too when there is no design to check against."""
        import dataclasses

        from fypa.editor_directives import stranded_ideal_sinks
        from fypa.project_file import EditorDirective

        loaded = getattr(self, "_loaded_project", None)
        project = getattr(self, "_project", None)
        if loaded is None:
            return None
        cand = (dataclasses.replace(existing) if existing is not None
                else EditorDirective())
        cand.role, cand.single_net, cand.n_net = "SINK", True, None
        cand.p_net, cand.current = p_net, current
        if sel.get("kind") == "component":
            cand.kind = "component"
            cand.designator = sel.get("designator")
            sch = self._unlockable_schematic_directive(sel)
            cand.overrides_designator = sch.get("designator") if sch else None
        others = [d for d in (project.editor_directives if project else ())
                  if d.id != cand.id]
        try:
            stranded = stranded_ideal_sinks(loaded, others + [cand])
        except Exception:  # noqa: BLE001 - never block an edit on the check
            logging.getLogger(__name__).debug(
                "ideal-return check failed", exc_info=True)
            return None
        return stranded.get(cand.id)

    def _regulator_form_fields(self, vout: float, out_net: str,
                               gnd_net: str | None) -> tuple[dict, str | None]:
        """Read and check the REGULATOR-only form fields.

        Returns ``(fields, None)`` or ``({}, error message)``."""
        # Negative is a negative rail (an inverting converter's -15 V), with
        # the output net as OUT and GND as its return, like any other.
        if vout == 0:
            return {}, "Output voltage can't be zero."
        in_net = self._ef_innet.currentText() or None
        if not in_net:
            return {}, "Pick the regulator's IN net."
        if in_net == out_net:
            return {}, "IN and OUT can't be the same net."
        if not gnd_net:
            return {}, "Pick the regulator's GND net."
        reg_type = self._ef_reg_type.currentText()
        eff = None
        topo = None
        if reg_type == "SMPS":
            eff_txt = self._ef_eff.text().strip()
            if eff_txt:
                try:
                    eff = float(eff_txt) / 100.0
                except ValueError:
                    return {}, "Efficiency must be a percentage."
                if not (0.0 < eff <= 1.0):
                    return {}, "Efficiency must be between 0 and 100 %."
            topo_txt = self._ef_topo.currentText()
            topo = topo_txt if topo_txt in (
                "BUCK", "BOOST", "BUCKBOOST", "INVERTER") else None
        phase_in = phase_out = phase_ret = None
        if reg_type == "SMPS":
            phase_in = self._parse_pin_field(self._ef_phase_in.text())
            phase_out = self._parse_pin_field(self._ef_phase_out.text())
            phase_ret = self._parse_pin_field(self._ef_phase_ret.text())
            if phase_in or phase_out or phase_ret:
                n_in, n_out = len(phase_in or []), len(phase_out or [])
                if n_in != n_out:
                    return {}, (f"Give one inductor per phase stage ({n_in} "
                                f"stages, {n_out} inductors).")
                if n_in < 2:
                    return {}, "A multi-phase regulator needs two or more phases."
                if phase_ret is not None and len(phase_ret) != n_in:
                    return {}, (f"Give one low-side FET per high-side FET "
                                f"({n_in} high-side, {len(phase_ret)} "
                                "low-side).")
        in_pins, pin_err = self._picked_pins(self._ef_inpins, "IN pins")
        if pin_err:
            return {}, pin_err
        return {
            "phase_in_des": phase_in,
            "phase_out_des": phase_out,
            "phase_ret_des": phase_ret,
            "in_p_net": in_net,
            "in_n_net": gnd_net,
            "in_p_pins": in_pins,
            "regulator_type": reg_type,
            "efficiency": eff,
            "smps_topology": topo,
        }, None

    def _on_editor_remove(self) -> None:
        """Delete the directive bound to the current selection. Undoable
        via Ctrl+Z (or the panel's Undo button); the prior selection is
        captured so undo also restores it (a component-bound directive
        re-selects its component, a free marker re-selects itself)."""
        existing = self._directive_for_selection()
        if existing is None or self._project is None:
            return
        try:
            idx = self._project.editor_directives.index(existing)
        except ValueError:
            return
        prev_selection = (dict(self._editor_selection)
                          if self._editor_selection else None)
        self._project.remove_directive(existing.id)
        self._marker_undo.append({
            "op": "delete",
            "id": existing.id,
            "directive": existing,
            "index": idx,
            "prev_selection": prev_selection,
        })
        self._marker_redo.clear()
        self._editor_selection = None
        self._mark_project_dirty()
        self._update_pending_rails()
        self._update_marker_undo_buttons()
        # Empty highlight + render so the marker disappears from the
        # viewport and connected copper returns to full opacity.
        self._apply_editor_highlight(set())
        self._populate_editor_form()

    def _place_free_marker(self, world_x: float, world_y: float) -> None:
        """Drop a free source / sink / series marker on the copper under the
        cursor and open its form. No-op (with a hint) if the click missed
        copper, or if the copper under the cursor is on a hidden layer -
        the user shouldn't be able to drop a marker on copper they can't
        see. A SERIES marker is created two-net with its N net still unset
        - the form prompts for it before the directive can resolve."""
        from fypa.project_file import EditorDirective
        role = self._editor_pending_marker
        if role is None:
            return
        pick = self._visible_editor_copper_pick(world_x, world_y)
        net = pick.get("net") if pick else None
        if pick is None or not net:
            hidden = self._editor_copper_pick(world_x, world_y)
            if hidden is not None and hidden.get("net"):
                phys = hidden.get("physical") or "a hidden layer"
                self.statusBar().showMessage(
                    f"Copper on {phys} is hidden - turn on its eye to "
                    "place a marker there.", 4000)
            else:
                self.statusBar().showMessage(
                    "No copper there - click on a copper region.", 4000)
            return
        if net == "(none)":
            # Free markers anchor to a net; unnamed copper has none. The
            # downstream resolve has no rail to attach the marker to, so
            # block the placement and prompt the user to name the copper
            # first (click the polygon to surface the copper-name form).
            self.statusBar().showMessage(
                "This copper has no net name - name it first, then drop "
                "the free marker on it.", 5000)
            return
        layer = pick.get("physical")
        layer_id = pick.get("layer_id")
        d = EditorDirective(
            kind="free", role=role, anchor_xy=(world_x, world_y),
            layer=layer, layer_id=layer_id,
            single_net=(role != "SERIES"), p_net=net,
            voltage=(3.3 if role == "SOURCE" else None),
            current=(1.0 if role == "SINK" else None),
            resistance=(0.01 if role == "SERIES" else None),
        )
        # On a rail whose supplies and loads all return through copper (an
        # Altium design's connector / regulators to GND), an ideal-return
        # marker would be cut off from that current loop - a sink's current
        # would have no way back. Return through the same net instead.
        gnd = None
        if role in ("SOURCE", "SINK") and getattr(self, "_loaded_project", None):
            try:
                from fypa.editor_directives import rail_copper_return
                gnd = rail_copper_return(
                    self._loaded_project,
                    list(self._ensure_project().editor_directives), net)
            except Exception:  # noqa: BLE001 - placement never fails on it
                logging.getLogger(__name__).debug(
                    "rail return lookup failed", exc_info=True)
        if gnd:
            d.single_net, d.n_net = False, gnd
        self._ensure_project().upsert_directive(d)
        self._editor_pending_marker = None
        self._editor_selection = {"kind": "free", "id": d.id}
        self._gl_viewer.set_primitive_selection_outline(None)
        self._mark_project_dirty()
        self._apply_editor_highlight(self._connected_nets(net))
        self._update_pending_rails()
        self._populate_editor_form()
        self._render()

    # --- Editor mode: free-marker move (drag + X/Y edit + undo) -------------

    def _refresh_editor_markers(self) -> None:
        """Marker-only viewport refresh - re-push the cached non-editor
        marker groups plus freshly rebuilt editor-directive markers,
        without rebuilding the FEM mesh. Used on every tick of a
        free-marker drag so the move stays smooth."""
        cached = self._non_editor_marker_groups
        if cached is None:
            self._render()
            return
        self._gl_viewer.set_markers(
            list(cached) + self._editor_marker_groups()
            + self._whatif_punch_marker_groups())
        self._push_series_links()
        # Keep the hover index in step with the moved marker - recombine
        # the cached solved-directive rows with freshly rebuilt editor rows.
        self._set_marker_hover_rows(
            self._metadata_marker_hover_rows
            + self._editor_marker_hover_rows())

    def _free_marker_layer_id(self, directive) -> int | None:
        """The Altium copper layer id a free marker is pinned to - its
        stored ``layer_id``, else resolved from its physical layer name."""
        if directive.layer_id is not None:
            return directive.layer_id
        if directive.layer:
            return self._phys_name_to_layer_id.get(directive.layer)
        return None

    def _copper_on_layer_at(self, world_x: float, world_y: float,
                            layer_id: int | None,
                            net_name: str | None = None) -> dict | None:
        """Netted copper of the given layer under the point, or ``None``.
        Unlike :meth:`_copper_at_point` this never crosses to another
        layer - a free marker's layer is fixed, so its move must stay on
        it. Net-less copper is skipped so a moved marker always re-derives
        a real net, exactly as placement requires.

        With ``net_name`` set the test additionally requires the copper to
        carry that exact net - used by the marker-drag constraint so a
        free marker can only ride copper of its own net. Two disjoint
        polygons of the same net on this layer both qualify, so the
        marker can "jump" across the gap between them while the cursor
        passes over them in turn."""
        md = self.metadata
        if not md or layer_id is None:
            return None
        pt = _sg.Point(world_x, world_y)
        for rec in md.get("all_copper") or []:
            if rec.get("layer_id") != layer_id or not rec.get("net"):
                continue
            if net_name is not None and rec.get("net") != net_name:
                continue
            for poly in rec.get("polygons", []):
                prepped = self._copper_poly_prepared(poly)
                if prepped is None:
                    continue
                try:
                    if prepped.contains(pt):
                        return {"net": rec.get("net"), "layer_id": layer_id}
                except Exception:
                    continue
        return None

    def _layers_with_net_at(self, world_x: float, world_y: float,
                            net_name: str | None
                            ) -> list[tuple[int, str]]:
        """Every copper layer whose ``net_name`` copper covers ``(world_x,
        world_y)``, as ``(layer_id, physical_name)`` pairs sorted top-to-
        bottom by stackup rank. Drives the free-marker layer picker: a marker
        sitting where a rail's copper is stacked on several layers can be
        moved between them. Empty list when ``net_name`` is unset or the point
        lies on that net's copper on only zero/one layer."""
        md = self.metadata
        if not md or not net_name:
            return []
        pt = _sg.Point(world_x, world_y)
        id_to_phys = {v: k for k, v in self._phys_name_to_layer_id.items()}
        out: list[tuple[int, str]] = []
        seen: set[int] = set()
        for rec in md.get("all_copper") or []:
            lid = rec.get("layer_id")
            if lid in seen or rec.get("net") != net_name:
                continue
            phys = id_to_phys.get(lid)
            if phys is None:
                continue
            for poly in rec.get("polygons", []):
                prepped = self._copper_poly_prepared(poly)
                if prepped is None:
                    continue
                try:
                    if prepped.contains(pt):
                        out.append((lid, phys))
                        seen.add(lid)
                        break
                except Exception:
                    continue
        out.sort(key=lambda lp: self._phys_stackup_rank.get(lp[1], 1 << 30))
        return out

    def _point_on_marker_layer(self, directive,
                               world_x: float, world_y: float) -> bool:
        """Whether ``(world_x, world_y)`` lands on copper of the free
        marker's fixed layer AND its current net. A free marker can only
        be dragged across copper carrying the same net name as its anchor
        - disjoint copper of that net on the marker's layer still
        qualifies, so the marker hops across the gap if the user drags
        across it, but copper of a different net (or bare substrate)
        rejects the move and the marker pins at its last valid spot.
        Falls back to 'any copper on this layer' if the marker has no
        recorded net (legacy data), and to 'any copper' only when the
        marker's layer can't be determined."""
        layer_id = self._free_marker_layer_id(directive)
        net = getattr(directive, "p_net", None) or None
        if layer_id is None:
            return self._copper_at_point(world_x, world_y) is not None
        return self._copper_on_layer_at(
            world_x, world_y, layer_id, net_name=net) is not None

    def _marker_drag_hit_test(self, world_x: float,
                              world_y: float) -> bool:
        """GL-viewer hook - True when a draggable free marker sits under
        the point, so the viewer claims the press as a move gesture.
        Disabled while a marker-drop is armed (that press places a new
        marker instead). Outside editor mode, while the What-If panel shows
        a what-if's punched vias, those are the draggable things."""
        if (not self._editor_mode
                and getattr(self, "_whatif_punch_drag_available",
                            lambda: False)()):
            return self._whatif_punch_drag_hit_test(world_x, world_y)
        if not self._editor_mode or self._editor_pending_marker is not None:
            return False
        return self._free_marker_at(world_x, world_y) is not None

    def _on_marker_drag_started(self, world_x: float,
                                world_y: float) -> None:
        """Begin a free-marker drag - record the start anchor / net and
        select the grabbed marker (a press with no drag still selects)."""
        if (not self._editor_mode
                and getattr(self, "_whatif_punch_drag_available",
                            lambda: False)()):
            self._whatif_punch_drag_started(world_x, world_y)
            return
        marker = self._free_marker_at(world_x, world_y)
        if marker is None or marker.anchor_xy is None:
            self._marker_drag = None
            return
        start = (float(marker.anchor_xy[0]), float(marker.anchor_xy[1]))
        self._marker_drag = {
            "id": marker.id,
            "start_xy": start,
            "start_p_net": marker.p_net,
            "last_valid": start,
        }
        if (self._editor_selection or {}).get("id") != marker.id:
            self._select_free_marker(marker)

    def _on_marker_drag_moved(self, world_x: float,
                              world_y: float) -> None:
        """Track a free-marker drag - move the marker to the cursor while
        it stays on copper of its layer, else hold it at the last valid
        spot so it can't be dragged off copper."""
        if getattr(self, "_whatif_punch_drag", None) is not None:
            self._whatif_punch_drag_moved(world_x, world_y)
            return
        drag = self._marker_drag
        if drag is None or self._project is None:
            return
        d = self._project.directive_by_id(drag["id"])
        if d is None:
            return
        if self._point_on_marker_layer(d, world_x, world_y):
            drag["last_valid"] = (float(world_x), float(world_y))
        nx, ny = drag["last_valid"]
        d.anchor_xy = (nx, ny)
        # setText doesn't fire editingFinished, so the live readout costs
        # nothing and keeps the on-copper check off the drag path.
        self._sync_free_marker_coord_fields(nx, ny)
        self._refresh_editor_markers()
        if getattr(self, "_topology_view", None) is not None:
            tab_idx = getattr(self, "_topology_tab_index", -1)
            if self.tabs.currentIndex() == tab_idx:
                self._schedule_topology_refresh()

    def _on_marker_drag_released(self, world_x: float,
                                 world_y: float) -> None:
        """Finish a free-marker drag - commit the move (recording it for
        undo) when it actually moved, else just leave it selected."""
        if getattr(self, "_whatif_punch_drag", None) is not None:
            self._whatif_punch_drag_released(world_x, world_y)
            return
        drag = self._marker_drag
        self._marker_drag = None
        if drag is None or self._project is None:
            return
        d = self._project.directive_by_id(drag["id"])
        if d is None:
            return
        new_xy = drag["last_valid"]
        start_xy = drag["start_xy"]
        if (abs(new_xy[0] - start_xy[0]) < 1e-9
                and abs(new_xy[1] - start_xy[1]) < 1e-9):
            d.anchor_xy = start_xy
            self._populate_editor_form()
            return
        self._commit_marker_move(d, start_xy, drag["start_p_net"], new_xy)
        self._populate_editor_form()

    def _commit_marker_move(self, directive, old_xy, old_p_net,
                            new_xy) -> None:
        """Apply a committed free-marker move: update the anchor, re-derive
        the net from the copper under the new spot (a free marker's net
        follows its copper, mirroring placement), record it for undo, and
        refresh the viewport. Does NOT rebuild the panel form - the caller
        owns that, so it can defer it out of a text-box signal."""
        directive.anchor_xy = (float(new_xy[0]), float(new_xy[1]))
        pick = self._copper_on_layer_at(
            new_xy[0], new_xy[1], self._free_marker_layer_id(directive))
        if pick and pick.get("net"):
            directive.p_net = pick["net"]
        self._record_marker_move(directive.id, old_xy, new_xy,
                                 old_p_net, directive.p_net)
        self._mark_project_dirty()
        self._update_pending_rails()
        self._apply_editor_highlight(
            self._connected_nets(directive.p_net)
            if directive.p_net else set())

    def _record_marker_move(self, marker_id, old_xy, new_xy,
                            old_p_net, new_p_net) -> None:
        """Push a free-marker move onto the undo stack; a fresh edit
        invalidates the redo stack."""
        self._marker_undo.append({
            "op": "move",
            "id": marker_id,
            "old_xy": (float(old_xy[0]), float(old_xy[1])),
            "new_xy": (float(new_xy[0]), float(new_xy[1])),
            "old_p_net": old_p_net,
            "new_p_net": new_p_net,
        })
        self._marker_redo.clear()
        self._update_marker_undo_buttons()

    def _delete_selected_free_marker(self) -> None:
        """Delete the currently selected free marker - Delete / Backspace
        in editor mode. Routes to :meth:`_on_editor_remove` so the same
        undo timeline / record shape is shared with the panel's Remove
        button. Scoped to free markers (per the original feature
        request); no-op outside editor mode or mid-drag."""
        if not self._editor_mode or self._marker_drag is not None:
            return
        if self._editor_multi:
            self._on_editor_multi_remove()
            return
        sel = self._editor_selection
        if not sel or sel.get("kind") != "free":
            return
        self._on_editor_remove()

    def _undo_marker_action(self) -> None:
        """Undo the most recent free-marker edit (move or delete). Outside
        Edit Mode, with the What-If panel open on the Board, it undoes the
        selected what-if's last punched-via change instead. On the Sources &
        Sinks tab it undoes that tab's last change."""
        if getattr(self, "_sources_sinks_tab_is_current", lambda: False)():
            self._sources_sinks_undo()
            return
        if (not self._editor_mode
                and getattr(self, "_whatif_punch_undo_available",
                            lambda: False)()):
            self._whatif_punch_undo()
            return
        if not self._editor_mode or not self._marker_undo:
            return
        rec = self._marker_undo[-1]
        op = rec.get("op", "move")
        if op == "batch":
            # One multi-sink Apply / Remove unwinds as a single step.
            self._marker_undo.pop()
            if self._project is None:
                self._update_marker_undo_buttons()
                return
            self._apply_batch_side(rec["items"], "before")
            self._marker_redo.append(rec)
            self._after_batch_undo_redo(rec.get("entries_before") or [])
            return
        if op == "move":
            d = (self._project.directive_by_id(rec["id"])
                 if self._project else None)
            self._marker_undo.pop()
            if d is None:   # marker was removed - drop the stale record
                self._update_marker_undo_buttons()
                return
            d.anchor_xy = rec["old_xy"]
            d.p_net = rec["old_p_net"]
            self._marker_redo.append(rec)
            self._after_marker_undo_redo(d)
            return
        if op == "delete":
            self._marker_undo.pop()
            if self._project is None:
                self._update_marker_undo_buttons()
                return
            d = rec["directive"]
            # Reinsert at the original position so z-order is preserved;
            # clamp if the list has shrunk in the meantime.
            idx = min(max(int(rec.get("index", 0)), 0),
                      len(self._project.editor_directives))
            self._project.editor_directives.insert(idx, d)
            self._marker_redo.append(rec)
            self._after_marker_undo_redo(d, rec.get("prev_selection"))

    def _redo_marker_action(self) -> None:
        """Redo the most recently undone free-marker edit (or, outside Edit
        Mode with the What-If panel open, the last undone via change; on the
        Sources & Sinks tab, that tab's last undone change)."""
        if getattr(self, "_sources_sinks_tab_is_current", lambda: False)():
            self._sources_sinks_undo(redo=True)
            return
        if (not self._editor_mode
                and getattr(self, "_whatif_punch_undo_available",
                            lambda: False)()):
            self._whatif_punch_undo(redo=True)
            return
        if not self._editor_mode or not self._marker_redo:
            return
        rec = self._marker_redo[-1]
        op = rec.get("op", "move")
        if op == "batch":
            self._marker_redo.pop()
            if self._project is None:
                self._update_marker_undo_buttons()
                return
            self._apply_batch_side(rec["items"], "after")
            self._marker_undo.append(rec)
            self._after_batch_undo_redo(rec.get("entries_after") or [])
            return
        if op == "move":
            d = (self._project.directive_by_id(rec["id"])
                 if self._project else None)
            self._marker_redo.pop()
            if d is None:
                self._update_marker_undo_buttons()
                return
            d.anchor_xy = rec["new_xy"]
            d.p_net = rec["new_p_net"]
            self._marker_undo.append(rec)
            self._after_marker_undo_redo(d)
            return
        if op == "delete":
            self._marker_redo.pop()
            if self._project is None:
                self._update_marker_undo_buttons()
                return
            self._project.remove_directive(rec["id"])
            self._marker_undo.append(rec)
            self._editor_selection = None
            self._mark_project_dirty()
            self._update_pending_rails()
            self._update_marker_undo_buttons()
            self._apply_editor_highlight(set())
            self._populate_editor_form()

    def _after_marker_undo_redo(self, directive, selection=None) -> None:
        """Shared tail of undo / redo - reselect the directive and refresh
        the viewport + panel. ``selection`` lets a delete-undo restore the
        prior selection state (a component-bound directive re-selects the
        component, with its pin-net union driving the highlight). When
        ``None`` (the move case) the directive is selected as a free
        marker and the highlight comes from its own net."""
        if selection is None:
            self._editor_selection = {"kind": "free", "id": directive.id}
            highlight = (self._connected_nets(directive.p_net)
                         if directive.p_net else set())
        else:
            sel = dict(selection)
            self._editor_selection = sel
            if sel.get("kind") == "component":
                highlight = set()
                for n in sel.get("nets") or []:
                    highlight |= self._connected_nets(n)
            elif sel.get("kind") == "free":
                highlight = (self._connected_nets(directive.p_net)
                             if directive.p_net else set())
            else:
                highlight = set()
        self._mark_project_dirty()
        self._update_pending_rails()
        self._update_marker_undo_buttons()
        self._apply_editor_highlight(highlight)
        self._populate_editor_form()

    def _update_marker_undo_buttons(self) -> None:
        """Enable / disable the panel's marker undo / redo buttons to
        match the stacks (no-op when the form isn't showing them)."""
        btn = getattr(self, "_ef_undo_move", None)
        if btn is not None:
            try:
                btn.setEnabled(bool(self._marker_undo))
            except RuntimeError:
                pass
        btn = getattr(self, "_ef_redo_move", None)
        if btn is not None:
            try:
                btn.setEnabled(bool(self._marker_redo))
            except RuntimeError:
                pass

    def _sync_free_marker_coord_fields(self, x: float, y: float) -> None:
        """Push ``(x, y)`` into the panel's X / Y text boxes without
        firing the on-copper check (``setText`` raises no editingFinished)."""
        for attr, val in (("_ef_loc_x", x), ("_ef_loc_y", y)):
            box = getattr(self, attr, None)
            if box is None:
                continue
            try:
                box.setText(f"{val:.4f}")
            except RuntimeError:
                pass   # widget rebuilt out from under us - harmless

    def _on_free_marker_coord_edited(self) -> None:
        """Check an X / Y text-box edit once focus leaves the box: the new
        location must sit on copper of the marker's fixed layer. If not,
        warn the user and revert to the previous location."""
        if self._suppress_coord_check:
            return
        sel = self._editor_selection
        if not sel or sel.get("kind") != "free":
            return
        d = self._directive_for_selection()
        if d is None or d.anchor_xy is None:
            return
        old_xy = (float(d.anchor_xy[0]), float(d.anchor_xy[1]))
        try:
            nx = _parse_numeric_text(self._ef_loc_x.text())
            ny = _parse_numeric_text(self._ef_loc_y.text())
        except (ValueError, RuntimeError):
            self._sync_free_marker_coord_fields(*old_xy)
            return
        if abs(nx - old_xy[0]) < 1e-7 and abs(ny - old_xy[1]) < 1e-7:
            return   # no real change
        if not self._point_on_marker_layer(d, nx, ny):
            net_label = d.p_net or "?"
            self._suppress_coord_check = True
            try:
                QMessageBox.warning(
                    self, "Location not on same-net copper",
                    plain(f"({nx:g}, {ny:g}) mm is not on copper of net "
                    f"{net_label!s} on layer {d.layer or '?'}.\n\n"
                    "A free marker can only be moved to copper of the "
                    "same net (disjoint copper of that net is fine).\n\n"
                    "The free marker location is being reverted back to "
                    f"({old_xy[0]:g}, {old_xy[1]:g}) mm."),
                )
            finally:
                self._suppress_coord_check = False
            self._sync_free_marker_coord_fields(*old_xy)
            return
        self._commit_marker_move(d, old_xy, d.p_net, (nx, ny))
        # Targeted refresh only - rebuilding the whole form here would
        # delete the QLineEdit mid-signal and steal focus while the user
        # is still tabbing between the X / Y boxes.
        self._sync_free_marker_coord_fields(
            float(d.anchor_xy[0]), float(d.anchor_xy[1]))
        self._refresh_free_marker_net_combo()
        self._refresh_free_marker_layer_combo()

    def _refresh_free_marker_net_combo(self) -> None:
        """Resync the form's net picker to the selected free marker's
        current ``p_net`` - used after a move re-derived the net, so the
        combo (and a subsequent Apply) reflect the copper it now sits on.
        A no-op when the form isn't currently showing the picker."""
        combo = getattr(self, "_ef_pnet", None)
        d = self._directive_for_selection()
        if combo is None or d is None:
            return
        try:
            combo.blockSignals(True)
            combo.clear()
            combo.addItems(self._form_p_nets(self._editor_selection))
            if d.p_net:
                self._set_combo(combo, d.p_net)
            combo.blockSignals(False)
        except RuntimeError:
            pass   # form rebuilt out from under us - harmless

    def _on_free_marker_layer_changed(self, _idx: int) -> None:
        """Re-pin the selected free marker to the layer chosen in the layer
        picker. The anchor X / Y and net are unchanged - the picker only ever
        offers layers carrying the same net at this point - so this is just a
        layer swap. Selecting the current layer is a no-op."""
        combo = getattr(self, "_ef_layer_combo", None)
        sel = self._editor_selection
        if combo is None or not sel or sel.get("kind") != "free":
            return
        new_lid = combo.currentData()
        if new_lid is None:
            return
        d = self._directive_for_selection()
        if d is None or d.layer_id == int(new_lid):
            return
        d.layer = combo.currentText()
        d.layer_id = int(new_lid)
        self._mark_project_dirty()
        # 3D z + the layer-scoped move constraint both key off layer_id, so a
        # full re-render is needed (markers, highlight, depth).
        self._render()

    def _refresh_free_marker_layer_combo(self) -> None:
        """Rebuild the free-marker layer picker's option list against the
        marker's current X / Y - used after an X / Y text edit moved it
        (which doesn't rebuild the whole form). A no-op when the picker isn't
        currently shown (the net exists on only one layer there)."""
        combo = getattr(self, "_ef_layer_combo", None)
        d = self._directive_for_selection()
        if combo is None or d is None or d.anchor_xy is None:
            return
        net = getattr(d, "p_net", None) or None
        options = self._layers_with_net_at(
            float(d.anchor_xy[0]), float(d.anchor_xy[1]), net)
        cur_lid = self._free_marker_layer_id(d)
        if cur_lid is not None and not any(lid == cur_lid for lid, _ in options):
            options.insert(0, (cur_lid, d.layer or "?"))
        try:
            combo.blockSignals(True)
            combo.clear()
            for lid, phys in options:
                combo.addItem(phys, lid)
            sel_idx = next(
                (i for i, (lid, _) in enumerate(options) if lid == cur_lid),
                0,
            )
            combo.setCurrentIndex(sel_idx)
            combo.blockSignals(False)
        except RuntimeError:
            pass   # form rebuilt out from under us - harmless

    def _directive_focus_visible(self, d) -> bool:
        """Whether an editor directive survives the net focus.

        Focus is "work on this one net": its sources and sinks are the only
        ones that belong on screen, and a marker for some other rail is both
        clutter and a mis-click waiting to happen. Gated through
        :meth:`_directive_rail_visible`, so the drawn markers, the clickable
        ones and the hover bar all follow the same rule.

        An unresolved marker (no net yet, or the ``"(none)"`` sentinel) is
        matched by the copper under its anchor instead; one whose anchor
        cannot be resolved stays visible, since a marker the user just
        dropped vanishing is worse than one extra glyph."""
        if not self._editor_focus_active():
            return True
        net = d.p_net
        if net and net != "(none)":
            return bool(self._connected_nets(net) & self._editor_focus_nets)
        if d.anchor_xy is None or d.layer_id is None:
            return True
        poly = self._copper_poly_under_point(
            float(d.anchor_xy[0]), float(d.anchor_xy[1]), int(d.layer_id))
        if poly is None:
            return True
        return (int(d.layer_id), id(poly)) in self._editor_focus_polys

    def _directive_copper_visible(self, d) -> bool:
        """Whether the copper an editor directive is anchored to is itself on
        screen - i.e. the marker has somewhere visible to sit.

        Only the all-copper (second eye) layers count. The heatmap eyes are
        the rail view, which :meth:`_directive_rail_visible` has already
        tested and rejected by the time this is asked; answering "yes"
        from them would make that test meaningless.
        """
        copper_ids = set(self._visible_all_copper_layer_ids())
        if not copper_ids:
            return False
        if d.kind == "free":
            return self._free_marker_layer_id(d) in copper_ids
        if d.kind != "component" or not d.designator:
            return False
        # A component-bound directive shows wherever one of its terminals has
        # a pad on a visible all-copper layer.
        if self._component_pad_points(
                d.designator, [d.p_net], copper_ids, pin_filter=d.p_pins):
            return True
        return bool(
            not d.single_net and d.n_net
            and self._component_pad_points(
                d.designator, [d.n_net], copper_ids, pin_filter=d.n_pins))

    def _directive_rail_visible(self, d) -> bool:
        """Whether an editor directive's marker should be drawn: its rail is
        visible, or (in editor mode) the copper it sits on is - and, while
        one is held, it belongs to the focused net.

        Source / sink markers track the rail eyes the same way the solved
        markers do: a directive on a hidden rail (or hidden subnet within a
        rail) drops out, so when only one rail is shown its return-path
        markers no longer bleed in alongside every other rail's. A directive that isn't part of any solved rail
        yet (freshly placed, not-yet-resolved) always shows so the user can
        still see what they've just dropped while editing."""
        if not self._directive_focus_visible(d):
            return False
        net = d.p_net
        if not net:
            return True
        conn = self._connected_nets(net)
        visible_members = set(self._effective_rail_members(self._visible_rails()))
        if conn & visible_members:
            return True
        # Editor mode: seeing the copper is reason enough. Editing is done
        # one net at a time, usually a net with no solved rail yet (or whose
        # rail is switched off because the user is working from the
        # all-copper view), so gating purely on rail visibility hid the very
        # markers being placed. Outside editor mode the rail test stands on
        # its own - the heatmap is what the markers annotate there.
        if self._editor_mode and self._directive_copper_visible(d):
            return True
        solved_members: set[str] = set()
        for members in self._rail_to_members.values():
            solved_members.update(members)
        # On a solved-but-hidden rail ⇒ hide; on no solved rail ⇒ still show.
        return not (conn & solved_members)

    @staticmethod
    def _regulator_input_side(d):
        """The input end of an editor REGULATOR, shaped like a two-net
        directive of its own (``p_net`` = the input net, ``n_net`` = its
        return, which defaults to the output's as it does in the solve), so
        the visibility tests written for a directive's ``p_net`` /
        ``n_net`` can be asked about that end. ``None`` for any other
        directive, and for a regulator with no input net yet."""
        if (d.role != "REGULATOR" or d.kind != "component"
                or not d.designator or not getattr(d, "in_p_net", None)):
            return None
        from types import SimpleNamespace
        return SimpleNamespace(
            id=d.id, role=d.role, kind=d.kind, designator=d.designator,
            p_net=d.in_p_net,
            n_net=getattr(d, "in_n_net", None) or d.n_net,
            p_pins=getattr(d, "in_p_pins", None),
            n_pins=getattr(d, "in_n_pins", None),
            single_net=False, anchor_xy=None, layer_id=None)

    def _regulator_input_points(self, d, visible_ids):
        """``(p_side, n_side)`` glyph points of an editor REGULATOR's input
        pins, in the :meth:`_editor_directive_points` point format - empty
        when ``d`` has no input end or its rail is not in view.

        The input end follows its own rail, independently of the output
        end (as the solved markers do, pin by pin)."""
        side = self._regulator_input_side(d)
        if side is None or not self._directive_rail_visible(side):
            return [], []
        p_pts = self._component_pad_points(
            side.designator, [side.p_net], visible_ids,
            with_layer_color=True, pin_filter=side.p_pins)
        n_pts = (self._component_pad_points(
            side.designator, [side.n_net], visible_ids,
            with_layer_color=True, pin_filter=side.n_pins)
            if side.n_net else [])
        return p_pts, n_pts

    def _regulator_shared_return_xy(self, d) -> set[tuple[float, float]]:
        """Pad centres an editor REGULATOR's output return and input return
        both resolve to - the usual single ground. Such a pin belongs to
        neither end and draws as the plain regulator diamond, whichever of
        the two rails is in view. Empty for any other directive."""
        side = self._regulator_input_side(d)
        if side is None or not side.n_net or not d.n_net:
            return set()
        out_xy = {(p[0], p[1]) for p in self._component_pad_points(
            d.designator, [d.n_net], pin_filter=d.n_pins)}
        in_xy = {(p[0], p[1]) for p in self._component_pad_points(
            side.designator, [side.n_net], pin_filter=side.n_pins)}
        return out_xy & in_xy

    def _editor_marker_groups(self) -> list:
        """MarkerGroups for the placed editor directives - drawn only in
        editor mode so they don't clutter the normal viewer. The directive
        matching the current selection is emphasised: a 30%-larger glyph
        with a 30%-thicker outline, wrapped in a yellow selection box, so
        the selected source / sink stands out from the rest.

        Directives are gated to the currently-visible rails (see
        :meth:`_directive_rail_visible`) so hiding a rail also hides its
        source / sink / return markers."""
        if not self._editor_mode or self._project is None:
            self._editor_series_links = []
            self._editor_series_click_rows = []
            return []
        selected = self._directive_for_selection()
        # Emphasise every directive in the selection - one for a click, all
        # of them for a marquee - so the viewport shows exactly what an
        # Apply would write to.
        multi = self._multi_directives()
        if multi:
            sel_ids = {d.id for d in multi}
        else:
            sel_ids = set() if selected is None else {selected.id}
        # Only draw markers whose copper layer the user can currently see -
        # a free marker on a hidden layer, or a component pin on a hidden
        # layer, drops out so editor markers track layer visibility.
        visible_ids = self._visible_layer_ids()
        id_to_phys = {v: k for k, v in self._phys_name_to_layer_id.items()}
        # Keyed (style key, is_selected, is_n_side): the selected marker
        # lands in its own group (larger / thicker), and the N-side pins land
        # in theirs so they can carry the green outline. The style key is
        # the role, except for a regulator's two ends (_marker_style_key).
        # Each point is an
        # ``(x, y, layer_colour, z)`` tuple - the colour drives the marker's
        # outer layer ring (``None`` ⇒ no ring) and ``z`` is the copper
        # layer's world-z (mm) so 3D markers sit at the right depth.
        by_key: dict[tuple[str, bool, bool],
                     list[tuple[float, float, str | None, float]]] = {}
        # Emphasised points keyed by style key: a marquee can hold sinks and
        # sources at once (and a regulator has a glyph per end), and each
        # needs its own box shape.
        sel_by_role: dict[
            str, list[tuple[float, float, str | None, float]]] = {}
        # Dashed P-to-N links of SERIES directives, pushed alongside the
        # solved ones by _push_series_links.
        series_links: list[tuple] = []
        self._editor_series_links = series_links
        # Click targets for the SERIES squares (see _pick_series_marker).
        series_clicks: list[dict] = []
        self._editor_series_click_rows = series_clicks
        series_size = int(self._ROLE_MARKER_STYLE["SERIES"]["size"]) + 4
        for d in self._project.editor_directives:
            # Pin points split into P-side and N-side; none when the
            # marker's rail is hidden or nothing of it is on screen.
            pts = (self._editor_directive_points(d, visible_ids, id_to_phys)
                   if self._directive_rail_visible(d) else None)
            p_pts, n_pts = pts or ([], [])
            # A regulator's input pins: down triangles on the rail that
            # feeds it, shown with that rail whatever the output's is doing.
            in_p_pts, in_n_pts = self._regulator_input_points(d, visible_ids)
            if pts is None and not (in_p_pts or in_n_pts):
                continue
            # Return pins the two ends share: one diamond each, shown
            # while either end is.
            shared_pts: list = []
            shared_xy = self._regulator_shared_return_xy(d)
            if shared_xy:
                seen: set[tuple[float, float]] = set()
                for p in (*n_pts, *in_n_pts):
                    xy = (p[0], p[1])
                    if xy in shared_xy and xy not in seen:
                        seen.add(xy)
                        shared_pts.append(p)
                n_pts = [p for p in n_pts if (p[0], p[1]) not in shared_xy]
                in_n_pts = [p for p in in_n_pts
                            if (p[0], p[1]) not in shared_xy]
            if d.role == "SERIES" and p_pts and n_pts:
                series_links.append((
                    _centroid3([(p[0], p[1], p[3]) for p in p_pts]),
                    _centroid3([(p[0], p[1], p[3]) for p in n_pts]),
                    self._ROLE_MARKER_STYLE["SERIES"]["color"]))
            if d.role == "SERIES" and d.designator:
                series_clicks.extend(
                    {"x_mm": float(p[0]), "y_mm": float(p[1]),
                     "designator": d.designator, "size_px": series_size}
                    for p in (*p_pts, *n_pts))
            is_sel = d.id in sel_ids
            # An editor directive's own points are its P / N pins - for a
            # regulator, the output end.
            for key, side_p, side_n in (
                    (self._marker_style_key(d.role, "OUT_P"), p_pts, n_pts),
                    ("REGULATOR_IN", in_p_pts, in_n_pts),
                    ("REGULATOR", [], shared_pts)):
                for is_n_side, pts in ((False, side_p), (True, side_n)):
                    if pts:
                        by_key.setdefault(
                            (key, is_sel, is_n_side), []).extend(pts)
                if is_sel and (side_p or side_n):
                    bucket = sel_by_role.setdefault(key, [])
                    bucket.extend(side_p)
                    bucket.extend(side_n)
        # Outline width shared by the selected marker and its box.
        sel_edge_w = _EDITOR_MARKER_EDGE_W * _EDITOR_MARKER_SELECT_SCALE
        groups = []
        for (role, is_sel, is_n_side), pts in by_key.items():
            if not pts:
                continue
            # Match the solved-directive markers - red up-triangle SOURCE,
            # blue down-triangle SINK (see _ROLE_MARKER_STYLE).
            style = self._ROLE_MARKER_STYLE.get(
                role, {"symbol": "star", "color": "#ffffff", "size": 18})
            emph = _EDITOR_MARKER_SELECT_SCALE if is_sel else 1.0
            groups.append(MarkerGroup(
                xs=np.array([p[0] for p in pts], dtype=np.float64),
                ys=np.array([p[1] for p in pts], dtype=np.float64),
                zs=np.array([p[3] for p in pts], dtype=np.float64),
                color=style["color"],
                symbol=style["symbol"],
                size=int(round((style["size"] + 4) * emph)),
                edge_color=(_N_NET_MARKER_EDGE if is_n_side else "#101010"),
                edge_width=sel_edge_w if is_sel else _EDITOR_MARKER_EDGE_W,
                ring_colors=[p[2] for p in pts],
                ring_width=_MARKER_LAYER_RING_W,
            ))
        # Yellow selection box around each emphasised marker - an unfilled
        # rectangle hugging the enlarged glyph (the *_box symbols draw the
        # triangle's true bounding rect, so no margin / no clipping),
        # outlined at the same thickness as the selected marker's edge. One
        # group per role so a mixed marquee boxes each glyph in its own
        # shape rather than in the first selected role's.
        for sel_role, sel_pts in sel_by_role.items():
            if not sel_pts:
                continue
            sel_style = self._ROLE_MARKER_STYLE.get(
                sel_role, {"symbol": "s", "size": 18})
            box_symbol = {"tri_up": "tri_up_box",
                          "tri_down": "tri_down_box"}.get(
                              sel_style.get("symbol"), "s")
            # Same size as the selected glyph - the box symbol derives the
            # tight rect from it. One box per pin of each selected directive.
            box_px = int(round((sel_style["size"] + 4)
                               * _EDITOR_MARKER_SELECT_SCALE))
            groups.append(MarkerGroup(
                xs=np.array([p[0] for p in sel_pts], dtype=np.float64),
                ys=np.array([p[1] for p in sel_pts], dtype=np.float64),
                zs=np.array([p[3] for p in sel_pts], dtype=np.float64),
                color="transparent",   # unfilled - outline only
                symbol=box_symbol,
                size=box_px,
                edge_color="#ffff00",
                edge_width=sel_edge_w,
            ))
        return groups
