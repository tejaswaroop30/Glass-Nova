"""Preflight validator and non-destructive dry-run debugger for semantic workflows."""
from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any, Callable, Optional
import time

from nova_action_router import validate_proposed_action

from .core import Workflow
from .security import ALLOWLISTED_WORKFLOW_ACTIONS, _contains_sensitive_data
from .templates import ACTION_PERMISSION_MAP


@dataclass
class WorkflowDebugTrace:
    step_index: int
    action: str
    description: str
    arguments: dict[str, Any]
    required_permission: Optional[str]
    status: str  # "verified", "warning", "blocked", "paused_breakpoint"
    message: str
    duration_ms: float = 0.0


class WorkflowDebugger:
    """Preflight validator & non-destructive Dry-Run visual debugger for semantic workflows."""

    @staticmethod
    def preflight_validate(workflow: Workflow) -> list[WorkflowDebugTrace]:
        """Validate every step against allow-list, secret hygiene, ACTION_SCHEMAS, and dangerous patterns."""
        traces: list[WorkflowDebugTrace] = []
        for idx, step in enumerate(workflow.steps, start=1):
            t0 = time.perf_counter()
            act = str(step.action or "").strip()
            args = dict(step.arguments) if isinstance(step.arguments, dict) else {}
            desc = str(step.description or "")
            perm = ACTION_PERMISSION_MAP.get(act)

            if act not in ALLOWLISTED_WORKFLOW_ACTIONS:
                status = "blocked"
                msg = f"Action '{act}' is not in ALLOWLISTED_WORKFLOW_ACTIONS."
            elif _contains_sensitive_data(args, desc):
                status = "blocked"
                msg = "Step appears to contain sensitive credentials/secrets and is blocked."
            else:
                ok_schema, reason = validate_proposed_action({"action": act, "arguments": args})
                if not ok_schema:
                    status = "blocked"
                    msg = f"Schema / safety validation failed: {reason}"
                elif perm in ("file_delete", "form_purchase", "continuous_screen"):
                    status = "warning"
                    msg = f"High-impact step: requires explicit UI button click for '{perm}'."
                else:
                    perm_note = f"Requires '{perm}' permission" if perm else "No privileged permission required"
                    status = "verified"
                    msg = f"Preflight OK · {perm_note}."

            dt_ms = round((time.perf_counter() - t0) * 1000.0, 3)
            traces.append(
                WorkflowDebugTrace(
                    step_index=idx,
                    action=act,
                    description=desc,
                    arguments=args,
                    required_permission=perm,
                    status=status,
                    message=msg,
                    duration_ms=dt_ms,
                )
            )
        return traces

    @classmethod
    def dry_run(
        cls,
        workflow: Workflow,
        breakpoints: Optional[set[int]] = None,
        start_step: int = 1,
        skip_breakpoint_on_start: bool = False,
        on_trace: Optional[Callable[[WorkflowDebugTrace], None]] = None,
    ) -> dict[str, Any]:
        """Simulate workflow execution without invoking real OS actions.

        Pauses cleanly at any 1-based step index in `breakpoints` (including Step 1 unless
        `skip_breakpoint_on_start=True` is passed when resuming from a paused breakpoint),
        or halts immediately if a step is `blocked`.
        """
        bp = set(breakpoints or ())
        preflight = cls.preflight_validate(workflow)
        traces: list[WorkflowDebugTrace] = []

        for item in preflight:
            if item.step_index < start_step:
                continue
            should_pause = item.step_index in bp and not (skip_breakpoint_on_start and item.step_index == start_step)
            if should_pause:
                paused = WorkflowDebugTrace(
                    step_index=item.step_index,
                    action=item.action,
                    description=item.description,
                    arguments=item.arguments,
                    required_permission=item.required_permission,
                    status="paused_breakpoint",
                    message=f"Paused at breakpoint before step {item.step_index} ({item.action}).",
                    duration_ms=item.duration_ms,
                )
                traces.append(paused)
                if on_trace:
                    on_trace(paused)
                return {
                    "ok": True,
                    "paused": True,
                    "paused_at": item.step_index,
                    "next_step": item.step_index,
                    "traces": [asdict(t) for t in traces],
                }

            traces.append(item)
            if on_trace:
                on_trace(item)

            if item.status == "blocked":
                return {
                    "ok": False,
                    "paused": False,
                    "blocked_at": item.step_index,
                    "traces": [asdict(t) for t in traces],
                }

        return {
            "ok": True,
            "paused": False,
            "completed": len(traces),
            "traces": [asdict(t) for t in traces],
        }


__all__ = ["WorkflowDebugTrace", "WorkflowDebugger"]
