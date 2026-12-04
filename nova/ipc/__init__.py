"""nova.ipc - Inter-process communication protocol for Glass Nova.

The backend (pc_assistant.py) and UI (ui.py) communicate via line-delimited JSON
prefixed with @@NOVA@@ over stdin/stdout.
"""
from .protocol import emit, MARK, _EMIT_LOCK

__all__ = ["emit", "MARK", "_EMIT_LOCK"]