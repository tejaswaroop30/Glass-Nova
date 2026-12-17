"""Unit tests for nova.skycore.grounding (UIA discovery, Set-of-Mark, DPI/multi-monitor, stale rejection)."""
from __future__ import annotations

import io
import unittest
from PIL import Image

from nova.skycore import (
    BoundingRect,
    GroundingSource,
    HybridGroundingEngine,
    UIA_PATTERN_IDS,
    annotate_set_of_mark,
)


def _make_jpeg_bytes(w: int = 1280, h: int = 720, color=(20, 30, 45)) -> bytes:
    img = Image.new("RGB", (w, h), color=color)
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=80)
    return buf.getvalue()


class FakeClock:
    def __init__(self, start: float = 500.0):
        self.t = float(start)

    def __call__(self) -> float:
        return self.t

    def advance(self, dt: float) -> None:
        self.t += dt


class TestSkyCoreGrounding(unittest.TestCase):
    def test_multi_monitor_and_dpi_bounding_rect_to_image_coords(self):
        # Secondary monitor positioned to the left of primary (origin_x=-1920), 2560x1440 scaled to 1280x720 (0.5x)
        meta = {
            "screen_width": 2560,
            "screen_height": 1440,
            "image_width": 1280,
            "image_height": 720,
            "origin_x": -1920,
            "origin_y": 100,
            "dpi_scale": 1.5,
        }
        rect = BoundingRect(left=-1720, top=300, right=-1520, bottom=400)
        x1, y1, x2, y2 = rect.to_image_coords(meta)
        # (-1720 - (-1920)) * 0.5 = 100; (300 - 100) * 0.5 = 100; width 200*0.5=100; height 100*0.5=50
        self.assertEqual((x1, y1, x2, y2), (100, 100, 200, 150))

    def test_uia_discovery_hybrid_fusion_and_set_of_mark_mapping(self):
        raw_jpg = _make_jpeg_bytes(1280, 720)
        meta = {
            "bytes": raw_jpg,
            "screen_width": 1920,
            "screen_height": 1080,
            "image_width": 1280,
            "image_height": 720,
            "origin_x": 0,
            "origin_y": 0,
            "dpi_scale": 1.25,
            "active_window": "Quiz - Edge",
        }
        fake_elem = object()

        def _uia_discover(hwnd, _meta, _max):
            return [
                {
                    "name": "Option B",
                    "control_type": "RadioButton",
                    "rect": BoundingRect(100, 200, 300, 250),
                    "hwnd": hwnd,
                    "uia_runtime_id": (42, 7),
                    "automation_id": "opt_b",
                    "patterns": frozenset({"SelectionItemPattern", "InvokePattern"}),
                    "uia_element": fake_elem,
                    "confidence": 1.0,
                },
                {
                    "name": "Next",
                    "control_type": "Button",
                    "rect": BoundingRect(800, 600, 920, 650),
                    "hwnd": hwnd,
                    "uia_runtime_id": (42, 8),
                    "automation_id": "btn_next",
                    "patterns": frozenset({"InvokePattern"}),
                    "uia_element": fake_elem,
                    "confidence": 1.0,
                },
            ]

        def _vision_discover(_bytes, _meta):
            return [
                # Overlaps Option B -> should fuse as HYBRID
                {"name": "Option B", "control_type": "RadioButton", "rect": (105, 202, 295, 248), "confidence": 0.95},
                # Unmatched visual-only icon -> should become VISION target #3
                {"name": "Help Icon", "control_type": "Button", "rect": (1700, 50, 1750, 100), "confidence": 0.82},
            ]

        engine = HybridGroundingEngine(
            capture_fn=lambda **kw: meta,
            uia_discover_fn=_uia_discover,
            vision_targets_fn=_vision_discover,
            active_hwnd_fn=lambda: 9991,
        )
        obs = engine.observe(annotate=True)

        self.assertEqual(len(obs.targets), 3)
        self.assertEqual(obs.hwnd, 9991)
        self.assertTrue(obs.annotated_image_bytes)
        self.assertNotEqual(obs.annotated_image_bytes, raw_jpg)  # Set-of-Mark boxes were rendered

        # Target 1 fused UIA + Vision -> HYBRID
        t1 = obs.resolve_target(1)
        self.assertIsNotNone(t1)
        self.assertEqual(t1.target_id, "t1")
        self.assertEqual(t1.source, GroundingSource.HYBRID)
        self.assertIn("SelectionItemPattern", t1.patterns)
        self.assertEqual(obs.resolve_target("#1"), t1)
        self.assertEqual(obs.resolve_target("t1"), t1)

        # Target 2 -> UIA
        t2 = obs.resolve_target("t2")
        self.assertEqual(t2.source, GroundingSource.UIA)
        self.assertEqual(t2.patterns, frozenset({"InvokePattern"}))

        # Target 3 -> VISION only
        t3 = obs.resolve_target(3)
        self.assertEqual(t3.source, GroundingSource.VISION)
        self.assertFalse(t3.supports_background_uia)

        # Prompt summary includes markers and never crashes
        summary = obs.to_prompt_summary()
        self.assertIn("#1", summary)
        self.assertIn("Option B", summary)

    def test_stale_and_ungrounded_target_references_are_rejected(self):
        clk = FakeClock()
        jpg1 = _make_jpeg_bytes(color=(10, 20, 30))
        jpg2 = _make_jpeg_bytes(color=(80, 90, 100))
        current_jpg = [jpg1]

        def _cap(**_kw):
            return {
                "bytes": current_jpg[0],
                "screen_width": 1280,
                "screen_height": 720,
                "image_width": 1280,
                "image_height": 720,
                "origin_x": 0,
                "origin_y": 0,
                "active_window": "App",
            }

        engine = HybridGroundingEngine(
            capture_fn=_cap,
            uia_discover_fn=lambda h, m, n: [
                {"name": "Save", "control_type": "Button", "rect": (10, 10, 90, 40), "hwnd": h, "patterns": {"InvokePattern"}, "uia_element": object()}
            ],
            active_hwnd_fn=lambda: 123,
            stale_ttl_s=10.0,
            clock=clk,
        )

        # Before any observation -> rejected
        t, err = engine.validate_target("t1")
        self.assertIsNone(t)
        self.assertIn("no active observation", err.lower())

        obs1 = engine.observe(annotate=False)
        # Valid reference succeeds
        t_ok, err_ok = engine.validate_target("t1", observation_id=obs1.observation_id)
        self.assertIsNotNone(t_ok)
        self.assertIsNone(err_ok)

        # Hallucinated / unknown model ID -> rejected
        t_bad, err_bad = engine.validate_target("t99", observation_id=obs1.observation_id)
        self.assertIsNone(t_bad)
        self.assertIn("unknown", err_bad.lower())

        # Screen fingerprint change -> rejected
        t_fp, err_fp = engine.validate_target("t1", observation_id=obs1.observation_id, current_screen_fingerprint="different_hash")
        self.assertIsNone(t_fp)
        self.assertIn("screen changed", err_fp.lower())

        # TTL expiry -> rejected
        clk.advance(12.0)
        t_ttl, err_ttl = engine.validate_target("t1", observation_id=obs1.observation_id)
        self.assertIsNone(t_ttl)
        self.assertIn("stale observation", err_ttl.lower())

        # New observation supersedes obs1 -> old observation_id rejected
        current_jpg[0] = jpg2
        obs2 = engine.observe(annotate=False)
        t_old, err_old = engine.validate_target("t1", observation_id=obs1.observation_id)
        self.assertIsNone(t_old)
        self.assertIn("superseded", err_old.lower())
        t_new, err_new = engine.validate_target("t1", observation_id=obs2.observation_id)
        self.assertIsNotNone(t_new)
        self.assertIsNone(err_new)

    def test_hung_uia_discovery_bounded_and_abortable(self):
        import threading
        import time

        jpg = _make_jpeg_bytes()

        def _cap(**_kw):
            return {
                "bytes": jpg,
                "screen_width": 1280,
                "screen_height": 720,
                "image_width": 1280,
                "image_height": 720,
                "origin_x": 0,
                "origin_y": 0,
                "active_window": "FrozenApp",
            }

        def _hanging_discover(_h, _m, _n):
            time.sleep(5.0)
            return [{"name": "Never", "control_type": "Button", "rect": (10, 10, 50, 40)}]

        # 1. Timeout bounds hung discovery quickly without blocking
        engine = HybridGroundingEngine(
            capture_fn=_cap,
            uia_discover_fn=_hanging_discover,
            active_hwnd_fn=lambda: 777,
            uia_timeout_s=0.15,
            is_window_hung_fn=lambda _h: False,
        )
        t0 = time.monotonic()
        obs = engine.observe(annotate=False)
        elapsed = time.monotonic() - t0
        self.assertLess(elapsed, 1.0)
        self.assertEqual(obs.targets, [])

        # 2. Abort event unblocks hung discovery immediately
        abort_evt = threading.Event()
        timer = threading.Timer(0.05, abort_evt.set)
        timer.start()
        try:
            t1 = time.monotonic()
            obs2 = engine.observe(annotate=False, abort_event=abort_evt)
            elapsed2 = time.monotonic() - t1
        finally:
            timer.cancel()
        self.assertLess(elapsed2, 0.5)
        self.assertEqual(obs2.targets, [])

        # 3. Pre-detected hung window skips UIA discovery altogether
        called = []
        engine_hung = HybridGroundingEngine(
            capture_fn=_cap,
            uia_discover_fn=lambda h, m, n: called.append(h) or [],
            active_hwnd_fn=lambda: 888,
            is_window_hung_fn=lambda _h: True,
        )
        engine_hung.observe(annotate=False)
        self.assertEqual(called, [])


if __name__ == "__main__":
    unittest.main()
