"""Find (Ctrl+F): a bar over the board view that finds a part by its
designator or its part number.

A hit is the same as a click on the part. In editor mode it is
:meth:`_select_component`, as a click: the part becomes the selection, the
copper on its nets is highlighted and its form opens (a part on a side whose
Components overlay is hidden is selected too, and a note says why it can't
be seen). Out of editor mode a click on a part picks the copper under it, so
Find marks the part instead with the yellow jump ring, as the Issues panel's
jump to a part does, and lets go of any copper selection. The one option is
*Zoom to* (2D only), remembered for the next launch.

Nothing is selected while typing: Enter goes to the first match and then to
the next, Shift+Enter to the one before (F3 / Shift+F3 from anywhere in the
window), and the bar says which match of how many is shown. Esc closes the
bar and leaves the part selected.
"""

from __future__ import annotations

import re
from collections.abc import Iterable

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QToolButton,
    QWidget,
)

from fypa.viewer.theme import _T
from fypa.viewer.widgets import _ClickAbsorbingPanel

#: The bar's distance from the board view's top edge.
_TOP = 8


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


def find_matches(query: str, parts: Iterable[tuple[str, str]]) -> list[str]:
    """The designators of *parts* (``(designator, part number)`` pairs) that
    *query* finds, best first and then in designator order.

    Letter case is ignored. A plain word finds the designators and part
    numbers that contain it; with ``*`` or ``?`` it has to match the whole of
    one. Commas separate several words, each finding its own parts."""
    terms = [t for t in (t.strip().casefold() for t in query.split(",")) if t]
    found = []
    for des, pn in parts:
        d, p = des.casefold(), (pn or "").casefold()
        ranks = [r for r in (_rank(t, d, p) for t in terms) if r is not None]
        if ranks:
            found.append((min(ranks), _natural(des), des))
    found.sort()
    return [des for _rank_, _key, des in found]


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
        #: The part the last step went to (None: none yet for this text).
        self.current: str | None = None
        row = QHBoxLayout(self)
        row.setContentsMargins(8, 6, 6, 6)
        row.setSpacing(6)
        self.edit = _FindEdit(self)
        self.edit.setPlaceholderText("Designator or part number")
        self.edit.setClearButtonEnabled(True)
        self.edit.setFixedWidth(210)
        self.edit.setToolTip(
            "Find a part by its designator or part number. Enter: the first match, then "
            "the next; Shift+Enter: the one before.\n* stands for any run of characters "
            "and ? for any one (U1*); commas separate several (R1, R5, C3).")
        self.edit.textChanged.connect(self._on_text)
        self.edit.stepRequested.connect(self.step)
        row.addWidget(self.edit)
        self.count = QLabel(self)
        self.count.setMinimumWidth(120)
        row.addWidget(self.count)

        def button(text: str, tip: str, slot) -> QToolButton:
            b = QToolButton(self)
            b.setText(text)
            b.setToolTip(tip)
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
        top = _TOP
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

    def matches(self) -> list[str]:
        """The parts the text finds now, best first."""
        return find_matches(self.edit.text(), self.viewer.find_candidates())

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
            text = f"{self.current}   {found.index(self.current) + 1} of {len(found)}"
        else:
            text = "1 match" if len(found) == 1 else f"{len(found)} matches"
        self.count.setText(text)
        self.prev_btn.setEnabled(bool(found))
        self.next_btn.setEnabled(bool(found))
        self._apply_theme(error=typed and not found)
        self.position()

    def step(self, direction: int = 1) -> bool:
        """Go to the next match (*direction* -1: the one before), starting at
        the first (the last); True when a part was reached."""
        found = self.matches()
        if not found:
            self._show_count()
            return False
        if self.current in found:
            k = (found.index(self.current) + direction) % len(found)
        else:
            k = 0 if direction > 0 else len(found) - 1
        if not self.viewer.find_part(found[k], zoom=self.zoom_box.isChecked()):
            return False
        self.current = found[k]
        self._show_count()
        return True


class _FindPartMixin:
    """The viewer's side of Find: what it searches and what a hit does."""

    def _init_find_bar(self) -> None:
        self._find_pn_cache: tuple | None = None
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
        if zoom and not self.view_3d_box.isChecked():
            margin = max(5.0, 2.0 * max(x1 - x0, y1 - y0))
            self._gl_viewer.fit_to_bounds(x0 - margin, x1 + margin,
                                          y0 - margin, y1 + margin, padding=1.0)
        return True


__all__ = ["FindBar", "find_matches"]
