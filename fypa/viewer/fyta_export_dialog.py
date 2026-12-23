"""File > Export > Heat for FYTA…: choose what goes into the ``.fyheat``.

The figures come from :mod:`fypa.fyta_export`, worked out before the dialog
opens, so each tick box shows what it would write.
"""
from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QCheckBox,
    QDialog,
    QDialogButtonBox,
    QGroupBox,
    QLabel,
    QVBoxLayout,
    QWidget,
)

from fypa.fyta_export import HeatExport
from fypa.viewer.plain_text import plain


def _w(x: float) -> str:
    return f"{x:.3g} W"


class FytaHeatDialog(QDialog):
    """Two tick boxes, Part power and Copper heating, each with its total."""

    def __init__(self, parent: QWidget | None, export: HeatExport) -> None:
        super().__init__(parent)
        self.export = export
        self.setWindowTitle("Heat for FYTA")
        self.setWindowFlags(self.windowFlags() & ~Qt.WindowContextHelpButtonHint)
        root = QVBoxLayout(self)

        box = QGroupBox("Include")
        lay = QVBoxLayout(box)
        n = len(export.designators)
        self.parts_check = QCheckBox(
            f"Part power: {n} part{'s' if n != 1 else ''}, {_w(export.parts_w)}")
        self.parts_check.setToolTip(
            "Each part's supply rails as this run solved them: a load's voltage and "
            "current, and a regulator's input and output, so FYTA books its loss. "
            "A series part or diode is given as its loss.<br><br>FYTA opens them in "
            "Import Part Data, where you review them before they are applied.")
        self.parts_check.setEnabled(n > 0)
        self.parts_check.setChecked(n > 0)
        lay.addWidget(self.parts_check)

        heat = export.copper
        if heat is not None:
            text = (f"Copper heating: {_w(heat.planes_w)} in planes and traces, "
                    f"{_w(heat.vias_w)} in vias")
        else:
            text = "Copper heating"
        self.copper_check = QCheckBox(text)
        has_heat = heat is not None and heat.planes_w + heat.vias_w > 0.0
        t = export.copper_temperature_c
        at = (f"at the {t:g} °C copper temperature this run used" if t is not None
              else "at the copper temperatures this run's electro-thermal loop found")
        self.copper_check.setToolTip(
            plain(f"The I²R heat in every solved copper triangle and via, {at}. FYTA adds "
            "it to the board on top of the parts' power." if has_heat else
            "This run has no copper heat to export: solve the design first."))
        self.copper_check.setEnabled(has_heat)
        self.copper_check.setChecked(has_heat)
        lay.addWidget(self.copper_check)
        root.addWidget(box)

        if export.supplies_w is not None:
            booked = export.parts_w + (heat.planes_w + heat.vias_w if heat else 0.0)
            balance = QLabel(f"Supplies deliver {_w(export.supplies_w)}; parts, copper "
                             f"and vias take {_w(booked)}.")
            balance.setToolTip(
                "What is left over is in the pad couplings and anything FYPA does not "
                "list as a part.")
            root.addWidget(balance)
        if export.skipped:
            n = len(export.skipped)
            left = QLabel(f"{n} part{'' if n == 1 else 's'} left out.")
            left.setToolTip(plain("\n".join(export.skipped)))
            root.addWidget(left)

        buttons = QDialogButtonBox(QDialogButtonBox.Cancel)
        self.ok_btn = buttons.addButton("Export…", QDialogButtonBox.AcceptRole)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        root.addWidget(buttons)
        for cb in (self.parts_check, self.copper_check):
            cb.toggled.connect(self._update_ok)
        self._update_ok()

    def _update_ok(self) -> None:
        self.ok_btn.setEnabled(self.parts_check.isChecked() or self.copper_check.isChecked())

    @property
    def include_parts(self) -> bool:
        return self.parts_check.isChecked()

    @property
    def include_copper(self) -> bool:
        return self.copper_check.isChecked()
