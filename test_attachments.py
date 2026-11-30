"""Automated tests for Glass Nova's Drag-and-Drop File & Image Attachments."""

from __future__ import annotations

import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PIL import Image
from PySide6.QtWidgets import QApplication

from nova_attachments import build_attachment_prompt, prepare_attachment


def _get_app():
    return QApplication.instance() or QApplication([])


class AttachmentHelperTests(unittest.TestCase):
    def test_text_image_and_blocked_secret_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)

            # 1. Text/code file loads and redacts accidental API key
            py_file = root / "sample.py"
            py_file.write_text("KEY = 'AIzaSy1234567890abcdefghij1234567890'\nprint('hi')\n", encoding="utf-8")
            att_txt = prepare_attachment(py_file)
            self.assertTrue(att_txt.ok)
            self.assertEqual(att_txt.kind, "text")
            self.assertNotIn("AIzaSy1234567890", att_txt.extracted_text)
            self.assertIn("[REDACTED_API_KEY]", att_txt.extracted_text)
            disp, backend = build_attachment_prompt("", att_txt)
            self.assertIn("sample.py", disp)
            self.assertIn("print('hi')", backend)

            # 2. Image file converts to JPEG base64 cleanly
            img_file = root / "shot.png"
            Image.new("RGB", (64, 64), color=(20, 140, 220)).save(img_file)
            att_img = prepare_attachment(img_file)
            self.assertTrue(att_img.ok)
            self.assertEqual(att_img.kind, "image")
            self.assertEqual(att_img.mime_type, "image/jpeg")
            self.assertTrue(len(att_img.image_b64) > 20)

            # 3. Secret / executable files are blocked
            env_file = root / ".env"
            env_file.write_text("GEMINI_API_KEY=secret\n", encoding="utf-8")
            att_env = prepare_attachment(env_file)
            self.assertFalse(att_env.ok)
            self.assertIn("Blocked", att_env.error)

            exe_file = root / "tool.exe"
            exe_file.write_bytes(b"MZ1234")
            att_exe = prepare_attachment(exe_file)
            self.assertFalse(att_exe.ok)
            self.assertIn("Blocked", att_exe.error)


class NovaAttachmentUiTests(unittest.TestCase):
    def setUp(self):
        self.app = _get_app()

    def test_nova_stages_and_sends_image_and_text_attachments(self):
        import ui

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            hist_path = root / "chat_history.json"
            img_file = root / "diagram.png"
            Image.new("RGB", (48, 48), color=(80, 200, 120)).save(img_file)
            txt_file = root / "notes.txt"
            txt_file.write_text("Meeting at 3pm about Glass Nova.", encoding="utf-8")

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

                    # Child chat widgets must delegate drops to Nova main window
                    self.assertFalse(win.chatlog.acceptDrops())
                    self.assertFalse(win.chat_input.acceptDrops())
                    self.assertTrue(win.acceptDrops())

                    # Stage & send image attachment (even with empty text box)
                    self.assertTrue(win.stage_chat_attachment(str(img_file)))
                    self.assertFalse(win.chat_attach_bar.isHidden())
                    win.send_chat()
                    self.assertTrue(win.chat_attach_bar.isHidden())
                    self.assertEqual(sent[-1]["cmd"], "text_with_image")
                    self.assertTrue(len(sent[-1]["image_b64"]) > 20)
                    # Chat history must NOT store raw base64
                    self.assertNotIn(sent[-1]["image_b64"][:24], hist_path.read_text(encoding="utf-8"))

                    # Stage & send text file with custom prompt
                    self.assertTrue(win.stage_chat_attachment(str(txt_file)))
                    win.chat_input.setText("What time is the meeting?")
                    win.send_chat()
                    self.assertEqual(sent[-1]["cmd"], "text")
                    self.assertIn("Meeting at 3pm", sent[-1]["text"])
                finally:
                    win._force_quit = True
                    win.lifecycle.shutdown_all()
                    win.close()
                    win.deleteLater()
                    self.app.processEvents()


if __name__ == "__main__":
    unittest.main()
