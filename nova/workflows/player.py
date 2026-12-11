"""Step-by-step workflow playback with confirmation, cancellation, and verification."""
from __future__ import annotations

import threading
from typing import Any, Callable, Optional

from .core import Workflow, WorkflowStep
from .security import ALLOWLISTED_WORKFLOW_ACTIONS, _contains_sensitive_data


class WorkflowPlayer:
    """Replays semantic steps with confirmation, cancellation, and verification."""

    def __init__(
        self,
        action_executor: Callable[[str, dict[str, Any]], Any],
        confirm_step: Callable[[int, WorkflowStep], bool],
        verify_step: Optional[Callable[[int, WorkflowStep, Any], bool]] = None,
    ):
        self.action_executor = action_executor
        self.confirm_step = confirm_step
        self.verify_step = verify_step
        self._cancelled = threading.Event()

    def cancel(self) -> None:
        self._cancelled.set()

    def play(self, workflow: Workflow) -> dict[str, Any]:
        self._cancelled.clear()
        results = []
        for index, step in enumerate(workflow.steps, start=1):
            if self._cancelled.is_set():
                return {"ok": False, "cancelled": True, "completed": len(results), "results": results}
            if step.action not in ALLOWLISTED_WORKFLOW_ACTIONS:
                return {"ok": False, "error": f"Disallowed workflow action '{step.action}'.", "failed_at": index, "results": results}
            if _contains_sensitive_data(step.arguments, step.description):
                return {"ok": False, "error": "Workflow step appears to contain sensitive data.", "failed_at": index, "results": results}
            if not self.confirm_step(index, step):
                return {"ok": False, "denied": True, "stopped_at": index, "results": results}
            if self._cancelled.is_set():
                return {"ok": False, "cancelled": True, "completed": len(results), "results": results}
            try:
                result = self.action_executor(step.action, dict(step.arguments))
                verified = self.verify_step(index, step, result) if self.verify_step else None
                results.append({"step": index, "result": result, "verified": verified})
                if verified is False:
                    return {"ok": False, "verification_failed_at": index, "results": results}
            except Exception as exc:
                return {"ok": False, "error": str(exc), "failed_at": index, "results": results}
        return {"ok": True, "completed": len(results), "results": results}


__all__ = ["WorkflowPlayer"]
