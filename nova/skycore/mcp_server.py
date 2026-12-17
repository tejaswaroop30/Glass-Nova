"""nova.skycore.mcp_server - Optional local stdio Model Context Protocol (MCP) server for Nova SkyCore."""
from __future__ import annotations

from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
import json
import sys
import threading
import time
from typing import Any, Callable, Dict, IO, Optional, Tuple

from .mcp_config import (
    DEFAULT_MCP_TOOLS,
    FORBIDDEN_MCP_TOOLS,
    MCPConfig,
    MCPToolSpec,
    load_mcp_config,
    validate_mcp_arguments,
)
from .providers.base import ProviderErrorKind, redact_provider_text, run_cancellable_call
from .safety import SkySafetyGate
from .types import SkyAction


MCP_PROTOCOL_VERSION = "2024-11-05"
SERVER_NAME = "nova-skycore-mcp"
SERVER_VERSION = "1.0.0"

# Standard JSON-RPC 2.0 error codes
ERR_PARSE = -32700
ERR_INVALID_REQUEST = -32600
ERR_METHOD_NOT_FOUND = -32601
ERR_INVALID_PARAMS = -32602
ERR_INTERNAL = -32603
ERR_UNAUTHORIZED = -32001
ERR_CANCELLED = -32002
ERR_SERVER_BUSY = -32003


@dataclass
class _InFlightRequest:
    req_id: Any
    abort_event: threading.Event = field(default_factory=threading.Event)
    responded: bool = False


def _is_valid_rpc_id(value: Any) -> bool:
    """JSON-RPC 2.0 request IDs must be string, number (non-bool), or null (hashable)."""
    if value is None:
        return True
    if isinstance(value, bool):
        return False
    return isinstance(value, (str, int, float))


def _jsonrpc_result(req_id: Any, result: Dict[str, Any]) -> Dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def _jsonrpc_error(req_id: Any, code: int, message: str) -> Dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "error": {
            "code": int(code),
            "message": redact_provider_text(str(message or "Error"))[:300],
        },
    }


def _tool_text_result(payload: Any, is_error: bool = False) -> Dict[str, Any]:
    if isinstance(payload, str):
        safe_txt = redact_provider_text(payload)
    else:
        try:
            safe_txt = redact_provider_text(json.dumps(payload, ensure_ascii=False))
        except Exception:
            safe_txt = redact_provider_text(str(payload))
    return {
        "content": [{"type": "text", "text": safe_txt}],
        "isError": bool(is_error),
    }


class SkyCoreMCPServer:
    """Optional, disabled-by-default local stdio MCP server reusing Nova's SkySafetyGate & ApprovedActionBroker."""

    def __init__(
        self,
        safety_gate: SkySafetyGate,
        config: Optional[MCPConfig] = None,
        skycore_engine: Any = None,
        grounding_engine: Any = None,
        provider_registry: Any = None,
        orchestrator: Any = None,
    ):
        self.safety_gate = safety_gate
        self.config = config or MCPConfig()  # Defaults to enabled=False
        self.skycore_engine = skycore_engine
        self.grounding_engine = grounding_engine
        self.provider_registry = provider_registry
        self.orchestrator = orchestrator

        self._lock = threading.RLock()
        self._write_lock = threading.Lock()
        self._stop_evt = threading.Event()
        self._running = False
        self._initialized = False
        self._active_requests: Dict[Any, _InFlightRequest] = {}
        self._active_futures: set[Future] = set()
        self._executor: Optional[ThreadPoolExecutor] = None

    @property
    def is_enabled(self) -> bool:
        return bool(self.config.enabled)

    @property
    def is_running(self) -> bool:
        with self._lock:
            return self._running

    @property
    def active_request_count(self) -> int:
        with self._lock:
            return len(self._active_requests)

    def shutdown(self) -> None:
        """Signal clean server shutdown and cancel every in-flight MCP tool request."""
        self._stop_evt.set()
        with self._lock:
            self._running = False
            active = list(self._active_requests.values())
        for rec in active:
            rec.abort_event.set()

    def cancel_request(self, request_id: Any) -> bool:
        """Cancel a specific in-flight MCP tool call by JSON-RPC request ID without affecting others."""
        if not _is_valid_rpc_id(request_id):
            return False
        with self._lock:
            rec = self._active_requests.get(request_id)
        if rec is not None:
            rec.abort_event.set()
            return True
        return False

    def _register_request(self, req_id: Any) -> Tuple[Optional[_InFlightRequest], Optional[Dict[str, Any]]]:
        if not _is_valid_rpc_id(req_id):
            return None, _jsonrpc_error(None, ERR_INVALID_REQUEST, "Invalid JSON-RPC 2.0 request id.")
        with self._lock:
            if req_id in self._active_requests:
                return None, _jsonrpc_error(req_id, ERR_INVALID_REQUEST, f"Duplicate in-flight request id '{req_id}'.")
            if len(self._active_requests) >= self.config.max_pending_requests:
                return None, _jsonrpc_error(
                    req_id,
                    ERR_SERVER_BUSY,
                    f"Server busy: maximum concurrent/pending requests ({self.config.max_pending_requests}) reached.",
                )
            rec = _InFlightRequest(req_id=req_id)
            if self._stop_evt.is_set():
                rec.abort_event.set()
            self._active_requests[req_id] = rec
            return rec, None

    def _unregister_request(self, req_id: Any) -> None:
        if not _is_valid_rpc_id(req_id):
            return
        with self._lock:
            self._active_requests.pop(req_id, None)

    def _mark_responded(self, rec: _InFlightRequest) -> bool:
        """Atomically claim the single response slot for a request to prevent duplicate responses."""
        with self._lock:
            if rec.responded:
                return False
            rec.responded = True
            return True

    # ---- Tool execution (always routed through SkySafetyGate / Permissions) --

    def _execute_tool_spec(
        self,
        spec: MCPToolSpec,
        arguments: Dict[str, Any],
        abort_event: threading.Event,
    ) -> Dict[str, Any]:
        if abort_event.is_set() or self._stop_evt.is_set():
            return _tool_text_result({"ok": False, "cancelled": True, "message": "Request cancelled."}, is_error=True)

        # 1. Built-in read-only / emergency-stop SkyCore tools
        if spec.routed_action is None:
            if spec.name == "skycore_status":
                if self.skycore_engine is not None and hasattr(self.skycore_engine, "snapshot"):
                    snap = self.skycore_engine.snapshot().to_dict()
                else:
                    snap = {"state": "IDLE", "active": False}
                return _tool_text_result({"ok": True, "status": snap}, is_error=False)

            if spec.name == "skycore_list_providers":
                providers = (
                    self.provider_registry.describe_all(include_availability=False)
                    if self.provider_registry is not None
                    else []
                )
                mode = (
                    self.orchestrator.get_operating_mode()
                    if self.orchestrator is not None
                    else "hybrid"
                )
                return _tool_text_result({"ok": True, "mode": mode, "providers": providers}, is_error=False)

            if spec.name == "skycore_abort":
                reason = str(arguments.get("reason") or "Aborted via local MCP client.").strip()
                aborted = bool(self.skycore_engine.abort(reason)) if self.skycore_engine is not None else False
                return _tool_text_result({"ok": True, "aborted": aborted, "reason": reason}, is_error=False)

            if spec.name == "skycore_observe_screen":
                if not self.safety_gate.permissions.request_permission(
                    "screen_view",
                    "MCP client requested SkyCore screen observation.",
                ):
                    return _tool_text_result(
                        {"ok": False, "permission_denied": True, "message": "Permission 'screen_view' was denied."},
                        is_error=True,
                    )
                if abort_event.is_set():
                    return _tool_text_result({"ok": False, "cancelled": True, "message": "Request cancelled."}, is_error=True)
                if self.grounding_engine is None:
                    return _tool_text_result({"ok": False, "message": "Grounding engine is not configured."}, is_error=True)
                max_t = int(arguments.get("max_targets", 25))
                obs = self.grounding_engine.observe(max_targets=max_t, annotate=False, abort_event=abort_event)
                payload = obs.to_planner_payload(max_items=max_t)
                payload.pop("annotated_image_bytes", None)  # Keep stdio JSON compact & text-safe
                return _tool_text_result({"ok": True, "observation": payload}, is_error=False)

            return _tool_text_result({"ok": False, "message": f"Unhandled MCP tool '{spec.name}'."}, is_error=True)

        # 2. Brokered Nova tools -> enforce required permission + SkySafetyGate -> ApprovedActionBroker
        if spec.required_permission:
            if not self.safety_gate.permissions.request_permission(
                spec.required_permission,
                f"MCP client requested '{spec.name}' ({spec.routed_action}).",
            ):
                return _tool_text_result(
                    {
                        "ok": False,
                        "permission_denied": True,
                        "message": f"Permission '{spec.required_permission}' was denied for MCP tool '{spec.name}'.",
                    },
                    is_error=True,
                )
            if abort_event.is_set() or self._stop_evt.is_set():
                return _tool_text_result({"ok": False, "cancelled": True, "message": "Request cancelled."}, is_error=True)

        sky_action = SkyAction(
            action=spec.routed_action,
            arguments=dict(arguments),
            description=f"[MCP] {spec.name}",
            high_risk_override=False,
        )
        res = self.safety_gate.validate_and_execute(sky_action, abort_event=abort_event)
        ok = bool(res.get("ok", False))
        return _tool_text_result(res, is_error=not ok)

    # ---- JSON-RPC 2.0 request parsing, validation & execution --------------

    def _validate_tool_call(self, req_id: Any, params: Dict[str, Any]) -> Tuple[Optional[MCPToolSpec], Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
        tool_name = str(params.get("name") or "").strip()
        raw_args = params.get("arguments")
        if raw_args is None:
            raw_args = {}

        if not tool_name:
            return None, None, _jsonrpc_error(req_id, ERR_INVALID_PARAMS, "Missing tool 'name'.")

        if tool_name in FORBIDDEN_MCP_TOOLS or "permission" in tool_name.lower():
            return None, None, _jsonrpc_error(req_id, ERR_UNAUTHORIZED, f"Tool '{tool_name}' is forbidden over MCP.")

        if tool_name not in DEFAULT_MCP_TOOLS or tool_name not in self.config.exposed_tools:
            return None, None, _jsonrpc_error(req_id, ERR_UNAUTHORIZED, f"Tool '{tool_name}' is unknown or not exposed.")

        spec = DEFAULT_MCP_TOOLS[tool_name]
        valid, val_err = validate_mcp_arguments(spec, raw_args)
        if not valid:
            return None, None, _jsonrpc_error(req_id, ERR_INVALID_PARAMS, val_err)

        return spec, dict(raw_args), None

    def _run_registered_tool_call(
        self,
        rec: _InFlightRequest,
        spec: MCPToolSpec,
        arguments: Dict[str, Any],
    ) -> Optional[Dict[str, Any]]:
        try:
            ok_call, res, err_kind, err_msg = run_cancellable_call(
                lambda: self._execute_tool_spec(spec, arguments, rec.abort_event),
                timeout_s=self.config.tool_timeout_s,
                abort_event=rec.abort_event,
                poll_interval_s=0.005,
            )
            if not self._mark_responded(rec):
                return None
            if not ok_call:
                if err_kind == ProviderErrorKind.CANCELLED:
                    return _jsonrpc_error(rec.req_id, ERR_CANCELLED, "Tool execution cancelled.")
                return _jsonrpc_result(rec.req_id, _tool_text_result({"ok": False, "error": err_msg}, is_error=True))
            return _jsonrpc_result(rec.req_id, res)
        except Exception as exc:
            if not self._mark_responded(rec):
                return None
            return _jsonrpc_error(rec.req_id, ERR_INTERNAL, f"Worker error: {type(exc).__name__}: {exc}")
        finally:
            # Always signal abort on exit (including timeout) so a worker unblocked by a late
            # permission approval never executes the underlying broker or grounding action.
            rec.abort_event.set()
            self._unregister_request(rec.req_id)

    def _parse_and_route(
        self,
        raw_line: str,
    ) -> Tuple[str, Optional[Dict[str, Any]], Optional[Tuple[Any, MCPToolSpec, Dict[str, Any]]]]:
        """Parse a single JSON-RPC line.

        Returns:
          ('response', response_dict, None)  -> immediate synchronous reply
          ('none', None, None)               -> notification (no reply)
          ('tool_call', None, (req_id, spec, args)) -> validated tool call ready for sync or async execution
        """
        if not self.config.enabled:
            return "response", _jsonrpc_error(None, ERR_UNAUTHORIZED, "Nova SkyCore MCP server is disabled in configuration."), None

        if not isinstance(raw_line, str) or not raw_line.strip():
            return "response", _jsonrpc_error(None, ERR_PARSE, "Empty JSON-RPC message."), None

        if len(raw_line.encode("utf-8", errors="ignore")) > self.config.max_request_bytes:
            return "response", _jsonrpc_error(None, ERR_INVALID_REQUEST, "JSON-RPC request exceeds maximum allowed size."), None

        try:
            msg = json.loads(raw_line)
        except Exception as exc:
            return "response", _jsonrpc_error(None, ERR_PARSE, f"Invalid JSON: {type(exc).__name__}"), None

        if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0" or not isinstance(msg.get("method"), str):
            raw_id = msg.get("id") if isinstance(msg, dict) else None
            safe_id = raw_id if _is_valid_rpc_id(raw_id) else None
            return "response", _jsonrpc_error(safe_id, ERR_INVALID_REQUEST, "Invalid JSON-RPC 2.0 request envelope."), None

        method = str(msg["method"]).strip()
        is_notification = "id" not in msg
        req_id = msg.get("id")
        if not is_notification and not _is_valid_rpc_id(req_id):
            return "response", _jsonrpc_error(None, ERR_INVALID_REQUEST, "Invalid JSON-RPC 2.0 request id."), None
        params = msg.get("params")
        if params is None:
            params = {}
        if not isinstance(params, dict):
            return ("none", None, None) if is_notification else ("response", _jsonrpc_error(req_id, ERR_INVALID_PARAMS, "Params must be a JSON object."), None)

        # Notifications (processed immediately on reader thread, never queued behind slow tools)
        if method == "notifications/initialized":
            self._initialized = True
            return "none", None, None
        if method == "notifications/cancelled":
            target_id = params.get("requestId")
            if target_id is not None and _is_valid_rpc_id(target_id):
                self.cancel_request(target_id)
            return "none", None, None

        # Fast synchronous control methods (M25: never reply to JSON-RPC notifications lacking 'id')
        if method == "initialize":
            self._initialized = True
            if is_notification:
                return "none", None, None
            return "response", _jsonrpc_result(
                req_id,
                {
                    "protocolVersion": MCP_PROTOCOL_VERSION,
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
                },
            ), None

        if method == "ping":
            if is_notification:
                return "none", None, None
            return "response", _jsonrpc_result(req_id, {}), None

        if method == "tools/list":
            if is_notification:
                return "none", None, None
            tools = [spec.to_mcp_descriptor() for spec in self.config.get_exposed_specs()]
            return "response", _jsonrpc_result(req_id, {"tools": tools}), None

        if method == "tools/call":
            if is_notification:
                return "none", None, None
            spec, clean_args, err_resp = self._validate_tool_call(req_id, params)
            if err_resp is not None or spec is None or clean_args is None:
                return "response", err_resp, None
            return "tool_call", None, (req_id, spec, clean_args)

        return ("none", None, None) if is_notification else ("response", _jsonrpc_error(req_id, ERR_METHOD_NOT_FOUND, f"Unknown method '{method}'."), None)

    def handle_message(self, raw_line: str) -> Optional[Dict[str, Any]]:
        """Synchronously parse and execute a single JSON-RPC 2.0 MCP message."""
        kind, immediate, tool_info = self._parse_and_route(raw_line)
        if kind == "none":
            return None
        if kind == "response":
            return immediate
        assert tool_info is not None
        req_id, spec, clean_args = tool_info
        rec, reg_err = self._register_request(req_id)
        if reg_err is not None or rec is None:
            return reg_err
        return self._run_registered_tool_call(rec, spec, clean_args)

    # ---- Concurrent responsive stdio transport loop ------------------------

    def _write_json_line(self, out_stream: IO[str], payload: Dict[str, Any]) -> None:
        line = json.dumps(payload, ensure_ascii=False) + "\n"
        with self._write_lock:
            try:
                out_stream.write(line)
                out_stream.flush()
            except Exception:
                pass

    def serve_stdio(
        self,
        stdin: Optional[IO[str]] = None,
        stdout: Optional[IO[str]] = None,
    ) -> int:
        """Run a responsive stdio reader with bounded independent worker execution for tools/call.

        Control messages (ping, tools/list, notifications/cancelled) are handled immediately on the
        reader thread even while long-running tools are executing in worker threads.
        Refuses to start if config.enabled is False.
        """
        if not self.config.enabled:
            return 1

        in_stream = stdin or sys.stdin
        out_stream = stdout or sys.stdout
        self._stop_evt.clear()
        executor = ThreadPoolExecutor(
            max_workers=self.config.max_concurrent_requests,
            thread_name_prefix="nova-skycore-mcp-worker",
        )
        with self._lock:
            self._running = True
            self._executor = executor
            self._active_futures.clear()

        def _dispatch_worker(rec: _InFlightRequest, spec: MCPToolSpec, clean_args: Dict[str, Any]) -> None:
            resp = self._run_registered_tool_call(rec, spec, clean_args)
            if resp is not None:
                self._write_json_line(out_stream, resp)

        try:
            max_line_chars = max(1024, int(self.config.max_request_bytes)) + 1
            while not self._stop_evt.is_set():
                try:
                    line = in_stream.readline(max_line_chars)
                except TypeError:
                    # Fallback for minimal test streams whose readline() takes no size argument
                    line = in_stream.readline()
                if not line:
                    break
                if len(line) >= max_line_chars and not line.endswith("\n"):
                    # H14: Drain remainder of oversized line in bounded chunks to keep stream aligned
                    while not self._stop_evt.is_set():
                        try:
                            chunk = in_stream.readline(max_line_chars)
                        except TypeError:
                            chunk = in_stream.readline()
                        if not chunk or chunk.endswith("\n"):
                            break
                    self._write_json_line(
                        out_stream,
                        _jsonrpc_error(None, ERR_INVALID_REQUEST, "JSON-RPC request exceeds maximum allowed size."),
                    )
                    continue
                if not line.strip():
                    continue

                kind, immediate, tool_info = self._parse_and_route(line)
                if kind == "none":
                    continue
                if kind == "response":
                    if immediate is not None:
                        self._write_json_line(out_stream, immediate)
                    continue

                assert tool_info is not None
                req_id, spec, clean_args = tool_info
                rec, reg_err = self._register_request(req_id)
                if reg_err is not None or rec is None:
                    if reg_err is not None:
                        self._write_json_line(out_stream, reg_err)
                    continue

                try:
                    fut = executor.submit(_dispatch_worker, rec, spec, clean_args)
                    with self._lock:
                        self._active_futures.add(fut)
                    fut.add_done_callback(lambda f: self._discard_future(f))
                except Exception as exc:
                    self._unregister_request(req_id)
                    self._write_json_line(
                        out_stream,
                        _jsonrpc_error(req_id, ERR_INTERNAL, f"Failed to dispatch tool worker: {type(exc).__name__}"),
                    )

            # On normal EOF (not forced shutdown), wait cleanly under a shared deadline (L9)
            if not self._stop_evt.is_set():
                with self._lock:
                    pending = list(self._active_futures)
                eof_deadline = time.monotonic() + self.config.tool_timeout_s + 1.0
                for fut in pending:
                    rem = max(0.05, eof_deadline - time.monotonic())
                    try:
                        fut.result(timeout=rem)
                    except Exception:
                        pass
            return 0
        finally:
            self.shutdown()
            with self._lock:
                pending = list(self._active_futures)
            shut_deadline = time.monotonic() + 1.0
            for fut in pending:
                rem = max(0.05, shut_deadline - time.monotonic())
                try:
                    fut.result(timeout=rem)
                except Exception:
                    pass
            try:
                executor.shutdown(wait=False, cancel_futures=True)
            except Exception:
                pass
            with self._lock:
                self._executor = None
                self._active_futures.clear()
                self._active_requests.clear()

    def _discard_future(self, fut: Future) -> None:
        with self._lock:
            self._active_futures.discard(fut)


def main(argv: Optional[list[str]] = None) -> int:
    """CLI entrypoint for local stdio MCP clients (requires MCP to be explicitly enabled)."""
    args = list(sys.argv[1:] if argv is None else argv)
    cfg = load_mcp_config()
    if "--enable-once" in args:
        cfg.set_enabled(True)
    if not cfg.enabled:
        sys.stderr.write(
            "Nova SkyCore MCP server is disabled by default. "
            "Enable it in SkyCore MCP settings, set NOVA_SKYCORE_MCP_ENABLED=1, or pass --enable-once.\n"
        )
        return 1

    import pc_assistant as pa

    server = SkyCoreMCPServer(
        safety_gate=pa.skycore_safety_gate,
        config=cfg,
        skycore_engine=pa.skycore_engine,
        grounding_engine=pa.skycore_grounding,
        provider_registry=pa.skycore_provider_registry,
        orchestrator=pa.skycore_orchestrator,
    )
    return server.serve_stdio()


if __name__ == "__main__":
    raise SystemExit(main())


__all__ = [
    "MCP_PROTOCOL_VERSION",
    "SERVER_NAME",
    "SERVER_VERSION",
    "ERR_PARSE",
    "ERR_INVALID_REQUEST",
    "ERR_METHOD_NOT_FOUND",
    "ERR_INVALID_PARAMS",
    "ERR_INTERNAL",
    "ERR_UNAUTHORIZED",
    "ERR_CANCELLED",
    "ERR_SERVER_BUSY",
    "SkyCoreMCPServer",
    "main",
]
