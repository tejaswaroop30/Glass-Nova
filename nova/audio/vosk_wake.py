"""nova.audio.vosk_wake - Vosk offline wake-word and speech recognition.

Provides lazy-loaded Vosk model and recognizer creation for offline voice commands
and permission voice approval.
"""
import json
import threading
import time
from typing import Optional

from .sensitivity import MicStreamState


# Grammar for permission voice approval (constrained vocabulary)
PERM_VOICE_GRAMMAR = json.dumps([
    "allow", "allow once", "just once", "approve", "approve once",
    "allow for this session", "allow for session", "allow session",
    "grant permission", "give permission", "i give permission", "permission granted",
    "allow camera", "allow screen", "allow mouse", "allow keyboard",
    "deny", "deny permission", "disallow", "cancel", "reject", "dont allow", "do not allow",
    "[unk]"
])


_vosk_model = None
_vosk_last_fail_ts = 0.0
_VOSK_RETRY_COOLDOWN_S = 30.0
_vosk_lock = threading.Lock()


def get_vosk_model():
    """Load and return the cached Vosk model, or None if unavailable.

    The model is cached globally to save ~120 MB RAM and avoid re-downloading.
    Failed loads retry cleanly after a 30s cooldown instead of permanently caching failure.
    """
    global _vosk_model, _vosk_last_fail_ts
    if _vosk_model is not None:
        return _vosk_model
    now = time.monotonic()
    if _vosk_last_fail_ts and (now - _vosk_last_fail_ts) < _VOSK_RETRY_COOLDOWN_S:
        return None
    with _vosk_lock:
        if _vosk_model is not None:
            return _vosk_model
        now = time.monotonic()
        if _vosk_last_fail_ts and (now - _vosk_last_fail_ts) < _VOSK_RETRY_COOLDOWN_S:
            return None
        try:
            import vosk
            vosk.SetLogLevel(-1)
            _vosk_model = vosk.Model(model_name="vosk-model-small-en-us-0.15")
            _vosk_last_fail_ts = 0.0
        except Exception:
            MicStreamState["barge_in_triggered"] = False
            _vosk_last_fail_ts = time.monotonic()
            return None
    return _vosk_model


def create_vosk_recognizer(sample_rate: int = 16000, grammar: str = None):
    """Create a Vosk KaldiRecognizer instance.

    Args:
        sample_rate: Audio sample rate (default 16000 Hz)
        grammar: Optional JSON grammar string (uses PERM_VOICE_GRAMMAR if None)

    Returns:
        vosk.KaldiRecognizer instance, or None if Vosk is unavailable.
    """
    model = get_vosk_model()
    if model is None:
        return None
    try:
        import vosk
        rec = vosk.KaldiRecognizer(model, sample_rate, grammar or PERM_VOICE_GRAMMAR)
        return rec
    except Exception:
        return None


def parse_voice_perm_decision(text: str) -> Optional[str]:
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


__all__ = [
    "get_vosk_model",
    "create_vosk_recognizer",
    "parse_voice_perm_decision",
    "PERM_VOICE_GRAMMAR",
]