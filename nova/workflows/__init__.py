"""nova.workflows - Modular workflow management for Glass Nova."""
from __future__ import annotations

from .core import Workflow, WorkflowStep
from .debugger import WorkflowDebugTrace, WorkflowDebugger
from .ipc import _request_step_approval_from_ui, set_emit_callback
from .player import WorkflowPlayer
from .recorder import WorkflowRecorder
from .security import (
    ALLOWLISTED_WORKFLOW_ACTIONS,
    FORBIDDEN_SECRET_KEYS,
    _SECRET_VALUE_PATTERNS,
    _SECRET_VALUE_REGEXES,
    _contains_sensitive_data,
)
from .store import WorkflowStore
from .templates import (
    ACTION_PERMISSION_MAP,
    WORKFLOW_TEMPLATES,
    WorkflowTemplate,
    instantiate_template,
    list_workflow_templates,
)

__all__ = [
    "Workflow",
    "WorkflowStep",
    "ALLOWLISTED_WORKFLOW_ACTIONS",
    "FORBIDDEN_SECRET_KEYS",
    "_SECRET_VALUE_PATTERNS",
    "_SECRET_VALUE_REGEXES",
    "_contains_sensitive_data",
    "WorkflowRecorder",
    "WorkflowStore",
    "WorkflowPlayer",
    "ACTION_PERMISSION_MAP",
    "WorkflowTemplate",
    "WORKFLOW_TEMPLATES",
    "list_workflow_templates",
    "instantiate_template",
    "WorkflowDebugTrace",
    "WorkflowDebugger",
    "_request_step_approval_from_ui",
    "set_emit_callback",
]
