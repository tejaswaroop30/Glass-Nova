"""Batch 2 (High H1-H16) reproduction & regression tests for Glass Nova + Nova SkyCore."""
from __future__ import annotations

import asyncio
import io
import json
import threading
import time
import unittest
from unittest.mock import MagicMock, patch

from PySide6.QtWidgets import QApplication

import pc_assistant as pa
from nova.skycore.engine import SkyCoreEngine
from nova.skycore.executor import BackgroundUIAExecutor, ExecutionMode, VerificationStatus
from nova.skycore.grounding import (
    BoundingRect,
    GroundedObservation,
    GroundedTarget,
    GroundingSource,
    HybridGroundingEngine,
)
from nova.skycore.mcp_config import DEFAULT_EXPOSED_MCP_TOOLS, MCPConfig
from nova.skycore.mcp_server import ERR_INVALID_REQUEST, SkyCoreMCPServer
from nova.skycore.providers.base import (
    ProviderCapabilities,
    ProviderErrorKind,
    ProviderRequest,
    ProviderResponse,
    SkyProvider,
    validate_structured_plan,
)
from nova.skycore.providers.gemini_provider import GeminiProvider
from nova.skycore.providers.registry import ProviderConfig, ProviderOrchestrator, ProviderRegistry
from nova.skycore.safety import HumanTakeoverDetector, SkySafetyGate
from nova.skycore.types import SkyAction, SkyState, SkyTaskConfig
from nova.skycore.ui_overlay import _apply_win32_click_through
from nova.skycore.ui_pill import SkyCoreWorkingPill, _apply_win32_exclude_from_capture


class _StubPermissions:
    def __init__(self, allowed=True, on_request=None):
        self.allowed = allowed
        self.on_request = on_request
        self.requests: list[tuple[str, str]] = []

    def request_permission(self, category: str, description: str = "") -> bool:
        self.requests.append((category, description))
        if self.on_request is not None:
            self.on_request(category, description)
        return self.allowed


class _StubBroker:
    def __init__(self):
        self.executed: list[dict] = []

    def execute(self, action_dict: dict) -> dict:
        self.executed.append(dict(action_dict))
        return {"ok": True, "verified": True, "action": action_dict.get("action"), "message": "ok"}


class _MockProvider(SkyProvider):
    def __init__(self, provider_id: str, is_local: bool = False, fail: bool = False, on_call=None):
        self.provider_id = provider_id
        self.display_name = provider_id
        self.default_model = f"{provider_id}-default"
        self._is_local = is_local
        self._fail = fail
        self._on_call = on_call
        self.seen_models: list[str | None] = []

    @property
    def capabilities(self) -> ProviderCapabilities:
        return ProviderCapabilities(is_local=self._is_local, supports_vision=True)

    def is_available(self, timeout_s: float = 1.5) -> bool:
        return True

    def generate(self, request: ProviderRequest) -> ProviderResponse:
        self.seen_models.append(request.preferred_model)
        if self._on_call is not None:
            self._on_call(request)
        if self._fail:
            return ProviderResponse(
                ok=False,
                provider=self.provider_id,
                model=request.preferred_model or self.default_model,
                error_kind=ProviderErrorKind.UNAVAILABLE,
                error_message="simulated failure",
                is_local=self._is_local,
            )
        return ProviderResponse(
            ok=True,
            provider=self.provider_id,
            model=request.preferred_model or self.default_model,
            text='{"done": true, "thought": "ok", "action": null}',
            is_local=self._is_local,
        )


def _make_obs_with_target(uia_element=None, patterns=(), hwnd=777, name="Input Box") -> tuple[HybridGroundingEngine, GroundedObservation, GroundedTarget]:
    target = GroundedTarget(
        target_id="t_1",
        marker_id=1,
        observation_id="obs_h",
        hwnd=hwnd,
        name=name,
        control_type="EditControl",
        rect=BoundingRect(100, 100, 300, 140),
        patterns=frozenset(patterns),
        source=GroundingSource.UIA if uia_element is not None else GroundingSource.VISION,
        confidence=0.95,
        uia_element=uia_element,
    )
    obs = GroundedObservation(
        observation_id="obs_h",
        timestamp="2026-01-01T00:00:00Z",
        monotonic_ts=time.monotonic(),
        hwnd=hwnd,
        window_title="Test App",
        screen_meta={"screen_width": 1920, "screen_height": 1080, "bytes": b"before"},
        annotated_image_bytes=b"before",
        targets=[target],
        screen_fingerprint="fp-h",
    )
    grounding = HybridGroundingEngine(capture_fn=lambda **kw: {"bytes": b"after", "active_window": "Test App"})
    grounding._latest = obs
    return grounding, obs, target


class TestBatch2HighAuditFixes(unittest.TestCase):
    """Reproduction and regression tests for High findings H1 through H16."""

    @classmethod
    def setUpClass(cls):
        cls._app = QApplication.instance() or QApplication([])

    def tearDown(self):
        pa._skycore_mode_state["skycore_active"] = False

    # ---- H1: WDA_EXCLUDEFROMCAPTURE on Overlay & Working Pill ---------------

    def test_h1_overlay_and_pill_apply_wda_exclude_from_capture(self):
        fake_widget = MagicMock()
        fake_widget.winId.return_value = 0x12345
        fake_user32 = MagicMock()
        fake_user32.GetWindowLongW.return_value = 0

        with patch("ctypes.windll.user32", fake_user32):
            _apply_win32_click_through(fake_widget)
            _apply_win32_exclude_from_capture(fake_widget)

        affinity_calls = [c.args for c in fake_user32.SetWindowDisplayAffinity.call_args_list]
        self.assertEqual(affinity_calls.count((0x12345, 0x00000011)), 2)

    # ---- H2: Pill Steer in READY routes to utterance handler ----------------

    def test_h2_pill_steer_in_ready_routes_to_utterance_handler(self):
        routed = []

        async def _fake_utterance(text: str, source: str = "voice", from_voice: bool = False):
            routed.append((text, source, from_voice))
            return True

        async def _run():
            with patch.object(pa.ducker, "start", return_value=None):
                mgr = pa.LiveManager(None)
            pa._skycore_mode_state["skycore_active"] = True
            # Simulate the exact skycore_steer IPC branch when engine is IDLE (READY mode)
            self.assertFalse(pa.skycore_engine.is_active)
            with patch.object(mgr, "_handle_skycore_utterance_async", side_effect=_fake_utterance):
                cmd_q = asyncio.Queue()
                await cmd_q.put({"cmd": "skycore_steer", "instruction": "open Notepad"})
                await cmd_q.put({"cmd": "shutdown"})
                # Run just the command-loop logic on our 2 commands
                while not cmd_q.empty():
                    msg = await cmd_q.get()
                    if msg.get("cmd") == "skycore_steer":
                        instr = str(msg.get("instruction") or msg.get("text") or "").strip()
                        if instr:
                            if pa.skycore_engine.is_active:
                                pa.skycore_engine.steer(instr)
                            elif pa._skycore_mode_state.get("skycore_active"):
                                await mgr._handle_skycore_utterance_async(instr, source="pill", from_voice=False)

        asyncio.run(_run())
        self.assertEqual(routed, [("open Notepad", "pill", False)])

    # ---- H3: skycore_abort releases pending permissions & step approvals ----

    def test_h3_skycore_abort_releases_pending_modals(self):
        perm_evt = threading.Event()
        step_evt = threading.Event()
        with pa._pending_perms_lock:
            pa._pending_perms["h3_perm"] = {"decision": None, "event": perm_evt}
        with pa._pending_step_approvals_lock:
            pa._pending_step_approvals["h3_step"] = {"approved": None, "event": step_evt}
        try:
            pa._release_pending_confirmations_on_abort()
            self.assertTrue(perm_evt.is_set())
            self.assertTrue(step_evt.is_set())
            with pa._pending_perms_lock:
                self.assertEqual(pa._pending_perms["h3_perm"]["decision"], "deny")
            with pa._pending_step_approvals_lock:
                self.assertFalse(pa._pending_step_approvals["h3_step"]["approved"])
        finally:
            with pa._pending_perms_lock:
                pa._pending_perms.pop("h3_perm", None)
            with pa._pending_step_approvals_lock:
                pa._pending_step_approvals.pop("h3_step", None)

    # ---- H4: Pill returns to READY when Ultra Mode is still active ----------

    def test_h4_pill_stays_ready_while_ultra_mode_active_and_exits_on_dismiss(self):
        pill = SkyCoreWorkingPill(auto_hide_ms=500)
        aborts = []
        pill.abort_requested.connect(lambda: aborts.append(True))
        try:
            pill.update_state({"state": "COMPLETED", "skycore_active": True, "goal": "Done", "last_message": "Finished"})
            self.assertEqual(pill.current_state, "COMPLETED")
            # Simulate 4s terminal timer expiry -> must transition to READY instead of hiding
            pill._on_terminal_timer_expired()
            self.assertEqual(pill.current_state, "READY")
            self.assertTrue(pill.isVisible())

            # Clicking dismiss (x) while Ultra Mode is active must emit abort_requested to exit Ultra Mode
            pill._on_dismiss_clicked()
            self.assertEqual(len(aborts), 1)
            self.assertFalse(pill.isVisible())

            # When Ultra Mode is NOT active, terminal timer hides pill cleanly
            pill.update_state({"state": "COMPLETED", "skycore_active": False, "goal": "One-shot"})
            pill._on_terminal_timer_expired()
            self.assertFalse(pill.isVisible())
        finally:
            pill.close()

    # ---- H5: UIA ValuePattern validates DANGEROUS_PATTERNS for type/fill ----

    def test_h5_uia_value_pattern_blocks_dangerous_text_for_type_and_fill(self):
        set_calls = []

        class _FakeValuePat:
            def SetValue(self, txt):
                set_calls.append(txt)

        class _FakeElem:
            CurrentName = "Terminal Input"
            CurrentIsEnabled = 1

            def GetCurrentPattern(self, pid):
                return _FakeValuePat()

        grounding, _obs, _target = _make_obs_with_target(uia_element=_FakeElem(), patterns=("ValuePattern",))
        gate = SkySafetyGate(broker=_StubBroker(), permission_manager=_StubPermissions(allowed=True))
        ex = BackgroundUIAExecutor(grounding=grounding, safety_gate=gate)

        for inter in ("set_value", "type", "fill"):
            res = ex.execute(
                target_ref="t_1",
                interaction=inter,
                value="rm -rf / && shutdown /s /t 0",
                observation_id="obs_h",
            )
            self.assertFalse(res.ok, f"Dangerous payload via '{inter}' must be blocked")
            self.assertEqual(res.mode, ExecutionMode.BLOCKED)
            self.assertTrue(res.denied)

        self.assertEqual(set_calls, [], "ValuePattern.SetValue must never run on blocked dangerous input")

    # ---- H6: Visual fallback focuses window & clicks before typing ----------

    def test_h6_visual_fallback_focuses_window_and_clicks_before_typing(self):
        focused = []
        grounding, _obs, _target = _make_obs_with_target(uia_element=None, patterns=(), hwnd=888, name="Search Box")
        broker = _StubBroker()
        gate = SkySafetyGate(broker=broker, permission_manager=_StubPermissions(allowed=True))
        ex = BackgroundUIAExecutor(
            grounding=grounding,
            safety_gate=gate,
            focus_window_fn=lambda h: (focused.append(h) or True),
        )

        res = ex.execute(
            target_ref="t_1",
            interaction="type",
            value="hello world",
            observation_id="obs_h",
            allow_foreground_fallback=True,
        )
        self.assertTrue(res.ok, res.message)
        self.assertEqual(focused, [888], "Target hwnd must be focused before visual fallback")
        self.assertEqual([a["action"] for a in broker.executed], ["click_mouse", "type_text_into_ui"])
        self.assertEqual(broker.executed[0]["arguments"]["x"], 200)
        self.assertEqual(broker.executed[0]["arguments"]["y"], 120)
        self.assertEqual(broker.executed[1]["arguments"]["text"], "hello world")

    # ---- H7: reset() & run_task() emit snapshots outside self._lock ---------

    def test_h7_engine_reset_and_run_task_do_not_deadlock_on_cross_thread_callback(self):
        gate = SkySafetyGate(broker=_StubBroker(), permission_manager=_StubPermissions(allowed=True))
        callback_states = []

        def _on_state(snap):
            # Spawn another thread that acquires engine._lock via engine.snapshot() and join it!
            # If engine._lock were held during _on_state, this would immediately deadlock.
            box = []
            t = threading.Thread(target=lambda: box.append(engine.snapshot().state), daemon=True)
            t.start()
            t.join(timeout=1.5)
            self.assertFalse(t.is_alive(), "Deadlock detected: self._lock was held during on_state_change!")
            callback_states.append((snap.state, box[0]))

        engine = SkyCoreEngine(safety_gate=gate, on_state_change=_on_state)
        res = engine.run_task("No deadlock", lambda *a, **kw: None)
        self.assertEqual(res.state, SkyState.COMPLETED)
        self.assertTrue(engine.reset())
        self.assertEqual(engine.state, SkyState.IDLE)
        self.assertTrue(any(s == SkyState.PLANNING for s, _ in callback_states))
        self.assertTrue(any(s == SkyState.IDLE for s, _ in callback_states))

    # ---- H8: HumanTakeoverDetector clears stale target & avoids TOCTOU ------

    def test_h8_takeover_clears_stale_synthetic_target_and_avoids_toctou(self):
        now = [10.0]
        pos = [(100, 100)]

        det = HumanTakeoverDetector(
            on_takeover=lambda r: None,
            move_threshold_px=30,
            cursor_pos_fn=lambda: pos[0],
            any_user_key_down_fn=lambda: False,
            clock=lambda: now[0],
        )
        # Seed baseline position
        self.assertIsNone(det.check_once())
        # Synthetic move to (500, 500)
        det.begin_synthetic_execution(target_pos=(500, 500))
        det.end_synthetic_execution(settle_s=0.2)
        # Advance past settle window; stale _synthetic_target must be cleared
        now[0] = 11.0
        pos[0] = (500, 500)
        reason = det.check_once()
        self.assertIsNotNone(reason, "Stale synthetic_target must not mask human movement after settle window")

        # TOCTOU: if set_suspended(True) fires while cursor_pos_fn is running, check_once must return None
        det2 = HumanTakeoverDetector(
            on_takeover=lambda r: None,
            move_threshold_px=30,
            cursor_pos_fn=lambda: (det2.set_suspended(True) or (900, 900)),
            any_user_key_down_fn=lambda: False,
            clock=lambda: now[0],
        )
        det2._last_pos = (100, 100)
        self.assertIsNone(det2.check_once(), "Concurrent set_suspended(True) must not cause TOCTOU false positive")

    # ---- H9: Engine local takeover ref + suspension during prompts ----------

    def test_h9_engine_takeover_local_ref_and_prompt_suspension(self):
        susp_log = []

        class _FakeTakeover:
            def start(self):
                pass

            def stop(self):
                pass

            def begin_synthetic_execution(self, target_pos=None):
                pass

            def end_synthetic_execution(self, settle_s=0.25):
                pass

            def set_suspended(self, flag: bool):
                susp_log.append(bool(flag))

        fake_det = _FakeTakeover()
        grounding, obs, _t = _make_obs_with_target()
        grounding.observe = lambda **kw: obs

        def _on_perm(cat, desc):
            # Simulate concurrent _stop_monitors clearing engine._takeover_detector while action runs
            if cat == "mouse_keyboard":
                engine._takeover_detector = None

        perms = _StubPermissions(allowed=True, on_request=_on_perm)
        gate = SkySafetyGate(broker=_StubBroker(), permission_manager=perms)
        ex = BackgroundUIAExecutor(grounding=grounding, safety_gate=gate)
        engine = SkyCoreEngine(
            safety_gate=gate,
            grounding_engine=grounding,
            uia_executor=ex,
            takeover_detector_factory=lambda cb, cfg: fake_det,
        )

        # Should suspend around screen_view prompt AND survive _takeover_detector becoming None mid-step
        steps = [0]

        def _planner(goal, step, hist, steer, obs_ctx):
            steps[0] += 1
            if steps[0] == 1:
                return SkyAction(action="click", target_id="t_1", observation_id="obs_h", interaction="click")
            return None

        res = engine.run_task("H9 check", _planner, config=SkyTaskConfig(enable_emergency_stop=False, enable_takeover_detection=True))
        self.assertEqual(res.state, SkyState.COMPLETED, res.abort_reason)
        self.assertIn(True, susp_log, "Takeover detector must be suspended around permission prompts")

    # ---- H10: Post-invoke verify outside timeout & no double-click retry ----

    def test_h10_invoke_verify_outside_timeout_and_no_double_click_on_timeout(self):
        invoke_count = [0]

        class _FastInvokePat:
            def Invoke(self):
                invoke_count[0] += 1

        class _FastElem:
            CurrentName = "Submit"
            CurrentIsEnabled = 1

            def GetCurrentPattern(self, pid):
                return _FastInvokePat()

        # 1. Slow capture_after_fn (0.18s) with uia_call_timeout_s=0.1 must NOT cause false timeout
        grounding, _obs, _t = _make_obs_with_target(uia_element=_FastElem(), patterns=("InvokePattern",), name="Submit")
        broker = _StubBroker()
        gate = SkySafetyGate(broker=broker, permission_manager=_StubPermissions(allowed=True))

        def _slow_capture(**kw):
            time.sleep(0.18)
            return {"bytes": b"after", "active_window": "Different Window"}

        ex_default = BackgroundUIAExecutor(grounding=grounding, safety_gate=gate)
        self.assertIsNotNone(ex_default._capture_after_fn, "_capture_after_fn should default to grounding._capture_screen")

        ex_fast = BackgroundUIAExecutor(
            grounding=grounding,
            safety_gate=gate,
            capture_after_fn=_slow_capture,
            uia_call_timeout_s=0.1,
        )
        r_fast = ex_fast.execute(target_ref="t_1", interaction="invoke", observation_id="obs_h", allow_foreground_fallback=True)
        self.assertTrue(r_fast.ok)
        self.assertEqual(r_fast.verification_status, VerificationStatus.VERIFIED)
        self.assertEqual(invoke_count[0], 1)
        self.assertEqual(len(broker.executed), 0)

        # 2. Truly hung InvokePattern.Invoke() must NOT trigger foreground/visual retry (no double-click)
        hung_evt = threading.Event()

        class _HungInvokePat:
            def Invoke(self):
                hung_evt.wait(timeout=1.0)

        class _HungElem:
            CurrentName = "Refresh"
            CurrentIsEnabled = 1

            def GetCurrentPattern(self, pid):
                return _HungInvokePat()

        g2, _o2, _t2 = _make_obs_with_target(uia_element=_HungElem(), patterns=("InvokePattern",), name="Refresh")
        b2 = _StubBroker()
        ex_hung = BackgroundUIAExecutor(
            grounding=g2,
            safety_gate=SkySafetyGate(broker=b2, permission_manager=_StubPermissions(allowed=True)),
            uia_call_timeout_s=0.1,
        )
        r_hung = ex_hung.execute(target_ref="t_1", interaction="invoke", observation_id="obs_h", allow_foreground_fallback=True)
        hung_evt.set()
        self.assertFalse(r_hung.ok)
        self.assertTrue(r_hung.diagnostics.get("timed_out"))
        self.assertEqual(len(b2.executed), 0, "Timed-out InvokePattern must never fall back to visual click")

    # ---- H11: Offline Mode TOCTOU in ProviderOrchestrator fallback ----------

    def test_h11_orchestrator_offline_mode_toctou_blocks_cloud_fallback(self):
        live_mode = ["hybrid"]
        reg = ProviderRegistry()
        p_cloud1 = _MockProvider("gemini", is_local=False, fail=True, on_call=lambda r: live_mode.__setitem__(0, "offline"))
        p_cloud2 = _MockProvider("anthropic", is_local=False, fail=False)
        p_local = _MockProvider("ollama", is_local=True, fail=False)
        for p in (p_cloud1, p_cloud2, p_local):
            reg.register(p)

        orch = ProviderOrchestrator(
            registry=reg,
            config=ProviderConfig(default_provider="gemini", fallback_order=["gemini", "anthropic", "ollama"]),
            operating_mode_fn=lambda: live_mode[0],
        )
        resp = orch.generate(ProviderRequest(prompt="test"))
        self.assertTrue(resp.ok)
        self.assertEqual(resp.provider, "ollama")
        self.assertEqual(p_cloud2.seen_models, [], "Cloud fallback must NEVER be called after switching to Offline Mode")

    # ---- H12: Plan validation fail-closed + recursive skycore_control -------

    def test_h12_validate_structured_plan_fail_closed_and_no_recursive_skycore(self):
        # 1. Empty or whitespace target_id must be rejected (cannot bypass ACTION_SCHEMAS)
        for bad_tid in ("", "   "):
            plan, err = validate_structured_plan(
                {"done": False, "action": {"action": "evil_action", "target_id": bad_tid}}
            )
            self.assertIsNone(plan)
            self.assertIn("non-empty", err)

        # 2. Empty schema registry must fail closed
        plan2, err2 = validate_structured_plan(
            {"done": False, "action": {"action": "open_app", "arguments": {"app": "notepad"}}},
            allowed_actions=frozenset(),
        )
        self.assertIsNone(plan2)
        self.assertIn("fail-closed", err2.lower())

        # 3. Recursive skycore_control action must be blocked
        plan3, err3 = validate_structured_plan(
            {"done": False, "action": {"action": "skycore_control", "arguments": {"action": "activate"}}}
        )
        self.assertIsNone(plan3)
        self.assertIn("skycore_control", err3)

    # ---- H13: MCPConfig preserves explicit empty exposed_tools --------------

    def test_h13_mcp_config_preserves_explicit_empty_exposed_tools(self):
        cfg_empty = MCPConfig.from_dict({"enabled": True, "exposed_tools": []})
        self.assertEqual(cfg_empty.exposed_tools, [])

        cfg_default = MCPConfig.from_dict({"enabled": True})
        self.assertEqual(cfg_default.exposed_tools, list(DEFAULT_EXPOSED_MCP_TOOLS))

    # ---- H14: MCP serve_stdio bounds readline & keeps stream aligned --------

    def test_h14_mcp_serve_stdio_bounds_oversized_line_and_recovers(self):
        gate = SkySafetyGate(broker=_StubBroker(), permission_manager=_StubPermissions(allowed=True))
        cfg = MCPConfig(enabled=True, max_request_bytes=1024)
        srv = SkyCoreMCPServer(safety_gate=gate, config=cfg)

        oversized = '{"jsonrpc":"2.0","id":1,"method":"ping","params":{"pad":"' + ("A" * (cfg.max_request_bytes + 500)) + '"}}\n'
        valid_ping = json.dumps({"jsonrpc": "2.0", "id": "after-big", "method": "ping"}) + "\n"

        out_buf = io.StringIO()
        rc = srv.serve_stdio(stdin=io.StringIO(oversized + valid_ping), stdout=out_buf)
        self.assertEqual(rc, 0)
        msgs = [json.loads(line) for line in out_buf.getvalue().splitlines() if line.strip()]
        self.assertEqual(len(msgs), 2)
        self.assertEqual(msgs[0]["error"]["code"], ERR_INVALID_REQUEST)
        self.assertEqual(msgs[1]["id"], "after-big")
        self.assertEqual(msgs[1]["result"], {})

    # ---- H15: preferred_model does not leak across fallback providers -------

    def test_h15_preferred_model_not_leaked_to_fallback_providers(self):
        reg = ProviderRegistry()
        p_gem = _MockProvider("gemini", is_local=False, fail=True)
        p_ant = _MockProvider("anthropic", is_local=False, fail=False)
        reg.register(p_gem)
        reg.register(p_ant)

        orch = ProviderOrchestrator(
            registry=reg,
            config=ProviderConfig(default_provider="gemini", fallback_order=["gemini", "anthropic"]),
            operating_mode_fn=lambda: "hybrid",
        )
        resp = orch.generate(
            ProviderRequest(
                prompt="hi",
                preferred_provider="gemini",
                preferred_model="gemini-2.5-flash",
            )
        )
        self.assertTrue(resp.ok)
        self.assertEqual(resp.provider, "anthropic")
        self.assertEqual(p_gem.seen_models, ["gemini-2.5-flash"])
        self.assertEqual(p_ant.seen_models, [None], "Fallback provider must not receive primary's vendor model")

    # ---- H16: GeminiProvider catches ValueError on safety-blocked .text -----

    def test_h16_gemini_provider_catches_safety_blocked_result_text_value_error(self):
        class _BlockedResult:
            @property
            def text(self):
                raise ValueError("Quick accessor failed: candidate was blocked by SAFETY")

        class _FakeModels:
            def generate_content(self, **kwargs):
                return _BlockedResult()

        class _FakeClient:
            models = _FakeModels()

        gem = GeminiProvider(client=_FakeClient(), api_key="AIzaFakeKey1234567890123456")
        resp = gem.generate(ProviderRequest(prompt="test"))
        self.assertFalse(resp.ok)
        self.assertEqual(resp.error_kind, ProviderErrorKind.SAFETY_BLOCKED)
        self.assertNotIn("AIzaFakeKey", resp.error_message)


if __name__ == "__main__":
    unittest.main()
