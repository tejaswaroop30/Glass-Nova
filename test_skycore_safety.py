"""Unit tests for nova.skycore.safety (Emergency stop, key release, human takeover, fail-closed safety gate)."""
from __future__ import annotations

import threading
import time
import unittest
from unittest.mock import MagicMock

from nova.skycore import (
    DoubleEscDetector,
    EmergencyStopMonitor,
    HumanTakeoverDetector,
    SkyAction,
    SkySafetyGate,
    release_held_inputs,
)
from nova_action_router import ApprovedActionBroker


class FakeClock:
    def __init__(self, start: float = 100.0):
        self.t = float(start)

    def __call__(self) -> float:
        return self.t

    def advance(self, dt: float) -> None:
        self.t += dt


class TestSkyCoreSafety(unittest.TestCase):
    def test_release_held_inputs_releases_all_modifiers_and_mouse_buttons(self):
        keys = []
        mouse = []
        res = release_held_inputs(key_up_fn=keys.append, mouse_up_fn=mouse.append)
        # Ctrl, Alt, Shift, Win variants
        for vk in (0x11, 0xA2, 0xA3, 0x12, 0xA4, 0xA5, 0x10, 0xA0, 0xA1, 0x5B, 0x5C):
            self.assertIn(vk, keys)
        # Left, Right, Middle mouse up
        for flag in (0x0004, 0x0010, 0x0040):
            self.assertIn(flag, mouse)
        self.assertEqual(res["released_keys"], keys)
        self.assertEqual(res["released_mouse"], mouse)

    def test_double_esc_detector_edge_triggered_and_interval_bounded(self):
        clk = FakeClock()
        det = DoubleEscDetector(interval_s=0.45, clock=clk)

        # Holding Esc down must only count as ONE press (no false trigger)
        self.assertFalse(det.poll(True))
        clk.advance(0.10)
        self.assertFalse(det.poll(True))
        clk.advance(0.10)
        self.assertFalse(det.poll(False))

        # Second press AFTER interval expires should NOT trigger
        clk.advance(0.50)
        self.assertFalse(det.poll(True))
        self.assertFalse(det.poll(False))

        # Second press WITHIN interval SHOULD trigger
        clk.advance(0.20)
        self.assertTrue(det.poll(True))

        # After trigger, state resets so a single subsequent press does not re-trigger
        self.assertFalse(det.poll(False))
        clk.advance(0.10)
        self.assertFalse(det.poll(True))

    def test_emergency_stop_monitor_triggers_abort_and_releases_inputs(self):
        clk = FakeClock()
        sequence = iter([False, True, False, True, False])
        aborted = threading.Event()
        reasons = []
        released = []

        def _esc_down() -> bool:
            clk.advance(0.05)
            try:
                return next(sequence)
            except StopIteration:
                return False

        mon = EmergencyStopMonitor(
            on_emergency_stop=lambda r: (reasons.append(r), aborted.set()),
            interval_s=0.45,
            poll_interval_s=0.005,
            is_esc_down_fn=_esc_down,
            release_inputs_fn=lambda: released.append("released"),
            clock=clk,
        )
        self.assertFalse(mon.is_running)
        mon.start()
        try:
            self.assertTrue(aborted.wait(timeout=2.0))
        finally:
            mon.stop()
        self.assertFalse(mon.is_running)
        self.assertEqual(released, ["released"])
        self.assertTrue(reasons and "Double-Esc" in reasons[0])

    def test_human_takeover_ignores_synthetic_moves_and_pauses_on_real_user_input(self):
        clk = FakeClock()
        pos = [100, 100]
        key_down = [False]
        events = []

        det = HumanTakeoverDetector(
            on_takeover=events.append,
            move_threshold_px=48,
            cursor_pos_fn=lambda: (pos[0], pos[1]),
            any_user_key_down_fn=lambda: key_down[0],
            clock=clk,
        )
        # Initialize anchor
        det.sync_cursor_anchor()
        self.assertIsNone(det.check_once())

        # Synthetic move during active synthetic window must NOT trigger false positive
        det.mark_synthetic_action(duration_s=0.5, target_pos=(500, 500))
        pos[0], pos[1] = 500, 500
        clk.advance(0.1)
        self.assertIsNone(det.check_once())

        # Small jitter (<48px) after synthetic window must NOT trigger false positive
        clk.advance(0.6)
        pos[0], pos[1] = 515, 510
        self.assertIsNone(det.check_once())

        # Large physical user mouse move (>48px) outside synthetic window triggers takeover
        pos[0], pos[1] = 700, 510
        reason = det.check_once()
        self.assertIsNotNone(reason)
        self.assertIn("mouse", reason.lower())

        # While suspended, further moves do not spam
        pos[0], pos[1] = 900, 510
        self.assertIsNone(det.check_once())

        # Resume re-anchors cursor; unexpected keyboard press triggers takeover
        det.set_suspended(False)
        key_down[0] = True
        reason_kb = det.check_once()
        self.assertIsNotNone(reason_kb)
        self.assertIn("keyboard", reason_kb.lower())

    def test_safety_gate_blocks_ai_self_grant_invalid_schema_and_unconfirmed_high_risk(self):
        executed = []
        broker = ApprovedActionBroker(
            approval=lambda _a: True,
            permission_checker=lambda _cat, _desc: True,
        )
        broker.register("system_status", lambda: (executed.append("system_status") or {"ok": True, "verified": True, "message": "OK"}))
        broker.register("click_ui_element", lambda label="", button="left", clicks=1: (executed.append(label) or {"ok": True, "verified": True, "message": f"Clicked {label}"}))
        broker.register("delete_file", lambda path="", confirm=False: (executed.append("delete_file") or {"ok": True, "verified": True}))

        # 1. Fail-closed when no high-risk confirm handler is provided
        gate_no_confirm = SkySafetyGate(broker=broker, confirm_high_risk=None)

        # AI permission self-grant MUST be blocked
        r_grant = gate_no_confirm.validate_and_execute(
            SkyAction(action="manage_permission", arguments={"action": "grant", "category": "all"})
        )
        self.assertFalse(r_grant["ok"])
        self.assertTrue(r_grant.get("permission_denied"))

        # Unknown / invalid schema MUST be blocked
        r_bad = gate_no_confirm.validate_and_execute(
            SkyAction(action="evil_shell_exec", arguments={"cmd": "rm -rf /"})
        )
        self.assertFalse(r_bad["ok"])

        # High-risk semantic click ("Pay Now") MUST fail closed without confirm callback
        r_pay = gate_no_confirm.validate_and_execute(
            SkyAction(action="click_ui_element", arguments={"label": "Pay Now"}, description="Click Pay Now button")
        )
        self.assertFalse(r_pay["ok"])
        self.assertTrue(r_pay.get("permission_denied"))
        self.assertEqual(executed, [])

        # Safe low-risk action succeeds through broker
        r_ok = gate_no_confirm.validate_and_execute(SkyAction(action="system_status", arguments={}))
        self.assertTrue(r_ok["ok"])
        self.assertEqual(executed, ["system_status"])

        # 2. Explicit user denial blocks high-risk action; explicit approval allows it
        gate_deny = SkySafetyGate(broker=broker, confirm_high_risk=lambda _a, _r: False)
        r_del_deny = gate_deny.validate_and_execute(
            SkyAction(action="delete_file", arguments={"path": "temp.txt", "confirm": True})
        )
        self.assertFalse(r_del_deny["ok"])
        self.assertEqual(r_del_deny.get("high_risk_confirmed"), False)

        gate_allow = SkySafetyGate(broker=broker, confirm_high_risk=lambda _a, _r: True)
        r_del_ok = gate_allow.validate_and_execute(
            SkyAction(action="delete_file", arguments={"path": "temp.txt", "confirm": True})
        )
        self.assertTrue(r_del_ok["ok"])
        self.assertEqual(r_del_ok.get("high_risk_confirmed"), True)

    def test_safety_gate_respects_permission_manager_denial(self):
        executed = []
        broker = ApprovedActionBroker(
            approval=lambda _a: True,
            permission_checker=lambda _cat, _desc: False,  # Permission denied!
        )
        broker.register("click_ui_element", lambda label="", button="left", clicks=1: (executed.append(label) or {"ok": True, "verified": True}))
        gate = SkySafetyGate(broker=broker, confirm_high_risk=lambda _a, _r: True)
        res = gate.validate_and_execute(SkyAction(action="click_ui_element", arguments={"label": "Next"}))
        self.assertFalse(res["ok"])
        self.assertTrue(res.get("permission_denied"))
        self.assertEqual(executed, [])


if __name__ == "__main__":
    unittest.main()
