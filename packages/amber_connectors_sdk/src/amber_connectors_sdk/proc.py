"""Process-control helpers that behave the same on POSIX and Windows (chaos evals, test server fixtures).

A *hard kill* leaves no chance for cleanup handlers (no ``finally``, no ``atexit``). POSIX: ``SIGKILL``
(returncode ``-9``). Windows has no SIGKILL; ``os.kill(pid, 9)`` there is ``TerminateProcess(handle, 9)``
(returncode ``9``), equally uncatchable. A venv ``python.exe`` on Windows is a launcher that spawns the real
interpreter, so a Windows kill must take the whole process tree or the orphan keeps its ports and db files open.
"""
from __future__ import annotations

import os
import signal
import subprocess
import sys

HARD_KILL_RETURNCODE: int = 9 if sys.platform == "win32" else -signal.SIGKILL


def _windows_descendants(pid: int) -> list[int]:
    """Pids of every live descendant of ``pid`` (venv ``python.exe`` is a launcher that spawns the real interpreter)."""
    import ctypes
    from ctypes import wintypes

    class ProcessEntry(ctypes.Structure):
        _fields_ = [("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD), ("th32ProcessID", wintypes.DWORD),
                    ("th32DefaultHeapID", ctypes.c_size_t), ("th32ModuleID", wintypes.DWORD), ("cntThreads", wintypes.DWORD),
                    ("th32ParentProcessID", wintypes.DWORD), ("pcPriClassBase", ctypes.c_long), ("dwFlags", wintypes.DWORD),
                    ("szExeFile", ctypes.c_wchar * 260)]

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    k32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    for fn in (k32.Process32FirstW, k32.Process32NextW):
        fn.argtypes = [wintypes.HANDLE, ctypes.POINTER(ProcessEntry)]
        fn.restype = wintypes.BOOL
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    snap = k32.CreateToolhelp32Snapshot(2, 0)  # TH32CS_SNAPPROCESS
    children: dict[int, list[int]] = {}
    try:
        entry = ProcessEntry()
        entry.dwSize = ctypes.sizeof(ProcessEntry)
        ok = k32.Process32FirstW(snap, ctypes.byref(entry))
        while ok:
            children.setdefault(entry.th32ParentProcessID, []).append(entry.th32ProcessID)
            ok = k32.Process32NextW(snap, ctypes.byref(entry))
    finally:
        k32.CloseHandle(snap)
    out, todo = [], [pid]
    while todo:
        for child in children.get(todo.pop(), []):
            if child != pid and child not in out:
                out.append(child)
                todo.append(child)
    return out


def hard_kill(pid: int) -> None:
    """Uncatchable kill: no handlers, no ``finally``, no atexit. On Windows the whole process tree dies."""
    if sys.platform != "win32":
        os.kill(pid, signal.SIGKILL)
        return
    descendants = _windows_descendants(pid)
    os.kill(pid, 9)  # TerminateProcess(handle, 9)
    for child in descendants:
        try:
            os.kill(child, 9)
        except OSError:
            pass  # already gone


def terminate_tree(proc: subprocess.Popen) -> None:
    """``proc.terminate()`` on POSIX (SIGTERM, graceful); on Windows the launcher and its children all die."""
    if sys.platform == "win32":
        hard_kill(proc.pid)
    else:
        proc.terminate()


def kill_tree(proc: subprocess.Popen) -> None:
    """``proc.kill()`` that also takes Windows launcher children."""
    if sys.platform == "win32":
        hard_kill(proc.pid)
    else:
        proc.kill()
