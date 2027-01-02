"""Local neural Voice Activity Detection (Silero VAD ONNX) for GameLingo.

Filters out gunshots, explosions, footsteps, mechanical keyboard clicks, and fan noise
BEFORE audio is streamed to Gemini Live, saving tokens and preventing turn-queue lag.
"""

from __future__ import annotations

import math
import sys
import threading
from pathlib import Path
from typing import Any

import numpy as np

_LAST_SILERO_ERROR: str = ""

try:
    import onnxruntime as ort
except (ImportError, OSError) as _ort_exc:  # pragma: no cover - optional fallback to RMS VAD
    ort = None  # type: ignore[assignment]
    _LAST_SILERO_ERROR = f"onnxruntime 加载失败：{_ort_exc}"

SILERO_SAMPLE_RATE = 16000
SILERO_WINDOW_SAMPLES = 512  # 32 ms at 16 kHz
SILERO_CONTEXT_SAMPLES = 64
SILERO_MODEL_FILENAME = "silero_vad.onnx"

_SESSION_CACHE: dict[Path, Any] = {}
_SESSION_LOCK = threading.Lock()


def last_silero_load_error() -> str:
    """Return the latest Silero VAD load error description, or empty string if last load succeeded."""
    return _LAST_SILERO_ERROR


def _get_or_create_session(resolved: Path) -> Any:
    """Load and cache an ONNX Runtime InferenceSession from in-memory bytes."""
    cache_key = resolved.resolve()
    with _SESSION_LOCK:
        cached = _SESSION_CACHE.get(cache_key)
        if cached is not None:
            return cached
        opts = ort.SessionOptions()
        opts.intra_op_num_threads = 1
        opts.inter_op_num_threads = 1
        opts.log_severity_level = 3
        opts.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
        # Load from memory bytes to avoid Win32 non-ASCII path issues in native ORT loaders.
        model_bytes = resolved.read_bytes()
        session = ort.InferenceSession(
            model_bytes,
            sess_options=opts,
            providers=["CPUExecutionProvider"],
        )
        _SESSION_CACHE[cache_key] = session
        return session


def resolve_silero_model_path() -> Path | None:
    """Locate bundled silero_vad.onnx in both PyInstaller frozen builds and source runs."""
    candidates: list[Path] = []
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        candidates.append(Path(meipass) / "gamelingo" / "assets" / SILERO_MODEL_FILENAME)
        candidates.append(Path(meipass) / "assets" / SILERO_MODEL_FILENAME)
    here = Path(__file__).resolve().parent
    candidates.append(here / "assets" / SILERO_MODEL_FILENAME)
    candidates.append(here.parent / "gamelingo" / "assets" / SILERO_MODEL_FILENAME)

    for path in candidates:
        if path.is_file():
            return path
    return None


def is_neural_vad_available() -> bool:
    """Return True if onnxruntime and the bundled silero_vad.onnx model are both available."""
    return ort is not None and resolve_silero_model_path() is not None


class SileroVadDetector:
    """Thread-safe stateful Silero VAD v5/v6 ONNX runner (16 kHz mono PCM16).

    Instantiate one detector per audio stream (e.g. one for incoming game loopback,
    one for outgoing physical microphone) so their RNN states never interfere while
    sharing the underlying immutable ONNX Runtime session weights.
    """

    def __init__(self, model_path: Path | None = None) -> None:
        global _LAST_SILERO_ERROR
        if ort is None:
            msg = _LAST_SILERO_ERROR or "缺少 onnxruntime 依赖，无法启用 AI 人声过滤。"
            _LAST_SILERO_ERROR = msg
            raise RuntimeError(msg)
        resolved = model_path or resolve_silero_model_path()
        if resolved is None or not resolved.is_file():
            msg = f"未找到内置人声检测模型：{SILERO_MODEL_FILENAME}"
            _LAST_SILERO_ERROR = msg
            raise RuntimeError(msg)

        try:
            session = _get_or_create_session(resolved)
        except Exception as exc:
            _LAST_SILERO_ERROR = f"Silero ONNX 模型加载失败：{exc}"
            raise

        _LAST_SILERO_ERROR = ""
        self._model_path = resolved
        self._session = session
        self._sr = np.array(SILERO_SAMPLE_RATE, dtype=np.int64)
        self._lock = threading.Lock()
        self._state = np.zeros((2, 1, 128), dtype=np.float32)
        self._context = np.zeros((1, SILERO_CONTEXT_SAMPLES), dtype=np.float32)
        self._x_buf = np.zeros((1, SILERO_CONTEXT_SAMPLES + SILERO_WINDOW_SAMPLES), dtype=np.float32)
        self._pending = np.zeros((0,), dtype=np.float32)
        self._last_prob = 0.0

    def reset(self) -> None:
        """Reset RNN hidden state, context tail, and leftover sample buffer."""
        with self._lock:
            self._state = np.zeros((2, 1, 128), dtype=np.float32)
            self._context = np.zeros((1, SILERO_CONTEXT_SAMPLES), dtype=np.float32)
            self._x_buf.fill(0.0)
            self._pending = np.zeros((0,), dtype=np.float32)
            self._last_prob = 0.0

    def speech_probability(self, pcm16_16k: bytes) -> float:
        """Return max human speech probability in [0.0, 1.0] for the given 16 kHz PCM16 frame."""
        if not pcm16_16k:
            return 0.0
        n_bytes = len(pcm16_16k) & ~1
        if n_bytes == 0:
            return 0.0
        samples = np.frombuffer(pcm16_16k, dtype=np.int16, count=n_bytes // 2).astype(np.float32) / 32768.0
        if samples.size == 0:
            return 0.0

        with self._lock:
            buf = samples if self._pending.size == 0 else np.concatenate([self._pending, samples])
            max_prob = 0.0
            ran = False
            offset = 0
            total = buf.size

            while (total - offset) >= SILERO_WINDOW_SAMPLES:
                chunk = buf[offset : offset + SILERO_WINDOW_SAMPLES]
                offset += SILERO_WINDOW_SAMPLES
                self._x_buf[0, :SILERO_CONTEXT_SAMPLES] = self._context[0]
                self._x_buf[0, SILERO_CONTEXT_SAMPLES:] = chunk
                self._context[0, :] = self._x_buf[0, -SILERO_CONTEXT_SAMPLES:]

                out, state_n = self._session.run(
                    None,
                    {
                        "input": self._x_buf,
                        "state": self._state,
                        "sr": self._sr,
                    },
                )
                self._state = state_n
                prob = float(out[0, 0])
                if not math.isfinite(prob):
                    prob = 0.0
                if prob > max_prob:
                    max_prob = prob
                ran = True

            self._pending = buf[offset:].copy() if offset < total else np.zeros((0,), dtype=np.float32)
            if ran:
                self._last_prob = max(0.0, min(1.0, max_prob))
            return self._last_prob


def try_create_silero_detector() -> SileroVadDetector | None:
    """Create a SileroVadDetector if available, returning None on missing dependency/model."""
    global _LAST_SILERO_ERROR
    if ort is None:
        if not _LAST_SILERO_ERROR:
            _LAST_SILERO_ERROR = "缺少 onnxruntime 依赖，无法启用 AI 人声过滤。"
        return None
    if resolve_silero_model_path() is None:
        _LAST_SILERO_ERROR = f"未找到内置人声检测模型：{SILERO_MODEL_FILENAME}"
        return None
    try:
        return SileroVadDetector()
    except Exception as exc:
        _LAST_SILERO_ERROR = str(exc)
        return None
