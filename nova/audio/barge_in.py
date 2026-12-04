"""nova.audio.barge_in - Near-field barge-in detection and self-echo suppression.

Provides adaptive echo-reference barge-in detection and transcription-time
echo filtering to prevent Nova's own speech from being re-recognized as user input.
"""
import re
import time
from typing import Dict, Any


# Re-export the shared microphone stream state
from . import sensitivity as _sensitivity
from .sensitivity import MicStreamState


def check_near_field_barge_in(mic_rms: float) -> bool:
    """Adaptive echo-reference barge-in detector: compares incoming mic RMS against Nova's live speaker playback RMS.

    Returns True if barge-in is triggered (user spoke over Nova's playback).
    """
    play_rms = float(MicStreamState.get("playback_rms", 0.0) or 0.0)
    barge_thresh = max(380.0, float(_sensitivity.MIC_NOISE_GATE_RMS) * 2.8, play_rms * 0.42 + 180.0)
    if mic_rms >= barge_thresh:
        hits = int(MicStreamState.get("barge_in_hits", 0) or 0) + 1
        MicStreamState["barge_in_hits"] = hits
        if hits >= 3:
            MicStreamState["barge_in_triggered"] = True
            MicStreamState["speaking"] = False
            MicStreamState["mute_until"] = 0.0
            return True
    else:
        MicStreamState["barge_in_hits"] = 0
    return bool(MicStreamState.get("barge_in_triggered", False))


def is_mic_muted_for_echo() -> bool:
    """Return True while Nova's speaker output is active or within the post-speech acoustic echo tail,
    unless the user has triggered near-field barge-in.
    """
    if MicStreamState.get("barge_in_triggered"):
        return False
    if MicStreamState.get("speaking"):
        return True
    return time.monotonic() < float(MicStreamState.get("mute_until", 0.0) or 0.0)


def is_self_echo_transcription(user_text: str, recent_model_text: str, last_model_ts: float) -> bool:
    """Return True if user_text is an acoustic echo of Nova's own recent spoken output.

    Uses word-overlap heuristics to detect when the ASR has captured Nova's playback
    rather than actual user speech.
    """
    if not user_text or not recent_model_text:
        return False
    if (time.monotonic() - float(last_model_ts or 0.0)) > 12.0 and not is_mic_muted_for_echo():
        return False
    u_words = re.findall(r"[a-z0-9]+", user_text.lower())
    m_words = re.findall(r"[a-z0-9]+", recent_model_text.lower())
    if not u_words or not m_words:
        return False
    u_joined = " ".join(u_words)
    m_joined = " ".join(m_words)
    if len(u_words) <= 8 and u_joined in m_joined:
        return True
    if len(u_words) >= 2:
        matched = sum(1 for w in u_words if w in m_words)
        if matched / len(u_words) >= 0.75 and len(u_words) <= 7:
            return True
    return False


# Type alias for the shared state dict
MicStreamStateType = Dict[str, Any]

__all__ = [
    "check_near_field_barge_in",
    "is_mic_muted_for_echo",
    "is_self_echo_transcription",
    "MicStreamState",
]