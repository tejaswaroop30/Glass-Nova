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
    "api_key=", "apikey=", "password=", "passwd=", "bearer ",
)
_SECRET_VALUE_REGEXES = (
    re.compile(r"\bsk-[a-z0-9_-]{16,}\b", re.I),
    re.compile(r"\bAIza[0-9A-Za-z_-]{20,}\b"),
    re.compile(r"\bgh[pou]_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b"),
)


def _value_has_secret(val: Any, _depth: int = 0) -> bool:
    if _depth > 8:
        return False
    if isinstance(val, dict):
        for k, v in val.items():
            key_low = str(k).lower().strip()
            if key_low in FORBIDDEN_SECRET_KEYS or any(
                f in key_low for f in ("password", "passwd", "token", "api_key", "secret", "cvv", "credit_card")
            ):
                return True
            if _value_has_secret(v, _depth + 1):
                return True
        return False
    if isinstance(val, (list, tuple, set)):
        return any(_value_has_secret(item, _depth + 1) for item in val)
    text = str(val)
    text_low = text.lower()
    if any(pat in text_low for pat in _SECRET_VALUE_PATTERNS):
        return True
    if any(rx.search(text) for rx in _SECRET_VALUE_REGEXES):
        return True
    return False


def _contains_sensitive_data(arguments: dict[str, Any], description: str = "") -> bool:
    if isinstance(arguments, dict) and _value_has_secret(arguments):
        return True
    if description and _value_has_secret(description):
        return True
    return False


__all__ = [
    "ALLOWLISTED_WORKFLOW_ACTIONS",
    "FORBIDDEN_SECRET_KEYS",
    "_SECRET_VALUE_PATTERNS",
    "_SECRET_VALUE_REGEXES",
    "_contains_sensitive_data",
]
