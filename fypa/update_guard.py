"""Which other FYPA processes an update would close.

Velopack ends every process that runs from the install folder, without asking
it: a solve in another window, or one started from the command line, would be
lost. So an update is applied only when no other process of this install is
left. What another process is doing is deliberately not asked: one that can't
answer (busy, hung, an older version) could only be guessed at, and the user
has to close an idle one too.

Windows only; standard library only.
"""
from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path


class ProcessesUnknown(RuntimeError):
    """The running programs could not be listed."""


@dataclass(frozen=True)
class Process:
    pid: int
    parent: int
    name: str
    #: ``None`` when Windows would not say.
    path: str | None = None
    command: str | None = None
    #: Start time, in Windows' own units.
    started: int | None = None


_WORKER = re.compile(r'--multiprocessing-fork.*?\bparent_pid=(\d+)')


def blocking(processes: Iterable[Process], root: Path, own_pid: int,
             program: str = "FYPA.exe") -> list[Process]:
    """The processes among *processes* that an update of the install in *root*
    would close and that are not this one's own helpers.

    A process whose path can't be read counts when it has the program's name.
    Worker processes stand for no work of their own: one whose parent runs is
    covered by that parent, one whose parent is gone is left over from a FYPA
    that ended.
    """
    by_pid = {p.pid: p for p in processes}
    prefix = str(root).rstrip("\\/").lower() + "\\"

    def of_install(p: Process) -> bool:
        if p.path is None:
            return p.name.lower() == program.lower()
        return p.path.lower().startswith(prefix)

    def own(p: Process) -> bool:
        seen: set[int] = set()
        while p.pid not in seen:
            if p.pid == own_pid:
                return True
            seen.add(p.pid)
            parent = by_pid.get(p.parent)
            # Windows reuses process ids: a real parent started first.
            if (parent is None or p.started is None or parent.started is None
                    or parent.started > p.started):
                return False
            p = parent
        return False

    def worker(p: Process) -> bool:
        return bool(p.command and _WORKER.search(p.command))

    return [p for p in by_pid.values()
            if of_install(p) and not own(p) and not worker(p)]


def other_processes(root: Path) -> list[Process]:
    """The processes to close before the install in *root* may be updated.
    Raises :class:`ProcessesUnknown` when they can't be listed."""
    import os
    return blocking(running_processes(), root, os.getpid())


def running_processes() -> list[Process]:
    import ctypes
    import sys
    if sys.platform != "win32":
        raise ProcessesUnknown("Only Windows is supported.")
    from ctypes import wintypes

    class Entry(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD),
            ("th32ProcessID", wintypes.DWORD),
            ("th32DefaultHeapID", ctypes.c_size_t),
            ("th32ModuleID", wintypes.DWORD), ("cntThreads", wintypes.DWORD),
            ("th32ParentProcessID", wintypes.DWORD),
            ("pcPriClassBase", wintypes.LONG), ("dwFlags", wintypes.DWORD),
            ("szExeFile", wintypes.WCHAR * 260)]

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    nt = ctypes.WinDLL("ntdll")
    kernel.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    kernel.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    for step in (kernel.Process32FirstW, kernel.Process32NextW):
        step.argtypes = [wintypes.HANDLE, ctypes.POINTER(Entry)]
        step.restype = wintypes.BOOL
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.QueryFullProcessImageNameW.argtypes = [
        wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR,
        ctypes.POINTER(wintypes.DWORD)]
    kernel.GetProcessTimes.argtypes = (
        [wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 4)
    nt.NtQueryInformationProcess.argtypes = [
        wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.ULONG,
        ctypes.POINTER(wintypes.ULONG)]
    nt.NtQueryInformationProcess.restype = ctypes.c_long

    def details(pid: int) -> tuple[str | None, str | None, int | None]:
        handle = kernel.OpenProcess(0x1000, False, pid)  # QUERY_LIMITED_INFORMATION
        if not handle:
            return None, None, None
        try:
            size = wintypes.DWORD(32768)
            text = ctypes.create_unicode_buffer(size.value)
            path = (text.value if kernel.QueryFullProcessImageNameW(
                handle, 0, text, ctypes.byref(size)) else None)
            # ProcessCommandLineInformation: a UNICODE_STRING, then its text.
            data = ctypes.create_string_buffer(70000)
            needed = wintypes.ULONG()
            command = None
            if nt.NtQueryInformationProcess(
                    handle, 60, data, len(data), ctypes.byref(needed)) == 0:
                length = int.from_bytes(data.raw[:2], "little")
                start = 2 * ctypes.sizeof(ctypes.c_void_p)
                command = data.raw[start:start + length].decode("utf-16-le", "replace")
            times = [wintypes.FILETIME() for _ in range(4)]
            started = None
            if kernel.GetProcessTimes(handle, *map(ctypes.byref, times)):
                started = (times[0].dwHighDateTime << 32) | times[0].dwLowDateTime
            return path, command, started
        finally:
            kernel.CloseHandle(handle)

    snapshot = kernel.CreateToolhelp32Snapshot(2, 0)  # TH32CS_SNAPPROCESS
    if not snapshot or snapshot == wintypes.HANDLE(-1).value:
        raise ProcessesUnknown("Windows would not list the running programs.")
    found: list[Process] = []
    try:
        entry = Entry()
        entry.dwSize = ctypes.sizeof(Entry)
        more = kernel.Process32FirstW(snapshot, ctypes.byref(entry))
        while more:
            path, command, started = details(entry.th32ProcessID)
            found.append(Process(entry.th32ProcessID, entry.th32ParentProcessID,
                                 entry.szExeFile, path, command, started))
            more = kernel.Process32NextW(snapshot, ctypes.byref(entry))
    finally:
        kernel.CloseHandle(snapshot)
    if not found:
        raise ProcessesUnknown("Windows listed no running programs.")
    return found
