"""Built-in multi-step workflow templates and action permission mapping."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Optional
import time
import uuid

from nova_action_router import ACTION_SCHEMAS, validate_proposed_action

from .core import Workflow, WorkflowStep
from .security import ALLOWLISTED_WORKFLOW_ACTIONS, _contains_sensitive_data

# Derived directly from authoritative nova_action_router.ACTION_SCHEMAS (single source of truth)
ACTION_PERMISSION_MAP: dict[str, Optional[str]] = {
    act: ACTION_SCHEMAS.get(act, {}).get("permission")
    for act in sorted(ALLOWLISTED_WORKFLOW_ACTIONS)
}


@dataclass(frozen=True)
class WorkflowTemplate:
    template_id: str
    name: str
    category: str
    summary: str
    steps: tuple[dict[str, Any], ...]


WORKFLOW_TEMPLATES: tuple[WorkflowTemplate, ...] = (
    WorkflowTemplate(
        template_id="morning_workspace",
        name="Morning Workspace Setup",
        category="Productivity",
        summary="Check PC health, set comfortable volume, open Notepad for daily priorities, and launch your workspace.",
        steps=(
            {"action": "system_status", "arguments": {}, "description": "Check CPU, RAM, battery, and disk health"},
            {"action": "volume_control", "arguments": {"action": "set", "value": 40}, "description": "Set system volume to 40%"},
            {"action": "open_app", "arguments": {"app": "notepad"}, "description": "Open Notepad for daily tasks"},
            {"action": "open_url", "arguments": {"url": "https://calendar.google.com"}, "description": "Open calendar in browser"},
        ),
    ),
    WorkflowTemplate(
        template_id="focus_quiet_mode",
        name="Deep Focus & Quiet Mode",
        category="Focus",
        summary="Lower audio distractions, tune display brightness, calibrate microphone sensitivity, and report system status.",
        steps=(
            {"action": "volume_control", "arguments": {"action": "mute"}, "description": "Mute system audio for focus"},
            {"action": "brightness_control", "arguments": {"action": "set", "value": 65}, "description": "Set screen brightness to comfortable 65%"},
            {"action": "mic_sensitivity_control", "arguments": {"action": "auto_nearest"}, "description": "Enable AUTO NEAREST mic noise gate"},
            {"action": "system_status", "arguments": {}, "description": "Confirm clean background system load"},
        ),
    ),
    WorkflowTemplate(
        template_id="study_lecture_capture",
        name="Study & Lecture Capture",
        category="Study",
        summary="Capture the current slide or lecture window, inspect visible content, and open Notepad for structured notes.",
        steps=(
            {"action": "take_screenshot", "arguments": {}, "description": "Capture current lecture slide screenshot"},
            {"action": "look_at_screen", "arguments": {"query": "Summarize the key points visible on this slide."}, "description": "Analyze visible lecture content"},
            {"action": "open_app", "arguments": {"app": "notepad"}, "description": "Open Notepad for study notes"},
        ),
    ),
    WorkflowTemplate(
        template_id="system_health_check",
        name="System Health Snapshot",
        category="Diagnostics",
        summary="Run a quick local diagnostic: check system metrics, list recent Downloads, and capture a status screenshot.",
        steps=(
            {"action": "system_status", "arguments": {}, "description": "Inspect CPU, memory, and battery status"},
            {"action": "list_folder", "arguments": {"path": "Downloads"}, "description": "List files in Downloads folder"},
            {"action": "take_screenshot", "arguments": {}, "description": "Save a visual desktop snapshot"},
        ),
    ),
    WorkflowTemplate(
        template_id="quick_web_research",
        name="Quick Web Research Brief",
        category="Research",
        summary="Search the web for a topic and open Notepad ready to collect notes.",
        steps=(
            {"action": "search_web", "arguments": {"query": "Python PySide6 latest release notes"}, "description": "Search the web for your research topic"},
            {"action": "open_app", "arguments": {"app": "notepad"}, "description": "Open Notepad to draft research notes"},
        ),
    ),
    WorkflowTemplate(
        template_id="media_break_youtube",
        name="Media Break & Lo-Fi Setup",
        category="Media",
        summary="Set listening volume and launch ambient music on YouTube.",
        steps=(
            {"action": "volume_control", "arguments": {"action": "set", "value": 50}, "description": "Set comfortable listening volume (50%)"},
            {"action": "play_youtube", "arguments": {"query": "lofi hip hop radio beats to relax study to"}, "description": "Play ambient study music on YouTube"},
        ),
    ),
)


def list_workflow_templates() -> list[dict[str, Any]]:
    """Return serializable metadata and steps for all built-in curated workflow templates."""
    out: list[dict[str, Any]] = []
    for tpl in WORKFLOW_TEMPLATES:
        perms = sorted({
            p for s in tpl.steps
            for p in (ACTION_PERMISSION_MAP.get(s["action"]),)
            if p
        })
        out.append({
            "template_id": tpl.template_id,
            "name": tpl.name,
            "category": tpl.category,
            "summary": tpl.summary,
            "required_permissions": perms,
            "steps": [dict(s) for s in tpl.steps],
        })
    return out


def instantiate_template(template_id: str, custom_name: Optional[str] = None) -> Workflow:
    """Create a validated Workflow instance from a built-in template ID."""
    tid = str(template_id or "").strip()
    match = next((t for t in WORKFLOW_TEMPLATES if t.template_id == tid), None)
    if match is None:
        raise ValueError(f"Unknown workflow template '{tid}'.")

    if custom_name and _contains_sensitive_data({}, str(custom_name)):
        raise ValueError("Custom workflow name appears to contain sensitive data and was rejected.")

    now = time.time()
    steps: list[WorkflowStep] = []
    for raw in match.steps:
        act = str(raw.get("action", "")).strip()
        args = dict(raw.get("arguments") or {})
        desc = str(raw.get("description") or act)
        if act not in ALLOWLISTED_WORKFLOW_ACTIONS:
            raise ValueError(f"Template '{tid}' contains disallowed action '{act}'.")
        if _contains_sensitive_data(args, desc):
            raise ValueError(f"Template '{tid}' step '{act}' contains sensitive data.")
        ok_schema, reason = validate_proposed_action({"action": act, "arguments": args})
        if not ok_schema:
            raise ValueError(f"Template '{tid}' step '{act}' failed schema validation: {reason}")
        steps.append(WorkflowStep(action=act, arguments=args, description=desc, created_at=now))

    final_name = (custom_name or match.name).strip()[:100] or match.name
    return Workflow(
        workflow_id=str(uuid.uuid4()),
        name=final_name,
        created_at=now,
        steps=steps,
        version=1,
    )


__all__ = [
    "ACTION_PERMISSION_MAP",
    "WorkflowTemplate",
    "WORKFLOW_TEMPLATES",
    "list_workflow_templates",
    "instantiate_template",
]
