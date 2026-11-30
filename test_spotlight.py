"""Automated tests for Glass Nova's Global Quick-Ask Spotlight Bar (Alt + Space)."""

from __future__ import annotations

import os
import sys
import unittest
from unittest.mock import MagicMock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import Qt
from PySide6.QtGui import QKeyEvent
from PySide6.QtWidgets import QApplication

from nova_spotlight import SpotlightBar


def _get_app():
    return QApplication.instance() or QApplication([])


class SpotlightBarWidgetTests(unittest.TestCase):
    def setUp(self):
        self.app = _get_app()

    def test_submit_streams_reply_clears_and_escapes_html(self):
        bar = SpotlightBar()
        received = []
        bar.submitted.connect(received.append)

        bar.show_spotlight()
        self.assertTrue(bar.isVisible())
        self.assertFalse(bar.reply_box.isVisible())

        bar.input.setText("What is 2 < 3?")
        bar.send_btn.click()

        self.assertEqual(received, ["What is 2 < 3?"])
        self.assertEqual(bar.input.text(), "")
        self.assertTrue(bar.reply_box.isVisible())
        self.assertTrue(bar.clear_btn.isVisible())
        self.assertIn("thinking", bar.reply_box.toPlainText().lower())

        bar.append_reply_chunk("Yes, ")
        bar.append_reply_chunk("2 < 3 is true.")
        bar.finish_reply()

        plain = bar.reply_box.toPlainText()
        self.assertIn("What is 2 < 3?", plain)
        self.assertIn("Yes, 2 < 3 is true.", plain)

        bar.clear_reply()
        self.assertFalse(bar.reply_box.isVisible())
        self.assertFalse(bar.clear_btn.isVisible())

        # Esc closes spotlight
        esc = QKeyEvent(QKeyEvent.KeyPress, Qt.Key_Escape, Qt.NoModifier)
        bar.keyPressEvent(esc)
        self.assertFalse(bar.isVisible())
        bar.close()

    def test_point_screen_and_open_chat_signals(self):
        bar = SpotlightBar()
        point_qs = []
        chat_opens = []
        mic_clicks = []
        spoken_clicks = []
        exit_clicks = []
        bar.point_screen_requested.connect(point_qs.append)
        bar.open_chat_requested.connect(lambda: chat_opens.append(True))
        bar.mic_toggled.connect(lambda: mic_clicks.append(True))
        bar.spoken_reply_toggled.connect(lambda: spoken_clicks.append(True))
        bar.exit_requested.connect(lambda: exit_clicks.append(True))

        bar.show_spotlight()
        bar.mic_btn.click()
        bar.spoken_btn.click()
        self.assertEqual(len(mic_clicks), 1)
        self.assertEqual(len(spoken_clicks), 1)

        bar.input.setText("Explain this chart")
        bar.point_btn.click()
        self.assertFalse(bar.isVisible())
        self.assertEqual(point_qs, ["Explain this chart"])

        bar.show_spotlight()
        bar.open_chat_btn.click()
        self.assertFalse(bar.isVisible())
        self.assertEqual(chat_opens, [True])

        # Two-click safe Exit confirmation
        bar.show_spotlight()
        bar.exit_btn.click()
        self.assertTrue(bar.isVisible())
        self.assertEqual(bar.exit_btn.text(), "Confirm Exit?")
        self.assertEqual(exit_clicks, [])
        bar.exit_btn.click()
        self.assertFalse(bar.isVisible())
        self.assertEqual(exit_clicks, [True])
        bar.close()

    def test_status_sync_and_error_display(self):
        bar = SpotlightBar()
        bar.show_spotlight()
        bar.set_status(
            ai_mode="offline",
            ai_provider="Local",
            mic_on=True,
            assistant_state="listening",
            shortcut_label="Ctrl + Alt + Space",
        )
        self.assertIn("Offline", bar.status_lbl.text())
        self.assertIn("Mic ON", bar.status_lbl.text())
        self.assertIn("Listening", bar.status_lbl.text())
        self.assertEqual(bar.shortcut_lbl.text(), "Ctrl + Alt + Space")
        self.assertTrue(bar.mic_btn.property("active"))

        bar.show_error("Network unavailable")
        self.assertTrue(bar.reply_box.isVisible())
        self.assertIn("Network unavailable", bar.reply_box.toPlainText())
        bar.close()


class NovaSpotlightIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.app = _get_app()

    def test_nova_spotlight_shares_chat_session_and_hotkey_fallback(self):
        import ui

        orig_register_hotkeys = ui.Nova._register_win32_global_hotkeys
        with patch.object(ui.Nova, "_auto_start_backend", lambda self: None), \
             patch.object(ui.Nova, "_register_win32_global_hotkeys", lambda self: None), \
             patch.object(ui.Nova, "_maybe_show_first_run_onboarding", lambda self: None), \
             patch.object(ui.Nova, "_maybe_auto_start_mic", lambda self: None):
            win = ui.Nova()
            try:
                sent = []
                win.ensure_backend = lambda: True
                win.send_cmd = lambda **kw: sent.append(kw)

                # Open Spotlight and submit a prompt
                win.toggle_spotlight()
                self.assertTrue(win.spotlight.isVisible())
                win.spotlight.input.setText("open calculator")
                win.spotlight.send_btn.click()

                # Verify shared backend command & shared chat transcript
                self.assertTrue(any(c.get("cmd") == "text" and c.get("text") == "open calculator" for c in sent))
                self.assertTrue(any(e["role"] == "you" and e["text"] == "open calculator" for e in win.chat_entries))

                # Simulate streamed model reply even if Spotlight was hidden while waiting (Fix #3)
                win.toggle_spotlight()
                self.assertFalse(win.spotlight.isVisible())
                win._on_event({"t": "model", "text": "Opening Calculator now."})
                win._on_event({"t": "turn_end"})
                win.toggle_spotlight()
                self.assertTrue(win.spotlight.isVisible())
                self.assertIn("Opening Calculator now.", win.spotlight.reply_box.toPlainText())
                self.assertNotIn("thinking", win.spotlight.reply_box.toPlainText().lower())

                # Simulate voice transcript while Spotlight is open (Fix #4)
                win._on_event({"t": "user", "text": "what time is it"})
                self.assertIn("You (voice):", win.spotlight.reply_box.toPlainText())
                self.assertIn("what time is it", win.spotlight.reply_box.toPlainText())

                # Spoken replies toggle inside Spotlight syncs with Nova voice_output
                prev_vo = win.voice_output
                win.spotlight.spoken_btn.click()
                self.assertEqual(win.voice_output, not prev_vo)
                self.assertEqual(win.spotlight.spoken_btn.text(), "🔊" if win.voice_output else "🔇")

                # Permission popup while using Spotlight / main window hidden does NOT open full Nova window
                win.hide()
                open_calls = []
                win.open_main_window = lambda: open_calls.append(True)
                created_dialogs = []

                class _FakePermDialog:
                    def __init__(self, cat, details, parent=None):
                        self.parent_arg = parent
                        self.flags = []
                        self.modality = None
                        self.selected_decision = "deny"
                        created_dialogs.append(self)

                    def setWindowModality(self, modality):
                        self.modality = modality

                    def setWindowFlag(self, flag, on):
                        self.flags.append((flag, on))

                    def adjustSize(self):
                        pass

                    def width(self):
                        return 400

                    def height(self):
                        return 260

                    def move(self, x, y):
                        pass

                    def show(self):
                        pass

                    def raise_(self):
                        pass

                    def activateWindow(self):
                        pass

                    def exec(self):
                        return 0

                with patch.object(ui, "PermissionDialog", _FakePermDialog):
                    decision = win._prompt_permission("req-spot-1", "screen_view", "test")
                self.assertEqual(decision, "deny")
                self.assertEqual(open_calls, [])
                self.assertEqual(len(created_dialogs), 1)
                self.assertIsNone(created_dialogs[0].parent_arg)
                self.assertIn((Qt.WindowStaysOnTopHint, True), created_dialogs[0].flags)

                # Open in Chat switches to Chat page (index 1)
                win.spotlight.open_chat_btn.click()
                self.assertFalse(win.spotlight.isVisible())
                self.assertEqual(win.stack.currentIndex(), 1)

                # Verify Win32 hotkey registration falls back to Ctrl+Alt+Space and disables duplicate QShortcut (Fix #1)
                if sys.platform == "win32":
                    fake_user32 = MagicMock()
                    calls = []

                    def _fake_register(hwnd, hk_id, mods, vk):
                        calls.append((hk_id, mods, vk))
                        # Simulate Alt+Space (0x4001) already taken, Ctrl+Alt+Space (0x4003) succeeds
                        if hk_id == 9003 and mods == 0x4001:
                            return 0
                        return 1

                    fake_user32.RegisterHotKey.side_effect = _fake_register
                    win._global_hotkeys_registered = False
                    with patch("ctypes.windll.user32", fake_user32):
                        orig_register_hotkeys(win)
                    self.assertEqual(win._spotlight_hotkey_label, "Ctrl + Alt + Space")
                    self.assertEqual(win.spotlight.shortcut_lbl.text(), "Ctrl + Alt + Space")
                    self.assertFalse(win._spotlight_shortcut.isEnabled())
                    self.assertIn((9003, 0x4001, 0x20), calls)
                    self.assertIn((9003, 0x4003, 0x20), calls)
            finally:
                win._force_quit = True
                win.lifecycle.shutdown_all()
                win.close()
                win.deleteLater()
                self.app.processEvents()


if __name__ == "__main__":
    unittest.main()
