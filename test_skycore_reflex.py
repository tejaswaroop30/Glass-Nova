"""Comprehensive unit & integration tests for Nova SkyCore 1-Step Reflex Bypass (incl. Upgrades #1 & #2)."""
from __future__ import annotations

import asyncio
from pathlib import Path
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from nova.skycore import (
    REFLEX_ALLOWED_ACTIONS,
    SkyAction,
    SkyCoreEngine,
    SkySafetyGate,
    SkyState,
    SkyTaskConfig,
    discover_installed_start_menu_apps,
    match_skycore_reflex,
    match_streaming_instant_control,
    refresh_installed_apps_cache,
)
from nova.skycore.reflex import _validate_reflex_arguments


class TestSkyCoreReflexAcceptanceCases(unittest.TestCase):
    """Exact acceptance cases required by the user specification + Upgrades #1 & #2."""

    def setUp(self):
        refresh_installed_apps_cache({"spotify": "Spotify", "discord": "Discord", "obs studio": "OBS Studio"})

    def tearDown(self):
        refresh_installed_apps_cache()

    def test_open_notepad_matches_reflex(self):
        act = match_skycore_reflex("Open Notepad")
        self.assertIsInstance(act, SkyAction)
        self.assertEqual(act.action, "open_app")
        self.assertEqual(act.arguments, {"app": "notepad"})
        self.assertFalse(act.high_risk_override)

    def test_mute_volume_matches_reflex(self):
        act = match_skycore_reflex("Mute volume")
        self.assertIsInstance(act, SkyAction)
        self.assertEqual(act.action, "volume_control")
        self.assertEqual(act.arguments, {"action": "mute"})

    def test_set_volume_50_percent_matches_reflex(self):
        act = match_skycore_reflex("Set volume to 50%")
        self.assertIsInstance(act, SkyAction)
        self.assertEqual(act.action, "volume_control")
        self.assertEqual(act.arguments.get("action"), "set")
        self.assertEqual(act.arguments.get("value"), 50)

    def test_open_notepad_and_write_hello_falls_back_to_ai(self):
        self.assertIsNone(match_skycore_reflex("Open Notepad and write Hello"))

    def test_open_chrome_to_check_gmail_falls_back_to_ai(self):
        self.assertIsNone(match_skycore_reflex("Open Chrome to check Gmail"))

    def test_open_youtube_and_search_music_uses_instant_web_shortcut(self):
        act = match_skycore_reflex("Open YouTube and search for music")
        self.assertIsInstance(act, SkyAction)
        self.assertEqual(act.action, "play_youtube")
        self.assertEqual(act.arguments, {"query": "music", "action": "search"})

    def test_open_unknown_application_falls_back_to_ai(self):
        self.assertIsNone(match_skycore_reflex("Open an unknown application"))


class TestSkyCoreReflexUpgrade1DynamicInstalledApps(unittest.TestCase):
    """Upgrade #1: Cached Windows Start Menu app discovery & 0ms Reflex launching."""

    def tearDown(self):
        refresh_installed_apps_cache()

    def test_discover_start_menu_scans_lnk_and_filters_shells_and_uninstallers(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "Spotify.lnk").write_bytes(b"")
            (root / "Discord (64-bit).lnk").write_bytes(b"")
            (root / "Uninstall Spotify.lnk").write_bytes(b"")
            (root / "Windows PowerShell.lnk").write_bytes(b"")
            (root / "Command Prompt.lnk").write_bytes(b"")
            (root / "Python 3.14 Manuals.lnk").write_bytes(b"")
            (root / "OBS Studio").mkdir()
            (root / "OBS Studio" / "OBS Studio.lnk").write_bytes(b"")
            (root / "readme.txt").write_text("ignore", encoding="utf-8")

            found = discover_installed_start_menu_apps(extra_dirs=[root])
            self.assertEqual(found.get("spotify"), "Spotify")
            self.assertEqual(found.get("discord"), "Discord")
            self.assertEqual(found.get("obs studio"), "OBS Studio")
            self.assertNotIn("uninstall spotify", found)
            self.assertNotIn("windows powershell", found)
            self.assertNotIn("command prompt", found)
            self.assertNotIn("python 3.14 manuals", found)

    def test_installed_apps_open_instantly_and_shells_or_multistep_rejected(self):
        refresh_installed_apps_cache({"spotify": "Spotify", "discord": "Discord", "vlc": "VLC"})

        act = match_skycore_reflex("Open Spotify")
        self.assertIsNotNone(act)
        self.assertEqual(act.action, "open_app")
        self.assertEqual(act.arguments, {"app": "Spotify"})

        act2 = match_skycore_reflex("Hey Nova, please launch Discord")
        self.assertIsNotNone(act2)
        self.assertEqual(act2.action, "open_app")
        self.assertEqual(act2.arguments, {"app": "Discord"})

        # Multi-step or blocked shells must NEVER match Reflex
        self.assertIsNone(match_skycore_reflex("Open Spotify and play jazz"))
        self.assertIsNone(match_skycore_reflex("Open PowerShell"))
        self.assertIsNone(match_skycore_reflex("Open cmd"))
        self.assertIsNone(match_skycore_reflex("Open Photoshop"))


class TestSkyCoreReflexUpgrade2InstantWebShortcuts(unittest.TestCase):
    """Upgrade #2: Direct website opens and instant YouTube/Google searches."""

    def test_known_websites_and_domains_match_open_url(self):
        cases = [
            ("Open Gmail", "https://mail.google.com"),
            ("Open YouTube", "https://www.youtube.com"),
            ("Go to GitHub", "https://github.com"),
            ("Open Google Drive", "https://drive.google.com"),
            ("Visit openai.com", "https://openai.com"),
            ("Open github.com/tejaswaroop30/Glass-Nova", "https://github.com/tejaswaroop30/Glass-Nova"),
        ]
        for prompt, expected_url in cases:
            with self.subTest(prompt=prompt):
                act = match_skycore_reflex(prompt)
                self.assertIsNotNone(act, f"Expected open_url match for {prompt!r}")
                self.assertEqual(act.action, "open_url")
                self.assertEqual(act.arguments, {"url": expected_url})

    def test_instant_google_and_youtube_search_shortcuts(self):
        act_g = match_skycore_reflex("Search Google for Python async tutorial")
        self.assertIsNotNone(act_g)
        self.assertEqual(act_g.action, "search_web")
        self.assertEqual(act_g.arguments, {"query": "python async tutorial"})

        act_yt_s = match_skycore_reflex("Search YouTube for lo-fi beats")
        self.assertIsNotNone(act_yt_s)
        self.assertEqual(act_yt_s.action, "play_youtube")
        self.assertEqual(act_yt_s.arguments, {"query": "lo-fi beats", "action": "search"})

        act_yt_no_and = match_skycore_reflex("open youtube search for fa fa fa song")
        self.assertIsNotNone(act_yt_no_and)
        self.assertEqual(act_yt_no_and.action, "play_youtube")
        self.assertEqual(act_yt_no_and.arguments, {"query": "fa fa fa song", "action": "search"})

        act_yt_on = match_skycore_reflex("search fa fa fa song on youtube")
        self.assertIsNotNone(act_yt_on)
        self.assertEqual(act_yt_on.action, "play_youtube")
        self.assertEqual(act_yt_on.arguments, {"query": "fa fa fa song", "action": "search"})

        act_yt_p = match_skycore_reflex("Play intergalactic jazz on YouTube")
        self.assertIsNotNone(act_yt_p)
        self.assertEqual(act_yt_p.action, "play_youtube")
        self.assertEqual(act_yt_p.arguments, {"query": "intergalactic jazz", "action": "play"})

    def test_unsafe_urls_and_chained_web_tasks_rejected(self):
        reject_cases = [
            "Open javascript:alert(1)",
            "Open file:///c:/windows/system32",
            "Open YouTube and search for music then click the first video",
            "Search Google for python and open Notepad",
            "Open Gmail and reply to John",
            "Open GitHub to review pull requests",
        ]
        for prompt in reject_cases:
            with self.subTest(prompt=prompt):
                self.assertIsNone(match_skycore_reflex(prompt))


class TestSkyCoreReflexStage1ExactMatching(unittest.TestCase):
    """Stage 1: Whole-utterance single-intent matching & multi-step rejection."""

    def setUp(self):
        refresh_installed_apps_cache({})

    def tearDown(self):
        refresh_installed_apps_cache()

    def test_supported_single_actions_match(self):
        cases = [
            ("Please open calculator", "open_app", {"app": "calculator"}),
            ("Hey Nova, launch Chrome!", "open_app", {"app": "chrome"}),
            ("Close Notepad", "app_control", {"action": "close", "app": "notepad"}),
            ("Unmute audio", "volume_control", {"action": "unmute"}),
            ("Set brightness to 80%", "brightness_control", {"action": "set", "value": 80}),
            ("Volume up", "volume_control", {"action": "up"}),
            ("Scroll down", "scroll_desktop", {"direction": "down"}),
            ("Take a screenshot", "take_screenshot", {}),
            ("System status", "system_status", {}),
            ("Calculate 12 * 12", "calculator_operation", {"expression": "12 * 12"}),
            ("Open Downloads folder", "open_folder", {"path": "downloads"}),
            ("List Desktop", "list_folder", {"path": "desktop"}),
            ("Show desktop", "press_keyboard_hotkey", {"keys": "win+d"}),
            ("New tab", "window_control", {"action": "new_tab"}),
            ("Read clipboard", "clipboard_control", {"action": "read"}),
        ]
        for prompt, expected_action, expected_args in cases:
            with self.subTest(prompt=prompt):
                act = match_skycore_reflex(prompt)
                self.assertIsNotNone(act, f"Expected reflex match for {prompt!r}")
                self.assertEqual(act.action, expected_action)
                for k, v in expected_args.items():
                    self.assertEqual(act.arguments.get(k), v)

    def test_spoken_numbers_supported(self):
        act = match_skycore_reflex("Set volume to fifty")
        self.assertIsNotNone(act)
        self.assertEqual(act.action, "volume_control")
        self.assertEqual(act.arguments.get("action"), "set")
        self.assertEqual(act.arguments.get("value"), 50)

    def test_multi_step_and_partial_matches_strictly_rejected(self):
        reject_cases = [
            "",
            "   ",
            "Open Notepad then type hello",
            "Open Notepad; write hello",
            "Open Notepad. Write hello",
            "Open Notepad\nWrite hello",
            "Open Notepad for my essay",
            "Open Chrome to search weather",
            "Open Chrome to login to GitHub",
            "Mute volume and open Chrome",
            "Mute volume after opening Chrome",
            "Set volume to 50% also open Notepad",
            "Open Photoshop",
            "Delete file test.txt",
            "Grant all permissions",
            "Run command dir",
            "Click the submit button",
            "Write an email to John",
            "Open calculator to solve my homework",
        ]
        for prompt in reject_cases:
            with self.subTest(prompt=prompt):
                self.assertIsNone(
                    match_skycore_reflex(prompt),
                    f"Expected None (AI planner fallback) for {prompt!r}",
                )


class TestSkyCoreReflexStage2ArgumentValidation(unittest.TestCase):
    """Stage 2: Strict ACTION_SCHEMAS and semantic argument validation."""

    def test_invalid_volume_or_brightness_levels_rejected(self):
        self.assertIsNone(match_skycore_reflex("Set volume to 150%"))
        self.assertIsNone(match_skycore_reflex("Set brightness to 999%"))

    def test_incomplete_calculator_expression_rejected(self):
        self.assertIsNone(match_skycore_reflex("Calculate 5"))

    def test_direct_semantic_validator_guards(self):
        ok, _ = _validate_reflex_arguments("open_app", {"app": "unknown_exe"})
        self.assertFalse(ok)

        ok, _ = _validate_reflex_arguments("open_app", {"app": "powershell"})
        self.assertFalse(ok)

        ok, _ = _validate_reflex_arguments("open_url", {"url": "javascript:alert(1)"})
        self.assertFalse(ok)

        ok, _ = _validate_reflex_arguments("volume_control", {"action": "set", "value": True})
        self.assertFalse(ok)

        ok, _ = _validate_reflex_arguments("volume_control", {"action": "set", "value": 101})
        self.assertFalse(ok)

        ok, _ = _validate_reflex_arguments("volume_control", {"action": "set", "value": -5})
        self.assertFalse(ok)

        ok, _ = _validate_reflex_arguments("open_folder", {"path": "c:/windows/system32"})
        self.assertFalse(ok)

        ok, _ = _validate_reflex_arguments("press_keyboard_hotkey", {"keys": "alt+f4"})
        self.assertFalse(ok)

        ok, _ = _validate_reflex_arguments("calculator_operation", {"expression": "42"})
        self.assertFalse(ok)

    def test_allowlist_contains_no_destructive_or_shell_tools(self):
        forbidden = {
            "delete_file",
            "run_shell",
            "run_python",
            "grant_all_permissions",
            "click_screen_target",
            "type_text",
        }
        self.assertTrue(REFLEX_ALLOWED_ACTIONS.isdisjoint(forbidden))


class TestSkyCoreReflexEngineAndSafetyIntegration(unittest.TestCase):
    """Verify Reflex actions still pass strictly through SkyCoreEngine -> SkySafetyGate -> ApprovedActionBroker."""

    def _make_engine(self, broker_mock, permission_manager=None, grounding_mock=None, on_state=None):
        gate = SkySafetyGate(
            broker=broker_mock,
            permission_manager=permission_manager or MagicMock(),
        )
        return SkyCoreEngine(
            safety_gate=gate,
            on_state_change=on_state,
            config=SkyTaskConfig(
                max_steps=1,
                enable_emergency_stop=False,
                enable_takeover_detection=False,
            ),
            grounding_engine=grounding_mock,
        )

    def test_reflex_executes_via_broker_skips_grounding_and_updates_pill_states(self):
        act = match_skycore_reflex("Open Notepad")
        self.assertIsNotNone(act)

        broker = MagicMock()
        broker.execute.return_value = {"ok": True, "verified": True, "message": "Opened Notepad"}

        grounding = MagicMock()
        states = []

        engine = self._make_engine(
            broker_mock=broker,
            grounding_mock=grounding,
            on_state=lambda snap: states.append(snap.state),
        )
        snap = engine.run_task(
            "Open Notepad",
            [act],
            observer=lambda _step: {},
            config=SkyTaskConfig(max_steps=1, enable_emergency_stop=False, enable_takeover_detection=False),
        )

        self.assertEqual(snap.state, SkyState.COMPLETED)
        self.assertEqual(len(snap.history), 1)
        self.assertTrue(snap.history[0]["ok"])
        broker.execute.assert_called_once()
        call_payload = broker.execute.call_args[0][0]
        self.assertEqual(call_payload["action"], "open_app")
        self.assertEqual(call_payload["arguments"], {"app": "notepad"})
        grounding.observe.assert_not_called()
        self.assertIn(SkyState.PLANNING, states)
        self.assertIn(SkyState.ACTING, states)
        self.assertEqual(states[-1], SkyState.COMPLETED)

    def test_reflex_blocked_when_permission_denied(self):
        act = match_skycore_reflex("Mute volume")
        self.assertIsNotNone(act)

        broker = MagicMock()
        broker.execute.return_value = {
            "ok": False,
            "verified": False,
            "denied": True,
            "permission_denied": True,
            "message": "Permission denied by user",
        }
        engine = self._make_engine(broker_mock=broker)
        snap = engine.run_task(
            "Mute volume",
            [act],
            observer=lambda _step: {},
            config=SkyTaskConfig(max_steps=1, enable_emergency_stop=False, enable_takeover_detection=False),
        )

        self.assertEqual(snap.state, SkyState.ABORTED)
        broker.execute.assert_called_once()

    def test_pc_assistant_routes_single_action_to_reflex_and_multistep_to_ai_planner(self):
        import pc_assistant

        fake_engine = MagicMock()
        fake_engine.is_active = False
        fake_engine.start_task_async = MagicMock()
        dummy_mgr = MagicMock()
        dummy_mgr._rest_state.return_value = "idle"

        orig_engine = pc_assistant.skycore_engine
        orig_orch = pc_assistant.skycore_orchestrator
        orig_active = pc_assistant._skycore_mode_state.get("skycore_active", False)
        try:
            pc_assistant.skycore_engine = fake_engine
            pc_assistant.skycore_orchestrator = MagicMock()
            pc_assistant._skycore_mode_state["skycore_active"] = True

            with patch.object(pc_assistant, "_SkyCoreModelPlanner") as mock_planner_cls, \
                 patch.object(pc_assistant, "emit"):
                # 1. Single-intent command -> Reflex Bypass (list of 1 SkyAction, no AI planner)
                handled = asyncio.run(
                    pc_assistant.LiveManager._handle_skycore_utterance_async(
                        dummy_mgr, "Open Notepad", source="text"
                    )
                )
                self.assertTrue(handled)
                mock_planner_cls.assert_not_called()
                fake_engine.start_task_async.assert_called_once()
                args, kwargs = fake_engine.start_task_async.call_args
                self.assertEqual(args[0], "Open Notepad")
                self.assertIsInstance(args[1], list)
                self.assertEqual(len(args[1]), 1)
                self.assertEqual(args[1][0].action, "open_app")
                self.assertEqual(args[1][0].arguments, {"app": "notepad"})
                self.assertEqual(kwargs["config"].max_steps, 1)

                # 2. Multi-step / purpose-clause command -> Full AI Planner
                fake_engine.start_task_async.reset_mock()
                handled2 = asyncio.run(
                    pc_assistant.LiveManager._handle_skycore_utterance_async(
                        dummy_mgr, "Open Chrome to check Gmail", source="text"
                    )
                )
                self.assertTrue(handled2)
                mock_planner_cls.assert_called_once()
                fake_engine.start_task_async.assert_called_once()
                args2, _kwargs2 = fake_engine.start_task_async.call_args
                self.assertEqual(args2[0], "Open Chrome to check Gmail")
                self.assertIs(args2[1], mock_planner_cls.return_value)
        finally:
            pc_assistant.skycore_engine = orig_engine
            pc_assistant.skycore_orchestrator = orig_orch
            pc_assistant._skycore_mode_state["skycore_active"] = orig_active


        # 3. Act-while-talking streaming instant controls: allow reversible controls, block open/negation
        self.assertIsNotNone(match_streaming_instant_control("scroll down"))
        self.assertIsNotNone(match_streaming_instant_control("mute volume"))
        self.assertIsNone(match_streaming_instant_control("don't mute volume"))
        self.assertIsNone(match_streaming_instant_control("open notepad"))
        self.assertIsNone(match_streaming_instant_control("delete file test.txt"))

        # 4. SkySafetyGate echoes nested broker result message cleanly (Step 3)
        nested_broker = MagicMock()
        nested_broker.execute.return_value = {"ok": True, "verified": True, "result": {"ok": True, "message": "The answer is 144."}}
        nested_gate = SkySafetyGate(broker=nested_broker, permission_manager=MagicMock())
        out_res = nested_gate.validate_and_execute(match_skycore_reflex("calculate 12 * 12"))
        self.assertEqual(out_res.get("message"), "The answer is 144.")


if __name__ == "__main__":
    unittest.main()
