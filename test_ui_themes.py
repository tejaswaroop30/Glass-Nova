"""Automated tests for Glass Nova's 6 Live Themes, Hover Glow, Chat Bubbles & Toggle Switches."""

from __future__ import annotations

import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QEvent
from PySide6.QtWidgets import QApplication, QPushButton

from ui_theme import HoverGlowFilter, THEME_ORDER, THEMES, ToggleSwitch, build_theme_stylesheet, get_theme


def _get_app():
    return QApplication.instance() or QApplication([])


class ThemeSystemTests(unittest.TestCase):
    def setUp(self):
        self.app = _get_app()

    def test_six_curated_themes_and_toggle_switch(self):
        self.assertEqual(THEME_ORDER, ("cyan", "violet", "rose", "amber", "white", "black"))
        for key in THEME_ORDER:
            th = get_theme(key)
            css = build_theme_stylesheet(key)
            self.assertIn("QPushButton:hover", css)
            self.assertIn("QPushButton#primary:hover", css)
            self.assertIn(th["acc"], css)

        sw = ToggleSwitch(checked=False, theme_key="white")
        self.assertFalse(sw.isChecked())
        self.assertEqual(sw._glow.blurRadius(), 0)
        sw.setChecked(True)
        self.assertTrue(sw.isChecked())
        self.assertEqual(sw._glow.blurRadius(), 18)
        sw.set_theme("black")
        self.assertEqual(sw._glow.color().red(), get_theme("black")["acc_rgb"][0])
        sw.close()
        sw.deleteLater()
        self.app.processEvents()

    def test_hover_glow_filter_primary_and_theme_sync(self):
        btn = QPushButton("Start voice assistant")
        gf = HoverGlowFilter(btn, theme_key="black", primary=True)
        # Resting soft glow on primary button
        self.assertGreater(gf.effect.blurRadius(), 0)
        self.assertEqual(gf.effect.color().red(), get_theme("black")["acc_rgb"][0])

        # Stronger luminous outer halo on hover enter, returns to resting glow on leave
        gf.eventFilter(btn, QEvent(QEvent.Enter))
        self.assertEqual(gf.effect.blurRadius(), 28)
        gf.eventFilter(btn, QEvent(QEvent.Leave))
        self.assertEqual(gf.effect.blurRadius(), 14)

        # Disabled buttons clear glow cleanly
        btn.setEnabled(False)
        gf.eventFilter(btn, QEvent(QEvent.EnabledChange))
        self.assertEqual(gf.effect.blurRadius(), 0)

        # Re-enabled + switched to cyan updates glow color live
        btn.setEnabled(True)
        gf.set_theme("cyan")
        self.assertEqual(gf.effect.color().red(), get_theme("cyan")["acc_rgb"][0])
        btn.close()
        btn.deleteLater()
        self.app.processEvents()

    def test_nova_theme_switching_chat_bubbles_and_spotlight_sync(self):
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
                    # All 6 theme buttons exist
                    self.assertEqual(set(win._theme_buttons.keys()), set(THEME_ORDER))

                    # Switch to White theme and verify root + pill + spotlight + high-contrast text update
                    win.apply_ui_theme("white", persist=False)
                    self.assertEqual(win.theme_key, "white")
                    self.assertEqual(win.root.theme_key, "white")
                    self.assertEqual(win.pill.theme_key, "white")
                    self.assertIn("#0f172a", win.chat_status_bar.styleSheet())
                    self.assertIn("#0284c7", win.spotlight.styleSheet())

                    # Gesture switch syncs with _update_gesture_ui
                    win._update_gesture_ui(active=True)
                    self.assertTrue(win._setting_switches["gesture"].isChecked())
                    win._update_gesture_ui(active=False)
                    self.assertFalse(win._setting_switches["gesture"].isChecked())

                    # Switch to Black theme
                    win.apply_ui_theme("black", persist=False)
                    self.assertEqual(win.theme_key, "black")
                    self.assertEqual(win.root.theme_key, "black")

                    # Chat renders styled bubbles while preserving plain text searchability
                    win.chat_entries = [
                        {"role": "you", "text": "Hello Nova", "open": False},
                        {"role": "model", "text": "Hi there!", "open": False},
                    ]
                    win._render_chat()
                    html_out = win.chatlog.toHtml()
                    plain_out = win.chatlog.toPlainText()
                    self.assertIn("Hello Nova", plain_out)
                    self.assertIn("Hi there!", plain_out)
                    self.assertIn("<table", html_out.lower())

                    # Toggle switch stays in sync with setting
                    prev = win.auto_start_mic
                    win.toggle_auto_start_mic()
                    self.assertEqual(win._setting_switches["auto_mic"].isChecked(), not prev)
                finally:
                    win._force_quit = True
                    win.lifecycle.shutdown_all()
                    win.close()
                    win.deleteLater()
                    self.app.processEvents()


if __name__ == "__main__":
    unittest.main()
