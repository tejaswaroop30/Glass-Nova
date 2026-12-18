"""
Offline high-accuracy speech-to-text for Glass Nova (100% local, zero network).

Backends (selected automatically, zero duplicate microphone streams):
1. Primary: `faster-whisper` (CTranslate2, CPU int8, local_files_only=True)
   when installed and permitted by Windows Application Control.
2. Automatic ONNX Runtime fallback: Quantized `whisper-base.en` ONNX
   (`assets/models/whisper-base.en-onnx`, 74.32 MB) running directly on
   Microsoft-signed `onnxruntime` + pure NumPy — zero unsigned DLLs, zero
   FFmpeg/PyAV, 100% offline.
3. Safe graceful fallback: returns None if neither local engine is available,
   allowing callers to fall back cleanly to local Vosk.
"""

from __future__ import annotations

import json
import os
import sys
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import numpy as np

from .gemini_stt import (
    DEFAULT_SAMPLE_RATE,
    MAX_AUDIO_BYTES,
    MIN_AUDIO_BYTES,
    TranscriptionResult,
    is_likely_noise_transcript,
    normalize_voice_transcript,
)

DEFAULT_CT2_MODEL_NAME = "faster-whisper-base.en"
DEFAULT_ONNX_MODEL_NAME = "whisper-base.en-onnx"

_INITIAL_PROMPT = (
    "Nova, SkyCore, Ultra Mode, Notepad, YouTube, Chrome, VS Code, "
    "Calculator, File Explorer, Settings, mute volume, grant all permissions."
)

# Whisper English-only (whisper-base.en) special token IDs
_TOK_EOT = 50256
_TOK_SOT = 50257
_TOK_NO_SPEECH = 50361
_TOK_NO_TIMESTAMPS = 50362


def default_whisper_model_dir() -> Path:
    """Resolve local CTranslate2 Faster-Whisper model directory."""
    env_dir = os.environ.get("NOVA_WHISPER_MODEL_DIR", "").strip()
    if env_dir:
        return Path(env_dir)
    repo_root = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent.parent.parent))
    return repo_root / "assets" / "models" / DEFAULT_CT2_MODEL_NAME


def default_whisper_onnx_dir() -> Path:
    """Resolve local quantized Whisper ONNX model directory."""
    env_dir = os.environ.get("NOVA_WHISPER_ONNX_DIR", "").strip()
    if env_dir:
        return Path(env_dir)
    repo_root = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent.parent.parent))
    return repo_root / "assets" / "models" / DEFAULT_ONNX_MODEL_NAME


# ---------------------------------------------------------------------------
# Pure-NumPy Whisper 80-bin Slaney log-Mel feature extractor + GPT-2 decoder
# ---------------------------------------------------------------------------

def _hertz_to_mel_slaney(freq: np.ndarray) -> np.ndarray:
    f_min = 0.0
    f_sp = 200.0 / 3.0
    min_log_hz = 1000.0
    min_log_mel = (min_log_hz - f_min) / f_sp
    logstep = np.log(6.4) / 27.0
    mels = (freq - f_min) / f_sp
    log_mask = freq >= min_log_hz
    mels = np.where(log_mask, min_log_mel + np.log(np.maximum(freq, 1e-10) / min_log_hz) / logstep, mels)
    return mels


def _mel_to_hertz_slaney(mels: np.ndarray) -> np.ndarray:
    f_min = 0.0
    f_sp = 200.0 / 3.0
    min_log_hz = 1000.0
    min_log_mel = (min_log_hz - f_min) / f_sp
    logstep = np.log(6.4) / 27.0
    freqs = f_min + f_sp * mels
    log_mask = mels >= min_log_mel
    freqs = np.where(log_mask, min_log_hz * np.exp(logstep * (mels - min_log_mel)), freqs)
    return freqs


def _build_whisper_mel_filters(sr: int = 16000, n_fft: int = 400, n_mels: int = 80) -> np.ndarray:
    n_freqs = n_fft // 2 + 1
    fft_freqs = np.linspace(0.0, sr / 2.0, n_freqs, dtype=np.float64)
    mel_min = _hertz_to_mel_slaney(np.array([0.0]))[0]
    mel_max = _hertz_to_mel_slaney(np.array([sr / 2.0]))[0]
    mel_pts = np.linspace(mel_min, mel_max, n_mels + 2, dtype=np.float64)
    hz_pts = _mel_to_hertz_slaney(mel_pts)

    fb = np.zeros((n_mels, n_freqs), dtype=np.float64)
    for m in range(n_mels):
        left, center, right = hz_pts[m], hz_pts[m + 1], hz_pts[m + 2]
        lower = (fft_freqs - left) / max(center - left, 1e-10)
        upper = (right - fft_freqs) / max(right - center, 1e-10)
        fb[m] = np.maximum(0.0, np.minimum(lower, upper))
        # Slaney area normalization
        enorm = 2.0 / max(right - left, 1e-10)
        fb[m] *= enorm
    return fb.astype(np.float32)


_WHISPER_MEL_FILTERS = _build_whisper_mel_filters()
_WHISPER_HANN = np.hanning(400 + 1)[:-1].astype(np.float32)


def compute_whisper_log_mel(audio: np.ndarray) -> np.ndarray:
    """Compute Whisper (1, 80, 3000) float32 log-Mel spectrogram from 16kHz float32 audio."""
    n_samples = 480000  # 30.0s @ 16kHz
    if audio.size > n_samples:
        wav = audio[:n_samples]
    else:
        wav = np.zeros(n_samples, dtype=np.float32)
        wav[: audio.size] = audio

    # Center-padded STFT (n_fft=400, hop_length=160) -> 3001 frames -> drop last -> 3000 frames
    n_fft = 400
    hop = 160
    padded = np.pad(wav, (n_fft // 2, n_fft // 2), mode="reflect")
    n_frames = 3000
    strides = (padded.strides[0] * hop, padded.strides[0])
    frames = np.lib.stride_tricks.as_strided(padded, shape=(n_frames, n_fft), strides=strides)
    windowed = frames * _WHISPER_HANN[None, :]
    spec = np.fft.rfft(windowed, n=n_fft, axis=1)
    magnitudes = (spec.real ** 2 + spec.imag ** 2).astype(np.float32)  # (3000, 201)

    mel_spec = _WHISPER_MEL_FILTERS @ magnitudes.T  # (80, 3000)
    log_spec = np.log10(np.maximum(mel_spec, 1e-10))
    log_spec = np.maximum(log_spec, log_spec.max() - 8.0)
    log_spec = (log_spec + 4.0) / 4.0
    return log_spec[None, :, :].astype(np.float32)


def _gpt2_byte_decoder() -> Dict[str, int]:
    bs = (
        list(range(ord("!"), ord("~") + 1))
        + list(range(ord("¡"), ord("¬") + 1))
        + list(range(ord("®"), ord("ÿ") + 1))
    )
    cs = bs[:]
    n = 0
    for b in range(256):
        if b not in bs:
            bs.append(b)
            cs.append(256 + n)
            n += 1
    return {chr(c): b for b, c in zip(bs, cs)}


_GPT2_BYTE_DEC = _gpt2_byte_decoder()


class _OnnxWhisperBackend:
    """100% local Whisper base.en encoder + KV-cached merged decoder on onnxruntime."""

    def __init__(self, model_dir: Path, cpu_threads: int = 4):
        self.model_dir = model_dir
        self.cpu_threads = cpu_threads
        self._enc = None
        self._dec = None
        self._id_to_token: Dict[int, str] = {}
        self._num_layers = 6
        self._num_heads = 8
        self._head_dim = 64
        self._has_use_cache_branch = False

    def is_ready(self) -> bool:
        return (
            (self.model_dir / "onnx" / "encoder_model_quantized.onnx").is_file()
            and (self.model_dir / "onnx" / "decoder_model_merged_quantized.onnx").is_file()
            and (self.model_dir / "vocab.json").is_file()
        )

    def load(self) -> bool:
        if self._enc is not None and self._dec is not None:
            return True
        if not self.is_ready():
            return False
        import onnxruntime as ort

        opts = ort.SessionOptions()
        opts.intra_op_num_threads = self.cpu_threads
        opts.inter_op_num_threads = 1
        opts.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL

        self._enc = ort.InferenceSession(
            str(self.model_dir / "onnx" / "encoder_model_quantized.onnx"),
            sess_options=opts,
            providers=["CPUExecutionProvider"],
        )
        self._dec = ort.InferenceSession(
            str(self.model_dir / "onnx" / "decoder_model_merged_quantized.onnx"),
            sess_options=opts,
            providers=["CPUExecutionProvider"],
        )
        in_names = {i.name for i in self._dec.get_inputs()}
        self._has_use_cache_branch = "use_cache_branch" in in_names

        with open(self.model_dir / "vocab.json", "r", encoding="utf-8") as f:
            vocab = json.load(f)
        self._id_to_token = {int(v): k for k, v in vocab.items()}
        return True

    def _decode_tokens(self, token_ids: List[int]) -> str:
        raw_str = "".join(
            self._id_to_token.get(tid, "")
            for tid in token_ids
            if tid < _TOK_EOT
        )
        byte_arr = bytearray()
        for ch in raw_str:
            b = _GPT2_BYTE_DEC.get(ch)
            if b is not None:
                byte_arr.append(b)
        return byte_arr.decode("utf-8", errors="replace").strip()

    def transcribe(self, audio: np.ndarray, max_new_tokens: int = 48) -> Tuple[str, float]:
        """Return (text, no_speech_prob)."""
        # Quick RMS silence gate before running encoder
        rms = float(np.sqrt(np.mean(audio ** 2))) if audio.size > 0 else 0.0
        if rms < 0.004:
            return "", 1.0

        feats = compute_whisper_log_mel(audio)
        enc_hidden = self._enc.run(None, {"input_features": feats})[0]

        # Step 0: prompt tokens [<|startoftranscript|>, <|notimestamps|>]
        empty_past = np.zeros((1, self._num_heads, 0, self._head_dim), dtype=np.float32)
        feed: Dict[str, Any] = {
            "input_ids": np.array([[_TOK_SOT, _TOK_NO_TIMESTAMPS]], dtype=np.int64),
            "encoder_hidden_states": enc_hidden,
        }
        if self._has_use_cache_branch:
            feed["use_cache_branch"] = np.array([False], dtype=np.bool_)
        for i in range(self._num_layers):
            feed[f"past_key_values.{i}.decoder.key"] = empty_past
            feed[f"past_key_values.{i}.decoder.value"] = empty_past
            feed[f"past_key_values.{i}.encoder.key"] = empty_past
            feed[f"past_key_values.{i}.encoder.value"] = empty_past

        outs = self._dec.run(None, feed)
        logits = outs[0]  # (1, 2, 51864)

        # Compute no-speech probability from position 0 (after <|startoftranscript|>)
        l0 = logits[0, 0]
        l0_shift = l0 - float(np.max(l0))
        probs0 = np.exp(l0_shift)
        probs0 /= float(np.sum(probs0)) + 1e-12
        no_speech_prob = float(probs0[_TOK_NO_SPEECH]) if _TOK_NO_SPEECH < probs0.size else 0.0
        if no_speech_prob > 0.72:
            return "", no_speech_prob

        # Suppress special tokens >= 50257 on text generation steps (allow EOT 50256)
        next_logits = logits[0, -1].copy()
        next_logits[_TOK_SOT:] = -1e9
        next_tok = int(np.argmax(next_logits))

        generated: List[int] = []
        # Save encoder KV cache from step 0 (reused on every cached step)
        enc_kv: Dict[str, np.ndarray] = {}
        dec_kv: Dict[str, np.ndarray] = {}
        out_names = [o.name for o in self._dec.get_outputs()]
        for name, val in zip(out_names[1:], outs[1:]):
            past_name = name.replace("present.", "past_key_values.", 1)
            if ".encoder." in past_name:
                enc_kv[past_name] = val
            else:
                dec_kv[past_name] = val

        for _ in range(max_new_tokens):
            if next_tok == _TOK_EOT:
                break
            generated.append(next_tok)
            # Break on degenerate repetition loops
            if len(generated) >= 6 and len(set(generated[-6:])) <= 2:
                break
            step_feed: Dict[str, Any] = {
                "input_ids": np.array([[next_tok]], dtype=np.int64),
                "encoder_hidden_states": enc_hidden,
            }
            if self._has_use_cache_branch:
                step_feed["use_cache_branch"] = np.array([True], dtype=np.bool_)
            step_feed.update(dec_kv)
            step_feed.update(enc_kv)

            step_outs = self._dec.run(None, step_feed)
            step_logits = step_outs[0][0, -1].copy()
            step_logits[_TOK_SOT:] = -1e9
            next_tok = int(np.argmax(step_logits))
            for name, val in zip(out_names[1:], step_outs[1:]):
                if ".decoder." in name:
                    dec_kv[name.replace("present.", "past_key_values.", 1)] = val

        return self._decode_tokens(generated), no_speech_prob


# ---------------------------------------------------------------------------
# Unified Local Offline Whisper Engine (CTranslate2 primary + ONNX fallback)
# ---------------------------------------------------------------------------

class FasterWhisperEngine:
    """Lazy-loaded, thread-safe local offline Whisper engine."""

    def __init__(
        self,
        model_dir: Optional[Path] = None,
        *,
        onnx_model_dir: Optional[Path] = None,
        compute_type: str = "int8",
        cpu_threads: Optional[int] = None,
    ):
        self.model_dir = Path(model_dir) if model_dir is not None else default_whisper_model_dir()
        self.onnx_model_dir = Path(onnx_model_dir) if onnx_model_dir is not None else default_whisper_onnx_dir()
        self.compute_type = compute_type
        self.cpu_threads = cpu_threads or min(4, max(1, os.cpu_count() or 2))
        self._lock = threading.Lock()
        self._ct2_model: Any = None
        self._onnx_backend: Optional[_OnnxWhisperBackend] = None
        self._active_backend: str = ""  # "faster_whisper" | "whisper_onnx"
        self._load_error: Optional[str] = None
        self._last_load_fail_ts: float = 0.0

    @property
    def active_backend(self) -> str:
        return self._active_backend

    def is_model_ready(self) -> bool:
        ct2_ok = (self.model_dir / "model.bin").is_file()
        onnx_ok = _OnnxWhisperBackend(self.onnx_model_dir, self.cpu_threads).is_ready()
        return ct2_ok or onnx_ok

    def _ensure_model(self) -> bool:
        if self._active_backend:
            return True
        with self._lock:
            if self._active_backend:
                return True
            if self._last_load_fail_ts > 0.0 and (time.monotonic() - self._last_load_fail_ts) < 60.0:
                return False

            ct2_err = ""
            # 1) Try Faster-Whisper (CTranslate2) first
            if (self.model_dir / "model.bin").is_file():
                try:
                    from faster_whisper import WhisperModel
                    self._ct2_model = WhisperModel(
                        str(self.model_dir),
                        device="cpu",
                        compute_type=self.compute_type,
                        cpu_threads=self.cpu_threads,
                        local_files_only=True,
                    )
                    self._active_backend = "faster_whisper"
                    self._load_error = None
                    return True
                except Exception as e:
                    ct2_err = str(e)

            # 2) Automatic ONNX Runtime Whisper base.en fallback (zero unsigned DLLs)
            onnx_be = _OnnxWhisperBackend(self.onnx_model_dir, self.cpu_threads)
            if onnx_be.is_ready():
                try:
                    if onnx_be.load():
                        self._onnx_backend = onnx_be
                        self._active_backend = "whisper_onnx"
                        self._load_error = ct2_err or None
                        return True
                except Exception as e:
                    self._load_error = f"ct2={ct2_err}; onnx={e}"
                    return False

            self._load_error = ct2_err or f"No local Whisper model found in {self.model_dir} or {self.onnx_model_dir}"
            self._last_load_fail_ts = time.monotonic()
            return False

    def transcribe_pcm16(
        self,
        pcm_bytes: bytes,
        *,
        sample_rate: int = DEFAULT_SAMPLE_RATE,
        vad_filter: bool = True,
    ) -> Optional[TranscriptionResult]:
        if not pcm_bytes or len(pcm_bytes) < MIN_AUDIO_BYTES:
            return None
        if not self._ensure_model():
            return None

        clipped = pcm_bytes[:MAX_AUDIO_BYTES]
        even_len = len(clipped) - (len(clipped) % 2)
        if even_len < 2:
            return None
        clipped = clipped[:even_len]
        sample_rate = max(1, int(sample_rate))
        audio = np.frombuffer(clipped, dtype=np.int16).astype(np.float32) / 32768.0
        if sample_rate != DEFAULT_SAMPLE_RATE and audio.size > 0:
            ratio = float(DEFAULT_SAMPLE_RATE) / float(sample_rate)
            new_len = max(1, int(round(audio.size * ratio)))
            audio = np.interp(
                np.linspace(0, audio.size - 1, new_len),
                np.arange(audio.size),
                audio,
            ).astype(np.float32)

        t0 = time.perf_counter()
        raw_text = ""
        model_label = self.model_dir.name
        source_name = self._active_backend

        try:
            with self._lock:
                if self._active_backend == "faster_whisper" and self._ct2_model is not None:
                    segments, _info = self._ct2_model.transcribe(
                        audio,
                        language="en",
                        beam_size=1,
                        best_of=1,
                        temperature=0.0,
                        condition_on_previous_text=False,
                        vad_filter=vad_filter,
                        vad_parameters={"min_silence_duration_ms": 300} if vad_filter else None,
                        no_speech_threshold=0.6,
                        initial_prompt=_INITIAL_PROMPT,
                    )
                    parts = []
                    for seg in segments:
                        no_speech = float(getattr(seg, "no_speech_prob", 0.0) or 0.0)
                        txt = str(getattr(seg, "text", "") or "").strip()
                        if txt and no_speech < 0.75:
                            parts.append(txt)
                    raw_text = " ".join(parts).strip()
                elif self._active_backend == "whisper_onnx" and self._onnx_backend is not None:
                    model_label = self.onnx_model_dir.name
                    raw_text, _nsp = self._onnx_backend.transcribe(audio)
                else:
                    return None
        except Exception:
            return None

        dt_ms = (time.perf_counter() - t0) * 1000.0
        if not raw_text or is_likely_noise_transcript(raw_text):
            return TranscriptionResult(
                text="",
                source="noise_filtered",
                model=model_label,
                latency_ms=round(dt_ms, 1),
            )
        cleaned = normalize_voice_transcript(raw_text)
        if not cleaned or is_likely_noise_transcript(cleaned):
            return TranscriptionResult(
                text="",
                source="noise_filtered",
                model=model_label,
                latency_ms=round(dt_ms, 1),
            )
        return TranscriptionResult(
            text=cleaned,
            source=source_name,
            model=model_label,
            latency_ms=round(dt_ms, 1),
        )


_singleton_lock = threading.Lock()
_singleton_engine: Optional[FasterWhisperEngine] = None


def get_whisper_engine() -> FasterWhisperEngine:
    global _singleton_engine
    if _singleton_engine is None:
        with _singleton_lock:
            if _singleton_engine is None:
                _singleton_engine = FasterWhisperEngine()
    return _singleton_engine


def transcribe_pcm16_with_whisper(
    pcm_bytes: bytes,
    *,
    sample_rate: int = DEFAULT_SAMPLE_RATE,
    vad_filter: bool = True,
) -> Optional[TranscriptionResult]:
    """Convenience wrapper using the shared local offline Whisper engine."""
    return get_whisper_engine().transcribe_pcm16(
        pcm_bytes,
        sample_rate=sample_rate,
        vad_filter=vad_filter,
    )
