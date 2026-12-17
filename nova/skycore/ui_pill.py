"""nova.skycore.ui_pill - Compact, draggable, always-on-top glass Floating Working Pill for Nova SkyCore."""
from __future__ import annotations

import ctypes
import sys
from typing import Any, Dict, Optional

from PySide6.QtCore import QPoint, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QGuiApplication, QMouseEvent, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QVBoxLayout,
    QWidget,
)


_STATE_COLORS: Dict[str, str] = {
    "IDLE": "#7D8CA3",
    "READY": "#00DCFF",
    "PLANNING": "#38BDF8",
    "OBSERVING": "#00DCFF",
    "ACTING": "#2DF0A5",
    "VERIFYING": "#34D399",
    "PAUSED": "#FBBF24",
    "COMPLETED": "#22C55E",
    "ABORTED": "#F87171",
}

_ACTIVE_STATES = frozenset({"READY", "PLANNING", "OBSERVING", "ACTING", "VERIFYING", "PAUSED"})
_TERMINAL_STATES = frozenset({"COMPLETED", "ABORTED"})


def _apply_win32_exclude_from_capture(widget: QWidget) -> None:
    """Exclude the floating Working Pill from desktop screenshots on Windows (WDA_EXCLUDEFROMCAPTURE)."""
    if sys.platform != "win32":
        return
    try:
        hwnd = int(widget.winId())
        if hwnd:
            fn = getattr(ctypes.windll.user32, "SetWindowDisplayAffinity", None)
            if fn is not None and not hasattr(fn, "_mock_name"):
                try:
                    fn.argtypes = [ctypes.c_void_p, ctypes.c_uint]
                except Exception:
                    pass
            ctypes.windll.user32.SetWindowDisplayAffinity(hwnd, 0x00000011)
    except Exception:
        pass


class SkyCoreWorkingPill(QWidget):
    """Floating glass-style status and control pill for active Nova SkyCore tasks."""

    pause_requested = Signal()
    resume_requested = Signal(str)
    abort_requested = Signal()
    steer_requested = Signal(str)

    def __init__(self, parent: Optional[QWidget] = None, auto_hide_ms: int = 4000):
        super().__init__(parent)
        self._state: str = "IDLE"
        self._ultra_mode_active: bool = False
        self._goal: str = ""
        self._activity: str = ""
        self._drag_offset: Optional[QPoint] = None
        self._positioned_once: bool = False
        self._auto_hide_ms: int = max(500, int(auto_hide_ms))

        self.setWindowFlags(Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.Tool)
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WA_ShowWithoutActivating, True)
        self.setMinimumWidth(420)
        self.setMaximumWidth(640)

        self._hide_timer = QTimer(self)
        self._hide_timer.setSingleShot(True)
        self._hide_timer.timeout.connect(self._on_terminal_timer_expired)

        self._build_ui()
        self._apply_styles()

    def showEvent(self, event) -> None:
        super().showEvent(event)
        _apply_win32_exclude_from_capture(self)

    def _on_terminal_timer_expired(self) -> None:
        if self._ultra_mode_active and self._state in _TERMINAL_STATES:
            self.update_state({
                "state": "READY",
                "skycore_active": True,
                "goal": "SkyCore Autonomous Mode",
                "last_message": "SkyCore active — tell me a desktop task or say 'Exit SkyCore'.",
            })
        else:
            self.hide()

    def _on_dismiss_clicked(self) -> None:
        self._hide_timer.stop()
        if self._ultra_mode_active:
            self._ultra_mode_active = False
            self.abort_requested.emit()
        self.hide()

    @property
    def current_state(self) -> str:
        return self._state

    @property
    def is_steer_open(self) -> bool:
        return self._steer_row.isVisible()

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(14, 10, 14, 10)
        root.setSpacing(8)

        # Top compact pill bar
        bar = QHBoxLayout()
        bar.setContentsMargins(0, 0, 0, 0)
        bar.setSpacing(8)

        self._status_dot = QFrame(self)
        self._status_dot.setFixedSize(10, 10)
        self._status_dot.setObjectName("skycoreStatusDot")
        bar.addWidget(self._status_dot)

        self._brand_lbl = QLabel("⚡ SkyCore Ultra", self)
        self._brand_lbl.setObjectName("skycoreBrand")
        bar.addWidget(self._brand_lbl)

        self._state_badge = QLabel("IDLE", self)
        self._state_badge.setObjectName("skycoreStateBadge")
        bar.addWidget(self._state_badge)

        self._activity_lbl = QLabel("Ready", self)
        self._activity_lbl.setObjectName("skycoreActivity")
        self._activity_lbl.setMinimumWidth(110)
        self._activity_lbl.setMaximumWidth(230)
        bar.addWidget(self._activity_lbl, 1)

        self._step_lbl = QLabel("", self)
        self._step_lbl.setObjectName("skycoreStep")
        bar.addWidget(self._step_lbl)

        self._pause_btn = QPushButton("Pause", self)
        self._pause_btn.setObjectName("skycoreBtn")
        self._pause_btn.setCursor(Qt.PointingHandCursor)
        self._pause_btn.clicked.connect(self._on_pause_resume_clicked)
        bar.addWidget(self._pause_btn)

        self._steer_btn = QPushButton("Steer", self)
        self._steer_btn.setObjectName("skycoreBtn")
        self._steer_btn.setCursor(Qt.PointingHandCursor)
        self._steer_btn.clicked.connect(self.toggle_steer_input)
        bar.addWidget(self._steer_btn)

        self._stop_btn = QPushButton("Stop", self)
        self._stop_btn.setObjectName("skycoreStopBtn")
        self._stop_btn.setCursor(Qt.PointingHandCursor)
        self._stop_btn.clicked.connect(self._on_stop_clicked)
        bar.addWidget(self._stop_btn)

        self._dismiss_btn = QPushButton("×", self)
        self._dismiss_btn.setObjectName("skycoreDismissBtn")
        self._dismiss_btn.setFixedSize(22, 22)
        self._dismiss_btn.setCursor(Qt.PointingHandCursor)
        self._dismiss_btn.clicked.connect(self._on_dismiss_clicked)
        self._dismiss_btn.setVisible(False)
        bar.addWidget(self._dismiss_btn)

        root.addLayout(bar)

        # Collapsible inline steering bar
        self._steer_row = QWidget(self)
        steer_layout = QHBoxLayout(self._steer_row)
        steer_layout.setContentsMargins(0, 2, 0, 0)
        steer_layout.setSpacing(6)

        self._steer_input = QLineEdit(self._steer_row)
        self._steer_input.setObjectName("skycoreSteerInput")
        self._steer_input.setPlaceholderText("Steer SkyCore (e.g. skip step, pick option B)...")
        self._steer_input.returnPressed.connect(self._submit_steering)
        steer_layout.addWidget(self._steer_input, 1)

        self._steer_send_btn = QPushButton("Send", self._steer_row)
        self._steer_send_btn.setObjectName("skycoreSendBtn")
        self._steer_send_btn.setCursor(Qt.PointingHandCursor)
        self._steer_send_btn.clicked.connect(self._submit_steering)
        steer_layout.addWidget(self._steer_send_btn)

        self._steer_row.setVisible(False)
        root.addWidget(self._steer_row)

    def _apply_styles(self) -> None:
        self.setStyleSheet(
            """
            QLabel#skycoreBrand {
                color: #E2F1FF;
                font-family: 'Segoe UI';
                font-size: 12px;
                font-weight: 700;
            }
            QLabel#skycoreStateBadge {
                color: #38BDF8;
                background: rgba(56, 189, 248, 0.14);
                border: 1px solid rgba(56, 189, 248, 0.35);
                border-radius: 9px;
                padding: 1px 7px;
                font-family: 'Segoe UI';
                font-size: 10px;
                font-weight: 700;
            }
            QLabel#skycoreActivity {
                color: #CBD5E1;
                font-family: 'Segoe UI';
                font-size: 11px;
            }
            QLabel#skycoreStep {
                color: #94A3B8;
                font-family: 'Segoe UI';
                font-size: 10px;
                font-weight: 600;
            }
            QPushButton#skycoreBtn {
                color: #E2E8F0;
                background: rgba(255, 255, 255, 0.08);
                border: 1px solid rgba(255, 255, 255, 0.16);
                border-radius: 10px;
                padding: 3px 10px;
                font-family: 'Segoe UI';
                font-size: 11px;
                font-weight: 600;
            }
            QPushButton#skycoreBtn:hover {
                background: rgba(56, 189, 248, 0.22);
                border-color: rgba(56, 189, 248, 0.55);
            }
            QPushButton#skycoreStopBtn {
                color: #FEE2E2;
                background: rgba(239, 68, 68, 0.26);
                border: 1px solid rgba(248, 113, 113, 0.55);
                border-radius: 10px;
                padding: 3px 10px;
                font-family: 'Segoe UI';
                font-size: 11px;
                font-weight: 700;
            }
            QPushButton#skycoreStopBtn:hover {
                background: rgba(239, 68, 68, 0.48);
            }
            QPushButton#skycoreDismissBtn {
                color: #CBD5E1;
                background: rgba(255, 255, 255, 0.08);
                border: 1px solid rgba(255, 255, 255, 0.14);
                border-radius: 11px;
                font-size: 12px;
                font-weight: 700;
            }
            QLineEdit#skycoreSteerInput {
                color: #F8FAFC;
                background: rgba(15, 23, 42, 0.85);
                border: 1px solid rgba(56, 189, 248, 0.4);
                border-radius: 9px;
                padding: 4px 10px;
                font-family: 'Segoe UI';
                font-size: 11px;
            }
            QPushButton#skycoreSendBtn {
                color: #0B1220;
                background: #38BDF8;
                border: none;
                border-radius: 9px;
                padding: 4px 12px;
                font-family: 'Segoe UI';
                font-size: 11px;
                font-weight: 700;
            }
            QPushButton#skycoreSendBtn:hover {
                background: #7DD3FC;
            }
            """
        )
        self._update_accent("IDLE")

    def _update_accent(self, state_upper: str) -> None:
        color = _STATE_COLORS.get(state_upper, "#38BDF8")
        self._status_dot.setStyleSheet(f"background: {color}; border-radius: 5px;")
        self._state_badge.setStyleSheet(
            f"color: {color}; background: rgba(15, 23, 42, 0.65); "
            f"border: 1px solid {color}; border-radius: 9px; padding: 1px 7px; "
            f"font-family: 'Segoe UI'; font-size: 10px; font-weight: 700;"
        )

    def position_top_center(self) -> None:
        """Place the pill near the top-center of the primary screen without blocking workspace content."""
        self.adjustSize()
        try:
            screen = QGuiApplication.primaryScreen()
            if screen is not None:
                avail = screen.availableGeometry()
                x = avail.left() + max(12, (avail.width() - self.width()) // 2)
                y = avail.top() + 18
                self.move(x, y)
                self._positioned_once = True
                return
        except Exception:
            pass
        self.move(480, 18)
        self._positioned_once = True

    def _on_pause_resume_clicked(self) -> None:
        if self._state == "PAUSED":
            pending_text = self._steer_input.text().strip()
            if pending_text:
                self._steer_input.clear()
                self._steer_row.setVisible(False)
                self.adjustSize()
            self.resume_requested.emit(pending_text)
        else:
            self.pause_requested.emit()

    def _on_stop_clicked(self) -> None:
        self._steer_row.setVisible(False)
        self.adjustSize()
        self.abort_requested.emit()

    def toggle_steer_input(self) -> None:
        show = not self._steer_row.isVisible()
        self._steer_row.setVisible(show)
        self.adjustSize()
        if show:
            self.activateWindow()
            self._steer_input.setFocus()

    def _submit_steering(self) -> None:
        text = self._steer_input.text().strip()
        if not text:
            return
        self._steer_input.clear()
        self._steer_row.setVisible(False)
        self.adjustSize()
        if self._state == "PAUSED":
            self.resume_requested.emit(text)
        else:
            self.steer_requested.emit(text)

    def update_state(self, state_event: Dict[str, Any]) -> None:
        """Update pill indicators, controls, and visibility from a SkyCore state snapshot."""
        ev = state_event or {}
        st = str(ev.get("state") or "IDLE").upper()
        self._state = st
        if "skycore_active" in ev:
            self._ultra_mode_active = bool(ev.get("skycore_active"))
        elif st == "READY":
            self._ultra_mode_active = True
        elif st == "IDLE":
            self._ultra_mode_active = False
        self._goal = str(ev.get("goal") or "").strip()
        last_msg = str(ev.get("last_message") or ev.get("pause_reason") or ev.get("abort_reason") or "").strip()
        self._activity = last_msg or self._goal or "Ready"

        step = int(ev.get("current_step") or 0)
        max_steps = int(ev.get("max_steps") or 0)
        self._step_lbl.setText(f"{step}/{max_steps}" if max_steps > 0 and step > 0 else "")

        self._state_badge.setText(st)
        summary = self._activity if len(self._activity) <= 44 else (self._activity[:41] + "...")
        self._activity_lbl.setText(summary)
        self._activity_lbl.setToolTip(f"{self._goal}\n{self._activity}".strip())
        self._update_accent(st)

        is_active = st in _ACTIVE_STATES
        is_paused = st == "PAUSED"
        is_terminal = st in _TERMINAL_STATES

        self._pause_btn.setText("Resume" if is_paused else "Pause")
        self._pause_btn.setVisible(is_active and st != "READY")
        self._steer_btn.setVisible(is_active)
        self._stop_btn.setVisible(is_active)
        self._dismiss_btn.setVisible(is_terminal)

        if not is_active:
            self._steer_row.setVisible(False)

        self.adjustSize()

        if st == "IDLE":
            self._hide_timer.stop()
            if self.isVisible():
                self.hide()
            return

        if is_active:
            self._hide_timer.stop()
            if not self._positioned_once:
                self.position_top_center()
            if not self.isVisible():
                self.show()
            return

        if is_terminal:
            if not self._positioned_once:
                self.position_top_center()
            if not self.isVisible():
                self.show()
            self._hide_timer.start(self._auto_hide_ms)

    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing, True)
        rect = self.rect().adjusted(1, 1, -1, -1)
        radius = 20 if not self._steer_row.isVisible() else 16
        path = QPainterPath()
        path.addRoundedRect(rect, radius, radius)

        painter.fillPath(path, QColor(14, 21, 36, 228))
        accent = QColor(_STATE_COLORS.get(self._state, "#38BDF8"))
        accent.setAlpha(115)
        painter.setPen(QPen(accent, 1.25))
        painter.drawPath(path)
        painter.end()

    # ---- Smooth draggable window behavior ----------------------------------

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.LeftButton:
            self._drag_offset = event.globalPosition().toPoint() - self.frameGeometry().topLeft()
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        if self._drag_offset is not None and (event.buttons() & Qt.LeftButton):
            target = event.globalPosition().toPoint() - self._drag_offset
            try:
                screen = QGuiApplication.screenAt(event.globalPosition().toPoint()) or QGuiApplication.primaryScreen()
                if screen is not None:
                    avail = screen.availableVirtualGeometry()
                    x = max(avail.left(), min(avail.right() - self.width(), target.x()))
                    y = max(avail.top(), min(avail.bottom() - self.height(), target.y()))
                    self.move(x, y)
                    event.accept()
                    return
            except Exception:
                pass
            self.move(target)
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.LeftButton:
            self._drag_offset = None
            event.accept()
            return
        super().mouseReleaseEvent(event)


__all__ = ["SkyCoreWorkingPill"]
