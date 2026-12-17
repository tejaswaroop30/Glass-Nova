"""Tests for Upgrade #3 (UIA-First No-Screenshot Planning) and Upgrade #5 (1024px Downscaled Vision Snapshots)."""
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
    SkyCoreModelPlanner,
    SkySafetyGate,
    SkyState,
    SkyTaskConfig,
    downscale_vision_snapshot,
)
from nova.skycore.providers.base import ProviderResponse


def _make_jpeg_bytes(width: int, height: int, quality: int = 90) -> bytes:
    img = Image.new("RGB", (width, height), color=(30, 50, 90))
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=quality)
    return buf.getvalue()


def _sample_uia_targets(count: int = 4):
    return [
        {
            "name": f"Button {i}",
            "control_type": "Button",
            "rect": BoundingRect(100 * i, 100, 100 * i + 80, 140),
            "hwnd": 1234,
            "patterns": {"InvokePattern"},
            "uia_element": object(),
        }
        for i in range(1, count + 1)
    ]


class TestUpgrade3UIAFirstPlanning(unittest.TestCase):
    """Upgrade #3: Skip screenshots when UIA is rich, auto-fallback to vision when sparse/needed."""

    def test_uia_first_skips_screenshot_when_uia_targets_sufficient(self):
        capture_mock = MagicMock()
        grounding = HybridGroundingEngine(
            capture_fn=capture_mock,
            uia_discover_fn=lambda _hwnd, _meta, _max: _sample_uia_targets(4),
            active_hwnd_fn=lambda: 1234,
            is_window_hung_fn=lambda _h: False,
            uia_first=True,
            min_uia_targets=3,
        )

        obs = grounding.observe()
        capture_mock.assert_not_called()
        self.assertEqual(obs.annotated_image_bytes, b"")
        self.assertTrue(obs.screen_meta.get("uia_only"))
        self.assertEqual(len(obs.targets), 4)
        self.assertTrue(bool(obs.screen_fingerprint))

        # Stale/valid target resolution still works in UIA-only mode
        target, err = grounding.validate_target(1, observation_id=obs.observation_id)
        self.assertIsNone(err)
        self.assertIsNotNone(target)
        self.assertEqual(target.name, "Button 1")

    def test_uia_first_falls_back_to_1024px_vision_when_uia_sparse(self):
        raw_1080 = _make_jpeg_bytes(1920, 1080)
        capture_mock = MagicMock(
            return_value={
                "bytes": raw_1080,
                "active_window": "Canvas App",
                "screen_width": 1920,
                "screen_height": 1080,
                "image_width": 1920,
                "image_height": 1080,
                "origin_x": 0,
                "origin_y": 0,
            }
        )
        grounding = HybridGroundingEngine(
            capture_fn=capture_mock,
            uia_discover_fn=lambda _hwnd, _meta, _max: _sample_uia_targets(1),  # below min_uia_targets=3
            active_hwnd_fn=lambda: 1234,
            is_window_hung_fn=lambda _h: False,
            uia_first=True,
            min_uia_targets=3,
            vision_max_dimension=1024,
            vision_jpeg_quality=65,
        )

        obs = grounding.observe()
        capture_mock.assert_called_once()
        _, kwargs = capture_mock.call_args
        self.assertEqual(kwargs["max_dimension"], 1024)
        self.assertEqual(kwargs["quality"], 65)
        self.assertFalse(obs.screen_meta.get("uia_only"))
        self.assertEqual(obs.screen_meta.get("vision_fallback_reason"), "sparse_uia")
        self.assertTrue(len(obs.annotated_image_bytes) > 0)
        with Image.open(io.BytesIO(obs.annotated_image_bytes)) as img:
            self.assertLessEqual(max(img.size), 1024)

    def test_planner_sends_text_only_request_for_uia_only_observation(self):
        orch = MagicMock()
        orch.generate_json.return_value = ProviderResponse(
            ok=True,
            provider="gemini",
            model="gemini-2.5-flash",
            parsed_json={"done": True, "thought": "Done via UIA", "action": None},
        )
        planner = SkyCoreModelPlanner(orchestrator=orch)
        obs = {
            "observation_id": "obs_uia_1",
            "annotated_image_bytes": b"",
            "prompt_summary": "Observation obs_uia_1 | Window: Notepad",
            "planner_payload": {"screen_meta": {"uia_only": True}},
        }

        result = planner("Write Hello in Notepad", 1, [], [], obs)
        self.assertIsNone(result)
        orch.generate_json.assert_called_once()
        req = orch.generate_json.call_args[0][0]
        self.assertEqual(req.images, [])
        self.assertFalse(req.require_vision)
        self.assertIn("Fast UIA-only observation", req.prompt)

    def test_engine_forces_vision_on_visual_goals_and_after_failed_step_while_enforcing_permission(self):
        capture_mock = MagicMock(
            return_value={
                "bytes": _make_jpeg_bytes(1920, 1080),
                "active_window": "Browser",
                "screen_width": 1920,
                "screen_height": 1080,
                "image_width": 1920,
                "image_height": 1080,
                "origin_x": 0,
                "origin_y": 0,
            }
        )
        grounding = HybridGroundingEngine(
            capture_fn=capture_mock,
            uia_discover_fn=lambda _hwnd, _meta, _max: _sample_uia_targets(5),
            active_hwnd_fn=lambda: 1234,
            is_window_hung_fn=lambda _h: False,
            uia_first=True,
        )
        perms = MagicMock()
        perms.request_permission.return_value = True
        broker = MagicMock()
        broker.execute.return_value = {"ok": True, "verified": True, "message": "Done"}
        gate = SkySafetyGate(broker=broker, permission_manager=perms)
        engine = SkyCoreEngine(
            safety_gate=gate,
            grounding_engine=grounding,
            config=SkyTaskConfig(max_steps=2, enable_emergency_stop=False, enable_takeover_detection=False),
        )

        # 1. Visual goal ("View the question and select option B") MUST capture screenshot
        snap_vis = engine.run_task("View the question and select option B", lambda *a: None)
        self.assertEqual(snap_vis.state, SkyState.COMPLETED)
        self.assertEqual(capture_mock.call_count, 1)
        perms.request_permission.assert_called()

        # 2. Non-visual goal uses UIA-only on step 1 (0 screenshot captures), then falls back to vision on step 2 after failure
        capture_mock.reset_mock()
        broker.execute.side_effect = [
            {"ok": False, "verified": False, "message": "Target not found"},
            {"ok": True, "verified": True, "message": "Recovered"},
        ]
        actions = [
            SkyAction(action="open_app", arguments={"app": "notepad"}),
            SkyAction(action="open_app", arguments={"app": "notepad"}),
        ]
        snap_retry = engine.run_task(
            "Open Notepad and write Hello",
            actions,
            config=SkyTaskConfig(max_steps=2, enable_emergency_stop=False, enable_takeover_detection=False),
        )
        self.assertEqual(snap_retry.state, SkyState.COMPLETED)
        # Step 1 skipped screenshot; Step 2 fell back to vision after Step 1 failed -> exactly 1 capture
        self.assertEqual(capture_mock.call_count, 1)


class TestUpgrade5DownscaledVisionSnapshots(unittest.TestCase):
    """Upgrade #5: 1024px vision downscaling preserves exact multi-monitor & DPI coordinate mapping."""

    def test_downscale_4k_preserves_aspect_ratio_and_updates_meta(self):
        raw_4k = _make_jpeg_bytes(3840, 2160, quality=92)
        meta = {
            "screen_width": 3840,
            "screen_height": 2160,
            "image_width": 3840,
            "image_height": 2160,
            "origin_x": 1920,
            "origin_y": 0,
        }
        out_bytes, out_meta = downscale_vision_snapshot(raw_4k, meta, max_dimension=1024, quality=65)
        self.assertEqual(out_meta["image_width"], 1024)
        self.assertEqual(out_meta["image_height"], 576)
        self.assertEqual(out_meta["downscaled_from"], [3840, 2160])
        self.assertLess(len(out_bytes), len(raw_4k))

        # Verify physical coordinates on secondary monitor (origin_x=1920) map to exact center of 1024x576 image
        center_rect = BoundingRect(1920 + 1920 - 40, 1080 - 20, 1920 + 1920 + 40, 1080 + 20)
        x1, y1, x2, y2 = center_rect.to_image_coords(out_meta)
        cx = (x1 + x2) / 2.0
        cy = (y1 + y2) / 2.0
        self.assertAlmostEqual(cx, 512.0, delta=2.0)
        self.assertAlmostEqual(cy, 288.0, delta=2.0)

    def test_small_image_is_not_upscaled(self):
        raw_small = _make_jpeg_bytes(800, 600)
        out_bytes, out_meta = downscale_vision_snapshot(raw_small, {"screen_width": 800, "screen_height": 600}, max_dimension=1024)
        self.assertEqual(out_bytes, raw_small)
        self.assertEqual(out_meta["image_width"], 800)
        self.assertEqual(out_meta["image_height"], 600)


if __name__ == "__main__":
    unittest.main()
