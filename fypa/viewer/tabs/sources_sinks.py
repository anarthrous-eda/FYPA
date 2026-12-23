"""The Sources & Sinks tab: every source, regulator and sink as a table.

One of four ways to set up the PDN - beside the Board's editor mode (the
physical layout), the Topology tab (the electrical diagram) and Auto setup
(a one-off proposal, still a pop-up). This one has no picture: a table per
kind with a form for the selected row (:mod:`fypa.viewer.sources_sinks_page`).

* **Live.** No Apply or Cancel: each committed change (a field left, a pick,
  Add, Duplicate, Remove, Override) is written into
  ``project.editor_directives`` at once and refreshed everywhere as a
  Topology edit is (:meth:`_topology_directives_changed`).
* **Rows with errors stay**, marked in the table and listed in the Design
  issues panel, and Solve waits until they are fixed. The tab's own name
  stays plain "Sources & Sinks".
* **Undo / Redo** (buttons, Ctrl+Z / Ctrl+Y) step back through this tab's own
  changes, and the rows added from the Topology tab's add panel
  (:meth:`_ss_add_row`). Any other edit made elsewhere (Board, the Topology
  part form, Auto setup, opening a project) starts a fresh history, since
  stepping back over it would undo that edit too.
* **In step with the rest.** Edits made elsewhere refresh the rows the next
  time the tab is shown, or straight away when it is.
"""
from __future__ import annotations

import logging

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (
    QApplication,
    QLabel,
    QMessageBox,
    QPushButton,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from fypa.viewer.theme import _T
from fypa.viewer.plain_text import plain
from fypa.viewer.widgets import _esc

log = logging.getLogger(__name__)

# How many of the tab's changes Undo can step back through.
_UNDO_DEPTH = 100

# Design issues panel kind for a row with an error (DesignIssue.ref holds
# the row's directive id).
SETUP_ROW_ERROR = "setup-row-error"


def _dicts(directives) -> list[dict]:
    return [d.to_dict() for d in directives or ()]


def _owned(d) -> bool:
    """Rows the tab owns: component-bound sources, regulators and sinks, and
    the listed free markers. Series elements are the Bridges tab's."""
    from fypa.autosetup import manual as M
    from fypa.viewer.sources_sinks_page import OWNED_ROLES

    return ((d.kind == "component" and d.role in OWNED_ROLES)
            or M.is_listed_free_marker(d))


def merge_owned(existing: list, edited: list) -> list:
    """``existing`` (the project's directives) with the tab's rows swapped
    in. Rows the tab doesn't own are kept as they are; edited rows stay where
    they were (so an untouched setup compares equal), removed ones drop out
    and new ones go at the end."""
    by_id = {d.id: d for d in edited}
    merged = []
    for d in existing:
        if not _owned(d):
            merged.append(d)
        elif d.id in by_id:
            merged.append(by_id.pop(d.id))
    return merged + list(by_id.values())


def quick_row_errors(directives) -> list[tuple[str, str]]:
    """``(directive id, message)`` for the tab's rows that are plainly
    incomplete - no net, no part, no value - judged without the design.
    Stands in for the full check (which needs the parts and pins) until the
    tab has been opened, e.g. for a project saved with a half-filled row."""
    out: list[tuple[str, str]] = []
    for d in directives or ():
        if not _owned(d):
            continue
        name = d.designator or (d.name if d.kind == "free" else "") or "new entry"
        if not d.p_net:
            out.append((d.id, f"{name}: pick a net"))
        elif d.kind == "component" and not d.designator:
            out.append((d.id, f"{name}: pick the part"))
        elif d.role in ("SOURCE", "REGULATOR") and not d.voltage:
            out.append((d.id, f"{name}: enter the output voltage"))
        elif d.role == "SINK" and not (d.current and d.current > 0):
            out.append((d.id, f"{name}: enter the current"))
        elif d.role == "REGULATOR" and not d.in_p_net:
            out.append((d.id, f"{name}: pick the input net"))
    return out


class _SourcesSinksTabMixin:
    """The Sources & Sinks tab (see the module docstring)."""

    # --- building -------------------------------------------------------------

    def _build_sources_sinks_tab(self) -> QWidget:
        widget = QWidget(self.tabs)
        outer = QVBoxLayout(widget)
        outer.setContentsMargins(8, 8, 8, 8)
        stack = QStackedWidget(widget)
        host = QWidget()
        host_lay = QVBoxLayout(host)
        host_lay.setContentsMargins(0, 0, 0, 0)
        stack.addWidget(host)
        # Shown instead of the table when there are no parts and pins to
        # list: a Gerber import, a design not loaded into this window yet.
        ph = QWidget()
        ph_lay = QVBoxLayout(ph)
        ph_lay.addStretch(1)
        label = QLabel("")
        label.setWordWrap(True)
        label.setAlignment(Qt.AlignCenter)
        label.setStyleSheet(f"QLabel {{ color: {_T()['fg_muted']}; }}")
        ph_lay.addWidget(label)
        btn = QPushButton("")
        btn.clicked.connect(self._ss_placeholder_action)
        ph_lay.addWidget(btn, 0, Qt.AlignHCenter)
        ph_lay.addStretch(2)
        stack.addWidget(ph)
        outer.addWidget(stack)
        self._ss_stack = stack
        self._ss_host = host
        self._ss_placeholder_label = label
        self._ss_placeholder_btn = btn
        self._ss_page = None
        self._ss_page_base = None
        return widget

    def _ss_init_state(self) -> None:
        """Per-window state that outlives a rebuild of the tab's widgets."""
        if getattr(self, "_ss_state_ready", False):
            return
        self._ss_state_ready = True
        self._ss_synced: list[dict] | None = None   # project rows last shown
        self._ss_undo: list[list[dict]] = []
        self._ss_redo: list[list[dict]] = []
        self._ss_applying = False
        self._ss_base: tuple | None = None          # (key, view, result)
        self._ss_view_cache: tuple | None = None    # (key, series, view)
        self._ss_validated: tuple | None = None     # (rows, [(id, msg)])

    # --- the design view ------------------------------------------------------

    def _ss_placeholder_state(self) -> tuple[str, str, str] | None:
        """``(text, button, action)`` when the tab can't list parts, else
        ``None``. ``action``: "board", "load" or "" (no button)."""
        md = getattr(self, "metadata", None) or {}
        if getattr(self, "_autosetup_last", None) is not None:
            return None
        if md.get("source_kind") == "gerber":
            return ("This design was imported from Gerber files, which carry "
                    "no schematic, so there are no parts and pins to list here. "
                    "Place sources and sinks on the Board instead: switch on "
                    "Edit, then click copper to drop a marker.",
                    "Go to the Board", "board")
        loaded = self._design_in_memory()
        if loaded is None:
            return ("The design's parts and pins aren't loaded in this window "
                    "yet (it was opened from a saved result).",
                    "Load parts and pins", "load")
        if getattr(loaded.extracted, "compiled_netlist", None) is None:
            return ("This design has no schematic netlist, so there are no "
                    "parts and pins to list here. Place sources and sinks on "
                    "the Board instead: switch on Edit, then click copper to "
                    "drop a marker.", "Go to the Board", "board")
        return None

    def _ss_placeholder_action(self) -> None:
        state = self._ss_placeholder_state()
        if state is None:
            self._sync_sources_sinks()
        elif state[2] == "board":
            self.tabs.setCurrentIndex(self._heatmap_tab_index)
        elif state[2] == "load":
            self._sync_sources_sinks(fetch=True)

    def _ss_base_view(self, *, fetch: bool = False, title: str = "Sources & Sinks"):
        """``(view, result)``: the design view (the last auto-setup run's, or
        a quick one without the power-port scan) and the classifier's
        suggestions for it (built on first use). ``None`` when there are no
        parts to list; with ``fetch`` a design not in memory is loaded first,
        telling the user (in a box titled ``title``) if that fails."""
        self._ss_init_state()
        last = getattr(self, "_autosetup_last", None)
        if last is not None:
            key = ("auto", id(last))
            if self._ss_base is None or self._ss_base[0] != key:
                self._ss_base = (key, last[1], last[0])
            return self._ss_base[1], self._ss_base[2]
        if self._ss_placeholder_state() is not None:
            if not fetch:
                return None
            if self._topology_loaded_for_setup(title) is None:
                return None
        loaded = self._design_in_memory()
        if loaded is None:
            return None
        key = ("loaded", id(loaded))
        if self._ss_base is None or self._ss_base[0] != key:
            from fypa.autosetup import build_design_view

            project = self._ensure_project()
            view = build_design_view(loaded, editor_directives=project.editor_directives,
                                     scan_schdocs=False)
            self._ss_base = (key, view, None)
        return self._ss_base[1], self._ss_base[2]

    def _ss_suggestions(self):
        """The classifier's picks for the base view (click-to-add presets)."""
        if self._ss_base is None:
            return None
        key, view, result = self._ss_base
        if result is None:
            from fypa.autosetup import suggest

            result = suggest(view)
            self._ss_base = (key, view, result)
        return result

    def _ss_view(self, *, fetch: bool = False, title: str = "Sources & Sinks"):
        """The view the rows are checked against (:func:`tab_view`), cached
        until the design or the project's series elements change."""
        base = self._ss_base_view(fetch=fetch, title=title)
        if base is None:
            return None
        from fypa.viewer.sources_sinks_page import tab_view

        project = self._ensure_project()
        series = tuple(sorted((d.p_net.upper(), d.n_net.upper())
                              for d in project.editor_directives
                              if d.role == "SERIES" and d.p_net and d.n_net))
        key = self._ss_base[0]
        cache = self._ss_view_cache
        if cache is None or cache[0] != key or cache[1] != series:
            self._ss_view_cache = (key, series, tab_view(base[0], project.editor_directives))
        return self._ss_view_cache[2]

    # --- showing the rows -----------------------------------------------------

    def _ss_alive(self, widget) -> bool:
        from fypa.viewer.widgets import _qt_widget_alive

        return widget is not None and _qt_widget_alive(widget)

    def _sources_sinks_tab_is_current(self) -> bool:
        idx = getattr(self, "_sources_sinks_tab_index", -1)
        tabs = getattr(self, "tabs", None)
        return tabs is not None and idx >= 0 and tabs.currentIndex() == idx

    def _sync_sources_sinks(self, *, fetch: bool = False,
                            select_id: str | None = None) -> None:
        """Show the project's rows: build the page on first use (or for a
        different design), refresh it when the project changed elsewhere."""
        self._ss_init_state()
        stack = getattr(self, "_ss_stack", None)
        if not self._ss_alive(stack):
            return
        view = self._ss_view(fetch=fetch)
        if view is None:
            state = self._ss_placeholder_state() or (
                "There are no parts and pins to list for this design.", "", "")
            self._ss_placeholder_label.setText(plain(state[0]))
            self._ss_placeholder_btn.setText(state[1])
            self._ss_placeholder_btn.setVisible(bool(state[1]))
            stack.setCurrentIndex(1)
            return
        # Building the tables takes a fraction of a second even for ~600 rows,
        # but that is still a beat of blocked GUI on a big board: show the
        # busy cursor, as the Nodes and Vias tabs do. (Loading a design that
        # isn't in memory has its own busy dialog, in _ss_view.)
        QApplication.setOverrideCursor(Qt.WaitCursor)
        try:
            self._ss_show_rows(view, select_id)
        finally:
            QApplication.restoreOverrideCursor()

    def _ss_show_rows(self, view, select_id: str | None) -> None:
        """The table half of :meth:`_sync_sources_sinks`, for ``view``."""
        from fypa.viewer.sources_sinks_page import (
            SourcesSinksPage,
            entries_from_directives,
        )

        stack = self._ss_stack
        project = self._ensure_project()
        rows = _dicts(project.editor_directives)
        if self._ss_synced is not None and rows != self._ss_synced:
            # Changed elsewhere: stepping back over it would undo it too.
            self._ss_undo.clear()
            self._ss_redo.clear()
        page = self._ss_page
        base_key = self._ss_base[0]
        if not self._ss_alive(page) or self._ss_page_base != base_key:
            if self._ss_alive(page):
                page.setParent(None)
                page.deleteLater()
            entries = entries_from_directives(project.editor_directives,
                                              self.metadata, view)
            page = SourcesSinksPage(view, entries)
            page.edited.connect(self._ss_on_edited)
            page.locate.connect(self._ss_show_marker_on_board)
            page.undo_requested.connect(self._sources_sinks_undo)
            page.redo_requested.connect(lambda: self._sources_sinks_undo(redo=True))
            self._ss_host.layout().addWidget(page)
            self._ss_page = page
            self._ss_page_base = base_key
        else:
            page.set_view(view)
            if rows != self._ss_synced:
                page.set_entries(entries_from_directives(
                    project.editor_directives, self.metadata, view))
            else:
                page.revalidate()
        self._ss_synced = rows
        if select_id:
            page.select(select_id)
        stack.setCurrentIndex(0)
        self._ss_after_validate(page.last_issues)

    def _invalidate_sources_sinks(self) -> None:
        """The project changed: refresh the tab now if it's showing (after
        the change has finished), else the next time it is opened."""
        if getattr(self, "_ss_applying", False):
            return
        if self._sources_sinks_tab_is_current():
            QTimer.singleShot(0, self._sync_sources_sinks)

    # --- edits ------------------------------------------------------------------

    def _ss_on_edited(self) -> None:
        """A committed change on the page: write the rows into the project."""
        from fypa.autosetup import manual as M
        from fypa.project_file import ensure_marker_names

        page = self._ss_page
        if not self._ss_alive(page):
            return
        project = self._ensure_project()
        before = (self._ss_synced if self._ss_synced is not None
                  else _dicts(project.editor_directives))
        rows = [M.duplicate_keep_id(d) for d in page.result_directives()]
        project.editor_directives = merge_owned(project.editor_directives, rows)
        ensure_marker_names(project.editor_directives)   # names left blank
        after = _dicts(project.editor_directives)
        self._ss_synced = after
        if after != before:
            self._ss_undo.append(before)
            del self._ss_undo[:-_UNDO_DEPTH]
            self._ss_redo.clear()
            self._ss_project_changed()
        self._ss_after_validate(page.last_issues)

    def _ss_project_changed(self) -> None:
        """Refresh everything that shows the setup, as a Topology edit does,
        without bouncing the change back into the tab."""
        self._ss_applying = True
        try:
            self._topology_directives_changed()
        finally:
            self._ss_applying = False

    def _sources_sinks_undo(self, *, redo: bool = False) -> None:
        """Step back (or forward) through the tab's own changes."""
        self._ss_init_state()
        src, dst = ((self._ss_redo, self._ss_undo) if redo
                    else (self._ss_undo, self._ss_redo))
        if not src:
            return
        from fypa.project_file import EditorDirective
        from fypa.viewer.sources_sinks_page import entries_from_directives

        project = self._ensure_project()
        dst.append(_dicts(project.editor_directives))
        snap = src.pop()
        project.editor_directives = [EditorDirective.from_dict(x) for x in snap]
        self._ss_synced = snap
        self._ss_project_changed()
        page = self._ss_page
        view = self._ss_view()
        if self._ss_alive(page) and view is not None:
            page.set_entries(entries_from_directives(
                project.editor_directives, self.metadata, view))
            self._ss_after_validate(page.last_issues)
        self.statusBar().showMessage(
            "Redid the last Sources & Sinks change." if redo
            else "Undid the last Sources & Sinks change.", 4000)

    def _ss_after_validate(self, issues) -> None:
        """Record the page's errors for Solve and the issues panel."""
        self._ss_init_state()
        project = getattr(self, "_project", None)
        errs = [(i.entry_id, i.text) for i in issues or () if i.level == "error"]
        # Only FYPA rows hold Solve up; a schematic row is checked by the
        # loader as before.
        owned = {d.id for d in (project.editor_directives if project else ())}
        errs = [e for e in errs if e[0] in owned]
        self._ss_validated = (_dicts(project.editor_directives) if project else [], errs)
        page = self._ss_page
        if self._ss_alive(page):
            page.set_undo_state(bool(self._ss_undo), bool(self._ss_redo))
        refresh = getattr(self, "_refresh_design_issues", None)
        if refresh is not None:
            refresh()
        solve = getattr(self, "_refresh_solve_button", None)
        if solve is not None:
            solve()

    # --- errors: Solve, the issues panel, the tab title ---------------------

    def _sources_sinks_errors(self) -> list[tuple[str, str]]:
        """``(directive id, message)`` for every FYPA row with an error: the
        full check when the tab has checked the current rows, else the
        quick check (:func:`quick_row_errors`)."""
        project = getattr(self, "_project", None)
        if project is None:
            return []
        validated = getattr(self, "_ss_validated", None)
        if validated is not None and validated[0] == _dicts(project.editor_directives):
            return list(validated[1])
        return quick_row_errors(project.editor_directives)

    def _sources_sinks_design_issues(self) -> list:
        from fypa.design_issues import ERROR, DesignIssue

        project = getattr(self, "_project", None)
        if project is None:
            return []
        by_id = {d.id: d for d in project.editor_directives}
        out = []
        for eid, msg in self._sources_sinks_errors():
            d = by_id.get(eid)
            des = (d.designator,) if d is not None and d.designator else ()
            out.append(DesignIssue(
                ERROR, SETUP_ROW_ERROR, "Sources & Sinks row incomplete",
                f"{msg} - fix it on the Sources & Sinks tab; Solve waits "
                "until then.", designators=des, ref=eid))
        return out

    def _sources_sinks_solve_refusal(self) -> bool:
        """Solve was asked for with rows that have errors: say which, offer
        to open the tab. True when it refused."""
        errs = self._sources_sinks_errors()
        if not errs:
            return False
        shown = "<br>".join(f"✖ {_esc(m)}" for _i, m in errs[:6])
        if len(errs) > 6:
            shown += f"<br>… and {len(errs) - 6} more"
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Information)
        box.setWindowTitle("Fix the setup first")
        box.setTextFormat(Qt.RichText)
        box.setText("Some rows on the <b>Sources &amp; Sinks</b> tab have "
                    f"errors, so there is nothing safe to solve yet:<br><br>{shown}")
        go = box.addButton("Open Sources && Sinks", QMessageBox.AcceptRole)
        box.addButton(QMessageBox.Close)
        box.exec()
        if box.clickedButton() is go:
            self._open_sources_sinks(select_id=errs[0][0])
        return True

    # --- ways in ----------------------------------------------------------------

    def _open_sources_sinks(self, *, preset=None, select_id: str | None = None,
                            part: str | None = None, role: str | None = None) -> None:
        """Open the tab - the setup chooser, Auto setup's "Review them", an
        issue, Solve's refusal, the Topology sidebar's "Show on Sources &
        Sinks". With ``preset`` (an unsaved new row, from the Topology tab's
        add panel) add it as a new row, as the tab's own Add would; with
        ``part`` show that part's row (its ``role`` one first)."""
        idx = getattr(self, "_sources_sinks_tab_index", -1)
        if idx < 0:
            return
        if self.tabs.currentIndex() != idx:
            self.tabs.setCurrentIndex(idx)    # syncs without loading
        self._sync_sources_sinks(fetch=True, select_id=select_id)
        page = self._ss_page
        if not self._ss_alive(page):
            return
        if preset is not None:
            page.add_preset(preset)
        elif part and not (select_id and page.current_id() == select_id):
            # No row for that directive (one of the part's series ones):
            # the part's row in ``role``.
            page.select_part(part, role)

    def _ss_new_row(self, net: str, role: str, *, title: str = "Sources & Sinks"):
        """``(view, entries, directive)`` for a new ``role`` row on ``net``
        (SOURCE, REGULATOR - its output - or SINK; the Topology tab's
        click-to-add): the project's rows to check it against and the new
        directive, prefilled from the auto-setup classifier's pick when it is
        confident. ``None`` when there are no parts to list, after telling
        the user why (in a box titled ``title``)."""
        view = self._ss_view(fetch=True, title=title)
        if view is None:
            return None
        from fypa.autosetup import candidates_for_net
        from fypa.autosetup import manual as M
        from fypa.viewer.sources_sinks_page import entries_from_directives

        base, result = self._ss_base[1], self._ss_suggestions()
        cands = candidates_for_net(base, result, net, role)
        drawn: set[str] = set()
        if role == "SINK":
            # A new load on a rail is a *different* part: never preset
            # one already drawn on it (the existing sink, its source…).
            drawn = self._topology_parts_on_net(net)
            cands = [c for c in cands if c.designator.upper() not in drawn]
        pick = cands[0] if cands and cands[0].confidence >= 0.5 else None
        project = self._ensure_project()
        entries = entries_from_directives(project.editor_directives, self.metadata, view)
        return view, entries, M.preset(base, net, role, pick, taken=drawn)

    def _ss_add_row(self, directive) -> None:
        """Add one new row made outside the tab (the Topology add panel) to
        the project, as one step of the tab's Undo history."""
        self._ss_init_state()
        project = self._ensure_project()
        before = _dicts(project.editor_directives)
        if self._ss_synced is not None and before != self._ss_synced:
            # Changed elsewhere since the tab last showed it: stepping back
            # over that would undo it too.
            self._ss_undo.clear()
            self._ss_redo.clear()
        project.upsert_directive(directive)
        after = _dicts(project.editor_directives)
        self._ss_undo.append(before)
        del self._ss_undo[:-_UNDO_DEPTH]
        self._ss_redo.clear()
        self._ss_synced = after
        self._ss_project_changed()
        view = self._ss_view()
        if view is None:
            return
        from fypa.autosetup import manual as M
        from fypa.viewer.sources_sinks_page import entries_from_directives

        entries = entries_from_directives(project.editor_directives, self.metadata, view)
        page = self._ss_page
        if self._ss_alive(page):
            page.set_view(view)
            page.set_entries(entries)
            self._ss_after_validate(page.last_issues)
        else:
            # The full check for Solve and the issues panel, as the tab
            # would make it, so the other rows' errors stay listed.
            self._ss_after_validate(M.validate(entries, view))

    def _ss_show_marker_on_board(self, directive_id: str) -> None:
        """The form's "Show on Board": the Board in editor mode, zoomed to the
        free marker with it selected, ready to move or re-net."""
        project = self._ensure_project()
        d = project.directive_by_id(directive_id)
        if d is None or d.anchor_xy is None:
            return
        self._jump_to_xy(float(d.anchor_xy[0]), float(d.anchor_xy[1]),
                         [d.layer_id] if d.layer_id is not None else [])
        toggle = getattr(self, "_editor_toggle_btn", None)
        if toggle is not None and not toggle.isChecked():
            toggle.setChecked(True)
        if getattr(self, "_editor_mode", False):
            self._select_free_marker(d)
        else:
            # A big board indexes its copper first, behind a busy dialog.
            self.statusBar().showMessage(
                "Click the marker to select it once editor mode is on.", 8000)


__all__ = ["SETUP_ROW_ERROR", "merge_owned", "quick_row_errors"]
