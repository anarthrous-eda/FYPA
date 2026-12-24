"""Which processes hold an update back."""
import os
import subprocess
import sys
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from fypa.update_guard import (
    Process,
    Window,
    blocking,
    running_processes,
    show_window,
    windows_of,
)

ROOT = Path(r"C:\Users\x\AppData\Local\Anarthrous.FYPA")
EXE = str(ROOT) + r"\current\FYPA.exe"
FORK = '"FYPA.exe" "--multiprocessing-fork" "parent_pid={}" "pipe_handle=8"'


def P(pid, parent=1, path=EXE, command="FYPA.exe", started=None, name="FYPA.exe"):
    return Process(pid, parent, name, path, command, pid if started is None else started)


def pids(*processes):
    return [p.pid for p in blocking([P(1, 0, r"C:\Windows\explorer.exe",
                                       name="explorer.exe"), *processes], ROOT, 10)]


def test_alone_with_its_own_workers():
    assert pids(P(10), P(11, 10, command=FORK.format(10)),
                P(12, 11, str(ROOT) + r"\Update.exe", name="Update.exe")) == []


def test_another_window_or_command_blocks_once():
    assert pids(P(10), P(20), P(21, 20, command=FORK.format(20))) == [20]
    assert pids(P(10), P(20, command="FYPA.exe solve a b")) == [20]


def test_a_worker_left_by_a_dead_window_does_not_block():
    assert pids(P(10), P(30, 29, command=FORK.format(29))) == []


def test_fypa_elsewhere_does_not_block():
    other = r"C:\Users\x\AppData\Local\Anarthrous.FYPA.Other\current\FYPA.exe"
    assert pids(P(10), P(20, path=other), P(21, path=r"D:\FYPA\FYPA.exe")) == []


def test_the_path_is_compared_without_case():
    assert pids(P(10), P(20, path=EXE.upper())) == [20]


def test_an_unreadable_process_with_fypas_name_blocks():
    assert pids(P(10), P(20, path=None, command=None)) == [20]
    assert pids(P(10), P(20, path=None, command=None, name="svchost.exe")) == []


def test_a_reused_parent_id_does_not_make_a_stranger_our_own():
    # 20 is older than 10, so 10 can't have started it.
    assert pids(P(10, started=50), P(20, 10, started=40)) == [20]


@pytest.mark.skipif(sys.platform != "win32", reason="Windows only")
def test_real_processes_are_read():
    child = subprocess.Popen([sys.executable, "-c", "input()", "marker-argument"],
                             stdin=subprocess.PIPE)
    try:
        listed = {p.pid: p for p in running_processes()}
        me, it = listed[os.getpid()], listed[child.pid]
        assert me.path and me.started
        assert it.parent == me.pid and it.started >= me.started
        assert "marker-argument" in it.command
    finally:
        child.communicate(b"\n")


@pytest.mark.parametrize("command, name", [
    (r'"C:\my solve dir\FYPA.exe" solve "C:\a b\x.PrjPcb" out.pkl', "solve"),
    (r"C:\FYPA\FYPA.exe --debug export-z x.pkl", "export-z"),
    (r'"C:\FYPA\FYPA.exe" ', ""),
    (r'"C:\FYPA\FYPA.exe" C:\boards\x.PrjPcb', ""),
    (None, "")])
def test_subcommand(command, name):
    assert P(20, command=command).subcommand() == name


def test_start_time():
    when = datetime(2026, 12, 24, 8, 36, 24)
    ticks = round((when.timestamp() + 11_644_473_600) * 1e7)
    assert abs(P(20, started=ticks).start_time() - when) < timedelta(seconds=1)
    assert Process(20, 1, "FYPA.exe").start_time() is None
    assert P(20, started=2 ** 63).start_time() is None


def test_no_windows_to_look_for():
    assert windows_of([]) == []


@pytest.mark.skipif(os.name != "nt", reason="Windows only")
def test_a_real_window_is_found_and_one_that_is_gone_is_not_shown():
    # Minimised and never activated, so that a test run steals no focus.
    code = ("import tkinter as t; r = t.Tk(); r.title('marker <b>'); r.iconify();"
            "r.update(); print('up', flush=True); input()")
    child = subprocess.Popen([sys.executable, "-c", code], stdin=subprocess.PIPE,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        if child.stdout.readline().strip() != b"up":
            pytest.skip("no tkinter window here")
        me = {p.pid: p for p in running_processes()}
        # A virtual environment's python.exe runs the real one as its child.
        ours = {p.pid for p in me.values() if child.pid in (p.pid, p.parent)}
        found = windows_of(ours)
        assert [w.title for w in found] == ["marker <b>"]
        # The window of another process than the one it was listed for.
        assert not show_window(Window(found[0].handle, os.getpid(), ""))
    finally:
        child.communicate(b"\n")
    assert not show_window(found[0])
