"""The update prompt, its choices, and what holds an update back."""
from __future__ import annotations

import sys
import time

import pytest

pytest.importorskip("PySide6")

from fypa import update_guard, updates  # noqa: E402

NEW = updates.Update("2.0.0", "1.0.0", False, 345_000_000, "Notes")
OLD = updates.Update("0.9.0", "1.0.0", True, 345_000_000, "Notes")


@pytest.fixture(scope="module")
def qapp():
    import os
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication
    yield QApplication.instance() or QApplication([])


@pytest.fixture(autouse=True)
def _without_the_test_runners_threads(monkeypatch):
    """Hide the thread through which pytest -n talks to each of its workers. It
    never ends and FYPA has none like it, so it would count as work."""
    def of_the_runner(frame):
        while frame is not None:
            if frame.f_globals.get("__name__", "").startswith("execnet."):
                return True
            frame = frame.f_back
        return False
    real = sys._current_frames
    monkeypatch.setattr(sys, "_current_frames", lambda: {
        ident: frame for ident, frame in real().items() if not of_the_runner(frame)})


@pytest.fixture
def ui(qapp, monkeypatch, tmp_path):
    """update_ui in an installed FYPA with nothing else running. Everything
    that would show a dialog or leave the program records itself instead."""
    from fypa.viewer import heap, update_ui
    events: list = []
    monkeypatch.setattr(updates, "is_installed", lambda: True)
    monkeypatch.setattr(updates, "install_root", lambda: tmp_path)
    monkeypatch.setattr(updates, "check", lambda channel: NEW)
    monkeypatch.setattr(updates, "apply_after_exit",
                        lambda channel, update: events.append(("apply", channel, update.version)))
    monkeypatch.setattr(update_guard, "other_processes", lambda root: [])
    monkeypatch.setattr(update_ui, "_own_work", lambda: False)
    monkeypatch.setattr(update_ui.UpdateSession, "_message",
                        lambda self, parent, text, **k: events.append(("message", text)))
    monkeypatch.setattr(update_ui.QApplication, "closeAllWindows",
                        lambda: events.append(("close windows",)))
    monkeypatch.setattr(heap, "top_level_widgets", list)
    monkeypatch.setattr(qapp, "exit", lambda code=0: events.append(("exit",)), raising=False)
    update_ui.events = events
    yield update_ui
    del update_ui.events


@pytest.fixture
def session(ui):
    s = ui.UpdateSession()
    yield s
    s._timer.stop()


def _answer(ui, monkeypatch, choice):
    """Answer every prompt with *choice*; returns the updates offered."""
    offered: list[str] = []

    def run(prompt):
        offered.append(prompt.summary.text())
        prompt._choose(choice)

    monkeypatch.setattr(ui.UpdatePrompt, "exec", run)
    return offered


def _wait(qapp, done):
    end = time.monotonic() + 10
    while not done() and time.monotonic() < end:
        qapp.processEvents()
        time.sleep(0.01)
    assert done()


def _automatic(session, qapp):
    session._automatic_check()
    _wait(qapp, lambda: not session._tasks)


# --- the prompt ---------------------------------------------------------------

def test_prompt_shows_what_and_how_big(ui):
    channel = updates.CHANNELS["stable"]
    prompt = ui.UpdatePrompt(None, NEW, channel)
    assert "v2.0.0" in prompt.summary.text() and "v1.0.0" in prompt.summary.text()
    assert "345 MB" in prompt.size_label.text() and "Stable" in prompt.size_label.text()
    assert {b.text() for b in prompt.buttons.values()} == {
        "Update and restart", "Later", "Skip this version"}
    prompt.reject()                     # Esc or the window's X
    assert prompt.choice == ui.LATER


def test_update_prompt_preserves_emoji_headings(ui):
    notes = ("🚀 What's new in FYPA v2.0.0\n\n"
             "⚠️ Before you upgrade\n- Settings: Save a copy.\n\n"
             "✨ New features\n- Layout checks: Check board geometry.\n\n"
             "🔧 Improvements\n- Reports: Choose the output folder.\n\n"
             "🐛 Fixes\n- Imports: Keep layer names.\n\n"
             "📚 Examples and tutorials\n- Boards: Try the new example.")
    update = updates.Update("2.0.0", "1.0.0", False, 1, notes)
    prompt = ui.UpdatePrompt(None, update, updates.CHANNELS["stable"])
    assert prompt.notes.toPlainText() == notes


def test_release_notes_are_text_only(ui):
    evil = "<img src='file://server/x'><a href='http://x'>go</a>\n![i](file:///c:/x)"
    prompt = ui.UpdatePrompt(None, updates.Update("<b>2</b>", "1", False, 1, evil),
                             updates.CHANNELS["stable"])
    assert prompt.notes.toPlainText() == evil and prompt.notes.isReadOnly()
    assert prompt.summary.textFormat() == ui.Qt.TextFormat.PlainText
    long = ui.UpdatePrompt(None, updates.Update("2", "1", False, 1, "x" * 10**6),
                           updates.CHANNELS["stable"])
    assert len(long.notes.toPlainText()) < 20_010


def test_going_back_names_both_versions_and_defaults_to_keeping(ui):
    prompt = ui.UpdatePrompt(None, OLD, updates.CHANNELS["stable"])
    assert prompt.buttons[ui.UPDATE].text() == "Go back to v0.9.0"
    assert prompt.buttons[ui.LATER].text() == "Keep v1.0.0"
    assert prompt.buttons[ui.LATER].isDefault() and ui.SKIP not in prompt.buttons


# --- the automatic check ------------------------------------------------------

def test_later_is_asked_again_the_next_day(ui, session, qapp, monkeypatch):
    from fypa.viewer import prefs
    offered = _answer(ui, monkeypatch, ui.LATER)
    _automatic(session, qapp)
    _automatic(session, qapp)
    assert len(offered) == 1
    prefs.save_offered_update(NEW.version, time.time() - 25 * 3600)
    _automatic(session, qapp)
    assert len(offered) == 2
    prefs.save_offered_update(NEW.version, time.time() + 25 * 3600)
    _automatic(session, qapp)           # the clock was changed
    assert len(offered) == 3


def test_a_release_is_found_at_the_next_start(ui, session, qapp, monkeypatch):
    """Not a day after the last check: 2.0.1 came out two hours after 2.0.0."""
    offered = _answer(ui, monkeypatch, ui.LATER)
    monkeypatch.setattr(updates, "check", lambda channel: None)
    _automatic(session, qapp)
    assert offered == []
    monkeypatch.setattr(updates, "check", lambda channel: NEW)
    _automatic(session, qapp)
    assert len(offered) == 1
    newer = updates.Update("2.0.1", "1.0.0", False, 1, "")
    monkeypatch.setattr(updates, "check", lambda channel: newer)
    _automatic(session, qapp)
    assert len(offered) == 2


def test_a_waiting_prompt_is_dropped_once_offered_elsewhere(
        ui, session, qapp, monkeypatch):
    from fypa.viewer import prefs
    working = ["a run"]
    monkeypatch.setattr(ui, "_own_work", lambda: working[0])
    monkeypatch.setattr(ui, "_RETRY_PROMPT_MS", 10)
    session._timer.setInterval(5)
    offered = _answer(ui, monkeypatch, ui.LATER)
    session._prompt_when_idle(NEW, "stable")
    prefs.save_offered_update(NEW.version, time.time())     # another window
    working[0] = ""
    _wait(qapp, lambda: not session._tasks)
    assert offered == []


def test_automatic_check_can_be_switched_off(ui, session, qapp, monkeypatch):
    from fypa.viewer import prefs
    offered = _answer(ui, monkeypatch, ui.LATER)
    prefs.save_update_auto_check(False)
    _automatic(session, qapp)
    assert offered == []


def test_a_copy_that_is_not_installed_never_checks(ui, session, monkeypatch):
    monkeypatch.setattr(updates, "is_installed", lambda: False)
    monkeypatch.setattr(ui.QTimer, "singleShot",
                        lambda *a: pytest.fail("scheduled a check"))
    session.start_automatic()
    session.check_now(None)
    assert "doesn't update itself" in ui.events[-1][1]


def test_automatic_check_fails_quietly(ui, session, qapp, monkeypatch):
    def offline(channel):
        raise RuntimeError("no network")
    monkeypatch.setattr(updates, "check", offline)
    offered = _answer(ui, monkeypatch, ui.LATER)
    _automatic(session, qapp)
    assert offered == [] and ui.events == []


def test_automatic_check_never_offers_an_older_version(ui, session, qapp, monkeypatch):
    monkeypatch.setattr(updates, "check", lambda channel: OLD)
    offered = _answer(ui, monkeypatch, ui.UPDATE)
    _automatic(session, qapp)
    assert offered == [] and ui.events == []


def test_the_prompt_waits_for_a_running_solve(ui, session, qapp, monkeypatch):
    working = [True]
    monkeypatch.setattr(ui, "_own_work", lambda: working[0])
    monkeypatch.setattr(ui, "_RETRY_PROMPT_MS", 10)
    session._timer.setInterval(5)
    offered = _answer(ui, monkeypatch, ui.LATER)
    session._prompt_when_idle(NEW, "stable")
    for _ in range(5):
        qapp.processEvents()
        time.sleep(0.02)
    assert offered == []
    working[0] = False
    _wait(qapp, lambda: offered)


# --- skip, and the manual check -----------------------------------------------

def test_skip_hides_one_version_from_the_automatic_check_only(
        ui, session, qapp, monkeypatch):
    from fypa.viewer import prefs
    offered = _answer(ui, monkeypatch, ui.SKIP)
    _automatic(session, qapp)
    assert prefs.load_skipped_update() == "2.0.0"
    prefs.save_offered_update("", 0)
    _automatic(session, qapp)
    assert len(offered) == 1
    session.check_now(None)             # asked for: offered again
    _wait(qapp, lambda: len(offered) == 2)
    newer = updates.Update("2.0.1", "1.0.0", False, 1, "")
    monkeypatch.setattr(updates, "check", lambda channel: newer)
    prefs.save_offered_update("", 0)
    _automatic(session, qapp)
    assert len(offered) == 3 and ("apply", "stable", "2.0.0") not in ui.events


def test_manual_check_reports_up_to_date_and_errors(ui, session, qapp, monkeypatch):
    monkeypatch.setattr(updates, "check", lambda channel: None)
    session.check_now(None)
    _wait(qapp, lambda: ui.events)
    assert "up to date on the Stable channel" in ui.events[0][1]

    def offline(channel):
        raise RuntimeError("no network")
    monkeypatch.setattr(updates, "check", offline)
    session.check_now(None)
    _wait(qapp, lambda: len(ui.events) == 2)
    assert "couldn't check" in ui.events[1][1]


def test_the_check_uses_the_chosen_channel(ui, session, qapp, monkeypatch):
    from fypa.viewer import prefs
    asked = []
    monkeypatch.setattr(updates, "check", asked.append)
    prefs.save_update_channel("commit")
    session.check_now(None)
    _wait(qapp, lambda: ui.events)
    prefs.save_update_channel("nonsense")
    assert asked == ["commit"] and prefs.load_update_channel() == "stable"


# --- installing ---------------------------------------------------------------

@pytest.fixture
def downloads(ui, monkeypatch):
    made = []
    monkeypatch.setattr(ui.UpdateSession, "_download",
                        lambda self, parent, update, channel: made.append(update) or True)
    return made


def test_update_closes_the_windows_then_hands_over_and_exits(ui, session, downloads):
    assert session._install(None, NEW, "stable")
    assert ui.events == [("close windows",), ("apply", "stable", "2.0.0"), ("exit",)]


def test_nothing_is_downloaded_while_blocked(ui, session, downloads, monkeypatch):
    monkeypatch.setattr(ui.UpdateSession, "_clear", lambda self, parent: False)
    assert not session._install(None, NEW, "stable")
    assert downloads == [] and ui.events == []


@pytest.mark.parametrize("cleared", [[True, False], [True, True, False]])
def test_work_started_later_still_blocks(ui, session, downloads, monkeypatch, cleared):
    """After the download, and after saving."""
    monkeypatch.setattr(ui.UpdateSession, "_clear", lambda self, parent: cleared.pop(0))
    assert not session._install(None, NEW, "stable")
    assert ui.events == [] and cleared == []


def test_a_window_opened_at_the_last_moment_stops_the_hand_over(
        ui, session, downloads, monkeypatch):
    reasons = ["", "", "", "Another FYPA window is running."]
    monkeypatch.setattr(ui, "blockers", lambda: reasons.pop(0))
    session._install(None, NEW, "stable")
    assert [e[0] for e in ui.events] == ["close windows", "message", "exit"]


def test_a_cancelled_save_stops_the_update(ui, session, downloads, monkeypatch):
    from types import SimpleNamespace

    from fypa.viewer import heap
    from fypa.viewer import session as viewer_session
    window = SimpleNamespace(isVisible=lambda: True)
    monkeypatch.setattr(heap, "top_level_widgets", lambda: [window, window])
    asked = []
    monkeypatch.setattr(viewer_session, "_confirm_replace_project",
                        lambda w, **k: asked.append(k["title"]) or False)
    assert not session._install(None, NEW, "stable")
    assert asked == ["Save before updating?"] and ui.events == []


@pytest.mark.parametrize("done, total, speed, text", [
    (0, 345_000_000, None, "0.0 MB of 345 MB"),
    (84_200_000, 345_000_000, 12_300_000,
     "84.2 MB of 345 MB, 12.3 MB/s, about 21 seconds left"),
    (84_200_000, 345_000_000, 850_000,
     "84.2 MB of 345 MB, 850 KB/s, about 5 minutes left"),
    (344_900_000, 345_000_000, 12_300_000,
     "344.9 MB of 345 MB, 12.3 MB/s, about 1 second left"),
    (84_200_000, 345_000_000, 0, "84.2 MB of 345 MB, 0 KB/s"),
    (200_000, 700_000, 100_000, "200 KB of 700 KB, 100 KB/s, about 5 seconds left")])
def test_download_text(ui, done, total, speed, text):
    assert ui._download_text(updates.Progress(done, total), speed) == text


def test_speed_is_the_recent_average(ui):
    speed = ui._Speed()
    assert speed.add(0.0, 0) is None and speed.add(0.5, 50) is None
    assert speed.add(1.0, 100) == 100
    for second in range(2, 11):
        rate = speed.add(second, 100 + 1000 * (second - 1))
    assert rate == 1000                 # the slow start is forgotten
    for second in range(11, 17):
        rate = speed.add(second, 9100)
    assert rate == 0                    # stalled
    assert speed.add(17, 5) is None     # started again


def test_download_window_shows_amount_then_preparing(ui, session, monkeypatch):
    from PySide6.QtWidgets import QProgressDialog

    from fypa.viewer import heap

    seen = []
    steps = [("progress", updates.Progress(100_000_000, 200_000_000)),
             ("progress", updates.Progress(200_000_000, 200_000_000)),
             ("done", None)]

    class Fake:
        def poll(self):
            window = next(w for w in heap.all_widgets()
                          if isinstance(w, QProgressDialog) and w.isVisible())
            seen.append((window.labelText(), window.maximum(), window.value()))
            return [steps.pop(0)] if steps else []

        def close(self):
            seen.append("closed")

    monkeypatch.setattr(updates, "Download", lambda channel, update: Fake())
    monkeypatch.setattr(ui, "_POLL_MS", 5)
    session._timer.setInterval(5)
    assert session._download(None, NEW, "stable") is True
    assert seen[1] == ("Downloading FYPA v2.0.0…\n100.0 MB of 200 MB", 100, 50)
    assert seen[2][:2] == ("Preparing FYPA v2.0.0…\n200 MB downloaded", 0)
    assert seen[-1] == "closed" and ui.events == []


def test_blockers_explain_themselves(ui, monkeypatch):
    assert ui.blockers() == ""
    one = update_guard.Process(5, 1, "FYPA.exe")
    monkeypatch.setattr(update_guard, "other_processes", lambda root: [one])
    assert "Another FYPA window or command is running" in ui.blockers()
    monkeypatch.setattr(update_guard, "other_processes", lambda root: [one, one])
    assert "2 other FYPA windows" in ui.blockers()

    def unknown(root):
        raise update_guard.ProcessesUnknown("no")
    monkeypatch.setattr(update_guard, "other_processes", unknown)
    assert "could not tell" in ui.blockers()
    monkeypatch.setattr(ui, "_own_work", lambda: True)
    assert "still working" in ui.blockers()


def _ticks(when):
    """A local time in Windows' units."""
    return round((when.timestamp() + 11_644_473_600) * 1e7)


def _process(pid=20, command="FYPA.exe", hour=8, day=24):
    from datetime import datetime
    return update_guard.Process(pid, 1, "FYPA.exe", "x", command,
                                _ticks(datetime(2026, 12, day, hour, 36)))


@pytest.mark.parametrize("process, titles, text", [
    (_process(), ["FYPA"], '"FYPA" (a window with no design open), opened at 08:36'),
    (_process(day=9), ["FYPA -- Mezz"],
     '"FYPA -- Mezz", opened on 9 December 2026 at 08:36'),
    (_process(), ["FYPA -- a\n b", "Plot", "Plot"], '"FYPA -- a b", "Plot", opened at 08:36'),
    (_process(), [""], "a window without a title, opened at 08:36"),
    (_process(), ["x" * 300], '"' + "x" * 100 + '…", opened at 08:36'),
    (_process(command=r'"C:\my dir\FYPA.exe" solve C:\secret\a.PrjPcb'), [],
     'FYPA.exe, command "solve", running in the background with no window, '
     "started at 08:36 (process ID 20 in Task Manager)"),
    (_process(), None, "FYPA.exe, started at 08:36 (process ID 20 in Task Manager)"),
    (update_guard.Process(20, 1, "FYPA.exe"), ["FYPA -- Mezz"], '"FYPA -- Mezz"'),
    (update_guard.Process(20, 1, "FYPA.exe"), None,
     "FYPA.exe (process ID 20 in Task Manager)")])
def test_what_holds_the_update_back_is_named(ui, process, titles, text):
    from datetime import datetime
    assert ui._describe(process, titles, datetime(2026, 12, 24, 9)) == text


def test_a_long_list_is_cut_short(ui, monkeypatch):
    monkeypatch.setattr(update_guard, "windows_of", lambda pids: [])
    text = ui._others_text([_process(pid) for pid in range(20, 27)])
    assert text.count("process ID") == 5 and "- and 2 more" in text
    assert text.window is None


def test_windows_that_cannot_be_listed_still_block(ui, monkeypatch):
    def fail(pids):
        raise OSError("no")
    monkeypatch.setattr(update_guard, "windows_of", fail)
    monkeypatch.setattr(update_guard, "other_processes", lambda root: [_process()])
    text = ui.blockers()
    assert "process ID 20" in text and "no window" not in text
    assert text.window is None


@pytest.fixture
def held_back(ui, monkeypatch):
    """One other process, whose window has HTML in its title."""
    from datetime import datetime
    window = update_guard.Window(7, 20, "<b>FYPA</b>")
    others = [_process()]

    class Clock(datetime):
        """The day _process() started, so its message gives no date."""
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 12, 24, 9)

    monkeypatch.setattr(ui, "datetime", Clock)
    monkeypatch.setattr(update_guard, "other_processes", lambda root: list(others))
    monkeypatch.setattr(update_guard, "windows_of", lambda pids: [window])
    return others


def _click(monkeypatch, steps):
    """Run a message box for real, clicking the buttons in *steps*; returns
    the text shown, before each click."""
    from PySide6.QtCore import QTimer
    from PySide6.QtWidgets import QMessageBox
    shown = []
    real = QMessageBox.exec

    def run(box):
        def step():
            shown.append((box.text(), box.informativeText()))
            name = steps.pop(0)
            next(b for b in box.buttons() if b.text() == name).click()
            if box.isVisible():
                QTimer.singleShot(0, step)
        QTimer.singleShot(0, step)
        return real(box)

    monkeypatch.setattr(QMessageBox, "exec", run)
    return shown


def test_show_that_window_leaves_the_dialog_open(ui, session, held_back, monkeypatch):
    from PySide6.QtGui import Qt
    showed = []
    monkeypatch.setattr(update_guard, "show_window",
                        lambda w: showed.append(w.handle) or len(showed) == 1)
    steps = ["Show that window", "Show that window", "Cancel update"]
    shown = _click(monkeypatch, steps)
    assert session._clear(None) is False
    assert showed == [7, 7] and steps == []
    # Shown as text, not as HTML.
    assert "<b>FYPA</b>" in shown[0][0] and not Qt.mightBeRichText(shown[0][0])
    assert shown[1][1] == "" and "couldn't show" in shown[2][1]


def test_try_again_says_that_it_looked_again(ui, session, held_back, monkeypatch):
    steps = ["Try again", "Cancel update"]
    shown = _click(monkeypatch, steps)
    assert session._clear(None) is False
    assert "Checked again" not in shown[0][0]
    assert "Checked again at" in shown[1][0] and "opened at 08:36" in shown[1][0]


def test_try_again_goes_on_once_the_window_is_closed(ui, session, held_back, monkeypatch):
    from PySide6.QtWidgets import QMessageBox
    shown = _click(monkeypatch, ["Try again"])
    run = QMessageBox.exec
    monkeypatch.setattr(QMessageBox, "exec", lambda box: (run(box), held_back.clear()))
    assert session._clear(None) is True and len(shown) == 1


def test_no_show_button_without_a_window(ui, session, held_back, monkeypatch):
    from PySide6.QtWidgets import QMessageBox
    monkeypatch.setattr(update_guard, "windows_of", lambda pids: [])
    names = []
    monkeypatch.setattr(QMessageBox, "exec",
                        lambda box: names.extend(b.text() for b in box.buttons()))
    assert session._clear(None) is False
    assert sorted(names) == ["Cancel update", "Try again"]


@pytest.mark.parametrize("kind", ["QThread", "QThreadPool", "threading"])
def test_any_background_task_counts_as_work(qapp, kind):
    import gc
    import threading

    from PySide6.QtCore import QThread, QThreadPool

    from fypa.viewer.update_ui import _own_work
    running, stop = threading.Event(), threading.Event()

    def work():
        running.set()
        stop.wait(20)

    class Worker(QThread):
        def run(self):
            work()

    _wait(qapp, lambda: not _own_work())
    worker = None
    if kind == "QThread":
        worker = Worker()
        worker.start()
    elif kind == "QThreadPool":
        QThreadPool.globalInstance().start(work)
    else:
        threading.Thread(target=work, daemon=True).start()
    try:
        assert running.wait(10)
        gc.freeze()                     # as after every load and solve
        assert _own_work()
    finally:
        gc.unfreeze()
        stop.set()
        if worker is not None:
            assert worker.wait(5000)
    _wait(qapp, lambda: not _own_work())


def test_a_pool_that_is_kept_for_later_is_not_work(qapp):
    """The viewer keeps its worker process pools open while it runs."""
    import multiprocessing
    from concurrent.futures import ProcessPoolExecutor

    from fypa.viewer.update_ui import _own_work
    with ProcessPoolExecutor(1, multiprocessing.get_context("spawn")) as pool:
        job = pool.submit(time.sleep, 1)
        assert _own_work()
        job.result(60)
        _wait(qapp, lambda: not _own_work())


def test_the_update_check_itself_is_not_work(qapp, monkeypatch):
    import threading

    from fypa.viewer import update_ui
    _wait(qapp, lambda: not update_ui._own_work())
    stop, running = threading.Event(), threading.Event()

    def slow_check(channel):
        running.set()
        stop.wait(20)

    monkeypatch.setattr(updates, "check", slow_check)
    check = update_ui.UpdateSession()
    check._check("stable", lambda *a: None)
    try:
        assert running.wait(10)
        assert not update_ui._own_work()
    finally:
        stop.set()
        check._timer.stop()


# --- the download dialog, and Settings ----------------------------------------

class FakeDownload:
    def __init__(self, messages):
        self.messages, self.closed = messages, False

    def poll(self):
        return [self.messages.pop(0)] if self.messages else []

    def close(self):
        self.closed = True


@pytest.mark.parametrize("messages, ok, says", [
    ([("progress", 100), ("progress", 5), ("done", None)], True, 0),
    ([("progress", 5), ("error", "disk full")], False, 1)])
def test_download_dialog(ui, session, monkeypatch, messages, ok, says):
    fake = FakeDownload(messages)
    monkeypatch.setattr(updates, "Download", lambda channel, update: fake)
    monkeypatch.setattr(ui, "_POLL_MS", 5)
    session._timer.setInterval(5)
    assert session._download(None, NEW, "stable") is ok
    assert fake.closed and len(ui.events) == says


def test_download_can_be_cancelled(ui, session, qapp, monkeypatch):
    from PySide6.QtCore import QTimer
    from PySide6.QtWidgets import QProgressDialog

    from fypa.viewer.heap import all_widgets
    fake = FakeDownload([])
    monkeypatch.setattr(updates, "Download", lambda channel, update: fake)
    QTimer.singleShot(50, lambda: next(
        w for w in all_widgets()
        if isinstance(w, QProgressDialog) and w.isVisible()).cancel())
    assert session._download(None, NEW, "stable") is False
    assert fake.closed and ui.events == []


@pytest.mark.parametrize("installed", [True, False])
def test_settings_page(ui, monkeypatch, installed):
    from PySide6.QtWidgets import QCheckBox, QComboBox

    from fypa.viewer import prefs
    monkeypatch.setattr(updates, "is_installed", lambda: installed)
    box = ui.build_update_settings_box(None)
    combo = box.findChild(QComboBox, "updateChannel")
    auto = box.findChild(QCheckBox, "updateAutoCheck")
    assert [combo.itemText(i) for i in range(combo.count())] == [
        "Stable", "Pre-release", "Latest commit"]
    assert combo.currentData() == "stable" and auto.isChecked()
    assert combo.isEnabled() is installed and auto.isEnabled() is installed
    combo.setCurrentIndex(2)
    auto.setChecked(False)
    assert prefs.load_update_channel() == "commit"
    assert prefs.load_update_auto_check() is False
