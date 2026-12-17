"""nova.skycore.providers.ollama_provider - Local Ollama provider with 4 GB VRAM serialization."""
from __future__ import annotations

import base64
import threading
import time
from typing import Any, Dict, List, Optional

from .base import (
    LOCAL_INFERENCE_LOCK,
    ProviderCapabilities,
    ProviderErrorKind,
    ProviderRequest,
    ProviderResponse,
    SkyProvider,
    TokenUsage,
    acquire_local_lock_cancellable,
    redact_provider_text,
    run_cancellable_call,
)


class OllamaProvider(SkyProvider):
    """Local Ollama provider wrapping nova_offline_ai.OllamaClient with strict 4 GB VRAM serialization."""

    provider_id = "ollama"
    display_name = "Local Ollama"

    def __init__(
        self,
        ollama_client: Any = None,
        default_model: str = "",
        max_vram_gb: float = 3.8,
        local_lock: Any = None,
    ):
        self._ollama = ollama_client
        self.default_model = str(default_model or "").strip()
        self._max_vram_gb = max(1.0, float(max_vram_gb))
        self._local_lock = local_lock or LOCAL_INFERENCE_LOCK
        self._vision_cache: Optional[bool] = None
        self._vision_cache_ts: float = 0.0

    def _get_client(self) -> Any:
        if self._ollama is None:
            from nova_offline_ai import OllamaClient
            self._ollama = OllamaClient()
        return self._ollama

    def _has_vision_model(self, force_refresh: bool = False) -> bool:
        # M4/M22: Thread-safe 10s TTL vision-model probe cache
        now = time.monotonic()
        lock = getattr(self, "_vision_lock", None)
        if lock is None:
            lock = threading.Lock()
            self._vision_lock = lock
        with lock:
            if not force_refresh and self._vision_cache is not None and (now - self._vision_cache_ts) < 10.0:
                return self._vision_cache
        try:
            client = self._get_client()
            has_vis = bool(client.select_best_model(vision=True, max_vram_gb=self._max_vram_gb))
        except Exception:
            has_vis = False
        with lock:
            self._vision_cache = has_vis
            self._vision_cache_ts = now
        return has_vis

    @property
    def capabilities(self) -> ProviderCapabilities:
        return ProviderCapabilities(
            supports_text=True,
            supports_json=True,
            supports_vision=self._has_vision_model(),
            is_local=True,
            max_context_tokens=4096,  # 4 GB RTX 3050 VRAM-safe KV-cache ceiling
            requires_api_key=False,
            vram_sensitive=True,
        )

    def is_available(self, timeout_s: float = 1.5) -> bool:
        try:
            client = self._get_client()
            if not client.is_available(timeout=timeout_s):
                return False
            return bool(client.list_models(timeout=timeout_s))
        except Exception:
            return False

    def _build_messages(self, request: ProviderRequest) -> List[Dict[str, Any]]:
        msgs: List[Dict[str, Any]] = []
        sys_prompt = str(request.system_prompt or "").strip()
        if request.require_json and "json" not in sys_prompt.lower():
            json_guard = "Respond ONLY with a single valid JSON object. Do not include commentary or markdown."
            sys_prompt = f"{sys_prompt}\n\n{json_guard}".strip()
        if sys_prompt:
            msgs.append({"role": "system", "content": sys_prompt})
        for m in request.messages:
            role = str(m.get("role") or "user").strip()
            content = str(m.get("content") or "")
            if content:
                msgs.append({"role": role, "content": content})
        user_msg: Dict[str, Any] = {
            "role": "user",
            "content": str(request.prompt or "Respond according to instructions.").strip(),
        }
        if request.images:
            user_msg["images"] = [
                base64.b64encode(img_bytes).decode("ascii")
                for img_bytes, _mime in request.images
                if img_bytes
            ]
        msgs.append(user_msg)
        return msgs

    def generate(self, request: ProviderRequest) -> ProviderResponse:
        t0 = time.monotonic()
        need_vision = request.effective_require_vision()
        client = self._get_client()

        if request.abort_event is not None and request.abort_event.is_set():
            return ProviderResponse(
                ok=False,
                provider=self.provider_id,
                model=request.preferred_model or self.default_model,
                error_kind=ProviderErrorKind.CANCELLED,
                error_message="Ollama request cancelled before start.",
                latency_ms=0.0,
                is_local=True,
            )

        explicit_model = (
            str(request.preferred_model or "").strip()
            or ("" if need_vision else self.default_model)
        )

        messages = self._build_messages(request)
        # Keep context compact for 4 GB RTX 3050 VRAM (2048 for vision, 4096 for text)
        num_ctx = 2048 if need_vision else 4096
        keep_alive = "90s" if need_vision else "3m"

        call_cancel = threading.Event()
        deadline = time.monotonic() + max(0.05, float(request.timeout_s))
        chosen_holder = [explicit_model]

        def _invoke_serialized() -> Dict[str, Any]:
            # M23: Resolve model inside run_cancellable_call so slow Ollama probes respect timeout/abort
            chosen_model = explicit_model or client.select_best_model(vision=need_vision, max_vram_gb=self._max_vram_gb)
            chosen_holder[0] = str(chosen_model or "")
            if not chosen_model:
                return {
                    "ok": False,
                    "no_model": True,
                    "error": (
                        "No local Ollama vision model available within 4 GB VRAM budget."
                        if need_vision
                        else "No local Ollama model is installed or Ollama is not running."
                    ),
                }
            # Acquire process-wide local inference lock with timeout & cancellation polling
            # so timed-out calls never launch zombie inference once the lock frees.
            rem = max(0.05, deadline - time.monotonic())
            acquired, reason = acquire_local_lock_cancellable(
                self._local_lock,
                timeout_s=rem,
                cancel_events=(request.abort_event, call_cancel),
            )
            if not acquired:
                return {
                    "ok": False,
                    "cancelled": reason == "cancelled",
                    "timed_out": reason == "timeout",
                    "error": f"Aborted ({reason}) while waiting for local VRAM lock.",
                }
            try:
                if call_cancel.is_set() or (request.abort_event is not None and request.abort_event.is_set()):
                    return {"ok": False, "cancelled": True, "error": "Cancelled while waiting for local VRAM lock."}
                if time.monotonic() >= deadline:
                    return {"ok": False, "timed_out": True, "error": "Timed out while waiting for local VRAM lock."}
                chat_kwargs: Dict[str, Any] = {
                    "messages": messages,
                    "model": chosen_model,
                    "temperature": float(request.temperature),
                    "num_ctx": num_ctx,
                    "keep_alive": keep_alive,
                    "cpu_fallback": True,
                }
                # M5: Bound Ollama HTTP call to remaining deadline and request JSON format when supported
                rem_chat = max(1.0, deadline - time.monotonic())
                try:
                    import inspect as _inspect
                    sig = _inspect.signature(client.chat)
                    params = sig.parameters
                    has_kw = any(p.kind == _inspect.Parameter.VAR_KEYWORD for p in params.values())
                    if "timeout" in params or has_kw:
                        chat_kwargs["timeout"] = rem_chat
                    if request.require_json and ("format" in params or has_kw):
                        chat_kwargs["format"] = "json"
                except Exception:
                    pass
                return client.chat(**chat_kwargs)
            finally:
                self._local_lock.release()

        ok_call, result, err_kind, err_msg = run_cancellable_call(
            _invoke_serialized,
            timeout_s=request.timeout_s,
            abort_event=request.abort_event,
            on_timeout_or_cancel=call_cancel.set,
        )
        chosen = chosen_holder[0]
        elapsed_ms = (time.monotonic() - t0) * 1000.0

        if not ok_call:
            return ProviderResponse(
                ok=False,
                provider=self.provider_id,
                model=chosen,
                error_kind=err_kind if err_kind in (ProviderErrorKind.CANCELLED, ProviderErrorKind.TIMEOUT) else ProviderErrorKind.UNAVAILABLE,
                error_message=redact_provider_text(err_msg or str(result)),
                latency_ms=elapsed_ms,
                is_local=True,
            )

        if not isinstance(result, dict):
            return ProviderResponse(
                ok=False,
                provider=self.provider_id,
                model=chosen,
                error_kind=ProviderErrorKind.INVALID_RESPONSE,
                error_message="Unexpected response shape from OllamaClient.",
                latency_ms=elapsed_ms,
                is_local=True,
            )

        if result.get("cancelled"):
            return ProviderResponse(
                ok=False,
                provider=self.provider_id,
                model=chosen,
                error_kind=ProviderErrorKind.CANCELLED,
                error_message=str(result.get("error") or "Cancelled."),
                latency_ms=elapsed_ms,
                is_local=True,
            )

        if result.get("timed_out"):
            return ProviderResponse(
                ok=False,
                provider=self.provider_id,
                model=chosen,
                error_kind=ProviderErrorKind.TIMEOUT,
                error_message=str(result.get("error") or "Timed out waiting for local VRAM lock."),
                latency_ms=elapsed_ms,
                is_local=True,
            )

        if not result.get("ok"):
            err_txt = str(result.get("error") or "Local Ollama inference failed.")
            kind = ProviderErrorKind.RESOURCE_LIMIT if "oom" in err_txt.lower() or "vram" in err_txt.lower() else ProviderErrorKind.UNAVAILABLE
            return ProviderResponse(
                ok=False,
                provider=self.provider_id,
                model=str(result.get("model") or chosen),
                error_kind=kind,
                error_message=redact_provider_text(err_txt),
                latency_ms=elapsed_ms,
                is_local=True,
            )

        content = str(result.get("content") or "").strip()
        if not content:
            # M23: Never report ok=True on empty content from local Ollama
            return ProviderResponse(
                ok=False,
                provider=self.provider_id,
                model=str(result.get("model") or chosen),
                text="",
                error_kind=ProviderErrorKind.INVALID_RESPONSE,
                error_message="Local Ollama returned empty content.",
                latency_ms=elapsed_ms,
                usage=TokenUsage(),
                is_local=True,
            )
        return ProviderResponse(
            ok=True,
            provider=self.provider_id,
            model=str(result.get("model") or chosen),
            text=content,
            latency_ms=elapsed_ms,
            usage=TokenUsage(),
            is_local=True,
            metadata={
                "cpu_mode": bool(result.get("cpu_mode", False)),
                "warning": str(result.get("warning") or ""),
            },
        )


__all__ = ["OllamaProvider"]
