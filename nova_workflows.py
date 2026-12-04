"""User-approved workflow recording and replay for Nova.

Backward-compatible facade re-exporting modular workflow components from
`nova.workflows`. Records semantic, allow-listed action descriptions, never raw
keystrokes, passwords, clipboard contents, or arbitrary Python. Replay asks
approval before every step and can be cancelled between steps.
"""
from __future__ import annotations

from nova.workflows.core import Workflow, WorkflowStep
from nova.workflows.debugger import WorkflowDebugTrace, WorkflowDebugger
from nova.workflows.player import WorkflowPlayer
from nova.workflows.recorder import WorkflowRecorder
from nova.workflows.security import (
    ALLOWLISTED_WORKFLOW_ACTIONS,
    FORBIDDEN_SECRET_KEYS,
    _SECRET_VALUE_PATTERNS,
    _SECRET_VALUE_REGEXES,
    _contains_sensitive_data,
)
from nova.workflows.store import WorkflowStore
from nova.workflows.templates import (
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
]
