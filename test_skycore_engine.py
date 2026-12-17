"""Unit tests for nova.skycore.engine (State machine, pause/resume, steering, max steps, abort, IPC)."""
from __future__ import annotations

import threading
import time
import unittest

from nova.skycore import (
    EmergencyStopMonitor,
    HumanTakeoverDetector,
    InvalidStateTransitionError,
    SkyAction,
    SkyCoreEngine,
    SkySafetyGate,
    SkyState,
    SkyTaskConfig,
)
from nova_action_router import ApprovedActionBroker


def _make_broker(executed: list, allow_perm: bool = True, delay_s: float = 0.0) -> ApprovedActionBroker:
    broker = ApprovedActionBroker(
        approval=lambda _a: True,
        permission_checker=lambda _cat, _desc: allow_perm,
    )

    def _sys_status():
        if delay_s > 0:
            time.sleep(delay_s)
        executed.append(("system_status", {}))
        return {"ok": True, "verified": True, "message": "System status OK"}

    def _click(label="", button="left", clicks=1):
        if delay_s > 0:
            time.sleep(delay_s)
        executed.append(("click_ui_element", {"label": label}))
        return {"ok": True, "verified": True, "message": f"Clicked {label}"}

    broker.register("system_status", _sys_status)
    broker.register("click_ui_element", _click)
    return broker


class TestSkyCoreEngine(unittest.TestCase):
    def test_explicit_state_transitions_and_illegal_transition_rejection(self):
        executed = []
        gate = SkySafetyGate(broker=_make_broker(executed))
        engine = SkyCoreEngine(safety_gate=gate)

        self.assertEqual(engine.state, SkyState.IDLE)
        # Illegal jump directly from IDLE -> ACTING or COMPLETED must raise
        with self.assertRaises(InvalidStateTransitionError):
            engine.transition(SkyState.ACTING)
        with self.assertRaises(InvalidStateTransitionError):
            engine.transition(SkyState.COMPLETED)

        # Valid sequence: IDLE -> PLANNING -> OBSERVING -> ACTING -> VERIFYING -> COMPLETED -> IDLE
        engine.transition(SkyState.PLANNING)
        engine.transition(SkyState.OBSERVING)
        engine.transition(SkyState.ACTING)
        engine.transition(SkyState.VERIFYING)
        engine.transition(SkyState.COMPLETED)
        self.assertEqual(engine.state, SkyState.COMPLETED)

        # Cannot go COMPLETED -> ACTING without reset()
        with self.assertRaises(InvalidStateTransitionError):
            engine.transition(SkyState.ACTING)
        self.assertTrue(engine.reset())
        self.assertEqual(engine.state, SkyState.IDLE)

    def test_bounded_execution_history_and_timestamps(self):
        executed = []
        states_seen = []
        gate = SkySafetyGate(broker=_make_broker(executed))
        engine = SkyCoreEngine(
            safety_gate=gate,
            on_state_change=lambda snap: states_seen.append(snap.state),
        )
        cfg = SkyTaskConfig(max_steps=5, enable_emergency_stop=False, enable_takeover_detection=False)
        actions = [
            SkyAction(action="system_status", arguments={}, description="Check health"),
            SkyAction(action="click_ui_element", arguments={"label": "Next"}, description="Click Next"),
        ]
        snap = engine.run_task("Verify and click Next", actions, config=cfg)
        self.assertEqual(snap.state, SkyState.COMPLETED)
        self.assertEqual(len(executed), 2)
        self.assertEqual(len(snap.history), 2)
        self.assertTrue(snap.started_at)
        self.assertTrue(snap.history[0]["timestamp"])
        self.assertIn(SkyState.OBSERVING, states_seen)
        self.assertIn(SkyState.ACTING, states_seen)
        self.assertIn(SkyState.VERIFYING, states_seen)
        self.assertIn(SkyState.COMPLETED, states_seen)

    def test_max_step_limit_prevents_infinite_loops(self):
        executed = []
        gate = SkySafetyGate(broker=_make_broker(executed))
        engine = SkyCoreEngine(safety_gate=gate)
        cfg = SkyTaskConfig(max_steps=3, enable_emergency_stop=False, enable_takeover_detection=False)

        # Planner that always proposes another step (would loop forever without bound)
        def _infinite_planner(_goal, step_idx, _hist, _steer):
            return SkyAction(action="system_status", arguments={}, description=f"Loop step {step_idx}")

        snap = engine.run_task("Infinite loop guard", _infinite_planner, config=cfg)
        self.assertEqual(snap.state, SkyState.ABORTED)
        self.assertEqual(len(executed), 3)
        self.assertIn("maximum step limit", snap.abort_reason.lower())

    def test_permission_rejection_aborts_immediately_and_blocks_subsequent_steps(self):
        executed = []
        gate = SkySafetyGate(broker=_make_broker(executed, allow_perm=False))
        engine = SkyCoreEngine(safety_gate=gate)
        cfg = SkyTaskConfig(max_steps=5, enable_emergency_stop=False, enable_takeover_detection=False)

        actions = [
            SkyAction(action="click_ui_element", arguments={"label": "Option A"}, description="Select A"),
            SkyAction(action="system_status", arguments={}, description="Should never run"),
        ]
        snap = engine.run_task("Permission denied test", actions, config=cfg)
        self.assertEqual(snap.state, SkyState.ABORTED)
        self.assertEqual(executed, [])
        self.assertEqual(len(snap.history), 1)
        self.assertTrue(snap.history[0]["permission_denied"])

    def test_pause_resume_and_mid_flight_steering(self):
        executed = []
        step1_done = threading.Event()
        steered_seen = []
        gate = SkySafetyGate(broker=_make_broker(executed))
        engine = SkyCoreEngine(safety_gate=gate)
        cfg = SkyTaskConfig(max_steps=5, enable_emergency_stop=False, enable_takeover_detection=False)

        def _planner(_goal, step_idx, _hist, steering):
            if steering:
                steered_seen.extend(m.instruction for m in steering)
            if step_idx == 1:
                return SkyAction(action="click_ui_element", arguments={"label": "Option A"}, description="Pick A")
            if step_idx == 2:
                target = "Option B" if any("Option B" in s for s in steered_seen) else "Option A"
                return SkyAction(action="click_ui_element", arguments={"label": target}, description=f"Pick {target}")
            return None

        def _observer(step_idx):
            if step_idx == 2:
                step1_done.set()
                # Wait briefly so test thread can pause cleanly before planning step 2
                time.sleep(0.05)
            return {}

        t = engine.start_task_async("Quiz task", _planner, observer=_observer, config=cfg)
        self.assertTrue(step1_done.wait(timeout=2.0))
        self.assertTrue(engine.pause("User checking answer"))
        self.assertEqual(engine.state, SkyState.PAUSED)

        # Resume with steering instruction
        self.assertTrue(engine.resume(steering_instruction="Actually choose Option B"))
        t.join(timeout=3.0)
        self.assertFalse(t.is_alive())
        self.assertEqual(engine.state, SkyState.COMPLETED)
        self.assertIn("Actually choose Option B", steered_seen)
        self.assertEqual(executed[-1], ("click_ui_element", {"label": "Option B"}))

    def test_human_takeover_auto_pauses_and_preserves_state_until_resume(self):
        executed = []
        paused_evt = threading.Event()
        pos = [100, 100]
        gate = SkySafetyGate(broker=_make_broker(executed, delay_s=0.02))

        def _on_change(snap):
            if snap.state == SkyState.PAUSED:
                paused_evt.set()

        def _takeover_factory(on_takeover, cfg):
            return HumanTakeoverDetector(
                on_takeover=on_takeover,
                move_threshold_px=cfg.takeover_move_threshold_px,
                poll_interval_s=0.01,
                cursor_pos_fn=lambda: (pos[0], pos[1]),
                any_user_key_down_fn=lambda: False,
            )

        engine = SkyCoreEngine(
            safety_gate=gate,
            on_state_change=_on_change,
            takeover_detector_factory=_takeover_factory,
        )
        cfg = SkyTaskConfig(max_steps=5, enable_emergency_stop=False, enable_takeover_detection=True)

        def _observer(step_idx):
            if step_idx == 1:
                # Simulate human physically grabbing the mouse far outside the synthetic corridor
                pos[0], pos[1] = 600, 600
                time.sleep(0.08)
            return {}

        actions = [
            SkyAction(action="system_status", arguments={}, description="Step 1"),
            SkyAction(action="system_status", arguments={}, description="Step 2"),
        ]
        t = engine.start_task_async("Takeover test", actions, observer=_observer, config=cfg)
        self.assertTrue(paused_evt.wait(timeout=2.0))
        self.assertEqual(engine.state, SkyState.PAUSED)
        self.assertIn("takeover", engine.snapshot().pause_reason.lower())

        # Resume and finish remaining steps cleanly
        self.assertTrue(engine.resume())
        t.join(timeout=3.0)
        self.assertEqual(engine.state, SkyState.COMPLETED)
        self.assertEqual(len(executed), 2)

    def test_concurrent_abort_and_emergency_stop_prevent_any_further_actions(self):
        executed = []
        released = []
        step1_started = threading.Event()
        gate = SkySafetyGate(broker=_make_broker(executed, delay_s=0.08))
        engine = SkyCoreEngine(
            safety_gate=gate,
            release_inputs_fn=lambda: released.append("released"),
        )
        cfg = SkyTaskConfig(max_steps=10, enable_emergency_stop=False, enable_takeover_detection=False)

        def _planner(_goal, step_idx, _hist, _steer):
            if step_idx == 1:
                step1_started.set()
            return SkyAction(action="system_status", arguments={}, description=f"Step {step_idx}")

        t = engine.start_task_async("Abort test", _planner, config=cfg)
        self.assertTrue(step1_started.wait(timeout=2.0))
        self.assertTrue(engine.abort("Emergency stop triggered (Double-Esc)."))
        t.join(timeout=3.0)

        self.assertEqual(engine.state, SkyState.ABORTED)
        self.assertTrue(engine.is_aborted)
        self.assertTrue(released)
        count_at_abort = len(executed)
        self.assertLessEqual(count_at_abort, 1)

        # Verify no actions can be steered or resumed after abort
        self.assertFalse(engine.resume())
        self.assertFalse(engine.steer("do more"))
        self.assertEqual(len(executed), count_at_abort)

    def test_ipc_integration_hooks_exist_on_backend_and_ui(self):
        import pc_assistant as pa
        import ui

        self.assertIsInstance(pa.skycore_engine, SkyCoreEngine)
        self.assertTrue(hasattr(ui.Nova, "_on_skycore_state_event"))
        self.assertTrue(hasattr(ui.Nova, "skycore_start"))
        self.assertTrue(hasattr(ui.Nova, "skycore_pause"))
        self.assertTrue(hasattr(ui.Nova, "skycore_resume"))
        self.assertTrue(hasattr(ui.Nova, "skycore_steer"))
        self.assertTrue(hasattr(ui.Nova, "skycore_abort"))


if __name__ == "__main__":
    unittest.main()
