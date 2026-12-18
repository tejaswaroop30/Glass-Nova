"""
Tests for High-Accuracy Voice Transcription (Gemini Fast Audio STT + Phonetic Cleanup + Noise Guard).
"""

import asyncio
import json
import os
import sys
import unittest
import wave
import io
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from nova.audio.gemini_stt import (
    MIN_AUDIO_BYTES,
    TranscriptionResult,
    is_likely_noise_transcript,
    normalize_voice_transcript,
    pcm16_to_wav_bytes,
    transcribe_pcm16_with_gemini,
)
from nova.audio.owner_voice_lock import VerificationResult


class TestGeminiFastAudioSTT(unittest.TestCase):
    def test_wav_encoding_and_phonetic_repairs(self):
        pcm = b"\x01\x02" * 8000  # 0.5s @ 16kHz int16
        wav_data = pcm16_to_wav_bytes(pcm, 16000)
        with wave.open(io.BytesIO(wav_data), "rb") as wf:
            self.assertEqual(wf.getnchannels(), 1)
            self.assertEqual(wf.getsampwidth(), 2)
            self.assertEqual(wf.getframerate(), 16000)
            self.assertEqual(wf.getnframes(), 8000)

        self.assertEqual(normalize_voice_transcript("burn off ultra more"), "turn off ultra mode")
        self.assertEqual(normalize_voice_transcript("open nate pad"), "open notepad")
        self.assertEqual(
            normalize_voice_transcript("open youtue and searchu for music"),
            "open youtube and search for music",
        )
        self.assertTrue(is_likely_noise_transcript("the"))
        self.assertTrue(is_likely_noise_transcript("[NOISE]"))
        self.assertFalse(is_likely_noise_transcript("open notepad"))

    def test_transcribe_pcm16_with_gemini_success_and_noise(self):
        pcm = b"\x10\x00" * (MIN_AUDIO_BYTES // 2 + 100)
        fake_client = MagicMock()
        fake_resp = MagicMock()
        fake_resp.text = '"Open YouTube and search for fa fa fa song"'
        fake_client.models.generate_content.return_value = fake_resp

        res = transcribe_pcm16_with_gemini(fake_client, pcm)
        self.assertIsNotNone(res)
        self.assertEqual(res.source, "gemini_stt")
        self.assertEqual(res.text, "Open YouTube and search for fa fa fa song")

        fake_resp.text = "[NOISE]"
        res_noise = transcribe_pcm16_with_gemini(fake_client, pcm)
        self.assertIsNotNone(res_noise)
        self.assertEqual(res_noise.source, "noise_filtered")
        self.assertEqual(res_noise.text, "")

    def test_pc_assistant_refines_garbled_speech_and_respects_fast_path_offline_and_lock(self):
        import pc_assistant as pa

        with patch.object(pa.ducker, "start", return_value=None):
            mgr = pa.LiveManager(MagicMock())
        mgr._preferred_ai_mode = "hybrid"

        fake_rec = MagicMock()
        fake_rec.AcceptWaveform.return_value = True
        mgr._offline_vosk_rec = fake_rec

        speech_pcm = b"\x22\x01" * (MIN_AUDIO_BYTES // 2 + 200)

        fake_ovl_off = MagicMock()
        fake_ovl_off.enabled = False

        skycore_calls = []

        async def _fake_sc(text, source="offline_voice", from_voice=True):
            skycore_calls.append(text)
            return True

        # 1) Garbled Vosk ("close eye on what") in Hybrid mode -> refined by Gemini STT
        fake_rec.Result.return_value = json.dumps({"text": "close eye on what"})
        with patch.object(pa, "_get_owner_voice_lock", return_value=fake_ovl_off), \
             patch.object(pa, "emit"), \
             patch.object(
                 pa,
                 "_transcribe_pcm16_with_gemini",
                 return_value=TranscriptionResult(text="open chrome and check gmail", source="gemini_stt", model="gemini-2.5-flash-lite", latency_ms=180.0),
             ) as mock_stt, \
             patch.object(mgr, "_handle_skycore_utterance_async", side_effect=_fake_sc):
            mgr._offline_last_speech_ts = 9.8
            mgr._offline_utterance_pcm = bytearray(speech_pcm)
            asyncio.run(mgr._process_offline_voice_pcm(b"\x00" * 320, False, 10.0))
            mock_stt.assert_called_once()
            self.assertEqual(skycore_calls, ["open chrome and check gmail"])

        # 2) Fast deterministic command ("burn off ultra more" -> repaired to "turn off ultra mode") skips Gemini STT (0 cloud calls)
        skycore_calls.clear()
        fake_rec.Result.return_value = json.dumps({"text": "burn off ultra more"})
        with patch.object(pa, "_get_owner_voice_lock", return_value=fake_ovl_off), \
             patch.object(pa, "emit"), \
             patch.object(pa, "_transcribe_pcm16_with_gemini") as mock_stt, \
             patch.object(mgr, "_handle_skycore_utterance_async", side_effect=_fake_sc):
            mgr._offline_last_speech_ts = 11.8
            mgr._offline_utterance_pcm = bytearray(speech_pcm)
            asyncio.run(mgr._process_offline_voice_pcm(b"\x00" * 320, False, 12.0))
            mock_stt.assert_not_called()
            self.assertEqual(skycore_calls, ["turn off ultra mode"])

        # 3) Strict Offline Mode NEVER calls Gemini STT (uses Whisper -> Vosk fallback)
        skycore_calls.clear()
        mgr._preferred_ai_mode = "offline"
        fake_rec.Result.return_value = json.dumps({"text": "close eye on what"})
        with patch.object(pa, "_get_owner_voice_lock", return_value=fake_ovl_off), \
             patch.object(pa, "emit"), \
             patch.object(pa, "_transcribe_pcm16_with_gemini") as mock_stt, \
             patch.object(pa, "_transcribe_pcm16_with_whisper", return_value=None) as mock_wh, \
             patch.object(mgr, "_handle_skycore_utterance_async", side_effect=_fake_sc):
            mgr._offline_last_speech_ts = 13.8
            mgr._offline_utterance_pcm = bytearray(speech_pcm)
            asyncio.run(mgr._process_offline_voice_pcm(b"\x00" * 320, False, 14.0))
            mock_stt.assert_not_called()
            mock_wh.assert_called_once()
            self.assertEqual(skycore_calls, ["close eye on what"])

        # 4) Owner Voice Lock rejection blocks BEFORE Gemini STT (unverified audio never leaves device)
        skycore_calls.clear()
        mgr._preferred_ai_mode = "hybrid"
        fake_ovl_on = MagicMock()
        fake_ovl_on.enabled = True
        fake_ovl_on.verify_pcm16.return_value = VerificationResult(
            accepted=False, similarity=0.12, threshold=0.52, reason="speaker_mismatch", latency_ms=25.0
        )
        with patch.object(pa, "_get_owner_voice_lock", return_value=fake_ovl_on), \
             patch.object(pa, "emit"), \
             patch.object(pa, "_transcribe_pcm16_with_gemini") as mock_stt, \
             patch.object(mgr, "_handle_skycore_utterance_async", side_effect=_fake_sc):
            mgr._offline_last_speech_ts = 15.8
            mgr._offline_utterance_pcm = bytearray(speech_pcm)
            asyncio.run(mgr._process_offline_voice_pcm(b"\x00" * 320, False, 16.0))
            mock_stt.assert_not_called()
            self.assertEqual(skycore_calls, [])

        # 5) Gemini confirming [NOISE] drops utterance so SkyCore is NOT triggered
        skycore_calls.clear()
        fake_rec.Result.return_value = json.dumps({"text": "an awful lot"})
        with patch.object(pa, "_get_owner_voice_lock", return_value=fake_ovl_off), \
             patch.object(pa, "emit"), \
             patch.object(
                 pa,
                 "_transcribe_pcm16_with_gemini",
                 return_value=TranscriptionResult(text="", source="noise_filtered", model="gemini-2.5-flash-lite", latency_ms=140.0),
             ), \
             patch.object(mgr, "_handle_skycore_utterance_async", side_effect=_fake_sc):
            mgr._offline_last_speech_ts = 17.8
            mgr._offline_utterance_pcm = bytearray(speech_pcm)
            asyncio.run(mgr._process_offline_voice_pcm(b"\x00" * 320, False, 18.0))
            self.assertEqual(skycore_calls, [])


if __name__ == "__main__":
    unittest.main()
