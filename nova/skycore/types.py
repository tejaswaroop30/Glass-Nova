"""nova.skycore.types - Core state enum, transition rules, and data models for Nova SkyCore."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Dict, FrozenSet, List, Optional


class SkyState(str, Enum):
    """Explicit lifecycle states for a Nova SkyCore autonomous execution run."""

    IDLE = "IDLE"
    PLANNING = "PLANNING"
    OBSERVING = "OBSERVING"
    ACTING = "ACTING"
    VERIFYING = "VERIFYING"
    PAUSED = "PAUSED"
    COMPLETED = "COMPLETED"
    ABORTED = "ABORTED"


ACTIVE_STATES: FrozenSet[SkyState] = frozenset({
    SkyState.PLANNING,
    SkyState.OBSERVING,
    SkyState.ACTING,
    SkyState.VERIFYING,
    SkyState.PAUSED,
})

TERMINAL_STATES: FrozenSet[SkyState] = frozenset({
    SkyState.COMPLETED,
    SkyState.ABORTED,
})

VALID_TRANSITIONS: Dict[SkyState, FrozenSet[SkyState]] = {
    SkyState.IDLE: frozenset({SkyState.PLANNING, SkyState.ABORTED}),
    SkyState.PLANNING: frozenset({
        SkyState.OBSERVING,
        SkyState.ACTING,
        SkyState.PAUSED,
        SkyState.COMPLETED,
        SkyState.ABORTED,
    }),
    SkyState.OBSERVING: frozenset({
        SkyState.PLANNING,
        SkyState.ACTING,
        SkyState.PAUSED,
        SkyState.COMPLETED,
        SkyState.ABORTED,
    }),
    SkyState.ACTING: frozenset({
        SkyState.VERIFYING,
        SkyState.PAUSED,
        SkyState.COMPLETED,
        SkyState.ABORTED,
    }),
    SkyState.VERIFYING: frozenset({
        SkyState.OBSERVING,
        SkyState.PLANNING,
        SkyState.ACTING,
        SkyState.PAUSED,
        SkyState.COMPLETED,
        SkyState.ABORTED,
    }),
    SkyState.PAUSED: frozenset({
        SkyState.PLANNING,
        SkyState.OBSERVING,
        SkyState.ACTING,
        SkyState.VERIFYING,
        SkyState.ABORTED,
    }),
    SkyState.COMPLETED: frozenset({SkyState.IDLE}),
    SkyState.ABORTED: frozenset({SkyState.IDLE}),
}


class InvalidStateTransitionError(RuntimeError):
    """Raised when an illegal SkyCore state transition is attempted."""


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def _safe_redact(text: str) -> str:
    raw = str(text or "")
    try:
        from permissions import redact_sensitive_text
        return redact_sensitive_text(raw)
    except Exception:
        return raw


@dataclass(frozen=True)
class SkyAction:
    """Single validated desktop/tool action proposed inside a SkyCore run."""

    action: str
    arguments: Dict[str, Any] = field(default_factory=dict)
    description: str = ""
    high_risk_override: bool = False
    synthetic_target: Optional[tuple[int, int]] = None
    target_id: Optional[str] = None
    marker_id: Optional[int] = None
    observation_id: Optional[str] = None
    interaction: str = ""
    allow_foreground_fallback: bool = False

    def to_broker_dict(self) -> Dict[str, Any]:
        clean_action = str(self.action or "").strip()
        desc = self.description.strip() or f"Execute {clean_action}"
        return {
            "action": clean_action,
            "arguments": dict(self.arguments or {}),
            "description": desc,
        }


@dataclass(frozen=True)
class SkySteeringMessage:
    """Mid-execution user steering instruction injected into a running or paused task."""

    instruction: str
    timestamp: str = field(default_factory=utc_now_iso)


@dataclass(frozen=True)
class SkyStepRecord:
    """Immutable audit record of a single executed or blocked SkyCore step."""

    step_index: int
    state: SkyState
    action: str
    description: str
    ok: bool
    verified: bool
    message: str
    timestamp: str = field(default_factory=utc_now_iso)
    duration_ms: float = 0.0
    permission_denied: bool = False
    high_risk_confirmed: Optional[bool] = None
    execution_mode: str = ""
    verification_status: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "step_index": self.step_index,
            "state": self.state.value,
            "action": self.action,
            "description": _safe_redact(self.description)[:200],
            "ok": self.ok,
            "verified": self.verified,
            "message": _safe_redact(self.message)[:300],
            "timestamp": self.timestamp,
            "duration_ms": round(float(self.duration_ms), 2),
            "permission_denied": self.permission_denied,
            "high_risk_confirmed": self.high_risk_confirmed,
            "execution_mode": self.execution_mode,
            "verification_status": self.verification_status,
        }


@dataclass(frozen=True)
class SkyTaskConfig:
    """Hard execution bounds for a SkyCore run (prevents infinite loops)."""

    max_steps: int = 15
    max_duration_s: float = 180.0
    enable_emergency_stop: bool = True
    enable_takeover_detection: bool = True
    double_esc_interval_s: float = 0.45
    takeover_move_threshold_px: int = 48

    def normalized(self) -> "SkyTaskConfig":
        # L8: Distinguish explicit 0 from None so explicit 0 clamps to minimum (1) instead of silently defaulting
        raw_steps = 15 if self.max_steps is None else int(self.max_steps)
        raw_dur = 180.0 if self.max_duration_s is None else float(self.max_duration_s)
        raw_esc = 0.45 if self.double_esc_interval_s is None else float(self.double_esc_interval_s)
        raw_px = 48 if self.takeover_move_threshold_px is None else int(self.takeover_move_threshold_px)
        return SkyTaskConfig(
            max_steps=max(1, min(50, raw_steps)),
            max_duration_s=max(1.0, min(600.0, raw_dur)),
            enable_emergency_stop=bool(self.enable_emergency_stop),
            enable_takeover_detection=bool(self.enable_takeover_detection),
            double_esc_interval_s=max(0.15, min(1.5, raw_esc)),
            takeover_move_threshold_px=max(12, min(400, raw_px)),
        )


@dataclass(frozen=True)
class SkyRunSnapshot:
    """Thread-safe serializable snapshot of current SkyCore state for IPC and UI."""

    run_id: str
    goal: str
    state: SkyState
    current_step: int
    max_steps: int
    started_at: str
    updated_at: str
    pause_reason: str = ""
    abort_reason: str = ""
    last_message: str = ""
    pending_steering: List[str] = field(default_factory=list)
    history: List[Dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "run_id": self.run_id,
            "goal": _safe_redact(self.goal)[:200],
            "state": self.state.value,
            "active": self.state in ACTIVE_STATES,
            "current_step": self.current_step,
            "max_steps": self.max_steps,
            "started_at": self.started_at,
            "updated_at": self.updated_at,
            "pause_reason": _safe_redact(self.pause_reason)[:200],
            "abort_reason": _safe_redact(self.abort_reason)[:200],
            "last_message": _safe_redact(self.last_message)[:300],
            "pending_steering": [_safe_redact(s)[:200] for s in self.pending_steering],
            "history": list(self.history),
        }


__all__ = [
    "SkyState",
    "ACTIVE_STATES",
    "TERMINAL_STATES",
    "VALID_TRANSITIONS",
    "InvalidStateTransitionError",
    "SkyAction",
    "SkySteeringMessage",
    "SkyStepRecord",
    "SkyTaskConfig",
    "SkyRunSnapshot",
    "utc_now_iso",
]
