"""Editor-mode pending rails and re-solve."""
from __future__ import annotations

from pathlib import Path
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QListWidgetItem, QMessageBox

from fypa.viewer.theme import _T
from fypa.viewer.widgets import _qt_widget_alive, EyeButton
from fypa.viewer.plain_text import plain


# The Solve progress pop-up's message. The What-If runner sizes its own
# pop-up from it too, so the two come up the same width.
RESOLVE_DIALOG_TEXT = (
    "Re-solving with your editor changes…\n"
    "Reusing the cached design info (no re-extraction)."
)


class _PendingRailsMixin:
    """Editor-mode pending rails and re-solve."""

    # --- Editor mode: pending rails + resolve -------------------------------

    def _rail_name_for(self, nets) -> str:
        """Pick a display name for a rail group - prefer a '+'-prefixed
        net, then a non-ground net, alphabetical within each tier."""
        def rank(n: str) -> tuple[int, str]:
            if n.startswith("+"):
                return (0, n)
            if n.lower() in {"0v", "gnd", "ground", "vss"}:
                return (2, n)
            return (1, n)
        ordered = sorted((n for n in nets if n), key=rank)
        return ordered[0] if ordered else "(rail)"

    def _editor_pending_rails(self) -> dict[str, list[str]]:
        """Connected-copper groups carrying at least one editor SOURCE and
        one editor SINK that the current solution has not solved - i.e.
        rails the user has defined but not yet resolved. Returns
        ``{rail_name: [member nets]}``."""
        if self._project is None:
            return {}
        groups: list[dict] = []
        for d in self._project.editor_directives:
            if d.role not in ("SOURCE", "SINK") or not d.p_net:
                continue
            conn = self._connected_nets(d.p_net)
            target = None
            for g in groups:
                if g["nets"] & conn:
                    target = g
                    break
            if target is None:
                target = {"nets": set(), "roles": set()}
                groups.append(target)
            target["nets"] |= conn
            target["roles"].add(d.role)
        solved = self._solved_rail_nets()
        pending: dict[str, list[str]] = {}
        for g in groups:
            if "SOURCE" in g["roles"] and "SINK" in g["roles"]:
                # Solved if ANY of the group's nets belongs to a solved rail.
                # Comparing only the display name breaks when the solver
                # named the rail after a different member (e.g. solved as
                # HS_SNS while _rail_name_for picks +12V from the same group).
                if any(n.upper() in solved for n in g["nets"] if n):
                    continue
                pending[self._rail_name_for(g["nets"])] = sorted(g["nets"])
        return pending

    def _solved_rail_nets(self) -> set[str]:
        """Upper-cased names of every net the current solution covers:
        rail names, their member nets, and nets the low-Ω merge folded
        into a member (shown as sections under it)."""
        out: set[str] = {r.upper() for r in (self._rail_names or [])}
        for members in (getattr(self, "_rail_to_members", None) or {}).values():
            out.update(m.upper() for m in members if m)
        for kids in (getattr(self, "_merged_children", None) or {}).values():
            out.update(k.upper() for k in kids if k)
        return out

    def _update_pending_rails(self) -> None:
        """Rebuild the pending-rail rows in the Rails list. Pending rails
        are styled distinctly (italic, greyed, '(unsolved)') with a
        disabled eye - not viewable until a resolve has run."""
        if not hasattr(self, "rail_list"):
            return
        for item in getattr(self, "_pending_rail_items", []):
            row = self.rail_list.row(item)
            if row >= 0:
                self.rail_list.takeItem(row)
        for items in getattr(self, "_pending_rail_subnet_items", {}).values():
            for item in items:
                row = self.rail_list.row(item)
                if row >= 0:
                    self.rail_list.takeItem(row)
        self._pending_rail_items = []
        self._pending_rail_list_items = {}
        self._pending_rail_expand_buttons = {}
        self._pending_subnet_expand_buttons = {}
        self._pending_rail_subnet_items = {}
        self._pending_rails = self._editor_pending_rails()
        # Drop expansion state for rails that are no longer pending. Without
        # this the dicts grow for the process lifetime and a node collapsed
        # in one project reopens collapsed in the next project that happens
        # to reuse the rail and subnet names - the solved list prunes the
        # same way in _populate_rail_list.
        self._pending_rail_expanded = {
            r: v for r, v in self._pending_rail_expanded.items()
            if r in self._pending_rails
        }
        self._pending_subnet_node_expanded = {
            k: v for k, v in self._pending_subnet_node_expanded.items()
            if k[0] in self._pending_rails
        }
        from fypa.rail_groups import build_rail_trees
        self._pending_rail_trees = build_rail_trees(
            self._rail_tree_metadata(),
            self._pending_rails,
        )
        t = _T()
        for name in sorted(self._pending_rails):
            members = self._pending_rails[name]
            has_subnets = len(members) > 1
            eye = EyeButton(visible=False)
            eye.setEnabled(False)
            eye.setToolTip("Unsolved rail - press Run to compute it.")
            expand_btn = None
            expanded = bool(self._pending_rail_expanded.get(name, False))
            if has_subnets:
                expand_btn = self._make_expand_tool_button(
                    expanded=expanded,
                    tip="Show/hide subnet nets (unsolved)",
                    on_toggled=lambda exp, n=name: (
                        self._on_pending_rail_expand_toggled(n, exp)
                    ),
                )
                self._pending_rail_expand_buttons[name] = expand_btn
                self._pending_rail_expanded[name] = expanded
            row = self._build_rail_row_widget(
                eye,
                expand_btn=expand_btn,
                label_text=f"{name}  (unsolved)",
                bold=False,
            )
            row.setStyleSheet(
                f"color: {t['fg_muted']}; font-style: italic;"
            )
            item = QListWidgetItem()
            item.setFlags(Qt.ItemIsEnabled)
            self.rail_list.addItem(item)
            item.setSizeHint(row.sizeHint())
            self.rail_list.setItemWidget(item, row)
            self._pending_rail_items.append(item)
            self._pending_rail_list_items[name] = item
            if has_subnets and expanded:
                self._insert_subnet_rows(
                    name, after_item=item, pending=True,
                )
        apply_focus = getattr(self, "_apply_focus_to_rail_list", None)
        if apply_focus is not None:
            apply_focus()  # Global Focus hides unsolved rails; sets height
        else:
            self._update_rail_list_height()

    def _on_pending_rail_expand_toggled(self, rail: str, expanded: bool) -> None:
        self._pending_rail_expanded[rail] = expanded
        btn = self._pending_rail_expand_buttons.get(rail)
        if btn is not None and _qt_widget_alive(btn):
            btn.setArrowType(Qt.DownArrow if expanded else Qt.RightArrow)
        parent_item = self._pending_rail_list_items.get(rail)
        if parent_item is None:
            return
        if expanded:
            self._insert_subnet_rows(
                rail, after_item=parent_item, pending=True,
            )
        else:
            self._remove_subnet_rows(rail, pending=True)
        self._update_rail_list_height()

    def _unnamed_copper_directives(self) -> list:
        """Editor directives whose ``p_net`` / ``n_net`` is still the
        ``"(none)"`` sentinel at resolve time - and which the user has
        NOT covered with an editor-mode :class:`CopperName` rename. The
        solver has no rail for ``"(none)"`` (and even if it did, every
        electrically-disjoint unnamed copper piece would collapse onto
        the same lumped net), so resolving with one of these directives
        silently drops it from the result.

        Before flagging, this method promotes any free-marker directive
        whose anchor lands on a polygon that now carries a
        :class:`CopperName` - the user effectively named the copper but
        the placement-time override missed it for some reason (marker
        placed before the rename, or the rename was applied to a
        slightly different click point on the piece). The promoted
        ``p_net`` carries forward to the solve, so the rail isn't
        dropped. Directives still on truly-unnamed copper after this
        promotion are returned for the warning dialog."""
        if self._project is None:
            return []
        out = []
        promoted = 0
        for d in self._project.editor_directives:
            # Auto-promote a free marker whose p_net is "(none)" if a
            # CopperName rename now applies to its anchor.
            if (d.p_net == "(none)" and d.kind == "free"
                    and d.anchor_xy is not None
                    and d.layer_id is not None):
                c = self._copper_name_at(
                    float(d.anchor_xy[0]), float(d.anchor_xy[1]),
                    int(d.layer_id))
                if c is not None:
                    d.p_net = c.name
                    promoted += 1
            if d.p_net == "(none)" or d.n_net == "(none)":
                out.append(d)
        if promoted:
            self._mark_project_dirty()
        return out

    def _on_resolve_clicked(self, force: bool = False) -> None:
        """Re-run the solver with the current editor directives + Settings-tab
        edits applied, reusing the in-memory design info (no cache read, no
        Altium re-extraction). Falls back to the design-info cache only when
        this viewer has no in-memory LoadedProject (e.g. opened from a
        pickle).

        Solve is also reachable when only the Settings tab is dirty (no
        editor directives) - in that case the editor-directive list is
        simply empty and the solve runs with the new parameters.

        *force*: a Ctrl+click on the Run button while it is grey - solve
        anyway. The window's own checks (a rail to solve, setup rows without
        errors) are skipped: if one of them is wrong it must not stop a
        solve, and if it is right the solver says why it can't run."""
        forced = bool(force)
        if not forced and not self._resolve_button_enabled():
            refuse = getattr(self, "_sources_sinks_solve_refusal", None)
            if refuse is not None and refuse():
                return
            if not self._has_solveable_directives():
                self._show_nothing_to_solve()
                return
            QMessageBox.information(
                self, "Solve is up to date",
                "The current solve is up to date. Check "
                "<b>Adaptive SMPS gain</b> to re-solve with iterative "
                "regulator gain, or edit directives / settings first.",
            )
            return
        setup = self._solve_setup_or_none()
        if setup is None:
            return
        editor_directives, copper_names = setup
        prjpcb = self.metadata.get("prjpcb_path") if self.metadata else None
        if not prjpcb:
            QMessageBox.warning(
                self, "Can't solve",
                "This solution isn't linked to an Altium, KiCad or Allegro project, so the "
                "design info needed for a re-solve isn't available.",
            )
            return
        pcbdoc = self.metadata.get("pcbdoc_path") if self.metadata else None
        # Pick up any Settings-tab edits the user made before clicking Solve
        # - mirrors the Re-run Solver path so the post-resolve viewer reflects
        # exactly what was solved.
        try:
            (new_settings, warn_a, pct,
             stackup_overrides) = self._gather_settings_from_form()
        except ValueError as e:
            QMessageBox.warning(
                self, "Invalid solve parameter",
                plain(f"Can't solve: {e}\n\n"
                "Fix the highlighted field on the Properties tab and try again."),
            )
            return
        new_settings.apply_to_modules()
        try_solve_cache_first = (
            not forced
            and self._awaiting_first_solve
            and not self._project_dirty
            and not self._settings_dirty
        )
        if self._awaiting_first_solve:
            dialog_title = "Running solver"
            dialog_text = (
                f"Solving {Path(prjpcb).name}…\n"
                "This can take 10-60 s depending on board size and "
                "mesh density."
            )
            dialog_width_scale = 1.44
        else:
            dialog_title = "Solving with editor changes"
            dialog_text = RESOLVE_DIALOG_TEXT
            if forced and not self._resolve_button_enabled():
                dialog_title = "Solving again"
                dialog_text = ("Solving again with the current setup…\n"
                               "Reusing the cached design info (no re-extraction).")
            # ~3.20x Qt's auto-sized width: the standard solve dialog's 1.44x,
            # widened for the longer editor-changes message and then another
            # 15% on top of that (1.44 * 1.93 * 1.15 ≈ 3.199).
            dialog_width_scale = 3.199392
        adaptive_gain = (
            getattr(self, "_adaptive_gain_check", None) is not None
            and self._adaptive_gain_check.isEnabled()
            and self._adaptive_gain_check.isChecked()
        )
        # Enabled only because the Bridges tab changed which nets exist, with
        # no rail to solve yet: rebuild the design (nets, merges, Bridges
        # rows) without solving, instead of failing on "not solveable". A
        # forced run solves: the user asked for the solver's own answer.
        load_only = not forced and not self._has_solveable_directives()
        if load_only:
            dialog_title = "Rebuilding design"
            dialog_text = ("Rebuilding the design with your Bridges changes…\n"
                           "Nothing is solved yet: the design needs a SOURCE "
                           "and a SINK on the same rail.")
        self._start_solve_worker(
            Path(prjpcb), new_settings,
            warn_a, pct,
            stackup_overrides=stackup_overrides,
            pcbdoc_selector=str(pcbdoc) if pcbdoc else None,
            use_design_cache=True,
            try_solve_cache_first=try_solve_cache_first,
            editor_directives=editor_directives,
            copper_names=copper_names,
            loaded_project=self._loaded_project,
            is_resolve=True,
            load_only=load_only,
            adaptive_regulator_gain=adaptive_gain and not load_only,
            dialog_title=dialog_title,
            dialog_text=dialog_text,
            dialog_width_scale=dialog_width_scale,
        )

    def _show_nothing_to_solve(self) -> None:
        """Refuse a Run with nothing to solve, saying why."""
        import html

        reasons = list(self._run_blockers() or [])
        if reasons:
            items = "".join(f"<li>{html.escape(r)}</li>" for r in reasons)
            body = (f"<p>Nothing on this design can be solved yet:</p>"
                    f"<ul>{items}</ul>")
        else:
            body = ("<p>The design has no closed PDN rail to solve: it needs "
                    "a <b>SOURCE</b> and a <b>SINK</b> on the same rail. "
                    "Switch on Edit to place them, then press Run.</p>")
        box = QMessageBox(QMessageBox.Information, "Nothing to solve", "",
                          QMessageBox.Ok, self)
        box.setTextFormat(Qt.RichText)
        box.setText(body + "<p>Ctrl+click <b>Run</b> to run the solver "
                    "anyway.</p>")
        box.exec()

    def _solve_setup_or_none(self) -> tuple[list, list] | None:
        """``(editor directives, copper names)`` to solve with, or ``None``
        after telling the user why not: saved setup entries they chose to
        review first, or a directive on copper that has no net name yet.
        Shared by Solve and Reload Design."""
        # Saved setup entries the design no longer matched: review them, or
        # solve knowingly without them.
        from fypa.viewer.setup_restore import confirm_solve_with_held
        if not confirm_solve_with_held(self):
            return None
        editor_directives = (
            list(self._project.editor_directives)
            if self._project is not None else []
        )
        copper_names = (
            list(self._project.copper_names)
            if self._project is not None else []
        )
        unnamed = self._unnamed_copper_directives() if editor_directives else []
        if unnamed:
            lines = []
            for d in unnamed:
                if d.kind == "free" and d.anchor_xy is not None:
                    where = (f"free {d.role} at "
                             f"({d.anchor_xy[0]:g}, {d.anchor_xy[1]:g}) mm"
                             f" on {d.layer or '?'}")
                else:
                    where = f"{d.role} on {d.designator or '?'}"
                lines.append(f"  • {where}")
            # Gerber-sourced projects have no Altium schematic to edit,
            # so omit the "name it in Altium and re-import" option and
            # collapse the two-bullet wording to a single-action instruction.
            is_gerber = self._is_gerber_source()
            if is_gerber:
                fix_text = (
                    "To fix this:\n"
                    "  • Click the copper in editor mode and use the "
                    "<b>Unnamed copper</b> form on the right to give it a "
                    "name here, then click Apply and Run again."
                )
            else:
                fix_text = (
                    "Fix this one of two ways:\n"
                    "  • Click the copper in editor mode and use the "
                    "<b>Unnamed copper</b> form on the right to give it a "
                    "name here, then click Apply and Run again.\n"
                    "  • Or name the net in Altium and re-import the design "
                    "before solving."
                )
            QMessageBox.warning(
                self, "Name the copper first",
                plain("These editor directives are placed on copper that has no "
                "net name:\n\n"
                + "\n".join(lines)
                + "\n\nThe solver can't include an unnamed net in the "
                "result - and any other unnamed copper on the board would "
                "be lumped onto the same rail.\n\n"
                + fix_text),
            )
            return None
        return editor_directives, copper_names

    def _on_gl_clicked(self, _world_x: float, _world_y: float) -> None:
        """Left-click in the viewport (no drag). In editor mode this drives
        component / copper selection and free-marker placement; in viewer
        mode it clears the Vias-tab jump highlight and runs the
        copper-primitive picker - a hit opens the properties panel, a
        miss closes any open one. In either mode a click anywhere but on
        the yellow jump ring (Go / "show on Board") takes the ring away."""
        ring_cleared = False
        if (self._highlight_via_xy is not None
                and not self._click_on_jump_ring(_world_x, _world_y)):
            self._highlight_via_xy = None
            ring_cleared = True
        if self._editor_mode:
            self._on_editor_click(_world_x, _world_y)
            if ring_cleared:
                self._render()
            return
        if ring_cleared:
            self._render()
        if getattr(self, "_whatif_punch_armed", False):
            # What-If punch tool armed: the click adds / removes a via.
            self._whatif_punch_click(_world_x, _world_y)
            return
        canvas = getattr(self,"_canvas",None)
        if canvas and not canvas.results.isHidden() and not self.view_3d_box.isChecked():
            marker = self._pick_hovered_marker(_world_x,_world_y)
            if marker:
                canvas.results.select_marker(marker)
        hit = self._primitive_at_point(_world_x, _world_y)
        if hit is not None:
            self._select_copper_primitive(hit)
        else:
            self._clear_copper_selection()

    # Screen radius (px) of the jump ring: half its 28 px marker plus the
    # edge, so a click on the ring's outline still counts as on the ring.
    _JUMP_RING_HIT_PX: float = 16.0

    def _click_on_jump_ring(self, world_x: float, world_y: float) -> bool:
        """True when ``(world_x, world_y)`` lands on the yellow jump ring."""
        if self._highlight_via_xy is None or self._gl_viewer is None:
            return False
        try:
            mm_per_pixel = float(self._gl_viewer.view_center_scale()[2])
        except Exception:
            return False
        hx, hy = self._highlight_via_xy
        r = self._JUMP_RING_HIT_PX * mm_per_pixel
        return (world_x - hx) ** 2 + (world_y - hy) ** 2 <= r * r

    def _on_legend_row_clicked(self, key: str) -> None:
        """Toggle visibility of the marker category whose legend row was
        clicked. The legend row itself stays in the chip - it just flips
        between normal and slashed (matching the off-state of the eye
        icons used elsewhere). A full re-render rebuilds the marker
        groups with the updated hidden set."""
        if key in self._hidden_legend_keys:
            self._hidden_legend_keys.discard(key)
        else:
            self._hidden_legend_keys.add(key)
        self._render()
