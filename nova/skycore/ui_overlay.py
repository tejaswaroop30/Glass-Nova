"""nova.skycore.ui_overlay - Lightweight, click-through PySide6 Screen Annotation Overlay for Nova SkyCore."""
from __future__ import annotations

import ctypes
import sys
from typing import Any, Dict, List, Optional

from PySide6.QtCore import QPoint, QRect, Qt
from PySide6.QtGui import QColor, QFont, QFontMetrics, QGuiApplication, QPainter, QPen
from PySide6.QtWidgets import QWidget


_HIDE_STATES = frozenset({"IDLE", "READY", "PAUSED", "COMPLETED", "ABORTED"})

_COLOR_UIA = QColor(0, 220, 255, 220)
_COLOR_UIA_FILL = QColor(0, 220, 255, 24)
_COLOR_VISION = QColor(255, 175, 40, 220)
_COLOR_VISION_FILL = QColor(255, 175, 40, 24)
_COLOR_ACTIVE = QColor(45, 240, 165, 255)
_COLOR_ACTIVE_FILL = QColor(45, 240, 165, 48)
_COLOR_BADGE_BG = QColor(12, 20, 34, 232)
_COLOR_TEXT = QColor(245, 250, 255, 255)


def _apply_win32_click_through(widget: QWidget) -> None:
    """Reinforce click-through, non-activating, and capture-excluded styles on Windows."""
    if sys.platform != "win32":
        return
    try:
        hwnd = int(widget.winId())
        if not hwnd:
            return
        gwl_exstyle = -20
        ws_ex_layered = 0x00080000
        ws_ex_transparent = 0x00000020
        ws_ex_noactivate = 0x08000000
        wda_excludefromcapture = 0x00000011
        user32 = ctypes.windll.user32
        # M8: Configure 64-bit-safe HWND argtypes on real Win32 callables without breaking mocked tests
        for fn_name, argtypes in (
            ("GetWindowLongW", [ctypes.c_void_p, ctypes.c_int]),
            ("SetWindowLongW", [ctypes.c_void_p, ctypes.c_int, ctypes.c_long]),
            ("SetWindowDisplayAffinity", [ctypes.c_void_p, ctypes.c_uint]),
        ):
            fn = getattr(user32, fn_name, None)
            if fn is not None and not hasattr(fn, "_mock_name"):
                try:
                    fn.argtypes = argtypes
                except Exception:
                    pass
        ex = int(user32.GetWindowLongW(hwnd, gwl_exstyle))
        user32.SetWindowLongW(hwnd, gwl_exstyle, ex | ws_ex_layered | ws_ex_transparent | ws_ex_noactivate)
        # Exclude overlay from screen captures so Step 2+ SoM screenshots never capture stale boxes
        user32.SetWindowDisplayAffinity(hwnd, wda_excludefromcapture)
    except Exception:
        pass


class SkyCoreAnnotationOverlay(QWidget):
    """Transparent, non-blocking PySide6 overlay that renders Set-of-Mark targets and active SkyCore highlights."""

    def __init__(self, parent: Optional[QWidget] = None):
        super().__init__(parent)
        self._targets: List[Dict[str, Any]] = []
        self._observation_id: str = ""
        self._screen_meta: Dict[str, Any] = {}
        self._active_target_id: Optional[str] = None
        self._active_marker_id: Optional[int] = None
        self._status_text: str = ""
        self._skycore_active: bool = False

        flags = (
            Qt.FramelessWindowHint
            | Qt.WindowStaysOnTopHint
            | Qt.Tool
            | Qt.WindowTransparentForInput
            | Qt.WindowDoesNotAcceptFocus
        )
        self.setWindowFlags(flags)
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        self.setAttribute(Qt.WA_ShowWithoutActivating, True)
        self.setFocusPolicy(Qt.NoFocus)
        self._sync_screen_geometry()

    @property
    def target_count(self) -> int:
        return len(self._targets)

    @property
    def active_target_id(self) -> Optional[str]:
        return self._active_target_id

    @property
    def active_marker_id(self) -> Optional[int]:
        return self._active_marker_id

    @property
    def status_text(self) -> str:
        return self._status_text

    def _sync_screen_geometry(self) -> None:
        try:
            screen = QGuiApplication.primaryScreen()
            if screen is not None:
                vgeom = screen.virtualGeometry()
                if vgeom.isValid() and vgeom.width() > 0 and vgeom.height() > 0:
                    self.setGeometry(vgeom)
                    return
        except Exception:
            pass
        self.setGeometry(0, 0, 1920, 1080)

    def showEvent(self, event) -> None:
        super().showEvent(event)
        _apply_win32_click_through(self)

    def update_observation(
        self,
        targets: List[Dict[str, Any]],
        observation_id: str = "",
        screen_meta: Optional[Dict[str, Any]] = None,
        show_if_nonempty: bool = True,
    ) -> None:
        """Update rendered Set-of-Mark targets when a new SkyCore observation arrives."""
        self._targets = [dict(t) for t in (targets or []) if isinstance(t, dict) and isinstance(t.get("rect"), dict)]
        self._observation_id = str(observation_id or "")
        self._screen_meta = dict(screen_meta or {})
        self._sync_screen_geometry()
        if self._targets and show_if_nonempty and self._skycore_active:
            if not self.isVisible():
                self.show()
        self.update()

    def set_active_target(
        self,
        target_id: Optional[str] = None,
        marker_id: Optional[int] = None,
        status_text: str = "",
    ) -> None:
        """Highlight the currently targeted UI element and display its interaction status."""
        self._active_target_id = str(target_id) if target_id else None
        self._active_marker_id = int(marker_id) if marker_id is not None else None
        self._status_text = str(status_text or "").strip()[:120]
        if self._skycore_active and (self._targets or self._status_text):
            if not self.isVisible():
                self.show()
        self.update()

    def clear_and_hide(self) -> None:
        """Remove all annotations and hide the overlay cleanly."""
        self._targets = []
        self._observation_id = ""
        self._active_target_id = None
        self._active_marker_id = None
        self._status_text = ""
        self._skycore_active = False
        if self.isVisible():
            self.hide()
        self.update()

    def handle_skycore_state(self, state_event: Dict[str, Any]) -> None:
        """Respond to SkyCore state transitions; hide cleanly on IDLE, PAUSED, COMPLETED, or ABORTED."""
        st = str((state_event or {}).get("state") or "IDLE").upper()
        if st in _HIDE_STATES:
            self.clear_and_hide()
            return
        self._skycore_active = True
        if self._targets and not self.isVisible():
            self.show()
        self.update()

    def handle_overlay_event(self, event: Dict[str, Any]) -> None:
        """Process @@NOVA@@ skycore_overlay IPC payloads from pc_assistant.py."""
        kind = str((event or {}).get("kind") or "").strip().lower()
        if kind == "clear":
            self.clear_and_hide()
            return
        if kind == "observation":
            self._skycore_active = True
            self.update_observation(
                targets=list(event.get("targets") or []),
                observation_id=str(event.get("observation_id") or ""),
                screen_meta=event.get("screen_meta") if isinstance(event.get("screen_meta"), dict) else None,
                show_if_nonempty=True,
            )
            return
        if kind == "active_target":
            self._skycore_active = True
            self.set_active_target(
                target_id=event.get("target_id"),
                marker_id=event.get("marker_id"),
                status_text=str(event.get("status") or event.get("interaction") or ""),
            )
            return
        if kind == "verification":
            status = str(event.get("status") or "").strip()
            ok = bool(event.get("ok", False))
            label = f"Verified" if bool(event.get("verified", False)) else (status or ("Done" if ok else "Failed"))
            self.set_active_target(
                target_id=event.get("target_id"),
                marker_id=event.get("marker_id"),
                status_text=label,
            )

    def _to_local_rect(self, raw_rect: Dict[str, Any]) -> QRect:
        """Convert physical screen coordinates to overlay widget logical coordinates (mixed-DPI safe)."""
        phys_left = int(raw_rect.get("left", 0))
        phys_top = int(raw_rect.get("top", 0))
        phys_right = int(raw_rect.get("right", phys_left + 4))
        phys_bottom = int(raw_rect.get("bottom", phys_top + 4))
        dpr = max(1.0, float(self.devicePixelRatioF() or 1.0))
        try:
            # Prefer the DPI of the screen containing this target if available
            guess_pt = QPoint(int(round(phys_left / dpr)), int(round(phys_top / dpr)))
            scr = QGuiApplication.screenAt(guess_pt)
            if scr is not None:
                dpr = max(1.0, float(scr.devicePixelRatio() or dpr))
        except Exception:
            pass
        geom = self.geometry()
        left = int(round(phys_left / dpr)) - geom.x()
        top = int(round(phys_top / dpr)) - geom.y()
        right = int(round(phys_right / dpr)) - geom.x()
        bottom = int(round(phys_bottom / dpr)) - geom.y()
        return QRect(left, top, max(4, right - left), max(4, bottom - top))

    def _is_active_target(self, target: Dict[str, Any]) -> bool:
        if self._active_target_id and str(target.get("target_id") or "") == self._active_target_id:
            return True
        if self._active_marker_id is not None and target.get("marker_id") == self._active_marker_id:
            return True
        return False

    def paintEvent(self, event) -> None:
        if not self._targets and not self._status_text:
            return

        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing, True)

        badge_font = QFont("Segoe UI", 9, QFont.Bold)
        status_font = QFont("Segoe UI", 9, QFont.DemiBold)
        painter.setFont(badge_font)
        fm = QFontMetrics(badge_font)

        active_rect: Optional[QRect] = None

        for t in self._targets:
            rect = self._to_local_rect(t["rect"])
            is_active = self._is_active_target(t)
            is_vision = str(t.get("source") or "").lower() == "vision"

            if is_active:
                pen = QPen(_COLOR_ACTIVE, 3)
                fill = _COLOR_ACTIVE_FILL
                active_rect = rect
            elif is_vision:
                pen = QPen(_COLOR_VISION, 2)
                fill = _COLOR_VISION_FILL
            else:
                pen = QPen(_COLOR_UIA, 2)
                fill = _COLOR_UIA_FILL

            painter.setPen(pen)
            painter.setBrush(fill)
            painter.drawRoundedRect(rect, 4, 4)

            marker_id = t.get("marker_id")
            if marker_id is not None:
                label = str(marker_id)
                bw = max(20, fm.horizontalAdvance(label) + 10)
                bh = max(18, fm.height() + 2)
                bx = max(2, rect.left())
                by = rect.top() - bh if rect.top() >= bh + 2 else rect.top() + 2
                badge_rect = QRect(bx, by, bw, bh)
                painter.setBrush(_COLOR_BADGE_BG)
                painter.setPen(QPen(_COLOR_ACTIVE if is_active else pen.color(), 1))
                painter.drawRoundedRect(badge_rect, 4, 4)
                painter.setPen(_COLOR_TEXT)
                painter.drawText(badge_rect, Qt.AlignCenter, label)

        if self._status_text and active_rect is not None:
            painter.setFont(status_font)
            sfm = QFontMetrics(status_font)
            sw = min(360, sfm.horizontalAdvance(self._status_text) + 20)
            sh = sfm.height() + 10
            sx = max(8, min(self.width() - sw - 8, active_rect.left()))
            sy = active_rect.bottom() + 6
            if sy + sh > self.height() - 8:
                sy = max(8, active_rect.top() - sh - 6)
            chip_rect = QRect(QPoint(sx, sy), QPoint(sx + sw, sy + sh))
            painter.setBrush(_COLOR_BADGE_BG)
            painter.setPen(QPen(_COLOR_ACTIVE, 1.5))
            painter.drawRoundedRect(chip_rect, 8, 8)
            painter.setPen(_COLOR_TEXT)
            painter.drawText(chip_rect, Qt.AlignCenter, self._status_text)

        painter.end()


__all__ = ["SkyCoreAnnotationOverlay"]
