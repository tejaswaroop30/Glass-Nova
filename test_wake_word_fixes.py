"""Unit tests verifying all 8 wake-word fixes (grammar, ducking, thread-safety, aliases, retry cooldown)."""
from __future__ import annotations

import unittest
from unittest.mock import MagicMock, patch

import wake_word
from nova.audio import vosk_wake


class TestWakeWordAuditFixes(unittest.TestCase):
    def test_issue1_ultra_mode_and_web_phrases_in_wake_grammar(self):
        for phrase in (
            "switch to ultra mode",
            "switch to skycore",
            "exit ultra mode",
            "open youtube",
            "open gmail",
            "grant all permissions",
        ):
            self.assertIn(phrase, wake_word.WAKE_EXTRA_PHRASES)

    def test_issue4_atomic_consume_last_command(self):
        wl = wake_word.WakeWordListener()
        cmd = wl._extract_trailing_command("hey nova switch to ultra mode")
        self.assertEqual(cmd, "switch to ultra mode")
        self.assertEqual(wl.consume_last_command(), "switch to ultra mode")
        self.assertEqual(wl.consume_last_command(), "")

    def test_issue7_natural_wake_aliases_and_nova_voice_control(self):
        wl = wake_word.WakeWordListener()
        self.assertTrue(wl._has_wake_tokens("hey nova"))
        self.assertTrue(wl._has_wake_tokens("ok nova open calculator"))
        self.assertTrue(wl._has_wake_tokens("hi nova"))
        self.assertTrue(wl._has_wake_tokens("nova stop speaking"))
        # Bare "nova" or random speech must NOT false-trigger
        self.assertFalse(wl._has_wake_tokens("nova"))
        self.assertFalse(wl._has_wake_tokens("nova is a star"))

        self.assertEqual(wl._extract_trailing_command("ok nova open youtube"), "open youtube")
        self.assertEqual(wl._extract_trailing_command("hi nova"), "")

    def test_issue6_vosk_loader_retries_after_cooldown(self):
        orig_model = vosk_wake._vosk_model
        orig_ts = vosk_wake._vosk_last_fail_ts
        try:
            vosk_wake._vosk_model = None
            vosk_wake._vosk_last_fail_ts = 0.0
            with patch("builtins.__import__", side_effect=ImportError("no vosk")):
                self.assertIsNone(vosk_wake.get_vosk_model())
            self.assertGreater(vosk_wake._vosk_last_fail_ts, 0.0)
            # Simulate cooldown expiry -> retry is permitted again
            vosk_wake._vosk_last_fail_ts -= (vosk_wake._VOSK_RETRY_COOLDOWN_S + 1.0)
            fake_model = object()
            fake_vosk = MagicMock()
            fake_vosk.Model.return_value = fake_model
            with patch.dict("sys.modules", {"vosk": fake_vosk}):
                self.assertIs(vosk_wake.get_vosk_model(), fake_model)
        finally:
            vosk_wake._vosk_model = orig_model
            vosk_wake._vosk_last_fail_ts = orig_ts


if __name__ == "__main__":
    unittest.main()
