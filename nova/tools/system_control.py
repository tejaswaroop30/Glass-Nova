"""Windows system volume, brightness, health status, and screenshot tools for Glass Nova."""
from __future__ import annotations

import io
import subprocess

from tools_files import _is_protected_path, _resolve_path
from tools_state import WORKSPACE, _check_perm, _err, _ok


def volume_control(action: str, steps: int = 2, value: int = None, amount: int = None):
    """Control Windows master volume. Supports exact percentages and relative changes."""
    com_inited = False
    try:
        try:
            import comtypes
            comtypes.CoInitialize()
            com_inited = True
        except Exception:
            pass
        a = str(action).lower().strip().replace("-", "_").replace(" ", "_")
        if a in ("mute", "unmute", "toggle_mute", "toggle"):
            # H8 + H10: Set explicit mute/unmute state via COM-initialized pycaw when available
            if a in ("mute", "unmute"):
                try:
                    from pycaw.pycaw import AudioUtilities
                    device = AudioUtilities.GetSpeakers()
                    ep = getattr(device, "EndpointVolume", None)
                    if ep is not None:
                        want_mute = 1 if a == "mute" else 0
                        ep.SetMute(want_mute, None)
                        return _ok("Muted system audio." if want_mute else "Unmuted system audio.", muted=bool(want_mute))
                except Exception:
                    pass
            import pyautogui
            pyautogui.press("volumemute")
            return _ok("Toggled system volume mute.")

        from pycaw.pycaw import AudioUtilities
        device = AudioUtilities.GetSpeakers()

        # Current pycaw versions expose volume_percent on AudioDevice.
        current = int(round(float(device.volume_percent)))

        if a in ("get", "current", "status", "read"):
            return _ok(f"Volume is {current} percent.", volume=current)

        if a in ("set", "to", "set_volume", "volume_to", "percent", "percentage"):
            target = value if value is not None else steps
        elif a in ("up", "increase", "louder", "raise", "increase_volume"):
            delta = amount if amount is not None else steps
            target = current + max(1, int(delta))
        elif a in ("down", "decrease", "quieter", "lower", "decrease_volume"):
            delta = amount if amount is not None else steps
            target = current - max(1, int(delta))
        else:
            return _err("Unknown volume action. Use set, increase, decrease, get, or mute.")

        target = max(0, min(100, int(target)))
        device.volume_percent = target

        # Confirm the actual Windows volume once.
        actual = int(round(float(device.volume_percent)))
        if abs(actual - target) > 1:
            return _err(
                f"Windows did not confirm the requested volume. Requested {target} percent; current reading is {actual} percent."
            )
        return _ok(f"Volume set to {target} percent.", volume=actual)
    except Exception as e:
        return _err(f"Could not control volume: {e}")
    finally:
        if com_inited:
            try:
                import comtypes
                comtypes.CoUninitialize()
            except Exception:
                pass


def _windows_brightness_get():
    """Return the current Windows WMI brightness percentage, or None."""
    ps = r"""$v = Get-CimInstance -Namespace root/WMI -ClassName WmiMonitorBrightness -ErrorAction Stop | Select-Object -First 1 -ExpandProperty CurrentBrightness; if ($null -eq $v) { exit 2 }; [Console]::Write($v)"""
    r = subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", ps],
        capture_output=True,
        text=True,
        timeout=5,
    )
    if r.returncode != 0 or not r.stdout.strip():
        return None
    return max(0, min(100, int(float(r.stdout.strip()))))


def _windows_brightness_set(percent: int):
    """Set Windows WMI brightness percentage on supported internal displays."""
    percent = max(0, min(100, int(percent)))
    ps = (
        "$methods = Get-CimInstance -Namespace root/WMI -ClassName WmiMonitorBrightnessMethods -ErrorAction Stop; "
        "if (-not $methods) { throw 'No Windows brightness control interface was found.' }; "
        f"$methods | Invoke-CimMethod -MethodName WmiSetBrightness -Arguments @{{Timeout=0;Brightness={percent}}} -ErrorAction Stop | Out-Null"
    )
    r = subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", ps],
        capture_output=True,
        text=True,
        timeout=7,
    )
    if r.returncode != 0:
        msg = (r.stderr or r.stdout or "Windows rejected the brightness change.").strip()
        raise OSError(msg)


def brightness_control(action: str, steps: int = 1, value: int = None, amount: int = None):
    """Control actual Windows display brightness with exact or relative percentages."""
    try:
        a = str(action).lower().strip().replace("-", "_").replace(" ", "_")
        if a in ("set", "to", "set_brightness", "brightness_to", "percent", "percentage"):
            target = value if value is not None else steps
        elif a in ("up", "increase", "brighter", "raise", "increase_brightness"):
            current = _windows_brightness_get()
            if current is None:
                return _err("Windows did not report the current brightness.")
            delta = amount if amount is not None else steps
            target = min(100, current + max(1, int(delta)))
        elif a in ("down", "decrease", "darker", "lower", "decrease_brightness"):
            current = _windows_brightness_get()
            if current is None:
                return _err("Windows did not report the current brightness.")
            delta = amount if amount is not None else steps
            target = max(0, current - max(1, int(delta)))
        elif a in ("get", "current", "status", "read"):
            current = _windows_brightness_get()
            if current is None:
                return _err("Windows did not report the current brightness.")
            return _ok(f"Brightness is {current} percent.", brightness=current)
        else:
            return _err("Unknown brightness action. Use set, increase, decrease, or get.")

        target = max(0, min(100, int(target)))
        _windows_brightness_set(target)
        actual = _windows_brightness_get()
        if actual is not None and abs(actual - target) > 1:
            return _err(
                f"Windows did not confirm the requested brightness. Requested {target} percent; current reading is {actual} percent."
            )
        return _ok(f"Brightness set to {target} percent.", brightness=actual if actual is not None else target)
    except Exception as e:
        return _err(f"Could not control brightness: {e}")


def system_status():
    try:
        import psutil
        battery = psutil.sensors_battery()
        return _ok(
            "System status",
            cpu_percent=psutil.cpu_percent(0.3),
            memory_percent=psutil.virtual_memory().percent,
            battery_percent=None if battery is None else battery.percent,
        )
    except Exception as e:
        return _err(f"Could not read system status: {e}")


def take_screenshot(path: str = ""):
    if not _check_perm("screen_view", "Take desktop screenshot"):
        return _err("Screen viewing permission was denied.", permission_denied=True)
    try:
        if path:
            p = _resolve_path(path)
            prot = _is_protected_path(p)
            if prot:
                return _err(prot)
            try:
                in_workspace = p.resolve().is_relative_to(WORKSPACE.resolve())
            except Exception:
                in_workspace = False
            if not in_workspace:
                if not _check_perm("file_modify", f"Save screenshot to custom path '{p}'"):
                    return _err("File modification permission was denied for custom screenshot path.", permission_denied=True)
                if p.exists():
                    return _err(f"Refusing to overwrite existing file outside workspace: {p}")
        else:
            p = WORKSPACE / "screen.png"
        from screen_agent import capture_screen_with_metadata, ensure_dpi_awareness
        ensure_dpi_awareness()
        meta = capture_screen_with_metadata(max_dimension=4096, quality=95)
        p.parent.mkdir(parents=True, exist_ok=True)
        from PIL import Image
        Image.open(io.BytesIO(meta["bytes"])).save(p)
        return _ok(
            f"Screenshot captured to {p}.",
            path=str(p),
            width=meta["screen_width"],
            height=meta["screen_height"],
        )
    except Exception as e:
        return _err(f"Could not capture screenshot: {e}")


__all__ = [
    "volume_control",
    "_windows_brightness_get",
    "_windows_brightness_set",
    "brightness_control",
    "system_status",
    "take_screenshot",
]
