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
    ],
    "Hunt: Showdown 1896": [
        "bounty",
        "boss compound",
        "banish",
        "extract",
        "hunter",
        "solo",
        "trio",
        "duo",
        "revive",
        "necro",
        "choke bomb",
        "concertina",
        "dark sight",
        "clue",
        "meathead",
        "immolator",
        "hive",
        "hellhound",
        "roaming boss",
        "Rotjaw",
        "uppercut",
        "Mosin",
        "Sparks",
        "Dolch",
        "third party",
    ],
    "战术射击 FPS": [
        "A site",
        "B site",
        "mid",
        "plant",
        "defuse",
        "smoke",
        "flash",
        "molly",
        "eco",
        "save",
        "peek",
        "trade",
        "clutch",
        "tagged",
        "behind",
        "spawn",
    ],
    "合作 / MMO": [
        "aggro",
        "tank",
        "healer",
        "DPS",
        "buff",
        "debuff",
        "cooldown",
        "wipe",
        "loot",
        "boss phase",
        "stack",
        "spread out",
        "interrupt",
    ],
}

LISTEN_LANGUAGES: list[tuple[str, str]] = [
    ("英语 (en-US)", "en-US"),
    ("英语 (en-GB)", "en-GB"),
    ("日语 (ja-JP)", "ja-JP"),
    ("韩语 (ko-KR)", "ko-KR"),
    ("俄语 (ru-RU)", "ru-RU"),
    ("德语 (de-DE)", "de-DE"),
    ("法语 (fr-FR)", "fr-FR"),
    ("西班牙语 (es-ES)", "es-ES"),
]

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

PTT_KEYS: list[str] = [
    "V",
    "B",
    "G",
    "T",
    "N",
    "X",
    "Z",
    "CAPSLOCK",
    "RALT",
    "RCTRL",
    "MOUSE4",
    "MOUSE5",
    "F1",
    "F2",
    "F3",
    "F4",
    "F6",
    "F7",
    "F8",
    "F9",
    "F10",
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

    gcp_api_key: str = ""
    stt_model: str = "default"
    preset_name: str = "Hunt: Showdown 1896"
    custom_phrases: list[str] = field(default_factory=list)

    # Incoming: teammate voice -> subtitle overlay
    listen_source_lang: str = "en-US"
    listen_target_lang: str = "zh-CN"
    loopback_device_name: str = ""
    vad_threshold: float = 0.015
    silence_ms: int = 650
    max_utterance_s: float = 8.0
    min_speech_ms: int = 300

    # Outgoing: user mic (PTT) -> translated speech -> virtual mic
    speak_source_lang: str = "cmn-Hans-CN"
    speak_target_lang: str = "en"
    mic_device_name: str = ""
    tts_output_device_name: str = ""
    ptt_key: str = "V"
    ptt_mode: str = "hold"  # "hold" or "toggle"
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
        """Return API key from config or environment variable without logging it."""
        env_key = os.environ.get("GOOGLE_CLOUD_API_KEY", "").strip()
        return self.gcp_api_key.strip() or env_key

    def effective_phrases(self) -> list[str]:
        """Merge selected game preset phrases with custom user phrases (deduplicated)."""
        base = GAME_PRESETS.get(self.preset_name, [])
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
