"""Zero-dependency Windows global Push-to-Talk hotkey watcher & key detector via ctypes."""

from __future__ import annotations

import ctypes
import threading
import time
from typing import Callable

VK_MAP: dict[str, int] = {
    "V": 0x56,
    "B": 0x42,
    "G": 0x47,
    "T": 0x54,
    "N": 0x4E,
    "X": 0x58,
    "Z": 0x5A,
    "CAPSLOCK": 0x14,
    "RALT": 0xA5,
    "RCTRL": 0xA3,
    "MOUSE3": 0x04,  # VK_MBUTTON
    "MOUSE4": 0x05,  # VK_XBUTTON1
    "MOUSE5": 0x06,  # VK_XBUTTON2
    "F1": 0x70,
    "F2": 0x71,
    "F3": 0x72,
    "F4": 0x73,
    "F5": 0x74,
    "F6": 0x75,
    "F7": 0x76,
    "F8": 0x77,
    "F9": 0x78,
    "F10": 0x79,
    "F11": 0x7A,
    "F12": 0x7B,
}

REVERSE_VK_MAP: dict[int, str] = {v: k for k, v in VK_MAP.items()}


def resolve_vk_code(key_name: str) -> int:
    normalized = (key_name or "V").strip().upper()
    if normalized in VK_MAP:
        return VK_MAP[normalized]
    if normalized.startswith("VK_0X"):
        try:
            code = int(normalized[3:], 16)
            if 1 <= code <= 0xFE:
                return code
        except ValueError:
            pass
    if len(normalized) == 1 and (("A" <= normalized <= "Z") or ("0" <= normalized <= "9")):
        return ord(normalized)
    return VK_MAP["V"]


def format_vk_name(vk_code: int) -> str:
    if vk_code in REVERSE_VK_MAP:
        return REVERSE_VK_MAP[vk_code]
    if (0x30 <= vk_code <= 0x39) or (0x41 <= vk_code <= 0x5A):
        return chr(vk_code)
    return f"VK_0x{vk_code:02X}"


def capture_next_pressed_key(timeout_s: float = 4.0) -> str | None:
    """Wait up to timeout_s for any mouse side/middle button or keyboard key press."""
    windll = getattr(ctypes, "windll", None)
    if windll is None:
        return None
    user32 = windll.user32

    # Wait briefly so the click on the "Detect Key" button itself finishes
    time.sleep(0.25)
    ignored = {0x01, 0x02}  # VK_LBUTTON, VK_RBUTTON
    candidates = [0x04, 0x05, 0x06] + [vk for vk in range(0x08, 0xFE) if vk not in ignored]

    baseline = {vk for vk in candidates if user32.GetAsyncKeyState(vk) & 0x8000}
    deadline = time.monotonic() + max(0.5, float(timeout_s))
    while time.monotonic() < deadline:
        for vk in candidates:
            down = bool(user32.GetAsyncKeyState(vk) & 0x8000)
            if down and vk not in baseline:
                return format_vk_name(vk)
            if not down and vk in baseline:
                baseline.discard(vk)
        time.sleep(0.015)
    return None


class GlobalHotkeyWatcher:
    """Polls Win32 GetAsyncKeyState for reliable PTT inside borderless/fullscreen games."""

    def __init__(
        self,
        key_name: str,
        mode: str,
        on_start: Callable[[], None],
        on_stop: Callable[[], None],
        poll_interval_s: float = 0.02,
    ) -> None:
        self._vk = resolve_vk_code(key_name)
        self._mode = mode if mode in ("hold", "toggle", "open_mic") else "hold"
        self._on_start = on_start
        self._on_stop = on_stop
        self._poll_interval_s = poll_interval_s
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._active = False
        self._user32 = getattr(ctypes, "windll", None)
        if self._user32 is not None:
            self._user32 = self._user32.user32

    def update(self, key_name: str, mode: str) -> None:
        with self._lock:
            self._vk = resolve_vk_code(key_name)
            self._mode = mode if mode in ("hold", "toggle", "open_mic") else "hold"

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._run, name="GameLingo-Hotkey", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=1.0)
        self._thread = None

    def _is_pressed(self, vk: int) -> bool:
        if self._user32 is None:
            return False
        return bool(self._user32.GetAsyncKeyState(vk) & 0x8000)

    def _run(self) -> None:
        prev_down = False
        active = False
        while not self._stop_event.is_set():
            with self._lock:
                vk = self._vk
                mode = self._mode

            if mode == "open_mic":
                if active:
                    active = False
                    self._on_stop()
                prev_down = False
                time.sleep(0.05)
                continue

            down = self._is_pressed(vk)
            if mode == "hold":
                if down and not active:
                    active = True
                    self._on_start()
                elif not down and active:
                    active = False
                    self._on_stop()
            elif mode == "toggle":
                if down and not prev_down:
                    active = not active
                    if active:
                        self._on_start()
                    else:
                        self._on_stop()
            prev_down = down
            time.sleep(self._poll_interval_s)

        if active:
            self._on_stop()
