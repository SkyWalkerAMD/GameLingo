"""High-DPI helpers for GameLingo's Tk windows.

Windows bitmap-stretches GUI apps that do not declare DPI awareness, which makes every
label blurry at 150%/200% scaling. Declaring system DPI awareness before the first Tk
window is created lets Tk render text natively at the real DPI. Fonts given in points
then scale on their own; raw pixel values (window sizes, paddings, bar lengths) must be
multiplied by the UI scale factor returned by `get_ui_scale()`.
"""

from __future__ import annotations

import ctypes

BASE_DPI = 96.0


def enable_windows_dpi_awareness() -> str:
    """Declare system DPI awareness for this process. Must run before creating Tk().

    Returns the mode that was applied ("system", "legacy", or "unavailable").
    System-aware (not per-monitor) is used on purpose: Tk 8.6 does not handle
    WM_DPICHANGED, so Windows still bitmap-scales the window when it is dragged to a
    monitor with a different DPI instead of leaving it at the wrong size.
    """
    windll = getattr(ctypes, "windll", None)
    if windll is None:
        return "unavailable"
    try:
        # PROCESS_SYSTEM_DPI_AWARE = 1; returns E_ACCESSDENIED if already set, which is fine.
        windll.shcore.SetProcessDpiAwareness(1)
        return "system"
    except Exception:
        pass
    try:
        windll.user32.SetProcessDPIAware()
        return "legacy"
    except Exception:
        return "unavailable"


def scale_from_dpi(dpi: float) -> float:
    """Convert a pixels-per-inch value into a UI scale factor clamped to [1.0, 3.0]."""
    try:
        value = float(dpi) / BASE_DPI
    except (TypeError, ValueError):
        return 1.0
    return max(1.0, min(3.0, value))


def get_ui_scale(widget) -> float:
    """Return the UI scale factor (1.0 at 96 DPI, 2.0 at 192 DPI) for a Tk widget."""
    try:
        return scale_from_dpi(widget.winfo_fpixels("1i"))
    except Exception:
        return 1.0


def px(scale: float, value: float) -> int:
    """Scale a design-time pixel value (authored at 96 DPI) to physical pixels."""
    return int(round(float(value) * float(scale)))


def short_device_name(name: str) -> str:
    """Return a compact device label, e.g. '扬声器 (INZONE H9 II - Game) [Loopback]' -> 'INZONE H9 II - Game'."""
    text = (name or "").strip()
    if not text:
        return "未选择"
    if text.lower().endswith("[loopback]"):
        text = text[: -len("[loopback]")].strip()
    start = text.find("(")
    end = text.rfind(")")
    if 0 <= start < end:
        inner = text[start + 1 : end].strip()
        if inner:
            return inner
    return text
