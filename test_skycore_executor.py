"""Unit tests for nova.skycore.executor (Background UIA patterns, controlled fallback, verification, engine integration)."""
from __future__ import annotations

import threading
import unittest
from types import SimpleNamespace

from nova.skycore import (
    BackgroundUIAExecutor,
    BoundingRect,
    ExecutionMode,
    HybridGroundingEngine,
    SkyAction,
    SkyCoreEngine,
    SkySafetyGate,
    SkyState,
    SkyTaskConfig,
    UIA_PATTERN_IDS,
    VerificationStatus,
)
from nova_action_router import ApprovedActionBroker


class FakePermManager:
    def __init__(self, allow: bool = True):
        self.allow = allow
        self.requests = []

    def request_permission(self, category: str, desc: str) -> bool:
        self.requests.append((category, desc))
        return self.allow


class FakeUIAElement:
    def __init__(self, patterns: dict, enabled: bool = True, offscreen: bool = False, broken: bool = False):
        self._patterns = patterns
        self._enabled = enabled
        self._offscreen = offscreen
        self._broken = broken
        self._rect = SimpleNamespace(left=100, top=100, right=220, bottom=140)

    @property
    def CurrentIsEnabled(self):
        if self._broken:
            raise RuntimeError("COMError: element destroyed")
        return self._enabled

    @property
    def CurrentIsOffscreen(self):
        if self._broken:
            raise RuntimeError("COMError: element destroyed")
        return self._offscreen

    @property
    def CurrentBoundingRectangle(self):
        if self._broken:
            raise RuntimeError("COMError: element destroyed")
        return self._rect

    def GetCurrentPattern(self, pat_id: int):
        if self._broken:
            raise RuntimeError("COMError: element destroyed")
        return self._patterns.get(pat_id)


class FakeInvokePattern:
    def __init__(self, element_to_dismiss: FakeUIAElement | None = None):
        self.invoked = False
        self._el = element_to_dismiss

    def Invoke(self):
        self.invoked = True
        if self._el is not None:
            self._el._offscreen = True


class FakeValuePattern:
    def __init__(self, initial: str = ""):
        self.CurrentValue = initial

    def SetValue(self, val: str):
        self.CurrentValue = val


class FakeTogglePattern:
    def __init__(self, initial: int = 0):
        self.CurrentToggleState = initial

    def Toggle(self):
        self.CurrentToggleState = 1 - self.CurrentToggleState


class FakeSelectionItemPattern:
    def __init__(self, initial: bool = False):
        self.CurrentIsSelected = initial

    def Select(self):
        self.CurrentIsSelected = True


class FakeExpandCollapsePattern:
    def __init__(self, initial: int = 0):
        self.CurrentExpandCollapseState = initial

    def Expand(self):
        self.CurrentExpandCollapseState = 1

    def Collapse(self):
        self.CurrentExpandCollapseState = 0


def _make_test_stack(uia_items, vision_items=None, allow_perm=True, confirm_hr=True):
    perm = FakePermManager(allow=allow_perm)
    broker_calls = []
    broker = ApprovedActionBroker(
        approval=lambda _a: True,
        permission_checker=lambda cat, desc: perm.request_permission(cat, desc),
    )
    broker.register(
        "click_mouse",
        lambda x=None, y=None, button="left", clicks=1: (
            broker_calls.append(("click_mouse", x, y)) or {"ok": True, "verified": True, "message": f"Clicked ({x},{y})"}
        ),
    )
    broker.register(
        "type_text_into_ui",
        lambda text="", press_enter=False: (
            broker_calls.append(("type_text_into_ui", text)) or {"ok": True, "verified": True, "message": "Typed"}
        ),
    )
    gate = SkySafetyGate(
        broker=broker,
        permission_manager=perm,
        confirm_high_risk=(lambda _a, _r: confirm_hr) if confirm_hr is not None else None,
    )
    grounding = HybridGroundingEngine(
        capture_fn=lambda **_kw: {
            "bytes": b"fake_jpg_bytes",
            "screen_width": 1920,
            "screen_height": 1080,
            "image_width": 1280,
            "image_height": 720,
            "origin_x": 0,
            "origin_y": 0,
            "active_window": "Demo App",
        },
        uia_discover_fn=lambda h, m, n: uia_items,
        vision_targets_fn=(lambda _b, _m: vision_items) if vision_items else None,
        active_hwnd_fn=lambda: 555,
    )
    focused = []
    executor = BackgroundUIAExecutor(
        grounding=grounding,
        safety_gate=gate,
        focus_window_fn=lambda h: (focused.append(h) or True),
        uia_module_fn=lambda: None,
    )
    return grounding, executor, gate, perm, broker_calls, focused


class TestSkyCoreExecutor(unittest.TestCase):
    def test_all_five_background_uia_patterns_execute_without_cursor_movement(self):
        inv_el = FakeUIAElement({})
        inv_pat = FakeInvokePattern(element_to_dismiss=inv_el)
        inv_el._patterns[UIA_PATTERN_IDS["InvokePattern"]] = inv_pat

        val_pat = FakeValuePattern("")
        val_el = FakeUIAElement({UIA_PATTERN_IDS["ValuePattern"]: val_pat})

        tog_pat = FakeTogglePattern(0)
        tog_el = FakeUIAElement({UIA_PATTERN_IDS["TogglePattern"]: tog_pat})

        sel_pat = FakeSelectionItemPattern(False)
        sel_el = FakeUIAElement({UIA_PATTERN_IDS["SelectionItemPattern"]: sel_pat})

        ec_pat = FakeExpandCollapsePattern(0)
        ec_el = FakeUIAElement({UIA_PATTERN_IDS["ExpandCollapsePattern"]: ec_pat})

        items = [
            {"name": "Next", "control_type": "Button", "rect": (10, 10, 80, 40), "patterns": {"InvokePattern"}, "uia_element": inv_el},
            {"name": "Search", "control_type": "Edit", "rect": (10, 50, 200, 80), "patterns": {"ValuePattern"}, "uia_element": val_el},
            {"name": "Dark Mode", "control_type": "CheckBox", "rect": (10, 90, 120, 120), "patterns": {"TogglePattern"}, "uia_element": tog_el},
            {"name": "Option B", "control_type": "RadioButton", "rect": (10, 130, 120, 160), "patterns": {"SelectionItemPattern"}, "uia_element": sel_el},
            {"name": "Advanced", "control_type": "TreeItem", "rect": (10, 170, 120, 200), "patterns": {"ExpandCollapsePattern"}, "uia_element": ec_el},
        ]
        grounding, executor, _gate, perm, broker_calls, focused = _make_test_stack(items)
        obs = grounding.observe(annotate=False)

        # 1. InvokePattern
        r1 = executor.execute("t1", interaction="invoke", observation_id=obs.observation_id)
        self.assertTrue(r1.ok and r1.verified)
        self.assertEqual(r1.mode, ExecutionMode.BACKGROUND_UIA)
        self.assertFalse(r1.cursor_moved)
        self.assertTrue(inv_pat.invoked)

        # 2. ValuePattern
        r2 = executor.execute("t2", interaction="set_value", value="hello world", observation_id=obs.observation_id)
        self.assertTrue(r2.ok and r2.verified)
        self.assertEqual(val_pat.CurrentValue, "hello world")
        self.assertFalse(r2.cursor_moved)

        # 3. TogglePattern
        r3 = executor.execute("t3", interaction="toggle", observation_id=obs.observation_id)
        self.assertTrue(r3.ok and r3.verified)
        self.assertEqual(tog_pat.CurrentToggleState, 1)
        self.assertFalse(r3.cursor_moved)

        # 4. SelectionItemPattern
        r4 = executor.execute("t4", interaction="select", observation_id=obs.observation_id)
        self.assertTrue(r4.ok and r4.verified)
        self.assertTrue(sel_pat.CurrentIsSelected)
        self.assertFalse(r4.cursor_moved)

        # 5. ExpandCollapsePattern
        r5 = executor.execute("t5", interaction="expand", observation_id=obs.observation_id)
        self.assertTrue(r5.ok and r5.verified)
        self.assertEqual(ec_pat.CurrentExpandCollapseState, 1)
        self.assertFalse(r5.cursor_moved)

        # Zero cursor moves, zero foreground window focuses, all 5 permission-checked
        self.assertEqual(broker_calls, [])
        self.assertEqual(focused, [])
        self.assertEqual(len(perm.requests), 5)

    def test_controlled_fallback_requires_opt_in_and_routes_through_broker(self):
        # Vision-only target (no UIA element)
        vision_items = [{"name": "Canvas Button", "control_type": "VisualElement", "rect": (400, 300, 500, 350), "confidence": 0.9}]
        grounding, executor, _gate, _perm, broker_calls, _focused = _make_test_stack([], vision_items=vision_items)
        obs = grounding.observe(annotate=False)

        # Without allow_foreground_fallback=True -> NEVER silently clicks; returns fallback_required=True
        r_block = executor.execute("t1", interaction="invoke", observation_id=obs.observation_id, allow_foreground_fallback=False)
        self.assertFalse(r_block.ok)
        self.assertTrue(r_block.fallback_required)
        self.assertEqual(r_block.recommended_fallback, "visual_coordinate")
        self.assertFalse(r_block.cursor_moved)
        self.assertEqual(broker_calls, [])

        # With allow_foreground_fallback=True -> executes via ApprovedActionBroker
        r_fb = executor.execute("t1", interaction="invoke", observation_id=obs.observation_id, allow_foreground_fallback=True)
        self.assertTrue(r_fb.ok and r_fb.verified)
        self.assertEqual(r_fb.mode, ExecutionMode.VISUAL_FALLBACK)
        self.assertTrue(r_fb.cursor_moved)
        self.assertEqual(broker_calls, [("click_mouse", 450, 325)])

    def test_stale_destroyed_element_permission_denial_and_abort(self):
        broken_el = FakeUIAElement({UIA_PATTERN_IDS["InvokePattern"]: FakeInvokePattern()}, broken=True)
        items = [{"name": "OK", "control_type": "Button", "rect": (10, 10, 80, 40), "patterns": {"InvokePattern"}, "uia_element": broken_el}]
        grounding, executor, _gate, _perm, _calls, _foc = _make_test_stack(items)
        obs = grounding.observe(annotate=False)

        # 1. Destroyed UIA element -> STALE_TARGET
        r_stale = executor.execute("t1", interaction="invoke", observation_id=obs.observation_id)
        self.assertFalse(r_stale.ok)
        self.assertTrue(r_stale.stale_target)
        self.assertEqual(r_stale.verification_status, VerificationStatus.STALE_TARGET)

        # 2. Abort event set -> blocked immediately without touching element or permissions
        abort_evt = threading.Event()
        abort_evt.set()
        r_abort = executor.execute("t1", interaction="invoke", observation_id=obs.observation_id, abort_event=abort_evt)
        self.assertFalse(r_abort.ok)
        self.assertTrue(r_abort.aborted)

        # 3. Permission denied -> blocked without invoking pattern
        good_pat = FakeInvokePattern()
        good_el = FakeUIAElement({UIA_PATTERN_IDS["InvokePattern"]: good_pat})
        g2, ex2, _, _, _, _ = _make_test_stack(
            [{"name": "Next", "control_type": "Button", "rect": (10, 10, 80, 40), "patterns": {"InvokePattern"}, "uia_element": good_el}],
            allow_perm=False,
        )
        obs2 = g2.observe(annotate=False)
        r_deny = ex2.execute("t1", interaction="invoke", observation_id=obs2.observation_id)
        self.assertFalse(r_deny.ok)
        self.assertTrue(r_deny.permission_denied)
        self.assertFalse(good_pat.invoked)

    def test_skycore_engine_end_to_end_with_grounding_and_background_uia(self):
        sel_pat = FakeSelectionItemPattern(False)
        sel_el = FakeUIAElement({UIA_PATTERN_IDS["SelectionItemPattern"]: sel_pat})
        inv_el = FakeUIAElement({})
        inv_pat = FakeInvokePattern(element_to_dismiss=inv_el)
        inv_el._patterns[UIA_PATTERN_IDS["InvokePattern"]] = inv_pat

        items = [
            {"name": "Option C", "control_type": "RadioButton", "rect": (100, 200, 260, 240), "patterns": {"SelectionItemPattern"}, "uia_element": sel_el},
            {"name": "Next", "control_type": "Button", "rect": (500, 400, 620, 440), "patterns": {"InvokePattern"}, "uia_element": inv_el},
        ]
        grounding, executor, gate, _perm, broker_calls, _foc = _make_test_stack(items)
        engine = SkyCoreEngine(
            safety_gate=gate,
            grounding_engine=grounding,
            uia_executor=executor,
        )
        cfg = SkyTaskConfig(max_steps=5, enable_emergency_stop=False, enable_takeover_detection=False)

        actions = [
            SkyAction(action="select", target_id="t1", interaction="select", description="Select Option C"),
            SkyAction(action="invoke", marker_id=2, interaction="invoke", description="Click Next"),
        ]
        snap = engine.run_task("Select Option C and press Next", actions, config=cfg)

        self.assertEqual(snap.state, SkyState.COMPLETED)
        self.assertEqual(len(snap.history), 2)
        self.assertTrue(snap.history[0]["ok"] and snap.history[0]["verified"])
        self.assertEqual(snap.history[0]["execution_mode"], "background_uia")
        self.assertTrue(snap.history[1]["ok"] and snap.history[1]["verified"])
        self.assertEqual(snap.history[1]["execution_mode"], "background_uia")
        self.assertTrue(sel_pat.CurrentIsSelected)
        self.assertTrue(inv_pat.invoked)
        self.assertEqual(broker_calls, [])  # 100% background UIA, zero cursor hijacking

    def test_planner_receives_som_annotated_image_and_target_mappings_together(self):
        inv_el = FakeUIAElement({})
        inv_pat = FakeInvokePattern(element_to_dismiss=inv_el)
        inv_el._patterns[UIA_PATTERN_IDS["InvokePattern"]] = inv_pat

        items = [
            {"name": "Submit", "control_type": "Button", "rect": (200, 150, 320, 195), "patterns": {"InvokePattern"}, "uia_element": inv_el},
        ]
        grounding, executor, gate, _perm, _calls, _foc = _make_test_stack(items)
        engine = SkyCoreEngine(safety_gate=gate, grounding_engine=grounding, uia_executor=executor)
        cfg = SkyTaskConfig(max_steps=3, enable_emergency_stop=False, enable_takeover_detection=False)

        received_obs = []

        def _grounded_planner(_goal, step_idx, _hist, _steer, observation):
            received_obs.append(observation)
            if step_idx == 1:
                # Verify annotated image bytes and marker/target mappings arrive together
                self.assertTrue(observation["annotated_image_bytes"])
                self.assertIn(1, observation["marker_map"])
                self.assertEqual(observation["marker_map"][1]["name"], "Submit")
                self.assertIn("Submit", observation["prompt_summary"])
                self.assertEqual(
                    observation["planner_payload"]["annotated_image_bytes"],
                    observation["annotated_image_bytes"],
                )
                return SkyAction(
                    action="invoke",
                    marker_id=1,
                    observation_id=observation["observation_id"],
                    interaction="invoke",
                    description="Invoke Submit",
                )
            return None

        snap = engine.run_task("Submit form", _grounded_planner, config=cfg)
        self.assertEqual(snap.state, SkyState.COMPLETED)
        self.assertGreaterEqual(len(received_obs), 1)
        self.assertTrue(inv_pat.invoked)

    def test_hung_uia_execution_times_out_and_respects_emergency_stop(self):
        import time

        class _HangingInvokePattern:
            def Invoke(self):
                time.sleep(5.0)

        hung_el = FakeUIAElement({UIA_PATTERN_IDS["InvokePattern"]: _HangingInvokePattern()})
        items = [{"name": "FreezeBtn", "control_type": "Button", "rect": (10, 10, 90, 40), "patterns": {"InvokePattern"}, "uia_element": hung_el}]
        grounding, executor, _gate, _perm, _calls, _foc = _make_test_stack(items)
        executor._uia_call_timeout_s = 0.15
        executor._is_window_hung = lambda _h: False
        obs = grounding.observe(annotate=False)

        # 1. Hung COM Invoke() times out cleanly instead of blocking indefinitely
        t0 = time.monotonic()
        r_to = executor.execute("t1", interaction="invoke", observation_id=obs.observation_id)
        elapsed_to = time.monotonic() - t0
        self.assertLess(elapsed_to, 1.0)
        self.assertFalse(r_to.ok)
        self.assertTrue(r_to.diagnostics.get("timed_out"))

        # 2. Emergency-stop abort unblocks hung COM call immediately
        executor._uia_call_timeout_s = 4.0
        abort_evt = threading.Event()
        timer = threading.Timer(0.06, abort_evt.set)
        timer.start()
        try:
            t1 = time.monotonic()
            r_ab = executor.execute("t1", interaction="invoke", observation_id=obs.observation_id, abort_event=abort_evt)
            elapsed_ab = time.monotonic() - t1
        finally:
            timer.cancel()
        self.assertLess(elapsed_ab, 0.5)
        self.assertFalse(r_ab.ok)
        self.assertTrue(r_ab.aborted)

        # 3. Pre-detected hung window fails closed immediately without invoking COM
        executor._is_window_hung = lambda _h: True
        r_hung = executor.execute("t1", interaction="invoke", observation_id=obs.observation_id)
        self.assertFalse(r_hung.ok)
        self.assertTrue(r_hung.diagnostics.get("hung_window"))


if __name__ == "__main__":
    unittest.main()
