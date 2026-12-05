"""Win32 window enumeration, class inspection, shell protection, and wait helpers for Glass Nova tools."""
from __future__ import annotations

import ctypes
import os
from pathlib import Path
import subprocess
import sys
import time


def _resolve_tools_hook(name: str, default_fn):
    """Honor legacy `patch.object(tools, name, ...)` mocks without creating circular imports."""
    facade = sys.modules.get("tools")
    if facade is not None:
        candidate = getattr(facade, name, None)
        if candidate is not None and candidate is not default_fn:
            return candidate
    return default_fn

_FILE_EXPLORER_NAMES = {
    "explorer", "explorer.exe", "file explorer", "file manager",
    "windows explorer", "files", "this pc", "my pc", "my computer",
    "pc", "folder", "folders", "file",
}

_PROTECTED_PROCESSES = {
    "explorer.exe", "dwm.exe", "csrss.exe", "wininit.exe", "winlogon.exe",
    "services.exe", "lsass.exe", "svchost.exe", "sihost.exe", "taskhostw.exe",
    "shellexperiencehost.exe", "startmenuexperiencehost.exe", "searchhost.exe",
    "textinputhost.exe", "applicationframehost.exe", "audiodg.exe",
    "fontdrvhost.exe", "smss.exe", "conhost.exe", "python.exe", "pythonw.exe",
}

_SHELL_WINDOW_CLASSES = {
    "Progman", "WorkerW", "Shell_TrayWnd", "Shell_SecondaryTrayWnd",
}

WM_CLOSE = 0x0010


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


def _ensure_explorer_shell_running():
    """Ensure the Windows Desktop Shell (explorer.exe) is alive so wallpaper and taskbar stay visible."""
    try:
        from ctypes import wintypes
        user32 = ctypes.windll.user32
        user32.FindWindowW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR]
        user32.FindWindowW.restype = wintypes.HWND
        tray_hwnd = user32.FindWindowW("Shell_TrayWnd", None)
        progman_hwnd = user32.FindWindowW("Progman", None)
        if not tray_hwnd and not progman_hwnd:
            explorer_path = Path(os.environ.get("WINDIR", r"C:\Windows")) / "explorer.exe"
            subprocess.Popen([str(explorer_path)], shell=False)
            time.sleep(0.5)
    except Exception:
        pass


def _wait_for_app_or_file_window(
    before_wins: dict,
    title_keywords: tuple = (),
    class_keywords: tuple = (),
    spawned_pid: int = 0,
    exe_hint: str = "",
    timeout: float = 1.6,
) -> tuple:
    """Poll briefly for a matching or newly opened window/process.
    Returns (verified_window: bool, process_alive: bool, matched_title: str)."""
    t_keys = tuple(k.lower().strip() for k in title_keywords if k and k.strip())
    c_keys = tuple(k.lower().strip() for k in class_keywords if k and k.strip())
    exe_l = Path(exe_hint).stem.lower() if exe_hint else ""
    deadline = time.monotonic() + max(0.15, float(timeout))
    proc_alive = False
    while True:
        cur_wins = _snapshot_visible_windows()
        # 1. Check newly appeared windows first
        for h, (title, cls, pid) in cur_wins.items():
            if h not in before_wins:
                if (
                    (spawned_pid and pid == spawned_pid)
                    or any(k in title for k in t_keys)
                    or any(k in cls for k in c_keys)
                    or (title and not t_keys and not c_keys)
                ):
                    return True, True, title
        # 2. Check existing visible windows whose title/class now matches
        for h, (title, cls, pid) in cur_wins.items():
            if (
                (spawned_pid and pid == spawned_pid and title)
                or (t_keys and any(k in title for k in t_keys))
                or (c_keys and any(k in cls for k in c_keys))
            ):
                return True, True, title

        # 3. Check if process is alive via psutil
        try:
            import psutil
            if spawned_pid and psutil.pid_exists(spawned_pid):
                proc_alive = True
            elif exe_l:
                for p in psutil.process_iter(["name"]):
                    pname = (p.info.get("name") or "").lower()
                    if pname and (pname == f"{exe_l}.exe" or exe_l in pname):
                        proc_alive = True
                        break
        except Exception:
            pass

        if time.monotonic() >= deadline:
            break
        time.sleep(0.16)
    return False, proc_alive, ""


__all__ = [
    "_FILE_EXPLORER_NAMES",
    "_PROTECTED_PROCESSES",
    "_SHELL_WINDOW_CLASSES",
    "WM_CLOSE",
    "_get_window_class",
    "_snapshot_visible_windows",
    "_ensure_explorer_shell_running",
    "_wait_for_app_or_file_window",
    "_resolve_tools_hook",
]
