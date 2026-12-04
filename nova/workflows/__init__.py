"""nova.workflows - Workflow management for Glass Nova."""
# Import core dataclasses from the core module
from nova.workflows.core import Workflow, WorkflowStep

# Import other components from the original module using importlib to avoid circular imports
import importlib
_nova_workflows = importlib.import_module("nova_workflows")

__all__ = [
    "Workflow",
    "WorkflowStep",
    "WorkflowRecorder",
    "WorkflowStore",
    "WorkflowPlayer",
    "WorkflowTemplate",
    "WorkflowDebugTrace",
    "ALLOWLISTED_WORKFLOW_ACTIONS",
    "instantiate_template",
    "list_workflow_templates",
    "WorkflowDebugger",
    "_request_step_approval_from_ui",
    "set_emit_callback",
]

# Re-export all public names from nova_workflows
for _name in (
    "WorkflowRecorder", "WorkflowStore", "WorkflowPlayer",
    "WorkflowTemplate", "WorkflowDebugTrace",
    "ALLOWLISTED_WORKFLOW_ACTIONS", "instantiate_template", "list_workflow_templates",
    "WorkflowDebugger",
):
    globals()[_name] = getattr(_nova_workflows, _name)

from .ipc import _request_step_approval_from_ui, set_emit_callback