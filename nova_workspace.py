"""nova_workspace.py - Glass Nova v2.0 1-Click Workspace Modes, Pomodoro Focus Timer & Distraction Guard."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import time
import urllib.parse
import webbrowser
from typing import Dict, List, Optional, Tuple


@dataclass
class WorkspaceMode:
    mode_id: str
    label: str
    focus_minutes: int = 25
    theme_key: str = ""
    apps: List[str] = field(default_factory=list)
    urls: List[str] = field(default_factory=list)
    distractions: List[str] = field(default_factory=list)
    description: str = ""


DEFAULT_MODES: Dict[str, WorkspaceMode] = {
    "study": WorkspaceMode(
        mode_id="study",
        label="📚 Study Mode",
        focus_minutes=25,
        theme_key="",
        apps=["notepad"],
        urls=[],
        distractions=["youtube", "instagram", "reddit", "netflix", "twitch", "tiktok"],
        description="25-min Pomodoro Focus Timer + distraction nudges + Notes ready.",
    ),
    "coding": WorkspaceMode(
        mode_id="coding",
        label="💻 Coding Mode",
        focus_minutes=45,
        theme_key="",
        apps=["code"],
        urls=["https://github.com"],
        distractions=["youtube", "instagram", "reddit", "netflix", "tiktok"],
        description="45-min Deep Work Timer + opens VS Code & GitHub + distraction guard.",
    ),
    "chill": WorkspaceMode(
        mode_id="chill",
        label="🎬 Chill Mode",
        focus_minutes=0,
        theme_key="black",
        apps=[],
        urls=["https://www.youtube.com"],
        distractions=[],
        description="Switches to 🖤 Black theme, stops focus timer, and opens YouTube.",
    ),
}

# Strict allowlist for safe workspace app launching (never runs arbitrary shell strings)
_SAFE_APPS: Dict[str, List[str]] = {
    "notepad": ["notepad.exe"],
    "calc": ["calc.exe"],
    "calculator": ["calc.exe"],
    "explorer": ["explorer.exe"],
    "code": ["code"],
    "vscode": ["code"],
    "wt": ["wt.exe"],
    "terminal": ["wt.exe"],
}


def get_workspace_modes_path() -> Path:
    base = os.environ.get("APPDATA") or str(Path.home())
    folder = Path(base) / "GlassNova"
    folder.mkdir(parents=True, exist_ok=True)
    return folder / "workspace_modes.json"


def _is_safe_http_url(url: str) -> bool:
    try:
        parsed = urllib.parse.urlparse(str(url or "").strip())
        return parsed.scheme in ("http", "https") and bool(parsed.netloc)
    except Exception:
        return False


def load_workspace_modes(path: Optional[Path] = None) -> Dict[str, WorkspaceMode]:
    p = path or get_workspace_modes_path()
    modes = {k: WorkspaceMode(**asdict(v)) for k, v in DEFAULT_MODES.items()}
    if not p.exists():
        return modes
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            for k, item in raw.items():
                if not isinstance(item, dict):
                    continue
                mid = str(item.get("mode_id") or k).strip().lower()
                if not mid:
                    continue
                try:
                    modes[mid] = WorkspaceMode(
                        mode_id=mid,
                        label=str(item.get("label") or mid.title()),
                        focus_minutes=max(0, min(180, int(item.get("focus_minutes", 0)))),
                        theme_key=str(item.get("theme_key") or "").strip().lower(),
                        apps=[str(a).strip().lower() for a in (item.get("apps") or []) if str(a).strip().lower() in _SAFE_APPS],
                        urls=[str(u).strip() for u in (item.get("urls") or []) if _is_safe_http_url(str(u))],
                        distractions=[str(d).strip().lower() for d in (item.get("distractions") or []) if str(d).strip()],
                        description=str(item.get("description") or ""),
                    )
                except (TypeError, ValueError):
                    continue
    except Exception:
        pass
    return modes


def save_workspace_modes(modes: Dict[str, WorkspaceMode], path: Optional[Path] = None) -> None:
    import uuid
    p = path or get_workspace_modes_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    payload = {k: asdict(v) for k, v in modes.items()}
    tmp = p.with_name(f"{p.name}.{uuid.uuid4().hex}.tmp")
    tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    tmp.replace(p)


def launch_workspace_targets(mode: WorkspaceMode) -> List[str]:
    """Safely launch allowlisted apps and https URLs for a WorkspaceMode. Returns status notes."""
    launched: List[str] = []
    for app_key in mode.apps:
        cmd = _SAFE_APPS.get(str(app_key).lower())
        if not cmd:
            continue
        try:
            exe = shutil.which(cmd[0]) or cmd[0]
            subprocess.Popen([exe, *cmd[1:]], shell=False)
            launched.append(app_key)
        except Exception:
            pass
    for url in mode.urls:
        if _is_safe_http_url(url):
            try:
                webbrowser.open(url, new=2)
                launched.append(url)
            except Exception:
                pass
    return launched


class FocusTimerState:
    """Tracks live Pomodoro countdown and gentle distraction nudges with cooldown."""

    def __init__(self, nudge_cooldown_sec: float = 120.0):
        self.active: bool = False
        self.paused: bool = False
        self.mode_id: str = ""
        self.mode_label: str = ""
        self.remaining_seconds: int = 0
        self.distractions: List[str] = []
        self._nudge_cooldown: float = max(5.0, float(nudge_cooldown_sec))
        self._last_nudge_ts: float = 0.0

    def start(self, mode: WorkspaceMode) -> bool:
        if mode.focus_minutes <= 0:
            self.stop()
            return False
        self.active = True
        self.paused = False
        self.mode_id = mode.mode_id
        self.mode_label = mode.label
        self.remaining_seconds = int(mode.focus_minutes) * 60
        self.distractions = [d.lower() for d in mode.distractions if d]
        self._last_nudge_ts = 0.0
        return True

    def stop(self) -> None:
        self.active = False
        self.paused = False
        self.mode_id = ""
        self.mode_label = ""
        self.remaining_seconds = 0
        self.distractions = []

    def toggle_pause(self) -> bool:
        if not self.active:
            return False
        self.paused = not self.paused
        return self.paused

    def tick(self) -> bool:
        """Advance timer by 1 second. Returns True on the exact second the timer finishes."""
        if not self.active or self.paused:
            return False
        if self.remaining_seconds > 0:
            self.remaining_seconds -= 1
        if self.remaining_seconds <= 0:
            self.active = False
            return True
        return False

    def format_badge(self) -> str:
        if not self.active:
            return ""
        mins, secs = divmod(max(0, self.remaining_seconds), 60)
        short = self.mode_label.replace(" Mode", "").strip() or "Focus"
        state = " (Paused)" if self.paused else ""
        return f"⏱ {short} · {mins:02d}:{secs:02d}{state}"

    def check_distraction(self, window_title: str, now_ts: Optional[float] = None) -> Optional[str]:
        """Return a gentle reminder message if a distracting window is active (respecting cooldown)."""
        if not self.active or self.paused or not self.distractions:
            return None
        low = str(window_title or "").lower()
        if not low:
            return None
        matched = next((d for d in self.distractions if d in low), None)
        if not matched:
            return None
        now = time.monotonic() if now_ts is None else float(now_ts)
        if self._last_nudge_ts and (now - self._last_nudge_ts) < self._nudge_cooldown:
            return None
        self._last_nudge_ts = now
        mins_left = max(1, (self.remaining_seconds + 59) // 60)
        return f"Hey! {mins_left} min left in {self.mode_label} — stay focused (spotted {matched.title()})."


def match_workspace_voice_command(text: str) -> Optional[Tuple[str, str]]:
    """Detect voice/text commands for Workspace Modes & Focus Timer."""
    raw = str(text or "").strip()
    low = re.sub(r"\s+", " ", raw.lower()).strip(" .!,")
    if not low:
        return None
    # Questions are never mode-activation commands
    if "?" in raw or re.match(r"^(?:what|why|how|when|where|who|which|is|are|can|could|would|should|do|does|tell me about)\b", low):
        return None
    if any(p in low for p in (
        "stop focus", "end focus", "stop study mode", "stop coding mode", "stop chill mode",
        "stop relax mode", "exit focus mode", "exit study mode", "exit coding mode", "exit chill mode",
        "cancel focus timer", "turn off study mode", "turn off coding mode", "turn off chill mode",
        "turn off focus", "disable study mode", "disable coding mode", "disable chill mode",
    )):
        return ("stop", "")
    # Negations like "don't start study mode" must not activate a mode
    if re.search(r"\b(?:don'?t|do not|never|not|disable|turn off|stop|exit|cancel)\b", low):
        return None
    if re.search(r"^(?:(?:hey\s+)?nova\s+)?(?:(?:start|enter|enable|switch to|open|turn on|activate)\s+)?study mode$", low):
        return ("activate", "study")
    if re.search(r"^(?:(?:hey\s+)?nova\s+)?(?:(?:start|enter|enable|switch to|open|turn on|activate)\s+)?(?:coding|dev|developer) mode$", low):
        return ("activate", "coding")
    if re.search(r"^(?:(?:hey\s+)?nova\s+)?(?:(?:start|enter|enable|switch to|open|turn on|activate)\s+)?(?:chill|relax) mode$", low):
        return ("activate", "chill")
    return None
