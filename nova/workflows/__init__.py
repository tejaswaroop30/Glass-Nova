"""nova.workflows - Modular workflow management for Glass Nova."""
from __future__ import annotations

import importlib
import sys
from typing import Any

from .core import Workflow, WorkflowStep
from .ipc import _request_step_approval_from_ui, set_emit_callback
from .recorder import WorkflowRecorder
from .security import (
    ALLOWLISTED_WORKFLOW_ACTIONS,
    FORBIDDEN_SECRET_KEYS,
    _SECRET_VALUE_PATTERNS,
    _SECRET_VALUE_REGEXES,
    _contains_sensitive_data,
)
from .store import WorkflowStore

# Lazy-load legacy exports from nova_workflows to maintain backward compatibility
# These are loaded on first access to avoid circular imports
_LAZY_LEGACY_EXPORTS = frozenset({
    "WorkflowPlayer",
    "WorkflowTemplate",
    "WORKFLOW_TEMPLATES",
    "ACTION_PERMISSION_MAP",
    "WorkflowDebugTrace",
    "WorkflowDebugger",
    "instantiate_template",
    "list_workflow_templates",
})

# Cache for the nova_workflows module and its exports
_nova_workflows_module: object = None
_lazy_export_cache: dict[str, Any] = {}


def _get_nova_workflows_module():
    """Get or create the nova_workflows module, ensuring singleton behavior."""
    global _nova_workflows_module
    if _nova_workflows_module is None:
        # Try to get existing module from sys.modules first
        _nova_workflows_module = sys.modules.get("nova_workflows")
        if _nova_workflows_module is None:
            _nova_workflows_module = importlib.import_module("nova_workflows")
    return _nova_workflows_module


def __getattr__(name: str):
    if name in _LAZY_LEGACY_EXPORTS:
        if name not in _lazy_export_cache:
            mod = _get_nova_workflows_module()
            val = getattr(mod, name)
            _lazy_export_cache[name] = val
        return _lazy_export_cache[name]
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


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
    "WorkflowTemplate",
    "WorkflowDebugTrace",
    "WorkflowDebugger",
    "instantiate_template",
    "list_workflow_templates",
    "_request_step_approval_from_ui",
    "set_emit_callback",
]