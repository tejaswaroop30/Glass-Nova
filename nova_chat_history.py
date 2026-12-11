r"""Local Persistent Chat History store for Glass Nova.

Stores conversations atomically in %APPDATA%\PC_Complete_Assistant\chat_history.json
with automatic secret redaction, search, multi-session switching, and safe fallbacks.
"""

from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import uuid


MAX_SESSIONS = 50
MAX_MESSAGES_PER_SESSION = 300
_SECRET_REDACT_RE = re.compile(r"\bAIza[0-9A-Za-z_-]{20,}\b")


def get_chat_history_path() -> Path:
    appdata = os.environ.get("APPDATA")
    if appdata:
        base = Path(appdata) / "PC_Complete_Assistant"
    else:
        base = Path.home() / ".pc_complete_assistant"
    return base / "chat_history.json"


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _redact_secrets(text: str) -> str:
    raw = str(text or "")
    try:
        from permissions import redact_sensitive_text
        raw = redact_sensitive_text(raw)
    except Exception:
        pass
    return _SECRET_REDACT_RE.sub("[REDACTED_API_KEY]", raw)


def _make_title(messages: list[dict]) -> str:
    for m in messages:
        if m.get("role") in ("you", "voice"):
            raw = " ".join(str(m.get("text") or "").strip().split())
            if raw:
                return (raw[:44] + "…") if len(raw) > 45 else raw
    return "New Chat"


def _normalize_entries(entries: list[dict]) -> list[dict]:
    cleaned: list[dict] = []
    for e in entries[-MAX_MESSAGES_PER_SESSION:]:
        if not isinstance(e, dict):
            continue
        role = str(e.get("role") or "").strip()
        text = _redact_secrets(str(e.get("text") or "")).strip()
        if role in ("you", "voice", "model", "error") and text:
            cleaned.append({"role": role, "text": text})
    return cleaned


class ChatHistoryStore:
    """Manages local multi-session chat history with atomic JSON persistence."""

    def __init__(self, path: Path | str | None = None):
        self.path = Path(path) if path is not None else get_chat_history_path()
        self.sessions: list[dict] = []
        self.active_session_id: str = ""
        self.load()

    def _new_session_dict(self) -> dict:
        now = _now_iso()
        return {
            "id": uuid.uuid4().hex[:10],
            "title": "New Chat",
            "created_at": now,
            "updated_at": now,
            "messages": [],
        }

    def load(self) -> None:
        self.sessions = []
        self.active_session_id = ""
        if self.path.is_file():
            try:
                from nova_dpapi import load_protected_json
                raw = load_protected_json(self.path)
                if isinstance(raw, dict):
                    loaded = raw.get("sessions")
                    if isinstance(loaded, list):
                        for item in loaded[:MAX_SESSIONS]:
                            if not isinstance(item, dict) or not item.get("id"):
                                continue
                            msgs = _normalize_entries(item.get("messages") or [])
                            title = str(item.get("title") or "").strip() or _make_title(msgs)
                            self.sessions.append({
                                "id": str(item["id"]),
                                "title": title,
                                "created_at": str(item.get("created_at") or _now_iso()),
                                "updated_at": str(item.get("updated_at") or _now_iso()),
                                "messages": msgs,
                            })
                    self.active_session_id = str(raw.get("active_session_id") or "")
            except Exception:
                self.sessions = []
                self.active_session_id = ""

        if not self.sessions:
            s = self._new_session_dict()
            self.sessions = [s]
            self.active_session_id = s["id"]
        elif not any(s["id"] == self.active_session_id for s in self.sessions):
            self.active_session_id = self.sessions[0]["id"]

    def save(self) -> bool:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            payload = {
                "version": 1,
                "active_session_id": self.active_session_id,
                "sessions": self.sessions[:MAX_SESSIONS],
            }
            from nova_dpapi import dump_protected_json
            dump_protected_json(self.path, payload, indent=2)
            return True
        except Exception:
            return False

    def get_active_session(self) -> dict:
        for s in self.sessions:
            if s["id"] == self.active_session_id:
                return s
        s = self._new_session_dict()
        self.sessions.insert(0, s)
        self.active_session_id = s["id"]
        return s

    def get_active_entries(self) -> list[dict]:
        """Return UI-compatible chat_entries list for the active session."""
        return [
            {"role": m["role"], "text": m["text"], "open": False}
            for m in self.get_active_session().get("messages", [])
        ]

    def update_active_entries(self, entries: list[dict], persist: bool = True) -> dict:
        s = self.get_active_session()
        msgs = _normalize_entries(entries)
        s["messages"] = msgs
        s["title"] = _make_title(msgs)
        s["updated_at"] = _now_iso()
        # Move active session to top when it has messages
        if msgs and self.sessions and self.sessions[0]["id"] != s["id"]:
            self.sessions = [s] + [x for x in self.sessions if x["id"] != s["id"]]
        self.sessions = self.sessions[:MAX_SESSIONS]
        if persist:
            self.save()
        return s

    def create_session(self, persist: bool = True) -> dict:
        # Reuse existing empty active session to avoid cluttering history with blank chats
        cur = self.get_active_session()
        if not cur.get("messages"):
            return cur
        s = self._new_session_dict()
        self.sessions.insert(0, s)
        self.sessions = self.sessions[:MAX_SESSIONS]
        self.active_session_id = s["id"]
        if persist:
            self.save()
        return s

    def select_session(self, session_id: str, persist: bool = True) -> list[dict]:
        for s in self.sessions:
            if s["id"] == session_id:
                self.active_session_id = s["id"]
                if persist:
                    self.save()
                return self.get_active_entries()
        return self.get_active_entries()

    def clear_active_session(self, persist: bool = True) -> None:
        s = self.get_active_session()
        s["messages"] = []
        s["title"] = "New Chat"
        s["updated_at"] = _now_iso()
        if persist:
            self.save()

    def clear_all(self, persist: bool = True) -> None:
        s = self._new_session_dict()
        self.sessions = [s]
        self.active_session_id = s["id"]
        if persist:
            self.save()

    def search_sessions(self, query: str) -> list[dict]:
        q = str(query or "").strip().lower()
        if not q:
            return list(self.sessions)
        out: list[dict] = []
        for s in self.sessions:
            if q in str(s.get("title") or "").lower():
                out.append(s)
                continue
            if any(q in str(m.get("text") or "").lower() for m in s.get("messages", [])):
                out.append(s)
        return out
