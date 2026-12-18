"""nova.skycore.grounding - Hybrid Windows UIA + Set-of-Mark visual grounding engine."""
from __future__ import annotations

import ctypes
from dataclasses import dataclass, field
from enum import Enum
import hashlib
import io
import sys
import threading
import time
import uuid
from typing import Any, Callable, Dict, FrozenSet, List, Optional, Sequence, Tuple, Union

from .types import _safe_redact, utc_now_iso


class GroundingSource(str, Enum):
    """Origin of a grounded desktop target."""

    UIA = "uia"
    VISION = "vision"
    HYBRID = "hybrid"


# Supported background Windows UIAutomation pattern IDs
UIA_PATTERN_IDS: Dict[str, int] = {
    "InvokePattern": 10000,
    "ValuePattern": 10002,
    "ExpandCollapsePattern": 10005,
    "SelectionItemPattern": 10010,
    "TogglePattern": 10015,
}

# Interactive UIA ControlType IDs -> human-readable labels
_UIA_CONTROL_TYPES: Dict[int, str] = {
    50000: "Button",
    50002: "CheckBox",
    50003: "ComboBox",
    50004: "Edit",
    50005: "Hyperlink",
    50007: "ListItem",
    50011: "MenuItem",
    50013: "RadioButton",
    50015: "Slider",
    50016: "Spinner",
    50019: "TabItem",
    50024: "TreeItem",
    50031: "SplitButton",
    50033: "DataItem",
}


@dataclass(frozen=True)
class BoundingRect:
    """Physical screen bounding rectangle with multi-monitor and DPI helpers."""

    left: int
    top: int
    right: int
    bottom: int

    @property
    def width(self) -> int:
        return max(0, int(self.right) - int(self.left))

    @property
    def height(self) -> int:
        return max(0, int(self.bottom) - int(self.top))

    @property
    def center(self) -> Tuple[int, int]:
        return (int(self.left) + self.width // 2, int(self.top) + self.height // 2)

    def is_valid(self, min_size: int = 2) -> bool:
        return self.width >= min_size and self.height >= min_size

    def contains(self, x: int, y: int) -> bool:
        return self.left <= x <= self.right and self.top <= y <= self.bottom

    def iou(self, other: "BoundingRect") -> float:
        ix1 = max(self.left, other.left)
        iy1 = max(self.top, other.top)
        ix2 = min(self.right, other.right)
        iy2 = min(self.bottom, other.bottom)
        iw = max(0, ix2 - ix1)
        ih = max(0, iy2 - iy1)
        inter = iw * ih
        if inter <= 0:
            return 0.0
        area_a = self.width * self.height
        area_b = other.width * other.height
        denom = float(area_a + area_b - inter)
        return (inter / denom) if denom > 0 else 0.0

    def to_image_coords(self, screen_meta: Dict[str, Any]) -> Tuple[int, int, int, int]:
        """Map physical screen rectangle onto resized screenshot image pixel coordinates.

        Preserves multi-monitor origin_x/origin_y offsets and DPI scaling ratios.
        """
        sw = max(1, int(screen_meta.get("screen_width") or 1920))
        sh = max(1, int(screen_meta.get("screen_height") or 1080))
        iw = max(1, int(screen_meta.get("image_width") or sw))
        ih = max(1, int(screen_meta.get("image_height") or sh))
        ox = int(screen_meta.get("origin_x", 0))
        oy = int(screen_meta.get("origin_y", 0))

        sx = iw / float(sw)
        sy = ih / float(sh)
        x1 = max(0, min(iw - 1, int(round((self.left - ox) * sx))))
        y1 = max(0, min(ih - 1, int(round((self.top - oy) * sy))))
        x2 = max(x1 + 1, min(iw, int(round((self.right - ox) * sx))))
        y2 = max(y1 + 1, min(ih, int(round((self.bottom - oy) * sy))))
        return (x1, y1, x2, y2)

    def to_dict(self) -> Dict[str, int]:
        return {
            "left": int(self.left),
            "top": int(self.top),
            "right": int(self.right),
            "bottom": int(self.bottom),
            "width": self.width,
            "height": self.height,
        }


@dataclass
class GroundedTarget:
    """Unified representation of an interactive UI target bound to a single observation."""

    target_id: str
    observation_id: str
    marker_id: int
    name: str
    control_type: str
    rect: BoundingRect
    hwnd: int = 0
    uia_runtime_id: Optional[Tuple[int, ...]] = None
    automation_id: str = ""
    patterns: FrozenSet[str] = field(default_factory=frozenset)
    source: GroundingSource = GroundingSource.UIA
    confidence: float = 1.0
    timestamp: str = field(default_factory=utc_now_iso)
    uia_element: Any = field(default=None, repr=False)

    @property
    def center(self) -> Tuple[int, int]:
        return self.rect.center

    @property
    def supports_background_uia(self) -> bool:
        return self.uia_element is not None and bool(self.patterns)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "target_id": self.target_id,
            "observation_id": self.observation_id,
            "marker_id": self.marker_id,
            "name": _safe_redact(self.name)[:160],
            "control_type": self.control_type,
            "rect": self.rect.to_dict(),
            "center": list(self.center),
            "hwnd": int(self.hwnd),
            "uia_runtime_id": list(self.uia_runtime_id) if self.uia_runtime_id else None,
            "automation_id": _safe_redact(self.automation_id)[:120],
            "patterns": sorted(self.patterns),
            "source": self.source.value,
            "confidence": round(float(self.confidence), 3),
            "timestamp": self.timestamp,
            "supports_background_uia": self.supports_background_uia,
        }


@dataclass
class GroundedObservation:
    """Immutable snapshot of grounded desktop targets and Set-of-Mark annotated image."""

    observation_id: str
    timestamp: str
    monotonic_ts: float
    hwnd: int
    window_title: str
    screen_meta: Dict[str, Any]
    annotated_image_bytes: bytes
    targets: List[GroundedTarget]
    screen_fingerprint: str
    marker_map: Dict[int, GroundedTarget] = field(default_factory=dict)
    target_map: Dict[str, GroundedTarget] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.marker_map:
            self.marker_map = {t.marker_id: t for t in self.targets}
        if not self.target_map:
            self.target_map = {t.target_id: t for t in self.targets}

    def resolve_target(self, target_ref: Union[str, int]) -> Optional[GroundedTarget]:
        """Validate and resolve a model-supplied target_id or Set-of-Mark marker number."""
        # L7: bool is a subclass of int in Python; reject booleans explicitly
        if isinstance(target_ref, bool):
            return None
        if isinstance(target_ref, int):
            return self.marker_map.get(target_ref)
        raw = str(target_ref or "").strip()
        if not raw:
            return None
        if raw in self.target_map:
            return self.target_map[raw]
        if raw.startswith("#") and raw[1:].isdigit():
            return self.marker_map.get(int(raw[1:]))
        if raw.isdigit():
            return self.marker_map.get(int(raw))
        return None

    def to_prompt_summary(self, max_items: int = 40) -> str:
        """Compact, secret-redacted target table for multimodal planners."""
        lines = [
            f"Observation {self.observation_id} | Window: {_safe_redact(self.window_title)[:100]}",
            "Grounded Targets (use marker_id or target_id):",
        ]
        for t in self.targets[:max_items]:
            pats = ",".join(sorted(t.patterns)) if t.patterns else "vision_only"
            lines.append(
                f"  [#{t.marker_id} | {t.target_id}] {t.control_type}: '{_safe_redact(t.name)[:80]}' "
                f"at {t.center} ({t.source.value}, patterns={pats})"
            )
        return "\n".join(lines)

    def to_planner_payload(self, max_items: int = 40) -> Dict[str, Any]:
        """Bundle Set-of-Mark annotated screenshot together with its target/marker mappings for planners."""
        limited = self.targets[:max_items]
        safe_meta = {k: v for k, v in (self.screen_meta or {}).items() if k != "bytes"}
        target_dicts = [t.to_dict() for t in limited]
        return {
            "observation_id": self.observation_id,
            "timestamp": self.timestamp,
            "hwnd": int(self.hwnd),
            "window_title": _safe_redact(self.window_title)[:120],
            "screen_meta": safe_meta,
            "screen_fingerprint": self.screen_fingerprint,
            "annotated_image_bytes": self.annotated_image_bytes,
            "targets": target_dicts,
            "marker_map": {t["marker_id"]: t for t in target_dicts},
            "prompt_summary": self.to_prompt_summary(max_items=max_items),
        }


def is_window_hung(hwnd: int) -> bool:
    """Return True if Windows reports the target window is hung (Not Responding)."""
    if not hwnd or sys.platform != "win32":
        return False
    try:
        return bool(ctypes.windll.user32.IsHungAppWindow(ctypes.c_void_p(int(hwnd))))
    except Exception:
        return False


import queue as _queue

_MTA_ANCHOR_LOCK = threading.Lock()
_MTA_ANCHOR_STARTED = False


def _ensure_mta_anchor() -> None:
    """Keep a lightweight process-wide COM MTA anchor thread alive on Windows so UIA COM proxies
    are never torn down when individual bounded UIA worker threads exit."""
    global _MTA_ANCHOR_STARTED
    if sys.platform != "win32" or _MTA_ANCHOR_STARTED:
        return
    with _MTA_ANCHOR_LOCK:
        if _MTA_ANCHOR_STARTED:
            return
        ready = threading.Event()

        def _anchor() -> None:
            try:
                import comtypes
                comtypes.CoInitializeEx(0)  # COINIT_MULTITHREADED
            except Exception:
                pass
            ready.set()
            # Sleep cleanly for process lifetime (daemon thread exits automatically with process)
            threading.Event().wait()

        t = threading.Thread(target=_anchor, name="nova-skycore-mta-anchor", daemon=True)
        t.start()
        ready.wait(timeout=0.5)
        _MTA_ANCHOR_STARTED = True


class _PersistentUIAWorker:
    """Persistent COM MTA worker thread that runs bounded UIA calls without tearing down the MTA.

    If a hung target window blocks the worker past timeout/abort, the wedged thread is abandoned
    (daemon) and a fresh MTA worker is spawned for subsequent calls.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._q: Optional[_queue.Queue] = None
        self._thread: Optional[threading.Thread] = None

    def _spawn(self) -> _queue.Queue:
        _ensure_mta_anchor()
        q: _queue.Queue = _queue.Queue()
        ready = threading.Event()

        def _loop() -> None:
            if sys.platform == "win32":
                try:
                    import comtypes
                    comtypes.CoInitializeEx(0)
                except Exception:
                    pass
            ready.set()
            while True:
                item = q.get()
                if item is None:
                    break
                fn, done_evt, box = item
                try:
                    box["val"] = fn()
                    box["ok"] = True
                except Exception as exc:
                    box["err"] = f"error:{type(exc).__name__}: {exc}"
                finally:
                    done_evt.set()

        t = threading.Thread(target=_loop, name="nova-skycore-uia-mta", daemon=True)
        t.start()
        # Wait for one-time worker COM/MTA initialization before starting the caller's UIA call timeout.
        ready.wait(timeout=2.0)
        self._q = q
        self._thread = t
        return q

    def submit(
        self,
        fn: Callable[[], Any],
        timeout_s: float,
        abort_event: Optional[threading.Event],
        poll_interval_s: float,
    ) -> Tuple[bool, Any, Optional[str]]:
        done = threading.Event()
        box: Dict[str, Any] = {"ok": False, "val": None, "err": None}
        with self._lock:
            q = self._q if (self._q is not None and self._thread is not None and self._thread.is_alive()) else self._spawn()
            q.put((fn, done, box))

        deadline = time.monotonic() + max(0.05, float(timeout_s))
        step = max(0.005, min(0.05, float(poll_interval_s)))
        while not done.is_set():
            if abort_event is not None and abort_event.is_set():
                # Detach wedged worker so next call gets a fresh MTA worker; enqueue None sentinel so it exits once unblocked
                with self._lock:
                    if self._q is q:
                        self._q = None
                        self._thread = None
                try:
                    q.put_nowait(None)
                except Exception:
                    pass
                return False, None, "aborted"
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                with self._lock:
                    if self._q is q:
                        self._q = None
                        self._thread = None
                try:
                    q.put_nowait(None)
                except Exception:
                    pass
                return False, None, "timeout"
            done.wait(timeout=min(step, remaining))

        if abort_event is not None and abort_event.is_set():
            return False, None, "aborted"
        if box["ok"]:
            return True, box["val"], None
        return False, None, str(box["err"] or "error:unknown")


_UIA_WORKER = _PersistentUIAWorker()


def run_uia_bounded(
    fn: Callable[[], Any],
    timeout_s: float = 1.5,
    abort_event: Optional[threading.Event] = None,
    poll_interval_s: float = 0.02,
) -> Tuple[bool, Any, Optional[str]]:
    """Run a synchronous UIA COM operation on a persistent MTA worker with strict timeout & abort awareness.

    Keeps the process MTA intact across discovery & execution while isolating hung target windows.
    Returns (ok, value, error_reason) where error_reason is None, 'aborted', 'timeout', or 'error:...'.
    """
    if abort_event is not None and abort_event.is_set():
        return False, None, "aborted"
    return _UIA_WORKER.submit(fn, timeout_s=timeout_s, abort_event=abort_event, poll_interval_s=poll_interval_s)


def _compute_fingerprint(raw_bytes: bytes) -> str:
    if not raw_bytes:
        return ""
    return hashlib.sha256(raw_bytes).hexdigest()[:24]


def _compute_uia_fingerprint(window_title: str, targets: Sequence[GroundedTarget]) -> str:
    """Deterministic fingerprint for UIA-only observations (supports stale-target checks without screenshots)."""
    parts = [str(window_title or "")[:120]]
    for t in targets[:40]:
        parts.append(f"{t.control_type}:{t.name[:40]}:{t.rect.left},{t.rect.top},{t.rect.right},{t.rect.bottom}")
    return hashlib.sha256("|".join(parts).encode("utf-8", errors="ignore")).hexdigest()[:24]


def _lightweight_window_meta(hwnd: int) -> Dict[str, Any]:
    """Collect active window title and DPI-aware monitor bounds without capturing a screenshot (~0.1ms)."""
    title = ""
    sw, sh = 1920, 1080
    ox, oy = 0, 0
    if sys.platform == "win32":
        try:
            try:
                from screen_agent import ensure_dpi_awareness
                ensure_dpi_awareness()
            except Exception:
                pass
            user32 = ctypes.WinDLL("user32", use_last_error=True)
            user32.GetSystemMetrics.argtypes = [ctypes.c_int]
            user32.GetSystemMetrics.restype = ctypes.c_int
            user32.GetWindowTextW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_int]
            user32.GetWindowTextW.restype = ctypes.c_int
            sw = int(user32.GetSystemMetrics(0) or 1920)
            sh = int(user32.GetSystemMetrics(1) or 1080)
            if hwnd:
                buf = ctypes.create_unicode_buffer(256)
                length = int(user32.GetWindowTextW(ctypes.c_void_p(int(hwnd)), buf, 256) or 0)
                if length > 0:
                    title = buf.value.strip()
                # H1 + H12: Resolve exact 64-bit HMONITOR bounds for secondary monitors
                try:
                    class _RECT(ctypes.Structure):
                        _fields_ = [("left", ctypes.c_long), ("top", ctypes.c_long), ("right", ctypes.c_long), ("bottom", ctypes.c_long)]

                    class _MONITORINFO(ctypes.Structure):
                        _fields_ = [("cbSize", ctypes.c_ulong), ("rcMonitor", _RECT), ("rcWork", _RECT), ("dwFlags", ctypes.c_ulong)]

                    user32.MonitorFromWindow.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
                    user32.MonitorFromWindow.restype = ctypes.c_void_p
                    user32.GetMonitorInfoW.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
                    user32.GetMonitorInfoW.restype = ctypes.c_int
                    hmon = user32.MonitorFromWindow(ctypes.c_void_p(int(hwnd)), 2)  # MONITOR_DEFAULTTONEAREST
                    if hmon:
                        mi = _MONITORINFO()
                        mi.cbSize = ctypes.sizeof(_MONITORINFO)
                        if user32.GetMonitorInfoW(ctypes.c_void_p(hmon), ctypes.byref(mi)):
                            mw = int(mi.rcMonitor.right - mi.rcMonitor.left)
                            mh = int(mi.rcMonitor.bottom - mi.rcMonitor.top)
                            if mw > 0 and mh > 0:
                                ox = int(mi.rcMonitor.left)
                                oy = int(mi.rcMonitor.top)
                                sw = mw
                                sh = mh
                except Exception:
                    pass
        except Exception:
            pass
    return {
        "active_window": title,
        "screen_width": sw,
        "screen_height": sh,
        "image_width": sw,
        "image_height": sh,
        "origin_x": ox,
        "origin_y": oy,
        "target_hwnd": int(hwnd or 0),
    }


def downscale_vision_snapshot(
    image_bytes: bytes,
    screen_meta: Dict[str, Any],
    max_dimension: int = 1024,
    quality: int = 68,
) -> Tuple[bytes, Dict[str, Any]]:
    """Resize a vision screenshot to <= max_dimension while keeping DPI/multi-monitor metadata exact.

    Updates screen_meta['image_width'] and screen_meta['image_height'] so BoundingRect.to_image_coords()
    stays pixel-accurate across any DPI scale or monitor offset.
    """
    meta = dict(screen_meta or {})
    if not image_bytes or max_dimension <= 0:
        return image_bytes or b"", meta
    try:
        from PIL import Image
        with Image.open(io.BytesIO(image_bytes)) as src:
            w, h = src.size
            if w <= 0 or h <= 0:
                return image_bytes, meta
            max_dim = max(320, int(max_dimension))
            if max(w, h) <= max_dim:
                # M9: Always sync image_width/image_height to actual decoded dimensions
                meta["image_width"] = w
                meta["image_height"] = h
                return image_bytes, meta
            scale = max_dim / float(max(w, h))
            new_w = max(1, int(round(w * scale)))
            new_h = max(1, int(round(h * scale)))
            resized = src.convert("RGB").resize((new_w, new_h), Image.Resampling.LANCZOS)
            out = io.BytesIO()
            resized.save(out, format="JPEG", quality=max(40, min(90, int(quality))))
            meta["image_width"] = new_w
            meta["image_height"] = new_h
            meta["downscaled_from"] = [w, h]
            return out.getvalue(), meta
    except Exception:
        return image_bytes, meta


def annotate_set_of_mark(
    image_bytes: bytes,
    targets: Sequence[GroundedTarget],
    screen_meta: Dict[str, Any],
) -> bytes:
    """Draw numbered Set-of-Mark bounding boxes and badges onto a screenshot using Pillow.

    Preserves multi-monitor origin offsets and DPI scaling via BoundingRect.to_image_coords().
    """
    if not image_bytes or not targets:
        return image_bytes or b""
    try:
        from PIL import Image, ImageDraw
        with Image.open(io.BytesIO(image_bytes)) as src:
            img = src.convert("RGB")
        draw = ImageDraw.Draw(img)
        for t in targets:
            x1, y1, x2, y2 = t.rect.to_image_coords(screen_meta)
            color = (0, 220, 255) if t.source != GroundingSource.VISION else (255, 175, 40)
            draw.rectangle([x1, y1, x2, y2], outline=color, width=2)
            label = str(t.marker_id)
            badge_w = max(18, len(label) * 8 + 8)
            badge_h = 16
            bx1 = max(0, x1)
            by1 = max(0, y1 - badge_h) if y1 >= badge_h else y1
            bx2 = min(img.width, bx1 + badge_w)
            by2 = min(img.height, by1 + badge_h)
            draw.rectangle([bx1, by1, bx2, by2], fill=(12, 22, 38), outline=color, width=1)
            draw.text((bx1 + 4, by1 + 2), label, fill=(255, 255, 255))
        out = io.BytesIO()
        img.save(out, format="JPEG", quality=72)
        return out.getvalue()
    except Exception:
        return image_bytes


def _probe_uia_patterns(element: Any) -> FrozenSet[str]:
    """Detect which of the 5 supported background UIA patterns are available on an element."""
    found = set()
    for pat_name, pat_id in UIA_PATTERN_IDS.items():
        try:
            pat = element.GetCurrentPattern(pat_id)
            if pat is not None:
                found.add(pat_name)
        except Exception:
            continue
    return frozenset(found)


def _default_discover_uia_targets(
    hwnd: int,
    screen_meta: Dict[str, Any],
    max_targets: int = 40,
    budget_s: float = 0.45,
    abort_event: Optional[threading.Event] = None,
) -> List[Dict[str, Any]]:
    """Inspect the target window with Windows UIAutomation within a strict time budget."""
    if not hwnd or is_window_hung(hwnd):
        return []
    if abort_event is not None and abort_event.is_set():
        return []
    try:
        from desktop_agent import _get_uia
        uia, _m = _get_uia()
        root = uia.ElementFromHandle(hwnd)
        if not root:
            return []
        walker = uia.ControlViewWalker
        sw = int(screen_meta.get("screen_width") or 1920)
        sh = int(screen_meta.get("screen_height") or 1080)
        ox = int(screen_meta.get("origin_x", 0))
        oy = int(screen_meta.get("origin_y", 0))
        deadline = time.monotonic() + max(0.05, float(budget_s))

        discovered: List[Dict[str, Any]] = []
        queue = [(root, 0)]
        visited = 0
        while queue and len(discovered) < max_targets and visited < 500 and time.monotonic() < deadline:
            if abort_event is not None and abort_event.is_set():
                break
            node, depth = queue.pop(0)
            visited += 1
            try:
                ctype = int(getattr(node, "CurrentControlType", 0) or 0)
                if ctype in _UIA_CONTROL_TYPES and not getattr(node, "CurrentIsOffscreen", False):
                    r = node.CurrentBoundingRectangle
                    rect = BoundingRect(int(r.left), int(r.top), int(r.right), int(r.bottom))
                    if (
                        rect.is_valid(min_size=4)
                        and rect.width <= sw * 0.85
                        and rect.height <= sh * 0.85
                        and rect.right > ox
                        and rect.bottom > oy
                        and rect.left < ox + sw
                        and rect.top < oy + sh
                    ):
                        name = str(getattr(node, "CurrentName", "") or "").strip()
                        auto_id = str(getattr(node, "CurrentAutomationId", "") or "").strip()
                        patterns = _probe_uia_patterns(node)
                        if name or auto_id or patterns:
                            rt_id = None
                            try:
                                raw_rt = node.GetRuntimeId()
                                if raw_rt:
                                    rt_id = tuple(int(x) for x in raw_rt)
                            except Exception:
                                rt_id = None
                            discovered.append({
                                "name": name or auto_id or _UIA_CONTROL_TYPES[ctype],
                                "control_type": _UIA_CONTROL_TYPES[ctype],
                                "rect": rect,
                                "hwnd": int(hwnd),
                                "uia_runtime_id": rt_id,
                                "automation_id": auto_id,
                                "patterns": patterns,
                                "uia_element": node,
                                "confidence": 1.0,
                            })
            except Exception:
                pass

            if depth < 7:
                try:
                    child = walker.GetFirstChildElement(node)
                    siblings = 0
                    while child and siblings < 100 and time.monotonic() < deadline:
                        queue.append((child, depth + 1))
                        siblings += 1
                        child = walker.GetNextSiblingElement(child)
                except Exception:
                    pass
        return discovered
    except Exception:
        return []


def _default_active_target_hwnd() -> int:
    try:
        from desktop_agent import _top_target_windows
        wins = _top_target_windows(1)
        return int(wins[0]) if wins else 0
    except Exception:
        return 0


class HybridGroundingEngine:
    """Combines Windows UIAutomation discovery with Set-of-Mark visual grounding and stale-target checks."""

    def __init__(
        self,
        capture_fn: Optional[Callable[..., Dict[str, Any]]] = None,
        uia_discover_fn: Optional[Callable[[int, Dict[str, Any], int], List[Dict[str, Any]]]] = None,
        vision_targets_fn: Optional[Callable[[bytes, Dict[str, Any]], List[Dict[str, Any]]]] = None,
        active_hwnd_fn: Optional[Callable[[], int]] = None,
        stale_ttl_s: float = 15.0,
        uia_timeout_s: float = 1.5,
        is_window_hung_fn: Optional[Callable[[int], bool]] = None,
        clock: Callable[[], float] = time.monotonic,
        uia_first: bool = False,
        min_uia_targets: int = 3,
        vision_max_dimension: int = 1024,
        vision_jpeg_quality: int = 65,
    ):
        self._capture_fn = capture_fn
        self._uia_discover_fn = uia_discover_fn
        self._vision_targets_fn = vision_targets_fn
        self._active_hwnd_fn = active_hwnd_fn or _default_active_target_hwnd
        self._stale_ttl_s = max(1.0, float(stale_ttl_s))
        self._uia_timeout_s = max(0.1, float(uia_timeout_s))
        self._is_window_hung = is_window_hung_fn or is_window_hung
        self._clock = clock
        self._uia_first = bool(uia_first)
        self._min_uia_targets = max(1, int(min_uia_targets))
        self._vision_max_dimension = max(320, int(vision_max_dimension))
        self._vision_jpeg_quality = max(40, min(90, int(vision_jpeg_quality)))
        self._lock = threading.RLock()
        self._latest: Optional[GroundedObservation] = None

    @property
    def latest_observation(self) -> Optional[GroundedObservation]:
        with self._lock:
            return self._latest

    def _capture_screen(
        self,
        prefer_active_monitor: bool = True,
        max_dimension: Optional[int] = None,
        quality: Optional[int] = None,
    ) -> Dict[str, Any]:
        eff_dim = self._vision_max_dimension if max_dimension is None else max(320, int(max_dimension))
        eff_qual = self._vision_jpeg_quality if quality is None else max(40, min(90, int(quality)))
        if self._capture_fn is not None:
            meta = dict(
                self._capture_fn(
                    max_dimension=eff_dim,
                    quality=eff_qual,
                    prefer_active_monitor=prefer_active_monitor,
                )
                or {}
            )
        else:
            from screen_agent import capture_screen_with_metadata
            meta = dict(
                capture_screen_with_metadata(
                    max_dimension=eff_dim,
                    quality=eff_qual,
                    prefer_active_monitor=prefer_active_monitor,
                )
                or {}
            )
        raw_bytes = meta.get("bytes") or b""
        if raw_bytes:
            resized_bytes, meta = downscale_vision_snapshot(
                raw_bytes,
                meta,
                max_dimension=eff_dim,
                quality=eff_qual,
            )
            meta["bytes"] = resized_bytes
        return meta

    def observe(
        self,
        hwnd: Optional[int] = None,
        prefer_active_monitor: bool = True,
        max_targets: int = 40,
        annotate: bool = True,
        abort_event: Optional[threading.Event] = None,
        prefer_uia_only: Optional[bool] = None,
    ) -> GroundedObservation:
        """Capture UIA (+ optional 1024px Set-of-Mark screenshot) and build a grounded observation.

        When UIA-first mode is active (`prefer_uia_only=True` or `self._uia_first=True`), UIA discovery
        runs first without capturing a screenshot. If at least `min_uia_targets` interactive elements
        are found (and no vision_targets_fn is required), the screenshot is skipped for ~2-3x faster
        text-only AI planning; otherwise it falls back automatically to a 1024px visual snapshot.
        """
        obs_id = f"obs_{uuid.uuid4().hex[:10]}"
        ts_iso = utc_now_iso()
        ts_mono = self._clock()

        # M8: Resolve target_hwnd before capture so multi-monitor capture can align with it
        target_hwnd = int(hwnd) if hwnd is not None else int(self._active_hwnd_fn() or 0)
        try_uia_only = (self._uia_first if prefer_uia_only is None else bool(prefer_uia_only)) and (
            self._vision_targets_fn is None
        )

        meta: Dict[str, Any] = {}
        raw_bytes = b""
        if try_uia_only:
            meta = _lightweight_window_meta(target_hwnd)
        else:
            try:
                meta = self._capture_screen(prefer_active_monitor=prefer_active_monitor)
            except Exception:
                meta = {}
            meta = dict(meta or {})
            meta.setdefault("target_hwnd", target_hwnd)
            raw_bytes = meta.get("bytes") or b""

        # 1. Discover UIA elements under a strict timeout & abort guard so a hung window cannot block SkyCore
        uia_raw: List[Dict[str, Any]] = []
        if not (abort_event is not None and abort_event.is_set()) and not self._is_window_hung(target_hwnd):
            if self._uia_discover_fn is not None:
                ok_uia, val_uia, _err_uia = run_uia_bounded(
                    lambda: list(self._uia_discover_fn(target_hwnd, meta, max_targets) or []),
                    timeout_s=self._uia_timeout_s,
                    abort_event=abort_event,
                )
            else:
                ok_uia, val_uia, _err_uia = run_uia_bounded(
                    lambda: _default_discover_uia_targets(
                        target_hwnd,
                        meta,
                        max_targets=max_targets,
                        abort_event=abort_event,
                    ),
                    timeout_s=self._uia_timeout_s,
                    abort_event=abort_event,
                )
            if ok_uia and val_uia:
                uia_raw = list(val_uia)

        # Upgrade #3: Automatic vision fallback if UIA-first found too few interactive elements
        uia_only_used = False
        if try_uia_only:
            if len(uia_raw) >= self._min_uia_targets:
                uia_only_used = True
                meta["uia_only"] = True
            else:
                prev_bounds = (
                    int(meta.get("origin_x", 0)),
                    int(meta.get("origin_y", 0)),
                    int(meta.get("screen_width", 0)),
                    int(meta.get("screen_height", 0)),
                )
                try:
                    cap_meta = self._capture_screen(prefer_active_monitor=prefer_active_monitor)
                except Exception:
                    cap_meta = {}
                meta = dict(cap_meta or meta)
                meta.setdefault("target_hwnd", target_hwnd)
                meta["uia_only"] = False
                meta["vision_fallback_reason"] = "sparse_uia"
                raw_bytes = meta.get("bytes") or b""
                # H1: If UIA returned 0 elements and screenshot revealed different monitor bounds, re-run UIA discovery
                new_bounds = (
                    int(meta.get("origin_x", 0)),
                    int(meta.get("origin_y", 0)),
                    int(meta.get("screen_width", 0)),
                    int(meta.get("screen_height", 0)),
                )
                if len(uia_raw) < self._min_uia_targets and new_bounds != prev_bounds and not (abort_event is not None and abort_event.is_set()) and not self._is_window_hung(target_hwnd):
                    if self._uia_discover_fn is not None:
                        ok_u2, val_u2, _ = run_uia_bounded(
                            lambda: list(self._uia_discover_fn(target_hwnd, meta, max_targets) or []),
                            timeout_s=self._uia_timeout_s,
                            abort_event=abort_event,
                        )
                    else:
                        ok_u2, val_u2, _ = run_uia_bounded(
                            lambda: _default_discover_uia_targets(
                                target_hwnd, meta, max_targets=max_targets, abort_event=abort_event
                            ),
                            timeout_s=self._uia_timeout_s,
                            abort_event=abort_event,
                        )
                    if ok_u2 and val_u2:
                        uia_raw = list(val_u2)
        else:
            meta["uia_only"] = False

        window_title = str(meta.get("active_window") or "")

        # 2. Optional visual targets (compatible with future Phase 3 multimodal providers)
        vis_raw: List[Dict[str, Any]] = []
        if self._vision_targets_fn is not None and raw_bytes:
            try:
                vis_raw = list(self._vision_targets_fn(raw_bytes, meta) or [])
            except Exception:
                vis_raw = []

        # 3. Associate visual targets with UIA elements (HYBRID) or add unmatched visual targets (VISION)
        targets: List[GroundedTarget] = []
        matched_vis_indices: set[int] = set()

        for item in uia_raw:
            if len(targets) >= max_targets:
                break
            raw_rect = item.get("rect")
            try:
                if isinstance(raw_rect, BoundingRect):
                    rect = raw_rect
                elif isinstance(raw_rect, (list, tuple)) and len(raw_rect) == 4:
                    rect = BoundingRect(*(int(v) for v in raw_rect))
                else:
                    continue
            except Exception:
                continue
            if not rect.is_valid():
                continue
            source = GroundingSource.UIA
            confidence = float(item.get("confidence", 1.0))

            for v_idx, v_item in enumerate(vis_raw):
                if v_idx in matched_vis_indices:
                    continue
                v_raw_rect = v_item.get("rect")
                try:
                    if isinstance(v_raw_rect, BoundingRect):
                        v_rect = v_raw_rect
                    elif isinstance(v_raw_rect, (list, tuple)) and len(v_raw_rect) == 4:
                        v_rect = BoundingRect(*(int(v) for v in v_raw_rect))
                    else:
                        continue
                except Exception:
                    continue
                if not v_rect.is_valid():
                    continue
                vx, vy = v_rect.center
                if rect.iou(v_rect) >= 0.35 or rect.contains(vx, vy):
                    matched_vis_indices.add(v_idx)
                    source = GroundingSource.HYBRID
                    confidence = max(confidence, float(v_item.get("confidence", 0.9)))
                    break

            marker_num = len(targets) + 1
            patterns = frozenset(p for p in (item.get("patterns") or ()) if p in UIA_PATTERN_IDS)
            targets.append(
                GroundedTarget(
                    target_id=f"t{marker_num}",
                    observation_id=obs_id,
                    marker_id=marker_num,
                    name=str(item.get("name") or "").strip() or f"Element {marker_num}",
                    control_type=str(item.get("control_type") or "Control"),
                    rect=rect,
                    hwnd=int(item.get("hwnd", target_hwnd) or target_hwnd),
                    uia_runtime_id=tuple(item["uia_runtime_id"]) if item.get("uia_runtime_id") else None,
                    automation_id=str(item.get("automation_id") or ""),
                    patterns=patterns,
                    source=source,
                    confidence=confidence,
                    timestamp=ts_iso,
                    uia_element=item.get("uia_element"),
                )
            )

        for v_idx, v_item in enumerate(vis_raw):
            if v_idx in matched_vis_indices or len(targets) >= max_targets:
                continue
            # M1: Guard malformed vision target rect safely
            v_raw_rect = v_item.get("rect")
            try:
                if isinstance(v_raw_rect, BoundingRect):
                    v_rect = v_raw_rect
                elif isinstance(v_raw_rect, (list, tuple)) and len(v_raw_rect) == 4:
                    v_rect = BoundingRect(*(int(v) for v in v_raw_rect))
                else:
                    continue
            except Exception:
                continue
            if not v_rect.is_valid():
                continue
            marker_num = len(targets) + 1
            targets.append(
                GroundedTarget(
                    target_id=f"t{marker_num}",
                    observation_id=obs_id,
                    marker_id=marker_num,
                    name=str(v_item.get("name") or f"Visual target {marker_num}"),
                    control_type=str(v_item.get("control_type") or "VisualElement"),
                    rect=v_rect,
                    hwnd=target_hwnd,
                    patterns=frozenset(),
                    source=GroundingSource.VISION,
                    confidence=float(v_item.get("confidence", 0.75)),
                    timestamp=ts_iso,
                    uia_element=None,
                )
            )

        annotated = (
            b""
            if uia_only_used
            else (annotate_set_of_mark(raw_bytes, targets, meta) if annotate else raw_bytes)
        )
        fingerprint = (
            _compute_uia_fingerprint(window_title, targets)
            if uia_only_used
            else _compute_fingerprint(raw_bytes)
        )
        obs = GroundedObservation(
            observation_id=obs_id,
            timestamp=ts_iso,
            monotonic_ts=ts_mono,
            hwnd=target_hwnd,
            window_title=window_title,
            screen_meta=meta,
            annotated_image_bytes=annotated,
            targets=targets,
            screen_fingerprint=fingerprint,
        )
        with self._lock:
            self._latest = obs
        return obs

    def validate_target(
        self,
        target_ref: Union[str, int],
        observation_id: Optional[str] = None,
        current_screen_fingerprint: Optional[str] = None,
    ) -> Tuple[Optional[GroundedTarget], Optional[str]]:
        """Validate a model-supplied target reference against the current fresh observation.

        Returns (GroundedTarget, None) if valid, or (None, reason) if stale/unknown/changed.
        """
        with self._lock:
            obs = self._latest
        if obs is None:
            return None, "No active observation available; observe the screen first."
        if observation_id and observation_id != obs.observation_id:
            return None, f"Stale target reference: observation '{observation_id}' has been superseded by '{obs.observation_id}'."
        if (self._clock() - obs.monotonic_ts) > self._stale_ttl_s:
            return None, f"Stale observation '{obs.observation_id}' exceeded TTL ({self._stale_ttl_s:.1f}s)."
        if current_screen_fingerprint and obs.screen_fingerprint and current_screen_fingerprint != obs.screen_fingerprint:
            return None, "Screen changed since target was grounded; re-observation required."
        target = obs.resolve_target(target_ref)
        if target is None:
            return None, f"Unknown or ungrounded target reference '{target_ref}' in observation '{obs.observation_id}'."
        if target.observation_id != obs.observation_id:
            return None, f"Target '{target.target_id}' does not belong to current observation."
        return target, None


__all__ = [
    "GroundingSource",
    "UIA_PATTERN_IDS",
    "BoundingRect",
    "GroundedTarget",
    "GroundedObservation",
    "downscale_vision_snapshot",
    "annotate_set_of_mark",
    "is_window_hung",
    "run_uia_bounded",
    "HybridGroundingEngine",
]
