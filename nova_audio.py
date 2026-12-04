"""nova_audio.py - Backward-compatible facade for nova.audio modules.

This file re-exports all public APIs from the nova.audio package to maintain
backward compatibility with existing imports in pc_assistant.py and other modules.
"""
# Core audio pipeline
from nova.audio.pipeline import (
    AudioPlayer,
    _pcm16_rms,
    _emit,
    set_audio_emit_callback,
    _perm_audio_queue,
)

# Sensitivity and noise-gate control
from nova.audio.sensitivity import (
    MIC_NOISE_GATE_RMS,
    MicStreamState as _mic_stream_state,
    _sensitivity_to_gate_rms,
    _gate_rms_to_sensitivity,
    set_mic_sensitivity,
    mic_sensitivity_control,
)

# Barge-in detection and echo suppression
from nova.audio.barge_in import (
    check_near_field_barge_in as _check_near_field_barge_in,
    is_mic_muted_for_echo as _is_mic_muted_for_echo,
    is_self_echo_transcription as _is_self_echo_transcription,
)

# Vosk wake-word and permission voice
from nova.audio.vosk_wake import (
    get_vosk_model as _get_vosk_model,
    parse_voice_perm_decision as _parse_voice_perm_decision,
    PERM_VOICE_GRAMMAR,
)

# Media ducking
from nova.audio.media_ducking import ducker

# SAPI TTS
from nova.audio.sapi_tts import (
    create_sapi_voice,
    speak_offline_tts,
    stop_offline_tts,
)

# Re-export the global mic stream state for backward compatibility
from nova.audio.sensitivity import MicStreamState as _mic_stream_state

# Backward-compatible aliases
MIC_NOISE_GATE_RMS = MIC_NOISE_GATE_RMS
_sensitivity_to_gate_rms = _sensitivity_to_gate_rms
_gate_rms_to_sensitivity = _gate_rms_to_sensitivity

# Vosk model getter (lazy)
def _get_vosk_model():
    from nova.audio.vosk_wake import get_vosk_model
    return get_vosk_model()

# Emit callback (used by submodules)
_emit_callback = None

def set_audio_emit_callback(fn):
    """Register the IPC emit function from pc_assistant.py without creating circular imports."""
    from nova.audio.pipeline import set_audio_emit_callback as _set_cb
    _set_cb(fn)

def _emit(ev_type: str, **kwargs):
    from nova.audio.pipeline import _emit as _pipeline_emit
    _pipeline_emit(ev_type, **kwargs)

# Permission voice queue (shared)
from nova.audio.pipeline import _perm_audio_queue

# PCM RMS function
def _pcm16_rms(data: bytes) -> float:
    from nova.audio.pipeline import _pcm16_rms as _rms_func
    return _rms_func(data)

# Import the core implementations for backward-compatible attribute access
from nova.audio.sensitivity import (
    _sensitivity_to_gate_rms,
    _gate_rms_to_sensitivity,
    set_mic_sensitivity,
    mic_sensitivity_control,
)
from nova.audio.barge_in import (
    check_near_field_barge_in,
    is_mic_muted_for_echo,
    is_self_echo_transcription,
)
from nova.audio.vosk_wake import (
    get_vosk_model,
    parse_voice_perm_decision,
)
from nova.audio.sapi_tts import (
    create_sapi_voice,
    speak_offline_tts,
    stop_offline_tts,
)

# Expose the mic stream state dict directly for modules that modify it
_mic_stream_state = _mic_stream_state

__all__ = [
    "AudioPlayer",
    "MIC_NOISE_GATE_RMS",
    "_mic_stream_state",
    "_sensitivity_to_gate_rms",
    "_gate_rms_to_sensitivity",
    "set_mic_sensitivity",
    "mic_sensitivity_control",
    "_check_near_field_barge_in",
    "_gate_rms_to_sensitivity",
    "_is_mic_muted_for_echo",
    "_is_self_echo_transcription",
    "_get_vosk_model",
    "_parse_voice_perm_decision",
    "_pcm16_rms",
    "_sensitivity_to_gate_rms",
    "set_audio_emit_callback",
    "set_mic_sensitivity",
    "mic_sensitivity_control",
    "ducker",
    "PERM_VOICE_GRAMMAR",
    "create_sapi_voice",
    "speak_offline_tts",
    "stop_offline_tts",
]