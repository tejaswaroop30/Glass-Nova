r"""Floating Global Quick-Ask Spotlight Bar (Alt + Space) for Glass Nova.

Provides a lightweight, always-on-top dark-glass command & prompt bar that
shares Nova's single live backend session, voice controls, and chat transcript.
"""

from __future__ import annotations

import html
import os
import sys
import time

from PySide6.QtCore import QEvent, Qt, QTimer, Signal
from PySide6.QtGui import QCursor, QGuiApplication
from PySide6.QtWidgets import (
    QApplication,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QTextBrowser,
    QVBoxLayout,
    QWidget,
)


SPOTLIGHT_STYLE = """
QFrame#spotlightCard {
    background: rgba(11, 20, 38, 242);
    border: 1.5px solid rgba(92, 204, 255, 175);
    border-radius: 18px;
}
QLineEdit#spotlightInput {
    background: transparent;
    border: none;
    color: #f0f9ff;
    font-size: 12.5pt;
    font-weight: 500;
    padding: 6px 4px;
    selection-background-color: rgba(72, 198, 255, 130);
}
QPushButton#spotIconBtn {
    background: rgba(24, 42, 74, 190);
    border: 1px solid rgba(110, 185, 245, 110);
    border-radius: 10px;
    color: #d9f3ff;
    font-size: 11pt;
    min-width: 36px;
    min-height: 36px;
    padding: 0 6px;
}
QPushButton#spotIconBtn:hover {
    background: rgba(38, 66, 112, 220);
    border-color: rgba(130, 220, 255, 190);
}
QPushButton#spotIconBtn[active="true"] {
    background: rgba(24, 155, 118, 215);
    border: 1px solid #68ffcb;
    color: #ffffff;
}
QPushButton#spotSendBtn {
    background: qlineargradient(x1:0, y1:0, x2:1, y2:0, stop:0 #2ad4ff, stop:1 #6f7bff);
    border: none;
    border-radius: 10px;
    color: #071324;
    font-size: 11pt;
    font-weight: 700;
    min-width: 42px;
    min-height: 36px;
    padding: 0 10px;
}
QPushButton#spotSendBtn:hover {
    background: qlineargradient(x1:0, y1:0, x2:1, y2:0, stop:0 #55e2ff, stop:1 #8792ff);
}
QPushButton#spotLinkBtn {
    background: transparent;
    border: 1px solid rgba(110, 185, 245, 85);
    border-radius: 8px;
    color: #a8dcff;
    font-size: 8.5pt;
    font-weight: 600;
    padding: 3px 9px;
}
QPushButton#spotLinkBtn:hover {
    background: rgba(45, 82, 132, 150);
    border-color: rgba(130, 220, 255, 165);
    color: #ffffff;
}
QPushButton#spotDangerBtn {
    background: transparent;
    border: 1px solid rgba(255, 110, 125, 95);
    border-radius: 8px;
    color: #ffadb8;
    font-size: 8.5pt;
    font-weight: 600;
    padding: 3px 9px;
}
QPushButton#spotDangerBtn:hover {
    background: rgba(195, 42, 60, 185);
    border-color: #ff8090;
    color: #ffffff;
}
QLabel#spotMeta {
    color: #9ec8e6;
    font-size: 8.5pt;
    font-weight: 600;
}
QLabel#spotHint {
    color: rgba(160, 200, 230, 165);
    font-size: 8pt;
    padding: 2px 7px;
    background: rgba(20, 38, 68, 160);
    border: 1px solid rgba(100, 175, 235, 80);
    border-radius: 6px;
}
QTextBrowser#spotReply {
    background: rgba(6, 14, 28, 205);
    border: 1px solid rgba(92, 185, 240, 105);
    border-radius: 12px;
    color: #eaf7ff;
    font-size: 10pt;
    padding: 8px 10px;
}
"""

_STATE_DOT_COLORS = {
    "idle": "#66dcff",
    "listening": "#52ffb8",
    "thinking": "#ffd166",
    "speaking": "#9b8cff",
    "executing": "#4ef2a1",
    "paused": "#8ca6bf",
    "error": "#ff6b7a",
}


class SpotlightBar(QWidget):
    """Floating OS-wide Quick-Ask Spotlight Bar for Glass Nova."""

    submitted = Signal(str)
    mic_toggled = Signal()
    spoken_reply_toggled = Signal()
    point_screen_requested = Signal(str)
    open_chat_requested = Signal()
    exit_requested = Signal()

    def __init__(self, parent=None, shortcut_label: str = "Alt + Space"):
        super().__init__(parent)
        self.setObjectName("NovaSpotlightBar")
        self.setWindowTitle("Glass Nova Quick-Ask")
        self.setWindowFlags(
            Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.Tool
        )
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setMinimumWidth(520)
        self.setMaximumWidth(680)

        self._shown_at = 0.0
        self._shortcut_label = shortcut_label
        self._reply_prompt = ""
        self._reply_prompt_label = "You:"
        self._voice_turn_open = False
        self._reply_chunks: list[str] = []
        self._reply_error = ""
        self._thinking = False
        self._auto_hide_on_deactivate = True
        self._exit_armed = False
        self._exit_reset_timer = QTimer(self)
        self._exit_reset_timer.setSingleShot(True)
        self._exit_reset_timer.timeout.connect(self._reset_exit_confirm)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(10, 10, 10, 10)
        outer.setSpacing(0)

        self.card = QFrame(self)
        self.card.setObjectName("spotlightCard")
        card_lay = QVBoxLayout(self.card)
        card_lay.setContentsMargins(14, 12, 14, 10)
        card_lay.setSpacing(8)

        # Row 1: Orb indicator + prompt input + quick action buttons
        row1 = QHBoxLayout()
        row1.setContentsMargins(0, 0, 0, 0)
        row1.setSpacing(8)

        self.orb_dot = QLabel("✦", self.card)
        self.orb_dot.setStyleSheet("color:#66dcff;font-size:15pt;font-weight:700;padding:0 2px;")
        row1.addWidget(self.orb_dot)

        self.input = QLineEdit(self.card)
        self.input.setObjectName("spotlightInput")
        self.input.setPlaceholderText("Ask Glass Nova anything…  (Enter to send, Esc to close)")
        self.input.returnPressed.connect(self._submit)
        row1.addWidget(self.input, 1)

        self.mic_btn = QPushButton("🎙", self.card)
        self.mic_btn.setObjectName("spotIconBtn")
        self.mic_btn.setProperty("active", False)
        self.mic_btn.setToolTip("Toggle Nova voice microphone")
        self.mic_btn.clicked.connect(self.mic_toggled.emit)
        row1.addWidget(self.mic_btn)

        self.spoken_btn = QPushButton("🔊", self.card)
        self.spoken_btn.setObjectName("spotIconBtn")
        self.spoken_btn.setProperty("active", True)
        self.spoken_btn.setToolTip("Spoken replies are ON (click to mute)")
        self.spoken_btn.clicked.connect(self.spoken_reply_toggled.emit)
        row1.addWidget(self.spoken_btn)

        self.point_btn = QPushButton("🎯", self.card)
        self.point_btn.setObjectName("spotIconBtn")
        self.point_btn.setToolTip("Point at Screen — drag a box and ask Nova about it")
        self.point_btn.clicked.connect(self._trigger_point_screen)
        row1.addWidget(self.point_btn)

        self.send_btn = QPushButton("↵", self.card)
        self.send_btn.setObjectName("spotSendBtn")
        self.send_btn.setToolTip("Send message to Glass Nova")
        self.send_btn.clicked.connect(self._submit)
        row1.addWidget(self.send_btn)

        card_lay.addLayout(row1)

        # Row 2: Live status strip + Open in Chat
        row2 = QHBoxLayout()
        row2.setContentsMargins(2, 0, 2, 0)
        row2.setSpacing(8)

        self.status_lbl = QLabel("⚡ Hybrid • Local   •   Ready", self.card)
        self.status_lbl.setObjectName("spotMeta")
        row2.addWidget(self.status_lbl, 1)

        self.shortcut_lbl = QLabel(self._shortcut_label, self.card)
        self.shortcut_lbl.setObjectName("spotHint")
        row2.addWidget(self.shortcut_lbl)

        self.clear_btn = QPushButton("Clear", self.card)
        self.clear_btn.setObjectName("spotLinkBtn")
        self.clear_btn.setVisible(False)
        self.clear_btn.clicked.connect(self.clear_reply)
        row2.addWidget(self.clear_btn)

        self.open_chat_btn = QPushButton("Open in Chat ↗", self.card)
        self.open_chat_btn.setObjectName("spotLinkBtn")
        self.open_chat_btn.clicked.connect(self._open_in_chat)
        row2.addWidget(self.open_chat_btn)

        self.exit_btn = QPushButton("⏻ Exit", self.card)
        self.exit_btn.setObjectName("spotDangerBtn")
        self.exit_btn.setToolTip("Exit Glass Nova completely")
        self.exit_btn.clicked.connect(self._request_exit)
        row2.addWidget(self.exit_btn)

        card_lay.addLayout(row2)

        # Row 3: Collapsible live reply preview
        self.reply_box = QTextBrowser(self.card)
        self.reply_box.setObjectName("spotReply")
        self.reply_box.setOpenExternalLinks(False)
        self.reply_box.setMinimumHeight(76)
        self.reply_box.setMaximumHeight(230)
        self.reply_box.setVisible(False)
        card_lay.addWidget(self.reply_box)

        outer.addWidget(self.card)
        self.setStyleSheet(SPOTLIGHT_STYLE)
        self.resize(620, 102)

    def _submit(self):
        text = self.input.text().strip()
        if not text:
            return
        self.input.clear()
        self.begin_prompt(text)
        self.submitted.emit(text)

    def _trigger_point_screen(self):
        q = self.input.text().strip()
        self.input.clear()
        self.hide()
        self.point_screen_requested.emit(q)

    def _open_in_chat(self):
        self.hide()
        self.open_chat_requested.emit()

    def _reset_exit_confirm(self):
        self._exit_armed = False
        self._exit_reset_timer.stop()
        self.exit_btn.setText("⏻ Exit")

    def _request_exit(self):
        if not self._exit_armed:
            self._exit_armed = True
            self.exit_btn.setText("Confirm Exit?")
            self._exit_reset_timer.start(3000)
            return
        self._reset_exit_confirm()
        self.hide()
        self.exit_requested.emit()

    def set_shortcut_label(self, label: str):
        self._shortcut_label = str(label or "Alt + Space")
        self.shortcut_lbl.setText(self._shortcut_label)

    def set_status(
        self,
        ai_mode: str = "hybrid",
        ai_provider: str = "Local",
        mic_on: bool = False,
        assistant_state: str = "idle",
        shortcut_label: str | None = None,
        spoken_on: bool | None = None,
    ):
        mode_lbl = (ai_mode or "hybrid").strip().capitalize()
        prov_lbl = (ai_provider or "Local").strip() or "Local"
        state_key = (assistant_state or "idle").strip().lower()
        state_map = {
            "idle": "Ready",
            "listening": "Listening…",
            "thinking": "Thinking…",
            "speaking": "Speaking…",
            "executing": "Running action…",
            "paused": "Paused",
            "error": "Error",
        }
        state_txt = state_map.get(state_key, "Ready")
        mic_txt = "Mic ON" if mic_on else "Mic OFF"
        self.status_lbl.setText(f"⚡ {mode_lbl} • {prov_lbl}   •   {mic_txt}   •   {state_txt}")

        dot_col = _STATE_DOT_COLORS.get(state_key, _STATE_DOT_COLORS["idle"])
        self.orb_dot.setStyleSheet(f"color:{dot_col};font-size:15pt;font-weight:700;padding:0 2px;")

        self.mic_btn.setProperty("active", bool(mic_on))
        self.mic_btn.style().unpolish(self.mic_btn)
        self.mic_btn.style().polish(self.mic_btn)
        self.mic_btn.setToolTip(
            "Voice microphone is ON (click to stop)"
            if mic_on
            else "Voice microphone is OFF (click to start)"
        )
        if spoken_on is not None:
            on = bool(spoken_on)
            self.spoken_btn.setText("🔊" if on else "🔇")
            self.spoken_btn.setProperty("active", on)
            self.spoken_btn.style().unpolish(self.spoken_btn)
            self.spoken_btn.style().polish(self.spoken_btn)
            self.spoken_btn.setToolTip(
                "Spoken replies are ON (click to mute)"
                if on
                else "Spoken replies are OFF (click to turn on)"
            )
        if shortcut_label:
            self.set_shortcut_label(shortcut_label)

    def begin_prompt(self, prompt_text: str):
        self._reply_prompt = str(prompt_text or "").strip()
        self._reply_prompt_label = "You:"
        self._voice_turn_open = False
        self._reply_chunks = []
        self._reply_error = ""
        self._thinking = True
        self._render_reply()
        self._expand_reply_panel(True)

    def append_voice_prompt_chunk(self, text: str):
        chunk = str(text or "")
        if not chunk:
            return
        if not self._voice_turn_open:
            self._reply_prompt = chunk.lstrip()
            self._reply_prompt_label = "You (voice):"
            self._voice_turn_open = True
            self._reply_chunks = []
            self._reply_error = ""
            self._thinking = True
        else:
            self._reply_prompt += chunk
        self._render_reply()
        if self.isVisible():
            self._expand_reply_panel(True)

    def append_reply_chunk(self, text: str):
        chunk = str(text or "")
        if not chunk:
            return
        self._voice_turn_open = False
        self._thinking = False
        self._reply_error = ""
        self._reply_chunks.append(chunk)
        self._render_reply()
        if self.isVisible():
            self._expand_reply_panel(True)

    def finish_reply(self):
        self._voice_turn_open = False
        if self._thinking:
            self._thinking = False
            self._render_reply()

    def show_error(self, text: str):
        self._voice_turn_open = False
        self._thinking = False
        self._reply_error = str(text or "Something went wrong.")
        self._render_reply()
        if self.isVisible():
            self._expand_reply_panel(True)

    def clear_reply(self):
        self._reply_prompt = ""
        self._reply_prompt_label = "You:"
        self._voice_turn_open = False
        self._reply_chunks = []
        self._reply_error = ""
        self._thinking = False
        self.reply_box.clear()
        self._expand_reply_panel(False)

    def _expand_reply_panel(self, visible: bool):
        self.reply_box.setVisible(visible)
        self.clear_btn.setVisible(visible)
        self.adjustSize()
        target_w = max(560, min(640, self.width()))
        target_h = max(102, self.sizeHint().height())
        self.resize(target_w, target_h)

    def _render_reply(self):
        parts: list[str] = []
        if self._reply_prompt:
            parts.append(
                f'<p style="margin:0 0 6px 0;color:#9fd8ff;"><b>{html.escape(self._reply_prompt_label)}</b> '
                f'{html.escape(self._reply_prompt)}</p>'
            )
        body = "".join(self._reply_chunks).strip()
        if body:
            safe_body = html.escape(body).replace("\n", "<br>")
            parts.append(f'<p style="margin:0;color:#f1f9ff;"><b>Glass Nova:</b> {safe_body}</p>')
        elif self._thinking:
            parts.append('<p style="margin:0;color:#b8d7ee;"><i>Glass Nova is thinking…</i></p>')
        if self._reply_error:
            safe_err = html.escape(self._reply_error).replace("\n", "<br>")
            parts.append(f'<p style="margin:6px 0 0 0;color:#ff9aa8;">{safe_err}</p>')
        self.reply_box.setHtml("".join(parts))
        bar = self.reply_box.verticalScrollBar()
        bar.setValue(bar.maximum())

    def position_on_active_screen(self):
        screen = QGuiApplication.screenAt(QCursor.pos()) or QGuiApplication.primaryScreen()
        if screen is None:
            return
        geo = screen.availableGeometry()
        w = min(640, max(520, geo.width() - 48))
        h = max(102, self.sizeHint().height())
        self.resize(w, h)
        x = geo.x() + (geo.width() - w) // 2
        y = geo.y() + max(48, int(geo.height() * 0.17))
        self.move(x, y)

    def show_spotlight(self):
        self._reset_exit_confirm()
        if self._reply_chunks or self._reply_error or self._thinking:
            self._expand_reply_panel(True)
        self.position_on_active_screen()
        self._shown_at = time.monotonic()
        self.show()
        self.raise_()
        if sys.platform == "win32" and os.environ.get("QT_QPA_PLATFORM", "").strip().lower() != "offscreen":
            try:
                import ctypes
                ctypes.windll.user32.SetForegroundWindow(int(self.winId()))
            except Exception:
                pass
        self.activateWindow()
        self.input.setFocus(Qt.ActiveWindowFocusReason)
        self.input.selectAll()

    def toggle_spotlight(self):
        if self.isVisible():
            self.hide()
        else:
            self.show_spotlight()

    def keyPressEvent(self, event):
        if event.key() == Qt.Key_Escape:
            self.hide()
            event.accept()
            return
        super().keyPressEvent(event)

    def changeEvent(self, event):
        if (
            event.type() == QEvent.ActivationChange
            and self._auto_hide_on_deactivate
            and self.isVisible()
            and not self.isActiveWindow()
            and (time.monotonic() - self._shown_at) > 0.18
            and QApplication.activeModalWidget() is None
        ):
            self.hide()
        super().changeEvent(event)
