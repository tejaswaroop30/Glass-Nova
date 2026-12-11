"""nova.workflows.core - Core workflow data structures for Glass Nova.

Authoritative definitions of Workflow and WorkflowStep dataclasses.
All other modules should import from here.
"""
from __future__ import annotations

from dataclasses import dataclass, asdict
from typing import Any
from datetime import datetime


def _parse_timestamp(value: Any) -> float:
    """Parse a timestamp value to Unix timestamp (float).

    Accepts:
    - float/int: Unix timestamp (returned as-is)
    - str: ISO 8601 timestamp string (e.g., "2026-11-27T00:00:00")
    - str: Unix timestamp string (e.g., "1234567890")
    - None/empty: returns 0.0 (epoch)

    Invalid timestamp strings return 0.0 (epoch) instead of silently
    using current time, to preserve serialization compatibility and
    avoid silent timestamp corruption.

    Returns:
        Unix timestamp as float
    """
    if value is None or value == "":
        return 0.0
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        # Try parsing as ISO 8601 timestamp
        try:
            return datetime.fromisoformat(value.replace('Z', '+00:00')).timestamp()
        except ValueError:
            # If parsing fails, try parsing as Unix timestamp string
            try:
                return float(value)
            except ValueError:
                pass
    # Invalid or unrecognized format: return epoch (0.0) instead of current time
    return 0.0


@dataclass
class WorkflowStep:
    """A single semantic action in a workflow.

    Attributes:
        action: The Nova action name (e.g., "open_app", "volume_control").
        arguments: Dictionary of action arguments (validated against ACTION_SCHEMAS).
        description: Human-readable description of what this step does.
        created_at: Unix timestamp when the step was recorded.
    """
    action: str
    arguments: dict[str, Any]
    description: str
    created_at: float

    def __post_init__(self):
        # Ensure consistent types
        self.action = str(self.action or "").strip()
        self.arguments = dict(self.arguments) if self.arguments else {}
        self.description = str(self.description or "").strip()
        self.created_at = _parse_timestamp(self.created_at)

    def to_dict(self) -> dict[str, Any]:
        """Convert to a JSON-serializable dictionary."""
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "WorkflowStep":
        """Create a WorkflowStep from a dictionary."""
        return cls(
            action=str(data.get("action", "")).strip(),
            arguments=dict(data.get("arguments") or {}),
            description=str(data.get("description", "")).strip(),
            created_at=_parse_timestamp(data.get("created_at", 0.0)),
        )


@dataclass
class Workflow:
    """A complete recorded semantic workflow.

    Attributes:
        workflow_id: Unique identifier (UUID4 string).
        name: Human-readable workflow name.
        created_at: Unix timestamp when the workflow was saved.
        steps: List of WorkflowStep objects in execution order.
        version: Schema version for forward compatibility (default: 1).
    """
    workflow_id: str
    name: str
    created_at: float
    steps: list["WorkflowStep"]
    version: int = 1

    def __post_init__(self):
        # Ensure consistent types
        self.workflow_id = str(self.workflow_id or "").strip()
        self.name = str(self.name or "").strip()
        self.created_at = _parse_timestamp(self.created_at)
        self.steps = list(self.steps) if self.steps else []
        self.version = int(self.version or 1)

    def to_dict(self) -> dict[str, Any]:
        """Convert to a JSON-serializable dictionary for storage."""
        return {
            "version": self.version,
            "workflow_id": self.workflow_id,
            "name": self.name,
            "created_at": self.created_at,
            "steps": [step.to_dict() for step in self.steps],
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Workflow":
        """Create a Workflow from a dictionary (loaded from JSON)."""
        steps = [WorkflowStep.from_dict(item) for item in data.get("steps", [])]
        return cls(
            workflow_id=str(data.get("workflow_id", "")).strip(),
            name=str(data.get("name", "")).strip(),
            created_at=_parse_timestamp(data.get("created_at", 0.0)),
            steps=steps,
            version=int(data.get("version", 1)),
        )

    @property
    def step_count(self) -> int:
        """Return the number of steps in this workflow."""
        return len(self.steps)

    def __repr__(self) -> str:
        return f"Workflow(id={self.workflow_id[:8]}, name={self.name!r}, steps={len(self.steps)})"


__all__ = ["WorkflowStep", "Workflow"]