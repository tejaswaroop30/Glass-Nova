"""ui_theme.py - Glass Nova stylesheet, custom glass/orb widgets, Windows backdrop, tray icon, and startup helpers."""
import math
import sys
import winreg
from pathlib import Path

from PySide6.QtCore import QEvent, QObject, QPointF, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import QBrush, QColor as C, QIcon, QPainter, QPainterPath, QPen, QPixmap
from PySide6.QtWidgets import QGraphicsDropShadowEffect, QWidget

from bot import cl, lgrad, rgrad, st

ROOT = (
    Path(getattr(sys, "_MEIPASS", Path(sys.executable).resolve().parent))
    if getattr(sys, "frozen", False)
    else Path(__file__).resolve().parent
)
APP_NAME = "Nova"
BOT_NAMES = {
    "mechanical": "Original NOVA Robot",
    "ghost": "Ghost",
    "pet": "NOVA Painter Pet",
    "cloudy": "Cloudy",
}

THEME_ORDER = ("cyan", "violet", "rose", "amber", "white", "black")
THEMES = {
    "cyan": {
        "label": "🌊 Cyan",
        "light": False,
        "text": "#f1fbff",
        "muted": "#c8e6f5",
        "brand": "#a5f1ff",
        "acc": "#38e8ff",
        "acc2": "#4d8eff",
        "acc_rgb": (56, 232, 255),
        "root_top": (14, 42, 74),
        "root_mid": (8, 26, 50),
        "root_bot": (4, 15, 32),
        "rim": (140, 230, 255, 185),
        "panel_bg": "qlineargradient(x1:0,y1:0,x2:1,y2:1,stop:0 rgba(16,44,74,220),stop:.5 rgba(10,30,54,228),stop:1 rgba(6,19,37,236))",
        "sidebar_bg": "qlineargradient(x1:0,y1:0,x2:1,y2:1,stop:0 rgba(14,48,80,224),stop:.5 rgba(9,32,58,232),stop:1 rgba(5,20,38,240))",
        "panel_border": "rgba(93,210,255,155)",
        "btn_bg": "qlineargradient(x1:0,y1:0,x2:1,y2:1,stop:0 rgba(32,84,126,195),stop:1 rgba(14,44,76,215))",
        "btn_border": "rgba(110,210,248,145)",
        "btn_hover": "rgba(42,152,212,228)",
        "primary_bg": "qlineargradient(x1:0,y1:0,x2:1,y2:1,stop:0 #26d4ff,stop:1 #4b74ff)",
        "primary_hover": "qlineargradient(x1:0,y1:0,x2:1,y2:1,stop:0 #5ce6ff,stop:1 #6d8fff)",
        "primary_txt": "#041122",
        "input_bg": "rgba(4,18,34,215)",
        "input_border": "rgba(81,190,238,155)",
        "user_bubble_bg": "#154673",
        "bot_bubble_bg": "#0c2240",
        "bubble_txt": "#eef9ff",
    },
    "violet": {
        "label": "🌌 Violet",
        "light": False,
        "text": "#f5f0ff",
        "muted": "#d4c4f5",
        "brand": "#d8b4fe",
        "acc": "#c084fc",
        "acc2": "#6366f1",
        "acc_rgb": (192, 132, 252),
        "root_top": (32, 18, 64),
        "root_mid": (20, 12, 44),
        "root_bot": (11, 6, 26),
        "rim": (196, 155, 255, 185),
        "panel_bg": "qlineargradient(x1:0,y1:0,x2:1,y2:1,stop:0 rgba(36,20,72,224),stop:.5 rgba(24,14,52,232),stop:1 rgba(14,8,34,240))",
        "sidebar_bg": "qlineargradient(x1:0,y1:0,x2:1,y2:1,stop:0 rgba(34,18,68,228),stop:.5 rgba(22,12,48,236),stop:1 rgba(12,6,30,242))",
        "panel_border": "rgba(182,135,255,155)",
        "btn_bg": "qlineargradient(x1:0,y1:0,x2:1,y2:1,stop:0 rgba(76,44,132,195),stop:1 rgba(38,22,74,215))",
        "btn_border": "rgba(192,145,255,145)",
        "btn_hover": "rgba(128,74,212,225)",
        "primary_bg": "qlineargradient(x1:0,y1:0,x2:1,y2:1,stop:0 #c084fc,stop:1 #6366f1)",
        "primary_hover": "qlineargradient(x1:0,y1:0,x2:1,y2:1,stop:0 #d8a8ff,stop:1 #818cf8)",
        "primary_txt": "#0e0620",
        "input_bg": "rgba(14,8,32,218)",
        "input_border": "rgba(175,130,250,155)",
        "user_bubble_bg": "#3c2170",
        "bot_bubble_bg": "#1c103a",
        "bubble_txt": "#f5f0ff",
    },
    "rose": {
        "label": "🌸 Rose",
        "light": False,
        "text": "#fff1f5",
        "muted": "#f5c6d4",
        "brand": "#fda4af",
        "acc": "#fb7185",
        "acc2": "#ec4899",
        "acc_rgb": (251, 113, 133),
        "root_top": (56, 16, 34),
        "root_mid": (38, 12, 24),
        "root_bot": (22, 6, 14),
        "rim": (255, 148, 174, 185),
        "panel_bg": "qlineargradient(x1:0,y1:0,x2:1,y2:1,stop:0 rgba(58,18,36,224),stop:.5 rgba(40,12,26,232),stop:1 rgba(24,8,16,240))",
        "sidebar_bg": "qlineargradient(x1:0,y1:0,x2:1,y2:1,stop:0 rgba(54,16,34,228),stop:.5 rgba(36,10,24,236),stop:1 rgba(20,6,14,242))",
        "panel_border": "rgba(251,113,145,155)",
        "btn_bg": "qlineargradient(x1:0,y1:0,x2:1,y2:1,stop:0 rgba(122,36,68,195),stop:1 rgba(64,18,38,215))",
        "btn_border": "rgba(253,142,168,145)",
        "btn_hover": "rgba(190,56,102,225)",
        "primary_bg": "qlineargradient(x1:0,y1:0,x2:1,y2:1,stop:0 #fb7185,stop:1 #ec4899)",
        "primary_hover": "qlineargradient(x1:0,y1:0,x2:1,y2:1,stop:0 #fda4af,stop:1 #f472b6)",
        "primary_txt": "#240612",
        "input_bg": "rgba(28,8,18,218)",
        "input_border": "rgba(244,114,152,155)",
        "user_bubble_bg": "#6b1f3c",
        "bot_bubble_bg": "#321020",
        "bubble_txt": "#fff1f5",
    },
    "amber": {
        "label": "🔥 Amber",
        "light": False,
        "text": "#fffbeb",
        "muted": "#f3dfb4",
        "brand": "#fde68a",
        "acc": "#ffd45c",
        "acc2": "#f59e0b",
        "acc_rgb": (255, 212, 92),
        "root_top": (54, 34, 12),
        "root_mid": (36, 22, 8),
        "root_bot": (20, 12, 4),
        "rim": (255, 216, 112, 185),
        "panel_bg": "qlineargradient(x1:0,y1:0,x2:1,y2:1,stop:0 rgba(56,36,14,224),stop:.5 rgba(38,24,10,232),stop:1 rgba(22,14,6,240))",
        "sidebar_bg": "qlineargradient(x1:0,y1:0,x2:1,y2:1,stop:0 rgba(52,32,12,228),stop:.5 rgba(34,20,8,236),stop:1 rgba(18,10,4,242))",
        "panel_border": "rgba(255,204,92,155)",
        "btn_bg": "qlineargradient(x1:0,y1:0,x2:1,y2:1,stop:0 rgba(118,74,22,195),stop:1 rgba(62,38,12,215))",
        "btn_border": "rgba(255,212,108,145)",
        "btn_hover": "rgba(182,114,28,225)",
        "primary_bg": "qlineargradient(x1:0,y1:0,x2:1,y2:1,stop:0 #ffd45c,stop:1 #f59e0b)",
        "primary_hover": "qlineargradient(x1:0,y1:0,x2:1,y2:1,stop:0 #fde68a,stop:1 #fbbf24)",
        "primary_txt": "#221203",
        "input_bg": "rgba(26,16,6,218)",
        "input_border": "rgba(245,184,72,155)",
        "user_bubble_bg": "#633d12",
        "bot_bubble_bg": "#2e1c0a",
        "bubble_txt": "#fffbeb",
    },
    "white": {
        "label": "☀ White",
        "light": True,
        "text": "#0f172a",
        "muted": "#475569",
        "brand": "#0284c7",
        "acc": "#0284c7",
        "acc2": "#4f46e5",
        "acc_rgb": (2, 132, 199),
        "root_top": (244, 249, 255),
        "root_mid": (234, 242, 252),
        "root_bot": (222, 234, 248),
        "rim": (2, 132, 199, 135),
        "panel_bg": "rgba(255,255,255,232)",
        "sidebar_bg": "rgba(248,251,255,238)",
        "panel_border": "rgba(15,23,42,42)",
        "btn_bg": "rgba(255,255,255,240)",
        "btn_border": "rgba(15,23,42,58)",
        "btn_hover": "rgba(224,242,254,245)",
        "primary_bg": "qlineargradient(x1:0,y1:0,x2:1,y2:1,stop:0 #0284c7,stop:1 #4f46e5)",
        "primary_hover": "qlineargradient(x1:0,y1:0,x2:1,y2:1,stop:0 #0ea5e9,stop:1 #6366f1)",
        "primary_txt": "#ffffff",
        "input_bg": "rgba(255,255,255,248)",
        "input_border": "rgba(2,132,199,125)",
        "user_bubble_bg": "#dbeafe",
        "bot_bubble_bg": "#f1f5f9",
        "bubble_txt": "#0f172a",
    },
    "black": {
        "label": "🖤 Black",
        "light": False,
        "text": "#f8fafc",
        "muted": "#94a3b8",
        "brand": "#e2e8f0",
        "acc": "#e2e8f0",
        "acc2": "#94a3b8",
        "acc_rgb": (226, 232, 240),
        "root_top": (12, 13, 17),
        "root_mid": (7, 8, 11),
        "root_bot": (3, 3, 5),
        "rim": (200, 212, 228, 115),
        "panel_bg": "rgba(15,16,21,238)",
        "sidebar_bg": "rgba(11,12,16,244)",
        "panel_border": "rgba(255,255,255,36)",
        "btn_bg": "rgba(28,30,38,232)",
        "btn_border": "rgba(255,255,255,52)",
        "btn_hover": "rgba(52,56,68,242)",
        "primary_bg": "qlineargradient(x1:0,y1:0,x2:1,y2:1,stop:0 #f1f5f9,stop:1 #cbd5e1)",
        "primary_hover": "qlineargradient(x1:0,y1:0,x2:1,y2:1,stop:0 #ffffff,stop:1 #e2e8f0)",
        "primary_txt": "#050608",
        "input_bg": "rgba(8,9,13,242)",
        "input_border": "rgba(255,255,255,56)",
        "user_bubble_bg": "#272a36",
        "bot_bubble_bg": "#14161d",
        "bubble_txt": "#f8fafc",
    },
}


def get_theme(theme_key: str = "cyan") -> dict:
    return THEMES.get(str(theme_key or "cyan").strip().lower(), THEMES["cyan"])


def build_theme_stylesheet(theme_key: str = "cyan") -> str:
    t = get_theme(theme_key)
    r, g, b = t["acc_rgb"]
    dis_col = "rgba(15,23,42,100)" if t["light"] else "rgba(241,251,255,115)"
    nav_checked = "#0284c7" if t["light"] else "#ffffff"
    nav_hover = f"rgba({r},{g},{b},35)"
    sb_bg = "rgba(15,23,42,24)" if t["light"] else "rgba(6,22,40,120)"
    return f"""
QWidget{{color:{t['text']};font-family:'Segoe UI';font-size:10pt;background:transparent}}
QFrame#panel{{background:{t['panel_bg']};border:1px solid {t['panel_border']};border-radius:22px}}
QFrame#sidebar{{background:{t['sidebar_bg']};border:1px solid {t['panel_border']};border-radius:22px}}
QScrollArea{{background:transparent;border:none}}
QScrollBar:vertical{{background:{sb_bg};width:9px;margin:4px 2px 4px 2px;border-radius:4px}}
QScrollBar::handle:vertical{{background:rgba({r},{g},{b},165);min-height:26px;border-radius:4px}}
QScrollBar::handle:vertical:hover{{background:{t['acc']}}}
QScrollBar::add-line:vertical,QScrollBar::sub-line:vertical{{height:0px}}
QLabel#muted{{color:{t['muted']}}} QLabel#heading{{font-size:21pt;font-weight:650}} QLabel#brand{{font-size:17pt;font-weight:700;color:{t['brand']}}}
QPushButton{{background:{t['btn_bg']};color:{t['text']};border:1px solid {t['btn_border']};border-radius:12px;padding:8px 14px;text-align:left}}
QPushButton:hover{{background:{t['btn_hover']};border:1.5px solid {t['acc']}}}
QPushButton:disabled{{color:{dis_col}}}
QPushButton#primary{{background:{t['primary_bg']};color:{t['primary_txt']};border:1px solid {t['acc']};font-weight:700}}
QPushButton#primary:hover{{background:{t['primary_hover']};border:1.5px solid #ffffff}}
QPushButton#nav{{background:transparent;border:1px solid transparent;padding:12px}}
QPushButton#nav:hover{{background:{nav_hover};border:1px solid rgba({r},{g},{b},70)}}
QPushButton#nav:checked{{background:transparent;border:1px solid transparent;color:{nav_checked};font-weight:700}}
QPushButton#ctl{{background:{t['btn_bg']};border:1px solid {t['btn_border']};border-radius:8px;padding:0;text-align:center;font-size:12pt}}
QPushButton#ctl:hover{{background:{t['btn_hover']};border-color:{t['acc']}}}
QTextEdit,QLineEdit,QComboBox,QListWidget{{background:{t['input_bg']};color:{t['text']};border:1px solid {t['input_border']};border-radius:14px;padding:8px 10px;selection-background-color:rgba({r},{g},{b},140)}}
QTextEdit:focus,QLineEdit:focus{{border:1.5px solid {t['acc']}}}
QSlider::groove:horizontal{{height:6px;background:rgba({r},{g},{b},65);border-radius:3px}}
QSlider::sub-page:horizontal{{background:{t['acc']};border-radius:3px}}
QSlider::handle:horizontal{{background:{t['brand']};width:16px;margin:-6px 0;border-radius:8px;border:1px solid white}}"""


STYLE = build_theme_stylesheet("cyan")

MENU_CSS = (
    "QMenu{background:#0c2038;color:#eaf8ff;border:1px solid #3fb8f0;padding:6px;font-family:'Segoe UI';font-size:10pt}"
    "QMenu::item{padding:7px 22px;border-radius:6px} QMenu::item:selected{background:#1f6f9f}"
    "QMenu::separator{height:1px;background:#2c5878;margin:5px 8px}"
)


class HoverGlowFilter(QObject):
    """Adds a soft luminous outer halo glow to buttons using QGraphicsDropShadowEffect."""

    def __init__(self, widget: QWidget, theme_key: str = "cyan", primary: bool = False):
        super().__init__(widget)
        self._widget = widget
        self.primary = bool(primary)
        self._hovered = False
        self.effect = QGraphicsDropShadowEffect(widget)
        self.effect.setOffset(0, 0)
        self._rgb = (56, 232, 255)
        self._light = False
        self.set_theme(theme_key)
        widget.setGraphicsEffect(self.effect)
        widget.installEventFilter(self)

    def set_primary(self, primary: bool):
        self.primary = bool(primary)
        self._refresh()

    def set_theme(self, theme_key: str):
        t = get_theme(theme_key)
        self._rgb = t["acc_rgb"]
        self._light = bool(t["light"])
        self._refresh()

    def _refresh(self):
        if not self._widget.isEnabled():
            blur, alpha = 0, 0
        elif self._hovered:
            blur = 28 if self.primary else 18
            alpha = (165 if self._light else 225) if self.primary else (110 if self._light else 170)
        else:
            blur = 14 if self.primary else 0
            alpha = (95 if self._light else 140) if self.primary else 0
        r, g, b = self._rgb
        self.effect.setBlurRadius(blur)
        self.effect.setColor(C(r, g, b, alpha))

    def eventFilter(self, obj, ev):
        et = ev.type()
        if et == QEvent.Enter:
            self._hovered = True
            self._refresh()
        elif et == QEvent.Leave:
            self._hovered = False
            self._refresh()
        elif et == QEvent.EnabledChange:
            self._refresh()
        return False


class ToggleSwitch(QWidget):
    """Crisp pill ON/OFF toggle switch with high-contrast OFF track in both dark and White themes."""

    toggled = Signal(bool)

    def __init__(self, checked: bool = False, theme_key: str = "cyan", parent=None):
        super().__init__(parent)
        self._checked = bool(checked)
        self._theme_key = theme_key
        self.setFixedSize(44, 24)
        self.setCursor(Qt.PointingHandCursor)
        self._glow = QGraphicsDropShadowEffect(self)
        self._glow.setOffset(0, 0)
        self.setGraphicsEffect(self._glow)
        self._refresh_glow()

    def _refresh_glow(self):
        t = get_theme(self._theme_key)
        r, g, b = t["acc_rgb"]
        if self._checked:
            self._glow.setBlurRadius(18)
            self._glow.setColor(C(r, g, b, 130 if t["light"] else 190))
        else:
            self._glow.setBlurRadius(0)
            self._glow.setColor(C(r, g, b, 0))

    def isChecked(self) -> bool:
        return self._checked

    def setChecked(self, val: bool):
        v = bool(val)
        if v != self._checked:
            self._checked = v
            self._refresh_glow()
            self.update()

    def set_theme(self, theme_key: str):
        self._theme_key = theme_key
        self._refresh_glow()
        self.update()

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.LeftButton:
            self._checked = not self._checked
            self._refresh_glow()
            self.update()
            self.toggled.emit(self._checked)
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def paintEvent(self, _):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        t = get_theme(self._theme_key)
        r, g, b = t["acc_rgb"]
        rect = QRectF(1, 1, self.width() - 2, self.height() - 2)
        if self._checked:
            if self._theme_key == "black":
                track_fill = C(168, 180, 198, 235)
                track_border = C(226, 232, 240, 245)
            else:
                track_fill = C(r, g, b, 230)
                track_border = C(r, g, b, 255)
        elif t["light"]:
            track_fill = C(15, 23, 42, 62)
            track_border = C(15, 23, 42, 115)
        else:
            track_fill = C(255, 255, 255, 48)
            track_border = C(255, 255, 255, 88)
        p.setBrush(QBrush(track_fill))
        p.setPen(QPen(track_border, 1.2))
        p.drawRoundedRect(rect, 11, 11)

        thumb_d = 18.0
        tx = (self.width() - thumb_d - 3.0) if self._checked else 3.0
        ty = (self.height() - thumb_d) / 2.0
        # Subtle shadow under thumb for crisp visibility on White theme
        p.setPen(Qt.NoPen)
        p.setBrush(QBrush(C(0, 0, 0, 55)))
        p.drawEllipse(QRectF(tx, ty + 1.0, thumb_d, thumb_d))
        p.setBrush(QBrush(C(255, 255, 255)))
        p.drawEllipse(QRectF(tx, ty, thumb_d, thumb_d))


class GlassRoot(QWidget):
    """Controlled glass root backdrop supporting all 6 curated Glass Nova themes."""
    inset, radius, tint, theme_key = 14, 26, 224, "cyan"

    def set_theme(self, theme_key: str):
        self.theme_key = theme_key if theme_key in THEMES else "cyan"
        self.update()

    def set_tint(self, v):
        self.tint = cl(int(v), 145, 252)
        self.update()

    def set_flat(self, flat, radius=0):
        self.inset, self.radius = (0, radius) if flat else (14, 26)
        self.update()

    def paintEvent(self, _):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        i, r, t = self.inset, self.radius, self.tint
        th = get_theme(self.theme_key)
        ar, ag, ab = th["acc_rgb"]
        b = QRectF(self.rect()).adjusted(i, i, -i, -i)
        for k in range(i, 0, -1):
            st(p, None, (ar, ag, ab, int(36 * (1 - k / (i + 1)) ** 2)), 1.6)
            p.drawRoundedRect(b.adjusted(-k, -k, k, k), r + k, r + k)
        top_a = cl(int(t * 0.96), 150, 250) if not th["light"] else 248
        mid_a = cl(int(t * 0.99), 165, 252) if not th["light"] else 250
        bot_a = cl(int(t * 1.03), 180, 255) if not th["light"] else 252
        rt, rm, rb = th["root_top"], th["root_mid"], th["root_bot"]
        st(p, lgrad(b.left(), b.top(), b.right(), b.bottom(),
                    (0, (rt[0], rt[1], rt[2], top_a)),
                    (.5, (rm[0], rm[1], rm[2], mid_a)),
                    (1, (rb[0], rb[1], rb[2], bot_a))))
        p.drawRoundedRect(b, r, r)
        # Soft top-center ambient spotlight glow (clipped cleanly inside the glass window)
        p.save()
        clip = QPainterPath()
        clip.addRoundedRect(b, r, r)
        p.setClipPath(clip)
        spot_x = b.left() + b.width() * 0.42
        spot_y = b.top() - b.height() * 0.04
        spot_rad = max(b.width() * 0.48, 340.0)
        spot_a = 34 if th["light"] else (62 if self.theme_key == "black" else 50)
        st(p, rgrad(spot_x, spot_y, spot_rad,
                    (0.0, (ar, ag, ab, spot_a)),
                    (0.42, (ar, ag, ab, int(spot_a * 0.38))),
                    (1.0, (ar, ag, ab, 0))))
        p.drawRect(b)
        p.restore()
        st(p, None, th["rim"], 1.3)
        p.drawRoundedRect(b.adjusted(.6, .6, -.6, -.6), r, r)


class NavPill(QWidget):
    """Liquid-glass highlight that glides behind the active sidebar button and adapts to all 6 themes."""
    boost = 0.0
    theme_key = "cyan"

    def __init__(self, parent):
        super().__init__(parent)
        self.setAttribute(Qt.WA_TransparentForMouseEvents)
        self.setAttribute(Qt.WA_TranslucentBackground)

    def set_theme(self, theme_key: str):
        self.theme_key = theme_key if theme_key in THEMES else "cyan"
        self.update()

    def set_boost(self, v):
        self.boost = float(v)
        self.update()

    def paintEvent(self, _):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        b = QRectF(self.rect()).adjusted(1, 1, -1, -1)
        k = self.boost
        w = b.width()
        th = get_theme(self.theme_key)
        ar, ag, ab = th["acc_rgb"]
        body = QPainterPath()
        body.addRoundedRect(b, 13, 13)
        p.setClipPath(body)
        if th["light"]:
            st(p, lgrad(0, b.top(), 0, b.bottom(),
                        (0, (ar, ag, ab, int(44 + 24 * k))),
                        (1, (ar, ag, ab, int(24 + 14 * k)))))
            p.drawPath(body)
            p.setClipping(False)
            p.setBrush(Qt.NoBrush)
            p.setPen(QPen(C(ar, ag, ab, 170), 1.4))
            p.drawRoundedRect(b, 13, 13)
            return
        st(p, lgrad(0, b.top(), 0, b.bottom(),
                    (0, (255, 255, 255, int(52 + 36 * k))),
                    (.55, (ar, ag, ab, int(42 + 24 * k))),
                    (1, (ar, ag, ab, int(24 + 16 * k)))))
        p.drawPath(body)
        band = QPainterPath(QPointF(b.left() + w * .50, b.top()))
        band.lineTo(b.left() + w * .66, b.top())
        band.lineTo(b.left() + w * .40, b.bottom())
        band.lineTo(b.left() + w * .24, b.bottom())
        band.closeSubpath()
        st(p, (255, 255, 255, int(22 + 28 * k)))
        p.drawPath(band)
        st(p, lgrad(0, b.top(), 0, b.top() + b.height() * .55,
                    (0, (255, 255, 255, int(85 + 45 * k))),
                    (1, (255, 255, 255, 0))))
        p.drawRoundedRect(QRectF(b.left() + 2, b.top() + 1, w - 4, b.height() * .55), 11, 11)
        p.setClipping(False)
        p.setBrush(Qt.NoBrush)
        p.setPen(QPen(QBrush(lgrad(b.left(), b.top(), b.right(), b.bottom(),
                                   (0, (255, 255, 255, 220)),
                                   (.45, (ar, ag, ab, 145)),
                                   (1, (255, 255, 255, 165)))), 1.4))
        p.drawRoundedRect(b, 13, 13)


ORB = {
    "idle": ((35, 150, 255), (150, 235, 255), .8, .025, 1.3),
    "listening": ((40, 215, 255), (170, 245, 255), 1.1, .045, 2.2),
    "thinking": ((95, 125, 255), (175, 190, 255), 1.7, .02, 3.0),
    "speaking": ((60, 235, 230), (190, 255, 245), 1.4, .06, 3.4),
    "waiting_approval": ((245, 175, 45), (255, 225, 130), 1.2, .035, 2.0),
    "executing": ((45, 225, 145), (165, 255, 210), 1.6, .04, 2.8),
    "paused": ((110, 140, 175), (180, 205, 230), .4, .01, .8),
    "error": ((235, 65, 75), (255, 155, 165), 1.3, .03, 2.2),
}


class OrbWidget(QWidget):
    """Luminous orb with per-state rings."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.state, self.t = "idle", 0.0
        self._timer = QTimer(self, interval=33, timeout=self._tick)

    def set_state(self, s):
        self.state = s if s in ORB else self.state
        self.update()

    def showEvent(self, e):
        self._timer.start()
        super().showEvent(e)

    def hideEvent(self, e):
        self._timer.stop()
        super().hideEvent(e)

    def _tick(self):
        self.t += .033 * ORB[self.state][2]
        self.update()

    def paintEvent(self, _):
        base, rim, _s, amp, rate = ORB[self.state]
        R = min(self.width(), self.height()) / 2
        if R < 10:
            return
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        t = self.t
        x, y = self.width() / 2, self.height() / 2
        c = QPointF(x, y)
        r = R * .5 * (1 + amp * math.sin(t * rate * 2))
        mid = tuple((a + b) // 2 for a, b in zip(base, (20, 70, 200)))
        st(p, rgrad(x, y, R, (0, (*base, 120)), (.5, (*base, 80)), (.68, (*base, 34)), (1, (*base, 0))))
        p.drawEllipse(c, R, R)
        st(p, rgrad(x, y, r, (0, (225, 255, 255)), (.2, (95, 225, 255)), (.5, mid),
                    (.82, (18, 52, 150)), (1, (8, 24, 88)), fx=x - .32 * r, fy=y - .38 * r))
        p.drawEllipse(c, r, r)
        sp = QPainterPath()
        sp.addEllipse(c, r, r)
        p.save()
        p.setClipPath(sp)
        for k in range(3):
            d = r * (.42 + .17 * k)
            st(p, None, (210, 248, 255, 60 + 25 * k), max(1, r * .045))
            p.drawArc(QRectF(x - d, y - d, 2 * d, 2 * d),
                      int((t * (26 + 14 * k) * (-1 if k % 2 else 1) + k * 70) % 360 * 16),
                      (55 + 20 * k) * 16)
        p.restore()
        st(p, rgrad(x, y, r * 1.04, (.84, (*rim, 0)), (.93, (*rim, 140)),
                    (.955, (235, 255, 255, 240)), (.98, (*rim, 90)), (1, (*rim, 0))))
        p.drawEllipse(c, r * 1.04, r * 1.04)
        p.save()
        p.translate(x - .3 * r, y - .48 * r)
        p.rotate(-28)
        st(p, lgrad(0, -.2 * r, 0, .2 * r, (0, (255, 255, 255, 215)), (1, (255, 255, 255, 0))))
        p.drawEllipse(QPointF(0, 0), .36 * r, .19 * r)
        p.restore()
        if self.state == "listening":
            for k in range(3):
                ph = (t * .35 + k / 3) % 1
                d = r * (1.06 + .9 * ph)
                st(p, None, (*rim, int(150 * (1 - ph) ** 1.5)), 1.6)
                p.drawEllipse(c, d, d)
        elif self.state == "speaking":
            st(p, None, (*rim, 190), 2)
            p.drawPolyline([
                QPointF(
                    x + r * (1.22 + .07 * math.sin(5 * a + t * 5) + .04 * math.sin(9 * a - t * 7)) * math.cos(a),
                    y + r * (1.22 + .07 * math.sin(5 * a + t * 5) + .04 * math.sin(9 * a - t * 7)) * math.sin(a),
                )
                for a in (i * math.pi / 45 for i in range(91))
            ])
        elif self.state == "thinking":
            d = r * 1.2
            for j in range(3):
                st(p, None, (*rim, 200 - j * 55), 2.4)
                p.drawArc(QRectF(x - d, y - d, 2 * d, 2 * d), int((-t * 140 + j * 120) % 360 * 16), 50 * 16)


def apply_backdrop(win, frost):
    """Frosted: strong acrylic blur (Windows 10/11) clipped to the rounded glass body. Clear: no native effect. Returns a message or ''."""
    if sys.platform != "win32":
        return "Frosted blur is only available on Windows; showing clear glass." if frost else ""
    try:
        import ctypes
        from ctypes import wintypes as wt

        class ACCENT(ctypes.Structure):
            _fields_ = [("state", ctypes.c_int), ("flags", ctypes.c_int), ("color", ctypes.c_uint), ("anim", ctypes.c_int)]

        class WCA(ctypes.Structure):
            _fields_ = [("attr", ctypes.c_int), ("data", ctypes.c_void_p), ("size", ctypes.c_size_t)]

        u32, gdi = ctypes.WinDLL("user32"), ctypes.WinDLL("gdi32")
        u32.SetWindowCompositionAttribute.argtypes = [wt.HWND, ctypes.POINTER(WCA)]
        u32.SetWindowCompositionAttribute.restype = wt.BOOL
        u32.SetWindowRgn.argtypes = [wt.HWND, ctypes.c_void_p, wt.BOOL]
        gdi.CreateRoundRectRgn.restype = ctypes.c_void_p
        gdi.CreateRoundRectRgn.argtypes = [ctypes.c_int] * 6
        hwnd, rgn = wt.HWND(int(win.winId())), None
        dwm = ctypes.WinDLL("dwmapi")
        dwm.DwmSetWindowAttribute.argtypes = [wt.HWND, wt.DWORD, ctypes.c_void_p, wt.DWORD]
        for attr, val in ((33, 2 if frost and not win.isMaximized() else 1), (34, 0xFFFFFFFE)):
            dwm.DwmSetWindowAttribute(hwnd, attr, ctypes.byref(ctypes.c_uint(val)), 4)
        if frost:
            d, m = win.devicePixelRatioF(), win.isMaximized()
            i = 0 if m else round(win.root.inset * d)
            rad = 0 if m else round(win.root.radius * 2 * d)
            rgn = gdi.CreateRoundRectRgn(i, i, int(win.width() * d) - i + 1, int(win.height() * d) - i + 1, rad, rad)
        if rgn is not None and not u32.SetWindowRgn(hwnd, rgn, True):
            gdi.DeleteObject.argtypes = [ctypes.c_void_p]
            gdi.DeleteObject(rgn)
        elif rgn is None:
            u32.SetWindowRgn(hwnd, None, True)
        acc = ACCENT(4 if frost else 0, 2 if frost else 0, 0x99502810, 0)
        data = WCA(19, ctypes.cast(ctypes.pointer(acc), ctypes.c_void_p), ctypes.sizeof(acc))
        if not u32.SetWindowCompositionAttribute(hwnd, ctypes.byref(data)):
            return "Frosted blur is not supported by this Windows version; showing clear glass." if frost else ""
        if frost:
            try:
                with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize") as k:
                    on = bool(winreg.QueryValueEx(k, "EnableTransparency")[0])
            except OSError:
                on = True
            if not on:
                return 'Windows "Transparency effects" is off (Settings > Personalization > Colors), so the blur will not show. Clear glass still works.'
    except Exception as e:
        return f"Native backdrop setup failed ({e}); showing clear glass." if frost else ""
    return ""


def set_run_at_startup(enable: bool) -> bool:
    key_path = r"Software\Microsoft\Windows\CurrentVersion\Run"
    app_name = "GlassNova"
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key_path, 0, winreg.KEY_ALL_ACCESS) as key:
            if enable:
                exe_path = sys.executable
                if getattr(sys, "frozen", False):
                    cmd = f'"{exe_path}"'
                else:
                    script_path = str(ROOT / "ui.py")
                    cmd = f'"{exe_path}" "{script_path}"'
                winreg.SetValueEx(key, app_name, 0, winreg.REG_SZ, cmd)
            else:
                try:
                    winreg.DeleteValue(key, app_name)
                except FileNotFoundError:
                    pass
        return True
    except Exception:
        return False


def is_run_at_startup() -> bool:
    key_path = r"Software\Microsoft\Windows\CurrentVersion\Run"
    app_name = "GlassNova"
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key_path, 0, winreg.KEY_READ) as key:
            winreg.QueryValueEx(key, app_name)
            return True
    except Exception:
        return False


def _make_tray_icon():
    pix = QPixmap(32, 32)
    pix.fill(Qt.transparent)
    p = QPainter(pix)
    p.setRenderHint(QPainter.Antialiasing)
    p.setBrush(C(32, 169, 232, 220))
    p.setPen(QPen(C(160, 240, 255), 2))
    p.drawEllipse(2, 2, 28, 28)
    p.setBrush(C(255, 255, 255))
    p.drawEllipse(11, 11, 10, 10)
    p.end()
    return QIcon(pix)


class WakeSignal(QObject):
    detected = Signal()
    status = Signal(str)
