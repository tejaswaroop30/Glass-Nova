"""Comprehensive tests for Owner Voice Lock (all 11 required scenarios + real ECAPA-TDNN ONNX verification)."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import MagicMock, patch

import numpy as np

from nova.audio.owner_voice_lock import (
    DEFAULT_SAMPLE_RATE,
    ENROLLMENT_PHRASES,
    OwnerVoiceLock,
    compute_fbank_80,
)


def _tagged_pcm(tag: bytes, duration_s: float = 1.6) -> bytes:
    """Create deterministic non-silent PCM16 bytes prefixed with a speaker tag for mock embedder tests."""
    n_bytes = int(DEFAULT_SAMPLE_RATE * duration_s) * 2
    base = np.full(n_bytes // 2, 1200, dtype=np.int16).tobytes()
    return tag + base[len(tag) :]


def _make_mock_embedder():
    """Deterministic speaker embedder:
    - b'OWN_' -> owner vector [1, 0, 0, ...]
    - b'OTH_' -> other speaker vector [0, 1, 0, ...]
    - b'NEW_' -> re-enrolled speaker vector [0, 0, 1, ...]
    - b'OVL_' -> full window mixed, first half owner, second half other speaker (simulates simultaneous speakers)
    """
    owner_v = np.zeros(192, dtype=np.float32); owner_v[0] = 1.0
    other_v = np.zeros(192, dtype=np.float32); other_v[1] = 1.0
    new_v = np.zeros(192, dtype=np.float32); new_v[2] = 1.0
    calls = []

    def _embed(pcm: bytes, sr: int):
        calls.append(len(pcm))
        if pcm.startswith(b"OWN_"):
            return owner_v.copy()
        if pcm.startswith(b"OTH_"):
            return other_v.copy()
        if pcm.startswith(b"NEW_"):
            return new_v.copy()
        if pcm.startswith(b"OVL_"):
            # Full utterance looks borderline owner, first sub-window is owner, second sub-window is other speaker
            return (0.75 * owner_v + 0.66 * other_v).astype(np.float32)
        # Second sub-window of OVL_ starts with filler bytes (1200 int16) -> simulates other speaker talking in 2nd half
        return other_v.copy()

    return _embed, calls


class TestOwnerVoiceLockCore(unittest.TestCase):
    def test_1_owner_accepted_2_other_rejected_3_overlapping_rejected(self):
        embedder, _calls = _make_mock_embedder()
        with tempfile.TemporaryDirectory() as td:
            ovl = OwnerVoiceLock(profile_path=Path(td) / "ovl.json", embedder_fn=embedder)
            enr = ovl.enroll_samples([_tagged_pcm(b"OWN_") for _ in range(3)])
            self.assertTrue(enr.ok)
            ok, _ = ovl.set_enabled(True)
            self.assertTrue(ok)

            # 1. Owner speaks -> accepted (both full and sub-windows start with OWN_ when tagged cleanly)
            owner_full = b"OWN_" + b"OWN_" * 12000
            # Make second half also start with OWN_ for overlapping-window check
            n_samples = int(DEFAULT_SAMPLE_RATE * 1.6)
            win = int(n_samples * 0.6)
            buf = bytearray(_tagged_pcm(b"OWN_", 1.6))
            buf[(n_samples - win) * 2 : (n_samples - win) * 2 + 4] = b"OWN_"
            res_owner = ovl.verify_pcm16(bytes(buf))
            self.assertTrue(res_owner.accepted)
            self.assertEqual(res_owner.reason, "owner_verified")

            # 2. Another person speaks -> rejected
            res_other = ovl.verify_pcm16(_tagged_pcm(b"OTH_", 1.6))
            self.assertFalse(res_other.accepted)
            self.assertEqual(res_other.reason, "speaker_mismatch")

            # 3. Two people speak simultaneously -> uncertain speech rejected conservatively
            res_ovl = ovl.verify_pcm16(_tagged_pcm(b"OVL_", 1.6))
            self.assertFalse(res_ovl.accepted)
            self.assertTrue(res_ovl.uncertain)
            self.assertEqual(res_ovl.reason, "overlapping_or_uncertain_speech")

    def test_4_off_zero_overhead_5_live_toggle_6_restart_persistence_dpapi(self):
        embedder, calls = _make_mock_embedder()
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "ovl.json"
            ovl = OwnerVoiceLock(profile_path=p, embedder_fn=embedder)
            ovl.enroll_samples([_tagged_pcm(b"OWN_") for _ in range(3)])
            calls.clear()

            # 4. OFF -> accepts immediately with 0 embedder calls (zero overhead)
            self.assertFalse(ovl.enabled)
            res_off = ovl.verify_pcm16(_tagged_pcm(b"OTH_", 1.6))
            self.assertTrue(res_off.accepted)
            self.assertEqual(res_off.reason, "lock_disabled")
            self.assertEqual(len(calls), 0)

            # 5. Live toggle ON/OFF without restart
            ok_on, _ = ovl.set_enabled(True)
            self.assertTrue(ok_on)
            self.assertTrue(ovl.enabled)
            self.assertFalse(ovl.verify_pcm16(_tagged_pcm(b"OTH_", 1.6)).accepted)

            ok_thr, _ = ovl.set_threshold_mode("strict")
            self.assertTrue(ok_thr)

            # 6. App restart preserves setting & profile (and protects file with DPAPI on Windows)
            raw_disk = p.read_text(encoding="utf-8")
            self.assertNotIn("owner_embedding", raw_disk)  # DPAPI encrypted at rest on Windows

            restarted = OwnerVoiceLock(profile_path=p, embedder_fn=embedder)
            self.assertTrue(restarted.enabled)
            self.assertTrue(restarted.is_enrolled)
            self.assertEqual(restarted.threshold_mode, "strict")
            self.assertFalse(restarted.verify_pcm16(_tagged_pcm(b"OTH_", 1.6)).accepted)

            # Toggle OFF immediately restores normal behavior
            restarted.set_enabled(False)
            self.assertFalse(restarted.enabled)
            self.assertTrue(restarted.verify_pcm16(_tagged_pcm(b"OTH_", 1.6)).accepted)

    def test_7_missing_profile_requires_enrollment_8_reenroll_replaces_9_delete_blocks(self):
        embedder, _calls = _make_mock_embedder()
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "ovl.json"
            ovl = OwnerVoiceLock(profile_path=p, embedder_fn=embedder)

            # 7. Missing voice profile -> cannot activate ON
            ok, msg = ovl.set_enabled(True)
            self.assertFalse(ok)
            self.assertIn("enroll", msg.lower())
            self.assertFalse(ovl.enabled)

            # Enroll original owner
            self.assertTrue(ovl.enroll_samples([_tagged_pcm(b"OWN_") for _ in range(3)]).ok)
            self.assertTrue(ovl.set_enabled(True)[0])

            # 8. Re-enrollment replaces old profile cleanly
            self.assertTrue(ovl.enroll_samples([_tagged_pcm(b"NEW_") for _ in range(4)]).ok)
            self.assertFalse(ovl.verify_pcm16(_tagged_pcm(b"OWN_", 1.0)).accepted)
            self.assertTrue(ovl.verify_pcm16(_tagged_pcm(b"NEW_", 1.0)).accepted)

            # 9. Delete profile removes disk file, disables lock, and clears enrollment
            ok_del, _ = ovl.delete_profile()
            self.assertTrue(ok_del)
            self.assertFalse(ovl.is_enrolled)
            self.assertFalse(ovl.enabled)
            self.assertFalse(p.exists())
            self.assertFalse(ovl.set_enabled(True)[0])

    def test_10_ultra_mode_voice_gate_blocks_unverified_and_allows_owner(self):
        import pc_assistant as pa

        embedder, _calls = _make_mock_embedder()
        with tempfile.TemporaryDirectory() as td:
            ovl = OwnerVoiceLock(profile_path=Path(td) / "ovl.json", embedder_fn=embedder)
            ovl.enroll_samples([_tagged_pcm(b"OWN_") for _ in range(3)])
            ovl.set_enabled(True)

            with patch.object(pa.ducker, "start", return_value=None):
                mgr = pa.LiveManager(None)
            fake_rec = MagicMock()
            fake_rec.AcceptWaveform.return_value = True
            fake_rec.Result.return_value = json.dumps({"text": "switch to ultra mode"})
            mgr._offline_vosk_rec = fake_rec

            skycore_calls = []

            async def _fake_sc(text, source="offline_voice", from_voice=True):
                skycore_calls.append(text)
                return True

            with patch.object(pa, "_get_owner_voice_lock", return_value=ovl), \
                 patch.object(pa, "emit"), \
                 patch.object(mgr, "_handle_skycore_utterance_async", side_effect=_fake_sc):
                # Unverified speaker MUST NOT activate SkyCore
                mgr._offline_last_speech_ts = 9.8
                mgr._offline_utterance_pcm = bytearray(_tagged_pcm(b"OTH_", 1.0))
                asyncio.run(mgr._process_offline_voice_pcm(b"\x00" * 320, False, 10.0))
                self.assertEqual(skycore_calls, [])

                # Verified owner MUST pass through and activate SkyCore
                mgr._offline_last_speech_ts = 11.8
                mgr._offline_utterance_pcm = bytearray(_tagged_pcm(b"OWN_", 1.0))
                asyncio.run(mgr._process_offline_voice_pcm(b"\x00" * 320, False, 12.0))
                self.assertEqual(skycore_calls, ["switch to ultra mode"])

    def test_11_real_ecapa_onnx_model_runs_fast_locally(self):
        with tempfile.TemporaryDirectory() as td:
            ovl = OwnerVoiceLock(profile_path=Path(td) / "real_ovl.json")
            self.assertTrue(ovl.is_model_ready(), "ECAPA-TDNN512 ONNX model should be present in assets/models/")
            t = np.linspace(0, 1.2, int(DEFAULT_SAMPLE_RATE * 1.2), endpoint=False)
            sig = (7000 * np.sin(2 * np.pi * 210 * t) + 1500 * np.sin(2 * np.pi * 430 * t)).astype(np.int16).tobytes()
            fb = compute_fbank_80(sig, DEFAULT_SAMPLE_RATE)
            self.assertIsNotNone(fb)
            self.assertEqual(fb.shape[0], 1)
            self.assertEqual(fb.shape[2], 80)

            enr = ovl.enroll_samples([sig, sig, sig])
            self.assertTrue(enr.ok)
            self.assertTrue(ovl.set_enabled(True)[0])
            res = ovl.verify_pcm16(sig)
            self.assertTrue(res.accepted)
            self.assertGreater(res.similarity, 0.95)
            self.assertLess(res.latency_ms, 250.0)
            self.assertEqual(len(ENROLLMENT_PHRASES), 4)

    def test_12_audit_hardening_nan_fail_closed_noise_punct_odd_pcm_and_live_lease(self):
        from nova.audio.owner_voice_lock import cosine_similarity, l2_normalize, trim_pcm16_silence
        from nova.audio.gemini_stt import is_likely_noise_transcript, normalize_voice_transcript, pcm16_to_wav_bytes
        from nova.audio.whisper_stt import FasterWhisperEngine
        import pc_assistant as pa

        # 1) NaN / Inf embeddings MUST fail closed
        nan_vec = np.array([np.nan, 1.0, 0.0], dtype=np.float32)
        self.assertTrue(np.all(l2_normalize(nan_vec) == 0.0))
        self.assertEqual(cosine_similarity(nan_vec, np.array([1.0, 0.0, 0.0], dtype=np.float32)), 0.0)

        def _nan_embedder(pcm, sr):
            if b"NAN_" in pcm:
                return np.full(192, np.nan, dtype=np.float32)
            v = np.zeros(192, dtype=np.float32)
            v[0] = 1.0
            return v

        with tempfile.TemporaryDirectory() as td:
            ovl = OwnerVoiceLock(profile_path=Path(td) / "nan_ovl.json", embedder_fn=_nan_embedder)
            self.assertTrue(ovl.enroll_samples([_tagged_pcm(b"OWN_") for _ in range(3)]).ok)
            self.assertTrue(ovl.set_enabled(True)[0])
            res_nan = ovl.verify_pcm16(_tagged_pcm(b"NAN_", 1.0))
            self.assertFalse(res_nan.accepted)

        # 2) Silence trimming strips leading quiet frames cleanly
        silence = (np.zeros(16000, dtype=np.int16)).tobytes()
        t = np.linspace(0, 0.8, int(16000 * 0.8), endpoint=False)
        speech = (6000 * np.sin(2 * np.pi * 220 * t)).astype(np.int16).tobytes()
        trimmed = trim_pcm16_silence(silence + speech, 16000)
        self.assertLess(len(trimmed), len(silence + speech))
        self.assertGreaterEqual(len(trimmed), len(speech) - 2000)

        # 3) Punctuated [NOISE]. & Skycorps phonetic repair + odd-length PCM safety
        self.assertTrue(is_likely_noise_transcript("[NOISE]."))
        self.assertTrue(is_likely_noise_transcript("Noise."))
        self.assertEqual(normalize_voice_transcript("Switch to Skycorps"), "switch to skycore")
        wav_odd = pcm16_to_wav_bytes(b"\x01\x02\x03", 16000)
        self.assertGreater(len(wav_odd), 44)
        with tempfile.TemporaryDirectory() as td:
            eng = FasterWhisperEngine(model_dir=Path(td) / "no_ct2", onnx_model_dir=Path(td) / "no_onnx")
            self.assertIsNone(eng.transcribe_pcm16(b"\x01" * 20001))

        # 4) Gemini Live lease is bounded (does not extend indefinitely)
        with patch.object(pa.ducker, "start", return_value=None):
            mgr = pa.LiveManager(None)
        mgr.ready.set()
        fake_sess = MagicMock()
        sent_chunks = []

        async def _fake_send(**kw):
            sent_chunks.append(kw)

        fake_sess.send_realtime_input = _fake_send
        mgr.session = fake_sess
        mgr._preferred_ai_mode = "hybrid"
        lease_deadline = time.monotonic() + 2.0
        mgr._owner_live_verified_until = lease_deadline

        fake_ovl = MagicMock()
        fake_ovl.enabled = True
        with patch.object(pa, "_get_owner_voice_lock", return_value=fake_ovl):
            # Inside existing lease -> sends without extending verified_until past lease_deadline
            asyncio.run(mgr._send_audio(b"\x40\x10" * 512))
            self.assertEqual(mgr._owner_live_verified_until, lease_deadline)
            self.assertEqual(len(sent_chunks), 1)


if __name__ == "__main__":
    unittest.main()
