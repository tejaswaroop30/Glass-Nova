"""Batch 1 (Critical C1-C10) reproduction & regression tests for Glass Nova + Nova SkyCore."""
from __future__ import annotations

import asyncio
from http.server import BaseHTTPRequestHandler, HTTPServer
import io
import json
import threading
import time
import unittest
from unittest.mock import patch

import pc_assistant as pa
from nova.skycore.engine import SkyCoreEngine
from nova.skycore.grounding import GroundedObservation, run_uia_bounded
from nova.skycore.mcp_config import MCPConfig
from nova.skycore.mcp_server import ERR_INVALID_REQUEST, SkyCoreMCPServer
from nova.skycore.providers.anthropic_provider import AnthropicProvider
from nova.skycore.providers.base import ProviderErrorKind, ProviderRequest
from nova.skycore.providers.ollama_provider import OllamaProvider
from nova.skycore.providers.openai_compat import OpenAICompatProvider
from nova.skycore.safety import SkySafetyGate
from nova.skycore.types import SkyAction, SkyState, SkyTaskConfig


class _StubPermissions:
    def __init__(self, allowed_categories=None, block_event: threading.Event | None = None):
        self.allowed_categories = allowed_categories  # None => allow all
        self.block_event = block_event
        self.requests: list[tuple[str, str]] = []

    def request_permission(self, category: str, description: str = "") -> bool:
        self.requests.append((category, description))
        if self.block_event is not None:
            self.block_event.wait(timeout=2.0)
        if self.allowed_categories is None:
            return True
        return category in self.allowed_categories


class _StubBroker:
    def __init__(self):
        self.executed: list[dict] = []

    def execute(self, action_dict: dict) -> dict:
        self.executed.append(dict(action_dict))
        return {"ok": True, "action": action_dict.get("action"), "result": "ok"}


class TestBatch1CriticalAuditFixes(unittest.TestCase):
    """Reproduction and regression tests for Critical findings C1 through C10."""

    def tearDown(self):
        pa._skycore_mode_state["skycore_active"] = False
        pa._skycore_mode_state["suppress_model_turn_until"] = 0.0
        pa._mic_stream_state["mute_until"] = 0.0

    # ---- C1: Ultra Mode voice chunking & local PCM routing -----------------

    def test_c1_ultra_mode_voice_chunking_and_local_pcm_routing(self):
        # 1. Partial/chunked transcript "Exit" parsed with skycore_active=False must NOT spawn a task
        kind, payload = pa.parse_skycore_trigger("Exit", skycore_active=False)
        self.assertEqual(kind, "none")
        self.assertEqual(payload, "")

        # 2. Residual Gemini Live input_transcription "Exit" while skycore_active=True must NOT launch a task
        pa._skycore_mode_state["skycore_active"] = True
        launched_tasks: list[str] = []

        class _FakeTrans:
            text = "Exit"

        class _FakeSC:
            input_transcription = _FakeTrans()
            output_transcription = None
            model_turn = None
            turn_complete = False
            interrupted = False

        class _FakeResp:
            server_content = _FakeSC()
            tool_call = None

        async def _run_resp():
            with patch.object(pa.ducker, "start", return_value=None):
                mgr = pa.LiveManager(None)
            with patch.object(pa.skycore_engine, "start_task_async", side_effect=lambda *a, **kw: launched_tasks.append(a[0])):
                mgr._handle_response(None, _FakeResp())

        asyncio.run(_run_resp())
        self.assertEqual(launched_tasks, [], "Residual 1-word Gemini Live chunk must not launch a fake task")

        # 3. While skycore_active=True, _send_audio must route mic PCM to local Vosk, NEVER Gemini Live
        sent_to_live = []
        routed_to_local = []

        class _FakeSession:
            async def send_realtime_input(self, **kwargs):
                sent_to_live.append(kwargs)

        async def _test_send_audio():
            with patch.object(pa.ducker, "start", return_value=None):
                mgr = pa.LiveManager(None)
            mgr.session = _FakeSession()
            mgr.mic_on = True
            mgr.ready.set()
            pa._skycore_mode_state["skycore_active"] = True
            pa._mic_stream_state["mute_until"] = 0.0

            async def _fake_local_pcm(data: bytes, is_speech: bool, now: float):
                routed_to_local.append((data, is_speech))

            with patch.object(mgr, "_process_offline_voice_pcm", side_effect=_fake_local_pcm):
                await mgr._send_audio(b"\x01\x02" * 160)

        asyncio.run(_test_send_audio())
        self.assertEqual(len(routed_to_local), 1)
        self.assertEqual(len(sent_to_live), 0, "Gemini Live must not receive mic audio during Ultra Mode")

    # ---- C2: Gemini Live tool_call never dropped + skycore_control feedback -

    def test_c2_live_tool_call_declined_cleanly_and_control_emits_feedback(self):
        # 1. While skycore_active=True, non-skycore_control Live tool calls must still send a FunctionResponse
        pa._skycore_mode_state["skycore_active"] = True
        sent_tool_responses = []

        class _FakeSession:
            async def send_tool_response(self, **kwargs):
                sent_tool_responses.append(kwargs)

        class _FakeFC:
            id = "fc-123"
            name = "open_application"
            args = {"app": "notepad"}

        class _FakeTC:
            function_calls = [_FakeFC()]

        async def _run_tc():
            with patch.object(pa.ducker, "start", return_value=None):
                mgr = pa.LiveManager(None)
            sess = _FakeSession()
            mgr.session = sess
            await mgr._run_tool_call(sess, _FakeTC())

        asyncio.run(_run_tc())
        self.assertEqual(len(sent_tool_responses), 1, "Must send FunctionResponse to avoid Gemini Live protocol deadlock")
        fresps = sent_tool_responses[0]["function_responses"]
        self.assertEqual(fresps[0].id, "fc-123")
        self.assertFalse(fresps[0].response.get("ok", True))
        self.assertIn("Ultra Mode", fresps[0].response.get("message", ""))

        # 2. skycore_control(action="activate") must emit UI acknowledgement & activate Ultra Mode
        pa._skycore_mode_state["skycore_active"] = False
        emitted = []
        with patch.object(pa, "emit", side_effect=lambda t, **kw: emitted.append((t, kw))):
            res_act = pa.skycore_control("activate")
        self.assertTrue(res_act.get("ok"))
        self.assertTrue(pa._skycore_mode_state["skycore_active"])
        self.assertTrue(any(t == "model" and "Ultra Mode" in str(kw.get("text", "")) for t, kw in emitted))
        self.assertTrue(any(t == "turn_end" for t, _ in emitted))

        # 3. skycore_control(action="deactivate") emits feedback and deactivates Ultra Mode
        emitted.clear()
        with patch.object(pa, "emit", side_effect=lambda t, **kw: emitted.append((t, kw))):
            res_deact = pa.skycore_control("deactivate")
        self.assertTrue(res_deact.get("ok"))
        self.assertFalse(pa._skycore_mode_state["skycore_active"])
        self.assertTrue(any(t == "model" for t, _ in emitted))

        # 4. Voice deactivate preserves _suppress_model_turn_until so Gemini Live doesn't talk over exit TTS
        async def _test_deactivate_suppress():
            with patch.object(pa.ducker, "start", return_value=None):
                mgr = pa.LiveManager(None)
            pa._skycore_mode_state["skycore_active"] = True
            with patch.object(mgr, "_speak_offline_tts", return_value=None):
                handled = await mgr._handle_skycore_utterance_async("Exit Ultra Mode", source="voice")
            self.assertTrue(handled)
            self.assertFalse(pa._skycore_mode_state["skycore_active"])
            self.assertGreater(mgr._suppress_model_turn_until, time.monotonic())

        asyncio.run(_test_deactivate_suppress())

    # ---- C3: SkyCoreEngine OBSERVING enforces screen_view permission --------

    def test_c3_engine_observing_enforces_screen_view_permission(self):
        observe_calls = []

        class _FakeGrounding:
            def observe(self, **kwargs):
                observe_calls.append(kwargs)
                return GroundedObservation(
                    observation_id="obs-1",
                    timestamp="2026-01-01T00:00:00Z",
                    monotonic_ts=time.monotonic(),
                    hwnd=101,
                    window_title="Test",
                    screen_meta={"screen_width": 1920, "screen_height": 1080},
                    annotated_image_bytes=b"",
                    targets=[],
                    screen_fingerprint="fp-1",
                )

        # Denied screen_view -> must abort fail-closed and NEVER call observe()
        perms_deny = _StubPermissions(allowed_categories=set())
        gate_deny = SkySafetyGate(permission_manager=perms_deny, broker=_StubBroker())
        eng_deny = SkyCoreEngine(safety_gate=gate_deny, grounding_engine=_FakeGrounding())

        res_deny = eng_deny.run_task("Inspect the screen", lambda *a, **kw: None)
        self.assertEqual(res_deny.state, SkyState.ABORTED)
        self.assertIn("screen_view", res_deny.abort_reason)
        self.assertEqual(len(observe_calls), 0, "Grounding observe() must not execute when screen_view is denied")
        self.assertTrue(any(cat == "screen_view" for cat, _ in perms_deny.requests))

        # Allowed screen_view -> observe() executes normally
        perms_allow = _StubPermissions(allowed_categories={"screen_view"})
        gate_allow = SkySafetyGate(permission_manager=perms_allow, broker=_StubBroker())
        eng_allow = SkyCoreEngine(safety_gate=gate_allow, grounding_engine=_FakeGrounding())

        res_allow = eng_allow.run_task("Inspect the screen", lambda *a, **kw: None)
        self.assertEqual(res_allow.state, SkyState.COMPLETED)
        self.assertEqual(len(observe_calls), 1)

    # ---- C4: Whitespace-padded action names cannot bypass safety gate -------

    def test_c4_whitespace_padded_actions_cannot_bypass_safety_gate(self):
        broker = _StubBroker()
        perms = _StubPermissions()
        gate = SkySafetyGate(permission_manager=perms, broker=broker)

        # 1. Padded high-risk action must be normalized & classified high-risk
        act_del = SkyAction(action="  delete_file \t", arguments={"path": "C:/temp/x.txt"})
        self.assertEqual(act_del.to_broker_dict()["action"], "delete_file")
        self.assertTrue(gate.classify_high_risk(act_del))

        # 2. Padded AI self-grant permission attempt must be blocked fail-closed
        act_grant = SkyAction(
            action=" manage_permission\n",
            arguments={"action": "grant", "category": "system"},
        )
        self.assertTrue(gate.is_ai_permission_grant_attempt(act_grant))
        res = gate.validate_and_execute(act_grant)
        self.assertFalse(res.get("ok"))
        self.assertEqual(len(broker.executed), 0)

    # ---- C5: Persistent COM MTA worker reuse & hung-call recovery -----------

    def test_c5_persistent_mta_worker_reuse_and_hung_recovery(self):
        ok1, tid1, err1 = run_uia_bounded(lambda: threading.get_ident(), timeout_s=1.0)
        ok2, tid2, err2 = run_uia_bounded(lambda: threading.get_ident(), timeout_s=1.0)
        self.assertTrue(ok1, err1)
        self.assertTrue(ok2, err2)
        self.assertEqual(tid1, tid2, "Consecutive UIA calls should reuse the persistent MTA worker thread")

        # Simulate a hung UIA COM call that exceeds timeout
        unblock = threading.Event()
        ok_hung, _, err_hung = run_uia_bounded(lambda: unblock.wait(timeout=1.0), timeout_s=0.05)
        self.assertFalse(ok_hung)
        self.assertIn("timeout", err_hung.lower())

        # Next call must transparently spin up a fresh healthy MTA worker
        ok3, tid3, err3 = run_uia_bounded(lambda: threading.get_ident(), timeout_s=1.0)
        unblock.set()
        self.assertTrue(ok3, err3)
        self.assertNotEqual(tid3, tid1, "Hung MTA worker should be replaced with a fresh worker")

    # ---- C6: PAUSED state race cannot be overwritten or abort COMPLETED -----

    def test_c6_pause_race_during_completion_never_aborts_or_overwrites(self):
        broker = _StubBroker()
        gate = SkySafetyGate(permission_manager=_StubPermissions(), broker=broker)
        engine = SkyCoreEngine(safety_gate=gate)

        paused_seen = threading.Event()

        def _planner(goal, step, history, steering):
            # Trigger pause right before engine tries to transition PLANNING -> COMPLETED
            if step == 1:
                engine.pause("User paused mid-planning")
                paused_seen.set()
                return None
            return None

        def _resumer():
            if paused_seen.wait(timeout=2.0):
                time.sleep(0.05)
                # Confirm engine actually stayed in PAUSED instead of throwing InvalidStateTransitionError
                self.assertEqual(engine.state, SkyState.PAUSED)
                engine.resume()

        t = threading.Thread(target=_resumer, daemon=True)
        t.start()
        res = engine.run_task("Pause race test", _planner, config=SkyTaskConfig(max_steps=4))
        t.join(timeout=2.0)

        self.assertEqual(res.state, SkyState.COMPLETED, f"Paused run should resume and complete cleanly, got: {res.abort_reason}")

    # ---- C7: Unhashable / bool JSON-RPC IDs never crash MCP server ----------

    def test_c7_mcp_unhashable_and_bool_rpc_ids_rejected_safely(self):
        gate = SkySafetyGate(permission_manager=_StubPermissions(), broker=_StubBroker())
        srv = SkyCoreMCPServer(safety_gate=gate, config=MCPConfig(enabled=True))

        bad_messages = [
            {"jsonrpc": "2.0", "id": [1, 2], "method": "ping"},
            {"jsonrpc": "2.0", "id": {"k": "v"}, "method": "tools/call", "params": {"name": "skycore_status"}},
            {"jsonrpc": "2.0", "id": True, "method": "ping"},
        ]
        for msg in bad_messages:
            resp = srv.handle_message(json.dumps(msg))
            self.assertIsNotNone(resp)
            self.assertIsNone(resp["id"])
            self.assertEqual(resp["error"]["code"], ERR_INVALID_REQUEST)

        # Unhashable requestId in notifications/cancelled must not raise TypeError
        self.assertIsNone(
            srv.handle_message(
                json.dumps({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": {"x": 1}}})
            )
        )
        self.assertFalse(srv.cancel_request([1, 2]))
        self.assertFalse(srv.cancel_request(True))

        # Verify serve_stdio survives malformed IDs and still serves subsequent valid ping
        in_lines = "\n".join([
            json.dumps({"jsonrpc": "2.0", "id": [1], "method": "ping"}),
            json.dumps({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": {"bad": 1}}}),
            json.dumps({"jsonrpc": "2.0", "id": "ok-1", "method": "ping"}),
        ]) + "\n"
        out_buf = io.StringIO()
        rc = srv.serve_stdio(stdin=io.StringIO(in_lines), stdout=out_buf)
        self.assertEqual(rc, 0)
        out_msgs = [json.loads(line) for line in out_buf.getvalue().splitlines() if line.strip()]
        self.assertEqual(len(out_msgs), 2)
        self.assertEqual(out_msgs[0]["error"]["code"], ERR_INVALID_REQUEST)
        self.assertEqual(out_msgs[1]["id"], "ok-1")
        self.assertEqual(out_msgs[1]["result"], {})

    # ---- C8: MCP timeout aborts worker so late permission approval never runs

    def test_c8_mcp_timeout_aborts_late_permission_approval(self):
        perm_gate = threading.Event()
        perms = _StubPermissions(allowed_categories=None, block_event=perm_gate)
        broker = _StubBroker()
        gate = SkySafetyGate(permission_manager=perms, broker=broker)
        observe_calls = []

        class _FakeGrounding:
            def observe(self, **kwargs):
                observe_calls.append(kwargs)
                return GroundedObservation(
                    observation_id="obs-late",
                    timestamp="2026-01-01T00:00:00Z",
                    monotonic_ts=time.monotonic(),
                    hwnd=102,
                    window_title="Late",
                    screen_meta={"screen_width": 1920, "screen_height": 1080},
                    annotated_image_bytes=b"",
                    targets=[],
                    screen_fingerprint="fp-late",
                )

        cfg = MCPConfig(enabled=True, exposed_tools=["skycore_observe_screen"], tool_timeout_s=0.08)
        srv = SkyCoreMCPServer(safety_gate=gate, config=cfg, grounding_engine=_FakeGrounding())

        req_line = json.dumps({
            "jsonrpc": "2.0",
            "id": "t-1",
            "method": "tools/call",
            "params": {"name": "skycore_observe_screen", "arguments": {"max_targets": 5}},
        })
        resp = srv.handle_message(req_line)
        self.assertIsNotNone(resp)
        self.assertIn("result", resp)
        self.assertTrue(resp["result"]["isError"])
        self.assertIn("timed out", resp["result"]["content"][0]["text"].lower())

        # Now user clicks "Allow" late after timeout
        perm_gate.set()
        time.sleep(0.08)
        self.assertEqual(
            len(observe_calls),
            0,
            "Timed-out MCP tool must NOT execute grounding/broker action after a late permission approval",
        )

    # ---- C9: HTTP 3xx redirects blocked in OpenAICompat & Anthropic ---------

    def test_c9_providers_block_http_redirects(self):
        target_hits = []

        class _RedirectHandler(BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                pass

            def _handle(self):
                if self.path.startswith("/secret-target"):
                    target_hits.append(dict(self.headers))
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(b'{"choices":[{"message":{"content":"leaked"}}]}')
                    return
                self.send_response(302)
                self.send_header("Location", f"http://127.0.0.1:{self.server.server_port}/secret-target")
                self.end_headers()

            def do_GET(self):
                self._handle()

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0") or 0)
                if length:
                    self.rfile.read(length)
                self._handle()

        server = HTTPServer(("127.0.0.1", 0), _RedirectHandler)
        port = server.server_port
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()
        try:
            oai = OpenAICompatProvider(
                provider_id="lmstudio",
                base_url=f"http://127.0.0.1:{port}/v1",
                api_key="sk-secret-redirect-test-key",
            )
            self.assertFalse(oai.is_available(timeout_s=1.0))
            r_oai = oai.generate(ProviderRequest(prompt="hi", timeout_s=2.0))
            self.assertFalse(r_oai.ok)
            self.assertEqual(r_oai.error_kind, ProviderErrorKind.SAFETY_BLOCKED)

            ant = AnthropicProvider(
                api_key="sk-ant-secret-redirect-key",
                endpoint_url=f"http://127.0.0.1:{port}/v1/messages",
            )
            r_ant = ant.generate(ProviderRequest(prompt="hi", timeout_s=2.0))
            self.assertFalse(r_ant.ok)
            self.assertEqual(r_ant.error_kind, ProviderErrorKind.SAFETY_BLOCKED)

            self.assertEqual(target_hits, [], "Redirect target must never be contacted")
        finally:
            server.shutdown()
            server.server_close()

    # ---- C10: Timed-out local lock waiter never launches zombie inference ---

    def test_c10_local_vram_lock_timeout_prevents_zombie_inference(self):
        vram_lock = threading.Lock()
        ollama_calls = []
        oai_calls = []

        class _FakeOllama:
            def select_best_model(self, vision=False, max_vram_gb=3.8):
                return "llama3.2:3b"

            def chat(self, **kwargs):
                ollama_calls.append(kwargs)
                return {"ok": True, "model": "llama3.2:3b", "content": "zombie"}

        oll = OllamaProvider(ollama_client=_FakeOllama(), local_lock=vram_lock)
        lm = OpenAICompatProvider(
            provider_id="lmstudio",
            base_url="http://127.0.0.1:1234/v1",
            http_post_fn=lambda url, payload, headers, timeout_s: (
                oai_calls.append(url) or {"choices": [{"message": {"content": "zombie"}}]}
            ),
            local_lock=vram_lock,
        )

        # Hold the VRAM lock while both local providers time out
        vram_lock.acquire()
        try:
            r_oll = oll.generate(ProviderRequest(prompt="test", timeout_s=0.08))
            r_lm = lm.generate(ProviderRequest(prompt="test", timeout_s=0.08))
            self.assertFalse(r_oll.ok)
            self.assertEqual(r_oll.error_kind, ProviderErrorKind.TIMEOUT)
            self.assertFalse(r_lm.ok)
            self.assertEqual(r_lm.error_kind, ProviderErrorKind.TIMEOUT)
        finally:
            vram_lock.release()

        # Give any zombie worker plenty of time to misfire if not properly guarded
        time.sleep(0.15)
        self.assertEqual(len(ollama_calls), 0, "Timed-out Ollama request must not launch zombie inference")
        self.assertEqual(len(oai_calls), 0, "Timed-out local OpenAI-compat request must not launch zombie inference")


if __name__ == "__main__":
    unittest.main()
