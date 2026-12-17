"""Automated tests for Glass Nova's Local Persistent Chat History."""

from __future__ import annotations

import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication

from nova_chat_history import ChatHistoryStore


def _get_app():
    return QApplication.instance() or QApplication([])


class ChatHistoryStoreTests(unittest.TestCase):
    def test_persistence_redaction_multi_session_and_search(self):
        with tempfile.TemporaryDirectory() as tmp:
            hist_path = Path(tmp) / "chat_history.json"
            store = ChatHistoryStore(hist_path)

            # Save first conversation with an accidental API key -> must be redacted
            store.update_active_entries([
                {"role": "you", "text": "My key is AIzaSyABCDEF1234567890abcdef1234567"},
                {"role": "model", "text": "Never paste keys in chat!"},
            ])
            first_id = store.active_session_id

            # Start a second conversation
            store.create_session()
            store.update_active_entries([
                {"role": "you", "text": "Explain quantum tunneling"},
                {"role": "model", "text": "Quantum tunneling lets particles cross energy barriers."},
            ])
            second_id = store.active_session_id
            self.assertNotEqual(first_id, second_id)

            # Verify raw file on disk does not contain the secret (either DPAPI-encrypted or redacted JSON)
            raw_disk = hist_path.read_text(encoding="utf-8")
            self.assertNotIn("AIzaSyABCDEF1234567890abcdef1234567", raw_disk)
            if '"_nova_dpapi"' not in raw_disk:
                self.assertIn("[REDACTED_API_KEY]", raw_disk)

            # Reload from disk in a fresh store instance
            reloaded = ChatHistoryStore(hist_path)
            self.assertEqual(reloaded.active_session_id, second_id)
            self.assertEqual(len(reloaded.sessions), 2)
            self.assertIn("quantum tunneling", reloaded.get_active_entries()[0]["text"].lower())

            # Search finds matching session by message text
            matches = reloaded.search_sessions("barriers")
            self.assertEqual(len(matches), 1)
            self.assertEqual(matches[0]["id"], second_id)

            # Switch back to first session
            entries1 = reloaded.select_session(first_id)
            self.assertEqual(len(entries1), 2)
            self.assertIn("[REDACTED_API_KEY]", entries1[0]["text"])

            # Clear all resets to single empty session
            reloaded.clear_all()
            self.assertEqual(len(reloaded.sessions), 1)
            self.assertEqual(reloaded.get_active_entries(), [])


class NovaChatHistoryUiTests(unittest.TestCase):
    def setUp(self):
        self.app = _get_app()

    def test_nova_restores_history_new_chat_and_live_search(self):
        import ui

        with tempfile.TemporaryDirectory() as tmp:
            hist_path = Path(tmp) / "chat_history.json"
            with patch("nova_chat_history.get_chat_history_path", return_value=hist_path), \
                 patch.object(ui.Nova, "_auto_start_backend", lambda self: None), \
                 patch.object(ui.Nova, "_register_win32_global_hotkeys", lambda self: None), \
                 patch.object(ui.Nova, "_maybe_show_first_run_onboarding", lambda self: None), \
                 patch.object(ui.Nova, "_maybe_auto_start_mic", lambda self: None):
                win = ui.Nova()
                try:
                    win.ensure_backend = lambda: True
                    win.send_cmd = lambda **kw: None
                    win.send_text_message("Remember python dataclasses")
                    win._on_event({"t": "model", "text": "Dataclasses reduce boilerplate in Python."})
                    win._on_event({"t": "turn_end"})
                    self.assertTrue(hist_path.is_file())

                    # Live search filters rendered chat
                    win.chat_search_input.setText("boilerplate")
                    self.assertIn("boilerplate", win.chatlog.toPlainText())
                    win.chat_search_input.setText("unmatched_xyz_query")
                    self.assertIn("No messages", win.chatlog.toPlainText())

                    # New Chat starts clean while preserving previous session in combo
                    win._ui_new_chat()
                    self.assertEqual(win.chat_entries, [])
                    self.assertGreaterEqual(win.chat_history_combo.count(), 2)

                    # Searching for an older chat and activating index 0 switches to it cleanly
                    win.chat_search_input.setText("boilerplate")
                    self.assertEqual(win.chat_history_combo.count(), 1)
                    win.chat_history_combo.activated.emit(0)
                    self.assertIn("boilerplate", win.chatlog.toPlainText())
                finally:
                    win._force_quit = True
                    win.lifecycle.shutdown_all()
                    win.close()
                    win.deleteLater()
                    self.app.processEvents()

                # Re-open Nova and verify history persisted across restart
                win2 = ui.Nova()
                try:
                    self.assertGreaterEqual(len(win2.chat_history.sessions), 2)
                finally:
                    win2._force_quit = True
                    win2.lifecycle.shutdown_all()
                    win2.close()
                    win2.deleteLater()
                    self.app.processEvents()


if __name__ == "__main__":
    unittest.main()
