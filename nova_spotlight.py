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
QFrame#spotClipBar {
    background: rgba(16, 36, 68, 210);
    border: 1px solid rgba(98, 208, 255, 130);
    border-radius: 12px;
}
QPushButton#spotClipActionBtn {
    background: rgba(28, 56, 102, 210);
    border: 1px solid rgba(108, 204, 255, 130);
    border-radius: 9px;
    color: #dff5ff;
    font-size: 8.8pt;
    font-weight: 600;
    padding: 4px 10px;
}
QPushButton#spotClipActionBtn:hover {
    background: rgba(45, 92, 158, 235);
    border-color: #6ce8ff;
    color: #ffffff;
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
    clipboard_load_requested = Signal()
    clipboard_action_requested = Signal(str, str, str)
    clipboard_image_requested = Signal(str, str)
    open_chat_requested = Signal()
    exit_requested = Signal()
    context_action_requested = Signal(str, str, str)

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
        self._clipboard_text = ""
        self._clipboard_image_b64 = ""
        self._copy_reset_timer = QTimer(self)
        self._copy_reset_timer.setSingleShot(True)
        self._copy_reset_timer.timeout.connect(self._reset_copy_btn)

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

        self.clip_btn = QPushButton("📋", self.card)
        self.clip_btn.setObjectName("spotIconBtn")
        self.clip_btn.setToolTip("Smart Clipboard AI (Alt + Shift + C) — Analyze copied text or screenshots")
        self.clip_btn.clicked.connect(self.clipboard_load_requested.emit)
        row1.addWidget(self.clip_btn)

        self.send_btn = QPushButton("↵", self.card)
        self.send_btn.setObjectName("spotSendBtn")
        self.send_btn.setToolTip("Send message to Glass Nova")
        self.send_btn.clicked.connect(self._submit)
        row1.addWidget(self.send_btn)

        card_lay.addLayout(row1)

        # Row 1.5: App-Aware Context Quick-Action Pills (auto-adapts to active Windows app)
        self.context_bar = QFrame(self.card)
        self.context_bar.setObjectName("spotClipBar")
        ctx_lay = QHBoxLayout(self.context_bar)
        ctx_lay.setContentsMargins(8, 5, 8, 5)
        ctx_lay.setSpacing(6)
        self.ctx_app_lbl = QLabel("🎯 Desktop", self.context_bar)
        self.ctx_app_lbl.setObjectName("spotMeta")
        ctx_lay.addWidget(self.ctx_app_lbl)
        self._ctx_btn_layout = QHBoxLayout()
        self._ctx_btn_layout.setContentsMargins(0, 0, 0, 0)
        self._ctx_btn_layout.setSpacing(5)
        ctx_lay.addLayout(self._ctx_btn_layout, 1)
        self._ctx_buttons: list[QPushButton] = []
        self._active_window_title = ""
        card_lay.addWidget(self.context_bar)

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

        self.copy_reply_btn = QPushButton("📋 Copy", self.card)
        self.copy_reply_btn.setObjectName("spotLinkBtn")
        self.copy_reply_btn.setToolTip("Copy Glass Nova's reply to your clipboard")
        self.copy_reply_btn.setVisible(False)
        self.copy_reply_btn.clicked.connect(self.copy_latest_reply)
        row2.addWidget(self.copy_reply_btn)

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

        # Row 2.5: Collapsible Smart Clipboard AI bar (hidden unless triggered via Ctrl+Shift+C or 📋)
        self.clipboard_bar = QFrame(self.card)
        self.clipboard_bar.setObjectName("spotClipBar")
        cb_lay = QVBoxLayout(self.clipboard_bar)
        cb_lay.setContentsMargins(10, 7, 10, 8)
        cb_lay.setSpacing(6)

        cb_top = QHBoxLayout()
        cb_top.setContentsMargins(0, 0, 0, 0)
        cb_top.setSpacing(6)
        self.clip_preview_lbl = QLabel("", self.clipboard_bar)
        self.clip_preview_lbl.setStyleSheet("color:#b8e6ff;font-size:8.6pt;font-weight:600;")
        cb_top.addWidget(self.clip_preview_lbl, 1)
        self.clip_clear_btn = QPushButton("✕", self.clipboard_bar)
        self.clip_clear_btn.setObjectName("spotLinkBtn")
        self.clip_clear_btn.setToolTip("Dismiss copied text")
        self.clip_clear_btn.clicked.connect(self.clear_clipboard_context)
        cb_top.addWidget(self.clip_clear_btn)
        cb_lay.addLayout(cb_top)

        cb_btns = QHBoxLayout()
        cb_btns.setContentsMargins(0, 0, 0, 0)
        cb_btns.setSpacing(6)
        self.clip_action_btns: dict[str, QPushButton] = {}
        for act_key, act_label in (
            ("summarize", "✨ Summarize"),
            ("fix_grammar", "✍ Fix Grammar"),
            ("explain", "💡 Explain"),
            ("reply", "💬 Draft Reply"),
        ):
            btn = QPushButton(act_label, self.clipboard_bar)
            btn.setObjectName("spotClipActionBtn")
            btn.clicked.connect(lambda _=False, k=act_key: self._run_clipboard_action(k))
            cb_btns.addWidget(btn)
            self.clip_action_btns[act_key] = btn
        cb_btns.addStretch(1)
        cb_lay.addLayout(cb_btns)
        self.clipboard_bar.setVisible(False)
        card_lay.addWidget(self.clipboard_bar)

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
        if self._clipboard_image_b64:
            img_b64 = self._clipboard_image_b64
            self.clear_clipboard_context()
            self.begin_prompt(f"[🖼 Clipboard Image] {text}")
            self.clipboard_image_requested.emit(img_b64, text)
            return
        if self._clipboard_text:
            clip = self._clipboard_text
            self.clear_clipboard_context()
            self.begin_prompt(f"[📋 {text}]")
            self.clipboard_action_requested.emit("custom", clip, text)
            return
        self.begin_prompt(text)
        self.submitted.emit(text)

    def set_clipboard_context(self, sanitized_text: str, preview: str, char_count: int, redacted: bool = False):
        self._clipboard_image_b64 = ""
        self._clipboard_text = str(sanitized_text or "")
        if not self._clipboard_text:
            self.clear_clipboard_context()
            return
        note = " • secret redacted" if redacted else ""
        self.clip_preview_lbl.setText(f'📋 Copied ({char_count} chars{note}): "{preview}"')
        for k, btn in self.clip_action_btns.items():
            btn.setVisible(True)
        self.clipboard_bar.setVisible(True)
        self.input.setPlaceholderText("Pick an action below — or type your own instruction for the copied text…")
        self._sync_height()

    def set_clipboard_image_context(self, image_b64: str, width: int, height: int):
        self._clipboard_text = ""
        self._clipboard_image_b64 = str(image_b64 or "")
        if not self._clipboard_image_b64:
            self.clear_clipboard_context()
            return
        self.clip_preview_lbl.setText(f"🖼 Copied Screenshot / Image ({width}×{height}) — ready for Gemini Vision")
        for k, btn in self.clip_action_btns.items():
            btn.setVisible(k in ("explain", "summarize"))
        self.clipboard_bar.setVisible(True)
        self.input.setPlaceholderText("Ask anything about this copied image — or click Explain / Summarize…")
        self._sync_height()

    def clear_clipboard_context(self):
        self._clipboard_text = ""
        self._clipboard_image_b64 = ""
        self.clipboard_bar.setVisible(False)
        self.clip_preview_lbl.setText("")
        for btn in self.clip_action_btns.values():
            btn.setVisible(True)
        self.input.setPlaceholderText("Ask Glass Nova anything…  (Enter to send, Esc to close)")
        self._sync_height()

    def _run_clipboard_action(self, action_key: str):
        if self._clipboard_image_b64:
            img_b64 = self._clipboard_image_b64
            custom = self.input.text().strip()
            self.input.clear()
            self.clear_clipboard_context()
            prompt = custom or (
                "Summarize the key points shown in this image."
                if action_key == "summarize"
                else "Describe and explain what is shown in this image."
            )
            self.begin_prompt(f"[🖼 Clipboard Image] {prompt}")
            self.clipboard_image_requested.emit(img_b64, prompt)
            return
        clip = self._clipboard_text
        if not clip:
            return
        custom = self.input.text().strip()
        self.input.clear()
        self.clear_clipboard_context()
        label_map = {
            "summarize": "✨ Summarize",
            "fix_grammar": "✍ Fix Grammar",
            "explain": "💡 Explain",
            "reply": "💬 Draft Reply",
        }
        self.begin_prompt(f"[📋 {custom or label_map.get(action_key, action_key)}]")
        self.clipboard_action_requested.emit(action_key, clip, custom)

    def _reset_copy_btn(self):
        self._copy_reset_timer.stop()
        self.copy_reply_btn.setText("📋 Copy")

    def copy_latest_reply(self) -> bool:
        body = "".join(self._reply_chunks).strip()
        if not body:
            return False
        cb = QApplication.clipboard()
        if cb is not None:
            cb.setText(body)
        self.copy_reply_btn.setText("✓ Copied!")
        self._copy_reset_timer.start(1800)
        return True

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

    def apply_theme(self, theme_key: str = "cyan"):
        try:
            from ui_theme import get_theme
            t = get_theme(theme_key)
        except Exception:
            return
        r, g, b = t["acc_rgb"]
        self._is_light_theme = bool(t["light"])
        if t["light"]:
            card_bg = "rgba(250, 253, 255, 246)"
            reply_bg = "rgba(241, 246, 252, 240)"
            icon_bg = "rgba(226, 238, 250, 235)"
            txt = "#0f172a"
            muted = "#475569"
            clip_bg = "rgba(232, 243, 254, 240)"
            clip_txt = "#0369a1"
        else:
            rt = t["root_top"]
            card_bg = f"rgba({rt[0]}, {rt[1]}, {rt[2]}, 242)"
            rb = t["root_bot"]
            reply_bg = f"rgba({rb[0]}, {rb[1]}, {rb[2]}, 220)"
            icon_bg = f"rgba({min(255, rt[0]+14)}, {min(255, rt[1]+20)}, {min(255, rt[2]+30)}, 205)"
            txt = t["text"]
            muted = t["muted"]
            clip_bg = f"rgba({min(255, rt[0]+8)}, {min(255, rt[1]+14)}, {min(255, rt[2]+24)}, 220)"
            clip_txt = "#b8e6ff"
        if hasattr(self, "clip_preview_lbl") and self.clip_preview_lbl is not None:
            self.clip_preview_lbl.setStyleSheet(f"color:{clip_txt};font-size:8.6pt;font-weight:600;")
        css = f"""
QFrame#spotlightCard {{
    background: {card_bg};
    border: 1.5px solid {t['acc']};
    border-radius: 18px;
}}
QLineEdit#spotlightInput {{
    background: transparent;
    border: none;
    color: {txt};
    font-size: 12.5pt;
    font-weight: 500;
    padding: 6px 4px;
    selection-background-color: rgba({r}, {g}, {b}, 130);
}}
QPushButton#spotIconBtn {{
    background: {icon_bg};
    border: 1px solid rgba({r}, {g}, {b}, 125);
    border-radius: 10px;
    color: {txt};
    font-size: 11pt;
    min-width: 36px;
    min-height: 36px;
    padding: 0 6px;
}}
QPushButton#spotIconBtn:hover {{
    border: 1.5px solid {t['acc']};
    background: rgba({r}, {g}, {b}, 65);
}}
QPushButton#spotIconBtn[active="true"] {{
    background: rgba(24, 155, 118, 220);
    border: 1px solid #68ffcb;
    color: #ffffff;
}}
QPushButton#spotSendBtn {{
    background: {t['primary_bg']};
    border: none;
    border-radius: 10px;
    color: {t['primary_txt']};
    font-size: 11pt;
    font-weight: 700;
    min-width: 42px;
    min-height: 36px;
    padding: 0 10px;
}}
QPushButton#spotSendBtn:hover {{
    background: {t['primary_hover']};
}}
QPushButton#spotLinkBtn {{
    background: transparent;
    border: 1px solid rgba({r}, {g}, {b}, 105);
    border-radius: 8px;
    color: {txt};
    font-size: 8.5pt;
    font-weight: 600;
    padding: 3px 9px;
}}
QPushButton#spotLinkBtn:hover {{
    background: rgba({r}, {g}, {b}, 55);
    border-color: {t['acc']};
}}
QPushButton#spotDangerBtn {{
    background: transparent;
    border: 1px solid rgba(255, 110, 125, 115);
    border-radius: 8px;
    color: #fb7185;
    font-size: 8.5pt;
    font-weight: 600;
    padding: 3px 9px;
}}
QPushButton#spotDangerBtn:hover {{
    background: rgba(195, 42, 60, 195);
    border-color: #ff8090;
    color: #ffffff;
}}
QLabel#spotMeta {{
    color: {muted};
    font-size: 8.5pt;
    font-weight: 600;
}}
QLabel#spotHint {{
    color: {muted};
    font-size: 8pt;
    padding: 2px 7px;
    background: {icon_bg};
    border: 1px solid rgba({r}, {g}, {b}, 95);
    border-radius: 6px;
}}
QTextBrowser#spotReply {{
    background: {reply_bg};
    border: 1px solid rgba({r}, {g}, {b}, 115);
    border-radius: 12px;
    color: {txt};
    font-size: 10pt;
    padding: 8px 10px;
}}
QFrame#spotClipBar {{
    background: {clip_bg};
    border: 1px solid rgba({r}, {g}, {b}, 135);
    border-radius: 12px;
}}
QPushButton#spotClipActionBtn {{
    background: {icon_bg};
    border: 1px solid rgba({r}, {g}, {b}, 130);
    border-radius: 9px;
    color: {txt};
    font-size: 8.8pt;
    font-weight: 600;
    padding: 4px 10px;
}}
QPushButton#spotClipActionBtn:hover {{
    background: rgba({r}, {g}, {b}, 70);
    border-color: {t['acc']};
}}
"""
        self.setStyleSheet(css)
        if getattr(self, "_reply_chunks", None) or getattr(self, "_reply_error", "") or getattr(self, "_thinking", False):
            self._render_reply()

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

    def show_reply(self, text: str):
        self._voice_turn_open = False
        self._thinking = False
        self._reply_error = ""
        self._reply_chunks = [str(text or "")]
        self._render_reply()
        if self.isVisible():
            self._expand_reply_panel(True)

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
        self._reset_copy_btn()
        self.copy_reply_btn.setVisible(False)
        self.reply_box.clear()
        self._expand_reply_panel(False)

    def _sync_height(self):
        self.adjustSize()
        target_w = max(560, min(650, self.width()))
        target_h = max(102, self.sizeHint().height())
        self.resize(target_w, target_h)

    def _expand_reply_panel(self, visible: bool):
        self.reply_box.setVisible(visible)
        self.clear_btn.setVisible(visible)
        self.copy_reply_btn.setVisible(visible and bool("".join(self._reply_chunks).strip()))
        self._sync_height()

    def _render_reply(self):
        parts: list[str] = []
        is_light = bool(getattr(self, "_is_light_theme", False))
        c_prompt = "#0369a1" if is_light else "#9fd8ff"
        c_body = "#0f172a" if is_light else "#f1f9ff"
        c_think = "#475569" if is_light else "#b8d7ee"
        c_err = "#be123c" if is_light else "#ff9aa8"
        if self._reply_prompt:
            parts.append(
                f'<p style="margin:0 0 6px 0;color:{c_prompt};"><b>{html.escape(self._reply_prompt_label)}</b> '
                f'{html.escape(self._reply_prompt)}</p>'
            )
        body = "".join(self._reply_chunks).strip()
        if body:
            safe_body = html.escape(body).replace("\n", "<br>")
            parts.append(f'<p style="margin:0;color:{c_body};"><b>Glass Nova:</b> {safe_body}</p>')
        elif self._thinking:
            parts.append(f'<p style="margin:0;color:{c_think};"><i>Glass Nova is thinking…</i></p>')
        if self._reply_error:
            safe_err = html.escape(self._reply_error).replace("\n", "<br>")
            parts.append(f'<p style="margin:6px 0 0 0;color:{c_err};">{safe_err}</p>')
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

    def set_app_context(self, ctx):
        """Update the App-Aware Quick-Action pills for the user's currently active Windows app."""
        self._active_window_title = str(getattr(ctx, "window_title", "") or "")
        label = str(getattr(ctx, "label", "Desktop") or "Desktop")
        self.ctx_app_lbl.setText(f"🎯 {label}")
        while self._ctx_buttons:
            old = self._ctx_buttons.pop()
            self._ctx_btn_layout.removeWidget(old)
            old.deleteLater()
        for act in getattr(ctx, "actions", ()):
            btn = QPushButton(act.label, self.context_bar)
            btn.setObjectName("spotClipActionBtn")
            btn.clicked.connect(
                lambda _=False, k=act.kind, p=act.payload, wt=self._active_window_title: self.context_action_requested.emit(k, p, wt)
            )
            self._ctx_btn_layout.addWidget(btn)
            self._ctx_buttons.append(btn)
        self.adjustSize()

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
