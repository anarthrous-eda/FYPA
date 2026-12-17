"""A late native thread must finish before global solver locks are replaced."""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import Mock

import pytest


@pytest.mark.parametrize("outcome", ["reaped", "race", "pending"])
def test_cancel_resets_once_after_the_thread_has_stopped(monkeypatch, outcome):
    pytest.importorskip("PySide6")
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtCore import QObject, Signal
    from PySide6.QtWidgets import QApplication

    from fypa.viewer import session, solve_worker
    from pdnsolver import solver

    class Worker(QObject):
        finished = Signal()

        def __init__(self):
            super().__init__()
            self.finished.connect(lambda: None)
            self.running = True
            self.terminate = Mock()
            self.requestInterruption = Mock()

        def wait(self, ms):
            if ms == 1500:
                return False
            assert ms == 2000
            self.running = outcome == "pending"
            return outcome == "reaped"

        def isRunning(self):
            return self.running

    app = QApplication.instance() or QApplication([])
    worker = Worker()
    owner = SimpleNamespace(_solve_worker=worker)
    calls = []

    def reset():
        calls.append(worker.isRunning())

    monkeypatch.setattr(solver, "force_reset_caches_after_terminate", reset)
    monkeypatch.setattr(solver, "cancel_active_mesh_pool", lambda: None)
    monkeypatch.setattr(solve_worker, "_retire_thread", lambda w: None)
    try:
        solve_worker._abort_solve_worker(owner)
        assert owner._solve_worker is None
        worker.terminate.assert_called_once()
        if outcome == "pending":
            assert not calls
            assert session._any_solve_running(owner)
            blocked = SimpleNamespace(failed=Mock())
            solve_worker._SolveWorker.run(blocked)
            blocked.failed.emit.assert_called_once()
            worker.running = False
        # A delayed event can arrive after the synchronous race check.
        worker.finished.emit()
        app.processEvents()
        assert calls == [False]
        assert not session._any_solve_running(owner)
    finally:
        session._TERMINATING_SOLVERS.discard(worker)
