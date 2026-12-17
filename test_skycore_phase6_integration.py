"""Phase 6 Full-System Integration, Concurrent MCP Cancellation & Adversarial Security Tests."""
from __future__ import annotations

import json
import os
import queue
import threading
import time
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication

from nova.skycore import (
    BackgroundUIAExecutor,
    HybridGroundingEngine,
    MCPConfig,
    ProviderCapabilities,
    ProviderConfig,
    ProviderErrorKind,
    ProviderOrchestrator,
    ProviderRegistry,
    ProviderRequest,
    ProviderResponse,
    SkyAction,
    SkyCoreAnnotationOverlay,
    SkyCoreEngine,
    SkyCoreMCPServer,
    SkyCoreModelPlanner,
    SkyCoreWorkingPill,
    SkyProvider,
    SkySafetyGate,
    SkyState,
    SkyTaskConfig,
    UIA_PATTERN_IDS,
)
from nova.skycore.mcp_server import ERR_CANCELLED, ERR_INTERNAL, ERR_SERVER_BUSY


class _QueueReader:
    """Thread-safe line stream backed by a Queue so tests can feed JSON-RPC lines incrementally."""

    def __init__(self):
        self._q: queue.Queue[str] = queue.Queue()

    def push(self, obj_or_line) -> None:
        if isinstance(obj_or_line, str):
            self._q.put(obj_or_line)
        else:
            self._q.put(json.dumps(obj_or_line) + "\n")

    def close(self) -> None:
        self._q.put("")

    def readline(self) -> str:
        return self._q.get()


class _QueueWriter:
    """Thread-safe line writer capturing JSON-RPC responses with arrival timestamps."""

    def __init__(self):
        self._q: queue.Queue[tuple[float, dict]] = queue.Queue()
        self.all_responses: list[dict] = []
        self._lock = threading.Lock()

    def write(self, data: str) -> int:
        for ln in data.splitlines():
            if ln.strip():
                obj = json.loads(ln)
                with self._lock:
                    self.all_responses.append(obj)
                self._q.put((time.monotonic(), obj))
        return len(data)

    def flush(self) -> None:
        pass

    def pop_response(self, timeout: float = 2.0) -> tuple[float, dict]:
        return self._q.get(timeout=timeout)


class _Perms:
    def __init__(self, allow=True):
        self.allow = allow
        self.calls = []

    def request_permission(self, cat, desc):
        self.calls.append((cat, desc))
        return self.allow


class _ConcurrentBroker:
    def __init__(self):
        self.started_evts: dict[str, threading.Event] = {}
        self.release_evts: dict[str, threading.Event] = {}
        self.raise_on: set[str] = set()

    def execute(self, proposed_action, **_kw):
        args = proposed_action.arguments if hasattr(proposed_action, "arguments") else (proposed_action.get("arguments") or {})
        expr = str(args.get("expression") or "")
        if expr in self.raise_on:
            raise RuntimeError(f"Simulated worker crash on {expr}")
        if expr in self.started_evts:
            self.started_evts[expr].set()
        if expr in self.release_evts:
            self.release_evts[expr].wait(timeout=3.0)
        return {"ok": True, "verified": True, "message": f"Result for {expr}"}


class TestPhase6MCPConcurrency(unittest.TestCase):
    def test_8_step_concurrent_stdio_cancellation_isolation_and_sub_100ms_latency(self):
        broker = _ConcurrentBroker()
        broker.started_evts["100+1"] = threading.Event()
        broker.release_evts["100+1"] = threading.Event()
        broker.started_evts["200+2"] = threading.Event()
        broker.release_evts["200+2"] = threading.Event()

        gate = SkySafetyGate(broker=broker, permission_manager=_Perms(True))
        cfg = MCPConfig(
            enabled=True,
            exposed_tools=["nova_calculator"],
            tool_timeout_s=5.0,
            max_concurrent_requests=4,
            max_pending_requests=8,
        )
        srv = SkyCoreMCPServer(safety_gate=gate, config=cfg)
        reader = _QueueReader()
        writer = _QueueWriter()

        srv_thread = threading.Thread(target=srv.serve_stdio, args=(reader, writer), daemon=True)
        srv_thread.start()
        try:
            # 1-2. Client starts long-running tool A and independent tool B
            reader.push({"jsonrpc": "2.0", "id": "req-A", "method": "tools/call", "params": {"name": "nova_calculator", "arguments": {"expression": "100+1"}}})
            self.assertTrue(broker.started_evts["100+1"].wait(timeout=1.0))

            reader.push({"jsonrpc": "2.0", "id": "req-B", "method": "tools/call", "params": {"name": "nova_calculator", "arguments": {"expression": "200+2"}}})
            self.assertTrue(broker.started_evts["200+2"].wait(timeout=1.0))

            # 3-4. Client sends ping while tools are running -> reader responds immediately without waiting!
            t_ping = time.monotonic()
            reader.push({"jsonrpc": "2.0", "id": "ping-1", "method": "ping"})
            ts_ping, resp_ping = writer.pop_response(timeout=1.0)
            self.assertEqual(resp_ping["id"], "ping-1")
            self.assertEqual(resp_ping["result"], {})
            self.assertLess((ts_ping - t_ping) * 1000.0, 100.0)

            # 5-6. Client cancels req-A (+ duplicate cancel + unknown cancel ID) -> ONLY req-A cancels (<100ms)
            t_cancel = time.monotonic()
            reader.push({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": "req-A"}})
            reader.push({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": "req-A"}})  # duplicate
            reader.push({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": "unknown-999"}})  # unknown

            ts_cancel_resp, resp_a = writer.pop_response(timeout=1.0)
            cancel_latency_ms = (ts_cancel_resp - t_cancel) * 1000.0
            self.assertEqual(resp_a["id"], "req-A")
            self.assertEqual(resp_a["error"]["code"], ERR_CANCELLED)
            self.assertLess(cancel_latency_ms, 100.0)

            # 7. Independent req-B continues normally and succeeds when released
            broker.release_evts["200+2"].set()
            _ts_b, resp_b = writer.pop_response(timeout=1.0)
            self.assertEqual(resp_b["id"], "req-B")
            self.assertFalse(resp_b["result"]["isError"])
            self.assertIn("200+2", resp_b["result"]["content"][0]["text"])

            # Release req-A thread cleanly and verify zero duplicate responses for req-A
            broker.release_evts["100+1"].set()
            time.sleep(0.05)
            ids = [r.get("id") for r in writer.all_responses]
            self.assertEqual(ids.count("req-A"), 1)
            self.assertEqual(ids.count("req-B"), 1)
            self.assertEqual(ids.count("ping-1"), 1)
        finally:
            broker.release_evts["100+1"].set()
            broker.release_evts["200+2"].set()
            reader.close()
            srv_thread.join(timeout=2.0)
        self.assertEqual(srv.active_request_count, 0)

    def test_mcp_request_limits_worker_exceptions_and_shutdown_cleanup(self):
        broker = _ConcurrentBroker()
        broker.started_evts["10+1"] = threading.Event()
        broker.release_evts["10+1"] = threading.Event()
        broker.started_evts["20+2"] = threading.Event()
        broker.release_evts["20+2"] = threading.Event()
        broker.raise_on.add("99+9")

        gate = SkySafetyGate(broker=broker, permission_manager=_Perms(True))
        cfg = MCPConfig(
            enabled=True,
            exposed_tools=["nova_calculator"],
            tool_timeout_s=5.0,
            max_concurrent_requests=2,
            max_pending_requests=2,
        )
        srv = SkyCoreMCPServer(safety_gate=gate, config=cfg)
        reader = _QueueReader()
        writer = _QueueWriter()

        srv_thread = threading.Thread(target=srv.serve_stdio, args=(reader, writer), daemon=True)
        srv_thread.start()
        try:
            # Fill capacity (2/2)
            reader.push({"jsonrpc": "2.0", "id": "h1", "method": "tools/call", "params": {"name": "nova_calculator", "arguments": {"expression": "10+1"}}})
            reader.push({"jsonrpc": "2.0", "id": "h2", "method": "tools/call", "params": {"name": "nova_calculator", "arguments": {"expression": "20+2"}}})
            self.assertTrue(broker.started_evts["10+1"].wait(timeout=1.0))
            self.assertTrue(broker.started_evts["20+2"].wait(timeout=1.0))

            # 3rd concurrent request exceeds max_pending_requests -> ERR_SERVER_BUSY
            reader.push({"jsonrpc": "2.0", "id": "h3", "method": "tools/call", "params": {"name": "nova_calculator", "arguments": {"expression": "1+1"}}})
            _, r_busy = writer.pop_response(timeout=1.0)
            self.assertEqual(r_busy["id"], "h3")
            self.assertEqual(r_busy["error"]["code"], ERR_SERVER_BUSY)

            # Release h1, test worker exception isolation (99+9 raises without crashing reader)
            broker.release_evts["10+1"].set()
            _, r_h1 = writer.pop_response(timeout=1.0)
            self.assertEqual(r_h1["id"], "h1")

            reader.push({"jsonrpc": "2.0", "id": "crash-1", "method": "tools/call", "params": {"name": "nova_calculator", "arguments": {"expression": "99+9"}}})
            _, r_boom = writer.pop_response(timeout=1.0)
            self.assertEqual(r_boom["id"], "crash-1")
            self.assertTrue(r_boom["result"]["isError"])

            # Shutdown cancels remaining active request h2 cleanly
            srv.shutdown()
            reader.close()
            srv_thread.join(timeout=2.0)
            self.assertFalse(srv_thread.is_alive())
            self.assertEqual(srv.active_request_count, 0)
        finally:
            broker.release_evts["10+1"].set()
            broker.release_evts["20+2"].set()
            reader.close()
            srv_thread.join(timeout=1.0)


class TestPhase6FullSystemAndAdversarial(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_complete_end_to_end_workflow_with_visuals_and_switch_to_skycore(self):
        import pc_assistant as pa

        # 1. Verify "Switch to SkyCore" trigger parsing
        self.assertEqual(pa.parse_skycore_trigger("Switch to SkyCore"), ("activate", ""))
        self.assertEqual(pa.parse_skycore_trigger("Use SkyCore to click Next"), ("run", "click Next"))
        self.assertEqual(pa.parse_skycore_trigger("Click Submit", skycore_active=True), ("run", "Click Submit"))
        self.assertEqual(pa.parse_skycore_trigger("Exit SkyCore", skycore_active=True), ("deactivate", ""))

        # 2. Full E2E: Grounding -> ProviderOrchestrator -> SkyCoreModelPlanner -> SkyCoreEngine -> BackgroundUIA -> Overlay + Pill
        class _FakeInvoke:
            def __init__(self, el):
                self.invoked = False
                self._el = el

            def Invoke(self):
                self.invoked = True
                self._el.CurrentIsEnabled = False  # Dismisses after invoke -> VERIFIED

        class _FakeEl:
            CurrentIsEnabled = True
            CurrentIsOffscreen = False
            CurrentBoundingRectangle = type("R", (), {"left": 200, "top": 200, "right": 340, "bottom": 250})()

            def __init__(self):
                self.pat = _FakeInvoke(self)

            def GetCurrentPattern(self, pid):
                return self.pat if pid == UIA_PATTERN_IDS["InvokePattern"] else None

        class _SeqProvider(SkyProvider):
            provider_id = "gemini"
            display_name = "Mock Gemini"
            default_model = "gemini-2.5-flash"

            def __init__(self):
                self.step = 0

            @property
            def capabilities(self):
                return ProviderCapabilities(supports_text=True, supports_json=True, supports_vision=True, is_local=False)

            def is_available(self, timeout_s=1.5):
                return True

            def generate(self, request: ProviderRequest) -> ProviderResponse:
                self.step += 1
                if self.step == 1:
                    txt = json.dumps({
                        "done": False,
                        "thought": "Click Next button via background UIA",
                        "action": {"action": "invoke", "marker_id": 1, "interaction": "invoke", "description": "Click Next"},
                    })
                else:
                    txt = json.dumps({"done": True, "thought": "Task finished", "action": None})
                return ProviderResponse(ok=True, provider="gemini", model="gemini-2.5-flash", text=txt, latency_ms=5.0)

        fake_el = _FakeEl()
        grounding = HybridGroundingEngine(
            capture_fn=lambda **_kw: {
                "bytes": b"",
                "screen_width": 1920,
                "screen_height": 1080,
                "image_width": 1280,
                "image_height": 720,
                "origin_x": 0,
                "origin_y": 0,
                "active_window": "Quiz Window",
            },
            uia_discover_fn=lambda h, m, n: [
                {"name": "Next", "control_type": "Button", "rect": (200, 200, 340, 250), "hwnd": h, "patterns": {"InvokePattern"}, "uia_element": fake_el}
            ],
            active_hwnd_fn=lambda: 101,
            is_window_hung_fn=lambda _h: False,
        )
        perms = _Perms(allow=True)
        gate = SkySafetyGate(broker=_ConcurrentBroker(), permission_manager=perms)
        executor = BackgroundUIAExecutor(grounding=grounding, safety_gate=gate, is_window_hung_fn=lambda _h: False)

        reg = ProviderRegistry()
        reg.register(_SeqProvider())
        orch = ProviderOrchestrator(reg, config=ProviderConfig(default_provider="gemini"), operating_mode_fn=lambda: "hybrid")
        planner = SkyCoreModelPlanner(orch)

        overlay = SkyCoreAnnotationOverlay()
        pill = SkyCoreWorkingPill(auto_hide_ms=5000)
        states_seen = []

        def _on_state(snap):
            d = snap.to_dict()
            states_seen.append(d["state"])
            overlay.handle_skycore_state(d)
            pill.update_state(d)

        engine = SkyCoreEngine(
            safety_gate=gate,
            on_state_change=_on_state,
            grounding_engine=grounding,
            uia_executor=executor,
            on_overlay_event=overlay.handle_overlay_event,
        )
        try:
            cfg = SkyTaskConfig(max_steps=5, enable_emergency_stop=False, enable_takeover_detection=False)
            snap = engine.run_task("Click Next", planner, config=cfg)

            self.assertEqual(snap.state, SkyState.COMPLETED)
            self.assertTrue(fake_el.pat.invoked)
            self.assertEqual(len(snap.history), 1)
            self.assertTrue(snap.history[0]["ok"] and snap.history[0]["verified"])
            self.assertEqual(snap.history[0]["execution_mode"], "background_uia")
            self.assertFalse(overlay.isVisible())  # Overlay cleared & hidden on completion
            self.assertEqual(pill.current_state, "COMPLETED")
            for req_st in ("PLANNING", "OBSERVING", "ACTING", "VERIFYING", "COMPLETED"):
                self.assertIn(req_st, states_seen)
        finally:
            overlay.close()
            pill.close()

    def test_adversarial_abort_in_every_active_state_releases_inputs_and_recovers(self):
        released = []
        gate = SkySafetyGate(broker=_ConcurrentBroker(), permission_manager=_Perms(True))
        engine = SkyCoreEngine(safety_gate=gate, release_inputs_fn=lambda: released.append("released"))
        cfg = SkyTaskConfig(max_steps=5, enable_emergency_stop=False, enable_takeover_detection=False)

        for target_state in ("OBSERVING", "PLANNING", "ACTING", "VERIFYING"):
            released.clear()

            def _observer(step):
                if target_state == "OBSERVING":
                    engine.abort("Double-Esc in OBSERVING")
                return {}

            def _planner(_g, _s, _h, _st):
                if target_state == "PLANNING":
                    engine.abort("Double-Esc in PLANNING")
                    return None
                return SkyAction(action="calculator_operation", arguments={"expression": "1+1"})

            def _verifier(_a, _r, _o):
                if target_state == "VERIFYING":
                    engine.abort("Double-Esc in VERIFYING")
                return True

            if target_state == "ACTING":
                orig_exec = gate.validate_and_execute

                def _abort_in_act(act, abort_event=None):
                    engine.abort("Double-Esc in ACTING")
                    return orig_exec(act, abort_event=abort_event)

                gate.validate_and_execute = _abort_in_act
                try:
                    snap = engine.run_task(f"Test {target_state}", _planner, observer=_observer, verifier=_verifier, config=cfg)
                finally:
                    gate.validate_and_execute = orig_exec
            else:
                snap = engine.run_task(f"Test {target_state}", _planner, observer=_observer, verifier=_verifier, config=cfg)

            self.assertEqual(snap.state, SkyState.ABORTED)
            self.assertTrue(len(released) >= 1)
            # Clean recovery back to IDLE
            self.assertTrue(engine.reset())
            self.assertEqual(engine.state, SkyState.IDLE)

    def test_voice_and_text_skycore_activation_phrases_and_live_transcription_intercept(self):
        import asyncio
        import types
        import pc_assistant as pa

        # 1. All required phrases + punctuation + spaced voice transcription ("sky core")
        for phrase in (
            "Switch to SkyCore",
            "Switch to SkyCore.",
            "Switch to Skycore mode.",
            "switch to sky core!",
            "switch to sky core mode",
            "Hey Nova, activate SkyCore",
            "Enter SkyCore mode",
        ):
            self.assertEqual(pa.parse_skycore_trigger(phrase, skycore_active=False), ("activate", ""), phrase)

        # Ambiguous truncated ASR fragments ("Switch to SkyCo.", "Switch to SkyCode") -> clarify, NEVER activate
        for frag in ("Switch to SkyCo.", "Switch to SkyCode", "activate skyco"):
            kind, _ = pa.parse_skycore_trigger(frag, skycore_active=False)
            self.assertEqual(kind, "clarify", frag)

        for phrase in ("Exit SkyCore", "Exit SkyCore.", "Return to normal Nova mode.", "return to normal nova"):
            self.assertEqual(pa.parse_skycore_trigger(phrase, skycore_active=True), ("deactivate", ""), phrase)

        self.assertEqual(
            pa.parse_skycore_trigger("Use SkyCore to open Notepad.", skycore_active=False),
            ("run", "open Notepad"),
        )
        # Normal Nova conversation is NOT intercepted when SkyCore is inactive
        self.assertEqual(pa.parse_skycore_trigger("What is the weather today?", skycore_active=False), ("none", ""))
        self.assertEqual(pa.parse_skycore_trigger("calculate 15 * 4", skycore_active=False), ("none", ""))

        # 2. Live voice input_transcription (chunked: "Switch to " + "SkyCore.") intercepts before Gemini Live
        emitted = []
        orig_emit = pa.emit
        pa.emit = lambda t, **kw: emitted.append({"t": t, **kw})
        pa._skycore_mode_state["skycore_active"] = False
        try:
            async def _run_live():
                mgr = pa.LiveManager(None)
                mgr.voice_output = False
                # Chunk 1: "Switch to "
                sc1 = types.SimpleNamespace(
                    interrupted=False,
                    input_transcription=types.SimpleNamespace(text="Switch to "),
                    model_turn=None,
                    output_transcription=None,
                    turn_complete=False,
                    interaction_status=None,
                )
                mgr._handle_response(None, types.SimpleNamespace(server_content=sc1))
                # Chunk 2: "SkyCore."
                sc2 = types.SimpleNamespace(
                    interrupted=False,
                    input_transcription=types.SimpleNamespace(text="SkyCore."),
                    model_turn=None,
                    output_transcription=None,
                    turn_complete=False,
                    interaction_status=None,
                )
                mgr._handle_response(None, types.SimpleNamespace(server_content=sc2))
                await asyncio.sleep(0.1)
                self.assertGreater(mgr._suppress_model_turn_until, time.monotonic())
                self.assertTrue(pa._skycore_mode_state["skycore_active"])
                # Deactivate cleanly
                await mgr._handle_skycore_utterance_async("Return to normal Nova mode", source="live_voice", from_voice=True)
                self.assertFalse(pa._skycore_mode_state["skycore_active"])

            asyncio.run(_run_live())
        finally:
            pa.emit = orig_emit
            pa._skycore_mode_state["skycore_active"] = False
            pa._mic_stream_state["mute_until"] = 0.0

        sc_states = [e.get("state") for e in emitted if e.get("t") == "skycore_state"]
        self.assertIn("READY", sc_states)
        self.assertIn("IDLE", sc_states)

    def test_ultra_mode_triggers_and_single_voice_handoff(self):
        import types
        import pc_assistant as pa

        # 1. Ultra Mode / Basic Mode trigger phrases
        for p in ("Switch to Ultra Mode", "change to ultra mode!", "Ultra Mode", "Activate Ultra Mode"):
            self.assertEqual(pa.parse_skycore_trigger(p, skycore_active=False), ("activate", ""), p)
        for p in ("Exit Ultra Mode", "Basic mode", "Switch to basic Nova", "Return to normal Nova mode"):
            self.assertEqual(pa.parse_skycore_trigger(p, skycore_active=True), ("deactivate", ""), p)
        self.assertEqual(
            pa.parse_skycore_trigger("Use Ultra Mode to open Notepad", skycore_active=False),
            ("run", "open Notepad"),
        )

        # 2. Single-voice handoff: while Ultra Mode is active, Gemini Live audio/text is completely suppressed
        emitted = []
        orig_emit = pa.emit
        pa.emit = lambda t, **kw: emitted.append({"t": t, **kw})
        pa._skycore_mode_state["skycore_active"] = True
        try:
            mgr = pa.LiveManager(None)
            mgr.voice_output = True
            mgr._suppress_model_turn_until = 0.0  # Even after timer expires, skycore_active keeps Gemini Live silent!
            audio_written = []
            mgr.player.write = lambda b: audio_written.append(b) or True

            sc_live = types.SimpleNamespace(
                interrupted=False,
                input_transcription=None,
                model_turn=types.SimpleNamespace(parts=[
                    types.SimpleNamespace(text="Gemini should stay silent", thought=False, inline_data=types.SimpleNamespace(data=b"\x01\x02"))
                ]),
                output_transcription=types.SimpleNamespace(text="Gemini should not talk"),
                turn_complete=False,
                interaction_status=None,
            )
            mgr._handle_response(None, types.SimpleNamespace(server_content=sc_live))
            self.assertEqual(audio_written, [])
            self.assertFalse(any(e.get("t") == "model" for e in emitted))

            # Exit Ultra Mode -> Gemini Live resumes speaking normally
            pa._skycore_mode_state["skycore_active"] = False
            mgr._handle_response(None, types.SimpleNamespace(server_content=sc_live))
            self.assertEqual(len(audio_written), 1)
            self.assertTrue(any(e.get("t") == "model" and "Gemini should not talk" in str(e.get("text")) for e in emitted))
        finally:
            pa.emit = orig_emit
            pa._skycore_mode_state["skycore_active"] = False
            pa._mic_stream_state["mute_until"] = 0.0


if __name__ == "__main__":
    unittest.main()
