"""Tests for Upgrade #4: Multi-Step Plan Batching (1-3 validated steps in 1 AI call)."""
from __future__ import annotations

import unittest
from unittest.mock import MagicMock

from nova.skycore import (
    SkyCoreEngine,
    SkyCoreModelPlanner,
    SkySafetyGate,
    SkyState,
    SkySteeringMessage,
    SkyStepRecord,
    SkyTaskConfig,
)
from nova.skycore.providers.base import ProviderResponse, validate_structured_plan


class TestUpgrade4MultiStepBatchPlanning(unittest.TestCase):
    def test_validate_structured_plan_accepts_3_step_batch_and_rejects_oversized_or_unsafe(self):
        payload = {
            "done": False,
            "thought": "Open Notepad, type Hello, and save",
            "actions": [
                {"action": "open_app", "arguments": {"app": "notepad"}, "description": "Open Notepad"},
                {"action": "type_text_into_ui", "arguments": {"text": "Hello"}, "description": "Type Hello"},
                {"action": "press_keyboard_hotkey", "arguments": {"keys": "ctrl+s"}, "description": "Save"},
            ],
        }
        validated, err = validate_structured_plan(payload)
        self.assertIsNone(err)
        self.assertEqual(len(validated["sky_actions"]), 3)
        self.assertEqual(validated["sky_action"].action, "open_app")

        # >3 actions rejected (fail-closed)
        oversized = dict(payload, actions=payload["actions"] + [{"action": "system_status", "arguments": {}}])
        v_over, err_over = validate_structured_plan(oversized)
        self.assertIsNone(v_over)
        self.assertIn("1 to 3", err_over)

        # Forbidden permission self-grant inside step 2 rejects entire batch
        unsafe = {
            "done": False,
            "actions": [
                {"action": "open_app", "arguments": {"app": "notepad"}},
                {"action": "manage_permission", "arguments": {"action": "grant"}},
            ],
        }
        v_unsafe, err_unsafe = validate_structured_plan(unsafe)
        self.assertIsNone(v_unsafe)
        self.assertIn("Unsafe model proposal", err_unsafe)

    def test_grounded_target_in_step2_is_truncated_to_prevent_stale_clicks(self):
        payload = {
            "done": False,
            "actions": [
                {"action": "click", "target_id": "t1", "interaction": "invoke"},
                {"action": "click", "target_id": "t2", "interaction": "invoke"},
            ],
        }
        validated, err = validate_structured_plan(payload)
        self.assertIsNone(err)
        # Only step 1 is kept; step 2 grounded target is truncated until screen is re-observed
        self.assertEqual(len(validated["sky_actions"]), 1)
        self.assertEqual(validated["sky_actions"][0].target_id, "t1")

    def test_engine_executes_2_step_batch_in_1_ai_call_and_1_observation(self):
        orch = MagicMock()
        orch.generate_json.side_effect = [
            ProviderResponse(
                ok=True,
                provider="gemini",
                model="gemini-2.5-flash",
                parsed_json={
                    "done": False,
                    "thought": "Open Notepad and type Hello",
                    "actions": [
                        {"action": "open_app", "arguments": {"app": "notepad"}, "description": "Open Notepad"},
                        {"action": "type_text_into_ui", "arguments": {"text": "Hello"}, "description": "Type Hello"},
                    ],
                },
            ),
            ProviderResponse(
                ok=True,
                provider="gemini",
                model="gemini-2.5-flash",
                parsed_json={"done": True, "thought": "Finished", "action": None},
            ),
        ]
        planner = SkyCoreModelPlanner(orchestrator=orch)

        grounding = MagicMock()
        fake_obs = MagicMock()
        fake_obs.observation_id = "obs_1"
        fake_obs.annotated_image_bytes = b""
        fake_obs.to_planner_payload.return_value = {
            "marker_map": {},
            "targets": [],
            "prompt_summary": "Window: Desktop",
            "screen_meta": {"uia_only": True},
        }
        grounding.observe.return_value = fake_obs

        perms = MagicMock()
        perms.request_permission.return_value = True
        broker = MagicMock()
        broker.execute.return_value = {"ok": True, "verified": True, "message": "Executed"}
        gate = SkySafetyGate(broker=broker, permission_manager=perms)
        engine = SkyCoreEngine(
            safety_gate=gate,
            grounding_engine=grounding,
            config=SkyTaskConfig(max_steps=5, enable_emergency_stop=False, enable_takeover_detection=False),
        )

        snap = engine.run_task("Open Notepad and write Hello", planner)
        self.assertEqual(snap.state, SkyState.COMPLETED)
        self.assertEqual(len(snap.history), 2)
        # Both steps executed through ApprovedActionBroker
        self.assertEqual(broker.execute.call_count, 2)
        self.assertEqual(broker.execute.call_args_list[0][0][0]["action"], "open_app")
        self.assertEqual(broker.execute.call_args_list[1][0][0]["action"], "type_text_into_ui")
        # Step 2 skipped both grounding.observe() and orch.generate_json() (only step 1 + final done check = 2 calls total, not 3)
        self.assertEqual(orch.generate_json.call_count, 2)
        self.assertEqual(grounding.observe.call_count, 2)

    def test_batch_flushes_immediately_on_failure_or_steering(self):
        orch = MagicMock()
        orch.generate_json.side_effect = [
            ProviderResponse(
                ok=True,
                provider="gemini",
                model="gemini-2.5-flash",
                parsed_json={
                    "done": False,
                    "actions": [
                        {"action": "open_app", "arguments": {"app": "notepad"}},
                        {"action": "type_text_into_ui", "arguments": {"text": "Hello"}},
                    ],
                },
            ),
            ProviderResponse(
                ok=True,
                provider="gemini",
                model="gemini-2.5-flash",
                parsed_json={"done": True, "thought": "Replanned after steering/failure", "action": None},
            ),
        ]
        planner = SkyCoreModelPlanner(orchestrator=orch)

        # Call 1 returns step 1 and queues step 2
        a1 = planner("Open Notepad and write Hello", 1, [], [], {})
        self.assertEqual(a1.action, "open_app")
        self.assertTrue(planner.has_pending_batch)

        # Call 2 with user steering MUST flush queued step 2 and call AI planner
        a2 = planner("Open Notepad and write Hello", 2, [], [SkySteeringMessage(instruction="Actually stop")], {})
        self.assertIsNone(a2)
        self.assertFalse(planner.has_pending_batch)
        self.assertEqual(orch.generate_json.call_count, 2)

        # Verify flush on failed previous step
        orch.generate_json.side_effect = [
            ProviderResponse(
                ok=True,
                provider="gemini",
                model="gemini-2.5-flash",
                parsed_json={
                    "done": False,
                    "actions": [
                        {"action": "open_app", "arguments": {"app": "notepad"}},
                        {"action": "type_text_into_ui", "arguments": {"text": "Hello"}},
                    ],
                },
            ),
            ProviderResponse(
                ok=True,
                provider="gemini",
                model="gemini-2.5-flash",
                parsed_json={"done": True, "thought": "Recovered", "action": None},
            ),
        ]
        a3 = planner("Open Notepad and write Hello", 1, [], [], {})
        self.assertEqual(a3.action, "open_app")
        self.assertTrue(planner.has_pending_batch)
        failed_rec = SkyStepRecord(step_index=1, state=SkyState.VERIFYING, action="open_app", description="", ok=False, verified=False, message="Failed")
        a4 = planner("Open Notepad and write Hello", 2, [failed_rec], [], {})
        self.assertIsNone(a4)
        self.assertFalse(planner.has_pending_batch)


if __name__ == "__main__":
    unittest.main()
