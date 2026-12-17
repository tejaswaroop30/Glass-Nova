"""nova.skycore.providers.anthropic_provider - Anthropic Messages API provider using Python stdlib HTTP."""
from __future__ import annotations

import base64
import json
import os
import time
import urllib.error
import urllib.request
from typing import Any, Callable, Dict, List, Optional

from .base import (
    ProviderCapabilities,
    ProviderErrorKind,
    ProviderRequest,
    ProviderResponse,
    SkyProvider,
    TokenUsage,
    classify_http_status,
    is_safe_http_url,
    redact_provider_text,
    run_cancellable_call,
    urlopen_no_redirect,
)


DEFAULT_ANTHROPIC_URL = "https://api.anthropic.com/v1/messages"
DEFAULT_ANTHROPIC_MODEL = "claude-3-5-sonnet-latest"
ANTHROPIC_API_VERSION = "2023-06-01"
_MAX_HTTP_RESPONSE_BYTES = 4 * 1024 * 1024  # 4 MB cap (M19)


class AnthropicProvider(SkyProvider):
    """Anthropic Claude Messages API provider using only Python standard library HTTP."""

    provider_id = "anthropic"
    display_name = "Anthropic Claude"

    def __init__(
        self,
        api_key: Optional[str] = None,
        default_model: Optional[str] = None,
        endpoint_url: Optional[str] = None,
        api_version: str = ANTHROPIC_API_VERSION,
        http_post_fn: Optional[Callable[[str, Dict[str, Any], Dict[str, str], float], Dict[str, Any]]] = None,
    ):
        self._api_key = str(api_key if api_key is not None else os.getenv("ANTHROPIC_API_KEY", "")).strip()
        self.default_model = (
            str(default_model if default_model is not None else os.getenv("NOVA_SKYCORE_ANTHROPIC_MODEL", "")).strip()
            or DEFAULT_ANTHROPIC_MODEL
        )
        self.endpoint_url = str(endpoint_url or DEFAULT_ANTHROPIC_URL).strip()
        self.api_version = str(api_version or ANTHROPIC_API_VERSION).strip()
        self._http_post_fn = http_post_fn

    @property
    def capabilities(self) -> ProviderCapabilities:
        return ProviderCapabilities(
            supports_text=True,
            supports_json=True,
            supports_vision=True,
            is_local=False,
            max_context_tokens=200000,
            requires_api_key=True,
            vram_sensitive=False,
        )

    def is_available(self, timeout_s: float = 1.5) -> bool:
        return bool(self._api_key) and is_safe_http_url(self.endpoint_url)

    def _build_messages(self, request: ProviderRequest) -> List[Dict[str, Any]]:
        msgs: List[Dict[str, Any]] = []

        def _append_msg(role: str, content: Any) -> None:
            # M21: Merge consecutive same-role messages so Anthropic API never rejects with HTTP 400
            if msgs and msgs[-1]["role"] == role:
                prev = msgs[-1]["content"]
                if isinstance(prev, str) and isinstance(content, str):
                    msgs[-1]["content"] = f"{prev}\n\n{content}"
                    return
                prev_blocks = [{"type": "text", "text": prev}] if isinstance(prev, str) else list(prev)
                new_blocks = [{"type": "text", "text": content}] if isinstance(content, str) else list(content)
                msgs[-1]["content"] = prev_blocks + new_blocks
                return
            msgs.append({"role": role, "content": content})

        for m in request.messages:
            role = str(m.get("role") or "user").strip().lower()
            if role not in ("user", "assistant"):
                role = "user"
            content = str(m.get("content") or "")
            if content:
                _append_msg(role, content)

        prompt_text = str(request.prompt or "Respond according to instructions.").strip()
        if request.images:
            blocks: List[Dict[str, Any]] = []
            for img_bytes, mime in request.images:
                if img_bytes:
                    blocks.append({
                        "type": "image",
                        "source": {
                            "type": "base64",
                            "media_type": mime or "image/jpeg",
                            "data": base64.b64encode(img_bytes).decode("ascii"),
                        },
                    })
            blocks.append({"type": "text", "text": prompt_text})
            _append_msg("user", blocks)
        else:
            _append_msg("user", prompt_text)
        return msgs

    def _post_json(self, url: str, payload: Dict[str, Any], headers: Dict[str, str], timeout_s: float) -> Dict[str, Any]:
        if self._http_post_fn is not None:
            return self._http_post_fn(url, payload, headers, timeout_s)
        body = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(url, data=body, headers=headers, method="POST")
        with urlopen_no_redirect(req, timeout=timeout_s) as resp:
            raw_bytes = resp.read(_MAX_HTTP_RESPONSE_BYTES + 1)
            if len(raw_bytes) > _MAX_HTTP_RESPONSE_BYTES:
                raise ValueError("Anthropic HTTP response exceeded 4 MB size limit.")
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
                error_message="Anthropic request cancelled before start.",
                latency_ms=0.0,
                is_local=False,
            )

        if not is_safe_http_url(self.endpoint_url):
            return ProviderResponse(
                ok=False,
                provider=self.provider_id,
                model=model_name,
                error_kind=ProviderErrorKind.SAFETY_BLOCKED,
                error_message="Blocked unsafe Anthropic endpoint URL scheme (only http:// and https:// are permitted).",
                latency_ms=(time.monotonic() - t0) * 1000.0,
                is_local=False,
            )

        if not self._api_key:
            return ProviderResponse(
                ok=False,
                provider=self.provider_id,
                model=model_name,
                error_kind=ProviderErrorKind.AUTH,
                error_message="Anthropic API key is not configured.",
                latency_ms=(time.monotonic() - t0) * 1000.0,
                is_local=False,
            )

        headers = {
            "Content-Type": "application/json",
            "x-api-key": self._api_key,
            "anthropic-version": self.api_version,
        }
        sys_prompt = str(request.system_prompt or "").strip()
        if request.require_json:
            json_guard = "Respond ONLY with a single valid JSON object. Do not include commentary or markdown."
            sys_prompt = f"{sys_prompt}\n\n{json_guard}".strip()

        payload: Dict[str, Any] = {
            "model": model_name,
            "max_tokens": int(request.max_tokens),
            "temperature": float(request.temperature),
            "messages": self._build_messages(request),
        }
        if sys_prompt:
            payload["system"] = sys_prompt

        ok_call, result, err_kind, err_msg = run_cancellable_call(
            lambda: self._post_json(self.endpoint_url, payload, headers, request.timeout_s),
            timeout_s=request.timeout_s,
            abort_event=request.abort_event,
        )
        elapsed_ms = (time.monotonic() - t0) * 1000.0

        if not ok_call:
            if err_kind in (ProviderErrorKind.CANCELLED, ProviderErrorKind.TIMEOUT):
                classified = err_kind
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
                is_local=False,
            )

        if not isinstance(result, dict):
            return ProviderResponse(
                ok=False,
                provider=self.provider_id,
                model=model_name,
                error_kind=ProviderErrorKind.INVALID_RESPONSE,
                error_message="Non-object JSON response from Anthropic API.",
                latency_ms=elapsed_ms,
                is_local=False,
            )

        blocks = result.get("content") or []
        text_parts: List[str] = []
        if isinstance(blocks, list):
            for blk in blocks:
                if isinstance(blk, dict) and blk.get("type") == "text":
                    text_parts.append(str(blk.get("text") or ""))
        text = "\n".join(text_parts).strip()

        raw_usage = result.get("usage")
        if not isinstance(raw_usage, dict):
            raw_usage = {}
        in_tok = int(raw_usage.get("input_tokens", 0) or 0)
        out_tok = int(raw_usage.get("output_tokens", 0) or 0)
        usage = TokenUsage(input_tokens=in_tok, output_tokens=out_tok, total_tokens=in_tok + out_tok)
        return ProviderResponse(
            ok=bool(text),
            provider=self.provider_id,
            model=str(result.get("model") or model_name),
            text=text,
            error_kind=ProviderErrorKind.NONE if text else ProviderErrorKind.INVALID_RESPONSE,
            error_message="" if text else "Anthropic returned empty content blocks.",
            latency_ms=elapsed_ms,
            usage=usage,
            is_local=False,
        )

    def __repr__(self) -> str:
        return f"AnthropicProvider(model={self.default_model!r}, configured={bool(self._api_key)})"

    def info(self) -> Dict[str, Any]:
        base = super().info()
        base["configured"] = bool(self._api_key)
        return base


__all__ = [
    "DEFAULT_ANTHROPIC_URL",
    "DEFAULT_ANTHROPIC_MODEL",
    "ANTHROPIC_API_VERSION",
    "AnthropicProvider",
]
