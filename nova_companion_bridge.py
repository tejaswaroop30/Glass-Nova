"""Bridge for Nova's existing floating companion and wake-word listener.

The current UI already owns the companion widget and WakeWordListener. Pass
callbacks from ui.py rather than creating a second orb or microphone listener.
"""
from __future__ import annotations
from typing import Callable, Optional


class CompanionBridge:
    def __init__(
        self,
        show_companion: Callable[[], None],
        hide_companion: Callable[[], None],
        bring_main_window_forward: Callable[[], None],
        is_visible: Optional[Callable[[], bool]] = None,
    ):
        self._show = show_companion
        self._hide = hide_companion
        self._bring_forward = bring_main_window_forward
        self._is_visible_cb = is_visible
        self.visible = bool(is_visible()) if callable(is_visible) else False

    def show(self) -> None:
        self._show()
        self.visible = True

    def hide(self) -> None:
        self._hide()
        self.visible = False

    def toggle(self) -> None:
        cur = bool(self._is_visible_cb()) if callable(self._is_visible_cb) else self.visible
        self.hide() if cur else self.show()

    def on_wake_word(self) -> None:
        """Connect to the existing WakeWordListener(on_detected=...).
        Marshals GUI callbacks onto the Qt main thread when invoked from a worker/audio thread."""
        def _run():
            self.show()
            self._bring_forward()

        try:
            from PySide6.QtCore import QCoreApplication, QThread, QTimer
            app = QCoreApplication.instance()
            if app is not None and QThread.currentThread() != app.thread():
                QTimer.singleShot(0, app, _run)
                return
        except Exception:
            pass
        _run()

    def attach_wake_listener(self, listener) -> None:
        """Attach callbacks to an already-created WakeWordListener."""
        listener.on_detected = self.on_wake_word
