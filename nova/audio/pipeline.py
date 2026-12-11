"""nova.audio.pipeline - Audio playback and microphone stream handling.

Provides:
- AudioPlayer: Non-blocking speaker output stream with epoch-based interruption
- Microphone stream handling with noise gate, barge-in, echo suppression
- Offline voice processing via Vosk
"""
import array
import asyncio
import json
import math
import queue
import threading
import time
from typing import Callable, Optional, Tuple

try:
    import sounddevice as sd
    _SD_ERROR = ""
except Exception as _e:
    sd = None
    _SD_ERROR = f"{type(_e).__name__}: {_e}"

from .sensitivity import MicStreamState, MIC_NOISE_GATE_RMS
from .barge_in import check_near_field_barge_in, is_mic_muted_for_echo, is_self_echo_transcription
from .vosk_wake import get_vosk_model, create_vosk_recognizer, parse_voice_perm_decision
from .sapi_tts import speak_offline_tts, stop_offline_tts, create_sapi_voice
from .media_ducking import ducker


# Permission voice queue for hands-free approval
_perm_audio_queue: queue.Queue = queue.Queue(maxsize=45)

# Emission callback (set by pc_assistant.py)
_emit_callback = None


def set_audio_emit_callback(fn):
    """Register the IPC emit function from pc_assistant.py without creating circular imports."""
    global _emit_callback
    _emit_callback = fn


def _emit(ev_type: str, **kwargs):
    if _emit_callback is not None:
        try:
            _emit_callback(ev_type, **kwargs)
        except Exception:
            pass


def _pcm16_rms(data: bytes) -> float:
    """Compute root-mean-square amplitude of 16-bit signed mono PCM audio."""
    if not data or len(data) < 2:
        return 0.0
    samples = array.array("h")
    n = len(data) // 2
    samples.frombytes(data[: n * 2])
    if not samples:
        return 0.0
    total = sum(s * s for s in samples)
    return math.sqrt(total / len(samples))


class AudioPlayer:
    """Dedicated non-blocking speaker output stream on a background worker thread."""
    RATE = 24000

    def __init__(self, on_idle: Callable[[], None]):
        self.on_idle = on_idle
        self.q = queue.Queue()
        self.lock = threading.Lock()
        self.stream = None
        self.thread = None
        self.failed = False
        self.epoch = 0
        self.pending_ends = 0
        self.need_restart = False
        self.closed = False
        self._in_turn = False

    def _open(self) -> bool:
        if self.stream is not None:
            return True
        if self.failed or self.closed:
            return False
        if sd is None:
            self.failed = True
            _emit("error", text=f"Spoken replies are unavailable (audio library problem: {_SD_ERROR}). Text replies still work.")
            return False
        try:
            s = sd.RawOutputStream(samplerate=self.RATE, blocksize=0, channels=1, dtype="int16")
            s.start()
        except Exception as e:
            self.failed = True
            _emit("error", text=f"Spoken replies are unavailable (no usable speaker: {e}). Text replies still work.")
            return False
        self.stream = s
        self.thread = threading.Thread(target=self._run, name="nova-audio-out", daemon=True)
        self.thread.start()
        return True

    def write(self, data: bytes) -> bool:
        with self.lock:
            if not self._open():
                return False
            # Reset barge-in counters once at the start of a new speaking turn,
            # NOT on every subsequent streamed audio chunk (which would wipe out in-progress barge-in hits).
            if not self._in_turn:
                self._in_turn = True
                MicStreamState["barge_in_triggered"] = False
                MicStreamState["barge_in_hits"] = 0
                MicStreamState["speaking"] = True
            if not MicStreamState.get("barge_in_triggered"):
                MicStreamState["mute_until"] = time.monotonic() + 0.65
            self.q.put(("a", self.epoch, data))
        return True

    def end_turn(self) -> bool:
        with self.lock:
            self._in_turn = False
            if self.stream is None:
                MicStreamState["speaking"] = False
                MicStreamState["playback_rms"] = 0.0
                MicStreamState["mute_until"] = time.monotonic() + 0.35
                return False
            self.pending_ends += 1
            self.q.put(("end", self.epoch, None))
        return True

    def interrupt(self):
        """Discard queued and buffered audio immediately (barge-in or mute)."""
        with self.lock:
            self._in_turn = False
            self.epoch += 1
            self.pending_ends = 0
            MicStreamState["speaking"] = False
            MicStreamState["playback_rms"] = 0.0
            MicStreamState["mute_until"] = time.monotonic() + 0.25
            try:
                while True:
                    self.q.get_nowait()
            except queue.Empty:
                pass
            s = self.stream
            if s is not None:
                self.need_restart = True
                try:
                    s.abort()
                except Exception:
                    pass

    def _restart_if_needed(self):
        with self.lock:
            if not self.need_restart:
                return
            self.need_restart = False
            try:
                self.stream.start()
            except Exception:
                pass

    def _run(self):
        while True:
            item = self.q.get()
            if item is None:
                return
            kind, ep, data = item
            if ep != self.epoch:
                continue
            try:
                self._restart_if_needed()
                s = self.stream
                if kind == "a":
                    MicStreamState["speaking"] = True
                    MicStreamState["playback_rms"] = _pcm16_rms(data)
                    MicStreamState["mute_until"] = time.monotonic() + 0.65
                    s.write(data)
                    MicStreamState["mute_until"] = time.monotonic() + 0.55
                else:
                    s.stop()
                    s.start()
                    with self.lock:
                        if ep == self.epoch:
                            self.pending_ends = max(0, self.pending_ends - 1)
                            idle = self.pending_ends == 0
                        else:
                            idle = False
                    if idle:
                        MicStreamState["playback_rms"] = 0.0
                        MicStreamState["mute_until"] = time.monotonic() + 0.48
                        MicStreamState["speaking"] = False
                        self.on_idle()
            except Exception as e:
                if ep != self.epoch or self.closed:
                    continue
                _emit("log", text=f"[audio] playback error: {type(e).__name__}: {e}")
                with self.lock:
                    self.need_restart = True

    def close(self):
        with self.lock:
            self.closed = True
            self.epoch += 1
            MicStreamState["speaking"] = False
            MicStreamState["mute_until"] = 0.0
            s, t = self.stream, self.thread
            try:
                while True:
                    self.q.get_nowait()
            except queue.Empty:
                pass
            self.q.put(None)
        if s is not None:
            try:
                s.abort()
            except Exception:
                pass
        if t is not None:
            t.join(timeout=2)
        if s is not None:
            try:
                s.close()
            except Exception:
                pass
        with self.lock:
            self.stream = None


def create_mic_stream(emit_fn=None):
    """Create a microphone input stream configuration.

    This is a placeholder for the actual stream creation which happens in pc_assistant.py
    due to asyncio integration. The actual stream is created in LiveManager._mic_main().
    """
    if emit_fn is not None:
        set_audio_emit_callback(emit_fn)
    return {
        "sample_rate": 16000,
        "blocksize": 1024,
        "channels": 1,
        "dtype": "int16",
    }


# Offline voice processing via Vosk (called from pc_assistant.py)
async def process_offline_voice_pcm(raw_pcm: bytes, is_speech: bool, now: float,
                                    emit_fn, loop: asyncio.AbstractEventLoop,
                                    voice_state=None) -> None:
    """Process offline voice PCM via Vosk recognizer and execute recognized commands."""
    if emit_fn is not None:
        set_audio_emit_callback(emit_fn)

    rec = get_vosk_model()
    if rec is None:
        return
    rec = create_vosk_recognizer()
    if rec is None:
        return

    spoken = ""
    if rec.AcceptWaveform(raw_pcm):
        res = json.loads(rec.Result() or "{}")
        spoken = (res.get("text") or "").replace("[unk]", " ").strip()
    else:
        part = json.loads(rec.PartialResult() or "{}")
        p_txt = (part.get("partial") or "").replace("[unk]", " ").strip()
        if p_txt:
            # Could implement partial handling here if needed
            pass

    spoken = " ".join(spoken.split())
    if not spoken or spoken in ("hey", "nova", "hey nova"):
        return

    _emit("user", text=spoken)

    # Check for voice control commands
    from .vosk_wake import parse_voice_perm_decision
    from nova_voice_control import match_voice_control_command

    vc_hit = match_voice_control_command(spoken)
    if vc_hit is not None:
        # Voice control command matched - would need to call handle_voice_control_async
        # This is handled in pc_assistant.py
        pass


__all__ = [
    "AudioPlayer",
    "create_mic_stream",
    "process_offline_voice_pcm",
    "_emit",
    "set_audio_emit_callback",
    "_perm_audio_queue",
    "_pcm16_rms",
]