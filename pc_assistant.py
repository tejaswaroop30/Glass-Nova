"""Nova backend - ONE persistent Gemini Live session shared by voice and typed chat.

Run by ui.py as a child process, or standalone in a terminal.
Protocol (all UTF-8, one item per line):
  UI -> backend (stdin, JSON):   {"cmd":"text","text":"hello"} | {"cmd":"mic_start"} | {"cmd":"mic_stop"}
                                 {"cmd":"wake_greet"} | {"cmd":"voice_output","on":true} | {"cmd":"shutdown"}
                                 {"cmd":"perm_response",...} | {"cmd":"perm_revoke",...} | {"cmd":"gesture_control",...}
  backend -> UI (stdout):        lines starting with @@NOVA@@ followed by a JSON event
"""
import os, sys, asyncio, socket, json, threading, uuid, time, queue
from pathlib import Path

for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

from dotenv import load_dotenv
from google import genai
from google.genai import types

try:
    import sounddevice as sd
    _SD_ERROR = ""
except Exception as _e:
    sd = None
    _SD_ERROR = f"{type(_e).__name__}: {_e}"

from tools import (
    open_app, open_file, open_url, search_web, play_youtube, open_folder, system_status,
    take_screenshot, type_text, press_key, hotkey, click_mouse,
    calculator_operation, write_text_file, read_text_file,
    volume_control, brightness_control, window_control, app_control,
    mouse_control, clipboard_control, create_folder, list_folder, rename_file, copy_file, move_file, delete_file,
    memory_control, task_control
)
from nova.permissions import permissions, CATEGORIES, ALWAYS_PROMPT_CATEGORIES, _ipc_perm_callback, set_emit_callback, set_ipc_loop_running
from nova.workflows import _request_step_approval_from_ui, set_emit_callback as set_workflow_emit_callback
from screen_agent import analyze_screen
from document_agent import analyze_document
from video_agent import analyze_video
from desktop_agent import (
    click_element,
    skip_youtube_ad,
    close_browser_tab,
    control_youtube_video,
    type_text_into_ui,
    write_in_notepad,
    press_keyboard_hotkey,
    scroll_desktop,
)
from hand_gesture import gesture_manager
from media_ducking import ducker
from nova_action_router import NovaActionRouter, ApprovedActionBroker, match_offline_command, OFFLINE_VOICE_PHRASES
from nova.tools.validation import validate_proposed_action, ACTION_SCHEMAS
from nova.tools.schemas import SYSTEM, TOOL_DEFS, schema
from nova.tools.dispatcher import TOOLS, _normalize_tool_result
from nova_walkthrough import Walkthrough, WalkthroughStep, walkthrough_from_plan
from nova_workflows import (
    Workflow,
    WorkflowStep,
    WorkflowRecorder,
    WorkflowStore,
    WorkflowPlayer,
    ALLOWLISTED_WORKFLOW_ACTIONS,
    instantiate_template,
)
from nova_offline_ai import ConversationContextManager, OfflineCapabilityManager, OllamaClient
from nova_local_knowledge import knowledge_store, local_knowledge_control, run_safe_python, search_local_files
from nova_offline_agent import OfflineAgent
from nova_voice_control import VOICE_CONTROL_PHRASES, VoiceControlState, match_voice_control_command

HERE = (
    Path(getattr(sys, "_MEIPASS", Path(sys.executable).resolve().parent))
    if getattr(sys, "frozen", False)
    else Path(__file__).resolve().parent
)
USER_DATA_DIR = Path(os.environ.get("APPDATA") or Path.home()) / "PC_Complete_Assistant"
WORKFLOWS_DIR = USER_DATA_DIR / "workflows"
workflow_recorder = WorkflowRecorder(allowed_actions=ALLOWLISTED_WORKFLOW_ACTIONS)
workflow_store = WorkflowStore(WORKFLOWS_DIR)
_active_walkthrough: Walkthrough | None = None
_active_workflow_player: WorkflowPlayer | None = None
_workflow_replay_lock = threading.Lock()


def _load_nova_dotenv() -> None:
    """Load user-scoped %APPDATA% .env first (preserved across upgrades), then app-local .env as fallback."""
    load_dotenv(USER_DATA_DIR / ".env", override=False)
    load_dotenv(HERE / ".env", override=False)


_load_nova_dotenv()
API_KEY = os.getenv("GEMINI_API_KEY")
DEFAULT_LIVE_MODEL = "gemini-2.5-flash-native-audio-preview"
LIVE_MODEL_FALLBACKS = (
    "gemini-2.5-flash-native-audio-preview",
    "gemini-2.5-flash-native-audio-preview-09-2025",
    "gemini-2.0-flash-live-001",
    "gemini-2.0-flash-exp",
)
MODEL = (os.getenv("MODEL") or DEFAULT_LIVE_MODEL).strip()


def get_live_models() -> list[str]:
    """Return ordered Gemini Live model candidates: user-configured MODEL first, followed by verified fallbacks."""
    candidates: list[str] = []
    env_m = (os.getenv("MODEL") or MODEL or "").strip()
    for m in (env_m, *LIVE_MODEL_FALLBACKS):
        if m and m not in candidates:
            candidates.append(m)
    return candidates

MARK = "@@NOVA@@"
_EMIT_LOCK = threading.Lock()
IS_TTY = sys.stdin.isatty() if hasattr(sys.stdin, "isatty") else False


def emit(ev_type: str, **kwargs):
    """Thread-safe structured event prefixed with @@NOVA@@ for ui.py consumption."""
    line = MARK + json.dumps({"t": ev_type, **kwargs}, ensure_ascii=False, default=str)
    with _EMIT_LOCK:
        try:
            sys.stdout.write(line + "\n")
            sys.stdout.flush()
        except Exception:
            pass


client = genai.Client(api_key=API_KEY) if API_KEY else None

CLOUDY_BRIDGE_HOST = "127.0.0.1"
CLOUDY_BRIDGE_PORT = 47631
_cloudy_warned = False


def _notify_cloudy_state(state: str):
    """Send NOVA's real playback state to the local Cloudy companion."""
    global _cloudy_warned
    if state not in ("speaking", "idle", "listening", "thinking", "waiting_approval", "executing", "paused", "error"):
        return
    mapped = "thinking" if state in ("waiting_approval", "executing") else ("idle" if state in ("paused", "error") else state)
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as bridge:
            bridge.sendto(mapped.encode("ascii"), (CLOUDY_BRIDGE_HOST, CLOUDY_BRIDGE_PORT))
    except OSError as exc:
        if not _cloudy_warned:
            _cloudy_warned = True
            emit("log", text=f"[cloudy] state bridge unavailable: {exc}")


# ---- Step approval IPC bridge (for Workflow Replay & Action Broker) ----
from nova.workflows.ipc import (
    _pending_step_approvals,
    _pending_step_approvals_lock,
)
set_workflow_emit_callback(emit)


# ---- Permission prompt callback bridge (UI IPC + Hands-Free Voice Approval) ----
_pending_perms = {}
_pending_perms_lock = threading.Lock()
_perm_audio_queue = queue.Queue(maxsize=45)

import nova_audio
from nova_audio import (
    AudioPlayer,
    MIC_NOISE_GATE_RMS,
    _check_near_field_barge_in,
    _gate_rms_to_sensitivity,
    _is_mic_muted_for_echo,
    _is_self_echo_transcription,
    _mic_stream_state,
    _pcm16_rms,
    _sensitivity_to_gate_rms,
    mic_sensitivity_control,
    set_audio_emit_callback,
    set_mic_sensitivity,
)
set_audio_emit_callback(emit)
from nova.audio.owner_voice_lock import get_owner_voice_lock as _get_owner_voice_lock
from nova.audio.gemini_stt import (
    MIN_AUDIO_BYTES as _STT_MIN_AUDIO_BYTES,
    is_likely_noise_transcript as _is_likely_noise_transcript,
    normalize_voice_transcript as _normalize_voice_transcript,
    transcribe_pcm16_with_gemini as _transcribe_pcm16_with_gemini,
)
from nova.audio.whisper_stt import (
    transcribe_pcm16_with_whisper as _transcribe_pcm16_with_whisper,
)

_vosk_model = None
_vosk_lock = threading.Lock()

PERM_VOICE_GRAMMAR = json.dumps([
    "allow", "allow once", "just once", "approve", "approve once",
    "allow for this session", "allow for session", "allow session",
    "grant permission", "give permission", "i give permission", "permission granted",
    "allow camera", "allow screen", "allow mouse", "allow keyboard",
    "deny", "deny permission", "disallow", "cancel", "reject", "dont allow", "do not allow",
    "[unk]"
])


def _get_vosk_model():
    # H8: Delegate to shared retryable nova.audio.vosk_wake.get_vosk_model() (no duplicate 120MB load or permanent latch)
    try:
        from nova.audio.vosk_wake import get_vosk_model as _shared_get_vosk
        return _shared_get_vosk()
    except Exception as e:
        emit("log", text=f"[Voice Permission] Vosk model unavailable: {e}")
        return None


def _parse_voice_perm_decision(text: str):
    """Strictly parse explicit, unambiguous spoken approval/denial when a permission request is waiting.
    - Rejects ambiguous single words like 'ok', 'okay', 'yes', 'sure', 'ahead', 'give', 'session'.
    - Defaults explicit approvals to 'allow_once'; requires explicit session phrasing for 'allow_session'."""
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
                emit("perm_voice_resolved", id=req_id, category=info.get("category", ""), decision=decision, heard=info["heard"])
                return True
    return False


def _wait_for_perm_with_voice(req_id: str, category: str, ev: threading.Event, timeout: float = 90.0):
    """Waits for UI button click, or (while conversational mic is already active and Text Mode is NOT locked)
    explicit spoken 'Allow once' / 'Allow for this session' / 'Deny'.
    High-risk ALWAYS_PROMPT_CATEGORIES only accept 'allow_once' or 'deny' (never 'allow_session')."""
    # Never open a hidden/temporary microphone stream when conversational mic is OFF or Text Mode is active!
    if not _mic_stream_state.get("active") or _mic_stream_state.get("text_mode_locked"):
        if not ev.wait(timeout=timeout):
            emit("perm_timeout", id=req_id)
        return

    model = _get_vosk_model()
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

    deadline = time.monotonic() + timeout
    last_partial = ""
    partial_since = 0.0

    def _is_safe_partial(text: str) -> bool:
        # Only allow multi-word unambiguous phrases on unfinalized partials to prevent 1-word noise misfires
        toks = [t for t in str(text or "").strip().split() if t != "[unk]"]
        return len(toks) >= 2

    # Serialize access to the shared _perm_audio_queue so concurrent permission waiters never corrupt each other's PCM stream
    acquired_voice = False
    while not ev.is_set() and time.monotonic() < deadline:
        if not acquired_voice:
            acquired_voice = _perm_voice_wait_lock.acquire(timeout=0.1)
            if not acquired_voice:
                ev.wait(timeout=0.1)
                continue
            while not _perm_audio_queue.empty():
                try:
                    _perm_audio_queue.get_nowait()
                except Exception:
                    break
        try:
            perm_pcm_ring = collections.deque(maxlen=40)

            def _perm_voice_speaker_allowed() -> bool:
                try:
                    ovl = _get_owner_voice_lock()
                    ovl.reload_from_disk(only_if_changed=True)
                    if not ovl.enabled:
                        return True
                    vres = ovl.verify_pcm16(b"".join(perm_pcm_ring))
                    if not vres.accepted:
                        emit(
                            "log",
                            text=(
                                f"[Owner Voice Lock] Blocked unverified speaker on permission prompt "
                                f"({vres.reason}, sim={vres.similarity:.2f}/{vres.threshold:.2f})."
                            ),
                        )
                        return False
                    return True
                except Exception:
                    return False

            while not ev.is_set() and time.monotonic() < deadline:
                if recognizer is None or not _mic_stream_state.get("active") or _mic_stream_state.get("text_mode_locked"):
                    ev.wait(timeout=0.2)
                    continue
                try:
                    data = _perm_audio_queue.get(timeout=0.05)
                except queue.Empty:
                    if last_partial and _is_safe_partial(last_partial) and (time.monotonic() - partial_since) >= 0.60:
                        dec = _parse_voice_perm_decision(last_partial)
                        if dec and _perm_voice_speaker_allowed():
                            _resolve_pending_perm_by_voice(dec, heard=last_partial, target_req_id=req_id)
                            if ev.is_set():
                                break
                            last_partial = ""
                    continue

                if _mic_stream_state.get("speaking"):
                    continue

                perm_pcm_ring.append(data)

                if recognizer.AcceptWaveform(data):
                    res = json.loads(recognizer.Result() or "{}")
                    heard_txt = res.get("text", "").strip()
                    dec = _parse_voice_perm_decision(heard_txt)
                    if dec and _perm_voice_speaker_allowed():
                        _resolve_pending_perm_by_voice(dec, heard=heard_txt, target_req_id=req_id)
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
                        dec = _parse_voice_perm_decision(p_text)
                        if dec and _perm_voice_speaker_allowed():
                            _resolve_pending_perm_by_voice(dec, heard=p_text, target_req_id=req_id)
                            if ev.is_set():
                                break
                            last_partial = ""
        finally:
            if acquired_voice:
                _perm_voice_wait_lock.release()
                acquired_voice = False
        break

    if not ev.is_set():
        emit("perm_timeout", id=req_id)


_user_revoked_categories = set()
_ipc_loop_running = False


def _ipc_perm_callback(category: str, action_desc: str, details: dict) -> str:
    """Invoked whenever a visual, file, or desktop control tool requests permission.
    Strictly fail-closed: requires explicit user approval via the live UI IPC loop.
    Never silently grants permissions in non-TTY scripts or via environment variables."""
    always_prompt = category in ALWAYS_PROMPT_CATEGORIES
    if not always_prompt and permissions.is_granted(category) and category not in _user_revoked_categories:
        return "session"

    # Fail-closed when no live UI IPC session is running (tests must inject an explicit mock prompt_callback)
    if not _ipc_loop_running:
        return "deny"

    req_id = uuid.uuid4().hex[:8]
    ev = threading.Event()
    with _pending_perms_lock:
        _pending_perms[req_id] = {"event": ev, "decision": "deny", "category": category, "voice": False}

    emit("state", v="waiting_approval")
    emit("perm_request", id=req_id, category=category, desc=action_desc, details=details or {})
    _wait_for_perm_with_voice(req_id, category, ev, timeout=90.0)

    with _pending_perms_lock:
        entry = _pending_perms.pop(req_id, {})
    decision = str(entry.get("decision", "deny")).lower().strip()
    if decision in ("session", "allow_session") and not always_prompt:
        _user_revoked_categories.discard(category)
        permissions.grant_session(category)
        emit("perm_sync", active=permissions.get_status())
    if entry.get("voice"):
        heard_note = f", heard: '{entry.get('heard')}'" if entry.get("heard") else ""
        emit("perm_notification", category=category, decision=decision, desc=f"{action_desc} ({decision} by voice{heard_note})")
    return decision


permissions.set_prompt_callback(_ipc_perm_callback)


def parse_bulk_permission_voice_command(text: str) -> str:
    """Detect explicit direct user requests to grant or revoke all session permissions.
    Returns 'grant_all', 'revoke_all', or ''. Never invoked by AI model tool calls."""
    import re
    raw = str(text or "").strip().lower()
    if not raw:
        return ""
    clean = " ".join(raw.split()).strip(" .,!?;:\"'")
    clean = re.sub(r"^(?:hey\s+nova|nova)[,\s]+", "", clean).strip()
    clean = re.sub(r"^(?:please|kindly|can\s+you(?:\s+please)?|could\s+you(?:\s+please)?|would\s+you(?:\s+please)?)[,\s]+", "", clean).strip()
    _GRANT_ALL = {
        "grant all permissions",
        "grant all permission",
        "grant all session permissions",
        "give all permissions",
        "give all permission",
        "give me all permissions",
        "give nova all permissions",
        "give permission for all",
        "give permissions for all",
        "allow all permissions",
        "allow all permission",
        "enable all permissions",
        "enable all permission",
        "unlock all permissions",
    }
    _REVOKE_ALL = {
        "revoke all permissions",
        "revoke all permission",
        "revoke all active permissions",
        "remove all permissions",
        "clear all permissions",
        "clear permissions",
        "disable all permissions",
    }
    if clean in _GRANT_ALL:
        return "grant_all"
    if clean in _REVOKE_ALL:
        return "revoke_all"
    return ""


def grant_all_session_permissions_user(source: str = "ui") -> dict:
    """User-initiated one-step grant of all standard session permissions (excluding ALWAYS_PROMPT high-risk categories)."""
    targets = [c for c in CATEGORIES.keys() if c not in ALWAYS_PROMPT_CATEGORIES]
    for t in targets:
        _user_revoked_categories.discard(t)
        permissions.grant_session(t)
    emit("perm_sync", active=permissions.get_status())
    cats_str = ", ".join(CATEGORIES.get(c, {}).get("title", c) for c in targets)
    emit("log", text=f"[Permission] User granted all standard session permissions via {source}: {cats_str}.")
    return {
        "ok": True,
        "verified": True,
        "granted": targets,
        "message": (
            f"Granted all standard session permissions ({cats_str}). "
            "High-risk actions (file deletion, app installs, purchases) still ask before running."
        ),
    }


def manage_permission(action: str, category: str = "screen_view", scope: str = "session"):
    """
    Manage Nova permissions (status / revoke / UI-confirmed grant).
    Actions: 'status', 'revoke', 'grant' (grant ALWAYS requires explicit trusted UI confirmation;
    AI models are blocked from self-granting permissions).
    """
    act = action.lower().strip()
    cat = category.lower().strip()
    if act in ("grant", "allow", "yes", "enable"):
        targets = [t for t in permissions._resolve_categories(cat) if t not in ALWAYS_PROMPT_CATEGORIES]
        if not targets:
            return {
                "ok": False,
                "verified": False,
                "permission_denied": True,
                "message": (
                    f"Cannot bulk-grant '{category}'. High-risk permissions (file deletion, purchases, continuous screen) "
                    "always require per-action UI confirmation."
                ),
            }
        granted = []
        for t in targets:
            if permissions.request_permission(t, f"Grant permission for '{CATEGORIES.get(t, {}).get('title', t)}'"):
                _user_revoked_categories.discard(t)
                granted.append(t)
        emit("perm_sync", active=permissions.get_status())
        if not granted:
            return {
                "ok": False,
                "verified": False,
                "permission_denied": True,
                "message": f"Permission grant for '{category}' was denied or requires explicit UI confirmation.",
            }
        cats_str = ", ".join(CATEGORIES.get(c, {}).get("title", c) for c in granted)
        emit("log", text=f"[Permission] User confirmed '{cats_str}'.")
        return {
            "ok": True,
            "verified": True,
            "message": f"Permission for {cats_str} has been granted.",
            "granted": granted
        }
    elif act in ("revoke", "deny", "disable"):
        if cat in ("all", "everything"):
            _user_revoked_categories.update(CATEGORIES.keys())
            permissions.revoke_all()
            emit("perm_sync", active=permissions.get_status())
            emit("log", text="[Voice Permission] Revoked all session permissions.")
            return {"ok": True, "verified": True, "message": "All session permissions have been revoked."}
        else:
            targets = permissions._resolve_categories(cat)
            if not targets:
                return {"ok": False, "verified": False, "message": f"Unknown permission category '{category}'."}
            for target in targets:
                _user_revoked_categories.add(target)
                permissions.revoke(target)
            cats_str = ", ".join(CATEGORIES.get(t, {}).get("title", t) for t in targets)
            emit("perm_sync", active=permissions.get_status())
            emit("log", text=f"[Voice Permission] Revoked '{cats_str}'.")
            return {"ok": True, "verified": True, "message": f"Permission for '{cats_str}' has been revoked."}
    elif act in ("status", "check", "list"):
        st = permissions.get_status()
        active = [CATEGORIES.get(k, {}).get("title", k) for k, v in st.items() if v]
        if active:
            return {"ok": True, "verified": True, "message": f"Currently active permissions: {', '.join(active)}."}
        return {"ok": True, "verified": True, "message": "No active permissions currently granted."}
    return {"ok": False, "verified": False, "message": f"Unknown permission action '{action}'."}


def _on_gesture_state_change(state: str):
    emit("gesture", status=state)
    emit("indicator", kind="gesture", active=(state in ("starting", "running")))


gesture_manager._on_state_change = _on_gesture_state_change


def hand_gesture_control(action: str = "start", show_preview: bool = True):
    """
    Control the Hand Gesture Mouse Controller via webcam.
    Requires BOTH explicit 'media_access' (webcam) AND 'mouse_keyboard' (cursor control) permissions.
    """
    act = (action or "start").lower().strip()
    if act in ("start", "on", "enable", "turn_on", "turn on", "open", "activate"):
        if not permissions.request_permission("media_access", "Access webcam for Hand Gesture Mouse Control"):
            return {"ok": False, "verified": False, "permission_denied": True, "message": "Webcam (media_access) permission was denied."}
        if not permissions.request_permission("mouse_keyboard", "Control mouse cursor via hand gestures"):
            return {"ok": False, "verified": False, "permission_denied": True, "message": "Mouse & keyboard permission was denied."}
        emit("perm_sync", active=permissions.get_status())
        return gesture_manager.start(show_preview=show_preview)
    elif act in ("stop", "off", "disable", "turn_off", "turn off", "close", "quit", "deactivate"):
        return gesture_manager.stop()
    elif act == "pause":
        return gesture_manager.pause()
    elif act in ("resume", "unpause", "continue"):
        if not gesture_manager.is_running:
            if not permissions.request_permission("media_access", "Access webcam for Hand Gesture Mouse Control"):
                return {"ok": False, "verified": False, "permission_denied": True, "message": "Webcam (media_access) permission was denied."}
            if not permissions.request_permission("mouse_keyboard", "Control mouse cursor via hand gestures"):
                return {"ok": False, "verified": False, "permission_denied": True, "message": "Mouse & keyboard permission was denied."}
            emit("perm_sync", active=permissions.get_status())
        return gesture_manager.resume()
    elif act == "toggle":
        if gesture_manager.is_running:
            return gesture_manager.stop()
        if not permissions.request_permission("media_access", "Access webcam for Hand Gesture Mouse Control"):
            return {"ok": False, "verified": False, "permission_denied": True, "message": "Webcam (media_access) permission was denied."}
        if not permissions.request_permission("mouse_keyboard", "Control mouse cursor via hand gestures"):
            return {"ok": False, "verified": False, "permission_denied": True, "message": "Mouse & keyboard permission was denied."}
        emit("perm_sync", active=permissions.get_status())
        return gesture_manager.start(show_preview=show_preview)
    elif act in ("hide_preview", "hide"):
        return gesture_manager.set_preview(False)
    elif act in ("show_preview", "show"):
        return gesture_manager.set_preview(True)
    elif act in ("status", "check"):
        return gesture_manager.get_status()
    return {"ok": False, "message": f"Unknown hand_gesture_control action '{action}'."}


def nova_control(action: str):
    """Control Nova herself: minimize, close/exit Nova, or toggle/show/hide the floating companion bot or hand gesture control."""
    act = action.lower().strip()
    if "gesture" in act or "hand" in act:
        if "off" in act or "stop" in act or "disable" in act:
            return hand_gesture_control("stop")
        elif "pause" in act:
            return hand_gesture_control("pause")
        elif "resume" in act:
            return hand_gesture_control("resume")
        return hand_gesture_control("start")
    if act in ("close", "exit", "quit", "shutdown"):
        emit("ui_cmd", action="close")
        return {"ok": True, "verified": True, "message": "Closing Nova."}
    elif act in ("minimize", "hide"):
        emit("ui_cmd", action="minimize")
        return {"ok": True, "verified": True, "message": "Minimized Nova to tray."}
    elif "floating" in act or "bot" in act or "companion" in act or act == "toggle_bot":
        if "on" in act or "show" in act or "enable" in act or "open" in act:
            emit("ui_cmd", action="show_floating_bot")
            return {"ok": True, "verified": True, "message": "Turned on floating companion bot."}
        elif "off" in act or "hide" in act or "disable" in act:
            emit("ui_cmd", action="hide_floating_bot")
            return {"ok": True, "verified": True, "message": "Turned off floating companion bot."}
        else:
            emit("ui_cmd", action="toggle_floating_bot")
            return {"ok": True, "verified": True, "message": "Toggled floating companion bot."}
    return {"ok": False, "verified": False, "message": f"Unknown action: {action}"}


def point_at_screen(question: str = "What is this region on my screen and how do I use it?") -> dict:
    """Trigger the user-driven screen-region pointing selector in the UI after checking screen_view permission."""
    q = (question or "What is this region on my screen and how do I use it?").strip()
    if not permissions.request_permission("screen_view", f"Select and analyze a screen region: '{q}'"):
        return {
            "ok": False,
            "verified": False,
            "permission_denied": True,
            "message": "Screen access permission was not approved.",
        }
    emit("point_at_screen", question=q)
    return {
        "ok": True,
        "verified": True,
        "message": "Opened the screen region selector. Drag a rectangle around the area you want me to analyze, or press Escape to cancel.",
    }


def _parse_walkthrough_json_steps(raw: str) -> list[dict] | None:
    if not raw:
        return None
    import re
    cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw.strip(), flags=re.IGNORECASE | re.DOTALL).strip()
    m = re.search(r"\{[\s\S]*\}", cleaned)
    if not m:
        return None
    try:
        parsed = json.loads(m.group(0))
        steps = parsed.get("steps") if isinstance(parsed, dict) else None
        if isinstance(steps, list) and steps:
            return steps
    except Exception:
        return None
    return None


def _generate_walkthrough_steps_via_ai(goal: str) -> list[dict]:
    """Ask Gemini (online) or local Ollama (offline) for ordered guidance-only walkthrough steps."""
    from screen_agent import get_vision_models, get_active_window_title
    active_win = get_active_window_title()
    sys_inst = (
        "You are Nova's step-by-step guided walkthrough planner for Windows 11. "
        "Generate a concise sequence of 3 to 6 ordered walkthrough steps that teach the user how to perform the requested task themselves. "
        "Walkthroughs are guidance-only: the user performs all clicks and typing. "
        "Return ONLY valid JSON as an object: "
        '{"title": str, "steps": [{"title": str, "instruction": str, "target_label": str | null, "caution": str | null}]}. '
        "If a specific visible button or menu item should be highlighted via UI Automation, put its exact label in 'target_label'; otherwise null."
    )
    prompt = f"User goal: {goal}\nCurrently active window: {active_win}"
    if client is not None:
        for m_name in get_vision_models():
            try:
                resp = client.models.generate_content(
                    model=m_name,
                    contents=[types.Part.from_text(text=prompt)],
                    config=types.GenerateContentConfig(
                        system_instruction=sys_inst,
                        temperature=0.2,
                        max_output_tokens=750,
                    ),
                )
                steps = _parse_walkthrough_json_steps(resp.text or "")
                if steps:
                    return steps
            except Exception as e:
                emit("log", text=f"[Walkthrough] Gemini model '{m_name}' failed: {type(e).__name__}: {e}")
                continue

    # Offline fallback: try local Ollama if running with an installed model
    try:
        if offline_ollama.is_available(timeout=0.8) and offline_ollama.select_best_model(vision=False):
            ol_res = offline_ollama.chat(
                messages=[
                    {"role": "system", "content": sys_inst},
                    {"role": "user", "content": prompt},
                ],
                temperature=0.2,
                num_ctx=4096,
            )
            if ol_res.get("ok"):
                steps = _parse_walkthrough_json_steps(ol_res.get("content", ""))
                if steps:
                    return steps
    except Exception as e:
        emit("log", text=f"[Walkthrough] Local Ollama fallback failed: {type(e).__name__}: {e}")

    emit("log", text="[Walkthrough] Neither Gemini nor local Ollama is available; using offline generic walkthrough template.")
    return [
        {
            "title": "Step 1: Open the target application or menu",
            "instruction": f"Locate the main window or menu needed for: {goal}.",
            "target_label": None,
            "caution": "Offline generic guidance (start Ollama or connect to Gemini for AI-tailored steps).",
        },
        {
            "title": "Step 2: Locate the relevant setting or control",
            "instruction": "Navigate to the specific section or toolbar button and review the options shown on screen.",
            "target_label": None,
            "caution": "Review any changes carefully before confirming.",
        },
        {
            "title": "Step 3: Complete the action",
            "instruction": "Perform the click or input yourself, then click Next or Stop when finished.",
            "target_label": None,
            "caution": None,
        },
    ]


def _serialize_walkthrough(wt: Walkthrough | None) -> dict:
    if wt is None or not wt.active or wt.current is None:
        return {"active": False, "paused": False, "title": wt.title if wt else "", "step": None, "index": 0, "total": 0}
    cur = wt.current
    idx, total = wt.progress
    target_rect = None
    if cur.target_label:
        try:
            from desktop_agent import find_element_rect_via_uia
            target_rect = find_element_rect_via_uia(cur.target_label)
        except Exception:
            target_rect = None
    return {
        "active": wt.active,
        "paused": getattr(wt, "paused", False),
        "title": wt.title,
        "index": idx,
        "total": total,
        "step": {
            "title": cur.title,
            "instruction": cur.instruction,
            "target_label": cur.target_label,
            "target_rect": list(target_rect) if target_rect else None,
            "caution": cur.caution,
        },
    }


def walkthrough_control(action: str = "start", goal: str = "", steps: list = None) -> dict:
    """Control guided walkthrough mode (guidance-only; never clicks or types).
    Actions: 'start', 'next', 'back', 'pause', 'resume', 'stop', 'status'."""
    global _active_walkthrough
    act = (action or "start").strip().lower()
    if act in ("start", "begin", "create", "show"):
        clean_goal = (goal or "Guided walkthrough").strip()
        raw_steps = steps if (isinstance(steps, list) and steps) else _generate_walkthrough_steps_via_ai(clean_goal)
        _active_walkthrough = walkthrough_from_plan(clean_goal, raw_steps)
        state = _serialize_walkthrough(_active_walkthrough)
        emit("walkthrough_state", **state)
        cur = _active_walkthrough.current
        return {
            "ok": True,
            "verified": True,
            "walkthrough": state,
            "message": f"Started walkthrough '{clean_goal}' (Step 1/{len(_active_walkthrough.steps)}: {cur.title} — {cur.instruction}).",
        }
    if _active_walkthrough is None:
        return {"ok": False, "verified": False, "message": "No walkthrough is currently active."}
    if act in ("next", "forward"):
        step = _active_walkthrough.next()
        state = _serialize_walkthrough(_active_walkthrough)
        emit("walkthrough_state", **state)
        if step is None:
            return {"ok": True, "verified": True, "walkthrough": state, "message": "Walkthrough completed."}
        idx, total = _active_walkthrough.progress
        return {"ok": True, "verified": True, "walkthrough": state, "message": f"Step {idx}/{total}: {step.title} — {step.instruction}"}
    if act in ("back", "prev", "previous"):
        step = _active_walkthrough.back()
        state = _serialize_walkthrough(_active_walkthrough)
        emit("walkthrough_state", **state)
        if step is None:
            return {"ok": True, "verified": True, "walkthrough": state, "message": "Already at the beginning of the walkthrough."}
        idx, total = _active_walkthrough.progress
        return {"ok": True, "verified": True, "walkthrough": state, "message": f"Step {idx}/{total}: {step.title} — {step.instruction}"}
    if act == "pause":
        _active_walkthrough.pause()
        state = _serialize_walkthrough(_active_walkthrough)
        emit("walkthrough_state", **state)
        return {"ok": True, "verified": True, "walkthrough": state, "message": "Walkthrough paused."}
    if act in ("resume", "unpause"):
        _active_walkthrough.resume()
        state = _serialize_walkthrough(_active_walkthrough)
        emit("walkthrough_state", **state)
        return {"ok": True, "verified": True, "walkthrough": state, "message": "Walkthrough resumed."}
    if act in ("stop", "end", "cancel", "close"):
        _active_walkthrough.stop()
        state = _serialize_walkthrough(_active_walkthrough)
        emit("walkthrough_state", **state)
        return {"ok": True, "verified": True, "walkthrough": state, "message": "Walkthrough stopped."}
    if act in ("status", "get"):
        state = _serialize_walkthrough(_active_walkthrough)
        return {"ok": True, "verified": True, "walkthrough": state, "message": f"Walkthrough active: {state.get('active')}"}
    return {"ok": False, "verified": False, "message": f"Unknown walkthrough action '{action}'."}


def _emit_workflows_sync():
    try:
        items = []
        for wf in workflow_store.list_workflows():
            items.append({
                "workflow_id": wf.workflow_id,
                "name": wf.name,
                "created_at": wf.created_at,
                "steps": [
                    {
                        "action": s.action,
                        "arguments": s.arguments,
                        "description": s.description,
                        "created_at": s.created_at,
                    }
                    for s in wf.steps
                ],
            })
        emit(
            "workflow_state",
            recording=workflow_recorder.is_recording,
            recorded_steps=len(workflow_recorder.steps),
            workflows=items,
        )
    except Exception as e:
        emit("log", text=f"[Workflow] Sync error: {e}")


def replay_saved_workflow(workflow_id: str) -> dict:
    """Replay a saved semantic workflow through ApprovedActionBroker & WorkflowPlayer with per-step user approval and verification."""
    global _active_workflow_player
    target_wf = None
    for wf in workflow_store.list_workflows():
        if wf.workflow_id == workflow_id or wf.name.lower() == str(workflow_id).lower():
            target_wf = wf
            break
    if target_wf is None:
        return {"ok": False, "verified": False, "message": f"Workflow '{workflow_id}' was not found."}
    if not target_wf.steps:
        return {"ok": False, "verified": False, "message": f"Workflow '{target_wf.name}' has no steps to replay."}

    total = len(target_wf.steps)
    broker = ApprovedActionBroker(
        approval=lambda _act: True,
        permission_checker=lambda cat, desc: permissions.request_permission(cat, desc),
        verifier=lambda name, _args, res: bool(isinstance(res, dict) and res.get("ok") and res.get("verified", True)),
    )
    for act_name in ALLOWLISTED_WORKFLOW_ACTIONS:
        fn = TOOLS.get(act_name)
        if fn:
            broker.register(act_name, fn)

    def _confirm(idx: int, step: WorkflowStep) -> bool:
        return _request_step_approval_from_ui(idx, total, step.action, step.arguments, step.description)

    def _exec(action_name: str, arguments: dict):
        emit("state", v="executing")
        if action_name in ("look_at_screen", "inspect_video", "take_screenshot"):
            emit("indicator", kind="screen", active=True)
        else:
            emit("indicator", kind="control", active=True)
        try:
            broker_res = broker.execute({"action": action_name, "arguments": arguments, "description": f"Workflow step: {action_name}"})
            if not broker_res.get("ok"):
                return _normalize_tool_result(action_name, {"ok": False, "verified": False, "message": broker_res.get("error") or broker_res.get("message") or "Step failed"})
            raw = broker_res.get("result")
            return _normalize_tool_result(action_name, raw)
        finally:
            emit("indicator", kind="screen", active=False)
            emit("indicator", kind="control", active=False)

    def _verify(idx: int, step: WorkflowStep, res) -> bool:
        if not isinstance(res, dict):
            return False
        if not res.get("ok"):
            return False
        if res.get("verified") is True:
            return True
        # When ok=True but verified=False (unverified attempt), ask the user whether the step succeeded
        return _request_step_approval_from_ui(
            idx,
            total,
            f"{step.action} [Unverified Outcome]",
            step.arguments,
            f"Nova executed '{step.action}' ({res.get('message', '')}), but could not independently confirm the visual result. Did this step succeed? Click Approve to continue or Cancel to stop replay.",
        )

    player = WorkflowPlayer(action_executor=_exec, confirm_step=_confirm, verify_step=_verify)
    with _workflow_replay_lock:
        if _active_workflow_player is not None:
            return {"ok": False, "verified": False, "message": "Another workflow replay is already running. Cancel it first."}
        _active_workflow_player = player
    emit("workflow_replay_status", status="started", workflow_id=target_wf.workflow_id, name=target_wf.name, total=total)
    try:
        outcome = player.play(target_wf)
    finally:
        with _workflow_replay_lock:
            if _active_workflow_player is player:
                _active_workflow_player = None
        emit("state", v="idle")
    emit("workflow_replay_status", status="finished", workflow_id=target_wf.workflow_id, name=target_wf.name, outcome=outcome)
    return outcome


def workflow_control(action: str = "list", name: str = "", workflow_id: str = "") -> dict:
    """Record, stop/save, list, or delete semantic reusable workflows.
    Actions: 'start_recording', 'stop_recording', 'cancel_recording', 'list', 'delete', 'cancel_replay'."""
    global _active_workflow_player
    act = (action or "list").strip().lower().replace(" ", "_")
    if act in ("start", "start_recording", "record", "begin"):
        if workflow_recorder.is_recording:
            return {"ok": True, "verified": True, "message": "Workflow recording is already active."}
        workflow_recorder.start()
        _emit_workflows_sync()
        return {
            "ok": True,
            "verified": True,
            "message": "Started recording semantic workflow. Approved tool actions will be recorded until you stop recording.",
        }
    if act in ("stop", "stop_recording", "save", "finish"):
        if not workflow_recorder.is_recording:
            return {"ok": False, "verified": False, "message": "No workflow is currently being recorded."}
        wf = workflow_recorder.stop(name or f"Workflow {time.strftime('%Y-%m-%d %H:%M')}")
        saved_path = workflow_store.save(wf)
        _emit_workflows_sync()
        return {
            "ok": True,
            "verified": True,
            "workflow_id": wf.workflow_id,
            "path": str(saved_path),
            "steps": len(wf.steps),
            "message": f"Saved workflow '{wf.name}' with {len(wf.steps)} step(s).",
        }
    if act in ("cancel_recording", "abort_recording"):
        workflow_recorder.cancel()
        _emit_workflows_sync()
        return {"ok": True, "verified": True, "message": "Cancelled workflow recording."}
    if act in ("cancel_replay", "stop_replay"):
        if _active_workflow_player is not None:
            _active_workflow_player.cancel()
            return {"ok": True, "verified": True, "message": "Cancelled active workflow replay."}
        return {"ok": False, "verified": False, "message": "No workflow replay is currently running."}
    if act in ("delete", "remove"):
        if not workflow_id:
            return {"ok": False, "verified": False, "message": "Please provide a workflow_id to delete."}
        deleted = workflow_store.delete(workflow_id)
        _emit_workflows_sync()
        if deleted:
            return {"ok": True, "verified": True, "message": f"Deleted workflow '{workflow_id}'."}
        return {"ok": False, "verified": False, "message": f"Workflow '{workflow_id}' was not found."}
    if act in ("list", "status", "get"):
        wfs = workflow_store.list_workflows()
        _emit_workflows_sync()
        summary = ", ".join(f"{w.name} ({len(w.steps)} steps)" for w in wfs[:10]) if wfs else "No saved workflows."
        return {
            "ok": True,
            "verified": True,
            "recording": workflow_recorder.is_recording,
            "count": len(wfs),
            "message": f"Recording: {workflow_recorder.is_recording}. Saved workflows ({len(wfs)}): {summary}",
        }
    return {"ok": False, "verified": False, "message": f"Unknown workflow_control action '{action}'."}


offline_ollama = OllamaClient()
offline_capability_mgr = OfflineCapabilityManager(offline_ollama)
offline_context = ConversationContextManager(max_turns=12, max_context_chars=9000)


def offline_capabilities() -> dict:
    """Return a real-time report of local Ollama models, hardware, speech/OCR engines, and offline tools."""
    report = offline_capability_mgr.inspect()
    report["message"] = offline_capability_mgr.format_summary(report)
    return report


# Add pc_assistant-specific functions to TOOLS registry
from nova.tools.dispatcher import TOOLS as _BASE_TOOLS
TOOLS = dict(_BASE_TOOLS)
TOOLS.update({
    "nova_control": nova_control,
    "point_at_screen": point_at_screen,
    "walkthrough_control": walkthrough_control,
    "workflow_control": workflow_control,
    "offline_capabilities": offline_capabilities,
    "manage_permission": manage_permission,
    "mic_sensitivity_control": mic_sensitivity_control,
    "hand_gesture_control": hand_gesture_control,
})


def _live_action_approval(action: dict) -> bool:
    """Per-action approval check for ApprovedActionBroker during live tool calls.
    High-impact or destructive actions require explicit action-specific confirmation."""
    name = str(action.get("action") or "")
    args = action.get("arguments") or {}
    if name == "delete_file":
        # Handled directly by the Security & Permission Request (file_delete) gate — no duplicate Workflow Replay popup
        return True
    if name == "memory_control" and str(args.get("action", "")).lower().strip() in ("clear", "clear_all"):
        return _request_step_approval_from_ui(
            1, 1, name, args, "Permanently clear all saved memories"
        )
    if name == "task_control" and str(args.get("action", "")).lower().strip() in ("delete", "remove"):
        return _request_step_approval_from_ui(
            1, 1, name, args, f"Permanently delete tracked task '{args.get('task_id', '')}'"
        )
    if name == "app_control" and str(args.get("action", "")).lower() in ("close", "restart"):
        # Check if mouse_keyboard permission is granted (handled by permission_checker)
        return True
    return True


live_action_broker = ApprovedActionBroker(
    approval=_live_action_approval,
    permission_checker=lambda cat, desc: permissions.request_permission(cat, desc),
    verifier=lambda name, _args, res: bool(isinstance(res, dict) and res.get("ok") and res.get("verified", False)),
)
for _t_name, _t_fn in TOOLS.items():
    live_action_broker.register(_t_name, _t_fn)


offline_agent = OfflineAgent(
    ollama=offline_ollama,
    broker=live_action_broker,
    context=offline_context,
    knowledge=knowledge_store,
    max_steps=5,
)


def _skycore_confirm_high_risk(sky_action, reason: str) -> bool:
    """Explicit UI confirmation gate for high-risk SkyCore actions."""
    return _request_step_approval_from_ui(
        1,
        1,
        sky_action.action,
        dict(sky_action.arguments or {}),
        f"[SkyCore High-Risk] {reason} ({sky_action.description or sky_action.action})",
    )


from nova.skycore import (
    BackgroundUIAExecutor as _BackgroundUIAExecutor,
    HybridGroundingEngine as _HybridGroundingEngine,
    ProviderOrchestrator as _ProviderOrchestrator,
    SkyAction as _SkyAction,
    SkyCoreEngine as _SkyCoreEngine,
    SkyCoreModelPlanner as _SkyCoreModelPlanner,
    SkySafetyGate as _SkySafetyGate,
    SkyTaskConfig as _SkyTaskConfig,
    build_default_registry as _build_default_provider_registry,
    load_mcp_config as _load_skycore_mcp_config,
    load_provider_config as _load_skycore_provider_config,
    match_skycore_reflex as _match_skycore_reflex,
    match_streaming_instant_control as _match_streaming_instant_control,
    prewarm_installed_apps_cache_async as _prewarm_skycore_reflex_apps,
    save_mcp_config as _save_skycore_mcp_config,
    save_provider_config as _save_skycore_provider_config,
)

skycore_safety_gate = _SkySafetyGate(
    broker=live_action_broker,
    permission_manager=permissions,
    confirm_high_risk=_skycore_confirm_high_risk,
)
skycore_grounding = _HybridGroundingEngine(
    uia_first=True,
    vision_max_dimension=1024,
    vision_jpeg_quality=65,
)
skycore_uia_executor = _BackgroundUIAExecutor(
    grounding=skycore_grounding,
    safety_gate=skycore_safety_gate,
)
skycore_provider_config = _load_skycore_provider_config()
skycore_mcp_config = _load_skycore_mcp_config()
skycore_provider_registry = _build_default_provider_registry(
    gemini_client=client,
    ollama_client=offline_ollama,
    config=skycore_provider_config,
)
_skycore_mode_state = {
    "mode": str(os.environ.get("NOVA_AI_MODE", "hybrid") or "hybrid").strip().lower(),
    "skycore_active": False,
    "notify_chat": False,
}
skycore_orchestrator = _ProviderOrchestrator(
    registry=skycore_provider_registry,
    config=skycore_provider_config,
    operating_mode_fn=lambda: _skycore_mode_state.get("mode", "hybrid"),
)


def _release_pending_confirmations_on_abort() -> None:
    """Immediately unblock any pending permission or workflow confirmation dialogs when SkyCore aborts."""
    try:
        with _pending_step_approvals_lock:
            for _rid, info in list(_pending_step_approvals.items()):
                info["approved"] = False
                evt = info.get("event")
                if evt is not None:
                    evt.set()
    except Exception:
        pass
    try:
        with _pending_perms_lock:
            for _rid, info in list(_pending_perms.items()):
                info["decision"] = "deny"
                evt = info.get("event")
                if evt is not None:
                    evt.set()
    except Exception:
        pass


def _on_skycore_state_change(snap) -> None:
    data = snap.to_dict()
    data["skycore_active"] = bool(_skycore_mode_state.get("skycore_active"))
    emit("skycore_state", **data)
    st = str(data.get("state") or "").upper()
    if st == "ABORTED":
        _release_pending_confirmations_on_abort()
    if st in ("COMPLETED", "ABORTED") and _skycore_mode_state.get("notify_chat"):
        _skycore_mode_state["notify_chat"] = False
        steps = len(data.get("history") or [])
        summary = str(data.get("abort_reason") or data.get("last_message") or "").strip()
        if st == "COMPLETED":
            reply = f"SkyCore completed '{data.get('goal') or 'task'}' in {steps} step(s). {summary}".strip()
        else:
            reply = f"SkyCore stopped '{data.get('goal') or 'task'}': {summary or 'Aborted.'}".strip()
        emit("model", text=reply)
        emit("turn_end", interrupted=(st == "ABORTED"))
        voice_cb = _skycore_mode_state.pop("notify_voice_fn", None)
        if callable(voice_cb):
            try:
                voice_cb(reply)
            except Exception:
                pass


skycore_engine = _SkyCoreEngine(
    safety_gate=skycore_safety_gate,
    on_state_change=_on_skycore_state_change,
    grounding_engine=skycore_grounding,
    uia_executor=skycore_uia_executor,
    on_overlay_event=lambda ev: emit("skycore_overlay", **ev),
)
_prewarm_skycore_reflex_apps()


def parse_skycore_trigger(text: str, skycore_active: bool = False) -> tuple[str, str]:
    """Classify whether a user utterance switches to/from SkyCore, dispatches a SkyCore goal,
    or is an ambiguous truncated ASR fragment needing clarification.

    Supports both typed chat and speech/Vosk/Gemini Live transcriptions (punctuation-insensitive
    and handles spaced 'sky core' / 'skycore'). Never intercepts normal Nova conversation when
    SkyCore is inactive, and never activates on ambiguous fragments like 'Switch to SkyCo'.
    Returns (kind, payload) where kind is: 'none', 'activate', 'deactivate', 'run', or 'clarify'.
    """
    import re

    raw = str(text or "").strip()
    if not raw:
        return "none", ""
    # Normalize whitespace, punctuation, and spaced voice transcription ("sky core" -> "skycore")
    norm = " ".join(raw.lower().split())
    norm = re.sub(r"\bsky\s+core\b", "skycore", norm)
    clean = norm.strip(" .,!?;:\"'")
    # Strip optional leading wake phrase and polite prefixes ("hey nova, please switch to skycore mode")
    clean = re.sub(r"^(?:hey\s+nova|nova)[,\s]+", "", clean).strip()
    clean = re.sub(r"^(?:please|kindly|can\s+you(?:\s+please)?|could\s+you(?:\s+please)?|would\s+you(?:\s+please)?)[,\s]+", "", clean).strip()

    _ACTIVATE_PHRASES = {
        "switch to skycore",
        "switch to skycore mode",
        "switch to nova skycore",
        "switch to nova skycore mode",
        "change to skycore",
        "change to skycore mode",
        "activate skycore",
        "activate skycore mode",
        "activate nova skycore",
        "enable skycore",
        "enable skycore mode",
        "enter skycore",
        "enter skycore mode",
        "start skycore",
        "start skycore mode",
        "turn on skycore",
        "turn on skycore mode",
        "skycore mode",
        "switch to ultra mode",
        "switch to ultra",
        "change to ultra mode",
        "change to ultra",
        "activate ultra mode",
        "enable ultra mode",
        "enter ultra mode",
        "start ultra mode",
        "turn on ultra mode",
        "ultra mode",
        "nova ultra mode",
    }
    _DEACTIVATE_PHRASES = {
        "exit skycore",
        "exit skycore mode",
        "leave skycore",
        "leave skycore mode",
        "disable skycore",
        "disable skycore mode",
        "stop skycore",
        "stop skycore mode",
        "turn off skycore",
        "turn off skycore mode",
        "exit ultra mode",
        "exit ultra",
        "leave ultra mode",
        "disable ultra mode",
        "stop ultra mode",
        "turn off ultra mode",
        "basic mode",
        "normal mode",
        "switch to basic mode",
        "switch to basic nova",
        "change to basic mode",
        "change to basic nova",
        "return to normal nova",
        "return to normal nova mode",
        "return to standard nova",
        "return to standard nova mode",
        "return to nova",
        "return to nova mode",
        "switch to normal nova",
        "switch to normal nova mode",
        "switch to standard nova",
        "switch to standard nova mode",
    }

    if clean in _ACTIVATE_PHRASES:
        return "activate", ""
    if clean in _DEACTIVATE_PHRASES:
        return "deactivate", ""

    # Ambiguous truncated ASR fragments (e.g. "Switch to SkyCo.", "Switch to SkyCode") -> ask to repeat, NEVER silently activate
    if re.match(
        r"^(?:switch\s+to|change\s+to|activate|enter|enable|start|exit|leave)\s+(?:nova\s+)?(?:sky\s*co|sky\s*cor|sky\s*code|sky\s*corp|sky\s*court|sky\s*cord)(?:\s+mode)?$",
        clean,
    ):
        return "clarify", raw

    # Inline task triggers (e.g. "Use SkyCore to open Notepad", "Use Ultra Mode to click Next")
    raw_norm = re.sub(r"\bsky\s+core\b", "SkyCore", raw, flags=re.IGNORECASE)
    raw_norm = re.sub(r"^(?:hey\s+nova|nova)[,\s]+", "", raw_norm, flags=re.IGNORECASE).strip()
    m = re.match(
        r"^(?:(?:switch|change)\s+to\s+(?:nova\s+)?(?:skycore|ultra)(?:\s+mode)?(?:\s+(?:and|to))?|use\s+(?:nova\s+)?(?:skycore|ultra(?:\s+mode)?)\s+to|ask\s+(?:nova\s+)?(?:skycore|ultra(?:\s+mode)?)\s+to|(?:skycore|ultra\s+mode))\s*[:,\-]?\s+(.+)$",
        raw_norm,
        flags=re.IGNORECASE,
    )
    if m:
        goal = m.group(1).strip(" .,!?;:")
        if goal and goal.lower() not in ("mode", "please"):
            return "run", goal

    if skycore_active:
        return "run", raw
    return "none", ""


def skycore_control(action: str, goal: str = "") -> dict:
    """Control Nova SkyCore autonomous mode (activate, deactivate, run, status) from Gemini Live or tools."""
    act = str(action or "status").strip().lower()
    if act in ("activate", "enable", "start", "enter"):
        _skycore_mode_state["skycore_active"] = True
        emit(
            "skycore_state",
            run_id="",
            goal="SkyCore Autonomous Mode",
            state="READY",
            active=True,
            skycore_active=True,
            current_step=0,
            max_steps=0,
            last_message="SkyCore active — tell me a desktop task or say 'Exit SkyCore'.",
        )
        emit("log", text="[SkyCore Diag] trigger=activate source=tool state=READY")
        reply = "Switched to Nova SkyCore Ultra Mode. Describe your desktop task, or say 'Exit Ultra Mode' to return to normal Nova."
        emit("model", text=reply)
        emit("turn_end", interrupted=False)
        return {"ok": True, "verified": True, "state": "READY", "message": reply}
    if act in ("deactivate", "disable", "exit", "stop"):
        _skycore_mode_state["skycore_active"] = False
        if skycore_engine.is_active:
            skycore_engine.abort("Exited SkyCore mode.")
        emit("skycore_state", run_id="", goal="", state="IDLE", active=False, skycore_active=False, current_step=0, max_steps=0, last_message="Returned to normal Nova mode.")
        emit("log", text="[SkyCore Diag] trigger=deactivate source=tool state=IDLE")
        reply = "Returned to normal Nova mode."
        emit("model", text=reply)
        emit("turn_end", interrupted=False)
        return {"ok": True, "verified": True, "state": "IDLE", "message": reply}
    if act == "run" and str(goal or "").strip():
        clean_goal = str(goal).strip()
        _skycore_mode_state["skycore_active"] = True
        if skycore_engine.is_active:
            skycore_engine.steer(clean_goal)
            reply = f"Sent steering update to SkyCore: {clean_goal}"
            emit("model", text=reply)
            emit("turn_end", interrupted=False)
            return {"ok": True, "verified": True, "message": reply}
        _skycore_mode_state["notify_chat"] = True
        try:
            reflex_act = _match_skycore_reflex(clean_goal)
            if reflex_act is not None:
                skycore_engine.start_task_async(
                    clean_goal,
                    [reflex_act],
                    observer=lambda _step: {},
                    config=_SkyTaskConfig(max_steps=1, enable_emergency_stop=False, enable_takeover_detection=False),
                )
                emit("log", text=f"[SkyCore Diag] trigger=run routed=reflex action={reflex_act.action} source=tool")
            else:
                sc_planner = _SkyCoreModelPlanner(orchestrator=skycore_orchestrator)
                skycore_engine.start_task_async(clean_goal, sc_planner, config=_SkyTaskConfig())
                emit("log", text="[SkyCore Diag] trigger=run source=tool")
        except Exception as exc:
            return {"ok": False, "verified": False, "message": f"SkyCore could not start task: {exc}"}
        reply = f"SkyCore started: {clean_goal}"
        emit("model", text=reply)
        emit("turn_end", interrupted=False)
        return {"ok": True, "verified": True, "message": reply}
    snap = skycore_engine.snapshot().to_dict()
    return {"ok": True, "verified": True, "skycore_active": bool(_skycore_mode_state.get("skycore_active")), "state": snap.get("state", "IDLE")}


TOOLS["skycore_control"] = skycore_control
live_action_broker.register("skycore_control", skycore_control)


def _is_transient_ws_error(exc: Exception) -> bool:
    """Return True if exc is a normal/transient Gemini Live WebSocket disconnect or keepalive timeout."""
    name = type(exc).__name__
    msg = str(exc).lower()
    return (
        "connectionclosed" in name.lower()
        or "keepalive ping timeout" in msg
        or "1011" in msg
        or "1006" in msg
        or "1001" in msg
        or "going away" in msg
    )


def _build_live_config(resume_state: dict) -> types.LiveConnectConfig:
    """Build LiveConnectConfig with optional session resumption and sliding-window context compression."""
    kwargs = dict(
        response_modalities=["AUDIO"],
        input_audio_transcription=types.AudioTranscriptionConfig(),
        output_audio_transcription=types.AudioTranscriptionConfig(),
        system_instruction=SYSTEM,
        tools=TOOL_DEFS,
    )
    if resume_state and resume_state.get("use_extras", True):
        try:
            kwargs["session_resumption"] = types.SessionResumptionConfig(
                handle=resume_state.get("handle")
            )
            kwargs["context_window_compression"] = types.ContextWindowCompressionConfig(
                sliding_window=types.SlidingWindow()
            )
        except Exception:
            pass
    return types.LiveConnectConfig(**kwargs)


FATAL_MARKERS = ("API KEY", "API_KEY_INVALID", "PERMISSION_DENIED", "UNAUTHENTICATED")
MODEL_MARKERS = ("IS NOT FOUND", "NOT SUPPORTED FOR", "MODEL NOT FOUND")


class LiveManager:
    """Owns the single Gemini Live session, the mic, the speaker, and every command from the UI."""
    def __init__(self, api_client):
        self.client = api_client
        self.session = None
        self.ready = asyncio.Event()
        self.stop_evt = asyncio.Event()
        self._mode_wake_evt = asyncio.Event()
        self.send_lock = asyncio.Lock()
        self._mic_lock = asyncio.Lock()
        self._tts_lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._tts_epoch = 0
        self._sapi_voice = None
        self._shutdown_done = False
        self.closing = False
        self.fatal = False
        self.resume_handle = None
        self.use_extras = True
        self.mic_task = None
        self.mic_on = False
        self.voice_output = True
        self.voice_state = VoiceControlState(mic_listening=False, spoken_replies=True, wake_word_enabled=True)
        self.player = AudioPlayer(self._playback_idle)
        self.text_q = asyncio.Queue()
        self.tool_tasks = set()
        self.state = "idle"
        self._outage_reported = False
        self._wake_greet_until = 0.0
        self._suppress_model_turn_until = 0.0
        self._last_model_text = ""
        self._last_model_ts = 0.0
        self._offline_vosk_rec = None
        self._offline_vosk_failed = False
        self._offline_partial = ""
        self._offline_partial_ts = 0.0
        self._offline_last_speech_ts = 0.0
        self._active_offline_voice_task = None
        init_mode = str(os.environ.get("NOVA_AI_MODE", "hybrid") or "hybrid").strip().lower()
        self._preferred_ai_mode = init_mode if init_mode in ("offline", "hybrid", "online") else "hybrid"
        try:
            import screen_agent
            screen_agent.set_offline_mode(self._preferred_ai_mode == "offline")
        except Exception:
            pass
        self._reset_turn()
        ducker.start()

    def _detect_offline_provider_label(self) -> str:
        try:
            if offline_ollama.is_available(timeout=0.4):
                m = offline_ollama.select_best_model(vision=False)
                if m:
                    return f"Ollama ({m})"
        except Exception:
            pass
        return "Local Commands"

    def emit_voice_state(self):
        snap = self.voice_state.snapshot()
        _mic_stream_state["text_mode_locked"] = bool(snap.get("text_mode_locked", False))
        emit("voice_state", **snap)

    def stop_speaking_now(self):
        """Immediately stop ongoing speech (both Gemini Live AudioPlayer and local SAPI TTS)
        without disabling future spoken replies."""
        self.player.interrupt()
        self.stop_offline_tts()
        self.voice_state.set_speaking(False)
        if self.state == "speaking":
            self.set_state(self._rest_state())
        self.emit_voice_state()

    def set_spoken_replies(self, on: bool):
        """Independently toggle spoken replies ON/OFF without touching microphone listening or active AI session."""
        enabled = bool(on)
        self.voice_output = enabled
        self.voice_state.set_spoken_replies(enabled)
        if not enabled:
            self.player.interrupt()
            self.stop_offline_tts()
            if self.state == "speaking":
                self.set_state(self._rest_state())
        self.emit_voice_state()

    async def handle_voice_control_async(self, ctrl_name: str, from_voice: bool = False) -> dict:
        """Apply a deterministic voice/chat control command across Offline, Online, and Hybrid modes
        without requiring an AI response and without disconnecting Gemini Live."""
        ctrl = (ctrl_name or "").strip().lower()
        ack = ""
        interrupted = False

        if ctrl == "start_listening":
            await self.mic_start()
            ack = "Microphone listening is now on."
        elif ctrl == "stop_listening":
            await self.mic_stop(manual=True)
            ack = "Microphone listening is now off. Chat and your session remain open."
        elif ctrl == "enable_spoken_replies":
            self.set_spoken_replies(True)
            ack = "Spoken replies are now enabled."
        elif ctrl == "disable_spoken_replies":
            self.set_spoken_replies(False)
            ack = "Spoken replies are now muted. I will respond in text."
            interrupted = True
        elif ctrl == "stop_speaking":
            self.stop_speaking_now()
            ack = "Stopped speaking."
            interrupted = True
        elif ctrl == "text_mode":
            await self.mic_stop(manual=True)
            self.set_spoken_replies(False)
            self.voice_state.enter_text_mode()
            ack = "Switched to text mode (microphone listening off, spoken replies off, wake-word reactivation paused)."
            interrupted = True
        elif ctrl == "voice_mode":
            self.voice_state.exit_text_mode(mic_on=True, spoken_on=True)
            self.set_spoken_replies(True)
            await self.mic_start()
            ack = "Switched to voice mode (microphone listening on, spoken replies on)."
        else:
            return {"ok": False, "control": ctrl, "message": f"Unknown voice control '{ctrl}'."}

        self.emit_voice_state()
        emit("model", text=ack)
        emit("turn_end", interrupted=interrupted)
        if self.voice_output and not interrupted and ctrl in ("start_listening", "enable_spoken_replies", "voice_mode"):
            if not self.ready.is_set() or self.session is None:
                self._speak_offline_tts(ack)
        return {"ok": True, "control": ctrl, "message": ack, "state": self.voice_state.snapshot()}

    def _rest_state(self):
        return "listening" if self.mic_on else "idle"

    def set_state(self, s):
        with self._state_lock:
            if s == self.state:
                return
            self.state = s
        if s in ("speaking", "thinking"):
            ducker.reset_holds()
            ducker.hold()
        else:
            ducker.reset_holds()
            ducker.pulse(2.5)
        emit("state", v=s)
        _notify_cloudy_state(s)

    def _playback_idle(self):
        self._wake_greet_until = 0.0
        if self.state == "speaking":
            self.set_state(self._rest_state())

    def _reset_turn(self):
        self.turn_active = False
        self.turn_has_out_text = False
        self.fallback_text = ""
        self.turn_model_text = ""
        self.audio_in_turn = False

    def build_config(self):
        return _build_live_config({"handle": self.resume_handle, "use_extras": self.use_extras})

    async def _sleep_or_stop(self, seconds):
        if seconds <= 0:
            return
        try:
            await asyncio.wait_for(self.stop_evt.wait(), seconds)
        except asyncio.TimeoutError:
            pass

    async def session_loop(self):
        if self.client is None:
            self.voice_state.set_ai_backend("offline", self._detect_offline_provider_label())
            emit("status", v="offline")
            self.emit_voice_state()
            emit("log", text="[Offline Mode] No GEMINI_API_KEY configured — Offline Local Commands (voice & chat) are active.")
            await self.stop_evt.wait()
            return
        live_candidates = get_live_models()
        model_idx = 0
        delay, first = 0.0, True
        offline_probe_ts = 0.0
        last_offline_label = None
        while not self.closing:
            if self._preferred_ai_mode == "offline":
                self.ready.clear()
                self.session = None
                now_mono = time.monotonic()
                if last_offline_label is None or (now_mono - offline_probe_ts) >= 5.0:
                    offline_probe_ts = now_mono
                    new_label = await asyncio.to_thread(self._detect_offline_provider_label)
                    if new_label != last_offline_label:
                        last_offline_label = new_label
                        self.voice_state.set_ai_backend("offline", new_label)
                        emit("status", v="offline")
                        self.emit_voice_state()
                self._mode_wake_evt.clear()
                wait_tasks = [
                    asyncio.create_task(self.stop_evt.wait()),
                    asyncio.create_task(self._mode_wake_evt.wait()),
                ]
                try:
                    await asyncio.wait(wait_tasks, timeout=0.5, return_when=asyncio.FIRST_COMPLETED)
                finally:
                    for wt in wait_tasks:
                        wt.cancel()
                continue
            last_offline_label = None
            active_model = live_candidates[min(model_idx, len(live_candidates) - 1)]
            connected, started = False, 0.0
            if first:
                self.voice_state.set_ai_backend("hybrid", f"Connecting ({active_model})...")
            else:
                self.voice_state.set_ai_backend("hybrid", self._detect_offline_provider_label())
            emit("status", v="connecting" if first else "offline")
            self.emit_voice_state()
            first = False
            try:
                async with self.client.aio.live.connect(model=active_model, config=self.build_config()) as session:
                    if self._preferred_ai_mode == "offline" or self.closing:
                        self.ready.clear()
                        self.session = None
                        continue
                    self.session = session
                    connected, started = True, time.monotonic()
                    self.ready.set()
                    self._outage_reported = False
                    active_mode = self._preferred_ai_mode if self._preferred_ai_mode in ("online", "hybrid") else "hybrid"
                    self.voice_state.set_ai_backend(active_mode, f"Gemini Live ({active_model})")
                    emit("status", v="ready")
                    self.emit_voice_state()
                    self.set_state(self._rest_state())
                    await self._receive_loop(session)
                delay = 0.0 if time.monotonic() - started > 3 else 1.0
            except asyncio.CancelledError:
                raise
            except Exception as e:
                text = f"{type(e).__name__}: {e}"
                up = text.upper()
                code = getattr(e, "code", None)
                if code in (401, 403) or any(m in up for m in FATAL_MARKERS):
                    self.voice_state.set_ai_backend("offline", self._detect_offline_provider_label())
                    emit("status", v="offline")
                    self.emit_voice_state()
                    notice = "Gemini rejected the API key (check GEMINI_API_KEY in .env). Switched to Offline Mode."
                    emit("log", text=notice)
                    emit("error", text=notice)
                    await self.stop_evt.wait()
                    return
                if not connected and any(m in up for m in MODEL_MARKERS):
                    if model_idx + 1 < len(live_candidates):
                        next_model = live_candidates[model_idx + 1]
                        emit("log", text=f"[connection] Gemini Live model '{active_model}' was rejected ({e}); trying fallback '{next_model}'...")
                        model_idx += 1
                        self.resume_handle = None
                        delay = 0.0
                        continue
                    self.voice_state.set_ai_backend("offline", self._detect_offline_provider_label())
                    emit("status", v="offline")
                    self.emit_voice_state()
                    notice = f"None of the configured Gemini Live models ({', '.join(live_candidates)}) are available ({e}). Switched to Offline Mode."
                    emit("log", text=notice)
                    emit("error", text=notice)
                    await self.stop_evt.wait()
                    return
                emit("log", text=f"[connection] {text}")
                if not connected and self.use_extras and any(k in up for k in ("RESUMPTION", "COMPRESSION", "CONTEXT_WINDOW", "INVALID ARGUMENT", "UNKNOWN NAME", "1007")):
                    self.use_extras = False
                    self.resume_handle = None
                    emit("log", text="[connection] retrying without session resumption")
                    delay = 0.0
                elif not connected and self.resume_handle:
                    self.resume_handle = None
                    delay = 0.0
                elif _is_transient_ws_error(e):
                    delay = 0.2 if connected else min(max(delay, 0.5) * 1.5, 5.0)
                else:
                    delay = 1.0 if delay == 0 else min(delay * 2, 10.0)
                    if not self._outage_reported:
                        self._outage_reported = True
                        emit("log", text=f"[Offline Mode] Gemini Live unreachable ({e}) — Offline Local Commands (voice & chat) are active.")
            finally:
                self.session = None
                self.ready.clear()
                self.player.interrupt()
                self._reset_turn()
                if self.state in ("speaking", "thinking"):
                    self.set_state(self._rest_state())
            if self.closing:
                break
            emit("status", v="offline")
            await self._sleep_or_stop(delay)
        self.stop_evt.set()

    async def _receive_loop(self, session):
        while not self.closing:
            got = False
            async for response in session.receive():
                got = True
                self._handle_response(session, response)
            if not got:
                return

    def _handle_response(self, session, response):
        upd = getattr(response, "session_resumption_update", None)
        if upd and getattr(upd, "resumable", False) and getattr(upd, "new_handle", None):
            self.resume_handle = upd.new_handle
        if getattr(response, "go_away", None):
            emit("log", text="[connection] server asked to reconnect soon; the conversation will resume automatically.")

        tc = getattr(response, "tool_call", None)
        if tc and getattr(tc, "function_calls", None):
            # Always respond to every tool_call (declining non-skycore calls in _run_tool_call while
            # Ultra Mode is active) so Gemini Live WebSocket never deadlocks waiting for FunctionResponse.
            task = asyncio.create_task(self._run_tool_call(session, tc))
            self.tool_tasks.add(task)
            task.add_done_callback(self.tool_tasks.discard)

        sc = getattr(response, "server_content", None)
        if not sc:
            return

        if getattr(sc, "interrupted", False):
            # Ignore false server-side interruptions caused by speaker echo unless user triggered near-field barge-in
            if not _mic_stream_state.get("barge_in_triggered") and (self.audio_in_turn or _is_mic_muted_for_echo()):
                return
            _mic_stream_state["barge_in_triggered"] = False
            self.player.interrupt()
            self._wake_greet_until = 0.0
            if self.turn_active:
                emit("turn_end", interrupted=True)
            self._reset_turn()
            self.set_state(self._rest_state())
            emit("log", text="[audio] playback interrupted")
            return

        it = getattr(sc, "input_transcription", None)
        if it and getattr(it, "text", None):
            txt = it.text
            if _is_mic_muted_for_echo() or _is_self_echo_transcription(txt, self._last_model_text, self._last_model_ts):
                emit("log", text=f"[audio] suppressed self-echo transcription: {txt!r}")
            else:
                ducker.pulse(5.0)
                offline_context.add_turn("user", txt)
                emit("user", text=txt)
                if IS_TTY:
                    print(f"You: {txt}", flush=True)
                if _pending_perms:
                    dec = _parse_voice_perm_decision(txt)
                    if dec:
                        _resolve_pending_perm_by_voice(dec, heard=txt)
                bulk_perm = parse_bulk_permission_voice_command(txt)
                if bulk_perm == "grant_all":
                    self._suppress_model_turn_until = max(
                        float(getattr(self, "_suppress_model_turn_until", 0.0) or 0.0),
                        time.monotonic() + 3.0,
                    )
                    self.player.interrupt()
                    res_bp = grant_all_session_permissions_user(source="voice")
                    reply_bp = res_bp["message"]
                    emit("model", text=reply_bp)
                    emit("turn_end", interrupted=False)
                    if self.voice_output:
                        self._speak_offline_tts(reply_bp)
                    return
                if bulk_perm == "revoke_all":
                    self._suppress_model_turn_until = max(
                        float(getattr(self, "_suppress_model_turn_until", 0.0) or 0.0),
                        time.monotonic() + 3.0,
                    )
                    self.player.interrupt()
                    res_bp = manage_permission("revoke", "all")
                    reply_bp = res_bp["message"]
                    emit("model", text=reply_bp)
                    emit("turn_end", interrupted=False)
                    if self.voice_output:
                        self._speak_offline_tts(reply_bp)
                    return
                vc_hit = match_voice_control_command(txt)
                if vc_hit is not None:
                    self._suppress_model_turn_until = time.monotonic() + 3.5
                    self.player.interrupt()
                    self.stop_offline_tts()
                    t_vc = asyncio.create_task(self.handle_voice_control_async(vc_hit["control"], from_voice=True))
                    self.tool_tasks.add(t_vc)
                    t_vc.add_done_callback(self.tool_tasks.discard)
                else:
                    # Accumulate short chunked live speech transcripts so "Switch to " + "SkyCore" is caught reliably.
                    # Never pass skycore_active=True on incremental Live chunks (avoids launching 1-word tasks like "Exit");
                    # while Ultra Mode is active, mic PCM is routed to local Vosk for full-utterance recognition.
                    now_t = time.monotonic()
                    if (now_t - float(getattr(self, "_live_skycore_buf_ts", 0.0) or 0.0)) > 2.5:
                        self._live_skycore_buf = txt
                    else:
                        self._live_skycore_buf = (getattr(self, "_live_skycore_buf", "") + " " + txt).strip()
                    self._live_skycore_buf_ts = now_t
                    sc_k, _sc_g = parse_skycore_trigger(txt, skycore_active=False)
                    sc_candidate = txt
                    if sc_k == "none" and self._live_skycore_buf != txt:
                        sc_k, _sc_g = parse_skycore_trigger(self._live_skycore_buf, skycore_active=False)
                        if sc_k != "none":
                            sc_candidate = self._live_skycore_buf
                    # M11: On incremental Live chunks, avoid firing truncated 1-word inline 'run' goals mid-sentence
                    if sc_k != "none" and not (sc_k == "run" and len(str(_sc_g or "").split()) < 2):
                        self._live_skycore_buf = ""
                        self._suppress_model_turn_until = time.monotonic() + 4.5
                        self.player.interrupt()
                        self.stop_offline_tts()
                        t_sc = asyncio.create_task(
                            self._handle_skycore_utterance_async(sc_candidate, source="live_voice", from_voice=True)
                        )
                        self.tool_tasks.add(t_sc)
                        t_sc.add_done_callback(self.tool_tasks.discard)

        # Single-voice handoff: while SkyCore Ultra Mode is active, suppress Gemini Live's conversational
        # audio/text so Nova Basic and SkyCore Ultra NEVER talk over each other.
        suppressing_ctrl_turn = (
            bool(_skycore_mode_state.get("skycore_active"))
            or time.monotonic() < float(getattr(self, "_suppress_model_turn_until", 0.0) or 0.0)
        )
        mt = getattr(sc, "model_turn", None)
        if mt and not suppressing_ctrl_turn:
            for part in (mt.parts or []):
                text = getattr(part, "text", None)
                if text and not getattr(part, "thought", False):
                    self.turn_active = True
                    self.fallback_text += text
                    self.turn_model_text += text
                    self._last_model_text = self.turn_model_text[-450:]
                    self._last_model_ts = time.monotonic()
                inline = getattr(part, "inline_data", None)
                if inline and getattr(inline, "data", None):
                    self.turn_active = True
                    self._on_audio(inline.data)

        ot = getattr(sc, "output_transcription", None)
        if ot and getattr(ot, "text", None) and not suppressing_ctrl_turn:
            self.turn_active = True
            self.turn_has_out_text = True
            self.turn_model_text += ot.text
            self._last_model_text = self.turn_model_text[-450:]
            self._last_model_ts = time.monotonic()
            if self.voice_output:
                _mic_stream_state["mute_until"] = max(
                    float(_mic_stream_state.get("mute_until", 0.0) or 0.0),
                    time.monotonic() + 0.90,
                )
            emit("model", text=ot.text)
            if IS_TTY:
                print(f"Nova: {ot.text}", flush=True)

        done = bool(getattr(sc, "turn_complete", False))
        status = getattr(sc, "interaction_status", None)
        if status is not None and str(status).upper().endswith("IDLE"):
            done = True
        if done:
            self._live_skycore_buf = ""
            self._finish_turn()

    def _on_audio(self, data):
        if not self.voice_output:
            return
        if self.player.write(data):
            self.audio_in_turn = True
            self.set_state("speaking")

    def _finish_turn(self):
        self._wake_greet_until = 0.0
        # H4: Do not prematurely clear an active voice-control / Ultra Mode suppression window
        if time.monotonic() >= float(getattr(self, "_suppress_model_turn_until", 0.0) or 0.0):
            self._suppress_model_turn_until = 0.0
        if self.turn_active:
            if not self.turn_has_out_text and self.fallback_text.strip():
                emit("model", text=self.fallback_text)
                if IS_TTY:
                    print(f"Nova: {self.fallback_text}", flush=True)
            if self.turn_model_text.strip():
                offline_context.add_turn("assistant", self.turn_model_text.strip())
            emit("turn_end", interrupted=False)
        sent_end = self.audio_in_turn and self.player.end_turn()
        self._reset_turn()
        if not sent_end and self.state in ("speaking", "thinking", "executing"):
            self.set_state(self._rest_state())

    async def _run_tool_call(self, session, tool_call):
        if self.state != "speaking":
            self.set_state("thinking")
        results = []
        ordered_calls = sorted(
            tool_call.function_calls,
            key=lambda c: 0 if c.name == "manage_permission" else 1
        )
        has_click_tool = any(c.name in ("skip_youtube_ad", "click_ui_element", "click_mouse") for c in ordered_calls)
        for call in ordered_calls:
            if self.closing:
                return
            # Single-executor handoff: while Ultra Mode is active, decline non-skycore tools cleanly
            # with a FunctionResponse instead of dropping the tool_call (prevents WebSocket deadlock).
            if _skycore_mode_state.get("skycore_active") and call.name != "skycore_control":
                declined = _normalize_tool_result(
                    call.name,
                    {
                        "ok": False,
                        "verified": False,
                        "denied": True,
                        "message": "SkyCore Ultra Mode is active; tool execution is handled by SkyCore.",
                    },
                )
                results.append(types.FunctionResponse(name=call.name, id=call.id, response=declined))
                continue
            if has_click_tool and call.name == "press_key" and str((call.args or {}).get("key", "")).lower().strip() in ("enter", "return"):
                result = _normalize_tool_result(
                    call.name,
                    {"ok": True, "verified": True, "message": "Skipped Enter key press because the button was already clicked directly."},
                )
                emit("tool", name=call.name, result=result)
                results.append(types.FunctionResponse(name=call.name, id=call.id, response=result))
                continue
            fn = TOOLS.get(call.name)
            if call.name in ("look_at_screen", "inspect_video", "take_screenshot", "point_at_screen"):
                emit("indicator", kind="screen", active=True)
            elif call.name in ("click_ui_element", "skip_youtube_ad", "close_browser_tab", "control_youtube_video", "type_text_into_ui", "write_in_notepad", "press_keyboard_hotkey", "scroll_desktop", "click_mouse", "mouse_control", "type_text", "press_key", "hotkey"):
                emit("indicator", kind="control", active=True)

            try:
                if fn is None:
                    raw_res = {"ok": False, "verified": False, "message": f"Unknown tool {call.name}"}
                elif call.name == "manage_permission" and str((call.args or {}).get("action", "")).lower().strip() in ("grant", "allow", "yes", "enable"):
                    raw_res = {
                        "ok": False,
                        "verified": False,
                        "denied": True,
                        "permission_denied": True,
                        "message": "AI models cannot grant permissions. The user must approve permissions via the permission dialog.",
                    }
                else:
                    call_args = dict(call.args or {})
                    valid, reason = validate_proposed_action({"action": call.name, "arguments": call_args})
                    if not valid:
                        raw_res = {"ok": False, "verified": False, "message": f"Blocked unsafe or invalid tool proposal: {reason}"}
                    else:
                        self.set_state("executing")
                        broker_res = await asyncio.to_thread(
                            live_action_broker.execute,
                            {
                                "action": call.name,
                                "arguments": call_args,
                                "description": f"Execute {call.name}({', '.join(f'{k}={v!r}' for k, v in list(call_args.items())[:3])})",
                            },
                        )
                        if not broker_res.get("ok"):
                            raw_res = {
                                "ok": False,
                                "verified": False,
                                "denied": bool(broker_res.get("denied", False)),
                                "permission_denied": bool(broker_res.get("permission_denied", False)),
                                "message": str(broker_res.get("message") or broker_res.get("error") or f"Action {call.name} was not permitted."),
                            }
                        else:
                            raw_res = broker_res.get("result")
                result = _normalize_tool_result(call.name, raw_res)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                result = _normalize_tool_result(
                    call.name,
                    {"ok": False, "verified": False, "message": f"{type(e).__name__}: {e}"},
                )
            finally:
                emit("indicator", kind="screen", active=False)
                emit("indicator", kind="control", active=False)

            emit("tool", name=call.name, result=result)
            if (
                workflow_recorder.is_recording
                and result.get("ok")
                and call.name in ALLOWLISTED_WORKFLOW_ACTIONS
                and call.name != "workflow_control"
            ):
                try:
                    workflow_recorder.record(
                        call.name,
                        dict(call.args or {}),
                        str(result.get("message") or f"Executed {call.name}")[:160],
                    )
                    _emit_workflows_sync()
                except Exception as rec_err:
                    emit("log", text=f"[Workflow Recorder] Skipped recording step '{call.name}': {rec_err}")
            results.append(types.FunctionResponse(name=call.name, id=call.id, response=result))

        if results and session is self.session and not self.closing:
            try:
                async with self.send_lock:
                    await session.send_tool_response(function_responses=results)
                if self.state == "executing":
                    self.set_state("thinking")
            except Exception as e:
                emit("log", text=f"[tool] could not return results to Gemini: {type(e).__name__}: {e}")
                if self.state == "executing":
                    self.set_state(self._rest_state())
        elif self.state == "executing":
            self.set_state(self._rest_state())

    def stop_offline_tts(self):
        """Immediately interrupt active local SAPI speech output and invalidate any queued TTS worker.

        Signals cancellation via `_tts_epoch` so the owning STA COM worker thread purges SAPI safely
        within ~30 ms without making cross-thread STA COM calls.
        """
        with self._tts_lock:
            self._tts_epoch += 1
        _mic_stream_state["speaking"] = False
        _mic_stream_state["mute_until"] = 0.0
        self.voice_state.set_speaking(False)

    @staticmethod
    def _create_sapi_voice():
        """Create a Windows SAPI.SpVoice COM instance using comtypes (primary) or win32com (fallback).
        Returns (voice_obj, cleanup_fn, engine_name) or (None, None, error_message)."""
        errors = []
        if sys.platform != "win32":
            return None, None, "Offline Windows SAPI TTS is only supported on Windows."
        # Engine 1: comtypes (bundled in .venv and requires no pywin32)
        try:
            import comtypes
            import comtypes.client
            comtypes.CoInitialize()
            try:
                voice = comtypes.client.CreateObject("SAPI.SpVoice", dynamic=True)
                return voice, comtypes.CoUninitialize, "comtypes.SAPI"
            except Exception:
                comtypes.CoUninitialize()
                raise
        except Exception as exc1:
            errors.append(f"comtypes: {type(exc1).__name__}: {exc1}")

        # Engine 2: pywin32 (win32com.client)
        try:
            import pythoncom
            import win32com.client
            pythoncom.CoInitialize()
            try:
                voice = win32com.client.Dispatch("SAPI.SpVoice")
                return voice, pythoncom.CoUninitialize, "win32com.SAPI"
            except Exception:
                pythoncom.CoUninitialize()
                raise
        except Exception as exc2:
            errors.append(f"win32com: {type(exc2).__name__}: {exc2}")

        return None, None, "; ".join(errors)

    def _speak_offline_tts(self, text: str):
        """Speak a reply locally using interruptible, non-overlapping Windows SAPI (comtypes/win32com) when voice_output is enabled."""
        if not self.voice_output or not text or IS_TTY or self.closing:
            return
        clean = str(text).replace("[Offline Local Fallback]", "").replace("[Offline AI]", "").strip()
        if not clean:
            return

        with self._tts_lock:
            self._tts_epoch += 1
            my_epoch = self._tts_epoch

        def _tts_worker(msg_text: str, epoch_id: int):
            with self._tts_lock:
                if epoch_id != self._tts_epoch or not self.voice_output or self.closing:
                    return
                _mic_stream_state["barge_in_triggered"] = False
                _mic_stream_state["barge_in_hits"] = 0
                _mic_stream_state["speaking"] = True
                self.voice_state.set_speaking(True)
                _mic_stream_state["mute_until"] = time.monotonic() + max(1.5, min(6.0, len(msg_text) * 0.065))
            cleanup_fn = None
            voice = None
            try:
                voice, cleanup_fn, info = self._create_sapi_voice()
                if voice is None:
                    if not getattr(self, "_tts_error_logged", False):
                        self._tts_error_logged = True
                        emit("log", text=f"[Offline TTS] Unavailable ({info}). Text replies still work.")
                    return
                with self._tts_lock:
                    if epoch_id != self._tts_epoch or not self.voice_output or self.closing:
                        return
                    self._sapi_voice = voice
                try:
                    voice.Rate = 1
                except Exception:
                    pass
                # Speak asynchronously on this STA COM thread so we can cleanly cancel from the same thread
                voice.Speak(msg_text, 1 | 2)  # SVSFlagsAsync | SVSFPurgeBeforeSpeak
                while True:
                    with self._tts_lock:
                        cancelled = (epoch_id != self._tts_epoch or not self.voice_output or self.closing)
                    if cancelled:
                        try:
                            voice.Speak("", 1 | 2)
                        except Exception:
                            pass
                        break
                    try:
                        if voice.WaitUntilDone(30):
                            break
                    except Exception:
                        break
            except Exception as exc:
                emit("log", text=f"[Offline TTS] Speech playback error: {type(exc).__name__}: {exc}")
            finally:
                with self._tts_lock:
                    if voice is not None and self._sapi_voice is voice:
                        self._sapi_voice = None
                    if epoch_id == self._tts_epoch:
                        _mic_stream_state["speaking"] = False
                        self.voice_state.set_speaking(False)
                        _mic_stream_state["mute_until"] = time.monotonic() + 0.35
                voice = None
                if cleanup_fn is not None:
                    try:
                        cleanup_fn()
                    except Exception:
                        pass

        threading.Thread(target=_tts_worker, args=(clean, my_epoch), name="nova-offline-tts", daemon=True).start()

    def execute_offline_action_sync(self, text: str, from_voice: bool = False) -> bool:
        """Synchronous execution of deterministic offline commands, offline model switching, or local Ollama AI agent.
        Returns True if handled, False if unrecognized and no local Ollama model is available."""
        raw_clean = " ".join((text or "").strip().lower().split())
        if not raw_clean:
            return False

        # Immediate cancellation of running offline agent tasks or offline speech
        if raw_clean in ("stop task", "cancel task", "cancel offline task", "stop offline task", "abort task"):
            offline_agent.cancel()
            self.stop_offline_tts()
            msg = "Stopped the active offline task."
            emit("model", text=msg)
            emit("turn_end", interrupted=True)
            self.set_state(self._rest_state())
            return True

        # Switch local Ollama text or vision model, or toggle CPU-only fallback mode
        import re as _re
        m_vmod = _re.match(r"^(?:switch|use|set)\s+(?:offline|local)\s+vision\s+model\s+(?:to\s+)?([a-z0-9._:/-]+)$", raw_clean)
        if m_vmod:
            chosen_v = m_vmod.group(1).strip()
            offline_ollama.preferred_vision_model = chosen_v
            offline_ollama.save_config()
            msg = f"Preferred offline Ollama vision model set to '{chosen_v}'."
            offline_context.add_turn("user", text)
            offline_context.add_turn("assistant", msg)
            emit("model", text=msg)
            emit("turn_end", interrupted=False)
            self.set_state(self._rest_state())
            return True
        m_mod = _re.match(r"^(?:switch|use|set)\s+(?:offline|local)\s+model\s+(?:to\s+)?([a-z0-9._:/-]+)$", raw_clean)
        if m_mod:
            chosen = m_mod.group(1).strip()
            offline_ollama.preferred_model = chosen
            offline_ollama.save_config()
            msg = f"Preferred offline Ollama model set to '{chosen}'."
            offline_context.add_turn("user", text)
            offline_context.add_turn("assistant", msg)
            emit("model", text=msg)
            emit("turn_end", interrupted=False)
            self.set_state(self._rest_state())
            return True
        if raw_clean in ("offline cpu mode", "use cpu for offline ai", "enable cpu fallback"):
            offline_ollama.cpu_only = True
            offline_ollama.save_config()
            msg = "Offline AI switched to CPU-only mode (0 VRAM usage)."
            emit("model", text=msg)
            emit("turn_end", interrupted=False)
            self.set_state(self._rest_state())
            return True
        if raw_clean in ("offline gpu mode", "use gpu for offline ai", "disable cpu fallback"):
            offline_ollama.cpu_only = False
            offline_ollama.save_config()
            msg = "Offline AI switched to GPU-accelerated mode with automatic CPU fallback."
            emit("model", text=msg)
            emit("turn_end", interrupted=False)
            self.set_state(self._rest_state())
            return True

        # Smart Daily Briefing & Google Calendar / Gmail quick voice commands (works online & offline)
        from nova_productivity import try_handle_productivity_command
        prod_reply = try_handle_productivity_command(raw_clean, list_tasks_fn=lambda: task_control(action="list"))
        if prod_reply is not None:
            emit("model", text=prod_reply)
            emit("turn_end", interrupted=False)
            if from_voice:
                self._speak_offline_tts(prod_reply.replace("•", ""))
            self.set_state(self._rest_state())
            return True

        # Offline conversational greeting
        if raw_clean in ("hi", "hello", "hey", "hey nova", "nova", "are you there", "help", "offline help", "what can you do offline"):
            reply = (
                "Hey! I'm running in Offline Local Mode. You can ask me by voice or chat to:\n"
                "• Control Nova & Companion: close yourself, minimize nova, show/hide/toggle floating bot\n"
                "• Manage Permissions: give permission for hand gesture / camera / mouse / screen / all, revoke all permissions, check permissions\n"
                "• Hand Gesture & Mic: start/stop/pause/resume hand gesture, show/hide hand preview, enable auto nearest, set mic sensitivity\n"
                "• Apps & Folders: open/close Calculator, Notepad, File Explorer, Paint, Task Manager, Settings, Chrome, Edge, VS Code; open/list/create/search folders\n"
                "• Local AI & Knowledge: check offline capabilities, index folder <path>, search local knowledge, or ask coding/reasoning questions via Ollama\n"
                "• Productivity: volume, brightness, tabs, clipboard, screenshots, system/battery status, time/date, tasks, memories, or math."
            )
            emit("model", text=reply)
            emit("turn_end", interrupted=False)
            if from_voice:
                self._speak_offline_tts("I am here in offline mode. What can I do for you?")
            self.set_state(self._rest_state())
            return True

        offline_act = match_offline_command(text)
        if offline_act is None:
            # Hybrid Local AI fallback: if Ollama is running with an installed model, use OfflineAgent
            if offline_ollama.is_available(timeout=0.8) and offline_ollama.select_best_model(vision=False):
                self.set_state("thinking")
                agent_res = offline_agent.run_turn(text)
                used_model = agent_res.get("model") or "local Ollama"
                agent_msg = str(agent_res.get("message") or "").strip()
                if agent_res.get("ok"):
                    msg = f"[Offline AI • {used_model}] {agent_msg}".strip()
                    emit("model", text=msg)
                    emit("turn_end", interrupted=False)
                    if from_voice and self.voice_output:
                        self._speak_offline_tts(agent_msg)
                    self.set_state(self._rest_state())
                    return True
                if agent_res.get("cancelled") or agent_msg:
                    emit("model", text=agent_msg or "Stopped the active offline task.")
                    emit("turn_end", interrupted=bool(agent_res.get("cancelled")))
                    self.set_state(self._rest_state())
                    return True
                self.set_state(self._rest_state())
            return False

        self.set_state("executing")
        act_name = offline_act.get("action", "")
        b_res = live_action_broker.execute(offline_act)
        raw_out = b_res.get("result") if b_res.get("ok") else b_res

        msg = ""
        if isinstance(raw_out, dict):
            # Format human-readable responses for time, tasks, memories, clipboard, and system status
            if act_name == "task_control" and offline_act.get("arguments", {}).get("action") == "now" and raw_out.get("local_time"):
                msg = f"Current local date & time: {raw_out.get('local_time')} ({raw_out.get('timezone', 'local')})."
            elif act_name == "task_control" and "tasks" in raw_out:
                t_list = raw_out.get("tasks") or []
                if not t_list:
                    msg = "You have no saved tasks."
                else:
                    titles = ", ".join(f"{t.get('title', 'Task')} [{t.get('status', 'active')}]" for t in t_list[:8])
                    msg = f"{raw_out.get('message', '')} {titles}"
            elif act_name == "memory_control" and "memories" in raw_out:
                m_list = raw_out.get("memories") or []
                if not m_list:
                    msg = "You have no saved memories."
                else:
                    items_str = ", ".join(f"{m.get('key')}: {m.get('value')}" for m in m_list[:8])
                    msg = f"{raw_out.get('message', '')} {items_str}"
            elif act_name == "memory_control" and isinstance(raw_out.get("memory"), dict):
                mem = raw_out["memory"]
                msg = f"{mem.get('key', 'Memory')}: {mem.get('value', '')}"
            elif act_name == "system_status" and raw_out.get("ok"):
                cpu = raw_out.get("cpu_percent")
                ram = raw_out.get("memory_percent")
                bat = raw_out.get("battery_percent")
                bat_str = f", Battery: {bat}%" if bat is not None else ""
                msg = f"System status — CPU: {cpu}%, RAM: {ram}%{bat_str}."
            elif act_name == "clipboard_control" and raw_out.get("ok") and raw_out.get("text"):
                preview = str(raw_out["text"])[:200]
                msg = f"Clipboard: {preview}"
            else:
                msg = str(raw_out.get("message") or raw_out.get("error") or "")
        else:
            msg = str(raw_out or "")

        if not msg:
            msg = f"Completed {offline_act.get('description') or act_name}."

        offline_context.add_turn("user", text)
        offline_context.add_turn("assistant", msg)
        emit("tool", name=act_name, result=msg)
        emit("model", text=msg)
        emit("turn_end", interrupted=False)
        if from_voice and self.voice_output:
            self._speak_offline_tts(msg)
        self.set_state(self._rest_state())
        return True

    async def _execute_offline_action(self, text: str, from_voice: bool = False) -> bool:
        """Async wrapper around execute_offline_action_sync."""
        return await asyncio.to_thread(self.execute_offline_action_sync, text, from_voice)

    def _get_offline_vosk_recognizer(self):
        if self._offline_vosk_rec is not None:
            return self._offline_vosk_rec
        try:
            import vosk
            vosk.SetLogLevel(-1)
            # Reuse cached Vosk model (with 30s retry cooldown in nova.audio.vosk_wake; never permanently latch failure)
            model = _get_vosk_model()
            if model is None:
                return None
            self._offline_vosk_rec = vosk.KaldiRecognizer(model, 16000)
            return self._offline_vosk_rec
        except Exception as e:
            emit("log", text=f"[Offline Voice] Vosk recognizer unavailable: {e}")
            return None

    async def _process_offline_voice_pcm(self, raw_pcm: bytes, is_speech: bool, now: float):
        rec = self._get_offline_vosk_recognizer()
        if rec is None:
            return
        if is_speech:
            self._offline_last_speech_ts = now
            utt_buf = getattr(self, "_offline_utterance_pcm", None)
            if utt_buf is None:
                utt_buf = bytearray()
                self._offline_utterance_pcm = utt_buf
            if len(utt_buf) < 192000:  # cap at 6s @ 16kHz int16
                utt_buf.extend(raw_pcm)

        def _instant_dedupe_key(text_val: str) -> str:
            act = _match_streaming_instant_control(text_val)
            if act is None:
                return ""
            return f"{act.action}:{json.dumps(act.arguments, sort_keys=True)}"

        spoken = ""
        if rec.AcceptWaveform(raw_pcm):
            res = json.loads(rec.Result() or "{}")
            cand = (res.get("text") or "").replace("[unk]", " ").strip()
            self._offline_partial = ""
            # H3: Dedupe finalized waveform against recently fired act-while-talking partial
            dkey = _instant_dedupe_key(cand) if _skycore_mode_state.get("skycore_active") else ""
            if dkey and dkey == getattr(self, "_last_instant_partial_cmd", "") and (now - float(getattr(self, "_last_instant_partial_ts", 0.0) or 0.0)) < 1.2:
                return
            spoken = cand
        else:
            part = json.loads(rec.PartialResult() or "{}")
            p_txt = (part.get("partial") or "").replace("[unk]", " ").strip()
            if p_txt:
                # Step 2 + H3: Fire 100% reversible standalone controls immediately on live partial
                # with normalized action dedupe key and early return when suppressed by cooldown.
                dkey = _instant_dedupe_key(p_txt) if _skycore_mode_state.get("skycore_active") else ""
                if dkey:
                    last_cmd = str(getattr(self, "_last_instant_partial_cmd", "") or "")
                    last_ts = float(getattr(self, "_last_instant_partial_ts", 0.0) or 0.0)
                    if dkey == last_cmd and (now - last_ts) < 1.2:
                        self._offline_partial = ""
                        return
                    self._last_instant_partial_cmd = dkey
                    self._last_instant_partial_ts = now
                    spoken = p_txt
                    self._offline_partial = ""
                    rec.Reset()
                if not spoken:
                    if p_txt != self._offline_partial:
                        self._offline_partial = p_txt
                        self._offline_partial_ts = now
                    elif (not is_speech) and (now - self._offline_partial_ts >= 0.55):
                        spoken = self._offline_partial
                        self._offline_partial = ""
                        rec.Reset()

        spoken = _normalize_voice_transcript(spoken)
        if not spoken:
            if (not is_speech) and (not self._offline_partial) and (now - float(getattr(self, "_offline_last_speech_ts", 0.0) or 0.0)) > 1.8:
                if getattr(self, "_offline_utterance_pcm", None):
                    self._offline_utterance_pcm.clear()
            return
        if spoken.lower() in ("hey", "nova", "hey nova"):
            if getattr(self, "_offline_utterance_pcm", None) is not None:
                self._offline_utterance_pcm.clear()
            return

        # Owner Voice Lock gate: verify speaker locally BEFORE dispatching any voice command,
        # SkyCore activation, or cloud STT refinement (unverified audio is never sent to Gemini).
        utt_pcm = bytes(getattr(self, "_offline_utterance_pcm", b"") or b"")
        if getattr(self, "_offline_utterance_pcm", None) is not None:
            self._offline_utterance_pcm.clear()
        ovl = _get_owner_voice_lock()
        ovl.reload_from_disk(only_if_changed=True)
        if ovl.enabled:
            vres = await asyncio.to_thread(ovl.verify_pcm16, utt_pcm)
            if not vres.accepted:
                emit(
                    "log",
                    text=(
                        f"[Owner Voice Lock] Ignored unverified speaker "
                        f"({vres.reason}, sim={vres.similarity:.2f}/{vres.threshold:.2f}, {vres.latency_ms:.0f}ms)."
                    ),
                )
                return

        # High-accuracy STT routing (runs ONLY after Owner Voice Lock passes):
        # - Quick local deterministic commands matched by Vosk execute in 0 ms (no extra STT wait).
        # - Online / Hybrid mode: Gemini Fast Audio STT primary -> Faster-Whisper local fallback -> Vosk fallback.
        # - Offline mode (or no Gemini client): Faster-Whisper local offline STT (0 network) -> Vosk fallback.
        _sc_active_now = bool(_skycore_mode_state.get("skycore_active"))
        _sc_kind_fast = parse_skycore_trigger(spoken, skycore_active=_sc_active_now)[0]
        _is_fast_deterministic = (
            (match_voice_control_command(spoken) is not None)
            or bool(parse_bulk_permission_voice_command(spoken))
            or (_sc_kind_fast in ("activate", "deactivate"))
            or (match_offline_command(spoken) is not None)
            or (spoken.lower() in ("stop task", "cancel task", "cancel offline task", "stop offline task", "abort task"))
        )
        if not _is_fast_deterministic and len(utt_pcm) >= _STT_MIN_AUDIO_BYTES:
            _stt_res = None
            _use_gemini_stt = (
                getattr(self, "_preferred_ai_mode", "hybrid") != "offline"
                and getattr(self, "client", None) is not None
            )
            if _use_gemini_stt:
                try:
                    _stt_res = await asyncio.wait_for(
                        asyncio.to_thread(_transcribe_pcm16_with_gemini, self.client, utt_pcm),
                        timeout=3.5,
                    )
                except asyncio.TimeoutError:
                    emit("log", text=f"[Voice STT] Gemini audio transcription timed out; falling back to local Faster-Whisper.")
                except Exception as _stt_err:
                    emit("log", text=f"[Voice STT] Gemini audio transcription error ({_stt_err}); falling back to local Faster-Whisper.")

            # Offline mode primary OR Online/Hybrid fallback when Gemini was unavailable/failed
            if _stt_res is None:
                try:
                    _stt_res = await asyncio.wait_for(
                        asyncio.to_thread(_transcribe_pcm16_with_whisper, utt_pcm),
                        timeout=4.5,
                    )
                except asyncio.TimeoutError:
                    emit("log", text=f"[Voice STT] Faster-Whisper timed out; using local Vosk ('{spoken}').")
                except Exception as _w_err:
                    emit("log", text=f"[Voice STT] Faster-Whisper unavailable ({_w_err}); using local Vosk ('{spoken}').")

            if _stt_res is not None:
                if _stt_res.source == "noise_filtered":
                    emit(
                        "log",
                        text=f"[Voice STT] Ignored background noise (Vosk='{spoken}', {_stt_res.source}/{_stt_res.model}, {_stt_res.latency_ms:.0f}ms).",
                    )
                    return
                if _stt_res.text:
                    if _stt_res.text.lower() != spoken.lower():
                        emit(
                            "log",
                            text=f"[Voice STT] Refined '{spoken}' -> '{_stt_res.text}' ({_stt_res.source}/{_stt_res.model}, {_stt_res.latency_ms:.0f}ms).",
                        )
                    spoken = _stt_res.text

        if _is_likely_noise_transcript(spoken) or spoken.lower() in ("hey", "nova", "hey nova"):
            return

        emit("user", text=spoken)
        vc_hit = match_voice_control_command(spoken)
        if vc_hit is not None:
            await self.handle_voice_control_async(vc_hit["control"], from_voice=True)
            return
        bulk_perm = parse_bulk_permission_voice_command(spoken)
        if bulk_perm == "grant_all":
            res_bp = grant_all_session_permissions_user(source="offline_voice")
            reply_bp = res_bp["message"]
            emit("model", text=reply_bp)
            emit("turn_end", interrupted=False)
            if self.voice_output:
                self._speak_offline_tts(reply_bp)
            self.set_state(self._rest_state())
            return
        if bulk_perm == "revoke_all":
            res_bp = manage_permission("revoke", "all")
            reply_bp = res_bp["message"]
            emit("model", text=reply_bp)
            emit("turn_end", interrupted=False)
            if self.voice_output:
                self._speak_offline_tts(reply_bp)
            self.set_state(self._rest_state())
            return
        if await self._handle_skycore_utterance_async(spoken, source="offline_voice", from_voice=True):
            return
        if " ".join(spoken.lower().split()) in ("stop task", "cancel task", "cancel offline task", "stop offline task", "abort task"):
            offline_agent.cancel()
            if skycore_engine.is_active:
                skycore_engine.abort("Cancelled by user voice command.")
            self.stop_offline_tts()
            emit("model", text="Stopped the active task.")
            emit("turn_end", interrupted=True)
            self.set_state(self._rest_state())
            return

        if self._active_offline_voice_task is not None and not self._active_offline_voice_task.done():
            emit("log", text=f"[Offline Voice] Ignored overlapping utterance while busy: '{spoken}'")
            return

        async def _run_offline_spoken(s_txt: str):
            handled = await self._execute_offline_action(s_txt, from_voice=True)
            if not handled:
                emit(
                    "model",
                    text=(
                        f"I heard '{s_txt}'. For free-form offline voice answers, start Ollama with a local model "
                        "(e.g. 'ollama pull qwen2.5:3b') or connect to Gemini Live. Deterministic commands like "
                        "'open calculator', 'mute volume', 'system status', or 'stop listening' work anytime."
                    ),
                )
                emit("turn_end", interrupted=False)

        t_off = asyncio.create_task(_run_offline_spoken(spoken))
        self._active_offline_voice_task = t_off
        self.tool_tasks.add(t_off)
        t_off.add_done_callback(self.tool_tasks.discard)

    async def _handle_skycore_utterance_async(self, text: str, source: str = "text", from_voice: bool = False) -> bool:
        """Unified SkyCore activation, deactivation, and task-routing handler for text, Live voice, and offline voice."""
        sc_active = bool(_skycore_mode_state.get("skycore_active"))
        sc_kind, sc_goal = parse_skycore_trigger(text, skycore_active=sc_active)
        if sc_kind == "none":
            return False

        # Safe runtime diagnostics (zero API keys, credentials, or screen content)
        cur_mode = getattr(self, "_preferred_ai_mode", "hybrid")
        _skycore_mode_state["mode"] = cur_mode
        engine_ok = skycore_engine is not None
        orch_ok = skycore_orchestrator is not None
        provs = skycore_provider_registry.list_ids() if skycore_provider_registry is not None else []
        emit(
            "log",
            text=(
                f"[SkyCore Diag] trigger={sc_kind} source={source} engine_ready={engine_ok} "
                f"orchestrator_ready={orch_ok} ai_mode={cur_mode} providers={provs}"
            ),
        )

        if not engine_ok or not orch_ok:
            err_msg = "SkyCore could not activate because the SkyCore engine or provider orchestrator is not initialized."
            emit("log", text=f"[SkyCore Diag] activation_failed reason={err_msg}")
            emit("model", text=err_msg)
            emit("turn_end", interrupted=False)
            self.set_state(self._rest_state())
            return True

        if sc_kind == "clarify":
            emit("log", text=f"[SkyCore Diag] trigger=clarify source={source} reason=ambiguous_fragment")
            reply = "I heard a partial command. Did you mean SkyCore? Please say 'Switch to SkyCore mode' to confirm."
            emit("model", text=reply)
            emit("turn_end", interrupted=False)
            if from_voice and self.voice_output:
                self._speak_offline_tts(reply)
            self.set_state(self._rest_state())
            return True

        if sc_kind == "activate":
            _skycore_mode_state["skycore_active"] = True
            # End Gemini Live audio input stream cleanly so Gemini stops listening/talking during Ultra Mode
            if self.session is not None and self.ready.is_set():
                try:
                    async with self.send_lock:
                        await self.session.send_realtime_input(audio_stream_end=True)
                except Exception:
                    pass
            emit(
                "skycore_state",
                run_id="",
                goal="SkyCore Autonomous Mode",
                state="READY",
                active=True,
                skycore_active=True,
                current_step=0,
                max_steps=0,
                last_message="SkyCore active — tell me a desktop task or say 'Exit SkyCore'.",
            )
            emit("log", text=f"[SkyCore Diag] activation=success state=READY source={source}")
            vosk_warn = ""
            # H7: Warn user clearly if local Vosk model is unavailable for Ultra Mode voice input
            if from_voice and callable(getattr(self, "_get_offline_vosk_recognizer", None)):
                try:
                    if self._get_offline_vosk_recognizer() is None:
                        vosk_warn = " (Local Vosk voice model not installed — use chat, the Floating Pill, or Ctrl+Shift+U.)"
                        emit("log", text="[SkyCore Warn] Ultra Mode voice input requires local Vosk model.")
                except Exception:
                    pass
            reply = f"Switched to Nova SkyCore autonomous mode. Describe your desktop task, or say 'Exit SkyCore' to return to normal Nova mode.{vosk_warn}"
            emit("model", text=reply)
            emit("turn_end", interrupted=False)
            if from_voice and self.voice_output:
                self._speak_offline_tts(reply)
            self.set_state(self._rest_state())
            return True

        if sc_kind == "deactivate":
            _skycore_mode_state["skycore_active"] = False
            # Keep Gemini Live muted briefly while SAPI speaks the exit confirmation (prevents double-talking)
            self._suppress_model_turn_until = max(
                float(getattr(self, "_suppress_model_turn_until", 0.0) or 0.0),
                time.monotonic() + 2.5,
            )
            if skycore_engine.is_active:
                skycore_engine.abort("Exited SkyCore mode.")
            emit(
                "skycore_state",
                run_id="",
                goal="",
                state="IDLE",
                active=False,
                skycore_active=False,
                current_step=0,
                max_steps=0,
                last_message="Returned to normal Nova mode.",
            )
            emit("log", text=f"[SkyCore Diag] deactivation=success state=IDLE source={source}")
            reply = "Returned to normal Nova mode."
            emit("model", text=reply)
            emit("turn_end", interrupted=False)
            if from_voice and self.voice_output:
                self._speak_offline_tts(reply)
            self.set_state(self._rest_state())
            return True

        if sc_kind == "run" and sc_goal:
            was_active = bool(_skycore_mode_state.get("skycore_active"))
            _skycore_mode_state["skycore_active"] = True
            # H4: End Gemini Live audio input cleanly when transitioning into Ultra Mode via inline 'run'
            if not was_active and getattr(self, "session", None) is not None and getattr(self, "ready", None) is not None and self.ready.is_set():
                try:
                    async with self.send_lock:
                        await self.session.send_realtime_input(audio_stream_end=True)
                except Exception:
                    pass
            if skycore_engine.is_active:
                skycore_engine.steer(sc_goal)
                emit("log", text=f"[SkyCore Diag] routed=steer source={source}")
                reply = f"Sent steering update to active SkyCore task: {sc_goal}"
                emit("model", text=reply)
                emit("turn_end", interrupted=False)
                if from_voice and self.voice_output:
                    self._speak_offline_tts(reply)
            else:
                _skycore_mode_state["notify_chat"] = True
                _skycore_mode_state["notify_voice_fn"] = (
                    (lambda txt: self._speak_offline_tts(txt)) if (from_voice and self.voice_output) else None
                )
                # Strict two-stage 1-Step Reflex Bypass (0ms for unambiguous single actions;
                # still routes strictly through SkyCoreEngine -> SkySafetyGate -> ApprovedActionBroker)
                try:
                    reflex_act = _match_skycore_reflex(sc_goal)
                    if reflex_act is not None:
                        skycore_engine.start_task_async(
                            sc_goal,
                            [reflex_act],
                            observer=lambda _step: {},
                            config=_SkyTaskConfig(
                                max_steps=1,
                                enable_emergency_stop=False,
                                enable_takeover_detection=False,
                            ),
                        )
                        emit("log", text=f"[SkyCore Diag] routed=reflex action={reflex_act.action} source={source} ai_mode={cur_mode}")
                    else:
                        sc_planner = _SkyCoreModelPlanner(orchestrator=skycore_orchestrator)
                        skycore_engine.start_task_async(sc_goal, sc_planner, config=_SkyTaskConfig())
                        emit("log", text=f"[SkyCore Diag] routed=start_task source={source} ai_mode={cur_mode}")
                except Exception as exc:
                    # C2: Reset notify flags on startup failure so text_worker never crashes or leaks state
                    _skycore_mode_state["notify_chat"] = False
                    _skycore_mode_state.pop("notify_voice_fn", None)
                    err_reply = f"SkyCore could not start '{sc_goal}': {exc}"
                    emit("error", text=err_reply)
                    emit("turn_end", interrupted=True)
                    self.set_state(self._rest_state())
                    return True
                reply = f"SkyCore started: {sc_goal}"
                emit("model", text=reply)
                emit("turn_end", interrupted=False)
                if from_voice and self.voice_output:
                    self._speak_offline_tts(reply)
            self.set_state(self._rest_state())
            return True

        return False

    async def text_worker(self):
        while not self.closing:
            text = await self.text_q.get()
            # Deterministic productivity commands (Daily Briefing, Calendar, Gmail) work reliably Online & Offline
            from nova_productivity import try_handle_productivity_command
            prod_reply = await asyncio.to_thread(
                try_handle_productivity_command, text, lambda: task_control(action="list")
            )
            if prod_reply is not None:
                emit("model", text=prod_reply)
                emit("turn_end", interrupted=False)
                if self.voice_output:
                    self._speak_offline_tts(prod_reply.replace("•", ""))
                self.set_state(self._rest_state())
                continue
            # Direct chat mode-switch commands ("switch to offline mode", "online mode", "hybrid mode")
            low_mode_cmd = " ".join((text or "").strip().lower().split())
            _mode_switch_map = {
                "offline mode": "offline",
                "switch to offline mode": "offline",
                "use offline mode": "offline",
                "go offline": "offline",
                "online mode": "online",
                "switch to online mode": "online",
                "use online mode": "online",
                "go online": "online",
                "hybrid mode": "hybrid",
                "switch to hybrid mode": "hybrid",
                "use hybrid mode": "hybrid",
            }
            if low_mode_cmd in _mode_switch_map:
                target_m = _mode_switch_map[low_mode_cmd]
                await self._apply_ai_mode_async(target_m, notify_chat=True)
                continue
            bulk_perm = parse_bulk_permission_voice_command(text)
            if bulk_perm == "grant_all":
                res_bp = grant_all_session_permissions_user(source="chat")
                reply_bp = res_bp["message"]
                emit("model", text=reply_bp)
                emit("turn_end", interrupted=False)
                if self.voice_output:
                    self._speak_offline_tts(reply_bp)
                self.set_state(self._rest_state())
                continue
            if bulk_perm == "revoke_all":
                res_bp = manage_permission("revoke", "all")
                reply_bp = res_bp["message"]
                emit("model", text=reply_bp)
                emit("turn_end", interrupted=False)
                if self.voice_output:
                    self._speak_offline_tts(reply_bp)
                self.set_state(self._rest_state())
                continue

            # C1: Never route internal Gemini Live [System notification: ...] prompts into SkyCore Ultra Mode
            if not str(text or "").lstrip().startswith("[System notification:"):
                if await self._handle_skycore_utterance_async(text, source="text", from_voice=False):
                    continue

            # If strict Offline Mode is active, execute offline immediately (never wait on or call Gemini Cloud)
            if self._preferred_ai_mode == "offline":
                if await self._execute_offline_action(text, from_voice=False):
                    continue
                self.set_state(self._rest_state())
                emit("error", text="Offline Local Mode is active. Deterministic commands work anytime, or start Ollama for local AI replies.")
                continue

            # Online / Hybrid Mode: wait briefly for Gemini Live to finish connecting before falling back
            sent = False
            if self.client is not None:
                for _attempt in range(2):
                    try:
                        await asyncio.wait_for(self.ready.wait(), 2.5)
                    except asyncio.TimeoutError:
                        break
                    sess = self.session
                    if sess is None or self._preferred_ai_mode == "offline":
                        continue
                    try:
                        self.set_state("thinking")
                        async with self.send_lock:
                            try:
                                await sess.send_realtime_input(text=text)
                            except TypeError:
                                await sess.send_client_content(
                                    turns=types.Content(role="user", parts=[types.Part.from_text(text=text)]),
                                    turn_complete=True,
                                )
                        sent = True
                        if not text.startswith("[System notification:"):
                            offline_context.add_turn("user", text)
                        break
                    except asyncio.CancelledError:
                        raise
                    except Exception as e:
                        emit("log", text=f"[chat] send failed: {type(e).__name__}: {e}")
                        await asyncio.sleep(0.25)

            # Seamless Online Text API fallback when Gemini Live WebSocket is temporarily unavailable
            if not sent and self.client is not None and self._preferred_ai_mode in ("online", "hybrid"):
                fallback_reply = await asyncio.to_thread(self._generate_online_text_fallback, text)
                if fallback_reply:
                    emit("model", text=fallback_reply)
                    emit("turn_end", interrupted=False)
                    if not text.startswith("[System notification:"):
                        offline_context.add_turn("user", text)
                        offline_context.add_turn("assistant", fallback_reply)
                    self.set_state(self._rest_state())
                    sent = True

            if not sent:
                if self._preferred_ai_mode == "online":
                    self.set_state(self._rest_state())
                    if self.client is None:
                        emit("error", text="Online Mode requires a GEMINI_API_KEY (add one in Settings → API Key, or switch to Offline Mode).")
                    else:
                        emit("error", text="Online Mode could not reach Gemini right now. Check your internet connection or switch to Hybrid/Offline Mode.")
                    continue
                if not await self._execute_offline_action(text, from_voice=False):
                    self.set_state(self._rest_state())
                    emit("error", text="Gemini Live is currently offline. Local commands (e.g., 'open calculator', 'open downloads', 'mute volume', 'take screenshot', 'system status', 'what time is it') work offline right now!")

    def _generate_online_text_fallback(self, text: str) -> str:
        """Fallback to standard Gemini Flash generate_content when Gemini Live WebSocket is unavailable."""
        if self.client is None or self._preferred_ai_mode == "offline":
            return ""
        try:
            from screen_agent import get_vision_models
            candidates = get_vision_models() or ["gemini-2.5-flash", "gemini-2.0-flash"]
        except Exception:
            candidates = ["gemini-2.5-flash", "gemini-2.0-flash"]
        recent = ""
        try:
            hist = offline_context.get_recent_turns(limit=4) if hasattr(offline_context, "get_recent_turns") else []
            if hist:
                recent = "\n".join(f"{t.get('role', 'user')}: {t.get('content', '')}" for t in hist) + "\n"
        except Exception:
            pass
        prompt = f"{recent}user: {text}" if recent else text
        for model_name in candidates[:3]:
            try:
                resp = self.client.models.generate_content(
                    model=model_name,
                    contents=prompt,
                    config=types.GenerateContentConfig(
                        system_instruction="You are Glass Nova, a concise, helpful Windows AI desktop assistant.",
                        temperature=0.4,
                        max_output_tokens=700,
                    ),
                )
                ans = str(getattr(resp, "text", "") or "").strip()
                if ans:
                    emit("log", text=f"[chat] Answered via Gemini Text API fallback ({model_name}).")
                    return ans
            except Exception:
                continue
        return ""

    async def _apply_ai_mode_async(self, req_mode: str, notify_chat: bool = False):
        req_mode = str(req_mode or "hybrid").strip().lower()
        if req_mode not in ("offline", "hybrid", "online"):
            return
        try:
            import screen_agent
            screen_agent.set_offline_mode(req_mode == "offline")
        except Exception:
            pass
        if req_mode == "online" and self.client is None:
            self._preferred_ai_mode = "offline"
            _skycore_mode_state["mode"] = "offline"
            try:
                import screen_agent
                screen_agent.set_offline_mode(True)
            except Exception:
                pass
            provider = self._detect_offline_provider_label()
            self.voice_state.set_ai_backend("offline", provider)
            self.emit_voice_state()
            msg = "Online mode requires GEMINI_API_KEY in Settings → API Key. Staying in Offline Local Mode."
            emit("log", text=f"[AI Mode] {msg}")
            if notify_chat:
                emit("model", text=msg)
                emit("turn_end", interrupted=False)
                self.set_state(self._rest_state())
            return

        self._preferred_ai_mode = req_mode
        _skycore_mode_state["mode"] = req_mode
        if req_mode == "offline":
            self.ready.clear()
            sess = self.session
            self.session = None
            if sess is not None:
                try:
                    await sess.close()
                except Exception:
                    pass
        else:
            self._mode_wake_evt.set()
        provider = self._detect_offline_provider_label() if req_mode == "offline" else (
            f"Gemini Live ({MODEL})" if (self.ready.is_set() and self.session is not None) else "Connecting to Gemini..."
        )
        self.voice_state.set_ai_backend(req_mode, provider)
        self.emit_voice_state()
        emit("log", text=f"[AI Mode] Preference set to '{req_mode}'.")
        if notify_chat:
            labels = {
                "offline": "Switched to Offline Local Mode (100% local, zero cloud calls).",
                "online": "Switched to Online Mode (Gemini Cloud).",
                "hybrid": "Switched to Hybrid Mode (Gemini Online with automatic Offline fallback).",
            }
            emit("model", text=labels[req_mode])
            emit("turn_end", interrupted=False)
            self.set_state(self._rest_state())

    async def _handle_image_prompt(self, text: str, image_b64: str, mime_type: str = "image/jpeg"):
        """Analyze a user-attached image with Gemini Vision (or local Ollama vision when offline) and share context with Live."""
        import base64
        try:
            img_bytes = base64.b64decode(image_b64)
        except Exception as e:
            emit("error", text=f"Could not decode attached image: {e}")
            return
        prompt = str(text or "").strip() or "Describe and explain what is in this image."
        self.set_state("thinking")

        def _analyze_sync() -> str:
            from screen_agent import get_client, generate_screen_vision
            vision_prompt = (
                f"The user attached an image and asked: {prompt}\n"
                "Answer clearly and concisely based directly on what you see in the image. "
                "Do not reveal or transcribe passwords, API keys, or payment secrets."
            )
            if self._preferred_ai_mode == "offline" or self.client is None:
                local_res = offline_ollama.analyze_image_local(
                    image_bytes=img_bytes,
                    question=vision_prompt,
                    require_screen_permission=False,
                )
                if local_res.get("ok") and local_res.get("message"):
                    return str(local_res["message"]).strip()
                raise RuntimeError(str(local_res.get("message") or "Offline image analysis requires Ollama with a vision model (e.g., moondream)."))
            try:
                client = get_client()
                return str(generate_screen_vision(client, img_bytes, vision_prompt, "Attached Image") or "").strip()
            except Exception as online_err:
                if self._preferred_ai_mode == "hybrid":
                    try:
                        local_res = offline_ollama.analyze_image_local(
                            image_bytes=img_bytes,
                            question=vision_prompt,
                            require_screen_permission=False,
                        )
                        if local_res.get("ok") and local_res.get("message"):
                            return str(local_res["message"]).strip()
                    except Exception:
                        pass
                raise online_err

        try:
            answer = await asyncio.to_thread(_analyze_sync)
            if not answer:
                answer = "I received the image, but could not generate a description."
            emit("model", text=answer)
            emit("turn_end", interrupted=False)
            offline_context.add_turn("user", f"[Attached image] {prompt}")
            offline_context.add_turn("assistant", answer)
            if self.voice_output:
                self._speak_offline_tts(answer)
            # Also sync a concise visual summary into the live session so follow-up questions remember the image
            if self.ready.is_set() and self.session is not None:
                sess = self.session
                summary_note = (
                    f"[System context: The user just attached an image and asked '{prompt}'. "
                    f"You already answered them with this visual analysis: {answer[:800]}. "
                    "Do not reply to this context note; just remember it for follow-up questions.]"
                )
                try:
                    async with self.send_lock:
                        await sess.send_client_content(
                            turns=types.Content(role="user", parts=[types.Part.from_text(text=summary_note)]),
                            turn_complete=False,
                        )
                except Exception:
                    pass
        except Exception as e:
            emit("error", text=f"Could not analyze attached image: {e}")
        finally:
            self.set_state(self._rest_state())

    async def mic_start(self):
        async with self._mic_lock:
            if self.closing:
                return
            if self.mic_task is not None and not self.mic_task.done():
                emit("mic", v="on" if self.mic_on else "starting")
                self.voice_state.set_mic_listening(True)
                self.emit_voice_state()
                return
            if sd is None:
                emit("mic", v="error", text=f"Microphone unavailable (audio library problem: {_SD_ERROR}).")
                self.voice_state.set_mic_listening(False)
                self.emit_voice_state()
                return
            emit("mic", v="starting")
            self.voice_state.set_mic_listening(True)
            self.emit_voice_state()
            self.mic_task = asyncio.create_task(self._mic_main())

    async def mic_stop(self, manual: bool = True):
        async with self._mic_lock:
            task, self.mic_task = self.mic_task, None
            if task is not None:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            self.mic_on = False
            _mic_stream_state["active"] = False
            ducker.set_listening(False)
            self.voice_state.set_mic_listening(False, manual=manual)
            emit("mic", v="off")
            self.emit_voice_state()
            sess = self.session
            if sess is not None:
                try:
                    async with self.send_lock:
                        await sess.send_realtime_input(audio_stream_end=True)
                except Exception:
                    pass
            if self.state == "listening":
                self.set_state("idle")

    async def _send_audio(self, data):
        global MIC_NOISE_GATE_RMS
        if _pending_perms:
            return
        now = time.monotonic()
        raw_input_pcm = data
        is_speech_frame = False
        if not _mic_stream_state.get("barge_in_triggered") and (
            (self._wake_greet_until and now < self._wake_greet_until)
            or _is_mic_muted_for_echo()
            or self.state in ("speaking", "thinking")
        ):
            # Send a few frames of digital silence to cleanly close any active server VAD turn, then suppress mic upload
            sent_silent = int(_mic_stream_state.get("silent_frames_sent", 0) or 0)
            if sent_silent >= 3:
                return
            _mic_stream_state["silent_frames_sent"] = sent_silent + 1
            data = b"\x00" * len(data)
        else:
            rms = _pcm16_rms(data)
            ambient = float(_mic_stream_state.get("ambient_rms", 42.0) or 42.0)
            if rms < nova_audio.MIC_NOISE_GATE_RMS * 1.15:
                alpha = 0.14 if rms < ambient else 0.03
                ambient = max(12.0, min(320.0, (1.0 - alpha) * ambient + alpha * rms))
                _mic_stream_state["ambient_rms"] = ambient
            if _mic_stream_state.get("auto_nearest"):
                target_gate = max(85.0, min(480.0, ambient * 2.2 + 75.0))
                if abs(target_gate - nova_audio.MIC_NOISE_GATE_RMS) >= 12.0:
                    nova_audio.MIC_NOISE_GATE_RMS = round(target_gate, 1)
                    MIC_NOISE_GATE_RMS = nova_audio.MIC_NOISE_GATE_RMS
                    _mic_stream_state["sensitivity"] = _gate_rms_to_sensitivity(nova_audio.MIC_NOISE_GATE_RMS)

            if (now - float(_mic_stream_state.get("last_level_emit_ts", 0.0) or 0.0)) >= 0.06:
                _mic_stream_state["last_level_emit_ts"] = now
                emit(
                    "mic_level",
                    rms=round(rms, 1),
                    gate=round(nova_audio.MIC_NOISE_GATE_RMS, 1),
                    sensitivity=int(_mic_stream_state.get("sensitivity", 68)),
                    auto_nearest=bool(_mic_stream_state.get("auto_nearest", False)),
                    active=bool(rms >= nova_audio.MIC_NOISE_GATE_RMS),
                )

            if rms >= nova_audio.MIC_NOISE_GATE_RMS:
                is_speech_frame = True
                _mic_stream_state["voice_hangover_until"] = now + 0.65
                _mic_stream_state["silent_frames_sent"] = 0
            elif now < float(_mic_stream_state.get("voice_hangover_until", 0.0) or 0.0):
                is_speech_frame = True
                _mic_stream_state["silent_frames_sent"] = 0
            else:
                # Filter out quiet micro-sounds, static, and fan noise so they don't trigger false VAD interruptions
                data = b"\x00" * len(data)

        sess = self.session
        if (
            sess is None
            or not self.ready.is_set()
            or _skycore_mode_state.get("skycore_active")
            or getattr(self, "_preferred_ai_mode", "hybrid") == "offline"
        ):
            # Offline Voice Mode OR SkyCore Ultra Mode: transcribe full utterances locally via Vosk
            # (prevents Gemini Live double-talking and avoids incremental 1-word chunk triggers).
            await self._process_offline_voice_pcm(raw_input_pcm if is_speech_frame else data, is_speech_frame, now)
            return

        # Owner Voice Lock gate for Gemini Live: when OFF -> 0ms overhead; when ON -> verify speaker locally
        # on the first ~0.65s (or >=0.45s short utterance on speech end) before streaming audio to Gemini Live,
        # with bounded periodic re-verification (never extends lease indefinitely).
        ovl = _get_owner_voice_lock()
        ovl.reload_from_disk(only_if_changed=True)
        if ovl.enabled:
            live_buf = getattr(self, "_owner_live_buf", None)
            if live_buf is None:
                live_buf = bytearray()
                self._owner_live_buf = live_buf
            verified_until = float(getattr(self, "_owner_live_verified_until", 0.0) or 0.0)
            reject_until = float(getattr(self, "_owner_live_reject_until", 0.0) or 0.0)
            if not is_speech_frame:
                if len(live_buf) >= int(16000 * 0.45) * 2 and now >= reject_until and not getattr(self, "_owner_live_verifying", False):
                    self._owner_live_verifying = True
                    try:
                        chunk_bytes = bytes(live_buf)
                        vres = await asyncio.to_thread(ovl.verify_pcm16, chunk_bytes)
                    finally:
                        self._owner_live_verifying = False
                    live_buf.clear()
                    post_now = time.monotonic()
                    if vres.accepted:
                        self._owner_live_verified_until = post_now + 2.5
                        data = chunk_bytes
                    else:
                        self._owner_live_reject_until = post_now + 0.85
                        return
                else:
                    if live_buf:
                        live_buf.clear()
                    if now >= verified_until:
                        return
            else:
                if now < reject_until:
                    live_buf.clear()
                    return
                if now >= verified_until:
                    if len(live_buf) < 48000:
                        live_buf.extend(raw_input_pcm)
                    if len(live_buf) < int(16000 * 0.65) * 2:
                        return
                    if getattr(self, "_owner_live_verifying", False):
                        return
                    self._owner_live_verifying = True
                    try:
                        chunk_bytes = bytes(live_buf)
                        vres = await asyncio.to_thread(ovl.verify_pcm16, chunk_bytes)
                    finally:
                        self._owner_live_verifying = False
                    live_buf.clear()
                    post_now = time.monotonic()
                    if not vres.accepted:
                        self._owner_live_reject_until = post_now + 0.85
                        emit(
                            "log",
                            text=(
                                f"[Owner Voice Lock] Blocked unverified speaker on live mic "
                                f"({vres.reason}, sim={vres.similarity:.2f}/{vres.threshold:.2f}, {vres.latency_ms:.0f}ms)."
                            ),
                        )
                        return
                    self._owner_live_verified_until = post_now + 2.5
                    data = chunk_bytes

        try:
            async with self.send_lock:
                await sess.send_realtime_input(audio=types.Blob(data=data, mime_type="audio/pcm;rate=16000"))
        except asyncio.CancelledError:
            raise
        except Exception:
            pass

    async def _mic_main(self):
        loop = asyncio.get_running_loop()
        q = asyncio.Queue(maxsize=32)

        def clear_q():
            try:
                while True:
                    q.get_nowait()
            except asyncio.QueueEmpty:
                pass

        def push(data):
            if _is_mic_muted_for_echo():
                clear_q()
                return
            if q.full():
                try:
                    q.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            q.put_nowait(data)

        def cb(indata, frames, time_info, status):
            raw = bytes(indata)
            if _is_mic_muted_for_echo():
                mic_rms = _pcm16_rms(raw)
                if _check_near_field_barge_in(mic_rms):
                    try:
                        loop.call_soon_threadsafe(self.player.interrupt)
                        loop.call_soon_threadsafe(self.stop_offline_tts)
                    except RuntimeError:
                        pass
                else:
                    try:
                        loop.call_soon_threadsafe(clear_q)
                    except RuntimeError:
                        pass
                    return
            if _pending_perms and not _is_mic_muted_for_echo():
                try:
                    # Apply live noise gate before feeding Vosk so background fan/room noise never auto-denies popups
                    perm_pcm = raw if _pcm16_rms(raw) >= nova_audio.MIC_NOISE_GATE_RMS else (b"\x00" * len(raw))
                    if _perm_audio_queue.full():
                        _perm_audio_queue.get_nowait()
                    _perm_audio_queue.put_nowait(perm_pcm)
                except Exception:
                    pass
                # Pause streaming mic audio to Gemini Live while a permission popup is waiting for voice approval
                return
            try:
                loop.call_soon_threadsafe(push, raw)
            except RuntimeError:
                pass

        failures = 0
        try:
            while not self.closing:
                try:
                    with sd.RawInputStream(samplerate=16000, blocksize=1024, channels=1, dtype="int16", callback=cb) as stream:
                        self.mic_on, failures = True, 0
                        _mic_stream_state["active"] = True
                        ducker.set_listening(True)
                        emit("mic", v="on")
                        if self.state == "idle":
                            self.set_state("listening")
                        while not self.closing:
                            try:
                                data = await asyncio.wait_for(q.get(), 1.0)
                            except asyncio.TimeoutError:
                                if not stream.active:
                                    raise OSError("the microphone stopped delivering audio")
                                continue
                            await self._send_audio(data)
                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    self.mic_on = False
                    _mic_stream_state["active"] = False
                    failures += 1
                    emit("log", text=f"[microphone] {type(e).__name__}: {e}")
                    if failures >= 3:
                        self.voice_state.set_mic_listening(False, manual=False)
                        emit("mic", v="error", text=f"Microphone unavailable: {e}")
                        self.emit_voice_state()
                        if self.state == "listening":
                            self.set_state("idle")
                        return
                    await asyncio.sleep(0.5)
        finally:
            self.mic_on = False
            _mic_stream_state["active"] = False
            ducker.set_listening(False)

    async def reminder_loop(self):
        while not self.closing:
            try:
                result = await asyncio.to_thread(task_control, action="due")
                if result.get("ok"):
                    for task in result.get("tasks", []):
                        if self.closing:
                            break
                        title = task.get("title", "Untitled task")
                        sess = self.session if (self.ready.is_set() and self._preferred_ai_mode != "offline") else None
                        if sess is not None:
                            notice = (
                                "[PC reminder scheduler] A saved reminder is due. Tell the user briefly: "
                                f"{title}. "
                                "Do not take any action on the task unless the user asks."
                            )
                            async with self.send_lock:
                                try:
                                    await sess.send_realtime_input(text=notice)
                                except TypeError:
                                    await sess.send_client_content(
                                        turns=types.Content(role="user", parts=[types.Part.from_text(text=notice)]),
                                        turn_complete=True,
                                    )
                        else:
                            emit("model", text=f"⏰ Reminder due: {title}")
                            emit("turn_end", interrupted=False)
                            if self.voice_output:
                                self._speak_offline_tts(f"Reminder: {title}")
                        await asyncio.to_thread(task_control, action="mark_reminded", task_id=task.get("id", ""))
                        emit("log", text=f"[reminder] due: {title}")
                        await asyncio.sleep(1)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                emit("log", text=f"[reminder] {type(e).__name__}: {e}")
            await asyncio.sleep(15)

    async def command_loop(self, cmd_q):
        while not self.closing:
            msg = await cmd_q.get()
            cmd = msg.get("cmd", "")
            try:
                if cmd == "text":
                    text = str(msg.get("text", "")).strip()[:16000]
                    if text:
                        route_res = NovaActionRouter().route(text, source="text")
                        if route_res.route == "direct" and route_res.intent is not None:
                            kind = route_res.intent.kind
                            if kind == "show_companion":
                                emit("ui_cmd", action="show_floating_bot")
                                emit("model", text="Showing the floating companion.")
                                emit("turn_end", interrupted=False)
                                continue
                            elif kind == "hide_companion":
                                emit("ui_cmd", action="hide_floating_bot")
                                emit("model", text="Hid the floating companion.")
                                emit("turn_end", interrupted=False)
                                continue
                            elif kind == "point_at_screen":
                                res = await asyncio.to_thread(point_at_screen)
                                emit("model", text=res.get("message", ""))
                                emit("turn_end", interrupted=False)
                                continue
                            elif kind == "workflow_record_start":
                                res = workflow_control(action="start_recording")
                                emit("model", text=res.get("message", ""))
                                emit("turn_end", interrupted=False)
                                continue
                            elif kind == "workflow_record_stop":
                                res = workflow_control(action="stop_recording")
                                emit("model", text=res.get("message", ""))
                                emit("turn_end", interrupted=False)
                                continue
                            elif kind == "walkthrough_next":
                                res = await asyncio.to_thread(walkthrough_control, action="next")
                                emit("model", text=res.get("message", ""))
                                emit("turn_end", interrupted=False)
                                continue
                            elif kind == "walkthrough_back":
                                res = await asyncio.to_thread(walkthrough_control, action="back")
                                emit("model", text=res.get("message", ""))
                                emit("turn_end", interrupted=False)
                                continue
                            elif kind == "walkthrough_stop":
                                res = await asyncio.to_thread(walkthrough_control, action="stop")
                                emit("model", text=res.get("message", ""))
                                emit("turn_end", interrupted=False)
                                continue
                            elif kind == "cancel_operation":
                                offline_agent.cancel()
                                if skycore_engine.is_active:
                                    skycore_engine.abort("Cancelled by user.")
                                self.stop_speaking_now()
                                if _active_workflow_player is not None:
                                    _active_workflow_player.cancel()
                                if workflow_recorder.is_recording:
                                    workflow_recorder.cancel()
                                    _emit_workflows_sync()
                                if _active_walkthrough is not None and _active_walkthrough.active:
                                    await asyncio.to_thread(walkthrough_control, action="stop")
                                emit("model", text="Cancelled active operation.")
                                emit("turn_end", interrupted=False)
                                continue
                        if " ".join(text.lower().split()) in ("stop task", "cancel task", "cancel offline task", "stop offline task", "abort task"):
                            offline_agent.cancel()
                            self.stop_speaking_now()
                            emit("model", text="Stopped the active offline task.")
                            emit("turn_end", interrupted=True)
                            self.set_state(self._rest_state())
                            continue
                        # Control Layer: intercept voice/chat listening & spoken-reply controls before AI generation
                        vc_hit = match_voice_control_command(text)
                        if vc_hit is not None:
                            await self.handle_voice_control_async(vc_hit["control"], from_voice=False)
                            continue
                        # Route through text_q so command_loop never blocks permission dialog responses (perm_response) or cancellation
                        self.text_q.put_nowait(text)
                elif cmd == "text_with_image":
                    text = str(msg.get("text") or "").strip()
                    image_b64 = str(msg.get("image_b64") or "").strip()
                    mime_type = str(msg.get("mime_type") or "image/jpeg").strip()
                    if image_b64:
                        img_task = asyncio.create_task(self._handle_image_prompt(text, image_b64, mime_type))
                        self.tool_tasks.add(img_task)
                        img_task.add_done_callback(self.tool_tasks.discard)
                    elif text:
                        self.text_q.put_nowait(text)
                elif cmd == "walkthrough_cmd":
                    w_act = msg.get("action", "status")
                    w_goal = msg.get("goal", "")
                    w_steps = msg.get("steps")

                    async def _run_wt(act=w_act, goal=w_goal, steps=w_steps):
                        try:
                            res = await asyncio.to_thread(walkthrough_control, action=act, goal=goal, steps=steps)
                            emit("log", text=f"[Walkthrough] {res.get('message', '')}")
                        except Exception as exc:
                            emit("log", text=f"[Walkthrough] Error: {exc}")

                    wt_task = asyncio.create_task(_run_wt())
                    self.tool_tasks.add(wt_task)
                    wt_task.add_done_callback(self.tool_tasks.discard)
                elif cmd == "workflow_cmd":
                    wf_act = msg.get("action", "list")
                    wf_name = msg.get("name", "")
                    wf_id = msg.get("workflow_id", "")
                    if wf_act == "replay":
                        threading.Thread(target=replay_saved_workflow, args=(wf_id,), daemon=True).start()
                    elif wf_act == "install_template":
                        tpl_id = str(msg.get("template_id") or wf_id).strip()
                        try:
                            wf_obj = instantiate_template(tpl_id, custom_name=wf_name or None)
                            workflow_store.save(wf_obj)
                            emit("log", text=f"[Workflow] Installed template '{wf_obj.name}' ({len(wf_obj.steps)} steps).")
                        except Exception as exc:
                            emit("log", text=f"[Workflow] Failed to install template '{tpl_id}': {exc}")
                        _emit_workflows_sync()
                    elif wf_act == "update_steps":
                        # Allow editing/updating a saved workflow's name and steps from the review/edit UI
                        from nova.workflows.security import _contains_sensitive_data as _wf_has_secret
                        target_id = str(wf_id).strip()
                        new_steps_raw = msg.get("steps", [])
                        clean_wf_name = (wf_name or "").strip()[:100]
                        if clean_wf_name and _wf_has_secret({}, clean_wf_name):
                            emit("log", text="[Workflow] Rejected workflow update: name appears to contain sensitive data.")
                            _emit_workflows_sync()
                            continue
                        for existing in workflow_store.list_workflows():
                            if existing.workflow_id == target_id:
                                valid_steps = []
                                rejected_count = 0
                                for s in new_steps_raw:
                                    if not isinstance(s, dict) or s.get("action") not in ALLOWLISTED_WORKFLOW_ACTIONS:
                                        rejected_count += 1
                                        continue
                                    s_act = str(s["action"]).strip()
                                    s_args = dict(s.get("arguments") or {})
                                    s_desc = str(s.get("description") or s_act)
                                    if _wf_has_secret(s_args, s_desc):
                                        rejected_count += 1
                                        continue
                                    ok_schema, _reason = validate_proposed_action({"action": s_act, "arguments": s_args})
                                    if not ok_schema:
                                        rejected_count += 1
                                        continue
                                    valid_steps.append(
                                        WorkflowStep.from_dict({
                                            "action": s_act,
                                            "arguments": s_args,
                                            "description": s_desc,
                                            "created_at": s.get("created_at") or time.time(),
                                        })
                                    )
                                updated = Workflow(
                                    workflow_id=existing.workflow_id,
                                    name=clean_wf_name or existing.name,
                                    created_at=existing.created_at,
                                    steps=valid_steps,
                                )
                                workflow_store.save(updated)
                                if rejected_count:
                                    emit("log", text=f"[Workflow] Skipped {rejected_count} invalid or sensitive step(s) while updating '{updated.name}'.")
                                break
                        _emit_workflows_sync()
                    else:
                        res = workflow_control(action=wf_act, name=wf_name, workflow_id=wf_id)
                        emit("log", text=f"[Workflow] {res.get('message', '')}")
                elif cmd == "point_at_screen":
                    q = str(msg.get("question", "")).strip()

                    async def _run_point(question=q):
                        try:
                            await asyncio.to_thread(point_at_screen, question=question)
                        except Exception as exc:
                            emit("log", text=f"[Point at Screen] Error: {exc}")

                    pt_task = asyncio.create_task(_run_point())
                    self.tool_tasks.add(pt_task)
                    pt_task.add_done_callback(self.tool_tasks.discard)
                elif cmd in ("mic_start", "voice_start"):
                    await self.mic_start()
                elif cmd in ("mic_stop", "voice_stop"):
                    await self.mic_stop(manual=True)
                elif cmd == "stop_speaking":
                    self.stop_speaking_now()
                elif cmd == "voice_control":
                    await self.handle_voice_control_async(str(msg.get("control", "")), from_voice=bool(msg.get("from_voice", False)))
                elif cmd == "wake_state":
                    self.voice_state.set_wake_word(
                        enabled=msg.get("enabled"),
                        active=msg.get("active"),
                    )
                    self.emit_voice_state()
                elif cmd == "text_mode_sync":
                    if bool(msg.get("active", False)):
                        await self.mic_stop(manual=True)
                        self.set_spoken_replies(False)
                        self.voice_state.enter_text_mode()
                        self.emit_voice_state()
                elif cmd == "wake_greet":
                    ducker.pulse(8.0)
                    trailing_cmd = str(msg.get("command", "") or "").strip()
                    vc_wake = match_voice_control_command(trailing_cmd) if trailing_cmd else None
                    if vc_wake is not None:
                        # Execute voice-control command directly without secretly enabling full conversational listening
                        emit("user", text=trailing_cmd)
                        await self.handle_voice_control_async(vc_wake["control"], from_voice=True)
                        continue
                    if self.voice_state.text_mode_locked:
                        # Text Mode is locked: never automatically reactivate mic or voice mode on a wake event
                        emit("log", text="[Text Mode] Ignored automatic wake-word reactivation while Text Mode is active.")
                        self.emit_voice_state()
                        continue
                    await self.mic_start()
                    if trailing_cmd:
                        emit("user", text=trailing_cmd)
                        self.text_q.put_nowait(trailing_cmd)
                    elif _skycore_mode_state.get("skycore_active"):
                        # C1: In Ultra Mode, greet locally instead of queuing a Gemini Live system notification
                        reply_sc = "Ultra Mode is listening. Tell me your desktop task."
                        emit("model", text=reply_sc)
                        emit("turn_end", interrupted=False)
                        if self.voice_output:
                            self._speak_offline_tts(reply_sc)
                    elif not self.ready.is_set() or self.session is None:
                        emit("model", text="Hey! I'm here (Offline Local Mode). What can I do for you?")
                        emit("turn_end", interrupted=False)
                        if self.voice_output:
                            self._speak_offline_tts("Hey! I'm here. What can I do for you?")
                    else:
                        self._wake_greet_until = time.monotonic() + 2.8
                        self.text_q.put_nowait(
                            "[System notification: The user just said 'Hey Nova' to wake you up. Greet the user warmly and concisely in English with 'Hey! I'm here. What can I do for you?', and wait for their command.]"
                        )
                elif cmd == "voice_output":
                    self.set_spoken_replies(bool(msg.get("on", msg.get("enabled", True))))
                elif cmd == "set_ai_mode":
                    await self._apply_ai_mode_async(str(msg.get("mode", "hybrid")).strip().lower(), notify_chat=False)
                elif cmd == "clear_context":
                    offline_context.clear()
                    emit("log", text="[Chat] Cleared local conversation context.")
                elif cmd == "skycore_start":
                    _skycore_mode_state["mode"] = getattr(self, "_preferred_ai_mode", "hybrid")
                    _skycore_mode_state["skycore_active"] = True
                    sc_goal = str(msg.get("goal") or "").strip()
                    sc_raw_actions = msg.get("actions") or []
                    sc_actions = []
                    for item in sc_raw_actions:
                        if isinstance(item, dict) and item.get("action"):
                            sc_actions.append(
                                _SkyAction(
                                    action=str(item["action"]),
                                    arguments=dict(item.get("arguments") or {}),
                                    description=str(item.get("description") or ""),
                                    high_risk_override=bool(item.get("high_risk_override", False)),
                                )
                            )
                    sc_cfg = _SkyTaskConfig(
                        max_steps=int(msg.get("max_steps") or 15),
                        max_duration_s=float(msg.get("max_duration_s") or 180.0),
                        enable_emergency_stop=bool(msg.get("enable_emergency_stop", True)),
                        enable_takeover_detection=bool(msg.get("enable_takeover_detection", True)),
                    )
                    if skycore_engine.is_active:
                        emit("log", text="[SkyCore] A task is already running; abort or wait before starting another.")
                    elif not sc_actions and bool(msg.get("use_model_planner", True)):
                        sc_planner = _SkyCoreModelPlanner(
                            orchestrator=skycore_orchestrator,
                            preferred_provider=msg.get("provider") or None,
                            preferred_model=msg.get("model") or None,
                        )
                        skycore_engine.start_task_async(sc_goal, sc_planner, config=sc_cfg)
                    else:
                        skycore_engine.start_task_async(sc_goal, sc_actions, config=sc_cfg)
                elif cmd == "skycore_providers":
                    _skycore_mode_state["mode"] = getattr(self, "_preferred_ai_mode", "hybrid")
                    prov_list = await asyncio.to_thread(skycore_provider_registry.describe_all, False)
                    emit(
                        "skycore_providers",
                        mode=skycore_orchestrator.get_operating_mode(),
                        default_provider=skycore_provider_config.default_provider,
                        providers=prov_list,
                    )
                elif cmd == "skycore_provider_config":
                    new_def = str(msg.get("default_provider") or "").strip().lower()
                    if new_def and skycore_provider_registry.get(new_def) is not None:
                        skycore_provider_config.default_provider = new_def
                        _save_skycore_provider_config(skycore_provider_config)
                    _skycore_mode_state["mode"] = getattr(self, "_preferred_ai_mode", "hybrid")
                    prov_list = await asyncio.to_thread(skycore_provider_registry.describe_all, False)
                    emit(
                        "skycore_providers",
                        mode=skycore_orchestrator.get_operating_mode(),
                        default_provider=skycore_provider_config.default_provider,
                        providers=prov_list,
                    )
                elif cmd == "skycore_mcp_status":
                    emit(
                        "skycore_mcp_status",
                        enabled=skycore_mcp_config.enabled,
                        exposed_tools=list(skycore_mcp_config.exposed_tools),
                        tools=skycore_mcp_config.review_tools(),
                    )
                elif cmd == "skycore_mcp_config":
                    if "enabled" in msg:
                        skycore_mcp_config.set_enabled(bool(msg["enabled"]))
                    if isinstance(msg.get("exposed_tools"), list):
                        skycore_mcp_config.set_exposed_tools(msg["exposed_tools"])
                    _save_skycore_mcp_config(skycore_mcp_config)
                    emit(
                        "skycore_mcp_status",
                        enabled=skycore_mcp_config.enabled,
                        exposed_tools=list(skycore_mcp_config.exposed_tools),
                        tools=skycore_mcp_config.review_tools(),
                    )
                elif cmd == "skycore_pause":
                    skycore_engine.pause(str(msg.get("reason") or "Paused by user."))
                elif cmd == "skycore_resume":
                    skycore_engine.resume(steering_instruction=msg.get("instruction") or msg.get("steering"))
                elif cmd == "skycore_steer":
                    instr = str(msg.get("instruction") or msg.get("text") or "").strip()
                    if instr:
                        if skycore_engine.is_active:
                            skycore_engine.steer(instr)
                        elif _skycore_mode_state.get("skycore_active"):
                            await self._handle_skycore_utterance_async(instr, source="pill", from_voice=False)
                elif cmd == "skycore_abort":
                    _skycore_mode_state["skycore_active"] = False
                    _release_pending_confirmations_on_abort()
                    if skycore_engine.is_active:
                        skycore_engine.abort(str(msg.get("reason") or "Aborted by user."))
                    else:
                        emit("skycore_state", run_id="", goal="", state="IDLE", active=False, skycore_active=False, current_step=0, max_steps=0, last_message="SkyCore stopped.")
                elif cmd == "owner_voice_lock_status":
                    ovl = _get_owner_voice_lock()
                    ovl.reload_from_disk()
                    self._owner_live_verified_until = 0.0
                    self._owner_live_reject_until = 0.0
                    if getattr(self, "_owner_live_buf", None) is not None:
                        self._owner_live_buf.clear()
                    emit("owner_voice_lock_status", **ovl.get_status())
                elif cmd == "owner_voice_lock_config":
                    ovl = _get_owner_voice_lock()
                    ovl.reload_from_disk()
                    if msg.get("delete_profile"):
                        ovl.delete_profile()
                    if "threshold_mode" in msg:
                        ovl.set_threshold_mode(str(msg.get("threshold_mode") or "balanced"))
                    if "enabled" in msg:
                        ovl.set_enabled(bool(msg.get("enabled")))
                    # Reset any active live-mic lease when toggled or updated
                    self._owner_live_verified_until = 0.0
                    self._owner_live_reject_until = 0.0
                    if getattr(self, "_owner_live_buf", None) is not None:
                        self._owner_live_buf.clear()
                    emit("owner_voice_lock_status", **ovl.get_status())
                elif cmd == "skycore_toggle_mode":
                    want_on = bool(msg.get("active", not _skycore_mode_state.get("skycore_active")))
                    if want_on:
                        self.player.interrupt()
                        await self._handle_skycore_utterance_async("Switch to Ultra Mode", source="ui_toggle", from_voice=False)
                    else:
                        await self._handle_skycore_utterance_async("Exit Ultra Mode", source="ui_toggle", from_voice=False)
                elif cmd == "perm_response":
                    req_id = msg.get("id")
                    decision = msg.get("decision", "deny")
                    with _pending_perms_lock:
                        if req_id in _pending_perms:
                            _pending_perms[req_id]["decision"] = decision
                            _pending_perms[req_id]["event"].set()
                elif cmd == "perm_grant":
                    cat = str(msg.get("category", "all") or "all").strip().lower()
                    if cat in ("all", "everything"):
                        grant_all_session_permissions_user(source="ui_button")
                    elif cat in CATEGORIES and cat not in ALWAYS_PROMPT_CATEGORIES:
                        _user_revoked_categories.discard(cat)
                        permissions.grant_session(cat)
                        emit("perm_sync", active=permissions.get_status())
                        emit("log", text=f"[Permission] User granted '{cat}' via UI button.")
                elif cmd == "perm_revoke":
                    cat = msg.get("category", "all")
                    if cat == "all":
                        _user_revoked_categories.update(CATEGORIES.keys())
                        permissions.revoke_all()
                        emit("perm_sync", active=permissions.get_status())
                        emit("log", text="All session permissions have been revoked.")
                    else:
                        _user_revoked_categories.add(cat)
                        permissions.revoke(cat)
                        emit("perm_sync", active=permissions.get_status())
                        emit("log", text=f"Permission for '{cat}' has been revoked.")
                elif cmd == "gesture_control":
                    g_act = msg.get("action", "toggle")
                    res = await asyncio.to_thread(hand_gesture_control, action=g_act)
                    emit("log", text=f"[Hand Gesture] {res.get('message', '')}")
                elif cmd == "mic_sensitivity":
                    set_mic_sensitivity(
                        sensitivity=msg.get("sensitivity"),
                        auto_nearest=msg.get("auto_nearest"),
                        calibrate_now=bool(msg.get("calibrate_now", False)),
                    )
                elif cmd == "offline_config":
                    if "model" in msg:
                        offline_ollama.preferred_model = str(msg.get("model") or "").strip()
                    if "vision_model" in msg:
                        offline_ollama.preferred_vision_model = str(msg.get("vision_model") or "").strip()
                    if "cpu_only" in msg:
                        offline_ollama.cpu_only = bool(msg.get("cpu_only"))
                    offline_ollama.save_config()
                    emit(
                        "log",
                        text=(
                            f"[Offline AI] Config updated: chat='{offline_ollama.preferred_model or 'auto'}', "
                            f"vision='{offline_ollama.preferred_vision_model or 'auto'}', "
                            f"mode={'CPU-only' if offline_ollama.cpu_only else 'GPU + CPU fallback'}."
                        ),
                    )
                elif cmd in ("shutdown", "quit"):
                    self.stop_evt.set()
                    return
            except asyncio.CancelledError:
                raise
            except Exception as e:
                emit("log", text=f"[command] {cmd} failed: {type(e).__name__}: {e}")

    async def shutdown(self):
        """Idempotent full backend cleanup: stops mic, TTS, AudioPlayer, offline agent,
        workflow replay, pending permission waiters, gestures, Gemini session, and async tasks."""
        if self._shutdown_done:
            return
        self._shutdown_done = True
        self.closing = True
        self.stop_evt.set()
        try:
            offline_agent.cancel()
        except Exception:
            pass
        try:
            if skycore_engine.is_active:
                skycore_engine.abort("Backend shutting down.")
        except Exception:
            pass
        try:
            if _active_workflow_player is not None:
                _active_workflow_player.cancel()
        except Exception:
            pass
        # Release any worker threads waiting on UI permission or workflow step confirmation
        with _pending_perms_lock:
            for info in _pending_perms.values():
                info["decision"] = "deny"
                info["event"].set()
        with _pending_step_approvals_lock:
            for info in _pending_step_approvals.values():
                info["approved"] = False
                info["event"].set()
        self.stop_speaking_now()
        try:
            gesture_manager.stop()
        except Exception:
            pass
        task, self.mic_task = self.mic_task, None
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        for t in list(self.tool_tasks):
            t.cancel()
        if self.tool_tasks:
            await asyncio.gather(*list(self.tool_tasks), return_exceptions=True)
        self.tool_tasks.clear()
        try:
            await asyncio.to_thread(self.player.close)
        except Exception:
            pass
        try:
            ducker.stop()
        except Exception:
            pass
        self.mic_on = False
        _mic_stream_state["active"] = False
        self.voice_state.set_mic_listening(False, manual=False)
        self.voice_state.set_speaking(False)
        self.emit_voice_state()
        self.set_state("idle")


def _stdin_reader(loop, cmd_q):
    """Blocking stdin reader thread with fast-path resolution for permission and gesture commands."""
    try:
        stream = sys.stdin.buffer if hasattr(sys.stdin, "buffer") else sys.stdin
        while True:
            line = stream.readline()
            if not line:
                loop.call_soon_threadsafe(cmd_q.put_nowait, {"cmd": "shutdown"})
                return
            if isinstance(line, bytes):
                line = line.decode("utf-8", "replace")
            line = line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
                if not isinstance(msg, dict):
                    msg = {"cmd": "text", "text": line}
            except ValueError:
                msg = {"cmd": "text", "text": line}

            if msg.get("cmd") == "skycore_abort":
                _skycore_mode_state["skycore_active"] = False
                _release_pending_confirmations_on_abort()
                if skycore_engine.is_active:
                    skycore_engine.abort(str(msg.get("reason") or "Emergency stop / Aborted by user."))
                else:
                    emit("skycore_state", run_id="", goal="", state="IDLE", active=False, skycore_active=False, current_step=0, max_steps=0, last_message="SkyCore stopped.")
                continue

            if msg.get("cmd") == "skycore_pause":
                skycore_engine.pause(str(msg.get("reason") or "Paused by user."))
                continue

            if msg.get("cmd") == "perm_response":
                req_id = msg.get("id")
                decision = msg.get("decision", "deny")
                with _pending_perms_lock:
                    if req_id in _pending_perms:
                        _pending_perms[req_id]["decision"] = decision
                        _pending_perms[req_id]["event"].set()
                continue

            if msg.get("cmd") == "workflow_step_response":
                req_id = msg.get("id")
                approved = bool(msg.get("approved", False))
                cancelled = bool(msg.get("cancelled", False))
                if cancelled and _active_workflow_player is not None:
                    _active_workflow_player.cancel()
                with _pending_step_approvals_lock:
                    if req_id in _pending_step_approvals:
                        _pending_step_approvals[req_id]["approved"] = approved and not cancelled
                        _pending_step_approvals[req_id]["event"].set()
                continue

            if msg.get("cmd") == "workflow_cmd" and msg.get("action") == "cancel_replay":
                if _active_workflow_player is not None:
                    _active_workflow_player.cancel()
                with _pending_step_approvals_lock:
                    for rid, info in list(_pending_step_approvals.items()):
                        info["approved"] = False
                        info["event"].set()
                        emit("workflow_step_closed", id=rid)
                continue

            if msg.get("cmd") == "mic_sensitivity":
                try:
                    set_mic_sensitivity(
                        sensitivity=msg.get("sensitivity"),
                        auto_nearest=msg.get("auto_nearest"),
                        calibrate_now=bool(msg.get("calibrate_now", False)),
                    )
                except Exception:
                    pass
                continue

            if msg.get("cmd") == "gesture_control":
                g_act = msg.get("action", "toggle")
                def _run_g(a=g_act):
                    try:
                        res = hand_gesture_control(action=a)
                        emit("log", text=f"[Hand Gesture] {res.get('message', '')}")
                    except Exception as err:
                        emit("log", text=f"[Hand Gesture] Error: {err}")
                threading.Thread(target=_run_g, daemon=True).start()
                continue

            loop.call_soon_threadsafe(cmd_q.put_nowait, msg)
    except (RuntimeError, OSError, ValueError):
        return


async def amain():
    global MODEL, _ipc_loop_running
    _ipc_loop_running = True
    _load_nova_dotenv()
    key = (os.getenv("GEMINI_API_KEY") or "").strip()
    MODEL = (os.getenv("MODEL") or DEFAULT_LIVE_MODEL).strip()
    client = genai.Client(api_key=key) if key else None
    if not key:
        emit("log", text="GEMINI_API_KEY is missing from .env — starting in Offline Local Mode.")

    mgr = LiveManager(client)
    loop = asyncio.get_running_loop()
    cmd_q = asyncio.Queue()
    threading.Thread(target=_stdin_reader, args=(loop, cmd_q), name="nova-stdin", daemon=True).start()

    tasks = [
        asyncio.create_task(c)
        for c in (mgr.session_loop(), mgr.text_worker(), mgr.reminder_loop(), mgr.command_loop(cmd_q))
    ]
    emit("log", text="Nova backend started.")

    if "--mic-active" in sys.argv or (IS_TTY and "--mic-paused" not in sys.argv):
        await mgr.mic_start()

    try:
        await mgr.stop_evt.wait()
    finally:
        await mgr.shutdown()
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        emit("status", v="stopped")
    return 2 if mgr.fatal else 0


async def run_session(*args, **kwargs):
    """Compatibility wrapper around amain()."""
    return await amain()


async def main():
    return await amain()


if __name__ == "__main__":
    code = 0
    try:
        code = asyncio.run(amain())
    except KeyboardInterrupt:
        code = 0
    except Exception as exc:
        emit("fatal", text=f"Backend crashed: {type(exc).__name__}: {exc}")
        code = 1
    try:
        sys.stdout.flush()
    except Exception:
        pass
    os._exit(code or 0)
