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

# Left/Right Ctrl, Alt, and Win keys used to suppress shortcut combos like Ctrl+T in toggle mode.
_MODIFIER_VKS: tuple[int, ...] = (0xA2, 0xA3, 0xA4, 0xA5, 0x5B, 0x5C)

# Explicit whitelist for key capture: excludes LBUTTON/RBUTTON and generic 0x10/0x11/0x12
# so left/right modifiers (e.g. RALT=0xA5, RCTRL=0xA3) are detected accurately.
_CAPTURE_CANDIDATES: tuple[int, ...] = tuple(
    [0x04, 0x05, 0x06]  # Mouse middle & side buttons (MOUSE3/MOUSE4/MOUSE5)
    + list(range(0xA0, 0xA6))  # L/R Shift, Ctrl, Alt (0xA0..0xA5)
    + list(range(0x70, 0x7C))  # F1..F12
    + list(range(0x30, 0x3A))  # 0..9
    + list(range(0x41, 0x5B))  # A..Z
    + [0x08, 0x09, 0x0D, 0x14, 0x20]  # Backspace, Tab, Enter, CapsLock, Space
    + list(range(0x21, 0x29))  # PageUp..Down
    + [0x2D, 0x2E]  # Insert, Delete
    + list(range(0x60, 0x70))  # Numpad 0..9 and operators
    + list(range(0xBA, 0xC1))  # OEM punctuation (;, =, ,, -, ., /, `)
    + list(range(0xDB, 0xE0))  # OEM brackets/slash/quote ([, \, ], ', OEM_8)
    + [0xE2]  # OEM_102
)


def _load_user32():
    win_dll = getattr(ctypes, "WinDLL", None)
    if win_dll is None:
        return None
    try:
        user32 = win_dll("user32")
        user32.GetAsyncKeyState.argtypes = [ctypes.c_int]
        user32.GetAsyncKeyState.restype = ctypes.c_short
        return user32
    except Exception:
        return None


def _is_alnum_vk(vk: int) -> bool:
    return (0x30 <= vk <= 0x39) or (0x41 <= vk <= 0x5A)


def is_running_as_admin() -> bool:
    """Return True if current Windows process has Administrator privileges."""
    win_dll = getattr(ctypes, "WinDLL", None)
    if win_dll is None:
        return False
    try:
        shell32 = win_dll("shell32")
        shell32.IsUserAnAdmin.argtypes = []
        shell32.IsUserAnAdmin.restype = ctypes.c_int
        return bool(shell32.IsUserAnAdmin())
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


def capture_next_pressed_key(
    timeout_s: float = 4.0,
    stop_event: threading.Event | None = None,
) -> str | None:
    """Wait up to timeout_s for any whitelisted mouse side/middle button or keyboard key press."""
    user32 = _load_user32()
    if user32 is None:
        return None

    if stop_event is not None:
        if stop_event.wait(0.25):
            return None
    else:
        time.sleep(0.25)

    baseline = {vk for vk in _CAPTURE_CANDIDATES if int(user32.GetAsyncKeyState(vk)) & 0x8000}
    deadline = time.monotonic() + max(0.5, float(timeout_s))
    while time.monotonic() < deadline:
        if stop_event is not None and stop_event.is_set():
            return None
        for vk in _CAPTURE_CANDIDATES:
            down = bool(int(user32.GetAsyncKeyState(vk)) & 0x8000)
            if down and vk not in baseline:
                return format_vk_name(vk)
            if not down and vk in baseline:
                baseline.discard(vk)
        if stop_event is not None:
            if stop_event.wait(0.012):
                return None
        else:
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
        on_error: Callable[[str], None] | None = None,
    ) -> None:
        self._vk = resolve_vk_code(key_name)
        self._mode = mode if mode in ("hold", "toggle", "open_mic") else "toggle"
        self._on_activate = on_activate
        self._on_deactivate = on_deactivate
        self._on_error = on_error
        self._poll_interval_s = max(0.004, float(poll_interval_s))
        self._toggle_debounce_s = max(0.0, float(toggle_debounce_s))
        self._stop_event = threading.Event()
        self._wakeup = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._active = False
        self._paused = False
        self._reset_edge = True
        self._user32 = _load_user32()

    def update(self, key_name: str, mode: str) -> None:
        with self._lock:
            new_vk = resolve_vk_code(key_name)
            new_mode = mode if mode in ("hold", "toggle", "open_mic") else "toggle"
            if new_vk != self._vk or new_mode != self._mode:
                if new_mode != self._mode:
                    self._active = False
                self._vk = new_vk
                self._mode = new_mode
                self._reset_edge = True
        self._wakeup.set()

    def set_paused(self, paused: bool) -> None:
        """Pause or resume hotkey polling (e.g. while capturing a new hotkey binding)."""
        with self._lock:
            new_paused = bool(paused)
            if new_paused != self._paused:
                self._paused = new_paused
                self._reset_edge = True
        self._wakeup.set()

    def sync_active(self, active: bool) -> None:
        """Keep toggle/hold state aligned when user clicks GUI Start/Stop buttons directly."""
        with self._lock:
            self._active = bool(active)

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._wakeup.clear()
        self._thread = threading.Thread(target=self._run, name="GameLingo-Hotkey", daemon=True)
        self._thread.start()

    def request_stop(self) -> None:
        """Signal the polling thread to exit immediately without blocking on join."""
        self._stop_event.set()
        self._wakeup.set()

    def stop(self) -> None:
        self.request_stop()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=1.0)
        self._thread = None

    def _raw_state(self, vk: int) -> int:
        if self._user32 is None:
            return 0
        return int(self._user32.GetAsyncKeyState(vk)) & 0xFFFF

    def _has_modifier_down(self) -> bool:
        return any(bool(self._raw_state(mod_vk) & 0x8000) for mod_vk in _MODIFIER_VKS)

    def _report_error(self, exc: Exception) -> None:
        if self._on_error is not None:
            try:
                self._on_error(f"全局热键监听异常：{exc}")
            except Exception:
                pass

    def _run(self) -> None:
        prev_down = False
        last_toggle_t = 0.0
        while not self._stop_event.is_set():
            try:
                self._wakeup.clear()
                with self._lock:
                    vk = self._vk
                    mode = self._mode
                    active = self._active
                    paused = self._paused
                    reset_edge = self._reset_edge
                    if reset_edge:
                        self._reset_edge = False

                if self._stop_event.is_set():
                    break

                if paused or mode == "open_mic":
                    prev_down = False
                    self._wakeup.wait(timeout=0.5)
                    continue

                if reset_edge:
                    # Capture current key level on key/mode/resume switch so held keys never misfire.
                    state = self._raw_state(vk)
                    prev_down = bool(state & 0x8000)
                    self._wakeup.wait(timeout=self._poll_interval_s)
                    continue

                state = self._raw_state(vk)
                down = bool(state & 0x8000)

                if mode == "hold":
                    # Rising-edge activation prevents callback failure + sync_active(False) storms.
                    if down and not prev_down and not active:
                        with self._lock:
                            self._active = True
                        self._on_activate()
                    elif not down and active:
                        with self._lock:
                            self._active = False
                        self._on_deactivate()
                elif mode == "toggle":
                    # Use only the 0x8000 live-state rising edge (0x0001 is unreliable across processes).
                    rising = down and not prev_down
                    now = time.monotonic()
                    if rising and (now - last_toggle_t) >= self._toggle_debounce_s:
                        if not (_is_alnum_vk(vk) and self._has_modifier_down()):
                            last_toggle_t = now
                            with self._lock:
                                self._active = not self._active
                                new_state = self._active
                            if new_state:
                                self._on_activate()
                            else:
                                self._on_deactivate()

                prev_down = down
                self._wakeup.wait(timeout=self._poll_interval_s)
            except Exception as exc:
                self._report_error(exc)
                self._wakeup.wait(timeout=0.1)
