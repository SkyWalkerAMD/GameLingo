"""Borderless translucent always-on-top subtitle overlay window for GameLingo."""

from __future__ import annotations

import ctypes
import time
import tkinter as tk
from dataclasses import dataclass

from .ui_scale import clamp_window_to_monitors, fit_rect_above_bottom, get_monitor_rects

GWL_EXSTYLE = -20
WS_EX_LAYERED = 0x00080000
WS_EX_TRANSPARENT = 0x00000020
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_NOACTIVATE = 0x08000000

HWND_TOPMOST = -1
SWP_NOSIZE = 0x0001
SWP_NOMOVE = 0x0002
SWP_NOZORDER = 0x0004
SWP_NOACTIVATE = 0x0010
SWP_FRAMECHANGED = 0x0020
SW_SHOWNOACTIVATE = 4

_WIN32_FUNCS = None
_WIN32_PROBED = False


def _get_win32_funcs():
    """Return 64-bit-safe user32 function bindings on Windows, else None."""
    global _WIN32_FUNCS, _WIN32_PROBED
    if _WIN32_PROBED:
        return _WIN32_FUNCS
    _WIN32_PROBED = True
    if not hasattr(ctypes, "WinDLL"):
        return None
    try:
        from ctypes import wintypes

        u32 = ctypes.WinDLL("user32")
        long_ptr = ctypes.c_ssize_t

        get_parent = u32.GetParent
        get_parent.argtypes = [wintypes.HWND]
        get_parent.restype = wintypes.HWND

        get_wl = getattr(u32, "GetWindowLongPtrW", None) or u32.GetWindowLongW
        get_wl.argtypes = [wintypes.HWND, ctypes.c_int]
        get_wl.restype = long_ptr

        set_wl = getattr(u32, "SetWindowLongPtrW", None) or u32.SetWindowLongW
        set_wl.argtypes = [wintypes.HWND, ctypes.c_int, long_ptr]
        set_wl.restype = long_ptr

        set_wp = u32.SetWindowPos
        set_wp.argtypes = [
            wintypes.HWND,
            long_ptr,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            wintypes.UINT,
        ]
        set_wp.restype = wintypes.BOOL

        show_win = u32.ShowWindow
        show_win.argtypes = [wintypes.HWND, ctypes.c_int]
        show_win.restype = wintypes.BOOL

        _WIN32_FUNCS = (get_parent, get_wl, set_wl, set_wp, show_win)
    except Exception:
        _WIN32_FUNCS = None
    return _WIN32_FUNCS


@dataclass
class SubtitleEntry:
    direction: str  # "in" (teammate -> zh) or "out" (you -> en)
    original: str
    translated: str
    timestamp: float
    lang_tag: str = ""


class SubtitleOverlay:
    """Floating dark subtitle bar with optional click-through and drag reposition."""

    def __init__(
        self,
        master: tk.Tk,
        *,
        opacity: float = 0.84,
        font_size: int = 15,
        max_lines: int = 4,
        show_original: bool = True,
        click_through: bool = True,
        auto_clear_s: int = 18,
        x: int | None = None,
        y: int | None = None,
        on_position_change=None,
        ui_scale: float = 1.0,
        visible: bool = True,
    ) -> None:
        self._master = master
        self._scale = max(1.0, float(ui_scale))
        self._opacity = max(0.25, min(1.0, float(opacity)))
        self._font_size = max(11, min(32, int(font_size)))
        self._max_lines = max(1, min(8, int(max_lines)))
        self._show_original = bool(show_original)
        self._click_through = bool(click_through)
        self._auto_clear_s = max(0, int(auto_clear_s))
        self._on_position_change = on_position_change
        self._visible = bool(visible)
        self._alive = True
        self._dirty = False
        self._tick_after_id: str | None = None
        self._last_geom: tuple[int, int, int, int] | None = None
        self._dragging = False

        self._entries: list[SubtitleEntry] = []
        # Streaming (not yet final) line shown below the finished ones; replaced by same-direction push_entry().
        self._live: SubtitleEntry | None = None
        self._live_main_lbl: tk.Label | None = None
        self._live_orig_lbl: tk.Label | None = None
        self._drag_offset = (0, 0)
        self._status_text = "GameLingo 待机"
        self._status_color = "#7dd3fc"

        self.win = tk.Toplevel(master)
        # Keep hidden until geometry, styles, and Win32 extended styles are configured (no startup flash).
        self.win.withdraw()
        self.win.title("GameLingo Subtitle Overlay")
        self.win.overrideredirect(True)
        self.win.attributes("-topmost", True)
        self.win.attributes("-alpha", self._opacity)
        self.win.configure(bg="#0b1220")

        screen_w = master.winfo_screenwidth()
        screen_h = master.winfo_screenheight()
        s = self._scale
        self._min_w = int(520 * s)
        self._width = min(int(820 * s), max(self._min_w, int(screen_w * 0.44)))
        init_h = int(150 * s)
        default_x = (screen_w - self._width) // 2
        default_y = max(int(40 * s), screen_h - int(210 * s))
        raw_x = default_x if x is None else int(x)
        raw_y = default_y if y is None else int(y)
        monitors = get_monitor_rects(master)
        init_x, init_y = clamp_window_to_monitors(
            raw_x, raw_y, self._width, init_h, monitors, default_x, default_y
        )
        self._anchor_x = int(init_x)
        self._anchor_y = int(init_y)
        self.win.geometry(f"{self._width}x{init_h}+{self._anchor_x}+{self._anchor_y}")

        self._outer = tk.Frame(
            self.win,
            bg="#0f172a",
            highlightbackground="#334155",
            highlightthickness=1,
            padx=int(14 * s),
            pady=int(10 * s),
        )
        self._outer.pack(fill="both", expand=True)

        self._header = tk.Frame(self._outer, bg="#0f172a")
        self._header.pack(fill="x", pady=(0, 4))

        self._status_label = tk.Label(
            self._header,
            text=self._status_text,
            font=("Microsoft YaHei UI", 9, "bold"),
            fg=self._status_color,
            bg="#0f172a",
            anchor="w",
        )
        self._status_label.pack(side="left")

        self._hint_label = tk.Label(
            self._header,
            text="穿透锁定中" if self._click_through else "解锁：可拖动调整位置",
            font=("Microsoft YaHei UI", 8),
            fg="#64748b" if self._click_through else "#fbbf24",
            bg="#0f172a",
            anchor="e",
        )
        self._hint_label.pack(side="right")

        self._body = tk.Frame(self._outer, bg="#0f172a")
        self._body.pack(fill="both", expand=True)

        # Bind directly on the Toplevel so all dynamic child Labels inherit drag support automatically.
        self.win.bind("<ButtonPress-1>", self._start_drag)
        self.win.bind("<B1-Motion>", self._on_drag)
        self.win.bind("<ButtonRelease-1>", self._end_drag)

        self.win.update_idletasks()
        self.set_click_through(self._click_through)
        self._dirty = True
        if self._visible:
            self.set_visible(True)
        self._tick_after_id = self.win.after(1000, self._tick_cleanup)

    def _is_ready(self) -> bool:
        try:
            return bool(self._alive and self.win.winfo_exists())
        except tk.TclError:
            return False

    def _get_hwnd(self) -> int:
        funcs = _get_win32_funcs()
        wid = int(self.win.winfo_id())
        if funcs is None:
            return wid
        get_parent = funcs[0]
        try:
            parent = int(get_parent(wid) or 0)
            return parent if parent else wid
        except Exception:
            return wid

    def _apply_win32_exstyle(self) -> None:
        funcs = _get_win32_funcs()
        if funcs is None or not self._is_ready():
            return
        _get_parent, get_wl, set_wl, set_wp, _show_win = funcs
        try:
            self.win.update_idletasks()
            hwnd = self._get_hwnd()
            style = int(get_wl(hwnd, GWL_EXSTYLE))
            style |= WS_EX_LAYERED | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE
            if self._click_through:
                style |= WS_EX_TRANSPARENT
            else:
                style &= ~WS_EX_TRANSPARENT
            set_wl(hwnd, GWL_EXSTYLE, style)
            set_wp(
                hwnd,
                0,
                0,
                0,
                0,
                0,
                SWP_NOMOVE | SWP_NOSIZE | SWP_NOZORDER | SWP_NOACTIVATE | SWP_FRAMECHANGED,
            )
        except Exception:
            pass

    def set_visible(self, visible: bool) -> None:
        if not self._is_ready():
            return
        self._visible = bool(visible)
        if self._visible:
            if self._dirty:
                self._render()
            self._apply_win32_exstyle()
            funcs = _get_win32_funcs()
            if funcs is not None:
                # Apply WS_EX_NOACTIVATE before showing and reinforce with SW_SHOWNOACTIVATE + TOPMOST.
                self.win.deiconify()
                self.win.attributes("-topmost", True)
                self._apply_win32_exstyle()
                try:
                    _get_parent, _get_wl, _set_wl, set_wp, show_win = funcs
                    hwnd = self._get_hwnd()
                    show_win(hwnd, SW_SHOWNOACTIVATE)
                    set_wp(
                        hwnd,
                        HWND_TOPMOST,
                        0,
                        0,
                        0,
                        0,
                        SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE,
                    )
                except Exception:
                    pass
            else:
                self.win.deiconify()
                self.win.attributes("-topmost", True)
                self.win.update_idletasks()
        else:
            self.win.withdraw()

    def set_click_through(self, enabled: bool) -> None:
        if not self._is_ready():
            return
        self._click_through = bool(enabled)
        self._hint_label.configure(
            text="穿透锁定中" if self._click_through else "解锁：可拖动调整位置",
            fg="#64748b" if self._click_through else "#fbbf24",
        )
        self._apply_win32_exstyle()

    def configure_style(
        self,
        *,
        opacity: float,
        font_size: int,
        max_lines: int,
        show_original: bool,
        auto_clear_s: int,
    ) -> None:
        if not self._is_ready():
            return
        self._opacity = max(0.25, min(1.0, float(opacity)))
        self._font_size = max(11, min(32, int(font_size)))
        self._max_lines = max(1, min(8, int(max_lines)))
        self._show_original = bool(show_original)
        self._auto_clear_s = max(0, int(auto_clear_s))
        self.win.attributes("-alpha", self._opacity)
        if self._visible:
            self._render()
        else:
            self._dirty = True

    def set_status(self, text: str, color: str = "#7dd3fc") -> None:
        if not self._is_ready():
            return
        self._status_text = text
        self._status_color = color
        self._status_label.configure(text=text, fg=color)

    def push_entry(self, direction: str, original: str, translated: str, lang_tag: str = "") -> None:
        if not self._is_ready():
            return
        # Only clear the streaming line when the final entry belongs to the same direction.
        if self._live is not None and self._live.direction == direction:
            self._live = None
        self._entries.append(
            SubtitleEntry(
                direction=direction,
                original=original.strip(),
                translated=translated.strip(),
                timestamp=time.monotonic(),
                lang_tag=lang_tag.strip().upper(),
            )
        )
        if len(self._entries) > self._max_lines:
            self._entries = self._entries[-self._max_lines :]
        if self._visible:
            self._render()
        else:
            self._dirty = True

    LIVE_STALE_S = 10.0

    @staticmethod
    def _entry_tag(entry: SubtitleEntry) -> str:
        if entry.direction == "in":
            return f"[听·{entry.lang_tag}]" if entry.lang_tag else "[听]"
        return "[说]"

    @classmethod
    def live_main_text(cls, entry: SubtitleEntry) -> str:
        """Text of the streaming line: translation so far with a cursor, or an ellipsis before it starts."""
        tag = cls._entry_tag(entry)
        return f"{tag} {entry.translated} …" if entry.translated else f"{tag} …"

    def set_live_entry(self, direction: str, original: str, translated: str, lang_tag: str = "") -> None:
        """Show or update the streaming line; empty original and translation removes matching live line."""
        if not self._is_ready():
            return
        original = (original or "").strip()
        translated = (translated or "").strip()
        lang_tag = (lang_tag or "").strip().upper()
        if not original and not translated:
            if self._live is not None and (not direction or self._live.direction == direction):
                self._live = None
                if self._visible:
                    self._render()
                else:
                    self._dirty = True
            return

        if self._live is not None and (
            self._live.direction == direction
            and self._live.original == original
            and self._live.translated == translated
            and self._live.lang_tag == lang_tag
        ):
            self._live.timestamp = time.monotonic()
            return

        had_live = self._live is not None
        self._live = SubtitleEntry(
            direction=direction,
            original=original,
            translated=translated,
            timestamp=time.monotonic(),
            lang_tag=lang_tag,
        )
        if not self._visible:
            self._dirty = True
            return

        want_orig = bool(self._show_original and original)
        main_lbl, orig_lbl = self._live_main_lbl, self._live_orig_lbl
        if (
            had_live
            and main_lbl is not None
            and main_lbl.winfo_exists()
            and (orig_lbl is not None) == want_orig
        ):
            # Fast path: only retext/recolor existing labels instead of rebuilding the whole body.
            live_fg = "#cbd5e1" if direction == "in" else "#86efac"
            main_lbl.configure(text=self.live_main_text(self._live), fg=live_fg)
            if orig_lbl is not None and orig_lbl.winfo_exists():
                orig_lbl.configure(text=f"    {original}")
            self._fit_height()
            return
        self._render()

    def clear(self) -> None:
        if not self._is_ready():
            return
        self._entries.clear()
        self._live = None
        if self._visible:
            self._render()
        else:
            self._dirty = True

    def _start_drag(self, event: tk.Event) -> None:
        if not self._is_ready() or self._click_through:
            return
        self._dragging = True
        self._drag_offset = (event.x_root - self.win.winfo_x(), event.y_root - self.win.winfo_y())

    def _on_drag(self, event: tk.Event) -> None:
        if not self._is_ready() or self._click_through or not self._dragging:
            return
        nx = int(event.x_root - self._drag_offset[0])
        ny = int(event.y_root - self._drag_offset[1])
        self._anchor_x = nx
        self._anchor_y = ny
        self._last_geom = None
        self.win.geometry(f"+{nx}+{ny}")

    def _end_drag(self, _event: tk.Event) -> None:
        if not self._is_ready() or self._click_through or not self._dragging:
            return
        self._dragging = False
        self._anchor_x = int(self.win.winfo_x())
        self._anchor_y = int(self.win.winfo_y())
        self._last_geom = None
        if self._on_position_change:
            self._on_position_change(self._anchor_x, self._anchor_y)

    def _render(self) -> None:
        if not self._is_ready():
            return
        self._dirty = False
        for child in self._body.winfo_children():
            child.destroy()
        self._live_main_lbl = None
        self._live_orig_lbl = None

        wrap_main = max(int(420 * self._scale), self._width - int(40 * self._scale))
        wrap_orig = max(int(420 * self._scale), self._width - int(56 * self._scale))

        if not self._entries and self._live is None:
            lbl = tk.Label(
                self._body,
                text="等待游戏语音或按键说话...",
                font=("Microsoft YaHei UI", max(11, self._font_size - 2)),
                fg="#64748b",
                bg="#0f172a",
                anchor="w",
            )
            lbl.pack(fill="x", pady=4)
        else:
            n_final = self._max_lines - (1 if self._live is not None else 0)
            shown = self._entries[-n_final:] if n_final > 0 else []
            for entry in shown:
                row = tk.Frame(self._body, bg="#0f172a")
                row.pack(fill="x", pady=2)
                tag = self._entry_tag(entry)
                main_color = "#f8fafc" if entry.direction == "in" else "#bbf7d0"

                tk.Label(
                    row,
                    text=f"{tag} {entry.translated}",
                    font=("Microsoft YaHei UI", self._font_size, "bold"),
                    fg=main_color,
                    bg="#0f172a",
                    anchor="w",
                    justify="left",
                    wraplength=wrap_main,
                ).pack(fill="x")

                if self._show_original and entry.original:
                    tk.Label(
                        row,
                        text=f"    {entry.original}",
                        font=("Segoe UI", max(9, self._font_size - 4)),
                        fg="#94a3b8",
                        bg="#0f172a",
                        anchor="w",
                        justify="left",
                        wraplength=wrap_orig,
                    ).pack(fill="x")

            if self._live is not None:
                live = self._live
                row = tk.Frame(self._body, bg="#0f172a")
                row.pack(fill="x", pady=2)
                self._live_main_lbl = tk.Label(
                    row,
                    text=self.live_main_text(live),
                    font=("Microsoft YaHei UI", self._font_size, "bold"),
                    fg="#cbd5e1" if live.direction == "in" else "#86efac",
                    bg="#0f172a",
                    anchor="w",
                    justify="left",
                    wraplength=wrap_main,
                )
                self._live_main_lbl.pack(fill="x")
                if self._show_original and live.original:
                    self._live_orig_lbl = tk.Label(
                        row,
                        text=f"    {live.original}",
                        font=("Segoe UI", max(9, self._font_size - 4)),
                        fg="#94a3b8",
                        bg="#0f172a",
                        anchor="w",
                        justify="left",
                        wraplength=wrap_orig,
                    )
                    self._live_orig_lbl.pack(fill="x")

        self._fit_height()

    def _fit_height(self) -> None:
        if not self._is_ready() or not self._visible:
            return
        self.win.update_idletasks()
        needed_h = max(int(92 * self._scale), self._outer.winfo_reqheight() + 4)
        w = max(self._min_w, self._width)
        monitors = get_monitor_rects(self._master)
        draw_x, draw_y = fit_rect_above_bottom(self._anchor_x, self._anchor_y, w, needed_h, monitors)
        geom = (w, needed_h, int(draw_x), int(draw_y))
        if geom != self._last_geom:
            self._last_geom = geom
            self.win.geometry(f"{w}x{needed_h}+{int(draw_x)}+{int(draw_y)}")

    def _tick_cleanup(self) -> None:
        self._tick_after_id = None
        if not self._is_ready():
            return
        now = time.monotonic()
        changed = False
        if self._live is not None and (now - self._live.timestamp) >= self.LIVE_STALE_S:
            # Safety net if the turn never completed (e.g. the connection dropped mid-sentence).
            self._live = None
            changed = True
        if self._auto_clear_s > 0 and self._entries:
            before = len(self._entries)
            self._entries = [e for e in self._entries if (now - e.timestamp) < self._auto_clear_s]
            if len(self._entries) != before:
                changed = True
        if changed:
            if self._visible:
                self._render()
            else:
                self._dirty = True
        if self._is_ready():
            self._tick_after_id = self.win.after(1000, self._tick_cleanup)

    def destroy(self) -> None:
        self._alive = False
        if self._tick_after_id is not None:
            try:
                self.win.after_cancel(self._tick_after_id)
            except tk.TclError:
                pass
            self._tick_after_id = None
        try:
            self.win.destroy()
        except tk.TclError:
            pass
