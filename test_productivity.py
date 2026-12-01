"""Automated tests for Glass Nova's Daily Productivity Pack
(#11 Smart Daily Briefing, #14 Meeting/Class Notes, Gmail & Google Calendar).
"""

from __future__ import annotations

from datetime import date, datetime, timezone
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication, QLineEdit

from nova_productivity import (
    build_daily_briefing,
    build_gmail_compose_url,
    build_google_calendar_event_url,
    is_safe_ics_url,
    load_calendar_ics_url,
    parse_ics_events_for_date,
    process_meeting_notes,
    save_calendar_ics_url,
    try_handle_productivity_command,
)


def _get_app():
    return QApplication.instance() or QApplication([])


class ProductivityHelperTests(unittest.TestCase):
    def test_gmail_and_calendar_urls_and_ics_security(self):
        g_url = build_gmail_compose_url(to="prof@example.com", subject="Lab Report", body="Hi,\nAttached.")
        self.assertTrue(g_url.startswith("https://mail.google.com/mail/?view=cm&fs=1"))
        self.assertIn("su=Lab%20Report", g_url)

        c_url = build_google_calendar_event_url(
            title="Team Sync",
            start_dt=datetime(2026, 12, 2, 15, 0),
            end_dt=datetime(2026, 12, 2, 16, 0),
            details="Discuss v1.4",
        )
        self.assertTrue(c_url.startswith("https://calendar.google.com/calendar/render?action=TEMPLATE"))
        self.assertIn("text=Team%20Sync", c_url)
        self.assertIn("20261202T150000/20261202T160000", c_url)

        # SSRF & HTTPS guards for .ics URL
        self.assertTrue(is_safe_ics_url("https://calendar.google.com/calendar/ical/test/basic.ics"))
        self.assertFalse(is_safe_ics_url("http://calendar.google.com/calendar/ical/test/basic.ics"))
        self.assertFalse(is_safe_ics_url("https://localhost/cal.ics"))
        self.assertFalse(is_safe_ics_url("https://127.0.0.1/cal.ics"))
        self.assertFalse(is_safe_ics_url("https://192.168.1.5/cal.ics"))

        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "prod.json"
            ok_bad, _ = save_calendar_ics_url("http://127.0.0.1/bad.ics", config_path=cfg)
            self.assertFalse(ok_bad)
            ok_good, _ = save_calendar_ics_url("https://calendar.google.com/calendar/ical/a/basic.ics", config_path=cfg)
            self.assertTrue(ok_good)
            self.assertEqual(load_calendar_ics_url(cfg), "https://calendar.google.com/calendar/ical/a/basic.ics")

    def test_ics_parsing_daily_briefing_and_meeting_notes(self):
        sample_ics = (
            "BEGIN:VCALENDAR\r\n"
            "BEGIN:VEVENT\r\n"
            "DTSTART:20261202T093000\r\n"
            "SUMMARY:Data Structures Lecture\r\n"
            "END:VEVENT\r\n"
            "BEGIN:VEVENT\r\n"
            "DTSTART:20261203T110000\r\n"
            "SUMMARY:Tomorrow Event\r\n"
            "END:VEVENT\r\n"
            "END:VCALENDAR\r\n"
        )
        evs = parse_ics_events_for_date(sample_ics, date(2026, 12, 2))
        self.assertEqual(len(evs), 1)
        self.assertEqual(evs[0]["title"], "Data Structures Lecture")
        self.assertEqual(evs[0]["time"], "9:30 AM")

        briefing = build_daily_briefing(
            tasks=[{"title": "Submit assignment", "status": "active", "due_at": "5 PM"}],
            calendar_events=evs,
            system_summary="CPU 12% • RAM 45%",
            now=datetime(2026, 12, 2, 9, 0),
        )
        self.assertIn("Good morning!", briefing)
        self.assertIn("Data Structures Lecture", briefing)
        self.assertIn("Submit assignment", briefing)
        self.assertIn("CPU 12%", briefing)

        res = process_meeting_notes(
            "Sprint sync with design team.\n"
            "TODO: Send updated slides to Maya by Friday.\n"
            "Review login bug before release."
        )
        self.assertTrue(res.ok)
        self.assertGreaterEqual(len(res.summary_bullets), 2)
        self.assertTrue(any("slides" in a.lower() for a in res.action_items))
        self.assertIn("Follow-up & Summary:", res.email_subject)
        self.assertIn("Action Items:", res.email_body)

        # Fix #1: UTC ...Z timestamps convert to local timezone cleanly
        utc_dt = datetime(2026, 12, 2, 12, 0, 0, tzinfo=timezone.utc)
        local_dt = utc_dt.astimezone()
        utc_ics = (
            "BEGIN:VCALENDAR\r\n"
            "BEGIN:VEVENT\r\n"
            "DTSTART:20261202T120000Z\r\n"
            "SUMMARY:UTC Sync\r\n"
            "END:VEVENT\r\n"
            "END:VCALENDAR\r\n"
        )
        evs_utc = parse_ics_events_for_date(utc_ics, local_dt.date())
        self.assertEqual(len(evs_utc), 1)
        self.assertEqual(evs_utc[0]["time"], local_dt.strftime("%I:%M %p").lstrip("0"))

        # Fix #2: Unified command handler works for online & offline
        reply = try_handle_productivity_command(
            "daily briefing",
            list_tasks_fn=lambda: {"ok": True, "tasks": [{"title": "Exam prep", "status": "active"}]},
        )
        self.assertIsNotNone(reply)
        self.assertIn("Exam prep", reply)


class NovaProductivityUiTests(unittest.TestCase):
    def setUp(self):
        self.app = _get_app()

    def test_notes_processing_gmail_calendar_and_ics_settings_ui(self):
        import ui

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            hist_path = root / "chat_history.json"
            prod_cfg = root / "productivity_config.json"
            with patch("nova_chat_history.get_chat_history_path", return_value=hist_path), \
                 patch("nova_productivity.get_productivity_config_path", return_value=prod_cfg), \
                 patch.object(ui.Nova, "_auto_start_backend", lambda self: None), \
                 patch.object(ui.Nova, "_register_win32_global_hotkeys", lambda self: None), \
                 patch.object(ui.Nova, "_maybe_show_first_run_onboarding", lambda self: None), \
                 patch.object(ui.Nova, "_maybe_auto_start_mic", lambda self: None):
                win = ui.Nova()
                try:
                    # 1. Process rough notes in Tasks tab
                    win.notes_input.setPlainText("Class review.\nTODO: Finish lab worksheet by tomorrow.")
                    win._ui_process_meeting_notes()
                    self.assertTrue(win.notes_add_tasks_btn.isEnabled())
                    self.assertTrue(win.notes_gmail_btn.isEnabled())
                    self.assertTrue(win.notes_cal_btn.isEnabled())
                    self.assertIn("lab worksheet", win.notes_output.toPlainText().lower())

                    # 2. Open Gmail & Calendar from notes (mocked browser)
                    opened_urls = []
                    with patch("nova_productivity.webbrowser.open", side_effect=lambda u, **kw: opened_urls.append(u) or True):
                        win._ui_notes_open_gmail()
                        win._ui_notes_open_calendar()
                    self.assertTrue(any(u.startswith("https://mail.google.com/mail/") for u in opened_urls))
                    self.assertTrue(any(u.startswith("https://calendar.google.com/calendar/render") for u in opened_urls))

                    # 3. Settings masks secret .ics URL, rejects localhost, accepts valid HTTPS
                    self.assertEqual(win.cal_ics_input.echoMode(), QLineEdit.Password)
                    win.cal_ics_input.setText("http://localhost/cal.ics")
                    win._ui_save_calendar_ics()
                    self.assertIn("https", win.cal_ics_status_lbl.text().lower())
                    win.cal_ics_input.setText("https://calendar.google.com/calendar/ical/demo/basic.ics")
                    win._ui_save_calendar_ics()
                    self.assertIn("saved", win.cal_ics_status_lbl.text().lower())
                finally:
                    win._force_quit = True
                    win.lifecycle.shutdown_all()
                    win.close()
                    win.deleteLater()
                    self.app.processEvents()


if __name__ == "__main__":
    unittest.main()
