"""Unit tests for Nova SkyCore Phase 5: Optional Local Stdio MCP Integration."""
from __future__ import annotations

import io
import json
import tempfile
import threading
import time
import unittest
from pathlib import Path

from nova.skycore import (
    DEFAULT_EXPOSED_MCP_TOOLS,
    FORBIDDEN_MCP_TOOLS,
    MCPConfig,
    MCP_PROTOCOL_VERSION,
    OpenAICompatProvider,
    ProviderOrchestrator,
    ProviderRegistry,
    SkyCoreEngine,
    SkyCoreMCPServer,
    SkySafetyGate,
    SkyState,
    SkyTaskConfig,
    load_mcp_config,
    save_mcp_config,
)
from nova.skycore.mcp_server import (
    ERR_CANCELLED,
    ERR_INVALID_PARAMS,
    ERR_INVALID_REQUEST,
    ERR_METHOD_NOT_FOUND,
    ERR_PARSE,
    ERR_UNAUTHORIZED,
)


class _StubPermissions:
    def __init__(self, allowed_categories=None):
        self.allowed = set(allowed_categories or ())
        self.requests = []

    def request_permission(self, category: str, description: str) -> bool:
        self.requests.append((category, description))
        return category in self.allowed


class _StubBroker:
    def __init__(self, delay_s: float = 0.0, leak_secret: str = ""):
        self.calls = []
        self.delay_s = delay_s
        self.leak_secret = leak_secret

    def execute(self, proposed_action, **_kw):
        if self.delay_s > 0:
            time.sleep(self.delay_s)
        action_name = proposed_action.action if hasattr(proposed_action, "action") else str(proposed_action.get("action", ""))
        arguments = proposed_action.arguments if hasattr(proposed_action, "arguments") else dict(proposed_action.get("arguments", {}))
        self.calls.append((action_name, dict(arguments)))
        msg = f"Executed {action_name}"
        if self.leak_secret:
            msg += f" using key {self.leak_secret}"
        return {"ok": True, "verified": True, "message": msg, "action": action_name}


class TestSkyCoreMCP(unittest.TestCase):
    def test_disabled_by_default_and_config_sanitizes_forbidden_tools(self):
        cfg = MCPConfig()
        self.assertFalse(cfg.enabled)
        self.assertEqual(cfg.exposed_tools, list(DEFAULT_EXPOSED_MCP_TOOLS))

        # Forbidden tools (shell, python, permissions, filesystem) can NEVER be exposed
        sanitized = cfg.set_exposed_tools([
            "skycore_status",
            "run_safe_python",
            "manage_permission",
            "delete_file",
            "exec_shell",
            "unknown_magic_tool",
            "nova_calculator",
        ])
        self.assertEqual(sanitized, ["skycore_status", "nova_calculator"])
        for bad in ("run_safe_python", "manage_permission", "delete_file", "exec_shell"):
            self.assertIn(bad, FORBIDDEN_MCP_TOOLS)

        # Persistence round-trip via DPAPI helper
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "mcp_cfg.json"
            cfg.set_enabled(True)
            self.assertTrue(save_mcp_config(cfg, path=p))
            loaded = load_mcp_config(path=p)
            self.assertTrue(loaded.enabled)
            self.assertEqual(loaded.exposed_tools, ["skycore_status", "nova_calculator"])

        # Disabled server refuses to start or handle messages
        gate = SkySafetyGate(broker=_StubBroker(), permission_manager=_StubPermissions())
        disabled_srv = SkyCoreMCPServer(safety_gate=gate, config=MCPConfig(enabled=False))
        self.assertEqual(disabled_srv.serve_stdio(io.StringIO(""), io.StringIO()), 1)
        resp = disabled_srv.handle_message(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}))
        self.assertEqual(resp["error"]["code"], ERR_UNAUTHORIZED)

    def test_stdio_startup_discovery_tool_call_and_clean_shutdown(self):
        broker = _StubBroker()
        perms = _StubPermissions()
        gate = SkySafetyGate(broker=broker, permission_manager=perms)
        cfg = MCPConfig(enabled=True, exposed_tools=["skycore_status", "nova_calculator"])
        srv = SkyCoreMCPServer(safety_gate=gate, config=cfg)

        requests = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "ping"},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/list"},
            {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "nova_calculator", "arguments": {"expression": "12*12"}}},
        ]
        stdin_buf = io.StringIO("\n".join(json.dumps(r) for r in requests) + "\n")
        stdout_buf = io.StringIO()

        rc = srv.serve_stdio(stdin=stdin_buf, stdout=stdout_buf)
        self.assertEqual(rc, 0)
        self.assertFalse(srv.is_running)

        lines = [json.loads(ln) for ln in stdout_buf.getvalue().strip().splitlines()]
        self.assertEqual(len(lines), 4)  # notification produces no response
        self.assertEqual(lines[0]["result"]["protocolVersion"], MCP_PROTOCOL_VERSION)
        self.assertEqual(lines[1]["result"], {})

        discovered = [t["name"] for t in lines[2]["result"]["tools"]]
        self.assertEqual(discovered, ["skycore_status", "nova_calculator"])

        call_res = lines[3]["result"]
        self.assertFalse(call_res["isError"])
        self.assertEqual(broker.calls, [("calculator_operation", {"expression": "12*12"})])

    def test_schema_validation_unauthorized_and_malformed_requests(self):
        gate = SkySafetyGate(broker=_StubBroker(), permission_manager=_StubPermissions())
        cfg = MCPConfig(enabled=True, exposed_tools=["nova_calculator", "nova_volume_control"], max_request_bytes=4096)
        srv = SkyCoreMCPServer(safety_gate=gate, config=cfg)

        # Malformed JSON -> -32700
        r_parse = srv.handle_message("{not valid json")
        self.assertEqual(r_parse["error"]["code"], ERR_PARSE)

        # Invalid JSON-RPC envelope -> -32600
        r_env = srv.handle_message(json.dumps({"id": 1, "method": "ping"}))
        self.assertEqual(r_env["error"]["code"], ERR_INVALID_REQUEST)

        # Oversized request -> -32600
        r_big = srv.handle_message(" " * 5000)
        self.assertEqual(r_big["error"]["code"], ERR_PARSE)
        r_big_json = srv.handle_message(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping", "pad": "x" * 5000}))
        self.assertEqual(r_big_json["error"]["code"], ERR_INVALID_REQUEST)

        # Unknown method -> -32601
        r_meth = srv.handle_message(json.dumps({"jsonrpc": "2.0", "id": 2, "method": "resources/read"}))
        self.assertEqual(r_meth["error"]["code"], ERR_METHOD_NOT_FOUND)

        # Forbidden tool -> -32001
        r_forb = srv.handle_message(json.dumps({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "manage_permission", "arguments": {}}}))
        self.assertEqual(r_forb["error"]["code"], ERR_UNAUTHORIZED)

        # Valid catalog tool that is NOT exposed -> -32001
        r_unexp = srv.handle_message(json.dumps({"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "nova_open_app", "arguments": {"app": "notepad"}}}))
        self.assertEqual(r_unexp["error"]["code"], ERR_UNAUTHORIZED)

        # Missing required argument -> -32602
        r_miss = srv.handle_message(json.dumps({"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "nova_calculator", "arguments": {}}}))
        self.assertEqual(r_miss["error"]["code"], ERR_INVALID_PARAMS)

        # Unexpected extra argument -> -32602
        r_extra = srv.handle_message(json.dumps({"jsonrpc": "2.0", "id": 6, "method": "tools/call", "params": {"name": "nova_calculator", "arguments": {"expression": "1+1", "shell": "cmd.exe"}}}))
        self.assertEqual(r_extra["error"]["code"], ERR_INVALID_PARAMS)

        # Invalid enum value -> -32602
        r_enum = srv.handle_message(json.dumps({"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": {"name": "nova_volume_control", "arguments": {"action": "explode"}}}))
        self.assertEqual(r_enum["error"]["code"], ERR_INVALID_PARAMS)

    def test_permission_enforcement_and_secret_redaction(self):
        # 1. Permission denied blocks broker execution
        broker = _StubBroker(leak_secret="AIzaSySecretKey1234567890123456")
        perms_deny = _StubPermissions(allowed_categories=())
        gate_deny = SkySafetyGate(broker=broker, permission_manager=perms_deny)
        cfg = MCPConfig(enabled=True, exposed_tools=["nova_window_control", "skycore_list_providers", "nova_calculator"])
        srv_deny = SkyCoreMCPServer(safety_gate=gate_deny, config=cfg)

        r_deny = srv_deny.handle_message(json.dumps({
            "jsonrpc": "2.0",
            "id": 10,
            "method": "tools/call",
            "params": {"name": "nova_window_control", "arguments": {"action": "minimize"}},
        }))
        self.assertTrue(r_deny["result"]["isError"])
        self.assertEqual(broker.calls, [])

        # 2. Allowed tool redacts secrets from output AND skycore_list_providers never leaks API keys
        reg = ProviderRegistry()
        reg.register(OpenAICompatProvider(provider_id="openai_compat", api_key="sk-secret-key-9999999999999999"))
        orch = ProviderOrchestrator(reg, operating_mode_fn=lambda: "hybrid")
        srv_ok = SkyCoreMCPServer(safety_gate=gate_deny, config=cfg, provider_registry=reg, orchestrator=orch)

        r_calc = srv_ok.handle_message(json.dumps({
            "jsonrpc": "2.0",
            "id": 11,
            "method": "tools/call",
            "params": {"name": "nova_calculator", "arguments": {"expression": "2+2"}},
        }))
        calc_txt = r_calc["result"]["content"][0]["text"]
        self.assertNotIn("AIzaSySecretKey", calc_txt)
        self.assertIn("[REDACTED", calc_txt)

        r_provs = srv_ok.handle_message(json.dumps({
            "jsonrpc": "2.0",
            "id": 12,
            "method": "tools/call",
            "params": {"name": "skycore_list_providers", "arguments": {}},
        }))
        prov_txt = r_provs["result"]["content"][0]["text"]
        self.assertNotIn("sk-secret-key", prov_txt)

    def test_cancellation_and_skycore_abort_over_mcp(self):
        # 1. Cancelling an in-flight slow tool call returns ERR_CANCELLED immediately
        slow_broker = _StubBroker(delay_s=3.0)
        gate = SkySafetyGate(broker=slow_broker, permission_manager=_StubPermissions())
        cfg = MCPConfig(enabled=True, exposed_tools=["nova_calculator", "skycore_abort"], tool_timeout_s=5.0)
        engine = SkyCoreEngine(safety_gate=gate)
        srv = SkyCoreMCPServer(safety_gate=gate, config=cfg, skycore_engine=engine)

        out = {}

        def _run_slow():
            out["resp"] = srv.handle_message(json.dumps({
                "jsonrpc": "2.0",
                "id": "req-cancel-1",
                "method": "tools/call",
                "params": {"name": "nova_calculator", "arguments": {"expression": "1+1"}},
            }))

        t = threading.Thread(target=_run_slow)
        t0 = time.monotonic()
        t.start()
        time.sleep(0.06)
        # Send MCP notifications/cancelled
        srv.handle_message(json.dumps({
            "jsonrpc": "2.0",
            "method": "notifications/cancelled",
            "params": {"requestId": "req-cancel-1"},
        }))
        t.join(timeout=1.0)
        self.assertFalse(t.is_alive())
        self.assertLess(time.monotonic() - t0, 0.8)
        self.assertEqual(out["resp"]["error"]["code"], ERR_CANCELLED)

        # 2. skycore_abort tool cleanly aborts an active SkyCoreEngine run
        run_cfg = SkyTaskConfig(max_steps=5, enable_emergency_stop=False, enable_takeover_detection=False)

        def _slow_planner(_g, _s, _h, _st):
            time.sleep(0.3)
            return None

        t_eng = engine.start_task_async("Long task", _slow_planner, config=run_cfg)
        time.sleep(0.05)
        r_ab = srv.handle_message(json.dumps({
            "jsonrpc": "2.0",
            "id": 99,
            "method": "tools/call",
            "params": {"name": "skycore_abort", "arguments": {"reason": "MCP stop"}},
        }))
        t_eng.join(timeout=1.0)
        self.assertFalse(r_ab["result"]["isError"])
        self.assertEqual(engine.state, SkyState.ABORTED)


if __name__ == "__main__":
    unittest.main()
