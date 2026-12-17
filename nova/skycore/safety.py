"""nova.skycore.safety - Emergency stop, key release, human takeover detection, and fail-closed safety gate."""
from __future__ import annotations

import ctypes
from ctypes import wintypes
import math
import re
import sys
import threading
import time
from typing import Any, Callable, Dict, Iterable, Optional, Sequence, Tuple

from .types import SkyAction


# Virtual-key codes for modifier keys that could be left pressed on abort
_HELD_MODIFIER_VKS: Tuple[int, ...] = (
    0x11,  # VK_CONTROL
    0xA2,  # VK_LCONTROL
    0xA3,  # VK_RCONTROL
    0x12,  # VK_MENU (Alt)
    0xA4,  # VK_LMENU
    0xA5,  # VK_RMENU
    0x10,  # VK_SHIFT
    0xA0,  # VK_LSHIFT
    0xA1,  # VK_RSHIFT
    0x5B,  # VK_LWIN
    0x5C,  # VK_RWIN
)

# Mouse button UP flags for Win32 mouse_event
_MOUSE_UP_FLAGS: Tuple[int, ...] = (
    0x0004,  # MOUSEEVENTF_LEFTUP
    0x0010,  # MOUSEEVENTF_RIGHTUP
    0x0040,  # MOUSEEVENTF_MIDDLEUP
)

_VK_ESCAPE = 0x1B
_KEYEVENTF_KEYUP = 0x0002

# Non-Esc physical keys monitored for human takeover (letters, digits, enter, backspace, space, tab)
_TAKEOVER_MONITORED_VKS: Tuple[int, ...] = (
    0x08,  # Backspace
    0x09,  # Tab
    0x0D,  # Enter
    0x20,  # Space
    *range(0x30, 0x3A),  # 0-9
    *range(0x41, 0x5B),  # A-Z
)

_HIGH_RISK_ACTIONS = frozenset({
    "delete_file",
    "app_control",
    "write_text_file",
    "rename_file",
    "move_file",
})

_HIGH_RISK_TEXT_RE = re.compile(
    r"\b("
    r"delete|erase|remove|purge|destroy|wipe|format|"
    r"pay|payment|purchase|checkout|buy\s+now|place\s+order|transfer\s+money|wire|"
    r"send\s+(?:email|message|mail|reply)|submit\s+form|publish|post\s+publicly|"
    r"uninstall|install\s+app|confirm\s+purchase"
    r")\b",
    re.IGNORECASE,
)


_KEYEVENTF_EXTENDEDKEY = 0x0001
_EXTENDED_VKS = frozenset({0x5B, 0x5C, 0xA3, 0xA5})  # LWIN, RWIN, RCONTROL, RMENU
_PRIVATE_USER32 = None
_PRIVATE_USER32_LOCK = threading.Lock()


def _get_private_user32():
    """Return a private WinDLL('user32') instance with prototypes initialized once (M14: avoids mutating global windll)."""
    global _PRIVATE_USER32
    if sys.platform != "win32":
        return None
    if _PRIVATE_USER32 is not None:
        return _PRIVATE_USER32
    with _PRIVATE_USER32_LOCK:
        if _PRIVATE_USER32 is None:
            u32 = ctypes.WinDLL("user32", use_last_error=True)
            u32.GetAsyncKeyState.argtypes = [ctypes.c_int]
            u32.GetAsyncKeyState.restype = ctypes.c_short
            u32.GetCursorPos.argtypes = [ctypes.POINTER(wintypes.POINT)]
            u32.GetCursorPos.restype = wintypes.BOOL
            u32.keybd_event.argtypes = [
                wintypes.BYTE,
                wintypes.BYTE,
                wintypes.DWORD,
                ctypes.c_size_t,
            ]
            u32.keybd_event.restype = None
            u32.mouse_event.argtypes = [
                wintypes.DWORD,
                wintypes.DWORD,
                wintypes.DWORD,
                wintypes.DWORD,
                ctypes.c_size_t,
            ]
            u32.mouse_event.restype = None
            _PRIVATE_USER32 = u32
    return _PRIVATE_USER32


def _win32_is_vk_down(vk: int) -> bool:
    if sys.platform != "win32":
        return False
    try:
        user32 = _get_private_user32()
        return bool(user32.GetAsyncKeyState(int(vk)) & 0x8000)
    except Exception:
        return False


def _win32_get_cursor_pos() -> Optional[Tuple[int, int]]:
    if sys.platform != "win32":
        return None
    try:
        user32 = _get_private_user32()
        pt = wintypes.POINT()
        if user32.GetCursorPos(ctypes.byref(pt)):
            return (int(pt.x), int(pt.y))
    except Exception:
        pass
    return None


def release_held_inputs(
    key_up_fn: Optional[Callable[[int], None]] = None,
    mouse_up_fn: Optional[Callable[[int], None]] = None,
) -> Dict[str, Any]:
    """Release all held modifier keys (Ctrl, Alt, Shift, Win) and mouse buttons safely.

    Always safe to call multiple times or off-Windows (no-op when Win32 is unavailable).
    """
    released_keys: list[int] = []
    released_mouse: list[int] = []

    if key_up_fn is None and sys.platform == "win32":
        try:
            user32 = _get_private_user32()

            def _default_key_up(vk: int) -> None:
                flags = _KEYEVENTF_KEYUP | (_KEYEVENTF_EXTENDEDKEY if vk in _EXTENDED_VKS else 0)
                user32.keybd_event(vk, 0, flags, 0)

            key_up_fn = _default_key_up
        except Exception:
            key_up_fn = None

    if mouse_up_fn is None and sys.platform == "win32":
        try:
            user32 = _get_private_user32()

            def _default_mouse_up(flag: int) -> None:
                user32.mouse_event(flag, 0, 0, 0, 0)

            mouse_up_fn = _default_mouse_up
        except Exception:
            mouse_up_fn = None

    if key_up_fn is not None:
        for vk in _HELD_MODIFIER_VKS:
            try:
                key_up_fn(vk)
                released_keys.append(vk)
            except Exception:
                pass

    if mouse_up_fn is not None:
        for flag in _MOUSE_UP_FLAGS:
            try:
                mouse_up_fn(flag)
                released_mouse.append(flag)
            except Exception:
                pass

    return {
        "released_keys": released_keys,
        "released_mouse": released_mouse,
    }


class DoubleEscDetector:
    """Thread-safe rising-edge detector for two Escape key presses within `interval_s`."""

    def __init__(self, interval_s: float = 0.45, clock: Callable[[], float] = time.monotonic):
        self.interval_s = max(0.10, float(interval_s))
        self._clock = clock
        self._lock = threading.Lock()
        self._was_down = False
        self._last_press_ts: float = 0.0

    def reset(self) -> None:
        with self._lock:
            self._was_down = False
            self._last_press_ts = 0.0

    def poll(self, is_down: bool) -> bool:
        """Feed current Esc key state; returns True on the second rising edge within interval_s."""
        now = self._clock()
        with self._lock:
            pressed = bool(is_down)
            rising = pressed and not self._was_down
            self._was_down = pressed
            if not rising:
                return False
            if self._last_press_ts > 0.0 and (now - self._last_press_ts) <= self.interval_s:
                self._last_press_ts = 0.0
                return True
            self._last_press_ts = now
            return False

    def record_press(self) -> bool:
        """Record a discrete Esc key-down event (for Qt keyPressEvent or tests)."""
        now = self._clock()
        with self._lock:
            if self._last_press_ts > 0.0 and (now - self._last_press_ts) <= self.interval_s:
                self._last_press_ts = 0.0
                return True
            self._last_press_ts = now
            return False


class EmergencyStopMonitor:
    """Lightweight global Double-Esc monitor active ONLY while a SkyCore run is in progress.

    Uses low-overhead Win32 GetAsyncKeyState polling on a daemon thread (never blocks Qt UI
    and installs zero global WH_KEYBOARD_LL hooks).
    """

    def __init__(
        self,
        on_emergency_stop: Callable[[str], None],
        interval_s: float = 0.45,
        poll_interval_s: float = 0.025,
        is_esc_down_fn: Optional[Callable[[], bool]] = None,
        release_inputs_fn: Optional[Callable[[], Any]] = None,
        clock: Callable[[], float] = time.monotonic,
    ):
        self._on_emergency_stop = on_emergency_stop
        self._detector = DoubleEscDetector(interval_s=interval_s, clock=clock)
        self._poll_interval_s = max(0.005, float(poll_interval_s))
        self._is_esc_down = is_esc_down_fn or (lambda: _win32_is_vk_down(_VK_ESCAPE))
        self._release_inputs = release_inputs_fn or release_held_inputs
        self._lock = threading.Lock()
        self._stop_evt = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._triggered = False

    @property
    def is_running(self) -> bool:
        with self._lock:
            return self._thread is not None and self._thread.is_alive()

    def start(self) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._detector.reset()
            # L5: Fresh per-run Event so a lingering previous thread stays permanently stopped
            run_stop = threading.Event()
            self._stop_evt = run_stop
            self._triggered = False
            self._thread = threading.Thread(
                target=self._loop,
                args=(run_stop,),
                name="nova-skycore-estop",
                daemon=True,
            )
            self._thread.start()

    def stop(self) -> None:
        with self._lock:
            self._stop_evt.set()
            t = self._thread
            self._thread = None
        if t is not None and t.is_alive() and t is not threading.current_thread():
            t.join(timeout=1.0)

    def _loop(self, stop_evt: Optional[threading.Event] = None) -> None:
        evt = stop_evt or self._stop_evt
        while not evt.is_set():
            try:
                if self._detector.poll(bool(self._is_esc_down())):
                    self._trigger("Emergency stop triggered (Double-Esc).")
                    return
            except Exception:
                pass
            evt.wait(self._poll_interval_s)

    def _trigger(self, reason: str) -> None:
        with self._lock:
            if self._triggered:
                return
            self._triggered = True
            self._stop_evt.set()
        try:
            self._release_inputs()
        except Exception:
            pass
        try:
            self._on_emergency_stop(reason)
        except Exception:
            pass


class HumanTakeoverDetector:
    """Detects physical user mouse movement or keystrokes during SkyCore execution and auto-pauses.

    Distinguishes synthetic agent actions via `mark_synthetic_action()` so normal agent clicks,
    drags, and typing do not cause false-positive pauses.
    """

    def __init__(
        self,
        on_takeover: Callable[[str], None],
        move_threshold_px: int = 48,
        poll_interval_s: float = 0.04,
        cursor_pos_fn: Optional[Callable[[], Optional[Tuple[int, int]]]] = None,
        any_user_key_down_fn: Optional[Callable[[], bool]] = None,
        clock: Callable[[], float] = time.monotonic,
    ):
        self._on_takeover = on_takeover
        self._move_threshold_px = max(12, int(move_threshold_px))
        self._poll_interval_s = max(0.01, float(poll_interval_s))
        self._cursor_pos_fn = cursor_pos_fn or _win32_get_cursor_pos
        self._any_user_key_down_fn = any_user_key_down_fn or self._default_user_key_down
        self._clock = clock
        self._lock = threading.Lock()
        self._stop_evt = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._last_pos: Optional[Tuple[int, int]] = None
        self._synthetic_until: float = 0.0
        self._synthetic_target: Optional[Tuple[int, int]] = None
        self._in_synthetic_exec = False
        self._suspended = False

    @staticmethod
    def _default_user_key_down() -> bool:
        if sys.platform != "win32":
            return False
        for vk in _TAKEOVER_MONITORED_VKS:
            if _win32_is_vk_down(vk):
                return True
        return False

    def mark_synthetic_action(
        self,
        duration_s: float = 0.55,
        target_pos: Optional[Tuple[int, int]] = None,
    ) -> None:
        """Register an expected synthetic mouse/keyboard action window so it is not flagged as takeover."""
        now = self._clock()
        with self._lock:
            self._synthetic_until = max(self._synthetic_until, now + max(0.05, float(duration_s)))
            if target_pos is not None:
                self._synthetic_target = (int(target_pos[0]), int(target_pos[1]))
                self._last_pos = self._synthetic_target

    def begin_synthetic_execution(self, target_pos: Optional[Tuple[int, int]] = None) -> None:
        """Mark the start of a synchronous synthetic agent action of arbitrary duration."""
        with self._lock:
            self._in_synthetic_exec = True
            if target_pos is not None:
                self._synthetic_target = (int(target_pos[0]), int(target_pos[1]))
                self._last_pos = self._synthetic_target

    def end_synthetic_execution(self, settle_s: float = 0.25) -> None:
        """Mark the end of a synthetic action, re-anchor the cursor, and allow brief OS settle."""
        now = self._clock()
        pos = self._cursor_pos_fn()
        with self._lock:
            self._in_synthetic_exec = False
            self._synthetic_until = max(self._synthetic_until, now + max(0.0, float(settle_s)))
            if pos is not None:
                self._last_pos = pos
                self._synthetic_target = pos

    def sync_cursor_anchor(self) -> None:
        """Snapshot the current physical cursor position as the baseline after resume or synthetic move."""
        pos = self._cursor_pos_fn()
        with self._lock:
            self._last_pos = pos

    def set_suspended(self, suspended: bool) -> None:
        """Suspend detection while SkyCore is already paused or waiting for a user dialog."""
        with self._lock:
            self._suspended = bool(suspended)
            if not suspended:
                self._last_pos = self._cursor_pos_fn()

    def start(self) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            # L5: Use a fresh per-run Event so a lingering previous thread stays permanently stopped
            run_stop = threading.Event()
            self._stop_evt = run_stop
            self._suspended = False
            self._last_pos = self._cursor_pos_fn()
            self._thread = threading.Thread(
                target=self._loop,
                args=(run_stop,),
                name="nova-skycore-takeover",
                daemon=True,
            )
            self._thread.start()

    def stop(self) -> None:
        with self._lock:
            self._stop_evt.set()
            t = self._thread
            self._thread = None
        if t is not None and t.is_alive() and t is not threading.current_thread():
            t.join(timeout=1.0)

    def check_once(self) -> Optional[str]:
        """Run one takeover poll cycle; returns takeover reason string if user took control, else None."""
        now = self._clock()
        with self._lock:
            if self._suspended:
                return None
            in_synthetic = self._in_synthetic_exec or (now <= self._synthetic_until)
            if not in_synthetic and self._synthetic_target is not None:
                # H8: Clear expired synthetic target so it cannot mask future human cursor motion
                self._synthetic_target = None
            prev = self._last_pos
            syn_target = self._synthetic_target

        cur = self._cursor_pos_fn()
        if in_synthetic:
            if cur is not None:
                with self._lock:
                    self._last_pos = cur
            return None

        if cur is not None and prev is not None:
            dist_prev = math.hypot(cur[0] - prev[0], cur[1] - prev[1])
            dist_target = math.hypot(cur[0] - syn_target[0], cur[1] - syn_target[1]) if syn_target else dist_prev
            if dist_prev >= self._move_threshold_px and dist_target >= self._move_threshold_px:
                with self._lock:
                    # H8: Re-check suspended/synthetic under lock to eliminate TOCTOU false positives
                    if self._suspended or self._in_synthetic_exec or self._clock() <= self._synthetic_until:
                        self._last_pos = cur
                        return None
                    self._last_pos = cur
                    self._suspended = True
                return "User moved mouse — paused for human takeover."
        elif cur is not None:
            with self._lock:
                self._last_pos = cur

        if self._any_user_key_down_fn():
            with self._lock:
                if self._suspended or self._in_synthetic_exec or self._clock() <= self._synthetic_until:
                    return None
                self._suspended = True
            return "User keyboard input detected — paused for human takeover."
        return None

    def _loop(self, stop_evt: Optional[threading.Event] = None) -> None:
        evt = stop_evt or self._stop_evt
        while not evt.is_set():
            try:
                reason = self.check_once()
                if reason:
                    self._on_takeover(reason)
            except Exception:
                pass
            evt.wait(self._poll_interval_s)


class SkySafetyGate:
    """Fail-closed safety gate bridging SkyCore actions to Glass Nova's PermissionManager & ApprovedActionBroker."""

    def __init__(
        self,
        broker: Any,
        permission_manager: Any = None,
        confirm_high_risk: Optional[Callable[[SkyAction, str], bool]] = None,
    ):
        self.broker = broker
        if permission_manager is None:
            from permissions import permissions as _default_perms
            self.permissions = _default_perms
        else:
            self.permissions = permission_manager
        self._confirm_high_risk = confirm_high_risk

    @staticmethod
    def is_ai_permission_grant_attempt(sky_action: SkyAction) -> bool:
        """Block any attempt by an AI plan to self-grant permissions."""
        action_name = str(sky_action.action or "").strip()
        if action_name != "manage_permission":
            return False
        act = str((sky_action.arguments or {}).get("action") or "").strip().lower()
        return act in ("grant", "allow", "yes", "enable", "allow_session", "allow_once")

    @staticmethod
    def classify_high_risk(sky_action: SkyAction) -> Optional[str]:
        """Return a human-readable high-risk reason if the action requires explicit confirmation, else None."""
        action_name = str(sky_action.action or "").strip()
        if sky_action.high_risk_override:
            return f"Explicitly flagged high-risk action '{action_name}'."
        if action_name in _HIGH_RISK_ACTIONS:
            return f"Critical action '{action_name}' modifies files or application state."
        # L4: Strictly read-only query/status tools should not false-positive on words like 'delete'/'remove' in queries
        if action_name in ("search_web", "play_youtube", "open_url", "list_folder", "system_status", "calculator_operation"):
            return None
        text_fields = [sky_action.description]
        for v in (sky_action.arguments or {}).values():
            if isinstance(v, str):
                text_fields.append(v)
        combined = " ".join(text_fields)
        m = _HIGH_RISK_TEXT_RE.search(combined)
        if m:
            return f"High-risk operation detected ('{m.group(0)}')."
        return None

    def validate_and_execute(
        self,
        sky_action: SkyAction,
        abort_event: Optional[threading.Event] = None,
    ) -> Dict[str, Any]:
        """Validate schema, block self-grants, enforce high-risk confirmation, and execute via ApprovedActionBroker."""
        if abort_event is not None and abort_event.is_set():
            return {
                "ok": False,
                "verified": False,
                "denied": True,
                "aborted": True,
                "message": "Action prevented: SkyCore run is already aborted.",
            }

        if self.is_ai_permission_grant_attempt(sky_action):
            return {
                "ok": False,
                "verified": False,
                "denied": True,
                "permission_denied": True,
                "message": "AI models cannot grant permissions. The user must approve permissions explicitly.",
            }

        from nova.tools.validation import validate_proposed_action
        payload = sky_action.to_broker_dict()
        valid, reason = validate_proposed_action(payload)
        if not valid:
            return {
                "ok": False,
                "verified": False,
                "denied": True,
                "message": f"Blocked invalid or unsafe action: {reason}",
            }

        high_risk_reason = self.classify_high_risk(sky_action)
        high_risk_confirmed: Optional[bool] = None
        if high_risk_reason is not None:
            if not callable(self._confirm_high_risk):
                return {
                    "ok": False,
                    "verified": False,
                    "denied": True,
                    "permission_denied": True,
                    "high_risk_confirmed": False,
                    "message": f"Blocked fail-closed: {high_risk_reason} (no user confirmation handler).",
                }
            approved = bool(self._confirm_high_risk(sky_action, high_risk_reason))
            high_risk_confirmed = approved
            if not approved:
                return {
                    "ok": False,
                    "verified": False,
                    "denied": True,
                    "permission_denied": True,
                    "high_risk_confirmed": False,
                    "message": f"User declined high-risk action: {high_risk_reason}",
                }

        if abort_event is not None and abort_event.is_set():
            return {
                "ok": False,
                "verified": False,
                "denied": True,
                "aborted": True,
                "message": "Action prevented: SkyCore run aborted before execution.",
            }

        if self.broker is None:
            return {
                "ok": False,
                "verified": False,
                "denied": True,
                "message": "Blocked fail-closed: no ApprovedActionBroker configured.",
            }

        broker_res = self.broker.execute(payload)
        if not isinstance(broker_res, dict):
            return {"ok": False, "verified": False, "message": "Invalid broker response."}
        broker_res = dict(broker_res)
        # Step 3 + L4: Surface real tool output (e.g. "The answer is 144.", CPU/RAM/battery) in top-level 'message'
        inner = broker_res.get("result")
        if isinstance(inner, dict) and ("cpu_percent" in inner or "memory_percent" in inner):
            parts = []
            if inner.get("cpu_percent") is not None:
                parts.append(f"CPU {inner['cpu_percent']}%")
            if inner.get("memory_percent") is not None:
                parts.append(f"RAM {inner['memory_percent']}%")
            if inner.get("battery_percent") is not None:
                parts.append(f"Battery {inner['battery_percent']}%")
            if parts:
                broker_res["message"] = "System status: " + ", ".join(parts) + "."
        if not str(broker_res.get("message") or "").strip():
            extracted = ""
            if isinstance(inner, dict):
                extracted = str(inner.get("message") or inner.get("output") or inner.get("text") or "").strip()
            elif isinstance(inner, str):
                extracted = inner.strip()
            if not extracted:
                extracted = str(broker_res.get("output") or "").strip()
            if extracted:
                broker_res["message"] = extracted
        if high_risk_confirmed is not None:
            broker_res["high_risk_confirmed"] = high_risk_confirmed
        return broker_res


__all__ = [
    "release_held_inputs",
    "DoubleEscDetector",
    "EmergencyStopMonitor",
    "HumanTakeoverDetector",
    "SkySafetyGate",
]
