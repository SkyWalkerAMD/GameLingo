"""Main dark desktop control panel GUI for GameLingo (v0.17.0: Stability, Voice Studio & Dual Silero AI VAD)."""

from __future__ import annotations

import datetime
import math
import queue
import threading
import tkinter as tk
from tkinter import messagebox, scrolledtext, ttk

try:
    import winsound
except ImportError:  # pragma: no cover
    winsound = None  # type: ignore[assignment]

from . import __app_name__, __version__
from .audio import (
    AudioDeviceList,
    AudioPlayer,
    EchoGate,
    LivePttMicStreamer,
    StreamingAudioPlayer,
    StreamingLoopbackListener,
    StreamingMicListener,
    StreamingVadSegmenter,
    devices_share_endpoint,
    find_device_by_name,
    list_audio_devices,
    shutdown_audio_engine,
)
from .config import (
    GAME_TERM_PACK_META,
    GEMINI_LIVE_VOICES,
    HOTKEY_SCOPES,
    LANG_SHORT_LABELS,
    PTT_KEYS,
    SPEAK_MODES,
    SPEAK_SOURCE_MODES,
    TARGET_LANGUAGES,
    AppConfig,
    format_custom_phrases,
    last_config_load_warning,
    load_config,
    parse_custom_phrases,
    save_config,
)
from .gcp_client import GcpApiError
from .gemini_live_client import (
    MAX_GLOSSARY_PHRASES,
    GeminiLiveClient,
    PersistentLiveSession,
    guess_lang_from_text,
)
from .hotkey import GlobalHotkeyWatcher, capture_next_pressed_key, is_running_as_admin
from .overlay import SubtitleOverlay
from .ui_scale import enable_windows_dpi_awareness, get_ui_scale, px, short_device_name
from .vad import last_silero_load_error, try_create_silero_detector
from .voice_studio import VoiceStudioDialog
from .voices import (
    GeminiVoicesClient,
    is_custom_voice_id,
    resolve_tts_model,
    should_use_expressive_tts,
)

# The Live model is locked to gemini-live-1 (best Chinese accuracy + zh/ja/en relay rules).
LOCKED_LIVE_MODEL = "gemini-live-1"
MAX_LOG_LINES = 800
_UI_QUEUE_MAX_BATCH = 64


def _safe_int(var: tk.Variable, default: int, lo: int, hi: int) -> int:
    try:
        val = float(var.get())
    except (tk.TclError, TypeError, ValueError):
        return default
    if not math.isfinite(val):
        return default
    return max(lo, min(hi, int(round(val))))


def _safe_float(var: tk.Variable, default: float, lo: float, hi: float) -> float:
    try:
        val = float(var.get())
    except (tk.TclError, TypeError, ValueError):
        return default
    if not math.isfinite(val):
        return default
    return max(lo, min(hi, val))


def _label_to_code(pairs: list[tuple[str, str]], label: str, fallback: str) -> str:
    for lbl, code in pairs:
        if lbl == label or code == label:
            return code
    return fallback


def _code_to_label(pairs: list[tuple[str, str]], code: str) -> str:
    for lbl, c in pairs:
        if c == code:
            return lbl
    return pairs[0][0]


def choose_default_loopback(loopback_names: list[str]) -> str:
    """Pick the best game audio loopback device, avoiding VB-CABLE loopbacks."""
    if not loopback_names:
        return ""
    non_cable = [n for n in loopback_names if "cable" not in n.lower()]
    candidates = non_cable or loopback_names
    for n in candidates:
        if "game" in n.lower():
            return n
    return candidates[0]


def choose_default_listen_output(loopback_name: str, output_names: list[str]) -> str:
    """Pick the best headset output for Chinese playback, avoiding CABLE Input and loopback endpoint."""
    if not output_names:
        return ""
    non_cable = [n for n in output_names if "cable" not in n.lower()]
    candidates = non_cable or output_names

    separate = [n for n in candidates if not devices_share_endpoint(loopback_name, n)]
    for n in separate:
        if "chat" in n.lower() or "headset" in n.lower() or "头戴" in n:
            return n
    if separate:
        return separate[0]
    return candidates[0]


def choose_default_mic(mic_names: list[str]) -> str:
    """Pick the user's real physical microphone, NEVER defaulting to VB-CABLE Output when avoidable."""
    if not mic_names:
        return ""
    non_cable = [n for n in mic_names if "cable" not in n.lower()]
    candidates = non_cable or mic_names
    for n in candidates:
        low = n.lower()
        if "inzone" in low or "chat" in low or "headset" in low or "麦克风" in n:
            return n
    return candidates[0]


def choose_default_virtual_cable_input(output_names: list[str]) -> str:
    """Pick VB-CABLE's 2ch CABLE Input playback sink (not CABLE In 16ch or S/PDIF)."""
    if not output_names:
        return ""
    for n in output_names:
        low = n.lower()
        if "cable input" in low and "16ch" not in low:
            return n
    for n in output_names:
        if "cable" in n.lower():
            return n
    return output_names[0]


def validate_speak_routing(mic_name: str, speak_out_name: str) -> tuple[str, str]:
    """Validate outgoing mic -> virtual cable routing to prevent inverted/loopback misconfiguration.

    Returns (status_kind, human_hint) where status_kind is 'good', 'warn', or 'error'.
    """
    mic_l = (mic_name or "").strip().lower()
    out_l = (speak_out_name or "").strip().lower()
    if "cable" in mic_l:
        return ("error", "⚠ 真实麦克风不能选 CABLE Output（会死循环），请改选耳机麦！")
    if "cable input" in out_l and "16ch" not in out_l:
        return ("good", "✓ 链路正常：送入 CABLE Input ══▶ 游戏内麦选 CABLE Output")
    if "cable" in out_l:
        return ("warn", "⚠ 建议改选 CABLE Input (2ch)，游戏内麦选 CABLE Output")
    if not out_l:
        return ("warn", "⚠ 未选虚拟线通道（安装 VB-CABLE 后选 CABLE Input）")
    return ("warn", "⚠ 当前未指向 CABLE Input，游戏内队友将听不到翻译语音")


def _play_beep_async(freq_hz: int, duration_ms: int) -> None:
    if winsound is None:
        return

    def _run() -> None:
        try:
            winsound.Beep(int(freq_hz), int(duration_ms))
        except Exception:
            pass

    threading.Thread(target=_run, daemon=True).start()


class GameLingoApp:
    """Coordinates bidirectional persistent Gemini Live WS, Toggle/Hold/OpenMic hotkeys, and overlay."""

    def __init__(self) -> None:
        self.cfg: AppConfig = load_config()
        model_id = self._resolve_model_from_cfg()
        self.gemini_client = GeminiLiveClient(
            api_key=self.cfg.effective_gemini_api_key(),
            model=model_id,
        )
        self.voices_client = GeminiVoicesClient(api_key=self.cfg.effective_gemini_api_key())
        self._voice_options: list[tuple[str, str]] = list(GEMINI_LIVE_VOICES)
        self._ensure_voice_option(self.cfg.gemini_voice_name, self.cfg.gemini_voice_label)
        self._voice_studio: VoiceStudioDialog | None = None
        self._speak_tts_queue: queue.Queue[tuple[str, str, str, str] | None] = queue.Queue()
        self._speak_tts_thread = threading.Thread(
            target=self._speak_tts_worker_loop, name="GameLingo-38TTS", daemon=True
        )
        self._speak_tts_thread.start()
        self.outgoing_player = AudioPlayer()
        self.listen_play_gate = EchoGate(tail_s=0.28)
        self.listen_player = StreamingAudioPlayer(
            src_rate=24000,
            echo_gate=self.listen_play_gate,
            on_error=lambda msg: self._ui_queue.put(("log", f"[播报错误] {msg}")),
        )
        self.listen_player.start()

        self.speak_player = StreamingAudioPlayer(
            src_rate=24000,
            echo_gate=None,
            on_error=lambda msg: self._ui_queue.put(("log", f"[虚拟麦播报错误] {msg}")),
        )
        self.speak_player.start()
        self.devices: AudioDeviceList = AudioDeviceList([], [], [])

        self._ui_queue: queue.Queue[tuple[str, object]] = queue.Queue()
        self._listener: StreamingLoopbackListener | None = None
        self._live_listen_session: PersistentLiveSession | None = None
        self._mic_listener: StreamingMicListener | None = None
        self._live_speak_session: PersistentLiveSession | None = None

        self._listening = False
        self._speaking_armed = False  # Speak subsystem enabled / persistent session ready
        self._speaking_active = False  # Actively transmitting mic audio (Toggle ON / Hold down / OpenMic)
        self._detecting_key = False
        self._key_detect_stop = threading.Event()
        self._shutting_down = False
        self._last_listen_pct: int = -1
        self._last_mic_pct: int = -1
        self._testing_api = False
        self._testing_listen_voice = False
        self._testing_tts = False

        self._listen_vad_detector = try_create_silero_detector()
        self._mic_vad_detector = try_create_silero_detector()
        self._neural_vad_ready = (
            self._listen_vad_detector is not None and self._mic_vad_detector is not None
        )
        neural_on = bool(self.cfg.neural_vad_enabled and self._neural_vad_ready)

        self._listen_segmenter = StreamingVadSegmenter(
            threshold=self.cfg.vad_threshold,
            silence_ms=self.cfg.silence_ms,
            max_utterance_s=self.cfg.max_utterance_s,
            neural_detector=self._listen_vad_detector,
            use_neural_vad=neural_on,
            speech_prob_threshold=self.cfg.listen_speech_prob,
        )
        self._mic_segmenter = StreamingVadSegmenter(
            threshold=self.cfg.mic_vad_threshold,
            silence_ms=self.cfg.mic_silence_ms,
            max_utterance_s=self.cfg.max_utterance_s,
            neural_detector=self._mic_vad_detector,
            use_neural_vad=neural_on,
            speech_prob_threshold=self.cfg.mic_speech_prob,
        )
        self._ptt_streamer = LivePttMicStreamer(
            on_chunk=self._on_ptt_pcm_chunk,
            on_end=self._on_ptt_stream_finished,
            on_level=lambda lvl: self._ui_queue.put(("mic_level", lvl)),
            on_error=lambda msg: self._ui_queue.put(("log", f"[长按录音错误] {msg}")),
        )
        self._hotkey_watcher = GlobalHotkeyWatcher(
            key_name=self.cfg.ptt_key,
            mode=self.cfg.ptt_mode,
            on_activate=lambda: self._ui_queue.put(("hotkey_activate", None)),
            on_deactivate=lambda: self._ui_queue.put(("hotkey_deactivate", None)),
            on_error=lambda msg: self._ui_queue.put(("log", f"[热键错误] {msg}")),
        )

        self.root = tk.Tk()
        self.root.title(f"{__app_name__} v{__version__} - Gemini Live 全球 70+ 语言实时双向同传")
        self._ui_scale = get_ui_scale(self.root)
        screen_w = self.root.winfo_screenwidth()
        screen_h = self.root.winfo_screenheight()
        win_w = min(self._px(980), int(screen_w * 0.94))
        win_h = min(self._px(760), int(screen_h * 0.90))
        pos_x = max(0, (screen_w - win_w) // 2)
        pos_y = max(0, (screen_h - win_h) // 3)
        self.root.geometry(f"{win_w}x{win_h}+{pos_x}+{pos_y}")
        self.root.minsize(min(self._px(840), win_w), min(self._px(620), win_h))
        self.root.configure(bg="#0b1120")
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)

        self._setup_styles()
        self._build_vars(model_id)
        self._build_ui()

        self.overlay = SubtitleOverlay(
            self.root,
            opacity=self.cfg.overlay_opacity,
            font_size=self.cfg.overlay_font_size,
            max_lines=self.cfg.overlay_max_lines,
            show_original=self.cfg.overlay_show_original,
            click_through=self.cfg.overlay_click_through,
            auto_clear_s=self.cfg.overlay_auto_clear_s,
            x=self.cfg.overlay_x,
            y=self.cfg.overlay_y,
            on_position_change=self._on_overlay_moved,
            ui_scale=self._ui_scale,
            visible=self.cfg.overlay_enabled,
        )

        self._refresh_devices(force_reinit=False)
        self._apply_listen_audio_output()
        self._apply_speak_controls_live(restart_if_active=False)
        self._sync_vad_scales()
        self._hotkey_watcher.start()
        self._poll_ui_queue()
        cfg_warn = last_config_load_warning()
        if cfg_warn:
            self._log(f"[配置告警] {cfg_warn}")
        if self._neural_vad_ready and self.var_neural_vad.get():
            self._log(f"就绪：v{__version__} 已启用 AI 人声过滤（Silero VAD）。在「设置」页可调整设备、热键与音色。")
        elif self._neural_vad_ready:
            self._log(f"就绪：v{__version__} 当前处于音量阈值模式（可在「设置」页勾选「AI 人声过滤」）。")
        else:
            vad_err = last_silero_load_error()
            if vad_err:
                self._log(f"就绪：v{__version__} 未加载 ONNX 人声模型（{vad_err}），已自动回退至音量阈值模式。")
            else:
                self._log(f"就绪：v{__version__} 未加载 ONNX 人声模型，已自动回退至音量阈值模式。")
        if not is_running_as_admin():
            self._log("提示：如在反作弊/管理员权限游戏内全局热键不响应，右键以管理员身份运行 GameLingo 即可。")

    def _resolve_model_from_cfg(self) -> str:
        return LOCKED_LIVE_MODEL

    def _px(self, value: float) -> int:
        """Scale a 96-DPI design pixel value to the current monitor DPI."""
        return px(self._ui_scale, value)

    def _setup_styles(self) -> None:
        style = ttk.Style(self.root)
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass
        P = self._px
        bg = "#0b1120"
        card = "#111827"
        field = "#0f172a"
        edge = "#1e293b"
        fg = "#e5e7eb"
        muted = "#94a3b8"
        accent = "#0ea5e9"
        ui = "Microsoft YaHei UI"

        style.configure(".", background=bg, foreground=fg, font=(ui, 10))
        style.configure("TFrame", background=bg)
        style.configure("Card.TFrame", background=card)
        style.configure("TLabel", background=bg, foreground=fg)
        style.configure("Card.TLabel", background=card, foreground=fg)
        style.configure("Muted.TLabel", background=card, foreground=muted, font=(ui, 9))
        style.configure("BgMuted.TLabel", background=bg, foreground=muted, font=(ui, 9))
        style.configure("Auto.TLabel", background=card, foreground="#38bdf8", font=(ui, 10, "bold"))
        style.configure("Good.TLabel", background=card, foreground="#4ade80", font=(ui, 9, "bold"))
        style.configure("Warn.TLabel", background=card, foreground="#fbbf24", font=(ui, 9, "bold"))
        style.configure("Error.TLabel", background=card, foreground="#f87171", font=(ui, 9, "bold"))
        style.configure("Title.TLabel", background=bg, foreground="#f8fafc", font=(ui, 17, "bold"))
        style.configure("Version.TLabel", background=bg, foreground="#38bdf8", font=(ui, 10, "bold"))
        style.configure("Sub.TLabel", background=bg, foreground=muted, font=(ui, 10))
        style.configure("StatusTitle.TLabel", background=card, foreground="#f8fafc", font=(ui, 12, "bold"))
        style.configure("StatusOn.TLabel", background=card, foreground="#4ade80", font=(ui, 11, "bold"))
        style.configure("StatusHot.TLabel", background=card, foreground="#fbbf24", font=(ui, 11, "bold"))
        style.configure("StatusOff.TLabel", background=card, foreground="#64748b", font=(ui, 11, "bold"))
        style.configure("Detail.TLabel", background=card, foreground=muted, font=(ui, 9))
        style.configure("TLabelframe", background=card, foreground="#7dd3fc", bordercolor=edge)
        style.configure("TLabelframe.Label", background=card, foreground="#7dd3fc", font=(ui, 10, "bold"))

        style.configure("TButton", background=edge, foreground="#f8fafc", padding=(P(12), P(6)), borderwidth=0, focuscolor=edge)
        style.map("TButton", background=[("active", "#334155")])
        style.configure("Primary.TButton", background="#10b981", foreground="#022c22", padding=(P(20), P(10)), font=(ui, 12, "bold"), focuscolor="#10b981")
        style.map("Primary.TButton", background=[("active", "#34d399")])
        style.configure("HeroStop.TButton", background="#b91c1c", foreground="#fef2f2", padding=(P(20), P(10)), font=(ui, 12, "bold"), focuscolor="#b91c1c")
        style.map("HeroStop.TButton", background=[("active", "#dc2626")])
        style.configure("Accent.TButton", background=accent, foreground="#082f49", padding=(P(14), P(7)), font=(ui, 10, "bold"), focuscolor=accent)
        style.map("Accent.TButton", background=[("active", "#38bdf8")])
        style.configure("Danger.TButton", background="#b91c1c", foreground="#fef2f2", padding=(P(14), P(7)), font=(ui, 10, "bold"), focuscolor="#b91c1c")
        style.map("Danger.TButton", background=[("active", "#dc2626")])

        style.configure("TCheckbutton", background=card, foreground=fg, indicatorsize=P(13), indicatormargin=(0, 0, P(6), 0))
        style.map("TCheckbutton", background=[("active", card)])
        style.configure("TCombobox", fieldbackground=field, background=edge, foreground="#f8fafc", arrowcolor="#e2e8f0", arrowsize=P(13), padding=(P(4), P(2)))
        style.map(
            "TCombobox",
            fieldbackground=[("readonly", field), ("disabled", edge)],
            foreground=[("readonly", "#f8fafc"), ("disabled", "#64748b")],
            selectbackground=[("readonly", "#0284c7")],
            selectforeground=[("readonly", "#f8fafc")],
        )
        style.configure("TEntry", fieldbackground=field, foreground="#f8fafc", insertcolor="#f8fafc", padding=(P(4), P(3)))
        style.configure("TSpinbox", fieldbackground=field, foreground="#f8fafc", background=edge, arrowcolor="#e2e8f0", arrowsize=P(11), padding=(P(4), P(2)))
        style.configure("Vertical.TScrollbar", background=edge, troughcolor=bg, bordercolor=bg, arrowcolor="#cbd5e1", arrowsize=P(14), gripcount=0)
        style.map("Vertical.TScrollbar", background=[("active", "#334155")])

        style.configure("Horizontal.TProgressbar", troughcolor=edge, background="#38bdf8", thickness=P(10), borderwidth=0)
        style.configure("Listen.Horizontal.TProgressbar", troughcolor=edge, background="#38bdf8", thickness=P(12), borderwidth=0)
        style.configure("Mic.Horizontal.TProgressbar", troughcolor=edge, background="#4ade80", thickness=P(12), borderwidth=0)

        style.configure("TNotebook", background=bg, borderwidth=0, tabmargins=(P(2), P(4), P(2), 0))
        style.configure("TNotebook.Tab", background=edge, foreground="#cbd5e1", padding=(P(22), P(7)), font=(ui, 11, "bold"), borderwidth=0)
        style.map("TNotebook.Tab", background=[("selected", "#0284c7")], foreground=[("selected", "#ffffff")])
        style.configure("Treeview", background=field, foreground="#e2e8f0", fieldbackground=field, rowheight=P(24))
        style.map("Treeview", background=[("selected", "#0284c7")], foreground=[("selected", "#ffffff")])
        style.configure("Treeview.Heading", background=edge, foreground="#7dd3fc", font=(ui, 9, "bold"))
        self.root.option_add("*TCombobox*Listbox.background", field)
        self.root.option_add("*TCombobox*Listbox.foreground", "#f8fafc")
        self.root.option_add("*TCombobox*Listbox.selectBackground", "#0284c7")
        self.root.option_add("*TCombobox*Listbox.selectForeground", "#ffffff")
        self.root.option_add("*TCombobox*Listbox.font", (ui, 10))

    def _build_vars(self, model_id: str) -> None:
        self.var_gemini_key = tk.StringVar(value=self.cfg.gemini_api_key)
        self.var_listen_tgt = tk.StringVar(value=_code_to_label(TARGET_LANGUAGES, self.cfg.listen_target_lang))
        self.var_loopback = tk.StringVar(value=self.cfg.loopback_device_name)
        self.var_listen_speak = tk.BooleanVar(value=self.cfg.listen_speak_enabled)
        self.var_listen_out = tk.StringVar(value=self.cfg.listen_output_device_name)
        self.var_listen_vol = tk.DoubleVar(value=self.cfg.listen_volume)
        self.var_neural_vad = tk.BooleanVar(value=bool(self.cfg.neural_vad_enabled and self._neural_vad_ready))
        self.var_listen_prob = tk.DoubleVar(value=self.cfg.listen_speech_prob)
        self.var_vad = tk.DoubleVar(value=self.cfg.vad_threshold)
        self.var_silence_ms = tk.IntVar(value=self.cfg.silence_ms)

        self.var_mic = tk.StringVar(value=self.cfg.mic_device_name)
        self.var_output = tk.StringVar(value=self.cfg.tts_output_device_name)
        self.var_speak_mode = tk.StringVar(value=_code_to_label(SPEAK_MODES, self.cfg.ptt_mode))
        self.var_hotkey_scope = tk.StringVar(value=_code_to_label(HOTKEY_SCOPES, self.cfg.hotkey_scope))
        init_key = (self.cfg.ptt_key or "").strip() or "T"
        self.var_ptt_key = tk.StringVar(value=init_key)
        self.var_hotkey_beep = tk.BooleanVar(value=self.cfg.hotkey_beep)
        self.var_mic_prob = tk.DoubleVar(value=self.cfg.mic_speech_prob)
        self.var_mic_vad = tk.DoubleVar(value=self.cfg.mic_vad_threshold)
        self.var_duck_mic = tk.BooleanVar(value=self.cfg.speak_duck_during_listen)
        self.var_speak_tgt = tk.StringVar(value=_code_to_label(TARGET_LANGUAGES, self.cfg.speak_target_lang))
        self.var_speak_source = tk.StringVar(value=_code_to_label(SPEAK_SOURCE_MODES, self.cfg.speak_source_mode))
        self.var_voice = tk.StringVar(value=_code_to_label(self._voice_options, self.cfg.gemini_voice_name))

        self.var_overlay_on = tk.BooleanVar(value=self.cfg.overlay_enabled)
        self.var_overlay_lock = tk.BooleanVar(value=self.cfg.overlay_click_through)
        self.var_overlay_orig = tk.BooleanVar(value=self.cfg.overlay_show_original)
        self.var_overlay_font = tk.IntVar(value=self.cfg.overlay_font_size)
        self.var_glossary_packs: dict[str, tk.BooleanVar] = {
            code: tk.BooleanVar(value=(code in self.cfg.glossary_packs))
            for code, _label in GAME_TERM_PACK_META
        }
        self.var_custom_phrases = tk.StringVar(value=format_custom_phrases(self.cfg.custom_phrases))
        self.var_test_text = tk.StringVar(value="有一队敌人来了。")
        self.var_show_key = tk.BooleanVar(value=False)

    def _make_scale(self, parent: tk.Misc, *, from_: float, to: float, resolution: float, variable: tk.Variable, command) -> tk.Scale:
        P = self._px
        return tk.Scale(
            parent,
            from_=from_,
            to=to,
            resolution=resolution,
            orient="horizontal",
            variable=variable,
            bg="#111827",
            fg="#e5e7eb",
            activebackground="#38bdf8",
            troughcolor="#334155",
            highlightthickness=0,
            bd=1,
            sliderrelief="raised",
            font=("Microsoft YaHei UI", 9),
            width=P(12),
            sliderlength=P(24),
            length=P(150),
            command=command,
        )

    def _build_ui(self) -> None:
        P = self._px

        header = ttk.Frame(self.root)
        header.pack(fill="x", padx=P(18), pady=(P(12), P(2)))
        ttk.Label(header, text=__app_name__, style="Title.TLabel").pack(side="left")
        ttk.Label(header, text=f"v{__version__}", style="Version.TLabel").pack(side="left", padx=(P(8), 0), pady=(P(7), 0))
        ttk.Label(header, text="Gemini Live 实时双向游戏同传", style="Sub.TLabel").pack(side="left", padx=(P(16), 0), pady=(P(7), 0))

        # Bottom status line shows the latest log entry on every tab (e.g. self-test results from Settings).
        status_bar = ttk.Frame(self.root)
        status_bar.pack(side="bottom", fill="x", padx=P(18), pady=(0, P(8)))
        self.lbl_last_log = ttk.Label(status_bar, text="", style="BgMuted.TLabel", anchor="w", width=1)
        self.lbl_last_log.pack(side="left", fill="x", expand=True)

        self.notebook = ttk.Notebook(self.root)
        self.notebook.pack(fill="both", expand=True, padx=P(14), pady=(P(6), P(6)))
        home = ttk.Frame(self.notebook, padding=(P(4), P(12), P(4), P(4)))
        settings_host = ttk.Frame(self.notebook)
        self.notebook.add(home, text="主页")
        self.notebook.add(settings_host, text="设置")

        self._build_home_tab(home)
        self._build_settings_tab(self._make_scrollable(settings_host))

    def _build_home_tab(self, parent: ttk.Frame) -> None:
        P = self._px

        ctrl = ttk.Frame(parent, style="Card.TFrame", padding=(P(16), P(14)))
        ctrl.pack(fill="x")
        self.btn_master = ttk.Button(ctrl, text="▶ 一键开启游戏同传", style="Primary.TButton", command=self._toggle_master)
        self.btn_master.pack(side="left")
        self.btn_listen = ttk.Button(ctrl, text="仅听译", style="Accent.TButton", command=self._toggle_listen)
        self.btn_listen.pack(side="left", padx=(P(16), P(8)))
        self.btn_speak = ttk.Button(ctrl, text="仅说译", style="Accent.TButton", command=self._toggle_speak)
        self.btn_speak.pack(side="left")
        self.lbl_state = ttk.Label(ctrl, text="待机中", style="Muted.TLabel", anchor="e")
        self.lbl_state.pack(side="right", padx=(P(12), 0))

        row = ttk.Frame(parent)
        row.pack(fill="x", pady=(P(10), 0))
        row.columnconfigure(0, weight=1, uniform="status")
        row.columnconfigure(1, weight=1, uniform="status")
        self._listen_status = self._build_status_card(row, 0, "听队友", "Listen.Horizontal.TProgressbar", "人声")
        self._speak_status = self._build_status_card(row, 1, "回队友", "Mic.Horizontal.TProgressbar", "麦克风")
        self.pb_listen = self._listen_status["pb"]
        self.pb_mic = self._speak_status["pb"]

        log_card = ttk.Labelframe(parent, text="实时对话记录", padding=P(8))
        log_card.pack(fill="both", expand=True, pady=(P(10), 0))
        self.txt_log = scrolledtext.ScrolledText(
            log_card,
            bg="#0f172a",
            fg="#e2e8f0",
            insertbackground="#f8fafc",
            font=("Consolas", 10),
            wrap="word",
            relief="flat",
            padx=P(6),
            pady=P(4),
            height=8,
        )
        self.txt_log.pack(fill="both", expand=True)
        self.txt_log.configure(state="disabled")

    def _build_status_card(self, parent: ttk.Frame, col: int, title: str, pb_style: str, meter_label: str) -> dict:
        P = self._px
        card = ttk.Frame(parent, style="Card.TFrame", padding=(P(14), P(12)))
        card.grid(row=0, column=col, sticky="nsew", padx=(0, P(5)) if col == 0 else (P(5), 0))
        card.columnconfigure(1, weight=1)

        d = P(14)
        lamp = tk.Canvas(card, width=d, height=d, bg="#111827", highlightthickness=0, bd=0)
        lamp.grid(row=0, column=0, sticky="w", padx=(0, P(8)))
        dot = lamp.create_oval(1, 1, d - 1, d - 1, fill="#475569", outline="")
        ttk.Label(card, text=title, style="StatusTitle.TLabel").grid(row=0, column=1, sticky="w")
        state = ttk.Label(card, text="已停止", style="StatusOff.TLabel")
        state.grid(row=0, column=2, sticky="e")

        detail = ttk.Label(card, text="", style="Detail.TLabel", width=1)
        detail.grid(row=1, column=0, columnspan=3, sticky="ew", pady=(P(6), 0))
        detail2 = ttk.Label(card, text="", style="Detail.TLabel", width=1)
        detail2.grid(row=2, column=0, columnspan=3, sticky="ew", pady=(P(2), P(8)))

        meter = ttk.Frame(card, style="Card.TFrame")
        meter.grid(row=3, column=0, columnspan=3, sticky="ew")
        ttk.Label(meter, text=meter_label, style="Detail.TLabel").pack(side="left", padx=(0, P(8)))
        pb = ttk.Progressbar(meter, orient="horizontal", mode="determinate", maximum=100, style=pb_style)
        pb.pack(side="left", fill="x", expand=True)
        return {"lamp": lamp, "dot": dot, "state": state, "detail": detail, "detail2": detail2, "pb": pb}

    def _make_scrollable(self, host: ttk.Frame) -> ttk.Frame:
        """Wrap a tab in a vertically scrollable canvas so Settings never gets clipped on small windows."""
        P = self._px
        canvas = tk.Canvas(host, bg="#0b1120", highlightthickness=0, bd=0)
        vsb = ttk.Scrollbar(host, orient="vertical", command=canvas.yview)
        canvas.configure(yscrollcommand=vsb.set)
        vsb.pack(side="right", fill="y")
        canvas.pack(side="left", fill="both", expand=True)
        inner = ttk.Frame(canvas, padding=(P(4), P(12), P(10), P(8)))
        win_id = canvas.create_window((0, 0), window=inner, anchor="nw")
        inner.bind("<Configure>", lambda _e: canvas.configure(scrollregion=canvas.bbox("all")))
        canvas.bind("<Configure>", lambda e: canvas.itemconfigure(win_id, width=e.width))

        def _on_wheel(event: tk.Event) -> None:
            try:
                if self.notebook.index("current") != 1:
                    return
                if str(event.widget.winfo_toplevel()) != str(self.root):
                    return  # combobox dropdowns, Voice Studio, etc. keep their own scrolling
            except (tk.TclError, AttributeError):
                return
            if inner.winfo_reqheight() <= canvas.winfo_height():
                return
            canvas.yview_scroll(int(-event.delta / 120), "units")

        self.root.bind_all("<MouseWheel>", _on_wheel, add="+")
        return inner

    def _build_settings_tab(self, parent: ttk.Frame) -> None:
        P = self._px
        gap = P(10)

        bar = ttk.Frame(parent, style="Card.TFrame", padding=(P(12), P(10)))
        bar.pack(fill="x", pady=(0, gap))
        ttk.Button(bar, text="保存配置", style="Accent.TButton", command=self._save_from_ui).pack(side="left")
        self.btn_refresh = ttk.Button(bar, text="刷新音频设备", command=lambda: self._refresh_devices(force_reinit=True))
        self.btn_refresh.pack(side="left", padx=(P(8), 0))
        self.btn_api_test = ttk.Button(bar, text="一键测试 Gemini Live", command=self._run_api_self_test)
        self.btn_api_test.pack(side="left", padx=(P(8), 0))
        ttk.Label(bar, text="关闭程序时自动保存", style="Muted.TLabel").pack(side="right")

        # Credentials & model
        api_card = ttk.Labelframe(parent, text="Gemini 凭据与模型", padding=P(12))
        api_card.pack(fill="x", pady=(0, gap))
        api_card.columnconfigure(1, weight=1)
        ttk.Label(api_card, text="Gemini Key", style="Card.TLabel").grid(row=0, column=0, sticky="w", padx=(0, P(10)), pady=P(3))
        self.entry_key = ttk.Entry(api_card, textvariable=self.var_gemini_key, show="*")
        self.entry_key.grid(row=0, column=1, columnspan=2, sticky="ew", pady=P(3))
        ttk.Checkbutton(api_card, text="显示", variable=self.var_show_key, command=self._toggle_key_visibility).grid(row=0, column=3, padx=(P(10), 0))
        ttk.Label(api_card, text="Live 模型", style="Card.TLabel").grid(row=1, column=0, sticky="w", padx=(0, P(10)), pady=P(3))
        ttk.Label(api_card, text=f"{LOCKED_LIVE_MODEL}（已锁定）", style="Auto.TLabel").grid(row=1, column=1, sticky="w", pady=P(3))
        self.chk_neural_vad = ttk.Checkbutton(
            api_card,
            text="AI 人声过滤（抗枪声/脚步/键盘）",
            variable=self.var_neural_vad,
            command=self._on_neural_vad_toggled,
        )
        self.chk_neural_vad.grid(row=1, column=2, columnspan=2, sticky="e", pady=P(3))
        if not self._neural_vad_ready:
            self.chk_neural_vad.configure(state="disabled")

        grid = ttk.Frame(parent)
        grid.pack(fill="x", pady=(0, gap))
        grid.columnconfigure(0, weight=1, uniform="cards")
        grid.columnconfigure(1, weight=1, uniform="cards")

        # Listen settings
        listen_card = ttk.Labelframe(grid, text="听队友", padding=P(12))
        listen_card.grid(row=0, column=0, sticky="nsew", padx=(0, P(5)))
        listen_card.columnconfigure(1, weight=1)
        rp = {"pady": P(3)}

        ttk.Label(listen_card, text="回环设备", style="Card.TLabel").grid(row=0, column=0, sticky="w", padx=(0, P(10)), **rp)
        self.cb_loopback = ttk.Combobox(listen_card, textvariable=self.var_loopback, state="readonly")
        self.cb_loopback.grid(row=0, column=1, sticky="ew", **rp)
        self.cb_loopback.bind("<<ComboboxSelected>>", lambda _e: self._on_listen_runtime_option_changed())

        ttk.Label(listen_card, text="译成", style="Card.TLabel").grid(row=1, column=0, sticky="w", padx=(0, P(10)), **rp)
        tgt_row = ttk.Frame(listen_card, style="Card.TFrame")
        tgt_row.grid(row=1, column=1, sticky="ew", **rp)
        self.cb_listen_tgt = ttk.Combobox(
            tgt_row,
            textvariable=self.var_listen_tgt,
            values=[x[0] for x in TARGET_LANGUAGES],
            state="readonly",
            width=16,
        )
        self.cb_listen_tgt.pack(side="left")
        self.cb_listen_tgt.bind("<<ComboboxSelected>>", lambda _e: self._on_listen_runtime_option_changed())
        ttk.Label(tgt_row, text="70+ 语言自动识别", style="Muted.TLabel").pack(side="left", padx=(P(10), 0))

        ttk.Label(listen_card, text="语音播报", style="Card.TLabel").grid(row=2, column=0, sticky="w", padx=(0, P(10)), **rp)
        spk_row = ttk.Frame(listen_card, style="Card.TFrame")
        spk_row.grid(row=2, column=1, sticky="ew", **rp)
        ttk.Checkbutton(spk_row, text="耳机播报中文语音", variable=self.var_listen_speak, command=self._apply_listen_audio_output).pack(side="left")
        self.lbl_isolation = ttk.Label(spk_row, text="", style="Good.TLabel")
        self.lbl_isolation.pack(side="right")

        ttk.Label(listen_card, text="播报设备", style="Card.TLabel").grid(row=3, column=0, sticky="w", padx=(0, P(10)), **rp)
        self.cb_listen_out = ttk.Combobox(listen_card, textvariable=self.var_listen_out, state="readonly")
        self.cb_listen_out.grid(row=3, column=1, sticky="ew", **rp)
        self.cb_listen_out.bind("<<ComboboxSelected>>", lambda _e: self._apply_listen_audio_output())

        ttk.Label(listen_card, text="播报音量", style="Card.TLabel").grid(row=4, column=0, sticky="w", padx=(0, P(10)), **rp)
        vol_row = ttk.Frame(listen_card, style="Card.TFrame")
        vol_row.grid(row=4, column=1, sticky="ew", **rp)
        self._make_scale(
            vol_row, from_=0.1, to=1.5, resolution=0.05, variable=self.var_listen_vol,
            command=lambda _v: self._apply_listen_audio_output(),
        ).pack(side="left", fill="x", expand=True)
        ttk.Label(vol_row, text="断句(ms)", style="Card.TLabel").pack(side="left", padx=(P(10), P(4)))
        ttk.Spinbox(vol_row, from_=250, to=2000, increment=50, textvariable=self.var_silence_ms, width=5, command=self._apply_vad_live).pack(side="left")

        self.lbl_listen_vad = ttk.Label(listen_card, text="人声概率", style="Card.TLabel")
        self.lbl_listen_vad.grid(row=5, column=0, sticky="w", padx=(0, P(10)), **rp)
        vad_row = ttk.Frame(listen_card, style="Card.TFrame")
        vad_row.grid(row=5, column=1, sticky="ew", **rp)
        self.scale_listen_vad = self._make_scale(
            vad_row, from_=0.20, to=0.85, resolution=0.02, variable=self.var_listen_prob,
            command=lambda _v: self._apply_vad_live(),
        )
        self.scale_listen_vad.pack(side="left", fill="x", expand=True)
        self.pb_listen_cfg = ttk.Progressbar(vad_row, orient="horizontal", mode="determinate", maximum=100, length=P(90), style="Listen.Horizontal.TProgressbar")
        self.pb_listen_cfg.pack(side="right", padx=(P(10), 0))

        # Speak & hotkey settings
        speak_card = ttk.Labelframe(grid, text="回队友与热键", padding=P(12))
        speak_card.grid(row=0, column=1, sticky="nsew", padx=(P(5), 0))
        speak_card.columnconfigure(1, weight=1)

        ttk.Label(speak_card, text="真实麦克风", style="Card.TLabel").grid(row=0, column=0, sticky="w", padx=(0, P(10)), **rp)
        self.cb_mic = ttk.Combobox(speak_card, textvariable=self.var_mic, state="readonly")
        self.cb_mic.grid(row=0, column=1, sticky="ew", **rp)
        self.cb_mic.bind("<<ComboboxSelected>>", lambda _e: self._apply_speak_controls_live(restart_if_active=True))

        ttk.Label(speak_card, text="送入虚拟线", style="Card.TLabel").grid(row=1, column=0, sticky="w", padx=(0, P(10)), **rp)
        self.cb_output = ttk.Combobox(speak_card, textvariable=self.var_output, state="readonly")
        self.cb_output.grid(row=1, column=1, sticky="ew", **rp)
        self.cb_output.bind("<<ComboboxSelected>>", lambda _e: self._apply_speak_controls_live(restart_if_active=False))

        ttk.Label(speak_card, text="控制方式", style="Card.TLabel").grid(row=2, column=0, sticky="w", padx=(0, P(10)), **rp)
        self.cb_speak_mode = ttk.Combobox(
            speak_card,
            textvariable=self.var_speak_mode,
            values=[x[0] for x in SPEAK_MODES],
            state="readonly",
        )
        self.cb_speak_mode.grid(row=2, column=1, sticky="ew", **rp)
        self.cb_speak_mode.bind("<<ComboboxSelected>>", lambda _e: self._apply_speak_controls_live(restart_if_active=True))

        ttk.Label(speak_card, text="热键 / 范围", style="Card.TLabel").grid(row=3, column=0, sticky="w", padx=(0, P(10)), **rp)
        hk_row = ttk.Frame(speak_card, style="Card.TFrame")
        hk_row.grid(row=3, column=1, sticky="ew", **rp)
        ptt_values = list(PTT_KEYS)
        cur_ptt_key = self.var_ptt_key.get().strip()
        if cur_ptt_key and cur_ptt_key not in ptt_values:
            ptt_values.append(cur_ptt_key)
        self.cb_ptt_key = ttk.Combobox(hk_row, textvariable=self.var_ptt_key, values=ptt_values, state="readonly", width=8)
        self.cb_ptt_key.pack(side="left")
        self.cb_ptt_key.bind("<<ComboboxSelected>>", lambda _e: self._apply_speak_controls_live(restart_if_active=False))
        self.cb_scope = ttk.Combobox(
            hk_row,
            textvariable=self.var_hotkey_scope,
            values=[x[0] for x in HOTKEY_SCOPES],
            state="readonly",
            width=18,
        )
        self.cb_scope.pack(side="left", padx=(P(6), 0), fill="x", expand=True)
        self.cb_scope.bind("<<ComboboxSelected>>", lambda _e: self._apply_speak_controls_live(restart_if_active=False))
        self.btn_detect_key = ttk.Button(hk_row, text="测键", width=5, command=self._start_key_detect)
        self.btn_detect_key.pack(side="right", padx=(P(6), 0))

        ttk.Label(speak_card, text="我说的语言", style="Card.TLabel").grid(row=4, column=0, sticky="w", padx=(0, P(10)), **rp)
        self.cb_speak_source = ttk.Combobox(
            speak_card,
            textvariable=self.var_speak_source,
            values=[x[0] for x in SPEAK_SOURCE_MODES],
            state="readonly",
        )
        self.cb_speak_source.grid(row=4, column=1, sticky="ew", **rp)
        self.cb_speak_source.bind("<<ComboboxSelected>>", lambda _e: self._apply_speak_controls_live(restart_if_active=True))

        ttk.Label(speak_card, text="译成 / 音色", style="Card.TLabel").grid(row=5, column=0, sticky="w", padx=(0, P(10)), **rp)
        out_row = ttk.Frame(speak_card, style="Card.TFrame")
        out_row.grid(row=5, column=1, sticky="ew", **rp)
        self.cb_speak_tgt = ttk.Combobox(
            out_row,
            textvariable=self.var_speak_tgt,
            values=[x[0] for x in TARGET_LANGUAGES],
            state="readonly",
            width=10,
        )
        self.cb_speak_tgt.pack(side="left")
        self.cb_speak_tgt.bind("<<ComboboxSelected>>", lambda _e: self._apply_speak_controls_live(restart_if_active=True))
        self.cb_voice = ttk.Combobox(
            out_row,
            textvariable=self.var_voice,
            values=[x[0] for x in self._voice_options],
            state="readonly",
            width=18,
        )
        self.cb_voice.pack(side="left", padx=(P(6), 0), fill="x", expand=True)
        self.cb_voice.bind("<<ComboboxSelected>>", lambda _e: self._apply_speak_controls_live(restart_if_active=True))
        ttk.Button(out_row, text="音色工坊", style="Accent.TButton", command=self._open_voice_studio).pack(side="right", padx=(P(6), 0))

        self.lbl_mic_vad = ttk.Label(speak_card, text="麦人声率", style="Card.TLabel")
        self.lbl_mic_vad.grid(row=6, column=0, sticky="w", padx=(0, P(10)), **rp)
        mvad_row = ttk.Frame(speak_card, style="Card.TFrame")
        mvad_row.grid(row=6, column=1, sticky="ew", **rp)
        self.scale_mic_vad = self._make_scale(
            mvad_row, from_=0.20, to=0.85, resolution=0.02, variable=self.var_mic_prob,
            command=lambda _v: self._apply_vad_live(),
        )
        self.scale_mic_vad.pack(side="left", fill="x", expand=True)
        self.pb_mic_cfg = ttk.Progressbar(mvad_row, orient="horizontal", mode="determinate", maximum=100, length=P(90), style="Mic.Horizontal.TProgressbar")
        self.pb_mic_cfg.pack(side="right", padx=(P(10), 0))

        opts_row = ttk.Frame(speak_card, style="Card.TFrame")
        opts_row.grid(row=7, column=0, columnspan=2, sticky="ew", pady=(P(6), 0))
        ttk.Checkbutton(
            opts_row,
            text="播报时暂避麦",
            variable=self.var_duck_mic,
            command=lambda: self._apply_speak_controls_live(restart_if_active=False),
        ).pack(side="left")
        ttk.Checkbutton(
            opts_row,
            text="热键提示音",
            variable=self.var_hotkey_beep,
            command=lambda: self._apply_speak_controls_live(restart_if_active=False),
        ).pack(side="left", padx=(P(14), 0))

        self.lbl_voice_engine = ttk.Label(speak_card, text="", style="Auto.TLabel")
        self.lbl_voice_engine.grid(row=8, column=0, columnspan=2, sticky="w", pady=(P(6), 0))
        self.lbl_speak_route = ttk.Label(speak_card, text="", style="Muted.TLabel")
        self.lbl_speak_route.grid(row=9, column=0, columnspan=2, sticky="w", pady=(P(2), 0))

        # Game glossary & custom terms
        gloss_card = ttk.Labelframe(parent, text="游戏术语与自定义词表", padding=P(12))
        gloss_card.pack(fill="x", pady=(0, gap))
        row_packs = ttk.Frame(gloss_card, style="Card.TFrame")
        row_packs.pack(fill="x")
        ttk.Label(row_packs, text="预配词包", style="Card.TLabel").pack(side="left", padx=(0, P(10)))
        for code, label in GAME_TERM_PACK_META:
            ttk.Checkbutton(
                row_packs,
                text=label,
                variable=self.var_glossary_packs[code],
                command=self._refresh_glossary_count,
            ).pack(side="left", padx=(0, P(14)))
        self.lbl_glossary_count = ttk.Label(row_packs, text="", style="Auto.TLabel")
        self.lbl_glossary_count.pack(side="right")

        row_custom = ttk.Frame(gloss_card, style="Card.TFrame")
        row_custom.pack(fill="x", pady=(P(8), 0))
        ttk.Label(row_custom, text="自定义术语", style="Card.TLabel").pack(side="left", padx=(0, P(8)))
        self.entry_custom_phrases = ttk.Entry(row_custom, textvariable=self.var_custom_phrases)
        self.entry_custom_phrases.pack(side="left", fill="x", expand=True, padx=(0, P(8)))
        self.entry_custom_phrases.bind("<KeyRelease>", lambda _e: self._refresh_glossary_count())
        ttk.Button(row_custom, text="应用词表", command=self._apply_glossary_live).pack(side="right")

        ttk.Label(
            gloss_card,
            text="逗号/顿号分隔地图点位、枪名或队友外号（如 A大, B小, 冥驹, 赏金）；自定义词条优先，点「应用词表」立即生效。",
            style="Muted.TLabel",
        ).pack(anchor="w", pady=(P(5), 0))
        self._refresh_glossary_count()

        # Overlay & voice tests
        ov_card = ttk.Labelframe(parent, text="字幕浮窗与语音测试", padding=P(12))
        ov_card.pack(fill="x", pady=(0, gap))
        row_ov = ttk.Frame(ov_card, style="Card.TFrame")
        row_ov.pack(fill="x")
        ttk.Checkbutton(row_ov, text="显示字幕浮窗", variable=self.var_overlay_on, command=self._apply_overlay_settings).pack(side="left", padx=(0, P(14)))
        ttk.Checkbutton(row_ov, text="鼠标穿透锁定", variable=self.var_overlay_lock, command=self._apply_overlay_settings).pack(side="left", padx=(0, P(14)))
        ttk.Checkbutton(row_ov, text="显示原文", variable=self.var_overlay_orig, command=self._apply_overlay_settings).pack(side="left", padx=(0, P(14)))
        ttk.Label(row_ov, text="字号", style="Card.TLabel").pack(side="left")
        ttk.Spinbox(row_ov, from_=11, to=28, textvariable=self.var_overlay_font, width=4, command=self._apply_overlay_settings).pack(side="left", padx=(P(6), P(12)))
        ttk.Button(row_ov, text="清空字幕", command=lambda: self.overlay.clear()).pack(side="right")

        row_test = ttk.Frame(ov_card, style="Card.TFrame")
        row_test.pack(fill="x", pady=(P(10), 0))
        ttk.Label(row_test, text="测试文本", style="Card.TLabel").pack(side="left", padx=(0, P(8)))
        ttk.Entry(row_test, textvariable=self.var_test_text).pack(side="left", fill="x", expand=True, padx=(0, P(8)))
        self.btn_tts_test = ttk.Button(row_test, text="测回队友（虚拟麦）", command=self._run_tts_test)
        self.btn_tts_test.pack(side="right")
        self.btn_listen_test = ttk.Button(row_test, text="测耳机中文播报", command=self._run_listen_voice_test)
        self.btn_listen_test.pack(side="right", padx=(0, P(8)))

    def _refresh_status_cards(self) -> None:
        """Update the two Home-tab status cards (lamp colour, state text, device summary)."""
        if not hasattr(self, "_listen_status"):
            return
        grey, green, amber = "#475569", "#4ade80", "#fbbf24"

        ls = self._listen_status
        if self._listening:
            ls["lamp"].itemconfigure(ls["dot"], fill=green)
            ls["state"].configure(text="运行中", style="StatusOn.TLabel")
        else:
            ls["lamp"].itemconfigure(ls["dot"], fill=grey)
            ls["state"].configure(text="已停止", style="StatusOff.TLabel")
        out_desc = f"耳机播报 {short_device_name(self.var_listen_out.get())}" if self.var_listen_speak.get() else "仅字幕"
        ls["detail"].configure(text=f"捕获  {short_device_name(self.var_loopback.get())}")
        ls["detail2"].configure(text=f"输出  {out_desc} · 译成 {_label_to_code(TARGET_LANGUAGES, self.var_listen_tgt.get(), 'zh-CN')}")

        ss = self._speak_status
        key = self.cfg.ptt_key
        mode = self.cfg.ptt_mode
        armed = self._speaking_armed or self._speaking_active
        if not armed:
            fill, text, style = grey, "已停止", "StatusOff.TLabel"
        elif mode == "open_mic":
            fill, text, style = green, "自由麦开启", "StatusOn.TLabel"
        elif mode == "toggle":
            if self._speaking_active:
                fill, text, style = green, f"开麦中 · 按 {key} 静音", "StatusOn.TLabel"
            else:
                fill, text, style = amber, f"已静音 · 按 {key} 开麦", "StatusHot.TLabel"
        else:
            if self._speaking_active:
                fill, text, style = green, "说话中", "StatusOn.TLabel"
            else:
                fill, text, style = amber, f"待命 · 按住 {key} 说话", "StatusHot.TLabel"
        ss["lamp"].itemconfigure(ss["dot"], fill=fill)
        ss["state"].configure(text=text, style=style)
        voice_code = _label_to_code(self._voice_options, self.var_voice.get(), self.cfg.gemini_voice_name)
        voice_short = voice_code if not is_custom_voice_id(voice_code) else "定制声线"
        ss["detail"].configure(
            text=f"{short_device_name(self.var_mic.get())}  →  {short_device_name(self.var_output.get())}"
        )
        ss["detail2"].configure(
            text=f"{self._resolve_model_from_cfg()} · 音色 {voice_short} · 热键 {key} · "
            + ("自动识别中/日/英" if self.cfg.speak_source_mode != "zh_only" else "只说中文")
        )

    def _toggle_key_visibility(self) -> None:
        self.entry_key.configure(show="" if self.var_show_key.get() else "*")

    def _start_key_detect(self) -> None:
        if self._detecting_key:
            return
        self._detecting_key = True
        self._key_detect_stop.clear()
        self._hotkey_watcher.set_paused(True)
        self.btn_detect_key.configure(text="按...")
        self._log("[按键检测] 请在 4 秒内按下 T / Y / MOUSE4 / MOUSE5 或任意目标键...")

        def _worker() -> None:
            detected: str | None = None
            try:
                detected = capture_next_pressed_key(timeout_s=4.0, stop_event=self._key_detect_stop)
            except Exception as exc:
                self._ui_queue.put(("log", f"[按键检测错误] {exc}"))
            finally:
                self._ui_queue.put(("key_detected", detected))

        threading.Thread(target=_worker, daemon=True).start()

    def _refresh_devices(self, *, force_reinit: bool = False) -> None:
        self.devices = list_audio_devices(force_reinit=force_reinit)
        lb_names = [d.name for d in self.devices.loopbacks]
        mic_names = [d.name for d in self.devices.mics]
        out_names = [d.name for d in self.devices.outputs]

        self.cb_loopback["values"] = lb_names
        self.cb_listen_out["values"] = out_names
        self.cb_mic["values"] = mic_names
        self.cb_output["values"] = out_names

        if lb_names and (not self.var_loopback.get() or self.var_loopback.get() not in lb_names):
            self.var_loopback.set(choose_default_loopback(lb_names))
        if out_names and (not self.var_listen_out.get() or self.var_listen_out.get() not in out_names):
            self.var_listen_out.set(choose_default_listen_output(self.var_loopback.get(), out_names))
        if mic_names and (not self.var_mic.get() or self.var_mic.get() not in mic_names):
            self.var_mic.set(choose_default_mic(mic_names))
        if out_names and (not self.var_output.get() or self.var_output.get() not in out_names):
            self.var_output.set(choose_default_virtual_cable_input(out_names))

        self._apply_listen_audio_output()
        self._apply_speak_controls_live(restart_if_active=False)
        has_cable = any("cable input" in n.lower() for n in out_names)
        if not has_cable:
            self._log("[提示] 未检测到 VB-CABLE (CABLE Input)。听译可直接用；回队友语音需安装 VB-CABLE。")
        self._log(f"已刷新设备：回环 {len(lb_names)} 个，麦克风 {len(mic_names)} 个，输出 {len(out_names)} 个。")

    def _apply_listen_audio_output(self) -> None:
        speak_on = bool(self.var_listen_speak.get())
        lb_name = self.var_loopback.get()
        out_name = self.var_listen_out.get()
        vol = _safe_float(self.var_listen_vol, self.cfg.listen_volume, 0.1, 2.0)

        # Keep pure-Python cfg fields synchronized so worker threads never read Tk StringVars.
        self.cfg.listen_speak_enabled = speak_on
        if lb_name.strip():
            self.cfg.loopback_device_name = lb_name
        if out_name.strip():
            self.cfg.listen_output_device_name = out_name
        self.cfg.listen_volume = vol

        dev = find_device_by_name(self.devices.outputs, out_name)

        same_endpoint = devices_share_endpoint(lb_name, out_name)
        self.listen_player.configure(
            device=dev,
            gain=vol,
            enabled=speak_on,
            echo_gate=self.listen_play_gate,
        )
        if self._listener is not None:
            self._listener.set_echo_gate(self.listen_play_gate if (speak_on and same_endpoint) else None)

        if not speak_on:
            self.lbl_isolation.configure(text="仅显示字幕", style="Muted.TLabel")
        elif same_endpoint:
            self.lbl_isolation.configure(text="同设备 · 防回声门控已启用", style="Warn.TLabel")
        else:
            self.lbl_isolation.configure(text="双通道物理隔离 ✓", style="Good.TLabel")
        if hasattr(self, "overlay") and not self._shutting_down:
            self._update_status_badge()

    def _on_listen_runtime_option_changed(self) -> None:
        self._apply_listen_audio_output()
        self.cfg.listen_target_lang = _label_to_code(TARGET_LANGUAGES, self.var_listen_tgt.get(), "zh-CN")
        if self._listening:
            self._stop_listen()
            self._start_listen()
            self._update_status_badge()

    def _restart_speak_preserving_state(self) -> None:
        """Restart the speak subsystem without unmuting a muted toggle-mode microphone."""
        if not (self._speaking_armed or self._speaking_active):
            return
        was_active = self._speaking_active
        self._stop_speak()
        if self.cfg.ptt_mode == "toggle" and not was_active:
            self._collect_config()
            mic = find_device_by_name(self.devices.mics, self.var_mic.get())
            out = find_device_by_name(self.devices.outputs, self.var_output.get())
            if mic is None or out is None:
                self._log("[错误] 请先选择真实麦克风与送入虚拟线通道（推荐 CABLE Input）。")
                self._hotkey_watcher.sync_active(False)
                return
            if "cable" in mic.name.lower():
                self._log("[错误] 真实麦克风误选了 CABLE Output，为防回声死循环已拦截，请改选真实耳机麦克风。")
                self._hotkey_watcher.sync_active(False)
                return
            if self._ensure_speak_session():
                self._speaking_armed = True
                self._speaking_active = False
                self._hotkey_watcher.sync_active(False)
            else:
                self._hotkey_watcher.sync_active(False)
        else:
            self._start_speak()

    def _apply_speak_controls_live(self, *, restart_if_active: bool) -> None:
        mode = _label_to_code(SPEAK_MODES, self.var_speak_mode.get(), "toggle")
        scope = _label_to_code(HOTKEY_SCOPES, self.var_hotkey_scope.get(), "speak_only")
        key = self.var_ptt_key.get().strip() or "T"
        self.cfg.ptt_mode = mode
        self.cfg.hotkey_scope = scope
        self.cfg.ptt_key = key
        self.cfg.hotkey_beep = bool(self.var_hotkey_beep.get())
        self.cfg.mic_device_name = self.var_mic.get() or self.cfg.mic_device_name
        self.cfg.tts_output_device_name = self.var_output.get() or self.cfg.tts_output_device_name
        self.cfg.speak_duck_during_listen = bool(self.var_duck_mic.get())
        self.cfg.speak_source_mode = _label_to_code(SPEAK_SOURCE_MODES, self.var_speak_source.get(), "auto_zh_ja_en")
        self.cfg.speak_target_lang = _label_to_code(TARGET_LANGUAGES, self.var_speak_tgt.get(), "en")
        self.cfg.gemini_voice_name = _label_to_code(self._voice_options, self.var_voice.get(), "Achernar")

        use_38 = should_use_expressive_tts(self.cfg.gemini_voice_name, self.cfg.speak_voice_engine)
        if use_38:
            eng_txt = f"发声引擎：{resolve_tts_model(self.cfg.speak_voice_engine)} (高自然度定制声)"
        else:
            eng_txt = f"发声引擎：Gemini Live 亚秒直连 ({self.cfg.gemini_voice_name})"
        if hasattr(self, "lbl_voice_engine"):
            self.lbl_voice_engine.configure(text=eng_txt)

        route_kind, route_hint = validate_speak_routing(self.var_mic.get(), self.var_output.get())
        route_style = (
            "Good.TLabel"
            if route_kind == "good"
            else ("Error.TLabel" if route_kind == "error" else "Warn.TLabel")
        )
        self.lbl_speak_route.configure(text=route_hint, style=route_style)

        out_dev = find_device_by_name(self.devices.outputs, self.cfg.tts_output_device_name)
        self.speak_player.configure(device=out_dev, gain=1.0, enabled=True, echo_gate=None)
        self._hotkey_watcher.update(key, mode)

        if self._mic_listener is not None:
            self._mic_listener.set_echo_gate(
                self.listen_play_gate if self.cfg.speak_duck_during_listen else None
            )

        if restart_if_active and (self._speaking_armed or self._speaking_active):
            self._restart_speak_preserving_state()
        if hasattr(self, "overlay") and not self._shutting_down:
            self._update_status_badge()

    def _collect_config(self) -> AppConfig:
        model_id = LOCKED_LIVE_MODEL
        self.cfg.backend = "gemini_live_1"
        self.cfg.gemini_api_key = self.var_gemini_key.get().strip()
        self.cfg.gemini_voice_name = _label_to_code(self._voice_options, self.var_voice.get(), "Achernar")
        if is_custom_voice_id(self.cfg.gemini_voice_name) or self.cfg.gemini_voice_name not in {c for _, c in GEMINI_LIVE_VOICES}:
            self.cfg.gemini_voice_label = self.var_voice.get()
        else:
            self.cfg.gemini_voice_label = ""
        self.cfg.preset_name = "通用 (Generic)"
        self.cfg.glossary_packs = [
            code for code, _label in GAME_TERM_PACK_META if self.var_glossary_packs[code].get()
        ]
        self.cfg.custom_phrases = parse_custom_phrases(self.var_custom_phrases.get())
        self.cfg.listen_target_lang = _label_to_code(TARGET_LANGUAGES, self.var_listen_tgt.get(), "zh-CN")
        if self.var_loopback.get().strip():
            self.cfg.loopback_device_name = self.var_loopback.get()
        self.cfg.listen_speak_enabled = bool(self.var_listen_speak.get())
        if self.var_listen_out.get().strip():
            self.cfg.listen_output_device_name = self.var_listen_out.get()
        self.cfg.listen_volume = _safe_float(self.var_listen_vol, self.cfg.listen_volume, 0.1, 2.0)
        self.cfg.neural_vad_enabled = bool(self.var_neural_vad.get())
        self.cfg.listen_speech_prob = _safe_float(self.var_listen_prob, self.cfg.listen_speech_prob, 0.10, 0.95)
        self.cfg.vad_threshold = _safe_float(self.var_vad, self.cfg.vad_threshold, 0.001, 0.5)
        self.cfg.silence_ms = _safe_int(self.var_silence_ms, self.cfg.silence_ms, 250, 2000)
        if self.var_mic.get().strip():
            self.cfg.mic_device_name = self.var_mic.get()
        if self.var_output.get().strip():
            self.cfg.tts_output_device_name = self.var_output.get()
        self.cfg.ptt_mode = _label_to_code(SPEAK_MODES, self.var_speak_mode.get(), "toggle")
        self.cfg.hotkey_scope = _label_to_code(HOTKEY_SCOPES, self.var_hotkey_scope.get(), "speak_only")
        self.cfg.ptt_key = self.var_ptt_key.get().strip() or "T"
        self.cfg.hotkey_beep = bool(self.var_hotkey_beep.get())
        self.cfg.mic_speech_prob = _safe_float(self.var_mic_prob, self.cfg.mic_speech_prob, 0.10, 0.95)
        self.cfg.mic_vad_threshold = _safe_float(self.var_mic_vad, self.cfg.mic_vad_threshold, 0.001, 0.5)
        self.cfg.mic_silence_ms = _safe_int(self.var_silence_ms, self.cfg.mic_silence_ms, 250, 2000)
        self.cfg.speak_duck_during_listen = bool(self.var_duck_mic.get())
        self.cfg.speak_source_mode = _label_to_code(SPEAK_SOURCE_MODES, self.var_speak_source.get(), "auto_zh_ja_en")
        self.cfg.speak_target_lang = _label_to_code(TARGET_LANGUAGES, self.var_speak_tgt.get(), "en")
        self.cfg.overlay_enabled = bool(self.var_overlay_on.get())
        self.cfg.overlay_click_through = bool(self.var_overlay_lock.get())
        self.cfg.overlay_show_original = bool(self.var_overlay_orig.get())
        self.cfg.overlay_font_size = _safe_int(self.var_overlay_font, self.cfg.overlay_font_size, 11, 32)

        self.gemini_client.set_api_key(self.cfg.effective_gemini_api_key())
        self.gemini_client.set_model(model_id)
        self.voices_client.set_api_key(self.cfg.effective_gemini_api_key())
        self._hotkey_watcher.update(self.cfg.ptt_key, self.cfg.ptt_mode)
        self._apply_vad_live()
        self._apply_listen_audio_output()
        return self.cfg

    def _save_from_ui(self) -> None:
        cfg = self._collect_config()
        path = save_config(cfg)
        self._refresh_glossary_count()
        self._log(f"配置已保存到 {path.name}。")

    def _refresh_glossary_count(self) -> None:
        if not hasattr(self, "lbl_glossary_count"):
            return
        packs = [code for code, _label in GAME_TERM_PACK_META if self.var_glossary_packs[code].get()]
        custom = parse_custom_phrases(self.var_custom_phrases.get())
        preview = AppConfig(glossary_packs=packs, custom_phrases=custom)
        total = len(preview.effective_phrases())
        if total > MAX_GLOSSARY_PHRASES:
            text = (
                f"已选 {total} 项（仅前 {MAX_GLOSSARY_PHRASES} 项注入 Live；"
                f"通用 + {len(packs)} 词包 + {len(custom)} 自定义）"
            )
        else:
            text = (
                f"已生效 {total}/{MAX_GLOSSARY_PHRASES} 项"
                f"（通用 + {len(packs)} 词包 + {len(custom)} 自定义）"
            )
        self.lbl_glossary_count.configure(text=text)

    def _apply_glossary_live(self) -> None:
        cfg = self._collect_config()
        save_config(cfg)
        self._refresh_glossary_count()
        total = len(cfg.effective_phrases())
        restarted = False
        if self._listening:
            self._stop_listen()
            self._start_listen()
            restarted = True
        if self._speaking_armed or self._speaking_active:
            self._restart_speak_preserving_state()
            restarted = True
        if restarted:
            self._update_status_badge()
            self._log(f"[词表] 已应用 {total} 项术语并热重启当前会话。")
        else:
            self._log(f"[词表] 已保存 {total} 项术语（下次开启同传自动生效）。")

    def _sync_vad_scales(self) -> None:
        neural_on = bool(self.var_neural_vad.get() and self._neural_vad_ready)
        if neural_on:
            self.lbl_listen_vad.configure(text="人声概率")
            self.scale_listen_vad.configure(
                from_=0.20, to=0.85, resolution=0.02, variable=self.var_listen_prob
            )
            self.lbl_mic_vad.configure(text="麦人声率")
            self.scale_mic_vad.configure(
                from_=0.20, to=0.85, resolution=0.02, variable=self.var_mic_prob
            )
        else:
            self.lbl_listen_vad.configure(text="音量阈值")
            self.scale_listen_vad.configure(
                from_=0.005, to=0.08, resolution=0.002, variable=self.var_vad
            )
            self.lbl_mic_vad.configure(text="麦音量")
            self.scale_mic_vad.configure(
                from_=0.005, to=0.08, resolution=0.002, variable=self.var_mic_vad
            )
        self._apply_vad_live()

    def _on_neural_vad_toggled(self) -> None:
        self._sync_vad_scales()
        neural_on = bool(self.var_neural_vad.get() and self._neural_vad_ready)
        self._log(
            "[人声过滤] 已开启双路 Silero AI 人声检测（实时条显示人声概率 0~100%，自动滤除枪声/脚步/键盘）。"
            if neural_on
            else "[人声过滤] 已切换为传统音量阈值模式（RMS）。"
        )

    def _apply_vad_live(self) -> None:
        neural_on = bool(self.var_neural_vad.get() and self._neural_vad_ready)
        silence_ms = _safe_int(self.var_silence_ms, self.cfg.silence_ms, 250, 2000)
        vad_thresh = _safe_float(self.var_vad, self.cfg.vad_threshold, 0.001, 0.5)
        listen_prob = _safe_float(self.var_listen_prob, self.cfg.listen_speech_prob, 0.10, 0.95)
        mic_vad_thresh = _safe_float(self.var_mic_vad, self.cfg.mic_vad_threshold, 0.001, 0.5)
        mic_prob = _safe_float(self.var_mic_prob, self.cfg.mic_speech_prob, 0.10, 0.95)
        self._listen_segmenter.update_params(
            threshold=vad_thresh,
            silence_ms=silence_ms,
            max_utterance_s=self.cfg.max_utterance_s,
            use_neural_vad=neural_on,
            speech_prob_threshold=listen_prob,
        )
        self._mic_segmenter.update_params(
            threshold=mic_vad_thresh,
            silence_ms=silence_ms,
            max_utterance_s=self.cfg.max_utterance_s,
            use_neural_vad=neural_on,
            speech_prob_threshold=mic_prob,
        )

    def _apply_overlay_settings(self) -> None:
        self.cfg.overlay_enabled = bool(self.var_overlay_on.get())
        self.cfg.overlay_click_through = bool(self.var_overlay_lock.get())
        self.cfg.overlay_show_original = bool(self.var_overlay_orig.get())
        self.cfg.overlay_font_size = _safe_int(self.var_overlay_font, self.cfg.overlay_font_size, 11, 32)
        self.overlay.configure_style(
            opacity=self.cfg.overlay_opacity,
            font_size=self.cfg.overlay_font_size,
            max_lines=self.cfg.overlay_max_lines,
            show_original=self.cfg.overlay_show_original,
            auto_clear_s=self.cfg.overlay_auto_clear_s,
        )
        self.overlay.set_click_through(self.cfg.overlay_click_through)
        self.overlay.set_visible(self.cfg.overlay_enabled)

    def _on_overlay_moved(self, x: int, y: int) -> None:
        self.cfg.overlay_x = x
        self.cfg.overlay_y = y

    def _ensure_api_key(self, *, silent: bool = False) -> bool:
        self._collect_config()
        if not self.cfg.effective_gemini_api_key():
            if not silent:
                messagebox.showwarning("缺少 Gemini API Key", "请先填写允许调用 Gemini API 的密钥（或设置环境变量 GEMINI_API_KEY）。")
            else:
                self._log("[提示] 尚未填写 Gemini API Key，热键无法启动。")
            return False
        return True

    def _ensure_voice_option(self, voice_id: str, display_label: str = "") -> str:
        vid = (voice_id or "").strip()
        if not vid:
            return self._voice_options[0][0]
        for lbl, code in self._voice_options:
            if code == vid:
                return lbl
        if display_label and display_label.strip():
            lbl = display_label.strip()
        elif is_custom_voice_id(vid):
            lbl = f"✨ 定制声线 ({vid[:14]}...)"
        else:
            lbl = f"🎙️ {vid} (扩展库)"
        self._voice_options.insert(0, (lbl, vid))
        if hasattr(self, "cb_voice"):
            self.cb_voice["values"] = [x[0] for x in self._voice_options]
        return lbl

    def _open_voice_studio(self) -> None:
        if not self._ensure_api_key():
            return
        if self._voice_studio is not None and self._voice_studio.winfo_exists():
            self._voice_studio.lift()
            self._voice_studio.focus_force()
            return
        self._voice_studio = VoiceStudioDialog(
            self.root,
            voices_client=self.voices_client,
            current_voice_id=self.cfg.gemini_voice_name,
            current_style=self.cfg.speak_voice_style,
            current_engine=self.cfg.speak_voice_engine,
            on_play_preview=self._play_headset_preview_pcm,
            on_apply_voice=self._on_voice_studio_apply,
            on_voice_deleted=self._on_voice_studio_deleted,
        )

    def _play_headset_preview_pcm(self, pcm: bytes, sample_rate: int) -> None:
        if not pcm or self._shutting_down:
            return
        # Read only pure-Python cfg attributes (this callback runs on a background worker thread).
        dev = find_device_by_name(self.devices.outputs, self.cfg.listen_output_device_name)
        if dev is None and self.devices.outputs:
            dev = self.devices.outputs[0]
        if dev is None:
            self._ui_queue.put(("log", "[试听播报] 未找到可用耳机输出设备。"))
            return
        self.listen_play_gate.acquire()
        try:
            self.outgoing_player.play(pcm, sample_rate, dev, gain=self.cfg.listen_volume)
        except Exception as exc:
            self._ui_queue.put(("log", f"[试听播报错误] {exc}"))
        finally:
            self.listen_play_gate.release()

    def _on_voice_studio_apply(self, voice_id: str, display_name: str, engine: str, style: str) -> None:
        prefix = "✨ " if is_custom_voice_id(voice_id) else "🎙️ "
        tag = " [定制]" if is_custom_voice_id(voice_id) else " [扩展]"
        pretty = f"{prefix}{display_name}{tag}" if not display_name.startswith(prefix) else display_name
        lbl = self._ensure_voice_option(voice_id, pretty)
        self.cfg.gemini_voice_name = voice_id
        self.cfg.gemini_voice_label = lbl
        self.cfg.speak_voice_engine = engine
        if style:
            self.cfg.speak_voice_style = style
        self.var_voice.set(lbl)
        self._apply_speak_controls_live(restart_if_active=True)
        save_config(self._collect_config())
        self._log(f"[音色工坊] 已切换并保存回队友音色：{lbl} (引擎={engine})")

    def _on_voice_studio_deleted(self, deleted_voice_id: str) -> None:
        vid = (deleted_voice_id or "").strip()
        if not vid:
            return
        builtin_codes = {code for _lbl, code in GEMINI_LIVE_VOICES}
        if vid not in builtin_codes:
            self._voice_options = [(lbl, code) for lbl, code in self._voice_options if code != vid]
            if hasattr(self, "cb_voice"):
                self.cb_voice["values"] = [x[0] for x in self._voice_options]
        if self.cfg.gemini_voice_name == vid:
            self.cfg.gemini_voice_name = "Achernar"
            self.cfg.gemini_voice_label = ""
            self.var_voice.set(_code_to_label(self._voice_options, "Achernar"))
            self._apply_speak_controls_live(restart_if_active=True)
            save_config(self._collect_config())
            self._log("[音色工坊] 当前在用定制声线已删除，已自动回退默认音色 Achernar。")

    def _drain_speak_tts_queue(self, *, keep_sentinel: bool = True) -> None:
        saw_sentinel = False
        while True:
            try:
                item = self._speak_tts_queue.get_nowait()
                if item is None:
                    saw_sentinel = True
            except queue.Empty:
                break
        if keep_sentinel and saw_sentinel:
            self._speak_tts_queue.put(None)

    def _speak_tts_worker_loop(self) -> None:
        while True:
            item = self._speak_tts_queue.get()
            if item is None:
                return
            if self._shutting_down:
                continue
            try:
                text, voice_id, model, style = item
                self.voices_client.stream_tts_pcm24k(
                    text,
                    voice_id,
                    model=model,
                    style=style,
                    on_chunk=self.speak_player.enqueue_chunk,
                    on_done=self.speak_player.end_turn,
                )
            except GcpApiError as exc:
                self._ui_queue.put(("log", f"[3.8 TTS 合成错误] {exc}"))
            except Exception as exc:
                self._ui_queue.put(("log", f"[3.8 TTS 异常] {exc}"))

    def _feed_listen_audio(self, pcm: bytes) -> None:
        sess = self._live_listen_session
        if sess is not None:
            sess.feed_audio(pcm)

    def _end_listen_utterance(self) -> None:
        sess = self._live_listen_session
        if sess is not None:
            sess.end_utterance()

    def _feed_speak_audio(self, pcm: bytes) -> None:
        sess = self._live_speak_session
        if sess is not None:
            sess.feed_audio(pcm)

    def _end_speak_utterance(self) -> None:
        sess = self._live_speak_session
        if sess is not None:
            sess.end_utterance()

    def _on_live_session_status(self, channel: str, status: str) -> None:
        if self._shutting_down:
            return
        tag = "听译长连接" if channel == "incoming" else "说译长连接"
        self._ui_queue.put(("log", f"[{tag}] {status}"))
        if any(k in status for k in ("已就绪", "已连接", "已建立", "已恢复")):
            self._ui_queue.put(("refresh_badge", None))
        elif any(k in status for k in ("正在连接", "重连", "断开", "轮换")):
            prefix = "听译" if channel == "incoming" else "说译"
            self._ui_queue.put(("overlay_status", (f"GameLingo · {prefix}{status[:32]}", "#fbbf24")))

    def _on_live_session_error(self, channel: str, err: str) -> None:
        if self._shutting_down:
            return
        prefix = "听译" if channel == "incoming" else "说译"
        self._ui_queue.put(("log", f"[{prefix}错误] {err}"))
        self._ui_queue.put(("overlay_status", (f"GameLingo · {prefix}告警：{str(err)[:30]}", "#fbbf24")))

    def _ensure_speak_session(self) -> bool:
        """Ensure outgoing persistent WebSocket and speak_player are up."""
        out = find_device_by_name(self.devices.outputs, self.var_output.get())
        if out is None:
            return False
        self.speak_player.configure(device=out, gain=1.0, enabled=True, echo_gate=None)
        if self._live_speak_session is None:
            model_id = self._resolve_model_from_cfg()
            use_38 = should_use_expressive_tts(self.cfg.gemini_voice_name, self.cfg.speak_voice_engine)
            self._live_speak_session = PersistentLiveSession(
                api_key=self.cfg.effective_gemini_api_key(),
                model=model_id,
                target_lang=self.cfg.speak_target_lang,
                voice_name=self.cfg.gemini_voice_name,
                phrases=self.cfg.effective_phrases(),
                direction="outgoing",
                suppress_audio=use_38,
                source_mode=self.cfg.speak_source_mode,
                on_audio_chunk=self.speak_player.enqueue_chunk,
                on_audio_turn_end=self.speak_player.end_turn,
                on_interrupted=None if use_38 else self.speak_player.flush,
                on_turn_complete=self._on_live_speak_turn_complete,
                on_status=lambda s: self._on_live_session_status("outgoing", s),
                on_error=lambda e: self._on_live_session_error("outgoing", e),
                on_fatal_error=lambda err: self._ui_queue.put(("live_fatal_error", ("outgoing", err))),
            )
            self._live_speak_session.start()
        return True

    def _start_open_mic_stream(self) -> bool:
        mic = find_device_by_name(self.devices.mics, self.var_mic.get())
        if mic is None or not self._ensure_speak_session():
            return False
        if self._mic_listener is None:
            self._mic_segmenter.reset()
            self._mic_listener = StreamingMicListener(
                device=mic,
                segmenter=self._mic_segmenter,
                on_chunk=self._feed_speak_audio,
                on_end=self._end_speak_utterance,
                on_level=lambda lvl: self._ui_queue.put(("mic_level", lvl)),
                on_error=lambda msg: self._ui_queue.put(("log", f"[自由麦错误] {msg}")),
                on_fatal_stop=lambda msg: self._ui_queue.put(("speak_fatal_stop", msg)),
                echo_gate=self.listen_play_gate if self.cfg.speak_duck_during_listen else None,
            )
            self._mic_listener.start()
        self._speaking_armed = True
        self._speaking_active = True
        return True

    def _stop_open_mic_stream(self, *, keep_session: bool = False) -> None:
        if self._mic_listener:
            self._mic_listener.stop()
            self._mic_listener = None
        if not keep_session and self._live_speak_session:
            self._live_speak_session.stop()
            self._live_speak_session = None
            self._speaking_armed = False
        self._speaking_active = False

    def _toggle_master(self) -> None:
        if self._listening or self._speaking_armed or self._speaking_active:
            if self._listening:
                self._stop_listen()
            if self._speaking_armed or self._speaking_active:
                self._stop_speak()
            self._hotkey_watcher.sync_active(False)
            self._update_status_badge()
            return

        if not self._ensure_api_key():
            return
        self._start_listen()
        mic = find_device_by_name(self.devices.mics, self.var_mic.get())
        out = find_device_by_name(self.devices.outputs, self.var_output.get())
        if mic is not None and out is not None:
            self._start_speak()
        else:
            self._log("[提示] 麦克风或虚拟麦未完整选择，已先启动听译模式。")
        self._update_status_badge()

    def _toggle_listen(self) -> None:
        if self._listening:
            self._stop_listen()
        else:
            if not self._ensure_api_key():
                return
            self._start_listen()
        self._update_status_badge()

    def _start_listen(self) -> bool:
        if self._listening:
            return True
        dev = find_device_by_name(self.devices.loopbacks, self.var_loopback.get())
        if dev is None:
            self._log("[错误] 找不到回环设备，请先点击“刷新音频设备”。")
            return False
        self._collect_config()
        self.listen_play_gate.reset()
        self._listen_segmenter.reset()

        model_id = self._resolve_model_from_cfg()
        self._live_listen_session = PersistentLiveSession(
            api_key=self.cfg.effective_gemini_api_key(),
            model=model_id,
            target_lang=self.cfg.listen_target_lang,
            voice_name=self.cfg.gemini_voice_name,
            phrases=self.cfg.effective_phrases(),
            direction="incoming",
            on_audio_chunk=self.listen_player.enqueue_chunk,
            on_audio_turn_end=self.listen_player.end_turn,
            on_interrupted=self.listen_player.flush,
            on_turn_complete=self._on_live_listen_turn_complete,
            on_partial=self._on_live_listen_partial,
            on_status=lambda s: self._on_live_session_status("incoming", s),
            on_error=lambda e: self._on_live_session_error("incoming", e),
            on_fatal_error=lambda err: self._ui_queue.put(("live_fatal_error", ("incoming", err))),
        )
        self._live_listen_session.start()

        same_ep = devices_share_endpoint(self.var_loopback.get(), self.var_listen_out.get())
        gate_for_use = self.listen_play_gate if (self.var_listen_speak.get() and same_ep) else None
        self._listener = StreamingLoopbackListener(
            device=dev,
            segmenter=self._listen_segmenter,
            on_chunk=self._feed_listen_audio,
            on_end=self._end_listen_utterance,
            on_level=lambda lvl: self._ui_queue.put(("listen_level", lvl)),
            on_error=lambda msg: self._ui_queue.put(("log", f"[错误] {msg}")),
            on_fatal_stop=lambda msg: self._ui_queue.put(("listen_fatal_stop", msg)),
            echo_gate=gate_for_use,
        )
        self._listener.start()
        self._listening = True
        mode_desc = f"语音({self.var_listen_out.get()})+字幕" if self.var_listen_speak.get() else "仅字幕"
        self._log(f"已启动听译长连接：{dev.name} -> {self.cfg.listen_target_lang} [{mode_desc}]")
        return True

    def _stop_listen(self) -> None:
        if self._listener:
            self._listener.stop()
            self._listener = None
        if self._live_listen_session:
            self._live_listen_session.stop()
            self._live_listen_session = None
        self.listen_player.flush()
        self.listen_play_gate.reset()
        self._listening = False
        if not self._shutting_down:
            if hasattr(self, "overlay"):
                self.overlay.set_live_entry("in", "", "")
            self._last_listen_pct = 0
            try:
                self.pb_listen["value"] = 0
                self.pb_listen_cfg["value"] = 0
            except tk.TclError:
                pass
            self._log("已停止听译长连接。")

    def _toggle_speak(self) -> None:
        if self._speaking_armed or self._speaking_active:
            self._stop_speak()
            self._hotkey_watcher.sync_active(False)
        else:
            if not self._ensure_api_key():
                return
            self._start_speak()
        self._update_status_badge()

    def _start_speak(self) -> bool:
        self._collect_config()
        mic = find_device_by_name(self.devices.mics, self.var_mic.get())
        out = find_device_by_name(self.devices.outputs, self.var_output.get())
        if mic is None or out is None:
            self._log("[错误] 请先选择真实麦克风与送入虚拟线通道（推荐 CABLE Input）。")
            self._hotkey_watcher.sync_active(False)
            return False
        if "cable" in mic.name.lower():
            self._log("[错误] 真实麦克风误选了 CABLE Output，为防回声死循环已拦截，请改选真实耳机麦克风。")
            self._hotkey_watcher.sync_active(False)
            return False

        if self.cfg.ptt_mode == "open_mic":
            if not self._start_open_mic_stream():
                self._hotkey_watcher.sync_active(False)
                return False
            self._hotkey_watcher.sync_active(True)
            self._log(f"已启动自由麦常开：{mic.name} -> {out.name}")
            return True
        if self.cfg.ptt_mode == "toggle":
            if not self._start_open_mic_stream():
                self._hotkey_watcher.sync_active(False)
                return False
            self._hotkey_watcher.sync_active(True)
            self._log(f"已开启语音（按键切换模式）：按 [{self.cfg.ptt_key}] 随时切换开/关。")
            return True

        # Hold mode: pre-warm persistent WebSocket so holding hotkey has sub-second latency
        if not self._ensure_speak_session():
            self._hotkey_watcher.sync_active(False)
            return False
        self._speaking_armed = True
        self._speaking_active = False
        self._hotkey_watcher.sync_active(False)
        self._log(f"已就绪（长按开关模式）：按住 [{self.cfg.ptt_key}] 说话，松开自动发送英文到 {out.name}。")
        return True

    def _stop_speak(self) -> None:
        if self._ptt_streamer.is_recording:
            self._ptt_streamer.stop()
        self._stop_open_mic_stream(keep_session=False)
        self._speaking_armed = False
        self._speaking_active = False
        self._drain_speak_tts_queue()
        self.speak_player.flush()
        if not self._shutting_down:
            self._last_mic_pct = 0
            try:
                self.pb_mic["value"] = 0
                self.pb_mic_cfg["value"] = 0
            except tk.TclError:
                pass
            self._log("已关闭回队友说译。")

    def _handle_hotkey_activate(self) -> None:
        if self._shutting_down:
            return
        if not self._ensure_api_key(silent=True):
            self._hotkey_watcher.sync_active(False)
            self._update_status_badge()
            return

        mode = self.cfg.ptt_mode
        scope = self.cfg.hotkey_scope
        key = self.cfg.ptt_key

        if self.cfg.hotkey_beep:
            _play_beep_async(880 if mode == "toggle" else 760, 60 if mode == "toggle" else 38)

        if mode == "toggle":
            if scope == "all_voice":
                self._start_listen()
            mic_chk = find_device_by_name(self.devices.mics, self.var_mic.get())
            if mic_chk is not None and "cable" in mic_chk.name.lower():
                self._log("[错误] 真实麦克风误选了 CABLE Output，已阻止开启以防死循环。")
                self._hotkey_watcher.sync_active(False)
                self._update_status_badge()
                return
            ok = self._start_open_mic_stream()
            if not ok:
                self._hotkey_watcher.sync_active(False)
                self._update_status_badge()
                return
            self._log(f"[热键 {key}] 切换开启 -> {'全部语音(听译+回队友)' if scope == 'all_voice' else '回队友自由麦已开'}")
            self._update_status_badge()
        elif mode == "hold":
            if scope == "all_voice" and not self._listening:
                self._start_listen()
            mic = find_device_by_name(self.devices.mics, self.var_mic.get())
            if mic is not None and "cable" in mic.name.lower():
                self._log("[错误] 真实麦克风误选了 CABLE Output，已阻止开启以防死循环。")
                self._hotkey_watcher.sync_active(False)
                self._update_status_badge()
                return
            if mic is None or not self._ensure_speak_session():
                self._hotkey_watcher.sync_active(False)
                self._update_status_badge()
                return
            self._speaking_armed = True
            self._speaking_active = True
            self._ptt_streamer.start(mic)
            self._log(f"[热键 {key}] 长按开启 -> 正在实时传输语音...")
            self.overlay.set_status(f"GameLingo · [{key}] 长按说话中...", "#fbbf24")
            self._update_status_badge()

    def _handle_hotkey_deactivate(self) -> None:
        if self._shutting_down:
            return
        mode = self.cfg.ptt_mode
        scope = self.cfg.hotkey_scope
        key = self.cfg.ptt_key

        if self.cfg.hotkey_beep:
            _play_beep_async(440, 60 if mode == "toggle" else 38)

        if mode == "toggle":
            self._stop_open_mic_stream(keep_session=True)
            if scope == "all_voice" and self._listening:
                self._stop_listen()
            self._log(f"[热键 {key}] 切换关闭 -> {'全部语音已暂停' if scope == 'all_voice' else '回队友麦已静音'}")
            self._update_status_badge()
        elif mode == "hold":
            if self._ptt_streamer.is_recording:
                self._ptt_streamer.stop()
            self._speaking_active = False
            if scope == "all_voice" and self._listening:
                self._stop_listen()
            self._log(f"[热键 {key}] 松开关闭 -> 已发送翻译")
            self._update_status_badge()

    def _on_ptt_pcm_chunk(self, pcm16k: bytes) -> None:
        sess = self._live_speak_session
        if sess is not None:
            sess.feed_audio(pcm16k)

    def _on_ptt_stream_finished(self, total_bytes: int) -> None:
        sess = self._live_speak_session
        if sess is not None and total_bytes >= 3200:
            sess.end_utterance()
        if not self._shutting_down:
            self._ui_queue.put(("ptt_auto_stopped", total_bytes))

    def _update_status_badge(self) -> None:
        any_on = self._listening or self._speaking_armed or self._speaking_active
        if any_on:
            self.btn_master.configure(text="■ 停止游戏同传", style="HeroStop.TButton")
        else:
            self.btn_master.configure(text="▶ 一键开启游戏同传", style="Primary.TButton")

        self.btn_listen.configure(
            text="■ 停听译" if self._listening else "仅听译",
            style="Danger.TButton" if self._listening else "Accent.TButton",
        )
        if self.cfg.ptt_mode == "open_mic":
            speak_label = "自由麦"
        elif self.cfg.ptt_mode == "toggle":
            speak_label = f"切换[{self.cfg.ptt_key}]:{'开' if self._speaking_active else '关'}"
        else:
            speak_label = f"长按[{self.cfg.ptt_key}]:{'说' if self._speaking_active else '待命'}"

        self.btn_speak.configure(
            text=f"■ 停说译" if (self._speaking_armed or self._speaking_active) else "仅说译",
            style="Danger.TButton" if (self._speaking_armed or self._speaking_active) else "Accent.TButton",
        )

        parts = []
        if self._listening:
            parts.append("听译(语音+字幕)" if self.var_listen_speak.get() else "听译(字幕)")
        if self._speaking_armed or self._speaking_active:
            parts.append(speak_label)
        text = " | ".join(parts) if parts else f"待机中 (按 {self.cfg.ptt_key} 可随时触发)"
        color = "#fbbf24" if (self.cfg.ptt_mode == "hold" and self._speaking_active) else ("#4ade80" if parts else "#94a3b8")
        self.lbl_state.configure(text=text)
        self.overlay.set_status(f"GameLingo · {text}", color)
        self._refresh_status_cards()

    def _on_live_listen_partial(self, orig: str, trans: str) -> None:
        if self._shutting_down:
            return
        self._ui_queue.put(("subtitle_live", ("in", orig, trans, "")))

    def _on_live_listen_turn_complete(self, orig: str, trans: str, detected_lang: str) -> None:
        if self._shutting_down or not trans:
            return
        code = (detected_lang or "").split("-", 1)[0].lower()
        short_tag = LANG_SHORT_LABELS.get(code, code.upper()[:2] if code else "AUTO")
        log_lang = detected_lang or "auto"
        self._ui_queue.put(("subtitle", ("in", orig, trans, short_tag)))
        if orig:
            self._ui_queue.put(("log", f"[听·{log_lang}] {orig}  =>  {trans}"))
        else:
            self._ui_queue.put(("log", f"[听·{log_lang}] {trans}"))

    def _speak_log_tag(self, orig: str) -> str:
        """Outgoing log tag, e.g. '说·ZH→EN' when translated or '说·JA 原样' when relayed."""
        lang = guess_lang_from_text(orig)
        if not lang:
            return "说"
        tgt = (self.cfg.speak_target_lang or "en").split("-", 1)[0].upper()
        relay = self.cfg.speak_source_mode != "zh_only" and lang != "zh"
        if relay or lang.upper() == tgt:
            return f"说·{lang.upper()} 原样"
        return f"说·{lang.upper()}→{tgt}"

    def _on_live_speak_turn_complete(self, orig: str, trans: str, _detected_lang: str) -> None:
        if self._shutting_down or (not trans and not orig):
            return
        self._ui_queue.put(("subtitle", ("out", orig, trans or "(语音已发送)", "")))
        self._ui_queue.put(("log", f"[{self._speak_log_tag(orig)}] {orig or '(语音)'}  =>  {trans or '(语音已输出)'}"))
        if trans and should_use_expressive_tts(self.cfg.gemini_voice_name, self.cfg.speak_voice_engine):
            self._speak_tts_queue.put(
                (
                    trans,
                    self.cfg.gemini_voice_name,
                    resolve_tts_model(self.cfg.speak_voice_engine),
                    self.cfg.speak_voice_style,
                )
            )

    def _run_listen_voice_test(self) -> None:
        if self._testing_listen_voice:
            return
        if not self._ensure_api_key():
            return
        self._testing_listen_voice = True
        if hasattr(self, "btn_listen_test"):
            self.btn_listen_test.configure(state="disabled")
        target_lang = self.cfg.listen_target_lang
        voice_name = self.cfg.gemini_voice_name
        phrases = self.cfg.effective_phrases()
        out_name = self.cfg.listen_output_device_name
        volume = self.cfg.listen_volume
        self._log(f"正在测试耳机中文播报 -> {out_name or self.var_listen_out.get()} ...")
        threading.Thread(
            target=self._listen_voice_test_worker,
            args=(target_lang, voice_name, phrases, out_name, volume),
            daemon=True,
        ).start()

    def _listen_voice_test_worker(
        self,
        target_lang: str,
        voice_name: str,
        phrases: list[str],
        out_name: str,
        volume: float,
    ) -> None:
        try:
            res = self.gemini_client.translate_text_to_audio(
                "Enemy flanking on the right, watch behind you!",
                target_lang=target_lang,
                voice_name=voice_name,
                phrases=phrases,
                direction="incoming",
            )
            self._ui_queue.put(("subtitle", ("in", "Enemy flanking on the right, watch behind you!", res.translated_text, "EN")))
            self._ui_queue.put(("log", f"[耳机播报测试] => {res.translated_text}"))
            if res.audio_pcm24k:
                dev = find_device_by_name(self.devices.outputs, out_name)
                if dev is None:
                    self._ui_queue.put(("log", "[耳机播报测试] 未找到可用耳机输出设备，仅显示字幕。"))
                else:
                    self.listen_play_gate.acquire()
                    try:
                        self.outgoing_player.play(res.audio_pcm24k, 24000, dev, gain=volume)
                    finally:
                        self.listen_play_gate.release()
        except GcpApiError as exc:
            self._ui_queue.put(("log", f"[耳机播报测试错误] {exc}"))
        except Exception as exc:
            self._ui_queue.put(("log", f"[耳机播报测试异常] {exc}"))
        finally:
            self._testing_listen_voice = False
            self._ui_queue.put(("test_done", "listen"))

    def _run_tts_test(self) -> None:
        if self._testing_tts:
            return
        if not self._ensure_api_key():
            return
        text = self.var_test_text.get().strip()
        if not text:
            return
        self._testing_tts = True
        if hasattr(self, "btn_tts_test"):
            self.btn_tts_test.configure(state="disabled")
        target_lang = self.cfg.speak_target_lang
        voice_name = self.cfg.gemini_voice_name
        phrases = self.cfg.effective_phrases()
        source_mode = self.cfg.speak_source_mode
        out_name = self.cfg.tts_output_device_name
        voice_engine = self.cfg.speak_voice_engine
        voice_style = self.cfg.speak_voice_style
        self._log(f"正在通过 Gemini Live 测试回队友播报：{text}")
        threading.Thread(
            target=self._test_tts_worker,
            args=(text, target_lang, voice_name, phrases, source_mode, out_name, voice_engine, voice_style),
            daemon=True,
        ).start()

    def _test_tts_worker(
        self,
        text: str,
        target_lang: str,
        voice_name: str,
        phrases: list[str],
        source_mode: str,
        out_name: str,
        voice_engine: str,
        voice_style: str,
    ) -> None:
        try:
            res = self.gemini_client.translate_text_to_audio(
                text,
                target_lang=target_lang,
                voice_name=voice_name,
                phrases=phrases,
                source_mode=source_mode,
                direction="outgoing",
            )
            translated = res.translated_text or text
            if translated:
                self._ui_queue.put(("subtitle", ("out", res.original_text or text, translated, "")))
                self._ui_queue.put(("log", f"[说] {res.original_text or text}  =>  {translated}"))
            out = find_device_by_name(self.devices.outputs, out_name)
            if out is None:
                self._ui_queue.put(("log", "[播报测试] 未选择送入虚拟线输出设备，仅显示字幕。"))
                return
            if should_use_expressive_tts(voice_name, voice_engine):
                model = resolve_tts_model(voice_engine)
                pcm24k = self.voices_client.stream_tts_pcm24k(
                    translated,
                    voice_name,
                    model=model,
                    style=voice_style,
                )
                if pcm24k:
                    self.outgoing_player.play(pcm24k, 24000, out)
            elif res.audio_pcm24k:
                self.outgoing_player.play(res.audio_pcm24k, 24000, out)
        except GcpApiError as exc:
            self._ui_queue.put(("log", f"[播报测试错误] {exc}"))
        except Exception as exc:
            self._ui_queue.put(("log", f"[播报测试异常] {exc}"))
        finally:
            self._testing_tts = False
            self._ui_queue.put(("test_done", "tts"))

    def _run_api_self_test(self) -> None:
        if self._testing_api:
            return
        if not self._ensure_api_key():
            return
        self._testing_api = True
        if hasattr(self, "btn_api_test"):
            self.btn_api_test.configure(state="disabled")
        model_id = self._resolve_model_from_cfg()
        self._log(f"正在测试 {model_id} WebSocket 握手与实时翻译...")
        threading.Thread(target=self._api_self_test_worker, daemon=True).start()

    def _api_self_test_worker(self) -> None:
        try:
            res = self.gemini_client.self_test()
            self._ui_queue.put(("log", f"  WebSocket 连接: {'✓' if res.connect_ok else '✗'} {res.connect_detail}"))
            self._ui_queue.put(("log", f"  实时翻译自检: {'✓' if res.translate_ok else '✗'} {res.translate_detail}"))
            if res.all_ok:
                self._ui_queue.put(("log", "[成功] Gemini Live API 连通正常！"))
        except Exception as exc:
            self._ui_queue.put(("log", f"[API 自检异常] {exc}"))
        finally:
            self._testing_api = False
            self._ui_queue.put(("test_done", "api"))

    def _log(self, msg: str) -> None:
        if self._shutting_down:
            return
        ts = datetime.datetime.now().strftime("%H:%M:%S")
        line = f"[{ts}] {msg}"
        try:
            self.txt_log.configure(state="normal")
            self.txt_log.insert("end", line + "\n")
            total_lines = int(self.txt_log.index("end-1c").split(".")[0]) - 1
            if total_lines > MAX_LOG_LINES:
                excess = total_lines - MAX_LOG_LINES
                self.txt_log.delete("1.0", f"{excess + 1}.0")
            self.txt_log.see("end")
            self.txt_log.configure(state="disabled")
            if hasattr(self, "lbl_last_log"):
                self.lbl_last_log.configure(text=line)
        except tk.TclError:
            pass

    def _poll_ui_queue(self) -> None:
        if self._shutting_down:
            return
        # Streaming subtitle & meter updates can arrive rapidly; coalesce per poll batch.
        live_sub: tuple | None = None
        latest_listen_pct: int | None = None
        latest_mic_pct: int | None = None
        processed = 0
        hit_limit = False

        try:
            while processed < _UI_QUEUE_MAX_BATCH:
                kind, payload = self._ui_queue.get_nowait()
                processed += 1
                if kind == "log":
                    self._log(str(payload))
                elif kind == "subtitle_live":
                    live_sub = payload  # type: ignore[assignment]
                elif kind == "subtitle":
                    items = payload  # type: ignore[misc]
                    if len(items) == 4:
                        direction, orig, trans, lang_tag = items
                    else:
                        direction, orig, trans = items
                        lang_tag = ""
                    # Only clear a queued streaming subtitle when the finalized entry is incoming.
                    if direction == "in" and (live_sub is None or live_sub[0] == "in"):
                        live_sub = None
                    self.overlay.push_entry(direction, orig, trans, lang_tag)
                elif kind == "listen_level":
                    latest_listen_pct = max(0, min(100, int(float(payload) * 100)))  # type: ignore[arg-type]
                elif kind == "mic_level":
                    latest_mic_pct = max(0, min(100, int(float(payload) * 100)))  # type: ignore[arg-type]
                elif kind == "hotkey_activate":
                    self._handle_hotkey_activate()
                elif kind == "hotkey_deactivate":
                    self._handle_hotkey_deactivate()
                elif kind == "listen_fatal_stop":
                    reason = str(payload or "听译音频捕获异常中断")
                    self._log(f"[听译中断] {reason}")
                    if self._listening:
                        self._stop_listen()
                    self._update_status_badge()
                    self.overlay.set_status(f"GameLingo · 听译中断：{reason[:34]}", "#f87171")
                elif kind == "speak_fatal_stop":
                    reason = str(payload or "麦克风捕获异常中断")
                    self._log(f"[说译中断] {reason}")
                    if self._speaking_armed or self._speaking_active:
                        self._stop_speak()
                    self._hotkey_watcher.sync_active(False)
                    self._update_status_badge()
                    self.overlay.set_status(f"GameLingo · 说译中断：{reason[:34]}", "#f87171")
                elif kind == "ptt_auto_stopped":
                    if self._speaking_active and self.cfg.ptt_mode == "hold":
                        self._speaking_active = False
                        # Keep hotkey active in all_voice scope so releasing the key still fires
                        # hotkey_deactivate to stop listening cleanly; sync False in speak_only.
                        if self.cfg.hotkey_scope != "all_voice":
                            self._hotkey_watcher.sync_active(False)
                        self._log("[长按录音] 达到单次时长上限或录音已结束，已自动停止发送。")
                        self._update_status_badge()
                elif kind == "live_fatal_error":
                    channel, msg = payload  # type: ignore[misc]
                    label = "听译" if channel == "incoming" else "说译"
                    self._log(f"[{label}致命错误] {msg}")
                    if channel == "incoming" and self._listening:
                        self._stop_listen()
                    elif channel == "outgoing" and (self._speaking_armed or self._speaking_active):
                        self._stop_speak()
                        self._hotkey_watcher.sync_active(False)
                    self._update_status_badge()
                    self.overlay.set_status(f"GameLingo · {label}连接失败：{str(msg)[:34]}", "#f87171")
                elif kind == "overlay_status":
                    text, color = payload  # type: ignore[misc]
                    self.overlay.set_status(str(text), str(color))
                elif kind == "refresh_badge":
                    self._update_status_badge()
                elif kind == "test_done":
                    test_kind = str(payload)
                    if test_kind == "api" and hasattr(self, "btn_api_test"):
                        self.btn_api_test.configure(state="normal")
                    elif test_kind == "listen" and hasattr(self, "btn_listen_test"):
                        self.btn_listen_test.configure(state="normal")
                    elif test_kind == "tts" and hasattr(self, "btn_tts_test"):
                        self.btn_tts_test.configure(state="normal")
                elif kind == "key_detected":
                    self._detecting_key = False
                    self.btn_detect_key.configure(text="测键")
                    if payload:
                        key_name = str(payload)
                        existing = list(self.cb_ptt_key["values"])
                        if key_name not in existing:
                            self.cb_ptt_key["values"] = existing + [key_name]
                        self.var_ptt_key.set(key_name)
                        self._apply_speak_controls_live(restart_if_active=False)
                        self._log(f"[按键检测] 已识别并绑定热键：{key_name}")
                    else:
                        self._log("[按键检测] 4 秒内未检测到按键（如侧键被鼠标驱动映射为宏，建议用 T / Y 或自由麦）。")
                    self._hotkey_watcher.set_paused(False)
            else:
                hit_limit = True
        except queue.Empty:
            pass

        if latest_listen_pct is not None and latest_listen_pct != self._last_listen_pct:
            self._last_listen_pct = latest_listen_pct
            self.pb_listen["value"] = latest_listen_pct
            self.pb_listen_cfg["value"] = latest_listen_pct
        if latest_mic_pct is not None and latest_mic_pct != self._last_mic_pct:
            self._last_mic_pct = latest_mic_pct
            self.pb_mic["value"] = latest_mic_pct
            self.pb_mic_cfg["value"] = latest_mic_pct
        if live_sub is not None:
            self.overlay.set_live_entry(*live_sub)

        next_delay = 5 if (hit_limit or not self._ui_queue.empty()) else 25
        self.root.after(next_delay, self._poll_ui_queue)

    def _on_close(self) -> None:
        if self._shutting_down:
            return
        self._shutting_down = True
        try:
            try:
                save_config(self._collect_config())
            except Exception:
                pass

            self._key_detect_stop.set()
            try:
                if self._voice_studio is not None:
                    self._voice_studio.close()
                    self._voice_studio = None
            except Exception:
                pass
            try:
                self.voices_client.close()
            except Exception:
                pass

            # Fan out non-blocking stop signals concurrently so worker threads exit in parallel.
            self._drain_speak_tts_queue()
            self._speak_tts_queue.put(None)
            for comp in (
                self._hotkey_watcher,
                self._ptt_streamer,
                self._listener,
                self._live_listen_session,
                self._mic_listener,
                self._live_speak_session,
                self.listen_player,
                self.speak_player,
            ):
                if comp is not None:
                    try:
                        comp.request_stop()
                    except Exception:
                        pass

            for stopper in (
                self._hotkey_watcher.stop,
                self._stop_listen,
                self._stop_speak,
                self.listen_player.stop,
                self.speak_player.stop,
                lambda: shutdown_audio_engine(force=True),
            ):
                try:
                    stopper()
                except Exception:
                    pass
        finally:
            try:
                self.overlay.destroy()
            except Exception:
                pass
            try:
                self.root.destroy()
            except Exception:
                pass

    def run(self) -> None:
        self.root.mainloop()


def launch() -> None:
    enable_windows_dpi_awareness()
    app = GameLingoApp()
    app.run()
