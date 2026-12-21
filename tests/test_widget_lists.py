"""Qt's widget lists are read with the garbage collector paused.

``QApplication.allWidgets()`` and ``topLevelWidgets()`` give PySide C++
pointers that it turns into Python objects one by one. For a widget Python has
not met before, that sends the widget an event, so Python application event
filters run in the middle of it. A collection there that frees a dropped
widget leaves the rest of the list pointing at freed memory. The whole suite
in one process died that way, with a heap corruption (0xC0000374) in
``install_wheel_guard``: by then some 70 000 widgets from earlier tests were
in the list.

:mod:`fypa.viewer.heap` reads the lists with the collector paused. The
reproduction runs in a child process because the fault is a hard crash.
"""
from __future__ import annotations

import gc
import json
import os
import re
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

pytest.importorskip("PySide6")
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

REPO_ROOT = Path(__file__).resolve().parent.parent

_SCRIPT = textwrap.dedent("""
    import gc, json, os, sys
    sys.path.insert(0, sys.argv[1])
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    from PySide6.QtCore import QObject
    from PySide6.QtWidgets import (
        QApplication, QComboBox, QScrollArea, QSpinBox, QVBoxLayout, QWidget)

    seen = {"python_ran": 0, "collector_on": 0, "collections": 0}
    inside = [False]

    class Page(QWidget):
        # Freed only by the collector (it refers to itself), and full of
        # widgets Qt makes itself: a spin box's line edit, a scroll area's
        # viewport and bars, a combo box's popup window.
        def __init__(self):
            super().__init__()
            self.me = self
            lay = QVBoxLayout(self)
            for _ in range(4):
                lay.addWidget(QSpinBox())
            lay.addWidget(QScrollArea())
            combo = QComboBox()
            combo.addItems(["a", "b"])
            lay.addWidget(combo)
            combo.view()

    class Hook(QObject):
        # An application event filter written in Python, as the viewer has.
        def eventFilter(self, obj, ev):
            if inside[0]:
                seen["python_ran"] += 1
                seen["collector_on"] += gc.isenabled()
            return False

    def on_collection(phase, info):
        if inside[0] and phase == "start":
            seen["collections"] += 1

    def watched(name):
        real = getattr(QApplication, name)
        def call():
            inside[0] = True
            try:
                return real()
            finally:
                inside[0] = False
        setattr(QApplication, name, staticmethod(call))

    app = QApplication([])
    gc.disable()
    kept = [Page() for _ in range(20)]
    for _ in range(300):
        Page()                  # dropped at once, waiting for the collector
    # Only now, as in a test run: the widgets above were made with no Python
    # filter on the application, so Python has not met their inner widgets.
    hook = Hook(app)
    app.installEventFilter(hook)
    watched("allWidgets")
    watched("topLevelWidgets")
    gc.callbacks.append(on_collection)

    what = sys.argv[2]
    if what == "install_wheel_guard":
        from fypa.viewer.wheel_guard import install_wheel_guard
        def read():
            install_wheel_guard(app)
            return []
    else:
        from fypa.viewer import heap
        read = getattr(heap, what)

    # Due after a few more objects: the collector's next run falls in the
    # Python code Qt calls while the list is built - unless it is paused.
    gc.set_threshold(gc.get_count()[0] + 40, 10, 10)
    gc.enable()
    widgets = read()
    for w in widgets:
        w.isVisible()
    seen["widgets"] = len(widgets)
    seen["collector_back_on"] = gc.isenabled()
    print(json.dumps(seen))
""")


@pytest.mark.parametrize("what, at_least", [
    ("install_wheel_guard", 0),
    ("all_widgets", 320 * 7),       # each page, its six controls, and more
    ("top_level_widgets", 320),     # each page
])
def test_a_collection_due_while_the_list_is_built_frees_nothing_in_it(
        tmp_path, what, at_least):
    script = tmp_path / "repro.py"
    script.write_text(_SCRIPT, encoding="utf-8")
    try:
        run = subprocess.run(
            [sys.executable, "-X", "faulthandler", str(script),
             str(REPO_ROOT), what],
            capture_output=True, text=True, timeout=180, check=False)
    except subprocess.TimeoutExpired:
        pytest.fail("the widget list was not read within 180 s")
    assert run.returncode == 0, (
        f"exit code {run.returncode & 0xFFFFFFFF:#010x}: {run.stderr[-600:]}")
    seen = json.loads(run.stdout.strip().splitlines()[-1])
    # The reproduction is live: Python code did run while the list was built.
    assert seen["python_ran"] > 0
    # ... and never with the collector on, so no collection started there.
    assert seen["collector_on"] == 0
    assert seen["collections"] == 0
    # The dropped pages were still in the list, and safe to touch.
    assert seen["widgets"] >= at_least
    assert seen["collector_back_on"] is True


@pytest.fixture(scope="module")
def qapp():
    from PySide6.QtWidgets import QApplication
    return QApplication.instance() or QApplication([])


def test_the_lists_are_qts_own(qapp):
    from PySide6.QtWidgets import QLabel, QWidget

    from fypa.viewer.heap import all_widgets, top_level_widgets
    window = QWidget()
    label = QLabel("x", window)
    try:
        everything = all_widgets()
        assert window in everything and label in everything
        tops = top_level_widgets()
        assert window in tops and label not in tops
        assert set(tops) <= set(everything)
    finally:
        window.deleteLater()


@pytest.mark.parametrize("was_enabled", [True, False])
def test_the_collector_is_left_as_it_was_found(qapp, was_enabled):
    from fypa.viewer import heap
    original = gc.isenabled()
    try:
        (gc.enable if was_enabled else gc.disable)()
        heap.all_widgets()
        assert gc.isenabled() is was_enabled
        heap.top_level_widgets()
        assert gc.isenabled() is was_enabled
    finally:
        (gc.enable if original else gc.disable)()


def test_the_collector_comes_back_after_a_failed_read():
    from fypa.viewer import heap

    def fail():
        assert not gc.isenabled()
        raise RuntimeError("no list")

    original = gc.isenabled()
    try:
        gc.enable()
        with pytest.raises(RuntimeError):
            heap._read_with_collector_paused(fail)
        assert gc.isenabled()
    finally:
        (gc.enable if original else gc.disable)()


def test_the_lists_are_only_read_through_the_safe_helpers():
    """A direct ``QApplication.allWidgets()`` / ``topLevelWidgets()`` call in
    the app or in a test brings the fault back, and nothing else would say
    so: it only shows as a rare crash."""
    direct = re.compile(r"\.(allWidgets|topLevelWidgets)\s*\(")
    exempt = {REPO_ROOT / "fypa" / "viewer" / "heap.py", Path(__file__).resolve()}
    offenders = []
    for folder in ("fypa", "tests"):
        for path in sorted((REPO_ROOT / folder).rglob("*.py")):
            if path in exempt:
                continue
            for n, line in enumerate(
                    path.read_text(encoding="utf-8").splitlines(), 1):
                if direct.search(line) and not line.lstrip().startswith("#"):
                    offenders.append(f"{path.relative_to(REPO_ROOT)}:{n}")
    assert not offenders, (
        "use fypa.viewer.heap.all_widgets / top_level_widgets: "
        + ", ".join(offenders))
