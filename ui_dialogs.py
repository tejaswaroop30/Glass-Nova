"""ui_dialogs.py - Modularized HUD widgets, overlays, and dialogs for Glass Nova UI."""
import html
import json
import math
import random
import threading
import time

from PySide6.QtCore import Qt, QPointF, QRectF, QTimer, Signal
from PySide6.QtGui import QColor as C, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import (
    QCheckBox, QDialog, QFrame, QHBoxLayout, QInputDialog, QLabel, QLineEdit,
    QListWidget, QListWidgetItem, QPushButton, QRadioButton, QSlider,
    QStackedWidget, QTextEdit, QVBoxLayout, QWidget,
)

from bot import cl, lgrad, st
from nova_onboarding import detect_local_capabilities, test_gemini_api_key, validate_gemini_api_key_format
from nova_workflows import Workflow, WorkflowStep
from permissions import CATEGORIES


class MicWaveformCanvas(QWidget):
    """Sci-fi HUD oscilloscope box with live scrolling cyan waveform and dashed noise-gate threshold line."""
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setMinimumHeight(58)
        self.setMaximumHeight(72)
        self.sensitivity = 68
        self.auto_nearest = False
        self.mic_live = False
        self._phase = 0.0
        self._last_rms = 0.0
        self._last_push_ts = 0.0
        self._samples = [0.08 + 0.03 * math.sin(i * 0.45) for i in range(64)]
        self._timer = QTimer(self, interval=40, timeout=self._tick)

    def showEvent(self, e):
        self._timer.start()
        super().showEvent(e)

    def hideEvent(self, e):
        self._timer.stop()
        super().hideEvent(e)

    def set_sensitivity(self, pct: int, auto_nearest: bool = False):
        self.sensitivity = max(0, min(100, int(pct)))
        self.auto_nearest = bool(auto_nearest)
        self.update()

    def push_level(self, rms: float, gate_rms: float = 120.0, active: bool = False):
        self._last_rms = float(rms or 0.0)
        self._last_push_ts = time.monotonic()
        self.mic_live = True
        norm = min(0.95, max(0.04, (self._last_rms / 680.0) ** 0.72))
        self._samples.append(norm)
        if len(self._samples) > 64:
            del self._samples[:-64]
        self.update()

    def _tick(self):
        self._phase += 0.22
        now = time.monotonic()
        if (now - self._last_push_ts) > 0.14:
            base = 0.07 + 0.025 * math.sin(self._phase) + 0.018 * math.cos(self._phase * 1.9)
            if self.mic_live and (now - self._last_push_ts) < 0.6:
                prev = self._samples[-1] if self._samples else base
                val = prev * 0.72 + base * 0.28
            else:
                val = base + random.uniform(-0.012, 0.015)
            self._samples.append(cl(val, 0.03, 0.95))
            if len(self._samples) > 64:
                del self._samples[:-64]
            self.update()

    def paintEvent(self, _):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        r = QRectF(self.rect()).adjusted(1.0, 1.0, -1.0, -1.0)
        w, h = r.width(), r.height()
        if w < 20 or h < 16:
            return

        st(p, lgrad(r.left(), r.top(), r.left(), r.bottom(), (0, (6, 32, 42, 195)), (1, (3, 18, 26, 225))), (55, 225, 245, 135), 1.1)
        p.drawRoundedRect(r, 4, 4)

        clip = QPainterPath()
        clip.addRoundedRect(r.adjusted(1, 1, -1, -1), 3, 3)
        p.save()
        p.setClipPath(clip)

        n = len(self._samples)
        if n >= 2:
            pts = []
            step_x = w / float(n - 1)
            for i, val in enumerate(self._samples):
                px = r.left() + i * step_x
                jitter = 0.018 * math.sin(i * 1.1 + self._phase * 2.0)
                norm_y = cl(val + jitter, 0.03, 0.94)
                py = r.bottom() - norm_y * (h - 6.0) - 2.0
                pts.append(QPointF(px, py))

            fill_path = QPainterPath(QPointF(r.left(), r.bottom()))
            for pt in pts:
                fill_path.lineTo(pt)
            fill_path.lineTo(QPointF(r.right(), r.bottom()))
            fill_path.closeSubpath()

            st(
                p,
                lgrad(
                    0, r.top(), 0, r.bottom(),
                    (0, (64, 248, 255, 165)),
                    (0.65, (28, 195, 225, 105)),
                    (1, (10, 90, 115, 45)),
                ),
                None,
            )
            p.drawPath(fill_path)

            line_path = QPainterPath(pts[0])
            for pt in pts[1:]:
                line_path.lineTo(pt)
            st(p, None, (64, 248, 255, 90), 3.4)
            p.drawPath(line_path)
            st(p, None, (135, 252, 255, 245), 1.6)
            p.drawPath(line_path)

        thresh_norm = cl(0.14 + ((100.0 - self.sensitivity) / 100.0) * 0.72, 0.12, 0.88)
        ty = r.bottom() - thresh_norm * (h - 6.0) - 2.0
        dash_pen = QPen(C(165, 250, 255, 215), 1.35, Qt.DashLine)
        dash_pen.setDashPattern([3.5, 3.5])
        p.setPen(dash_pen)
        p.setBrush(Qt.NoBrush)
        p.drawLine(QPointF(r.left() + 4, ty), QPointF(r.right() - 4, ty))
        p.restore()


class MicSensitivityWidget(QFrame):
    """Sci-fi HUD 'MIC SENSITIVITY' panel with live waveform, threshold line, percentage slider, and AUTO NEAREST."""
    sensitivityChanged = Signal(int, bool, bool)  # (sensitivity_pct, auto_nearest, calibrate_now)

    def __init__(self, initial_sensitivity: int = 68, initial_auto: bool = False, parent=None):
        super().__init__(parent)
        self.setObjectName("micHudPanel")
        self._updating = False
        self.sensitivity = max(0, min(100, int(initial_sensitivity)))
        self.auto_nearest = bool(initial_auto)

        self.setStyleSheet("""
            QFrame#micHudPanel {
                background: qlineargradient(x1:0, y1:0, x2:1, y2:1,
                    stop:0 rgba(12, 54, 68, 175),
                    stop:0.5 rgba(7, 34, 48, 195),
                    stop:1 rgba(4, 20, 32, 215));
                border: 1.4px solid rgba(64, 232, 255, 185);
                border-radius: 12px;
            }
            QSlider#micSensSlider::groove:horizontal {
                height: 7px;
                background: rgba(130, 165, 175, 90);
                border-radius: 3px;
            }
            QSlider#micSensSlider::sub-page:horizontal {
                background: qlineargradient(x1:0, y1:0, x2:1, y2:0,
                    stop:0 #26cbe8, stop:1 #5efaff);
                border-radius: 3px;
            }
            QSlider#micSensSlider::handle:horizontal {
                background: #5efaff;
                border: 2px solid #e0ffff;
                width: 16px;
                height: 16px;
                margin: -5px 0;
                border-radius: 9px;
            }
        """)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(16, 12, 16, 13)
        lay.setSpacing(7)

        hdr = QLabel("MIC SENSITIVITY")
        hdr.setStyleSheet("font-size: 10.5pt; font-weight: 700; letter-spacing: 2px; color: #b8f8ff;")
        lay.addWidget(hdr)

        div = QFrame()
        div.setFixedHeight(1)
        div.setStyleSheet("background: rgba(64, 232, 255, 130); border: none;")
        lay.addWidget(div)

        self.waveform = MicWaveformCanvas(self)
        self.waveform.set_sensitivity(self.sensitivity, self.auto_nearest)
        lay.addWidget(self.waveform)

        row = QHBoxLayout()
        row.setContentsMargins(0, 2, 0, 0)
        lbl = QLabel("Sensitivity")
        lbl.setStyleSheet("font-size: 10.5pt; font-weight: 700; color: #e8fcff;")
        self.pct_label = QLabel(f"{self.sensitivity}%")
        self.pct_label.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        self.pct_label.setStyleSheet("font-size: 10.5pt; font-weight: 700; color: #45f3ff;")
        row.addWidget(lbl)
        row.addStretch(1)
        row.addWidget(self.pct_label)
        lay.addLayout(row)

        self.slider = QSlider(Qt.Horizontal)
        self.slider.setObjectName("micSensSlider")
        self.slider.setRange(0, 100)
        self.slider.setValue(self.sensitivity)
        self.slider.setCursor(Qt.PointingHandCursor)
        self.slider.valueChanged.connect(self._on_slider_changed)
        lay.addWidget(self.slider)

        self.auto_btn = QPushButton("AUTO NEAREST")
        self.auto_btn.setCursor(Qt.PointingHandCursor)
        self.auto_btn.setFixedHeight(32)
        self.auto_btn.clicked.connect(self._on_auto_clicked)
        lay.addWidget(self.auto_btn)
        self._refresh_auto_btn_style()

    def _refresh_auto_btn_style(self):
        if self.auto_nearest:
            self.auto_btn.setText("AUTO NEAREST  ●  ACTIVE")
            self.auto_btn.setStyleSheet("""
                QPushButton {
                    background: rgba(38, 205, 235, 115);
                    border: 1.4px solid #66fbff;
                    border-radius: 5px;
                    padding: 4px 10px;
                    text-align: center;
                    font-size: 9pt;
                    font-weight: 700;
                    letter-spacing: 1.5px;
                    color: #ffffff;
                }
                QPushButton:hover {
                    background: rgba(52, 225, 255, 150);
                }
            """)
        else:
            self.auto_btn.setText("AUTO NEAREST")
            self.auto_btn.setStyleSheet("""
                QPushButton {
                    background: rgba(12, 46, 60, 145);
                    border: 1px solid rgba(72, 228, 250, 155);
                    border-radius: 5px;
                    padding: 4px 10px;
                    text-align: center;
                    font-size: 9pt;
                    font-weight: 700;
                    letter-spacing: 1.5px;
                    color: #b8f8ff;
                }
                QPushButton:hover {
                    background: rgba(28, 125, 155, 155);
                    border-color: #5efaff;
                    color: #ffffff;
                }
            """)

    def _on_slider_changed(self, val: int):
        if self._updating:
            return
        self.sensitivity = int(val)
        self.auto_nearest = False
        self.pct_label.setText(f"{self.sensitivity}%")
        self.waveform.set_sensitivity(self.sensitivity, self.auto_nearest)
        self._refresh_auto_btn_style()
        self.sensitivityChanged.emit(self.sensitivity, False, False)

    def _on_auto_clicked(self):
        self.auto_nearest = not self.auto_nearest
        self.waveform.set_sensitivity(self.sensitivity, self.auto_nearest)
        self._refresh_auto_btn_style()
        self.sensitivityChanged.emit(self.sensitivity, self.auto_nearest, self.auto_nearest)

    def sync_state(self, sensitivity: int, auto_nearest: bool):
        self._updating = True
        try:
            self.sensitivity = max(0, min(100, int(sensitivity)))
            self.auto_nearest = bool(auto_nearest)
            self.slider.setValue(self.sensitivity)
            self.pct_label.setText(f"{self.sensitivity}%")
            self.waveform.set_sensitivity(self.sensitivity, self.auto_nearest)
            self._refresh_auto_btn_style()
        finally:
            self._updating = False

    def push_audio_level(self, rms: float, gate_rms: float = 120.0, active: bool = False):
        self.waveform.push_level(rms, gate_rms, active)


class PermissionDialog(QDialog):
    def __init__(self, category: str, details: str, parent=None):
        super().__init__(parent, Qt.Dialog | Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint)
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.category = category
        self.details = details
        self.selected_decision = "deny"

        info = CATEGORIES.get(category, {
            "title": category.replace("_", " ").title(),
            "description": "Nova requires permission for this action.",
            "icon": "🔒"
        })

        layout = QVBoxLayout(self)
        layout.setContentsMargins(10, 10, 10, 10)

        panel = QFrame()
        panel.setObjectName("panel")
        panel.setStyleSheet("""
            QFrame#panel {
                background: qlineargradient(x1:0, y1:0, x2:1, y2:1,
                    stop:0 rgba(14, 42, 70, 245),
                    stop:0.5 rgba(8, 28, 52, 250),
                    stop:1 rgba(4, 16, 32, 255));
                border: 1.5px solid rgba(80, 210, 255, 180);
                border-radius: 20px;
            }
        """)
        pl = QVBoxLayout(panel)
        pl.setContentsMargins(24, 22, 24, 22)
        pl.setSpacing(12)

        header = QLabel("🔒  Security & Permission Request")
        header.setStyleSheet("font-size: 14pt; font-weight: 700; color: #a5f1ff;")
        pl.addWidget(header)

        cat_badge = QLabel(
            f"<b>Category:</b> {html.escape(str(info.get('title', '')))} "
            f"<span style='color:#a0efff'>[{html.escape(str(category))}]</span>"
        )
        cat_badge.setStyleSheet("font-size: 10pt; color: #ffffff; padding: 6px 12px; background: rgba(30, 100, 150, 120); border-radius: 8px; border: 1px solid rgba(93, 210, 255, 120);")
        pl.addWidget(cat_badge)

        desc_lbl = QLabel(info.get("description", ""))
        desc_lbl.setWordWrap(True)
        desc_lbl.setStyleSheet("color: #b8e2f8; font-size: 10pt;")
        pl.addWidget(desc_lbl)

        if details:
            details_lbl = QLabel(f"<b>Target / Action:</b> {html.escape(str(details))}")
            details_lbl.setWordWrap(True)
            details_lbl.setStyleSheet("color: #e6f7ff; font-size: 10pt; background: rgba(6, 20, 35, 160); padding: 8px; border-radius: 6px; border: 1px dashed rgba(80, 200, 255, 100);")
            pl.addWidget(details_lbl)

        from permissions import ALWAYS_PROMPT_CATEGORIES
        if category in ALWAYS_PROMPT_CATEGORIES:
            warn_lbl = QLabel('🎙 High-Risk Voice Active: Say "Allow Once" or "Deny" — or click a button below.')
        else:
            warn_lbl = QLabel('🎙 Voice Active: Say "Allow Once", "Allow for this session", or "Deny" — or click a button below.')
        warn_lbl.setWordWrap(True)
        warn_lbl.setStyleSheet("color: #a5f1ff; font-size: 9.5pt; font-weight: 600; background: rgba(20, 90, 140, 110); padding: 6px 10px; border-radius: 6px;")
        pl.addWidget(warn_lbl)

        btn_box = QHBoxLayout()
        btn_box.setSpacing(10)

        if category not in ALWAYS_PROMPT_CATEGORIES:
            allow_session_btn = QPushButton("Allow for Session")
            allow_session_btn.setCursor(Qt.PointingHandCursor)
            allow_session_btn.setStyleSheet("background: qlineargradient(x1:0, y1:0, x2:1, y2:1, stop:0 rgba(32,169,232,225), stop:1 rgba(23,85,165,232)); border: 1px solid #a0efff; font-weight: 700; border-radius: 12px; padding: 10px 14px;")
            allow_session_btn.clicked.connect(lambda: self._choose("allow_session"))
            btn_box.addWidget(allow_session_btn)

        allow_once_btn = QPushButton("Allow Once")
        allow_once_btn.setCursor(Qt.PointingHandCursor)
        allow_once_btn.setStyleSheet(
            "background: qlineargradient(x1:0, y1:0, x2:1, y2:1, stop:0 rgba(32,169,232,225), stop:1 rgba(23,85,165,232)); border: 1px solid #a0efff; font-weight: 700; border-radius: 12px; padding: 10px 14px;"
            if category in ALWAYS_PROMPT_CATEGORIES
            else "background: rgba(40,110,160,140); border: 1px solid rgba(110,210,248,150); border-radius: 12px; padding: 10px 14px;"
        )
        allow_once_btn.clicked.connect(lambda: self._choose("allow_once"))
        btn_box.addWidget(allow_once_btn)

        deny_btn = QPushButton("Deny")
        deny_btn.setCursor(Qt.PointingHandCursor)
        deny_btn.setStyleSheet("background: rgba(160, 40, 40, 160); border: 1px solid rgba(255, 100, 100, 160); border-radius: 12px; padding: 10px 14px;")
        deny_btn.clicked.connect(lambda: self._choose("deny"))
        btn_box.addWidget(deny_btn)

        pl.addLayout(btn_box)
        layout.addWidget(panel)
        self.resize(520, 320)

    def _choose(self, decision: str):
        self.selected_decision = decision
        self.accept()

    def reject(self):
        self.selected_decision = "deny"
        super().reject()


class WalkthroughHighlightOverlay(QWidget):
    """Non-interactive translucent screen overlay that highlights a UIAutomation target rectangle during a walkthrough."""
    def __init__(self):
        super().__init__(None, Qt.Tool | Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.WindowDoesNotAcceptFocus)
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.setAttribute(Qt.WA_TransparentForMouseEvents)
        self.setAttribute(Qt.WA_ShowWithoutActivating)
        self.target_rect = None
        self.target_label = ""
        self._phase = 0.0
        self._timer = QTimer(self, interval=40, timeout=self._tick)

    def show_target(self, rect_tuple, label: str = ""):
        if not rect_tuple or len(rect_tuple) < 4:
            self.hide_target()
            return
        x, y, w, h = [int(v) for v in rect_tuple[:4]]
        if w <= 4 or h <= 4:
            self.hide_target()
            return
        pad = 24
        self.setGeometry(x - pad, y - pad, w + pad * 2, h + pad * 2)
        self.target_rect = QRectF(pad, pad, w, h)
        self.target_label = str(label or "")
        if not self._timer.isActive():
            self._timer.start()
        self.show()
        self.raise_()
        self.update()

    def hide_target(self):
        self._timer.stop()
        self.target_rect = None
        self.hide()

    def _tick(self):
        self._phase += 0.18
        self.update()

    def paintEvent(self, _):
        if self.target_rect is None:
            return
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        pulse = 0.5 + 0.5 * math.sin(self._phase)
        r = self.target_rect
        st(p, (57, 215, 255, int(22 + 18 * pulse)), (57, 230, 255, int(190 + 60 * pulse)), 2.4)
        p.drawRoundedRect(r, 8, 8)
        if self.target_label:
            badge_rect = QRectF(r.left(), max(2.0, r.top() - 22.0), min(260.0, max(90.0, len(self.target_label) * 7.5 + 18)), 20.0)
            st(p, (8, 36, 62, 230), (90, 235, 255, 220), 1.1)
            p.drawRoundedRect(badge_rect, 5, 5)
            p.setPen(C(225, 252, 255))
            p.drawText(badge_rect.adjusted(6, 0, -6, 0), Qt.AlignVCenter | Qt.AlignLeft, self.target_label)


class WorkflowStepConfirmDialog(QDialog):
    """Modal confirmation prompt shown before each workflow replay step. Allows Approve Step or Cancel Replay."""
    def __init__(self, step_index: int, total_steps: int, action_name: str, arguments: dict, description: str, parent=None):
        super().__init__(parent, Qt.Dialog | Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint)
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.approved = False
        self.cancelled = False

        layout = QVBoxLayout(self)
        layout.setContentsMargins(10, 10, 10, 10)
        panel = QFrame()
        panel.setObjectName("panel")
        panel.setStyleSheet("""
            QFrame#panel {
                background: qlineargradient(x1:0, y1:0, x2:1, y2:1,
                    stop:0 rgba(14, 42, 70, 245),
                    stop:0.5 rgba(8, 28, 52, 250),
                    stop:1 rgba(4, 16, 32, 255));
                border: 1.5px solid rgba(80, 210, 255, 180);
                border-radius: 20px;
            }
        """)
        pl = QVBoxLayout(panel)
        pl.setContentsMargins(22, 20, 22, 20)
        pl.setSpacing(10)

        hdr_text = "⚠  Confirm Action" if total_steps <= 1 else f"▶  Workflow Replay — Step {step_index} of {total_steps}"
        hdr = QLabel(hdr_text)
        hdr.setStyleSheet("font-size: 13.5pt; font-weight: 700; color: #a5f1ff;")
        pl.addWidget(hdr)

        act_lbl = QLabel(f"<b>Action:</b> <span style='color:#5efaff'>{html.escape(action_name)}</span>")
        act_lbl.setStyleSheet("font-size: 10.5pt; color: #ffffff;")
        pl.addWidget(act_lbl)

        desc_lbl = QLabel(f"<b>Description:</b> {html.escape(description or action_name)}")
        desc_lbl.setWordWrap(True)
        desc_lbl.setStyleSheet("color: #c8e6f5; font-size: 10pt;")
        pl.addWidget(desc_lbl)

        args_txt = json.dumps(arguments or {}, ensure_ascii=False, indent=2)
        args_lbl = QLabel(f"<b>Arguments:</b><br><pre style='margin:4px 0;color:#a0efff'>{html.escape(args_txt)}</pre>")
        args_lbl.setWordWrap(True)
        args_lbl.setStyleSheet("background: rgba(6, 20, 35, 175); padding: 8px; border-radius: 8px; border: 1px dashed rgba(80, 200, 255, 110);")
        pl.addWidget(args_lbl)

        btns = QHBoxLayout()
        btns.setSpacing(10)
        approve_btn = QPushButton("✓  Approve && Execute Step")
        approve_btn.setCursor(Qt.PointingHandCursor)
        approve_btn.setStyleSheet("background: qlineargradient(x1:0, y1:0, x2:1, y2:1, stop:0 rgba(32,169,232,225), stop:1 rgba(23,85,165,232)); border: 1px solid #a0efff; font-weight: 700; border-radius: 12px; padding: 10px 14px;")
        approve_btn.clicked.connect(self._on_approve)
        btns.addWidget(approve_btn)

        cancel_btn = QPushButton("✕  Cancel" if total_steps <= 1 else "✕  Cancel Workflow Replay")
        cancel_btn.setCursor(Qt.PointingHandCursor)
        cancel_btn.setStyleSheet("background: rgba(160, 40, 40, 165); border: 1px solid rgba(255, 100, 100, 165); border-radius: 12px; padding: 10px 14px;")
        cancel_btn.clicked.connect(self._on_cancel)
        btns.addWidget(cancel_btn)

        pl.addLayout(btns)
        layout.addWidget(panel)
        self.resize(500, 300)

    def _on_approve(self):
        self.approved = True
        self.cancelled = False
        self.accept()

    def _on_cancel(self):
        self.approved = False
        self.cancelled = True
        super().reject()

    def reject(self):
        """Ensure pressing Esc or closing the dialog always marks the workflow replay cancelled."""
        self.approved = False
        self.cancelled = True
        super().reject()


class WorkflowEditorDialog(QDialog):
    """Structured glass UI dialog for reviewing, reordering, editing, or deleting steps in a saved workflow."""
    def __init__(self, workflow_dict: dict, parent=None):
        super().__init__(parent, Qt.Dialog | Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint)
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.workflow_name = str(workflow_dict.get("name", "Untitled Workflow"))
        self.steps = [dict(s) for s in (workflow_dict.get("steps") or [])]

        layout = QVBoxLayout(self)
        layout.setContentsMargins(10, 10, 10, 10)
        panel = QFrame()
        panel.setObjectName("panel")
        panel.setStyleSheet("""
            QFrame#panel {
                background: qlineargradient(x1:0, y1:0, x2:1, y2:1,
                    stop:0 rgba(14, 42, 70, 245),
                    stop:0.5 rgba(8, 28, 52, 250),
                    stop:1 rgba(4, 16, 32, 255));
                border: 1.5px solid rgba(80, 210, 255, 180);
                border-radius: 20px;
            }
            QListWidget {
                background: rgba(6, 22, 42, 210);
                border: 1px solid rgba(81, 190, 238, 135);
                border-radius: 12px;
                padding: 6px;
                color: #eaf8ff;
            }
            QListWidget::item {
                padding: 8px;
                border-radius: 6px;
                margin-bottom: 3px;
            }
            QListWidget::item:selected {
                background: rgba(32, 145, 205, 165);
                border: 1px solid #5efaff;
            }
        """)
        pl = QVBoxLayout(panel)
        pl.setContentsMargins(22, 20, 22, 20)
        pl.setSpacing(10)

        hdr = QLabel("✎  Review & Edit Workflow")
        hdr.setStyleSheet("font-size: 13.5pt; font-weight: 700; color: #a5f1ff;")
        pl.addWidget(hdr)

        name_row = QHBoxLayout()
        name_row.addWidget(QLabel("<b>Workflow Name:</b>"))
        self.name_input = QLineEdit(self.workflow_name)
        name_row.addWidget(self.name_input, 1)
        pl.addLayout(name_row)

        pl.addWidget(QLabel("<b>Semantic Steps (select a step to reorder, edit description, or remove):</b>"))
        self.list_widget = QListWidget()
        pl.addWidget(self.list_widget, 1)

        ctl_row = QHBoxLayout()
        ctl_row.setSpacing(8)
        up_btn = QPushButton("▲ Move Up")
        up_btn.clicked.connect(self._move_up)
        down_btn = QPushButton("▼ Move Down")
        down_btn.clicked.connect(self._move_down)
        desc_btn = QPushButton("✎ Edit Description")
        desc_btn.clicked.connect(self._edit_desc)
        del_btn = QPushButton("🗑 Remove Step")
        del_btn.clicked.connect(self._remove_step)
        for b in (up_btn, down_btn, desc_btn, del_btn):
            b.setCursor(Qt.PointingHandCursor)
            ctl_row.addWidget(b)
        pl.addLayout(ctl_row)

        bottom_row = QHBoxLayout()
        bottom_row.setSpacing(10)
        save_btn = QPushButton("✓  Save Changes")
        save_btn.setCursor(Qt.PointingHandCursor)
        save_btn.setStyleSheet("background: qlineargradient(x1:0, y1:0, x2:1, y2:1, stop:0 rgba(32,169,232,225), stop:1 rgba(23,85,165,232)); border: 1px solid #a0efff; font-weight: 700; border-radius: 12px; padding: 10px 14px;")
        save_btn.clicked.connect(self._on_save)
        bottom_row.addWidget(save_btn)

        cancel_btn = QPushButton("Cancel")
        cancel_btn.setCursor(Qt.PointingHandCursor)
        cancel_btn.clicked.connect(self.reject)
        bottom_row.addWidget(cancel_btn)

        pl.addLayout(bottom_row)
        layout.addWidget(panel)
        self.resize(560, 420)
        self._refresh_list()

    def _refresh_list(self, select_idx: int = -1):
        self.list_widget.clear()
        for idx, s in enumerate(self.steps, 1):
            act = s.get("action", "")
            desc = s.get("description", "")
            args = json.dumps(s.get("arguments") or {}, ensure_ascii=False)
            item = QListWidgetItem(f"{idx}. [{act}]  {desc}\n    Args: {args}")
            self.list_widget.addItem(item)
        if 0 <= select_idx < len(self.steps):
            self.list_widget.setCurrentRow(select_idx)

    def _move_up(self):
        row = self.list_widget.currentRow()
        if row > 0:
            self.steps[row - 1], self.steps[row] = self.steps[row], self.steps[row - 1]
            self._refresh_list(row - 1)

    def _move_down(self):
        row = self.list_widget.currentRow()
        if 0 <= row < len(self.steps) - 1:
            self.steps[row + 1], self.steps[row] = self.steps[row], self.steps[row + 1]
            self._refresh_list(row + 1)

    def _edit_desc(self):
        row = self.list_widget.currentRow()
        if 0 <= row < len(self.steps):
            cur = str(self.steps[row].get("description", ""))
            txt, ok = QInputDialog.getText(self, "Edit Step Description", "Step description:", text=cur)
            if ok and txt.strip():
                self.steps[row]["description"] = txt.strip()
                self._refresh_list(row)

    def _remove_step(self):
        row = self.list_widget.currentRow()
        if 0 <= row < len(self.steps):
            del self.steps[row]
            self._refresh_list(min(row, len(self.steps) - 1))

    def _on_save(self):
        clean = self.name_input.text().strip()
        if clean:
            self.workflow_name = clean
        self.accept()



class WorkflowTemplatesDialog(QDialog):
    """Glass UI picker for curated, allow-listed multi-step Glass Nova workflow templates."""

    def __init__(self, templates: list[dict], parent=None):
        super().__init__(parent, Qt.Dialog | Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint)
        self.setAttribute(Qt.WA_TranslucentBackground)
        self._templates = list(templates or [])
        self.selected_template_id = ""
        self.custom_name = ""

        layout = QVBoxLayout(self)
        layout.setContentsMargins(10, 10, 10, 10)
        panel = QFrame()
        panel.setObjectName("panel")
        panel.setStyleSheet("""
            QFrame#panel {
                background: qlineargradient(x1:0, y1:0, x2:1, y2:1,
                    stop:0 rgba(14, 42, 70, 245),
                    stop:0.5 rgba(8, 28, 52, 250),
                    stop:1 rgba(4, 16, 32, 255));
                border: 1.5px solid rgba(80, 210, 255, 180);
                border-radius: 20px;
            }
            QListWidget, QTextEdit {
                background: rgba(6, 22, 42, 210);
                border: 1px solid rgba(81, 190, 238, 135);
                border-radius: 12px;
                padding: 6px;
                color: #eaf8ff;
            }
            QListWidget::item {
                padding: 8px;
                border-radius: 6px;
                margin-bottom: 3px;
            }
            QListWidget::item:selected {
                background: rgba(32, 145, 205, 165);
                border: 1px solid #5efaff;
            }
        """)
        pl = QVBoxLayout(panel)
        pl.setContentsMargins(22, 20, 22, 20)
        pl.setSpacing(10)

        hdr = QLabel("✦  Workflow Templates Library")
        hdr.setStyleSheet("font-size: 13.5pt; font-weight: 700; color: #a5f1ff;")
        pl.addWidget(hdr)

        sub = QLabel("Curated semantic workflows — strictly allow-listed, DPAPI-encrypted at rest, and confirmed step-by-step on replay.")
        sub.setWordWrap(True)
        sub.setStyleSheet("color: #b4d8ea; font-size: 9.5pt;")
        pl.addWidget(sub)

        body = QHBoxLayout()
        body.setSpacing(12)

        self.list_widget = QListWidget()
        for tpl in self._templates:
            cat = tpl.get("category", "General")
            name = tpl.get("name", "Template")
            n_steps = len(tpl.get("steps") or [])
            self.list_widget.addItem(QListWidgetItem(f"[{cat}] {name} ({n_steps} steps)"))
        self.list_widget.currentRowChanged.connect(self._on_select)
        body.addWidget(self.list_widget, 5)

        self.preview_box = QTextEdit()
        self.preview_box.setReadOnly(True)
        body.addWidget(self.preview_box, 6)
        pl.addLayout(body, 1)

        name_row = QHBoxLayout()
        name_row.addWidget(QLabel("<b>Save As Name:</b>"))
        self.name_input = QLineEdit()
        self.name_input.setPlaceholderText("Optional custom workflow name")
        name_row.addWidget(self.name_input, 1)
        pl.addLayout(name_row)

        btn_row = QHBoxLayout()
        btn_row.setSpacing(10)
        install_btn = QPushButton("✦  Install Template")
        install_btn.setCursor(Qt.PointingHandCursor)
        install_btn.setStyleSheet("background: qlineargradient(x1:0, y1:0, x2:1, y2:1, stop:0 rgba(32,169,232,225), stop:1 rgba(23,85,165,232)); border: 1px solid #a0efff; font-weight: 700; border-radius: 12px; padding: 10px 14px;")
        install_btn.clicked.connect(self._on_install)
        btn_row.addWidget(install_btn)

        cancel_btn = QPushButton("Cancel")
        cancel_btn.setCursor(Qt.PointingHandCursor)
        cancel_btn.clicked.connect(self.reject)
        btn_row.addWidget(cancel_btn)
        pl.addLayout(btn_row)

        layout.addWidget(panel)
        self.resize(680, 440)
        if self._templates:
            self.list_widget.setCurrentRow(0)

    def _on_select(self, row: int):
        if row < 0 or row >= len(self._templates):
            return
        tpl = self._templates[row]
        self.name_input.setText(str(tpl.get("name", "")))
        perms = tpl.get("required_permissions") or []
        perm_str = html.escape(", ".join(perms)) if perms else "None (local safe tools only)"
        steps_html = "".join(
            f"<li><b>{i}. [{html.escape(str(s.get('action', '')))}]</b> — {html.escape(str(s.get('description', '')))}</li>"
            for i, s in enumerate(tpl.get("steps") or [], 1)
        )
        self.preview_box.setHtml(
            f"<h3 style='color:#7eeeff;margin:0 0 6px 0'>{html.escape(str(tpl.get('name', '')))}</h3>"
            f"<p style='color:#c7e4f5;margin:0 0 8px 0'>{html.escape(str(tpl.get('summary', '')))}</p>"
            f"<p style='color:#9be7c4;margin:0 0 10px 0'><b>Permission Gates:</b> {perm_str}</p>"
            f"<ol style='margin:0;padding-left:18px;color:#eaf8ff'>{steps_html}</ol>"
        )

    def _on_install(self):
        row = self.list_widget.currentRow()
        if row < 0 or row >= len(self._templates):
            return
        self.selected_template_id = str(self._templates[row].get("template_id", ""))
        self.custom_name = self.name_input.text().strip()
        self.accept()


class WorkflowDebuggerDialog(QDialog):
    """Visual Workflow Debugger & Dry-Run Inspector with breakpoints and permission preflight."""

    def __init__(self, workflow_dict: dict, debugger_cls, parent=None):
        super().__init__(parent, Qt.Dialog | Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint)
        self.setAttribute(Qt.WA_TranslucentBackground)
        self._wf_dict = dict(workflow_dict or {})
        self._debugger_cls = debugger_cls
        self._breakpoints: set[int] = set()
        self._traces_by_step: dict[int, dict] = {}
        self._next_step = 1
        self._paused_at_breakpoint = False
        self._has_blocked_steps = False
        self.request_live_replay = False

        steps = [
            WorkflowStep(
                action=str(s.get("action", "")),
                arguments=dict(s.get("arguments") or {}),
                description=str(s.get("description", "")),
                created_at=float(s.get("created_at") or 0.0),
            )
            for s in (self._wf_dict.get("steps") or [])
        ]
        self._workflow = Workflow(
            workflow_id=str(self._wf_dict.get("workflow_id", "debug")),
            name=str(self._wf_dict.get("name", "Untitled Workflow")),
            created_at=float(self._wf_dict.get("created_at") or 0.0),
            steps=steps,
        )

        layout = QVBoxLayout(self)
        layout.setContentsMargins(10, 10, 10, 10)
        panel = QFrame()
        panel.setObjectName("panel")
        panel.setStyleSheet("""
            QFrame#panel {
                background: qlineargradient(x1:0, y1:0, x2:1, y2:1,
                    stop:0 rgba(14, 42, 70, 245),
                    stop:0.5 rgba(8, 28, 52, 250),
                    stop:1 rgba(4, 16, 32, 255));
                border: 1.5px solid rgba(80, 210, 255, 180);
                border-radius: 20px;
            }
            QListWidget, QTextEdit {
                background: rgba(6, 22, 42, 210);
                border: 1px solid rgba(81, 190, 238, 135);
                border-radius: 12px;
                padding: 6px;
                color: #eaf8ff;
            }
            QListWidget::item {
                padding: 8px;
                border-radius: 6px;
                margin-bottom: 3px;
            }
            QListWidget::item:selected {
                background: rgba(32, 145, 205, 165);
                border: 1px solid #5efaff;
            }
        """)
        pl = QVBoxLayout(panel)
        pl.setContentsMargins(22, 20, 22, 20)
        pl.setSpacing(10)

        hdr = QLabel(f"Visual Workflow Debugger — {self._workflow.name}")
        hdr.setStyleSheet("font-size: 13pt; font-weight: 700; color: #a5f1ff;")
        pl.addWidget(hdr)

        self.summary_label = QLabel("")
        self.summary_label.setStyleSheet("color: #9be7c4; font-size: 9.2pt; font-weight: 600;")
        pl.addWidget(self.summary_label)

        self.status_banner = QLabel("Ready for non-destructive Dry-Run simulation. Toggle breakpoints on any step.")
        self.status_banner.setStyleSheet("color: #b4d8ea; font-size: 9.5pt;")
        pl.addWidget(self.status_banner)

        body = QHBoxLayout()
        body.setSpacing(12)
        self.step_list = QListWidget()
        self.step_list.currentRowChanged.connect(self._render_inspector)
        body.addWidget(self.step_list, 5)

        self.inspector = QTextEdit()
        self.inspector.setReadOnly(True)
        body.addWidget(self.inspector, 6)
        pl.addLayout(body, 1)

        ctl_row = QHBoxLayout()
        ctl_row.setSpacing(8)
        run_btn = QPushButton("▶ Dry-Run / Continue")
        run_btn.clicked.connect(self._run_dry)
        step_btn = QPushButton("⏭ Step Next")
        step_btn.clicked.connect(self._step_next)
        bp_btn = QPushButton("● Toggle Breakpoint")
        bp_btn.clicked.connect(self._toggle_breakpoint)
        reset_btn = QPushButton("↻ Reset")
        reset_btn.clicked.connect(self._reset_debug)
        for b in (run_btn, step_btn, bp_btn, reset_btn):
            b.setCursor(Qt.PointingHandCursor)
            ctl_row.addWidget(b)
        pl.addLayout(ctl_row)

        bottom = QHBoxLayout()
        bottom.setSpacing(10)
        self.live_btn = QPushButton("▶  Replay Live (Per-Step Confirm)")
        self.live_btn.setCursor(Qt.PointingHandCursor)
        self.live_btn.setStyleSheet("background: qlineargradient(x1:0, y1:0, x2:1, y2:1, stop:0 rgba(32,169,232,225), stop:1 rgba(23,85,165,232)); border: 1px solid #a0efff; font-weight: 700; border-radius: 12px; padding: 10px 14px;")
        self.live_btn.clicked.connect(self._on_replay_live)
        bottom.addWidget(self.live_btn)

        close_btn = QPushButton("Close")
        close_btn.setCursor(Qt.PointingHandCursor)
        close_btn.clicked.connect(self.reject)
        bottom.addWidget(close_btn)
        pl.addLayout(bottom)

        layout.addWidget(panel)
        self.resize(700, 480)
        self._update_preflight_summary()
        self._refresh_steps()

    def _update_preflight_summary(self):
        preflight = self._debugger_cls.preflight_validate(self._workflow)
        n_verified = sum(1 for t in preflight if t.status == "verified")
        n_warn = sum(1 for t in preflight if t.status == "warning")
        n_blocked = sum(1 for t in preflight if t.status == "blocked")
        self._has_blocked_steps = n_blocked > 0
        self.summary_label.setText(
            f"Preflight: ✓ {n_verified} Verified  ·  ⚠ {n_warn} Warnings  ·  ✕ {n_blocked} Blocked"
        )
        self.live_btn.setEnabled(not self._has_blocked_steps and len(self._workflow.steps) > 0)
        if self._has_blocked_steps:
            self.live_btn.setToolTip("Replay Live is disabled while preflight detects blocked steps.")
        else:
            self.live_btn.setToolTip("Replay workflow live with per-step approval and permission gates.")

    def _refresh_steps(self, select_row: int = 0):
        self.step_list.clear()
        icon_map = {
            "verified": "✓",
            "warning": "⚠",
            "blocked": "✕",
            "paused_breakpoint": "⏸",
        }
        for idx, step in enumerate(self._workflow.steps, 1):
            tr = self._traces_by_step.get(idx)
            icon = icon_map.get(tr["status"], "○") if tr else "○"
            bp_mark = "● " if idx in self._breakpoints else "  "
            self.step_list.addItem(QListWidgetItem(f"{bp_mark}{icon} {idx}. [{step.action}] {step.description}"))
        if self._workflow.steps:
            self.step_list.setCurrentRow(max(0, min(select_row, len(self._workflow.steps) - 1)))

    def _render_inspector(self, row: int):
        if row < 0 or row >= len(self._workflow.steps):
            self.inspector.setHtml("<i>Select a step to inspect its arguments and permission gate.</i>")
            return
        idx = row + 1
        step = self._workflow.steps[row]
        tr = self._traces_by_step.get(idx)
        status_str = html.escape(tr["status"].upper()) if tr else "PENDING"
        msg_str = html.escape(str(tr["message"])) if tr else "Not yet simulated. Click Dry-Run or Step Next."
        perm_str = html.escape(str((tr.get("required_permission") if tr else None) or "None"))
        args_pretty = html.escape(json.dumps(step.arguments or {}, indent=2, ensure_ascii=False))
        self.inspector.setHtml(
            f"<h3 style='color:#7eeeff;margin:0 0 6px 0'>Step {idx}: {html.escape(str(step.action))}</h3>"
            f"<p style='margin:0 0 6px 0'><b>Status:</b> <span style='color:#9be7c4'>{status_str}</span></p>"
            f"<p style='margin:0 0 6px 0'><b>Permission Gate:</b> {perm_str}</p>"
            f"<p style='margin:0 0 8px 0;color:#c7e4f5'>{msg_str}</p>"
            f"<pre style='background:rgba(2,10,20,0.75);padding:8px;border-radius:8px;color:#aee8ff'>{args_pretty}</pre>"
        )

    def _toggle_breakpoint(self):
        row = self.step_list.currentRow()
        if row < 0:
            return
        idx = row + 1
        if idx in self._breakpoints:
            self._breakpoints.remove(idx)
        else:
            self._breakpoints.add(idx)
        self._refresh_steps(row)

    def _run_dry(self):
        res = self._debugger_cls.dry_run(
            self._workflow,
            breakpoints=self._breakpoints,
            start_step=self._next_step,
            skip_breakpoint_on_start=self._paused_at_breakpoint,
        )
        for tr in res.get("traces") or []:
            self._traces_by_step[tr["step_index"]] = tr
        if res.get("paused"):
            self._next_step = int(res.get("next_step", 1))
            self._paused_at_breakpoint = True
            self.status_banner.setText(f"Paused at breakpoint on step {self._next_step}. Click Dry-Run / Continue to resume.")
            self._refresh_steps(self._next_step - 1)
        elif not res.get("ok"):
            blk = int(res.get("blocked_at", 1))
            self._next_step = blk
            self._paused_at_breakpoint = False
            self.status_banner.setText(f"Blocked at step {blk} by fail-closed security check.")
            self._refresh_steps(blk - 1)
        else:
            self._next_step = 1
            self._paused_at_breakpoint = False
            self.status_banner.setText(f"Dry-Run complete: all {len(self._workflow.steps)} steps validated cleanly.")
            self._refresh_steps(max(0, len(self._workflow.steps) - 1))

    def _step_next(self):
        if not self._workflow.steps:
            return
        if self._next_step > len(self._workflow.steps):
            self._next_step = 1
            self._traces_by_step.clear()
        temp_bp = set(self._breakpoints)
        if self._next_step < len(self._workflow.steps):
            temp_bp.add(self._next_step + 1)
        res = self._debugger_cls.dry_run(
            self._workflow,
            breakpoints=temp_bp,
            start_step=self._next_step,
            skip_breakpoint_on_start=True,
        )
        for tr in res.get("traces") or []:
            if tr["status"] != "paused_breakpoint":
                self._traces_by_step[tr["step_index"]] = tr
        cur = self._next_step
        self._paused_at_breakpoint = False
        if not res.get("ok"):
            blk = int(res.get("blocked_at", cur))
            self._next_step = blk
            self.status_banner.setText(f"Halted: step {blk} blocked by fail-closed security check.")
            self._refresh_steps(blk - 1)
            return
        self._next_step = min(len(self._workflow.steps) + 1, self._next_step + 1)
        self.status_banner.setText(f"Stepped through step {cur} of {len(self._workflow.steps)}.")
        self._refresh_steps(cur - 1)

    def _reset_debug(self):
        self._traces_by_step.clear()
        self._next_step = 1
        self._paused_at_breakpoint = False
        self.status_banner.setText("Debugger reset. Ready for Dry-Run simulation.")
        self._refresh_steps(0)

    def _on_replay_live(self):
        self._update_preflight_summary()
        if self._has_blocked_steps:
            self.request_live_replay = False
            self.status_banner.setText("Replay Live blocked: fix or remove blocked steps before running live.")
            return
        self.request_live_replay = True
        self.accept()


class OnboardingWizardDialog(QDialog):
    """3-step glass First-Run Onboarding Wizard for Glass Nova."""

    _key_test_done = Signal(bool, str)

    COMPANION_OPTIONS = (
        ("mechanical", "Nova Robot", "Classic holographic glass assistant orb & mechanical bot"),
        ("ghost", "Cyber Ghost", "Floating translucent cyber spirit companion"),
        ("cloudy", "Cloudy", "Soft floating cloud companion"),
        ("pet", "Desktop Pet", "Playful animated desktop pet companion"),
        ("none", "No Companion", "Keep the desktop clean (you can enable one anytime in Settings)"),
    )

    def __init__(
        self,
        parent=None,
        capabilities: dict | None = None,
        current_bot_kind: str = "mechanical",
        current_text_only: bool = False,
        current_auto_start_mic: bool = False,
        test_key_fn=None,
    ):
        super().__init__(parent)
        self.setWindowTitle("Welcome to Glass Nova — Quick Setup")
        self.setModal(True)
        self.resize(600, 500)
        self.setMinimumSize(540, 460)
        self.caps = capabilities if capabilities is not None else detect_local_capabilities()
        self._test_key_fn = test_key_fn or test_gemini_api_key
        self.result_config: dict | None = None
        self.skipped = False
        self._key_test_done.connect(self._on_key_test_finished)

        self.setStyleSheet(
            "QDialog{background:#071324;color:#eaf6ff;font-family:'Segoe UI',sans-serif;font-size:10pt}"
            "QFrame#card{background:rgba(12,26,48,225);border:1px solid rgba(90,200,255,115);border-radius:14px}"
            "QLabel#title{font-size:15pt;font-weight:700;color:#eaf8ff}"
            "QLabel#sub{color:#9cc3dc;font-size:9.5pt}"
            "QLabel#pill_active{padding:4px 12px;border-radius:10px;background:rgba(56,232,255,48);border:1px solid #38e8ff;color:#e6fbff;font-weight:700;font-size:9pt}"
            "QLabel#pill_idle{padding:4px 12px;border-radius:10px;background:rgba(15,35,60,150);border:1px solid rgba(90,170,220,70);color:#8ab0cc;font-size:9pt}"
            "QRadioButton{spacing:8px;color:#eaf6ff;font-weight:600;padding:4px 2px}"
            "QLineEdit{background:rgba(4,16,32,220);border:1px solid rgba(90,195,245,140);border-radius:9px;padding:8px 10px;color:#eaf8ff;font-size:10pt}"
            "QPushButton{background:rgba(20,46,78,200);border:1px solid rgba(90,195,245,130);border-radius:10px;padding:8px 16px;color:#eaf8ff;font-weight:600}"
            "QPushButton:hover{background:rgba(32,70,114,225);border-color:#5efaff}"
            "QPushButton#primary{background:qlineargradient(x1:0,y1:0,x2:1,y2:0,stop:0 #2ad8f5,stop:1 #6c63ff);border:none;color:#04101f;font-weight:700}"
            "QPushButton#primary:hover{background:qlineargradient(x1:0,y1:0,x2:1,y2:0,stop:0 #55e6ff,stop:1 #837bff)}"
        )

        root = QVBoxLayout(self)
        root.setContentsMargins(20, 18, 20, 18)
        root.setSpacing(12)

        # Top step indicator bar
        step_row = QHBoxLayout()
        step_row.setSpacing(8)
        self._step_pills = []
        for label in ("1. AI Setup", "2. Voice & Style", "3. Companion"):
            pill = QLabel(label)
            step_row.addWidget(pill)
            self._step_pills.append(pill)
        step_row.addStretch(1)
        root.addLayout(step_row)

        self.pages = QStackedWidget()
        root.addWidget(self.pages, 1)

        self._build_step1_ai()
        self._build_step2_voice(current_text_only, current_auto_start_mic)
        self._build_step3_companion(current_bot_kind)

        # Bottom navigation bar
        nav = QHBoxLayout()
        nav.setSpacing(10)
        self.skip_btn = QPushButton("Skip for now")
        self.skip_btn.clicked.connect(self._on_skip)
        self.back_btn = QPushButton("← Back")
        self.back_btn.clicked.connect(self._on_back)
        self.next_btn = QPushButton("Next →")
        self.next_btn.setObjectName("primary")
        self.next_btn.clicked.connect(self._on_next)
        nav.addWidget(self.skip_btn)
        nav.addStretch(1)
        nav.addWidget(self.back_btn)
        nav.addWidget(self.next_btn)
        root.addLayout(nav)

        self._set_step(0)

    def _build_step1_ai(self):
        page = QFrame()
        page.setObjectName("card")
        lay = QVBoxLayout(page)
        lay.setContentsMargins(20, 18, 20, 18)
        lay.setSpacing(10)

        t = QLabel("Welcome to Glass Nova")
        t.setObjectName("title")
        lay.addWidget(t)
        s = QLabel("Choose how you want Glass Nova to think. You can change this anytime in Settings — no Notepad .env editing needed.")
        s.setObjectName("sub")
        s.setWordWrap(True)
        lay.addWidget(s)

        self.mode_hybrid_radio = QRadioButton("Online + Offline Hybrid (Recommended — Gemini Live + local fallback)")
        self.mode_offline_radio = QRadioButton("100% Offline Local Mode (No API key required)")
        self.mode_hybrid_radio.setChecked(True)
        self.mode_hybrid_radio.toggled.connect(self._sync_ai_mode_fields)
        lay.addWidget(self.mode_hybrid_radio)
        lay.addWidget(self.mode_offline_radio)

        # API Key box
        self.key_container = QWidget()
        kv = QVBoxLayout(self.key_container)
        kv.setContentsMargins(22, 4, 0, 4)
        kv.setSpacing(6)
        hint = QLabel("Paste your Google Gemini API key (free key at aistudio.google.com). Saved privately to %APPDATA%\\PC_Complete_Assistant\\.env:")
        hint.setObjectName("sub")
        hint.setWordWrap(True)
        kv.addWidget(hint)

        key_row = QHBoxLayout()
        key_row.setSpacing(8)
        self.api_key_input = QLineEdit()
        self.api_key_input.setEchoMode(QLineEdit.Password)
        if self.caps.get("has_gemini_key"):
            self.api_key_input.setPlaceholderText("Gemini API key already configured ✓ (leave blank to keep existing)")
        else:
            self.api_key_input.setPlaceholderText("AIza... (optional — leave blank to set later)")
        self.show_key_chk = QCheckBox("Show")
        self.show_key_chk.toggled.connect(
            lambda checked: self.api_key_input.setEchoMode(QLineEdit.Normal if checked else QLineEdit.Password)
        )
        self.test_key_btn = QPushButton("Test Key")
        self.test_key_btn.clicked.connect(self._on_test_key)
        key_row.addWidget(self.api_key_input, 1)
        key_row.addWidget(self.show_key_chk)
        key_row.addWidget(self.test_key_btn)
        kv.addLayout(key_row)

        self.key_status_lbl = QLabel(
            "✓ Existing Gemini API key detected." if self.caps.get("has_gemini_key") else ""
        )
        self.key_status_lbl.setStyleSheet("color:#6ee7b7;font-size:9pt")
        self.key_status_lbl.setWordWrap(True)
        kv.addWidget(self.key_status_lbl)
        lay.addWidget(self.key_container)

        ollama_txt = (
            "● Local Ollama detected (http://127.0.0.1:11434) — offline AI chat ready."
            if self.caps.get("ollama_running")
            else "○ Local Ollama not running right now — basic offline commands & Vosk voice still work immediately."
        )
        self.ollama_status_lbl = QLabel(ollama_txt)
        self.ollama_status_lbl.setObjectName("sub")
        self.ollama_status_lbl.setWordWrap(True)
        lay.addWidget(self.ollama_status_lbl)
        lay.addStretch(1)
        self.pages.addWidget(page)

    def _build_step2_voice(self, current_text_only: bool, current_auto_start_mic: bool = False):
        page = QFrame()
        page.setObjectName("card")
        lay = QVBoxLayout(page)
        lay.setContentsMargins(20, 18, 20, 18)
        lay.setSpacing(12)

        t = QLabel("Voice & Interaction Style")
        t.setObjectName("title")
        lay.addWidget(t)
        s = QLabel("Pick your preferred default mode. You can switch between Voice and Text-Only Mode with one click anytime.")
        s.setObjectName("sub")
        s.setWordWrap(True)
        lay.addWidget(s)

        self.style_voice_radio = QRadioButton("Voice + Typed Chat (Recommended — spoken replies & local wake word ON)")
        self.style_text_radio = QRadioButton("Text-Only Mode (Silent & Private — mic OFF, spoken replies OFF)")
        if current_text_only:
            self.style_text_radio.setChecked(True)
        else:
            self.style_voice_radio.setChecked(True)
        lay.addWidget(self.style_voice_radio)
        lay.addWidget(self.style_text_radio)

        self.auto_start_mic_chk = QCheckBox("Automatically start microphone listening when Glass Nova opens")
        self.auto_start_mic_chk.setChecked(bool(current_auto_start_mic) and not current_text_only)
        self.auto_start_mic_chk.setEnabled(not current_text_only)
        self.style_voice_radio.toggled.connect(lambda checked: self.auto_start_mic_chk.setEnabled(checked))
        lay.addWidget(self.auto_start_mic_chk)

        mics = int(self.caps.get("mic_count", 0))
        mic_msg = (
            f"🎙 Detected {mics} microphone input device(s) on this PC."
            if mics > 0
            else "🎙 No active microphone detected right now (Text-Only Mode works great without a mic)."
        )
        self.mic_info_lbl = QLabel(mic_msg)
        self.mic_info_lbl.setStyleSheet("padding:10px 12px;background:rgba(16,42,74,170);border:1px solid rgba(90,195,245,95);border-radius:10px;color:#c9f3ff")
        self.mic_info_lbl.setWordWrap(True)
        lay.addWidget(self.mic_info_lbl)

        priv = QLabel("🔒 Privacy note: Glass Nova never captures your screen or controls your mouse/keyboard without your explicit permission prompt.")
        priv.setObjectName("sub")
        priv.setWordWrap(True)
        lay.addWidget(priv)
        lay.addStretch(1)
        self.pages.addWidget(page)

    def _build_step3_companion(self, current_bot_kind: str):
        page = QFrame()
        page.setObjectName("card")
        lay = QVBoxLayout(page)
        lay.setContentsMargins(20, 18, 20, 18)
        lay.setSpacing(10)

        t = QLabel("Pick Your Desktop Companion")
        t.setObjectName("title")
        lay.addWidget(t)
        s = QLabel("Choose an animated desktop companion to float on your screen (100% local, zero cloud data). You can switch or hide it anytime.")
        s.setObjectName("sub")
        s.setWordWrap(True)
        lay.addWidget(s)

        self._companion_radios: dict[str, QRadioButton] = {}
        selected_key = current_bot_kind if any(k == current_bot_kind for k, _, _ in self.COMPANION_OPTIONS) else "mechanical"
        for key, title, desc in self.COMPANION_OPTIONS:
            rb = QRadioButton(f"{title} — {desc}")
            rb.setChecked(key == selected_key)
            lay.addWidget(rb)
            self._companion_radios[key] = rb

        self.summary_lbl = QLabel("")
        self.summary_lbl.setStyleSheet("padding:10px 12px;background:rgba(20,54,84,170);border:1px solid rgba(94,250,255,100);border-radius:10px;color:#dff8ff;font-size:9.2pt")
        self.summary_lbl.setWordWrap(True)
        lay.addWidget(self.summary_lbl)
        lay.addStretch(1)
        self.pages.addWidget(page)

    def _sync_ai_mode_fields(self):
        self.key_container.setEnabled(self.mode_hybrid_radio.isChecked())

    def _on_test_key(self):
        raw = self.api_key_input.text().strip()
        if not raw:
            self.key_status_lbl.setStyleSheet("color:#fbbf24;font-size:9pt")
            self.key_status_lbl.setText("Paste your Gemini API key above first, or select 100% Offline Local Mode.")
            return
        self.test_key_btn.setEnabled(False)
        self.key_status_lbl.setStyleSheet("color:#a5f1ff;font-size:9pt")
        self.key_status_lbl.setText("Testing Gemini API key…")

        def _worker():
            ok, msg = self._test_key_fn(raw)
            try:
                self._key_test_done.emit(bool(ok), str(msg))
            except RuntimeError:
                pass

        threading.Thread(target=_worker, daemon=True, name="NovaKeyTestThread").start()

    def _on_key_test_finished(self, ok: bool, msg: str):
        self.test_key_btn.setEnabled(True)
        self.key_status_lbl.setStyleSheet("color:#6ee7b7;font-size:9pt" if ok else "color:#fda4af;font-size:9pt")
        self.key_status_lbl.setText(("✓ " if ok else "✕ ") + msg)

    def _update_summary(self):
        ai_txt = "Hybrid (Gemini + Offline)" if self.mode_hybrid_radio.isChecked() else "100% Offline Local Mode"
        voice_txt = "Text-Only Mode" if self.style_text_radio.isChecked() else "Voice + Typed Chat"
        comp_key = self._selected_companion()
        comp_name = next((t for k, t, _ in self.COMPANION_OPTIONS if k == comp_key), comp_key)
        self.summary_lbl.setText(f"Ready to launch:\n• AI Mode: {ai_txt}\n• Style: {voice_txt}\n• Companion: {comp_name}")

    def _selected_companion(self) -> str:
        for key, rb in self._companion_radios.items():
            if rb.isChecked():
                return key
        return "mechanical"

    def _set_step(self, idx: int):
        idx = max(0, min(self.pages.count() - 1, idx))
        self.pages.setCurrentIndex(idx)
        for i, pill in enumerate(self._step_pills):
            pill.setObjectName("pill_active" if i == idx else "pill_idle")
            pill.style().unpolish(pill)
            pill.style().polish(pill)
        self.back_btn.setEnabled(idx > 0)
        if idx == self.pages.count() - 1:
            self._update_summary()
            self.next_btn.setText("✓  Finish & Launch")
        else:
            self.next_btn.setText("Next →")

    def _on_back(self):
        self._set_step(self.pages.currentIndex() - 1)

    def _on_next(self):
        idx = self.pages.currentIndex()
        if idx == 0 and self.mode_hybrid_radio.isChecked():
            raw = self.api_key_input.text().strip()
            if raw:
                ok, msg = validate_gemini_api_key_format(raw)
                if not ok:
                    self.key_status_lbl.setStyleSheet("color:#fda4af;font-size:9pt")
                    self.key_status_lbl.setText(f"✕ {msg}")
                    return
        if idx < self.pages.count() - 1:
            self._set_step(idx + 1)
            return
        comp = self._selected_companion()
        self.result_config = {
            "ai_mode": "hybrid" if self.mode_hybrid_radio.isChecked() else "offline",
            "api_key": self.api_key_input.text().strip() if self.mode_hybrid_radio.isChecked() else "",
            "text_only": self.style_text_radio.isChecked(),
            "auto_start_mic": bool(self.auto_start_mic_chk.isChecked()) and not self.style_text_radio.isChecked(),
            "bot_kind": "mechanical" if comp == "none" else comp,
            "show_companion": comp != "none",
        }
        self.accept()

    def _on_skip(self):
        self.skipped = True
        self.result_config = None
        self.reject()
