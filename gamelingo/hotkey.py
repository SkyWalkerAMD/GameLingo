"""Zero-dependency Windows global hotkey watcher & key detector via ctypes.

Uses fast 12 ms GetAsyncKeyState polling (zero mouse-hook stutter in FPS games)
and supports both Toggle (press once ON / press again OFF) and Hold (hold ON / release OFF).
"""

from __future__ import annotations

import ctypes
import threading
import time
from typing import Callable

VK_MAP: dict[str, int] = {
    "T": 0x54,
    "Y": 0x59,
    "MOUSE4": 0x05,  # VK_XBUTTON1
    "MOUSE5": 0x06,  # VK_XBUTTON2
    "MOUSE3": 0x04,  # VK_MBUTTON
    "V": 0x56,
    "B": 0x42,
    "G": 0x47,
    "N": 0x4E,
    "X": 0x58,
    "Z": 0x5A,
    "CAPSLOCK": 0x14,
    "RALT": 0xA5,
    "RCTRL": 0xA3,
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


def is_running_as_admin() -> bool:
    """Return True if current Windows process has Administrator privileges."""
    windll = getattr(ctypes, "windll", None)
    if windll is None:
        return False
    try:
        return bool(windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def resolve_vk_code(key_name: str) -> int:
    normalized = (key_name or "T").strip().upper()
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
    return VK_MAP["T"]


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
        time.sleep(0.012)
    return None


class GlobalHotkeyWatcher:
    """Polls Win32 GetAsyncKeyState for responsive Toggle and Hold hotkeys."""

    def __init__(
        self,
        key_name: str,
        mode: str,
        on_activate: Callable[[], None],
        on_deactivate: Callable[[], None],
        poll_interval_s: float = 0.012,
        toggle_debounce_s: float = 0.18,
    ) -> None:
        self._vk = resolve_vk_code(key_name)
        self._mode = mode if mode in ("hold", "toggle", "open_mic") else "toggle"
        self._on_activate = on_activate
        self._on_deactivate = on_deactivate
        self._poll_interval_s = poll_interval_s
        self._toggle_debounce_s = toggle_debounce_s
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._active = False
        self._reset_edge = True
        self._user32 = getattr(ctypes, "windll", None)
        if self._user32 is not None:
            self._user32 = self._user32.user32

    def update(self, key_name: str, mode: str) -> None:
        with self._lock:
            new_vk = resolve_vk_code(key_name)
            new_mode = mode if mode in ("hold", "toggle", "open_mic") else "toggle"
            if new_vk != self._vk or new_mode != self._mode:
                self._vk = new_vk
                self._mode = new_mode
                self._reset_edge = True

    def sync_active(self, active: bool) -> None:
        """Keep toggle state aligned when user clicks GUI Start/Stop buttons directly."""
        with self._lock:
            self._active = bool(active)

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

    def _raw_state(self, vk: int) -> int:
        if self._user32 is None:
            return 0
        return int(self._user32.GetAsyncKeyState(vk))

    def _run(self) -> None:
        prev_down = False
        last_toggle_t = 0.0
        while not self._stop_event.is_set():
            with self._lock:
                vk = self._vk
                mode = self._mode
                active = self._active
                reset_edge = self._reset_edge
                if reset_edge:
                    self._reset_edge = False

            if reset_edge:
                # Flush stale 0x0001 bit on key/mode switch so it never misfires
                state = self._raw_state(vk)
                prev_down = bool(state & 0x8000)
                time.sleep(self._poll_interval_s)
                continue

            if mode == "open_mic":
                prev_down = False
                time.sleep(0.04)
                continue

            state = self._raw_state(vk)
            down = bool(state & 0x8000)
            pressed_since_last = bool(state & 0x0001)

            if mode == "hold":
                if down and not active:
                    with self._lock:
                        self._active = True
                    self._on_activate()
                elif not down and active:
                    with self._lock:
                        self._active = False
                    self._on_deactivate()
            elif mode == "toggle":
                rising = (down and not prev_down) or (pressed_since_last and not prev_down)
                now = time.monotonic()
                if rising and (now - last_toggle_t) >= self._toggle_debounce_s:
                    last_toggle_t = now
                    with self._lock:
                        self._active = not self._active
                        new_state = self._active
                    if new_state:
                        self._on_activate()
                    else:
                        self._on_deactivate()

            prev_down = down
            time.sleep(self._poll_interval_s)
