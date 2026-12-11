"""Colour scale Min / Max: set on the gradient strip itself, by dragging an
end handle or double-clicking it to type a value. The side panel has no
Min / Max boxes."""
from __future__ import annotations

import pytest

pytest.importorskip("PySide6")


@pytest.fixture(scope="module")
def qapp():
    import os
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication
    yield QApplication.instance() or QApplication([])


@pytest.fixture
def scale(qapp):
    from fypa.viewer.scale_controls import ScaleController
    sc = ScaleController()
    sc.setLabelUnit("Voltage", "V")
    sc.setRange(1.0127, 1.0204)
    return sc


def test_side_panel_has_no_min_max_boxes(scale):
    from PySide6.QtWidgets import QLineEdit, QPushButton
    assert not scale.findChildren(QLineEdit)
    assert not scale.findChildren(QPushButton)


def test_typed_value_stays_inside_the_bar_and_keeps_min_below_max(scale):
    bar = scale.bar
    d_lo, d_hi = bar.dataRange()
    lo, hi = bar.selectedRange()
    assert bar.handleValueError("low", d_lo - 1.0)       # below the bar
    assert bar.handleValueError("low", hi)               # not below the Max
    assert bar.handleValueError("high", d_hi + 1.0)      # above the bar
    assert bar.handleValueError("high", lo)              # not above the Min
    assert bar.handleValueError("high", d_hi) is None
    assert not bar.setHandleValue("high", lo - 1.0)
    assert bar.selectedRange() == (lo, hi)


def test_double_click_prompt_sets_the_handle_and_emits(scale):
    bar = scale.bar
    lo, hi = bar.selectedRange()
    mid = (lo + hi) / 2
    seen = []
    scale.rangeChanged.connect(lambda a, b: seen.append((a, b)))
    answers = iter([f"{mid:.6g}", None])
    bar._prompt_value = lambda *a: next(answers)
    bar.editHandle("high")                               # typed, applied
    assert bar.selectedRange()[1] == pytest.approx(mid, rel=1e-5)
    assert seen and seen[-1][1] == pytest.approx(mid, rel=1e-5)
    bar.editHandle("low")                                # cancelled: unchanged
    assert bar.selectedRange()[0] == lo


def test_rejected_value_asks_again_with_the_reason(scale, monkeypatch):
    from PySide6.QtWidgets import QMessageBox
    bar = scale.bar
    lo, hi = bar.selectedRange()
    warnings = []
    monkeypatch.setattr(QMessageBox, "warning",
                        lambda *a, **k: warnings.append(a[2]))
    answers = iter([f"{lo - 1.0:.6g}", None])
    bar._prompt_value = lambda *a: next(answers)
    bar.editHandle("high")
    assert len(warnings) == 1 and "Min" in warnings[0]
    assert bar.selectedRange() == (lo, hi)
