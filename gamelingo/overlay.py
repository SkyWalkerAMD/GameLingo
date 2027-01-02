"""Borderless translucent always-on-top subtitle overlay window for GameLingo."""

from __future__ import annotations

import ctypes
import time
import tkinter as tk
from dataclasses import dataclass

GWL_EXSTYLE = -20
WS_EX_LAYERED = 0x00080000
WS_EX_TRANSPARENT = 0x00000020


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
    ) -> None:
        self._master = master
        self._scale = max(1.0, float(ui_scale))
        self._opacity = opacity
        self._font_size = font_size
        self._max_lines = max(1, int(max_lines))
        self._show_original = show_original
        self._click_through = click_through
        self._auto_clear_s = max(0, int(auto_clear_s))
        self._on_position_change = on_position_change

        self._entries: list[SubtitleEntry] = []
        # Streaming (not yet final) line shown below the finished ones; replaced by push_entry().
        self._live: SubtitleEntry | None = None
        self._live_main_lbl: tk.Label | None = None
        self._live_orig_lbl: tk.Label | None = None
        self._drag_offset = (0, 0)
        self._status_text = "GameLingo 待机"
        self._status_color = "#7dd3fc"

        self.win = tk.Toplevel(master)
        self.win.title("GameLingo Subtitle Overlay")
        self.win.overrideredirect(True)
        self.win.attributes("-topmost", True)
        self.win.attributes("-alpha", max(0.2, min(1.0, opacity)))
        self.win.configure(bg="#0b1220")

        screen_w = master.winfo_screenwidth()
        screen_h = master.winfo_screenheight()
        s = self._scale
        self._min_w = int(520 * s)
        width = min(int(820 * s), max(self._min_w, int(screen_w * 0.44)))
        init_x = x if x is not None else (screen_w - width) // 2
        init_y = y if y is not None else max(int(40 * s), screen_h - int(210 * s))
        # Keep a remembered position on screen even if DPI or resolution changed since it was saved.
        init_x = max(0, min(int(init_x), max(0, screen_w - int(120 * s))))
        init_y = max(0, min(int(init_y), max(0, screen_h - int(60 * s))))
        self.win.geometry(f"{width}x{int(150 * s)}+{init_x}+{init_y}")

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
            text="穿透锁定中" if click_through else "拖动调整位置",
            font=("Microsoft YaHei UI", 8),
            fg="#94a3b8",
            bg="#0f172a",
            anchor="e",
        )
        self._hint_label.pack(side="right")

        self._body = tk.Frame(self._outer, bg="#0f172a")
        self._body.pack(fill="both", expand=True)

        for widget in (self._outer, self._header, self._status_label, self._hint_label, self._body):
            widget.bind("<ButtonPress-1>", self._start_drag)
            widget.bind("<B1-Motion>", self._on_drag)
            widget.bind("<ButtonRelease-1>", self._end_drag)

        self.win.update_idletasks()
        self.set_click_through(click_through)
        self._render()
        self._tick_cleanup()

    def set_visible(self, visible: bool) -> None:
        if visible:
            self.win.deiconify()
            self.win.attributes("-topmost", True)
            self.win.update_idletasks()
            self.set_click_through(self._click_through)
        else:
            self.win.withdraw()

    def set_click_through(self, enabled: bool) -> None:
        self._click_through = bool(enabled)
        self._hint_label.configure(
            text="穿透锁定中" if self._click_through else "解锁：可拖动调整位置",
            fg="#64748b" if self._click_through else "#fbbf24",
        )
        user32 = getattr(ctypes, "windll", None)
        if user32 is None:
            return
        try:
            self.win.update_idletasks()
            hwnd = ctypes.windll.user32.GetParent(self.win.winfo_id())
            if not hwnd:
                hwnd = self.win.winfo_id()
            style = ctypes.windll.user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
            if self._click_through:
                style |= WS_EX_LAYERED | WS_EX_TRANSPARENT
            else:
                style |= WS_EX_LAYERED
                style &= ~WS_EX_TRANSPARENT
            ctypes.windll.user32.SetWindowLongW(hwnd, GWL_EXSTYLE, style)
        except Exception:
            pass

    def configure_style(
        self,
        *,
        opacity: float,
        font_size: int,
        max_lines: int,
        show_original: bool,
        auto_clear_s: int,
    ) -> None:
        self._opacity = max(0.25, min(1.0, float(opacity)))
        self._font_size = max(11, min(32, int(font_size)))
        self._max_lines = max(1, min(8, int(max_lines)))
        self._show_original = bool(show_original)
        self._auto_clear_s = max(0, int(auto_clear_s))
        self.win.attributes("-alpha", self._opacity)
        self._render()

    def set_status(self, text: str, color: str = "#7dd3fc") -> None:
        self._status_text = text
        self._status_color = color
        self._status_label.configure(text=text, fg=color)

    def push_entry(self, direction: str, original: str, translated: str, lang_tag: str = "") -> None:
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
        self._render()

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
        """Show or update the streaming line; empty original and translation removes it."""
        original = (original or "").strip()
        translated = (translated or "").strip()
        if not original and not translated:
            if self._live is not None:
                self._live = None
                self._render()
            return
        had_live = self._live is not None
        self._live = SubtitleEntry(
            direction=direction,
            original=original,
            translated=translated,
            timestamp=time.monotonic(),
            lang_tag=(lang_tag or "").strip().upper(),
        )
        want_orig = bool(self._show_original and original)
        main_lbl, orig_lbl = self._live_main_lbl, self._live_orig_lbl
        if (
            had_live
            and main_lbl is not None
            and main_lbl.winfo_exists()
            and (orig_lbl is not None) == want_orig
        ):
            # Fast path: only retext the existing labels instead of rebuilding the whole body.
            main_lbl.configure(text=self.live_main_text(self._live))
            if orig_lbl is not None:
                orig_lbl.configure(text=f"    {original}")
            self._fit_height()
            return
        self._render()

    def clear(self) -> None:
        self._entries.clear()
        self._live = None
        self._render()

    def _start_drag(self, event: tk.Event) -> None:
        if self._click_through:
            return
        self._drag_offset = (event.x_root - self.win.winfo_x(), event.y_root - self.win.winfo_y())

    def _on_drag(self, event: tk.Event) -> None:
        if self._click_through:
            return
        nx = event.x_root - self._drag_offset[0]
        ny = event.y_root - self._drag_offset[1]
        self.win.geometry(f"+{nx}+{ny}")

    def _end_drag(self, _event: tk.Event) -> None:
        if self._click_through or not self._on_position_change:
            return
        self._on_position_change(self.win.winfo_x(), self.win.winfo_y())

    def _render(self) -> None:
        for child in self._body.winfo_children():
            child.destroy()
        self._live_main_lbl = None
        self._live_orig_lbl = None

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
                    wraplength=max(int(420 * self._scale), self.win.winfo_width() - int(40 * self._scale)),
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
                        wraplength=max(int(420 * self._scale), self.win.winfo_width() - int(56 * self._scale)),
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
                    wraplength=max(int(420 * self._scale), self.win.winfo_width() - int(40 * self._scale)),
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
                        wraplength=max(int(420 * self._scale), self.win.winfo_width() - int(56 * self._scale)),
                    )
                    self._live_orig_lbl.pack(fill="x")

        self._fit_height()

    def _fit_height(self) -> None:
        self.win.update_idletasks()
        needed_h = max(int(92 * self._scale), self._outer.winfo_reqheight() + 4)
        w = max(self._min_w, self.win.winfo_width())
        self.win.geometry(f"{w}x{needed_h}+{self.win.winfo_x()}+{self.win.winfo_y()}")

    def _tick_cleanup(self) -> None:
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
            self._render()
        if self.win.winfo_exists():
            self.win.after(1000, self._tick_cleanup)

    def destroy(self) -> None:
        try:
            self.win.destroy()
        except tk.TclError:
            pass
