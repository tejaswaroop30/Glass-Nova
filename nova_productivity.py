r"""Daily Productivity Pack for Glass Nova v1.4.0-beta:
- Smart Daily Briefing (date/time, pending tasks, PC health, optional Google Calendar .ics events)
- Meeting / Class Notes -> Clean Summary, Action Items, Gmail Follow-Up & Calendar Event
- Zero-OAuth Gmail Quick-Compose & Google Calendar Event URL builders (HTTPS-only, SSRF-safe)
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
import ipaddress
import json
import os
from pathlib import Path
import re
import socket
from urllib.parse import quote, urlparse
from urllib.request import Request, urlopen
import webbrowser


MAX_ICS_BYTES = 2 * 1024 * 1024  # 2 MB safety cap


def get_productivity_config_path() -> Path:
    appdata = os.environ.get("APPDATA")
    if appdata:
        base = Path(appdata) / "PC_Complete_Assistant"
    else:
        base = Path.home() / ".pc_complete_assistant"
    return base / "productivity_config.json"


def load_calendar_ics_url(config_path: Path | None = None) -> str:
    p = config_path or get_productivity_config_path()
    if not p.is_file():
        return ""
    try:
        from nova_dpapi import load_protected_json
        data = load_protected_json(p)
        if isinstance(data, dict):
            return str(data.get("calendar_ics_url") or "").strip()
        return ""
    except Exception:
        return ""


def save_calendar_ics_url(url: str, config_path: Path | None = None) -> tuple[bool, str]:
    clean = str(url or "").strip()
    if clean and not is_safe_ics_url(clean):
        return False, "Calendar URL must be a valid public HTTPS .ics link (e.g., from Google Calendar settings)."
    p = config_path or get_productivity_config_path()
    try:
        from nova_dpapi import dump_protected_json, load_protected_json
        p.parent.mkdir(parents=True, exist_ok=True)
        existing = {}
        if p.is_file():
            try:
                loaded = load_protected_json(p)
                if isinstance(loaded, dict):
                    existing = loaded
            except Exception:
                existing = {}
        existing["calendar_ics_url"] = clean
        dump_protected_json(p, existing, indent=2)
        return True, "Calendar link saved." if clean else "Calendar link cleared."
    except Exception as exc:
        return False, f"Could not save calendar settings: {exc}"


def is_safe_ics_url(url: str) -> bool:
    """Validate that an ICS feed URL is strictly HTTPS and does not target localhost/private IPs."""
    raw = str(url or "").strip()
    if not raw or len(raw) > 2048 or any(c in raw for c in ("\r", "\n", " ")):
        return False
    try:
        parsed = urlparse(raw)
    except Exception:
        return False
    if parsed.scheme.lower() != "https":
        return False
    if parsed.port not in (None, 443):
        return False
    host = (parsed.hostname or "").strip().lower()
    if not host or host in ("localhost", "127.0.0.1", "::1") or host.endswith(".local"):
        return False
    try:
        ip = ipaddress.ip_address(host)
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved:
            return False
    except ValueError:
        pass
    return True


def _resolve_host_is_public(host: str) -> bool:
    try:
        infos = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
        for info in infos:
            ip = ipaddress.ip_address(info[4][0])
            if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast:
                return False
        return bool(infos)
    except Exception:
        return False


def build_gmail_compose_url(to: str = "", subject: str = "", body: str = "") -> str:
    """Build an official HTTPS Gmail web compose URL with pre-filled To, Subject, and Body."""
    params = ["view=cm", "fs=1"]
    if str(to or "").strip():
        params.append(f"to={quote(str(to).strip(), safe='')}")
    if str(subject or "").strip():
        params.append(f"su={quote(str(subject).strip()[:200], safe='')}")
    if str(body or "").strip():
        params.append(f"body={quote(str(body).strip()[:3500], safe='')}")
    return "https://mail.google.com/mail/?" + "&".join(params)


def open_gmail_compose(to: str = "", subject: str = "", body: str = "") -> tuple[bool, str]:
    url = build_gmail_compose_url(to=to, subject=subject, body=body)
    try:
        webbrowser.open(url, new=2)
        return True, "Opened Gmail compose in your browser."
    except Exception as exc:
        return False, f"Could not open Gmail: {exc}"


def build_google_calendar_event_url(
    title: str,
    start_dt: datetime | None = None,
    end_dt: datetime | None = None,
    details: str = "",
    location: str = "",
) -> str:
    """Build an official HTTPS Google Calendar template URL pre-filled with event details."""
    clean_title = str(title or "").strip() or "Glass Nova Event"
    if start_dt is None:
        now = datetime.now()
        start_dt = (now + timedelta(hours=1)).replace(minute=0, second=0, microsecond=0)
    if end_dt is None or end_dt <= start_dt:
        end_dt = start_dt + timedelta(hours=1)
    fmt = "%Y%m%dT%H%M%S"
    dates_str = f"{start_dt.strftime(fmt)}/{end_dt.strftime(fmt)}"
    params = [
        "action=TEMPLATE",
        f"text={quote(clean_title[:200], safe='')}",
        f"dates={dates_str}",
    ]
    if str(details or "").strip():
        params.append(f"details={quote(str(details).strip()[:2000], safe='')}")
    if str(location or "").strip():
        params.append(f"location={quote(str(location).strip()[:200], safe='')}")
    return "https://calendar.google.com/calendar/render?" + "&".join(params)


def open_google_calendar_event(
    title: str,
    start_dt: datetime | None = None,
    end_dt: datetime | None = None,
    details: str = "",
    location: str = "",
) -> tuple[bool, str]:
    url = build_google_calendar_event_url(
        title=title,
        start_dt=start_dt,
        end_dt=end_dt,
        details=details,
        location=location,
    )
    try:
        webbrowser.open(url, new=2)
        return True, f"Opened Google Calendar for '{title}'."
    except Exception as exc:
        return False, f"Could not open Google Calendar: {exc}"


def _unfold_ics_lines(ics_text: str) -> list[str]:
    out: list[str] = []
    for raw_line in str(ics_text or "").replace("\r\n", "\n").splitlines():
        if raw_line.startswith((" ", "\t")) and out:
            out[-1] += raw_line[1:]
        else:
            out.append(raw_line)
    return out


def _parse_ics_date(val: str) -> tuple[date | None, str]:
    raw = str(val or "").strip()
    m_dt = re.match(r"^(\d{4})(\d{2})(\d{2})T(\d{2})(\d{2})(\d{2})?(Z)?$", raw, re.IGNORECASE)
    if m_dt:
        y, mo, d, hh, mm = map(int, m_dt.groups()[:5])
        ss = int(m_dt.group(6) or 0)
        is_utc = bool(m_dt.group(7))
        try:
            if is_utc:
                dt = datetime(y, mo, d, hh, mm, ss, tzinfo=timezone.utc).astimezone()
            else:
                dt = datetime(y, mo, d, hh, mm, ss)
            return dt.date(), dt.strftime("%I:%M %p").lstrip("0")
        except ValueError:
            return None, ""
    m_d = re.match(r"^(\d{4})(\d{2})(\d{2})$", raw)
    if m_d:
        y, mo, d = map(int, m_d.groups())
        try:
            return date(y, mo, d), "All day"
        except ValueError:
            return None, ""
    return None, ""


def parse_ics_events_for_date(ics_text: str, target_date: date | None = None) -> list[dict]:
    """Parse VEVENT entries matching target_date from an ICS calendar string."""
    want = target_date or date.today()
    events: list[dict] = []
    in_event = False
    in_alarm = False
    cur: dict[str, str] = {}
    for line in _unfold_ics_lines(ics_text):
        up = line.strip().upper()
        if up == "BEGIN:VEVENT":
            in_event = True
            in_alarm = False
            cur = {}
            continue
        if up == "END:VEVENT":
            if in_event:
                ev_date, ev_time = _parse_ics_date(cur.get("DTSTART", ""))
                summary = cur.get("SUMMARY", "").replace("\\,", ",").replace("\\n", " ").strip()
                if ev_date == want and summary:
                    events.append({"time": ev_time or "Today", "title": summary})
            in_event = False
            in_alarm = False
            cur = {}
            continue
        if in_event:
            if up == "BEGIN:VALARM":
                in_alarm = True
                continue
            if up == "END:VALARM":
                in_alarm = False
                continue
            if not in_alarm and ":" in line:
                key_part, val_part = line.split(":", 1)
                key = key_part.split(";", 1)[0].strip().upper()
                if key in ("DTSTART", "SUMMARY"):
                    cur[key] = val_part.strip()
    def _event_sort_key(e: dict):
        t = str(e.get("time") or "")
        if t == "All day":
            return (0, 0, 0)
        m_t = re.match(r"^(\d{1,2}):(\d{2})\s*(AM|PM)$", t.strip(), re.I)
        if m_t:
            hh, mm, ap = int(m_t.group(1)) % 12, int(m_t.group(2)), m_t.group(3).upper()
            if ap == "PM":
                hh += 12
            return (1, hh, mm)
        return (2, 0, 0)

    events.sort(key=_event_sort_key)
    return events[:12]


def fetch_ics_events_today(ics_url: str, timeout: float = 5.0) -> tuple[list[dict], str]:
    """Safely fetch and parse today's events from a public HTTPS read-only .ics URL."""
    clean = str(ics_url or "").strip()
    if not clean:
        return [], ""
    if not is_safe_ics_url(clean):
        return [], "Invalid calendar URL (must be HTTPS)."
    host = (urlparse(clean).hostname or "").strip()
    if not _resolve_host_is_public(host):
        return [], "Blocked private/local calendar host."
    try:
        from urllib.request import HTTPRedirectHandler, ProxyHandler, build_opener

        class _SafeICSRedirectHandler(HTTPRedirectHandler):
            def redirect_request(self, req, fp, code, msg, headers, newurl):
                if not is_safe_ics_url(newurl):
                    raise ValueError("Blocked unsafe redirect URL.")
                rhost = (urlparse(newurl).hostname or "").strip()
                if not _resolve_host_is_public(rhost):
                    raise ValueError("Blocked redirect to private/local host.")
                return super().redirect_request(req, fp, code, msg, headers, newurl)

        opener = build_opener(ProxyHandler({}), _SafeICSRedirectHandler)
        req = Request(clean, headers={"User-Agent": "GlassNova/2.0.0-beta"})
        with opener.open(req, timeout=timeout) as resp:
            raw = resp.read(MAX_ICS_BYTES + 1)
        if len(raw) > MAX_ICS_BYTES:
            return [], "Calendar feed exceeded 2 MB safety limit."
        text = raw.decode("utf-8", errors="replace")
        return parse_ics_events_for_date(text, date.today()), ""
    except Exception as exc:
        return [], f"Could not refresh calendar ({type(exc).__name__})."


def get_system_health_summary() -> str:
    try:
        import psutil
        cpu = psutil.cpu_percent(interval=0.1)
        ram = psutil.virtual_memory().percent
        parts = [f"CPU {cpu:.0f}%", f"RAM {ram:.0f}%"]
        batt = psutil.sensors_battery()
        if batt is not None:
            plug = "charging" if batt.power_plugged else "on battery"
            parts.append(f"Battery {batt.percent:.0f}% ({plug})")
        return " • ".join(parts)
    except Exception:
        return "System status ready"


def build_daily_briefing(
    tasks: list[dict] | None = None,
    calendar_events: list[dict] | None = None,
    calendar_error: str = "",
    system_summary: str = "",
    now: datetime | None = None,
) -> str:
    """Generate a concise, friendly Smart Daily Briefing string."""
    dt = now or datetime.now()
    hour = dt.hour
    if hour < 12:
        greet = "Good morning!"
    elif hour < 17:
        greet = "Good afternoon!"
    else:
        greet = "Good evening!"

    lines = [
        f"{greet} Today is {dt.strftime('%A, %B %d, %Y')} ({dt.strftime('%I:%M %p').lstrip('0')}).",
    ]

    # Calendar events
    evs = list(calendar_events or [])
    if evs:
        lines.append(f"\nToday's Calendar ({len(evs)}):")
        for ev in evs[:6]:
            lines.append(f"• {ev.get('time', 'Today')} — {ev.get('title', 'Event')}")
    elif calendar_error:
        lines.append(f"\nCalendar: {calendar_error}")

    # Pending tasks
    active_tasks = [t for t in (tasks or []) if str(t.get("status", "active")) == "active"]
    if active_tasks:
        lines.append(f"\nPending Tasks ({len(active_tasks)}):")
        for t in active_tasks[:6]:
            title = str(t.get("title") or "Untitled task").strip()
            due = str(t.get("due_at") or "").strip()
            lines.append(f"• {title}" + (f" (Due: {due})" if due else ""))
    else:
        lines.append("\nPending Tasks: None — your task list is clear!")

    sys_txt = system_summary or get_system_health_summary()
    lines.append(f"\nPC Health: {sys_txt}")
    return "\n".join(lines)


@dataclass
class MeetingNotesResult:
    ok: bool
    title: str = "Meeting / Class Follow-Up"
    summary_bullets: list[str] = field(default_factory=list)
    action_items: list[str] = field(default_factory=list)
    email_subject: str = ""
    email_body: str = ""
    calendar_title: str = ""
    error: str = ""


_ACTION_HINT_RE = re.compile(
    r"\b(todo|to-do|action|submit|send|finish|prepare|review|fix|update|call|email|schedule|complete|bring|study|read|meet|deadline|due|by tomorrow|by friday|by monday)\b",
    re.IGNORECASE,
)


def process_meeting_notes(raw_notes: str, title_hint: str = "") -> MeetingNotesResult:
    """Turn rough meeting or class notes into clean summary bullets, action items, and a ready-to-send email."""
    text = str(raw_notes or "").strip()
    if not text:
        return MeetingNotesResult(ok=False, error="Please paste some meeting or class notes first.")

    # Split into clean non-empty lines/sentences
    raw_lines = [ln.strip(" -•*\t") for ln in text.splitlines() if ln.strip(" -•*\t")]
    if len(raw_lines) == 1:
        raw_lines = [s.strip() for s in re.split(r"(?<=[.!?])\s+", raw_lines[0]) if s.strip()]

    title = str(title_hint or "").strip()
    if not title:
        first = raw_lines[0] if raw_lines else "Meeting Notes"
        title = (first[:46] + "…") if len(first) > 48 else first

    summary: list[str] = []
    actions: list[str] = []
    for ln in raw_lines[:200]:
        clean = " ".join(ln.split())
        if not clean:
            continue
        if _ACTION_HINT_RE.search(clean) and len(actions) < 8:
            item = re.sub(r"^(?:todo|to-do|action\s*item)\s*[:\-]\s*", "", clean, flags=re.IGNORECASE).strip()
            if item and item not in actions:
                actions.append(item[:140])
        if len(summary) < 6:
            summary.append(clean[:180])

    if not actions and summary:
        actions.append(f"Follow up on: {summary[0][:100]}")

    email_subject = f"Follow-up & Summary: {title}"
    body_lines = [
        "Hi everyone,",
        "",
        f"Here is a quick summary from {title}:",
        "",
        "Key Points:",
    ]
    for b in summary[:5]:
        body_lines.append(f"- {b}")
    body_lines.append("")
    body_lines.append("Action Items:")
    for a in actions[:6]:
        body_lines.append(f"- [ ] {a}")
    body_lines.append("")
    body_lines.append("Best regards,")

    return MeetingNotesResult(
        ok=True,
        title=title,
        summary_bullets=summary,
        action_items=actions,
        email_subject=email_subject,
        email_body="\n".join(body_lines),
        calendar_title=f"Follow-up: {title}",
    )


def try_handle_productivity_command(text: str, list_tasks_fn=None) -> str | None:
    """Deterministic handler for Daily Briefing, Google Calendar, and Gmail commands (Online & Offline)."""
    raw_orig = re.sub(r"[?!.,]+$", "", str(text or "").strip()).strip()
    raw_clean = raw_orig.lower()
    if raw_clean in (
        "good morning", "good morning nova", "daily briefing", "morning briefing",
        "my briefing", "today's briefing", "todays briefing", "give me my daily briefing",
    ):
        tasks = []
        if callable(list_tasks_fn):
            try:
                t_res = list_tasks_fn()
                if isinstance(t_res, dict) and t_res.get("ok"):
                    tasks = t_res.get("tasks", []) or []
            except Exception:
                pass
        ics_url = load_calendar_ics_url()
        offline_only = False
        try:
            from screen_agent import is_offline_mode
            offline_only = is_offline_mode()
        except Exception:
            offline_only = False
        cal_evs, cal_err = (
            ([], "Calendar refresh skipped in Offline Mode.")
            if (ics_url and offline_only)
            else (fetch_ics_events_today(ics_url, timeout=4.0) if ics_url else ([], ""))
        )
        return build_daily_briefing(tasks=tasks, calendar_events=cal_evs, calendar_error=cal_err)

    m_cal = re.match(
        r"^(?:add to (?:google )?calendar|schedule on (?:google )?calendar|create calendar event)\s+(.+)$",
        raw_orig,
        flags=re.IGNORECASE,
    )
    if m_cal:
        ev_title = m_cal.group(1).strip()
        _ok, cal_msg = open_google_calendar_event(title=ev_title)
        return cal_msg

    m_mail = re.match(
        r"^(?:draft|compose|open)\s+(?:a\s+)?(?:gmail|email)(?:\s+(?:about|subject)\s+(.+))?$",
        raw_orig,
        flags=re.IGNORECASE,
    )
    if m_mail:
        subj = (m_mail.group(1) or "").strip()
        _ok, m_msg = open_gmail_compose(subject=subj)
        return m_msg

    return None
