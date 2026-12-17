"""Batch 3 (Medium M1-M25 & Low L1-L11) regression tests for Glass Nova + Nova SkyCore."""
from __future__ import annotations

import asyncio
import io
import json
import os
import threading
import time
import unittest
from unittest.mock import patch

import build_exe
import nova_tool_defs
import pc_assistant as pa
from nova.skycore.engine import SkyCoreEngine
from nova.skycore.executor import BackgroundUIAExecutor, VerificationStatus
from nova.skycore.grounding import (
    BoundingRect,
    GroundedObservation,
    GroundedTarget,
    GroundingSource,
    HybridGroundingEngine,
)
from nova.skycore.mcp_config import MCPConfig
from nova.skycore.mcp_server import SkyCoreMCPServer
from nova.skycore.providers.anthropic_provider import AnthropicProvider
from nova.skycore.providers.base import (
    ProviderCapabilities,
    ProviderErrorKind,
    ProviderRequest,
    ProviderResponse,
    SkyProvider,
)
from nova.skycore.providers.gemini_provider import GeminiProvider
from nova.skycore.providers.ollama_provider import OllamaProvider
from nova.skycore.providers.openai_compat import OpenAICompatProvider, _strip_url_userinfo
from nova.skycore.providers.registry import ProviderConfig, ProviderOrchestrator, ProviderRegistry
from nova.skycore.safety import EmergencyStopMonitor, SkySafetyGate
from nova.skycore.types import InvalidStateTransitionError, SkyAction, SkyState, SkyTaskConfig


class _AllowPerms:
    def __init__(self):
        self.count = 0

    def request_permission(self, category: str, description: str = "") -> bool:
        self.count += 1
        return True


class _OkBroker:
    def __init__(self):
        self.calls: list[dict] = []

    def execute(self, action_dict: dict) -> dict:
        self.calls.append(dict(action_dict))
        return {"ok": True, "verified": True, "message": "ok"}


class TestBatch3MediumAndLowAuditFixes(unittest.TestCase):
    """Regression tests covering Medium (M1-M25) and Low (L1-L11) audit fixes."""

    def tearDown(self):
        pa._skycore_mode_state["skycore_active"] = False
        pa._skycore_mode_state["notify_chat"] = False
        pa._skycore_mode_state.pop("notify_voice_fn", None)

    # ---- Group 1: Ultra Mode, UI, IPC & Packaging (M1-M6, L1-L4) -----------

    def test_m1_m6_l3_l4_ultra_mode_turn_end_polite_prefixes_prompt_and_packaging(self):
        # M6: Polite prefixes stripped by parse_skycore_trigger
        self.assertEqual(pa.parse_skycore_trigger("please switch to ultra mode"), ("activate", ""))
        self.assertEqual(pa.parse_skycore_trigger("Can you please activate SkyCore mode?"), ("activate", ""))
        self.assertEqual(pa.parse_skycore_trigger("Hey Nova, could you exit ultra mode"), ("deactivate", ""))
        # M6: SYSTEM prompt documents SkyCore Ultra Mode
        self.assertIn("SkyCore Ultra Mode", nova_tool_defs.SYSTEM)
        self.assertIn("skycore_control", nova_tool_defs.SYSTEM)
        # L3: build_exe.HIDDEN_IMPORTS includes nova.skycore submodules
        self.assertIn("nova.skycore", build_exe.HIDDEN_IMPORTS)
        self.assertIn("nova.skycore.mcp_server", build_exe.HIDDEN_IMPORTS)
        self.assertIn("nova.skycore.providers.registry", build_exe.HIDDEN_IMPORTS)

        # M1 + L4: Starting a SkyCore task emits turn_end and registers voice completion summary callback
        emitted = []
        spoken_replies = []

        async def _run():
            with patch.object(pa.ducker, "start", return_value=None):
                mgr = pa.LiveManager(None)
            mgr.voice_output = True
            with (
                patch.object(pa, "emit", side_effect=lambda t, **kw: emitted.append((t, kw))),
                patch.object(pa.skycore_engine, "start_task_async", return_value=None),
                patch.object(mgr, "_speak_offline_tts", side_effect=lambda txt: spoken_replies.append(txt)),
            ):
                handled = await mgr._handle_skycore_utterance_async(
                    "Use Ultra Mode to open Notepad",
                    source="offline_voice",
                    from_voice=True,
                )
                self.assertTrue(handled)
                self.assertTrue(any(t == "turn_end" for t, _ in emitted), "M1: turn_end must be emitted on SkyCore start")
                # Simulate completion callback -> L4 voice summary should fire
                snap = pa.skycore_engine.snapshot()
                fake_snap = type("S", (), {"to_dict": lambda self: {**snap.to_dict(), "state": "COMPLETED", "goal": "open Notepad"}})()
                pa._on_skycore_state_change(fake_snap)

        asyncio.run(_run())
        self.assertTrue(any("SkyCore completed" in s for s in spoken_replies), "L4: voice completion summary must be spoken")

    # ---- Group 2: Engine, Grounding, Executor, Safety & Types (M8-M14, L1, L5-L8)

    def test_m9_m10_m11_l1_l6_l8_engine_and_config_hardening(self):
        # L8: SkyTaskConfig.normalized() treats explicit 0 as minimum 1 (not default 15)
        cfg0 = SkyTaskConfig(max_steps=0, max_duration_s=0.0).normalized()
        self.assertEqual(cfg0.max_steps, 1)
        self.assertEqual(cfg0.max_duration_s, 1.0)

        # M10: Dynamic planner reaching max_steps aborts cleanly WITHOUT an extra unabortable planner call
        planner_calls = []

        def _infinite_planner(goal, step, hist, steer, obs):
            planner_calls.append(step)
            return SkyAction(action="system_status", arguments={}, description=f"step {step}")

        overlay_events = []
        gate = SkySafetyGate(broker=_OkBroker(), permission_manager=_AllowPerms())
        eng = SkyCoreEngine(safety_gate=gate, on_overlay_event=lambda ev: overlay_events.append(ev))
        snap = eng.run_task("Bounded", _infinite_planner, config=SkyTaskConfig(max_steps=2, enable_emergency_stop=False, enable_takeover_detection=False))
        self.assertEqual(snap.state, SkyState.ABORTED)
        self.assertEqual(planner_calls, [1, 2], "M10: must NOT issue extra step-3 planner call after max_steps=2")

        # L6: abort() on COMPLETED does not poison _abort_evt
        eng.reset()
        snap_ok = eng.run_task("Done", lambda *a, **kw: None, config=SkyTaskConfig(enable_emergency_stop=False, enable_takeover_detection=False))
        self.assertEqual(snap_ok.state, SkyState.COMPLETED)
        self.assertFalse(eng.abort("late abort"))
        self.assertFalse(eng._abort_evt.is_set(), "L6: abort() on COMPLETED must not set _abort_evt")

        # M11: Concurrent start_task_async raises InvalidStateTransitionError while active
        hold = threading.Event()
        started = threading.Event()

        def _blocking_planner(*a, **kw):
            started.set()
            hold.wait(timeout=2.0)
            return None

        t = eng.start_task_async("First", _blocking_planner, config=SkyTaskConfig(enable_emergency_stop=False, enable_takeover_detection=False))
        self.assertTrue(started.wait(timeout=2.0))
        with self.assertRaises(InvalidStateTransitionError):
            eng.start_task_async("Second", lambda *a, **kw: None)
        hold.set()
        t.join(timeout=2.0)

        # M9: Exception inside _start_monitors still calls _stop_monitors via finally
        stopped = []

        class _BoomMonitor:
            def start(self):
                raise RuntimeError("monitor start boom")

            def stop(self):
                stopped.append(True)

        eng2 = SkyCoreEngine(
            safety_gate=gate,
            emergency_monitor_factory=lambda cb, cfg: _BoomMonitor(),
        )
        snap2 = eng2.run_task("Monitor fail", lambda *a, **kw: None, config=SkyTaskConfig(enable_emergency_stop=True, enable_takeover_detection=False))
        self.assertEqual(snap2.state, SkyState.ABORTED)
        self.assertEqual(stopped, [True], "M9: _stop_monitors must run even if _start_monitors raises")

    def test_m8_l7_grounding_bool_target_and_malformed_rects(self):
        raw_targets = [
            {"name": "Bad1", "rect": None, "patterns": ["InvokePattern"]},
            {"name": "Bad2", "rect": [10, 20], "patterns": ["InvokePattern"]},
            {"name": "Good1", "rect": (10, 10, 100, 40), "patterns": ["InvokePattern"]},
        ]
        g = HybridGroundingEngine(
            capture_fn=lambda **kw: {"bytes": b"", "active_window": "Win"},
            uia_discover_fn=lambda hwnd, meta, mx: raw_targets,
            active_hwnd_fn=lambda: 555,
        )
        obs = g.observe(max_targets=1, annotate=False)
        # L7: Malformed rects skipped before slicing to max_targets=1 -> Good1 is kept
        self.assertEqual(len(obs.targets), 1)
        self.assertEqual(obs.targets[0].name, "Good1")
        # M8: target_hwnd stored in screen_meta
        self.assertEqual(obs.screen_meta.get("target_hwnd"), 555)
        # L7: resolve_target(True) must return None (not target #1!)
        self.assertIsNone(obs.resolve_target(True))
        self.assertIsNotNone(obs.resolve_target(1))

    def test_m12_m13_executor_single_prompt_toggle_check_and_masked_password(self):
        # M13: TogglePattern honors check/uncheck desired state without redundant toggle
        toggle_calls = []

        class _TogglePat:
            CurrentToggleState = 1  # Already checked

            def Toggle(self):
                toggle_calls.append(True)
                self.CurrentToggleState = 0 if self.CurrentToggleState == 1 else 1

        class _ToggleElem:
            CurrentName = "Remember me"
            CurrentIsEnabled = 1

            def GetCurrentPattern(self, pid):
                return _TogglePat()

        t_chk = GroundedTarget(
            target_id="t1", marker_id=1, observation_id="o1", hwnd=10,
            name="Remember me", control_type="CheckBox", rect=BoundingRect(10, 10, 40, 40),
            patterns=frozenset({"TogglePattern"}), source=GroundingSource.UIA,
            confidence=1.0, uia_element=_ToggleElem(),
        )
        obs1 = GroundedObservation(
            observation_id="o1", timestamp="2026-01-01T00:00:00Z", monotonic_ts=time.monotonic(),
            hwnd=10, window_title="Login", screen_meta={}, annotated_image_bytes=b"",
            targets=[t_chk], screen_fingerprint="fp1",
        )
        g1 = HybridGroundingEngine(capture_fn=lambda **kw: {})
        g1._latest = obs1
        perms = _AllowPerms()
        ex = BackgroundUIAExecutor(grounding=g1, safety_gate=SkySafetyGate(broker=_OkBroker(), permission_manager=perms))
        r_chk = ex.execute("t1", interaction="check", observation_id="o1")
        self.assertTrue(r_chk.ok and r_chk.verified)
        self.assertEqual(toggle_calls, [], "M13: already-checked box must not be toggled off")

        # M13: ValuePattern accepts masked password readback ("••••••••")
        class _PwdPat:
            CurrentValue = ""

            def SetValue(self, txt):
                self.CurrentValue = "•" * len(txt)

        class _PwdElem:
            CurrentName = "PIN"
            CurrentIsEnabled = 1

            def GetCurrentPattern(self, pid):
                return _PwdPat()

        t_pwd = GroundedTarget(
            target_id="t2", marker_id=2, observation_id="o2", hwnd=10,
            name="PIN", control_type="Edit", rect=BoundingRect(10, 50, 200, 80),
            patterns=frozenset({"ValuePattern"}), source=GroundingSource.UIA,
            confidence=1.0, uia_element=_PwdElem(),
        )
        obs2 = GroundedObservation(
            observation_id="o2", timestamp="2026-01-01T00:00:00Z", monotonic_ts=time.monotonic(),
            hwnd=10, window_title="PIN", screen_meta={}, annotated_image_bytes=b"",
            targets=[t_pwd], screen_fingerprint="fp2",
        )
        g1._latest = obs2
        r_pwd = ex.execute("t2", interaction="set_value", value="1234", observation_id="o2")
        self.assertTrue(r_pwd.ok and r_pwd.verified, r_pwd.message)

    def test_l5_emergency_stop_monitor_restart_isolated_events(self):
        m = EmergencyStopMonitor(on_emergency_stop=lambda r: None, is_esc_down_fn=lambda: False)
        m.start()
        first_evt = m._stop_evt
        m.stop()
        self.assertTrue(first_evt.is_set())
        m.start()
        self.assertIsNot(m._stop_evt, first_evt, "L5: restart must create a fresh per-run Event")
        self.assertTrue(first_evt.is_set(), "L5: previous run's Event must remain permanently set")
        m.stop()

    # ---- Group 3: Providers & MCP (M15-M25, L9-L11) ------------------------

    def test_m15_m16_m17_orchestrator_json_override_exceptions_and_lock(self):
        class _NoJsonProvider(SkyProvider):
            provider_id = "nojson"
            display_name = "NoJSON"
            default_model = "m1"

            @property
            def capabilities(self):
                return ProviderCapabilities(supports_json=False, is_local=True)

            def is_available(self, timeout_s=1.5):
                return True

            def generate(self, request):
                return ProviderResponse(ok=True, provider="nojson", model="m1", text="plain", is_local=True)

        class _CrashingProvider(SkyProvider):
            provider_id = "crashy"
            display_name = "Crashy"
            default_model = "c1"

            @property
            def capabilities(self):
                return ProviderCapabilities(supports_json=True, is_local=True)

            def is_available(self, timeout_s=1.5):
                return True

            def generate(self, request):
                raise RuntimeError("boom inside generate")

        class _GoodJsonProvider(SkyProvider):
            provider_id = "goodjson"
            display_name = "GoodJSON"
            default_model = "g1"

            @property
            def capabilities(self):
                return ProviderCapabilities(supports_json=True, is_local=True)

            def is_available(self, timeout_s=1.5):
                return True

            def generate(self, request):
                return ProviderResponse(ok=True, provider="goodjson", model="g1", text='{"done": true, "action": null}', is_local=True)

        reg = ProviderRegistry()
        reg.register(_NoJsonProvider())
        reg.register(_CrashingProvider())
        reg.register(_GoodJsonProvider())
        # M17: thread-safe availability check
        avail = reg.check_availability()
        self.assertTrue(avail["goodjson"])

        orch = ProviderOrchestrator(
            registry=reg,
            config=ProviderConfig(default_provider="nojson", fallback_order=["nojson", "crashy", "goodjson"]),
            operating_mode_fn=lambda: "offline",
        )
        # M15 + M16: generate_json skips nojson (via require_json override), catches crashy exception, succeeds on goodjson!
        resp = orch.generate_json(ProviderRequest(prompt="test", require_json=False, timeout_s=-5.0))
        self.assertTrue(resp.ok)
        self.assertEqual(resp.provider, "goodjson")
        self.assertNotIn("nojson", resp.attempted_providers)

    def test_m18_m20_m21_m22_m23_m24_provider_hardening(self):
        # M18: URL userinfo stripped in info() & repr()
        self.assertEqual(_strip_url_userinfo("https://user:secret@api.example.com:8443/v1"), "https://api.example.com:8443/v1")
        oai = OpenAICompatProvider(
            base_url="https://alice:topsecret@api.example.com/v1",
            api_key="sk-test",
            http_post_fn=lambda *a: {"choices": [None]},  # M20: choices=[None]
        )
        self.assertNotIn("topsecret", repr(oai))
        self.assertNotIn("topsecret", oai.info()["base_url"])
        r_bad = oai.generate(ProviderRequest(prompt="hi"))
        self.assertFalse(r_bad.ok)
        self.assertEqual(r_bad.error_kind, ProviderErrorKind.INVALID_RESPONSE)

        # M21: AnthropicProvider merges consecutive user messages
        ant = AnthropicProvider(api_key="sk-ant-1234567890")
        msgs = ant._build_messages(
            ProviderRequest(
                prompt="second user msg",
                messages=[{"role": "user", "content": "first user msg"}],
            )
        )
        self.assertEqual(len(msgs), 1)
        self.assertEqual(msgs[0]["role"], "user")
        self.assertIn("first user msg", msgs[0]["content"])
        self.assertIn("second user msg", msgs[0]["content"])

        # M22 + M23 + L11: OllamaProvider caches capabilities, rejects empty content, adds JSON guard
        probe_calls = [0]

        class _FakeOllama:
            def select_best_model(self, vision=False, max_vram_gb=3.8):
                probe_calls[0] += 1
                return "llama3.2:3b"

            def chat(self, **kwargs):
                return {"ok": True, "model": "llama3.2:3b", "content": "   "}

        oll = OllamaProvider(ollama_client=_FakeOllama())
        _ = oll.capabilities
        _ = oll.capabilities
        self.assertEqual(probe_calls[0], 1, "M22: capabilities must cache vision probe instead of hammering HTTP")
        r_empty = oll.generate(ProviderRequest(prompt="hi", require_json=True))
        self.assertFalse(r_empty.ok, "M23: empty Ollama content must return ok=False")
        self.assertEqual(r_empty.error_kind, ProviderErrorKind.INVALID_RESPONSE)

        # M24: Explicit api_key="" must NOT fall back to GEMINI_API_KEY env var
        with patch.dict(os.environ, {"GEMINI_API_KEY": "AIzaEnvSecretKey1234567890"}):
            gem_empty = GeminiProvider(api_key="")
            self.assertFalse(gem_empty.is_available())

    def test_m25_l9_l10_mcp_notifications_and_config_persistence(self):
        # L10: MCPConfig preserves max_concurrent_requests & max_pending_requests across to_safe_dict/from_dict
        cfg = MCPConfig(enabled=True, max_concurrent_requests=6, max_pending_requests=24)
        roundtrip = MCPConfig.from_dict(cfg.to_safe_dict())
        self.assertEqual(roundtrip.max_concurrent_requests, 6)
        self.assertEqual(roundtrip.max_pending_requests, 24)

        # M25: JSON-RPC notifications (no 'id') for ping / tools/list / initialize must return None (no reply)
        gate = SkySafetyGate(broker=_OkBroker(), permission_manager=_AllowPerms())
        srv = SkyCoreMCPServer(safety_gate=gate, config=cfg)
        for method in ("initialize", "ping", "tools/list"):
            resp = srv.handle_message(json.dumps({"jsonrpc": "2.0", "method": method}))
            self.assertIsNone(resp, f"M25: notification '{method}' must not produce a JSON-RPC response")


if __name__ == "__main__":
    unittest.main()
