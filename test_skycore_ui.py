"""Unit tests for Nova SkyCore Phase 4: Native PySide6 Screen Annotation Overlay & Floating Working Pill."""
from __future__ import annotations

import os
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QEvent, QPointF, Qt
from PySide6.QtGui import QMouseEvent
from PySide6.QtWidgets import QApplication

from nova.skycore import (
    BackgroundUIAExecutor,
    HybridGroundingEngine,
    SkyAction,
    SkyCoreAnnotationOverlay,
    SkyCoreEngine,
    SkyCoreWorkingPill,
    SkySafetyGate,
    SkyState,
    SkyTaskConfig,
    UIA_PATTERN_IDS,
)


def _get_qapp() -> QApplication:
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app


class TestSkyCoreVisualInterface(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = _get_qapp()

    def test_overlay_click_through_rendering_updates_and_clean_hide(self):
        overlay = SkyCoreAnnotationOverlay()
        try:
            flags = overlay.windowFlags()
            self.assertTrue(bool(flags & Qt.FramelessWindowHint))
            self.assertTrue(bool(flags & Qt.WindowStaysOnTopHint))
            self.assertTrue(bool(flags & Qt.WindowTransparentForInput))
            self.assertTrue(bool(flags & Qt.WindowDoesNotAcceptFocus))
            self.assertTrue(overlay.testAttribute(Qt.WA_TranslucentBackground))
            self.assertTrue(overlay.testAttribute(Qt.WA_TransparentForMouseEvents))

            # Receives observation targets and renders
            overlay.handle_overlay_event({
                "kind": "observation",
                "observation_id": "obs_ui1",
                "targets": [
                    {"target_id": "t1", "marker_id": 1, "name": "Save", "source": "uia", "rect": {"left": 100, "top": 120, "right": 220, "bottom": 160}},
                    {"target_id": "t2", "marker_id": 2, "name": "Canvas", "source": "vision", "rect": {"left": 300, "top": 200, "right": 420, "bottom": 260}},
                ],
            })
            self.assertEqual(overlay.target_count, 2)
            self.assertTrue(overlay.isVisible())

            # Highlights active target & interaction status, and paints without error
            overlay.handle_overlay_event({
                "kind": "active_target",
                "target_id": "t1",
                "marker_id": 1,
                "status": "Acting: Click Save",
            })
            self.assertEqual(overlay.active_target_id, "t1")
            self.assertEqual(overlay.active_marker_id, 1)
            self.assertIn("Save", overlay.status_text)
            pix = overlay.grab()
            self.assertFalse(pix.isNull())

            # Disappears cleanly on PAUSED, COMPLETED, and ABORTED
            for terminal in ("PAUSED", "COMPLETED", "ABORTED"):
                overlay.handle_overlay_event({
                    "kind": "observation",
                    "observation_id": "obs_ui2",
                    "targets": [{"target_id": "t1", "marker_id": 1, "rect": {"left": 10, "top": 10, "right": 60, "bottom": 40}}],
                })
                self.assertTrue(overlay.isVisible())
                overlay.handle_skycore_state({"state": terminal})
                self.assertFalse(overlay.isVisible())
                self.assertEqual(overlay.target_count, 0)
        finally:
            overlay.close()

    def test_floating_working_pill_controls_steering_and_dragging(self):
        pill = SkyCoreWorkingPill(auto_hide_ms=5000)
        try:
            flags = pill.windowFlags()
            self.assertTrue(bool(flags & Qt.FramelessWindowHint))
            self.assertTrue(bool(flags & Qt.WindowStaysOnTopHint))
            self.assertTrue(pill.testAttribute(Qt.WA_TranslucentBackground))

            events = []
            pill.pause_requested.connect(lambda: events.append(("pause", "")))
            pill.resume_requested.connect(lambda txt: events.append(("resume", txt)))
            pill.steer_requested.connect(lambda txt: events.append(("steer", txt)))
            pill.abort_requested.connect(lambda: events.append(("abort", "")))

            # Active state shows pill with Pause/Steer/Stop
            pill.update_state({
                "state": "ACTING",
                "goal": "Fill out form",
                "last_message": "Clicking Submit",
                "current_step": 2,
                "max_steps": 10,
            })
            self.assertTrue(pill.isVisible())
            self.assertEqual(pill.current_state, "ACTING")
            self.assertEqual(pill._pause_btn.text(), "Pause")
            self.assertEqual(pill._step_lbl.text(), "2/10")

            # Click Pause -> emits pause_requested
            pill._pause_btn.click()
            self.assertEqual(events[-1], ("pause", ""))

            # Transition to PAUSED -> button switches to Resume
            pill.update_state({"state": "PAUSED", "pause_reason": "User took over", "current_step": 2, "max_steps": 10})
            self.assertEqual(pill._pause_btn.text(), "Resume")

            # Steer while paused -> submits via resume_requested with instruction
            pill.toggle_steer_input()
            self.assertTrue(pill.is_steer_open)
            pill._steer_input.setText("Pick option B instead")
            pill._steer_send_btn.click()
            self.assertFalse(pill.is_steer_open)
            self.assertEqual(events[-1], ("resume", "Pick option B instead"))

            # Steer while active -> emits steer_requested
            pill.update_state({"state": "OBSERVING", "goal": "Fill out form", "current_step": 3, "max_steps": 10})
            pill.toggle_steer_input()
            pill._steer_input.setText("Skip optional field")
            pill._steer_send_btn.click()
            self.assertEqual(events[-1], ("steer", "Skip optional field"))

            # Stop button -> emits abort_requested
            pill._stop_btn.click()
            self.assertEqual(events[-1], ("abort", ""))

            # Dragging moves the pill smoothly
            pill.move(100, 100)
            start_pos = pill.pos()
            press = QMouseEvent(QEvent.MouseButtonPress, QPointF(10, 10), QPointF(110, 110), Qt.LeftButton, Qt.LeftButton, Qt.NoModifier)
            move = QMouseEvent(QEvent.MouseMove, QPointF(60, 40), QPointF(160, 140), Qt.LeftButton, Qt.LeftButton, Qt.NoModifier)
            rel = QMouseEvent(QEvent.MouseButtonRelease, QPointF(60, 40), QPointF(160, 140), Qt.LeftButton, Qt.NoButton, Qt.NoModifier)
            pill.mousePressEvent(press)
            pill.mouseMoveEvent(move)
            pill.mouseReleaseEvent(rel)
            self.assertNotEqual(pill.pos(), start_pos)

            # IDLE hides pill cleanly
            pill.update_state({"state": "IDLE"})
            self.assertFalse(pill.isVisible())
        finally:
            pill.close()

    def test_engine_emits_overlay_events_and_clears_on_completion(self):
        class _FakeInvoke:
            def __init__(self):
                self.invoked = False

            def Invoke(self):
                self.invoked = True

        class _FakeEl:
            CurrentIsEnabled = True
            CurrentIsOffscreen = False
            CurrentBoundingRectangle = type("R", (), {"left": 50, "top": 60, "right": 150, "bottom": 100})()

            def __init__(self, pat):
                self._pat = pat

            def GetCurrentPattern(self, pid):
                return self._pat if pid == UIA_PATTERN_IDS["InvokePattern"] else None

        class _AllowPerms:
            def request_permission(self, _c, _d):
                return True

        class _DummyBroker:
            def execute_approved_action(self, *_a, **_kw):
                return {"ok": True, "verified": True}

        pat = _FakeInvoke()
        el = _FakeEl(pat)
        grounding = HybridGroundingEngine(
            capture_fn=lambda **_kw: {
                "bytes": b"",
                "screen_width": 1280,
                "screen_height": 720,
                "image_width": 1280,
                "image_height": 720,
                "origin_x": 0,
                "origin_y": 0,
                "active_window": "Demo",
            },
            uia_discover_fn=lambda h, m, n: [
                {"name": "Next", "control_type": "Button", "rect": (50, 60, 150, 100), "hwnd": h, "patterns": {"InvokePattern"}, "uia_element": el}
            ],
            active_hwnd_fn=lambda: 42,
            is_window_hung_fn=lambda _h: False,
        )
        gate = SkySafetyGate(broker=_DummyBroker(), permission_manager=_AllowPerms())
        executor = BackgroundUIAExecutor(grounding=grounding, safety_gate=gate, is_window_hung_fn=lambda _h: False)

        overlay_events = []
        engine = SkyCoreEngine(
            safety_gate=gate,
            grounding_engine=grounding,
            uia_executor=executor,
            on_overlay_event=overlay_events.append,
        )
        cfg = SkyTaskConfig(max_steps=3, enable_emergency_stop=False, enable_takeover_detection=False)
        snap = engine.run_task(
            "Click Next",
            [SkyAction(action="invoke", target_id="t1", marker_id=1, interaction="invoke", description="Click Next")],
            config=cfg,
        )
        self.assertEqual(snap.state, SkyState.COMPLETED)
        kinds = [e["kind"] for e in overlay_events]
        self.assertIn("observation", kinds)
        self.assertIn("active_target", kinds)
        self.assertEqual(kinds[-1], "clear")
        # Ensure raw screenshot bytes are never emitted over overlay IPC
        for ev in overlay_events:
            self.assertNotIn("annotated_image_bytes", ev)


if __name__ == "__main__":
    unittest.main()
