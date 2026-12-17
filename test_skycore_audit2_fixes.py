"""Regression tests for all Critical/High/Medium/Low findings from nova_skycore_ultra_audit_2.md."""
from __future__ import annotations

import io
import unittest
from unittest.mock import MagicMock

from PIL import Image

from nova.skycore import (
    BoundingRect,
    HybridGroundingEngine,
    SkyAction,
    SkyCoreEngine,
    SkySafetyGate,
    SkyState,
    SkyTaskConfig,
    downscale_vision_snapshot,
    match_skycore_reflex,
)
from nova.skycore.providers.gemini_provider import GeminiProvider
from nova.skycore.providers.base import ProviderErrorKind
from nova.skycore.providers.registry import _PLANNER_SYSTEM_PROMPT
from nova.skycore.reflex import discover_installed_start_menu_apps


class TestSkyCoreAudit2Remediation(unittest.TestCase):
    def test_c1_planner_prompt_matches_action_schemas(self):
        from nova_action_router import validate_proposed_action
        self.assertIn('"amount": 5', _PLANNER_SYSTEM_PROMPT)
        self.assertNotIn('"clicks": 3', _PLANNER_SYSTEM_PROMPT)
        self.assertIn('"target": "..."', _PLANNER_SYSTEM_PROMPT)
        self.assertNotIn('"title": "..."', _PLANNER_SYSTEM_PROMPT)
        ok1, _ = validate_proposed_action({"action": "scroll_desktop", "arguments": {"direction": "down", "amount": 5}})
        ok2, _ = validate_proposed_action({"action": "window_control", "arguments": {"action": "switch", "target": "Chrome"}})
        self.assertTrue(ok1)
        self.assertTrue(ok2)

    def test_h2_capture_screen_accepts_max_dimension_and_quality(self):
        buf = io.BytesIO()
        Image.new("RGB", (640, 480), color=(10, 20, 30)).save(buf, format="JPEG")
        cap = MagicMock(return_value={"bytes": buf.getvalue(), "screen_width": 640, "screen_height": 480})
        g = HybridGroundingEngine(capture_fn=cap)
        meta = g._capture_screen(prefer_active_monitor=True, max_dimension=1024, quality=65)
        self.assertEqual(meta["image_width"], 640)
        self.assertEqual(meta["image_height"], 480)
        cap.assert_called_once_with(max_dimension=1024, quality=65, prefer_active_monitor=True)

    def test_h3_google_chrome_and_compound_queries_not_hijacked(self):
        act_chrome = match_skycore_reflex("google chrome")
        self.assertIsNotNone(act_chrome)
        self.assertEqual(act_chrome.action, "open_app")
        self.assertEqual(act_chrome.arguments, {"app": "chrome"})

        # Compound search + action must fall back to AI planner
        self.assertIsNone(match_skycore_reflex("search google for python and summarize it"))
        self.assertIsNone(match_skycore_reflex("play lo-fi on youtube and set volume to 50"))

    def test_l2_urls_with_and_or_plus_still_open_fast(self):
        act = match_skycore_reflex("open github.com/org/this-and-that")
        self.assertIsNotNone(act)
        self.assertEqual(act.action, "open_url")
        self.assertEqual(act.arguments, {"url": "https://github.com/org/this-and-that"})

    def test_h5_failed_1step_reflex_aborts_instead_of_completed(self):
        broker = MagicMock()
        broker.execute.return_value = {"ok": False, "verified": False, "message": "Could not open app."}
        gate = SkySafetyGate(broker=broker, permission_manager=MagicMock())
        engine = SkyCoreEngine(
            safety_gate=gate,
            config=SkyTaskConfig(max_steps=1, enable_emergency_stop=False, enable_takeover_detection=False),
        )
        snap = engine.run_task(
            "Open Notepad",
            [SkyAction(action="open_app", arguments={"app": "notepad"})],
            observer=lambda _s: {},
            config=SkyTaskConfig(max_steps=1, enable_emergency_stop=False, enable_takeover_detection=False),
        )
        self.assertEqual(snap.state, SkyState.ABORTED)
        self.assertIn("Could not open app.", snap.abort_reason)

    def test_m6_gemini_rate_limit_classification_no_false_positive(self):
        self.assertNotEqual(
            GeminiProvider._classify_error(RuntimeError("generate_content failed unexpectedly")),
            ProviderErrorKind.RATE_LIMIT,
        )
        self.assertEqual(
            GeminiProvider._classify_error(RuntimeError("HTTP 429 Too Many Requests")),
            ProviderErrorKind.RATE_LIMIT,
        )

    def test_m9_downscale_updates_stale_image_dimensions_when_small(self):
        buf = io.BytesIO()
        Image.new("RGB", (640, 360), color=(5, 5, 5)).save(buf, format="JPEG")
        _out, meta = downscale_vision_snapshot(
            buf.getvalue(),
            {"screen_width": 1920, "screen_height": 1080, "image_width": 1920, "image_height": 1080},
            max_dimension=1024,
        )
        self.assertEqual(meta["image_width"], 640)
        self.assertEqual(meta["image_height"], 360)

    def test_m10_volume_delta_and_optional_the_in_router(self):
        act = match_skycore_reflex("increase the volume by 25%")
        self.assertIsNotNone(act)
        self.assertEqual(act.action, "volume_control")
        self.assertEqual(act.arguments.get("action"), "up")
        self.assertEqual(act.arguments.get("amount"), 25)

        act2 = match_skycore_reflex("unmute the audio")
        self.assertIsNotNone(act2)
        self.assertEqual(act2.action, "volume_control")
        self.assertEqual(act2.arguments.get("action"), "unmute")

    def test_l1_multiword_shell_shortcuts_filtered(self):
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "Cygwin Terminal.lnk").write_bytes(b"")
            (root / "MSYS2 Bash.lnk").write_bytes(b"")
            (root / "Anaconda Prompt.lnk").write_bytes(b"")
            (root / "Blender.lnk").write_bytes(b"")
            found = discover_installed_start_menu_apps(extra_dirs=[root])
            self.assertEqual(found, {"blender": "Blender"})

    def test_l5_parse_skycore_trigger_strips_leading_and(self):
        import pc_assistant
        kind, goal = pc_assistant.parse_skycore_trigger("Switch to Ultra Mode and open Notepad", skycore_active=False)
        self.assertEqual(kind, "run")
        self.assertEqual(goal, "open Notepad")

    def test_open_file_and_optional_the_in_reflex_and_router(self):
        act_pdf = match_skycore_reflex("open resume.pdf")
        self.assertIsNotNone(act_pdf)
        self.assertEqual(act_pdf.action, "open_file")
        self.assertEqual(act_pdf.arguments, {"path": "resume.pdf"})

        act_spoken = match_skycore_reflex("open machine learning pdf")
        self.assertIsNotNone(act_spoken)
        self.assertEqual(act_spoken.action, "open_file")
        self.assertEqual(act_spoken.arguments, {"path": "machine learning pdf"})

        act_the_app = match_skycore_reflex("open the notepad")
        self.assertIsNotNone(act_the_app)
        self.assertEqual(act_the_app.action, "open_app")
        self.assertEqual(act_the_app.arguments, {"app": "notepad"})

        act_the_dir = match_skycore_reflex("open the downloads folder")
        self.assertIsNotNone(act_the_dir)
        self.assertEqual(act_the_dir.action, "open_folder")
        self.assertEqual(act_the_dir.arguments, {"path": "downloads"})

        # Executable extensions must NEVER match open_file reflex
        self.assertIsNone(match_skycore_reflex("open payload.exe"))
        self.assertIsNone(match_skycore_reflex("open script.ps1"))

    def test_find_user_file_scans_subfolders_and_open_app_redirects_csv(self):
        import tempfile
        from pathlib import Path
        from unittest.mock import patch
        from nova.tools import app_launcher

        with tempfile.TemporaryDirectory() as td:
            sub = Path(td) / "College"
            sub.mkdir()
            target = sub / "quantum_notes.pdf"
            target.write_text("notes", encoding="utf-8")
            with patch.object(app_launcher, "_get_open_explorer_folders", return_value=[Path(td)]):
                found = app_launcher._find_user_file("quantum_notes.pdf")
                self.assertEqual(found, target)

        with patch.object(app_launcher, "open_file", return_value={"ok": True, "path": "data.csv"}) as m_of:
            res = app_launcher.open_app("data.csv")
            self.assertTrue(res["ok"])
            m_of.assert_called_once_with(path="data.csv")


if __name__ == "__main__":
    unittest.main()
