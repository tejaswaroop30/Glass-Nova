"""Win32 window enumeration and class inspection helpers for Glass Nova tools."""
from __future__ import annotations

import ctypes
import os


def _get_window_class(hwnd) -> str:
    """Return the Win32 class name of a window handle, or empty string."""
    if not hwnd:
        return ""
    try:
        from ctypes import wintypes
        user32 = ctypes.windll.user32
        user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        user32.GetClassNameW.restype = ctypes.c_int
        buf = ctypes.create_unicode_buffer(256)
        if user32.GetClassNameW(hwnd, buf, 256) > 0:
            return buf.value
    except Exception:
        pass
    return ""


def _snapshot_visible_windows() -> dict:
    """Return {hwnd: (title_lower, class_lower, pid)} for all visible top-level windows."""
    wins = {}
    try:
        from ctypes import wintypes
        user32 = ctypes.windll.user32
        user32.IsWindowVisible.argtypes = [wintypes.HWND]
        user32.IsWindowVisible.restype = wintypes.BOOL
        user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        user32.GetWindowTextW.restype = ctypes.c_int
        user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
        user32.GetWindowThreadProcessId.restype = wintypes.DWORD
        my_pid = os.getpid()
        WNDENUMPROC = ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)

        def _cb(hwnd, _lp):
            if not user32.IsWindowVisible(hwnd):
                return True
            pid = wintypes.DWORD(0)
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            if int(pid.value) == my_pid:
                return True
            buf = ctypes.create_unicode_buffer(256)
            title = buf.value.lower().strip() if user32.GetWindowTextW(hwnd, buf, 256) > 0 else ""
            cls = _get_window_class(hwnd).lower()
            if cls not in ("progman", "workerw", "shell_traywnd", "shell_secondarytraywnd"):
                wins[int(hwnd)] = (title, cls, int(pid.value))
            return True

        user32.EnumWindows(WNDENUMPROC(_cb), 0)
    except Exception:
        pass
    return wins


__all__ = ["_get_window_class", "_snapshot_visible_windows"]
