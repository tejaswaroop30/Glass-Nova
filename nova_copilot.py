"""nova_copilot.py - Glass Nova v2.0 App-Aware Context, Error Doctor, Snap-to-Solve & Live Lecture Co-Pilot."""

from __future__ import annotations

from dataclasses import dataclass
import ctypes
from datetime import datetime
import os
import re
import threading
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
            QuickAction("clip_fix", "📋 Fix Clipboard", "clipboard", "fix_grammar"),
        ),
    ),
    "mail_chat": (
        "Mail & Chat",
        (
            QuickAction("write_reply", "✍ Write Reply", "clipboard", "reply"),
            QuickAction("make_polite", "✨ Make Polite", "clipboard", "fix_grammar"),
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
    if not low or "nova — personal ai" in low or low in ("nova", "quick-ask spotlight", "glass nova quick-ask"):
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
        "Please look at my screen right now using look_at_screen.\n"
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
        self._lock = threading.Lock()
        self.active: bool = False
        self.title: str = "Live Lecture"
        self.started_at: str = ""
        self._chunks: List[str] = []

    def start(self, title: str = "Live Lecture") -> None:
        with self._lock:
            self.active = True
            self.title = str(title or "Live Lecture").strip() or "Live Lecture"
            self.started_at = datetime.now().strftime("%Y-%m-%d %H:%M")
            self._chunks = []

    def add_chunk(self, text: str) -> bool:
        cleaned = re.sub(r"\s+", " ", str(text or "")).strip()
        if not cleaned or len(cleaned) < 3:
            return False
        with self._lock:
            if not self.active:
                return False
            # Avoid exact consecutive duplicates
            if self._chunks and self._chunks[-1].lower() == cleaned.lower():
                return False
            self._chunks.append(cleaned)
            return True

    @property
    def chunk_count(self) -> int:
        with self._lock:
            return len(self._chunks)

    def get_raw_transcript(self) -> str:
        with self._lock:
            return "\n".join(self._chunks)

    def stop(self) -> MeetingNotesResult:
        with self._lock:
            self.active = False
            raw = "\n".join(self._chunks)
            title = self.title
        return process_meeting_notes(raw, title_hint=title)


_THEME_ALIASES: dict[str, str] = {
    "cyan": "cyan", "blue": "cyan", "ocean": "cyan",
    "violet": "violet", "purple": "violet",
    "rose": "rose", "pink": "rose",
    "amber": "amber", "gold": "amber", "orange": "amber", "yellow": "amber",
    "white": "white", "light": "white",
    "black": "black", "dark": "black",
}

_PAGE_ALIASES: dict[str, str] = {
    "overview": "overview", "home": "overview",
    "chat": "chat", "voice": "chat",
    "tasks": "tasks", "task": "tasks", "memory": "tasks", "memories": "tasks",
    "tools": "tools", "computer tools": "tools",
    "settings": "settings", "setting": "settings", "preferences": "settings",
}


def match_nova_ui_voice_command(text: str) -> Tuple[str, str] | None:
    """Match natural voice/text commands to control Glass Nova's own themes, tabs, bot, glass, and Co-Pilot tools."""
    raw = str(text or "").strip()
    if not raw or raw.endswith("?"):
        return None
    low = re.sub(r"[^\w\s]", " ", raw.lower())
    low = re.sub(r"\s+", " ", low).strip()
    if not low:
        return None

    # Never treat questions as UI commands (e.g. 'What is the dark theme?', 'How do I change theme?')
    if re.match(r"^(what|why|how|which|where|when|who|is|are|do|does|did|can|could|would|explain|tell me about)\b", low):
        return None

    # Never hijack OS/PC commands (e.g. 'Windows dark mode', 'system theme', 'PC settings')
    if re.search(r"\b(windows|system|pc|laptop)\b", low) or (
        re.search(r"\bcomputer\b", low) and "computer tools" not in low
    ):
        return None

    # 1. Theme switching (requires explicit command intent or direct 2-word '<color> theme/mode')
    has_theme_cmd = bool(re.search(r"\b(change|switch|set|make|turn|use|enable|apply)\b", low))
    is_direct_theme = bool(re.fullmatch(r"(?:nova\s+)?[a-z]+\s+(?:theme|mode)", low))
    if (has_theme_cmd and any(cue in low for cue in ("theme", "color", "colour", "mode", "background", "appearance", "switch to", "change to", "make it", "turn it"))) or is_direct_theme:
        for word, tkey in _THEME_ALIASES.items():
            if re.search(rf"\b{word}\b", low):
                # Avoid colliding with 'dark/light' unrelated phrases unless theme/mode/background/switch/change is explicit
                if word in ("dark", "light") and not any(c in low for c in ("theme", "mode", "background", "appearance", "switch to", "change to")):
                    continue
                return ("theme", tkey)

    # 2. Page / Tab navigation (avoid hijacking 'open task manager' or 'open chat gpt')
    if any(p in low for p in ("chat and voice", "chart and voice", "chat voice")):
        return ("page", "chat")
    if any(p in low for p in ("tasks and memory", "task and memory")):
        return ("page", "tasks")
    m_page = re.search(
        r"\b(?:go to|open|show|switch to)\s+(?:nova\s+)?(computer tools|overview|home|chat|tasks|memory|memories|tools|settings|setting|preferences)\b(?!\s+(?:manager|gpt|bar|app))",
        low,
    )
    if m_page:
        return ("page", _PAGE_ALIASES[m_page.group(1)])

    # 3. Floating Companion Bot visibility & style
    if re.search(r"\b(?:show|enable|turn on|open)\s+(?:the\s+)?(?:floating\s+)?(?:companion\s+)?bot\b", low):
        return ("bot_show", "")
    if re.search(r"\b(?:hide|disable|turn off|close)\s+(?:the\s+)?(?:floating\s+)?(?:companion\s+)?bot\b", low):
        return ("bot_hide", "")
    if any(k in low for k in ("bot", "companion")):
        for kw, kind in (("ghost", "ghost"), ("cloudy", "cloudy"), ("cloud", "cloudy"), ("pet", "pet"), ("painter", "pet"), ("robot", "mechanical"), ("mechanical", "mechanical")):
            if re.search(rf"\b{kw}\b", low):
                return ("bot_kind", kind)

    # 4. Glass style (Frosted / Clear)
    if re.search(r"\b(frosted|frost)\s+glass\b", low):
        return ("glass", "frost")
    if re.search(r"\b(clear|transparent)\s+glass\b", low):
        return ("glass", "clear")

    # 5. v2.0 Co-Pilot shortcuts
    if any(p in low for p in ("fix this error", "fix screen error", "check this error", "diagnose error")):
        return ("error_doctor", "")
    if any(p in low for p in ("snap to solve", "solve this on screen", "solve screen question")):
        return ("snap_solve", "")
    if any(p in low for p in ("start lecture notes", "start live lecture", "start meeting notes")):
        return ("lecture_start", "")
    if any(p in low for p in ("stop lecture notes", "stop live lecture", "stop meeting notes")):
        return ("lecture_stop", "")

    return None


_CONFIRM_REFUSAL_WORDS = frozenset({
    "no", "not", "never", "cannot", "can't", "cant", "don't", "dont",
    "won't", "wont", "wouldn't", "wouldnt", "shouldn't", "shouldnt",
    "couldn't", "couldnt", "didn't", "didnt", "doesn't", "doesnt",
    "cancel", "stop", "deny", "denied", "disallow", "disallowed",
    "forbid", "abort", "refuse", "decline", "reject", "nope", "nah", "without",
})
_CONFIRM_EXACT_APPROVALS = frozenset({
    "yes", "yes please", "yes approve", "yes aprove", "yes confirm", "yes allow", "yes proceed",
    "approve", "aprove", "approved", "approve step", "approve it", "approve this",
    "confirm", "confirmed", "confirm step", "confirm it",
    "allow", "allow once", "allow it", "proceed",
})


def parse_voice_confirmation(text: str) -> str | None:
    """Parse a spoken response to an active workflow confirmation dialog.

    Negations/refusals always win (e.g. 'I wouldn't approve' -> 'cancel').
    Approval requires a short, explicit affirmative phrase — never an arbitrary long sentence.
    """
    raw = str(text or "").strip().lower().replace("’", "'")
    tokens = re.findall(r"[a-z']+", raw)
    if not tokens:
        return None
    words = set(tokens)
    if (words & _CONFIRM_REFUSAL_WORDS) or any(w.endswith("n't") for w in words):
        return "cancel"
    joined = " ".join(tokens)
    if joined in _CONFIRM_EXACT_APPROVALS:
        return "approve"
    return None
