"""nova.workflows.ipc - Workflow step approval IPC bridge.

Provides the step approval mechanism used during workflow replay and action broker
execution, allowing per-step user confirmation via UI or voice.
"""
from __future__ import annotations

import threading
import time
import uuid
from typing import Callable, Dict, Optional

# Global pending approvals state
_pending_step_approvals: Dict[str, Dict] = {}
_pending_step_approvals_lock = threading.Lock()

# Emit callback (set by pc_assistant.py)
_emit_fn: Optional[Callable] = None


def set_emit_callback(fn: Callable):
    """Set the emit callback function for IPC events."""
    global _emit_fn
    _emit_fn = fn


def _emit(ev_type: str, **kwargs):
    """Thread-safe event emission."""
    if _emit_fn is not None:
        try:
            _emit_fn(ev_type, **kwargs)
        except Exception:
            pass


def _request_step_approval_from_ui(step_index: int, total_steps: int, action_name: str, arguments: dict, description: str) -> bool:
    """Ask the user in the UI (or by voice) to approve a workflow replay or brokered action step.

    Args:
        step_index: Current step index (1-based)
        total_steps: Total number of steps in the workflow
        action_name: Name of the action to approve
        arguments: Action arguments
        description: Human-readable description of the step

    Returns:
        True if approved, False if denied or timed out
    """
    req_id = uuid.uuid4().hex[:8]
    ev = threading.Event()
    with _pending_step_approvals_lock:
        _pending_step_approvals[req_id] = {"event": ev, "approved": False}

    _emit("state", v="waiting_approval")
    _emit(
        "workflow_step_request",
        id=req_id,
        step=step_index,
        total=total_steps,
        action=action_name,
        arguments=arguments,
        description=description,
    )

    signaled = ev.wait(timeout=120.0)

    with _pending_step_approvals_lock:
        entry = _pending_step_approvals.pop(req_id, {})

    if not signaled:
        _emit("workflow_step_closed", id=req_id)

    return bool(entry.get("approved", False))


__all__ = [
    "_request_step_approval_from_ui",
    "set_emit_callback",
]