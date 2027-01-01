"""Windows WASAPI loopback capture, microphone streaming/PTT, and thread-safe PortAudio engine.

Thread-safety design:
PortAudio's Pa_Initialize() / Pa_Terminate() are NOT thread-safe on Windows and will trigger
`pa_front.c:233 Assertion failed: defaultOutputDevice < deviceCount` if multiple threads
instantiate PyAudio concurrently. All PyAudio lifecycle and stream open/close calls therefore
go through the single serialized `_PortAudioManager`.
"""

from __future__ import annotations

import collections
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


def _lowpass_antialias(mono: np.ndarray, src_rate: int, dst_rate: int) -> np.ndarray:
    """Apply a lightweight windowed-sinc low-pass FIR filter before downsampling."""
    if src_rate <= dst_rate or mono.size < 16:
        return mono
    # Cutoff at 0.42 * dst_rate (e.g. 6.72 kHz for 16 kHz target) to suppress Nyquist aliasing
    fc = 0.42 * (dst_rate / float(src_rate))
    num_taps = 15
    half = num_taps // 2
    n = np.arange(-half, half + 1, dtype=np.float32)
    h = np.sinc(2.0 * fc * n) * np.hamming(num_taps).astype(np.float32)
    h_sum = float(np.sum(h))
    if h_sum != 0.0:
        h /= h_sum
    return np.convolve(mono, h, mode="same").astype(np.float32)


class VoicePreProcessor:
    """Stateful studio-style mic conditioner: click-free rumble/DC filter + soft speech AGC.

    - Removes DC offset & low-frequency desk/fan rumble (< ~70 Hz) via O(N) moving-average HPF
      with overlap state (zero clicks across 50 ms chunks).
    - Boosts quiet wireless headset microphones toward target RMS (~0.14 / -17 dBFS) ONLY when
      above noise_floor (never pumps quiet room hiss), with fast shout attack and tanh soft limiter.
    """

    def __init__(
        self,
        *,
        sample_rate: int = 16000,
        hpf_window: int = 141,
        target_rms: float = 0.14,
        noise_floor: float = 0.006,
        max_gain: float = 4.0,
        min_gain: float = 0.65,
    ) -> None:
        self._sample_rate = max(8000, int(sample_rate))
        self._win = max(15, int(hpf_window))
        self.target_rms = float(target_rms)
        self.noise_floor = float(noise_floor)
        self.max_gain = float(max_gain)
        self.min_gain = float(min_gain)
        self._tail = np.zeros(self._win - 1, dtype=np.float32)
        self._gain = 1.0

    def reset(self) -> None:
        self._tail = np.zeros(self._win - 1, dtype=np.float32)
        self._gain = 1.0

    def process(self, pcm16_16k: bytes) -> bytes:
        if not pcm16_16k:
            return b""
        x = np.frombuffer(pcm16_16k, dtype=np.int16).astype(np.float32) / 32768.0
        if x.size == 0:
            return b""

        # Overlap-save O(N) causal DC + low-frequency rumble remover
        w = self._win
        ext = np.concatenate([self._tail, x])
        cs = np.empty(ext.size + 1, dtype=np.float32)
        cs[0] = 0.0
        np.cumsum(ext, out=cs[1:])
        low = (cs[w:] - cs[:-w]) / float(w)
        y = x - low
        self._tail = ext[-(w - 1) :].copy()

        # Speech-aware soft AGC (quiet room stays at 1.0x, voice rises smoothly toward target_rms)
        rms = float(np.sqrt(np.mean(y * y)))
        if rms < self.noise_floor:
            self._gain = self._gain * 0.92 + 1.0 * 0.08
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
    ch = max(1, int(src_channels))
    usable = (samples.size // ch) * ch
    if usable == 0:
        return b""
    mono = samples[:usable].reshape(-1, ch).mean(axis=1)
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
            if rms < 0.0015:
                prob = 0.0
                self._zero_silence_frames += 1
                if not self._streaming and self._zero_silence_frames == 12:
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
        frame_bytes_16k = 1600  # 50 ms at 16 kHz, 16-bit mono PCM
        silent_frame_16k = bytes(frame_bytes_16k)
        buf_16k = bytearray()

        def _process_frame(frame_16k: bytes) -> None:
            nonlocal was_blocked
            gate = self._echo_gate
            if gate is not None and gate.is_blocked():
                if not was_blocked:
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
                                buf_16k.extend(downmix_and_resample_pcm16(raw, src_rate, src_ch, 16000))
                        if len(buf_16k) >= frame_bytes_16k:
                            frame = bytes(buf_16k[:frame_bytes_16k])
                            del buf_16k[:frame_bytes_16k]
                            _process_frame(frame)
                        else:
                            # WASAPI loopback pauses delivery when endpoint is silent;
                            # feed a 50 ms silent tick so VAD flushes cleanly and stop() never hangs.
                            buf_16k.clear()
                            _process_frame(silent_frame_16k)
                    continue

                last_tick_t = time.monotonic()
                try:
                    raw = stream.read(chunk_frames, exception_on_overflow=False)
                except OSError as exc:
                    if not self._stop_event.is_set():
                        self._on_error(f"回环读取中断：{exc}")
                    break

                pcm16k = downmix_and_resample_pcm16(raw, src_rate, src_ch, 16000)
                if not pcm16k:
                    continue
                buf_16k.extend(pcm16k)
                while len(buf_16k) >= frame_bytes_16k and not self._stop_event.is_set():
                    frame = bytes(buf_16k[:frame_bytes_16k])
                    del buf_16k[:frame_bytes_16k]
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
                        for kind, _data in self._segmenter.flush():
                            if kind == "end":
                                self._on_end()
                        was_blocked = True
                    self._on_level(0.0)
                    continue
                was_blocked = False

                pcm16k = preproc.process(downmix_and_resample_pcm16(raw, src_rate, src_ch, 16000))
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
            # Buffer the first 100 ms (3200 bytes) before streaming so accidental tiny taps
            # never send dangling fragments without audioStreamEnd.
            min_onset_bytes = 3200
            onset_buf = bytearray()
            streaming_started = False
            while not self._stop_event.is_set() and (time.monotonic() - start_t) < 15.0:
                raw = stream.read(chunk_frames, exception_on_overflow=False)
                pcm16k = preproc.process(downmix_and_resample_pcm16(raw, src_rate, src_ch, 16000))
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
