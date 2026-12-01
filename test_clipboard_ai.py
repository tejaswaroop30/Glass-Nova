"""Automated tests for Glass Nova's Smart Clipboard AI (Ctrl + Shift + C)."""

from __future__ import annotations

import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtGui import QColor, QImage
from PySide6.QtWidgets import QApplication

from nova_clipboard_ai import build_clipboard_prompt, prepare_clipboard_text


def _get_app():
    return QApplication.instance() or QApplication([])


class ClipboardAiHelperTests(unittest.TestCase):
    def test_empty_redaction_and_prompt_building(self):
        # Empty clipboard
        empty = prepare_clipboard_text("   \n  ")
        self.assertFalse(empty.ok)
        self.assertIn("empty", empty.error.lower())

        # Secret redaction
        raw = "Please check AIzaSyABCDEF1234567890abcdefghij123456 and sk-1234567890abcdefghijklmnop"
        prep = prepare_clipboard_text(raw)
        self.assertTrue(prep.ok)
        self.assertTrue(prep.redacted)
        self.assertNotIn("AIzaSyABCDEF", prep.text)
        self.assertNotIn("sk-1234567890", prep.text)
        self.assertIn("[REDACTED_SECRET]", prep.text)

        # Preset action prompt
        disp, backend = build_clipboard_prompt("summarize", "Glass Nova is a Windows AI assistant.")
        self.assertIn("Summarize", disp)
        self.assertIn("Glass Nova is a Windows AI assistant.", backend)

        # Custom instruction prompt
        disp_c, backend_c = build_clipboard_prompt("custom", "Hello friend", "Translate to French")
        self.assertIn("Translate to French", disp_c)
        self.assertIn("Hello friend", backend_c)


class NovaSmartClipboardUiTests(unittest.TestCase):
    def setUp(self):
        self.app = _get_app()

    def test_smart_clipboard_flow_copy_reply_and_hotkey_fallback(self):
        import ui

        with tempfile.TemporaryDirectory() as tmp:
            hist_path = Path(tmp) / "chat_history.json"
            orig_register = ui.Nova._register_win32_global_hotkeys
            with patch("nova_chat_history.get_chat_history_path", return_value=hist_path), \
                 patch.object(ui.Nova, "_auto_start_backend", lambda self: None), \
                 patch.object(ui.Nova, "_register_win32_global_hotkeys", lambda self: None), \
                 patch.object(ui.Nova, "_maybe_show_first_run_onboarding", lambda self: None), \
                 patch.object(ui.Nova, "_maybe_auto_start_mic", lambda self: None):
                win = ui.Nova()
                try:
                    sent = []
                    win.ensure_backend = lambda: True
                    win.send_cmd = lambda **kw: sent.append(kw)

                    # Put text in clipboard and trigger Smart Clipboard AI
                    QApplication.clipboard().setText("Dear team, pls send the report asap thx")
                    win.open_smart_clipboard_ai()
                    self.assertTrue(win.spotlight.isVisible())
                    self.assertFalse(win.spotlight.clipboard_bar.isHidden())
                    self.assertIn("Dear team", win.spotlight.clip_preview_lbl.text())

                    # Click Fix Grammar action pill
                    win.spotlight.clip_action_btns["fix_grammar"].click()
                    self.assertTrue(win.spotlight.clipboard_bar.isHidden())
                    self.assertEqual(sent[-1]["cmd"], "text")
                    self.assertIn("Dear team, pls send the report asap thx", sent[-1]["text"])

                    # Stream reply back and click 1-click Copy Reply button
                    win._on_event({"t": "model", "text": "Dear team, please send the report as soon as possible. Thank you."})
                    win._on_event({"t": "turn_end"})
                    self.assertFalse(win.spotlight.copy_reply_btn.isHidden())
                    win.spotlight.copy_reply_btn.click()
                    self.assertEqual(
                        QApplication.clipboard().text(),
                        "Dear team, please send the report as soon as possible. Thank you.",
                    )

                    # Test custom instruction while clipboard is loaded
                    QApplication.clipboard().setText("Good morning everyone")
                    win.open_smart_clipboard_ai()
                    win.spotlight.input.setText("Translate to Spanish")
                    win.spotlight.send_btn.click()
                    self.assertIn("Translate to Spanish", sent[-1]["text"])
                    self.assertIn("Good morning everyone", sent[-1]["text"])

                    # Fix #2: Opening normal Alt+Space Spotlight clears stale clipboard bar
                    QApplication.clipboard().setText("Stale text")
                    win.open_smart_clipboard_ai()
                    self.assertFalse(win.spotlight.clipboard_bar.isHidden())
                    win.spotlight.hide()
                    win.toggle_spotlight()
                    self.assertTrue(win.spotlight.clipboard_bar.isHidden())

                    # Fix #3: Copied screenshot / QImage on clipboard routes to text_with_image (Gemini Vision)
                    img = QImage(40, 30, QImage.Format_RGB32)
                    img.fill(QColor(30, 140, 220))
                    QApplication.clipboard().clear()
                    QApplication.clipboard().setImage(img)
                    win.open_smart_clipboard_ai()
                    self.assertFalse(win.spotlight.clipboard_bar.isHidden())
                    self.assertIn("40×30", win.spotlight.clip_preview_lbl.text())
                    win.spotlight.clip_action_btns["explain"].click()
                    self.assertEqual(sent[-1]["cmd"], "text_with_image")
                    self.assertTrue(len(sent[-1]["image_b64"]) > 20)

                    # Fix #1: Win32 hotkey ID 9004 uses Alt+Shift+C (0x4005), falls back to Ctrl+Alt+C (0x4003)
                    if sys.platform == "win32":
                        fake_user32 = MagicMock()
                        calls = []

                        def _fake_reg(hwnd, hk_id, mods, vk):
                            calls.append((hk_id, mods, vk))
                            if hk_id == 9004 and mods == 0x4005:
                                return 0
                            return 1

                        fake_user32.RegisterHotKey.side_effect = _fake_reg
                        win._global_hotkeys_registered = False
                        with patch("ctypes.windll.user32", fake_user32):
                            orig_register(win)
                        self.assertEqual(win._clipboard_hotkey_label, "Ctrl + Alt + C")
                        self.assertFalse(win._clipboard_shortcut.isEnabled())
                        self.assertIn((9004, 0x4005, 0x43), calls)
                        self.assertIn((9004, 0x4003, 0x43), calls)
                finally:
                    win._force_quit = True
                    win.lifecycle.shutdown_all()
                    win.close()
                    win.deleteLater()
                    self.app.processEvents()


if __name__ == "__main__":
    unittest.main()
