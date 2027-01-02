"""Windows WASAPI loopback capture, microphone streaming/PTT, and thread-safe PortAudio engine.

Thread-safety design:
PortAudio's Pa_Initialize() / Pa_Terminate() are NOT thread-safe on Windows and will trigger
`pa_front.c:233 Assertion failed: defaultOutputDevice < deviceCount` if multiple threads
instantiate PyAudio concurrently. All PyAudio lifecycle and stream open/close calls therefore
go through the single serialized `_PortAudioManager`.
"""

from __future__ import annotations

import collections
import math
import queue
import threading
import time
from dataclasses import dataclass
from typing import Callable

import numpy as np

try:
    import pyaudiowpatch as pyaudio
except ImportError:  # pragma: no cover - allows non-Windows unit testing
    pyaudio = None  # type: ignore[assignment]


class _PortAudioManager:
    """Process-wide serialized PyAudio singleton preventing Pa_Initialize/Pa_Terminate races."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._pa = None
        self._open_streams: set[int] = set()

    @property
    def active_stream_count(self) -> int:
        with self._lock:
            return len(self._open_streams)

    def open_stream(self, **kwargs):
        if pyaudio is None:
            raise RuntimeError("缺少 PyAudioWPatch 依赖。")
        with self._lock:
            if self._pa is None:
                self._pa = pyaudio.PyAudio()
            stream = self._pa.open(**kwargs)
            self._open_streams.add(id(stream))
            return stream

    def close_stream(self, stream) -> None:
        if stream is None:
            return
        with self._lock:
            sid = id(stream)
            if sid not in self._open_streams:
                return
            self._open_streams.discard(sid)
            try:
                stream.stop_stream()
            except Exception:
                pass
            try:
                stream.close()
            except Exception:
                pass

    def enumerate_devices(self, *, force_reinit: bool = False) -> "AudioDeviceList":
        if pyaudio is None:
            return AudioDeviceList(loopbacks=[], mics=[], outputs=[])
        with self._lock:
            if force_reinit and not self._open_streams and self._pa is not None:
                try:
                    self._pa.terminate()
                except Exception:
                    pass
                self._pa = None
            if self._pa is None:
                self._pa = pyaudio.PyAudio()
            return _enumerate_from_pa(self._pa)

    def shutdown(self) -> None:
        with self._lock:
            if self._pa is not None and not self._open_streams:
                try:
                    self._pa.terminate()
                except Exception:
                    pass
                self._pa = None


_PA_MANAGER = _PortAudioManager()


def shutdown_audio_engine() -> None:
    """Cleanly terminate the shared PortAudio instance on application exit."""
    _PA_MANAGER.shutdown()


@dataclass(frozen=True)
class AudioDevice:
    index: int
    name: str
    max_input_channels: int
    max_output_channels: int
    default_sample_rate: int
    is_loopback: bool
    is_default: bool = False


@dataclass
class AudioDeviceList:
    loopbacks: list[AudioDevice]
    mics: list[AudioDevice]
    outputs: list[AudioDevice]


def pcm16_rms(pcm16_bytes: bytes) -> float:
    """Compute normalized RMS energy in [0.0, 1.0] for int16 PCM bytes."""
    if not pcm16_bytes:
        return 0.0
    arr = np.frombuffer(pcm16_bytes, dtype=np.int16)
    if arr.size == 0:
        return 0.0
    f = arr.astype(np.float32) / 32768.0
    return float(np.sqrt(np.mean(f * f)))


def _downmix_to_mono(samples: np.ndarray, src_channels: int) -> np.ndarray:
    """Downmix interleaved PCM float32 samples to mono.

    For 5.1/7.1 surround (ch >= 6, standard Windows FL/FR/FC/LFE/BL/BR/... order), drops the
    LFE subwoofer channel (index 3) and weights FL/FR/Center cleanly so explosion bass does not
    drown teammate dialogue and silent rear channels do not dilute voice level.
    """
    ch = max(1, int(src_channels))
    usable = (samples.size // ch) * ch
    if usable == 0:
        return np.zeros((0,), dtype=np.float32)
    if ch == 1:
        return samples[:usable]
    frames = samples[:usable].reshape(-1, ch)
    if ch == 2:
        return (frames[:, 0] + frames[:, 1]) * np.float32(0.5)
    if ch >= 6:
        mono = (
            frames[:, 0] * np.float32(0.32)
            + frames[:, 1] * np.float32(0.32)
            + frames[:, 2] * np.float32(0.45)
        )
        # Skip index 3 (LFE subwoofer) and fold surround channels softly
        for idx in range(4, ch):
            mono = mono + frames[:, idx] * np.float32(0.12)
        return np.clip(mono, -32768.0, 32767.0)
    return frames.mean(axis=1)


def _design_antialias_fir(src_rate: int, dst_rate: int, num_taps: int = 31) -> np.ndarray:
    """Design a Blackman-windowed sinc low-pass FIR filter for anti-aliased decimation."""
    fc = 0.45 * (dst_rate / float(src_rate))
    half = num_taps // 2
    n = np.arange(-half, half + 1, dtype=np.float32)
    h = np.sinc(2.0 * fc * n) * np.blackman(num_taps).astype(np.float32)
    h_sum = float(np.sum(h))
    if h_sum != 0.0:
        h /= h_sum
    return h.astype(np.float32)


def _lowpass_antialias(mono: np.ndarray, src_rate: int, dst_rate: int) -> np.ndarray:
    """Apply a windowed-sinc low-pass FIR filter before downsampling (stateless one-shot)."""
    if src_rate <= dst_rate or mono.size < 16:
        return mono
    h = _design_antialias_fir(src_rate, dst_rate, num_taps=15)
    return np.convolve(mono, h, mode="same").astype(np.float32)


class AudioResampler:
    """Stateful click-free downmixer & resampler for continuous 50 ms streaming chunks.

    Maintains overlap-save FIR filter tail and continuous sample phase across chunks, avoiding
    the 20 Hz chunk-boundary clicks caused by stateless per-chunk zero-padded convolution.
    Uses exact integer decimation for common Windows rates (e.g. 48 kHz -> 16 kHz = 3:1).
    """

    def __init__(self, src_rate: int, src_channels: int, dst_rate: int = 16000) -> None:
        self.src_rate = max(8000, int(src_rate))
        self.src_channels = max(1, int(src_channels))
        self.dst_rate = max(8000, int(dst_rate))
        self._h: np.ndarray | None = None
        if self.src_rate > self.dst_rate:
            self._h = _design_antialias_fir(self.src_rate, self.dst_rate, num_taps=31)
        self._int_ratio = (
            self.src_rate // self.dst_rate
            if (self.src_rate >= self.dst_rate and self.src_rate % self.dst_rate == 0)
            else 0
        )
        self._step = self.src_rate / float(self.dst_rate)
        self.reset()

    def reset(self) -> None:
        if self._h is not None:
            self._fir_tail = np.zeros(self._h.size - 1, dtype=np.float32)
        else:
            self._fir_tail = np.zeros((0,), dtype=np.float32)
        self._decim_offset = 0
        self._frac_pos = 0.0
        self._prev_sample: float | None = None

    def process(self, raw_bytes: bytes) -> bytes:
        if not raw_bytes:
            return b""
        samples = np.frombuffer(raw_bytes, dtype=np.int16).astype(np.float32)
        mono = _downmix_to_mono(samples, self.src_channels)
        if mono.size == 0:
            return b""
        if self.src_rate == self.dst_rate:
            return np.clip(mono, -32768.0, 32767.0).astype(np.int16).tobytes()

        if self._h is not None:
            ext = np.concatenate([self._fir_tail, mono])
            filtered = np.convolve(ext, self._h, mode="valid").astype(np.float32)
            self._fir_tail = ext[-(self._h.size - 1) :].copy()
        else:
            filtered = mono

        if self._int_ratio > 1:
            r = self._int_ratio
            out = filtered[self._decim_offset :: r]
            rem = (filtered.size - self._decim_offset) % r
            self._decim_offset = (r - rem) % r
            return np.clip(out, -32768.0, 32767.0).astype(np.int16).tobytes()

        # Non-integer rate (e.g. 44.1 kHz -> 16 kHz): continuous phase linear interpolation
        if self._prev_sample is None:
            work = filtered
            pos = self._frac_pos
        else:
            work = np.concatenate([np.array([self._prev_sample], dtype=np.float32), filtered])
            pos = self._frac_pos + 1.0
        n = work.size
        if n < 2 or pos > n - 1:
            self._prev_sample = float(work[-1])
            self._frac_pos = max(0.0, pos - (n - 1))
            return b""
        count = int(math.floor((n - 1 - pos) / self._step)) + 1
        positions = pos + np.arange(count, dtype=np.float64) * self._step
        idx0 = np.floor(positions).astype(np.int64)
        frac = (positions - idx0).astype(np.float32)
        idx1 = np.minimum(idx0 + 1, n - 1)
        out = work[idx0] * (1.0 - frac) + work[idx1] * frac
        next_pos = float(positions[-1] + self._step) if count > 0 else pos
        self._frac_pos = next_pos - (n - 1)
        self._prev_sample = float(work[-1])
        return np.clip(out, -32768.0, 32767.0).astype(np.int16).tobytes()


class HighPassFilter:
    """Stateful 2nd-order Butterworth high-pass biquad filter (default 85 Hz at 16 kHz).

    Strips DC offset, PC fan hum, desk thumps, and sub-bass game explosion rumble cleanly
    without touching human speech formants.
    """

    def __init__(self, cutoff_hz: float = 85.0, sample_rate: int = 16000) -> None:
        sr = max(8000.0, float(sample_rate))
        fc = max(10.0, min(sr * 0.4, float(cutoff_hz)))
        w0 = 2.0 * math.pi * fc / sr
        cos_w0 = math.cos(w0)
        alpha = math.sin(w0) / math.sqrt(2.0)  # Q = 1/sqrt(2) Butterworth
        a0 = 1.0 + alpha
        self._b0 = ((1.0 + cos_w0) * 0.5) / a0
        self._b1 = (-(1.0 + cos_w0)) / a0
        self._b2 = ((1.0 + cos_w0) * 0.5) / a0
        self._a1 = (-2.0 * cos_w0) / a0
        self._a2 = (1.0 - alpha) / a0
        self._z1 = 0.0
        self._z2 = 0.0

    def reset(self) -> None:
        self._z1 = 0.0
        self._z2 = 0.0

    def process_float(self, x: np.ndarray) -> np.ndarray:
        if x.size == 0:
            return x
        b0, b1, b2, a1, a2 = self._b0, self._b1, self._b2, self._a1, self._a2
        z1, z2 = self._z1, self._z2
        out = np.empty_like(x, dtype=np.float32)
        for i, xi in enumerate(x.tolist()):
            yi = b0 * xi + z1
            z1 = b1 * xi - a1 * yi + z2
            z2 = b2 * xi - a2 * yi
            out[i] = yi
        self._z1 = z1
        self._z2 = z2
        return out

    def process(self, pcm16: bytes) -> bytes:
        if not pcm16:
            return b""
        x = np.frombuffer(pcm16, dtype=np.int16).astype(np.float32) / 32768.0
        y = self.process_float(x)
        return np.clip(y * 32767.0, -32768.0, 32767.0).astype(np.int16).tobytes()


class VoicePreProcessor:
    """Stateful studio-style mic conditioner: 85 Hz Butterworth HPF + adaptive-floor soft AGC.

    - Removes DC offset & low-frequency desk/fan rumble (< 85 Hz) via stateful 2nd-order
      Butterworth high-pass filter (zero clicks across 50 ms chunks).
    - Tracks an adaptive ambient noise floor so steady PC fan / breathing pauses between words
      are NOT pumped up to 4x gain; boosts quiet speech smoothly toward ~0.14 RMS (-17 dBFS)
      with fast shout attack and tanh soft limiter.
    """

    def __init__(
        self,
        *,
        sample_rate: int = 16000,
        hpf_cutoff_hz: float = 85.0,
        hpf_window: int = 141,  # retained for backwards-compatible signature
        target_rms: float = 0.14,
        noise_floor: float = 0.006,
        max_gain: float = 4.0,
        min_gain: float = 0.65,
    ) -> None:
        self._sample_rate = max(8000, int(sample_rate))
        self._hpf = HighPassFilter(cutoff_hz=hpf_cutoff_hz, sample_rate=self._sample_rate)
        self.target_rms = float(target_rms)
        self.noise_floor = float(noise_floor)
        self.max_gain = float(max_gain)
        self.min_gain = float(min_gain)
        self._noise_est = float(noise_floor)
        self._gain = 1.0

    def reset(self) -> None:
        self._hpf.reset()
        self._noise_est = float(self.noise_floor)
        self._gain = 1.0

    def process(self, pcm16_16k: bytes) -> bytes:
        if not pcm16_16k:
            return b""
        x = np.frombuffer(pcm16_16k, dtype=np.int16).astype(np.float32) / 32768.0
        if x.size == 0:
            return b""

        y = self._hpf.process_float(x)

        # Adaptive ambient noise-floor tracker prevents pumping steady fan/room hiss between words
        rms = float(np.sqrt(np.mean(y * y)))
        if rms < self._noise_est * 1.8:
            self._noise_est = min(0.025, max(0.002, self._noise_est * 0.94 + rms * 0.06))

        speech_gate = max(self.noise_floor, self._noise_est * 2.2)
        if rms < speech_gate:
            self._gain = self._gain * 0.90 + 1.0 * 0.10
        else:
            desired = min(self.max_gain, max(self.min_gain, self.target_rms / rms))
            if desired < self._gain:
                self._gain = self._gain * 0.45 + desired * 0.55
            else:
                self._gain = self._gain * 0.72 + desired * 0.28

        out = y * self._gain
        # Smooth tanh soft limiter prevents hard clipping on sudden loud callouts
        out = 0.92 * np.tanh(out / 0.92)
        return np.clip(out * 32767.0, -32768.0, 32767.0).astype(np.int16).tobytes()


def downmix_and_resample_pcm16(
    raw_bytes: bytes,
    src_rate: int,
    src_channels: int,
    dst_rate: int = 16000,
) -> bytes:
    """Convert interleaved multi-channel PCM16 bytes to anti-aliased mono PCM16 at dst_rate."""
    if not raw_bytes:
        return b""
    samples = np.frombuffer(raw_bytes, dtype=np.int16).astype(np.float32)
    mono = _downmix_to_mono(samples, src_channels)
    if mono.size == 0:
        return b""
    if src_rate != dst_rate and mono.size > 1:
        if src_rate > dst_rate:
            mono = _lowpass_antialias(mono, src_rate, dst_rate)
        dst_len = max(1, int(round(mono.size * dst_rate / float(src_rate))))
        x_old = np.linspace(0.0, 1.0, num=mono.size, endpoint=False)
        x_new = np.linspace(0.0, 1.0, num=dst_len, endpoint=False)
        mono = np.interp(x_new, x_old, mono)
    mono = np.clip(mono, -32768.0, 32767.0).astype(np.int16)
    return mono.tobytes()


def prepare_output_pcm16(
    mono_pcm16: bytes,
    src_rate: int,
    dst_rate: int,
    dst_channels: int,
    gain: float = 1.0,
) -> bytes:
    """Resample mono PCM16, apply volume gain, and map channels to match an output device."""
    if not mono_pcm16:
        return b""
    samples = np.frombuffer(mono_pcm16, dtype=np.int16).astype(np.float32)
    if samples.size == 0:
        return b""
    if src_rate != dst_rate and samples.size > 1:
        dst_len = max(1, int(round(samples.size * dst_rate / float(src_rate))))
        x_old = np.linspace(0.0, 1.0, num=samples.size, endpoint=False)
        x_new = np.linspace(0.0, 1.0, num=dst_len, endpoint=False)
        samples = np.interp(x_new, x_old, samples)
    g = max(0.0, min(2.0, float(gain)))
    if g != 1.0:
        samples = samples * g
    samples_i16 = np.clip(samples, -32768.0, 32767.0).astype(np.int16)
    ch = max(1, int(dst_channels))
    if ch == 2:
        samples_i16 = np.repeat(samples_i16[:, np.newaxis], 2, axis=1).reshape(-1)
    elif ch > 2:
        out = np.zeros((samples_i16.size, ch), dtype=np.int16)
        out[:, 0] = samples_i16
        out[:, 1] = samples_i16
        samples_i16 = out.reshape(-1)
    return samples_i16.tobytes()


def devices_share_endpoint(loopback_name: str, output_name: str) -> bool:
    """Return True if a loopback device and playback output point to the same Windows endpoint."""
    lb = (loopback_name or "").strip().lower()
    out = (output_name or "").strip().lower()
    if not lb or not out:
        return False
    if lb.endswith("[loopback]"):
        lb = lb[: -len("[loopback]")].strip()
    return lb == out


class EchoGate:
    """Thread-safe mute window preventing capture from hearing local playback."""

    def __init__(self, tail_s: float = 0.28) -> None:
        self._tail_s = max(0.0, float(tail_s))
        self._lock = threading.Lock()
        self._playing = False
        self._blocked_until = 0.0

    def set_playing(self, active: bool) -> None:
        with self._lock:
            self._playing = bool(active)
            if not active:
                self._blocked_until = max(self._blocked_until, time.monotonic() + self._tail_s)

    def is_blocked(self) -> bool:
        with self._lock:
            return self._playing or (time.monotonic() < self._blocked_until)

    def reset(self) -> None:
        with self._lock:
            self._playing = False
            self._blocked_until = 0.0


def _enumerate_from_pa(p) -> AudioDeviceList:
    try:
        wasapi_info = p.get_host_api_info_by_type(pyaudio.paWASAPI)
        wasapi_idx = int(wasapi_info["index"])
        default_out_idx = int(wasapi_info.get("defaultOutputDevice", -1))
        default_in_idx = int(wasapi_info.get("defaultInputDevice", -1))
    except OSError:
        wasapi_idx = -1
        default_out_idx = -1
        default_in_idx = -1

    loopbacks: list[AudioDevice] = []
    mics: list[AudioDevice] = []
    outputs: list[AudioDevice] = []

    for info in p.get_loopback_device_info_generator():
        name = str(info.get("name", "")).strip()
        max_in = int(info.get("maxInputChannels", 0))
        rate = int(info.get("defaultSampleRate", 0))
        if not name or name == "[Loopback]" or max_in <= 0 or rate <= 0:
            continue
        loopbacks.append(
            AudioDevice(
                index=int(info["index"]),
                name=name,
                max_input_channels=max_in,
                max_output_channels=int(info["maxOutputChannels"]),
                default_sample_rate=rate,
                is_loopback=True,
            )
        )

    for idx in range(p.get_device_count()):
        info = p.get_device_info_by_index(idx)
        if int(info.get("hostApi", -1)) != wasapi_idx and wasapi_idx != -1:
            continue
        if info.get("isLoopbackDevice", False):
            continue
        max_in = int(info.get("maxInputChannels", 0))
        max_out = int(info.get("maxOutputChannels", 0))
        rate = int(info.get("defaultSampleRate", 0))
        name = str(info.get("name", "")).strip()
        if not name or rate <= 0:
            continue
        dev = AudioDevice(
            index=idx,
            name=name,
            max_input_channels=max_in,
            max_output_channels=max_out,
            default_sample_rate=rate,
            is_loopback=False,
            is_default=(idx == default_in_idx or idx == default_out_idx),
        )
        if max_in > 0:
            mics.append(dev)
        if max_out > 0:
            outputs.append(dev)

    return AudioDeviceList(loopbacks=loopbacks, mics=mics, outputs=outputs)


def list_audio_devices(*, force_reinit: bool = False) -> AudioDeviceList:
    """Thread-safely enumerate WASAPI loopback, microphone, and playback devices."""
    return _PA_MANAGER.enumerate_devices(force_reinit=force_reinit)


def find_device_by_name(devices: list[AudioDevice], target_name: str) -> AudioDevice | None:
    if not target_name:
        return None
    for d in devices:
        if d.name == target_name:
            return d
    lower = target_name.lower()
    for d in devices:
        if lower in d.name.lower():
            return d
    return None


class VadSegmenter:
    """Energy-based speech segmenter with pre-roll buffer (pure Python for easy testing)."""

    def __init__(
        self,
        threshold: float = 0.015,
        frame_ms: int = 50,
        pre_roll_ms: int = 250,
        silence_ms: int = 650,
        min_speech_ms: int = 300,
        max_utterance_s: float = 8.0,
    ) -> None:
        self.threshold = float(threshold)
        self.frame_ms = max(10, int(frame_ms))
        self.pre_roll_frames = max(1, pre_roll_ms // self.frame_ms)
        self.silence_frames = max(1, silence_ms // self.frame_ms)
        self.min_speech_frames = max(1, min_speech_ms // self.frame_ms)
        self.max_frames = max(self.min_speech_frames + 1, int(max_utterance_s * 1000 / self.frame_ms))

        self._pre_roll: collections.deque[bytes] = collections.deque(maxlen=self.pre_roll_frames)
        self._buffer: list[bytes] = []
        self._in_speech = False
        self._silent_count = 0
        self._voiced_count = 0

    def update_params(
        self,
        threshold: float,
        silence_ms: int,
        min_speech_ms: int,
        max_utterance_s: float,
    ) -> None:
        self.threshold = float(threshold)
        self.silence_frames = max(1, silence_ms // self.frame_ms)
        self.min_speech_frames = max(1, min_speech_ms // self.frame_ms)
        self.max_frames = max(self.min_speech_frames + 1, int(max_utterance_s * 1000 / self.frame_ms))

    def feed(self, pcm16_16k_frame: bytes) -> bytes | None:
        rms = pcm16_rms(pcm16_16k_frame)
        is_voiced = rms >= self.threshold

        if not self._in_speech:
            self._pre_roll.append(pcm16_16k_frame)
            if is_voiced:
                self._in_speech = True
                self._buffer = list(self._pre_roll)
                self._pre_roll.clear()
                self._silent_count = 0
                self._voiced_count = 1
            return None

        self._buffer.append(pcm16_16k_frame)
        if is_voiced:
            self._silent_count = 0
            self._voiced_count += 1
        else:
            self._silent_count += 1

        if self._silent_count >= self.silence_frames or len(self._buffer) >= self.max_frames:
            utterance = b"".join(self._buffer)
            voiced = self._voiced_count
            self.reset()
            if voiced >= self.min_speech_frames:
                return utterance
        return None

    def flush(self) -> bytes | None:
        if not self._in_speech or self._voiced_count < self.min_speech_frames:
            self.reset()
            return None
        utterance = b"".join(self._buffer)
        self.reset()
        return utterance

    def reset(self) -> None:
        self._buffer.clear()
        self._pre_roll.clear()
        self._in_speech = False
        self._silent_count = 0
        self._voiced_count = 0


class StreamingVadSegmenter:
    """Low-latency streaming VAD supporting both Silero neural speech detection and RMS gating."""

    def __init__(
        self,
        threshold: float = 0.015,
        frame_ms: int = 50,
        pre_roll_ms: int = 300,
        silence_ms: int = 600,
        min_onset_frames: int = 2,
        max_utterance_s: float = 8.0,
        neural_detector=None,
        use_neural_vad: bool = False,
        speech_prob_threshold: float = 0.50,
    ) -> None:
        self.threshold = float(threshold)
        self.frame_ms = max(10, int(frame_ms))
        self.pre_roll_frames = max(1, pre_roll_ms // self.frame_ms)
        self.silence_frames = max(1, silence_ms // self.frame_ms)
        self.min_onset_frames = max(1, int(min_onset_frames))
        self.max_frames = max(self.min_onset_frames + 2, int(max_utterance_s * 1000 / self.frame_ms))
        self._neural_detector = neural_detector
        self.use_neural_vad = bool(use_neural_vad and neural_detector is not None)
        self.speech_prob_threshold = max(0.10, min(0.95, float(speech_prob_threshold)))

        self._pre_roll: collections.deque[bytes] = collections.deque(maxlen=self.pre_roll_frames)
        self._pending: list[bytes] = []
        self._streaming = False
        self._silent_count = 0
        self._sent_frames = 0
        self._zero_silence_frames = 0
        self._meter_level = 0.0

    @property
    def neural_active(self) -> bool:
        return bool(self.use_neural_vad and self._neural_detector is not None)

    @property
    def meter_level(self) -> float:
        """Latest normalized meter value in [0.0, 1.0] (speech probability in neural mode, else RMS)."""
        return self._meter_level

    def update_params(
        self,
        threshold: float,
        silence_ms: int,
        max_utterance_s: float = 8.0,
        *,
        use_neural_vad: bool | None = None,
        speech_prob_threshold: float | None = None,
    ) -> None:
        self.threshold = float(threshold)
        self.silence_frames = max(1, silence_ms // self.frame_ms)
        self.max_frames = max(self.min_onset_frames + 2, int(max_utterance_s * 1000 / self.frame_ms))
        if use_neural_vad is not None:
            self.use_neural_vad = bool(use_neural_vad and self._neural_detector is not None)
        if speech_prob_threshold is not None:
            self.speech_prob_threshold = max(0.10, min(0.95, float(speech_prob_threshold)))

    def feed(self, pcm16_16k_frame: bytes) -> list[tuple[str, bytes]]:
        rms = pcm16_rms(pcm16_16k_frame)
        if self.neural_active and self._neural_detector is not None:
            if (not self._streaming) and rms < 0.0015:
                prob = 0.0
                self._zero_silence_frames += 1
                if self._zero_silence_frames == 12:
                    self._neural_detector.reset()
            else:
                self._zero_silence_frames = 0
                prob = float(self._neural_detector.speech_probability(pcm16_16k_frame))
            self._meter_level = max(0.0, min(1.0, prob))
            if self._streaming:
                # Slightly lower release threshold prevents clipping soft consonants mid-sentence
                is_voiced = (prob >= self.speech_prob_threshold * 0.72) and (rms >= 0.003)
            else:
                is_voiced = (prob >= self.speech_prob_threshold) and (rms >= 0.005)
        else:
            self._meter_level = min(1.0, rms * 14.0)
            is_voiced = rms >= self.threshold

        events: list[tuple[str, bytes]] = []

        if not self._streaming:
            if is_voiced:
                self._pending.append(pcm16_16k_frame)
                if len(self._pending) >= self.min_onset_frames:
                    burst = b"".join(list(self._pre_roll) + self._pending)
                    self._pre_roll.clear()
                    self._pending.clear()
                    self._streaming = True
                    self._silent_count = 0
                    self._sent_frames = self.min_onset_frames
                    events.append(("chunk", burst))
            else:
                if self._pending:
                    for f in self._pending:
                        self._pre_roll.append(f)
                    self._pending.clear()
                self._pre_roll.append(pcm16_16k_frame)
            return events

        events.append(("chunk", pcm16_16k_frame))
        self._sent_frames += 1
        if is_voiced:
            self._silent_count = 0
        else:
            self._silent_count += 1

        if self._silent_count >= self.silence_frames or self._sent_frames >= self.max_frames:
            self._streaming = False
            self._silent_count = 0
            self._sent_frames = 0
            events.append(("end", b""))
        return events

    def flush(self) -> list[tuple[str, bytes]]:
        was_streaming = self._streaming
        self.reset()
        return [("end", b"")] if was_streaming else []

    def reset(self) -> None:
        self._pre_roll.clear()
        self._pending.clear()
        self._streaming = False
        self._silent_count = 0
        self._sent_frames = 0
        self._zero_silence_frames = 0
        self._meter_level = 0.0
        if self._neural_detector is not None:
            self._neural_detector.reset()


class LoopbackFrameAssembler:
    """Reassembles irregular WASAPI loopback reads into exact 50 ms 16 kHz frames without dropping audio.

    WASAPI loopback pauses delivery when the playback endpoint is silent, and during active playback
    can deliver slightly fewer than 50 ms of frames on a poll tick. Unlike clearing the partial buffer
    (which drops syllables mid-word), this class keeps partial audio across polls and only pads/emits
    silence after a genuine idle gap (idle_timeout_s) with zero new bytes.
    """

    def __init__(self, frame_bytes: int = 1600, idle_timeout_s: float = 0.09) -> None:
        self.frame_bytes = max(2, int(frame_bytes))
        self.idle_timeout_s = max(0.05, float(idle_timeout_s))
        self._buf = bytearray()
        self._silent = bytes(self.frame_bytes)
        self._last_audio_t: float | None = None

    def push_audio(self, pcm16k: bytes, now: float) -> list[bytes]:
        if not pcm16k:
            return []
        self._last_audio_t = now
        self._buf.extend(pcm16k)
        out: list[bytes] = []
        while len(self._buf) >= self.frame_bytes:
            out.append(bytes(self._buf[: self.frame_bytes]))
            del self._buf[: self.frame_bytes]
        return out

    def on_idle_tick(self, now: float) -> list[bytes]:
        """Called on a 50 ms tick when no new loopback audio was available."""
        if self._last_audio_t is not None and (now - self._last_audio_t) < self.idle_timeout_s:
            return []
        if self._buf:
            # Preserve any trailing real speech by zero-padding once instead of discarding it
            padded = bytes(self._buf) + bytes(self.frame_bytes - len(self._buf))
            self._buf.clear()
            return [padded]
        return [self._silent]

    def reset(self) -> None:
        self._buf.clear()
        self._last_audio_t = None


class StreamingLoopbackListener:
    """WASAPI loopback capture streaming live speech chunks with optional EchoGate."""

    def __init__(
        self,
        device: AudioDevice,
        segmenter: StreamingVadSegmenter,
        on_chunk: Callable[[bytes], None],
        on_end: Callable[[], None],
        on_level: Callable[[float], None],
        on_error: Callable[[str], None],
        echo_gate: EchoGate | None = None,
    ) -> None:
        self._device = device
        self._segmenter = segmenter
        self._on_chunk = on_chunk
        self._on_end = on_end
        self._on_level = on_level
        self._on_error = on_error
        self._echo_gate = echo_gate
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None

    def set_echo_gate(self, echo_gate: EchoGate | None) -> None:
        self._echo_gate = echo_gate

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._run, name="GameLingo-StreamLoopback", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=2.0)
        self._thread = None

    def _run(self) -> None:
        if pyaudio is None:
            self._on_error("缺少 PyAudioWPatch，无法捕获 WASAPI 回环音频。")
            return
        stream = None
        was_blocked = False
        assembler = LoopbackFrameAssembler(frame_bytes=1600, idle_timeout_s=0.09)
        hpf = HighPassFilter(cutoff_hz=85.0, sample_rate=16000)

        def _process_frame(frame_16k: bytes) -> None:
            nonlocal was_blocked
            gate = self._echo_gate
            if gate is not None and gate.is_blocked():
                if not was_blocked:
                    assembler.reset()
                    hpf.reset()
                    for kind, _data in self._segmenter.flush():
                        if kind == "end":
                            self._on_end()
                    was_blocked = True
                self._on_level(0.0)
                return
            was_blocked = False
            events = self._segmenter.feed(frame_16k)
            self._on_level(self._segmenter.meter_level)
            for kind, data in events:
                if kind == "chunk":
                    self._on_chunk(data)
                elif kind == "end":
                    self._on_end()

        try:
            src_rate = max(8000, self._device.default_sample_rate)
            src_ch = max(1, min(8, self._device.max_input_channels))
            chunk_frames = max(256, int(src_rate * 0.05))
            resampler = AudioResampler(src_rate, src_ch, dst_rate=16000)

            stream = _PA_MANAGER.open_stream(
                format=pyaudio.paInt16,
                channels=src_ch,
                rate=src_rate,
                frames_per_buffer=chunk_frames,
                input=True,
                input_device_index=self._device.index,
            )

            last_tick_t = time.monotonic()
            while not self._stop_event.is_set():
                try:
                    avail = int(stream.get_read_available())
                except OSError as exc:
                    if not self._stop_event.is_set():
                        self._on_error(f"回环状态读取中断：{exc}")
                    break

                if avail < chunk_frames:
                    time.sleep(0.015)
                    now = time.monotonic()
                    if (now - last_tick_t) >= 0.05:
                        last_tick_t = now
                        if avail > 0:
                            try:
                                raw = stream.read(avail, exception_on_overflow=False)
                            except OSError:
                                raw = b""
                            if raw:
                                pcm16k = hpf.process(resampler.process(raw))
                                for frame in assembler.push_audio(pcm16k, now):
                                    _process_frame(frame)
                        else:
                            for frame in assembler.on_idle_tick(now):
                                _process_frame(frame)
                    continue

                last_tick_t = time.monotonic()
                try:
                    raw = stream.read(chunk_frames, exception_on_overflow=False)
                except OSError as exc:
                    if not self._stop_event.is_set():
                        self._on_error(f"回环读取中断：{exc}")
                    break

                pcm16k = hpf.process(resampler.process(raw))
                if not pcm16k:
                    continue
                for frame in assembler.push_audio(pcm16k, last_tick_t):
                    if self._stop_event.is_set():
                        break
                    _process_frame(frame)

            for kind, _data in self._segmenter.flush():
                if kind == "end":
                    self._on_end()
        except Exception as exc:
            self._on_error(f"启动回环捕获失败：{exc}")
        finally:
            self._on_level(0.0)
            _PA_MANAGER.close_stream(stream)


class StreamingMicListener:
    """Continuous physical microphone capture with streaming VAD for Open Mic / Toggle mode."""

    def __init__(
        self,
        device: AudioDevice,
        segmenter: StreamingVadSegmenter,
        on_chunk: Callable[[bytes], None],
        on_end: Callable[[], None],
        on_level: Callable[[float], None],
        on_error: Callable[[str], None],
        echo_gate: EchoGate | None = None,
    ) -> None:
        self._device = device
        self._segmenter = segmenter
        self._on_chunk = on_chunk
        self._on_end = on_end
        self._on_level = on_level
        self._on_error = on_error
        self._echo_gate = echo_gate
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None

    def set_echo_gate(self, echo_gate: EchoGate | None) -> None:
        self._echo_gate = echo_gate

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._run, name="GameLingo-OpenMic", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=2.0)
        self._thread = None

    def _run(self) -> None:
        if pyaudio is None:
            self._on_error("缺少 PyAudioWPatch，无法启动麦克风采集。")
            return
        stream = None
        was_blocked = False
        preproc = VoicePreProcessor(sample_rate=16000)
        try:
            src_rate = max(8000, self._device.default_sample_rate)
            src_ch = max(1, min(2, self._device.max_input_channels))
            chunk_frames = max(256, int(src_rate * 0.05))
            resampler = AudioResampler(src_rate, src_ch, dst_rate=16000)

            stream = _PA_MANAGER.open_stream(
                format=pyaudio.paInt16,
                channels=src_ch,
                rate=src_rate,
                frames_per_buffer=chunk_frames,
                input=True,
                input_device_index=self._device.index,
            )

            while not self._stop_event.is_set():
                try:
                    raw = stream.read(chunk_frames, exception_on_overflow=False)
                except OSError as exc:
                    if not self._stop_event.is_set():
                        self._on_error(f"麦克风读取中断：{exc}")
                    break
                gate = self._echo_gate
                if gate is not None and gate.is_blocked():
                    if not was_blocked:
                        preproc.reset()
                        resampler.reset()
                        for kind, _data in self._segmenter.flush():
                            if kind == "end":
                                self._on_end()
                        was_blocked = True
                    self._on_level(0.0)
                    continue
                was_blocked = False

                pcm16k = preproc.process(resampler.process(raw))
                events = self._segmenter.feed(pcm16k)
                self._on_level(self._segmenter.meter_level)
                for kind, data in events:
                    if kind == "chunk":
                        self._on_chunk(data)
                    elif kind == "end":
                        self._on_end()

            for kind, _data in self._segmenter.flush():
                if kind == "end":
                    self._on_end()
        except Exception as exc:
            self._on_error(f"启动麦克风失败：{exc}")
        finally:
            self._on_level(0.0)
            _PA_MANAGER.close_stream(stream)


class LivePttMicStreamer:
    """Streams physical mic PCM16k live directly into a persistent session while a Hold hotkey is pressed."""

    def __init__(
        self,
        on_chunk: Callable[[bytes], None],
        on_end: Callable[[int], None],
        on_level: Callable[[float], None],
        on_error: Callable[[str], None],
    ) -> None:
        self._on_chunk = on_chunk
        self._on_end = on_end
        self._on_level = on_level
        self._on_error = on_error
        self._recording = False
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._sent_bytes = 0

    @property
    def is_recording(self) -> bool:
        return self._recording

    def start(self, device: AudioDevice) -> None:
        with self._lock:
            if self._recording:
                return
            self._recording = True
            self._sent_bytes = 0
            self._stop_event.clear()
            self._thread = threading.Thread(
                target=self._run, args=(device,), name="GameLingo-LivePTT", daemon=True
            )
            self._thread.start()

    def stop(self) -> int:
        with self._lock:
            if not self._recording:
                return 0
            self._stop_event.set()
            thread = self._thread
        if thread and thread.is_alive():
            thread.join(timeout=2.0)
        with self._lock:
            self._recording = False
            self._thread = None
            total = self._sent_bytes
        self._on_level(0.0)
        return total

    def _run(self, device: AudioDevice) -> None:
        if pyaudio is None:
            self._on_error("缺少 PyAudioWPatch，无法录制麦克风。")
            return
        stream = None
        try:
            src_rate = max(8000, device.default_sample_rate)
            src_ch = max(1, min(2, device.max_input_channels))
            chunk_frames = max(256, int(src_rate * 0.05))
            stream = _PA_MANAGER.open_stream(
                format=pyaudio.paInt16,
                channels=src_ch,
                rate=src_rate,
                frames_per_buffer=chunk_frames,
                input=True,
                input_device_index=device.index,
            )
            start_t = time.monotonic()
            preproc = VoicePreProcessor(sample_rate=16000)
            resampler = AudioResampler(src_rate, src_ch, dst_rate=16000)
            # Buffer the first 100 ms (3200 bytes) before streaming so accidental tiny taps
            # never send dangling fragments without audioStreamEnd.
            min_onset_bytes = 3200
            onset_buf = bytearray()
            streaming_started = False
            while not self._stop_event.is_set() and (time.monotonic() - start_t) < 15.0:
                raw = stream.read(chunk_frames, exception_on_overflow=False)
                pcm16k = preproc.process(resampler.process(raw))
                self._on_level(min(1.0, pcm16_rms(pcm16k) * 14.0))
                if not pcm16k:
                    continue
                if not streaming_started:
                    onset_buf.extend(pcm16k)
                    if len(onset_buf) >= min_onset_bytes:
                        streaming_started = True
                        burst = bytes(onset_buf)
                        onset_buf.clear()
                        self._sent_bytes += len(burst)
                        self._on_chunk(burst)
                else:
                    self._sent_bytes += len(pcm16k)
                    self._on_chunk(pcm16k)
        except Exception as exc:
            self._on_error(f"长按录音失败：{exc}")
        finally:
            _PA_MANAGER.close_stream(stream)
            self._on_level(0.0)
            self._on_end(self._sent_bytes)


class LoopbackListener:
    """Legacy batch WASAPI loopback capture (retained for compatibility)."""

    def __init__(
        self,
        device: AudioDevice,
        segmenter: VadSegmenter,
        on_utterance: Callable[[bytes], None],
        on_level: Callable[[float], None],
        on_error: Callable[[str], None],
    ) -> None:
        self._device = device
        self._segmenter = segmenter
        self._on_utterance = on_utterance
        self._on_level = on_level
        self._on_error = on_error
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._run, name="GameLingo-Loopback", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=2.0)
        self._thread = None

    def _run(self) -> None:
        if pyaudio is None:
            self._on_error("缺少 PyAudioWPatch，无法捕获 WASAPI 回环音频。")
            return
        stream = None
        try:
            src_rate = max(8000, self._device.default_sample_rate)
            src_ch = max(1, min(8, self._device.max_input_channels))
            chunk_frames = max(256, int(src_rate * 0.05))
            stream = _PA_MANAGER.open_stream(
                format=pyaudio.paInt16,
                channels=src_ch,
                rate=src_rate,
                frames_per_buffer=chunk_frames,
                input=True,
                input_device_index=self._device.index,
            )
            while not self._stop_event.is_set():
                raw = stream.read(chunk_frames, exception_on_overflow=False)
                pcm16k = downmix_and_resample_pcm16(raw, src_rate, src_ch, 16000)
                self._on_level(min(1.0, pcm16_rms(pcm16k) * 14.0))
                utterance = self._segmenter.feed(pcm16k)
                if utterance:
                    self._on_utterance(utterance)
            tail = self._segmenter.flush()
            if tail:
                self._on_utterance(tail)
        except Exception as exc:
            self._on_error(f"启动回环捕获失败：{exc}")
        finally:
            self._on_level(0.0)
            _PA_MANAGER.close_stream(stream)


class MicPttRecorder:
    """On-demand physical microphone recorder (retained for compatibility)."""

    def __init__(
        self,
        on_level: Callable[[float], None],
        on_error: Callable[[str], None],
    ) -> None:
        self._on_level = on_level
        self._on_error = on_error
        self._recording = False
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._frames: list[bytes] = []
        self._lock = threading.Lock()

    @property
    def is_recording(self) -> bool:
        return self._recording

    def start(self, device: AudioDevice) -> None:
        with self._lock:
            if self._recording:
                return
            self._recording = True
            self._frames = []
            self._stop_event.clear()
            self._thread = threading.Thread(
                target=self._run, args=(device,), name="GameLingo-MicPTT", daemon=True
            )
            self._thread.start()

    def stop(self) -> bytes:
        with self._lock:
            if not self._recording:
                return b""
            self._stop_event.set()
            thread = self._thread
        if thread and thread.is_alive():
            thread.join(timeout=2.0)
        with self._lock:
            self._recording = False
            self._thread = None
            data = b"".join(self._frames)
            self._frames = []
        self._on_level(0.0)
        return data

    def _run(self, device: AudioDevice) -> None:
        if pyaudio is None:
            self._on_error("缺少 PyAudioWPatch，无法录制麦克风。")
            return
        stream = None
        try:
            src_rate = max(8000, device.default_sample_rate)
            src_ch = max(1, min(2, device.max_input_channels))
            chunk_frames = max(256, int(src_rate * 0.05))
            stream = _PA_MANAGER.open_stream(
                format=pyaudio.paInt16,
                channels=src_ch,
                rate=src_rate,
                frames_per_buffer=chunk_frames,
                input=True,
                input_device_index=device.index,
            )
            start_t = time.monotonic()
            while not self._stop_event.is_set() and (time.monotonic() - start_t) < 15.0:
                raw = stream.read(chunk_frames, exception_on_overflow=False)
                pcm16k = downmix_and_resample_pcm16(raw, src_rate, src_ch, 16000)
                self._on_level(min(1.0, pcm16_rms(pcm16k) * 14.0))
                self._frames.append(pcm16k)
        except Exception as exc:
            self._on_error(f"麦克风录音失败：{exc}")
        finally:
            _PA_MANAGER.close_stream(stream)


class AudioPlayer:
    """Thread-safe serialized PCM16 playback using the shared PortAudio manager."""

    def __init__(self) -> None:
        self._lock = threading.Lock()

    def play(
        self,
        mono_pcm16: bytes,
        src_rate: int,
        device: AudioDevice,
        gain: float = 1.0,
    ) -> None:
        if not mono_pcm16 or pyaudio is None:
            return
        with self._lock:
            stream = None
            try:
                dst_rate = max(8000, device.default_sample_rate)
                dst_ch = max(1, min(8, device.max_output_channels))
                payload = prepare_output_pcm16(mono_pcm16, src_rate, dst_rate, dst_ch, gain=gain)
                stream = _PA_MANAGER.open_stream(
                    format=pyaudio.paInt16,
                    channels=dst_ch,
                    rate=dst_rate,
                    output=True,
                    output_device_index=device.index,
                )
                stream.write(payload)
                time.sleep(0.05)
            finally:
                _PA_MANAGER.close_stream(stream)


class StreamingAudioPlayer:
    """Low-latency chunked PCM16 streaming player using the shared PortAudio manager."""

    def __init__(
        self,
        *,
        src_rate: int = 24000,
        echo_gate: EchoGate | None = None,
        on_error: Callable[[str], None] | None = None,
    ) -> None:
        self._src_rate = src_rate
        self._echo_gate = echo_gate
        self._on_error = on_error
        self._queue: queue.Queue[tuple[str, object]] = queue.Queue()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._device: AudioDevice | None = None
        self._gain: float = 0.9
        self._enabled: bool = True

    def configure(
        self,
        *,
        device: AudioDevice | None,
        gain: float,
        enabled: bool,
        echo_gate: EchoGate | None = None,
    ) -> None:
        with self._lock:
            self._device = device
            self._gain = max(0.0, min(2.0, float(gain)))
            self._enabled = bool(enabled)
            self._echo_gate = echo_gate

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._run, name="GameLingo-StreamPlayer", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        self._queue.put(("stop", None))
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=2.0)
        self._thread = None

    def enqueue_chunk(self, pcm24k: bytes) -> None:
        if not pcm24k or self._stop_event.is_set():
            return
        with self._lock:
            if not self._enabled or self._device is None:
                return
        self._queue.put(("chunk", pcm24k))

    def end_turn(self) -> None:
        if self._stop_event.is_set():
            return
        self._queue.put(("end", None))

    def _run(self) -> None:
        if pyaudio is None:
            return
        stream = None
        active_dev_idx: int | None = None
        active_rate = 48000
        active_ch = 2
        active_gate: EchoGate | None = None

        def close_stream() -> None:
            nonlocal stream, active_dev_idx, active_gate
            _PA_MANAGER.close_stream(stream)
            stream = None
            active_dev_idx = None
            if active_gate is not None:
                active_gate.set_playing(False)
                active_gate = None

        try:
            while not self._stop_event.is_set():
                try:
                    kind, payload = self._queue.get(timeout=0.4)
                except queue.Empty:
                    if stream is not None:
                        close_stream()
                    continue

                if kind == "stop":
                    break
                if kind == "end":
                    close_stream()
                    continue
                if kind != "chunk":
                    continue

                with self._lock:
                    dev = self._device
                    gain = self._gain
                    enabled = self._enabled
                    gate = self._echo_gate

                if not enabled or dev is None:
                    close_stream()
                    continue

                try:
                    if stream is None or active_dev_idx != dev.index:
                        close_stream()
                        active_rate = max(8000, dev.default_sample_rate)
                        active_ch = max(1, min(8, dev.max_output_channels))
                        stream = _PA_MANAGER.open_stream(
                            format=pyaudio.paInt16,
                            channels=active_ch,
                            rate=active_rate,
                            output=True,
                            output_device_index=dev.index,
                        )
                        active_dev_idx = dev.index
                        active_gate = gate
                        if active_gate is not None:
                            active_gate.set_playing(True)

                    data = prepare_output_pcm16(
                        payload,  # type: ignore[arg-type]
                        self._src_rate,
                        active_rate,
                        active_ch,
                        gain=gain,
                    )
                    if data:
                        stream.write(data)
                except Exception as exc:
                    close_stream()
                    if self._on_error:
                        self._on_error(f"语音播报失败：{exc}")
        finally:
            close_stream()
