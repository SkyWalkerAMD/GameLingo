"""Windows WASAPI loopback capture, microphone PTT recorder, and TTS playback."""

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


def downmix_and_resample_pcm16(
    raw_bytes: bytes,
    src_rate: int,
    src_channels: int,
    dst_rate: int = 16000,
) -> bytes:
    """Convert interleaved multi-channel PCM16 bytes to mono PCM16 at dst_rate."""
    if not raw_bytes:
        return b""
    samples = np.frombuffer(raw_bytes, dtype=np.int16).astype(np.float32)
    ch = max(1, int(src_channels))
    usable = (samples.size // ch) * ch
    if usable == 0:
        return b""
    mono = samples[:usable].reshape(-1, ch).mean(axis=1)
    if src_rate != dst_rate and mono.size > 1:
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
        # Place voice cleanly on Front-Left / Front-Right, keeping surround/LFE silent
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
    """Thread-safe mute window preventing loopback capture from hearing its own TTS playback."""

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


def list_audio_devices() -> AudioDeviceList:
    """Enumerate WASAPI loopback, microphone, and playback devices."""
    if pyaudio is None:
        return AudioDeviceList(loopbacks=[], mics=[], outputs=[])

    p = pyaudio.PyAudio()
    try:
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
            dev = AudioDevice(
                index=idx,
                name=str(info["name"]),
                max_input_channels=max_in,
                max_output_channels=max_out,
                default_sample_rate=int(info["defaultSampleRate"]),
                is_loopback=False,
                is_default=(idx == default_in_idx or idx == default_out_idx),
            )
            if max_in > 0:
                mics.append(dev)
            if max_out > 0:
                outputs.append(dev)

        return AudioDeviceList(loopbacks=loopbacks, mics=mics, outputs=outputs)
    finally:
        p.terminate()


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
        """Feed one ~50 ms mono 16 kHz PCM16 frame; return completed utterance bytes or None."""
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
    """Low-latency streaming VAD emitting live PCM chunks as speech happens."""

    def __init__(
        self,
        threshold: float = 0.015,
        frame_ms: int = 50,
        pre_roll_ms: int = 250,
        silence_ms: int = 600,
        min_onset_frames: int = 2,
        max_utterance_s: float = 8.0,
    ) -> None:
        self.threshold = float(threshold)
        self.frame_ms = max(10, int(frame_ms))
        self.pre_roll_frames = max(1, pre_roll_ms // self.frame_ms)
        self.silence_frames = max(1, silence_ms // self.frame_ms)
        self.min_onset_frames = max(1, int(min_onset_frames))
        self.max_frames = max(self.min_onset_frames + 2, int(max_utterance_s * 1000 / self.frame_ms))

        self._pre_roll: collections.deque[bytes] = collections.deque(maxlen=self.pre_roll_frames)
        self._pending: list[bytes] = []
        self._streaming = False
        self._silent_count = 0
        self._sent_frames = 0

    def update_params(
        self,
        threshold: float,
        silence_ms: int,
        max_utterance_s: float = 8.0,
    ) -> None:
        self.threshold = float(threshold)
        self.silence_frames = max(1, silence_ms // self.frame_ms)
        self.max_frames = max(self.min_onset_frames + 2, int(max_utterance_s * 1000 / self.frame_ms))

    def feed(self, pcm16_16k_frame: bytes) -> list[tuple[str, bytes]]:
        """Feed one ~50 ms frame; return list of ('chunk', bytes) and/or ('end', b'')."""
        rms = pcm16_rms(pcm16_16k_frame)
        is_voiced = rms >= self.threshold
        events: list[tuple[str, bytes]] = []

        if not self._streaming:
            if is_voiced:
                self._pending.append(pcm16_16k_frame)
                if len(self._pending) >= self.min_onset_frames:
                    # Speech onset confirmed: flush pre-roll + pending voiced frames immediately
                    burst = b"".join(list(self._pre_roll) + self._pending)
                    self._pre_roll.clear()
                    self._pending.clear()
                    self._streaming = True
                    self._silent_count = 0
                    self._sent_frames = self.min_onset_frames
                    events.append(("chunk", burst))
            else:
                if self._pending:
                    # Single-frame click/pop rejected; roll back into pre-roll
                    for f in self._pending:
                        self._pre_roll.append(f)
                    self._pending.clear()
                self._pre_roll.append(pcm16_16k_frame)
            return events

        # Actively streaming speech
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

        p = pyaudio.PyAudio()
        stream = None
        was_blocked = False
        try:
            src_rate = max(8000, self._device.default_sample_rate)
            src_ch = max(1, min(8, self._device.max_input_channels))
            chunk_frames = max(256, int(src_rate * 0.05))  # 50 ms

            stream = p.open(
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
                        self._on_error(f"回环读取中断：{exc}")
                    break
                gate = self._echo_gate
                if gate is not None and gate.is_blocked():
                    if not was_blocked:
                        for kind, _data in self._segmenter.flush():
                            if kind == "end":
                                self._on_end()
                        was_blocked = True
                    self._on_level(0.0)
                    continue
                was_blocked = False

                pcm16k = downmix_and_resample_pcm16(raw, src_rate, src_ch, 16000)
                self._on_level(pcm16_rms(pcm16k))
                for kind, data in self._segmenter.feed(pcm16k):
                    if kind == "chunk":
                        self._on_chunk(data)
                    elif kind == "end":
                        self._on_end()

            for kind, _data in self._segmenter.flush():
                if kind == "end":
                    self._on_end()
        except Exception as exc:
            self._on_error(f"启动回环捕获失败：{exc}")
        finally:
            self._on_level(0.0)
            if stream is not None:
                try:
                    stream.stop_stream()
                    stream.close()
                except Exception:
                    pass
            p.terminate()


class LoopbackListener:
    """Background WASAPI loopback capture emitting VAD-segmented 16 kHz mono PCM16."""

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

        p = pyaudio.PyAudio()
        stream = None
        try:
            src_rate = max(8000, self._device.default_sample_rate)
            src_ch = max(1, min(8, self._device.max_input_channels))
            chunk_frames = max(256, int(src_rate * 0.05))  # 50 ms

            stream = p.open(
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
                        self._on_error(f"回环读取中断：{exc}")
                    break
                pcm16k = downmix_and_resample_pcm16(raw, src_rate, src_ch, 16000)
                self._on_level(pcm16_rms(pcm16k))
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
            if stream is not None:
                try:
                    stream.stop_stream()
                    stream.close()
                except Exception:
                    pass
            p.terminate()


class StreamingMicListener:
    """Continuous physical microphone capture with streaming VAD for Open Mic (自由麦) mode."""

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
            self._on_error("缺少 PyAudioWPatch，无法启动自由麦采集。")
            return

        p = pyaudio.PyAudio()
        stream = None
        was_blocked = False
        try:
            src_rate = max(8000, self._device.default_sample_rate)
            src_ch = max(1, min(2, self._device.max_input_channels))
            chunk_frames = max(256, int(src_rate * 0.05))  # 50 ms

            stream = p.open(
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
                        self._on_error(f"自由麦读取中断：{exc}")
                    break
                gate = self._echo_gate
                if gate is not None and gate.is_blocked():
                    if not was_blocked:
                        for kind, _data in self._segmenter.flush():
                            if kind == "end":
                                self._on_end()
                        was_blocked = True
                    self._on_level(0.0)
                    continue
                was_blocked = False

                pcm16k = downmix_and_resample_pcm16(raw, src_rate, src_ch, 16000)
                self._on_level(pcm16_rms(pcm16k))
                for kind, data in self._segmenter.feed(pcm16k):
                    if kind == "chunk":
                        self._on_chunk(data)
                    elif kind == "end":
                        self._on_end()

            for kind, _data in self._segmenter.flush():
                if kind == "end":
                    self._on_end()
        except Exception as exc:
            self._on_error(f"启动自由麦失败：{exc}")
        finally:
            self._on_level(0.0)
            if stream is not None:
                try:
                    stream.stop_stream()
                    stream.close()
                except Exception:
                    pass
            p.terminate()


class MicPttRecorder:
    """On-demand physical microphone recorder for Push-to-Talk."""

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
        p = pyaudio.PyAudio()
        stream = None
        try:
            src_rate = max(8000, device.default_sample_rate)
            src_ch = max(1, min(2, device.max_input_channels))
            chunk_frames = max(256, int(src_rate * 0.05))
            stream = p.open(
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
                self._on_level(pcm16_rms(pcm16k))
                self._frames.append(pcm16k)
        except Exception as exc:
            self._on_error(f"麦克风录音失败：{exc}")
        finally:
            if stream is not None:
                try:
                    stream.stop_stream()
                    stream.close()
                except Exception:
                    pass
            p.terminate()


class AudioPlayer:
    """Thread-safe serialized PCM16 playback to VB-CABLE or any selected output device."""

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
            p = pyaudio.PyAudio()
            stream = None
            try:
                dst_rate = max(8000, device.default_sample_rate)
                dst_ch = max(1, min(8, device.max_output_channels))
                payload = prepare_output_pcm16(mono_pcm16, src_rate, dst_rate, dst_ch, gain=gain)
                stream = p.open(
                    format=pyaudio.paInt16,
                    channels=dst_ch,
                    rate=dst_rate,
                    output=True,
                    output_device_index=device.index,
                )
                stream.write(payload)
                time.sleep(0.05)
            finally:
                if stream is not None:
                    try:
                        stream.stop_stream()
                        stream.close()
                    except Exception:
                        pass
                p.terminate()


class StreamingAudioPlayer:
    """Low-latency chunked PCM16 streaming player for simultaneous voice output."""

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
        p = pyaudio.PyAudio()
        stream = None
        active_dev_idx: int | None = None
        active_rate = 48000
        active_ch = 2
        active_gate: EchoGate | None = None

        def close_stream() -> None:
            nonlocal stream, active_dev_idx, active_gate
            if stream is not None:
                try:
                    stream.stop_stream()
                    stream.close()
                except Exception:
                    pass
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
                        stream = p.open(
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
                        self._on_error(f"中文语音播报失败：{exc}")
        finally:
            close_stream()
            p.terminate()
