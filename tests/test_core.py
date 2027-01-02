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


class _FakeTkVar:
    """Minimal pure-Python stand-in for tk.Variable used in headless app unit tests."""

    def __init__(self, value=None, *, raise_exc: Exception | None = None) -> None:
        self._value = value
        self._raise_exc = raise_exc

    def get(self):
        if self._raise_exc is not None:
            raise self._raise_exc
        return self._value

    def set(self, value) -> None:
        self._value = value


class _TrackingMeter:
    """Minimal Progressbar stand-in recording every value assignment."""

    def __init__(self) -> None:
        self.writes: list[object] = []
        self._data: dict[str, object] = {"value": 0}

    def __setitem__(self, key: str, value: object) -> None:
        self._data[key] = value
        if key == "value":
            self.writes.append(value)

    def __getitem__(self, key: str):
        return self._data[key]


class _FastWaitEvent(threading.Event):
    """Event subclass capping wait() timeout so retry-loop tests finish in milliseconds."""

    def __init__(self, max_wait_s: float = 0.01) -> None:
        super().__init__()
        self._max_wait_s = max_wait_s

    def wait(self, timeout: float | None = None) -> bool:
        if timeout is None:
            return super().wait()
        return super().wait(min(timeout, self._max_wait_s))


def _make_lightweight_app(cfg: AppConfig | None = None):
    """Construct a headless GameLingoApp instance with lightweight fake widgets/clients."""
    import queue as _queue

    from gamelingo.app import GameLingoApp, _code_to_label
    from gamelingo.audio import AudioDevice, AudioDeviceList
    from gamelingo.config import (
        GAME_TERM_PACK_META,
        GEMINI_LIVE_VOICES,
        HOTKEY_SCOPES,
        SPEAK_MODES,
        SPEAK_SOURCE_MODES,
        TARGET_LANGUAGES,
    )

    app = GameLingoApp.__new__(GameLingoApp)
    app.cfg = cfg or AppConfig(
        gemini_api_key="FAKE_GEMINI_TEST_KEY",
        ptt_mode="toggle",
        ptt_key="T",
        mic_device_name="Headset Mic",
        tts_output_device_name="CABLE Input (VB-Audio Virtual Cable)",
        loopback_device_name="Speakers (Game) [Loopback]",
        listen_output_device_name="Headset (Chat)",
    )
    app._voice_options = list(GEMINI_LIVE_VOICES)
    app.gemini_client = MagicMock()
    app.voices_client = MagicMock()
    app._voice_studio = None
    app._speak_tts_queue = _queue.Queue()
    app.outgoing_player = MagicMock()
    app.listen_play_gate = EchoGate(tail_s=0.05)
    app.listen_player = MagicMock()
    app.speak_player = MagicMock()
    app.devices = AudioDeviceList(
        loopbacks=[AudioDevice(0, "Speakers (Game) [Loopback]", 2, 0, 48000, True)],
        mics=[AudioDevice(1, "Headset Mic", 1, 0, 48000, False)],
        outputs=[
            AudioDevice(2, "CABLE Input (VB-Audio Virtual Cable)", 0, 2, 48000, False),
            AudioDevice(3, "Headset (Chat)", 0, 2, 48000, False),
        ],
    )
    app._ui_queue = _queue.Queue()
    app._listener = None
    app._live_listen_session = None
    app._mic_listener = None
    app._live_speak_session = None
    app._listening = False
    app._speaking_armed = False
    app._speaking_active = False
    app._detecting_key = False
    app._key_detect_stop = threading.Event()
    app._shutting_down = False
    app._last_listen_pct = -1
    app._last_mic_pct = -1
    app._testing_api = False
    app._testing_listen_voice = False
    app._testing_tts = False
    app._neural_vad_ready = False
    app._listen_segmenter = StreamingVadSegmenter()
    app._mic_segmenter = StreamingVadSegmenter()
    app._ptt_streamer = MagicMock()
    app._ptt_streamer.is_recording = False
    app._hotkey_watcher = MagicMock()

    app.var_gemini_key = _FakeTkVar(app.cfg.gemini_api_key)
    app.var_voice = _FakeTkVar(_code_to_label(app._voice_options, app.cfg.gemini_voice_name))
    app.var_glossary_packs = {
        code: _FakeTkVar(code in app.cfg.glossary_packs) for code, _lbl in GAME_TERM_PACK_META
    }
    app.var_custom_phrases = _FakeTkVar(format_custom_phrases(app.cfg.custom_phrases))
    app.var_listen_tgt = _FakeTkVar(_code_to_label(TARGET_LANGUAGES, app.cfg.listen_target_lang))
    app.var_loopback = _FakeTkVar(app.cfg.loopback_device_name)
    app.var_listen_speak = _FakeTkVar(app.cfg.listen_speak_enabled)
    app.var_listen_out = _FakeTkVar(app.cfg.listen_output_device_name)
    app.var_listen_vol = _FakeTkVar(app.cfg.listen_volume)
    app.var_neural_vad = _FakeTkVar(False)
    app.var_listen_prob = _FakeTkVar(app.cfg.listen_speech_prob)
    app.var_vad = _FakeTkVar(app.cfg.vad_threshold)
    app.var_silence_ms = _FakeTkVar(app.cfg.silence_ms)
    app.var_mic = _FakeTkVar(app.cfg.mic_device_name)
    app.var_output = _FakeTkVar(app.cfg.tts_output_device_name)
    app.var_speak_mode = _FakeTkVar(_code_to_label(SPEAK_MODES, app.cfg.ptt_mode))
    app.var_hotkey_scope = _FakeTkVar(_code_to_label(HOTKEY_SCOPES, app.cfg.hotkey_scope))
    app.var_ptt_key = _FakeTkVar(app.cfg.ptt_key)
    app.var_hotkey_beep = _FakeTkVar(app.cfg.hotkey_beep)
    app.var_mic_prob = _FakeTkVar(app.cfg.mic_speech_prob)
    app.var_mic_vad = _FakeTkVar(app.cfg.mic_vad_threshold)
    app.var_duck_mic = _FakeTkVar(app.cfg.speak_duck_during_listen)
    app.var_speak_source = _FakeTkVar(_code_to_label(SPEAK_SOURCE_MODES, app.cfg.speak_source_mode))
    app.var_speak_tgt = _FakeTkVar(_code_to_label(TARGET_LANGUAGES, app.cfg.speak_target_lang))
    app.var_overlay_on = _FakeTkVar(app.cfg.overlay_enabled)
    app.var_overlay_lock = _FakeTkVar(app.cfg.overlay_click_through)
    app.var_overlay_orig = _FakeTkVar(app.cfg.overlay_show_original)
    app.var_overlay_font = _FakeTkVar(app.cfg.overlay_font_size)

    app.root = MagicMock()
    app.overlay = MagicMock()
    app.lbl_isolation = MagicMock()
    app.lbl_state = MagicMock()
    app.btn_master = MagicMock()
    app.btn_listen = MagicMock()
    app.btn_speak = MagicMock()
    app.pb_listen = _TrackingMeter()
    app.pb_listen_cfg = _TrackingMeter()
    app.pb_mic = _TrackingMeter()
    app.pb_mic_cfg = _TrackingMeter()
    app.txt_log = MagicMock()
    app.txt_log.index.return_value = "2.0"
    app.lbl_last_log = MagicMock()
    return app


class TestAppStabilityV017(unittest.TestCase):
    def test_apply_glossary_live_preserves_muted_toggle_state(self) -> None:
        app = _make_lightweight_app()
        old_session = MagicMock()
        app._live_speak_session = old_session
        app._speaking_armed = True
        app._speaking_active = False
        app._mic_listener = None

        created_sessions: list[MagicMock] = []

        def _make_fake_session(**kwargs):
            s = MagicMock()
            s.init_kwargs = kwargs
            created_sessions.append(s)
            return s

        with (
            patch("gamelingo.app.save_config") as mock_save,
            patch("gamelingo.app.PersistentLiveSession", side_effect=_make_fake_session),
        ):
            app._apply_glossary_live()

        mock_save.assert_called_once()
        old_session.stop.assert_called_once()
        self.assertEqual(len(created_sessions), 1)
        created_sessions[0].start.assert_called_once()
        self.assertIs(app._live_speak_session, created_sessions[0])
        self.assertIsNone(app._mic_listener)
        self.assertTrue(app._speaking_armed)
        self.assertFalse(app._speaking_active)
        app._hotkey_watcher.sync_active.assert_called_with(False)

    def test_safe_int_and_float_handle_invalid_spinbox(self) -> None:
        import tkinter as tk

        from gamelingo.app import _safe_float, _safe_int

        # Empty string, non-numeric, None, TclError, NaN, Inf -> fallback to default
        for bad in (
            _FakeTkVar(""),
            _FakeTkVar("abc"),
            _FakeTkVar(None),
            _FakeTkVar(raise_exc=tk.TclError('expected integer but got ""')),
            _FakeTkVar(float("nan")),
            _FakeTkVar(float("inf")),
            _FakeTkVar(float("-inf")),
        ):
            self.assertEqual(_safe_int(bad, 600, 250, 2000), 600)
            self.assertAlmostEqual(_safe_float(bad, 0.5, 0.1, 0.95), 0.5)

        # Out-of-range values clamp cleanly; valid values convert/round properly
        self.assertEqual(_safe_int(_FakeTkVar(-100), 600, 250, 2000), 250)
        self.assertEqual(_safe_int(_FakeTkVar(9999), 600, 250, 2000), 2000)
        self.assertEqual(_safe_int(_FakeTkVar("749.6"), 600, 250, 2000), 750)
        self.assertAlmostEqual(_safe_float(_FakeTkVar(-5.0), 0.5, 0.1, 0.95), 0.1)
        self.assertAlmostEqual(_safe_float(_FakeTkVar(3.5), 0.5, 0.1, 0.95), 0.95)
        self.assertAlmostEqual(_safe_float(_FakeTkVar("0.62"), 0.5, 0.1, 0.95), 0.62)

    def test_poll_ui_queue_coalesces_levels_caps_batch_and_isolates_subtitle_directions(self) -> None:
        from gamelingo.app import _UI_QUEUE_MAX_BATCH

        app = _make_lightweight_app()
        # Inject alternating incoming live subtitle + outgoing final subtitle, multiple levels, and >64 events
        app._ui_queue.put(("subtitle_live", ("in", "Enemy pushing B", "敌人正在压B", "")))
        app._ui_queue.put(("subtitle", ("out", "我来封烟", "I'll smoke it", "")))
        app._ui_queue.put(("listen_level", 0.12))
        app._ui_queue.put(("listen_level", 0.45))
        app._ui_queue.put(("listen_level", 0.87))
        app._ui_queue.put(("mic_level", 0.10))
        app._ui_queue.put(("mic_level", 0.64))
        for i in range(_UI_QUEUE_MAX_BATCH + 10):
            app._ui_queue.put(("listen_level", 0.50 if i < _UI_QUEUE_MAX_BATCH else 0.91))

        total_before = app._ui_queue.qsize()
        app._poll_ui_queue()

        # Batch capped at 64, remaining items stay queued and reschedule at 5 ms
        self.assertEqual(app._ui_queue.qsize(), total_before - _UI_QUEUE_MAX_BATCH)
        app.root.after.assert_called_once_with(5, app._poll_ui_queue)

        # Levels coalesced into a single widget write per meter in this batch
        self.assertEqual(app.pb_listen.writes, [50])
        self.assertEqual(app.pb_listen_cfg.writes, [50])
        self.assertEqual(app.pb_mic.writes, [64])
        self.assertEqual(app.pb_mic_cfg.writes, [64])

        # Outgoing final subtitle did NOT wipe out the queued incoming streaming subtitle
        app.overlay.push_entry.assert_called_once_with("out", "我来封烟", "I'll smoke it", "")
        app.overlay.set_live_entry.assert_called_once_with("in", "Enemy pushing B", "敌人正在压B", "")

        # Second batch drains the remainder, coalesces to 91, and tests same-direction clearing
        app.root.after.reset_mock()
        app.overlay.push_entry.reset_mock()
        app.overlay.set_live_entry.reset_mock()
        app._ui_queue.put(("subtitle_live", ("in", "Watch mid", "看中路", "")))
        app._ui_queue.put(("subtitle", ("in", "Watch mid", "看中路", "EN")))
        app._poll_ui_queue()

        self.assertTrue(app._ui_queue.empty())
        app.root.after.assert_called_once_with(25, app._poll_ui_queue)
        self.assertEqual(app.pb_listen.writes, [50, 91])
        app.overlay.push_entry.assert_called_once_with("in", "Watch mid", "看中路", "EN")
        app.overlay.set_live_entry.assert_not_called()

    def test_log_trims_to_max_lines(self) -> None:
        import tkinter as tk

        from gamelingo.app import MAX_LOG_LINES

        try:
            root = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(str(exc))
        root.withdraw()
        try:
            app = _make_lightweight_app()
            app.txt_log = tk.Text(root)
            app.txt_log.configure(state="disabled")
            app.lbl_last_log = MagicMock()

            total_written = MAX_LOG_LINES + 45
            for i in range(total_written):
                app._log(f"entry-{i}")

            content = app.txt_log.get("1.0", "end-1c")
            lines = content.splitlines()
            self.assertEqual(len(lines), MAX_LOG_LINES)
            self.assertIn(f"entry-{total_written - MAX_LOG_LINES}", lines[0])
            self.assertIn(f"entry-{total_written - 1}", lines[-1])
            self.assertEqual(str(app.txt_log.cget("state")), "disabled")
        finally:
            root.destroy()

    def test_on_close_destroys_windows_even_when_save_config_fails(self) -> None:
        app = _make_lightweight_app()
        listener = MagicMock()
        live_listen = MagicMock()
        mic_listener = MagicMock()
        live_speak = MagicMock()
        voice_studio = MagicMock()

        app._listener = listener
        app._live_listen_session = live_listen
        app._mic_listener = mic_listener
        app._live_speak_session = live_speak
        app._voice_studio = voice_studio
        app._listening = True
        app._speaking_armed = True
        app._speaking_active = True
        app._speak_tts_queue.put(("hello", "Achernar", "gemini-3.8-flash-lite-tts", ""))

        with (
            patch("gamelingo.app.save_config", side_effect=PermissionError("read-only disk")),
            patch("gamelingo.app.shutdown_audio_engine") as mock_shutdown_audio,
        ):
            app._on_close()
            # Idempotent second call must be a no-op
            app._on_close()

        self.assertTrue(app._shutting_down)
        self.assertTrue(app._key_detect_stop.is_set())
        voice_studio.close.assert_called_once()
        app.voices_client.close.assert_called_once()
        for comp in (
            app._hotkey_watcher,
            app._ptt_streamer,
            listener,
            live_listen,
            mic_listener,
            live_speak,
            app.listen_player,
            app.speak_player,
        ):
            comp.request_stop.assert_called_once()
        app._hotkey_watcher.stop.assert_called_once()
        listener.stop.assert_called_once()
        live_listen.stop.assert_called_once()
        mic_listener.stop.assert_called_once()
        live_speak.stop.assert_called_once()
        app.listen_player.stop.assert_called_once()
        app.speak_player.stop.assert_called_once()
        mock_shutdown_audio.assert_called_once_with(force=True)
        app.overlay.destroy.assert_called_once()
        app.root.destroy.assert_called_once()
        # The None shutdown sentinel put for _speak_tts_thread must not be eaten by _stop_speak()
        self.assertIsNone(app._speak_tts_queue.get_nowait())

    def test_custom_ptt_key_preserved_across_restart(self) -> None:
        import tkinter as tk

        from gamelingo.app import GameLingoApp
        from gamelingo.audio import AudioDeviceList

        orig_tk = tk.Tk

        def _hidden_tk(*args, **kwargs):
            r = orig_tk(*args, **kwargs)
            r.withdraw()
            return r

        app = None
        with (
            patch("gamelingo.app.load_config", return_value=AppConfig(ptt_key="F8", overlay_enabled=False)),
            patch("gamelingo.app.last_config_load_warning", return_value=""),
            patch("gamelingo.app.list_audio_devices", return_value=AudioDeviceList([], [], [])),
            patch("gamelingo.app.try_create_silero_detector", return_value=None),
            patch("gamelingo.app.StreamingAudioPlayer", side_effect=lambda **_kw: MagicMock()),
            patch("gamelingo.app.GlobalHotkeyWatcher", side_effect=lambda **_kw: MagicMock()),
            patch("gamelingo.app.save_config"),
            patch("gamelingo.app.shutdown_audio_engine"),
            patch("gamelingo.app.tk.Tk", side_effect=_hidden_tk),
        ):
            try:
                app = GameLingoApp()
            except tk.TclError as exc:
                self.skipTest(str(exc))
            try:
                self.assertEqual(app.var_ptt_key.get(), "F8")
                self.assertIn("F8", tuple(app.cb_ptt_key["values"]))
                self.assertEqual(app.cfg.ptt_key, "F8")
                app._hotkey_watcher.update.assert_called_with("F8", app.cfg.ptt_mode)
            finally:
                app._on_close()
                if app._speak_tts_thread.is_alive():
                    app._speak_tts_thread.join(timeout=1.5)


class TestGeminiLiveResilienceV017(unittest.TestCase):
    def test_incoming_setup_sanitizes_custom_voice_and_enables_compression(self) -> None:
        for bad_voice in ("voice_abc123", "voicekey_xyz", "replicate", ""):
            inc = build_incoming_setup("gemini-live-1", target_lang="zh-CN", voice_name=bad_voice)["setup"]
            inc_voice = inc["generationConfig"]["speechConfig"]["voiceConfig"]["prebuiltVoiceConfig"]["voiceName"]
            self.assertEqual(inc_voice, "Fola")
            self.assertEqual(inc["contextWindowCompression"], {"slidingWindow": {}})

            out = build_outgoing_setup("gemini-live-1", target_lang="en", voice_name=bad_voice)["setup"]
            out_voice = out["generationConfig"]["speechConfig"]["voiceConfig"]["prebuiltVoiceConfig"]["voiceName"]
            self.assertEqual(out_voice, "Achernar")
            self.assertEqual(out["contextWindowCompression"], {"slidingWindow": {}})

    def test_parse_server_content_ex_handles_interrupted_thought_bad_b64_odd_pcm(self) -> None:
        from gamelingo.gemini_live_client import parse_server_content_ex

        # 1. interrupted=True
        in_t, out_t, aud, lang, done, interrupted = parse_server_content_ex(
            {"serverContent": {"interrupted": True}}, want_audio=True
        )
        self.assertTrue(interrupted)
        self.assertFalse(done)
        self.assertEqual((in_t, out_t, aud, lang), ("", "", b"", ""))

        # 2. thought=True filtered out when reading modelTurn text
        msg_thought = {
            "serverContent": {
                "modelTurn": {
                    "parts": [
                        {"text": "internal chain of thought", "thought": True},
                        {"text": "左侧两个敌人"},
                    ]
                }
            }
        }
        _, out_t, _, _, _, interrupted = parse_server_content_ex(msg_thought, want_audio=False)
        self.assertEqual(out_t, "左侧两个敌人")
        self.assertFalse(interrupted)

        # 3. outputTranscription is not duplicated with modelTurn text
        msg_dup = {
            "serverContent": {
                "outputTranscription": {"text": "敌人残血"},
                "modelTurn": {"parts": [{"text": "敌人残血"}]},
            }
        }
        _, out_t, _, _, _, _ = parse_server_content_ex(msg_dup, want_audio=False)
        self.assertEqual(out_t, "敌人残血")

        # 4. Invalid base64 does not crash; odd-length PCM is trimmed to even bytes
        odd_pcm = b"\x11\x22\x33\x44\x55"
        msg_audio = {
            "serverContent": {
                "modelTurn": {
                    "parts": [
                        {"inlineData": {"data": "!!!not-valid-base64!!!"}},
                        {"inlineData": {"data": base64.b64encode(odd_pcm).decode("ascii")}},
                    ]
                }
            }
        }
        _, _, aud, _, _, _ = parse_server_content_ex(msg_audio, want_audio=True)
        self.assertEqual(aud, b"\x11\x22\x33\x44")

    def test_translate_text_to_audio_incoming_uses_incoming_setup(self) -> None:
        from gamelingo.gemini_live_client import LiveTranslationResult

        captured_setups: list[dict] = []

        async def _fake_run_session(_self, setup_msg, *, pcm16k=b"", text_prompt="", want_audio=False):
            captured_setups.append(setup_msg)
            return LiveTranslationResult(translated_text="右侧包抄", audio_pcm24k=b"\x10\x20\x30\x40")

        client = GeminiLiveClient("FAKE_KEY", model="gemini-live-1")
        with patch.object(GeminiLiveClient, "_run_session", _fake_run_session):
            res_in = client.translate_text_to_audio(
                "Enemy flanking right", target_lang="zh-CN", direction="incoming"
            )
            res_out = client.translate_text_to_audio(
                "右边有人", target_lang="en", direction="outgoing"
            )

        self.assertEqual(res_in.translated_text, "右侧包抄")
        self.assertEqual(res_out.translated_text, "右侧包抄")
        in_sys = captured_setups[0]["setup"]["systemInstruction"]["parts"][0]["text"]
        out_sys = captured_setups[1]["setup"]["systemInstruction"]["parts"][0]["text"]
        self.assertIn("ANY language", in_sys)
        self.assertNotIn("English: do NOT translate", in_sys)
        self.assertIn("English: do NOT translate", out_sys)

    def test_rotate_waits_for_pending_turn_and_goaway_wakes_sender(self) -> None:
        import json as _json

        # Part A: goAway while audioStreamEnd is in-flight waits for turnComplete before closing
        async def _run_in_flight() -> tuple[str, bool, bool, list[tuple], list[str]]:
            end_sent = asyncio.Event()
            close_evt = asyncio.Event()
            closed_before_turn_complete = False
            ws_closed = False

            class _FakeWs:
                async def send(self, msg):
                    nonlocal end_sent
                    obj = _json.loads(msg)
                    if obj.get("realtimeInput", {}).get("audioStreamEnd"):
                        end_sent.set()

                async def recv(self):
                    return _json.dumps({"setupComplete": {}})

                async def close(self):
                    nonlocal ws_closed
                    ws_closed = True
                    close_evt.set()

                def __aiter__(self):
                    async def gen():
                        nonlocal closed_before_turn_complete
                        await asyncio.wait_for(end_sent.wait(), timeout=1.0)
                        yield _json.dumps({"goAway": {"timeLeft": "25s"}})
                        await asyncio.sleep(0.08)
                        closed_before_turn_complete = ws_closed
                        yield _json.dumps(
                            {
                                "serverContent": {
                                    "inputTranscription": {"text": "Enemy left"},
                                    "outputTranscription": {"text": "敌人在左"},
                                    "turnComplete": True,
                                }
                            }
                        )
                        await asyncio.wait_for(close_evt.wait(), timeout=1.0)

                    return gen()

            class _FakeConnect:
                def __init__(self, *a, **kw):
                    pass

                async def __aenter__(self):
                    return _FakeWs()

                async def __aexit__(self, *exc):
                    return False

            finals: list[tuple] = []
            statuses: list[str] = []
            s = PersistentLiveListenSession(
                api_key="k",
                on_turn_complete=lambda o, t, lg: finals.append((o, t, lg)),
                on_status=statuses.append,
            )
            s._in_queue = asyncio.Queue()
            now = time.monotonic()
            pending = [("audio", b"\x01\x02" * 160, now), ("end", b"", now)]
            with patch("gamelingo.gemini_live_client.websockets.connect", _FakeConnect):
                reason = await asyncio.wait_for(s._run_one_connection(pending, quiet=True), timeout=2.0)
            return reason, closed_before_turn_complete, ws_closed, finals, statuses

        reason, closed_early, ws_closed, finals, statuses = asyncio.run(_run_in_flight())
        self.assertEqual(reason, "rotate")
        self.assertFalse(closed_early)
        self.assertTrue(ws_closed)
        self.assertEqual(finals, [("Enemy left", "敌人在左", "")])
        self.assertTrue(any("25.0s" in st for st in statuses))

        # Part B: idle goAway immediately wakes sender() and rotates without waiting for IDLE_STANDBY_S
        async def _run_idle() -> tuple[str, bool]:
            close_evt = asyncio.Event()
            ws_closed = False

            class _IdleWs:
                async def send(self, _msg):
                    return None

                async def recv(self):
                    return _json.dumps({"setupComplete": {}})

                async def close(self):
                    nonlocal ws_closed
                    ws_closed = True
                    close_evt.set()

                def __aiter__(self):
                    async def gen():
                        yield _json.dumps({"goAway": {"timeLeft": "10s"}})
                        await asyncio.wait_for(close_evt.wait(), timeout=1.0)

                    return gen()

            class _IdleConnect:
                def __init__(self, *a, **kw):
                    pass

                async def __aenter__(self):
                    return _IdleWs()

                async def __aexit__(self, *exc):
                    return False

            s = PersistentLiveListenSession(api_key="k")
            s._in_queue = asyncio.Queue()
            with patch("gamelingo.gemini_live_client.websockets.connect", _IdleConnect):
                reason_idle = await asyncio.wait_for(s._run_one_connection([], quiet=True), timeout=1.0)
            return reason_idle, ws_closed

        reason_idle, idle_closed = asyncio.run(_run_idle())
        self.assertEqual(reason_idle, "rotate")
        self.assertTrue(idle_closed)

    def test_interrupted_signal_clears_partial_and_suppresses_stale_turn(self) -> None:
        import json as _json

        pcm_b64 = base64.b64encode(b"\x10\x20\x30\x40\x50\x60").decode("ascii")
        script = [
            _json.dumps(
                {
                    "serverContent": {
                        "inputTranscription": {"text": "Enemy "},
                        "outputTranscription": {"text": "敌人"},
                    }
                }
            ),
            _json.dumps(
                {
                    "serverContent": {
                        "modelTurn": {"parts": [{"inlineData": {"data": pcm_b64}}]},
                    }
                }
            ),
            _json.dumps({"serverContent": {"interrupted": True}}),
            _json.dumps({"serverContent": {"turnComplete": True}}),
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

        partials: list[tuple[str, str]] = []
        finals: list[tuple[str, str, str]] = []
        interrupted_calls: list[int] = []
        s = PersistentLiveListenSession(
            api_key="k",
            on_partial=lambda o, t: partials.append((o, t)),
            on_turn_complete=lambda o, t, lg: finals.append((o, t, lg)),
            on_interrupted=lambda: interrupted_calls.append(1),
        )

        async def _run() -> None:
            s._in_queue = asyncio.Queue()
            with patch("gamelingo.gemini_live_client.websockets.connect", _FakeConnect):
                await asyncio.wait_for(s._run_one_connection([], quiet=True), timeout=2.0)

        asyncio.run(_run())
        self.assertEqual(interrupted_calls, [1])
        self.assertEqual(partials, [("Enemy", "敌人"), ("", "")])
        self.assertEqual(finals, [])

    def test_receiver_disconnect_mid_turn_clears_partial_and_audio_turn(self) -> None:
        import json as _json

        pcm_raw = b"\x10\x20\x30\x40\x50\x60"
        pcm_b64 = base64.b64encode(pcm_raw).decode("ascii")

        class _DropWs:
            async def send(self, _msg):
                return None

            async def recv(self):
                return _json.dumps({"setupComplete": {}})

            async def close(self):
                return None

            def __aiter__(self):
                async def gen():
                    yield _json.dumps(
                        {
                            "serverContent": {
                                "inputTranscription": {"text": "Hold"},
                                "outputTranscription": {"text": "等等"},
                            }
                        }
                    )
                    yield _json.dumps(
                        {
                            "serverContent": {
                                "modelTurn": {"parts": [{"inlineData": {"data": pcm_b64}}]},
                            }
                        }
                    )
                    raise ConnectionError("unexpected disconnect mid-turn")

                return gen()

        class _DropConnect:
            def __init__(self, *a, **kw):
                pass

            async def __aenter__(self):
                return _DropWs()

            async def __aexit__(self, *exc):
                return False

        partials: list[tuple[str, str]] = []
        chunks: list[bytes] = []
        turn_ends: list[int] = []
        finals: list[tuple] = []
        s = PersistentLiveListenSession(
            api_key="k",
            on_partial=lambda o, t: partials.append((o, t)),
            on_audio_chunk=chunks.append,
            on_audio_turn_end=lambda: turn_ends.append(1),
            on_turn_complete=lambda o, t, lg: finals.append((o, t, lg)),
        )

        async def _run() -> None:
            s._in_queue = asyncio.Queue()
            with patch("gamelingo.gemini_live_client.websockets.connect", _DropConnect):
                with self.assertRaises(ConnectionError):
                    await asyncio.wait_for(s._run_one_connection([], quiet=True), timeout=2.0)

        asyncio.run(_run())
        self.assertEqual(partials, [("Hold", "等等"), ("", "")])
        self.assertEqual(chunks, [pcm_raw])
        self.assertEqual(turn_ends, [1])
        self.assertEqual(finals, [])

    def test_supervisor_keeps_eager_connect_on_transient_error_and_stops_on_fatal(self) -> None:
        # 1. Transient error keeps eager_connect=True and reconnects without waiting for speech
        attempts = 0
        sleeps: list[float] = []

        class _TransientSession(PersistentLiveListenSession):
            async def _run_one_connection(self, pending_events, quiet=False):  # type: ignore[override]
                nonlocal attempts
                attempts += 1
                if attempts == 1:
                    raise RuntimeError("1006 transient drop")
                return "stop"

        statuses: list[str] = []
        errors: list[str] = []
        fatals: list[str] = []
        s1 = _TransientSession(
            api_key="k",
            on_status=statuses.append,
            on_error=errors.append,
            on_fatal_error=fatals.append,
        )

        async def _fast_sleep(d: float) -> None:
            sleeps.append(d)

        async def _run_transient() -> None:
            s1._in_queue = asyncio.Queue()
            with patch("gamelingo.gemini_live_client.asyncio.sleep", side_effect=_fast_sleep):
                await asyncio.wait_for(s1._supervisor(), timeout=2.0)

        asyncio.run(_run_transient())
        self.assertEqual(attempts, 2)
        self.assertEqual(len(sleeps), 1)
        self.assertEqual(len(errors), 1)
        self.assertEqual(fatals, [])
        self.assertFalse(any("待机" in st for st in statuses))

        # 2. Fatal errors ('api key not valid' and '1007') emit on_fatal_error and exit immediately
        for fatal_msg in ("API key not valid. Please pass a valid API key.", "received 1007 Invalid argument"):
            fatal_calls: list[str] = []
            run_count = 0

            class _FatalSession(PersistentLiveListenSession):
                async def _run_one_connection(self, pending_events, quiet=False):  # type: ignore[override]
                    nonlocal run_count
                    run_count += 1
                    raise RuntimeError(fatal_msg)

            sf = _FatalSession(api_key="k", on_fatal_error=fatal_calls.append)

            async def _run_fatal() -> None:
                sf._in_queue = asyncio.Queue()
                sf._in_queue.put_nowait(("audio", b"\x01\x02", time.monotonic()))
                await asyncio.wait_for(sf._supervisor(), timeout=2.0)

            asyncio.run(_run_fatal())
            self.assertEqual(run_count, 1)
            self.assertEqual(len(fatal_calls), 1)
            self.assertTrue(sf._stop_flag)
            self.assertTrue(sf._in_queue.empty())

        # 3. request_stop() quickly cancels in-progress backoff sleep and closed loop feed_audio() is safe
        errored_evt = threading.Event()

        class _SleepingSession(PersistentLiveListenSession):
            async def _run_one_connection(self, pending_events, quiet=False):  # type: ignore[override]
                raise RuntimeError("1006 temporary network blip")

        ss = _SleepingSession(api_key="k", on_error=lambda _e: errored_evt.set())
        ss.start()
        try:
            self.assertTrue(errored_evt.wait(timeout=2.0))
            time.sleep(0.03)
            t0 = time.monotonic()
            ss.stop()
            elapsed = time.monotonic() - t0
            self.assertLess(elapsed, 0.5)
        finally:
            ss.stop()

        closed_loop = asyncio.new_event_loop()
        closed_loop.close()
        ss._loop = closed_loop
        ss._stop_flag = False
        ss.feed_audio(b"\x01\x02" * 50)
        ss.end_utterance()

    def test_in_queue_bounds_and_stale_audio_pruning(self) -> None:
        s = PersistentLiveListenSession(api_key="k")
        s._in_queue = asyncio.Queue()

        # Enqueue beyond MAX_QUEUE_ITEMS: oldest audio frames are dropped, newest retained
        total = s.MAX_QUEUE_ITEMS + 20
        for i in range(total):
            s._enqueue_nowait("audio", f"f{i}".encode("ascii"))
        self.assertEqual(s._in_queue.qsize(), s.MAX_QUEUE_ITEMS)
        drained: list[bytes] = []
        while not s._in_queue.empty():
            kind, data, _ts = s._in_queue.get_nowait()
            self.assertEqual(kind, "audio")
            drained.append(data)
        self.assertEqual(drained[0], b"f20")
        self.assertEqual(drained[-1], f"f{total - 1}".encode("ascii"))

        # Stale audio/end pruned from both pending_events and _in_queue; fresh items and stop preserved
        now = time.monotonic()
        pending = [
            ("audio", b"old_p", now - 10.0),
            ("end", b"", now - 10.0),
            ("audio", b"fresh_p", now),
            ("end", b"", now),
        ]
        s._in_queue.put_nowait(("audio", b"old_q", now - 10.0))
        s._in_queue.put_nowait(("end", b"", now - 10.0))
        s._in_queue.put_nowait(("audio", b"fresh_q", now))
        s._in_queue.put_nowait(("stop", b"", now - 10.0))

        s._prune_stale_audio(pending, max_age_s=4.0)
        self.assertEqual([(k, d) for k, d, _ in pending], [("audio", b"fresh_p"), ("end", b"")])
        q_rem: list[tuple[str, bytes]] = []
        while not s._in_queue.empty():
            k, d, _ = s._in_queue.get_nowait()
            q_rem.append((k, d))
        self.assertEqual(q_rem, [("audio", b"fresh_q"), ("stop", b"")])


class TestAudioHotkeyScaleV017(unittest.TestCase):
    def test_resampler_non_integer_phase_accuracy_441k_and_8k(self) -> None:
        # 1. 44.1 kHz -> 16 kHz across 20 x 10 ms chunks of continuous 500 Hz sine
        rs44 = AudioResampler(44100, 1, dst_rate=16000)
        n44 = 20 * 441  # 200 ms = 8820 samples
        t44 = np.arange(n44, dtype=np.float64) / 44100.0
        pcm44 = (np.sin(2.0 * np.pi * 500.0 * t44) * 16000.0).astype(np.int16).tobytes()
        chunk44 = 441 * 2
        out44 = b"".join(rs44.process(pcm44[i : i + chunk44]) for i in range(0, len(pcm44), chunk44))
        arr44 = np.frombuffer(out44, dtype=np.int16).astype(np.float64)
        self.assertEqual(arr44.size, 3200)

        delay_s = ((rs44._h.size - 1) / 2.0) / 44100.0
        t_out = np.arange(arr44.size, dtype=np.float64) / 16000.0
        ref44 = np.sin(2.0 * np.pi * 500.0 * (t_out - delay_s))
        corr44 = float(np.corrcoef(arr44[40:-10], ref44[40:-10])[0, 1])
        self.assertGreater(corr44, 0.99)

        # Odd-byte cross-chunk splitting must not raise ValueError and must match exact output
        rs44_odd = AudioResampler(44100, 1, dst_rate=16000)
        odd_pieces: list[bytes] = []
        pos = 0
        step_sizes = (1, 101, 333, 507, 17)
        idx = 0
        while pos < len(pcm44):
            sz = step_sizes[idx % len(step_sizes)]
            odd_pieces.append(rs44_odd.process(pcm44[pos : pos + sz]))
            pos += sz
            idx += 1
        self.assertEqual(b"".join(odd_pieces), out44)

        # 2. 8 kHz -> 16 kHz upsampling continuous 500 Hz sine across 20 x 10 ms chunks
        rs8 = AudioResampler(8000, 1, dst_rate=16000)
        n8 = 20 * 80  # 200 ms = 1600 samples
        t8 = np.arange(n8, dtype=np.float64) / 8000.0
        pcm8 = (np.sin(2.0 * np.pi * 500.0 * t8) * 16000.0).astype(np.int16).tobytes()
        chunk8 = 80 * 2
        out8 = b"".join(rs8.process(pcm8[i : i + chunk8]) for i in range(0, len(pcm8), chunk8))
        arr8 = np.frombuffer(out8, dtype=np.int16).astype(np.float64)
        self.assertTrue(3199 <= arr8.size <= 3200)
        t8_out = np.arange(arr8.size, dtype=np.float64) / 16000.0
        ref8 = np.sin(2.0 * np.pi * 500.0 * t8_out)
        corr8 = float(np.corrcoef(arr8[10:-10], ref8[10:-10])[0, 1])
        self.assertGreater(corr8, 0.99)

        # 3. 96 kHz -> 16 kHz stopband attenuation of 12 kHz tone (> 8 kHz Nyquist)
        rs96 = AudioResampler(96000, 1, dst_rate=16000)
        hf96 = _make_sine_pcm16(12000.0, 0.2, rate=96000, amp=0.5)
        hf_out = rs96.process(hf96)
        self.assertLess(pcm16_rms(hf_out), 0.03)

    def test_surround_7_1_no_pre_clipping_and_odd_bytes_safe(self) -> None:
        # 85% full-scale 8-channel input must not hard-clip after unity-sum 7.1 downmix
        frames = 2400
        t = np.arange(frames, dtype=np.float32) / 48000.0
        tone = (np.sin(2.0 * np.pi * 500.0 * t) * (0.85 * 32767.0)).astype(np.int16)
        all_8ch = np.repeat(tone[:, np.newaxis], 8, axis=1)
        rs = AudioResampler(48000, 8, dst_rate=16000)
        out = rs.process(all_8ch.reshape(-1).tobytes())
        arr = np.frombuffer(out, dtype=np.int16)
        peak = int(np.max(np.abs(arr)))
        self.assertGreater(peak, 24000)
        self.assertLess(peak, 31000)

        # Odd 3-byte buffers must never raise ValueError
        odd3 = b"\x10\x20\x30"
        self.assertGreaterEqual(pcm16_rms(odd3), 0.0)
        self.assertEqual(len(HighPassFilter().process(odd3)), 2)
        self.assertEqual(len(VoicePreProcessor().process(odd3)), 2)
        out_odd = prepare_output_pcm16(odd3, 24000, 48000, 2)
        self.assertEqual(len(out_odd) % 4, 0)

    def test_voice_preprocessor_high_fan_noise_and_zero_floor_safe(self) -> None:
        vp = VoicePreProcessor(sample_rate=16000)
        # Steady ~0.015 RMS fan noise (amp = 0.015 * sqrt(2) ~= 0.0212) over 35 frames
        fan = _make_sine_pcm16(300.0, 0.05, rate=16000, amp=0.0212)
        out = fan
        for _ in range(35):
            out = vp.process(fan)
        self.assertLess(pcm16_rms(out), 0.035)

        # noise_floor=0.0 with pure silence must not divide by zero or produce NaN
        vp_zero = VoicePreProcessor(sample_rate=16000, noise_floor=0.0)
        sil_out = vp_zero.process(bytes(1600))
        self.assertEqual(pcm16_rms(sil_out), 0.0)
        self.assertTrue(np.isfinite(vp_zero._gain))

    def test_prepare_output_antialias_downsample_and_soft_limit(self) -> None:
        # 24 kHz -> 8 kHz downsampling attenuates 6 kHz tone (> 4 kHz Nyquist)
        hf_24k = _make_sine_pcm16(6000.0, 0.15, rate=24000, amp=0.5)
        down_8k = prepare_output_pcm16(hf_24k, src_rate=24000, dst_rate=8000, dst_channels=1)
        self.assertLess(pcm16_rms(down_8k), 0.06)

        # gain=1.8 on near-full-scale sine uses tanh soft limiter without hitting hard rail
        full = _make_sine_pcm16(440.0, 0.1, rate=24000, amp=0.95)
        limited = prepare_output_pcm16(full, src_rate=24000, dst_rate=24000, dst_channels=1, gain=1.8)
        arr = np.frombuffer(limited, dtype=np.int16)
        self.assertLess(int(np.max(np.abs(arr))), 32000)
        self.assertGreater(int(np.max(np.abs(arr))), 25000)

        # src_rate=0 must not raise ZeroDivisionError
        safe = prepare_output_pcm16(b"\x10\x00\x20\x00", src_rate=0, dst_rate=8000, dst_channels=1)
        self.assertGreater(len(safe), 0)

    def test_echo_gate_refcount_concurrency(self) -> None:
        gate = EchoGate(tail_s=0.08)
        self.assertFalse(gate.is_blocked())
        gate.acquire()
        gate.acquire()
        self.assertTrue(gate.is_blocked())

        # First release decrements refcount 2 -> 1: must remain blocked even past tail_s
        gate.release()
        self.assertTrue(gate.is_blocked())
        time.sleep(0.10)
        self.assertTrue(gate.is_blocked())

        # Second release drops refcount to 0 -> enters tail window, then unblocks
        gate.release()
        self.assertTrue(gate.is_blocked())
        time.sleep(0.11)
        self.assertFalse(gate.is_blocked())

    def test_streaming_audio_player_queue_cap_and_flush(self) -> None:
        from gamelingo.audio import AudioDevice, StreamingAudioPlayer

        gate = EchoGate(tail_s=0.0)
        player = StreamingAudioPlayer(src_rate=24000, echo_gate=gate)
        dev = AudioDevice(1, "Headset", 0, 2, 48000, False)
        player.configure(device=dev, gain=1.0, enabled=True, echo_gate=gate)

        # Enqueue 5 x 40,000 bytes (200,000 > MAX_QUEUE_BYTES=144,000) -> drops oldest chunks
        for marker in (1, 2, 3, 4, 5):
            player.enqueue_chunk(bytes([marker]) * 40000)
        self.assertLessEqual(player._queued_bytes, player.MAX_QUEUE_BYTES)
        self.assertEqual(player._queued_bytes, 120000)
        items = list(player._queue.queue)
        self.assertEqual([payload[0] for _k, payload, _g in items], [3, 4, 5])

        # flush() empties queue, resets byte counter, and increments flush generation
        gen_before = player._flush_gen
        player.flush()
        self.assertEqual(player._flush_gen, gen_before + 1)
        self.assertEqual(player._queued_bytes, 0)
        self.assertTrue(player._queue.empty())

    def test_portaudio_manager_force_shutdown_and_enumerate_oserror_resilience(self) -> None:
        from gamelingo.audio import _enumerate_from_pa

        # 1. shutdown(force=True) aborts & closes leftover streams before terminate()
        mgr = _PortAudioManager()
        events: list[str] = []

        class _LeftoverStream:
            def abort_stream(self) -> None:
                events.append("abort")

            def close(self) -> None:
                events.append("close")

        class _FakePa:
            def open(self, **_kwargs):
                return _LeftoverStream()

            def terminate(self) -> None:
                events.append("terminate")

        fake_mod = MagicMock()
        fake_mod.PyAudio.side_effect = lambda: _FakePa()
        fake_mod.paWASAPI = 13

        with patch("gamelingo.audio.pyaudio", fake_mod):
            mgr.open_stream(output=True)
            self.assertEqual(mgr.active_stream_count, 1)
            mgr.shutdown(force=False)
            self.assertEqual(events, [])
            mgr.shutdown(force=True)
            self.assertEqual(mgr.active_stream_count, 0)
            self.assertEqual(events, ["abort", "close", "terminate"])

        # 2. _enumerate_from_pa skips missing WASAPI and per-device OSError without crashing
        class _FlakyPa:
            def get_host_api_info_by_type(self, _t):
                raise OSError("WASAPI unavailable")

            def get_device_count(self) -> int:
                return 3

            def get_device_info_by_index(self, idx: int) -> dict:
                if idx == 1:
                    raise OSError("device unplugged")
                if idx == 0:
                    return {
                        "hostApi": 0,
                        "name": "USB Mic",
                        "maxInputChannels": 1,
                        "maxOutputChannels": 0,
                        "defaultSampleRate": 48000,
                        "isLoopbackDevice": False,
                    }
                return {
                    "hostApi": 0,
                    "name": "Headset Out",
                    "maxInputChannels": 0,
                    "maxOutputChannels": 2,
                    "defaultSampleRate": 48000,
                    "isLoopbackDevice": False,
                }

        with patch("gamelingo.audio.pyaudio", fake_mod):
            devs = _enumerate_from_pa(_FlakyPa())
        self.assertEqual(devs.loopbacks, [])
        self.assertEqual([d.name for d in devs.mics], ["USB Mic"])
        self.assertEqual([d.name for d in devs.outputs], ["Headset Out"])

    def test_loopback_listener_inactive_reconnect_and_fatal_stop(self) -> None:
        from gamelingo.audio import AudioDevice, StreamingLoopbackListener

        dev = AudioDevice(0, "Game [Loopback]", 2, 0, 48000, True)
        fake_pyaudio = MagicMock()
        fake_pyaudio.paInt16 = 8

        # 1. Stream reporting is_active()==False triggers automatic reconnect
        reconnected = threading.Event()
        open_calls = 0

        class _InactiveThenOkStream:
            def __init__(self, active: bool) -> None:
                self._active = active

            def is_active(self) -> bool:
                if self._active:
                    reconnected.set()
                return self._active

            def get_read_available(self) -> int:
                return 0

        def _fake_open(**_kwargs):
            nonlocal open_calls
            open_calls += 1
            return _InactiveThenOkStream(active=(open_calls >= 2))

        errors: list[str] = []
        fatals: list[str] = []
        fake_mgr = MagicMock()
        fake_mgr.open_stream.side_effect = _fake_open

        with (
            patch("gamelingo.audio.pyaudio", fake_pyaudio),
            patch("gamelingo.audio._PA_MANAGER", fake_mgr),
        ):
            listener = StreamingLoopbackListener(
                device=dev,
                segmenter=StreamingVadSegmenter(),
                on_chunk=lambda _b: None,
                on_end=lambda: None,
                on_level=lambda _lvl: None,
                on_error=errors.append,
                on_fatal_stop=fatals.append,
            )
            listener._stop_event = _FastWaitEvent(0.01)
            listener.start()
            try:
                self.assertTrue(reconnected.wait(timeout=2.0))
            finally:
                listener.stop()

        self.assertGreaterEqual(open_calls, 2)
        self.assertEqual(fatals, [])
        self.assertTrue(any("自动重连" in e for e in errors))

        # 2. Repeated open failures exhaust retries and fire on_fatal_stop
        fatal_evt = threading.Event()
        fatal_msgs: list[str] = []
        fail_mgr = MagicMock()
        fail_mgr.open_stream.side_effect = OSError("endpoint vanished")

        with (
            patch("gamelingo.audio.pyaudio", fake_pyaudio),
            patch("gamelingo.audio._PA_MANAGER", fail_mgr),
        ):
            listener2 = StreamingLoopbackListener(
                device=dev,
                segmenter=StreamingVadSegmenter(),
                on_chunk=lambda _b: None,
                on_end=lambda: None,
                on_level=lambda _lvl: None,
                on_error=lambda _e: None,
                on_fatal_stop=lambda m: (fatal_msgs.append(m), fatal_evt.set()),
            )
            listener2._stop_event = _FastWaitEvent(0.01)
            listener2.start()
            try:
                self.assertTrue(fatal_evt.wait(timeout=2.0))
            finally:
                listener2.stop()

        self.assertEqual(fail_mgr.open_stream.call_count, 4)
        self.assertEqual(len(fatal_msgs), 1)
        self.assertIn("已重试 3 次", fatal_msgs[0])

    def test_hotkey_hold_edge_trigger_modifier_guard_and_error_resilience(self) -> None:
        from gamelingo.hotkey import GlobalHotkeyWatcher

        pressed: set[int] = set()

        class _FakeUser32:
            def GetAsyncKeyState(self, vk: int) -> int:
                return 0x8000 if vk in pressed else 0

        activations: list[int] = []
        deactivations: list[int] = []
        errors: list[str] = []
        should_raise = {"flag": False}

        watcher_ref: list[GlobalHotkeyWatcher] = []

        def _on_act() -> None:
            if should_raise["flag"]:
                should_raise["flag"] = False
                raise RuntimeError("callback boom")
            activations.append(1)
            # Simulate failed start in hold mode calling sync_active(False) while key stays held
            if watcher_ref and watcher_ref[0]._mode == "hold":
                watcher_ref[0].sync_active(False)

        def _on_deact() -> None:
            deactivations.append(1)

        with patch("gamelingo.hotkey._load_user32", return_value=_FakeUser32()):
            w = GlobalHotkeyWatcher(
                key_name="T",
                mode="hold",
                on_activate=_on_act,
                on_deactivate=_on_deact,
                poll_interval_s=0.005,
                toggle_debounce_s=0.015,
                on_error=errors.append,
            )
            watcher_ref.append(w)
            w.start()
            try:
                # 1. Hold mode: keeping key down after sync_active(False) must fire only once
                time.sleep(0.03)
                pressed.add(0x54)
                time.sleep(0.08)
                self.assertEqual(len(activations), 1)
                pressed.discard(0x54)
                time.sleep(0.03)

                # 2. Toggle mode: Ctrl+T is suppressed by modifier guard; plain T triggers
                w.update("T", "toggle")
                time.sleep(0.03)
                pressed.update({0xA2, 0x54})  # LCTRL + T
                time.sleep(0.04)
                pressed.clear()
                time.sleep(0.03)
                self.assertEqual(len(activations), 1)

                # 3. Callback exception invokes on_error while thread stays alive for next press
                should_raise["flag"] = True
                pressed.add(0x54)
                time.sleep(0.04)
                pressed.discard(0x54)
                time.sleep(0.14)  # wait past 0.1s error sleep
                self.assertEqual(len(errors), 1)
                self.assertIn("callback boom", errors[0])
                self.assertTrue(w._thread is not None and w._thread.is_alive())

                # Next toggle press succeeds (deactivates since _active flipped True before callback raised)
                pressed.add(0x54)
                time.sleep(0.04)
                pressed.discard(0x54)
                time.sleep(0.03)
                self.assertEqual(len(deactivations), 1)

                # 4. set_paused(True) suppresses presses until resumed
                w.set_paused(True)
                time.sleep(0.03)
                pressed.add(0x54)
                time.sleep(0.04)
                pressed.discard(0x54)
                time.sleep(0.03)
                self.assertEqual(len(activations), 1)

                w.set_paused(False)
                time.sleep(0.03)
                pressed.add(0x54)
                time.sleep(0.04)
                pressed.discard(0x54)
                time.sleep(0.03)
                self.assertEqual(len(activations), 2)
            finally:
                w.stop()

    def test_silero_odd_bytes_and_shared_session_and_segmenter_reset(self) -> None:
        # 1. StreamingVadSegmenter skips neural inference on near-zero silence and resets on utterance end
        probs = iter([0.82, 0.85, 0.10, 0.10, 0.10])

        class _CountingDetector:
            def __init__(self) -> None:
                self.calls = 0
                self.resets = 0

            def speech_probability(self, _pcm: bytes) -> float:
                self.calls += 1
                return next(probs, 0.0)

            def reset(self) -> None:
                self.resets += 1

        det = _CountingDetector()
        seg = StreamingVadSegmenter(
            frame_ms=50,
            pre_roll_ms=100,
            silence_ms=150,
            min_onset_frames=2,
            neural_detector=det,
            use_neural_vad=True,
            speech_prob_threshold=0.50,
        )
        silent = bytes(1600)
        voiced = _make_sine_pcm16(350.0, 0.05, rate=16000, amp=0.25)

        # Idle zero-silence frames skip inference and reset detector once
        for _ in range(5):
            self.assertEqual(seg.feed(silent), [])
        self.assertEqual(det.calls, 0)
        self.assertEqual(det.resets, 1)

        # Speech onset + trailing silence ends utterance and resets detector again
        self.assertEqual(seg.feed(voiced), [])
        self.assertEqual([k for k, _ in seg.feed(voiced)], ["chunk"])
        self.assertEqual([k for k, _ in seg.feed(voiced)], ["chunk"])
        self.assertEqual([k for k, _ in seg.feed(voiced)], ["chunk"])
        self.assertEqual([k for k, _ in seg.feed(voiced)], ["chunk", "end"])
        self.assertEqual(det.calls, 5)
        self.assertEqual(det.resets, 2)

        # 2. Real SileroVadDetector odd-byte safety and shared ONNX InferenceSession
        if is_neural_vad_available():
            d1 = SileroVadDetector()
            d2 = SileroVadDetector()
            self.assertIs(d1._session, d2._session)
            for payload in (b"\x01", b"\x01\x02\x03", bytes(1025)):
                p = d1.speech_probability(payload)
                self.assertGreaterEqual(p, 0.0)
                self.assertLessEqual(p, 1.0)

    def test_ui_scale_nan_safe_multimonitor_clamp_and_short_name(self) -> None:
        from gamelingo.ui_scale import clamp_window_to_monitors, fit_rect_above_bottom

        # NaN / Inf / non-positive guards
        for bad in (float("nan"), float("inf"), float("-inf"), 0.0, -96.0):
            self.assertEqual(scale_from_dpi(bad), 1.0)
        self.assertEqual(px(float("nan"), 10), 0)
        self.assertEqual(px(float("inf"), 10), 0)
        self.assertEqual(px(1.5, float("nan")), 0)

        # Multi-monitor clamping preserves negative left and right secondary monitors; falls back when off-screen
        monitors = [(0, 0, 1920, 1040), (-1920, 0, 0, 1080), (1920, 0, 3840, 1080)]
        self.assertEqual(
            clamp_window_to_monitors(-800, 100, 600, 150, monitors, 660, 830),
            (-800, 100),
        )
        self.assertEqual(
            clamp_window_to_monitors(2200, 200, 600, 150, monitors, 660, 830),
            (2200, 200),
        )
        self.assertEqual(
            clamp_window_to_monitors(9999, 9999, 600, 150, monitors, 660, 830),
            (660, 830),
        )

        # fit_rect_above_bottom pushes window upward when bottom would clip past monitor work area
        self.assertEqual(
            fit_rect_above_bottom(100, 950, 600, 200, [(0, 0, 1920, 1040)]),
            (100, 840),
        )

        # Multi-group parentheses do not return malformed slice like 'USB) (Chat'
        compact = short_device_name("Headset (USB) (Chat)")
        self.assertNotEqual(compact, "USB) (Chat")
        self.assertEqual(compact, "Headset (USB)")


class TestVoicesConfigOverlayMainV017(unittest.TestCase):
    def test_voices_thread_local_session_redacted_chain_sse_and_pagination(self) -> None:
        import requests

        secret = "FAKE_VOICE_SECRET_017"
        client = GeminiVoicesClient(secret)

        # 1. Thread-local _session gives distinct Session objects per thread
        sessions: list[object] = []
        barrier = threading.Barrier(2)

        def _grab_session() -> None:
            s = client._session
            sessions.append(s)
            barrier.wait(timeout=2.0)

        t1 = threading.Thread(target=_grab_session)
        t2 = threading.Thread(target=_grab_session)
        t1.start()
        t2.start()
        t1.join(timeout=3.0)
        t2.join(timeout=3.0)
        self.assertEqual(len(sessions), 2)
        self.assertIsNot(sessions[0], sessions[1])
        client.close()

        # 2. Network & HTTP errors redact secret and drop raw exception cause chain
        with patch.object(
            client._session,
            "get",
            side_effect=requests.ConnectionError(f"broken pipe for {secret}"),
        ):
            with self.assertRaises(GcpApiError) as ctx_net:
                client.list_voices()
            self.assertIsNone(ctx_net.exception.__cause__)
            self.assertNotIn(secret, str(ctx_net.exception))
            self.assertIn("[REDACTED]", str(ctx_net.exception))

        err_resp = MagicMock()
        err_resp.status_code = 500
        err_resp.json.return_value = {"error": {"message": f"server boom {secret}"}}
        with patch.object(client._session, "get", return_value=err_resp):
            with self.assertRaises(GcpApiError) as ctx_http:
                client.list_voices()
            self.assertIsNone(ctx_http.exception.__cause__)
            self.assertNotIn(secret, str(ctx_http.exception))

        # 3. parse_sse_audio_delta edge cases
        self.assertEqual(parse_sse_audio_delta('data: {"error": null, "event_type": "step.delta"}'), b"")
        with self.assertRaises(GcpApiError):
            parse_sse_audio_delta(
                'data: {"event_type": "interaction.completed", "status": "failed", "message": "synth failed"}'
            )
        self.assertEqual(
            parse_sse_audio_delta(
                'data: {"event_type": "step.delta", "delta": {"type": "audio", "data": "###INVALID_B64###"}}'
            ),
            b"",
        )

        # 4. list_voices_page returns next_page_token
        page_resp = MagicMock()
        page_resp.status_code = 200
        page_resp.json.return_value = {
            "voices": [{"id": "voice_p1", "displayName": "Page Voice 1", "type": "prompted"}],
            "nextPageToken": "tok_next_42",
        }
        with patch.object(client._session, "get", return_value=page_resp) as mock_get:
            voices, next_tok = client.list_voices_page(page_token="tok_prev_1")
        self.assertEqual(len(voices), 1)
        self.assertEqual(voices[0].voice_id, "voice_p1")
        self.assertEqual(next_tok, "tok_next_42")
        self.assertEqual(mock_get.call_args.kwargs["params"]["page_token"], "tok_prev_1")

        # 5. delete_voice strips 'voices/' prefix and URL-encodes spaces
        del_resp = MagicMock()
        del_resp.status_code = 204
        with patch.object(client._session, "delete", return_value=del_resp) as mock_del:
            client.delete_voice("voices/abc 1")
        called_url = mock_del.call_args.args[0]
        self.assertTrue(called_url.endswith("/voices/abc%201"), called_url)
        client.close()

    def test_extract_pcm_from_wav_rejects_non_16bit_and_corrupt(self) -> None:
        buf = io.BytesIO()
        with wave.open(buf, "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(1)  # 8-bit PCM
            wf.setframerate(16000)
            wf.writeframes(b"\x80\x81\x82\x83")
        with self.assertRaises(GcpApiError):
            extract_pcm_from_wav(buf.getvalue())

        corrupt_riff = b"RIFF\x10\x00\x00\x00NOT_A_VALID_WAV"
        with self.assertRaises(GcpApiError) as ctx:
            extract_pcm_from_wav(corrupt_riff)
        self.assertIsNone(ctx.exception.__cause__)

    def test_config_corrupt_backup_type_coercion_and_atomic_save_cleanup(self) -> None:
        import json as _json

        from gamelingo.config import last_config_load_warning

        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)

            # 1. Non-UTF-8 file creates .corrupt.*.bak and records warning
            bad_utf8 = tmp_dir / "bad_utf8.json"
            bad_utf8.write_bytes(b"\xff\xfe\x00not-utf8")
            cfg_u = load_config(bad_utf8)
            self.assertEqual(cfg_u.ptt_key, "T")
            self.assertTrue(last_config_load_warning())
            self.assertEqual(len(list(tmp_dir.glob("bad_utf8.json.corrupt.*.bak"))), 1)

            # 2. Non-dict JSON ([] and null) create backups and record warning
            for fname, payload in (("arr.json", "[]"), ("null.json", "null")):
                p = tmp_dir / fname
                p.write_text(payload, encoding="utf-8")
                cfg_nd = load_config(p)
                self.assertEqual(cfg_nd.ptt_key, "T")
                self.assertTrue(last_config_load_warning())
                self.assertEqual(len(list(tmp_dir.glob(f"{fname}.corrupt.*.bak"))), 1)

            # 3. Dict with null / wrong types / out-of-range fields coerces and clamps safely
            coerced_path = tmp_dir / "coerced.json"
            coerced_path.write_text(
                _json.dumps(
                    {
                        "ptt_key": None,
                        "ptt_mode": "unknown_mode",
                        "hotkey_scope": 999,
                        "listen_volume": 99.0,
                        "silence_ms": -50,
                        "overlay_font_size": "bad-int",
                        "overlay_opacity": True,
                        "overlay_enabled": "yes",
                        "overlay_x": "bad",
                        "overlay_y": -200,
                        "glossary_packs": ["valorant", 123, "nonexistent", "valorant"],
                        "custom_phrases": [" A大 ", "", 42, None],
                    }
                ),
                encoding="utf-8",
            )
            cfg_c = load_config(coerced_path)
            self.assertEqual(last_config_load_warning(), "")
            self.assertEqual(cfg_c.ptt_key, "T")
            self.assertEqual(cfg_c.ptt_mode, "toggle")
            self.assertEqual(cfg_c.hotkey_scope, "speak_only")
            self.assertEqual(cfg_c.listen_volume, 2.0)
            self.assertEqual(cfg_c.silence_ms, 250)
            self.assertEqual(cfg_c.overlay_font_size, 15)
            self.assertAlmostEqual(cfg_c.overlay_opacity, 0.84)
            self.assertTrue(cfg_c.overlay_enabled)
            self.assertIsNone(cfg_c.overlay_x)
            self.assertEqual(cfg_c.overlay_y, -200)
            self.assertEqual(cfg_c.glossary_packs, ["valorant"])
            self.assertEqual(cfg_c.custom_phrases, ["A大"])

            # 4. Atomic save_config cleans up .tmp file when os.replace raises PermissionError
            target = tmp_dir / "atomic.json"
            with (
                patch("gamelingo.config.os.replace", side_effect=PermissionError("locked")),
                patch("gamelingo.config.time.sleep"),
            ):
                with self.assertRaises(PermissionError):
                    save_config(AppConfig(), target)
            self.assertEqual(list(tmp_dir.glob("*.tmp")), [])

    def test_overlay_hidden_start_negative_coords_cross_dir_and_destroy_safe(self) -> None:
        import tkinter as tk

        from gamelingo.overlay import SubtitleOverlay

        try:
            root = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(str(exc))
        root.withdraw()
        try:
            monitors = [(0, 0, 1920, 1040), (-1920, 0, 0, 1080)]
            with patch("gamelingo.overlay.get_monitor_rects", return_value=monitors):
                ov = SubtitleOverlay(root, visible=False, x=-1200, y=120, show_original=True)
                self.assertEqual(ov.win.state(), "withdrawn")
                self.assertEqual(ov._anchor_x, -1200)
                self.assertEqual(ov._anchor_y, 120)

                ov.set_visible(True)
                ov.set_live_entry("in", "Enemy mid", "中路有敌人")
                ov.push_entry("out", "收到", "Copy that")
                # Cross-direction finalized entry must NOT wipe the incoming live line
                self.assertIsNotNone(ov._live)
                assert ov._live is not None
                self.assertEqual(ov._live.direction, "in")
                self.assertEqual(ov._live.translated, "中路有敌人")

                # Same-direction finalized entry clears the live line
                ov.push_entry("in", "Enemy mid", "中路有敌人", "EN")
                self.assertIsNone(ov._live)

                # Calling lifecycle methods after destroy() must not raise TclError
                ov.destroy()
                ov._tick_cleanup()
                ov.set_live_entry("in", "after destroy", "不会崩溃")
                ov.push_entry("in", "after destroy", "不会崩溃")
                ov.clear()
        finally:
            root.destroy()

    def test_main_crash_log_redacts_secrets(self) -> None:
        import main as app_main

        fake_api_key = "AIza" + "SyFakeRegressionTestKey1234567890"
        fake_voice_id = "voice_shiroha_custom_017"
        raw = f"RuntimeError: auth failed for {fake_api_key} using {fake_voice_id} at line 42"
        redacted = app_main.redact_crash_text(raw)
        self.assertNotIn(fake_api_key, redacted)
        self.assertNotIn(fake_voice_id, redacted)
        self.assertEqual(redacted.count("[REDACTED]"), 2)
        self.assertIn("at line 42", redacted)

        with tempfile.TemporaryDirectory() as tmp:
            log_path = Path(tmp) / "gamelingo-crash.log"
            err_buf = io.StringIO()
            try:
                raise RuntimeError(f"boom {fake_api_key} / {fake_voice_id}")
            except RuntimeError as exc:
                with (
                    patch.object(app_main, "_crash_log_path", return_value=log_path),
                    patch("sys.stderr", err_buf),
                ):
                    app_main._write_crash_log("UnitTest", type(exc), exc, exc.__traceback__)
            written = log_path.read_text(encoding="utf-8")
            self.assertNotIn(fake_api_key, written)
            self.assertNotIn(fake_voice_id, written)
            self.assertIn("[REDACTED]", written)
            self.assertIn("UnitTest", written)


class TestRedTeamRegressionsV017(unittest.TestCase):
    def test_portaudio_abort_uses_pa_abort_stream_and_ignores_closed(self) -> None:
        mgr = _PortAudioManager()
        aborted_handles: list[object] = []
        stopped: list[int] = []

        class _WpatchStyleStream:
            def __init__(self) -> None:
                self._stream = object()
                self._is_running = True

            def stop_stream(self) -> None:
                stopped.append(1)

            def close(self) -> None:
                self._is_running = False

        class _FakePa:
            def open(self, **_kwargs):
                return _WpatchStyleStream()

            def terminate(self) -> None:
                pass

        fake_mod = MagicMock()
        fake_mod.PyAudio.side_effect = lambda: _FakePa()
        fake_mod.pa.abort_stream.side_effect = lambda h: aborted_handles.append(h)

        with patch("gamelingo.audio.pyaudio", fake_mod):
            s = mgr.open_stream(output=True)
            mgr.abort_stream(s)
            self.assertEqual(aborted_handles, [s._stream])
            self.assertFalse(s._is_running)
            self.assertEqual(stopped, [])

            # After close_stream, abort_stream must be a safe no-op (zero UAF risk)
            mgr.close_stream(s)
            mgr.abort_stream(s)
            self.assertEqual(len(aborted_handles), 1)
            mgr.shutdown()

    def test_live_status_ready_clears_overlay_warning(self) -> None:
        import queue as _queue
        from gamelingo.app import GameLingoApp

        app = GameLingoApp.__new__(GameLingoApp)
        app._shutting_down = False
        app._ui_queue = _queue.Queue()

        app._on_live_session_status("incoming", "正在连接 gemini-live-1 长连接...")
        app._on_live_session_status("incoming", "gemini-live-1 长连接已就绪（极速流式）")

        events = []
        while not app._ui_queue.empty():
            events.append(app._ui_queue.get_nowait())
        kinds = [k for k, _ in events]
        self.assertIn("overlay_status", kinds)
        self.assertIn("refresh_badge", kinds)

    def test_two_pending_turns_do_not_drop_second_on_rotate(self) -> None:
        import json as _json

        closed_at: list[int] = []
        received_finals: list[str] = []

        class _TwoTurnWs:
            def __init__(self) -> None:
                self.sent_ends = 0
                self.closed = False
                self._turn_done = 0

            async def send(self, raw):
                msg = _json.loads(raw)
                if msg.get("realtimeInput", {}).get("audioStreamEnd"):
                    self.sent_ends += 1

            async def recv(self):
                return _json.dumps({"setupComplete": {}})

            async def close(self):
                self.closed = True
                closed_at.append(self._turn_done)

            def __aiter__(self):
                async def gen():
                    # Wait until both utterances have flushed audioStreamEnd
                    for _ in range(50):
                        if self.sent_ends >= 2:
                            break
                        await asyncio.sleep(0.005)
                    yield _json.dumps({"goAway": {"timeLeft": "30s"}})
                    await asyncio.sleep(0.02)
                    self._turn_done = 1
                    yield _json.dumps(
                        {"serverContent": {"outputTranscription": {"text": "Turn1"}, "turnComplete": True}}
                    )
                    await asyncio.sleep(0.03)
                    if self.closed:
                        return
                    self._turn_done = 2
                    yield _json.dumps(
                        {"serverContent": {"outputTranscription": {"text": "Turn2"}, "turnComplete": True}}
                    )
                    for _ in range(50):
                        if self.closed:
                            return
                        await asyncio.sleep(0.005)

                return gen()

        ws_inst = _TwoTurnWs()

        class _FakeConnect:
            def __init__(self, *a, **kw):
                pass

            async def __aenter__(self):
                return ws_inst

            async def __aexit__(self, *exc):
                return False

        s = PersistentLiveListenSession(
            api_key="k",
            on_turn_complete=lambda _o, t, _lg: received_finals.append(t),
        )

        async def _run() -> str:
            s._in_queue = asyncio.Queue()
            now = time.monotonic()
            pending = [
                ("audio", b"\x01\x00" * 800, now),
                ("end", b"", now),
                ("audio", b"\x02\x00" * 800, now),
                ("end", b"", now),
            ]
            with patch("gamelingo.gemini_live_client.websockets.connect", _FakeConnect):
                return await asyncio.wait_for(s._run_one_connection(pending, quiet=True), timeout=2.0)

        reason = asyncio.run(_run())
        self.assertEqual(reason, "rotate")
        self.assertEqual(received_finals, ["Turn1", "Turn2"])
        self.assertEqual(closed_at, [2])

    def test_interrupted_does_not_flush_38_tts_audio(self) -> None:
        import json as _json

        script = [
            _json.dumps({"serverContent": {"outputTranscription": {"text": "Part"}, "interrupted": True}}),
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

        interrupted_calls: list[int] = []
        s = PersistentLiveListenSession(
            api_key="k",
            suppress_audio=True,
            on_interrupted=lambda: interrupted_calls.append(1),
        )

        async def _run() -> None:
            s._in_queue = asyncio.Queue()
            with patch("gamelingo.gemini_live_client.websockets.connect", _FakeConnect):
                await asyncio.wait_for(s._run_one_connection([], quiet=True), timeout=2.0)

        asyncio.run(_run())
        self.assertEqual(interrupted_calls, [])

    def test_voice_preprocessor_preserves_quiet_0020_speech_without_pumping_0015_fan(self) -> None:
        vp = VoicePreProcessor(sample_rate=16000)
        # Quiet night speech (~0.020 RMS, amp ~= 0.0283) for 1.25 s (25 frames) must stay boosted
        quiet = _make_sine_pcm16(400.0, 0.05, rate=16000, amp=0.0283)
        rms_in = pcm16_rms(quiet)
        out_q = quiet
        for _ in range(25):
            out_q = vp.process(quiet)
        self.assertGreater(pcm16_rms(out_q), rms_in * 2.5)

    def test_config_loads_utf8_bom_without_corrupt_backup(self) -> None:
        from gamelingo.config import last_config_load_warning

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.local.json"
            path.write_bytes(b'\xef\xbb\xbf{"ptt_key": "MOUSE4", "silence_ms": 500}')
            loaded = load_config(path)
            self.assertEqual(loaded.ptt_key, "MOUSE4")
            self.assertEqual(loaded.silence_ms, 500)
            self.assertEqual(last_config_load_warning(), "")
            self.assertEqual(list(Path(tmp).glob("*.corrupt.*.bak")), [])


if __name__ == "__main__":
    unittest.main()
