"""The background load of the design behind a saved result.

A window opened from a saved result has no design in memory, so its setup
checks (the Run button's, Sources & Sinks) have nothing to look at. It
loads the design on a worker thread as it opens, on a progress toast:

* the design lands on the window, and what reads it is refreshed;
* Run pressed meanwhile waits for it, then carries on (checks included);
* a failed load says why on the toast, is not retried by itself, and
  lets a waiting Run go ahead as before;
* a load for a result that has since been replaced is not attached;
* "Load parts and pins" waits for a running load instead of starting a
  second one;
* a Gerber import, or a project that isn't there, loads nothing.
"""
from __future__ import annotations

import os
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

pytest.importorskip("PySide6")

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication, QMainWindow  # noqa: E402

from fypa.viewer.design_fetch import DESIGN_TOAST, _DesignFetchMixin  # noqa: E402


@pytest.fixture(scope="module")
def qapp():
    yield QApplication.instance() or QApplication([])


class _Toasts:
    def __init__(self) -> None:
        self.progress_calls: list[tuple] = []
        self.ended: list[tuple] = []

    def progress(self, key, text, value=None, maximum=None, *, delay_ms=0):
        self.progress_calls.append((key, text, value, maximum))

    def end_progress(self, key, text="", timeout_ms=6000, *, always=False):
        self.ended.append((key, text, always))

    def notify(self, text, timeout_ms=15000, **_kw):
        pass


class _W(_DesignFetchMixin, QMainWindow):
    def __init__(self, prj: Path | None, kind: str = "altium") -> None:
        QMainWindow.__init__(self)
        self.metadata = {"prjpcb_path": str(prj) if prj else None,
                         "pcbdoc_path": None, "source_kind": kind}
        self._project = SimpleNamespace(no_auto_bridge=[], variant=None)
        self._loaded_project = None
        self.toasts = _Toasts()
        self.refreshed = 0
        self.runs: list[tuple] = []

    def statusBar(self):  # noqa: N802 - as PdnViewer's
        return self.toasts

    def _refresh_solve_stale_overlay(self):
        self.refreshed += 1

    def _on_solve_requested(self, forced=False, *, design_wait=True):
        self.runs.append((forced, design_wait))


class _FakeLoader:
    """Stands in for fypa.cli.load_design_info; can be held mid-load."""

    def __init__(self, fail: bool = False) -> None:
        self.calls = 0
        self.fail = fail
        self.release = threading.Event()
        self.release.set()
        self.result = SimpleNamespace(extracted=SimpleNamespace())

    def __call__(self, prj, pcb, no_bridge, variant, *, on_stage=None):
        self.calls += 1
        if on_stage is not None:
            on_stage("Reading the board and schematics", 0, 2)
        self.release.wait(5)
        if self.fail:
            raise OSError("the board file is locked")
        return self.result


@pytest.fixture
def loader(monkeypatch):
    fake = _FakeLoader()
    import fypa.cli
    monkeypatch.setattr(fypa.cli, "load_design_info", fake)
    return fake


@pytest.fixture
def prj(tmp_path):
    p = tmp_path / "Board.PrjPcb"
    p.write_text("[Design]\n", encoding="utf-8")
    return p


def _settle(qapp, w, timeout=5.0):
    """Let the load finish and its end reach the GUI thread."""
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        qapp.processEvents()
        if getattr(w, "_design_job", None) is None:
            qapp.processEvents()
            return
        time.sleep(0.01)
    raise AssertionError("the design load did not finish")


def test_the_design_loads_in_the_background_on_a_progress_toast(qapp, loader, prj):
    w = _W(prj)
    assert w._start_background_design_load() is True
    _settle(qapp, w)
    assert w._loaded_project is loader.result
    assert w.refreshed >= 1                       # Run's checks re-run
    texts = [c[1] for c in w.toasts.progress_calls if c[0] == DESIGN_TOAST]
    assert texts[0].startswith("Loading the design's parts and pins")
    assert any("Reading the board and schematics" in t for t in texts)
    # The step count fills the bar.
    assert (DESIGN_TOAST, texts[-1], 0, 2) in w.toasts.progress_calls
    assert w.toasts.ended[-1] == (DESIGN_TOAST, "Parts and pins loaded.", False)
    assert w.runs == []
    # Loaded: nothing more to load.
    assert w._start_background_design_load() is False
    assert loader.calls == 1


def test_run_pressed_while_it_loads_waits_then_carries_on(qapp, loader, prj):
    loader.release.clear()
    w = _W(prj)
    w._start_background_design_load()
    assert w._run_waits_for_design(forced=False) is True
    assert "Run starts when it's ready" in w.toasts.progress_calls[-1][1]
    assert w.runs == []
    loader.release.set()
    _settle(qapp, w)
    assert w._loaded_project is loader.result
    assert w.runs == [(False, False)]            # back to Run, no second wait
    assert w._run_waits_for_design(forced=False) is False


def test_run_pressed_with_no_design_starts_the_load_itself(qapp, loader, prj):
    w = _W(prj)
    assert w._run_waits_for_design(forced=True) is True
    _settle(qapp, w)
    assert w.runs == [(True, False)]             # a Ctrl+click stays forced


def test_a_failed_load_says_why_and_lets_run_go_ahead(qapp, loader, prj):
    loader.fail = True
    w = _W(prj)
    w._run_waits_for_design(forced=False)
    _settle(qapp, w)
    assert w._loaded_project is None
    key, text, always = w.toasts.ended[-1]
    assert key == DESIGN_TOAST and always
    assert text.startswith("Couldn't load the design's parts and pins")
    assert "the board file is locked" in text
    assert w.runs == [(False, False)]
    # Not retried by itself for this result; Run may try again.
    assert w._start_background_design_load() is False
    assert w._start_background_design_load(automatic=False) is True
    _settle(qapp, w)


def test_a_load_for_a_replaced_result_is_not_attached(qapp, loader, prj, monkeypatch):
    loader.release.clear()
    w = _W(prj)
    w._start_background_design_load()
    w.metadata = dict(w.metadata)                # another result on screen
    rescheduled = []
    monkeypatch.setattr(w, "_schedule_background_design_load",
                        lambda: rescheduled.append(1))
    loader.release.set()
    _settle(qapp, w)
    assert w._loaded_project is None
    assert rescheduled == [1]                    # the one on screen loads next


def test_load_parts_and_pins_waits_for_the_running_load(qapp, loader, prj):
    loader.release.clear()
    w = _W(prj)
    w._start_background_design_load()
    threading.Timer(0.2, loader.release.set).start()
    loaded, error = w._load_design_busy(prj, None, "Sources & Sinks")
    assert loaded is loader.result and error == ""
    assert loader.calls == 1
    _settle(qapp, w)


def test_nothing_loads_for_a_gerber_import_or_a_missing_project(qapp, loader, tmp_path, prj):
    assert _W(prj, kind="gerber")._start_background_design_load() is False
    gone = _W(tmp_path / "Gone.PrjPcb")
    assert gone._start_background_design_load() is False
    assert gone._run_waits_for_design(forced=False) is False
    assert _W(None)._start_background_design_load() is False
    assert loader.calls == 0

