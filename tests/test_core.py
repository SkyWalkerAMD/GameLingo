"""Unit tests for GameLingo core logic (no live network or audio hardware required)."""

from __future__ import annotations

import base64
import io
import tempfile
import unittest
import wave
from pathlib import Path
from unittest.mock import MagicMock, patch

import numpy as np

from gamelingo.audio import (
    VadSegmenter,
    downmix_and_resample_pcm16,
    pcm16_rms,
    prepare_output_pcm16,
)
from gamelingo.config import AppConfig, load_config, save_config
from gamelingo.gcp_client import (
    GcpApiError,
    GoogleCloudClient,
    extract_pcm_from_wav,
    normalize_translate_lang,
    redact_secret,
)
from gamelingo.hotkey import resolve_vk_code


def _make_sine_pcm16(freq: float, duration_s: float, rate: int = 16000, amp: float = 0.25) -> bytes:
    t = np.arange(int(rate * duration_s), dtype=np.float32) / rate
    sig = np.sin(2.0 * np.pi * freq * t) * amp
    return (sig * 32767.0).astype(np.int16).tobytes()


def _make_wav_bytes(pcm: bytes, rate: int = 24000, channels: int = 1) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(2)
        wf.setframerate(rate)
        wf.writeframes(pcm)
    return buf.getvalue()


class TestConfig(unittest.TestCase):
    def test_save_load_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.local.json"
            cfg = AppConfig(
                gcp_api_key="test-placeholder-key",
                preset_name="Hunt: Showdown 1896",
                custom_phrases=["Rotjaw", "extract now"],
                ptt_key="MOUSE4",
                overlay_font_size=18,
            )
            save_config(cfg, path)
            loaded = load_config(path)
            self.assertEqual(loaded.ptt_key, "MOUSE4")
            self.assertEqual(loaded.overlay_font_size, 18)
            phrases = loaded.effective_phrases()
            self.assertIn("bounty", phrases)
            self.assertIn("extract now", phrases)
            # Deduplicated case-insensitively
            self.assertEqual(sum(1 for p in phrases if p.lower() == "rotjaw"), 1)

    def test_load_ignores_unknown_keys(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.local.json"
            path.write_text('{"ptt_key": "G", "legacy_unknown_field": 123}', encoding="utf-8")
            loaded = load_config(path)
            self.assertEqual(loaded.ptt_key, "G")


class TestAudioUtils(unittest.TestCase):
    def test_rms_silence_and_tone(self) -> None:
        silence = bytes(3200)
        self.assertAlmostEqual(pcm16_rms(silence), 0.0, places=5)
        tone = _make_sine_pcm16(440.0, 0.1, rate=16000, amp=0.5)
        self.assertGreater(pcm16_rms(tone), 0.3)

    def test_downmix_and_resample_48k_stereo_to_16k_mono(self) -> None:
        mono_48k = np.frombuffer(_make_sine_pcm16(440.0, 0.1, rate=48000, amp=0.2), dtype=np.int16)
        stereo_48k = np.repeat(mono_48k[:, np.newaxis], 2, axis=1).reshape(-1).tobytes()
        out = downmix_and_resample_pcm16(stereo_48k, src_rate=48000, src_channels=2, dst_rate=16000)
        out_samples = np.frombuffer(out, dtype=np.int16)
        self.assertEqual(out_samples.size, 1600)

    def test_prepare_output_24k_mono_to_48k_stereo(self) -> None:
        mono_24k = _make_sine_pcm16(500.0, 0.05, rate=24000, amp=0.2)
        out = prepare_output_pcm16(mono_24k, src_rate=24000, dst_rate=48000, dst_channels=2)
        out_samples = np.frombuffer(out, dtype=np.int16)
        self.assertEqual(out_samples.size, 2400 * 2)

    def test_prepare_output_8ch_keeps_surround_silent(self) -> None:
        mono_24k = _make_sine_pcm16(500.0, 0.05, rate=24000, amp=0.2)
        out = prepare_output_pcm16(mono_24k, src_rate=24000, dst_rate=48000, dst_channels=8)
        matrix = np.frombuffer(out, dtype=np.int16).reshape(-1, 8)
        self.assertEqual(matrix.shape, (2400, 8))
        self.assertGreater(int(np.max(np.abs(matrix[:, 0]))), 100)
        self.assertTrue(np.all(matrix[:, 2:] == 0))

    def test_vad_segmenter_emits_after_silence(self) -> None:
        seg = VadSegmenter(
            threshold=0.02,
            frame_ms=50,
            pre_roll_ms=100,
            silence_ms=150,
            min_speech_ms=150,
            max_utterance_s=5.0,
        )
        silent = bytes(1600)  # 50 ms at 16 kHz int16
        voiced = _make_sine_pcm16(300.0, 0.05, rate=16000, amp=0.3)

        self.assertIsNone(seg.feed(silent))
        for _ in range(4):
            self.assertIsNone(seg.feed(voiced))
        self.assertIsNone(seg.feed(silent))
        self.assertIsNone(seg.feed(silent))
        utt = seg.feed(silent)
        self.assertIsNotNone(utt)
        assert utt is not None
        # pre-roll(1) + voiced(4) + silence(3) = 8 frames
        self.assertEqual(len(utt), 8 * len(silent))


class TestGcpClient(unittest.TestCase):
    def test_normalize_translate_lang(self) -> None:
        self.assertEqual(normalize_translate_lang("cmn-Hans-CN"), "zh-CN")
        self.assertEqual(normalize_translate_lang("en-US"), "en")
        self.assertEqual(normalize_translate_lang("ja-JP"), "ja")

    def test_redact_secret(self) -> None:
        secret = "FAKE_SECRET_TOKEN_XYZ"
        self.assertEqual(redact_secret(f"error with {secret}", secret), "error with [REDACTED]")

    def test_extract_pcm_from_wav(self) -> None:
        raw = _make_sine_pcm16(440.0, 0.05, rate=24000, amp=0.2)
        wav_data = _make_wav_bytes(raw, rate=24000, channels=1)
        out_pcm, sr, ch = extract_pcm_from_wav(wav_data)
        self.assertEqual(sr, 24000)
        self.assertEqual(ch, 1)
        self.assertEqual(out_pcm, raw)

    def test_api_key_sent_in_header_not_url_and_redacted_on_error(self) -> None:
        secret = "FAKE_KEY_DO_NOT_LEAK_123"
        client = GoogleCloudClient(secret)
        mock_resp = MagicMock()
        mock_resp.status_code = 403
        mock_resp.json.return_value = {"error": {"message": f"Denied for key {secret}"}}
        with patch.object(client._session, "post", return_value=mock_resp) as mock_post:
            with self.assertRaises(GcpApiError) as ctx:
                client.translate("hello", "en-US", "zh-CN")
            self.assertNotIn(secret, str(ctx.exception))
            self.assertIn("[REDACTED]", str(ctx.exception))
            called_url = mock_post.call_args.args[0]
            called_headers = mock_post.call_args.kwargs["headers"]
            self.assertNotIn("key=", called_url)
            self.assertEqual(called_headers["X-Goog-Api-Key"], secret)

    def test_translate_unescapes_html_and_skips_same_lang(self) -> None:
        client = GoogleCloudClient("dummy")
        self.assertEqual(client.translate("你好", "cmn-Hans-CN", "zh-CN"), "你好")
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "data": {"translations": [{"translatedText": "He&#39;s behind you!"}]}
        }
        with patch.object(client._session, "post", return_value=mock_resp):
            self.assertEqual(client.translate("他在你后面", "zh-CN", "en"), "He's behind you!")

    def test_synthesize_decodes_wav_payload(self) -> None:
        client = GoogleCloudClient("dummy")
        raw = _make_sine_pcm16(660.0, 0.05, rate=24000, amp=0.2)
        wav_b64 = base64.b64encode(_make_wav_bytes(raw, rate=24000, channels=1)).decode("ascii")
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {"audioContent": wav_b64}
        with patch.object(client._session, "post", return_value=mock_resp):
            pcm, sr, ch = client.synthesize("Copy that", voice_name="en-US-Neural2-D")
            self.assertEqual(pcm, raw)
            self.assertEqual(sr, 24000)
            self.assertEqual(ch, 1)


class TestHotkey(unittest.TestCase):
    def test_resolve_vk_code(self) -> None:
        self.assertEqual(resolve_vk_code("v"), 0x56)
        self.assertEqual(resolve_vk_code("MOUSE4"), 0x05)
        self.assertEqual(resolve_vk_code("F8"), 0x77)
        self.assertEqual(resolve_vk_code("UNKNOWN"), 0x56)


if __name__ == "__main__":
    unittest.main()
