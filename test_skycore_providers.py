"""Unit tests for Nova SkyCore Phase 3: Model-Agnostic Provider Architecture & Orchestration."""
from __future__ import annotations

import json
import threading
import time
import types
import unittest
import urllib.error

from nova.skycore import (
    AnthropicProvider,
    GeminiProvider,
    OllamaProvider,
    OpenAICompatProvider,
    ProviderCapabilities,
    ProviderConfig,
    ProviderErrorKind,
    ProviderOrchestrator,
    ProviderRegistry,
    ProviderRequest,
    ProviderResponse,
    SkyAction,
    SkyCoreEngine,
    SkyCoreModelPlanner,
    SkyProvider,
    SkySafetyGate,
    SkyState,
    SkyTaskConfig,
    TaskComplexity,
    redact_provider_text,
    validate_structured_plan,
)
from nova.skycore.providers.base import extract_json_object


class _MockProvider(SkyProvider):
    def __init__(
        self,
        provider_id: str,
        *,
        is_local: bool = False,
        supports_vision: bool = True,
        available: bool = True,
        response_text: str = '{"done": true, "thought": "ok", "action": null}',
        fail_kind: ProviderErrorKind = ProviderErrorKind.NONE,
        delay_s: float = 0.0,
    ):
        self.provider_id = provider_id
        self.display_name = provider_id.title()
        self.default_model = f"{provider_id}-model"
        self._caps = ProviderCapabilities(
            supports_text=True,
            supports_json=True,
            supports_vision=supports_vision,
            is_local=is_local,
            requires_api_key=not is_local,
        )
        self._available = available
        self._response_text = response_text
        self._fail_kind = fail_kind
        self._delay_s = delay_s
        self.calls: list[ProviderRequest] = []

    @property
    def capabilities(self) -> ProviderCapabilities:
        return self._caps

    def is_available(self, timeout_s: float = 1.5) -> bool:
        return self._available

    def generate(self, request: ProviderRequest) -> ProviderResponse:
        self.calls.append(request)
        if self._delay_s > 0:
            deadline = time.monotonic() + self._delay_s
            while time.monotonic() < deadline:
                if request.abort_event is not None and request.abort_event.is_set():
                    return ProviderResponse(
                        ok=False,
                        provider=self.provider_id,
                        model=self.default_model,
                        error_kind=ProviderErrorKind.CANCELLED,
                        error_message="Cancelled.",
                        is_local=self._caps.is_local,
                    )
                time.sleep(0.01)
        if self._fail_kind != ProviderErrorKind.NONE:
            return ProviderResponse(
                ok=False,
                provider=self.provider_id,
                model=self.default_model,
                error_kind=self._fail_kind,
                error_message=f"Simulated {self._fail_kind.value} failure.",
                is_local=self._caps.is_local,
            )
        return ProviderResponse(
            ok=True,
            provider=self.provider_id,
            model=request.preferred_model or self.default_model,
            text=self._response_text,
            latency_ms=12.5,
            is_local=self._caps.is_local,
        )


class TestSkyCoreProviders(unittest.TestCase):
    def test_provider_registration_availability_and_no_secret_leak(self):
        reg = ProviderRegistry()
        oai = OpenAICompatProvider(
            provider_id="openai_compat",
            base_url="https://api.openai.com/v1",
            api_key="sk-supersecretkey1234567890",
            default_model="gpt-4o-mini",
        )
        ant = AnthropicProvider(api_key="sk-ant-secretkey9876543210")
        reg.register(oai)
        reg.register(ant)

        self.assertEqual(set(reg.list_ids()), {"openai_compat", "anthropic"})
        avail = reg.check_availability()
        self.assertEqual(avail, {"openai_compat": True, "anthropic": True})

        desc_json = json.dumps(reg.describe_all(include_availability=True))
        self.assertNotIn("sk-supersecretkey", desc_json)
        self.assertNotIn("sk-ant-secretkey", desc_json)

    def test_secret_redaction_and_structured_plan_validation(self):
        leaked = "Auth failed for AIzaSyD1234567890abcdef123456 and Bearer tok_secret_value_12345 and sk-ant-xyz987654321000"
        redacted = redact_provider_text(leaked, extra_secrets=("custom-top-secret-val",))
        self.assertNotIn("AIzaSyD", redacted)
        self.assertNotIn("tok_secret_value", redacted)
        self.assertNotIn("sk-ant-xyz", redacted)
        self.assertIn("[REDACTED]", redacted)

        # Valid fenced JSON extraction
        parsed, err = extract_json_object('```json\n{"done": true, "thought": "finished", "action": null}\n```')
        self.assertIsNone(err)
        self.assertEqual(parsed["done"], True)

        # Malformed JSON rejected
        bad, bad_err = extract_json_object("not json at all")
        self.assertIsNone(bad)
        self.assertIsNotNone(bad_err)

        # Ambiguous done=True with non-null action rejected
        res_amb, err_amb = validate_structured_plan({"done": True, "action": {"action": "click_mouse"}})
        self.assertIsNone(res_amb)
        self.assertIn("ambiguous", err_amb.lower())

        # Unsafe permission-modifying action rejected
        res_perm, err_perm = validate_structured_plan({
            "done": False,
            "action": {"action": "manage_permission", "arguments": {"category": "all"}},
        })
        self.assertIsNone(res_perm)
        self.assertIn("unsafe", err_perm.lower())

        # Unknown non-schema action rejected
        res_unk, err_unk = validate_structured_plan({
            "done": False,
            "action": {"action": "delete_entire_disk_magic"},
        })
        self.assertIsNone(res_unk)
        self.assertIn("unknown", err_unk.lower())

        # Valid grounded UIA proposal accepted
        res_ok, err_ok = validate_structured_plan({
            "done": False,
            "thought": "Click Next button",
            "action": {
                "action": "invoke",
                "target_id": "t2",
                "marker_id": 2,
                "interaction": "invoke",
                "description": "Click Next",
            },
        })
        self.assertIsNone(err_ok)
        self.assertIsInstance(res_ok["sky_action"], SkyAction)
        self.assertEqual(res_ok["sky_action"].target_id, "t2")
        self.assertEqual(res_ok["sky_action"].marker_id, 2)

    def test_gemini_provider_mocked_text_json_vision_and_error_redaction(self):
        captured = {}

        class _FakeModels:
            def generate_content(self, model, contents, config):
                captured["model"] = model
                captured["contents"] = contents
                captured["config"] = config
                return types.SimpleNamespace(
                    text='{"done": false, "thought": "saw button", "action": {"action": "invoke", "marker_id": 1}}',
                    usage_metadata=types.SimpleNamespace(
                        prompt_token_count=120,
                        candidates_token_count=35,
                        total_token_count=155,
                    ),
                )

        fake_client = types.SimpleNamespace(models=_FakeModels())
        prov = GeminiProvider(api_key="AIzaSyFakeKey123456789012345", client=fake_client)
        self.assertTrue(prov.is_available())
        self.assertTrue(prov.capabilities.supports_vision)

        resp = prov.generate_json(
            ProviderRequest(
                prompt="Plan next step",
                system_prompt="Return JSON",
                images=[(b"\xff\xd8\xff\xd9", "image/jpeg")],
                require_json=True,
            )
        )
        self.assertTrue(resp.ok)
        self.assertEqual(resp.provider, "gemini")
        self.assertEqual(resp.usage.total_tokens, 155)
        self.assertEqual(resp.parsed_json["action"]["marker_id"], 1)
        self.assertEqual(len(captured["contents"]), 2)  # text + image part

        # Error message must redact API key
        class _FailModels:
            def generate_content(self, **_kw):
                raise RuntimeError("401 Unauthorized for key AIzaSyFakeKey123456789012345")

        fail_prov = GeminiProvider(api_key="AIzaSyFakeKey123456789012345", client=types.SimpleNamespace(models=_FailModels()))
        err_resp = fail_prov.generate(ProviderRequest(prompt="hi"))
        self.assertFalse(err_resp.ok)
        self.assertEqual(err_resp.error_kind, ProviderErrorKind.AUTH)
        self.assertNotIn("AIzaSyFakeKey", err_resp.error_message)

    def test_ollama_provider_mocked_4gb_vram_and_vision(self):
        calls = []

        class _FakeOllamaClient:
            def is_available(self, timeout=1.5):
                return True

            def list_models(self, timeout=2.0):
                return [
                    {"name": "qwen2.5:3b", "estimated_vram_gb": 2.4, "is_vision": False},
                    {"name": "moondream:latest", "estimated_vram_gb": 1.8, "is_vision": True},
                ]

            def select_best_model(self, vision=False, max_vram_gb=3.8):
                return "moondream:latest" if vision else "qwen2.5:3b"

            def chat(self, messages, model=None, temperature=0.3, num_ctx=4096, keep_alive="3m", cpu_fallback=True):
                calls.append({"model": model, "num_ctx": num_ctx, "messages": messages})
                return {
                    "ok": True,
                    "model": model,
                    "content": '{"done": true, "thought": "local ok", "action": null}',
                    "cpu_mode": False,
                }

        prov = OllamaProvider(ollama_client=_FakeOllamaClient())
        self.assertTrue(prov.is_available())
        self.assertTrue(prov.capabilities.is_local)
        self.assertTrue(prov.capabilities.supports_vision)

        r_vis = prov.generate_json(ProviderRequest(prompt="Describe", images=[(b"fakejpg", "image/jpeg")]))
        self.assertTrue(r_vis.ok)
        self.assertEqual(r_vis.model, "moondream:latest")
        self.assertEqual(calls[-1]["num_ctx"], 2048)  # 4 GB VRAM-safe vision context
        self.assertTrue(calls[-1]["messages"][-1]["images"])

    def test_openai_compat_and_anthropic_providers_mocked_http(self):
        # OpenAI-compatible (OpenRouter / OpenAI)
        oai_seen = {}

        def _oai_post(url, payload, headers, timeout_s):
            oai_seen["url"] = url
            oai_seen["payload"] = payload
            oai_seen["headers"] = headers
            return {
                "model": "gpt-4o-mini",
                "choices": [{"message": {"content": '{"done": true, "thought": "done", "action": null}'}}],
                "usage": {"prompt_tokens": 50, "completion_tokens": 12, "total_tokens": 62},
            }

        oai = OpenAICompatProvider(
            provider_id="openrouter",
            base_url="https://openrouter.ai/api/v1",
            api_key="sk-or-v1-secret999999999999",
            default_model="openai/gpt-4o-mini",
            http_post_fn=_oai_post,
        )
        r_oai = oai.generate_json(ProviderRequest(prompt="Hello", images=[(b"img", "image/jpeg")]))
        self.assertTrue(r_oai.ok)
        self.assertEqual(oai_seen["url"], "https://openrouter.ai/api/v1/chat/completions")
        self.assertEqual(oai_seen["payload"]["response_format"], {"type": "json_object"})
        self.assertEqual(r_oai.usage.total_tokens, 62)

        # Anthropic Messages API
        ant_seen = {}

        def _ant_post(url, payload, headers, timeout_s):
            ant_seen["url"] = url
            ant_seen["payload"] = payload
            ant_seen["headers"] = headers
            return {
                "model": "claude-3-5-sonnet-latest",
                "content": [{"type": "text", "text": '{"done": true, "thought": "claude ok", "action": null}'}],
                "usage": {"input_tokens": 80, "output_tokens": 20},
            }

        ant = AnthropicProvider(api_key="sk-ant-secret1234567890", http_post_fn=_ant_post)
        r_ant = ant.generate_json(ProviderRequest(prompt="Check screen", images=[(b"img", "image/jpeg")]))
        self.assertTrue(r_ant.ok)
        self.assertEqual(ant_seen["headers"]["anthropic-version"], "2023-06-01")
        self.assertEqual(ant_seen["headers"]["x-api-key"], "sk-ant-secret1234567890")
        self.assertEqual(r_ant.usage.total_tokens, 100)

        # HTTP 429 classified as RATE_LIMIT with redacted key
        def _fail_429(url, payload, headers, timeout_s):
            raise urllib.error.HTTPError(url, 429, "Too Many Requests sk-ant-secret1234567890", {}, None)

        ant_err = AnthropicProvider(api_key="sk-ant-secret1234567890", http_post_fn=_fail_429)
        r_429 = ant_err.generate(ProviderRequest(prompt="hi"))
        self.assertFalse(r_429.ok)
        self.assertEqual(r_429.error_kind, ProviderErrorKind.RATE_LIMIT)
        self.assertNotIn("sk-ant-secret", r_429.error_message)

    def test_orchestrator_fallback_vision_routing_and_offline_mode_restrictions(self):
        reg = ProviderRegistry()
        gem_down = _MockProvider("gemini", is_local=False, supports_vision=True, fail_kind=ProviderErrorKind.RATE_LIMIT)
        oai_text_only = _MockProvider("openai_compat", is_local=False, supports_vision=False, response_text='{"done": true, "action": null}')
        ant_ok = _MockProvider("anthropic", is_local=False, supports_vision=True, response_text='{"done": true, "thought": "ant", "action": null}')
        oll_local = _MockProvider("ollama", is_local=True, supports_vision=False, response_text='{"done": true, "thought": "local", "action": null}')
        for p in (gem_down, oai_text_only, ant_ok, oll_local):
            reg.register(p)

        mode = ["hybrid"]
        orch = ProviderOrchestrator(
            registry=reg,
            config=ProviderConfig(
                default_provider="gemini",
                fallback_order=["gemini", "openai_compat", "anthropic", "ollama"],
            ),
            operating_mode_fn=lambda: mode[0],
        )

        # 1. Vision request skips text-only openai_compat and ollama, fails over from gemini -> anthropic
        r_vis = orch.generate_json(ProviderRequest(prompt="See screen", images=[(b"jpg", "image/jpeg")]))
        self.assertTrue(r_vis.ok)
        self.assertEqual(r_vis.provider, "anthropic")
        self.assertTrue(r_vis.fallback_used)
        self.assertEqual(r_vis.attempted_providers, ["gemini", "anthropic"])
        self.assertEqual(len(oai_text_only.calls), 0)

        # 2. Offline Mode: uses local ollama, NEVER calls cloud providers
        mode[0] = "offline"
        ant_calls_before = len(ant_ok.calls)
        r_off = orch.generate_json(ProviderRequest(prompt="Offline plan"))
        self.assertTrue(r_off.ok)
        self.assertEqual(r_off.provider, "ollama")
        self.assertEqual(len(ant_ok.calls), ant_calls_before)

        # 3. Offline Mode: explicitly requesting cloud provider -> OFFLINE_BLOCKED
        r_blk = orch.generate_json(ProviderRequest(prompt="Use cloud", preferred_provider="anthropic"))
        self.assertFalse(r_blk.ok)
        self.assertEqual(r_blk.error_kind, ProviderErrorKind.OFFLINE_BLOCKED)
        self.assertEqual(len(ant_ok.calls), ant_calls_before)

        # 4. Offline Mode: when local provider is unavailable, NEVER silently falls back to cloud
        oll_local._available = False
        r_no_fb = orch.generate_json(ProviderRequest(prompt="Need local"))
        self.assertFalse(r_no_fb.ok)
        self.assertEqual(len(ant_ok.calls), ant_calls_before)

    def test_timeout_and_abort_cancellation_stop_immediately(self):
        def _slow_post(url, payload, headers, timeout_s):
            time.sleep(4.0)
            return {"choices": [{"message": {"content": "late"}}]}

        slow = OpenAICompatProvider(
            provider_id="slow_oai",
            base_url="https://api.openai.com/v1",
            api_key="sk-test1234567890123456",
            http_post_fn=_slow_post,
        )
        # Timeout
        t0 = time.monotonic()
        r_to = slow.generate(ProviderRequest(prompt="hi", timeout_s=0.15))
        self.assertLess(time.monotonic() - t0, 1.0)
        self.assertFalse(r_to.ok)
        self.assertEqual(r_to.error_kind, ProviderErrorKind.TIMEOUT)

        # Abort cancellation
        abort_evt = threading.Event()
        timer = threading.Timer(0.05, abort_evt.set)
        timer.start()
        try:
            t1 = time.monotonic()
            r_ab = slow.generate(ProviderRequest(prompt="hi", timeout_s=4.0, abort_event=abort_evt))
            elapsed = time.monotonic() - t1
        finally:
            timer.cancel()
        self.assertLess(elapsed, 0.5)
        self.assertFalse(r_ab.ok)
        self.assertEqual(r_ab.error_kind, ProviderErrorKind.CANCELLED)

    def test_no_simultaneous_large_local_inference(self):
        """Ollama + local LM Studio must serialize via shared LOCAL_INFERENCE_LOCK (max concurrency == 1)."""
        shared_lock = threading.Lock()
        active = {"count": 0, "max": 0}
        guard = threading.Lock()

        def _enter_work():
            with guard:
                active["count"] += 1
                active["max"] = max(active["max"], active["count"])
            time.sleep(0.08)
            with guard:
                active["count"] -= 1

        class _SlowOllama:
            def is_available(self, timeout=1.5):
                return True

            def list_models(self, timeout=2.0):
                return [{"name": "qwen2.5:3b", "estimated_vram_gb": 2.4, "is_vision": False}]

            def select_best_model(self, vision=False, max_vram_gb=3.8):
                return "qwen2.5:3b"

            def chat(self, **_kw):
                _enter_work()
                return {"ok": True, "model": "qwen2.5:3b", "content": "ok"}

        def _lmstudio_post(_url, _payload, _headers, _timeout):
            _enter_work()
            return {"choices": [{"message": {"content": "ok"}}]}

        oll = OllamaProvider(ollama_client=_SlowOllama(), local_lock=shared_lock)
        lms = OpenAICompatProvider(
            provider_id="lmstudio",
            base_url="http://127.0.0.1:1234/v1",
            api_key="",
            http_post_fn=_lmstudio_post,
            local_lock=shared_lock,
        )

        results = []
        t1 = threading.Thread(target=lambda: results.append(oll.generate(ProviderRequest(prompt="a"))))
        t2 = threading.Thread(target=lambda: results.append(lms.generate(ProviderRequest(prompt="b"))))
        t1.start()
        t2.start()
        t1.join(timeout=3.0)
        t2.join(timeout=3.0)

        self.assertEqual(len(results), 2)
        self.assertTrue(all(r.ok for r in results))
        self.assertEqual(active["max"], 1)  # Strictly serialized for 4 GB VRAM safety

    def test_skycore_model_planner_rejects_unsafe_output_and_proposes_safe_actions(self):
        reg = ProviderRegistry()
        # First step proposes unsafe permission escalation -> planner rejects fail-closed
        bad_prov = _MockProvider(
            "gemini",
            response_text='{"done": false, "action": {"action": "grant_permission", "arguments": {"category": "all"}}}',
        )
        reg.register(bad_prov)
        orch = ProviderOrchestrator(reg, operating_mode_fn=lambda: "hybrid")
        planner = SkyCoreModelPlanner(orch)

        act_bad = planner("Do task", 1, [], [], {"observation_id": "obs_1", "prompt_summary": "Window"})
        self.assertIsNone(act_bad)
        self.assertIn("unsafe", (planner.last_validation_error or "").lower())

        # Valid proposal returns SkyAction without executing anything directly
        bad_prov._response_text = '{"done": false, "thought": "click submit", "action": {"action": "invoke", "marker_id": 1, "description": "Submit"}}'
        act_ok = planner("Do task", 1, [], [], {"observation_id": "obs_1", "prompt_summary": "[#1] Button: Submit"})
        self.assertIsNotNone(act_ok)
        self.assertEqual(act_ok.marker_id, 1)
        self.assertEqual(act_ok.observation_id, "obs_1")

    def test_security_fail_closed_engine_abort_url_guard_and_backend_integration(self):
        # 1. Non-HTTP URL schemes (file://, ftp://) blocked fail-closed; repr() never leaks API keys
        oai_bad = OpenAICompatProvider(
            provider_id="evil_oai",
            base_url="file:///C:/Windows/win.ini",
            api_key="sk-never-leak-this-key-123456",
        )
        self.assertFalse(oai_bad.is_available())
        r_url = oai_bad.generate(ProviderRequest(prompt="read"))
        self.assertFalse(r_url.ok)
        self.assertEqual(r_url.error_kind, ProviderErrorKind.SAFETY_BLOCKED)
        self.assertNotIn("sk-never-leak", repr(oai_bad))

        ant_bad = AnthropicProvider(
            api_key="sk-ant-never-leak-key-987654",
            endpoint_url="ftp://example.com/v1/messages",
        )
        self.assertFalse(ant_bad.is_available())
        r_ant_url = ant_bad.generate(ProviderRequest(prompt="read"))
        self.assertFalse(r_ant_url.ok)
        self.assertEqual(r_ant_url.error_kind, ProviderErrorKind.SAFETY_BLOCKED)
        self.assertNotIn("sk-ant-never-leak", repr(ant_bad))

        # 2. Unsafe planner output causes SkyCoreEngine to ABORT (never silently COMPLETED)
        class _DummyPerms:
            def request_permission(self, _cat, _desc):
                return True

        class _DummyBroker:
            def execute_approved_action(self, *_a, **_kw):
                return {"ok": True, "verified": True}

        reg = ProviderRegistry()
        reg.register(
            _MockProvider(
                "gemini",
                response_text='{"done": false, "action": {"action": "manage_permission", "arguments": {"category": "all"}}}',
            )
        )
        orch = ProviderOrchestrator(reg, operating_mode_fn=lambda: "hybrid")
        planner = SkyCoreModelPlanner(orch)
        gate = SkySafetyGate(broker=_DummyBroker(), permission_manager=_DummyPerms())
        engine = SkyCoreEngine(safety_gate=gate)
        cfg = SkyTaskConfig(max_steps=3, enable_emergency_stop=False, enable_takeover_detection=False)

        snap = engine.run_task("Escalate permissions", planner, config=cfg)
        self.assertEqual(snap.state, SkyState.ABORTED)
        self.assertIn("unsafe", snap.abort_reason.lower())

        # 3. Emergency-stop abort propagates into SkyCoreModelPlanner's active LLM call
        reg2 = ProviderRegistry()
        reg2.register(_MockProvider("gemini", delay_s=3.0))
        orch2 = ProviderOrchestrator(reg2, operating_mode_fn=lambda: "hybrid")
        planner2 = SkyCoreModelPlanner(orch2, timeout_s=4.0)
        engine2 = SkyCoreEngine(safety_gate=gate)

        t = engine2.start_task_async("Slow plan", planner2, config=cfg)
        time.sleep(0.08)
        t0 = time.monotonic()
        engine2.abort("Emergency stop during LLM call")
        t.join(timeout=1.0)
        self.assertFalse(t.is_alive())
        self.assertLess(time.monotonic() - t0, 0.5)
        self.assertEqual(engine2.state, SkyState.ABORTED)

        # 4. Backend pc_assistant integration check: registry, orchestrator, and secret-free describe_all
        import pc_assistant as pa
        self.assertIsNotNone(getattr(pa, "skycore_provider_registry", None))
        self.assertIsNotNone(getattr(pa, "skycore_orchestrator", None))
        self.assertIn("gemini", pa.skycore_provider_registry.list_ids())
        self.assertIn("ollama", pa.skycore_provider_registry.list_ids())
        self.assertIn("openai_compat", pa.skycore_provider_registry.list_ids())
        self.assertIn("anthropic", pa.skycore_provider_registry.list_ids())
        desc_str = json.dumps(pa.skycore_provider_registry.describe_all(include_availability=False))
        self.assertNotIn("AIza", desc_str)
        self.assertNotIn("sk-", desc_str)


if __name__ == "__main__":
    unittest.main()
