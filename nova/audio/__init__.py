"""nova.audio - Audio pipeline components for Glass Nova.

Provides:
- AudioPlayer: Non-blocking speaker output stream
- Microphone stream handling with noise gate, barge-in, echo suppression
- Vosk wake-word recognition
- Windows SAPI TTS for offline speech
- Media ducking (background audio attenuation)
- Microphone sensitivity control with AUTO NEAREST
"""
from .pipeline import AudioPlayer, create_mic_stream
from .sensitivity import (
    set_mic_sensitivity,
    mic_sensitivity_control,
    get_mic_sensitivity,
    MIC_NOISE_GATE_RMS,
)
from .barge_in import (
    check_near_field_barge_in,
    is_mic_muted_for_echo,
    is_self_echo_transcription,
    MicStreamState,
)
from .vosk_wake import get_vosk_model, create_vosk_recognizer
from .sapi_tts import speak_offline_tts, stop_offline_tts, create_sapi_voice
from .media_ducking import MediaDucker, ducker
from .owner_voice_lock import (
    ENROLLMENT_PHRASES,
    THRESHOLD_PRESETS,
    OwnerVoiceLock,
    VerificationResult,
    EnrollmentResult,
    get_owner_voice_lock,
)
from .gemini_stt import (
    TranscriptionResult,
    pcm16_to_wav_bytes,
    normalize_voice_transcript,
    is_likely_noise_transcript,
    transcribe_pcm16_with_gemini,
)
from .whisper_stt import (
    FasterWhisperEngine,
    default_whisper_model_dir,
    default_whisper_onnx_dir,
    get_whisper_engine,
    transcribe_pcm16_with_whisper,
)

__all__ = [
    "AudioPlayer",
    "create_mic_stream",
    "set_mic_sensitivity",
    "mic_sensitivity_control",
    "get_mic_sensitivity",
    "MIC_NOISE_GATE_RMS",
    "check_near_field_barge_in",
    "is_mic_muted_for_echo",
    "is_self_echo_transcription",
    "MicStreamState",
    "get_vosk_model",
    "create_vosk_recognizer",
    "speak_offline_tts",
    "stop_offline_tts",
    "create_sapi_voice",
    "MediaDucker",
    "ducker",
    "ENROLLMENT_PHRASES",
    "THRESHOLD_PRESETS",
    "OwnerVoiceLock",
    "VerificationResult",
    "EnrollmentResult",
    "get_owner_voice_lock",
    "TranscriptionResult",
    "pcm16_to_wav_bytes",
    "normalize_voice_transcript",
    "is_likely_noise_transcript",
    "transcribe_pcm16_with_gemini",
    "FasterWhisperEngine",
    "default_whisper_model_dir",
    "default_whisper_onnx_dir",
    "get_whisper_engine",
    "transcribe_pcm16_with_whisper",
]