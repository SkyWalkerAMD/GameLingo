"""Main dark desktop control panel GUI for GameLingo (v0.5.0: persistent WS + Chinese voice & subtitles)."""

from __future__ import annotations

import datetime
import queue
import threading
import tkinter as tk
from tkinter import messagebox, scrolledtext, ttk

from . import __app_name__, __version__
from .audio import (
    AudioDeviceList,
    AudioPlayer,
    EchoGate,
    MicPttRecorder,
    StreamingAudioPlayer,
    StreamingLoopbackListener,
    StreamingVadSegmenter,
    devices_share_endpoint,
    find_device_by_name,
    list_audio_devices,
)
from .config import (
    GEMINI_LIVE_VOICES,
    LANG_SHORT_LABELS,
    PTT_KEYS,
    TARGET_LANGUAGES,
    AppConfig,
    load_config,
    save_config,
)
from .gcp_client import GcpApiError
from .gemini_live_client import GeminiLiveClient, PersistentLiveListenSession
from .hotkey import GlobalHotkeyWatcher
from .overlay import SubtitleOverlay

GEMINI_MODELS: list[tuple[str, str]] = [
    ("Gemini Live 1 (gemini-live-1 · 默认)", "gemini-live-1"),
    ("Gemini 4 Live Translate (gemini-4-live-translate · 专用同传)", "gemini-4-live-translate"),
]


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


def choose_default_listen_output(loopback_name: str, output_names: list[str]) -> str:
    """Pick the best headset output for Chinese playback, avoiding CABLE Input and loopback endpoint."""
    if not output_names:
        return ""
    non_cable = [n for n in output_names if "cable" not in n.lower()]
    candidates = non_cable or output_names

    # Prefer physically separate Chat channel when loopback is Game (e.g. INZONE H9 II)
    separate = [n for n in candidates if not devices_share_endpoint(loopback_name, n)]
    for n in separate:
        if "chat" in n.lower() or "headset" in n.lower() or "头戴" in n:
            return n
    if separate:
        return separate[0]
    return candidates[0]


class GameLingoApp:
    """Coordinates persistent Gemini Live WS, streaming Chinese voice + subtitles, and PTT."""

    def __init__(self) -> None:
        self.cfg: AppConfig = load_config()
        model_id = self._resolve_model_from_cfg()
        self.gemini_client = GeminiLiveClient(
            api_key=self.cfg.effective_gemini_api_key(),
            model=model_id,
        )
        self.outgoing_player = AudioPlayer()
        self.echo_gate = EchoGate(tail_s=0.28)
        self.listen_player = StreamingAudioPlayer(
            src_rate=24000,
            echo_gate=None,
            on_error=lambda msg: self._ui_queue.put(("log", f"[播报错误] {msg}")),
        )
        self.listen_player.start()
        self.devices: AudioDeviceList = AudioDeviceList([], [], [])

        self._ui_queue: queue.Queue[tuple[str, object]] = queue.Queue()
        self._listener: StreamingLoopbackListener | None = None
        self._live_session: PersistentLiveListenSession | None = None
        self._listening = False
        self._speaking_enabled = False
        self._shutting_down = False
        self._busy_lock = threading.Lock()
        self._segmenter = StreamingVadSegmenter(
            threshold=self.cfg.vad_threshold,
            silence_ms=self.cfg.silence_ms,
            max_utterance_s=self.cfg.max_utterance_s,
        )
        self._mic_recorder = MicPttRecorder(
            on_level=lambda lvl: self._ui_queue.put(("mic_level", lvl)),
            on_error=lambda msg: self._ui_queue.put(("log", f"[错误] {msg}")),
        )
        self._hotkey_watcher = GlobalHotkeyWatcher(
            key_name=self.cfg.ptt_key,
            mode=self.cfg.ptt_mode,
            on_start=self._on_ptt_start,
            on_stop=self._on_ptt_stop,
        )

        self.root = tk.Tk()
        self.root.title(f"{__app_name__} v{__version__} - Gemini Live 全球 70+ 语言实时双向同传")
        self.root.geometry("960x760")
        self.root.minsize(860, 680)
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
        )
        if not self.cfg.overlay_enabled:
            self.overlay.set_visible(False)

        self._refresh_devices()
        self._apply_listen_audio_output()
        self._hotkey_watcher.start()
        self._poll_ui_queue()
        self._log("就绪：v0.5.0 已启用持久 WebSocket 长连接，支持耳机中文语音播报 + 中文字幕浮窗一键切换。")
        self._log("提示：点击顶部「▶ 一键开启游戏同传」即可同时启动听译与按键说译。")

    def _resolve_model_from_cfg(self) -> str:
        if self.cfg.backend == "gemini_live_translate":
            return "gemini-4-live-translate"
        return "gemini-live-1"

    def _setup_styles(self) -> None:
        style = ttk.Style(self.root)
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass
        bg = "#0b1120"
        card = "#111827"
        fg = "#e5e7eb"
        accent = "#0ea5e9"
        style.configure(".", background=bg, foreground=fg, font=("Microsoft YaHei UI", 9))
        style.configure("TFrame", background=bg)
        style.configure("Card.TFrame", background=card)
        style.configure("TLabel", background=bg, foreground=fg)
        style.configure("Card.TLabel", background=card, foreground=fg)
        style.configure("Muted.TLabel", background=card, foreground="#94a3b8", font=("Microsoft YaHei UI", 8))
        style.configure("Auto.TLabel", background=card, foreground="#38bdf8", font=("Microsoft YaHei UI", 9, "bold"))
        style.configure("Good.TLabel", background=card, foreground="#4ade80", font=("Microsoft YaHei UI", 8, "bold"))
        style.configure("Warn.TLabel", background=card, foreground="#fbbf24", font=("Microsoft YaHei UI", 8, "bold"))
        style.configure("Title.TLabel", background=bg, foreground="#f8fafc", font=("Microsoft YaHei UI", 14, "bold"))
        style.configure("Sub.TLabel", background=bg, foreground="#94a3b8", font=("Microsoft YaHei UI", 9))
        style.configure("TLabelframe", background=card, foreground="#7dd3fc", bordercolor="#1e293b")
        style.configure("TLabelframe.Label", background=card, foreground="#7dd3fc", font=("Microsoft YaHei UI", 9, "bold"))
        style.configure("TButton", background="#1e293b", foreground="#f8fafc", padding=(10, 5), borderwidth=0)
        style.map("TButton", background=[("active", "#334155")])
        style.configure("Primary.TButton", background="#10b981", foreground="#022c22", padding=(14, 6), font=("Microsoft YaHei UI", 10, "bold"))
        style.map("Primary.TButton", background=[("active", "#34d399")])
        style.configure("Accent.TButton", background=accent, foreground="#082f49", font=("Microsoft YaHei UI", 9, "bold"))
        style.map("Accent.TButton", background=[("active", "#38bdf8")])
        style.configure("Danger.TButton", background="#b91c1c", foreground="#fef2f2", padding=(12, 6), font=("Microsoft YaHei UI", 9, "bold"))
        style.map("Danger.TButton", background=[("active", "#dc2626")])
        style.configure("TCheckbutton", background=card, foreground=fg)
        style.map("TCheckbutton", background=[("active", card)])
        style.configure("TCombobox", fieldbackground="#0f172a", background="#1e293b", foreground="#f8fafc", arrowcolor="#e2e8f0")
        style.map(
            "TCombobox",
            fieldbackground=[("readonly", "#0f172a"), ("disabled", "#1e293b")],
            foreground=[("readonly", "#f8fafc"), ("disabled", "#64748b")],
            selectbackground=[("readonly", "#0284c7")],
            selectforeground=[("readonly", "#f8fafc")],
        )
        style.configure("TEntry", fieldbackground="#0f172a", foreground="#f8fafc", insertcolor="#f8fafc")
        style.configure("TSpinbox", fieldbackground="#0f172a", foreground="#f8fafc", background="#1e293b", arrowcolor="#e2e8f0")
        style.configure("Horizontal.TProgressbar", troughcolor="#1e293b", background="#38bdf8", thickness=10)
        self.root.option_add("*TCombobox*Listbox.background", "#0f172a")
        self.root.option_add("*TCombobox*Listbox.foreground", "#f8fafc")
        self.root.option_add("*TCombobox*Listbox.selectBackground", "#0284c7")
        self.root.option_add("*TCombobox*Listbox.selectForeground", "#ffffff")

    def _build_vars(self, model_id: str) -> None:
        self.var_gemini_key = tk.StringVar(value=self.cfg.gemini_api_key)
        self.var_gemini_model = tk.StringVar(value=_code_to_label(GEMINI_MODELS, model_id))
        self.var_listen_tgt = tk.StringVar(value=_code_to_label(TARGET_LANGUAGES, self.cfg.listen_target_lang))
        self.var_loopback = tk.StringVar(value=self.cfg.loopback_device_name)
        self.var_listen_speak = tk.BooleanVar(value=self.cfg.listen_speak_enabled)
        self.var_listen_out = tk.StringVar(value=self.cfg.listen_output_device_name)
        self.var_listen_vol = tk.DoubleVar(value=self.cfg.listen_volume)
        self.var_vad = tk.DoubleVar(value=self.cfg.vad_threshold)
        self.var_silence_ms = tk.IntVar(value=self.cfg.silence_ms)
        self.var_mic = tk.StringVar(value=self.cfg.mic_device_name)
        self.var_output = tk.StringVar(value=self.cfg.tts_output_device_name)
        self.var_ptt_key = tk.StringVar(value=self.cfg.ptt_key)
        self.var_ptt_mode = tk.StringVar(value=self.cfg.ptt_mode)
        self.var_speak_tgt = tk.StringVar(value=_code_to_label(TARGET_LANGUAGES, self.cfg.speak_target_lang))
        self.var_voice = tk.StringVar(value=_code_to_label(GEMINI_LIVE_VOICES, self.cfg.gemini_voice_name))
        self.var_overlay_on = tk.BooleanVar(value=self.cfg.overlay_enabled)
        self.var_overlay_lock = tk.BooleanVar(value=self.cfg.overlay_click_through)
        self.var_overlay_orig = tk.BooleanVar(value=self.cfg.overlay_show_original)
        self.var_overlay_font = tk.IntVar(value=self.cfg.overlay_font_size)
        self.var_test_text = tk.StringVar(value="我看到两个人正在房区里，小心左边。")
        self.var_show_key = tk.BooleanVar(value=False)

    def _build_ui(self) -> None:
        pad = {"padx": 14, "pady": 5}

        # Header
        header = ttk.Frame(self.root)
        header.pack(fill="x", padx=14, pady=(10, 4))
        ttk.Label(header, text=f"{__app_name__} v{__version__}", style="Title.TLabel").pack(side="left")
        ttk.Label(
            header,
            text="  持久长连接 · 70+ 语言全自动检测 · 耳机中文播报 + 字幕双模式",
            style="Sub.TLabel",
        ).pack(side="left", pady=(4, 0))
        self.btn_refresh = ttk.Button(header, text="刷新音频设备", command=self._refresh_devices)
        self.btn_refresh.pack(side="right")

        # Master one-click action bar
        actions = ttk.Frame(self.root, style="Card.TFrame", padding=10)
        actions.pack(fill="x", **pad)
        self.btn_master = ttk.Button(
            actions, text="▶ 一键开启游戏同传", style="Primary.TButton", command=self._toggle_master
        )
        self.btn_master.pack(side="left", padx=(0, 10))
        self.btn_listen = ttk.Button(actions, text="仅听译", style="Accent.TButton", command=self._toggle_listen)
        self.btn_listen.pack(side="left", padx=(0, 6))
        self.btn_speak = ttk.Button(actions, text="仅说译", style="Accent.TButton", command=self._toggle_speak)
        self.btn_speak.pack(side="left", padx=(0, 10))
        ttk.Button(actions, text="保存配置", command=self._save_from_ui).pack(side="left", padx=(0, 6))
        ttk.Button(actions, text="一键测试 Gemini Live", command=self._run_api_self_test).pack(side="left")
        self.lbl_state = ttk.Label(actions, text="待机中", style="Muted.TLabel")
        self.lbl_state.pack(side="right")

        # Card 1: Credentials & Model
        api_card = ttk.Labelframe(self.root, text="1. Gemini Live 凭据与模型（内置通用游戏术语）", padding=9)
        api_card.pack(fill="x", **pad)
        api_card.columnconfigure(1, weight=1)

        ttk.Label(api_card, text="Gemini Key:", style="Card.TLabel").grid(row=0, column=0, sticky="w", padx=(0, 8), pady=2)
        self.entry_key = ttk.Entry(api_card, textvariable=self.var_gemini_key, show="*")
        self.entry_key.grid(row=0, column=1, columnspan=2, sticky="ew", pady=2)
        ttk.Checkbutton(api_card, text="显示", variable=self.var_show_key, command=self._toggle_key_visibility).grid(row=0, column=3, padx=(8, 0))

        ttk.Label(api_card, text="Live 模型:", style="Card.TLabel").grid(row=1, column=0, sticky="w", pady=(5, 0))
        ttk.Combobox(
            api_card,
            textvariable=self.var_gemini_model,
            values=[x[0] for x in GEMINI_MODELS],
            state="readonly",
            width=46,
        ).grid(row=1, column=1, sticky="w", pady=(5, 0))
        ttk.Label(api_card, text="预设：通用 (Generic)", style="Auto.TLabel").grid(row=1, column=2, columnspan=2, sticky="e", pady=(5, 0))

        # Audio grid: Listen (left) + Speak (right)
        grid = ttk.Frame(self.root)
        grid.pack(fill="x", padx=14, pady=4)
        grid.columnconfigure(0, weight=1)
        grid.columnconfigure(1, weight=1)

        listen_card = ttk.Labelframe(grid, text="2. 听队友 (长连接实时捕获 → 中文语音 + 字幕)", padding=10)
        listen_card.grid(row=0, column=0, sticky="nsew", padx=(0, 6))
        listen_card.columnconfigure(1, weight=1)

        ttk.Label(listen_card, text="回环设备:", style="Card.TLabel").grid(row=0, column=0, sticky="w", pady=2)
        self.cb_loopback = ttk.Combobox(listen_card, textvariable=self.var_loopback, state="readonly")
        self.cb_loopback.grid(row=0, column=1, sticky="ew", pady=2)
        self.cb_loopback.bind("<<ComboboxSelected>>", lambda _e: self._apply_listen_audio_output())

        ttk.Label(listen_card, text="输出中文:", style="Card.TLabel").grid(row=1, column=0, sticky="w", pady=2)
        tgt_row = ttk.Frame(listen_card, style="Card.TFrame")
        tgt_row.grid(row=1, column=1, sticky="ew", pady=2)
        ttk.Combobox(tgt_row, textvariable=self.var_listen_tgt, values=[x[0] for x in TARGET_LANGUAGES], state="readonly", width=16).pack(side="left")
        ttk.Label(tgt_row, text="  (70+语自动检测)", style="Auto.TLabel").pack(side="left")

        ttk.Label(listen_card, text="语音播报:", style="Card.TLabel").grid(row=2, column=0, sticky="w", pady=2)
        spk_row = ttk.Frame(listen_card, style="Card.TFrame")
        spk_row.grid(row=2, column=1, sticky="ew", pady=2)
        ttk.Checkbutton(
            spk_row,
            text="耳机播报中文语音",
            variable=self.var_listen_speak,
            command=self._apply_listen_audio_output,
        ).pack(side="left")
        self.lbl_isolation = ttk.Label(spk_row, text="", style="Good.TLabel")
        self.lbl_isolation.pack(side="right")

        ttk.Label(listen_card, text="播报设备:", style="Card.TLabel").grid(row=3, column=0, sticky="w", pady=2)
        self.cb_listen_out = ttk.Combobox(listen_card, textvariable=self.var_listen_out, state="readonly")
        self.cb_listen_out.grid(row=3, column=1, sticky="ew", pady=2)
        self.cb_listen_out.bind("<<ComboboxSelected>>", lambda _e: self._apply_listen_audio_output())

        ttk.Label(listen_card, text="播报音量:", style="Card.TLabel").grid(row=4, column=0, sticky="w", pady=2)
        vol_row = ttk.Frame(listen_card, style="Card.TFrame")
        vol_row.grid(row=4, column=1, sticky="ew", pady=2)
        tk.Scale(
            vol_row,
            from_=0.1,
            to=1.5,
            resolution=0.05,
            orient="horizontal",
            variable=self.var_listen_vol,
            bg="#111827",
            fg="#e5e7eb",
            troughcolor="#1e293b",
            highlightthickness=0,
            length=150,
            command=lambda _v: self._apply_listen_audio_output(),
        ).pack(side="left", fill="x", expand=True)
        ttk.Label(vol_row, text="静音(ms):", style="Card.TLabel").pack(side="left", padx=(6, 2))
        ttk.Spinbox(vol_row, from_=250, to=2000, increment=50, textvariable=self.var_silence_ms, width=5, command=self._apply_vad_live).pack(side="left")

        ttk.Label(listen_card, text="VAD 阈值:", style="Card.TLabel").grid(row=5, column=0, sticky="w", pady=2)
        vad_row = ttk.Frame(listen_card, style="Card.TFrame")
        vad_row.grid(row=5, column=1, sticky="ew", pady=2)
        tk.Scale(
            vad_row,
            from_=0.005,
            to=0.08,
            resolution=0.002,
            orient="horizontal",
            variable=self.var_vad,
            bg="#111827",
            fg="#e5e7eb",
            troughcolor="#1e293b",
            highlightthickness=0,
            length=150,
            command=lambda _v: self._apply_vad_live(),
        ).pack(side="left", fill="x", expand=True)
        self.pb_listen = ttk.Progressbar(vad_row, orient="horizontal", mode="determinate", maximum=100, length=110)
        self.pb_listen.pack(side="right", padx=(8, 0))

        # Speak card
        speak_card = ttk.Labelframe(grid, text="3. 回队友 (按键说话 → 译文语音送入虚拟麦)", padding=10)
        speak_card.grid(row=0, column=1, sticky="nsew", padx=(6, 0))
        speak_card.columnconfigure(1, weight=1)

        ttk.Label(speak_card, text="物理麦克风:", style="Card.TLabel").grid(row=0, column=0, sticky="w", pady=3)
        self.cb_mic = ttk.Combobox(speak_card, textvariable=self.var_mic, state="readonly")
        self.cb_mic.grid(row=0, column=1, sticky="ew", pady=3)

        ttk.Label(speak_card, text="虚拟麦输出:", style="Card.TLabel").grid(row=1, column=0, sticky="w", pady=3)
        self.cb_output = ttk.Combobox(speak_card, textvariable=self.var_output, state="readonly")
        self.cb_output.grid(row=1, column=1, sticky="ew", pady=3)

        ttk.Label(speak_card, text="PTT 热键:", style="Card.TLabel").grid(row=2, column=0, sticky="w", pady=3)
        hk_row = ttk.Frame(speak_card, style="Card.TFrame")
        hk_row.grid(row=2, column=1, sticky="ew", pady=3)
        ttk.Combobox(hk_row, textvariable=self.var_ptt_key, values=PTT_KEYS, state="readonly", width=11).pack(side="left")
        ttk.Combobox(hk_row, textvariable=self.var_ptt_mode, values=["hold", "toggle"], state="readonly", width=8).pack(side="left", padx=(6, 0))
        ttk.Label(hk_row, text="(hold按住/toggle切换)", style="Muted.TLabel").pack(side="left", padx=(6, 0))

        ttk.Label(speak_card, text="目标/音色:", style="Card.TLabel").grid(row=3, column=0, sticky="w", pady=3)
        out_row = ttk.Frame(speak_card, style="Card.TFrame")
        out_row.grid(row=3, column=1, sticky="ew", pady=3)
        ttk.Combobox(out_row, textvariable=self.var_speak_tgt, values=[x[0] for x in TARGET_LANGUAGES], state="readonly", width=14).pack(side="left")
        ttk.Combobox(out_row, textvariable=self.var_voice, values=[x[0] for x in GEMINI_LIVE_VOICES], state="readonly", width=16).pack(side="left", padx=(6, 0), fill="x", expand=True)

        ttk.Label(speak_card, text="麦电平:", style="Card.TLabel").grid(row=4, column=0, sticky="w", pady=(8, 0))
        self.pb_mic = ttk.Progressbar(speak_card, orient="horizontal", mode="determinate", maximum=100)
        self.pb_mic.grid(row=4, column=1, sticky="ew", pady=(8, 0))

        ttk.Label(
            speak_card,
            text="推荐：回环选 Game、中文播报选 Chat，同一副耳机双通道物理零回声。",
            style="Muted.TLabel",
        ).grid(row=5, column=0, columnspan=2, sticky="w", pady=(10, 0))

        # Card 4: Overlay & quick test bar
        ov_card = ttk.Labelframe(self.root, text="4. 字幕浮窗与语音测试", padding=9)
        ov_card.pack(fill="x", **pad)
        row_ov = ttk.Frame(ov_card, style="Card.TFrame")
        row_ov.pack(fill="x")
        ttk.Checkbutton(row_ov, text="显示字幕浮窗", variable=self.var_overlay_on, command=self._apply_overlay_settings).pack(side="left", padx=(0, 10))
        ttk.Checkbutton(row_ov, text="鼠标穿透锁定", variable=self.var_overlay_lock, command=self._apply_overlay_settings).pack(side="left", padx=(0, 10))
        ttk.Checkbutton(row_ov, text="显示原文", variable=self.var_overlay_orig, command=self._apply_overlay_settings).pack(side="left", padx=(0, 10))
        ttk.Label(row_ov, text="字号:", style="Card.TLabel").pack(side="left")
        ttk.Spinbox(row_ov, from_=11, to=28, textvariable=self.var_overlay_font, width=4, command=self._apply_overlay_settings).pack(side="left", padx=(4, 12))
        ttk.Button(row_ov, text="清空字幕", command=lambda: self.overlay.clear()).pack(side="right")

        row_test = ttk.Frame(ov_card, style="Card.TFrame")
        row_test.pack(fill="x", pady=(7, 0))
        ttk.Label(row_test, text="测试播报:", style="Card.TLabel").pack(side="left", padx=(0, 6))
        ttk.Entry(row_test, textvariable=self.var_test_text).pack(side="left", fill="x", expand=True, padx=(0, 8))
        ttk.Button(row_test, text="测回队友(虚拟麦)", command=self._run_tts_test).pack(side="right")
        ttk.Button(row_test, text="测耳机中文播报", command=self._run_listen_voice_test).pack(side="right", padx=(0, 6))

        # Conversation log
        log_card = ttk.Labelframe(self.root, text="实时日志与对话记录", padding=8)
        log_card.pack(fill="both", expand=True, padx=14, pady=(4, 12))
        self.txt_log = scrolledtext.ScrolledText(
            log_card,
            bg="#0f172a",
            fg="#e2e8f0",
            insertbackground="#f8fafc",
            font=("Consolas", 9),
            wrap="word",
            relief="flat",
        )
        self.txt_log.pack(fill="both", expand=True)
        self.txt_log.configure(state="disabled")

    def _toggle_key_visibility(self) -> None:
        self.entry_key.configure(show="" if self.var_show_key.get() else "*")

    def _refresh_devices(self) -> None:
        self.devices = list_audio_devices()
        lb_names = [d.name for d in self.devices.loopbacks]
        mic_names = [d.name for d in self.devices.mics]
        out_names = [d.name for d in self.devices.outputs]

        self.cb_loopback["values"] = lb_names
        self.cb_listen_out["values"] = out_names
        self.cb_mic["values"] = mic_names
        self.cb_output["values"] = out_names

        if not self.var_loopback.get() or self.var_loopback.get() not in lb_names:
            preferred = next((n for n in lb_names if "game" in n.lower()), lb_names[0] if lb_names else "")
            self.var_loopback.set(preferred)
        if not self.var_listen_out.get() or self.var_listen_out.get() not in out_names:
            self.var_listen_out.set(choose_default_listen_output(self.var_loopback.get(), out_names))
        if not self.var_mic.get() or self.var_mic.get() not in mic_names:
            preferred = next((n for n in mic_names if "inzone" in n.lower() or "chat" in n.lower()), mic_names[0] if mic_names else "")
            self.var_mic.set(preferred)
        if not self.var_output.get() or self.var_output.get() not in out_names:
            cable = next((n for n in out_names if "cable input" in n.lower()), "")
            self.var_output.set(cable or (out_names[0] if out_names else ""))

        self._apply_listen_audio_output()
        has_cable = any("cable input" in n.lower() for n in out_names)
        if not has_cable:
            self._log("[提示] 未检测到 VB-CABLE (CABLE Input)。听译可直接用；回队友语音需安装 VB-CABLE。")
        self._log(f"已刷新设备：回环 {len(lb_names)} 个，麦克风 {len(mic_names)} 个，输出 {len(out_names)} 个。")

    def _apply_listen_audio_output(self) -> None:
        speak_on = bool(self.var_listen_speak.get())
        lb_name = self.var_loopback.get()
        out_name = self.var_listen_out.get()
        vol = float(self.var_listen_vol.get())
        dev = find_device_by_name(self.devices.outputs, out_name)

        same_endpoint = devices_share_endpoint(lb_name, out_name)
        gate_for_use = self.echo_gate if (speak_on and same_endpoint) else None

        self.listen_player.configure(
            device=dev,
            gain=vol,
            enabled=speak_on,
            echo_gate=gate_for_use,
        )
        if self._listener is not None:
            self._listener.set_echo_gate(gate_for_use)

        if not speak_on:
            self.lbl_isolation.configure(text="仅显示字幕", style="Muted.TLabel")
        elif same_endpoint:
            self.lbl_isolation.configure(text="同设备 · 防回声门控已启用", style="Warn.TLabel")
        else:
            self.lbl_isolation.configure(text="双通道物理隔离 ✓", style="Good.TLabel")
        if hasattr(self, "overlay"):
            self._update_status_badge()

    def _collect_config(self) -> AppConfig:
        model_id = _label_to_code(GEMINI_MODELS, self.var_gemini_model.get(), "gemini-live-1")
        self.cfg.backend = "gemini_live_translate" if model_id == "gemini-4-live-translate" else "gemini_live_1"
        self.cfg.gemini_api_key = self.var_gemini_key.get().strip()
        self.cfg.gemini_voice_name = _label_to_code(GEMINI_LIVE_VOICES, self.var_voice.get(), "Fola")
        self.cfg.preset_name = "通用 (Generic)"
        self.cfg.listen_target_lang = _label_to_code(TARGET_LANGUAGES, self.var_listen_tgt.get(), "zh-CN")
        self.cfg.loopback_device_name = self.var_loopback.get()
        self.cfg.listen_speak_enabled = bool(self.var_listen_speak.get())
        self.cfg.listen_output_device_name = self.var_listen_out.get()
        self.cfg.listen_volume = float(self.var_listen_vol.get())
        self.cfg.vad_threshold = float(self.var_vad.get())
        self.cfg.silence_ms = int(self.var_silence_ms.get())
        self.cfg.mic_device_name = self.var_mic.get()
        self.cfg.tts_output_device_name = self.var_output.get()
        self.cfg.ptt_key = self.var_ptt_key.get()
        self.cfg.ptt_mode = self.var_ptt_mode.get()
        self.cfg.speak_target_lang = _label_to_code(TARGET_LANGUAGES, self.var_speak_tgt.get(), "en")
        self.cfg.overlay_enabled = bool(self.var_overlay_on.get())
        self.cfg.overlay_click_through = bool(self.var_overlay_lock.get())
        self.cfg.overlay_show_original = bool(self.var_overlay_orig.get())
        self.cfg.overlay_font_size = int(self.var_overlay_font.get())

        self.gemini_client.set_api_key(self.cfg.effective_gemini_api_key())
        self.gemini_client.set_model(model_id)
        self._hotkey_watcher.update(self.cfg.ptt_key, self.cfg.ptt_mode)
        self._apply_vad_live()
        self._apply_listen_audio_output()
        return self.cfg

    def _save_from_ui(self) -> None:
        cfg = self._collect_config()
        path = save_config(cfg)
        self._log(f"配置已保存到 {path.name}。")

    def _apply_vad_live(self) -> None:
        self._segmenter.update_params(
            threshold=float(self.var_vad.get()),
            silence_ms=int(self.var_silence_ms.get()),
            max_utterance_s=self.cfg.max_utterance_s,
        )

    def _apply_overlay_settings(self) -> None:
        self.cfg.overlay_enabled = bool(self.var_overlay_on.get())
        self.cfg.overlay_click_through = bool(self.var_overlay_lock.get())
        self.cfg.overlay_show_original = bool(self.var_overlay_orig.get())
        self.cfg.overlay_font_size = int(self.var_overlay_font.get())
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

    def _ensure_api_key(self) -> bool:
        self._collect_config()
        if not self.cfg.effective_gemini_api_key():
            messagebox.showwarning("缺少 Gemini API Key", "请先填写允许调用 Gemini API 的密钥（或设置环境变量 GEMINI_API_KEY）。")
            return False
        return True

    def _toggle_master(self) -> None:
        if self._listening or self._speaking_enabled:
            if self._listening:
                self._stop_listen()
            if self._speaking_enabled:
                self._stop_speak()
            self._update_status_badge()
            return

        if not self._ensure_api_key():
            return
        self._start_listen()
        # Start outgoing PTT too if mic & output are present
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

    def _start_listen(self) -> None:
        dev = find_device_by_name(self.devices.loopbacks, self.var_loopback.get())
        if dev is None:
            messagebox.showerror("找不到回环设备", "请先点击“刷新音频设备”并选择一个 WASAPI 回环设备。")
            return
        self._collect_config()
        self.echo_gate.reset()
        self._segmenter.reset()

        model_id = self._resolve_model_from_cfg()
        self._live_session = PersistentLiveListenSession(
            api_key=self.cfg.effective_gemini_api_key(),
            model=model_id,
            target_lang=self.cfg.listen_target_lang,
            voice_name=self.cfg.gemini_voice_name,
            phrases=self.cfg.effective_phrases(),
            on_audio_chunk=self.listen_player.enqueue_chunk,
            on_audio_turn_end=self.listen_player.end_turn,
            on_turn_complete=self._on_live_turn_complete,
            on_status=lambda s: self._ui_queue.put(("log", f"[长连接] {s}")),
            on_error=lambda e: self._ui_queue.put(("log", f"[听译错误] {e}")),
        )
        self._live_session.start()

        same_ep = devices_share_endpoint(self.var_loopback.get(), self.var_listen_out.get())
        gate_for_use = self.echo_gate if (self.var_listen_speak.get() and same_ep) else None
        self._listener = StreamingLoopbackListener(
            device=dev,
            segmenter=self._segmenter,
            on_chunk=lambda pcm: self._live_session.feed_audio(pcm) if self._live_session else None,
            on_end=lambda: self._live_session.end_utterance() if self._live_session else None,
            on_level=lambda lvl: self._ui_queue.put(("listen_level", lvl)),
            on_error=lambda msg: self._ui_queue.put(("log", f"[错误] {msg}")),
            echo_gate=gate_for_use,
        )
        self._listener.start()
        self._listening = True
        mode_desc = f"语音({self.var_listen_out.get()})+字幕" if self.var_listen_speak.get() else "仅字幕"
        self._log(f"已启动听译长连接：{dev.name} -> {self.cfg.listen_target_lang} [{mode_desc}]")

    def _stop_listen(self) -> None:
        if self._listener:
            self._listener.stop()
            self._listener = None
        if self._live_session:
            self._live_session.stop()
            self._live_session = None
        self.listen_player.end_turn()
        self.echo_gate.reset()
        self._listening = False
        self._log("已停止听译长连接。")

    def _toggle_speak(self) -> None:
        if self._speaking_enabled:
            self._stop_speak()
        else:
            if not self._ensure_api_key():
                return
            self._start_speak()
        self._update_status_badge()

    def _start_speak(self) -> None:
        mic = find_device_by_name(self.devices.mics, self.var_mic.get())
        out = find_device_by_name(self.devices.outputs, self.var_output.get())
        if mic is None or out is None:
            messagebox.showerror("音频设备不完整", "请选择物理麦克风和虚拟麦输出设备（推荐 CABLE Input）。")
            return
        self._speaking_enabled = True
        self._log(f"已启用按键说译：热键 {self.cfg.ptt_key} ({self.cfg.ptt_mode}) | 麦={mic.name} -> 输出={out.name}")

    def _stop_speak(self) -> None:
        self._speaking_enabled = False
        if self._mic_recorder.is_recording:
            self._mic_recorder.stop()
        self._log("已关闭按键说译。")

    def _update_status_badge(self) -> None:
        any_on = self._listening or self._speaking_enabled
        if any_on:
            self.btn_master.configure(text="■ 停止游戏同传", style="Danger.TButton")
        else:
            self.btn_master.configure(text="▶ 一键开启游戏同传", style="Primary.TButton")

        self.btn_listen.configure(
            text="■ 停听译" if self._listening else "仅听译",
            style="Danger.TButton" if self._listening else "Accent.TButton",
        )
        self.btn_speak.configure(
            text=f"■ 停说译({self.cfg.ptt_key})" if self._speaking_enabled else "仅说译",
            style="Danger.TButton" if self._speaking_enabled else "Accent.TButton",
        )

        parts = []
        if self._listening:
            parts.append("听译(语音+字幕)" if self.var_listen_speak.get() else "听译(字幕)")
        if self._speaking_enabled:
            parts.append(f"PTT:{self.cfg.ptt_key}")
        text = " | ".join(parts) if parts else "待机中"
        color = "#4ade80" if parts else "#94a3b8"
        self.lbl_state.configure(text=text)
        self.overlay.set_status(f"GameLingo · {text}", color)

    def _on_live_turn_complete(self, orig: str, trans: str, detected_lang: str) -> None:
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

    def _on_ptt_start(self) -> None:
        if not self._speaking_enabled or self._shutting_down:
            return
        mic = find_device_by_name(self.devices.mics, self.cfg.mic_device_name)
        if mic is None:
            return
        self._mic_recorder.start(mic)
        self._ui_queue.put(("overlay_status", ("正在录音（松开即翻译发送）...", "#fbbf24")))

    def _on_ptt_stop(self) -> None:
        if not self._mic_recorder.is_recording:
            return
        pcm16k = self._mic_recorder.stop()
        self._ui_queue.put(("refresh_status", None))
        if len(pcm16k) < 3200:
            return
        threading.Thread(target=self._process_outgoing_worker, args=(pcm16k,), daemon=True).start()

    def _process_outgoing_worker(self, pcm16k: bytes) -> None:
        with self._busy_lock:
            try:
                res = self.gemini_client.translate_outgoing_audio(
                    pcm16k,
                    target_lang=self.cfg.speak_target_lang,
                    voice_name=self.cfg.gemini_voice_name,
                    phrases=self.cfg.effective_phrases(),
                )
                self._emit_outgoing_result(res.original_text, res.translated_text, res.audio_pcm24k)
            except GcpApiError as exc:
                self._ui_queue.put(("log", f"[说译错误] {exc}"))

    def _emit_outgoing_result(self, original: str, translated: str, pcm24k: bytes) -> None:
        if translated or original:
            self._ui_queue.put(("subtitle", ("out", original, translated or "(语音已发送)", "")))
            self._ui_queue.put(("log", f"[说] {original or '(语音)'}  =>  {translated or '(语音已输出)'}"))
        if not pcm24k:
            return
        out = find_device_by_name(self.devices.outputs, self.cfg.tts_output_device_name)
        if out is None:
            self._ui_queue.put(("log", "[提示] 未找到虚拟麦输出设备，仅显示文字。"))
            return
        self.outgoing_player.play(pcm24k, 24000, out)

    def _run_listen_voice_test(self) -> None:
        if not self._ensure_api_key():
            return
        self._log(f"正在测试耳机中文播报 -> {self.var_listen_out.get()} ...")
        threading.Thread(target=self._listen_voice_test_worker, daemon=True).start()

    def _listen_voice_test_worker(self) -> None:
        try:
            res = self.gemini_client.translate_text_to_audio(
                "Enemy flanking on the right, watch behind you!",
                target_lang=self.cfg.listen_target_lang,
                voice_name=self.cfg.gemini_voice_name,
                phrases=self.cfg.effective_phrases(),
            )
            self._ui_queue.put(("subtitle", ("in", "Enemy flanking on the right, watch behind you!", res.translated_text, "EN")))
            self._ui_queue.put(("log", f"[耳机播报测试] => {res.translated_text}"))
            if res.audio_pcm24k:
                dev = find_device_by_name(self.devices.outputs, self.cfg.listen_output_device_name)
                if dev is not None:
                    same_ep = devices_share_endpoint(self.cfg.loopback_device_name, dev.name)
                    if same_ep:
                        self.echo_gate.set_playing(True)
                    try:
                        self.outgoing_player.play(res.audio_pcm24k, 24000, dev, gain=self.cfg.listen_volume)
                    finally:
                        if same_ep:
                            self.echo_gate.set_playing(False)
        except GcpApiError as exc:
            self._ui_queue.put(("log", f"[耳机播报测试错误] {exc}"))

    def _run_tts_test(self) -> None:
        if not self._ensure_api_key():
            return
        text = self.var_test_text.get().strip()
        if not text:
            return
        self._log(f"正在通过 Gemini Live 测试回队友播报：{text}")
        threading.Thread(target=self._test_tts_worker, args=(text,), daemon=True).start()

    def _test_tts_worker(self, text: str) -> None:
        try:
            res = self.gemini_client.translate_text_to_audio(
                text,
                target_lang=self.cfg.speak_target_lang,
                voice_name=self.cfg.gemini_voice_name,
                phrases=self.cfg.effective_phrases(),
            )
            self._emit_outgoing_result(res.original_text or text, res.translated_text, res.audio_pcm24k)
        except GcpApiError as exc:
            self._ui_queue.put(("log", f"[播报测试错误] {exc}"))

    def _run_api_self_test(self) -> None:
        if not self._ensure_api_key():
            return
        model_id = self._resolve_model_from_cfg()
        self._log(f"正在测试 {model_id} WebSocket 握手与实时翻译...")
        threading.Thread(target=self._api_self_test_worker, daemon=True).start()

    def _api_self_test_worker(self) -> None:
        res = self.gemini_client.self_test()
        self._ui_queue.put(("log", f"  WebSocket 连接: {'✓' if res.connect_ok else '✗'} {res.connect_detail}"))
        self._ui_queue.put(("log", f"  实时翻译自检: {'✓' if res.translate_ok else '✗'} {res.translate_detail}"))
        if res.all_ok:
            self._ui_queue.put(("log", "[成功] Gemini Live API 连通正常！"))

    def _log(self, msg: str) -> None:
        ts = datetime.datetime.now().strftime("%H:%M:%S")
        self.txt_log.configure(state="normal")
        self.txt_log.insert("end", f"[{ts}] {msg}\n")
        self.txt_log.see("end")
        self.txt_log.configure(state="disabled")

    def _poll_ui_queue(self) -> None:
        if self._shutting_down:
            return
        try:
            while True:
                kind, payload = self._ui_queue.get_nowait()
                if kind == "log":
                    self._log(str(payload))
                elif kind == "subtitle":
                    items = payload  # type: ignore[misc]
                    if len(items) == 4:
                        direction, orig, trans, lang_tag = items
                    else:
                        direction, orig, trans = items
                        lang_tag = ""
                    self.overlay.push_entry(direction, orig, trans, lang_tag)
                elif kind == "listen_level":
                    val = min(100, int(float(payload) * 1400))  # type: ignore[arg-type]
                    self.pb_listen["value"] = val
                elif kind == "mic_level":
                    val = min(100, int(float(payload) * 1400))  # type: ignore[arg-type]
                    self.pb_mic["value"] = val
                elif kind == "overlay_status":
                    text, color = payload  # type: ignore[misc]
                    self.overlay.set_status(text, color)
                elif kind == "refresh_status":
                    self._update_status_badge()
        except queue.Empty:
            pass
        self.root.after(40, self._poll_ui_queue)

    def _on_close(self) -> None:
        self._shutting_down = True
        save_config(self._collect_config())
        self._hotkey_watcher.stop()
        self._stop_listen()
        if self._mic_recorder.is_recording:
            self._mic_recorder.stop()
        self.listen_player.stop()
        self.overlay.destroy()
        self.root.destroy()

    def run(self) -> None:
        self.root.mainloop()


def launch() -> None:
    app = GameLingoApp()
    app.run()
