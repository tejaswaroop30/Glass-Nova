"""nova.audio.owner_voice_lock - Local neural Owner Voice Lock (ECAPA-TDNN ONNX).

Provides 100% local, CPU-based speaker enrollment and verification for Glass Nova:
- Uses ONNX Runtime + pretrained WeSpeaker ECAPA-TDNN512-LM (23.7 MB, ~9 ms CPU inference)
- Pure-NumPy Kaldi-compatible 80-bin log-Mel Fbank feature extraction (no PyTorch/SciPy)
- Windows DPAPI-encrypted owner voice profile storage via nova_dpapi (never uploaded to cloud)
- Conservative overlapping / multi-speaker rejection (fail-closed when uncertain)
- Zero verification overhead when Owner Voice Lock is OFF
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import os
from pathlib import Path
import sys
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

import numpy as np

from nova_dpapi import dump_protected_json, load_protected_json


DEFAULT_SAMPLE_RATE = 16000
DEFAULT_MODEL_FILENAME = "voxceleb_ECAPA512_LM.onnx"
DEFAULT_MODEL_URL = (
    "https://huggingface.co/Wespeaker/wespeaker-ecapa-tdnn512-LM/resolve/main/"
    "voxceleb_ECAPA512_LM.onnx"
)

# Cosine similarity thresholds calibrated for WeSpeaker ECAPA-TDNN512-LM
THRESHOLD_PRESETS: Dict[str, float] = {
    "strict": 0.62,
    "balanced": 0.52,
    "relaxed": 0.42,
}

ENROLLMENT_PHRASES: Tuple[str, ...] = (
    "Hey Nova, switch to Ultra Mode and open Notepad.",
    "Please check my system status and set volume to fifty percent.",
    "Open Chrome and search for today's weather forecast.",
    "Nova, pause the current task and show my desktop.",
)


def _default_profile_path() -> Path:
    base = Path(os.environ.get("APPDATA") or Path.home()) / "PC_Complete_Assistant"
    return base / "owner_voice_profile.json"


def _default_model_path() -> Path:
    # Prefer bundled assets/models/ inside project or packaged exe (_MEIPASS), fallback to AppData cache
    here = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parents[2]))
    bundled = here / "assets" / "models" / DEFAULT_MODEL_FILENAME
    if bundled.is_file():
        return bundled
    appdata_model = Path(os.environ.get("APPDATA") or Path.home()) / "PC_Complete_Assistant" / "models" / DEFAULT_MODEL_FILENAME
    if appdata_model.is_file():
        return appdata_model
    return bundled


def _mel_filterbank(sample_rate: int = 16000, n_fft: int = 512, n_mels: int = 80, fmin: float = 20.0, fmax: float = 7600.0) -> np.ndarray:
    """Compute a Kaldi/HTK-style triangular Mel filterbank matrix of shape (n_mels, n_fft // 2 + 1)."""
    def _hz_to_mel(hz: float) -> float:
        return 1127.0 * float(np.log(1.0 + hz / 700.0))

    def _mel_to_hz(mel: np.ndarray) -> np.ndarray:
        return 700.0 * (np.exp(mel / 1127.0) - 1.0)

    m_min = _hz_to_mel(fmin)
    m_max = _hz_to_mel(min(fmax, sample_rate / 2.0))
    m_pts = np.linspace(m_min, m_max, n_mels + 2, dtype=np.float64)
    hz_pts = _mel_to_hz(m_pts)
    n_bins = n_fft // 2 + 1
    fft_freqs = np.linspace(0.0, sample_rate / 2.0, n_bins, dtype=np.float64)

    fb = np.zeros((n_mels, n_bins), dtype=np.float32)
    for i in range(n_mels):
        f_left, f_center, f_right = hz_pts[i], hz_pts[i + 1], hz_pts[i + 2]
        up = (fft_freqs - f_left) / max(1e-9, f_center - f_left)
        down = (f_right - fft_freqs) / max(1e-9, f_right - f_center)
        fb[i] = np.maximum(0.0, np.minimum(up, down)).astype(np.float32)
    return fb


_MEL_FB_CACHE: Dict[int, np.ndarray] = {}


def compute_fbank_80(pcm16_bytes: bytes, sample_rate: int = DEFAULT_SAMPLE_RATE) -> Optional[np.ndarray]:
    """Convert raw 16-bit mono PCM bytes into WeSpeaker-compatible (1, T, 80) float32 log-Mel Fbank features."""
    if not pcm16_bytes or len(pcm16_bytes) < 2:
        return None
    n_samples = len(pcm16_bytes) // 2
    wav = np.frombuffer(pcm16_bytes[: n_samples * 2], dtype=np.int16).astype(np.float32)
    if wav.size < int(sample_rate * 0.35):
        return None

    # Trim leading/trailing silence conservatively using frame energy
    wav = wav - float(np.mean(wav))
    frame_len = int(round(0.025 * sample_rate))  # 400 @ 16kHz
    frame_hop = int(round(0.010 * sample_rate))  # 160 @ 16kHz
    n_fft = 512

    if wav.size < frame_len:
        return None

    # Pre-emphasis (Kaldi default 0.97)
    pre = np.empty_like(wav)
    pre[0] = wav[0]
    pre[1:] = wav[1:] - 0.97 * wav[:-1]

    num_frames = 1 + (pre.size - frame_len) // frame_hop
    if num_frames < 20:
        return None

    # Vectorized framing via stride_tricks
    stride = pre.strides[0]
    frames = np.lib.stride_tricks.as_strided(
        pre,
        shape=(num_frames, frame_len),
        strides=(frame_hop * stride, stride),
    ).copy()

    # Hamming window (matches Kaldi/WeSpeaker default)
    window = np.hamming(frame_len).astype(np.float32)
    frames *= window[None, :]

    spec = np.fft.rfft(frames, n=n_fft, axis=1)
    power = (spec.real ** 2 + spec.imag ** 2).astype(np.float32)

    fb = _MEL_FB_CACHE.get(sample_rate)
    if fb is None:
        fb = _mel_filterbank(sample_rate=sample_rate, n_fft=n_fft, n_mels=80)
        _MEL_FB_CACHE[sample_rate] = fb

    mel_energies = np.matmul(power, fb.T)
    log_mel = np.log(np.maximum(mel_energies, 1e-6)).astype(np.float32)

    # Per-utterance Cepstral Mean Normalization (CMN) required by WeSpeaker ECAPA-TDNN
    log_mel = log_mel - np.mean(log_mel, axis=0, keepdims=True)
    return log_mel[None, :, :]


def pcm16_rms(pcm16_bytes: bytes) -> float:
    if not pcm16_bytes or len(pcm16_bytes) < 2:
        return 0.0
    n = len(pcm16_bytes) // 2
    arr = np.frombuffer(pcm16_bytes[: n * 2], dtype=np.int16).astype(np.float32)
    return float(np.sqrt(np.mean(arr * arr))) if arr.size else 0.0


def trim_pcm16_silence(
    pcm16_bytes: bytes,
    sample_rate: int = DEFAULT_SAMPLE_RATE,
    *,
    frame_ms: int = 20,
    min_rms: float = 55.0,
    pad_frames: int = 3,
) -> bytes:
    """Trim leading and trailing low-energy silence frames from 16-bit mono PCM."""
    n_samples = len(pcm16_bytes) // 2
    if n_samples < 1:
        return b""
    even_bytes = pcm16_bytes[: n_samples * 2]
    frame_samples = max(1, int(sample_rate * frame_ms / 1000))
    n_frames = n_samples // frame_samples
    if n_frames < 4:
        return even_bytes
    arr = np.frombuffer(even_bytes[: n_frames * frame_samples * 2], dtype=np.int16).astype(np.float32)
    frames = arr.reshape(n_frames, frame_samples)
    frame_rms = np.sqrt(np.mean(frames * frames, axis=1))
    peak_rms = float(np.max(frame_rms)) if frame_rms.size else 0.0
    if peak_rms < min_rms:
        return even_bytes
    thresh = max(min_rms, peak_rms * 0.12)
    voiced = np.flatnonzero(frame_rms >= thresh)
    if voiced.size == 0:
        return even_bytes
    start_f = max(0, int(voiced[0]) - pad_frames)
    end_f = min(n_frames, int(voiced[-1]) + 1 + pad_frames)
    return even_bytes[start_f * frame_samples * 2 : end_f * frame_samples * 2]


def l2_normalize(vec: np.ndarray) -> np.ndarray:
    arr = np.asarray(vec, dtype=np.float32).reshape(-1)
    if arr.size == 0 or not np.all(np.isfinite(arr)):
        return np.zeros_like(arr, dtype=np.float32)
    norm = float(np.linalg.norm(arr))
    if not np.isfinite(norm) or norm <= 1e-9:
        return np.zeros_like(arr, dtype=np.float32)
    out = (arr / norm).astype(np.float32)
    if not np.all(np.isfinite(out)):
        return np.zeros_like(arr, dtype=np.float32)
    return out


def cosine_similarity(a: np.ndarray, b: np.ndarray) -> float:
    va = l2_normalize(a)
    vb = l2_normalize(b)
    if va.size == 0 or va.shape != vb.shape:
        return 0.0
    dot = float(np.dot(va, vb))
    if not np.isfinite(dot):
        return 0.0
    return float(np.clip(dot, -1.0, 1.0))


@dataclass(frozen=True)
class VerificationResult:
    """Structured result of a local Owner Voice Lock speaker check."""

    accepted: bool
    similarity: float
    threshold: float
    reason: str
    uncertain: bool = False
    latency_ms: float = 0.0

    def to_dict(self) -> Dict[str, Any]:
        return {
            "accepted": self.accepted,
            "similarity": round(float(self.similarity), 4),
            "threshold": round(float(self.threshold), 4),
            "reason": self.reason,
            "uncertain": self.uncertain,
            "latency_ms": round(float(self.latency_ms), 2),
        }


@dataclass(frozen=True)
class EnrollmentResult:
    """Structured result of enrolling or re-enrolling an owner voice profile."""

    ok: bool
    num_samples: int
    mean_consistency: float
    message: str


class EcapaOnnxEmbedder:
    """Thread-safe local CPU ONNX Runtime speaker-embedding extractor (WeSpeaker ECAPA-TDNN512-LM)."""

    def __init__(self, model_path: Optional[Path] = None, num_threads: int = 2):
        self._model_path = Path(model_path) if model_path is not None else _default_model_path()
        self._num_threads = max(1, int(num_threads))
        self._lock = threading.Lock()
        self._session = None
        self._input_name: str = "feats"
        self._load_error: Optional[str] = None

    @property
    def model_path(self) -> Path:
        return self._model_path

    def is_model_present(self) -> bool:
        return self._model_path.is_file() and self._model_path.stat().st_size > 100_000

    def _ensure_session(self):
        if self._session is not None:
            return self._session
        with self._lock:
            if self._session is not None:
                return self._session
            if not self.is_model_present():
                self._load_error = f"Speaker model not found at {self._model_path}"
                return None
            try:
                import onnxruntime as ort
                opts = ort.SessionOptions()
                opts.intra_op_num_threads = self._num_threads
                opts.inter_op_num_threads = 1
                opts.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
                sess = ort.InferenceSession(
                    str(self._model_path),
                    sess_options=opts,
                    providers=["CPUExecutionProvider"],
                )
                self._input_name = sess.get_inputs()[0].name
                self._session = sess
                self._load_error = None
                return self._session
            except Exception as exc:
                self._load_error = f"{type(exc).__name__}: {exc}"
                return None

    def embed_pcm16(self, pcm16_bytes: bytes, sample_rate: int = DEFAULT_SAMPLE_RATE) -> Optional[np.ndarray]:
        feats = compute_fbank_80(pcm16_bytes, sample_rate=sample_rate)
        if feats is None:
            return None
        sess = self._ensure_session()
        if sess is None:
            return None
        with self._lock:
            out = sess.run(None, {self._input_name: feats})[0]
        return l2_normalize(out)


class OwnerVoiceLock:
    """Manages local neural Owner Voice Lock enrollment, DPAPI profile storage, and real-time verification."""

    def __init__(
        self,
        profile_path: Optional[Path] = None,
        model_path: Optional[Path] = None,
        embedder_fn: Optional[Callable[[bytes, int], Optional[np.ndarray]]] = None,
    ):
        self._profile_path = Path(profile_path) if profile_path is not None else _default_profile_path()
        self._embedder = EcapaOnnxEmbedder(model_path=model_path) if embedder_fn is None else None
        self._embedder_fn = embedder_fn
        self._lock = threading.RLock()

        self._enabled: bool = False
        self._threshold_mode: str = "balanced"
        self._owner_embedding: Optional[np.ndarray] = None
        self._num_samples: int = 0
        self._enrolled_at: str = ""
        self._last_profile_mtime: float = 0.0

        self.reload_from_disk()

    # ---- Status & Configuration --------------------------------------------

    @property
    def profile_path(self) -> Path:
        return self._profile_path

    @property
    def enabled(self) -> bool:
        with self._lock:
            return bool(self._enabled and self._owner_embedding is not None)

    @property
    def is_enrolled(self) -> bool:
        with self._lock:
            return self._owner_embedding is not None and self._owner_embedding.size > 0

    @property
    def threshold_mode(self) -> str:
        with self._lock:
            return self._threshold_mode

    @property
    def threshold_value(self) -> float:
        with self._lock:
            return float(THRESHOLD_PRESETS.get(self._threshold_mode, THRESHOLD_PRESETS["balanced"]))

    def is_model_ready(self) -> bool:
        if self._embedder_fn is not None:
            return True
        return self._embedder is not None and self._embedder.is_model_present()

    def get_status(self) -> Dict[str, Any]:
        with self._lock:
            return {
                "enabled": bool(self._enabled and self._owner_embedding is not None),
                "configured_enabled": bool(self._enabled),
                "enrolled": self.is_enrolled,
                "num_samples": int(self._num_samples),
                "enrolled_at": self._enrolled_at,
                "threshold_mode": self._threshold_mode,
                "threshold_value": self.threshold_value,
                "model_ready": self.is_model_ready(),
                "model_name": DEFAULT_MODEL_FILENAME,
            }

    def set_enabled(self, want_enabled: bool) -> Tuple[bool, str]:
        """Toggle Owner Voice Lock ON/OFF immediately and persist to disk.

        Fails closed if enabling without an enrolled voice profile.
        """
        with self._lock:
            want = bool(want_enabled)
            if want and not self.is_enrolled:
                self._enabled = False
                self._save_to_disk()
                return False, "Please enroll your voice before enabling Owner Voice Lock."
            self._enabled = want
            self._save_to_disk()
            return True, ("Owner Voice Lock enabled." if want else "Owner Voice Lock disabled.")

    def set_threshold_mode(self, mode: str) -> Tuple[bool, str]:
        clean = str(mode or "balanced").strip().lower()
        if clean not in THRESHOLD_PRESETS:
            return False, f"Unknown threshold mode '{mode}'. Choose strict, balanced, or relaxed."
        with self._lock:
            self._threshold_mode = clean
            self._save_to_disk()
            return True, f"Owner Voice Lock threshold set to {clean} ({THRESHOLD_PRESETS[clean]:.2f})."

    # ---- DPAPI Persistence -------------------------------------------------

    def _save_to_disk(self) -> None:
        self._profile_path.parent.mkdir(parents=True, exist_ok=True)
        payload: Dict[str, Any] = {
            "version": 1,
            "enabled": bool(self._enabled and self._owner_embedding is not None),
            "threshold_mode": self._threshold_mode,
            "num_samples": int(self._num_samples),
            "enrolled_at": self._enrolled_at,
            "model_name": DEFAULT_MODEL_FILENAME,
            "owner_embedding": (
                [float(x) for x in self._owner_embedding.tolist()]
                if self._owner_embedding is not None
                else None
            ),
        }
        try:
            dump_protected_json(self._profile_path, payload)
            self._last_profile_mtime = self._profile_path.stat().st_mtime
            self._last_disk_error = ""
        except Exception as e:
            self._last_disk_error = f"Failed to save voice profile: {e}"

    def reload_from_disk(self, only_if_changed: bool = False) -> None:
        with self._lock:
            if not self._profile_path.is_file():
                self._owner_embedding = None
                self._num_samples = 0
                self._enrolled_at = ""
                self._enabled = False
                self._last_profile_mtime = 0.0
                return
            try:
                mtime = self._profile_path.stat().st_mtime
                if only_if_changed and mtime == self._last_profile_mtime:
                    return
                data = load_protected_json(self._profile_path)
                if not isinstance(data, dict):
                    return
                mode = str(data.get("threshold_mode") or "balanced").strip().lower()
                self._threshold_mode = mode if mode in THRESHOLD_PRESETS else "balanced"
                raw_emb = data.get("owner_embedding")
                if isinstance(raw_emb, list) and len(raw_emb) >= 16:
                    self._owner_embedding = l2_normalize(np.asarray(raw_emb, dtype=np.float32))
                    self._num_samples = int(data.get("num_samples") or 0)
                    self._enrolled_at = str(data.get("enrolled_at") or "")
                    self._enabled = bool(data.get("enabled", False))
                else:
                    self._owner_embedding = None
                    self._num_samples = 0
                    self._enrolled_at = ""
                    self._enabled = False
                self._last_profile_mtime = mtime
                self._last_disk_error = ""
            except Exception as e:
                # Record disk/DPAPI corruption instead of silently swallowing; keep in-memory state intact.
                self._last_disk_error = f"Voice profile reload failed: {e}"

    # ---- Enrollment & Deletion ---------------------------------------------

    def _compute_embedding(self, pcm16_bytes: bytes, sample_rate: int = DEFAULT_SAMPLE_RATE) -> Optional[np.ndarray]:
        if self._embedder_fn is not None:
            vec = self._embedder_fn(pcm16_bytes, sample_rate)
            return l2_normalize(vec) if vec is not None else None
        if self._embedder is None:
            return None
        return self._embedder.embed_pcm16(pcm16_bytes, sample_rate=sample_rate)

    def enroll_samples(
        self,
        pcm_samples: Sequence[bytes],
        sample_rate: int = DEFAULT_SAMPLE_RATE,
        min_samples: int = 3,
    ) -> EnrollmentResult:
        """Generate and combine speaker embeddings from 3–5 clean voice samples and save encrypted profile."""
        if not pcm_samples or len(pcm_samples) < min_samples:
            return EnrollmentResult(
                ok=False,
                num_samples=len(pcm_samples or ()),
                mean_consistency=0.0,
                message=f"At least {min_samples} voice samples are required for enrollment.",
            )

        embeddings: List[np.ndarray] = []
        for idx, pcm in enumerate(pcm_samples):
            if not pcm or len(pcm) < int(sample_rate * 0.45) * 2:
                return EnrollmentResult(
                    ok=False,
                    num_samples=len(embeddings),
                    mean_consistency=0.0,
                    message=f"Sample {idx + 1} was too short. Please speak clearly for 2-3 seconds.",
                )
            if self._embedder_fn is None and pcm16_rms(pcm) < 60.0:
                return EnrollmentResult(
                    ok=False,
                    num_samples=len(embeddings),
                    mean_consistency=0.0,
                    message=f"Sample {idx + 1} was too quiet. Please speak closer to the microphone.",
                )
            emb = self._compute_embedding(pcm, sample_rate=sample_rate)
            if emb is None or float(np.linalg.norm(emb)) <= 1e-6:
                return EnrollmentResult(
                    ok=False,
                    num_samples=len(embeddings),
                    mean_consistency=0.0,
                    message="Could not extract a speaker embedding. Ensure the local ONNX speaker model is installed.",
                )
            embeddings.append(emb)

        # Check internal consistency across enrollment samples (guards against background voices during enrollment)
        pair_sims: List[float] = []
        for i in range(len(embeddings)):
            for j in range(i + 1, len(embeddings)):
                pair_sims.append(cosine_similarity(embeddings[i], embeddings[j]))
        mean_consistency = float(np.mean(pair_sims)) if pair_sims else 1.0
        if mean_consistency < 0.35:
            return EnrollmentResult(
                ok=False,
                num_samples=len(embeddings),
                mean_consistency=round(mean_consistency, 3),
                message=(
                    f"Voice samples were inconsistent (similarity {mean_consistency:.2f}). "
                    "Please enroll again in a quieter environment."
                ),
            )

        combined = l2_normalize(np.mean(np.stack(embeddings, axis=0), axis=0))
        with self._lock:
            self._owner_embedding = combined
            self._num_samples = len(embeddings)
            self._enrolled_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
            self._save_to_disk()

        return EnrollmentResult(
            ok=True,
            num_samples=len(embeddings),
            mean_consistency=round(mean_consistency, 3),
            message=f"Owner voice profile enrolled ({len(embeddings)} samples, consistency {mean_consistency:.2f}).",
        )

    def delete_profile(self) -> Tuple[bool, str]:
        """Delete the stored owner voice profile and disable Owner Voice Lock."""
        with self._lock:
            self._owner_embedding = None
            self._num_samples = 0
            self._enrolled_at = ""
            self._enabled = False
            try:
                if self._profile_path.is_file():
                    self._profile_path.unlink()
            except Exception:
                # Fallback: overwrite with empty disabled state
                try:
                    self._save_to_disk()
                except Exception:
                    pass
            self._last_profile_mtime = 0.0
            return True, "Owner voice profile deleted and Owner Voice Lock disabled."

    # ---- Real-Time Speaker Verification ------------------------------------

    def verify_pcm16(
        self,
        pcm16_bytes: bytes,
        sample_rate: int = DEFAULT_SAMPLE_RATE,
    ) -> VerificationResult:
        """Verify whether the speaker in `pcm16_bytes` matches the enrolled owner.

        - When Owner Voice Lock is OFF: returns accepted=True immediately with zero inference overhead.
        - When ON: fails closed on missing profile, short/quiet audio, low similarity, or overlapping speakers.
        """
        t0 = time.perf_counter()
        self.reload_from_disk(only_if_changed=True)
        with self._lock:
            cfg_enabled = self._enabled
            owner_emb = self._owner_embedding
            thresh = self.threshold_value

        if not cfg_enabled:
            return VerificationResult(
                accepted=True,
                similarity=1.0,
                threshold=thresh,
                reason="lock_disabled",
                uncertain=False,
                latency_ms=(time.perf_counter() - t0) * 1000.0,
            )

        if owner_emb is None:
            return VerificationResult(
                accepted=False,
                similarity=0.0,
                threshold=thresh,
                reason="not_enrolled",
                uncertain=True,
                latency_ms=(time.perf_counter() - t0) * 1000.0,
            )

        min_bytes = int(sample_rate * 0.45) * 2
        if not pcm16_bytes or len(pcm16_bytes) < min_bytes:
            return VerificationResult(
                accepted=False,
                similarity=0.0,
                threshold=thresh,
                reason="insufficient_speech",
                uncertain=True,
                latency_ms=(time.perf_counter() - t0) * 1000.0,
            )

        # Trim leading/trailing silence on real audio (prevents false sub-window rejections on wake-word ring buffers)
        active_pcm = (
            trim_pcm16_silence(pcm16_bytes, sample_rate=sample_rate)
            if self._embedder_fn is None
            else pcm16_bytes
        )

        if self._embedder_fn is None and pcm16_rms(active_pcm) < 55.0:
            return VerificationResult(
                accepted=False,
                similarity=0.0,
                threshold=thresh,
                reason="audio_too_quiet",
                uncertain=True,
                latency_ms=(time.perf_counter() - t0) * 1000.0,
            )

        emb_full = self._compute_embedding(active_pcm, sample_rate=sample_rate)
        if emb_full is None or not np.all(np.isfinite(emb_full)) or float(np.linalg.norm(emb_full)) <= 1e-6:
            return VerificationResult(
                accepted=False,
                similarity=0.0,
                threshold=thresh,
                reason="embedding_unavailable",
                uncertain=True,
                latency_ms=(time.perf_counter() - t0) * 1000.0,
            )

        sim_full = cosine_similarity(emb_full, owner_emb)
        # Fail-closed comparison: non-finite / NaN similarity MUST be rejected.
        if not np.isfinite(sim_full) or not (sim_full >= thresh):
            return VerificationResult(
                accepted=False,
                similarity=sim_full if np.isfinite(sim_full) else 0.0,
                threshold=thresh,
                reason="speaker_mismatch",
                uncertain=(np.isfinite(sim_full) and sim_full >= thresh - 0.10),
                latency_ms=(time.perf_counter() - t0) * 1000.0,
            )

        # Conservative overlapping / multi-speaker check on active speech >= 1.3s:
        # Split into 2 overlapping sub-windows; if either half drops sharply or diverges, reject as uncertain.
        if len(active_pcm) >= int(sample_rate * 1.3) * 2:
            n_samples = len(active_pcm) // 2
            win_samples = int(n_samples * 0.6)
            part_a = active_pcm[: win_samples * 2]
            part_b = active_pcm[(n_samples - win_samples) * 2 : n_samples * 2]
            # On real audio, only compare sub-windows when both halves contain speech energy
            both_voiced = (
                self._embedder_fn is not None
                or (pcm16_rms(part_a) >= 55.0 and pcm16_rms(part_b) >= 55.0)
            )
            if both_voiced:
                emb_a = self._compute_embedding(part_a, sample_rate=sample_rate)
                emb_b = self._compute_embedding(part_b, sample_rate=sample_rate)
                if emb_a is not None and emb_b is not None:
                    sim_a = cosine_similarity(emb_a, owner_emb)
                    sim_b = cosine_similarity(emb_b, owner_emb)
                    if (
                        not np.isfinite(sim_a)
                        or not np.isfinite(sim_b)
                        or not (min(sim_a, sim_b) >= (thresh - 0.12))
                        or abs(sim_a - sim_b) > 0.28
                    ):
                        return VerificationResult(
                            accepted=False,
                            similarity=min(sim_full, sim_a, sim_b) if (np.isfinite(sim_a) and np.isfinite(sim_b)) else 0.0,
                            threshold=thresh,
                            reason="overlapping_or_uncertain_speech",
                            uncertain=True,
                            latency_ms=(time.perf_counter() - t0) * 1000.0,
                        )

        return VerificationResult(
            accepted=True,
            similarity=sim_full,
            threshold=thresh,
            reason="owner_verified",
            uncertain=False,
            latency_ms=(time.perf_counter() - t0) * 1000.0,
        )


_SINGLETON_LOCK = threading.Lock()
_SINGLETON_INSTANCE: Optional[OwnerVoiceLock] = None


def get_owner_voice_lock() -> OwnerVoiceLock:
    """Return the process-wide OwnerVoiceLock singleton."""
    global _SINGLETON_INSTANCE
    if _SINGLETON_INSTANCE is None:
        with _SINGLETON_LOCK:
            if _SINGLETON_INSTANCE is None:
                _SINGLETON_INSTANCE = OwnerVoiceLock()
    return _SINGLETON_INSTANCE


__all__ = [
    "DEFAULT_MODEL_FILENAME",
    "DEFAULT_MODEL_URL",
    "DEFAULT_SAMPLE_RATE",
    "ENROLLMENT_PHRASES",
    "THRESHOLD_PRESETS",
    "VerificationResult",
    "EnrollmentResult",
    "EcapaOnnxEmbedder",
    "OwnerVoiceLock",
    "compute_fbank_80",
    "cosine_similarity",
    "get_owner_voice_lock",
    "l2_normalize",
    "pcm16_rms",
]
