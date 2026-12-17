"""nova.skycore.providers.base - Model-agnostic provider contract, error classification, and safe plan validation."""
from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from enum import Enum
import json
import re
import threading
import time
from typing import Any, Callable, Dict, FrozenSet, List, Optional, Sequence, Tuple
import urllib.error
from urllib.parse import urlparse
import urllib.request

from ..types import SkyAction, _safe_redact


# Process-wide lock to serialize heavy local model inference (e.g. Ollama + LM Studio) on 4 GB VRAM GPUs
LOCAL_INFERENCE_LOCK = threading.Lock()

# Actions that a model provider is NEVER allowed to propose or invoke
FORBIDDEN_MODEL_ACTIONS: FrozenSet[str] = frozenset({
    "manage_permission",
    "grant_permission",
    "revoke_permission",
    "set_permission",
    "override_permission",
    "bypass_safety",
    "disable_safety",
    "disable_emergency_stop",
    "skycore_control",
})

# Grounded UIA interactions valid when paired with target_id / marker_id
GROUNDED_INTERACTIONS: FrozenSet[str] = frozenset({
    "invoke",
    "click",
    "press",
    "set_value",
    "type",
    "fill",
    "toggle",
    "check",
    "uncheck",
    "select",
    "choose",
    "expand",
    "collapse",
})

_SECRET_PATTERNS = (
    re.compile(r"(AIza[0-9A-Za-z_\-]{16,})"),
    re.compile(r"(sk-ant-[0-9A-Za-z_\-]{12,})"),
    re.compile(r"(sk-or-v1-[0-9A-Za-z_\-]{12,})"),
    re.compile(r"(sk-[0-9A-Za-z_\-]{16,})"),
    re.compile(r"(?i)(bearer\s+)([0-9A-Za-z._\-]{12,})"),
    re.compile(r"(?i)(x-api-key['\"\s:=]+)([0-9A-Za-z._\-]{10,})"),
    re.compile(r"(?i)(api[_-]?key['\"\s:=]+)([0-9A-Za-z._\-]{10,})"),
)


def redact_provider_text(text: str, extra_secrets: Sequence[str] = ()) -> str:
    """Redact API keys, bearer tokens, and explicit secret values from logs and error messages."""
    out = _safe_redact(str(text or ""))
    for sec in extra_secrets:
        s = str(sec or "").strip()
        if len(s) >= 6 and s in out:
            out = out.replace(s, "[REDACTED]")
    for pat in _SECRET_PATTERNS:
        if pat.groups >= 2:
            out = pat.sub(r"\1[REDACTED]", out)
        else:
            out = pat.sub("[REDACTED]", out)
    return out


def is_local_endpoint(url: str) -> bool:
    """Return True if the URL points to a loopback / local-machine endpoint."""
    raw = str(url or "").strip()
    if not raw:
        return False
    try:
        parsed = urlparse(raw if "://" in raw else f"http://{raw}")
        host = (parsed.hostname or "").strip().lower()
        return host in ("127.0.0.1", "localhost", "::1", "0.0.0.0")
    except Exception:
        return False


def is_safe_http_url(url: str) -> bool:
    """Allow only http:// and https:// URLs with a non-empty hostname (blocks file://, ftp://, etc.)."""
    raw = str(url or "").strip()
    if not raw:
        return False
    try:
        parsed = urlparse(raw)
        return parsed.scheme.lower() in ("http", "https") and bool(parsed.netloc)
    except Exception:
        return False


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Reject HTTP 3xx redirects so local/cloud providers cannot be redirected across origins or leak API keys."""

    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> Any:
        raise urllib.error.HTTPError(
            req.full_url,
            code,
            f"HTTP redirect ({code}) blocked for provider security.",
            headers,
            fp,
        )


_NO_REDIRECT_OPENER = urllib.request.build_opener(_NoRedirectHandler())


def urlopen_no_redirect(req: Any, timeout: float = 30.0) -> Any:
    """Open an HTTP(S) request with automatic 3xx redirect following disabled."""
    return _NO_REDIRECT_OPENER.open(req, timeout=timeout)


class ProviderErrorKind(str, Enum):
    """Normalized error categories across all SkyCore providers."""

    NONE = "none"
    UNAVAILABLE = "unavailable"
    AUTH = "auth"
    RATE_LIMIT = "rate_limit"
    TIMEOUT = "timeout"
    CANCELLED = "cancelled"
    NETWORK = "network"
    INVALID_RESPONSE = "invalid_response"
    SAFETY_BLOCKED = "safety_blocked"
    OFFLINE_BLOCKED = "offline_blocked"
    RESOURCE_LIMIT = "resource_limit"
    INTERNAL = "internal"


class TaskComplexity(str, Enum):
    """Advisory complexity hint used by the provider orchestrator."""

    SIMPLE = "simple"
    STANDARD = "standard"
    COMPLEX = "complex"


@dataclass(frozen=True)
class ProviderCapabilities:
    """Declared capabilities of a SkyCore model provider."""

    supports_text: bool = True
    supports_json: bool = True
    supports_vision: bool = False
    is_local: bool = False
    max_context_tokens: int = 8192
    requires_api_key: bool = True
    vram_sensitive: bool = False

    def to_dict(self) -> Dict[str, Any]:
        return {
            "supports_text": self.supports_text,
            "supports_json": self.supports_json,
            "supports_vision": self.supports_vision,
            "is_local": self.is_local,
            "max_context_tokens": self.max_context_tokens,
            "requires_api_key": self.requires_api_key,
            "vram_sensitive": self.vram_sensitive,
        }


@dataclass(frozen=True)
class TokenUsage:
    """Normalized token accounting metadata."""

    input_tokens: int = 0
    output_tokens: int = 0
    total_tokens: int = 0

    def to_dict(self) -> Dict[str, int]:
        total = self.total_tokens or (self.input_tokens + self.output_tokens)
        return {
            "input_tokens": int(self.input_tokens),
            "output_tokens": int(self.output_tokens),
            "total_tokens": int(total),
        }


@dataclass
class ProviderRequest:
    """Unified request sent to any SkyCore provider or orchestrator."""

    prompt: str = ""
    system_prompt: str = ""
    messages: List[Dict[str, str]] = field(default_factory=list)
    images: List[Tuple[bytes, str]] = field(default_factory=list)
    response_schema: Optional[Dict[str, Any]] = None
    require_json: bool = False
    require_vision: bool = False
    complexity: TaskComplexity = TaskComplexity.STANDARD
    temperature: float = 0.2
    max_tokens: int = 1024
    timeout_s: float = 30.0
    preferred_provider: Optional[str] = None
    preferred_model: Optional[str] = None
    abort_event: Optional[threading.Event] = None
    metadata: Dict[str, Any] = field(default_factory=dict)

    def effective_require_vision(self) -> bool:
        return bool(self.require_vision or self.images)


@dataclass
class ProviderResponse:
    """Unified, vendor-neutral response returned by all SkyCore providers."""

    ok: bool
    provider: str
    model: str
    text: str = ""
    parsed_json: Optional[Dict[str, Any]] = None
    error_kind: ProviderErrorKind = ProviderErrorKind.NONE
    error_message: str = ""
    latency_ms: float = 0.0
    usage: TokenUsage = field(default_factory=TokenUsage)
    is_local: bool = False
    fallback_used: bool = False
    attempted_providers: List[str] = field(default_factory=list)
    metadata: Dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.error_message:
            self.error_message = redact_provider_text(self.error_message)[:400]

    def to_dict(self) -> Dict[str, Any]:
        return {
            "ok": self.ok,
            "provider": self.provider,
            "model": self.model,
            "text": self.text,
            "parsed_json": self.parsed_json,
            "error_kind": self.error_kind.value,
            "error_message": self.error_message,
            "latency_ms": round(float(self.latency_ms), 2),
            "usage": self.usage.to_dict(),
            "is_local": self.is_local,
            "fallback_used": self.fallback_used,
            "attempted_providers": list(self.attempted_providers),
            "metadata": dict(self.metadata),
        }


def classify_http_status(status_code: int) -> ProviderErrorKind:
    """Map an HTTP status code to a normalized ProviderErrorKind."""
    if 300 <= status_code < 400:
        return ProviderErrorKind.SAFETY_BLOCKED
    if status_code in (401, 403):
        return ProviderErrorKind.AUTH
    if status_code == 429:
        return ProviderErrorKind.RATE_LIMIT
    if status_code in (408, 504):
        return ProviderErrorKind.TIMEOUT
    if status_code in (500, 502, 503):
        return ProviderErrorKind.UNAVAILABLE
    return ProviderErrorKind.INTERNAL


def extract_json_object(raw_text: str) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """Parse a single JSON object from raw model text (handling optional markdown code fences)."""
    txt = str(raw_text or "").strip()
    if not txt:
        return None, "Model returned an empty response when JSON was required."

    # Strip ```json ... ``` fences if present
    fence_match = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", txt, flags=re.DOTALL | re.IGNORECASE)
    candidate = fence_match.group(1).strip() if fence_match else txt

    if not candidate.startswith("{"):
        start = candidate.find("{")
        end = candidate.rfind("}")
        if start != -1 and end > start:
            candidate = candidate[start : end + 1]

    try:
        parsed = json.loads(candidate)
    except Exception as exc:
        # L1: Handle valid JSON object followed by trailing commentary (raw_decode)
        try:
            brace_idx = candidate.find("{")
            if brace_idx != -1:
                parsed, _end = json.JSONDecoder().raw_decode(candidate, brace_idx)
            else:
                return None, f"Malformed JSON from model: {type(exc).__name__}: {exc}"
        except Exception:
            return None, f"Malformed JSON from model: {type(exc).__name__}: {exc}"

    if not isinstance(parsed, dict):
        return None, "Structured model output must be a JSON object."
    return parsed, None


def _get_allowed_schema_actions() -> FrozenSet[str]:
    try:
        from nova_action_router import ACTION_SCHEMAS
        return frozenset(ACTION_SCHEMAS.keys())
    except Exception:
        return frozenset()


MAX_BATCH_ACTIONS = 3


def _validate_single_plan_action(
    raw_action: Any,
    schema_actions: FrozenSet[str],
) -> Tuple[Optional[SkyAction], Optional[str]]:
    """Validate a single untrusted model action dict into a SkyAction."""
    if not isinstance(raw_action, dict):
        return None, "Proposed action must be a JSON object."

    act_name = str(raw_action.get("action") or "").strip()
    if not act_name:
        return None, "Proposed action is missing required non-empty 'action' name."

    act_lower = act_name.lower()
    if act_lower in FORBIDDEN_MODEL_ACTIONS or "permission" in act_lower:
        return None, f"Unsafe model proposal rejected: '{act_name}' cannot be invoked by a model."

    args = raw_action.get("arguments")
    if args is None:
        args = {}
    if not isinstance(args, dict):
        return None, "Proposed action 'arguments' must be a JSON object."

    target_id = raw_action.get("target_id")
    marker_id = raw_action.get("marker_id")
    if target_id is not None:
        if not isinstance(target_id, str) or not target_id.strip():
            return None, "Proposed action 'target_id' must be a non-empty string."
        target_id = target_id.strip()
    if marker_id is not None:
        if isinstance(marker_id, bool) or not isinstance(marker_id, int) or marker_id < 1:
            return None, "Proposed action 'marker_id' must be a positive integer."

    interaction = str(raw_action.get("interaction") or "").strip().lower()
    is_grounded = target_id is not None or marker_id is not None

    if is_grounded:
        eff_interaction = interaction or act_lower
        if eff_interaction not in GROUNDED_INTERACTIONS:
            return None, f"Unsupported grounded interaction '{eff_interaction}'."
        interaction = eff_interaction
    else:
        # H12: Fail closed if ACTION_SCHEMAS could not be loaded (never allow arbitrary unvalidated actions)
        if not schema_actions:
            return None, "Action schema registry is unavailable; refusing unvalidated model action (fail-closed)."
        if act_name not in schema_actions:
            return None, f"Unknown or disallowed action '{act_name}' (not in ACTION_SCHEMAS)."

    allow_fb = raw_action.get("allow_foreground_fallback", False)
    if not isinstance(allow_fb, bool):
        return None, "Field 'allow_foreground_fallback' must be a boolean."

    obs_id = raw_action.get("observation_id")
    if obs_id is not None and not isinstance(obs_id, str):
        return None, "Field 'observation_id' must be a string."

    desc = redact_provider_text(str(raw_action.get("description") or act_name))[:240]
    return SkyAction(
        action=act_name,
        arguments=dict(args),
        description=desc,
        target_id=target_id,
        marker_id=marker_id,
        observation_id=obs_id,
        interaction=interaction,
        allow_foreground_fallback=allow_fb,
    ), None


def validate_structured_plan(
    payload: Any,
    allowed_actions: Optional[FrozenSet[str]] = None,
) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """Validate an untrusted model JSON planning response into 1..3 validated SkyActions.

    Supports both single-action (`"action": {...}`) and Upgrade #4 batched (`"actions": [{...}, ...]`)
    proposals (max 3 actions; steps 2..N must be direct non-grounded actions so stale UI targets are
    never executed after step 1 changes the screen).
    Models can NEVER grant permissions, bypass safety, or emit unknown/ambiguous actions.
    """
    if not isinstance(payload, dict):
        return None, "Plan payload must be a JSON object."

    if "done" not in payload or not isinstance(payload["done"], bool):
        return None, "Plan payload must include boolean field 'done'."

    done = bool(payload["done"])
    thought = redact_provider_text(str(payload.get("thought") or ""))[:400]
    raw_action = payload.get("action")
    raw_actions = payload.get("actions")

    if done:
        if raw_action is not None or (isinstance(raw_actions, list) and len(raw_actions) > 0):
            return None, "Ambiguous plan: 'done' is true but 'action'/'actions' is non-null."
        return {"done": True, "thought": thought, "sky_action": None, "sky_actions": []}, None

    schema_actions = allowed_actions if allowed_actions is not None else _get_allowed_schema_actions()

    # H1: Treat optional empty "actions": [] as absent when a valid single "action" dict is present
    if isinstance(raw_actions, list) and len(raw_actions) == 0 and raw_action is not None:
        raw_actions = None

    # Upgrade #4: Optional multi-step batch ("actions": [act1, act2, ...])
    if raw_actions is not None:
        if not isinstance(raw_actions, list) or not (1 <= len(raw_actions) <= MAX_BATCH_ACTIONS):
            return None, f"Plan 'actions' must be a list of 1 to {MAX_BATCH_ACTIONS} action objects."
        validated_batch: List[SkyAction] = []
        for idx, item in enumerate(raw_actions):
            act_obj, err = _validate_single_plan_action(item, schema_actions)
            if act_obj is None:
                return None, f"Batch step {idx + 1} invalid: {err}"
            # Never allow grounded screen-target refs in steps 2..N (screen state changes after step 1)
            if idx > 0 and (act_obj.target_id is not None or act_obj.marker_id is not None):
                break
            validated_batch.append(act_obj)
        return {
            "done": False,
            "thought": thought,
            "sky_action": validated_batch[0],
            "sky_actions": validated_batch,
        }, None

    if not isinstance(raw_action, dict):
        return None, "Plan payload with done=false must provide an 'action' object or 'actions' list."

    sky_action, err = _validate_single_plan_action(raw_action, schema_actions)
    if sky_action is None:
        return None, err
    return {
        "done": False,
        "thought": thought,
        "sky_action": sky_action,
        "sky_actions": [sky_action],
    }, None


def acquire_local_lock_cancellable(
    lock: Any,
    timeout_s: float = 30.0,
    cancel_events: Sequence[Optional[threading.Event]] = (),
    poll_interval_s: float = 0.02,
) -> Tuple[bool, str]:
    """Acquire a local inference lock with bounded timeout and cancellation polling.

    Prevents timed-out or cancelled worker threads from later acquiring the lock and
    launching zombie local GPU/VRAM inference calls.
    """
    deadline = time.monotonic() + max(0.05, float(timeout_s))
    step = max(0.005, min(0.05, float(poll_interval_s)))

    def _is_cancelled() -> bool:
        return any(ev is not None and ev.is_set() for ev in cancel_events)

    while True:
        if _is_cancelled():
            return False, "cancelled"
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False, "timeout"
        wait_s = min(step, remaining)
        try:
            acquired = bool(lock.acquire(timeout=wait_s))
        except TypeError:
            acquired = bool(lock.acquire(False))
            if not acquired:
                time.sleep(wait_s)
        if acquired:
            if _is_cancelled():
                try:
                    lock.release()
                except Exception:
                    pass
                return False, "cancelled"
            if time.monotonic() >= deadline:
                try:
                    lock.release()
                except Exception:
                    pass
                return False, "timeout"
            return True, ""


def run_cancellable_call(
    fn: Callable[[], Any],
    timeout_s: float = 30.0,
    abort_event: Optional[threading.Event] = None,
    poll_interval_s: float = 0.02,
    on_timeout_or_cancel: Optional[Callable[[], None]] = None,
) -> Tuple[bool, Any, ProviderErrorKind, str]:
    """Execute a blocking provider SDK/HTTP call on a daemon thread with timeout & abort cancellation."""
    if abort_event is not None and abort_event.is_set():
        if on_timeout_or_cancel is not None:
            try:
                on_timeout_or_cancel()
            except Exception:
                pass
        return False, None, ProviderErrorKind.CANCELLED, "Provider request cancelled before execution."

    done = threading.Event()
    box: Dict[str, Any] = {"ok": False, "val": None, "exc": None}

    def _worker() -> None:
        try:
            box["val"] = fn()
            box["ok"] = True
        except Exception as exc:
            box["exc"] = exc
        finally:
            done.set()

    t = threading.Thread(target=_worker, name="nova-skycore-provider-call", daemon=True)
    t.start()

    deadline = time.monotonic() + max(0.05, float(timeout_s))
    step = max(0.005, min(0.05, float(poll_interval_s)))
    while not done.is_set():
        if abort_event is not None and abort_event.is_set():
            if on_timeout_or_cancel is not None:
                try:
                    on_timeout_or_cancel()
                except Exception:
                    pass
            return False, None, ProviderErrorKind.CANCELLED, "Provider request cancelled by abort signal."
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            if on_timeout_or_cancel is not None:
                try:
                    on_timeout_or_cancel()
                except Exception:
                    pass
            return False, None, ProviderErrorKind.TIMEOUT, f"Provider request timed out after {timeout_s:.1f}s."
        done.wait(timeout=min(step, remaining))

    if abort_event is not None and abort_event.is_set():
        if on_timeout_or_cancel is not None:
            try:
                on_timeout_or_cancel()
            except Exception:
                pass
        return False, None, ProviderErrorKind.CANCELLED, "Provider request cancelled."
    if box["ok"]:
        return True, box["val"], ProviderErrorKind.NONE, ""
    exc = box["exc"]
    return False, exc, ProviderErrorKind.INTERNAL, f"{type(exc).__name__}: {exc}"


class SkyProvider(ABC):
    """Abstract base class implemented by every Nova SkyCore model provider."""

    provider_id: str = ""
    display_name: str = ""
    default_model: str = ""

    @property
    @abstractmethod
    def capabilities(self) -> ProviderCapabilities:
        """Return declared capabilities for this provider."""

    @abstractmethod
    def is_available(self, timeout_s: float = 1.5) -> bool:
        """Return True if this provider is configured and reachable."""

    @abstractmethod
    def generate(self, request: ProviderRequest) -> ProviderResponse:
        """Execute a text, JSON, or multimodal request and return a normalized ProviderResponse."""

    def generate_json(self, request: ProviderRequest) -> ProviderResponse:
        """Execute a structured JSON request and validate that the response parses as a JSON object."""
        req = ProviderRequest(
            prompt=request.prompt,
            system_prompt=request.system_prompt,
            messages=list(request.messages),
            images=list(request.images),
            response_schema=request.response_schema,
            require_json=True,
            require_vision=request.effective_require_vision(),
            complexity=request.complexity,
            temperature=request.temperature,
            max_tokens=request.max_tokens,
            timeout_s=request.timeout_s,
            preferred_provider=request.preferred_provider,
            preferred_model=request.preferred_model,
            abort_event=request.abort_event,
            metadata=dict(request.metadata),
        )
        resp = self.generate(req)
        if not resp.ok:
            return resp
        parsed, err = extract_json_object(resp.text)
        if parsed is None:
            return ProviderResponse(
                ok=False,
                provider=resp.provider,
                model=resp.model,
                text=resp.text,
                parsed_json=None,
                error_kind=ProviderErrorKind.INVALID_RESPONSE,
                error_message=err or "Invalid JSON response from provider.",
                latency_ms=resp.latency_ms,
                usage=resp.usage,
                is_local=resp.is_local,
                metadata=resp.metadata,
            )
        resp.parsed_json = parsed
        return resp

    def info(self) -> Dict[str, Any]:
        """Return safe, secret-free diagnostic metadata for this provider."""
        return {
            "provider_id": self.provider_id,
            "display_name": self.display_name,
            "default_model": self.default_model,
            "capabilities": self.capabilities.to_dict(),
        }


__all__ = [
    "LOCAL_INFERENCE_LOCK",
    "FORBIDDEN_MODEL_ACTIONS",
    "GROUNDED_INTERACTIONS",
    "ProviderErrorKind",
    "TaskComplexity",
    "ProviderCapabilities",
    "TokenUsage",
    "ProviderRequest",
    "ProviderResponse",
    "SkyProvider",
    "redact_provider_text",
    "is_local_endpoint",
    "is_safe_http_url",
    "urlopen_no_redirect",
    "acquire_local_lock_cancellable",
    "classify_http_status",
    "extract_json_object",
    "validate_structured_plan",
    "run_cancellable_call",
]
