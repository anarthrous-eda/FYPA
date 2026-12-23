"""Which processes hold an update back."""
import os
import subprocess
import sys
from pathlib import Path

import pytest

from fypa.update_guard import Process, blocking, running_processes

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
