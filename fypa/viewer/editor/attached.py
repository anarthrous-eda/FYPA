"""The attached-PDN summary shown for a copper selection."""
from __future__ import annotations

import logging

from fypa.viewer.overlays import _EDITOR_SCHDOC
from fypa.viewer.plain_text import plain
from fypa.viewer.session import _viewer_has_adaptive_smps
from fypa.viewer.theme import _T
from fypa.viewer.widgets import _esc
from fypa.worst_case import range_text


def _editor_range_text(ed) -> str:
    """An editor SOURCE / REGULATOR's output range for the summary - its
    tolerance as typed, or ``"3.135–3.465 V"``; ``""`` when it has none."""
    if getattr(ed, "role", None) not in ("SOURCE", "REGULATOR"):
        return ""
    tol = getattr(ed, "v_tol", None)
    if tol:
        return f"±{tol}" if tol[0].isdigit() else str(tol)
    return range_text({"value": ed.voltage,
                       "v_min": getattr(ed, "v_min", None),
                       "v_max": getattr(ed, "v_max", None)})


class _AttachedPdnMixin:
    """The attached-PDN summary shown for a copper selection."""

    # --- Attached-PDN summary (copper selection) ---------------------------
    #
    # Clicking copper answers "what is on this rail?" - the panel lists every
    # source / sink / regulator / series element coupling into the selected
    # net's connected group, with the value the solve uses for it.

    # Display order of the listed roles. ``RESISTOR`` is the solve-metadata
    # name for a schematic SERIES element (it resolves to a ResistorSpec)
    # and is shown under the editor's own "SERIES" name.
    _ATTACH_ROLE_ORDER = ("SOURCE", "REGULATOR", "SINK", "SERIES")
    # Terminal names in reading order, so a listed element names its
    # terminals the same way the schematic-info block does.
    _ATTACH_TERMINAL_ORDER = ("P", "N", "IN_P", "IN_N", "OUT_P", "OUT_N")
    # Cap on listed elements: a GND click pulls in every return on the
    # board, which would push the rest of the panel off-screen.
    _ATTACH_MAX_ROWS = 12
    _ATTACH_ROLE_WORDS: dict = {
        "SOURCE": ("source", "sources"),
        "SINK": ("sink", "sinks"),
        "REGULATOR": ("regulator", "regulators"),
        "SERIES": ("series element", "series elements"),
    }

    @staticmethod
    def _terminal_nets(term: dict | None) -> set[str]:
        """Every net a metadata directive terminal couples to - the net it
        asked for plus the nets of the pads it resolved to. Empty for an
        ideal 0 V return, which owns no copper."""
        if not term or term.get("ideal_return"):
            return set()
        nets = set()
        requested = term.get("requested_net")
        if requested and not term.get("resolved_via_local"):  # REPEAT local label: per room
            nets.add(requested)
        for pin in term.get("pins", []) or []:
            if pin.get("net"):
                nets.add(pin["net"])
        return nets

    def _net_attachment_rows(self, net: str) -> list[dict]:
        """PDN elements coupling into ``net``'s connected group - one row
        per source / sink / regulator / series element, carrying the
        terminal(s) that land on the group and the element's headline
        value (V for a source, A for a sink, ohms for a series element).

        Both directive lists are read - solved directives from the last
        run's metadata and the project's own editor directives - with the
        same de-dupe the rail-load sum uses (see :meth:`_rail_sink_load`):
        a schematic directive an editor directive overrides is dropped,
        and an editor directive that survived a re-solve is owned by the
        editor list so it is never listed twice.

        Group membership follows :meth:`_connected_nets`, i.e. the same
        span the click highlights (including across SERIES bridges), so a
        listed element is always one the highlight reaches.
        """
        group = self._connected_nets(net)
        if not group:
            return []
        from fypa.topology import format_directive_value

        directives = (self.metadata or {}).get("directives") or []
        # Editor directives the last solve actually applied - the rest are
        # still pending a Solve, and say so in the panel.
        solved_editor = {d.get("designator") for d in directives
                         if d.get("schdoc") == _EDITOR_SCHDOC}
        overridden = self._overridden_designators()
        term_rank = {name: i
                     for i, name in enumerate(self._ATTACH_TERMINAL_ORDER)}
        rows: list[dict] = []

        for d in directives:
            if d.get("designator") in overridden:
                continue
            # Owned by the editor loop below whenever that loop runs; a
            # solve bundle opened without its project has no editor list,
            # so there the solved copy is all there is.
            if (self._project is not None
                    and d.get("schdoc") == _EDITOR_SCHDOC):
                continue
            terms = d.get("terminals") or {}
            hits = sorted(
                (name for name, term in terms.items()
                 if self._terminal_nets(term) & group),
                key=lambda n: (term_rank.get(n, len(term_rank)), n),
            )
            if not hits:
                continue
            role = d.get("role") or "?"
            des = d.get("designator")
            rows.append({
                "role": "SERIES" if role == "RESISTOR" else role,
                "label": d.get("label") or des or "?",
                "value": format_directive_value(d),
                "terminals": hits,
                "min_voltage": d.get("min_voltage"),
                "max_voltage": d.get("max_voltage"),
                "range": range_text(d),
                "ref": ("component", des) if des else None,
                "pending": False,
            })

        if self._project is not None:
            for ed in self._project.editor_directives:
                # A single-net SOURCE / SINK returns through an ideal 0 V
                # node, not through copper - only its P terminal can land
                # on the selected group.
                two_net = (not ed.single_net) or ed.role == "SERIES"
                if ed.role == "REGULATOR":
                    terms = [("OUT_P", ed.p_net), ("OUT_N", ed.n_net),
                             ("IN_P", ed.in_p_net), ("IN_N", ed.in_n_net)]
                else:
                    terms = [("P", ed.p_net)]
                    if two_net:
                        terms.append(("N", ed.n_net))
                hits = [name for name, n in terms if n and n in group]
                if not hits:
                    continue
                if ed.role in ("SOURCE", "REGULATOR"):
                    value, unit = ed.voltage, "V"
                elif ed.role == "SINK":
                    value, unit = ed.current, "A"
                else:
                    value, unit = ed.resistance, "Ohm"
                ed_id = getattr(ed, "id", "") or ""
                rows.append({
                    "role": ed.role,
                    "label": (getattr(ed, "name", None) or ed.designator
                              or f"free {ed_id[:6]}"),
                    "value": (format_directive_value(
                        {"role": ed.role, "value": value, "unit": unit})
                        if value is not None else ""),
                    "terminals": hits,
                    "min_voltage": getattr(ed, "min_voltage", None),
                    "max_voltage": getattr(ed, "max_voltage", None),
                    "range": _editor_range_text(ed),
                    "ref": (("component", ed.designator)
                            if ed.kind == "component" and ed.designator
                            else ("free", ed_id)),
                    "pending": ((ed.designator or f"EDIT_{ed_id}")
                                not in solved_editor),
                })

        rank = {r: i for i, r in enumerate(self._ATTACH_ROLE_ORDER)}
        rows.sort(key=lambda r: (rank.get(r["role"], len(rank)), r["label"]))
        return rows

    def _net_summary_html(self, net: str) -> str:
        """Rich-text block listing what is attached to the selected copper
        - one line per element (role glyph, name, terminal, value), the
        rail's total sink load, and a pending tag for editor directives the
        current solve hasn't applied yet."""
        if not net or net == "(none)":
            return ""
        from fypa.topology import format_directive_value
        t = _T()
        muted = t["fg_muted"]
        rows = self._net_attachment_rows(net)
        head = "<b>Attached PDN elements</b>"
        if not rows:
            return (f"{head}<br><span style='color:{muted};'>None - no "
                    "source, sink or series element couples into this "
                    "net.</span>")

        counts: dict[str, int] = {}
        for r in rows:
            counts[r["role"]] = counts.get(r["role"], 0) + 1
        bits = []
        for role in self._ATTACH_ROLE_ORDER:
            n = counts.get(role, 0)
            if not n:
                continue
            one, many = self._ATTACH_ROLE_WORDS[role]
            bits.append(f"{n} {one if n == 1 else many}")

        cells = []
        for r in rows[:self._ATTACH_MAX_ROWS]:
            # A regulator shows the end it has on this net: ▲ where the net
            # is its output, ▼ where it is its input.
            style = self._ROLE_MARKER_STYLE.get(
                self._marker_style_key(r["role"], r.get("terminals")), {})
            glyph = self._LEGEND_GLYPHS.get(style.get("symbol", ""), "\u25cf")
            color = style.get("color", t["fg"])
            label = _esc(r["label"])
            ref = r.get("ref")
            if ref and (ref[0] == "free"
                        or self._component_record(ref[1]) is not None):
                label = (f"<a href='sel:{_esc(ref[0])}:{_esc(str(ref[1]))}' "
                         f"style='color:{t['fg']};'>{label}</a>")
            value = _esc(r["value"] or "-")
            if r.get("range"):
                value += (f" <span style='color:{muted};'>"
                          f"{_esc(r['range'])}</span>")
            if r.get("min_voltage") is not None:
                value += (f" <span style='color:{muted};'>&ge;"
                          f"{float(r['min_voltage']):.4g}&nbsp;V</span>")
            if r.get("max_voltage") is not None:
                value += (f" <span style='color:{muted};'>&le;"
                          f"{float(r['max_voltage']):.4g}&nbsp;V</span>")
            if r.get("pending"):
                value += f" <span style='color:{muted};'>*</span>"
            cells.append(
                "<tr>"
                f"<td style='color:{color};'>{glyph}&nbsp;"
                f"{_esc(r['role'])}</td>"
                f"<td>{label} <span style='color:{muted};'>"
                f"{_esc('/'.join(r['terminals']))}</span></td>"
                f"<td align='right'>{value}</td>"
                "</tr>"
            )

        foot = []
        total, any_sink = self._rail_sink_load(set(self._connected_nets(net)))
        if any_sink:
            load = format_directive_value(
                {"role": "SINK", "value": total, "unit": "A"})
            foot.append(f"Total sink load <b>{_esc(load)}</b>")
        hidden = len(rows) - self._ATTACH_MAX_ROWS
        if hidden > 0:
            foot.append(f"+ {hidden} more not shown")
        if any(r.get("pending") for r in rows):
            foot.append("* pending - press Run")

        html = (f"{head} <span style='color:{muted};'>"
                f"{' &middot; '.join(bits)}</span>"
                "<table width='100%' cellspacing='0' cellpadding='1'>"
                f"{''.join(cells)}</table>")
        if foot:
            html += (f"<span style='color:{muted};'>"
                     f"{'<br>'.join(foot)}</span>")
        return html

    def _component_record(self, designator: str | None) -> dict | None:
        """Metadata component record for ``designator``, or ``None``."""
        if not designator or not self.metadata:
            return None
        for rec in self.metadata.get("components", []):
            if rec.get("designator") == designator:
                return rec
        return None

    def _on_net_summary_link(self, href: str) -> None:
        """Select the element whose name was clicked in the attachment
        summary, so its PDN form opens in place of the copper selection."""
        parts = href.split(":", 2)
        if len(parts) != 3 or parts[0] != "sel":
            return
        _tag, kind, ident = parts
        if kind == "component":
            rec = self._component_record(ident)
            if rec is None:
                self.statusBar().showMessage(
                    f"{ident} isn't a component on this board.", 4000)
                return
            self._select_component(rec)
        elif kind == "free" and self._project is not None:
            directive = self._project.directive_by_id(ident)
            if directive is not None:
                self._select_free_marker(directive)

    def _update_editor_panel(self) -> None:
        """Sync the right-hand panel widgets to the current selection /
        pending-marker state. The PDN form shows for component / free-marker
        selections (and for unnamed copper, where it carries the
        copper-naming form); a plain named-copper pick just updates the
        hint text."""
        if not hasattr(self, "_editor_hint"):
            return
        # A marquee multi-selection owns the whole panel: its own form host,
        # no hint, no net summary, no net table. Handled before the
        # single-selection logic below, which assumes one ``_editor_selection``
        # dict (and would read ``None`` here).
        if self._editor_multi:
            self._editor_panel_title.setText("<b>PDN Editor</b>")
            self._editor_form_host.hide()
            self._copper_props_host.hide()
            self._multi_form_host.show()
            self._editor_hint.hide()
            summary = getattr(self, "_editor_net_summary", None)
            if summary is not None:
                summary.hide()
            if hasattr(self, "_net_table"):
                self._net_table_label.hide()
                self._net_table_filter.hide()
                self._net_table.hide()
            self._update_editor_focus_chip()
            self._sync_marker_buttons()
            return
        self._multi_form_host.hide()
        sel = self._editor_selection
        kind = sel.get("kind") if sel else None
        unnamed_copper = self._is_copper_name_selection(sel)
        has_form = kind in ("component", "free") or unnamed_copper
        self._editor_form_host.setVisible(has_form)
        self._editor_hint.setVisible(not has_form)
        if kind == "copper" and sel and not unnamed_copper:
            self._editor_hint.setText(
                f"Copper net <b>{_esc(sel.get('net', '') or '')}</b> "
                "selected - connected copper is highlighted. Select a "
                "component or drop a free marker to add a source / sink."
            )
        elif not has_form:
            self._editor_hint.setText(self._EDITOR_DEFAULT_HINT)
        # Copper selection: list what is attached to the net below the hint.
        summary = getattr(self, "_editor_net_summary", None)
        if summary is not None:
            html = ""
            if (self._editor_mode and kind == "copper" and sel
                    and not unnamed_copper):
                try:
                    html = self._net_summary_html(sel.get("net") or "")
                except Exception:
                    logging.getLogger(__name__).exception(
                        "net attachment summary failed")
            summary.setText(html)
            summary.setVisible(bool(html))
        # Copper selection: the same primitive-properties form viewer mode
        # shows (kind / polygon pour, net, layer, geometry), below the
        # attached-PDN summary. Only touched in editor mode - in viewer mode
        # the host is owned by _select_copper_primitive. Not repopulated
        # while a Tab expansion of this selection is showing its group
        # summary, so an unrelated panel refresh doesn't undo it.
        if self._editor_mode:
            hit = sel.get("hit") if kind == "copper" and sel else None
            if hit is not None:
                tab = self._tab_expand
                if not (tab and tab["seed"] is sel and tab["level"]):
                    try:
                        self._populate_copper_props_form(hit)
                    except Exception:
                        logging.getLogger(__name__).exception(
                            "copper properties form failed")
                        hit = None
            self._copper_props_host.setVisible(hit is not None)
        # The net inventory table is the "idle" view - show it only in
        # editor mode with nothing selected, so a component / marker /
        # copper selection gives its form (or hint) the full panel.
        if hasattr(self, "_net_table"):
            show_table = self._editor_mode and sel is None
            self._net_table_label.setVisible(show_table)
            self._net_table_filter.setVisible(show_table)
            self._net_table.setVisible(show_table)
        self._update_editor_focus_chip()
        self._sync_marker_buttons()

    _MARKER_TIPS: dict = {
        "SOURCE": "Drop a free SOURCE (S) - click, then click copper",
        "SINK": "Drop a free SINK (L) - click, then click copper",
    }
    _MARKER_TIP_DISABLED = (
        "At least one piece of copper needs a net name in the project "
        "before a free marker can be placed."
    )

    def _design_has_named_copper(self) -> bool:
        """True iff the board carries at least one piece of copper with
        a real net name - either named at extract time (Altium nets,
        Gerber pours with apertures resolved to a net) or via a user
        :class:`~fypa.project_file.CopperName` rename. Free markers
        anchor to a net, so the SOURCE / SINK overlay buttons stay
        disabled until this holds."""
        md = self.metadata
        if md:
            for rec in md.get("all_copper") or []:
                n = rec.get("net")
                if n and n != "(none)":
                    return True
        if self._project is not None:
            for c in self._project.copper_names:
                if c.name and c.name != "(none)":
                    return True
        return False

    def _sync_marker_buttons(self) -> None:
        """Reflect the armed free-marker role on the viewport source / sink
        buttons' checked state, and gate the buttons on whether the design
        has any named copper to anchor a marker to. A board with no named
        copper has nowhere a free marker can resolve, so the buttons
        disable with an explanatory tooltip; clearing a pending pick that
        gets stranded mid-state."""
        pend = self._editor_pending_marker
        has_named = self._design_has_named_copper()
        for role, attr in (("SOURCE", "_editor_add_source_btn"),
                           ("SINK", "_editor_add_sink_btn")):
            b = getattr(self, attr, None)
            if b is None:
                continue
            if b.isEnabled() != has_named:
                b.setEnabled(has_named)
            b.setToolTip(plain(self._MARKER_TIPS[role] if has_named
                         else self._MARKER_TIP_DISABLED))
            if b.isChecked() != (pend == role and has_named):
                b.setChecked(pend == role and has_named)
        if not has_named and self._editor_pending_marker is not None:
            self._editor_pending_marker = None
        # Badge the viewport cursor with the armed role's triangle so the
        # "next click drops a marker" state is visible at the pointer.
        set_armed = getattr(getattr(self, "_gl_viewer", None),
                            "set_armed_marker", None)
        if set_armed is not None:
            pend = self._editor_pending_marker
            style = self._ROLE_MARKER_STYLE.get(pend) if pend else None
            set_armed(pend, style["color"] if style else None)

    def _on_editor_add_marker(self, role: str) -> None:
        """Arm 'drop a free <role> marker on the next viewport click'.
        Clicking the same button again disarms it."""
        if not self._design_has_named_copper():
            # Defensive - the button is disabled in this state, but a
            # programmatic call still shouldn't arm a placement that
            # can't succeed.
            self._editor_pending_marker = None
            self._sync_marker_buttons()
            return
        self._editor_pending_marker = (
            None if self._editor_pending_marker == role else role
        )
        self._sync_marker_buttons()
        if self._editor_pending_marker:
            self.statusBar().showMessage(
                f"Click copper to drop a free {role.lower()}.", 4000)
        else:
            self.statusBar().clearMessage()

    def _set_solve_stale(self, stale: bool) -> None:
        """Force-flag the displayed solve as stale (used at viewer load
        when the loaded solve pre-dates the project's editor directives).
        Editor / settings dirty flags can independently extend
        staleness - see :meth:`_refresh_solve_stale_overlay`."""
        self._initial_solve_stale = bool(stale)
        self._refresh_solve_stale_overlay()

    def _mark_awaiting_first_solve(self) -> None:
        """Stub loaded with design info but no FEM run yet - Run is on."""
        self._awaiting_first_solve = True
        self._set_solve_stale(True)

    def _refresh_solve_stale_overlay(self) -> None:
        """Recompute ``_solve_stale`` and refresh the Run button, the
        adaptive-gain box and the tab strip's results state."""
        self._solve_stale = (bool(self._project_dirty)
                             or bool(self._settings_dirty)
                             or bool(self._initial_solve_stale))
        canvas = getattr(self, "_canvas", None)
        if canvas:
            canvas.place()
            if not canvas.results.isHidden():
                canvas.results.describe()
        has_smps = _viewer_has_adaptive_smps(
            getattr(self, "metadata", None),
            getattr(self, "_loaded_project", None),
        )
        self._has_adaptive_smps = has_smps
        ag_chk = getattr(self, "_adaptive_gain_check", None)
        if ag_chk is not None:
            # Lives in Properties > Analysis > Model (always visible there);
            # only its enabled state tracks SMPS eligibility.
            ag_chk.setEnabled(has_smps)
            if not has_smps:
                ag_chk.setToolTip(
                    "Requires a REGULATOR with PDN_REGULATOR_TYPE=SMPS and "
                    "no PDN_GAIN (auto-gain). LDO regulators and manual "
                    "PDN_GAIN are not iterated."
                )
            else:
                ag_chk.setToolTip(
                    "When checked, re-solve iterates SMPS regulator gain "
                    "using the solved input voltage (includes SERIES and "
                    "copper IR drop). LDO regulators are unaffected."
                )
        self._refresh_solve_button()
        # The panel's "Nothing to solve" entries follow the same checks.
        issues = getattr(self, "_refresh_design_issues", None)
        if issues is not None:
            issues()
        self._position_editor_overlays()
        refresh_strip = getattr(self, "_refresh_tab_strip_state", None)
        if refresh_strip is not None:
            refresh_strip()

    # --- the Run button -----------------------------------------------------
    #
    # One button for the whole window, pinned at the right-hand end of the
    # tab row so it is in the same place on every tab. Always there and
    # always called Run, as FYTA's (fypa.viewer.solve_button): on when
    # there is something to solve; grey while the result is up to date, or
    # while the window's checks find nothing to solve - a plain click then
    # says why, a Ctrl+click solves anyway; off only when the window has no
    # design to solve from.

    def _build_solve_button(self):
        from PySide6.QtCore import Qt
        from fypa.viewer.solve_button import SolveButton

        btn = SolveButton()
        # The window's hotkeys keep the keyboard; Run is a click (or F5).
        btn.setFocusPolicy(Qt.NoFocus)
        btn.solveRequested.connect(
            lambda forced: self._on_solve_requested(forced=forced))
        btn.blockedClicked.connect(self._on_run_blocked_clicked)
        self._solve_btn = btn
        return btn

    _FORCE_RUN_HINT = "Ctrl+click Run to run the solver anyway."

    def _solve_button_state(self) -> tuple[bool, bool, bool, str]:
        """``(enabled, up_to_date, blocked, tooltip)`` for the Run button.
        *blocked*: grey because the window's checks find nothing to solve;
        a Ctrl+click still solves."""
        if not self._has_design_to_solve():
            return False, False, False, (
                "This result isn't linked to a design, so there is nothing "
                "to solve it from.")
        if getattr(self, "_whatif_selected_id", None):
            return (not getattr(self, "_whatif_running_id", None), False, False,
                    "Run the selected scenario, solving the base first if needed (F5)")
        errs = getattr(self, "_sources_sinks_errors", list)()
        if errs:
            more = f" (and {len(errs) - 1} more)" if len(errs) > 1 else ""
            return True, False, True, (
                f"Fix the Sources & Sinks rows with errors first: "
                f"{errs[0][1]}{more}\n\n{self._FORCE_RUN_HINT} Rows with "
                "errors are left out.")
        enabled = bool(self._resolve_button_enabled())
        solveable = self._has_solveable_directives()
        if enabled and not solveable:
            tip = ("Rebuild the design with the Bridges-tab changes "
                   "(nothing to solve yet: the design needs a SOURCE "
                   "and a SINK on the same rail)")
        elif enabled and self._awaiting_first_solve:
            tip = "Run the solver on the loaded design"
        elif enabled:
            tip = ("Run the solver again with the current setup and "
                   "settings")
        elif not solveable:
            return True, False, True, self._nothing_to_solve_text()
        else:
            return True, True, False, (
                "The result is up to date: nothing has changed since this "
                "solve, so another would give the same answer. Ctrl+click "
                "to solve again anyway.")
        return True, False, False, tip + " (F5)"

    def _nothing_to_solve_text(self, *, limit: int = 6) -> str:
        """Plain text: nothing can be solved yet, the reasons, and the
        Ctrl+click way round."""
        reasons = list(getattr(self, "_run_blockers", list)() or [])
        if not reasons:
            return f"{self._NOTHING_TO_SOLVE_TIP}\n\n{self._FORCE_RUN_HINT}"
        lines = ["Nothing can be solved yet:"]
        lines += [f"• {r}" for r in reasons[:limit]]
        if len(reasons) > limit:
            lines.append(f"… and {len(reasons) - limit} more")
        return "\n".join(lines) + f"\n\n{self._FORCE_RUN_HINT}"

    def _on_run_blocked_clicked(self) -> None:
        """A plain click on a grey Run that has nothing to solve: say why,
        rather than doing nothing."""
        try:
            _enabled, _fresh, blocked, tip = self._solve_button_state()
        except Exception:  # noqa: BLE001 - a window without editor state
            return
        if blocked:
            self.statusBar().notify(tip, 20000)

    def _refresh_solve_button(self) -> None:
        btn = getattr(self, "_solve_btn", None)
        if btn is None:
            return
        try:
            enabled, up_to_date, blocked, tip = self._solve_button_state()
        except Exception:  # noqa: BLE001 - a window without editor state
            enabled, up_to_date, blocked, tip = False, False, False, ""
        from fypa.viewer.prefs import load_run_ask_loads
        scenario = bool(getattr(self, "_whatif_selected_id", None))
        title = "Run Scenario" if scenario else "Run"
        if btn.text() != title:
            btn.setText(title)
            btn.setFixedWidth(round(btn.sizeHint().width() * (1.12 if scenario else 1.5)))
        choose = not scenario and bool(load_run_ask_loads())
        btn.choose_on_click = choose
        if choose and enabled and not blocked:
            tip += ("\nOpens the Run chooser first: which loads to solve, "
                    "and which get Copper ROI.")
        btn.setEnabled(enabled)
        btn.set_up_to_date(up_to_date)
        btn.set_blocked(blocked)
        btn.setToolTip(plain(tip))
        # As FYTA's Analysis > Run: File > Run and F5 are off while the
        # result is up to date or there is nothing to solve (the button's
        # Ctrl+click still solves) - unless the Run chooser is on, where
        # another choice of loads is a new solve.
        act = getattr(self, "_act_solve", None)
        if act is not None:
            act.setText("R&un Scenario" if scenario else "R&un")
            act.setEnabled(enabled and not blocked
                           and (not up_to_date or choose))

    def _on_solve_requested(self, forced: bool = False, *,
                            design_wait: bool = True) -> None:
        """The Run button, File > Run and F5. *forced*: a Ctrl+click on
        the button while it is grey (up to date, or nothing to solve).

        A window opened from a saved result has no design in memory, so its
        checks can't run: Run first waits for the design to load (in the
        background, on a progress toast) and then comes back here, so the
        checks below see the real design. *design_wait* False is that
        second call."""
        if design_wait and self._run_waits_for_design(forced):
            return
        if getattr(self, "_whatif_selected_id", None):
            self._on_whatif_run()
            return
        # The Topology part sidebar shows the result being replaced.
        if (self.tabs.currentIndex() == getattr(self, "_topology_tab_index", -1)
                and hasattr(self, "_topology_close_sidebar")):
            self._topology_close_sidebar()
        chosen = self._ask_run_choice()
        if chosen is False:
            return                         # Cancel in the chooser
        if chosen == "changed":
            forced = True                  # a new choice is a new solve
        elif (chosen == "same" and not forced
              and getattr(getattr(self, "_solve_btn", None), "up_to_date",
                          False)):
            try:
                self.statusBar().showMessage(
                    "The result is up to date for these loads. Ctrl+click "
                    "Run to solve again anyway.", 8000)
            except RuntimeError:
                pass
            return
        if forced:
            if chosen != "changed":
                logging.getLogger(__name__).info(
                    "Run: Ctrl+click, solving again though nothing has "
                    "changed")
            self._on_resolve_clicked(force=True)
        else:
            self._on_resolve_clicked()

    def _ask_run_choice(self):
        """The Run chooser, while Settings has it on and the design has
        loads to choose from. Returns False on Cancel, ``"changed"`` /
        ``"same"`` against the choice the shown result was solved with, or
        None when no chooser was shown."""
        from fypa.viewer import prefs
        if not prefs.load_run_ask_loads():
            return None
        from fypa.viewer import run_chooser as RC
        try:
            setup = RC.power_setup(self)
        except Exception:  # noqa: BLE001 - never block Run on the list
            logging.getLogger(__name__).debug(
                "Run chooser: no load list", exc_info=True)
            setup = RC.PowerSetup()
        if not setup.loads:
            return None
        design = str((self.metadata or {}).get("prjpcb_path") or "")
        prev = getattr(self, "_run_choice", None)
        if prev is None or prev.design != design:
            prev = RC.RunChoice(design)
        answer = RC.ask_run_choice(self, setup, prev,
                                   prefs.load_sensitivity_enabled())
        if answer is None:
            return False
        choice, dont_ask = answer
        self._run_choice = choice
        if dont_ask:
            prefs.save_run_ask_loads(False)
            box = getattr(self, "_settings_run_ask_check", None)
            if box is not None:
                from PySide6.QtCore import QSignalBlocker
                with QSignalBlocker(box):
                    box.setChecked(False)
            self._refresh_solve_button()
        want = RC.wanted_choice(choice, prefs.load_sensitivity_enabled(),
                                prefs.load_sensitivity_per_rail())
        if want == RC.solved_choice(self.metadata):
            return "same"
        logging.getLogger(__name__).info(
            "Run: %d load(s) left out, %d regulator(s) lumped, %d without "
            "Copper ROI - a new choice, so solving", len(choice.loads_off),
            len(choice.lumped), len(choice.sensitivity_off))
        return "changed"

    def _mark_project_dirty(self) -> None:
        """Record that an editor edit happened: the project file is now
        out of date and a re-solve is needed."""
        self._project_dirty = True
        self._refresh_solve_stale_overlay()
        self._invalidate_topology()
        ss = getattr(self, "_invalidate_sources_sinks", None)
        if ss is not None:
            ss()
        # Keep the setup saved beside the design (fypa.setup_sidecar).
        from fypa.viewer.setup_restore import schedule_setup_save
        schedule_setup_save(self)

    def _mark_project_names_dirty(self) -> None:
        """Record a project change that needs saving but leaves the solve
        valid - e.g. auto-minted names for no-net copper, which no
        directive uses yet. Unlike :meth:`_mark_project_dirty` it doesn't
        enable Solve; a later edit that puts a directive on that copper
        marks the project dirty itself."""
        self._display_dirty = True
        self._invalidate_topology()
        ss = getattr(self, "_invalidate_sources_sinks", None)
        if ss is not None:
            ss()
        from fypa.viewer.setup_restore import schedule_setup_save
        schedule_setup_save(self)

    def _invalidate_topology(self) -> None:
        """Refresh the Topology tab now if it's showing, else on next visit."""
        if getattr(self, "_topology_view", None) is not None:
            tab_idx = getattr(self, "_topology_tab_index", -1)
            if self.tabs.currentIndex() == tab_idx:
                self._schedule_topology_refresh()
            else:
                self._topology_populated = False
