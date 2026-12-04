"""nova.workflows.core - Core workflow data structures (re-exported from nova_workflows).

This module re-exports the core data classes from nova_workflows for backward compatibility
and to provide a clear public API for the workflow data structures.

The actual class definitions are in nova_workflows.py to avoid circular imports.
"""
from __future__ import annotations

from nova_workflows import WorkflowStep, Workflow

__all__ = ["WorkflowStep", "Workflow"]