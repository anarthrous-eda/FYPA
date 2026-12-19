"""The window's one Run button (it solves), on the tab row.

* it is pinned at the right-hand end of the tab strip, outside the part
  that scrolls, and survives the strip being rebuilt;
* it is always there and always called Run, as FYTA's: on when there
  is something to solve; grey while the result is up to date, when a
  Ctrl+click still solves again (and File > Run / F5 are off); grey too,
  with a tooltip that says why, when the window's checks find nothing to
  solve - a plain click says why, a Ctrl+click solves anyway;
* the button, File > Run and F5 all go through one handler.
"""
from __future__ import annotations

import os
from types import SimpleNamespace

import pytest

pytest.importorskip("PySide6")

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QPoint, Qt  # noqa: E402
from PySide6.QtGui import QAction  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402
from PySide6.QtWidgets import (  # noqa: E402
    QApplication,
    QLabel,
    QMainWindow,
    QPushButton,
)

import fypa.altium_viewer as av  # noqa: E402
from fypa.viewer.tab_strip import (  # noqa: E402
    GroupedTabWidget,
    TabGroup,
    TabStrip,
)


@pytest.fixture(scope="module")
def qapp():
    yield QApplication.instance() or QApplication([])


# --- the strip's pinned corner ----------------------------------------------

def _strip():
    tabs = GroupedTabWidget()
    strip = TabStrip(tabs)
    tabs.strip = strip
    for name in ("Board", "Topology", "Nodes"):
        tabs.addTab(QLabel(name), name)
    strip.rebuild([TabGroup([0, 1]), TabGroup([2], caption="RESULTS")])
    return tabs, strip


def test_the_corner_widget_sits_outside_the_scrolling_tabs(qapp):
    _tabs, strip = _strip()
    btn = QPushButton("Solve")
    strip.set_corner_widget(btn)
    assert strip.corner_widget() is btn
    assert btn.parent() is strip                 # not the scrolled row
    assert not strip._scroll.widget().isAncestorOf(btn)


def test_the_corner_widget_is_right_of_the_tabs_and_survives_a_rebuild(qapp):
    _tabs, strip = _strip()
    btn = QPushButton("Solve")
    strip.set_corner_widget(btn)
    strip.resize(900, strip.sizeHint().height())
    strip.show()
    qapp.processEvents()
    assert btn.isVisible()
    assert btn.geometry().left() >= strip._scroll.geometry().right()
    assert btn.geometry().right() <= strip.width()
    strip.rebuild([TabGroup([0, 1, 2])])         # theme switch, tabs changed
    qapp.processEvents()
    assert strip.corner_widget() is btn and btn.isVisible()
    strip.close()


def test_the_corner_widget_stays_in_view_when_the_tabs_overflow(qapp):
    _tabs, strip = _strip()
    btn = QPushButton("Solve")
    strip.set_corner_widget(btn)
    strip.resize(170, strip.sizeHint().height())     # too narrow for the tabs
    strip.show()
    for _ in range(5):
        qapp.processEvents()
    assert strip._scroll.horizontalScrollBar().maximum() > 0
    assert btn.isVisible() and btn.geometry().right() <= strip.width()
    strip.close()


def test_the_corner_widget_can_be_replaced_and_removed(qapp):
    _tabs, strip = _strip()
    a, b = QPushButton("a"), QPushButton("b")
    strip.set_corner_widget(a)
    strip.set_corner_widget(b)
    assert a.parent() is None and strip.corner_widget() is b
    strip.set_corner_widget(None)
    assert strip.corner_widget() is None and b.parent() is None


# --- the button -------------------------------------------------------------

@pytest.fixture
def viewer(qapp, monkeypatch):
    # The Run chooser off (the saved preference on this machine must not
    # decide): these tests are the button without it; see the chooser
    # tests at the end.
    from fypa.viewer import prefs
    monkeypatch.setattr(prefs, "load_run_ask_loads", lambda: False)
    v = av.PdnViewer.__new__(av.PdnViewer)
    QMainWindow.__init__(v)
    v.state = SimpleNamespace(design=True, enabled=True, solveable=True)
    v._awaiting_first_solve = False
    v._has_design_to_solve = lambda: v.state.design
    v._resolve_button_enabled = lambda: v.state.enabled
    v._has_solveable_directives = lambda: v.state.solveable
    v._act_solve = QAction("Solve", v)
    v._build_solve_button()
    return v


def test_it_is_a_labelled_button_with_the_play_icon(viewer):
    from fypa.viewer.solve_button import SolveButton
    btn = viewer._solve_btn
    assert isinstance(btn, SolveButton)
    assert btn.text() == "Run" and not btn.icon().isNull()
    assert btn.styleSheet() == ""                # the app's own button look


def test_it_is_half_as_wide_again_as_its_label_needs(viewer):
    btn = viewer._solve_btn
    natural = QPushButton.sizeHint(btn).width()
    assert btn.minimumWidth() == btn.maximumWidth()   # fixed width
    assert btn.width() == round(natural * 1.5)
    btn.setEnabled(True)                              # greyed or not, same
    assert btn.width() == round(natural * 1.5)


def test_with_changes_to_solve_it_is_on_and_names_the_shortcut(viewer):
    viewer._refresh_solve_button()
    btn = viewer._solve_btn
    assert btn.isEnabled() and btn.text() == "Run"
    assert btn.toolTip() == ("Run the solver again with the current setup "
                             "and settings (F5)")


def test_before_the_first_solve_it_says_so(viewer):
    viewer._awaiting_first_solve = True
    viewer._refresh_solve_button()
    assert viewer._solve_btn.isEnabled()
    assert viewer._solve_btn.toolTip() == (
        "Run the solver on the loaded design (F5)")


def test_up_to_date_it_is_greyed_and_says_why(viewer):
    viewer.state.enabled = False
    viewer._refresh_solve_button()
    btn = viewer._solve_btn
    # Grey, but on, so a Ctrl+click reaches it; File > Solve and F5 are off.
    assert btn.isEnabled() and btn.up_to_date and btn.text() == "Run"
    assert btn.toolTip().startswith("The result is up to date:")
    assert "Ctrl+click" in btn.toolTip() and "F5" not in btn.toolTip()
    assert not viewer._act_solve.isEnabled()
    viewer.state.enabled = True                  # a change: green again
    viewer._refresh_solve_button()
    assert not btn.up_to_date and viewer._act_solve.isEnabled()


def _wire(viewer):
    calls = []
    viewer.tabs = SimpleNamespace(currentIndex=lambda: 0)
    viewer._on_resolve_clicked = lambda force=False: calls.append(force)
    viewer._solve_btn.resize(viewer._solve_btn.sizeHint())
    return calls


def test_up_to_date_a_plain_click_does_nothing(viewer):
    calls = _wire(viewer)
    viewer.state.enabled = False
    viewer._refresh_solve_button()
    btn = viewer._solve_btn
    QTest.mouseClick(btn, Qt.LeftButton, Qt.NoModifier, QPoint(5, 5))
    assert calls == []


def test_up_to_date_a_ctrl_click_solves_again_anyway(viewer):
    calls = _wire(viewer)
    viewer.state.enabled = False
    viewer._refresh_solve_button()
    btn = viewer._solve_btn
    QTest.mouseClick(btn, Qt.LeftButton, Qt.ControlModifier, QPoint(5, 5))
    assert calls == [True]


def test_with_changes_a_plain_click_solves(viewer):
    calls = _wire(viewer)
    viewer._refresh_solve_button()
    QTest.mouseClick(viewer._solve_btn, Qt.LeftButton, Qt.NoModifier, QPoint(5, 5))
    assert calls == [False]


def test_with_no_closed_rail_it_is_grey_and_says_what_is_missing(viewer):
    viewer.state.enabled = viewer.state.solveable = False
    viewer._refresh_solve_button()
    btn = viewer._solve_btn
    # Grey but on, so a Ctrl+click still reaches it; F5 is off.
    assert btn.isEnabled() and btn.blocked and not btn.up_to_date
    assert btn.toolTip().startswith(av.PdnViewer._NOTHING_TO_SOLVE_TIP)
    assert "Ctrl+click Run to run the solver anyway" in btn.toolTip()
    assert not viewer._act_solve.isEnabled()


def test_with_no_closed_rail_the_tooltip_gives_the_reasons(viewer):
    viewer.state.enabled = viewer.state.solveable = False
    viewer._run_blockers = lambda: [
        "There is no SOURCE anywhere.",
        "Regulator U1 (VDDIO to VDD): nothing supplies its input VDDIO."]
    viewer._refresh_solve_button()
    tip = viewer._solve_btn.toolTip()
    assert tip.startswith("Nothing can be solved yet:")
    assert "• There is no SOURCE anywhere." in tip
    assert "• Regulator U1 (VDDIO to VDD)" in tip
    assert tip.endswith("Ctrl+click Run to run the solver anyway.")


def test_with_nothing_to_solve_a_plain_click_says_why(viewer):
    calls = _wire(viewer)
    told = []
    viewer.statusBar().notify = lambda text, timeout_ms=0, **kw: told.append(text)
    viewer.state.enabled = viewer.state.solveable = False
    viewer._refresh_solve_button()
    QTest.mouseClick(viewer._solve_btn, Qt.LeftButton, Qt.NoModifier,
                     QPoint(5, 5))
    assert calls == []
    assert len(told) == 1 and told[0].startswith(
        av.PdnViewer._NOTHING_TO_SOLVE_TIP)


def test_with_nothing_to_solve_a_ctrl_click_solves_anyway(viewer):
    calls = _wire(viewer)
    viewer.state.enabled = viewer.state.solveable = False
    viewer._refresh_solve_button()
    QTest.mouseClick(viewer._solve_btn, Qt.LeftButton, Qt.ControlModifier,
                     QPoint(5, 5))
    assert calls == [True]


def test_rows_with_errors_grey_it_but_a_ctrl_click_still_solves(viewer):
    calls = _wire(viewer)
    viewer._sources_sinks_errors = lambda: [("id1", "U3: SINK has no current")]
    viewer._refresh_solve_button()
    btn = viewer._solve_btn
    assert btn.isEnabled() and btn.blocked
    assert btn.toolTip().startswith(
        "Fix the Sources & Sinks rows with errors first: U3: SINK has no "
        "current")
    assert "Ctrl+click Run" in btn.toolTip()
    QTest.mouseClick(btn, Qt.LeftButton, Qt.ControlModifier, QPoint(5, 5))
    assert calls == [True]


def test_with_the_chooser_a_ctrl_click_on_a_blocked_button_solves_anyway(
        viewer, monkeypatch):
    from fypa.viewer import prefs
    monkeypatch.setattr(prefs, "load_run_ask_loads", lambda: True)
    viewer._ask_run_choice = lambda: "same"
    calls = _wire(viewer)
    viewer.state.enabled = viewer.state.solveable = False
    viewer._refresh_solve_button()
    QTest.mouseClick(viewer._solve_btn, Qt.LeftButton, Qt.ControlModifier,
                     QPoint(5, 5))
    assert calls == [True]


def test_a_bridges_change_with_nothing_to_solve_offers_a_rebuild(viewer):
    viewer.state.solveable = False               # enabled: a rebuild waits
    viewer._refresh_solve_button()
    assert viewer._solve_btn.isEnabled()
    assert viewer._solve_btn.toolTip().startswith("Rebuild the design")


def test_a_bare_result_cannot_be_solved(viewer):
    viewer.state.design = False
    viewer._refresh_solve_button()
    assert not viewer._solve_btn.isEnabled()
    assert "isn't linked to a design" in viewer._solve_btn.toolTip()


def test_the_button_solves_and_closes_the_topology_sidebar_first(viewer):
    calls = []
    viewer._topology_tab_index = 1
    viewer.tabs = SimpleNamespace(currentIndex=lambda: viewer.current)
    viewer._topology_close_sidebar = lambda: calls.append("close sidebar")
    viewer._on_resolve_clicked = lambda: calls.append("solve")
    viewer._refresh_solve_button()

    viewer.current = 0                           # the Board
    viewer._solve_btn.click()
    assert calls == ["solve"]
    viewer.current = 1                           # Topology
    viewer._on_solve_requested()                 # what F5 / the menu call
    assert calls == ["solve", "close sidebar", "solve"]


def test_there_is_no_solve_button_left_on_the_board_or_topology():
    for gone in ("_sync_resolve_label", "_topology_refresh_resolve_btn",
                 "_on_topology_resolve"):
        assert not hasattr(av.PdnViewer, gone)


# --- with the Run chooser on ----------------------------------------------------

@pytest.fixture
def choosing(viewer, monkeypatch):
    from fypa.viewer import prefs
    monkeypatch.setattr(prefs, "load_run_ask_loads", lambda: True)
    return viewer


def test_with_the_chooser_the_tooltip_says_so(choosing):
    choosing._refresh_solve_button()
    assert "Run chooser" in choosing._solve_btn.toolTip()


def test_with_the_chooser_an_up_to_date_click_still_opens_it(choosing):
    """Another choice of loads is a new solve, so a plain click on an
    up-to-date result reaches the handler (not forced), and F5 stays on."""
    asked = []
    choosing._ask_run_choice = lambda: asked.append(1) or "changed"
    calls = _wire(choosing)
    choosing.state.enabled = False
    choosing._refresh_solve_button()
    btn = choosing._solve_btn
    assert btn.up_to_date and choosing._act_solve.isEnabled()
    QTest.mouseClick(btn, Qt.LeftButton, Qt.NoModifier, QPoint(5, 5))
    assert asked == [1] and calls == [True]     # a changed choice solves


def test_with_the_chooser_the_same_choice_on_an_up_to_date_result_does_nothing(
        choosing):
    choosing._ask_run_choice = lambda: "same"
    calls = _wire(choosing)
    choosing.state.enabled = False
    choosing._refresh_solve_button()
    QTest.mouseClick(choosing._solve_btn, Qt.LeftButton, Qt.NoModifier,
                     QPoint(5, 5))
    assert calls == []


def test_cancel_in_the_chooser_runs_nothing(choosing):
    choosing._ask_run_choice = lambda: False
    calls = _wire(choosing)
    choosing._refresh_solve_button()
    QTest.mouseClick(choosing._solve_btn, Qt.LeftButton, Qt.NoModifier,
                     QPoint(5, 5))
    assert calls == []
