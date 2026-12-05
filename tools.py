"""Backward-compatible facade re-exporting modular Windows tools from `nova.tools`, `tools_state`, and `tools_files`."""
from __future__ import annotations

import ctypes
from datetime import datetime
import json
import math
import os
from pathlib import Path
import re
import subprocess
import threading
import time
import uuid
import webbrowser

from permissions import permissions

# Modularized state, memory, task, file, calculator, and clipboard tools
from tools_state import (
    WORKSPACE, _STATE_DIR, _STATE_FILE, _STATE_LOCK,
    _check_perm, _empty_assistant_state, _err, _load_assistant_state,
    _local_now, _normalize_due_at, _ok, _save_assistant_state, _unverified,
    memory_control, task_control,
)
from tools_files import (
    _clipboard_empty, _clipboard_get_text, _clipboard_set_text, _is_protected_path, _resolve_path,
    calculator_operation, clipboard_control, copy_file, create_folder,
    delete_file, list_folder as _list_folder_base, move_file,
    read_text_file, rename_file, write_text_file,
)

# Modularized nova.tools submodules
from nova.tools.win32_helpers import (
    WM_CLOSE,
    _FILE_EXPLORER_NAMES,
    _PROTECTED_PROCESSES,
    _SHELL_WINDOW_CLASSES,
    _ensure_explorer_shell_running,
    _get_window_class,
    _snapshot_visible_windows,
    _wait_for_app_or_file_window,
)
from nova.tools.app_launcher import (
    _BLOCKED_OPEN_EXTS,
    _SAFE_OPEN_EXTS,
    _find_user_file,
    _find_wps_executable,
    _get_open_explorer_folders,
    _last_opened_folder,
    _last_referenced_file,
    _resolve_app_executable,
    list_folder,
    open_app,
    open_file,
    open_folder,
)
from nova.tools.window_control import (
    _close_file_explorer_windows,
    _close_windows_by_title,
    _count_matching_windows,
    _find_matching_app_pids,
    app_control,
    window_control,
)
from nova.tools.web_control import (
    _last_youtube_query,
    _verify_browser_url_open,
    open_url,
    play_youtube,
    search_web,
)
from nova.tools.system_control import (
    _windows_brightness_get,
    _windows_brightness_set,
    brightness_control,
    system_status,
    take_screenshot,
    volume_control,
)
from nova.tools.input_control import (
    _last_mouse_move_ts,
    click_mouse,
    hotkey,
    mouse_control,
    press_key,
    type_text,
)
