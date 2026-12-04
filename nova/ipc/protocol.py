"""nova.ipc.protocol - Core IPC protocol definitions.

Thread-safe structured event emission prefixed with @@NOVA@@ for ui.py consumption.
All events are UTF-8 JSON lines.
"""
import json
import threading
import sys

# Event marker prefix for ui.py to identify structured events
MARK = "@@NOVA@@"

# Thread-safe emission lock
_EMIT_LOCK = threading.Lock()

# Whether stdin is a TTY (affects console logging behavior)
IS_TTY = sys.stdin.isatty() if hasattr(sys.stdin, "isatty") else False


def emit(ev_type: str, **kwargs) -> None:
    """Thread-safe structured event prefixed with @@NOVA@@ for ui.py consumption.

    Args:
        ev_type: Event type identifier (e.g., "state", "model", "tool", "perm_request")
        **kwargs: Additional event payload fields
    """
    line = MARK + json.dumps({"t": ev_type, **kwargs}, ensure_ascii=False, default=str)
    with _EMIT_LOCK:
        try:
            sys.stdout.write(line + "\n")
            sys.stdout.flush()
        except Exception:
            # Silently ignore emission failures (e.g., broken pipe during shutdown)
            pass