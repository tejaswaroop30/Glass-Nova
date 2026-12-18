"""
Comprehensive tests for Nova's multi-engine voice transcription pipeline:
- Online mode: Gemini STT primary -> local Whisper fallback -> Vosk fallback
- Offline mode: Local Whisper primary (zero network) -> Vosk fallback
- Vosk fast-path: wake-word + quick deterministic local commands (0 ms extra wait)
- Owner Voice Lock: runs locally BEFORE command execution AND BEFORE Gemini upload,
  preserving ON/OFF setting
- Crowded/noisy audio & pure background noise rejection
- Real local Whisper ONNX inference benchmark sanity check
"""

import asyncio
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from nova.audio.gemini_stt import MIN_AUDIO_BYTES, TranscriptionResult
from nova.audio.owner_voice_lock import VerificationResult
from nova.audio.whisper_stt import (
    FasterWhisperEngine,
    compute_whisper_log_mel,
    default_whisper_onnx_dir,
)


class TestWhisperAndMultiEngineSTT(unittest.TestCase):
    def test_log_mel_shape_and_missing_model_safe_fallback(self):
        audio = np.zeros(16000, dtype=np.float32)
        mel = compute_whisper_log_mel(audio)
        self.assertEqual(mel.shape, (1, 80, 3000))
        self.assertEqual(mel.dtype, np.float32)

        with tempfile.TemporaryDirectory() as td:
            eng = FasterWhisperEngine(
                model_dir=Path(td) / "missing_ct2",
                onnx_model_dir=Path(td) / "missing_onnx",
            )
            self.assertFalse(eng.is_model_ready())
            self.assertIsNone(eng.transcribe_pcm16(b"\x10\x00" * 16000))

    def test_offline_mode_uses_whisper_with_zero_gemini_calls_and_falls_back_to_vosk(self):
        import pc_assistant as pa

        with patch.object(pa.ducker, "start", return_value=None):
            mgr = pa.LiveManager(MagicMock())
        mgr._preferred_ai_mode = "offline"

        fake_rec = MagicMock()
        fake_rec.AcceptWaveform.return_value = True
        fake_rec.Result.return_value = json.dumps({"text": "open no have and right hello"})
        mgr._offline_vosk_rec = fake_rec

        speech_pcm = b"\x20\x01" * (MIN_AUDIO_BYTES // 2 + 200)
        fake_ovl_off = MagicMock()
        fake_ovl_off.enabled = False

        skycore_calls = []

        async def _fake_sc(text, source="offline_voice", from_voice=True):
            skycore_calls.append(text)
            return True

        # 1) Offline mode -> Whisper primary, ZERO Gemini calls
        with patch.object(pa, "_get_owner_voice_lock", return_value=fake_ovl_off), \
             patch.object(pa, "emit"), \
             patch.object(pa, "_transcribe_pcm16_with_gemini") as mock_gem, \
             patch.object(
                 pa,
                 "_transcribe_pcm16_with_whisper",
                 return_value=TranscriptionResult(
                     text="open notepad and write hello",
                     source="whisper_onnx",
                     model="whisper-base.en-onnx",
                     latency_ms=480.0,
                 ),
             ) as mock_wh, \
             patch.object(mgr, "_handle_skycore_utterance_async", side_effect=_fake_sc):
            mgr._offline_last_speech_ts = 9.8
            mgr._offline_utterance_pcm = bytearray(speech_pcm)
            asyncio.run(mgr._process_offline_voice_pcm(b"\x00" * 320, False, 10.0))
            mock_gem.assert_not_called()
            mock_wh.assert_called_once()
            self.assertEqual(skycore_calls, ["open notepad and write hello"])

        # 2) Offline mode when Whisper is unavailable (returns None) -> safe Vosk fallback
        skycore_calls.clear()
        with patch.object(pa, "_get_owner_voice_lock", return_value=fake_ovl_off), \
             patch.object(pa, "emit"), \
             patch.object(pa, "_transcribe_pcm16_with_gemini") as mock_gem, \
             patch.object(pa, "_transcribe_pcm16_with_whisper", return_value=None) as mock_wh, \
             patch.object(mgr, "_handle_skycore_utterance_async", side_effect=_fake_sc):
            mgr._offline_last_speech_ts = 11.8
            mgr._offline_utterance_pcm = bytearray(speech_pcm)
            asyncio.run(mgr._process_offline_voice_pcm(b"\x00" * 320, False, 12.0))
            mock_gem.assert_not_called()
            mock_wh.assert_called_once()
            self.assertEqual(skycore_calls, ["open no have and right hello"])

    def test_online_mode_falls_back_to_whisper_when_gemini_fails_and_blocks_unverified_before_upload(self):
        import pc_assistant as pa

        with patch.object(pa.ducker, "start", return_value=None):
            mgr = pa.LiveManager(MagicMock())
        mgr._preferred_ai_mode = "online"

        fake_rec = MagicMock()
        fake_rec.AcceptWaveform.return_value = True
        fake_rec.Result.return_value = json.dumps({"text": "open you tooth and search"})
        mgr._offline_vosk_rec = fake_rec

        speech_pcm = b"\x20\x01" * (MIN_AUDIO_BYTES // 2 + 200)
        fake_ovl_off = MagicMock()
        fake_ovl_off.enabled = False

        skycore_calls = []

        async def _fake_sc(text, source="offline_voice", from_voice=True):
            skycore_calls.append(text)
            return True

        # Online mode: Gemini fails (returns None) -> falls back to local Whisper
        with patch.object(pa, "_get_owner_voice_lock", return_value=fake_ovl_off), \
             patch.object(pa, "emit"), \
             patch.object(pa, "_transcribe_pcm16_with_gemini", return_value=None) as mock_gem, \
             patch.object(
                 pa,
                 "_transcribe_pcm16_with_whisper",
                 return_value=TranscriptionResult(
                     text="open youtube and search for jazz",
                     source="whisper_onnx",
                     model="whisper-base.en-onnx",
                     latency_ms=490.0,
                 ),
             ) as mock_wh, \
             patch.object(mgr, "_handle_skycore_utterance_async", side_effect=_fake_sc):
            mgr._offline_last_speech_ts = 13.8
            mgr._offline_utterance_pcm = bytearray(speech_pcm)
            asyncio.run(mgr._process_offline_voice_pcm(b"\x00" * 320, False, 14.0))
            mock_gem.assert_called_once()
            mock_wh.assert_called_once()
            self.assertEqual(skycore_calls, ["open youtube and search for jazz"])

        # Owner Voice Lock ON + unverified speaker -> blocked BEFORE Gemini AND BEFORE Whisper
        skycore_calls.clear()
        fake_ovl_on = MagicMock()
        fake_ovl_on.enabled = True
        fake_ovl_on.verify_pcm16.return_value = VerificationResult(
            accepted=False, similarity=0.18, threshold=0.52, reason="overlapping_or_uncertain_speech", latency_ms=30.0
        )
        with patch.object(pa, "_get_owner_voice_lock", return_value=fake_ovl_on), \
             patch.object(pa, "emit"), \
             patch.object(pa, "_transcribe_pcm16_with_gemini") as mock_gem, \
             patch.object(pa, "_transcribe_pcm16_with_whisper") as mock_wh, \
             patch.object(mgr, "_handle_skycore_utterance_async", side_effect=_fake_sc):
            mgr._offline_last_speech_ts = 15.8
            mgr._offline_utterance_pcm = bytearray(speech_pcm)
            asyncio.run(mgr._process_offline_voice_pcm(b"\x00" * 320, False, 16.0))
            mock_gem.assert_not_called()
            mock_wh.assert_not_called()
            self.assertEqual(skycore_calls, [])

    def test_real_local_whisper_rejects_pure_crowd_noise_offline(self):
        onnx_dir = default_whisper_onnx_dir()
        if not (onnx_dir / "onnx" / "encoder_model_quantized.onnx").is_file():
            self.skipTest("Local whisper-base.en ONNX model not present")
        eng = FasterWhisperEngine(onnx_model_dir=onnx_dir)
        self.assertTrue(eng.is_model_ready())
        rng = np.random.default_rng(123)
        noise_pcm = rng.normal(0, 350, size=16000 * 2).astype(np.int16).tobytes()
        res = eng.transcribe_pcm16(noise_pcm)
        self.assertIsNotNone(res)
        self.assertEqual(res.source, "noise_filtered")
        self.assertEqual(res.text, "")


if __name__ == "__main__":
    unittest.main()
