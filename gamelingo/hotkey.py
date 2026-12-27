"""Zero-dependency Windows global Push-to-Talk hotkey watcher via ctypes."""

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


def resolve_vk_code(key_name: str) -> int:
    normalized = (key_name or "V").strip().upper()
    if normalized in VK_MAP:
        return VK_MAP[normalized]
    if len(normalized) == 1 and "A" <= normalized <= "Z":
        return ord(normalized)
    return VK_MAP["V"]


class GlobalHotkeyWatcher:
    """Polls Win32 GetAsyncKeyState for reliable PTT inside borderless/fullscreen games."""

    def __init__(
        self,
        key_name: str,
        mode: str,
        on_start: Callable[[], None],
        on_stop: Callable[[], None],
        poll_interval_s: float = 0.025,
    ) -> None:
        self._vk = resolve_vk_code(key_name)
        self._mode = mode if mode in ("hold", "toggle") else "hold"
        self._on_start = on_start
        self._on_stop = on_stop
        self._poll_interval_s = poll_interval_s
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._user32 = getattr(ctypes, "windll", None)
        if self._user32 is not None:
            self._user32 = self._user32.user32

    def update(self, key_name: str, mode: str) -> None:
        self._vk = resolve_vk_code(key_name)
        self._mode = mode if mode in ("hold", "toggle") else "hold"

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

    def _is_pressed(self) -> bool:
        if self._user32 is None:
            return False
        return bool(self._user32.GetAsyncKeyState(self._vk) & 0x8000)

    def _run(self) -> None:
        prev_down = False
        active = False
        while not self._stop_event.is_set():
            down = self._is_pressed()
            if self._mode == "hold":
                if down and not active:
                    active = True
                    self._on_start()
                elif not down and active:
                    active = False
                    self._on_stop()
            else:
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
