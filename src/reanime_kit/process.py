"""Freezing, resuming and stopping the process of a download, with everything it started.

On Windows the venv's ``python.exe`` is a launcher that runs the real interpreter as a child: that
child is the one downloading, so every call here works on the whole tree of processes.
"""

import os
import signal
import subprocess
from pathlib import Path

from .errors import ReanimeError

#: The module the download process runs. Its name is in the command line, which is how a process
#: left behind by an earlier run is recognised.
RUNNER_MODULE = "reanime_kit._runner"


def process_tree(pid: int) -> list[int]:
    """``pid`` and all the processes it started, children first (Windows)."""
    import ctypes
    from ctypes import wintypes

    class ProcessEntry(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD),
            ("cntUsage", wintypes.DWORD),
            ("th32ProcessID", wintypes.DWORD),
            ("th32DefaultHeapID", ctypes.c_size_t),
            ("th32ModuleID", wintypes.DWORD),
            ("cntThreads", wintypes.DWORD),
            ("th32ParentProcessID", wintypes.DWORD),
            ("pcPriClassBase", ctypes.c_long),
            ("dwFlags", wintypes.DWORD),
            ("szExeFile", ctypes.c_wchar * 260),
        ]

    snapshot_process = 0x00000002
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    snapshot = kernel32.CreateToolhelp32Snapshot(snapshot_process, 0)
    if not snapshot or snapshot == wintypes.HANDLE(-1).value:
        return [pid]
    children: dict[int, list[int]] = {}
    try:
        entry = ProcessEntry()
        entry.dwSize = ctypes.sizeof(ProcessEntry)
        found = kernel32.Process32FirstW(snapshot, ctypes.byref(entry))
        while found:
            children.setdefault(entry.th32ParentProcessID, []).append(entry.th32ProcessID)
            found = kernel32.Process32NextW(snapshot, ctypes.byref(entry))
    finally:
        kernel32.CloseHandle(snapshot)
    tree: list[int] = []

    def walk(current: int) -> None:
        for child in children.get(current, []):
            if child != current and child not in tree:
                walk(child)
        tree.append(current)

    walk(pid)
    return tree


def suspend(pid: int, resume: bool = False) -> None:
    """Freezes (or, with ``resume``, resumes) every thread of a process and of what it started.
    Windows has no signal for it, so the native calls are used. A frozen download keeps what it has
    already saved. Raises ``ReanimeError("process_gone")`` when there was nothing to freeze."""
    if os.name != "nt":
        os.kill(pid, signal.SIGCONT if resume else signal.SIGSTOP)
        return
    import ctypes

    process_suspend_resume = 0x0800
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    ntdll = ctypes.WinDLL("ntdll")
    done = 0
    for target in process_tree(pid):
        handle = kernel32.OpenProcess(process_suspend_resume, False, target)
        if not handle:
            continue  # ended in between
        try:
            call = ntdll.NtResumeProcess if resume else ntdll.NtSuspendProcess
            if call(handle) == 0:
                done += 1
        finally:
            kernel32.CloseHandle(handle)
    if done == 0:
        raise ReanimeError("process_gone")


def stop(process: subprocess.Popen) -> None:
    """Stops a process and anything it started, even while it is frozen."""
    if os.name == "nt":
        subprocess.run(
            ["taskkill", "/T", "/F", "/PID", str(process.pid)],
            capture_output=True,
            check=False,
        )
    try:
        process.kill()
    except OSError:
        pass


def is_runner(pid: int) -> bool:
    """Whether ``pid`` is a download process of this package, such as one an earlier run left
    behind. Checked by its command line, so a pid that another program now uses is not touched."""
    try:
        if os.name == "nt":
            command = subprocess.run(
                [
                    "powershell",
                    "-NoProfile",
                    "-Command",
                    f"(Get-CimInstance Win32_Process -Filter 'ProcessId={int(pid)}').CommandLine",
                ],
                capture_output=True,
                text=True,
                timeout=20,
                check=False,
            ).stdout
        else:
            command = Path(f"/proc/{pid}/cmdline").read_text(errors="replace").replace("\x00", " ")
    except (OSError, subprocess.SubprocessError):
        return False
    return RUNNER_MODULE in command


def stop_left_behind(pid: int) -> None:
    """Stops a download process an earlier run left behind, with what it started."""
    if os.name == "nt":
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(pid)], capture_output=True, check=False)
    else:
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError:
            pass
