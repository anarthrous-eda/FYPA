"""Product modes: **DC** (IR drop only) and **AC + DC** (adds capacitors,
impedance and the AC setup).

A presentation mode, not a licence tier (plan.md decision 1): DC mode hides
the AC tabs and settings so a user who only wants IR drop sees a simpler
tool; switching never discards anything - AC setup stays in the project
untouched. The choice is a user preference (QSettings) and the menu-bar
chip switches it without a restart; each project remembers the mode it was
last used in and says so when it is opened in the other one.
"""
from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtGui import QAction, QActionGroup
from PySide6.QtWidgets import QMenu, QToolButton

from fypa.viewer.chevrons import ChevronToolButton
from fypa.viewer.plain_text import plain
from fypa.viewer.prefs import _THEME_QS_APP, _THEME_QS_ORG
from fypa.viewer.theme import _T

MODES = ("dc", "ac")
MODE_LABELS = {"dc": "DC", "ac": "AC + DC"}
MODE_TITLES = {"dc": "FYPA DC - PDN IR-drop analysis",
               "ac": "FYPA AC + DC - PDN impedance and IR-drop analysis"}
_QS_KEY = "ui/product_mode"
# Existing users had the capacitor and impedance tabs, so they keep them.
DEFAULT_MODE = "ac"


def stored_mode() -> str:
    # Imported here, not at module level, so the test suite's QSettings
    # isolation (tests/conftest.py) applies - as for every other preference.
    from PySide6.QtCore import QSettings
    try:
        v = QSettings(_THEME_QS_ORG, _THEME_QS_APP).value(_QS_KEY,
                                                           DEFAULT_MODE)
    except Exception:  # noqa: BLE001
        return DEFAULT_MODE
    return str(v) if str(v) in MODES else DEFAULT_MODE


def store_mode(mode: str) -> None:
    from PySide6.QtCore import QSettings
    if mode in MODES:
        QSettings(_THEME_QS_ORG, _THEME_QS_APP).setValue(_QS_KEY, mode)


class _ProductModeMixin:
    """The mode switch on the viewer window."""

    def _product_mode(self) -> str:
        mode = getattr(self, "_product_mode_value", None)
        if mode is None:
            mode = stored_mode()
            self._product_mode_value = mode
        return mode

    def _tab_visible_in_mode(self, index_attr: str) -> bool:
        from fypa.viewer.ui_build import _TAB_SPECS
        mode = self._product_mode()
        for spec in _TAB_SPECS:
            if spec.index_attr == index_attr:
                return mode in spec.modes
        return True

    def _build_product_mode_chip(self) -> None:
        """A small button at the right-hand end of the menu bar showing the
        mode, with a menu to switch."""
        btn = ChevronToolButton(self.menuBar())
        btn.setPopupMode(QToolButton.InstantPopup)
        btn.setAutoRaise(True)
        btn.setFocusPolicy(Qt.NoFocus)
        menu = QMenu(btn)
        group = QActionGroup(menu)
        group.setExclusive(True)
        self._product_mode_actions: dict[str, QAction] = {}
        for mode in MODES:
            act = QAction(MODE_LABELS[mode], menu)
            act.setCheckable(True)
            # Only DC carries a hover note (QMenu shows an explicitly set
            # tooltip only, so AC + DC shows none).
            if mode == "dc":
                act.setToolTip("Hides the capacitor and impedance tabs; "
                               "nothing is lost.")
            act.triggered.connect(
                lambda _c=False, m=mode: self._set_product_mode(m))
            group.addAction(act)
            menu.addAction(act)
            self._product_mode_actions[mode] = act
        # The DC entry explains itself on hover (menus hide tooltips unless
        # asked).
        menu.setToolTipsVisible(True)
        btn.setMenu(menu)
        self._product_mode_chip = btn
        self.menuBar().setCornerWidget(btn, Qt.TopRightCorner)
        self._sync_product_mode_chip()

    def _sync_product_mode_chip(self) -> None:
        btn = getattr(self, "_product_mode_chip", None)
        if btn is None:
            return
        mode = self._product_mode()
        t = _T()
        colour = t["accent"] if mode == "ac" else t["fg_muted"]
        btn.setText(MODE_LABELS[mode])
        btn.setToolTip(plain(f"{MODE_TITLES[mode]}. Click to switch mode."))
        btn.setStyleSheet(
            f"QToolButton {{ color: {colour}; font-weight: bold;"
            f" border: 1px solid {colour}; border-radius: 3px;"
            # 1 px more margin on top than below: sits 1 px lower, level
            # with the Global Focus chip beside it.
            f" padding: 1px 6px; margin: 3px 6px 1px 6px; }}")
        for m, act in getattr(self, "_product_mode_actions", {}).items():
            act.setChecked(m == mode)

    def _set_product_mode(self, mode: str) -> None:
        if mode not in MODES or mode == self._product_mode():
            self._sync_product_mode_chip()
            return
        self._product_mode_value = mode
        store_mode(mode)
        proj = getattr(self, "_project", None)
        if proj is not None:
            proj.viewer_settings["product_mode_last"] = mode
            self._display_dirty = True
        self._apply_product_mode()

    def _apply_product_mode(self) -> None:
        """Show or hide the AC parts of the window for the current mode."""
        mode = self._product_mode()
        self._sync_product_mode_chip()
        tabs =getattr(self, "tabs", None)
        if tabs is not None:
            from fypa.viewer.ui_build import _TAB_SPECS
            current = tabs.currentIndex()
            for spec in _TAB_SPECS:
                if getattr(self, spec.index_attr, -1) == current \
                        and mode not in spec.modes:
                    tabs.setCurrentIndex(getattr(self, "_heatmap_tab_index",
                                                 0))
                    break
        if hasattr(self, "_rebuild_tab_strip"):
            self._rebuild_tab_strip()

    def _note_project_mode(self) -> None:
        """When a project last used in the other mode is opened, say so on
        the status bar (non-blocking)."""
        proj = getattr(self, "_project", None)
        if proj is None or not hasattr(self, "statusBar"):
            return
        last = proj.viewer_settings.get("product_mode_last")
        mode = self._product_mode()
        has_ac = bool(getattr(proj, "ac_setup", None))
        if mode == "dc" and (last == "ac" or has_ac):
            self.statusBar().showMessage(
                "This project has AC setup (capacitors / impedance). Switch "
                "to AC + DC with the mode button on the menu bar to see it.",
                15000)
        elif mode == "ac" and last == "dc":
            self.statusBar().showMessage(
                "This project was last used in DC mode.", 8000)


# --- Home-screen cards (launcher) -----------------------------------------------

_MODE_ART = {
    "dc": ("mark_dc.svg", "hero_dc.svg",
           "IR drop, current density and via current on the copper."),
    "ac": ("mark_ac.svg", "hero_ac.svg",
           "Everything in DC, plus capacitors, impedance at each probe and "
           "the plane pair's resonances."),
}


ASSETS = Path(__file__).resolve().parents[2] / "assets"
# Each picture's width on the card, in px.
CARD_ART_WIDTHS = {"mark_dc.svg": 40, "mark_ac.svg": 40,
                   "hero_dc.svg": 230, "hero_ac.svg": 230}
# The PNGs are this many times larger, so they stay sharp on a 400 % display.
CARD_ART_SCALE = 4
CARD_ART_HASH_KEY = "Source SHA-256"


def card_art_hash(svg: Path) -> str:
    """The hash of *svg* that its PNG carries, whatever its line endings."""
    import hashlib
    return hashlib.sha256(svg.read_bytes().replace(b"\r\n", b"\n")).hexdigest()


def draw_svg(path: Path, width: int):
    """*path* drawn ``width`` px wide (aspect kept) as a QImage, or ``None``
    when the file or the SVG module is missing. The mode artwork is plain SVG
    (no clip paths), which QSvgRenderer draws faithfully."""
    from PySide6.QtCore import QRectF
    from PySide6.QtGui import QImage, QPainter

    try:
        from PySide6.QtSvg import QSvgRenderer
    except ImportError:
        return None
    if not path.is_file():
        return None
    r = QSvgRenderer(str(path))
    size = r.defaultSize()
    if not r.isValid() or size.width() <= 0:
        return None
    h = round(width * size.height() / size.width())
    image = QImage(width, h, QImage.Format_ARGB32_Premultiplied)
    image.fill(Qt.transparent)
    p = QPainter(image)
    r.render(p, QRectF(0, 0, width, h))
    p.end()
    return image


def card_pixmap(name: str):
    """The mode-card picture ``assets/<name>`` at its width on the card,
    high-DPI sharp. Read from the PNG ``tools/build_card_art.py`` drew, which
    is far quicker than drawing the SVG; from the SVG if that is missing."""
    from PySide6.QtGui import QGuiApplication, QImage, QPixmap

    app = QGuiApplication.instance()
    dpr = app.devicePixelRatio() if app is not None else 1.0
    width = round(CARD_ART_WIDTHS[name] * dpr)
    image = QImage(str(ASSETS / name.replace(".svg", ".png")))
    if image.isNull():
        image = draw_svg(ASSETS / name, width)
        if image is None:
            return None
    else:
        image = image.scaledToWidth(width, Qt.SmoothTransformation)
    pm = QPixmap.fromImage(image)
    pm.setDevicePixelRatio(dpr)
    return pm


def build_mode_cards(parent, on_change=None, buttons=(), more=None):
    """A row of two cards - FYPA DC and FYPA AC + DC - each with its mark,
    hero image and one line; the chosen one is outlined. Clicking a card
    stores the mode for the next design opened (and the open viewers'
    chips follow on their next sync).

    *buttons* are ``(label, tip, slot)`` actions in a row on each card, as
    on FYTA's launcher cards; *more* is one quieter ``(label, tip, slot)``
    link on a row of its own. Each first chooses its card's mode, then calls
    ``slot(button)``, so the design opens in the mode of the card used."""
    from PySide6.QtWidgets import QFrame, QHBoxLayout, QLabel, QPushButton, \
        QVBoxLayout, QWidget

    t = _T()
    row_widget = QWidget(parent)
    row = QHBoxLayout(row_widget)
    row.setContentsMargins(0, 12, 0, 12)
    row.setSpacing(18)
    row.addStretch(1)
    cards: dict[str, QFrame] = {}

    class _Card(QFrame):
        def __init__(self, mode: str):
            super().__init__(row_widget)
            self.mode = mode
            self.setCursor(Qt.PointingHandCursor)
            lay = QVBoxLayout(self)
            lay.setContentsMargins(12, 10, 12, 10)
            head = QHBoxLayout()
            mark_name, hero_name, blurb = _MODE_ART[mode]
            mark = card_pixmap(mark_name)
            if mark is not None:
                ml = QLabel()
                ml.setPixmap(mark)
                head.addWidget(ml)
            title = QLabel(f"<b>FYPA {MODE_LABELS[mode]}</b>")
            title.setStyleSheet(f"QLabel {{ color: {t['fg_strong']};"
                                f" font-size: 13pt; }}")
            head.addWidget(title, 1)
            lay.addLayout(head)
            hero = card_pixmap(hero_name)
            if hero is not None:
                hl = QLabel()
                hl.setPixmap(hero)
                hl.setAlignment(Qt.AlignCenter)
                lay.addWidget(hl)
            text = QLabel(blurb)
            text.setWordWrap(True)
            text.setMaximumWidth(230)
            text.setStyleSheet(f"QLabel {{ color: {t['fg_dim']}; }}")
            lay.addWidget(text)
            if buttons:
                # Every card the same width, so the button rows line up.
                self.setFixedWidth(254)
                btn_row = QHBoxLayout()
                for i, (label, tip, slot) in enumerate(buttons):
                    b = QPushButton(label)
                    b.setObjectName(f"action{i}{mode.upper()}")
                    b.setToolTip(plain(tip))
                    b.setCursor(Qt.PointingHandCursor)
                    b.clicked.connect(
                        lambda _c=False, s=slot, btn=b: self._act(s, btn))
                    btn_row.addWidget(b)
                btn_row.addStretch(1)
                lay.addLayout(btn_row)
            if more is not None:
                label, tip, slot = more
                b = QPushButton(label)
                b.setObjectName(f"more{mode.upper()}")
                b.setToolTip(plain(tip))
                b.setFlat(True)
                b.setCursor(Qt.PointingHandCursor)
                b.setStyleSheet(
                    f"QPushButton {{ color: {t['accent']}; text-align: left;"
                    " border: none; padding: 2px 0;"
                    " background: transparent; }"
                    "QPushButton:hover { text-decoration: underline; }")
                b.clicked.connect(
                    lambda _c=False, s=slot, btn=b: self._act(s, btn))
                lay.addWidget(b)
            self.setToolTip(plain(MODE_TITLES[mode] + ". Click to use this mode."))

        def _choose(self) -> None:
            store_mode(self.mode)
            _restyle()
            if on_change is not None:
                on_change(self.mode)

        def _act(self, slot, button) -> None:
            """A card's button: this card's mode, then its action."""
            self._choose()
            slot(button)

        def mousePressEvent(self, event):  # noqa: N802 - Qt name
            self._choose()
            super().mousePressEvent(event)

    def _restyle() -> None:
        current = stored_mode()
        for m, card in cards.items():
            on = m == current
            colour = t["tab_bar_setup"] if on else t["border"]
            card.setStyleSheet(
                f"QFrame {{ background-color: {t['bg_alt']};"
                f" border: {'2' if on else '1'}px solid {colour};"
                f" border-radius: 8px; }}"
                f"QLabel {{ border: none; background: transparent; }}")
            # The mode not chosen is greyed out (artwork and text alike),
            # but stays clickable.
            if on:
                card.setGraphicsEffect(None)
            else:
                from PySide6.QtWidgets import QGraphicsOpacityEffect
                fade = QGraphicsOpacityEffect(card)
                fade.setOpacity(0.35)
                card.setGraphicsEffect(fade)

    for mode in MODES:
        card = _Card(mode)
        cards[mode] = card
        row.addWidget(card)
    row.addStretch(1)
    _restyle()
    return row_widget
