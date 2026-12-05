"""nova.tools - Tool dispatch, validation, schemas, and modular Windows tools for Glass Nova."""
from __future__ import annotations

from .app_launcher import list_folder, open_app, open_file, open_folder
from .input_control import click_mouse, hotkey, mouse_control, press_key, type_text
from .schemas import SYSTEM, TOOL_DEFS, schema
from .system_control import brightness_control, system_status, take_screenshot, volume_control
from .validation import ACTION_SCHEMAS, validate_proposed_action
from .web_control import open_url, play_youtube, search_web
from .win32_helpers import (
    WM_CLOSE,
    _FILE_EXPLORER_NAMES,
    _PROTECTED_PROCESSES,
    _SHELL_WINDOW_CLASSES,
    _ensure_explorer_shell_running,
    _get_window_class,
    _snapshot_visible_windows,
    _wait_for_app_or_file_window,
)
from .window_control import app_control, window_control

__all__ = [
    "validate_proposed_action",
    "ACTION_SCHEMAS",
    "SYSTEM",
    "TOOL_DEFS",
    "schema",
    "list_folder",
    "open_file",
    "open_app",
    "open_folder",
    "window_control",
    "app_control",
    "type_text",
    "press_key",
    "hotkey",
    "click_mouse",
    "mouse_control",
    "volume_control",
    "brightness_control",
    "system_status",
    "take_screenshot",
    "open_url",
    "search_web",
    "play_youtube",
    "WM_CLOSE",
    "_FILE_EXPLORER_NAMES",
    "_PROTECTED_PROCESSES",
    "_SHELL_WINDOW_CLASSES",
    "_ensure_explorer_shell_running",
    "_get_window_class",
    "_snapshot_visible_windows",
    "_wait_for_app_or_file_window",
]
