"""nova.workflows.recorder - Semantic workflow recorder with allow-list and secret filtering."""
from __future__ import annotations

import threading
import time
import uuid
from typing import Any, Optional

from .core import Workflow, WorkflowStep
from .security import ALLOWLISTED_WORKFLOW_ACTIONS, _contains_sensitive_data


class WorkflowRecorder:
    def __init__(self, allowed_actions: Optional[set[str] | frozenset[str]] = None):
        self._lock = threading.RLock()
        self._active = False
        self._steps: list[WorkflowStep] = []
        self._allowed = ALLOWLISTED_WORKFLOW_ACTIONS if allowed_actions is None else allowed_actions

    @property
    def is_recording(self) -> bool:
        with self._lock:
            return self._active

    @property
    def steps(self) -> list[WorkflowStep]:
        with self._lock:
            return list(self._steps)

    def start(self) -> None:
        with self._lock:
            if self._active:
                raise RuntimeError("A workflow is already being recorded.")
            self._steps = []
            self._active = True

    def record(self, action: str, arguments: dict[str, Any], description: str) -> None:
        with self._lock:
            if not self._active:
                raise RuntimeError("Start recording before adding steps.")
            if not action or not isinstance(arguments, dict):
                raise ValueError("Invalid workflow step.")
            # Block raw keystroke/clipboard/arbitrary execution actions
            if action in (
                "press_key",
                "hotkey",
                "press_keyboard_hotkey",
                "type_text",
                "type_text_into_ui",
                "clipboard_control",
                "click_mouse",
                "mouse_control",
            ):
                raise ValueError(f"Raw input or clipboard action '{action}' cannot be recorded in semantic workflows.")
            if self._allowed is not None and action not in self._allowed:
                raise ValueError(f"Action '{action}' is not in the workflow allow-list.")
            # Block likely secret-bearing fields or values.
            if _contains_sensitive_data(arguments, description):
                raise ValueError("This step appears to contain sensitive data and was not recorded.")
            self._steps.append(WorkflowStep(action, dict(arguments), description, time.time()))

    def stop(self, name: str) -> Workflow:
        with self._lock:
            if not self._active:
                raise RuntimeError("No workflow is being recorded.")
            clean_name = (name or "Untitled workflow").strip()[:100] or "Untitled workflow"
            if _contains_sensitive_data({}, clean_name):
                raise ValueError("Workflow name appears to contain sensitive data and was rejected.")
            self._active = False
            return Workflow(str(uuid.uuid4()), clean_name, time.time(), list(self._steps))

    def cancel(self) -> None:
        with self._lock:
            self._active = False
            self._steps = []


__all__ = ["WorkflowRecorder"]
