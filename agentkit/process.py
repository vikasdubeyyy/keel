"""Is a process on this machine still running? Standard library only; fails closed.

Used by `unhold`: a hold may be cleared only when the run that set it is gone. Any answer this
module cannot give for certain is "alive", so the hold stays. Never sends a signal: os.kill on
Windows would end the process, so Windows asks the kernel through ctypes instead.
"""

from __future__ import annotations

import os
import sys

_STILL_ACTIVE = 259
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_ERROR_INVALID_PARAMETER = 87  # OpenProcess: no such process


def pid_alive(pid: object) -> bool:
    if type(pid) is not int or not 0 < pid < 2 ** 31:
        return True
    try:
        return _windows_alive(pid) if sys.platform == "win32" else _posix_alive(pid)
    except Exception:  # noqa: BLE001 - unknown means alive
        return True


def _posix_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)  # signal 0: checks only, sends nothing
    except ProcessLookupError:
        return False
    except PermissionError:
        return True  # exists, owned by someone else
    return True


def _windows_alive(pid: int) -> bool:
    import ctypes
    from ctypes import wintypes
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    kernel32.GetExitCodeProcess.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD))
    kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
    handle = kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return ctypes.get_last_error() != _ERROR_INVALID_PARAMETER  # access denied: it exists
    try:
        code = wintypes.DWORD()
        if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
            return True
        return code.value == _STILL_ACTIVE
    finally:
        kernel32.CloseHandle(handle)
