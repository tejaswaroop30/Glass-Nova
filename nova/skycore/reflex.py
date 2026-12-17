"""nova.skycore.reflex - Strict two-stage 1-Step Reflex Bypass for Nova SkyCore Ultra Mode.

Stage 1: Exact whole-utterance single-intent matching:
  - Built-in deterministic actions (reusing nova_action_router.match_offline_command())
  - Dynamic cached Windows Start Menu installed-app index (Upgrade #1)
  - Instant direct website & search shortcuts (Upgrade #2)
  Rejects partial/substring matches and arbitrary multi-step / purpose-clause requests.

Stage 2: Strict ACTION_SCHEMAS + semantic argument validation before returning a SkyAction.

Every Reflex SkyAction still executes strictly through:
  SkyCoreEngine -> SkySafetyGate -> ACTION_SCHEMAS -> ApprovedActionBroker
"""
from __future__ import annotations

import os
from pathlib import Path
import re
import threading
from typing import Any, Dict, FrozenSet, Iterable, Optional, Tuple

from .types import SkyAction


# Explicit allowlist of single-step actions eligible for 0ms Reflex execution
REFLEX_ALLOWED_ACTIONS: FrozenSet[str] = frozenset({
    "open_app",
    "app_control",
    "volume_control",
    "brightness_control",
    "window_control",
    "press_keyboard_hotkey",
    "scroll_desktop",
    "take_screenshot",
    "system_status",
    "calculator_operation",
    "open_folder",
    "list_folder",
    "open_file",
    "clipboard_control",
    "open_url",
    "search_web",
    "play_youtube",
})

# Verified allowlisted built-in apps supported by Reflex open_app / app_control
_SUPPORTED_REFLEX_APPS: FrozenSet[str] = frozenset({
    "calculator",
    "notepad",
    "file explorer",
    "paint",
    "task manager",
    "settings",
    "chrome",
    "edge",
    "vscode",
    "vs code",
    "wps office",
})

# Security deny-list: shells, script interpreters, and system admin tools NEVER allowed via Reflex
_BLOCKED_REFLEX_APPS: FrozenSet[str] = frozenset({
    "powershell", "windows powershell", "pwsh", "command prompt", "cmd",
    "wt", "windowsterminal", "windows terminal", "terminal",
    "python", "pythonw", "py", "node", "nodejs", "wscript", "cscript", "mshta",
    "rundll32", "regsvr32", "certutil", "bitsadmin", "msiexec", "reg",
    "regedit", "registry editor", "schtasks", "wmic", "sc", "net", "netsh", "curl",
    "bash", "wsl", "sh", "git bash", "diskpart", "bcdedit", "takeown", "icacls",
})

_SKIP_SHORTCUT_KEYWORDS: Tuple[str, ...] = (
    "uninstall", "readme", "help", "documentation", "manual", "website",
    "release notes", "license", "changelog", "repair", "installer", "setup",
    "debug", "command prompt", "powershell", "developer command",
    "prompt", "msys", "cygwin", "mintty",
)

_SUPPORTED_REFLEX_FOLDERS: FrozenSet[str] = frozenset({
    "downloads",
    "documents",
    "desktop",
    "pictures",
    "music",
    "videos",
    "workspace",
})

# Upgrade #2: Verified direct website shortcuts (0ms browser open, https only)
_KNOWN_WEB_SHORTCUTS: Dict[str, Tuple[str, str]] = {
    "youtube": ("https://www.youtube.com", "YouTube"),
    "gmail": ("https://mail.google.com", "Gmail"),
    "google": ("https://www.google.com", "Google"),
    "github": ("https://github.com", "GitHub"),
    "chatgpt": ("https://chatgpt.com", "ChatGPT"),
    "chat gpt": ("https://chatgpt.com", "ChatGPT"),
    "whatsapp web": ("https://web.whatsapp.com", "WhatsApp Web"),
    "google drive": ("https://drive.google.com", "Google Drive"),
    "drive": ("https://drive.google.com", "Google Drive"),
    "google docs": ("https://docs.google.com", "Google Docs"),
    "google sheets": ("https://sheets.google.com", "Google Sheets"),
    "google slides": ("https://slides.google.com", "Google Slides"),
    "google calendar": ("https://calendar.google.com", "Google Calendar"),
    "google maps": ("https://maps.google.com", "Google Maps"),
    "maps": ("https://maps.google.com", "Google Maps"),
    "reddit": ("https://www.reddit.com", "Reddit"),
    "wikipedia": ("https://www.wikipedia.org", "Wikipedia"),
    "linkedin": ("https://www.linkedin.com", "LinkedIn"),
    "instagram": ("https://www.instagram.com", "Instagram"),
    "netflix": ("https://www.netflix.com", "Netflix"),
    "amazon": ("https://www.amazon.com", "Amazon"),
    "spotify web": ("https://open.spotify.com", "Spotify Web"),
    "notion": ("https://www.notion.so", "Notion"),
    "figma": ("https://www.figma.com", "Figma"),
    "canva": ("https://www.canva.com", "Canva"),
    "stackoverflow": ("https://stackoverflow.com", "Stack Overflow"),
    "stack overflow": ("https://stackoverflow.com", "Stack Overflow"),
}

# Multi-step / compound-clause guard (prevents ever executing only part of a multi-step request)
_MULTI_STEP_RE = re.compile(
    r"(?:"
    r"[\n;]"
    r"|\.\s+"
    r"|,\s*(?:then|and|after|next)\b"
    r"|\b(?:and|then|after|afterwards|before|also|plus|while|until|once)\b"
    r"|\bto\s+(?:check|open|search|write|type|find|play|send|click|fill|login|log\s+in|sign\s+in|watch|read|download|browse|visit|go|view|close|delete|create|edit|reply|message|email|look|see|show|run)\b"
    r")",
    re.IGNORECASE,
)

# Stricter guard for search queries inside instant web/YouTube shortcuts (H3)
_QUERY_MULTI_STEP_RE = re.compile(
    r"(?:"
    r"[\n;]"
    r"|\.\s+"
    r"|,\s*(?:then|and|after|next)\b"
    r"|\b(?:then|afterwards|after|before|also|until|once)\b"
    r"|\band\s+(?:open|click|play|close|write|type|send|download|subscribe|like|mute|unmute|switch|go|visit|"
    r"tell|summarize|explain|copy|paste|save|set|increase|decrease|turn|take|scroll|pause|stop|check|read|show|find|reply|message|email)\b"
    r"|\bto\s+(?:check|open|search|write|type|find|play|send|click|fill|login|log\s+in|sign\s+in|watch|read|download|summarize|explain|reply|message|email)\b"
    r")",
    re.IGNORECASE,
)

# Exact whole-utterance regexes per allowed built-in Reflex action (Stage 1)
_APP_ALIAS_PATTERN = (
    r"(?:calculator|calc|notepad|file\s+explorer|explorer|file\s+manager|files|this\s+pc|my\s+computer|"
    r"paint|ms\s+paint|task\s+manager|settings|windows\s+settings|"
    r"chrome|google\s+chrome|edge|microsoft\s+edge|"
    r"vs\s*code|visual\s+studio\s+code|wps\s+office|wps)"
)

_DYNAMIC_OPEN_APP_RE = re.compile(
    r"^(?:open|launch|start)\s+(?:the\s+)?([a-z0-9][a-z0-9 .+\-]{1,42}?)(?:\s+app)?$"
)

_WEB_YT_OPEN_SEARCH_RE = re.compile(
    r"^(?:(?:open|go\s+to|launch)\s+youtube(?:\s+and)?\s+search(?:\s+for)?|(?:search\s+youtube|youtube\s+search)(?:\s+for)?)\s+(.+)$"
)
_WEB_YT_SEARCH_ON_RE = re.compile(
    r"^search(?:\s+for)?\s+(.+?)\s+(?:on|in)\s+youtube$"
)
_WEB_YT_PLAY_RE = re.compile(
    r"^play\s+(.+?)\s+on\s+youtube$"
)
_WEB_GOOGLE_SEARCH_RE = re.compile(
    r"^(?:(?:open|go\s+to|launch)\s+google(?:\s+and)?\s+search(?:\s+for)?|(?:search\s+(?:google|the\s+web|web)|google\s+search)(?:\s+for)?|google)\s+(.+)$"
)
_WEB_GOOGLE_SEARCH_ON_RE = re.compile(
    r"^search(?:\s+for)?\s+(.+?)\s+(?:on|in)\s+google$"
)
_WEB_SITE_OPEN_RE = re.compile(
    r"^(?:open|launch|go\s+to|visit)\s+(?:the\s+)?([a-z0-9 ]{2,30}?)(?:\s+(?:website|site|page))?$"
)
_WEB_DOMAIN_OPEN_RE = re.compile(
    r"^(?:open|go\s+to|visit)\s+(?:https?://)?([a-z0-9](?:[a-z0-9\-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9\-]{0,61}[a-z0-9])?)*\.(?:com|org|net|edu|gov|io|ai|dev|co|in|app|me|tv|gg|xyz)(?:/[A-Za-z0-9._~:/?#\[\]@!$&'()*+,;=%-]*)?)$",
    re.IGNORECASE,
)

_EXACT_ACTION_PATTERNS: Dict[str, Tuple[re.Pattern[str], ...]] = {
    "open_app": (
        re.compile(rf"^(?:(?:open|launch|start)\s+(?:the\s+)?)?{_APP_ALIAS_PATTERN}(?:\s+app)?$"),
    ),
    "app_control": (
        re.compile(rf"^(?:close|quit|exit)\s+(?:the\s+)?{_APP_ALIAS_PATTERN}(?:\s+app)?$"),
    ),
    "volume_control": (
        re.compile(r"^(?:mute|unmute)(?:\s+(?:the\s+)?(?:volume|audio|sound))?$"),
        re.compile(r"^(?:volume\s+(?:up|down)|louder|quieter)$"),
        re.compile(r"^(?:increase|raise|turn\s+up|decrease|lower|turn\s+down)\s+(?:the\s+)?(?:volume|audio|sound)(?:\s+by\s+\d{1,3}\s*%?)?$"),
        re.compile(r"^(?:set\s+)?(?:the\s+)?(?:volume|audio|sound)\s+(?:to\s+|at\s+)?\d{1,3}\s*%?$"),
        re.compile(r"^(?:check\s+volume|what(?:'s|\s+is)\s+(?:the\s+)?volume|volume\s+status)$"),
    ),
    "brightness_control": (
        re.compile(r"^(?:brightness\s+(?:up|down)|brighter|dimmer)$"),
        re.compile(r"^(?:increase|raise|turn\s+up|decrease|lower|turn\s+down)\s+(?:the\s+)?(?:screen\s+)?brightness(?:\s+by\s+\d{1,3}\s*%?)?$"),
        re.compile(r"^(?:set\s+)?(?:the\s+)?(?:screen\s+)?brightness\s+(?:to\s+|at\s+)?\d{1,3}\s*%?$"),
        re.compile(r"^(?:check\s+brightness|what(?:'s|\s+is)\s+(?:the\s+)?brightness|brightness\s+status)$"),
    ),
    "window_control": (
        re.compile(r"^(?:(?:open\s+)?new\s+tab|close\s+(?:this\s+|current\s+)?tab|(?:reopen|restore)\s+(?:closed\s+)?tab|(?:next|previous|prev|switch)\s+tab)$"),
        re.compile(r"^(?:minimize|maximize|restore|unmaximize|close)\s+(?:the\s+)?(?:current\s+|active\s+|this\s+)?window$"),
        re.compile(r"^(?:switch\s+window|next\s+window|alt\s+tab)$"),
    ),
    "press_keyboard_hotkey": (
        re.compile(r"^(?:show\s+desktop|minimize\s+all\s+windows|undo(?:\s+that)?|redo(?:\s+that)?|select\s+all|save(?:\s+file)?)$"),
    ),
    "scroll_desktop": (
        re.compile(r"^(?:scroll\s+(?:up|down)|page\s+(?:up|down))$"),
    ),
    "take_screenshot": (
        re.compile(r"^(?:(?:take|capture)\s+(?:a\s+)?screenshot|screenshot)$"),
    ),
    "system_status": (
        re.compile(r"^(?:(?:check\s+)?system\s+status|battery\s+status|cpu\s+usage|memory\s+usage)$"),
    ),
    "calculator_operation": (
        re.compile(r"^(?:calculate|compute|what(?:'s|\s+is))\s+[0-9\s+\-*/().%^]+$"),
    ),
    "open_folder": (
        re.compile(r"^(?:open|show|go\s+to)\s+(?:the\s+)?(?:downloads|documents|desktop|pictures|music|videos|workspace)(?:\s+folder)?$"),
    ),
    "list_folder": (
        re.compile(r"^(?:list|what\s+is\s+in)\s+(?:the\s+)?(?:downloads|documents|desktop|pictures|music|videos|workspace)(?:\s+folder)?$"),
    ),
    "open_file": (
        re.compile(
            r"^(?:open|show)\s+(?:the\s+)?(?:file\s+|document\s+)?[a-z0-9 _.\-]{1,80}\."
            r"(?:pdf|txt|md|csv|json|yaml|yml|log|doc|docx|xls|xlsx|ppt|pptx|rtf|odt|"
            r"png|jpg|jpeg|webp|bmp|gif|svg|mp4|mkv|avi|mov|webm|mp3|wav|flac|m4a|ogg|py|html|htm|css)$"
        ),
        re.compile(r"^(?:open|show)\s+(?:the\s+)?(?:file|document)\s+[a-z0-9 _.\-]{2,80}$"),
        re.compile(r"^(?:open|show)\s+(?:the\s+)?[a-z0-9 _.\-]{2,60}\s+(?:pdf|docx|doc|txt|csv|xlsx|pptx)$"),
    ),
    "clipboard_control": (
        re.compile(r"^(?:read|show|clear|empty)\s+(?:my\s+)?clipboard$"),
        re.compile(r"^(?:open\s+)?clipboard\s+history$"),
        re.compile(r"^(?:copy(?:\s+that|\s+selected|\s+selection)?|paste(?:\s+that|\s+clipboard)?)$"),
    ),
}

_WORD_NUMS = {
    "zero": "0", "ten": "10", "twenty": "20", "thirty": "30", "forty": "40",
    "fifty": "50", "sixty": "60", "seventy": "70", "eighty": "80", "ninety": "90",
    "one hundred": "100", "hundred": "100",
}

_SHELL_UNSAFE_CHARS_RE = re.compile(r"[\\/:*?\"<>|;&`$]")

_INSTALLED_APPS_LOCK = threading.Lock()
_INSTALLED_APPS_CACHE: Optional[Dict[str, str]] = None
_INSTALLED_APP_PATHS_CACHE: Dict[str, str] = {}


def _default_start_menu_dirs() -> Tuple[Path, ...]:
    dirs = []
    program_data = os.environ.get("ProgramData") or r"C:\ProgramData"
    app_data = os.environ.get("APPDATA") or ""
    p1 = Path(program_data) / "Microsoft" / "Windows" / "Start Menu" / "Programs"
    if p1.is_dir():
        dirs.append(p1)
    if app_data:
        p2 = Path(app_data) / "Microsoft" / "Windows" / "Start Menu" / "Programs"
        if p2.is_dir() and p2 not in dirs:
            dirs.append(p2)
    return tuple(dirs)


def _clean_shortcut_app_name(stem: str) -> str:
    """Normalize a Start Menu .lnk stem into a clean, safe application display name."""
    name = re.sub(r"\s*\((?:64-bit|32-bit|x64|x86|user|system)\)\s*$", "", str(stem or "").strip(), flags=re.I)
    name = " ".join(name.split()).strip(" -_")
    return name


def _scan_start_menu_entries(extra_dirs: Optional[Iterable[Path]] = None) -> Tuple[Dict[str, str], Dict[str, str]]:
    """Scan Windows Start Menu .lnk shortcuts into (display_map, path_map)."""
    roots = tuple(Path(d) for d in extra_dirs) if extra_dirs is not None else _default_start_menu_dirs()
    apps: Dict[str, str] = {}
    paths: Dict[str, str] = {}
    for root in roots:
        if not root.is_dir():
            continue
        try:
            for dirpath, _dirnames, filenames in os.walk(root):
                for fname in filenames:
                    if not fname.lower().endswith(".lnk"):
                        continue
                    display = _clean_shortcut_app_name(Path(fname).stem)
                    if not (2 <= len(display) <= 45):
                        continue
                    if _SHELL_UNSAFE_CHARS_RE.search(display) or "--" in display or " -" in display:
                        continue
                    key = display.lower()
                    # L1: Reject blocked shells anywhere in multi-word shortcut names (e.g. "Cygwin Terminal")
                    if key in _BLOCKED_REFLEX_APPS or any(tok in _BLOCKED_REFLEX_APPS for tok in key.split()):
                        continue
                    if any(skip in key for skip in _SKIP_SHORTCUT_KEYWORDS):
                        continue
                    if key not in apps:
                        apps[key] = display
                        paths[key] = str(Path(dirpath) / fname)
        except Exception:
            continue
    return apps, paths


def discover_installed_start_menu_apps(extra_dirs: Optional[Iterable[Path]] = None) -> Dict[str, str]:
    """Scan Windows Start Menu .lnk shortcuts into a {normalized_key: display_name} map.

    Runs in pure Python (no PowerShell/COM) and excludes shells, uninstallers, and docs shortcuts.
    """
    apps, _paths = _scan_start_menu_entries(extra_dirs=extra_dirs)
    return apps


def get_installed_apps_cache(force_refresh: bool = False) -> Dict[str, str]:
    """Return the thread-safe cached installed Start Menu apps mapping (scans outside lock — M3)."""
    global _INSTALLED_APPS_CACHE, _INSTALLED_APP_PATHS_CACHE
    with _INSTALLED_APPS_LOCK:
        if _INSTALLED_APPS_CACHE is not None and not force_refresh:
            return dict(_INSTALLED_APPS_CACHE)
    apps, paths = _scan_start_menu_entries()
    with _INSTALLED_APPS_LOCK:
        if _INSTALLED_APPS_CACHE is None or force_refresh:
            _INSTALLED_APPS_CACHE = apps
            _INSTALLED_APP_PATHS_CACHE = paths
        return dict(_INSTALLED_APPS_CACHE)


def resolve_installed_start_menu_shortcut(app_name: str) -> Optional[str]:
    """H4: Return the verified Start Menu .lnk path for an installed app if it exists safely under Start Menu."""
    key = " ".join(str(app_name or "").strip().lower().split())
    if not key or key in _BLOCKED_REFLEX_APPS or any(tok in _BLOCKED_REFLEX_APPS for tok in key.split()):
        return None
    get_installed_apps_cache()
    with _INSTALLED_APPS_LOCK:
        lnk = _INSTALLED_APP_PATHS_CACHE.get(key)
    if not lnk:
        return None
    p = Path(lnk)
    if not p.is_file() or p.suffix.lower() != ".lnk":
        return None
    try:
        resolved = p.resolve()
        for root in _default_start_menu_dirs():
            try:
                resolved.relative_to(root.resolve())
                return str(resolved)
            except ValueError:
                continue
    except Exception:
        return None
    return None


def refresh_installed_apps_cache(override_map: Optional[Dict[str, str]] = None) -> Dict[str, str]:
    """Refresh (or inject for tests) the installed Start Menu apps cache."""
    global _INSTALLED_APPS_CACHE, _INSTALLED_APP_PATHS_CACHE
    if override_map is not None:
        cleaned = {
            str(k).strip().lower(): str(v).strip()
            for k, v in override_map.items()
            if str(k).strip() and str(v).strip()
        }
        with _INSTALLED_APPS_LOCK:
            _INSTALLED_APPS_CACHE = cleaned
            _INSTALLED_APP_PATHS_CACHE = {}
            return dict(_INSTALLED_APPS_CACHE)
    apps, paths = _scan_start_menu_entries()
    with _INSTALLED_APPS_LOCK:
        _INSTALLED_APPS_CACHE = apps
        _INSTALLED_APP_PATHS_CACHE = paths
        return dict(_INSTALLED_APPS_CACHE)


def prewarm_installed_apps_cache_async() -> None:
    """Populate the Start Menu app cache on a lightweight daemon thread at startup."""
    def _worker() -> None:
        try:
            get_installed_apps_cache()
        except Exception:
            pass

    t = threading.Thread(target=_worker, name="nova-skycore-reflex-app-index", daemon=True)
    t.start()


def _normalize_reflex_input(text: str) -> str:
    raw = str(text or "").strip().lower()
    if not raw:
        return ""
    clean = " ".join(raw.split()).strip(" .,!?;:\"'")
    clean = re.sub(r"^(?:hey\s+nova|nova)[,\s]+", "", clean).strip()
    clean = re.sub(
        r"^(?:please|kindly|can\s+you(?:\s+please)?|could\s+you(?:\s+please)?|would\s+you(?:\s+please)?)[,\s]+",
        "",
        clean,
    ).strip()
    clean = clean.strip(" .,!?;:\"'")
    return clean


def _normalize_spoken_numbers(clean: str) -> str:
    out = clean
    for word, digit in sorted(_WORD_NUMS.items(), key=lambda kv: -len(kv[0])):
        out = re.sub(rf"\b{re.escape(word)}\b", digit, out)
    return out


def _strip_polite_prefix_preserve_case(text: str) -> str:
    clean = " ".join(str(text or "").strip().split()).strip(" .,!?;:\"'")
    clean = re.sub(r"^(?:hey\s+nova|nova)[,\s]+", "", clean, flags=re.I).strip()
    clean = re.sub(
        r"^(?:please|kindly|can\s+you(?:\s+please)?|could\s+you(?:\s+please)?|would\s+you(?:\s+please)?)[,\s]+",
        "",
        clean,
        flags=re.I,
    ).strip()
    return clean.strip(" .,!?;:\"'")


def _match_web_or_search_reflex(clean: str, raw_goal: str = "") -> Optional[Dict[str, Any]]:
    """Upgrade #2: Match safe, unambiguous direct website open or instant YouTube/Google search."""
    if not clean or "\n" in clean or ";" in clean:
        return None

    # 1. Instant YouTube search ("open YouTube [and] search for music", "search YouTube for lo-fi", "search music on YouTube")
    m_yt_s = _WEB_YT_OPEN_SEARCH_RE.fullmatch(clean) or _WEB_YT_SEARCH_ON_RE.fullmatch(clean)
    if m_yt_s:
        query = m_yt_s.group(1).strip(" .,!?;:\"'")
        if query and not _QUERY_MULTI_STEP_RE.search(query):
            return {
                "action": "play_youtube",
                "arguments": {"query": query, "action": "search"},
                "description": f"Search YouTube for '{query}'",
            }
        return None

    # 2. Instant Play on YouTube ("play lo-fi beats on YouTube")
    m_yt_p = _WEB_YT_PLAY_RE.fullmatch(clean)
    if m_yt_p:
        query = m_yt_p.group(1).strip(" .,!?;:\"'")
        if query and not _QUERY_MULTI_STEP_RE.search(query):
            return {
                "action": "play_youtube",
                "arguments": {"query": query, "action": "play"},
                "description": f"Play '{query}' on YouTube",
            }
        return None

    # 3. Instant Google / Web search ("search Google for Python", "open Google search for ...", "search ... on Google")
    # H3 + M5: Never hijack known apps/sites (including 'app'/'website' suffix) or installed Start Menu apps
    clean_strip_suffix = re.sub(r"\s+(?:app|website|site|page)$", "", clean).strip()
    if (
        not re.fullmatch(_APP_ALIAS_PATTERN, clean_strip_suffix)
        and clean_strip_suffix not in _KNOWN_WEB_SHORTCUTS
        and clean_strip_suffix not in get_installed_apps_cache()
    ):
        m_g = _WEB_GOOGLE_SEARCH_RE.fullmatch(clean) or _WEB_GOOGLE_SEARCH_ON_RE.fullmatch(clean)
        if m_g:
            query = m_g.group(1).strip(" .,!?;:\"'")
            if query and not _QUERY_MULTI_STEP_RE.search(query):
                return {
                    "action": "search_web",
                    "arguments": {"query": query},
                    "description": f"Search Google for '{query}'",
                }
            return None

    # 4. Direct domain opens ("open github.com", "open github.com/org/this-and-that")
    # L2: Checked before _MULTI_STEP_RE so URL paths/hosts containing 'and'/'plus' are allowed
    raw_clean = _strip_polite_prefix_preserve_case(raw_goal) if raw_goal else clean
    m_dom = _WEB_DOMAIN_OPEN_RE.fullmatch(raw_clean)
    if m_dom:
        domain_path = m_dom.group(1).strip()
        if domain_path and not any(ch.isspace() for ch in domain_path):
            host, sep, rest = domain_path.partition("/")
            normalized_target = f"{host.lower()}{sep}{rest}"
            return {
                "action": "open_url",
                "arguments": {"url": f"https://{normalized_target}"},
                "description": f"Open https://{normalized_target}",
            }

    # Remaining website opens must not contain multi-step or purpose clauses
    if _MULTI_STEP_RE.search(clean):
        return None

    # 5. Known website shortcuts ("open Gmail", "open GitHub", "open YouTube")
    m_site = _WEB_SITE_OPEN_RE.fullmatch(clean)
    if m_site:
        site_key = " ".join(m_site.group(1).split()).strip()
        hit = _KNOWN_WEB_SHORTCUTS.get(site_key)
        if hit is not None:
            url, label = hit
            return {
                "action": "open_url",
                "arguments": {"url": url},
                "description": f"Open {label}",
            }

    return None


def _match_dynamic_installed_app_reflex(clean: str) -> Optional[Dict[str, Any]]:
    """Upgrade #1: Match exact installed Start Menu apps for 0ms open_app execution."""
    m = _DYNAMIC_OPEN_APP_RE.fullmatch(clean)
    if not m:
        return None
    requested = " ".join(m.group(1).split()).strip().lower()
    if not requested or requested in _BLOCKED_REFLEX_APPS or any(tok in _BLOCKED_REFLEX_APPS for tok in requested.split()):
        return None

    installed = get_installed_apps_cache()
    display = installed.get(requested)
    if not display:
        return None
    return {
        "action": "open_app",
        "arguments": {"app": display},
        "description": f"Open {display} (installed app reflex)",
    }


def _validate_reflex_arguments(action_name: str, args: Dict[str, Any]) -> Tuple[bool, str]:
    """Stage 2 semantic argument validation (in addition to ACTION_SCHEMAS)."""
    if not isinstance(args, dict):
        return False, "Arguments must be a dict."

    if action_name == "open_app":
        app = str(args.get("app") or "").strip().lower()
        if not app or app in _BLOCKED_REFLEX_APPS or any(tok in _BLOCKED_REFLEX_APPS for tok in app.split()):
            return False, f"App '{app}' is blocked in Reflex."
        if _SHELL_UNSAFE_CHARS_RE.search(app) or "--" in app or " -" in app:
            return False, f"App '{app}' contains unsafe characters."
        if app in _SUPPORTED_REFLEX_APPS:
            return True, "ok"
        installed = get_installed_apps_cache()
        if app in installed:
            return True, "ok"
        return False, f"App '{app}' is not in the verified built-in or installed Start Menu Reflex list."

    if action_name == "app_control":
        act = str(args.get("action") or "").strip().lower()
        app = str(args.get("app") or "").strip().lower()
        if act != "close" or app not in _SUPPORTED_REFLEX_APPS:
            return False, f"Unsupported app_control reflex arguments: action={act!r}, app={app!r}."
        return True, "ok"

    if action_name in ("volume_control", "brightness_control"):
        act = str(args.get("action") or "").strip().lower()
        if act == "set":
            val = args.get("value")
            if isinstance(val, bool) or not isinstance(val, int) or not (0 <= val <= 100):
                return False, f"Invalid level value: {val!r}."
        elif act in ("up", "down", "increase", "decrease"):
            amt = args.get("amount")
            if amt is not None and (isinstance(amt, bool) or not isinstance(amt, int) or not (1 <= amt <= 100)):
                return False, f"Invalid delta amount: {amt!r}."
        elif act not in ("mute", "unmute", "get"):
            return False, f"Unsupported control action: {act!r}."
        return True, "ok"

    if action_name == "calculator_operation":
        expr = str(args.get("expression") or "").strip()
        if not expr or not any(ch.isdigit() for ch in expr) or not any(op in expr for op in "+-*/%^"):
            return False, "Incomplete or ambiguous calculator expression."
        return True, "ok"

    if action_name in ("open_folder", "list_folder"):
        path = str(args.get("path") or "").strip().lower()
        if path not in _SUPPORTED_REFLEX_FOLDERS:
            return False, f"Folder '{path}' is not a verified Reflex folder."
        return True, "ok"

    if action_name == "open_file":
        fpath = str(args.get("path") or "").strip()
        if not (1 <= len(fpath) <= 120) or _SHELL_UNSAFE_CHARS_RE.search(fpath):
            return False, f"Invalid reflex file path: {fpath!r}."
        low_p = fpath.lower()
        if any(
            low_p.endswith(ext)
            for ext in (
                ".exe", ".msi", ".msp", ".bat", ".cmd", ".com", ".ps1", ".psm1", ".vbs", ".vbe",
                ".js", ".jse", ".wsf", ".wsh", ".scr", ".pif", ".reg", ".hta", ".cpl", ".dll",
                ".sys", ".lnk", ".inf", ".jar", ".appx", ".msix",
            )
        ):
            return False, f"Blocked executable extension in open_file reflex: {fpath!r}."
        return True, "ok"

    if action_name == "window_control":
        act = str(args.get("action") or "").strip().lower()
        if act not in ("new_tab", "close_tab", "reopen_tab", "next_tab", "prev_tab", "minimize", "maximize", "restore", "close", "switch"):
            return False, f"Unsupported window_control action: {act!r}."
        return True, "ok"

    if action_name == "press_keyboard_hotkey":
        keys = str(args.get("keys") or "").strip().lower()
        if keys not in ("win+d", "ctrl+z", "ctrl+y", "ctrl+a", "ctrl+s"):
            return False, f"Unsupported reflex hotkey: {keys!r}."
        return True, "ok"

    if action_name == "scroll_desktop":
        direction = str(args.get("direction") or "").strip().lower()
        if direction not in ("up", "down"):
            return False, f"Invalid scroll direction: {direction!r}."
        return True, "ok"

    if action_name == "clipboard_control":
        act = str(args.get("action") or "").strip().lower()
        if act not in ("read", "clear", "history", "copy", "paste"):
            return False, f"Unsupported clipboard_control action: {act!r}."
        return True, "ok"

    if action_name == "open_url":
        url = str(args.get("url") or "").strip()
        if not (url.startswith("https://") or url.startswith("http://")) or len(url) > 500 or any(ch.isspace() for ch in url):
            return False, f"Invalid reflex URL: {url!r}."
        return True, "ok"

    if action_name == "search_web":
        query = str(args.get("query") or "").strip()
        if not (1 <= len(query) <= 200) or _QUERY_MULTI_STEP_RE.search(query):
            return False, "Invalid or multi-step search_web query."
        return True, "ok"

    if action_name == "play_youtube":
        query = str(args.get("query") or "").strip()
        act = str(args.get("action") or "").strip().lower()
        if not (1 <= len(query) <= 200) or act not in ("search", "play") or _QUERY_MULTI_STEP_RE.search(query):
            return False, "Invalid play_youtube reflex arguments."
        return True, "ok"

    return True, "ok"


def match_skycore_reflex(user_goal: str) -> Optional[SkyAction]:
    """Strict two-stage 1-Step Reflex Bypass matcher for SkyCore Ultra Mode.

    Returns a validated SkyAction ONLY when:
      1. Stage 1: The ENTIRE user command matches a single supported action (built-in
         command via match_offline_command(), verified installed Start Menu app, or
         instant direct website/search shortcut) with no stray multi-step clauses.
      2. Stage 2: All required arguments pass both ACTION_SCHEMAS (validate_proposed_action)
         and semantic argument validation.

    Returns None on any ambiguity, multi-step phrasing, or unknown target so SkyCore
    falls back cleanly to the full AI planner.
    """
    clean = _normalize_reflex_input(user_goal)
    if not clean:
        return None

    from nova_action_router import match_offline_command, validate_proposed_action

    candidate: Optional[Dict[str, Any]] = None
    num_norm = _normalize_spoken_numbers(clean)

    # Stage 1a: Instant Web & Search Shortcuts (Upgrade #2)
    web_candidate = _match_web_or_search_reflex(clean, raw_goal=user_goal)
    if web_candidate is not None:
        candidate = web_candidate
    else:
        # Stage 1b: Reject multi-sentence, compound, or purpose-clause requests upfront
        if _MULTI_STEP_RE.search(clean):
            return None

        # Stage 1c: Reuse Nova's existing deterministic command matcher with strict fullmatch
        offline_candidate = match_offline_command(clean)
        if isinstance(offline_candidate, dict):
            act_name_tmp = str(offline_candidate.get("action") or "").strip()
            patterns = _EXACT_ACTION_PATTERNS.get(act_name_tmp, ())
            if act_name_tmp in REFLEX_ALLOWED_ACTIONS and any(
                pat.fullmatch(num_norm) or pat.fullmatch(clean) for pat in patterns
            ):
                candidate = offline_candidate

        # Stage 1d: Dynamic Installed Start Menu App Reflex (Upgrade #1)
        if candidate is None:
            candidate = _match_dynamic_installed_app_reflex(clean)

    if not isinstance(candidate, dict):
        return None

    act_name = str(candidate.get("action") or "").strip()
    args = candidate.get("arguments")
    if act_name not in REFLEX_ALLOWED_ACTIONS or not isinstance(args, dict):
        return None

    # Stage 2a: Validate against centralized ACTION_SCHEMAS & DANGEROUS_PATTERNS
    valid_schema, _schema_reason = validate_proposed_action(candidate)
    if not valid_schema:
        return None

    # Stage 2b: Strict semantic argument validation (including raw numeric bounds before clamping)
    if act_name in ("volume_control", "brightness_control") and str(args.get("action") or "").strip().lower() == "set":
        m_raw_num = re.search(r"\b(\d+)\s*%?$", num_norm)
        if not m_raw_num:
            return None
        raw_val = int(m_raw_num.group(1))
        if not (0 <= raw_val <= 100) or raw_val != args.get("value"):
            return None

    valid_args, _arg_reason = _validate_reflex_arguments(act_name, args)
    if not valid_args:
        return None

    return SkyAction(
        action=act_name,
        arguments=dict(args),
        description=str(candidate.get("description") or f"Reflex: {act_name}"),
        high_risk_override=False,
    )


# Step 2: Strict allowlist of 100% reversible, standalone voice controls safe to fire on live Vosk partials
_INSTANT_STREAMING_PHRASES: FrozenSet[str] = frozenset({
    "scroll up", "scroll down", "page up", "page down",
    "mute volume", "mute audio", "mute sound",
    "unmute volume", "unmute audio", "unmute sound",
    "volume up", "volume down", "louder", "quieter",
    "brightness up", "brightness down", "brighter", "dimmer",
    "show desktop", "new tab", "next tab", "previous tab",
    "minimize window", "maximize window", "undo", "redo",
})
_NEGATION_PREFIX_RE = re.compile(r"\b(?:don'?t|do\s+not|not|never|no|wait|cancel)\b", re.IGNORECASE)


def match_streaming_instant_control(partial_text: str) -> Optional[SkyAction]:
    """Act-while-talking matcher for live Vosk partials (ONLY 100% reversible standalone controls).

    Never fires on 'open ...', multi-step phrases, or negated phrases ('don't mute').
    """
    raw = str(partial_text or "").strip().lower()
    if not raw or _NEGATION_PREFIX_RE.search(raw):
        return None
    clean = _normalize_reflex_input(raw)
    if clean not in _INSTANT_STREAMING_PHRASES:
        return None
    return match_skycore_reflex(clean)


__all__ = [
    "REFLEX_ALLOWED_ACTIONS",
    "discover_installed_start_menu_apps",
    "get_installed_apps_cache",
    "match_skycore_reflex",
    "match_streaming_instant_control",
    "prewarm_installed_apps_cache_async",
    "refresh_installed_apps_cache",
    "resolve_installed_start_menu_shortcut",
]
