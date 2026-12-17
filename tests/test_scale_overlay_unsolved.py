"""The colour-scale strip waits for a solve.

An unsolved design (a stub solution) has rails but no heatmap, so the
bottom-left gradient strip is hidden until the first solve; a design with no
rails never shows it.
"""
from __future__ import annotations

import os
from types import SimpleNamespace

import pytest

pytest.importorskip("PySide6")

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication, QWidget  # noqa: E402

from fypa.viewer.probes import _ProbeMixin  # noqa: E402
from fypa.viewer.tabs.nodes import _NodesTabMixin  # noqa: E402


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance() or QApplication([])
    yield app


class _Viewer:
    _sync_scale_overlay_visible = _ProbeMixin._sync_scale_overlay_visible
    _position_scale_overlay = _ProbeMixin._position_scale_overlay
    _has_solve_results = _NodesTabMixin._has_solve_results

    def __init__(self, *, stub: bool, rails=("+VDD",)) -> None:
        self.solution = SimpleNamespace(solver_info={"stub": stub})
        self._rails = dict.fromkeys(rails)
        self._gl_viewer = QWidget()
        self._gl_viewer.resize(400, 300)
        self._scale_overlay = QWidget(self._gl_viewer)
        self._gl_viewer.show()


def test_unsolved_design_hides_the_strip(qapp):
    v = _Viewer(stub=True)
    v._sync_scale_overlay_visible()
    assert not v._scale_overlay.isVisible()


def test_strip_shows_after_a_solve(qapp):
    v = _Viewer(stub=True)
    v._sync_scale_overlay_visible()
    v.solution = SimpleNamespace(solver_info={})
    v._sync_scale_overlay_visible()
    assert v._scale_overlay.isVisible()


def test_no_rails_hides_the_strip_even_when_solved(qapp):
    v = _Viewer(stub=False, rails=())
    v._sync_scale_overlay_visible()
    assert not v._scale_overlay.isVisible()
