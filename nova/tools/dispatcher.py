"""nova.tools.dispatcher - Tool registry and result normalization.

Provides:
- TOOLS: Registry of all available tool functions
- _normalize_tool_result: Verification contract enforcement
"""
from __future__ import annotations

from typing import Any, Callable, Dict, List, Optional

from permissions import permissions
from nova_action_router import (
    ApprovedActionBroker,
    validate_proposed_action,
    ACTION_SCHEMAS,
)
from nova.tools.schemas import TOOL_DEFS
from nova_local_knowledge import run_safe_python
from nova_workflows import ALLOWLISTED_WORKFLOW_ACTIONS

from tools import (
    open_app, open_file, open_url, search_web, play_youtube, open_folder, system_status,
    take_screenshot, type_text, press_key, hotkey, click_mouse,
    calculator_operation, write_text_file, read_text_file,
    volume_control, brightness_control, window_control, app_control,
    mouse_control, clipboard_control, create_folder, list_folder, rename_file, copy_file, move_file, delete_file,
    memory_control, task_control
)
from screen_agent import analyze_screen
from document_agent import analyze_document
from video_agent import analyze_video
from desktop_agent import (
    click_element,
    skip_youtube_ad,
    close_browser_tab,
    control_youtube_video,
    type_text_into_ui,
    write_in_notepad,
    press_keyboard_hotkey,
    scroll_desktop,
)
from hand_gesture import gesture_manager
from nova_local_knowledge import knowledge_store, local_knowledge_control, search_local_files
# walkthrough_control and workflow_control are defined in pc_assistant.py
# and will be added to TOOLS in pc_assistant.py
from nova.audio.sensitivity import mic_sensitivity_control


# ---- Tool Registry ---------------------------------------------------------

# Note: Functions like offline_capabilities, nova_control, point_at_screen, walkthrough_control,
# workflow_control, manage_permission, mic_sensitivity_control are defined in pc_assistant.py
# and will be added to TOOLS in pc_assistant.py after this module is imported.

TOOLS: Dict[str, Callable] = {
    "open_app": open_app,
    "open_file": open_file,
    "open_url": open_url,
    "search_web": search_web,
    "play_youtube": play_youtube,
    "open_folder": open_folder,
    "system_status": system_status,
    "volume_control": volume_control,
    "brightness_control": brightness_control,
    "window_control": window_control,
    "app_control": app_control,
    "take_screenshot": take_screenshot,
    "type_text": type_text,
    "write_in_notepad": write_in_notepad,
    "press_key": press_key,
    "hotkey": hotkey,
    "click_mouse": click_mouse,
    "mouse_control": mouse_control,
    "clipboard_control": clipboard_control,
    "create_folder": create_folder,
    "list_folder": list_folder,
    "rename_file": rename_file,
    "copy_file": copy_file,
    "move_file": move_file,
    "delete_file": delete_file,
    "calculator_operation": calculator_operation,
    "write_text_file": write_text_file,
    "read_text_file": read_text_file,
    "memory_control": memory_control,
    "task_control": task_control,
    "look_at_screen": analyze_screen,
    "inspect_document": analyze_document,
    "inspect_video": analyze_video,
    "click_ui_element": click_element,
    "skip_youtube_ad": skip_youtube_ad,
    "close_browser_tab": close_browser_tab,
    "control_youtube_video": control_youtube_video,
    "type_text_into_ui": type_text_into_ui,
    "press_keyboard_hotkey": press_keyboard_hotkey,
    "scroll_desktop": scroll_desktop,
    # "hand_gesture_control" and "mic_sensitivity_control" are added in pc_assistant.py
    "run_safe_python": run_safe_python,
    "local_knowledge_control": local_knowledge_control,
    "search_local_files": search_local_files,
}


# ---- Result Normalization --------------------------------------------------

def _normalize_tool_result(tool_name: str, raw_result) -> dict:
    """Ensure every tool response follows the strict verification contract:
    {'ok': bool, 'verified': bool, 'message': str, ...}
    Never converts a missing 'verified' field into confirmed success.
    """
    if isinstance(raw_result, dict):
        out = dict(raw_result)
        ok = bool(out.get("ok", False))
        # Do NOT auto-convert missing verification into verified=True
        verified = bool(out["verified"]) if ("verified" in out and ok) else False
        msg = str(
            out.get("message")
            or out.get("result")
            or (
                "Action completed and verified."
                if (ok and verified)
                else ("Action attempted, but outcome could not be confirmed." if ok else "Action failed.")
            )
        )
        out["ok"] = ok
        out["verified"] = verified
        out["verification_status"] = "confirmed" if (ok and verified) else ("unverified" if ok else "failed")
        out["message"] = msg
        return out

    if raw_result is None:
        return {
            "ok": False,
            "verified": False,
            "verification_status": "failed",
            "message": f"Tool '{tool_name}' returned no result.",
        }

    text = str(raw_result).strip()
    is_err = text.lower().startswith(("error:", "failed:", "could not", "permission denied"))
    return {
        "ok": not is_err,
        "verified": False,
        "verification_status": "unverified" if not is_err else "failed",
        "message": text or f"Tool '{tool_name}' completed without verification data.",
    }


__all__ = [
    "TOOLS",
    "_normalize_tool_result",
]