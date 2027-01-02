"""Interactive dark Voice Studio dialog for GameLingo (Voice Design + 2,000+ Extended Library)."""

from __future__ import annotations

import queue
import threading
import tkinter as tk
from tkinter import messagebox, ttk
from typing import Callable

from .gcp_client import GcpApiError, extract_pcm_from_wav
from .ui_scale import get_ui_scale, px
from .voices import (
    TTS_ENGINE_CHOICES,
    TTS_STYLE_PRESETS,
    VOICE_DESIGN_PRESETS,
    GeminiVoicesClient,
    VoiceProfile,
    resolve_tts_model,
)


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


class VoiceStudioDialog(tk.Toplevel):
    """Modal voice workshop for creating Summer Pockets-style voices and auditioning 2,000+ voices."""

    def __init__(
        self,
        parent: tk.Misc,
        *,
        voices_client: GeminiVoicesClient,
        current_voice_id: str,
        current_style: str,
        current_engine: str,
        on_play_preview: Callable[[bytes, int], None],
        on_apply_voice: Callable[[str, str, str, str], None],
        on_voice_deleted: Callable[[str], None] | None = None,
    ) -> None:
        super().__init__(parent)
        self.title("GameLingo 音色工坊 · 鸣濑白羽风定制 & 2,000+ 真人音色库")
        self._s = get_ui_scale(self)
        screen_w = max(640, self.winfo_screenwidth())
        screen_h = max(480, self.winfo_screenheight())
        max_w = max(500, screen_w - 60)
        max_h = max(400, screen_h - 80)
        win_w = min(px(self._s, 860), max_w)
        win_h = min(px(self._s, 640), max_h)
        min_w = min(px(self._s, 760), win_w)
        min_h = min(px(self._s, 560), win_h)
        self.geometry(f"{win_w}x{win_h}")
        self.minsize(min_w, min_h)
        self.configure(bg="#0b1120")
        self.transient(parent)  # type: ignore[arg-type]

        self._client = voices_client
        self._on_play_preview = on_play_preview
        self._on_apply_voice = on_apply_voice
        self._on_voice_deleted = on_voice_deleted
        self._q: queue.Queue[tuple[str, object]] = queue.Queue()
        self._closed = False
        self._poll_after_id: str | None = None
        self._prompted_seq = 0
        self._lib_seq = 0
        self._audition_seq = 0
        self._lib_next_page_token = ""
        self._lib_last_query: tuple[str, str, str, str] = ("en-US", "female", "all", "")
        self._prompted_voices: dict[str, VoiceProfile] = {}
        self._library_voices: dict[str, VoiceProfile] = {}

        self.var_preset = tk.StringVar(value=VOICE_DESIGN_PRESETS[0]["label"])
        self.var_name = tk.StringVar(value=VOICE_DESIGN_PRESETS[0]["display_name"])
        self.var_gender = tk.StringVar(value=VOICE_DESIGN_PRESETS[0]["gender"])
        self.var_lang = tk.StringVar(value=VOICE_DESIGN_PRESETS[0]["language_code"])
        self.var_engine = tk.StringVar(value=_code_to_label(TTS_ENGINE_CHOICES, current_engine))

        init_style_lbl = TTS_STYLE_PRESETS[0][0]
        for lbl, val in TTS_STYLE_PRESETS:
            if val == current_style:
                init_style_lbl = lbl
                break
        self.var_style_preset = tk.StringVar(value=init_style_lbl)
        self.var_style_text = tk.StringVar(value=current_style or TTS_STYLE_PRESETS[0][1])
        self.var_sample_line = tk.StringVar(value="Hey, two enemies pushing left side, watch behind you!")
        self.var_status = tk.StringVar(value=f"当前回队友音色：{current_voice_id}")

        self.var_lib_lang = tk.StringVar(value="en-US")
        self.var_lib_gender = tk.StringVar(value="female")
        self.var_lib_pitch = tk.StringVar(value="all")
        self.var_lib_search = tk.StringVar(value="")

        self.protocol("WM_DELETE_WINDOW", self._close)
        self.bind("<Destroy>", self._on_destroy)
        self._build_ui()
        self._apply_design_preset(update_style=False)
        self._refresh_prompted_async()
        self._search_library_async()
        self._poll_q()

    def _build_ui(self) -> None:
        top = ttk.Frame(self, padding=(12, 10, 12, 6))
        top.pack(fill="x")
        ttk.Label(top, text="音色工坊", style="Title.TLabel").pack(side="left")
        ttk.Label(top, textvariable=self.var_status, style="Auto.TLabel").pack(side="right")

        # Global acting style + engine bar
        bar = ttk.Labelframe(self, text="回队友发音引擎与开黑语气（所有音色共用）", padding=8)
        bar.pack(fill="x", padx=12, pady=(0, 6))
        bar.columnconfigure(1, weight=1)

        ttk.Label(bar, text="发音引擎:", style="Card.TLabel").grid(row=0, column=0, sticky="w", padx=(0, 6))
        ttk.Combobox(
            bar,
            textvariable=self.var_engine,
            values=[x[0] for x in TTS_ENGINE_CHOICES],
            state="readonly",
            width=42,
        ).grid(row=0, column=1, sticky="w")
        ttk.Label(bar, text="语气预设:", style="Card.TLabel").grid(row=0, column=2, sticky="e", padx=(12, 6))
        cb_st = ttk.Combobox(
            bar,
            textvariable=self.var_style_preset,
            values=[x[0] for x in TTS_STYLE_PRESETS],
            state="readonly",
            width=24,
        )
        cb_st.grid(row=0, column=3, sticky="e")
        cb_st.bind("<<ComboboxSelected>>", lambda _e: self._on_style_preset_changed())

        ttk.Label(bar, text="试听台词:", style="Card.TLabel").grid(row=1, column=0, sticky="w", pady=(6, 0))
        ttk.Entry(bar, textvariable=self.var_sample_line).grid(row=1, column=1, columnspan=3, sticky="ew", pady=(6, 0))

        # Tabs
        nb = ttk.Notebook(self)
        nb.pack(fill="both", expand=True, padx=12, pady=(0, 10))

        tab_design = ttk.Frame(nb, padding=10)
        tab_lib = ttk.Frame(nb, padding=10)
        nb.add(tab_design, text=" ✨ 定制角色声线 (Summer Pockets 风) ")
        nb.add(tab_lib, text=" 🎙️ 2,000+ 真人扩展音色库 ")

        self._build_design_tab(tab_design)
        self._build_library_tab(tab_lib)

    def _build_design_tab(self, parent: ttk.Frame) -> None:
        form = ttk.Labelframe(parent, text="1. 新建专属声线（Gemini Voice Design · 持久存入项目）", padding=8)
        form.pack(fill="x")
        form.columnconfigure(1, weight=1)

        ttk.Label(form, text="风格模板:", style="Card.TLabel").grid(row=0, column=0, sticky="w", padx=(0, 6))
        cb_pre = ttk.Combobox(
            form,
            textvariable=self.var_preset,
            values=[p["label"] for p in VOICE_DESIGN_PRESETS],
            state="readonly",
            width=30,
        )
        cb_pre.grid(row=0, column=1, sticky="w")
        cb_pre.bind("<<ComboboxSelected>>", lambda _e: self._apply_design_preset(update_style=True))

        meta = ttk.Frame(form, style="Card.TFrame")
        meta.grid(row=0, column=2, sticky="e")
        ttk.Label(meta, text="语言:", style="Card.TLabel").pack(side="left", padx=(8, 4))
        ttk.Combobox(meta, textvariable=self.var_lang, values=["en-US", "en-GB", "ja-JP", "zh-CN"], state="readonly", width=7).pack(side="left")
        ttk.Label(meta, text="性别:", style="Card.TLabel").pack(side="left", padx=(8, 4))
        ttk.Combobox(meta, textvariable=self.var_gender, values=["female", "male", "neutral"], state="readonly", width=7).pack(side="left")

        ttk.Label(form, text="音色名称:", style="Card.TLabel").grid(row=1, column=0, sticky="w", pady=(6, 0))
        ttk.Entry(form, textvariable=self.var_name).grid(row=1, column=1, columnspan=2, sticky="ew", pady=(6, 0))

        ttk.Label(form, text="声线特征:", style="Card.TLabel").grid(row=2, column=0, sticky="nw", pady=(6, 0))
        self.txt_prompt = tk.Text(
            form,
            height=3,
            bg="#0f172a",
            fg="#f8fafc",
            insertbackground="#f8fafc",
            font=("Microsoft YaHei UI", 9),
            wrap="word",
            relief="flat",
        )
        self.txt_prompt.grid(row=2, column=1, columnspan=2, sticky="ew", pady=(6, 0))

        btns = ttk.Frame(form, style="Card.TFrame")
        btns.grid(row=3, column=0, columnspan=3, sticky="ew", pady=(8, 0))
        self.btn_create = ttk.Button(
            btns,
            text="✨ 生成声线并耳机试听",
            style="Primary.TButton",
            command=self._create_voice_async,
        )
        self.btn_create.pack(side="left")
        ttk.Label(
            btns,
            text="  提示：生成后自动存入你的 Gemini 项目（1年未用才过期），可在下方随时切换/试听。",
            style="Muted.TLabel",
        ).pack(side="left")

        saved = ttk.Labelframe(parent, text="2. 我的已存定制声线（选中后可耳机试听或设为回队友）", padding=8)
        saved.pack(fill="both", expand=True, pady=(8, 0))

        cols = ("id", "name", "lang", "desc")
        self.tv_prompted = ttk.Treeview(saved, columns=cols, show="headings", height=7)
        self.tv_prompted.heading("id", text="Voice ID")
        self.tv_prompted.heading("name", text="名称")
        self.tv_prompted.heading("lang", text="语言")
        self.tv_prompted.heading("desc", text="说明")
        self.tv_prompted.column("id", width=px(self._s, 180), anchor="w")
        self.tv_prompted.column("name", width=px(self._s, 170), anchor="w")
        self.tv_prompted.column("lang", width=px(self._s, 65), anchor="center")
        self.tv_prompted.column("desc", width=px(self._s, 310), anchor="w")
        self.tv_prompted.pack(fill="both", expand=True)

        pbtns = ttk.Frame(saved, style="Card.TFrame")
        pbtns.pack(fill="x", pady=(6, 0))
        ttk.Button(pbtns, text="刷新列表", command=self._refresh_prompted_async).pack(side="left", padx=(0, 6))
        ttk.Button(pbtns, text="🎧 用战术台词试听", style="Accent.TButton", command=lambda: self._audition_selected(self.tv_prompted)).pack(side="left", padx=(0, 6))
        ttk.Button(pbtns, text="✓ 设为回队友音色", style="Primary.TButton", command=lambda: self._apply_selected(self.tv_prompted, self._prompted_voices)).pack(side="left", padx=(0, 6))
        ttk.Button(pbtns, text="删除选中", style="Danger.TButton", command=self._delete_selected_prompted).pack(side="right")

    def _build_library_tab(self, parent: ttk.Frame) -> None:
        flt = ttk.Frame(parent, style="Card.TFrame", padding=6)
        flt.pack(fill="x")
        ttk.Label(flt, text="语言:", style="Card.TLabel").pack(side="left", padx=(0, 4))
        ttk.Combobox(flt, textvariable=self.var_lib_lang, values=["en-US", "en-GB", "ja-JP", "zh-CN", "all"], state="readonly", width=7).pack(side="left", padx=(0, 8))
        ttk.Label(flt, text="性别:", style="Card.TLabel").pack(side="left", padx=(0, 4))
        ttk.Combobox(flt, textvariable=self.var_lib_gender, values=["female", "male", "neutral", "all"], state="readonly", width=7).pack(side="left", padx=(0, 8))
        ttk.Label(flt, text="音调:", style="Card.TLabel").pack(side="left", padx=(0, 4))
        ttk.Combobox(flt, textvariable=self.var_lib_pitch, values=["all", "high", "medium", "low"], state="readonly", width=7).pack(side="left", padx=(0, 8))
        ttk.Label(flt, text="关键词:", style="Card.TLabel").pack(side="left", padx=(0, 4))
        ent = ttk.Entry(flt, textvariable=self.var_lib_search, width=18)
        ent.pack(side="left", fill="x", expand=True, padx=(0, 8))
        ent.bind("<Return>", lambda _e: self._search_library_async())
        ttk.Button(flt, text="搜索音色库", style="Accent.TButton", command=self._search_library_async).pack(side="right")

        cols = ("id", "name", "pitch", "persona", "desc")
        self.tv_lib = ttk.Treeview(parent, columns=cols, show="headings", height=13)
        self.tv_lib.heading("id", text="Voice ID")
        self.tv_lib.heading("name", text="名称")
        self.tv_lib.heading("pitch", text="音调")
        self.tv_lib.heading("persona", text="人设")
        self.tv_lib.heading("desc", text="描述")
        self.tv_lib.column("id", width=px(self._s, 130), anchor="w")
        self.tv_lib.column("name", width=px(self._s, 120), anchor="w")
        self.tv_lib.column("pitch", width=px(self._s, 60), anchor="center")
        self.tv_lib.column("persona", width=px(self._s, 140), anchor="w")
        self.tv_lib.column("desc", width=px(self._s, 290), anchor="w")
        self.tv_lib.pack(fill="both", expand=True, pady=(6, 0))

        lbtns = ttk.Frame(parent, style="Card.TFrame")
        lbtns.pack(fill="x", pady=(6, 0))
        ttk.Button(lbtns, text="🎧 耳机试听选中音色", style="Accent.TButton", command=lambda: self._audition_selected(self.tv_lib)).pack(side="left", padx=(0, 6))
        ttk.Button(lbtns, text="✓ 设为回队友音色", style="Primary.TButton", command=lambda: self._apply_selected(self.tv_lib, self._library_voices)).pack(side="left", padx=(0, 6))
        self.btn_lib_more = ttk.Button(
            lbtns,
            text="加载更多",
            command=self._load_more_library_async,
            state="disabled",
        )
        self.btn_lib_more.pack(side="right")
        ttk.Label(lbtns, text="  预设音色支持 Live 亚秒直连，也可切 3.8 TTS 引擎增强语气。", style="Muted.TLabel").pack(side="left")

    def _apply_design_preset(self, *, update_style: bool = True) -> None:
        lbl = self.var_preset.get()
        preset = next((p for p in VOICE_DESIGN_PRESETS if p["label"] == lbl), VOICE_DESIGN_PRESETS[0])
        self.var_name.set(preset["display_name"])
        self.var_gender.set(preset["gender"])
        self.var_lang.set(preset["language_code"])
        self.txt_prompt.delete("1.0", "end")
        self.txt_prompt.insert("1.0", preset["prompt"])
        if update_style:
            self.var_style_text.set(preset["style"])

    def _on_style_preset_changed(self) -> None:
        lbl = self.var_style_preset.get()
        for name, text in TTS_STYLE_PRESETS:
            if name == lbl:
                self.var_style_text.set(text)
                break

    def _selected_id(self, tv: ttk.Treeview) -> str:
        sel = tv.selection()
        if not sel:
            return ""
        vals = tv.item(sel[0], "values")
        return str(vals[0]) if vals else ""

    def _refresh_prompted_async(self) -> None:
        self._prompted_seq += 1
        seq = self._prompted_seq
        self.var_status.set("正在拉取你的定制声线...")

        def _work() -> None:
            try:
                items = self._client.list_voices(voice_type="prompted", page_size=100)
                self._q.put(("prompted_list", (seq, items)))
            except Exception as exc:
                self._q.put(("err_seq", ("prompted", seq, str(exc))))

        threading.Thread(target=_work, daemon=True).start()

    def _search_library_async(self, *, append: bool = False) -> None:
        self._lib_seq += 1
        seq = self._lib_seq
        if append:
            page_token = self._lib_next_page_token
            if not page_token:
                return
            lang, gender, pitch, search = self._lib_last_query
            self.var_status.set("正在加载更多音色...")
        else:
            lang = self.var_lib_lang.get()
            gender = self.var_lib_gender.get()
            pitch = self.var_lib_pitch.get()
            search = self.var_lib_search.get().strip()
            self._lib_last_query = (lang, gender, pitch, search)
            self._lib_next_page_token = ""
            page_token = ""
            self.var_status.set("正在查询 2,000+ 真人扩展音色库...")
        if hasattr(self, "btn_lib_more"):
            self.btn_lib_more.configure(state="disabled")

        def _work() -> None:
            try:
                items, next_token = self._client.list_voices_page(
                    voice_type="prebuilt",
                    language_code=lang,
                    gender=gender,
                    pitch=pitch,
                    search=search,
                    page_size=120,
                    page_token=page_token,
                )
                self._q.put(("lib_list", (seq, append, items, next_token)))
            except Exception as exc:
                self._q.put(("err_seq", ("lib", seq, str(exc))))

        threading.Thread(target=_work, daemon=True).start()

    def _load_more_library_async(self) -> None:
        if not self._lib_next_page_token:
            return
        self._search_library_async(append=True)

    def _create_voice_async(self) -> None:
        name = self.var_name.get().strip()
        prompt = self.txt_prompt.get("1.0", "end").strip()
        gender = self.var_gender.get().strip()
        lang = self.var_lang.get().strip()
        self.btn_create.configure(state="disabled")
        self.var_status.set(f"正在生成定制声线「{name}」...")

        def _work() -> None:
            try:
                vp = self._client.create_designed_voice(
                    display_name=name,
                    prompt=prompt,
                    gender=gender,
                    language_code=lang,
                )
                self._q.put(("created", vp))
                if not self._closed and vp.sample_wav_bytes:
                    pcm, sr, _ch = extract_pcm_from_wav(vp.sample_wav_bytes)
                    if not self._closed and pcm:
                        self._on_play_preview(pcm, sr)
            except Exception as exc:
                self._q.put(("err", str(exc)))
            finally:
                self._q.put(("enable_create", None))

        threading.Thread(target=_work, daemon=True).start()

    def _audition_selected(self, tv: ttk.Treeview) -> None:
        vid = self._selected_id(tv)
        if not vid:
            messagebox.showinfo("提示", "请先在列表中选中一个音色。", parent=self)
            return
        self._audition_seq += 1
        seq = self._audition_seq
        text = self.var_sample_line.get().strip() or "Hey, two enemies pushing left side, watch behind you!"
        engine = _label_to_code(TTS_ENGINE_CHOICES, self.var_engine.get(), "auto")
        model = resolve_tts_model(engine)
        style = self.var_style_text.get().strip()
        self.var_status.set(f"正在通过耳机试听 {vid} ...")

        def _work() -> None:
            try:
                pcm24k = self._client.stream_tts_pcm24k(
                    text,
                    vid,
                    model=model,
                    style=style,
                )
                if self._closed or seq != self._audition_seq:
                    return
                if pcm24k:
                    self._on_play_preview(pcm24k, 24000)
                if not self._closed and seq == self._audition_seq:
                    self._q.put(("status_seq", ("audition", seq, f"试听完成：{vid}")))
            except Exception as exc:
                self._q.put(("err_seq", ("audition", seq, str(exc))))

        threading.Thread(target=_work, daemon=True).start()

    def _apply_selected(self, tv: ttk.Treeview, store: dict[str, VoiceProfile]) -> None:
        vid = self._selected_id(tv)
        if not vid:
            messagebox.showinfo("提示", "请先在列表中选中一个音色。", parent=self)
            return
        vp = store.get(vid)
        display = vp.display_name if vp else vid
        engine = _label_to_code(TTS_ENGINE_CHOICES, self.var_engine.get(), "auto")
        style = self.var_style_text.get().strip()
        self._on_apply_voice(vid, display, engine, style)
        self.var_status.set(f"✓ 已应用回队友音色：{display} ({vid})")

    def _delete_selected_prompted(self) -> None:
        vid = self._selected_id(self.tv_prompted)
        if not vid:
            return
        if not messagebox.askyesno("确认删除", f"确定从项目中删除定制声线 {vid} 吗？", parent=self):
            return
        self.var_status.set(f"正在删除 {vid} ...")

        def _work() -> None:
            try:
                self._client.delete_voice(vid)
                self._q.put(("deleted", vid))
            except Exception as exc:
                self._q.put(("err", str(exc)))

        threading.Thread(target=_work, daemon=True).start()

    def _poll_q(self) -> None:
        self._poll_after_id = None
        if self._closed:
            return
        try:
            if not self.winfo_exists():
                self._closed = True
                return
        except tk.TclError:
            self._closed = True
            return
        try:
            while True:
                kind, payload = self._q.get_nowait()
                if kind == "status":
                    self.var_status.set(str(payload))
                elif kind == "status_seq":
                    scope, seq, msg = payload  # type: ignore[misc]
                    if scope == "audition" and seq != self._audition_seq:
                        continue
                    self.var_status.set(str(msg))
                elif kind == "err":
                    self.var_status.set(f"错误：{payload}")
                elif kind == "err_seq":
                    scope, seq, msg = payload  # type: ignore[misc]
                    if scope == "prompted" and seq != self._prompted_seq:
                        continue
                    if scope == "lib":
                        if seq != self._lib_seq:
                            continue
                        if hasattr(self, "btn_lib_more"):
                            self.btn_lib_more.configure(
                                state="normal" if self._lib_next_page_token else "disabled"
                            )
                    if scope == "audition" and seq != self._audition_seq:
                        continue
                    self.var_status.set(f"错误：{msg}")
                elif kind == "enable_create":
                    self.btn_create.configure(state="normal")
                elif kind == "prompted_list":
                    seq, items = payload  # type: ignore[misc]
                    if seq != self._prompted_seq:
                        continue
                    self._prompted_voices = {v.voice_id: v for v in items}
                    for row in self.tv_prompted.get_children():
                        self.tv_prompted.delete(row)
                    for v in items:
                        self.tv_prompted.insert(
                            "",
                            "end",
                            values=(v.voice_id, v.display_name, v.language_code, v.description or "Voice Design 定制"),
                        )
                    self.var_status.set(f"已加载 {len(items)} 个定制声线")
                elif kind == "lib_list":
                    seq, append, items_l, next_token = payload  # type: ignore[misc]
                    if seq != self._lib_seq:
                        continue
                    if not append:
                        self._library_voices = {}
                        for row in self.tv_lib.get_children():
                            self.tv_lib.delete(row)
                    for v in items_l:
                        if v.voice_id not in self._library_voices:
                            self._library_voices[v.voice_id] = v
                            self.tv_lib.insert(
                                "",
                                "end",
                                values=(v.voice_id, v.display_name, v.pitch, v.persona, v.description),
                            )
                    self._lib_next_page_token = next_token
                    if hasattr(self, "btn_lib_more"):
                        self.btn_lib_more.configure(state="normal" if next_token else "disabled")
                    more_hint = "（可点加载更多）" if next_token else ""
                    self.var_status.set(f"音色库已加载 {len(self._library_voices)} 个真人音色{more_hint}")
                elif kind == "created":
                    vp: VoiceProfile = payload  # type: ignore[assignment]
                    self.var_status.set(f"✨ 已生成并试听：{vp.display_name} ({vp.voice_id})")
                    self._refresh_prompted_async()
                elif kind == "deleted":
                    vid_del = str(payload)
                    self.var_status.set(f"已删除：{vid_del}")
                    if self._on_voice_deleted is not None:
                        self._on_voice_deleted(vid_del)
                    self._refresh_prompted_async()
        except queue.Empty:
            pass
        if not self._closed:
            try:
                self._poll_after_id = self.after(40, self._poll_q)
            except tk.TclError:
                self._closed = True

    def _cancel_poll(self) -> None:
        after_id = self._poll_after_id
        self._poll_after_id = None
        if after_id is not None:
            try:
                self.after_cancel(after_id)
            except tk.TclError:
                pass

    def _on_destroy(self, event: tk.Event) -> None:
        if event.widget is not self:
            return
        self._closed = True
        self._cancel_poll()

    def close(self) -> None:
        self._close()

    def _close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._cancel_poll()
        try:
            if self.winfo_exists():
                self.destroy()
        except tk.TclError:
            pass
