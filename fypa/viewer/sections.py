"""Board sidebar groups, independent of individual layers' visibility."""

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QHBoxLayout, QToolButton
from fypa.viewer import prefs, viewer_icons
from fypa.viewer.theme import _T


class SectionButton(QToolButton):
    def __init__(self, title, glyph, body):
        super().__init__()
        self.body = body
        self.title = title
        self.glyph = glyph
        self.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        self.setCheckable(True)
        self.setAutoRaise(True)
        self.setChecked(prefs.view_option("section_" + glyph, True))
        self.setMinimumHeight(23)
        self.restyle()
        self.toggled.connect(self.toggle_body)

    def toggle_body(self, on):
        prefs.save_view_option("section_" + self.glyph, on)
        self.restyle()

    def restyle(self):
        self.setIcon(viewer_icons.icon(self.glyph, _T()["accent"]))
        self.setText(self.title + ("  ▾" if self.isChecked() else "  ▸"))
        self.setStyleSheet("QToolButton {background: transparent; border: none; font-weight:600;}")
        if self.isChecked() and self.body.isWindow():
            # Not in the sidebar yet (the button is made before section()
            # adds the body): it shows with the sidebar. Shown now, it would
            # open as a window of its own and flash white on screen.
            return
        self.body.setVisible(self.isChecked())


def section(layout, title, glyph, body, help_badge=None):
    row = QHBoxLayout()
    toggle = SectionButton(title, glyph, body)
    row.addWidget(toggle)
    row.addStretch()
    if help_badge:
        row.addWidget(help_badge)
    layout.addLayout(row)
    layout.addWidget(body)
    return toggle
