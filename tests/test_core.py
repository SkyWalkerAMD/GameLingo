"""Unit tests for GameLingo core logic (no live network or audio hardware required)."""

from __future__ import annotations

import asyncio
import base64
import io
import tempfile
import unittest
import wave
from pathlib import Path
from unittest.mock import MagicMock, patch

import numpy as np

import threading
import time
from gamelingo.app import (
    choose_default_listen_output,
    choose_default_loopback,
    choose_default_mic,
    choose_default_virtual_cable_input,
    validate_speak_routing,
)
from gamelingo.audio import (
    AudioResampler,
    EchoGate,
    HighPassFilter,
    LoopbackFrameAssembler,
    StreamingVadSegmenter,
    VadSegmenter,
    VoicePreProcessor,
    _PortAudioManager,
    devices_share_endpoint,
    downmix_and_resample_pcm16,
    pcm16_rms,
    prepare_output_pcm16,
)
from gamelingo.config import (
    AUTO_DETECT_GROUPS,
    DEFAULT_GLOSSARY_PACKS,
    HOTKEY_SCOPES,
    LISTEN_LANGUAGES,
    PTT_KEYS,
    SPEAK_MODES,
    AppConfig,
    format_custom_phrases,
    load_config,
    parse_custom_phrases,
    save_config,
)
from gamelingo.gcp_client import (
    GcpApiError,
    GoogleCloudClient,
    TranscriptionResult,
    extract_pcm_from_wav,
    normalize_translate_lang,
    redact_secret,
)
from gamelingo.gemini_live_client import (
    GeminiLiveClient,
    PersistentLiveListenSession,
    build_incoming_setup,
    build_outgoing_setup,
    guess_lang_from_text,
    parse_server_content,
)
from gamelingo.hotkey import format_vk_name, resolve_vk_code
from gamelingo.ui_scale import px, scale_from_dpi, short_device_name
from gamelingo.vad import (
    SileroVadDetector,
    is_neural_vad_available,
    resolve_silero_model_path,
)
from gamelingo.voices import (
    VOICE_DESIGN_PRESETS,
    GeminiVoicesClient,
    build_tts_interaction_payload,
    is_custom_voice_id,
    parse_sse_audio_delta,
    resolve_tts_model,
    should_use_expressive_tts,
)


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
                preset_name="通用 (Generic)",
                custom_phrases=["Push", "extract now"],
                ptt_key="MOUSE4",
                overlay_font_size=18,
            )
            save_config(cfg, path)
            loaded = load_config(path)
            self.assertEqual(loaded.ptt_key, "MOUSE4")
            self.assertEqual(loaded.overlay_font_size, 18)
            phrases = loaded.effective_phrases()
            self.assertEqual(phrases[0], "Push")
            self.assertIn("extract now", phrases)
            # Deduplicated case-insensitively (custom phrase wins over duplicate custom entry)
            self.assertEqual(sum(1 for p in phrases if p.lower() == "push"), 1)

    def test_glossary_packs_defaults_and_custom_priority(self) -> None:
        cfg = AppConfig(custom_phrases=["车库", "A大"])
        self.assertEqual(cfg.glossary_packs, list(DEFAULT_GLOSSARY_PACKS))
        phrases = cfg.effective_phrases()
        self.assertEqual(phrases[:2], ["车库", "A大"])
        self.assertIn("defib/电击器", phrases)
        self.assertIn("bounty/赏金", phrases)
        self.assertIn("Operator/冥驹", phrases)
        self.assertIn("Spike/爆能器", phrases)

        val_only = AppConfig(glossary_packs=["valorant"])
        val_phrases = val_only.effective_phrases()
        self.assertIn("Operator/冥驹", val_phrases)
        self.assertNotIn("defib/电击器", val_phrases)
        self.assertNotIn("bounty/赏金", val_phrases)

        # Persisting an explicit empty pack list must stay empty after reload
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.local.json"
            save_config(AppConfig(glossary_packs=[], custom_phrases=["中路"]), path)
            reloaded = load_config(path)
            self.assertEqual(reloaded.glossary_packs, [])
            self.assertEqual(reloaded.custom_phrases, ["中路"])

            # Legacy config without glossary_packs gets all 3 pre-configured packs automatically
            legacy = Path(tmp) / "legacy.json"
            legacy.write_text('{"ptt_key": "MOUSE5"}', encoding="utf-8")
            loaded_legacy = load_config(legacy)
            self.assertEqual(loaded_legacy.glossary_packs, list(DEFAULT_GLOSSARY_PACKS))

    def test_parse_and_format_custom_phrases(self) -> None:
        parsed = parse_custom_phrases("A大, B小，车库、中路; 冥驹；a大\n老王 ")
        self.assertEqual(parsed, ["A大", "B小", "车库", "中路", "冥驹", "老王"])
        self.assertEqual(format_custom_phrases(parsed), "A大, B小, 车库, 中路, 冥驹, 老王")

    def test_load_ignores_unknown_keys(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.local.json"
            path.write_text('{"ptt_key": "G", "legacy_unknown_field": 123}', encoding="utf-8")
            loaded = load_config(path)
            self.assertEqual(loaded.ptt_key, "G")

    def test_load_migrates_to_locked_gemini_live_1(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.local.json"
            path.write_text(
                '{"backend": "gemini_live_translate", "gemini_voice_name": "replicate", "ptt_key": "MOUSE5"}',
                encoding="utf-8",
            )
            loaded = load_config(path)
            self.assertEqual(loaded.backend, "gemini_live_1")
            self.assertEqual(loaded.gemini_voice_name, "Achird")
            self.assertEqual(loaded.ptt_key, "MOUSE5")

    def test_auto_detect_defaults_and_italian_included(self) -> None:
        cfg = AppConfig()
        self.assertEqual(cfg.listen_source_lang, "auto:asia")
        self.assertEqual(AUTO_DETECT_GROUPS["auto:asia"], [["en-US", "ja-JP", "ko-KR", "ru-RU"]])
        all_8 = [code for grp in AUTO_DETECT_GROUPS["auto:8"] for code in grp]
        self.assertEqual(len(set(all_8)), 8)
        self.assertIn("it-IT", all_8)
        codes = [c for _lbl, c in LISTEN_LANGUAGES]
        self.assertIn("it-IT", codes)
        self.assertIn("auto:asia", codes)
        self.assertIn("auto:8", codes)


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
        # Voice-band 440 Hz should pass with minimal loss
        self.assertGreater(pcm16_rms(out), 0.11)
        # Ultrasonic 16 kHz tone (> 8 kHz Nyquist of 16 kHz output) must be attenuated by anti-aliasing
        hf_48k = _make_sine_pcm16(16000.0, 0.1, rate=48000, amp=0.4)
        hf_out = downmix_and_resample_pcm16(hf_48k, src_rate=48000, src_channels=1, dst_rate=16000)
        self.assertLess(pcm16_rms(hf_out), 0.03)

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

    def test_streaming_vad_rejects_single_click_and_streams_real_speech(self) -> None:
        seg = StreamingVadSegmenter(
            threshold=0.02,
            frame_ms=50,
            pre_roll_ms=100,
            silence_ms=150,
            min_onset_frames=2,
            max_utterance_s=5.0,
        )
        silent = bytes(1600)
        voiced = _make_sine_pcm16(300.0, 0.05, rate=16000, amp=0.3)

        # Single-frame click followed by silence should emit nothing
        self.assertEqual(seg.feed(silent), [])
        self.assertEqual(seg.feed(voiced), [])
        self.assertEqual(seg.feed(silent), [])

        # Two consecutive voiced frames trigger immediate pre-roll + onset burst
        self.assertEqual(seg.feed(voiced), [])
        ev = seg.feed(voiced)
        self.assertEqual(len(ev), 1)
        self.assertEqual(ev[0][0], "chunk")
        self.assertGreaterEqual(len(ev[0][1]), 3 * len(silent))

        # Additional voiced frame streams immediately
        ev2 = seg.feed(voiced)
        self.assertEqual(len(ev2), 1)
        self.assertEqual(ev2[0][0], "chunk")

        # 3 silent frames end the utterance
        self.assertEqual([k for k, _ in seg.feed(silent)], ["chunk"])
        self.assertEqual([k for k, _ in seg.feed(silent)], ["chunk"])
        end_ev = seg.feed(silent)
        self.assertEqual([k for k, _ in end_ev], ["chunk", "end"])

    def test_echo_gate_and_endpoint_isolation(self) -> None:
        self.assertTrue(
            devices_share_endpoint(
                "扬声器 (INZONE H9 II - Game) [Loopback]",
                "扬声器 (INZONE H9 II - Game)",
            )
        )
        self.assertFalse(
            devices_share_endpoint(
                "扬声器 (INZONE H9 II - Game) [Loopback]",
                "头戴式耳机 (INZONE H9 II - Chat)",
            )
        )
        picked = choose_default_listen_output(
            "扬声器 (INZONE H9 II - Game) [Loopback]",
            [
                "CABLE Input (VB-Audio Virtual Cable)",
                "扬声器 (INZONE H9 II - Game)",
                "头戴式耳机 (INZONE H9 II - Chat)",
            ],
        )
        self.assertEqual(picked, "头戴式耳机 (INZONE H9 II - Chat)")

        gate = EchoGate(tail_s=0.08)
        self.assertFalse(gate.is_blocked())
        gate.set_playing(True)
        self.assertTrue(gate.is_blocked())
        gate.set_playing(False)
        self.assertTrue(gate.is_blocked())
        time.sleep(0.11)
        self.assertFalse(gate.is_blocked())

    def test_prepare_output_applies_gain_and_clips(self) -> None:
        loud = _make_sine_pcm16(440.0, 0.05, rate=24000, amp=0.5)
        half = prepare_output_pcm16(loud, 24000, 24000, 1, gain=0.5)
        self.assertAlmostEqual(pcm16_rms(half), pcm16_rms(loud) * 0.5, places=2)

    def test_voice_preprocessor_removes_dc_boosts_quiet_speech_and_keeps_noise_quiet(self) -> None:
        vp = VoicePreProcessor(sample_rate=16000)
        # 1. Pure DC offset (0.2) must collapse near 0 after initial settle
        dc_frame = (np.full(800, 0.2, dtype=np.float32) * 32767.0).astype(np.int16).tobytes()
        vp.process(dc_frame)
        dc_out = vp.process(dc_frame)
        self.assertLess(pcm16_rms(dc_out), 0.005)

        # 2. Very quiet room noise (< noise_floor) must NOT be amplified
        vp.reset()
        tiny = _make_sine_pcm16(400.0, 0.05, rate=16000, amp=0.003)
        tiny_out = vp.process(tiny)
        self.assertLess(pcm16_rms(tiny_out), 0.005)

        # 3. Quiet wireless headset speech (~0.03 RMS) should be lifted cleanly toward ~0.12
        vp.reset()
        quiet_voice = _make_sine_pcm16(400.0, 0.05, rate=16000, amp=0.04)
        rms_in = pcm16_rms(quiet_voice)
        out = quiet_voice
        for _ in range(6):
            out = vp.process(quiet_voice)
        rms_out = pcm16_rms(out)
        self.assertGreater(rms_out, rms_in * 2.2)
        self.assertLess(rms_out, 0.25)

    def test_audio_resampler_click_free_48k_and_441k(self) -> None:
        # Continuous 48 kHz stereo 440 Hz sine split into 4 x 50 ms chunks
        n_total = 48000 // 5  # 200 ms = 9600 stereo frames
        t = np.arange(n_total, dtype=np.float32) / 48000.0
        tone = (np.sin(2.0 * np.pi * 440.0 * t) * 16000.0).astype(np.int16)
        stereo = np.repeat(tone[:, np.newaxis], 2, axis=1).reshape(-1).tobytes()
        chunk_bytes = (n_total // 4) * 2 * 2
        rs = AudioResampler(48000, 2, dst_rate=16000)
        pieces = [rs.process(stereo[i : i + chunk_bytes]) for i in range(0, len(stereo), chunk_bytes)]
        joined = np.frombuffer(b"".join(pieces), dtype=np.int16).astype(np.float32)
        self.assertEqual(joined.size, 3200)  # exact 3:1 decimation
        # Across chunk boundary (sample 800, 1600, 2400), adjacent diffs must stay smooth (no zero-pad dip)
        diffs = np.abs(np.diff(joined[100:]))
        self.assertLess(float(np.max(diffs)), 3200.0)

        # 44.1 kHz mono -> 16 kHz continuous phase
        rs44 = AudioResampler(44100, 1, dst_rate=16000)
        n44 = 44100 // 5  # 200 ms
        t44 = np.arange(n44, dtype=np.float32) / 44100.0
        mono44 = (np.sin(2.0 * np.pi * 500.0 * t44) * 14000.0).astype(np.int16).tobytes()
        step44 = (n44 // 4) * 2
        out44 = b"".join(rs44.process(mono44[i : i + step44]) for i in range(0, len(mono44), step44))
        arr44 = np.frombuffer(out44, dtype=np.int16)
        self.assertTrue(3150 <= arr44.size <= 3250)

    def test_surround_7_1_downmix_drops_lfe_and_preserves_center_voice(self) -> None:
        frames = 2400
        # Pure LFE explosion (channel 3) must be completely dropped
        lfe_only = np.zeros((frames, 8), dtype=np.int16)
        lfe_only[:, 3] = 28000
        rs = AudioResampler(48000, 8, dst_rate=16000)
        out_lfe = rs.process(lfe_only.reshape(-1).tobytes())
        self.assertEqual(pcm16_rms(out_lfe), 0.0)

        # Center-channel speech (channel 2) retains strong level (not diluted by 1/8)
        rs.reset()
        t = np.arange(frames, dtype=np.float32) / 48000.0
        voice = (np.sin(2.0 * np.pi * 600.0 * t) * 20000.0).astype(np.int16)
        center_only = np.zeros((frames, 8), dtype=np.int16)
        center_only[:, 2] = voice
        out_fc = rs.process(center_only.reshape(-1).tobytes())
        # Naive 1/8 mean would give ~0.054 RMS; weighted FC gives ~0.19 RMS
        self.assertGreater(pcm16_rms(out_fc), 0.14)

    def test_loopback_frame_assembler_preserves_partial_reads_and_pads_on_idle(self) -> None:
        asm = LoopbackFrameAssembler(frame_bytes=1600, idle_timeout_s=0.09)
        part1 = b"\x01\x02" * 640  # 1280 bytes (40 ms)
        part2 = b"\x03\x04" * 320  # 640 bytes (20 ms)
        self.assertEqual(asm.push_audio(part1, now=1.00), [])
        # Short poll gap (< 90 ms) must NOT wipe buffered audio or emit silence
        self.assertEqual(asm.on_idle_tick(now=1.05), [])
        # Next arrival completes the 1600-byte frame with zero dropped bytes
        frames = asm.push_audio(part2, now=1.06)
        self.assertEqual(len(frames), 1)
        self.assertEqual(frames[0], part1 + part2[:320])
        # After genuine idle gap (>= 90 ms), trailing 320 bytes are zero-padded and preserved
        tail_frames = asm.on_idle_tick(now=1.16)
        self.assertEqual(len(tail_frames), 1)
        self.assertEqual(tail_frames[0][:320], part2[320:])
        self.assertEqual(tail_frames[0][320:], bytes(1280))
        # Next idle tick emits pure silence so VAD flushes
        self.assertEqual(asm.on_idle_tick(now=1.21), [bytes(1600)])

    def test_hpf_removes_sub_bass_and_adaptive_agc_avoids_fan_pumping(self) -> None:
        hpf = HighPassFilter(cutoff_hz=85.0, sample_rate=16000)
        rumble = _make_sine_pcm16(35.0, 0.20, rate=16000, amp=0.4)
        speech = _make_sine_pcm16(500.0, 0.20, rate=16000, amp=0.4)
        hpf.process(rumble)  # settle
        rumble_out = hpf.process(rumble)
        hpf.reset()
        speech_out = hpf.process(speech)
        self.assertLess(pcm16_rms(rumble_out), pcm16_rms(rumble) * 0.25)
        self.assertGreater(pcm16_rms(speech_out), pcm16_rms(speech) * 0.90)

        # Steady 0.009 RMS fan noise (above fixed 0.006 floor) must NOT be pumped to 4x
        vp = VoicePreProcessor(sample_rate=16000)
        fan = _make_sine_pcm16(300.0, 0.05, rate=16000, amp=0.012)  # ~0.0085 RMS
        fan_rms = pcm16_rms(fan)
        out_fan = fan
        for _ in range(25):
            out_fan = vp.process(fan)
        self.assertLess(pcm16_rms(out_fan), fan_rms * 1.4)

    def test_routing_defaults_and_validation(self) -> None:
        self.assertEqual(
            choose_default_loopback([
                "CABLE Input (VB-Audio Virtual Cable) [Loopback]",
                "头戴式耳机 (INZONE H9 II - Chat) [Loopback]",
                "扬声器 (INZONE H9 II - Game) [Loopback]",
            ]),
            "扬声器 (INZONE H9 II - Game) [Loopback]",
        )
        self.assertEqual(
            choose_default_mic([
                "CABLE Output (VB-Audio Virtual Cable)",
                "耳机式麦克风 (INZONE H9 II - Chat)",
            ]),
            "耳机式麦克风 (INZONE H9 II - Chat)",
        )
        self.assertEqual(
            choose_default_virtual_cable_input([
                "Digital Audio (S/PDIF) (High Definition Audio Device)",
                "CABLE In 16ch (VB-Audio Virtual Cable)",
                "CABLE Input (VB-Audio Virtual Cable)",
            ]),
            "CABLE Input (VB-Audio Virtual Cable)",
        )
        self.assertEqual(
            validate_speak_routing(
                "耳机式麦克风 (INZONE H9 II - Chat)",
                "CABLE Input (VB-Audio Virtual Cable)",
            )[0],
            "good",
        )
        self.assertEqual(
            validate_speak_routing(
                "CABLE Output (VB-Audio Virtual Cable)",
                "CABLE Input (VB-Audio Virtual Cable)",
            )[0],
            "error",
        )
        self.assertEqual(
            validate_speak_routing(
                "耳机式麦克风 (INZONE H9 II - Chat)",
                "CABLE In 16ch (VB-Audio Virtual Cable)",
            )[0],
            "warn",
        )
        self.assertEqual(
            validate_speak_routing(
                "耳机式麦克风 (INZONE H9 II - Chat)",
                "Digital Audio (S/PDIF) (High Definition Audio Device)",
            )[0],
            "warn",
        )

    def test_portaudio_manager_serializes_concurrent_streams_and_double_close(self) -> None:
        mgr = _PortAudioManager()
        terminated = []

        class FakeStream:
            def stop_stream(self) -> None:
                pass

            def close(self) -> None:
                pass

        class FakePa:
            def open(self, **_kwargs):
                return FakeStream()

            def terminate(self) -> None:
                terminated.append(1)

            def get_host_api_info_by_type(self, _t):
                return {"index": 0, "defaultOutputDevice": -1, "defaultInputDevice": -1}

            def get_loopback_device_info_generator(self):
                return iter([])

            def get_device_count(self) -> int:
                return 0

        fake_mod = MagicMock()
        fake_mod.PyAudio.side_effect = lambda: FakePa()
        fake_mod.paWASAPI = 13

        with patch("gamelingo.audio.pyaudio", fake_mod):
            errors: list[Exception] = []

            def worker() -> None:
                try:
                    for _ in range(10):
                        s = mgr.open_stream(output=True)
                        # Must not terminate while stream is open
                        mgr.enumerate_devices(force_reinit=True)
                        mgr.close_stream(s)
                        # Idempotent double-close must not underflow
                        mgr.close_stream(s)
                except Exception as exc:
                    errors.append(exc)

            threads = [threading.Thread(target=worker) for _ in range(6)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=5.0)

            self.assertEqual(errors, [])
            self.assertEqual(mgr.active_stream_count, 0)
            self.assertEqual(len(terminated), 0)
            mgr.enumerate_devices(force_reinit=True)
            self.assertEqual(len(terminated), 1)
            mgr.shutdown()
            self.assertEqual(len(terminated), 2)


class TestGcpClient(unittest.TestCase):
    def test_normalize_translate_lang(self) -> None:
        self.assertEqual(normalize_translate_lang("cmn-Hans-CN"), "zh-CN")
        self.assertEqual(normalize_translate_lang("en-US"), "en")
        self.assertEqual(normalize_translate_lang("ja-JP"), "ja")
        self.assertEqual(normalize_translate_lang("auto:asia"), "")
        self.assertEqual(normalize_translate_lang(""), "")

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

    def test_translate_omits_source_on_auto(self) -> None:
        client = GoogleCloudClient("dummy")
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "data": {"translations": [{"translatedText": "小心左边", "detectedSourceLanguage": "ja"}]}
        }
        with patch.object(client._session, "post", return_value=mock_resp) as mock_post:
            text, detected = client.translate_with_meta("左気をつけて", "auto:asia", "zh-CN")
            self.assertEqual(text, "小心左边")
            self.assertEqual(detected, "ja")
            sent_payload = mock_post.call_args.kwargs["json"]
            self.assertNotIn("source", sent_payload)

    def test_transcribe_auto_single_group_passes_3_alts(self) -> None:
        client = GoogleCloudClient("dummy")
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "results": [
                {
                    "languageCode": "ja-jp",
                    "alternatives": [{"transcript": "右に敵", "confidence": 0.92}],
                }
            ]
        }
        with patch.object(client._session, "post", return_value=mock_resp) as mock_post:
            res = client.transcribe_auto(
                b"\x01\x00" * 800,
                AUTO_DETECT_GROUPS["auto:asia"],
            )
            self.assertEqual(res.text, "右に敵")
            self.assertEqual(res.language_code, "ja-jp")
            cfg = mock_post.call_args.kwargs["json"]["config"]
            self.assertEqual(cfg["languageCode"], "en-US")
            self.assertEqual(cfg["alternativeLanguageCodes"], ["ja-JP", "ko-KR", "ru-RU"])

    def test_transcribe_auto_8_picks_higher_confidence_and_survives_partial_error(self) -> None:
        client = GoogleCloudClient("dummy")
        calls: list[str] = []

        def fake_transcribe(_pcm, language_code, alternative_language_codes=None, phrases=None, model="default", *, thread_safe=False):
            calls.append(language_code)
            if language_code == "en-US":
                return TranscriptionResult(text="ciao", language_code="en-US", confidence=0.41)
            return TranscriptionResult(text="Attenzione dietro!", language_code="it-IT", confidence=0.94)

        with patch.object(client, "transcribe_with_details", side_effect=fake_transcribe):
            res = client.transcribe_auto(b"\x01\x00" * 800, AUTO_DETECT_GROUPS["auto:8"])
            self.assertEqual(set(calls), {"en-US", "de-DE"})
            self.assertEqual(res.language_code, "it-IT")
            self.assertEqual(res.text, "Attenzione dietro!")

        def fake_partial_fail(_pcm, language_code, alternative_language_codes=None, phrases=None, model="default", *, thread_safe=False):
            if language_code == "en-US":
                raise GcpApiError("transient error")
            return TranscriptionResult(text="Achtung links", language_code="de-DE", confidence=0.88)

        with patch.object(client, "transcribe_with_details", side_effect=fake_partial_fail):
            res = client.transcribe_auto(b"\x01\x00" * 800, AUTO_DETECT_GROUPS["auto:8"])
            self.assertEqual(res.language_code, "de-DE")
            self.assertEqual(res.text, "Achtung links")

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


class TestGeminiLiveClient(unittest.TestCase):
    def test_incoming_setup_live_1_uses_audio_and_output_transcription(self) -> None:
        msg = build_incoming_setup("gemini-live-1", target_lang="zh-CN", phrases=["bounty", "extract"])
        setup = msg["setup"]
        self.assertEqual(setup["model"], "models/gemini-live-1")
        self.assertEqual(setup["generationConfig"]["responseModalities"], ["AUDIO"])
        self.assertIn("inputAudioTranscription", setup)
        self.assertIn("outputAudioTranscription", setup)
        sys_txt = setup["systemInstruction"]["parts"][0]["text"]
        self.assertIn("bounty", sys_txt)
        self.assertIn("ANY language", sys_txt)

    def test_incoming_setup_live_translate_uses_translation_config(self) -> None:
        msg = build_incoming_setup("gemini-4-live-translate", target_lang="zh-CN")
        setup = msg["setup"]
        self.assertEqual(setup["model"], "models/gemini-4-live-translate")
        self.assertEqual(setup["generationConfig"]["responseModalities"], ["AUDIO"])
        self.assertEqual(setup["generationConfig"]["translationConfig"]["targetLanguageCode"], "zh-CN")
        msg_rep = build_incoming_setup("gemini-4-live-translate", target_lang="zh-CN", voice_name="replicate")
        self.assertNotIn("speechConfig", msg_rep["setup"]["generationConfig"])
        msg_custom = build_outgoing_setup("gemini-4-live-translate", target_lang="en", voice_name="voice_abc123")
        self.assertNotIn("speechConfig", msg_custom["setup"]["generationConfig"])
        self.assertIn("Mandarin Chinese", msg_custom["setup"]["systemInstruction"]["parts"][0]["text"])

    def test_outgoing_setup_live_1_uses_audio_and_voice(self) -> None:
        msg = build_outgoing_setup("gemini-live-1", target_lang="en", voice_name="Fola")
        gen = msg["setup"]["generationConfig"]
        self.assertEqual(gen["responseModalities"], ["AUDIO"])
        self.assertEqual(gen["speechConfig"]["voiceConfig"]["prebuiltVoiceConfig"]["voiceName"], "Fola")

    def test_live_1_setups_use_short_server_silence(self) -> None:
        out = build_outgoing_setup("gemini-live-1", target_lang="en", voice_name="Achird")
        inc = build_incoming_setup("gemini-live-1", target_lang="zh-CN")
        for msg in (out, inc):
            aad = msg["setup"]["realtimeInputConfig"]["automaticActivityDetection"]
            self.assertEqual(aad["silenceDurationMs"], 400)
            self.assertNotIn("disabled", aad)
            self.assertEqual(msg["setup"]["generationConfig"]["temperature"], 0.2)
        off = build_outgoing_setup("gemini-live-1", target_lang="en", server_silence_ms=None)
        self.assertNotIn("realtimeInputConfig", off["setup"])
        lt_out = build_outgoing_setup("gemini-4-live-translate", target_lang="en")
        lt_in = build_incoming_setup("gemini-4-live-translate", target_lang="zh-CN")
        self.assertNotIn("realtimeInputConfig", lt_out["setup"])
        self.assertNotIn("realtimeInputConfig", lt_in["setup"])
        phrases = AppConfig(custom_phrases=["车库点位"]).effective_phrases()
        self.assertIn("low HP/残血", phrases)
        self.assertIn("突っ込む", phrases)
        out_full = build_outgoing_setup("gemini-live-1", target_lang="en", voice_name="Achird", phrases=phrases)
        inc_full = build_incoming_setup("gemini-live-1", target_lang="zh-CN", phrases=phrases)
        for msg in (out_full, inc_full):
            sys_txt = msg["setup"]["systemInstruction"]["parts"][0]["text"]
            for term in ("车库点位", "defib/电击器", "bounty/赏金", "Operator/冥驹", "スパイク"):
                self.assertIn(term, sys_txt)

    def test_warm_standby_reconnects_quietly_without_waiting_for_speech(self) -> None:
        calls: list[bool] = []

        class _FakeSession(PersistentLiveListenSession):
            async def _run_one_connection(self, pending_events, quiet=False):  # type: ignore[override]
                calls.append(quiet)
                return "standby" if len(calls) == 1 else "stop"

        statuses: list[str] = []
        s = _FakeSession(api_key="k", on_status=statuses.append)

        async def _run() -> None:
            s._in_queue = asyncio.Queue()
            await asyncio.wait_for(s._supervisor(), timeout=2.0)

        asyncio.run(_run())
        self.assertEqual(calls, [False, True])
        self.assertFalse(any("待机" in t for t in statuses))

    def test_streaming_partials_grow_then_clear_before_final(self) -> None:
        import json as _json

        def sc(**kw):
            return _json.dumps({"serverContent": kw})

        script = [
            sc(inputTranscription={"text": "Enemy "}),
            sc(inputTranscription={"text": "on the left"}),
            sc(outputTranscription={"text": "敌人"}),
            sc(outputTranscription={"text": "在左边"}),
            sc(turnComplete=True),
        ]

        class _FakeWs:
            async def send(self, _msg):
                return None

            async def recv(self):
                return _json.dumps({"setupComplete": {}})

            async def close(self):
                return None

            def __aiter__(self):
                async def gen():
                    for m in script:
                        yield m
                return gen()

        class _FakeConnect:
            def __init__(self, *a, **kw):
                pass

            async def __aenter__(self):
                return _FakeWs()

            async def __aexit__(self, *exc):
                return False

        events: list[tuple] = []
        s = PersistentLiveListenSession(
            api_key="k",
            direction="incoming",
            on_partial=lambda o, t: events.append(("partial", o, t)),
            on_turn_complete=lambda o, t, lg: events.append(("final", o, t)),
        )

        async def _run() -> None:
            s._in_queue = asyncio.Queue()
            with patch("gamelingo.gemini_live_client.websockets.connect", _FakeConnect):
                await asyncio.wait_for(s._run_one_connection([], quiet=True), timeout=3.0)

        asyncio.run(_run())
        self.assertEqual(
            events,
            [
                ("partial", "Enemy", ""),
                ("partial", "Enemy on the left", ""),
                ("partial", "Enemy on the left", "敌人"),
                ("partial", "Enemy on the left", "敌人在左边"),
                ("partial", "", ""),
                ("final", "Enemy on the left", "敌人在左边"),
            ],
        )

    def test_parse_server_content_drops_tiny_zero_pcm(self) -> None:
        zero_b64 = base64.b64encode(b"\x00\x00\x00\x00").decode("ascii")
        pcm_raw = b"\x10\x20\x30\x40\x50\x60"
        pcm_b64 = base64.b64encode(pcm_raw).decode("ascii")
        msg = {
            "serverContent": {
                "inputTranscription": {"text": "敌人来了", "languageCode": "zh"},
                "outputTranscription": {"text": "Enemy incoming"},
                "modelTurn": {
                    "parts": [
                        {"inlineData": {"data": zero_b64}},
                        {"inlineData": {"data": pcm_b64}},
                    ]
                },
                "turnComplete": True,
            }
        }
        in_t, out_t, audio, lang, done = parse_server_content(msg, want_audio=True)
        self.assertEqual(in_t, "敌人来了")
        self.assertEqual(out_t, "Enemy incoming")
        self.assertEqual(audio, pcm_raw)
        self.assertEqual(lang, "zh")
        self.assertTrue(done)


    def test_friendly_error_explains_spend_cap_and_permission_denied(self) -> None:
        secret = "FAKE_GEMINI_KEY_ABC"
        c = GeminiLiveClient(secret)
        msg_perm = c._friendly_error(RuntimeError(f"received 1008 Permission denied for {secret}"))
        self.assertNotIn(secret, msg_perm)
        self.assertIn("Gemini API", msg_perm)
        self.assertIn("[REDACTED]", msg_perm)
        msg_cap = c._friendly_error(RuntimeError(f"received 1008 Spend cap breached for {secret}"))
        self.assertNotIn(secret, msg_cap)
        self.assertIn("Spend cap", msg_cap)
        self.assertNotIn("没有调用 Gemini API 的权限", msg_cap)


class TestOverlayStreaming(unittest.TestCase):
    def test_live_line_updates_in_place_and_final_replaces_it(self) -> None:
        import tkinter as tk

        from gamelingo.overlay import SubtitleOverlay

        try:
            root = tk.Tk()
        except tk.TclError as exc:  # no display
            self.skipTest(str(exc))
        root.withdraw()
        try:
            ov = SubtitleOverlay(root, show_original=True)
            ov.set_live_entry("in", "Enemy on", "")
            lbl = ov._live_main_lbl
            self.assertIsNotNone(lbl)
            self.assertEqual(lbl.cget("text"), "[听] …")
            ov.set_live_entry("in", "Enemy on the left", "敌人在")
            self.assertIs(ov._live_main_lbl, lbl)  # fast path: same widget, new text
            self.assertEqual(lbl.cget("text"), "[听] 敌人在 …")
            self.assertEqual(ov._live_orig_lbl.cget("text"), "    Enemy on the left")
            ov.push_entry("in", "Enemy on the left", "敌人在左边", "EN")
            self.assertIsNone(ov._live)
            self.assertIsNone(ov._live_main_lbl)
            self.assertEqual(len(ov._entries), 1)
            ov.set_live_entry("in", "Push", "")
            ov.set_live_entry("in", "", "")
            self.assertIsNone(ov._live)
            ov.destroy()
        finally:
            root.destroy()


class TestSpeakSourceAutoDetect(unittest.TestCase):
    def test_guess_lang_from_text(self) -> None:
        self.assertEqual(guess_lang_from_text("左边有两个人，帮我看一下。"), "zh")
        self.assertEqual(guess_lang_from_text("ちょっと待って、弾が切れた。"), "ja")  # kana wins over kanji
        self.assertEqual(guess_lang_from_text("右の建物に敵がいるよ"), "ja")
        self.assertEqual(guess_lang_from_text("Can you hear me?"), "en")
        self.assertEqual(guess_lang_from_text("？！..."), "")

    def test_outgoing_auto_mode_relays_japanese_and_english(self) -> None:
        msg = build_outgoing_setup("gemini-live-1", target_lang="en", voice_name="Achird")
        text = msg["setup"]["systemInstruction"]["parts"][0]["text"]
        self.assertIn("Mandarin Chinese, Japanese, or English", text)
        self.assertIn("translate it accurately into natural, casual, human-sounding spoken English", text)
        self.assertIn("Japanese: do NOT translate", text)
        self.assertIn("English: do NOT translate", text)
        self.assertIn("never answer it", text)
        msg_ja = build_outgoing_setup("gemini-live-1", target_lang="ja", voice_name="Achird")
        self.assertIn("spoken Japanese", msg_ja["setup"]["systemInstruction"]["parts"][0]["text"])

    def test_outgoing_zh_only_mode_keeps_mandarin_lock(self) -> None:
        msg = build_outgoing_setup("gemini-live-1", target_lang="en", voice_name="Achird", source_mode="zh_only")
        text = msg["setup"]["systemInstruction"]["parts"][0]["text"]
        self.assertIn("Always treat the player's input speech as Mandarin Chinese", text)
        self.assertNotIn("Japanese: do NOT translate", text)
        lt_auto = build_outgoing_setup("gemini-4-live-translate", target_lang="en", voice_name="replicate")
        self.assertTrue(lt_auto["setup"]["generationConfig"]["translationConfig"]["echoTargetLanguage"])
        lt_zh = build_outgoing_setup("gemini-4-live-translate", target_lang="en", voice_name="replicate", source_mode="zh_only")
        self.assertFalse(lt_zh["setup"]["generationConfig"]["translationConfig"]["echoTargetLanguage"])
        self.assertEqual(AppConfig().speak_source_mode, "auto_zh_ja_en")


class TestUiScale(unittest.TestCase):
    def test_scale_from_dpi_and_px(self) -> None:
        self.assertEqual(scale_from_dpi(96), 1.0)
        self.assertEqual(scale_from_dpi(144), 1.5)
        self.assertEqual(scale_from_dpi(192), 2.0)
        self.assertEqual(scale_from_dpi(72), 1.0)  # never shrink below 100%
        self.assertEqual(scale_from_dpi(960), 3.0)  # clamp absurd values
        self.assertEqual(scale_from_dpi("bad"), 1.0)
        self.assertEqual(px(2.0, 14), 28)
        self.assertEqual(px(1.5, 11), 16)

    def test_short_device_name(self) -> None:
        self.assertEqual(short_device_name("扬声器 (INZONE H9 II - Game) [Loopback]"), "INZONE H9 II - Game")
        self.assertEqual(short_device_name("CABLE Input (VB-Audio Virtual Cable)"), "VB-Audio Virtual Cable")
        self.assertEqual(short_device_name("Speakers"), "Speakers")
        self.assertEqual(short_device_name(""), "未选择")


class TestHotkey(unittest.TestCase):
    def test_resolve_vk_code(self) -> None:
        self.assertEqual(PTT_KEYS, ["T", "Y", "MOUSE4", "MOUSE5"])
        self.assertEqual([c for _, c in SPEAK_MODES], ["toggle", "hold", "open_mic"])
        self.assertEqual([c for _, c in HOTKEY_SCOPES], ["speak_only", "all_voice"])
        self.assertEqual(resolve_vk_code("t"), 0x54)
        self.assertEqual(resolve_vk_code("y"), 0x59)
        self.assertEqual(resolve_vk_code("MOUSE4"), 0x05)
        self.assertEqual(resolve_vk_code("MOUSE5"), 0x06)
        self.assertEqual(resolve_vk_code("VK_0x06"), 0x06)
        self.assertEqual(resolve_vk_code("F8"), 0x77)
        self.assertEqual(resolve_vk_code("UNKNOWN"), 0x54)
        self.assertEqual(format_vk_name(0x54), "T")
        self.assertEqual(format_vk_name(0x59), "Y")
        self.assertEqual(format_vk_name(0x05), "MOUSE4")
        self.assertEqual(format_vk_name(0x06), "MOUSE5")
        self.assertEqual(format_vk_name(0xA4), "VK_0xA4")


class TestSileroNeuralVad(unittest.TestCase):
    def _make_gunshot_burst(self, duration_s: float = 0.6, rate: int = 16000) -> bytes:
        rng = np.random.default_rng(42)
        n = int(rate * duration_s)
        sig = np.zeros(n, dtype=np.float32)
        for onset_s in (0.05, 0.22, 0.40):
            idx = int(onset_s * rate)
            length = min(int(0.08 * rate), n - idx)
            env = np.exp(-np.linspace(0.0, 9.0, length, dtype=np.float32))
            sig[idx : idx + length] += rng.normal(0.0, 0.65, length).astype(np.float32) * env
        return (np.clip(sig, -1.0, 1.0) * 32767.0).astype(np.int16).tobytes()

    def _make_footsteps(self, duration_s: float = 0.8, rate: int = 16000) -> bytes:
        n = int(rate * duration_s)
        t = np.arange(n, dtype=np.float32) / rate
        sig = np.zeros(n, dtype=np.float32)
        for onset_s in (0.08, 0.35, 0.62):
            idx = int(onset_s * rate)
            length = min(int(0.09 * rate), n - idx)
            lt = t[:length]
            env = np.exp(-lt * 45.0)
            sig[idx : idx + length] += (np.sin(2 * np.pi * 85.0 * lt) * 0.55) * env
        return (np.clip(sig, -1.0, 1.0) * 32767.0).astype(np.int16).tobytes()

    def _make_keyboard_clicks(self, duration_s: float = 0.6, rate: int = 16000) -> bytes:
        rng = np.random.default_rng(7)
        n = int(rate * duration_s)
        sig = np.zeros(n, dtype=np.float32)
        for onset_s in (0.04, 0.14, 0.25, 0.36, 0.48):
            idx = int(onset_s * rate)
            length = min(int(0.008 * rate), n - idx)
            env = np.exp(-np.linspace(0.0, 10.0, length, dtype=np.float32))
            sig[idx : idx + length] += rng.normal(0.0, 0.45, length).astype(np.float32) * env
        return (np.clip(sig, -1.0, 1.0) * 32767.0).astype(np.int16).tobytes()

    def test_neural_segmenter_hysteresis_with_mock_detector(self) -> None:
        probs = iter([0.05, 0.60, 0.72, 0.38, 0.10, 0.10, 0.10])

        class FakeDetector:
            def __init__(self) -> None:
                self.resets = 0

            def speech_probability(self, _pcm: bytes) -> float:
                return next(probs, 0.0)

            def reset(self) -> None:
                self.resets += 1

        det = FakeDetector()
        seg = StreamingVadSegmenter(
            frame_ms=50,
            pre_roll_ms=100,
            silence_ms=150,
            min_onset_frames=2,
            neural_detector=det,
            use_neural_vad=True,
            speech_prob_threshold=0.50,
        )
        loud = _make_sine_pcm16(300.0, 0.05, rate=16000, amp=0.25)

        self.assertTrue(seg.neural_active)
        self.assertEqual(seg.feed(loud), [])  # 0.05 -> noise rejected despite high RMS
        self.assertEqual(seg.feed(loud), [])  # 0.60 -> onset 1/2
        ev = seg.feed(loud)                   # 0.72 -> onset 2/2 -> burst
        self.assertEqual([k for k, _ in ev], ["chunk"])
        # 0.38 >= 0.50 * 0.72 (0.36) -> kept alive mid-sentence by hysteresis
        ev_mid = seg.feed(loud)
        self.assertEqual([k for k, _ in ev_mid], ["chunk"])
        self.assertEqual([k for k, _ in seg.feed(loud)], ["chunk"])
        self.assertEqual([k for k, _ in seg.feed(loud)], ["chunk"])
        self.assertEqual([k for k, _ in seg.feed(loud)], ["chunk", "end"])
        seg.reset()
        self.assertGreaterEqual(det.resets, 1)

    @unittest.skipUnless(is_neural_vad_available(), "onnxruntime or silero_vad.onnx not installed")
    def test_silero_onnx_rejects_gunshots_footsteps_and_keyboard_clicks(self) -> None:
        self.assertIsNotNone(resolve_silero_model_path())
        det_a = SileroVadDetector()
        det_b = SileroVadDetector()

        for label, pcm in [
            ("silence", bytes(1600 * 10)),
            ("gunshots", self._make_gunshot_burst()),
            ("footsteps", self._make_footsteps()),
            ("keyboard", self._make_keyboard_clicks()),
        ]:
            det_a.reset()
            seg = StreamingVadSegmenter(
                frame_ms=50,
                pre_roll_ms=300,
                silence_ms=400,
                min_onset_frames=2,
                neural_detector=det_a,
                use_neural_vad=True,
                speech_prob_threshold=0.48,
            )
            triggered = False
            max_p = 0.0
            for i in range(0, len(pcm), 1600):
                chunk = pcm[i : i + 1600]
                if len(chunk) < 1600:
                    continue
                evs = seg.feed(chunk)
                max_p = max(max_p, seg.meter_level)
                if evs:
                    triggered = True
            self.assertFalse(triggered, f"{label} unexpectedly triggered neural VAD (max_p={max_p:.3f})")

        # Ensure second independent detector works cleanly without state clash
        p_sil = det_b.speech_probability(bytes(1600))
        self.assertGreaterEqual(p_sil, 0.0)
        self.assertLessEqual(p_sil, 0.25)


class TestVoicesAndVoiceDesign(unittest.TestCase):
    def test_custom_voice_detection_and_engine_routing(self) -> None:
        self.assertTrue(is_custom_voice_id("voice_abc123"))
        self.assertTrue(is_custom_voice_id("voicekey_xyz"))
        self.assertFalse(is_custom_voice_id("Achernar"))
        self.assertFalse(is_custom_voice_id("replicate"))

        # Custom voice always routes to 3.8 TTS even in "auto" mode
        self.assertTrue(should_use_expressive_tts("voice_abc123", "auto"))
        # Prebuilt voice uses Live direct in "auto", or 3.8 TTS when forced
        self.assertFalse(should_use_expressive_tts("Achernar", "auto"))
        self.assertTrue(should_use_expressive_tts("Achernar", "tts_38_lite"))
        self.assertFalse(should_use_expressive_tts("replicate", "tts_38_lite"))
        self.assertEqual(resolve_tts_model("auto"), "gemini-3.8-flash-lite-tts")
        self.assertEqual(resolve_tts_model("tts_38_flash"), "gemini-3.8-flash-tts")
        self.assertGreaterEqual(len(VOICE_DESIGN_PRESETS), 4)
        self.assertIn("白羽", VOICE_DESIGN_PRESETS[0]["label"])

    def test_live_outgoing_setup_sanitizes_custom_voice_id(self) -> None:
        msg = build_outgoing_setup("gemini-live-1", target_lang="en", voice_name="voice_shiroha123")
        v = msg["setup"]["generationConfig"]["speechConfig"]["voiceConfig"]["prebuiltVoiceConfig"]["voiceName"]
        self.assertEqual(v, "Achernar")
        sys_txt = msg["setup"]["systemInstruction"]["parts"][0]["text"]
        self.assertIn("casual", sys_txt)

    def test_tts_payload_and_sse_audio_delta_parsing(self) -> None:
        payload = build_tts_interaction_payload(
            "Watch your left!",
            "voice_shiroha01",
            model="gemini-3.8-flash-lite-tts",
            style="soft-spoken and calm",
            stream=True,
        )
        self.assertEqual(payload["model"], "gemini-3.8-flash-lite-tts")
        self.assertFalse(payload["store"])
        self.assertEqual(payload["generation_config"]["speech_config"], [{"voice": "voice_shiroha01"}])
        self.assertEqual(payload["response_format"]["mime_type"], "audio/l16")
        self.assertEqual(
            payload["input"][0]["content"][0]["annotations"][0]["style"],
            "soft-spoken and calm",
        )

        pcm = b"\x01\x02\x03\x04\x05\x06"
        line = 'data: {"event_type":"step.delta","delta":{"type":"audio","data":"' + base64.b64encode(pcm).decode("ascii") + '"}}'
        self.assertEqual(parse_sse_audio_delta(line), pcm)
        zero_line = 'data: {"event_type":"step.delta","delta":{"type":"audio","data":"' + base64.b64encode(b"\x00\x00\x00\x00").decode("ascii") + '"}}'
        self.assertEqual(parse_sse_audio_delta(zero_line), b"")
        self.assertEqual(parse_sse_audio_delta("data: [DONE]"), b"")

    def test_voices_client_header_auth_and_redaction(self) -> None:
        secret = "FAKE_VOICE_KEY_999"
        client = GeminiVoicesClient(secret)
        mock_resp = MagicMock()
        mock_resp.status_code = 403
        mock_resp.json.return_value = {"error": {"message": f"Denied for {secret}"}}
        with patch.object(client._session, "get", return_value=mock_resp) as mock_get:
            with self.assertRaises(GcpApiError) as ctx:
                client.list_voices()
            self.assertNotIn(secret, str(ctx.exception))
            self.assertIn("[REDACTED]", str(ctx.exception))
            self.assertEqual(mock_get.call_args.kwargs["headers"]["x-goog-api-key"], secret)

        mock_post_resp = MagicMock()
        mock_post_resp.status_code = 200
        mock_post_resp.json.return_value = {
            "id": "voice_test_shiroha",
            "displayName": "Shiroha Style",
            "type": "prompted",
            "languageCode": "en-US",
        }
        with patch.object(client._session, "post", return_value=mock_post_resp) as mock_post:
            vp = client.create_designed_voice(display_name="Shiroha Style", prompt="Soft cool young female voice.")
            self.assertEqual(vp.voice_id, "voice_test_shiroha")
            sent_voice = mock_post.call_args.kwargs["json"]["voice"]
            self.assertNotIn("model", sent_voice)


if __name__ == "__main__":
    unittest.main()
