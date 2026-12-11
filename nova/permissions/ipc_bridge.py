"""nova.permissions.ipc_bridge - Permission IPC bridge and hands-free voice approval.

Provides the permission callback used by tools to request user approval via the UI,
with support for hands-free voice approval while the conversational microphone is active.
"""
from __future__ import annotations

import json
import queue
import threading
import time
import uuid
from typing import Callable, Dict, List, Optional

from permissions import permissions, CATEGORIES, ALWAYS_PROMPT_CATEGORIES
from nova.audio.vosk_wake import get_vosk_model, create_vosk_recognizer, parse_voice_perm_decision, PERM_VOICE_GRAMMAR


# ---- Shared State ----------------------------------------------------------

_pending_perms: Dict[str, Dict] = {}
_pending_perms_lock = threading.Lock()
_perm_audio_queue = queue.Queue(maxsize=45)

_user_revoked_categories = set()
_ipc_loop_running = False


# ---- Voice Approval Helpers ------------------------------------------------

def _parse_voice_perm_decision_local(text: str) -> Optional[str]:
    """Strictly parse explicit, unambiguous spoken approval/denial when a permission request is waiting.
    - Rejects ambiguous single words like 'ok', 'okay', 'yes', 'sure', 'ahead', 'give', 'session'.
    - Defaults explicit approvals to 'allow_once'; requires explicit session phrasing for 'allow_session'.
    Returns 'allow_once', 'allow_session', 'deny', or None.
    """
    if not text:
        return None
    raw_low = text.lower().replace("’", "'")
    clean = " ".join(raw_low.replace("'", "").replace(",", " ").replace(".", " ").split())
    tokens = [t for t in clean.split() if t != "[unk]"]
    if not tokens:
        return None
    joined = " ".join(tokens)
    words = set(tokens)

    _refusals = {
        "deny", "denied", "disallow", "disallowed", "forbid", "forbidden",
        "refuse", "decline", "reject", "no", "nope", "nah", "cancel", "stop",
        "abort", "dont", "not", "never", "cannot", "cant", "wont", "wouldnt",
        "shouldnt", "couldnt", "didnt", "doesnt", "isnt", "arent", "hasnt",
        "havent", "hadnt", "mustnt", "neednt", "without",
    }
    import re as _re
    if (words & _refusals) or bool(_re.search(r"\b[a-z]+n't\b", raw_low)):
        return "deny"

    # A question or conditional is not consent, even if it contains a supported
    # phrase such as "allow once". ASR often omits punctuation, so check words too.
    _question_or_conditional_words = {
        "can", "could", "should", "would", "do", "does", "did", "is", "are",
        "am", "will", "may", "might", "what", "why", "how", "when", "where",
        "who", "whom", "which", "whether", "if",
    }
    if "?" in raw_low or words & _question_or_conditional_words:
        return None

    if any(p in joined for p in (
        "allow for this session", "allow for session", "allow session",
        "approve for this session", "approve for session", "grant for this session",
    )):
        return "allow_session"

    if any(p in joined for p in (
        "allow once", "allow this once", "allow this action", "just once",
        "approve once", "allow camera", "allow screen", "allow mouse", "allow keyboard",
        "grant permission", "give permission", "i give permission", "permission granted",
    )) or joined in ("allow", "approve"):
        return "allow_once"

    return None


_perm_voice_wait_lock = threading.Lock()


def _resolve_pending_perm_by_voice(decision: str, heard: str = "", target_req_id: str = "") -> bool:
    """Resolve a single eligible waiting permission request via voice (never broadcast to all pending prompts).
    For high-risk ALWAYS_PROMPT_CATEGORIES (file_delete, form_purchase, continuous_screen),
    NEVER grant 'allow_session' by voice — only explicit 'allow_once' or 'deny'.
    Returns True if a pending request was resolved, False otherwise.
    """
    with _pending_perms_lock:
        if target_req_id:
            candidates = [(target_req_id, _pending_perms[target_req_id])] if target_req_id in _pending_perms else []
        else:
            candidates = list(reversed(list(_pending_perms.items())))
        for req_id, info in candidates:
            if info.get("category") in ALWAYS_PROMPT_CATEGORIES and decision not in ("allow_once", "deny"):
                continue
            if not info["event"].is_set():
                info["decision"] = decision
                info["voice"] = True
                info["heard"] = str(heard or "").strip()
                info["event"].set()
                return True
    return False


def _wait_for_perm_with_voice(req_id: str, category: str, ev: threading.Event, timeout: float = 90.0,
                               mic_stream_state: Dict = None, emit_fn: Callable = None):
    """Waits for UI button click, or (while conversational mic is already active and Text Mode is NOT locked)
    explicit spoken 'Allow once' / 'Allow for this session' / 'Deny'.
    High-risk ALWAYS_PROMPT_CATEGORIES only accept 'allow_once' or 'deny' (never 'allow_session').

    Args:
        req_id: Request ID
        category: Permission category
        ev: Event to wait on
        timeout: Timeout in seconds
        mic_stream_state: Reference to the microphone stream state dict
        emit_fn: Callback for emitting events
    """
    # Never open a hidden/temporary microphone stream when conversational mic is OFF or Text Mode is active!
    if mic_stream_state is None:
        mic_stream_state = {}
    if not mic_stream_state.get("active") or mic_stream_state.get("text_mode_locked"):
        if not ev.wait(timeout=timeout):
            if emit_fn:
                emit_fn("perm_timeout", id=req_id)
        return

    if not _perm_voice_wait_lock.acquire(blocking=False):
        if not ev.wait(timeout=timeout):
            if emit_fn:
                emit_fn("perm_timeout", id=req_id)
        return
    try:
        _wait_for_perm_with_voice_locked(req_id, category, ev, timeout, mic_stream_state, emit_fn)
    finally:
        _perm_voice_wait_lock.release()


def _wait_for_perm_with_voice_locked(req_id: str, category: str, ev: threading.Event, timeout: float,
                                     mic_stream_state: Dict, emit_fn: Callable):
    model = get_vosk_model()
    recognizer = None
    if model is not None:
        try:
            import vosk
            recognizer = vosk.KaldiRecognizer(model, 16000, PERM_VOICE_GRAMMAR)
        except Exception:
            recognizer = None

    # Settle window so trailing user speech ("Yes.") or speaker echo from Nova doesn't auto-close the popup
    ev.wait(timeout=0.65)
    if ev.is_set():
        return

    while not _perm_audio_queue.empty():
        try:
            _perm_audio_queue.get_nowait()
        except Exception:
            break

    deadline = time.monotonic() + timeout
    last_partial = ""
    partial_since = 0.0

    def _is_safe_partial(text: str) -> bool:
        # Only allow multi-word unambiguous phrases on unfinalized partials to prevent 1-word noise misfires
        toks = [t for t in str(text or "").strip().split() if t != "[unk]"]
        return len(toks) >= 2

    while not ev.is_set() and time.monotonic() < deadline:
        if recognizer is None or not mic_stream_state.get("active") or mic_stream_state.get("text_mode_locked"):
            ev.wait(timeout=0.2)
            continue
        try:
            data = _perm_audio_queue.get(timeout=0.05)
        except queue.Empty:
            if last_partial and _is_safe_partial(last_partial) and (time.monotonic() - partial_since) >= 0.60:
                dec = _parse_voice_perm_decision_local(last_partial)
                if dec and _resolve_pending_perm_by_voice(dec, heard=last_partial, target_req_id=req_id):
                    if emit_fn:
                        emit_fn("perm_voice_resolved", id=req_id, category=category, decision=dec, heard=last_partial)
                    if ev.is_set():
                        break
                    last_partial = ""
            continue

        if mic_stream_state.get("speaking"):
            continue

        if recognizer.AcceptWaveform(data):
            res = json.loads(recognizer.Result() or "{}")
            heard_txt = res.get("text", "").strip()
            dec = _parse_voice_perm_decision_local(heard_txt)
            if dec and _resolve_pending_perm_by_voice(dec, heard=heard_txt, target_req_id=req_id):
                if emit_fn:
                    emit_fn("perm_voice_resolved", id=req_id, category=category, decision=dec, heard=heard_txt)
                if ev.is_set():
                    break
            last_partial = ""
        else:
            part = json.loads(recognizer.PartialResult() or "{}")
            p_text = part.get("partial", "").strip()
            if p_text != last_partial:
                last_partial = p_text
                partial_since = time.monotonic()
            elif p_text and _is_safe_partial(p_text) and (time.monotonic() - partial_since) >= 0.60:
                dec = _parse_voice_perm_decision_local(p_text)
                if dec and _resolve_pending_perm_by_voice(dec, heard=p_text, target_req_id=req_id):
                    if emit_fn:
                        emit_fn("perm_voice_resolved", id=req_id, category=category, decision=dec, heard=p_text)
                    if ev.is_set():
                        break
                    last_partial = ""

    if not ev.is_set():
        if emit_fn:
            emit_fn("perm_timeout", id=req_id)


# ---- Permission Callback ---------------------------------------------------

def _ipc_perm_callback(category: str, action_desc: str, details: dict) -> str:
    """Invoked whenever a visual, file, or desktop control tool requests permission.
    Strictly fail-closed: requires explicit user approval via the live UI IPC loop.
    Never silently grants permissions in non-TTY scripts or via environment variables.

    This function must be registered with permissions.set_prompt_callback()
    """
    always_prompt = category in ALWAYS_PROMPT_CATEGORIES
    if not always_prompt and permissions.is_granted(category) and category not in _user_revoked_categories:
        return "session"

    # Fail-closed when no live UI IPC session is running (tests must inject an explicit mock prompt_callback)
    global _ipc_loop_running
    if not _ipc_loop_running:
        return "deny"

    req_id = uuid.uuid4().hex[:8]
    ev = threading.Event()
    with _pending_perms_lock:
        _pending_perms[req_id] = {"event": ev, "decision": "deny", "category": category, "voice": False}

    if emit_fn is not None:
        emit_fn("state", v="waiting_approval")
        emit_fn("perm_request", id=req_id, category=category, desc=action_desc, details=details or {})

    # Import here to avoid circular import
    from nova.audio.sensitivity import MicStreamState as _mic_stream_state
    _wait_for_perm_with_voice(req_id, category, ev, timeout=90.0, mic_stream_state=_mic_stream_state, emit_fn=emit_fn)

    with _pending_perms_lock:
        entry = _pending_perms.pop(req_id, {})
    decision = str(entry.get("decision", "deny")).lower().strip()
    if decision in ("session", "allow_session") and not always_prompt:
        _user_revoked_categories.discard(category)
        permissions.grant_session(category)
        if emit_fn:
            emit_fn("perm_sync", active=permissions.get_status())
    if entry.get("voice"):
        heard_note = f", heard: '{entry.get('heard')}'" if entry.get("heard") else ""
        if emit_fn:
            emit_fn("perm_notification", category=category, decision=decision, desc=f"{action_desc} ({decision} by voice{heard_note})")
    return decision


def set_ipc_loop_running(running: bool):
    """Set whether the IPC loop is running (affects fail-closed behavior)."""
    global _ipc_loop_running
    _ipc_loop_running = running


def set_emit_callback(fn: Callable):
    """Set the emit callback function for IPC events."""
    global emit_fn
    emit_fn = fn


# ---- Module State ----------------------------------------------------------

emit_fn: Optional[Callable] = None


__all__ = [
    "_ipc_perm_callback",
    "_wait_for_perm_with_voice",
    "_resolve_pending_perm_by_voice",
    "_parse_voice_perm_decision_local",
    "set_ipc_loop_running",
    "set_emit_callback",
    "_perm_audio_queue",
    "_pending_perms",
    "_pending_perms_lock",
    "_user_revoked_categories",
    "_ipc_loop_running",
]