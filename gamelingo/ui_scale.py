"""High-DPI helpers for GameLingo's Tk windows.

Windows bitmap-stretches GUI apps that do not declare DPI awareness, which makes every
label blurry at 150%/200% scaling. Declaring system DPI awareness before the first Tk
window is created lets Tk render text natively at the real DPI. Fonts given in points
then scale on their own; raw pixel values (window sizes, paddings, bar lengths) must be
multiplied by the UI scale factor returned by `get_ui_scale()`.
"""

from __future__ import annotations

import ctypes
import math

BASE_DPI = 96.0
_S_OK = 0x00000000
_E_ACCESSDENIED = 0x80070005  # -2147024891 in signed 32-bit HRESULT
_MONITORINFOF_PRIMARY = 0x00000001


class _RECT(ctypes.Structure):
    _fields_ = [
        ("left", ctypes.c_long),
        ("top", ctypes.c_long),
        ("right", ctypes.c_long),
        ("bottom", ctypes.c_long),
    ]


class _MONITORINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", ctypes.c_ulong),
        ("rcMonitor", _RECT),
        ("rcWork", _RECT),
        ("dwFlags", ctypes.c_ulong),
    ]


def enable_windows_dpi_awareness() -> str:
    """Declare system DPI awareness for this process. Must run before creating Tk().

    Returns the mode that was applied ("system", "legacy", or "unavailable").
    System-aware (not per-monitor) is used on purpose: Tk 8.6 does not handle
    WM_DPICHANGED, so Windows still bitmap-scales the window when it is dragged to a
    monitor with a different DPI instead of leaving it at the wrong size.
    """
    win_dll = getattr(ctypes, "WinDLL", None)
    if win_dll is None:
        return "unavailable"
    try:
        # PROCESS_SYSTEM_DPI_AWARE = 1; S_OK (0) or E_ACCESSDENIED (already set) are success.
        shcore = win_dll("shcore")
        fn = shcore.SetProcessDpiAwareness
        fn.argtypes = [ctypes.c_int]
        fn.restype = ctypes.c_long
        hr = int(fn(1))
        if hr == _S_OK or (hr & 0xFFFFFFFF) == _E_ACCESSDENIED:
            return "system"
    except Exception:
        pass
    try:
        user32 = win_dll("user32")
        fn = user32.SetProcessDPIAware
        fn.argtypes = []
        fn.restype = ctypes.c_int
        if fn():
            return "legacy"
    except Exception:
        pass
    return "unavailable"


def scale_from_dpi(dpi: float) -> float:
    """Convert a pixels-per-inch value into a UI scale factor clamped to [1.0, 3.0]."""
    try:
        raw = float(dpi)
    except (TypeError, ValueError):
        return 1.0
    if not math.isfinite(raw) or raw <= 0.0:
        return 1.0
    value = raw / BASE_DPI
    return max(1.0, min(3.0, value))


def get_ui_scale(widget) -> float:
    """Return the UI scale factor (1.0 at 96 DPI, 2.0 at 192 DPI) for a Tk widget."""
    try:
        return scale_from_dpi(widget.winfo_fpixels("1i"))
    except Exception:
        return 1.0


def px(scale: float, value: float) -> int:
    """Scale a design-time pixel value (authored at 96 DPI) to physical pixels."""
    try:
        s = float(scale)
        v = float(value)
    except (TypeError, ValueError):
        return 0
    if not math.isfinite(s) or s <= 0.0 or not math.isfinite(v):
        return 0
    product = v * s
    if not math.isfinite(product):
        return 0
    return int(round(product))


def _fallback_monitor_rects(widget=None) -> list[tuple[int, int, int, int]]:
    screen_w, screen_h = 1920, 1080
    if widget is not None:
        try:
            w = int(widget.winfo_screenwidth())
            h = int(widget.winfo_screenheight())
            if w > 0 and h > 0:
                screen_w, screen_h = w, h
        except Exception:
            pass
    return [(0, 0, screen_w, screen_h)]


def get_monitor_rects(widget=None) -> list[tuple[int, int, int, int]]:
    """Return work-area rectangles (left, top, right, bottom) for all connected monitors.

    Primary monitor is placed first. Falls back to the single Tk screen rect on non-Windows
    platforms or when Win32 enumeration fails.
    """
    win_dll = getattr(ctypes, "WinDLL", None)
    win_func_type = getattr(ctypes, "WINFUNCTYPE", None)
    if win_dll is None or win_func_type is None:
        return _fallback_monitor_rects(widget)

    try:
        user32 = win_dll("user32")
        monitor_enum_proc = win_func_type(
            ctypes.c_int,
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.POINTER(_RECT),
            ctypes.c_ssize_t,
        )
        user32.EnumDisplayMonitors.argtypes = [
            ctypes.c_void_p,
            ctypes.c_void_p,
            monitor_enum_proc,
            ctypes.c_ssize_t,
        ]
        user32.EnumDisplayMonitors.restype = ctypes.c_int
        user32.GetMonitorInfoW.argtypes = [ctypes.c_void_p, ctypes.POINTER(_MONITORINFO)]
        user32.GetMonitorInfoW.restype = ctypes.c_int

        primary_rects: list[tuple[int, int, int, int]] = []
        other_rects: list[tuple[int, int, int, int]] = []

        def _cb(hmonitor, _hdc, _lprect, _lparam) -> int:
            info = _MONITORINFO()
            info.cbSize = ctypes.sizeof(_MONITORINFO)
            if user32.GetMonitorInfoW(hmonitor, ctypes.byref(info)):
                rc = info.rcWork
                if rc.right > rc.left and rc.bottom > rc.top:
                    rect = (int(rc.left), int(rc.top), int(rc.right), int(rc.bottom))
                    if info.dwFlags & _MONITORINFOF_PRIMARY:
                        primary_rects.append(rect)
                    else:
                        other_rects.append(rect)
            return 1

        cb = monitor_enum_proc(_cb)
        if user32.EnumDisplayMonitors(None, None, cb, 0):
            rects = primary_rects + other_rects
            if rects:
                return rects
    except Exception:
        pass
    return _fallback_monitor_rects(widget)


def _valid_monitors(monitors: list[tuple[int, int, int, int]] | None) -> list[tuple[int, int, int, int]]:
    out: list[tuple[int, int, int, int]] = []
    for item in monitors or []:
        l, t, r, b = int(item[0]), int(item[1]), int(item[2]), int(item[3])
        if r > l and b > t:
            out.append((l, t, r, b))
    return out


def _primary_monitor(valid: list[tuple[int, int, int, int]]) -> tuple[int, int, int, int]:
    for rect in valid:
        l, t, r, b = rect
        if l <= 0 < r and t <= 0 < b:
            return rect
    return valid[0]


def _clamp_to_rect(x: int, y: int, width: int, height: int, rect: tuple[int, int, int, int]) -> tuple[int, int]:
    l, t, r, b = rect
    max_x = max(l, r - width)
    max_y = max(t, b - height)
    return (max(l, min(x, max_x)), max(t, min(y, max_y)))


def clamp_window_to_monitors(
    x: int | None,
    y: int | None,
    width: int,
    height: int,
    monitors: list[tuple[int, int, int, int]],
    default_x: int,
    default_y: int,
) -> tuple[int, int]:
    """Keep a window visible across multi-monitor setups (including negative left/top coordinates).

    Clamps (x, y) into the monitor with the largest visible overlap; only falls back to
    (default_x, default_y) on the primary monitor when the saved rectangle lies completely
    outside every currently connected monitor.
    """
    w = max(1, int(width))
    h = max(1, int(height))
    valid = _valid_monitors(monitors)
    if not valid:
        return (int(default_x), int(default_y))

    primary = _primary_monitor(valid)
    if x is None or y is None:
        return _clamp_to_rect(int(default_x), int(default_y), w, h, primary)

    ix, iy = int(x), int(y)
    best_rect: tuple[int, int, int, int] | None = None
    best_area = 0
    for rect in valid:
        l, t, r, b = rect
        inter_w = min(ix + w, r) - max(ix, l)
        inter_h = min(iy + h, b) - max(iy, t)
        if inter_w > 0 and inter_h > 0:
            area = inter_w * inter_h
            if area > best_area:
                best_area = area
                best_rect = rect

    if best_rect is not None:
        return _clamp_to_rect(ix, iy, w, h, best_rect)
    return _clamp_to_rect(int(default_x), int(default_y), w, h, primary)


def fit_rect_above_bottom(
    x: int,
    y: int,
    width: int,
    height: int,
    monitors: list[tuple[int, int, int, int]],
) -> tuple[int, int]:
    """Shift a growing window upward if its bottom edge would clip past its monitor's work area."""
    ix, iy = int(x), int(y)
    w = max(1, int(width))
    h = max(1, int(height))
    valid = _valid_monitors(monitors)
    if not valid:
        return (ix, iy)

    cx = ix + w // 2
    cy = iy + h // 2
    target: tuple[int, int, int, int] | None = None

    for rect in valid:
        l, t, r, b = rect
        if l <= cx < r and t <= cy < b:
            target = rect
            break
    if target is None:
        for rect in valid:
            l, t, r, b = rect
            if l <= ix < r and t <= iy < b:
                target = rect
                break
    if target is None:
        best_area = 0
        for rect in valid:
            l, t, r, b = rect
            inter_w = min(ix + w, r) - max(ix, l)
            inter_h = min(iy + h, b) - max(iy, t)
            if inter_w > 0 and inter_h > 0 and (inter_w * inter_h) > best_area:
                best_area = inter_w * inter_h
                target = rect
    if target is None:
        target = _primary_monitor(valid)

    _l, t, _r, b = target
    if iy + h > b:
        return (ix, max(t, b - h))
    return (ix, iy)


def short_device_name(name: str) -> str:
    """Return a compact device label, e.g. '扬声器 (INZONE H9 II - Game) [Loopback]' -> 'INZONE H9 II - Game'."""
    text = (name or "").strip()
    if not text:
        return "未选择"
    if text.lower().endswith("[loopback]"):
        text = text[: -len("[loopback]")].strip()

    # Collect balanced top-level parenthesized groups so multi-group names like
    # 'Headset (USB) (Chat)' never slice across two separate groups into 'USB) (Chat'.
    groups: list[tuple[int, int]] = []
    depth = 0
    start_idx = -1
    for i, ch in enumerate(text):
        if ch == "(":
            if depth == 0:
                start_idx = i
            depth += 1
        elif ch == ")" and depth > 0:
            depth -= 1
            if depth == 0 and start_idx >= 0:
                groups.append((start_idx, i))
                start_idx = -1

    if len(groups) == 1:
        s, e = groups[0]
        inner = text[s + 1 : e].strip()
        if inner:
            return inner
    elif len(groups) >= 2:
        last_s, last_e = groups[-1]
        before = text[:last_s].strip()
        if before:
            return before
        inner = text[last_s + 1 : last_e].strip()
        if inner:
            return inner
    return text
