"""Rails can't be shown before the first solve.

An unsolved design (a stub solution) has no solved data for its rails, so
their eyes - All Rails, each rail, each subnet - are off and disabled, with a
tooltip saying why, and nothing reads a rail as visible. After a solve they
work as usual.
"""
from __future__ import annotations

import os
from types import SimpleNamespace

import pytest

pytest.importorskip("PySide6")

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication  # noqa: E402

from fypa.viewer.panels.layers import _LayerPanelMixin  # noqa: E402
from fypa.viewer.widgets import EyeButton  # noqa: E402


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance() or QApplication([])
    yield app


class _Viewer:
    _UNSOLVED_RAIL_TIP = _LayerPanelMixin._UNSOLVED_RAIL_TIP
    _rails_unsolved = _LayerPanelMixin._rails_unsolved
    _sync_rail_eyes_enabled = _LayerPanelMixin._sync_rail_eyes_enabled
    _visible_rails = _LayerPanelMixin._visible_rails

    def __init__(self, *, stub: bool) -> None:
        self.solution = SimpleNamespace(solver_info={"stub": stub})
        self.rail = EyeButton(visible=True)
        self.sub = EyeButton(visible=True)
        self._all_rails_eye = EyeButton(visible=True)
        self._rail_eye_buttons = [("+VDD", self.rail), ("GND", EyeButton(visible=False))]
        self._subnet_eye_buttons = {"GND": {"GND": self.sub}}


def test_unsolved_rails_cannot_be_shown(qapp):
    v = _Viewer(stub=True)
    v._sync_rail_eyes_enabled()
    for eye in (v.rail, v.sub, v._all_rails_eye):
        assert not eye.isEnabled()
        assert eye.toolTip() == v._UNSOLVED_RAIL_TIP
    # Even an eye left open reads as nothing shown.
    assert v._visible_rails() == []


def test_after_a_solve_the_eyes_work_again(qapp):
    v = _Viewer(stub=True)
    v._sync_rail_eyes_enabled()
    v.solution = SimpleNamespace(solver_info={})
    v._sync_rail_eyes_enabled()
    assert v.rail.isEnabled() and v._all_rails_eye.isEnabled()
    # Back to the eye's own show / hide tooltip.
    assert v.rail.toolTip() != v._UNSOLVED_RAIL_TIP
    assert v._visible_rails() == ["+VDD", "GND"]
