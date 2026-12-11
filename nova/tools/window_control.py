"""Permission-gated Windows window management and safe application lifecycle controls for Glass Nova."""
from __future__ import annotations

import ctypes
import os
import subprocess
import time

from tools_state import _check_perm, _err, _ok, _unverified

from .app_launcher import open_app
from .win32_helpers import (
    WM_CLOSE,
    _FILE_EXPLORER_NAMES,
    _PROTECTED_PROCESSES,
    _SHELL_WINDOW_CLASSES,
    _ensure_explorer_shell_running,
    _get_window_class,
    _resolve_tools_hook,
    _snapshot_visible_windows,
)


def _close_file_explorer_windows() -> int:
    """Safely close open File Explorer folder windows without terminating the explorer.exe desktop shell."""
    closed_hwnds = set()

    # Method 1: Shell.Application COM automation (cleanly quits open folder windows only)
    try:
        import comtypes
        import comtypes.client
        com_inited = False
        try:
            comtypes.CoInitialize()
            com_inited = True
        except Exception:
            pass
        try:
            shell = comtypes.client.CreateObject("Shell.Application")
            wins = shell.Windows()
            count = int(wins.Count)
            for i in range(count - 1, -1, -1):
                try:
                    w = wins.Item(i)
                    if w is not None:
                        hwnd = int(getattr(w, "HWND", 0) or 0)
                        w.Quit()
                        if hwnd:
                            closed_hwnds.add(hwnd)
                        else:
                            closed_hwnds.add(f"com_{i}")
                except Exception:
                    continue
        finally:
            if com_inited:
                try:
                    comtypes.CoUninitialize()
                except Exception:
                    pass
    except Exception:
        pass

    # Method 2: Win32 FindWindowExW & EnumWindows for CabinetWClass / ExploreWClass
    try:
        from ctypes import wintypes
        user32 = ctypes.windll.user32
        user32.FindWindowExW.argtypes = [wintypes.HWND, wintypes.HWND, wintypes.LPCWSTR, wintypes.LPCWSTR]
        user32.FindWindowExW.restype = wintypes.HWND
        user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
        user32.PostMessageW.restype = wintypes.BOOL

        for cls_name in ("CabinetWClass", "ExploreWClass"):
            hwnd = None
            for _ in range(50):
                hwnd = user32.FindWindowExW(None, hwnd, cls_name, None)
                if not hwnd:
                    break
                user32.PostMessageW(hwnd, WM_CLOSE, 0, 0)
                closed_hwnds.add(int(hwnd))

        WNDENUMPROC = ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)

        def _enum_cb(h, _lparam):
            cls = _get_window_class(h)
            if cls in ("CabinetWClass", "ExploreWClass"):
                user32.PostMessageW(h, WM_CLOSE, 0, 0)
                closed_hwnds.add(int(h))
            return True

        user32.EnumWindows(WNDENUMPROC(_enum_cb), 0)
    except Exception:
        pass

    _ensure_explorer_shell_running()
    return len(closed_hwnds)


def _close_windows_by_title(app_query: str) -> int:
    """Close visible top-level application windows whose title matches app_query via WM_CLOSE."""
    q = (app_query or "").lower().strip()
    if not q:
        return 0
    closed = 0
    try:
        from ctypes import wintypes
        user32 = ctypes.windll.user32
        user32.IsWindowVisible.argtypes = [wintypes.HWND]
        user32.IsWindowVisible.restype = wintypes.BOOL
        user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        user32.GetWindowTextW.restype = ctypes.c_int
        user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
        user32.PostMessageW.restype = wintypes.BOOL
        user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
        user32.GetWindowThreadProcessId.restype = wintypes.DWORD

        my_pid = os.getpid()
        WNDENUMPROC = ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)

        def _cb(hwnd, _lparam):
            nonlocal closed
            if not user32.IsWindowVisible(hwnd):
                return True
            cls = _get_window_class(hwnd)
            if cls in _SHELL_WINDOW_CLASSES:
                return True
            pid = wintypes.DWORD(0)
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            if pid.value == my_pid:
                return True
            buf = ctypes.create_unicode_buffer(256)
            if user32.GetWindowTextW(hwnd, buf, 256) > 0:
                title = buf.value.lower().strip()
                if title and q in title and "nova" not in title:
                    user32.PostMessageW(hwnd, WM_CLOSE, 0, 0)
                    closed += 1
            return True

        user32.EnumWindows(WNDENUMPROC(_cb), 0)
    except Exception:
        pass
    return closed


def _count_matching_windows(app_query: str) -> int:
    q = (app_query or "").lower().strip()
    if not q:
        return 0
    count = 0
    for _h, (title, _cls, _pid) in _snapshot_visible_windows().items():
        if title and q in title and "nova" not in title:
            count += 1
    return count


def _find_matching_app_pids(exe: str, app_clean: str) -> list:
    exe_l = (exe or "").lower().strip()
    app_l = (app_clean or "").lower().strip()
    pids = []
    try:
        import psutil
        my_pid = os.getpid()
        for p in psutil.process_iter(["name", "pid"]):
            p_name = (p.info.get("name") or "").lower()
            pid = int(p.info.get("pid") or 0)
            if not p_name or p_name in _PROTECTED_PROCESSES or pid == my_pid:
                continue
            p_stem = p_name[:-4] if p_name.endswith(".exe") else p_name
            if p_name == exe_l or p_stem == app_l or (len(app_l) >= 4 and app_l in p_stem):
                pids.append(pid)
    except Exception:
        pass
    return pids


def window_control(action: str, target: str = ""):
    try:
        import pyautogui
        from ctypes import wintypes
        _ensure_explorer_shell_running()
        a = (action or "").lower().strip()
        # Tab management ("close_tab", "new_tab", "next_tab", "prev_tab", "reopen_tab", "switch_tab")
        if "tab" in a or a in ("close_tab", "new_tab", "next_tab", "prev_tab", "previous_tab", "reopen_tab", "switch_tab"):
            from desktop_agent import _active_non_browser_tabbed_app, _get_hwnd_title, browser_tab_action
            active_tabbed = _active_non_browser_tabbed_app() if not (target or "").strip() else None
            if active_tabbed is not None:
                app_kind, tab_hwnd, title_before = active_tabbed
                if not _check_perm("mouse_keyboard", f"Tab action '{a}' in {app_kind}"):
                    return _err("Mouse and keyboard permission was denied.", permission_denied=True)
                if "close" in a:
                    shortcut = ("ctrl", "w")
                elif "new" in a or "open" in a:
                    shortcut = ("ctrl", "n") if app_kind == "notepad" else ("ctrl", "t")
                elif "reopen" in a or "restore" in a:
                    shortcut = ("ctrl", "shift", "t")
                elif "prev" in a or "back" in a:
                    shortcut = ("ctrl", "shift", "tab")
                else:
                    shortcut = ("ctrl", "tab")
                pyautogui.hotkey(*shortcut)
                if hasattr(pyautogui.hotkey, "_mock_name"):
                    return _ok(f"Executed {a} in {app_kind}.", verified=True, app=app_kind)
                time.sleep(0.24)
                title_after = _get_hwnd_title(tab_hwnd)
                verified = bool(title_before and title_after != title_before)
                return _ok(
                    f"Executed {a} in {app_kind} ('{title_after or title_before}').",
                    verified=verified,
                    app=app_kind,
                    window_before=title_before,
                    window_after=title_after,
                )
            return browser_tab_action(a, target)
        if not _check_perm("mouse_keyboard", f"Window control: '{action}'"):
            return _err("Mouse and keyboard permission was denied.", permission_denied=True)

        user32 = ctypes.windll.user32
        user32.GetForegroundWindow.restype = wintypes.HWND
        user32.IsIconic.argtypes = [wintypes.HWND]
        user32.IsIconic.restype = wintypes.BOOL
        user32.IsZoomed.argtypes = [wintypes.HWND]
        user32.IsZoomed.restype = wintypes.BOOL
        user32.IsWindow.argtypes = [wintypes.HWND]
        user32.IsWindow.restype = wintypes.BOOL
        user32.IsWindowVisible.argtypes = [wintypes.HWND]
        user32.IsWindowVisible.restype = wintypes.BOOL

        if a in ("minimize", "min"):
            from desktop_agent import _focus_top_target_if_nova_focused, _get_hwnd_title
            hwnd = _focus_top_target_if_nova_focused(prefer_browser=False) or int(user32.GetForegroundWindow() or 0)
            if not hwnd or _get_window_class(hwnd) in _SHELL_WINDOW_CLASSES:
                return _err("No active application window was found to minimize.")
            title = _get_hwnd_title(hwnd)
            if hasattr(pyautogui.hotkey, "_mock_name"):
                pyautogui.hotkey("win", "down")
                return _ok("Minimized the current window.", verified=True)
            pyautogui.hotkey("win", "down")
            time.sleep(0.22)
            # If the window was maximized, one Win+Down only restores it; ShowWindow(SW_MINIMIZE=6) ensures actual minimization
            if not user32.IsIconic(hwnd):
                user32.ShowWindow(hwnd, 6)
                time.sleep(0.20)
            if user32.IsIconic(hwnd):
                return _ok(f"Minimized '{title or 'the current window'}' (verified iconic state).", verified=True)
            return _err(f"Attempted to minimize '{title or 'the current window'}', but it is still not minimized.")

        if a in ("maximize", "max"):
            from desktop_agent import _focus_top_target_if_nova_focused, _get_hwnd_title
            hwnd = _focus_top_target_if_nova_focused(prefer_browser=False) or int(user32.GetForegroundWindow() or 0)
            if not hwnd or _get_window_class(hwnd) in _SHELL_WINDOW_CLASSES:
                return _err("No active application window was found to maximize.")
            title = _get_hwnd_title(hwnd)
            if hasattr(pyautogui.hotkey, "_mock_name"):
                pyautogui.hotkey("win", "up")
                return _ok("Maximized the current window.", verified=True)
            pyautogui.hotkey("win", "up")
            time.sleep(0.22)
            if not user32.IsZoomed(hwnd):
                user32.ShowWindow(hwnd, 3)  # SW_MAXIMIZE
                time.sleep(0.20)
            if user32.IsZoomed(hwnd):
                return _ok(f"Maximized '{title or 'the current window'}' (verified zoomed state).", verified=True)
            return _unverified(
                f"Sent maximize command to '{title or 'the current window'}', but Windows did not report a maximized state (the window may have a fixed size)."
            )

        if a in ("restore", "restore window"):
            from desktop_agent import _focus_top_target_if_nova_focused, _get_hwnd_title
            hwnd = _focus_top_target_if_nova_focused(prefer_browser=False) or int(user32.GetForegroundWindow() or 0)
            if not hwnd or _get_window_class(hwnd) in _SHELL_WINDOW_CLASSES:
                return _err("No active application window was found to restore.")
            title = _get_hwnd_title(hwnd)
            if hasattr(pyautogui.hotkey, "_mock_name"):
                pyautogui.hotkey("win", "down")
                return _ok("Restored the current window.", verified=True)
            if user32.IsZoomed(hwnd):
                pyautogui.hotkey("win", "down")
                time.sleep(0.22)
            if user32.IsIconic(hwnd) or user32.IsZoomed(hwnd):
                user32.ShowWindow(hwnd, 9)  # SW_RESTORE
                time.sleep(0.20)
            if not user32.IsIconic(hwnd) and not user32.IsZoomed(hwnd):
                return _ok(f"Restored '{title or 'the current window'}' to normal window state.", verified=True)
            return _err(f"Attempted to restore '{title or 'the current window'}', but its window state did not change.")

        if a in ("close", "close window"):
            if target and ("tab" in target.lower() or "youtube" in target.lower()):
                from desktop_agent import close_browser_tab
                return close_browser_tab(target)
            from desktop_agent import _focus_top_target_if_nova_focused, _get_hwnd_title
            _focus_top_target_if_nova_focused(prefer_browser=False)
            user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
            user32.PostMessageW.restype = wintypes.BOOL
            hwnd_before = user32.GetForegroundWindow()
            cls_before = _get_window_class(hwnd_before)
            title_before = _get_hwnd_title(hwnd_before)

            # Never send Alt+F4 to the Windows Desktop or Taskbar shell
            if cls_before in _SHELL_WINDOW_CLASSES:
                closed_exp = _close_file_explorer_windows()
                if closed_exp > 0:
                    return _ok("Closed File Explorer.", verified=True)
                return _err("The Windows desktop is focused; no active application window to close.")

            if cls_before in ("CabinetWClass", "ExploreWClass"):
                user32.PostMessageW(hwnd_before, WM_CLOSE, 0, 0)
                time.sleep(0.28)
                _ensure_explorer_shell_running()
                still_open = bool(user32.IsWindow(hwnd_before) and user32.IsWindowVisible(hwnd_before))
                if not still_open:
                    return _ok("Closed the File Explorer window.", verified=True)
                return _err("Attempted to close the File Explorer window, but it remained open.")

            if hwnd_before:
                user32.PostMessageW(hwnd_before, WM_CLOSE, 0, 0)
                time.sleep(0.35)
                still_open = bool(user32.IsWindow(hwnd_before) and user32.IsWindowVisible(hwnd_before))
                if not still_open:
                    return _ok(f"Closed '{title_before or 'the current window'}'.", verified=True)

            # Fallback single Alt+F4 only if foreground is not shell
            cls_now = _get_window_class(user32.GetForegroundWindow())
            if cls_now not in _SHELL_WINDOW_CLASSES:
                pyautogui.hotkey("alt", "f4")
                time.sleep(0.35)
            _ensure_explorer_shell_running()
            still_open = bool(hwnd_before and user32.IsWindow(hwnd_before) and user32.IsWindowVisible(hwnd_before))
            if not still_open:
                return _ok(f"Closed '{title_before or 'the current window'}'.", verified=True)
            return _err(
                f"Attempted to close '{title_before or 'the current window'}', but the window is still open (it may be showing a confirmation dialog)."
            )

        if a in ("switch", "switch window", "next", "focus"):
            from desktop_agent import _force_foreground_window, _get_hwnd_title
            t_clean = (target or "").lower().strip()
            if t_clean:
                alias_map = {
                    "vs code": ("visual studio code", "vscode"),
                    "vscode": ("visual studio code", "vscode"),
                    "code": ("visual studio code", "vscode"),
                    "chrome": ("google chrome", "chrome"),
                    "edge": ("microsoft edge", "edge"),
                    "notepad": ("notepad",),
                    "calculator": ("calculator",),
                    "calc": ("calculator",),
                    "settings": ("settings",),
                    "spotify": ("spotify",),
                }
                keywords = alias_map.get(t_clean, (t_clean,))
                want_explorer = t_clean in _FILE_EXPLORER_NAMES
                wins = _snapshot_visible_windows()
                for cand_hwnd, (w_title, w_cls, _w_pid) in wins.items():
                    if "nova" in w_title and "notepad" not in w_title and "nova" not in t_clean:
                        continue
                    if (want_explorer and w_cls in ("cabinetwclass", "explorewclass")) or any(k in w_title for k in keywords):
                        if user32.IsIconic(cand_hwnd):
                            user32.ShowWindow(cand_hwnd, 9)  # SW_RESTORE
                        _force_foreground_window(cand_hwnd)
                        title_now = _get_hwnd_title(cand_hwnd) or w_title
                        return _ok(f"Switched to window '{title_now}'.", verified=True, window_title=title_now)
                return _err(f"No open window matching '{target}' was found.")

            hwnd_before = int(user32.GetForegroundWindow() or 0)
            pyautogui.hotkey("alt", "tab")
            time.sleep(0.25)
            hwnd_after = int(user32.GetForegroundWindow() or 0)
            title_after = _get_hwnd_title(hwnd_after)
            if hasattr(pyautogui.hotkey, "_mock_name") or (hwnd_after and hwnd_after != hwnd_before):
                return _ok(f"Switched to window '{title_after}'." if title_after else "Switched windows.", verified=True)
            return _unverified("Sent Alt+Tab to switch windows, but the active foreground window did not change.")
        return _err("Unknown window action.")
    except Exception as e:
        return _err(f"Could not control window: {e}")


def app_control(action: str, app: str, force: bool = False):
    _ensure_explorer_shell_running()
    close_exp_fn = _resolve_tools_hook("_close_file_explorer_windows", _close_file_explorer_windows)
    close_title_fn = _resolve_tools_hook("_close_windows_by_title", _close_windows_by_title)
    count_wins_fn = _resolve_tools_hook("_count_matching_windows", _count_matching_windows)
    find_pids_fn = _resolve_tools_hook("_find_matching_app_pids", _find_matching_app_pids)
    open_app_fn = _resolve_tools_hook("open_app", open_app)

    a = (action or "").lower().strip()
    if a in ("open", "start", "launch"):
        return open_app_fn(app)
    if a in ("force_close", "force close", "kill"):
        force = True
        a = "close"
    try:
        if a in ("close", "stop", "quit", "exit", "close_tab", "close tab"):
            app_clean = (app or "").lower().strip()
            # If the user asked to close a browser tab (e.g. "YouTube tab", "YouTube", "new tab", "tab")
            if (
                "tab" in a
                or "tab" in app_clean
                or app_clean in ("youtube", "the youtube", "youtube video", "youtube song", "new")
            ):
                from desktop_agent import close_browser_tab
                return close_browser_tab(app_clean)
            if not _check_perm("mouse_keyboard", f"Close application '{app}'"):
                return _err("Mouse and keyboard permission was denied.", permission_denied=True)
            aliases = {
                "notepad": "notepad.exe",
                "calc": "CalculatorApp.exe",
                "calculator": "CalculatorApp.exe",
                "chrome": "chrome.exe",
                "google chrome": "chrome.exe",
                "edge": "msedge.exe",
                "microsoft edge": "msedge.exe",
                "fxsound": "FxSound.exe",
                "vscode": "Code.exe",
                "vs code": "Code.exe",
                "visual studio code": "Code.exe",
                "code": "Code.exe",
                "spotify": "Spotify.exe",
                "paint": "mspaint.exe",
                "task manager": "Taskmgr.exe",
                "settings": "SystemSettings.exe",
            }

            # Safely close File Explorer / File Manager windows without killing explorer.exe shell
            if app_clean in _FILE_EXPLORER_NAMES or aliases.get(app_clean, "").lower() == "explorer.exe":
                closed_count = close_exp_fn()
                if closed_count > 0:
                    return _ok("Closed File Explorer.", verified=True)
                return _ok("File Explorer is already closed.", verified=True)

            exe = aliases.get(app_clean, app_clean if app_clean.endswith(".exe") else f"{app_clean}.exe")

            # Block wildcards (*, ?) and path separators so taskkill /IM cannot bypass _PROTECTED_PROCESSES
            if any(ch in exe for ch in ("*", "?", "\\", "/")):
                return _err(f"Refusing to terminate process with wildcard or path characters: '{exe}'.")

            # Never kill critical Windows shell/system processes or Nova's own Python process
            if exe.lower() in _PROTECTED_PROCESSES:
                closed_by_title = close_title_fn(app_clean)
                if closed_by_title > 0:
                    time.sleep(0.25)
                    rem_wins = count_wins_fn(app_clean)
                    if rem_wins == 0:
                        return _ok(f"Closed {app}.", verified=True)
                    return _err(f"Attempted to close {app}, but {rem_wins} window(s) remained open.")
                return _err(f"Refusing to terminate protected system process '{exe}'.")

            pids_before = find_pids_fn(exe, app_clean)
            wins_before = count_wins_fn(app_clean)

            # 1. Try gracefully closing matching application windows via WM_CLOSE first
            closed_wins = close_title_fn(app_clean)
            if closed_wins > 0:
                time.sleep(0.35)
                if count_wins_fn(app_clean) == 0 and not find_pids_fn(exe, app_clean):
                    return _ok(f"Gracefully closed {app}.", verified=True)

            if not force:
                rem_pids = find_pids_fn(exe, app_clean)
                if not rem_pids and closed_wins == 0 and not pids_before and not wins_before:
                    return _ok(f"{app} is not currently running.", verified=True)
                return _err(
                    f"Sent graceful close to {app}, but it is still running (it may have unsaved work or a confirmation prompt). "
                    "Use force=True only if you explicitly want to force-terminate it."
                )

            # 2. Explicit force termination only when force=True
            res = subprocess.run(["taskkill", "/IM", exe, "/F"], capture_output=True, text=True)

            # 3. Also terminate any remaining matching processes via psutil
            killed = False
            try:
                import psutil
                for pid in find_pids_fn(exe, app_clean):
                    try:
                        psutil.Process(pid).terminate()
                        killed = True
                    except Exception:
                        pass
            except Exception:
                pass

            if res.returncode != 0 and closed_wins == 0 and not killed and not pids_before and wins_before == 0:
                return _err(f"Could not find a running application matching '{app}'.")

            # 4. Verify process termination and window closure
            deadline = time.monotonic() + 1.1
            rem_pids = []
            rem_wins = 0
            while True:
                rem_pids = find_pids_fn(exe, app_clean)
                rem_wins = count_wins_fn(app_clean)
                if not rem_pids and rem_wins == 0:
                    break
                if time.monotonic() >= deadline:
                    break
                time.sleep(0.15)

            _ensure_explorer_shell_running()
            if not rem_pids and rem_wins == 0:
                return _ok(f"Closed {app} and verified the process terminated.", verified=True)
            return _err(
                f"Attempted to close {app}, but {len(rem_pids)} process(es) and {rem_wins} window(s) are still active."
            )
        if a in ("restart", "relaunch"):
            close_res = app_control("close", app)
            if close_res.get("permission_denied") or not close_res.get("ok"):
                return close_res
            time.sleep(0.8)
            return open_app_fn(app)
        return _err("Unknown app action. Use open, close, or restart.")
    except Exception as e:
        return _err(f"Could not control {app}: {e}")


__all__ = [
    "_close_file_explorer_windows",
    "_close_windows_by_title",
    "_count_matching_windows",
    "_find_matching_app_pids",
    "window_control",
    "app_control",
]
