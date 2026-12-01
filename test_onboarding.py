"""Automated tests for Glass Nova First-Run Onboarding Wizard."""
from __future__ import annotations

import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from urllib.error import HTTPError, URLError

import nova_onboarding as ob


class OnboardingHelperTests(unittest.TestCase):
    def test_validate_and_save_gemini_api_key_preserves_other_env_entries(self):
        with tempfile.TemporaryDirectory() as tmp:
            env_file = Path(tmp) / ".env"
            env_file.write_text("# comment\nOTHER_SETTING=keep_me\nGEMINI_API_KEY=your_key_here\n", encoding="utf-8")

            # Rejects placeholder, whitespace, and too-short keys
            for bad in ("", "your_key_here", "AIza short key", "AIza123", "AIzaValidLookingKey12345\nEVIL=1"):
                ok, _ = ob.save_gemini_api_key(bad, env_path=env_file)
                self.assertFalse(ok, f"Expected rejection for: {bad!r}")

            fake_key = "AIzaSyTestOnboardingKey1234567890"
            with patch.dict(os.environ, {}, clear=False):
                ok, msg = ob.save_gemini_api_key(fake_key, env_path=env_file)
                self.assertTrue(ok, msg)
                self.assertEqual(os.environ.get("GEMINI_API_KEY"), fake_key)

            content = env_file.read_text(encoding="utf-8")
            self.assertIn("OTHER_SETTING=keep_me", content)
            self.assertIn(f"GEMINI_API_KEY={fake_key}", content)
            self.assertNotIn("your_key_here", content)
            self.assertEqual(ob.read_gemini_key_from_env_file(env_file), fake_key)

    def test_live_key_check_uses_header_never_url_query_and_handles_errors(self):
        fake_key = "AIzaSyTestHeaderOnlyKey1234567890"
        captured = {}

        class _OkResp:
            status = 200
            def __enter__(self): return self
            def __exit__(self, *a): return False

        def fake_open(req, timeout=6.0):
            captured["url"] = req.full_url
            captured["header_key"] = req.get_header("X-goog-api-key")
            return _OkResp()

        ok, msg = ob.test_gemini_api_key(fake_key, opener=fake_open)
        self.assertTrue(ok, msg)
        self.assertNotIn(fake_key, captured["url"])
        self.assertEqual(captured["header_key"], fake_key)

        # 401 rejected
        def raise_401(req, timeout=6.0):
            raise HTTPError(req.full_url, 401, "Unauthorized", {}, None)

        ok401, msg401 = ob.test_gemini_api_key(fake_key, opener=raise_401)
        self.assertFalse(ok401)
        self.assertIn("rejected", msg401.lower())

        # Offline URLError
        def raise_offline(req, timeout=6.0):
            raise URLError("offline")

        ok_off, msg_off = ob.test_gemini_api_key(fake_key, opener=raise_offline)
        self.assertFalse(ok_off)
        self.assertIn("offline", msg_off.lower())

    def test_should_show_onboarding_guards(self):
        class _FakeSettings:
            def __init__(self, done="false"):
                self.done = done
            def value(self, key, default="false"):
                return self.done if key == "onboarding_completed" else default

        with patch.dict(os.environ, {"QT_QPA_PLATFORM": "", "NOVA_SKIP_ONBOARDING": ""}, clear=False):
            self.assertTrue(ob.should_show_onboarding(_FakeSettings("false")))
            self.assertFalse(ob.should_show_onboarding(_FakeSettings("true")))

        with patch.dict(os.environ, {"QT_QPA_PLATFORM": "offscreen", "NOVA_SKIP_ONBOARDING": ""}, clear=False):
            self.assertFalse(ob.should_show_onboarding(_FakeSettings("false")))

        with patch.dict(os.environ, {"QT_QPA_PLATFORM": "", "NOVA_SKIP_ONBOARDING": "1"}, clear=False):
            self.assertFalse(ob.should_show_onboarding(_FakeSettings("false")))


class OnboardingWizardUiTests(unittest.TestCase):
    def test_wizard_dialog_navigation_and_finish_offscreen(self):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        try:
            from PySide6.QtWidgets import QApplication
            from ui_dialogs import OnboardingWizardDialog
        except Exception as exc:
            self.skipTest(f"PySide6 unavailable: {exc}")

        app = QApplication.instance() or QApplication([])
        caps = {"ollama_running": True, "mic_count": 1, "has_gemini_key": False}
        dlg = OnboardingWizardDialog(
            capabilities=caps,
            test_key_fn=lambda k: (True, "Key verified!"),
        )
        try:
            self.assertEqual(dlg.pages.currentIndex(), 0)
            self.assertFalse(dlg.back_btn.isEnabled())

            # Invalid short key blocks advancing from Step 1 with inline error
            dlg.api_key_input.setText("short_bad")
            dlg.next_btn.click()
            self.assertEqual(dlg.pages.currentIndex(), 0)
            self.assertIn("short", dlg.key_status_lbl.text().lower())

            # Async Test Key button runs on background thread and updates label via Qt signal
            dlg.api_key_input.setText("AIzaSyDialogTestKey1234567890123")
            dlg.test_key_btn.click()
            import time
            deadline = time.monotonic() + 1.5
            while not dlg.test_key_btn.isEnabled() and time.monotonic() < deadline:
                app.processEvents()
                time.sleep(0.01)
            app.processEvents()
            self.assertTrue(dlg.test_key_btn.isEnabled())
            self.assertIn("verified", dlg.key_status_lbl.text().lower())

            # Step 1 -> Step 2 -> Step 3 -> Finish
            dlg.next_btn.click()
            self.assertEqual(dlg.pages.currentIndex(), 1)
            dlg.style_text_radio.setChecked(True)

            dlg.next_btn.click()
            self.assertEqual(dlg.pages.currentIndex(), 2)
            dlg._companion_radios["ghost"].setChecked(True)

            dlg.next_btn.click()
            self.assertIsNotNone(dlg.result_config)
            self.assertEqual(dlg.result_config["ai_mode"], "hybrid")
            self.assertEqual(dlg.result_config["api_key"], "AIzaSyDialogTestKey1234567890123")
            self.assertTrue(dlg.result_config["text_only"])
            self.assertEqual(dlg.result_config["bot_kind"], "ghost")
            self.assertTrue(dlg.result_config["show_companion"])

            # Skip path sets skipped=True and result_config=None
            dlg2 = OnboardingWizardDialog(capabilities=caps)
            dlg2.skip_btn.click()
            self.assertTrue(dlg2.skipped)
            self.assertIsNone(dlg2.result_config)
            dlg2.close()
        finally:
            dlg.close()
            app.processEvents()

    def test_nova_applies_onboarding_config_without_leaking_secret_in_logs(self):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        try:
            from PySide6.QtWidgets import QApplication
            import ui
        except Exception as exc:
            self.skipTest(f"PySide6 unavailable: {exc}")

        app = QApplication.instance() or QApplication([])
        with tempfile.TemporaryDirectory() as tmp:
            fake_env = Path(tmp) / "PC_Complete_Assistant" / ".env"
            secret_key = "AIzaSySecretOnboardingKey987654321"
            win = ui.Nova()
            try:
                self.assertTrue(hasattr(win, "onboarding_btn"))
                with patch("ui.save_gemini_api_key", side_effect=lambda k: ob.save_gemini_api_key(k, env_path=fake_env)):
                    win._apply_onboarding_config({
                        "ai_mode": "hybrid",
                        "api_key": secret_key,
                        "text_only": True,
                        "bot_kind": "cloudy",
                        "show_companion": False,
                    })
                self.assertTrue(fake_env.is_file())
                self.assertEqual(ob.read_gemini_key_from_env_file(fake_env), secret_key)
                self.assertTrue(win.text_mode_active)
                self.assertFalse(win.voice_output)
                self.assertEqual(win.bot_kind, "cloudy")
                self.assertEqual(win.ai_mode, "hybrid")
                # Secret must never be written to the UI log box
                self.assertNotIn(secret_key, win.log.toPlainText())

                # Switching to 100% Offline Local Mode updates ai_mode and mode_badge
                win._apply_onboarding_config({
                    "ai_mode": "offline",
                    "api_key": "",
                    "text_only": False,
                    "auto_start_mic": True,
                    "bot_kind": "mechanical",
                    "show_companion": True,
                })
                self.assertEqual(win.ai_mode, "offline")
                self.assertIn("Offline", win.mode_badge.text())
                self.assertTrue(win.auto_start_mic)
                self.assertTrue(win._setting_switches["auto_mic"].isChecked())

                # Toggle switch flips auto_start_mic off cleanly
                win.toggle_auto_start_mic()
                self.assertFalse(win.auto_start_mic)
                self.assertFalse(win._setting_switches["auto_mic"].isChecked())
            finally:
                win.close()
                app.processEvents()


if __name__ == "__main__":
    unittest.main()
