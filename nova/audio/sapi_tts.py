"""nova.audio.sapi_tts - Windows SAPI speech synthesis for offline TTS.

Provides interruptible, non-overlapping Windows SAPI (comtypes/win32com) text-to-speech
with epoch-based cancellation and thread-safe COM initialization.
"""
import sys
import threading
import time
from typing import Optional, Tuple, Callable

from .sensitivity import MicStreamState


_tts_lock = threading.Lock()
_tts_epoch = 0
_sapi_voice = None
_tts_error_logged = False


def create_sapi_voice() -> Tuple[Optional[object], Optional[Callable], str]:
    """Create a Windows SAPI.SpVoice COM instance using comtypes (primary) or win32com (fallback).

    Returns:
        Tuple of (voice_obj, cleanup_fn, engine_name) or (None, None, error_message).
    """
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


def speak_offline_tts(text: str, voice_output: bool = True, closing: bool = False,
                      emit_callback=None) -> bool:
    """Speak a reply locally using interruptible, non-overlapping Windows SAPI.

    Args:
        text: Text to speak
        voice_output: Whether spoken replies are globally enabled
        closing: Whether Nova is shutting down
        emit_callback: Optional emit function for logging

    Returns:
        True if TTS was started, False if unavailable or suppressed.
    """
    global _tts_epoch, _sapi_voice, _tts_error_logged

    if not voice_output or not text or closing:
        return False

    clean = str(text).replace("[Offline Local Fallback]", "").replace("[Offline AI]", "").strip()
    if not clean:
        return False

    with _tts_lock:
        _tts_epoch += 1
        my_epoch = _tts_epoch

    def _tts_worker(msg_text: str, epoch_id: int):
        global _tts_epoch, _sapi_voice, _tts_error_logged
        with _tts_lock:
            if epoch_id != _tts_epoch or not voice_output or closing:
                return
        cleanup_fn = None
        voice = None
        try:
            MicStreamState["barge_in_triggered"] = False
            MicStreamState["barge_in_hits"] = 0
            MicStreamState["speaking"] = True
            MicStreamState["mute_until"] = time.monotonic() + max(1.5, min(6.0, len(msg_text) * 0.065))

            voice, cleanup_fn, info = create_sapi_voice()
            if voice is None:
                if not _tts_error_logged:
                    _tts_error_logged = True
                    if emit_callback:
                        emit_callback("log", text=f"[Offline TTS] Unavailable ({info}). Text replies still work.")
                return

            with _tts_lock:
                if epoch_id != _tts_epoch or not voice_output or closing:
                    return
                _sapi_voice = voice

            try:
                voice.Rate = 1
            except Exception:
                pass

            # Speak asynchronously on this STA COM thread so we can cleanly cancel
            voice.Speak(msg_text, 1 | 2)  # SVSFlagsAsync | SVSFPurgeBeforeSpeak

            while True:
                with _tts_lock:
                    cancelled = (epoch_id != _tts_epoch or not voice_output or closing)
                if cancelled:
                    try:
                        voice.Speak("", 1 | 2)
                    except Exception:
                        pass
                    break
                try:
                    if voice.WaitUntilDone(100):
                        break
                except Exception:
                    break

        except Exception as exc:
            if emit_callback:
                emit_callback("log", text=f"[Offline TTS] Speech playback error: {type(exc).__name__}: {exc}")
        finally:
            with _tts_lock:
                if voice is not None and _sapi_voice is voice:
                    _sapi_voice = None
                if epoch_id == _tts_epoch:
                    MicStreamState["speaking"] = False
                    MicStreamState["mute_until"] = time.monotonic() + 0.35
            voice = None
            if cleanup_fn is not None:
                try:
                    cleanup_fn()
                except Exception:
                    pass

    import time
    threading.Thread(target=_tts_worker, args=(clean, my_epoch), name="nova-offline-tts", daemon=True).start()
    return True


def stop_offline_tts() -> None:
    """Immediately interrupt active local SAPI speech output and invalidate any queued TTS worker."""
    global _tts_epoch, _sapi_voice
    with _tts_lock:
        _tts_epoch += 1
        voice = _sapi_voice
    if voice is not None:
        try:
            voice.Speak("", 1 | 2)  # Best-effort immediate purge
        except Exception:
            pass
    MicStreamState["speaking"] = False
    MicStreamState["mute_until"] = 0.0


__all__ = [
    "create_sapi_voice",
    "speak_offline_tts",
    "stop_offline_tts",
]