"""Explicit screen-region selection and analysis for Nova (PySide6).

The screen is captured only after the supplied permission callback returns True.
The analyzer receives the selected JPEG bytes and region rectangle. This module
does not click or type; pointing is guidance only.
"""
from __future__ import annotations

from typing import Callable, Optional
import threading
from PySide6.QtCore import Qt, QObject, QRect, QPoint, QTimer, Signal
from PySide6.QtGui import QPainter, QColor, QPen, QGuiApplication
from PySide6.QtWidgets import QWidget, QRubberBand, QApplication


class RegionSelector(QWidget):
    region_selected = Signal(QRect)
    cancelled = Signal()

    def __init__(self):
        super().__init__(None)
        self.setWindowFlags(Qt.WindowStaysOnTopHint | Qt.FramelessWindowHint | Qt.Tool)
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.setCursor(Qt.CrossCursor)
        self._origin: Optional[QPoint] = None
        self._resolved: bool = False
        self._band = QRubberBand(QRubberBand.Rectangle, self)
        screens = QApplication.screens()
        if screens:
            geometry = screens[0].geometry()
            for screen in screens[1:]:
                geometry = geometry.united(screen.geometry())
            self.setGeometry(geometry)
        else:
            self.setGeometry(QRect(0, 0, 1920, 1080))

    def paintEvent(self, _event):
        painter = QPainter(self)
        painter.fillRect(self.rect(), QColor(0, 10, 25, 105))
        painter.setPen(QPen(QColor(90, 220, 255, 230), 1, Qt.DashLine))
        painter.drawText(24, 36, "Drag to select a screen region • Esc to cancel")

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            self._origin = event.position().toPoint()
            self._band.setGeometry(QRect(self._origin, self._origin))
            self._band.show()

    def mouseMoveEvent(self, event):
        if self._origin is not None:
            self._band.setGeometry(QRect(self._origin, event.position().toPoint()).normalized())

    def mouseReleaseEvent(self, event):
        if self._origin is None:
            return
        rect = QRect(self._origin, event.position().toPoint()).normalized()
        self._resolved = True
        self._band.hide()
        self.hide()
        self.close()
        if rect.width() > 8 and rect.height() > 8:
            logical_global = rect.translated(self.geometry().topLeft())
            screen = QGuiApplication.screenAt(logical_global.center()) or QGuiApplication.primaryScreen()
            dpr = float(screen.devicePixelRatio()) if screen is not None else 1.0
            if screen is not None and dpr != 1.0:
                sg = screen.geometry()
                phys_rect = QRect(
                    int(round(sg.x() + (logical_global.x() - sg.x()) * dpr)),
                    int(round(sg.y() + (logical_global.y() - sg.y()) * dpr)),
                    max(1, int(round(logical_global.width() * dpr))),
                    max(1, int(round(logical_global.height() * dpr))),
                )
            else:
                phys_rect = logical_global
            QTimer.singleShot(60, lambda r=phys_rect: self.region_selected.emit(r))
        else:
            self.cancelled.emit()

    def keyPressEvent(self, event):
        if event.key() == Qt.Key_Escape:
            self._resolved = True
            self._band.hide()
            self.close()
            self.cancelled.emit()

    def closeEvent(self, event):
        if not getattr(self, "_resolved", False):
            self._resolved = True
            self._band.hide()
            self.cancelled.emit()
        super().closeEvent(event)


class ScreenPointingService:
    """Adapter for existing Nova permission, capture, and vision functions."""

    def __init__(
        self,
        request_screen_permission: Callable[[str], bool],
        capture_region_jpeg: Callable[[QRect], bytes],
        analyze_region: Callable[[bytes, str, QRect], str],
    ):
        self.request_screen_permission = request_screen_permission
        self.capture_region_jpeg = capture_region_jpeg
        self.analyze_region = analyze_region
        self._pending_bridges: set = set()

    def select_and_explain(self, question: str, on_result: Callable[[str], None]) -> RegionSelector:
        if not self.request_screen_permission("Select and analyze a screen region"):
            on_result("Screen access was not approved.")
            return None

        selector = RegionSelector()

        class _ResultBridge(QObject):
            done = Signal(str)

        bridge = _ResultBridge()
        self._pending_bridges.add(bridge)

        def _deliver(ans: str, b=bridge):
            self._pending_bridges.discard(b)
            b.deleteLater()
            on_result(ans)

        bridge.done.connect(_deliver)

        def selected(rect: QRect):
            try:
                image_bytes = self.capture_region_jpeg(rect)
            except Exception as exc:
                self._pending_bridges.discard(bridge)
                bridge.deleteLater()
                on_result(f"Could not capture the selected region: {exc}")
                return

            def _worker():
                try:
                    answer = self.analyze_region(image_bytes, question, rect)
                except Exception as exc:
                    answer = f"Could not analyze the selected region: {exc}"
                bridge.done.emit(answer)

            threading.Thread(target=_worker, name="NovaScreenPointing", daemon=True).start()

        def _on_cancel(b=bridge):
            self._pending_bridges.discard(b)
            b.deleteLater()

        selector.cancelled.connect(_on_cancel)

        selector.region_selected.connect(selected)
        selector.show()
        selector.raise_()
        selector.activateWindow()
        return selector
