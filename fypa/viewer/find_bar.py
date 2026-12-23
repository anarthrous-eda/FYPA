"""Find (Ctrl+F): a bar over the board view that finds a part by its
designator or its part number, or a pad by its part and pad name.

A part hit is the same as a click on the part. In editor mode it is
:meth:`_select_component`, as a click: the part becomes the selection, the
copper on its nets is highlighted and its form opens (a part on a side whose
Components overlay is hidden is selected too, and a note says why it can't
be seen). Out of editor mode a click on a part picks the copper under it, so
Find marks the part instead with the yellow jump ring, as the Issues panel's
jump to a part does, and lets go of any copper selection.

A pad is written as its part, a delimiter and its name: ``U1-1``, the form
the pad records carry, or ``U1.1``. The split is not read from the text
alone (``R63.4`` is a part on a channel design, and ``J1-A`` could be a part
too) but from the board: every ``-`` or ``.`` in the term is tried, and a
split counts only where the left side is a real designator. A pad hit is a
click on the pad (the copper selection and its form, in either mode) plus
the jump ring, as a pad is small; pads of one part that share a name (a
split thermal pad, a connector's shield tabs) are one match, outlined
together. The one option is *Zoom to* (2D only), remembered for the next
launch.

Nothing is selected while typing: Enter goes to the first match and then to
the next, Shift+Enter to the one before (F3 / Shift+F3 from anywhere in the
window), and the bar says which match of how many is shown. Esc closes the
bar and leaves the part selected.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from typing import NamedTuple

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QToolButton,
    QWidget,
)

from fypa.viewer.display import view_rank
from fypa.viewer.plain_text import plain
from fypa.viewer.theme import _T
from fypa.viewer.widgets import _ClickAbsorbingPanel

#: The bar's distance from the board view's top edge.
_TOP = 8

#: What separates a part from its pad name in a term (``U1-1``, ``U1.1``).
#: ``-`` is the one shown.
_PAD_DELIMS = "-."

#: Where a pad ranks among the part ranks of :func:`_rank` (0 to 5): a pad
#: named exactly (or by wildcard) after a part's exact designator, before an
#: exact part number; a pad name begun after a designator begun.
_PAD_EXACT = 0.5
_PAD_START = 2.5


class Hit(NamedTuple):
    """One match: a part, or (with *pad*) one pad name of that part."""

    designator: str
    pad: str | None = None

    @property
    def label(self) -> str:
        """As shown: the designator, or ``U1-1`` for a pad."""
        return self.designator if self.pad is None else f"{self.designator}-{self.pad}"


def _natural(text: str) -> list:
    """A sort key that puts R2 before R10."""
    return [int(t) if t.isdigit() else t for t in re.split(r"(\d+)", text.casefold())]


def _wildcard(term: str) -> re.Pattern:
    """*term* with ``*`` (any run) and ``?`` (any one character) as a pattern."""
    return re.compile("".join(".*" if c == "*" else "." if c == "?" else re.escape(c)
                              for c in term))


def _rank(term: str, des: str, pn: str) -> int | None:
    """How well *term* finds a part (lower is better; None: not at all). The
    designator comes before the part number, a whole match before a start,
    a start before a match inside."""
    if "*" in term or "?" in term:
        pat = _wildcard(term)
        return 0 if pat.fullmatch(des) else 1 if pn and pat.fullmatch(pn) else None
    for rank, hit in enumerate((des == term, pn == term, des.startswith(term),
                                pn.startswith(term), term in des, term in pn)):
        if hit:
            return rank
    return None


def _pad_ranks(term: str, pads_of: dict[str, list[tuple[str, str]]]
               ) -> dict[Hit, float]:
    """The pads *term* finds, with their ranks. *pads_of* maps a casefolded
    designator to its ``(designator, pad name)`` pairs.

    Each ``-`` or ``.`` in *term* is a possible split; it counts where the
    left side is a whole designator (or a wildcard matching some). The pad
    name on the right is matched whole with ``*`` / ``?``, else exactly or
    as a start (``U1-A`` finds A1, A2...; ``U1-`` every pad of U1)."""
    out: dict[Hit, float] = {}
    for i, ch in enumerate(term):
        if ch not in _PAD_DELIMS or i == 0:
            continue
        left, right = term[:i], term[i + 1:]
        if "*" in left or "?" in left:
            pat = _wildcard(left)
            keys = [k for k in pads_of if pat.fullmatch(k)]
        else:
            keys = [left] if left in pads_of else []
        wild = _wildcard(right) if ("*" in right or "?" in right) else None
        for key in keys:
            for des, pad in pads_of[key]:
                p = pad.casefold()
                if wild is not None:
                    rank = _PAD_EXACT if wild.fullmatch(p) else None
                elif p == right:
                    rank = _PAD_EXACT
                elif p.startswith(right):
                    rank = _PAD_START
                else:
                    rank = None
                if rank is not None:
                    hit = Hit(des, pad)
                    out[hit] = min(rank, out.get(hit, rank))
    return out


def find_hits(query: str, parts: Iterable[tuple[str, str]],
              pads: Iterable[tuple[str, str]] = ()) -> list[Hit]:
    """What *query* finds among *parts* (``(designator, part number)``
    pairs) and *pads* (``(designator, pad name)`` pairs), best first and
    then in natural order.

    Letter case is ignored. A plain word finds the designators and part
    numbers that contain it; with ``*`` or ``?`` it has to match the whole of
    one. A word with a ``-`` or ``.`` after a designator also finds that
    part's pads (see :func:`_pad_ranks`). Commas separate several words,
    each finding its own."""
    terms = [t for t in (t.strip().casefold() for t in query.split(",")) if t]
    best: dict[Hit, float] = {}
    for des, pn in parts:
        d, p = des.casefold(), (pn or "").casefold()
        ranks = [r for r in (_rank(t, d, p) for t in terms) if r is not None]
        if ranks:
            best[Hit(des)] = min(ranks)
    pad_terms = [t for t in terms if any(c in t for c in _PAD_DELIMS)]
    if pad_terms:
        pads_of: dict[str, list[tuple[str, str]]] = {}
        for des, pad in dict.fromkeys(pads):
            if des and pad:
                pads_of.setdefault(des.casefold(), []).append((des, pad))
        for t in pad_terms:
            for hit, rank in _pad_ranks(t, pads_of).items():
                best[hit] = min(rank, best.get(hit, rank))
    return sorted(best, key=lambda h: (best[h], _natural(h.label), h.label))


def find_matches(query: str, parts: Iterable[tuple[str, str]]) -> list[str]:
    """The designators of *parts* that *query* finds (:func:`find_hits`
    without pads)."""
    return [h.designator for h in find_hits(query, parts)]


def split_pad_name(full: str, designators: set[str]) -> tuple[str, str] | None:
    """``(designator, pad name)`` of a pad record's ``U1-1`` name, split at
    the ``-`` whose left side is a designator on the board; the longest such
    when several are (pad 1 of part ``J1-A`` over pad ``A-1`` of ``J1``).
    None for a free pad, whose name has no part before it."""
    for i in range(len(full) - 2, 0, -1):
        if full[i] == "-" and full[:i] in designators:
            return full[:i], full[i + 1:]
    return None


def _clear_of_left_buttons(bar, top: int) -> int:
    """The smallest x that keeps *bar* (about to sit at *top*) clear of the
    buttons pinned to the board view's left edge (the editor's column), so
    a narrow view slides the bar right rather than over them."""
    gl = bar.parentWidget()
    left = 0
    bottom = top + bar.sizeHint().height()
    for w in gl.children() if gl is not None else ():
        if w is bar or not isinstance(w, QWidget) or not w.isVisible():
            continue
        g = w.geometry()
        if g.left() < 60 and g.top() < bottom and g.bottom() > top:
            left = max(left, g.right() + 8)
    return left


class _FindEdit(QLineEdit):
    """The bar's field: Enter and Shift+Enter step. (Esc reaches the
    viewer's application-wide key filter first, which closes the bar.)"""

    stepRequested = Signal(int)

    def keyPressEvent(self, ev) -> None:  # noqa: N802 (Qt override)
        if ev.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            back = bool(ev.modifiers() & Qt.KeyboardModifier.ShiftModifier)
            self.stepRequested.emit(-1 if back else 1)
            ev.accept()
        else:
            super().keyPressEvent(ev)


class FindBar(_ClickAbsorbingPanel):
    """The find bar over the board view of *viewer* (a ``PdnViewer``)."""

    def __init__(self, viewer) -> None:
        super().__init__(viewer._gl_viewer, enable_left_edge_resize=False)
        self.viewer = viewer
        self.setObjectName("FindBar")
        #: The match the last step went to (None: none yet for this text).
        self.current: Hit | None = None
        row = QHBoxLayout(self)
        row.setContentsMargins(8, 6, 6, 6)
        row.setSpacing(6)
        self.edit = _FindEdit(self)
        self.edit.setPlaceholderText("Designator, pad (U1-1) or part number")
        self.edit.setClearButtonEnabled(True)
        self.edit.setFixedWidth(250)
        self.edit.setToolTip(
            "Find a part by its designator or part number, or a pad by its part and "
            "name (U1-1 or U1.1).\nEnter: the first match, then the next; Shift+Enter: "
            "the one before.\n* stands for any run of characters and ? for any one "
            "(U1*, U1-*); commas separate several (R1, R5, C3).")
        self.edit.textChanged.connect(self._on_text)
        self.edit.stepRequested.connect(self.step)
        row.addWidget(self.edit)
        self.count = QLabel(self)
        self.count.setMinimumWidth(120)
        row.addWidget(self.count)

        def button(text: str, tip: str, slot) -> QToolButton:
            b = QToolButton(self)
            b.setText(text)
            b.setToolTip(plain(tip))
            b.setAutoRaise(True)
            b.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            b.clicked.connect(slot)
            row.addWidget(b)
            return b

        self.prev_btn = button("▲", "The match before (Shift+Enter, Shift+F3)",
                               lambda: self.step(-1))
        self.next_btn = button("▼", "The next match (Enter, F3)", lambda: self.step(1))
        from fypa.viewer.prefs import load_find_zoom, save_find_zoom
        self.zoom_box = QCheckBox("Zoom to", self)
        self.zoom_box.setChecked(load_find_zoom())
        self.zoom_box.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.zoom_box.toggled.connect(lambda on: save_find_zoom(bool(on)))
        row.addWidget(self.zoom_box)
        self.close_btn = button("✕", "Close (Esc)", self.close_bar)
        self.hide()
        self.sync()
        self._show_count()

    # --- showing --------------------------------------------------------------------

    def open(self) -> None:
        """Show the bar with its text selected, ready to type over."""
        self.sync()
        self.show()
        self.position()
        self.edit.setFocus(Qt.FocusReason.ShortcutFocusReason)
        self.edit.selectAll()
        self._show_count()

    def close_bar(self) -> None:
        """Hide the bar; the part it found stays selected."""
        if self.isVisible():
            self.hide()
            self.viewer._gl_viewer.setFocus(Qt.FocusReason.OtherFocusReason)

    def sync(self) -> None:
        """Zoom to is 2D's: greyed in the 3D view."""
        box = getattr(self.viewer, "view_3d_box", None)
        in_3d = box is not None and box.isChecked()
        self.zoom_box.setEnabled(not in_3d)
        self.zoom_box.setToolTip(
            "Zoom to works in the 2D view only (2)." if in_3d else
            "Frame the part found as well as selecting it. Remembered.")
        self._apply_theme()

    def position(self) -> None:
        """Centred along the top of the board view, left of the right-hand
        panel, under the What-If banner while that shows."""
        gl = self.parentWidget()
        if gl is None or not self.isVisible():
            return
        self.adjustSize()
        width = gl.width() - int(getattr(gl, "_legend_right_inset", 0))
        top = 54 if getattr(self.viewer, "_canvas", None) else _TOP
        banner = getattr(self.viewer, "_whatif_banner", None)
        if banner is not None and banner.isVisible():
            top = banner.y() + banner.height() + 6
        self.move(max(_clear_of_left_buttons(self, top), (width - self.width()) // 2), top)
        self.raise_()

    def _apply_theme(self, error: bool = False) -> None:
        t = _T()
        edge = t["err"] if error else t["border"]
        self.setStyleSheet(
            f"QWidget#FindBar {{ background-color: {t['bg']};"
            f"  border: 1px solid {t['border']}; border-radius: 6px; }}"
            f"QLineEdit {{ background-color: {t['bg_input']}; color: {t['fg']};"
            f"  border: 1px solid {edge}; padding: 2px 4px;"
            f"  selection-background-color: {t['bg_selection']};"
            f"  placeholder-text-color: {t['fg_hint']}; }}"
            f"QLineEdit:focus {{ border: 1px solid {t['err'] if error else t['accent']}; }}"
            f"QLabel, QCheckBox {{ color: {t['fg']}; }}"
            f"QCheckBox:disabled {{ color: {t['fg_dim']}; }}"
            f"QToolButton {{ color: {t['fg']}; border: none; border-radius: 4px;"
            f"  padding: 2px 5px; }}"
            f"QToolButton:hover {{ background-color: {t['bg_hover_strong']}; }}"
            f"QToolButton:disabled {{ color: {t['fg_dim']}; }}")
        self.count.setStyleSheet(f"color: {t['err'] if error else t['fg_muted']};")

    # --- finding --------------------------------------------------------------------

    def matches(self) -> list[Hit]:
        """The parts and pads the text finds now, best first."""
        return find_hits(self.edit.text(), self.viewer.find_candidates(),
                         self.viewer.find_pad_candidates())

    def _on_text(self, _text: str) -> None:
        self.current = None
        self._show_count()

    def _show_count(self) -> None:
        """Say what the text finds, without going to any of it (the parts
        and their numbers are only read once something is typed)."""
        typed = bool(self.edit.text().strip())
        found = self.matches() if typed else []
        if not typed:
            text = ""
        elif not found:
            text = ("No matches" if self.viewer.find_candidates()
                    else "This board has no parts")
        elif self.current in found:
            text = (f"{self.current.label}   "
                    f"{found.index(self.current) + 1} of {len(found)}")
        else:
            text = "1 match" if len(found) == 1 else f"{len(found)} matches"
        self.count.setText(plain(text))
        self.prev_btn.setEnabled(bool(found))
        self.next_btn.setEnabled(bool(found))
        self._apply_theme(error=typed and not found)
        self.position()

    def step(self, direction: int = 1) -> bool:
        """Go to the next match (*direction* -1: the one before), starting at
        the first (the last); True when a part or pad was reached."""
        found = self.matches()
        if not found:
            self._show_count()
            return False
        if self.current in found:
            k = (found.index(self.current) + direction) % len(found)
        else:
            k = 0 if direction > 0 else len(found) - 1
        hit, zoom = found[k], self.zoom_box.isChecked()
        reached = (self.viewer.find_part(hit.designator, zoom=zoom) if hit.pad is None
                   else self.viewer.find_pad(hit.designator, hit.pad, zoom=zoom))
        if not reached:
            return False
        self.current = found[k]
        self._show_count()
        return True


class _FindPartMixin:
    """The viewer's side of Find: what it searches and what a hit does."""

    def _init_find_bar(self) -> None:
        self._find_pn_cache: tuple | None = None
        self._find_pad_cache: tuple | None = None
        self._find_bar = FindBar(self)
        box = getattr(self, "view_3d_box", None)
        if box is not None:
            box.toggled.connect(lambda _on: self._find_bar.sync())

    def _find_available(self) -> bool:
        """Find is the Board tab's, with a design shown."""
        return (bool(self.metadata) and getattr(self, "_find_bar", None) is not None
                and self.tabs.currentIndex() == getattr(self, "_heatmap_tab_index", -1))

    def _open_find_bar(self) -> None:
        """Ctrl+F / View > Find part…: show the bar, ready to type."""
        if self._find_available():
            self._find_bar.open()

    def _find_step(self, direction: int) -> None:
        """F3 / Shift+F3: the next match or the one before; with the bar
        closed, open it."""
        if not self._find_available():
            return
        if self._find_bar.isVisible():
            self._find_bar.step(direction)
        else:
            self._find_bar.open()

    def _position_find_bar(self) -> None:
        bar = getattr(self, "_find_bar", None)
        if bar is not None:
            bar.position()

    def _find_part_numbers(self) -> dict[str, str]:
        """Designator -> part number, read as the Capacitors tab reads it
        (the schematic's parameters, then the board's, by the part-number
        names in Settings); empty for a design without component data."""
        from fypa.viewer.prefs import load_part_number_keys
        extracted = getattr(getattr(self, "_loaded_project", None), "extracted", None)
        keys = tuple(load_part_number_keys())
        cached = self._find_pn_cache
        if cached is not None and cached[0] is extracted and cached[1] == keys:
            return cached[2]
        numbers: dict[str, str] = {}
        if extracted is not None:
            from fypa.caploop.identify import part_number_of
            sch = {sc.designator: sc.parameters
                   for sc in getattr(extracted, "sch_components", ()) or ()}
            for comp in getattr(extracted, "pcb_components", ()) or ():
                pn = part_number_of(
                    sch.get(comp.source_designator) or sch.get(comp.designator),
                    comp.parameters, keys=keys)
                if pn:
                    numbers[comp.designator] = pn
        self._find_pn_cache = (extracted, keys, numbers)
        return numbers

    def find_candidates(self) -> list[tuple[str, str]]:
        """What Find searches: ``(designator, part number)`` of every part
        on the board."""
        numbers = self._find_part_numbers()
        out = []
        for rec in (self.metadata or {}).get("components") or ():
            des = str(rec.get("designator") or "")
            if des:
                out.append((des, numbers.get(des, "")))
        return out

    def find_part(self, designator: str, zoom: bool = True) -> bool:
        """Find's hit: as a click on the part (editor mode), else the jump
        ring on it; with *zoom* framed as well (2D only). False when the
        part is not on the board."""
        comp = self._component_record(designator)
        box = (comp or {}).get("bbox") or []
        if comp is None or len(box) != 4:
            return False
        x0, y0, x1, y1 = (float(v) for v in box)
        if self._editor_mode:
            # As a plain click: a fresh selection, and the ring let go.
            self._highlight_via_xy = None
            self._editor_multi = []
            self._select_component(comp)
            if not self._component_side_visible(comp):
                side = comp.get("side") or "hidden"
                self.statusBar().showMessage(
                    f"{designator} is selected but on the hidden {side} side - turn on "
                    f"the {side}-side Components overlay to see it.", 6000)
        else:
            self._clear_copper_selection()
            self._highlight_via_xy = ((x0 + x1) / 2.0, (y0 + y1) / 2.0)
            self._render()
        if zoom:
            self._find_frame(x0, y0, x1, y1)
        return True

    def _find_frame(self, x0: float, y0: float, x1: float, y1: float) -> None:
        """Zoom to: frame the box with room round it (2D only)."""
        if self.view_3d_box.isChecked():
            return
        margin = max(5.0, 2.0 * max(x1 - x0, y1 - y0))
        self._gl_viewer.fit_to_bounds(x0 - margin, x1 + margin,
                                      y0 - margin, y1 + margin, padding=1.0)

    # --- pads -----------------------------------------------------------------------

    def _find_pad_index(self) -> dict[tuple[str, str], list[dict]]:
        """``(designator, pad name)`` -> the board's pad records of that name
        (several for a split thermal pad or shield tabs). The records name a
        pad ``U1-1``; the split is made against the board's designators (see
        :func:`split_pad_name`), and free pads, with no part, are left out."""
        md = self.metadata or {}
        pads, comps = md.get("pads"), md.get("components")
        cached = self._find_pad_cache
        if cached is not None and cached[0] is pads and cached[1] is comps:
            return cached[2]
        designators = {str(c.get("designator") or "") for c in comps or ()}
        designators.discard("")
        index: dict[tuple[str, str], list[dict]] = {}
        for rec in pads or ():
            if len(rec.get("outline") or []) < 3:
                continue
            key = split_pad_name(str(rec.get("designator") or ""), designators)
            if key is not None:
                index.setdefault(key, []).append(rec)
        self._find_pad_cache = (pads, comps, index)
        return index

    def find_pad_candidates(self) -> list[tuple[str, str]]:
        """What Find searches for pads: ``(designator, pad name)`` of every
        pad of a part, each name once."""
        return list(self._find_pad_index())

    def _find_pad_layer(self, rec: dict) -> int | None:
        """The layer a click would pick the pad on: its topmost visible
        copper layer, else its first (a pad on hidden copper is found all
        the same)."""
        lids = [int(lid) for lid in rec.get("layer_ids") or []]
        visible = self._visible_all_copper_layer_ids()
        shown = [(view_rank(self, visible[lid]), lid)
                 for lid in lids if lid in visible]
        if shown:
            return min(shown)[1]
        return lids[0] if lids else None

    def find_pad(self, designator: str, pad: str, zoom: bool = True) -> bool:
        """Find's pad hit: as a click on the pad (the copper selection and
        its form, in editor mode or out of it), every pad of that name
        outlined, and the jump ring on the first, as a pad is small; with
        *zoom* framed as well (2D only). False when there is no such pad."""
        recs = self._find_pad_index().get((designator, pad)) or []
        if not recs:
            return False
        rec = recs[0]
        x, y = float(rec.get("x_mm", 0.0)), float(rec.get("y_mm", 0.0))
        lid = self._find_pad_layer(rec)
        hit = {"kind": "pad", "record": rec, "layer_id": lid,
               "net": rec.get("net", "") or "", "click_xy": (x, y)}
        # The ring goes on before the selection, whose render then draws it.
        self._highlight_via_xy = (x, y)
        label = Hit(designator, pad).label
        if self._editor_mode:
            self._editor_multi = []
            self._select_copper(hit["net"], hit, anchor_xy=(x, y))
            if not self._pad_overlay_visible(rec):
                self.statusBar().showMessage(
                    f"{label} is selected but the Pads overlay hides it - turn it on "
                    "for this side to see the pad.", 6000)
            elif self._focus_blocks_pick(hit["net"], x, y, lid):
                self.statusBar().showMessage(
                    f"{label} is selected but the net focus hides it - press F to "
                    "show everything.", 6000)
        else:
            self._select_copper_primitive(hit)
            self._render()
        if len(recs) > 1:
            self._gl_viewer.set_primitive_selection_outline(
                [ring for r in recs
                 for ring in self._primitive_outline_rings({"kind": "pad", "record": r})])
        if zoom:
            pts = [pt for r in recs for pt in r.get("outline") or []]
            xs = [float(p[0]) for p in pts]
            ys = [float(p[1]) for p in pts]
            self._find_frame(min(xs), min(ys), max(xs), max(ys))
        return True


__all__ = ["FindBar", "Hit", "find_hits", "find_matches", "split_pad_name"]
