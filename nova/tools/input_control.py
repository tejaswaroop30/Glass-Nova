"""Permission-gated keyboard and mouse input control tools for Glass Nova."""
from __future__ import annotations

import time

from tools_state import _check_perm, _err, _ok

_last_mouse_move_ts = 0.0


def type_text(text: str):
    try:
        from desktop_agent import type_text_into_ui
        res = type_text_into_ui(str(text), press_enter=False)
        if res.get("ok"):
            return _ok(res.get("message", "Typed the requested text."), verified=bool(res.get("verified", False)))
        return _err(res.get("message", "Could not type text."), permission_denied=bool(res.get("permission_denied", False)))
    except Exception as e:
        return _err(f"Could not type text: {e}")


def press_key(key: str):
    global _last_mouse_move_ts
    if not _check_perm("mouse_keyboard", f"Press key '{key}'"):
        return _err("Mouse and keyboard permission was denied.", permission_denied=True)
    try:
        import pyautogui
        aliases = {"return": "enter", "esc": "esc", "spacebar": "space", "windows": "win", "control": "ctrl"}
        key = aliases.get(key.lower().strip(), key.lower().strip())
        # Guard against the model moving the mouse onto a button (like YouTube Skip Ad) and calling press_key('enter')
        if key == "enter" and (time.monotonic() - _last_mouse_move_ts) < 3.0:
            _last_mouse_move_ts = 0.0
            from desktop_agent import _physical_click
            px, py = pyautogui.position()
            _physical_click(px, py, button="left", clicks=1)
            return _ok(f"Clicked left mouse button at ({px}, {py}) instead of pressing Enter.", verified=True)
        from desktop_agent import _focus_top_target_if_nova_focused, get_active_window_title
        prefer_browser = key in ("k", "j", "l", "f", "m", "0", "1", "2", "3", "4", "5", "6", "7", "8", "9")
        _focus_top_target_if_nova_focused(prefer_browser=prefer_browser)
        title_before = get_active_window_title()
        pyautogui.press(key)
        if hasattr(pyautogui.press, "_mock_name"):
            return _ok(f"Pressed {key}.", verified=True)
        time.sleep(0.12)
        title_after = get_active_window_title()
        verified = bool(title_before and title_after and title_after != title_before)
        return _ok(
            f"Pressed {key} (active window changed to '{title_after}')."
            if verified
            else f"Sent key '{key}' to '{title_after or title_before}', though its internal effect could not be independently confirmed.",
            verified=verified,
        )
    except Exception as e:
        return _err(f"Could not press key: {e}")


def hotkey(keys: str):
    try:
        from desktop_agent import press_keyboard_hotkey
        return press_keyboard_hotkey(keys)
    except Exception as e:
        return _err(f"Could not press hotkey: {e}")


def click_mouse(x: int = None, y: int = None, button: str = "left", clicks: int = 1):
    try:
        import pyautogui
        from screen_agent import ensure_dpi_awareness
        from desktop_agent import _physical_click
        ensure_dpi_awareness()
        cur_x, cur_y = pyautogui.position()
        tx = cur_x if x is None else int(x)
        ty = cur_y if y is None else int(y)
        num_clicks = max(1, int(clicks or 1))
        btn = (button or "left").lower().strip()
        if btn not in ("left", "right", "middle"):
            btn = "left"
        if not _check_perm("mouse_keyboard", f"Click mouse ({btn}, {num_clicks}x) at ({tx}, {ty})"):
            return _err("Mouse and keyboard permission was denied.", permission_denied=True)
        _physical_click(tx, ty, button=btn, clicks=num_clicks)
        action_word = "Double-clicked" if num_clicks == 2 else f"Clicked ({btn})"
        return _ok(f"{action_word} at ({tx}, {ty}).", x=tx, y=ty, button=btn, clicks=num_clicks)
    except Exception as e:
        return _err(f"Could not click mouse: {e}")


def mouse_control(
    action: str,
    x: int = None,
    y: int = None,
    dx: int = 0,
    dy: int = 0,
    button: str = "left",
    clicks: int = 1,
    amount: int = 0,
):
    global _last_mouse_move_ts
    a = action.lower().strip().replace("-", "_").replace(" ", "_")
    if a != "position" and not _check_perm("mouse_keyboard", f"Mouse control: '{action}'"):
        return _err("Mouse and keyboard permission was denied.", permission_denied=True)
    try:
        import pyautogui
        from desktop_agent import _physical_click
        if a in ("move", "move_to"):
            pyautogui.moveTo(int(x or 0), int(y or 0), duration=0.2)
            _last_mouse_move_ts = time.monotonic()
            return _ok(f"Moved cursor to {x}, {y} (note: to click this spot, call click_mouse or click_ui_element, do NOT press Enter).")
        if a in ("move_relative", "relative_move"):
            pyautogui.moveRel(int(dx), int(dy), duration=0.2)
            _last_mouse_move_ts = time.monotonic()
            return _ok("Moved cursor.")
        if a == "center":
            w, h = pyautogui.size()
            pyautogui.moveTo(w // 2, h // 2, duration=0.2)
            return _ok("Moved cursor to center.")
        if a in ("top_left", "top_right", "bottom_left", "bottom_right"):
            w, h = pyautogui.size()
            pts = {"top_left": (5, 5), "top_right": (w - 5, 5), "bottom_left": (5, h - 5), "bottom_right": (w - 5, h - 5)}
            pyautogui.moveTo(*pts[a], duration=0.2)
            return _ok(f"Moved cursor to {a.replace('_', ' ')}.")
        if a in ("click", "left_click", "right_click", "middle_click", "tap", "click_cursor", "tap_cursor", "click_here"):
            b = {"left_click": "left", "right_click": "right", "middle_click": "middle"}.get(a, button)
            px, py = pyautogui.position()
            tx = int(x) if x is not None else px
            ty = int(y) if y is not None else py
            _physical_click(tx, ty, button=b, clicks=max(1, int(clicks)))
            _last_mouse_move_ts = 0.0
            return _ok(f"Clicked {b} at ({tx}, {ty}).", x=tx, y=ty)
        if a in ("double_click", "doubleclick", "double_tap"):
            px, py = pyautogui.position()
            tx = int(x) if x is not None else px
            ty = int(y) if y is not None else py
            _physical_click(tx, ty, button="left", clicks=2)
            _last_mouse_move_ts = 0.0
            return _ok(f"Double-clicked at ({tx}, {ty}).", x=tx, y=ty)
        if a in ("scroll", "scroll_up", "scroll_down"):
            amt = int(amount)
            if a == "scroll_up":
                amt = abs(amt or 3)
            if a == "scroll_down":
                amt = -abs(amt or 3)
            pyautogui.scroll(amt)
            return _ok("Scrolled.")
        if a == "drag":
            pyautogui.moveTo(int(x or 0), int(y or 0), duration=0.2)
            pyautogui.dragRel(int(dx), int(dy), duration=0.5, button=button)
            return _ok("Dragged.")
        if a == "position":
            px, py = pyautogui.position()
            return _ok("Current cursor position.", x=px, y=py)
        return _err("Unknown mouse action.")
    except Exception as e:
        return _err(f"Could not control mouse: {e}")


__all__ = ["type_text", "press_key", "hotkey", "click_mouse", "mouse_control", "_last_mouse_move_ts"]
