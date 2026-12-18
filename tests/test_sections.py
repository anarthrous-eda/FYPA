"""Sidebar sections: a section's body never opens as a window of its own.

The button is made before section() adds the body to the sidebar; showing
the body then opened it as a separate, unpainted (white) window that
flashed on screen while a design opened.
"""
from __future__ import annotations

import pytest

pytest.importorskip("PySide6")


@pytest.fixture(scope="module")
def qapp():
    import os
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication
    yield QApplication.instance() or QApplication([])


@pytest.mark.parametrize("expanded", [True, False])
def test_body_shows_with_sidebar_not_as_window(qapp, expanded):
    from PySide6.QtWidgets import QLabel, QVBoxLayout, QWidget

    from fypa.viewer import prefs
    from fypa.viewer.sections import section

    prefs.save_view_option("section_stack", expanded)
    side = QVBoxLayout()            # as in _build_ui: no widget yet
    body = QLabel("body")
    toggle = section(side, "Physical layers", "stack", body)

    assert not body.isVisible()     # not shown as a top-level window

    host = QWidget()
    host.setLayout(side)
    host.show()
    try:
        assert not body.isWindow()
        assert body.isVisible() is expanded
        toggle.setChecked(not expanded)
        assert body.isVisible() is (not expanded)
    finally:
        host.close()
        host.deleteLater()
