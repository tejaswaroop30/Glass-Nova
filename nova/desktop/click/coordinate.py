"""nova.desktop.click.coordinate - DPI-aware coordinate mapping and screen metrics.

Provides physical screen coordinate conversion from normalized vision coordinates
and pixel coordinates, plus DPI awareness initialization for Windows.
"""
import ctypes
from ctypes import wintypes
from typing import Any, Dict, Optional, Tuple


_dpi_initialized = False


def ensure_dpi_awareness() -> None:
    """Ensure the process is DPI-aware so Win32, PIL, UIA, and PyAutoGUI share physical pixels.

    Sets Per-Monitor DPI Awareness V2 (preferred), falling back to Per-Monitor V1
    and then System DPI Awareness. Idempotent — safe to call multiple times.
    """
    global _dpi_initialized
    if _dpi_initialized:
        return
    try:
        user32 = ctypes.windll.user32
        try:
            # DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 (-4)
            if user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4)):
                _dpi_initialized = True
                return
        except Exception:
            pass
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(2)  # PROCESS_PER_MONITOR_DPI_AWARE
            _dpi_initialized = True
            return
        except Exception:
            pass
        try:
            user32.SetProcessDPIAware()
            _dpi_initialized = True
            return
        except Exception:
            pass
    except Exception:
        pass


def get_screen_metrics(prefer_active_monitor: bool = False) -> Dict[str, Any]:
    """Return physical primary or active-monitor screen dimensions, origin, and DPI scale factor.

    Args:
        prefer_active_monitor: If True, use the monitor containing the foreground window
            or cursor position; otherwise use the primary monitor.

    Returns:
        Dict with keys: width, height, origin_x, origin_y, dpi_scale
    """
    ensure_dpi_awareness()
    w, h = 1920, 1080
    ox, oy = 0, 0
    dpi_scale = 1.0
    try:
        user32 = ctypes.windll.user32
        pw = int(user32.GetSystemMetrics(0))
        ph = int(user32.GetSystemMetrics(1))
        if pw > 0 and ph > 0:
            w, h = pw, ph
        if prefer_active_monitor:
            try:
                class MONITORINFO(ctypes.Structure):
                    _fields_ = [
                        ("cbSize", wintypes.DWORD),
                        ("rcMonitor", wintypes.RECT),
                        ("rcWork", wintypes.RECT),
                        ("dwFlags", wintypes.DWORD),
                    ]
                hwnd = user32.GetForegroundWindow()
                # MONITOR_DEFAULTTONEAREST = 2
                hmon = user32.MonitorFromWindow(hwnd, 2) if hwnd else 0
                if not hmon:
                    pt = wintypes.POINT()
                    user32.GetCursorPos(ctypes.byref(pt))
                    hmon = user32.MonitorFromPoint(pt, 2)
                if hmon:
                    mi = MONITORINFO()
                    mi.cbSize = ctypes.sizeof(MONITORINFO)
                    if user32.GetMonitorInfoW(hmon, ctypes.byref(mi)):
                        mw = int(mi.rcMonitor.right - mi.rcMonitor.left)
                        mh = int(mi.rcMonitor.bottom - mi.rcMonitor.top)
                        if mw > 0 and mh > 0:
                            ox = int(mi.rcMonitor.left)
                            oy = int(mi.rcMonitor.top)
                            w, h = mw, mh
            except Exception:
                pass
        try:
            dpi = int(user32.GetDpiForSystem())
            if dpi > 0:
                dpi_scale = round(dpi / 96.0, 3)
        except Exception:
            pass
    except Exception:
        try:
            import pyautogui
            pw, ph = pyautogui.size()
            if pw > 0 and ph > 0:
                w, h = int(pw), int(ph)
        except Exception:
            pass
    return {
        "width": w,
        "height": h,
        "origin_x": ox,
        "origin_y": oy,
        "dpi_scale": dpi_scale,
    }


def normalized_to_screen_coords(
    norm_y: float,
    norm_x: float,
    meta: Optional[Dict[str, Any]] = None,
) -> Tuple[int, int]:
    """Convert normalized [0..1000] (y, x) image coordinates to physical screen (x, y) pixels.

    Args:
        norm_y: Normalized Y coordinate (0 = top, 1000 = bottom)
        norm_x: Normalized X coordinate (0 = left, 1000 = right)
        meta: Optional screen metadata dict with screen_width, screen_height, origin_x, origin_y.
            If omitted, calls get_screen_metrics().

    Returns:
        Tuple of (physical_x, physical_y) in screen pixel coordinates.
    """
    if meta and meta.get("screen_width") and meta.get("screen_height"):
        sw = int(meta["screen_width"])
        sh = int(meta["screen_height"])
        ox = int(meta.get("origin_x", 0))
        oy = int(meta.get("origin_y", 0))
    else:
        m = get_screen_metrics()
        sw, sh, ox, oy = m["width"], m["height"], m["origin_x"], m["origin_y"]

    nx = max(0.0, min(1000.0, float(norm_x))) / 1000.0
    ny = max(0.0, min(1000.0, float(norm_y))) / 1000.0
    px = ox + int(round(nx * max(1, sw - 1)))
    py = oy + int(round(ny * max(1, sh - 1)))
    px = max(ox, min(ox + sw - 1, px))
    py = max(oy, min(oy + sh - 1, py))
    return px, py


def image_pixels_to_screen_coords(
    img_x: float,
    img_y: float,
    meta: Dict[str, Any],
) -> Tuple[int, int]:
    """Convert pixel coordinates inside a resized screenshot to physical screen (x, y) pixels.

    Args:
        img_x: X coordinate within the screenshot image (0 = left)
        img_y: Y coordinate within the screenshot image (0 = top)
        meta: Screen metadata dict with screen_width, screen_height, image_width, image_height,
            origin_x, origin_y.

    Returns:
        Tuple of (physical_x, physical_y) in screen pixel coordinates.
    """
    sw = int(meta.get("screen_width") or get_screen_metrics()["width"])
    sh = int(meta.get("screen_height") or get_screen_metrics()["height"])
    iw = max(1, int(meta.get("image_width") or sw))
    ih = max(1, int(meta.get("image_height") or sh))
    ox = int(meta.get("origin_x", 0))
    oy = int(meta.get("origin_y", 0))

    px = ox + int(round(float(img_x) * (sw / float(iw))))
    py = oy + int(round(float(img_y) * (sh / float(ih))))
    px = max(ox, min(ox + sw - 1, px))
    py = max(oy, min(oy + sh - 1, py))
    return px, py


def get_active_window_title() -> str:
    """Returns the title of the currently focused window on Windows."""
    try:
        user32 = ctypes.windll.user32
        hwnd = user32.GetForegroundWindow()
        length = user32.GetWindowTextLengthW(hwnd)
        buff = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(hwnd, buff, length + 1)
        return buff.value or "Desktop"
    except Exception:
        return "Desktop"