"""Automated tests for Glass Nova v2.0 Co-Pilot features (App-Aware Spotlight, Workspace Modes, Error Doctor, Snap-to-Solve, Live Lecture Co-Pilot)."""

from __future__ import annotations

import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication

from nova_copilot import (
    LectureSession,
    build_error_doctor_prompt,
    build_snap_solve_prompt,
    detect_active_app_context,
    match_nova_ui_voice_command,
)
from nova_workspace import (
    FocusTimerState,
    WorkspaceMode,
    load_workspace_modes,
    match_workspace_voice_command,
    save_workspace_modes,
)


def _get_app():
    return QApplication.instance() or QApplication([])


class V2CopilotHelpersTests(unittest.TestCase):
    def test_app_context_detection_profiles(self):
        yt = detect_active_app_context("CS50 Lecture 4 - YouTube - Google Chrome")
        self.assertEqual(yt.profile, "youtube")
        self.assertTrue(any(a.kind == "skip_ad" for a in yt.actions))

        code = detect_active_app_context("ui.py - Nova_Upgrade - Visual Studio Code")
        self.assertEqual(code.profile, "coding")
        self.assertTrue(any(a.kind == "fix_error" for a in code.actions))

        mail = detect_active_app_context("Inbox - Gmail - Edge")
        self.assertEqual(mail.profile, "mail_chat")
        self.assertTrue(any(a.action_id == "write_reply" for a in mail.actions))

        pdf = detect_active_app_context("Chapter_4_Notes.pdf - Adobe Acrobat")
        self.assertEqual(pdf.profile, "docs_pdf")
        self.assertTrue(any(a.kind == "snap_solve" for a in pdf.actions))

        # Ignores Glass Nova's own window
        self.assertEqual(detect_active_app_context("Nova — Personal AI").profile, "default")

    def test_error_doctor_and_snap_solve_prompts(self):
        err_p = build_error_doctor_prompt("Windows PowerShell")
        self.assertIn("Windows PowerShell", err_p)
        self.assertIn("Exact fix", err_p)

        snap_p = build_snap_solve_prompt("Solve for x")
        self.assertIn("Solve for x", snap_p)
        self.assertIn("Final Answer", snap_p)

    def test_lecture_session_extracts_notes_and_tasks(self):
        sess = LectureSession()
        self.assertFalse(sess.add_chunk("ignored while stopped"))
        sess.start("Physics Lecture")
        self.assertTrue(sess.add_chunk("Exam is next Friday on Thermodynamics."))
        self.assertFalse(sess.add_chunk("Exam is next Friday on Thermodynamics."))  # dedupe
        self.assertTrue(sess.add_chunk("TODO: submit lab report by Monday."))
        self.assertEqual(sess.chunk_count, 2)
        res = sess.stop()
        self.assertFalse(sess.active)
        self.assertTrue(len(res.summary_bullets) >= 1 or len(res.action_items) >= 1)

    def test_workspace_modes_focus_timer_and_distraction_guard(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "modes.json"
            modes = load_workspace_modes(p)
            self.assertIn("study", modes)
            self.assertIn("coding", modes)
            self.assertIn("chill", modes)
            save_workspace_modes(modes, p)
            reloaded = load_workspace_modes(p)
            self.assertEqual(reloaded["study"].focus_minutes, 25)

        ft = FocusTimerState(nudge_cooldown_sec=60.0)
        study = WorkspaceMode("study", "📚 Study Mode", focus_minutes=1, distractions=["youtube", "reddit"])
        self.assertTrue(ft.start(study))
        self.assertIn("01:00", ft.format_badge())
        self.assertFalse(ft.tick())
        self.assertIn("00:59", ft.format_badge())

        # Distraction nudge triggers once, then respects cooldown
        nudge1 = ft.check_distraction("Funny Cats - YouTube", now_ts=100.0)
        self.assertIsNotNone(nudge1)
        self.assertIn("youtube", nudge1.lower())
        self.assertIsNone(ft.check_distraction("Funny Cats - YouTube", now_ts=120.0))
        self.assertIsNotNone(ft.check_distraction("r/memes - Reddit", now_ts=165.0))

        # Voice commands
        self.assertEqual(match_workspace_voice_command("Hey Nova start study mode"), ("activate", "study"))
        self.assertEqual(match_workspace_voice_command("coding mode"), ("activate", "coding"))
        self.assertEqual(match_workspace_voice_command("chill mode"), ("activate", "chill"))
        self.assertEqual(match_workspace_voice_command("stop focus mode"), ("stop", ""))
        self.assertIsNone(match_workspace_voice_command("what is the weather"))

    def test_nova_ui_voice_commands_and_false_positive_guard(self):
        self.assertEqual(match_nova_ui_voice_command("change theme to black"), ("theme", "black"))
        self.assertEqual(match_nova_ui_voice_command("switch theme to pink"), ("theme", "rose"))
        self.assertEqual(match_nova_ui_voice_command("light mode"), ("theme", "white"))
        self.assertEqual(match_nova_ui_voice_command("go to settings"), ("page", "settings"))
        self.assertEqual(match_nova_ui_voice_command("open computer tools"), ("page", "tools"))
        self.assertEqual(match_nova_ui_voice_command("hide floating bot"), ("bot_hide", ""))
        self.assertEqual(match_nova_ui_voice_command("show bot"), ("bot_show", ""))
        self.assertEqual(match_nova_ui_voice_command("switch bot to ghost"), ("bot_kind", "ghost"))
        self.assertEqual(match_nova_ui_voice_command("clear glass"), ("glass", "clear"))
        self.assertEqual(match_nova_ui_voice_command("fix this error"), ("error_doctor", ""))
        self.assertEqual(match_nova_ui_voice_command("snap to solve"), ("snap_solve", ""))
        # False-positive safety: normal conversation & OS commands must NOT be hijacked
        self.assertIsNone(match_nova_ui_voice_command("I bought a black shirt today"))
        self.assertIsNone(match_nova_ui_voice_command("turn off the dark lamp"))
        self.assertIsNone(match_nova_ui_voice_command("open task manager"))
        self.assertIsNone(match_nova_ui_voice_command("open chat gpt"))
        self.assertIsNone(match_nova_ui_voice_command("open windows settings"))
        self.assertIsNone(match_nova_ui_voice_command("open system settings"))


class V2CopilotUiTests(unittest.TestCase):
    def setUp(self):
        self.app = _get_app()

    def test_spotlight_context_bar_and_nova_workspace_lecture_flow(self):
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
                    # Spotlight updates context pills cleanly
                    ctx = detect_active_app_context("main.py - Visual Studio Code")
                    win.spotlight.set_app_context(ctx)
                    self.assertIn("VS Code", win.spotlight.ctx_app_lbl.text())
                    self.assertEqual(len(win.spotlight._ctx_buttons), len(ctx.actions))

                    # Activate Study Mode without spawning external OS apps
                    self.assertTrue(win.activate_workspace_mode("study", launch_apps=False))
                    self.assertTrue(win.focus_timer.active)
                    self.assertFalse(win.focus_badge.isHidden())
                    win.stop_workspace_focus()
                    self.assertFalse(win.focus_timer.active)
                    self.assertTrue(win.focus_badge.isHidden())

                    # Live Lecture Co-Pilot start -> split voice chunks -> turn_end flush -> stop
                    win.toggle_lecture_copilot()
                    self.assertTrue(win.lecture_session.active)
                    win._on_event({"t": "user", "text": "TODO: finish"})
                    win._on_event({"t": "user", "text": " database assignment by Friday."})
                    win._on_event({"t": "turn_end"})
                    self.assertEqual(win.lecture_session.chunk_count, 1)
                    self.assertIn("database assignment", win.lecture_session.get_raw_transcript())
                    win.toggle_lecture_copilot()
                    self.assertFalse(win.lecture_session.active)

                    # Full voice control of Nova's own theme and pages
                    self.assertTrue(win.handle_nova_ui_voice_command("change theme to pink"))
                    self.assertEqual(win.theme_key, "rose")
                    self.assertTrue(win.handle_nova_ui_voice_command("switch to black theme"))
                    self.assertEqual(win.theme_key, "black")
                    self.assertTrue(win.handle_nova_ui_voice_command("go to settings"))
                    self.assertEqual(win.stack.currentIndex(), 4)
                    self.assertTrue(win.handle_nova_ui_voice_command("go to overview"))
                    self.assertEqual(win.stack.currentIndex(), 0)
                finally:
                    win._force_quit = True
                    win.lifecycle.shutdown_all()
                    win.close()
                    win.deleteLater()
                    self.app.processEvents()


if __name__ == "__main__":
    unittest.main()
