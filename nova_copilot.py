"""nova_copilot.py - Glass Nova v2.0 App-Aware Context, Error Doctor, Snap-to-Solve & Live Lecture Co-Pilot."""

from __future__ import annotations

from dataclasses import dataclass, field
import ctypes
from datetime import datetime
import os
import re
from typing import List, Tuple

from nova_productivity import MeetingNotesResult, process_meeting_notes


@dataclass(frozen=True)
class QuickAction:
    action_id: str
    label: str
    kind: str  # "prompt" | "fix_error" | "snap_solve" | "skip_ad" | "clipboard"
    payload: str = ""


@dataclass(frozen=True)
class ActiveAppContext:
    profile: str
    label: str
    window_title: str
    actions: Tuple[QuickAction, ...]


_PROFILES: dict[str, Tuple[str, Tuple[QuickAction, ...]]] = {
    "youtube": (
        "YouTube",
        (
            QuickAction("yt_notes", "📝 Study Notes", "prompt", "Summarize the YouTube video on my screen into crisp study bullet notes and key takeaways."),
            QuickAction("yt_summary", "⚡ Summarize", "prompt", "Give me a quick 5-bullet summary of the video currently visible on my screen."),
            QuickAction("yt_skip", "⏭ Skip Ad", "skip_ad", "skip youtube ad"),
            QuickAction("snap_solve", "📸 Snap-to-Solve", "snap_solve", ""),
        ),
    ),
    "coding": (
        "VS Code / Terminal",
        (
            QuickAction("fix_error", "🐛 Fix Error", "fix_error", ""),
            QuickAction("explain_code", "💡 Explain Code", "prompt", "Read the code visible on my screen and explain what it does in simple terms, pointing out any bugs."),
            QuickAction("snap_solve", "📸 Snap-to-Solve", "snap_solve", ""),
            QuickAction("clip_fix", "📋 Fix Clipboard", "clipboard", "fix"),
        ),
    ),
    "mail_chat": (
        "Mail & Chat",
        (
            QuickAction("write_reply", "✍ Write Reply", "clipboard", "reply"),
            QuickAction("make_polite", "✨ Make Polite", "clipboard", "polite"),
            QuickAction("summarize_msg", "📝 Summarize", "clipboard", "summarize"),
            QuickAction("fix_error", "🚨 Fix Error", "fix_error", ""),
        ),
    ),
    "docs_pdf": (
        "PDF & Docs",
        (
            QuickAction("snap_solve", "📸 Snap-to-Solve", "snap_solve", ""),
            QuickAction("explain_simple", "💡 Explain Simply", "prompt", "Read the document or slide on my screen and explain it simply like I'm learning it for the first time."),
            QuickAction("quiz_me", "🧠 Quiz Me", "prompt", "Create 5 quick multiple-choice quiz questions (with answers at the end) from the notes/document on my screen."),
            QuickAction("bullet_notes", "📝 Bullet Notes", "prompt", "Turn the visible document on my screen into clean revision bullet points."),
        ),
    ),
    "default": (
        "Desktop",
        (
            QuickAction("fix_error", "🚨 Fix Error", "fix_error", ""),
            QuickAction("snap_solve", "📸 Snap-to-Solve", "snap_solve", ""),
            QuickAction("briefing", "☀ Daily Briefing", "prompt", "good morning nova"),
            QuickAction("clip_explain", "📋 Clipboard AI", "clipboard", "explain"),
        ),
    ),
}


def get_foreground_window_title() -> str:
    """Return the active Windows foreground window title, or '' safely on error/offscreen."""
    if os.environ.get("QT_QPA_PLATFORM", "").lower() == "offscreen":
        return ""
    try:
        user32 = ctypes.windll.user32
        hwnd = user32.GetForegroundWindow()
        if not hwnd:
            return ""
        length = user32.GetWindowTextLengthW(hwnd)
        if length <= 0:
            return ""
        buf = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(hwnd, buf, length + 1)
        return buf.value.strip()
    except Exception:
        return ""


def detect_active_app_context(window_title: str = "") -> ActiveAppContext:
    """Classify an active window title into a smart app profile with 1-click actions."""
    raw = str(window_title or "").strip()
    low = raw.lower()

    # Ignore Glass Nova's own windows so we keep the user's real app context
    if not low or "nova — personal ai" in low or low in ("nova", "quick-ask spotlight"):
        profile = "default"
    elif "youtube" in low or "youtu.be" in low:
        profile = "youtube"
    elif any(k in low for k in (
        "visual studio code", "vs code", "vscode", "pycharm", "intellij", "android studio",
        "powershell", "command prompt", "cmd.exe", "windows terminal", "wsl", "git bash", "cursor", "antigravity",
    )):
        profile = "coding"
    elif any(k in low for k in (
        "gmail", "outlook", "mail", "whatsapp", "discord", "slack", "microsoft teams", "telegram", "messages",
    )):
        profile = "mail_chat"
    elif any(k in low for k in (
        ".pdf", "adobe acrobat", "word", "powerpoint", "google docs", "google slides", "notion", "obsidian", "onenote", "libreoffice",
    )):
        profile = "docs_pdf"
    else:
        profile = "default"

    label, actions = _PROFILES[profile]
    return ActiveAppContext(profile=profile, label=label, window_title=raw, actions=actions)


def build_error_doctor_prompt(window_title: str = "") -> str:
    """Build a crisp, structured prompt for 1-Click Screen Error Doctor."""
    ctx_line = f"Active window: {window_title}\n" if window_title else ""
    return (
        f"{ctx_line}"
        "Please look at my screen right now using inspect_screen.\n"
        "You are Glass Nova's 1-Click Screen Error Doctor.\n"
        "Check my current screen for any error message, crash dialog, red traceback, failed command, or warning.\n"
        "Reply concisely in this exact format:\n"
        "1. **What broke:** (1-2 simple sentences)\n"
        "2. **Exact fix:** (step-by-step or exact copy-paste command/code)\n"
        "If no error is visible, explain what is on screen and ask what I want help with."
    )


def build_snap_solve_prompt(question_hint: str = "") -> str:
    """Build a single-line structured step-by-step solver prompt for Snap-to-Solve (Math / Code / MCQ)."""
    hint = re.sub(r"\s+", " ", str(question_hint or "")).strip()
    extra = f" User note: {hint}." if hint else ""
    return (
        "Snap-to-Solve: Read this cropped question (math, code, diagram, or MCQ) carefully and reply with "
        "Final Answer first, followed by a short Step-by-Step Explanation (for MCQs, state the correct option letter and why)."
        f"{extra}"
    )


class LectureSession:
    """Live Lecture & Meeting Co-Pilot session that collects spoken/typed transcript chunks and extracts notes + tasks."""

    def __init__(self):
        self.active: bool = False
        self.title: str = "Live Lecture"
        self.started_at: str = ""
        self._chunks: List[str] = []

    def start(self, title: str = "Live Lecture") -> None:
        self.active = True
        self.title = str(title or "Live Lecture").strip() or "Live Lecture"
        self.started_at = datetime.now().strftime("%Y-%m-%d %H:%M")
        self._chunks = []

    def add_chunk(self, text: str) -> bool:
        if not self.active:
            return False
        cleaned = re.sub(r"\s+", " ", str(text or "")).strip()
        if not cleaned or len(cleaned) < 3:
            return False
        # Avoid exact consecutive duplicates
        if self._chunks and self._chunks[-1].lower() == cleaned.lower():
            return False
        self._chunks.append(cleaned)
        return True

    @property
    def chunk_count(self) -> int:
        return len(self._chunks)

    def get_raw_transcript(self) -> str:
        return "\n".join(self._chunks)

    def stop(self) -> MeetingNotesResult:
        self.active = False
        raw = self.get_raw_transcript()
        return process_meeting_notes(raw, title_hint=self.title)
