"""nova.skycore.providers.openai_compat - OpenAI, OpenRouter, LM Studio, and custom OpenAI-compatible endpoints."""
from __future__ import annotations

import base64
import json
import os
import threading
import time
import urllib.error
from urllib.parse import urlparse, urlunparse
import urllib.request
from typing import Any, Callable, Dict, List, Optional

from .base import (
    LOCAL_INFERENCE_LOCK,
    ProviderCapabilities,
    ProviderErrorKind,
    ProviderRequest,
    ProviderResponse,
    SkyProvider,
    TokenUsage,
    acquire_local_lock_cancellable,
    classify_http_status,
    is_local_endpoint,
    is_safe_http_url,
    redact_provider_text,
    run_cancellable_call,
    urlopen_no_redirect,
)


DEFAULT_OPENAI_BASE_URL = "https://api.openai.com/v1"
DEFAULT_OPENAI_MODEL = "gpt-4o-mini"
_MAX_HTTP_RESPONSE_BYTES = 4 * 1024 * 1024  # 4 MB cap (M19)


def _strip_url_userinfo(url: str) -> str:
    """Remove embedded user:pass@ credentials from a URL before logging or returning metadata (M18)."""
    try:
        parsed = urlparse(str(url or ""))
        if parsed.username is None and parsed.password is None:
            return str(url or "")
        host = parsed.hostname or ""
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        netloc = f"{host}:{parsed.port}" if parsed.port else host
        return urlunparse((parsed.scheme, netloc, parsed.path, parsed.params, parsed.query, parsed.fragment))
    except Exception:
        return str(url or "")


class OpenAICompatProvider(SkyProvider):
    """Configurable OpenAI-compatible Chat Completions provider using Python stdlib HTTP."""

    def __init__(
        self,
        provider_id: str = "openai_compat",
        display_name: str = "OpenAI-Compatible",
        base_url: Optional[str] = None,
        api_key: Optional[str] = None,
        default_model: Optional[str] = None,
        supports_vision: bool = True,
        extra_headers: Optional[Dict[str, str]] = None,
        http_post_fn: Optional[Callable[[str, Dict[str, Any], Dict[str, str], float], Dict[str, Any]]] = None,
        local_lock: Any = None,
    ):
        self.provider_id = str(provider_id or "openai_compat").strip()
        self.display_name = str(display_name or self.provider_id).strip()
        raw_url = str(base_url if base_url is not None else os.getenv("OPENAI_BASE_URL", DEFAULT_OPENAI_BASE_URL)).strip()
        self.base_url = (raw_url or DEFAULT_OPENAI_BASE_URL).rstrip("/")
        self._api_key = str(api_key if api_key is not None else os.getenv("OPENAI_API_KEY", "")).strip()
        self.default_model = (
            str(default_model if default_model is not None else os.getenv("NOVA_SKYCORE_OPENAI_MODEL", "")).strip()
            or DEFAULT_OPENAI_MODEL
        )
        self._supports_vision = bool(supports_vision)
        self._extra_headers = dict(extra_headers or {})
        self._http_post_fn = http_post_fn
        self._is_local = is_local_endpoint(self.base_url)
        self._local_lock = local_lock or LOCAL_INFERENCE_LOCK

    @property
    def capabilities(self) -> ProviderCapabilities:
        return ProviderCapabilities(
            supports_text=True,
            supports_json=True,
            supports_vision=self._supports_vision,
            is_local=self._is_local,
            max_context_tokens=4096 if self._is_local else 128000,
            requires_api_key=not self._is_local,
            vram_sensitive=self._is_local,
        )

    def is_available(self, timeout_s: float = 1.5) -> bool:
        if not is_safe_http_url(self.base_url):
            return False
        if not self._is_local:
            return bool(self._api_key)
        # Local OpenAI-compatible server (e.g., LM Studio): probe /models
        if self._http_post_fn is not None:
            return True
        try:
            req = urllib.request.Request(f"{self.base_url}/models", method="GET")
            with urlopen_no_redirect(req, timeout=timeout_s) as resp:
                return 200 <= int(getattr(resp, "status", 200)) < 300
        except Exception:
            return False

    def _build_messages(self, request: ProviderRequest) -> List[Dict[str, Any]]:
        msgs: List[Dict[str, Any]] = []
        if request.system_prompt:
            msgs.append({"role": "system", "content": request.system_prompt})
        for m in request.messages:
            role = str(m.get("role") or "user").strip()
            content = str(m.get("content") or "")
            if content:
                msgs.append({"role": role, "content": content})

        prompt_text = str(request.prompt or "Respond according to instructions.").strip()
        if request.images:
            content_parts: List[Dict[str, Any]] = [{"type": "text", "text": prompt_text}]
            for img_bytes, mime in request.images:
                if img_bytes:
                    b64 = base64.b64encode(img_bytes).decode("ascii")
                    content_parts.append({
                        "type": "image_url",
                        "image_url": {"url": f"data:{mime or 'image/jpeg'};base64,{b64}"},
                    })
            msgs.append({"role": "user", "content": content_parts})
        else:
            msgs.append({"role": "user", "content": prompt_text})
        return msgs

    def _post_json(self, url: str, payload: Dict[str, Any], headers: Dict[str, str], timeout_s: float) -> Dict[str, Any]:
        if self._http_post_fn is not None:
            return self._http_post_fn(url, payload, headers, timeout_s)
        body = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(url, data=body, headers=headers, method="POST")
        with urlopen_no_redirect(req, timeout=timeout_s) as resp:
            raw_bytes = resp.read(_MAX_HTTP_RESPONSE_BYTES + 1)
            if len(raw_bytes) > _MAX_HTTP_RESPONSE_BYTES:
                raise ValueError("Provider HTTP response exceeded 4 MB size limit.")
            raw = raw_bytes.decode("utf-8", errors="replace")
            return json.loads(raw) if raw.strip() else {}

    def generate(self, request: ProviderRequest) -> ProviderResponse:
        t0 = time.monotonic()
        model_name = (request.preferred_model or self.default_model).strip()
        secrets = (self._api_key,) if self._api_key else ()

        if request.abort_event is not None and request.abort_event.is_set():
            return ProviderResponse(
                ok=False,
                provider=self.provider_id,
                model=model_name,
                error_kind=ProviderErrorKind.CANCELLED,
                error_message="Request cancelled before start.",
                latency_ms=0.0,
                is_local=self._is_local,
            )

        if not is_safe_http_url(self.base_url):
            return ProviderResponse(
                ok=False,
                provider=self.provider_id,
                model=model_name,
                error_kind=ProviderErrorKind.SAFETY_BLOCKED,
                error_message="Blocked unsafe endpoint URL scheme (only http:// and https:// are permitted).",
                latency_ms=(time.monotonic() - t0) * 1000.0,
                is_local=self._is_local,
            )

        if not self._is_local and not self._api_key:
            return ProviderResponse(
                ok=False,
                provider=self.provider_id,
                model=model_name,
                error_kind=ProviderErrorKind.AUTH,
                error_message=f"API key is not configured for provider '{self.provider_id}'.",
                latency_ms=(time.monotonic() - t0) * 1000.0,
                is_local=self._is_local,
            )

        url = f"{self.base_url}/chat/completions"
        headers: Dict[str, str] = {"Content-Type": "application/json"}
        if self._api_key:
            headers["Authorization"] = f"Bearer {self._api_key}"
        headers.update(self._extra_headers)

        payload: Dict[str, Any] = {
            "model": model_name,
            "messages": self._build_messages(request),
            "temperature": float(request.temperature),
            "max_tokens": int(request.max_tokens),
        }
        if request.require_json:
            payload["response_format"] = {"type": "json_object"}

        call_cancel = threading.Event()
        deadline = time.monotonic() + max(0.05, float(request.timeout_s))

        def _invoke() -> Dict[str, Any]:
            if self._is_local:
                rem = max(0.05, deadline - time.monotonic())
                acquired, reason = acquire_local_lock_cancellable(
                    self._local_lock,
                    timeout_s=rem,
                    cancel_events=(request.abort_event, call_cancel),
                )
                if not acquired:
                    raise TimeoutError(f"Aborted ({reason}) while waiting for local VRAM lock.")
                try:
                    if call_cancel.is_set() or (request.abort_event is not None and request.abort_event.is_set()):
                        raise RuntimeError("Cancelled while waiting for local VRAM lock.")
                    post_rem = deadline - time.monotonic()
                    if post_rem <= 0:
                        raise TimeoutError("Timed out while waiting for local VRAM lock.")
                    return self._post_json(url, payload, headers, max(0.5, post_rem))
                finally:
                    self._local_lock.release()
            return self._post_json(url, payload, headers, request.timeout_s)

        ok_call, result, err_kind, err_msg = run_cancellable_call(
            _invoke,
            timeout_s=request.timeout_s,
            abort_event=request.abort_event,
            on_timeout_or_cancel=call_cancel.set,
        )
        elapsed_ms = (time.monotonic() - t0) * 1000.0

        if not ok_call:
            if err_kind in (ProviderErrorKind.CANCELLED, ProviderErrorKind.TIMEOUT):
                classified = err_kind
            elif isinstance(result, TimeoutError):
                classified = ProviderErrorKind.TIMEOUT
            elif isinstance(result, urllib.error.HTTPError):
                classified = classify_http_status(int(getattr(result, "code", 500)))
            elif isinstance(result, urllib.error.URLError):
                classified = ProviderErrorKind.NETWORK
            else:
                classified = ProviderErrorKind.UNAVAILABLE
            return ProviderResponse(
                ok=False,
                provider=self.provider_id,
                model=model_name,
                error_kind=classified,
                error_message=redact_provider_text(err_msg or str(result), extra_secrets=secrets),
                latency_ms=elapsed_ms,
                is_local=self._is_local,
            )

        if not isinstance(result, dict):
            return ProviderResponse(
                ok=False,
                provider=self.provider_id,
                model=model_name,
                error_kind=ProviderErrorKind.INVALID_RESPONSE,
                error_message="Non-object JSON response from OpenAI-compatible endpoint.",
                latency_ms=elapsed_ms,
                is_local=self._is_local,
            )

        choices = result.get("choices") or []
        if not choices or not isinstance(choices, list) or not isinstance(choices[0], dict):
            return ProviderResponse(
                ok=False,
                provider=self.provider_id,
                model=model_name,
                error_kind=ProviderErrorKind.INVALID_RESPONSE,
                error_message="OpenAI-compatible response contained no valid choices.",
                latency_ms=elapsed_ms,
                is_local=self._is_local,
            )

        msg_obj = choices[0].get("message")
        if not isinstance(msg_obj, dict):
            msg_obj = {}
        content = msg_obj.get("content", "")
        if isinstance(content, list):
            content = "\n".join(str(p.get("text", "")) for p in content if isinstance(p, dict))
        text = str(content or "").strip()

        raw_usage = result.get("usage")
        if not isinstance(raw_usage, dict):
            raw_usage = {}
        usage = TokenUsage(
            input_tokens=int(raw_usage.get("prompt_tokens", 0) or 0),
            output_tokens=int(raw_usage.get("completion_tokens", 0) or 0),
            total_tokens=int(raw_usage.get("total_tokens", 0) or 0),
        )
        return ProviderResponse(
            ok=bool(text),
            provider=self.provider_id,
            model=str(result.get("model") or model_name),
            text=text,
            error_kind=ProviderErrorKind.NONE if text else ProviderErrorKind.INVALID_RESPONSE,
            error_message="" if text else "Empty content returned by OpenAI-compatible endpoint.",
            latency_ms=elapsed_ms,
            usage=usage,
            is_local=self._is_local,
        )

    def __repr__(self) -> str:
        return f"OpenAICompatProvider(provider_id={self.provider_id!r}, base_url={_strip_url_userinfo(self.base_url)!r}, model={self.default_model!r})"

    def info(self) -> Dict[str, Any]:
        base = super().info()
        base["base_url"] = _strip_url_userinfo(self.base_url)
        base["configured"] = bool(self._api_key) if not self._is_local else bool(self.base_url)
        return base


__all__ = ["DEFAULT_OPENAI_BASE_URL", "DEFAULT_OPENAI_MODEL", "OpenAICompatProvider"]
