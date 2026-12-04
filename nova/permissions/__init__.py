"""nova.permissions - Permission management for Glass Nova."""
from permissions import PermissionManager, permissions, CATEGORIES, ALWAYS_PROMPT_CATEGORIES, redact_sensitive_text
from .ipc_bridge import _ipc_perm_callback, set_emit_callback, set_ipc_loop_running, _wait_for_perm_with_voice

__all__ = [
    "PermissionManager",
    "permissions",
    "CATEGORIES",
    "ALWAYS_PROMPT_CATEGORIES",
    "redact_sensitive_text",
    "_ipc_perm_callback",
    "set_emit_callback",
    "set_ipc_loop_running",
    "_wait_for_perm_with_voice",
]