"""The window's Run button (it solves), pinned at the right-hand end of the tab row.

It goes grey while the result on screen is up to date: nothing has changed
since the last solve, so another would give the same answer. A plain click
then does nothing; a Ctrl+click solves again anyway, in case a change went
unnoticed or the last solve went wrong in a way the window can't tell.

It also goes grey while the window's own checks say there is nothing to
solve (no rail with both a supply and a load, a setup row with an error).
A plain click then says why (:attr:`SolveButton.blockedClicked`); a
Ctrl+click runs the solver anyway, so a check that is wrong never stops a
solve - the solver gives its own reasons if it can't run.

Grey is drawn as Qt draws a disabled button (text and icon), but the button
stays enabled so the Ctrl+click reaches it. It is FYTA's Run button
(fyta/viewer/run_button.py), so the two apps' main buttons look and act
alike.
"""
from __future__ import annotations

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import QPushButton, QStyle, QStyleOptionButton, QStylePainter, QWidget

from fypa.viewer.assets import _solve_icon


class SolveButton(QPushButton):
    """Run; grey (but Ctrl+clickable) while the result is up to date."""

    #: A click that asks for a solve. True: a Ctrl+click on an up-to-date
    #: or blocked button (solve anyway).
    solveRequested = Signal(bool)
    #: A plain click on a blocked button: the window says why it is off.
    blockedClicked = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(_solve_icon(), "Run", parent)
        # Half as wide again as the text and icon need, so it stands out in
        # the tab row; the label stays centred.
        self.setFixedWidth(round(self.sizeHint().width() * 1.5))
        self.setEnabled(False)
        self._up_to_date = False
        self._blocked = False
        # While the Run chooser is on, a plain click on an up-to-date result
        # still goes through: it opens the chooser, where a different choice
        # of loads is a new solve. ``solveRequested`` then says True only
        # for a Ctrl+click.
        self.choose_on_click = False
        self.clicked.connect(self._on_clicked)

    def _on_clicked(self, _checked: bool = False) -> None:
        if self._blocked:
            # Only a Ctrl+click gets this far (see mousePressEvent); the
            # keyboard can't click a button with no focus.
            self.solveRequested.emit(True)
            return
        if self.choose_on_click:
            from PySide6.QtWidgets import QApplication
            ctrl = bool(QApplication.keyboardModifiers()
                        & Qt.KeyboardModifier.ControlModifier)
            self.solveRequested.emit(self._up_to_date and ctrl)
        else:
            self.solveRequested.emit(self._up_to_date)

    @property
    def up_to_date(self) -> bool:
        return self._up_to_date

    def set_up_to_date(self, on: bool) -> None:
        """Grey the button (*on*) while the result shown is up to date."""
        on = bool(on)
        if on != self._up_to_date:
            self._up_to_date = on
            self.update()

    @property
    def blocked(self) -> bool:
        return self._blocked

    def set_blocked(self, on: bool) -> None:
        """Grey the button (*on*) while there is nothing it can solve; a
        Ctrl+click still runs the solver."""
        on = bool(on)
        if on != self._blocked:
            self._blocked = on
            self.update()

    def paintEvent(self, e) -> None:  # noqa: N802 - Qt override
        if not (self._up_to_date or self._blocked) or self.isDown():
            super().paintEvent(e)       # as it is; a Ctrl+click shows its press
            return
        p = QStylePainter(self)
        opt = QStyleOptionButton()
        self.initStyleOption(opt)
        opt.state &= ~(QStyle.StateFlag.State_Enabled | QStyle.StateFlag.State_MouseOver)
        p.drawControl(QStyle.ControlElement.CE_PushButton, opt)

    def mousePressEvent(self, e) -> None:  # noqa: N802 - Qt override
        ctrl = bool(e.modifiers() & Qt.KeyboardModifier.ControlModifier)
        if (self._blocked and e.button() == Qt.MouseButton.LeftButton
                and not ctrl):
            e.accept()
            self.blockedClicked.emit()
            return
        # Grey: only a Ctrl+click goes through (no press, no click otherwise).
        if (self._up_to_date and not self.choose_on_click
                and e.button() == Qt.MouseButton.LeftButton
                and not e.modifiers() & Qt.KeyboardModifier.ControlModifier):
            e.accept()
            return
        super().mousePressEvent(e)
