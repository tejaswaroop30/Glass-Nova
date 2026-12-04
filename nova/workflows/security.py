"""nova.workflows.security - Workflow action allow-list and secret-hygiene filters."""
from __future__ import annotations

import re
from typing import Any


# Strict allow-list of semantic Nova action names that may be recorded or replayed
ALLOWLISTED_WORKFLOW_ACTIONS = frozenset({
    "open_app",
    "open_file",
    "open_url",
    "search_web",
    "play_youtube",
    "open_folder",
    "system_status",
    "volume_control",
    "brightness_control",
    "window_control",
    "app_control",
    "take_screenshot",
    "write_in_notepad",
    "click_ui_element",
    "skip_youtube_ad",
    "close_browser_tab",
    "control_youtube_video",
    "scroll_desktop",
    "create_folder",
    "list_folder",
    "rename_file",
    "copy_file",
    "move_file",
    "delete_file",
    "calculator_operation",
    "write_text_file",
    "read_text_file",
    "look_at_screen",
    "inspect_document",
    "inspect_video",
    "mic_sensitivity_control",
})

FORBIDDEN_SECRET_KEYS = frozenset({
    "password", "passwd", "pwd", "token", "api_key", "apikey",
    "secret", "credit_card", "card_number", "cvv", "cvc", "pin",
    "ssn", "private_key", "bearer", "authorization", "clipboard",
})

_SECRET_VALUE_PATTERNS = (
    "api_key=", "apikey=", "password=", "passwd=", "bearer ", "aiza",
)
_SECRET_VALUE_REGEXES = (
    re.compile(r"\bsk-[a-z0-9_-]{16,}\b", re.I),
)


def _contains_sensitive_data(arguments: dict[str, Any], description: str = "") -> bool:
    for k, v in arguments.items():
        key_low = str(k).lower().strip()
        if key_low in FORBIDDEN_SECRET_KEYS or any(
            f in key_low for f in ("password", "passwd", "token", "api_key", "secret", "cvv", "credit_card")
        ):
            return True
        val_low = str(v).lower()
        if any(pat in val_low for pat in _SECRET_VALUE_PATTERNS) or any(
            rx.search(val_low) for rx in _SECRET_VALUE_REGEXES
        ):
            return True
    desc_low = (description or "").lower()
    if any(pat in desc_low for pat in _SECRET_VALUE_PATTERNS) or any(
        rx.search(desc_low) for rx in _SECRET_VALUE_REGEXES
    ):
        return True
    return False


__all__ = [
    "ALLOWLISTED_WORKFLOW_ACTIONS",
    "FORBIDDEN_SECRET_KEYS",
    "_SECRET_VALUE_PATTERNS",
    "_SECRET_VALUE_REGEXES",
    "_contains_sensitive_data",
]
