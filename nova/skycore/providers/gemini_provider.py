"""nova.skycore.providers.gemini_provider - Gemini planning provider (isolated from Gemini Live voice sessions)."""
from __future__ import annotations

import os
import time
from typing import Any, Callable, List, Optional

from .base import (
    ProviderCapabilities,
    ProviderErrorKind,
    ProviderRequest,
    ProviderResponse,
    SkyProvider,
    TokenUsage,
    redact_provider_text,
    run_cancellable_call,
)


DEFAULT_GEMINI_PLANNING_MODEL = "gemini-2.5-flash"


def _get_gemini_planning_fallbacks() -> List[str]:
    """Return ordered Gemini planning models reusing screen_agent's verified model list when available."""
    try:
        from screen_agent import get_vision_models
        models = [str(m).strip() for m in (get_vision_models() or []) if str(m).strip()]
        if models:
            return models
    except Exception:
        pass
    return [DEFAULT_GEMINI_PLANNING_MODEL, "gemini-2.0-flash"]


class GeminiProvider(SkyProvider):
    """SkyCore provider backed by google-genai generate_content (separate from Gemini Live)."""

    provider_id = "gemini"
    display_name = "Google Gemini"

    def __init__(
        self,
        api_key: Optional[str] = None,
        client: Any = None,
        default_model: Optional[str] = None,
        client_factory: Optional[Callable[[str], Any]] = None,
    ):
        self._explicit_api_key = api_key is not None
        self._api_key = str(api_key if api_key is not None else os.getenv("GEMINI_API_KEY", "")).strip()
        self._client = client
        self._client_factory = client_factory
        self._last_working_model: str = ""
        env_model = str(default_model or os.getenv("NOVA_SKYCORE_GEMINI_MODEL", "")).strip()
        if env_model:
            self.default_model = env_model
        else:
            fallbacks = _get_gemini_planning_fallbacks()
            self.default_model = fallbacks[0] if fallbacks else DEFAULT_GEMINI_PLANNING_MODEL

    def _effective_api_key(self) -> str:
        # M24: Respect explicit api_key="" (do not silently fall back to GEMINI_API_KEY env var)
        if self._explicit_api_key:
            return self._api_key
        return self._api_key or str(os.getenv("GEMINI_API_KEY", "")).strip()

    def __repr__(self) -> str:
        return f"GeminiProvider(model={self.default_model!r}, configured={self.is_available()})"

    @property
    def capabilities(self) -> ProviderCapabilities:
        return ProviderCapabilities(
            supports_text=True,
            supports_json=True,
            supports_vision=True,
            is_local=False,
            max_context_tokens=128000,
            requires_api_key=True,
            vram_sensitive=False,
        )

    def _get_client(self) -> Any:
        if self._client is not None:
            return self._client
        key = self._effective_api_key()
        if not key:
            return None
        if self._client_factory is not None:
            self._client = self._client_factory(key)
            return self._client
        try:
            from google import genai
            self._client = genai.Client(api_key=key)
            return self._client
        except Exception:
            return None

    def is_available(self, timeout_s: float = 1.5) -> bool:
        if self._client is not None:
            return True
        return bool(self._effective_api_key())

    @staticmethod
    def _classify_error(exc: Any) -> ProviderErrorKind:
        msg = str(exc or "").lower()
        name = type(exc).__name__.lower()
        if "401" in msg or "403" in msg or "api key" in msg or "unauthenticated" in msg or "permission" in msg:
            return ProviderErrorKind.AUTH
        import re as _re
        if _re.search(r"\b(?:429|quota|resource_exhausted|rate[\s_-]*limit|too\s+many\s+requests)\b", msg):
            return ProviderErrorKind.RATE_LIMIT
        if "timeout" in msg or "timed out" in msg or "deadline" in msg:
            return ProviderErrorKind.TIMEOUT
        if "safety" in msg or "blocked" in msg:
            return ProviderErrorKind.SAFETY_BLOCKED
        if "connection" in msg or "network" in msg or "dns" in msg or "urlerror" in name:
            return ProviderErrorKind.NETWORK
        return ProviderErrorKind.UNAVAILABLE

    def _build_contents(self, request: ProviderRequest) -> List[Any]:
        parts: List[Any] = []
        try:
            from google.genai import types as genai_types
        except Exception:
            genai_types = None

        text_chunks: List[str] = []
        for msg in request.messages:
            role = str(msg.get("role") or "user").strip()
            content = str(msg.get("content") or "").strip()
            if content:
                text_chunks.append(f"{role}: {content}")
        if request.prompt:
            text_chunks.append(str(request.prompt))
        combined_text = "\n\n".join(text_chunks).strip() or "Respond according to instructions."

        if genai_types is not None:
            parts.append(genai_types.Part.from_text(text=combined_text))
            for img_bytes, mime in request.images:
                if img_bytes:
                    parts.append(genai_types.Part.from_bytes(data=img_bytes, mime_type=mime or "image/jpeg"))
        else:
            parts.append(combined_text)
            for img_bytes, mime in request.images:
                if img_bytes:
                    parts.append({"mime_type": mime or "image/jpeg", "data": img_bytes})
        return parts

    def generate(self, request: ProviderRequest) -> ProviderResponse:
        t0 = time.monotonic()
        model_name = (request.preferred_model or self.default_model).strip()
        eff_key = self._effective_api_key()
        secrets = (eff_key,) if eff_key else ()

        if request.abort_event is not None and request.abort_event.is_set():
            return ProviderResponse(
                ok=False,
                provider=self.provider_id,
                model=model_name,
                error_kind=ProviderErrorKind.CANCELLED,
                error_message="Gemini request cancelled before start.",
                latency_ms=0.0,
                is_local=False,
            )

        client = self._get_client()
        if client is None:
            return ProviderResponse(
                ok=False,
                provider=self.provider_id,
                model=model_name,
                error_kind=ProviderErrorKind.AUTH,
                error_message="Gemini API key is not configured.",
                latency_ms=(time.monotonic() - t0) * 1000.0,
                is_local=False,
            )

        contents = self._build_contents(request)
        config_kwargs = {
            "temperature": float(request.temperature),
            "max_output_tokens": int(request.max_tokens),
        }
        if request.system_prompt:
            config_kwargs["system_instruction"] = request.system_prompt
        if request.require_json:
            config_kwargs["response_mime_type"] = "application/json"

        base_config_kwargs = dict(config_kwargs)
        try:
            from google.genai import types as genai_types
        except Exception:
            genai_types = None

        def _make_gen_config(m_name: str) -> Any:
            kw = dict(base_config_kwargs)
            # M6: Only disable thinking tokens on flash/lite 2.5+/3.x models (2.5-pro & 2.0-flash reject budget=0)
            m_low = m_name.lower()
            if (
                request.require_json
                and genai_types is not None
                and hasattr(genai_types, "ThinkingConfig")
                and "pro" not in m_low
                and any(tag in m_low for tag in ("2.5", "3.0", "3.1", "3.5", "3.8"))
            ):
                try:
                    kw["thinking_config"] = genai_types.ThinkingConfig(thinking_budget=0)
                except Exception:
                    pass
            if genai_types is not None:
                try:
                    return genai_types.GenerateContentConfig(**kw)
                except Exception:
                    kw.pop("thinking_config", None)
                    return genai_types.GenerateContentConfig(**kw)
            kw.pop("thinking_config", None)
            return kw

        # Build ordered Gemini model candidates:
        # explicit preferred_model -> last working model (fast path) -> default -> verified fallbacks
        candidates: List[str] = []
        ordered_raw = [
            str(request.preferred_model or "").strip(),
            self._last_working_model,
            self.default_model,
            *_get_gemini_planning_fallbacks(),
        ]
        for m in ordered_raw:
            cm = str(m or "").strip()
            if cm and cm not in candidates:
                candidates.append(cm)

        deadline = t0 + max(1.0, float(request.timeout_s))
        last_err_kind = ProviderErrorKind.UNAVAILABLE
        last_err_msg = "Gemini request failed."
        used_model = model_name

        for idx, cand_model in enumerate(candidates):
            if request.abort_event is not None and request.abort_event.is_set():
                return ProviderResponse(
                    ok=False,
                    provider=self.provider_id,
                    model=cand_model,
                    error_kind=ProviderErrorKind.CANCELLED,
                    error_message="Gemini request cancelled.",
                    latency_ms=(time.monotonic() - t0) * 1000.0,
                    is_local=False,
                )
            rem_timeout = deadline - time.monotonic()
            if rem_timeout <= 0.1:
                last_err_kind = ProviderErrorKind.TIMEOUT
                last_err_msg = f"Gemini request timed out after {request.timeout_s:.1f}s."
                break

            # Cap each individual candidate when more fallbacks remain so one slow model cannot starve the rest
            has_more = (idx + 1) < len(candidates)
            attempt_timeout = min(rem_timeout, 12.0) if has_more else rem_timeout
            used_model = cand_model

            cand_cfg = _make_gen_config(cand_model)

            def _invoke(m_name: str = cand_model, cfg_obj: Any = cand_cfg) -> Any:
                return client.models.generate_content(
                    model=m_name,
                    contents=contents,
                    config=cfg_obj,
                )

            ok_call, result, err_kind, err_msg = run_cancellable_call(
                _invoke,
                timeout_s=attempt_timeout,
                abort_event=request.abort_event,
            )
            elapsed_ms = (time.monotonic() - t0) * 1000.0

            if not ok_call:
                classified = err_kind if err_kind in (ProviderErrorKind.CANCELLED, ProviderErrorKind.TIMEOUT) else self._classify_error(result)
                last_err_kind = classified
                last_err_msg = redact_provider_text(err_msg or str(result), extra_secrets=secrets)
                # Do not retry on explicit cancellation or auth errors
                if classified in (ProviderErrorKind.CANCELLED, ProviderErrorKind.AUTH):
                    return ProviderResponse(
                        ok=False,
                        provider=self.provider_id,
                        model=used_model,
                        error_kind=classified,
                        error_message=last_err_msg,
                        latency_ms=elapsed_ms,
                        is_local=False,
                    )
                # Retry next Gemini model candidate on timeout, rate-limit, model-not-found, or transient unavailability
                if classified in (ProviderErrorKind.TIMEOUT, ProviderErrorKind.RATE_LIMIT, ProviderErrorKind.UNAVAILABLE):
                    continue
                return ProviderResponse(
                    ok=False,
                    provider=self.provider_id,
                    model=used_model,
                    error_kind=classified,
                    error_message=last_err_msg,
                    latency_ms=elapsed_ms,
                    is_local=False,
                )

            try:
                text = str(getattr(result, "text", "") or "").strip()
            except Exception as exc:
                # H16: Safety-blocked Gemini candidates can raise ValueError on result.text
                return ProviderResponse(
                    ok=False,
                    provider=self.provider_id,
                    model=used_model,
                    error_kind=ProviderErrorKind.SAFETY_BLOCKED,
                    error_message=redact_provider_text(
                        f"Gemini response blocked or unreadable: {type(exc).__name__}: {exc}",
                        extra_secrets=secrets,
                    ),
                    latency_ms=elapsed_ms,
                    is_local=False,
                )
            usage_meta = getattr(result, "usage_metadata", None)
            usage = TokenUsage(
                input_tokens=int(getattr(usage_meta, "prompt_token_count", 0) or 0),
                output_tokens=int(getattr(usage_meta, "candidates_token_count", 0) or 0),
                total_tokens=int(getattr(usage_meta, "total_token_count", 0) or 0),
            )
            if not text:
                return ProviderResponse(
                    ok=False,
                    provider=self.provider_id,
                    model=used_model,
                    error_kind=ProviderErrorKind.INVALID_RESPONSE,
                    error_message="Gemini returned an empty response.",
                    latency_ms=elapsed_ms,
                    usage=usage,
                    is_local=False,
                )
            self._last_working_model = used_model
            return ProviderResponse(
                ok=True,
                provider=self.provider_id,
                model=used_model,
                text=text,
                latency_ms=elapsed_ms,
                usage=usage,
                is_local=False,
            )

        return ProviderResponse(
            ok=False,
            provider=self.provider_id,
            model=used_model,
            error_kind=last_err_kind,
            error_message=last_err_msg,
            latency_ms=(time.monotonic() - t0) * 1000.0,
            is_local=False,
        )


__all__ = ["DEFAULT_GEMINI_PLANNING_MODEL", "GeminiProvider"]
