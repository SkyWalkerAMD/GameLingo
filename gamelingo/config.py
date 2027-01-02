"""Configuration, presets, and secret-safe local persistence for GameLingo."""

from __future__ import annotations

import json
import os
import sys
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

CONFIG_FILENAME = "config.local.json"

GAME_PRESETS: dict[str, list[str]] = {
    "通用 (Generic)": [
        "push",
        "rotate",
        "flank",
        "revive",
        "heal",
        "ammo",
        "cover me",
        "fall back",
        "on me",
        "behind you",
        "enemy spotted",
        "low HP",
        "one shot",
        "reload",
        "extract",
        "bounty",
        "sniper",
        "shotgun",
        "smoke",
        "flash",
        "nade",
        "peek",
        "hold",
        "rush",
        "ping",
        "knocked",
        "downed",
        "loot",
        "boss",
        "拉我",
        "残血",
        "倒了",
        "封烟",
        "撤离",
        "架枪",
        "补枪",
        "包抄",
        "突っ込む",
        "回復",
        "起こして",
        "ロー",
    ],
}

LISTEN_LANGUAGES: list[tuple[str, str]] = [
    ("自动检测 · 1+3 推荐 (主英 + 日/韩/俄)", "auto:asia"),
    ("自动检测 · 全部 8 语 (并行2路: 英/日/韩/俄/德/法/西/意)", "auto:8"),
    ("自动检测 · 欧服 4 语 (德/法/西/意)", "auto:eu"),
    ("英语 (en-US)", "en-US"),
    ("英语 (en-GB)", "en-GB"),
    ("日语 (ja-JP)", "ja-JP"),
    ("韩语 (ko-KR)", "ko-KR"),
    ("俄语 (ru-RU)", "ru-RU"),
    ("德语 (de-DE)", "de-DE"),
    ("法语 (fr-FR)", "fr-FR"),
    ("西班牙语 (es-ES)", "es-ES"),
    ("意大利语 (it-IT)", "it-IT"),
]

# Cloud Speech-to-Text v1 allows 1 primary + up to 3 alternativeLanguageCodes per request (4 total).
# auto:8 runs two 4-language groups in parallel via ThreadPoolExecutor so all 8 are auto-detected.
AUTO_DETECT_GROUPS: dict[str, list[list[str]]] = {
    "auto:8": [
        ["en-US", "ja-JP", "ko-KR", "ru-RU"],
        ["de-DE", "fr-FR", "es-ES", "it-IT"],
    ],
    "auto:asia": [["en-US", "ja-JP", "ko-KR", "ru-RU"]],
    "auto:eu": [["de-DE", "fr-FR", "es-ES", "it-IT"]],
}

LANG_SHORT_LABELS: dict[str, str] = {
    "en": "EN",
    "ja": "JA",
    "ko": "KO",
    "ru": "RU",
    "de": "DE",
    "fr": "FR",
    "es": "ES",
    "it": "IT",
    "zh": "ZH",
}

TARGET_LANGUAGES: list[tuple[str, str]] = [
    ("简体中文 (zh-CN)", "zh-CN"),
    ("繁體中文 (zh-TW)", "zh-TW"),
    ("英语 (en)", "en"),
    ("日语 (ja)", "ja"),
]

TTS_VOICES: list[tuple[str, str]] = [
    ("en-US-Neural2-D (男声/自然)", "en-US-Neural2-D"),
    ("en-US-Neural2-J (男声/清晰)", "en-US-Neural2-J"),
    ("en-US-Neural2-F (女声/自然)", "en-US-Neural2-F"),
    ("en-US-Neural2-C (女声/明亮)", "en-US-Neural2-C"),
    ("en-US-Standard-D (男声/省额度)", "en-US-Standard-D"),
    ("en-US-Standard-C (女声/省额度)", "en-US-Standard-C"),
    ("en-GB-Neural2-B (英音男声)", "en-GB-Neural2-B"),
    ("ja-JP-Neural2-C (日语男声)", "ja-JP-Neural2-C"),
    ("ja-JP-Neural2-B (日语女声)", "ja-JP-Neural2-B"),
]

SPEAK_MODES: list[tuple[str, str]] = [
    ("按键切换开关 (按一下开/再按关)", "toggle"),
    ("按键长按开关 (按住开/松开关)", "hold"),
    ("自由麦常开 (始终自动发)", "open_mic"),
]

HOTKEY_SCOPES: list[tuple[str, str]] = [
    ("仅控制回队友语音", "speak_only"),
    ("控制全部语音 (听译+回队友)", "all_voice"),
]

# Which languages the player speaks into the mic on the outgoing (回队友) path.
SPEAK_SOURCE_MODES: list[tuple[str, str]] = [
    ("自动识别：中文翻译 · 日/英原样转述", "auto_zh_ja_en"),
    ("只说中文：全部翻译", "zh_only"),
]

PTT_KEYS: list[str] = [
    "T",
    "Y",
    "MOUSE4",
    "MOUSE5",
]

BACKENDS: list[tuple[str, str]] = [
    ("Gemini Live 1 (gemini-live-1 · 全语种/低延迟)", "gemini_live_1"),
]

GEMINI_LIVE_VOICES: list[tuple[str, str]] = [
    ("Achernar (清冷轻柔 · 白羽向)", "Achernar"),
    ("Leda (青春元气 · 鸥向)", "Leda"),
    ("Vindemiatrix (温柔软声 · 䌷向)", "Vindemiatrix"),
    ("Callirrhoe (随性自然 · 苍向)", "Callirrhoe"),
    ("Sulafat (温暖自然女声)", "Sulafat"),
    ("Zephyr (明朗清脆)", "Zephyr"),
    ("Aoede (轻松自然)", "Aoede"),
    ("Zubenelgenubi (随性休闲男声)", "Zubenelgenubi"),
    ("Achird (亲切自然男声)", "Achird"),
    ("Puck (轻快活力男声)", "Puck"),
    ("Fola (默认中性)", "Fola"),
]

STT_MODELS: list[tuple[str, str]] = [
    ("default (兼容最好)", "default"),
    ("latest_short (短句低延迟)", "latest_short"),
    ("command_and_search (简短口令)", "command_and_search"),
]


def resolve_app_dir() -> Path:
    """Return writable base directory (next to .exe when frozen, else repo root)."""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent


def get_config_path() -> Path:
    return resolve_app_dir() / CONFIG_FILENAME


@dataclass
class AppConfig:
    """Persisted user configuration for GameLingo."""

    backend: str = "gemini_live_1"  # locked to gemini-live-1; older values are migrated on load
    gcp_api_key: str = ""
    gemini_api_key: str = ""
    gemini_voice_name: str = "Achernar"
    gemini_voice_label: str = ""
    speak_voice_engine: str = "auto"  # "auto", "tts_38_lite", "tts_38_flash"
    speak_voice_style: str = (
        "soft-spoken, calm and slightly cool young teammate on voice chat, "
        "natural human pacing with subtle alertness"
    )
    stt_model: str = "default"
    preset_name: str = "通用 (Generic)"
    custom_phrases: list[str] = field(default_factory=list)

    # Incoming: teammate voice -> Chinese speech + subtitle overlay
    listen_source_lang: str = "auto:asia"
    listen_target_lang: str = "zh-CN"
    loopback_device_name: str = ""
    listen_speak_enabled: bool = True
    listen_output_device_name: str = ""
    listen_volume: float = 0.90
    neural_vad_enabled: bool = True
    listen_speech_prob: float = 0.50
    vad_threshold: float = 0.015
    silence_ms: int = 600
    max_utterance_s: float = 15.0
    min_speech_ms: int = 250

    # Outgoing: user mic (Open Mic or PTT) -> translated speech -> virtual mic
    speak_source_lang: str = "cmn-Hans-CN"
    speak_source_mode: str = "auto_zh_ja_en"  # "auto_zh_ja_en" or "zh_only"
    speak_target_lang: str = "en"
    mic_device_name: str = ""
    tts_output_device_name: str = ""
    ptt_key: str = "T"
    ptt_mode: str = "toggle"  # "toggle", "hold", or "open_mic"
    hotkey_scope: str = "speak_only"  # "speak_only" or "all_voice"
    hotkey_beep: bool = True
    mic_speech_prob: float = 0.50
    mic_vad_threshold: float = 0.022
    mic_silence_ms: int = 600
    speak_duck_during_listen: bool = True
    tts_voice_name: str = "en-US-Neural2-D"
    tts_speaking_rate: float = 1.08

    # Subtitle overlay
    overlay_enabled: bool = True
    overlay_click_through: bool = True
    overlay_show_original: bool = True
    overlay_opacity: float = 0.84
    overlay_font_size: int = 15
    overlay_max_lines: int = 4
    overlay_auto_clear_s: int = 18
    overlay_x: int | None = None
    overlay_y: int | None = None

    def effective_api_key(self) -> str:
        """Return Google Cloud API key from config or environment variable without logging it."""
        env_key = os.environ.get("GOOGLE_CLOUD_API_KEY", "").strip()
        return self.gcp_api_key.strip() or env_key

    def effective_gemini_api_key(self) -> str:
        """Return Gemini API key from config or environment variable without logging it."""
        env_key = os.environ.get("GEMINI_API_KEY", "").strip()
        return self.gemini_api_key.strip() or env_key

    def effective_phrases(self) -> list[str]:
        """Merge generic game phrases with custom user phrases (deduplicated)."""
        base = GAME_PRESETS.get("通用 (Generic)", [])
        seen: set[str] = set()
        merged: list[str] = []
        for item in list(base) + list(self.custom_phrases):
            cleaned = item.strip()
            if not cleaned:
                continue
            key = cleaned.lower()
            if key not in seen:
                seen.add(key)
                merged.append(cleaned)
        return merged[:500]


def load_config(path: Path | None = None) -> AppConfig:
    """Load config.local.json if present, ignoring unknown keys safely."""
    target = path or get_config_path()
    if not target.exists():
        return AppConfig()
    try:
        raw: dict[str, Any] = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return AppConfig()

    cfg = AppConfig()
    valid_fields = cfg.__dataclass_fields__
    for key, value in raw.items():
        if key in valid_fields:
            setattr(cfg, key, value)
    # The Live model is locked to gemini-live-1: migrate configs saved by older versions.
    cfg.backend = "gemini_live_1"
    if str(cfg.gemini_voice_name).strip().lower() == "replicate":
        cfg.gemini_voice_name = "Achird"
        cfg.gemini_voice_label = ""
    return cfg


def save_config(cfg: AppConfig, path: Path | None = None) -> Path:
    """Persist configuration atomically to config.local.json."""
    target = path or get_config_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target.with_suffix(".tmp")
    tmp_path.write_text(
        json.dumps(asdict(cfg), ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    tmp_path.replace(target)
    return target
