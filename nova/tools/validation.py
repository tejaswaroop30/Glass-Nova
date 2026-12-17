"""nova.tools.validation - Action validation against strict allow-listed schemas.

Provides validate_proposed_action() for validating tool calls against ACTION_SCHEMAS.
"""
from __future__ import annotations

from typing import Any, Optional
import re


# Strict allow-listed schema for planner / broker actions
ACTION_SCHEMAS: dict[str, dict[str, Any]] = {
    "open_app": {"required": ["app"], "optional": ["new_window"], "permission": None},
    "open_file": {"required": [], "optional": ["path", "app"], "permission": None},
    "open_url": {"required": ["url"], "optional": [], "permission": None},
    "search_web": {"required": ["query"], "optional": [], "permission": None},
    "play_youtube": {"required": [], "optional": ["query", "action", "index"], "permission": None},
    "open_folder": {"required": ["path"], "optional": [], "permission": None},
    "system_status": {"required": [], "optional": [], "permission": None},
    "volume_control": {"required": ["action"], "optional": ["value", "amount", "steps"], "permission": None},
    "brightness_control": {"required": ["action"], "optional": ["value", "amount", "steps"], "permission": None},
    "window_control": {"required": ["action"], "optional": ["target"], "permission": "mouse_keyboard"},
    "app_control": {"required": ["action", "app"], "optional": ["force"], "permission": "mouse_keyboard"},
    "take_screenshot": {"required": [], "optional": ["path"], "permission": "screen_view"},
    "write_in_notepad": {"required": ["text"], "optional": ["open_if_closed", "new_tab"], "permission": "mouse_keyboard"},
    "click_ui_element": {"required": ["label"], "optional": ["button", "clicks"], "permission": "mouse_keyboard"},
    "skip_youtube_ad": {"required": [], "optional": [], "permission": "mouse_keyboard"},
    "close_browser_tab": {"required": [], "optional": ["target"], "permission": "mouse_keyboard"},
    "control_youtube_video": {"required": ["action"], "optional": ["timestamp", "seconds"], "permission": "mouse_keyboard"},
    "type_text_into_ui": {"required": ["text"], "optional": ["press_enter"], "permission": "mouse_keyboard"},
    "press_keyboard_hotkey": {"required": ["keys"], "optional": [], "permission": "mouse_keyboard"},
    "scroll_desktop": {"required": ["direction"], "optional": ["amount"], "permission": "mouse_keyboard"},
    "create_folder": {"required": ["path"], "optional": [], "permission": "file_modify"},
    "list_folder": {"required": [], "optional": ["path"], "permission": None},
    "rename_file": {"required": ["path", "new_name"], "optional": [], "permission": "file_modify"},
    "copy_file": {"required": ["source", "destination"], "optional": [], "permission": "file_modify"},
    "move_file": {"required": ["source", "destination"], "optional": [], "permission": "file_modify"},
    "delete_file": {"required": ["path"], "optional": ["confirm"], "permission": "file_delete"},
    "calculator_operation": {"required": ["expression"], "optional": [], "permission": None},
    "write_text_file": {"required": ["filename", "text"], "optional": [], "permission": "file_modify"},
    "read_text_file": {"required": ["filename"], "optional": [], "permission": "document_access"},
    "look_at_screen": {"required": [], "optional": ["query"], "permission": "screen_view"},
    "inspect_document": {"required": [], "optional": ["path", "query", "write_to_notepad"], "permission": "document_access"},
    "inspect_video": {"required": [], "optional": ["query"], "permission": "media_access"},
    "mic_sensitivity_control": {"required": ["action"], "optional": ["value", "amount"], "permission": None},
    "press_key": {"required": ["key"], "optional": [], "permission": "mouse_keyboard"},
    "hotkey": {"required": ["keys"], "optional": [], "permission": "mouse_keyboard"},
    "type_text": {"required": ["text"], "optional": [], "permission": "mouse_keyboard"},
    "click_mouse": {"required": [], "optional": ["x", "y", "button", "clicks"], "permission": "mouse_keyboard"},
    "mouse_control": {"required": ["action"], "optional": ["x", "y", "dx", "dy", "button", "clicks", "amount"], "permission": "mouse_keyboard"},
    "clipboard_control": {"required": ["action"], "optional": ["text"], "permission": "mouse_keyboard"},
    "memory_control": {"required": ["action"], "optional": ["key", "value", "confirm"], "permission": None},
    "task_control": {"required": ["action"], "optional": ["title", "details", "task_id", "status", "due_at", "confirm"], "permission": None},
    "nova_control": {"required": ["action"], "optional": [], "permission": None},
    "hand_gesture_control": {"required": ["action"], "optional": ["show_preview"], "permission": "mouse_keyboard"},
    "manage_permission": {"required": ["action"], "optional": ["category", "scope"], "permission": None},
    "walkthrough_control": {"required": ["action"], "optional": ["goal"], "permission": None},
    "workflow_control": {"required": ["action"], "optional": ["name", "workflow_id"], "permission": None},
    "show_companion": {"required": [], "optional": [], "permission": None},
    "hide_companion": {"required": [], "optional": [], "permission": None},
    "point_at_screen": {"required": [], "optional": ["question"], "permission": "screen_view"},
    "inspect_screen": {"required": [], "optional": ["query"], "permission": "screen_view"},
    "workflow_record_start": {"required": [], "optional": [], "permission": None},
    "workflow_record_stop": {"required": [], "optional": ["name"], "permission": None},
    "walkthrough_start": {"required": [], "optional": ["goal"], "permission": None},
    "walkthrough_next": {"required": [], "optional": [], "permission": None},
    "walkthrough_back": {"required": [], "optional": [], "permission": None},
    "walkthrough_stop": {"required": [], "optional": [], "permission": None},
    "cancel_operation": {"required": [], "optional": [], "permission": None},
    "offline_capabilities": {"required": [], "optional": [], "permission": None},
    "local_knowledge_control": {"required": ["action"], "optional": ["path", "query"], "permission": None},
    "search_local_files": {"required": ["query"], "optional": ["folder", "max_results"], "permission": None},
    "run_safe_python": {"required": ["code"], "optional": ["timeout_seconds"], "permission": None},
    "skycore_control": {"required": ["action"], "optional": ["goal"], "permission": None},
}

DANGEROUS_PATTERNS = (
    "cmd.exe", "powershell", "pwsh", "wscript", "cscript", "mshta",
    "rundll32", "regsvr32", "certutil", "bitsadmin", "schtasks",
    "reg.exe", "regedit", "bcdedit", "diskpart", "icacls", "takeown",
    "format ", "del /", "erase /", "rmdir /s", "rd /s", "rm -rf",
    "remove-item", "shutdown /", "restart-computer", "taskkill /f /im explorer",
    "net user", "cipher /w",
)

_DANGEROUS_REGEXES = (
    re.compile(r"\b(?:cmd|powershell|pwsh|wscript|cscript|mshta|rundll32|regsvr32|certutil|bitsadmin|schtasks|bcdedit|diskpart|regedit)\b", re.I),
    re.compile(r"\b(?:rm\s+-rf|del\s+/[a-z]|rmdir\s+/s|rd\s+/s|format\s+[a-z]:|shutdown\s+/[srt]|taskkill\s+/f)", re.I),
)

_SHELL_META_RE = re.compile(r"(?:&&|\|\||[;|`<>]|\$\()")


def validate_proposed_action(action: dict[str, Any], allowed_schemas: Optional[dict[str, dict[str, Any]]] = None) -> tuple[bool, str]:
    """Validate a proposed action dictionary against the strict allow-list and argument schema.

    Args:
        action: Dictionary with 'action' (str) and 'arguments' (dict) keys
        allowed_schemas: Optional custom schema dict; defaults to ACTION_SCHEMAS

    Returns:
        Tuple of (is_valid: bool, message: str)
    """
    if not isinstance(action, dict):
        return False, "Proposed action must be a dictionary."
    name = str(action.get("action") or "").strip()
    if not name:
        return False, "Action name is missing."
    schemas = allowed_schemas if allowed_schemas is not None else ACTION_SCHEMAS
    if name not in schemas:
        return False, f"Action '{name}' is not in the allow-listed schema."
    args = action.get("arguments", {})
    if not isinstance(args, dict):
        return False, "Action arguments must be an object."
    schema = schemas[name]
    for req in schema.get("required", []):
        if req not in args or args[req] is None or (isinstance(args[req], str) and not args[req].strip()):
            return False, f"Missing required argument '{req}' for action '{name}'."
    allowed_keys = set(schema.get("required", [])) | set(schema.get("optional", []))
    unknown_keys = set(args.keys()) - allowed_keys
    if unknown_keys:
        return False, f"Unknown arguments {sorted(unknown_keys)} for action '{name}'."

    # Structural per-action argument checks (beyond simple substring matching)
    if name == "open_url":
        raw_url = str(args.get("url") or "").strip()
        m_scheme = re.match(r"^([a-zA-Z][a-zA-Z0-9+.-]*):", raw_url)
        if m_scheme and m_scheme.group(1).lower() not in ("http", "https"):
            return False, f"Rejected unsupported URL scheme '{m_scheme.group(1)}:' in action 'open_url'."
    if name in ("open_app", "app_control", "open_folder"):
        for field in ("app", "path"):
            val = str(args.get(field) or "")
            if val and _SHELL_META_RE.search(val):
                return False, f"Rejected shell metacharacters in '{field}' for action '{name}'."
    if name in ("volume_control", "brightness_control") and "value" in args and args["value"] is not None:
        try:
            v = int(args["value"])
            if v < 0 or v > 100:
                return False, f"Argument 'value' for '{name}' must be between 0 and 100."
        except (TypeError, ValueError):
            return False, f"Argument 'value' for '{name}' must be an integer."

    serialized = " ".join(str(v) for v in args.values()).lower()
    for pat in DANGEROUS_PATTERNS:
        if pat in serialized:
            return False, f"Rejected dangerous argument pattern '{pat}' in action '{name}'."
    for rx in _DANGEROUS_REGEXES:
        m = rx.search(serialized)
        if m:
            return False, f"Rejected dangerous command pattern '{m.group(0)}' in action '{name}'."
    return True, "Valid"