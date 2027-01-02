"""Configuration, presets, and secret-safe local persistence for GameLingo."""

from __future__ import annotations

import datetime
import json
import math
import os
import re
import shutil
import sys
import tempfile
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

CONFIG_FILENAME = "config.local.json"
_LAST_CONFIG_WARNING: str = ""

_VALID_PTT_MODES = frozenset({"toggle", "hold", "open_mic"})
_VALID_HOTKEY_SCOPES = frozenset({"speak_only", "all_voice"})
_VALID_SPEAK_SOURCE_MODES = frozenset({"auto_zh_ja_en", "zh_only"})
_VALID_SPEAK_VOICE_ENGINES = frozenset({"auto", "tts_38_lite", "tts_38_flash"})


def last_config_load_warning() -> str:
    """Return the warning recorded during the most recent load_config() call, if any."""
    return _LAST_CONFIG_WARNING

GAME_PRESETS: dict[str, list[str]] = {
    "通用 (Generic)": [
        "push/压上",
        "rotate/转点",
        "flank/包抄",
        "revive/拉我",
        "heal/打药",
        "ammo/子弹",
        "cover me/架枪",
        "trade/补枪",
        "fall back/撤退",
        "on me/在我这",
        "behind you/身后",
        "enemy spotted/发现敌人",
        "low HP/残血",
        "one shot/一丝血",
        "knocked/倒了",
        "reload/换弹",
        "smoke/封烟",
        "flash/闪光",
        "nade/雷",
        "peek/探头",
        "hold angle/架点",
        "rush/冲",
        "ping/标点",
        "sniper/狙",
        "shotgun/喷子",
        "突っ込む",
        "回復",
        "起こして",
        "ロー",
        "カバー",
    ],
}

# Pre-configured game term packs (all enabled by default; bilingual pairs help both ASR and slang translation).
GAME_TERM_PACK_META: list[tuple[str, str]] = [
    ("battlefield", "战地系列"),
    ("hunt", "猎杀对决"),
    ("valorant", "瓦洛兰特"),
]

DEFAULT_GLOSSARY_PACKS: tuple[str, ...] = tuple(code for code, _ in GAME_TERM_PACK_META)

GAME_TERM_PACKS: dict[str, list[str]] = {
    "battlefield": [
        "objective/据点",
        "capture/占点",
        "losing objective/掉点",
        "sector/防区",
        "defib/电击器",
        "medic/医疗兵",
        "medkit/医疗箱",
        "ammo crate/弹药箱",
        "spawn beacon/重生信标",
        "tank/坦克",
        "IFV/步战车",
        "chopper/武直",
        "transport heli/运输直升机",
        "jet/战机",
        "AA/防空",
        "anti-vehicle/反载具",
        "RPG",
        "C5",
        "spot/标记",
        "suppress/压制",
        "squad wipe/灭队",
        "redeploy/重新部署",
        "breakthrough/突破",
        "conquest/征服",
        "拠点",
        "蘇生",
        "戦車",
        "ヘリ",
        "ビーコン",
    ],
    "hunt": [
        "bounty/赏金",
        "clue/线索",
        "banish/放逐",
        "boss lair/Boss房",
        "compound/房区",
        "dark sight/暗视",
        "extract/撤离点",
        "hunter/猎人",
        "solo/独狼",
        "necro/死灵",
        "burn body/烧尸",
        "choke bomb/窒息弹",
        "concertina/铁丝网",
        "vitality shot/大针",
        "bleeding/流血",
        "poison/中毒",
        "on fire/着火",
        "trap/陷阱",
        "crows/惊乌鸦",
        "sound trap/触发警报",
        "wallbang/穿墙",
        "red skull/红骷髅",
        "Butcher/屠夫",
        "Spider/蜘蛛",
        "Assassin/刺客",
        "Scrapbeak/废品喙",
        "Rotjaw/大鳄鱼",
        "Hive/蜂巢",
        "Immolator/自燃怪",
        "Meathead/肉山",
        "Mosin",
        "Uppercut",
        "Dolch",
        "Romero",
        "バウンティ",
        "手がかり",
        "脱出",
        "ネクロ",
        "チョーク",
        "カラス",
    ],
    "valorant": [
        "Spike/爆能器",
        "plant/下包",
        "defuse/拆包",
        "fake defuse/假拆",
        "half/拆一半",
        "site/包点",
        "A main/A大",
        "B main/B大",
        "A short/A小",
        "B short/B小",
        "mid/中路",
        "heaven/二楼",
        "hell/二楼下",
        "CT/警家",
        "spawn/出生点",
        "walk/静步",
        "dry peek/干拉",
        "lurk/单摸",
        "retake/回防",
        "eco/经济局",
        "force buy/强起",
        "save/保枪",
        "ult/大招",
        "clutch/残局",
        "ace/五杀",
        "Operator/冥驹",
        "Vandal/狂徒",
        "Phantom/幻影",
        "Sheriff/正义",
        "Ghost/鬼魅",
        "Marshal/飞将",
        "Outlaw/莽侠",
        "Odin/奥丁",
        "Jett/捷风",
        "Reyna/芮娜",
        "Omen/幽影",
        "Clove/暮蝶",
        "Sova/猎枭",
        "Sage/贤者",
        "Cypher/零",
        "Killjoy/奇乐",
        "Iso/壹决",
        "スパイク",
        "設置",
        "解除",
        "ウルト",
        "オペ",
        "エコ",
        "リテイク",
        "ラーク",
        "ヘヴン",
        "ミッド",
    ],
}

_PHRASE_SPLIT_RE = re.compile(r"[,，;；、\r\n]+")


def parse_custom_phrases(raw: str) -> list[str]:
    """Split user-entered glossary text (comma/Chinese-comma/semicolon/newline) into deduplicated terms."""
    seen: set[str] = set()
    out: list[str] = []
    for part in _PHRASE_SPLIT_RE.split(raw or ""):
        cleaned = part.strip()
        if not cleaned:
            continue
        key = cleaned.lower()
        if key not in seen:
            seen.add(key)
            out.append(cleaned)
    return out


def format_custom_phrases(phrases: list[str]) -> str:
    """Render custom glossary list as a clean comma-separated string for the UI input."""
    return ", ".join(p.strip() for p in (phrases or []) if p and p.strip())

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
    glossary_packs: list[str] = field(default_factory=lambda: list(DEFAULT_GLOSSARY_PACKS))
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
        """Merge user custom terms (highest priority), generic terms, and enabled game packs."""
        items: list[str] = list(self.custom_phrases)
        items.extend(GAME_PRESETS.get("通用 (Generic)", []))
        for code in self.glossary_packs:
            items.extend(GAME_TERM_PACKS.get(code, []))
        seen: set[str] = set()
        merged: list[str] = []
        for item in items:
            cleaned = item.strip()
            if not cleaned:
                continue
            key = cleaned.lower()
            if key not in seen:
                seen.add(key)
                merged.append(cleaned)
        return merged[:500]


def _coerce_str(value: Any, default: str, *, strip: bool = False, non_empty: bool = False) -> str:
    if not isinstance(value, str):
        return default
    out = value.strip() if strip else value
    if non_empty and not out.strip():
        return default
    return out


def _coerce_bool(value: Any, default: bool) -> bool:
    return value if isinstance(value, bool) else default


def _coerce_float(value: Any, default: float, lo: float, hi: float) -> float:
    if isinstance(value, bool) or value is None:
        return default
    try:
        num = float(value)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(num):
        return default
    return max(lo, min(hi, num))


def _coerce_int(value: Any, default: int, lo: int, hi: int) -> int:
    if isinstance(value, bool) or value is None:
        return default
    try:
        num = float(value)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(num):
        return default
    return max(lo, min(hi, int(round(num))))


def _coerce_optional_int(value: Any, lo: int = -32768, hi: int = 32768) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(num):
        return None
    return max(lo, min(hi, int(round(num))))


def _coerce_enum(value: Any, allowed: frozenset[str], default: str) -> str:
    if isinstance(value, str):
        cleaned = value.strip()
        if cleaned in allowed:
            return cleaned
    return default


def _backup_corrupt_config(target: Path, reason: str) -> str:
    ts = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    bak_path = target.with_name(f"{target.name}.corrupt.{ts}.bak")
    counter = 1
    while bak_path.exists():
        bak_path = target.with_name(f"{target.name}.corrupt.{ts}.{counter}.bak")
        counter += 1
    try:
        shutil.copy2(target, bak_path)
        return f"配置文件 {target.name} 损坏（{reason}），已备份至 {bak_path.name} 并恢复默认配置。"
    except OSError:
        try:
            target.replace(bak_path)
            return f"配置文件 {target.name} 损坏（{reason}），已移至备份 {bak_path.name} 并恢复默认配置。"
        except OSError as bak_exc:
            return f"配置文件 {target.name} 损坏（{reason}），尝试备份失败（{bak_exc}），已恢复默认配置。"


def load_config(path: Path | None = None) -> AppConfig:
    """Load config.local.json safely with backup-on-corrupt, type coercion, and range clamping."""
    global _LAST_CONFIG_WARNING
    _LAST_CONFIG_WARNING = ""
    target = path or get_config_path()
    if not target.exists():
        return AppConfig()
    try:
        raw: Any = json.loads(target.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        _LAST_CONFIG_WARNING = _backup_corrupt_config(target, f"解析失败: {exc}")
        return AppConfig()

    if not isinstance(raw, dict):
        _LAST_CONFIG_WARNING = _backup_corrupt_config(target, f"根节点应为对象而非 {type(raw).__name__}")
        return AppConfig()

    defaults = AppConfig()
    cfg = AppConfig()

    # The Live model is locked to gemini-live-1: migrate configs saved by older versions.
    cfg.backend = "gemini_live_1"
    cfg.gcp_api_key = _coerce_str(raw.get("gcp_api_key"), defaults.gcp_api_key)
    cfg.gemini_api_key = _coerce_str(raw.get("gemini_api_key"), defaults.gemini_api_key)
    cfg.gemini_voice_name = _coerce_str(
        raw.get("gemini_voice_name"), defaults.gemini_voice_name, strip=True, non_empty=True
    )
    cfg.gemini_voice_label = _coerce_str(raw.get("gemini_voice_label"), defaults.gemini_voice_label)
    if cfg.gemini_voice_name.lower() == "replicate":
        cfg.gemini_voice_name = "Achird"
        cfg.gemini_voice_label = ""
    cfg.speak_voice_engine = _coerce_enum(
        raw.get("speak_voice_engine"), _VALID_SPEAK_VOICE_ENGINES, defaults.speak_voice_engine
    )
    cfg.speak_voice_style = _coerce_str(raw.get("speak_voice_style"), defaults.speak_voice_style)
    cfg.stt_model = _coerce_str(raw.get("stt_model"), defaults.stt_model, strip=True, non_empty=True)
    cfg.preset_name = _coerce_str(raw.get("preset_name"), defaults.preset_name, non_empty=True)

    # Normalize glossary_packs to known unique pack codes (preserving explicit [] if unchecked all).
    raw_packs = raw.get("glossary_packs")
    if isinstance(raw_packs, list):
        valid_packs = set(GAME_TERM_PACKS)
        seen_packs: set[str] = set()
        normalized_packs: list[str] = []
        for item in raw_packs:
            if isinstance(item, str) and item in valid_packs and item not in seen_packs:
                seen_packs.add(item)
                normalized_packs.append(item)
        cfg.glossary_packs = normalized_packs
    else:
        cfg.glossary_packs = list(DEFAULT_GLOSSARY_PACKS)

    raw_phrases = raw.get("custom_phrases")
    if isinstance(raw_phrases, list):
        cfg.custom_phrases = [
            item.strip() for item in raw_phrases if isinstance(item, str) and item.strip()
        ]
    else:
        cfg.custom_phrases = []

    # Incoming listen settings
    cfg.listen_source_lang = _coerce_str(
        raw.get("listen_source_lang"), defaults.listen_source_lang, strip=True, non_empty=True
    )
    cfg.listen_target_lang = _coerce_str(
        raw.get("listen_target_lang"), defaults.listen_target_lang, strip=True, non_empty=True
    )
    cfg.loopback_device_name = _coerce_str(raw.get("loopback_device_name"), defaults.loopback_device_name)
    cfg.listen_speak_enabled = _coerce_bool(raw.get("listen_speak_enabled"), defaults.listen_speak_enabled)
    cfg.listen_output_device_name = _coerce_str(
        raw.get("listen_output_device_name"), defaults.listen_output_device_name
    )
    cfg.listen_volume = _coerce_float(raw.get("listen_volume"), defaults.listen_volume, 0.1, 2.0)
    cfg.neural_vad_enabled = _coerce_bool(raw.get("neural_vad_enabled"), defaults.neural_vad_enabled)
    cfg.listen_speech_prob = _coerce_float(
        raw.get("listen_speech_prob"), defaults.listen_speech_prob, 0.10, 0.95
    )
    cfg.vad_threshold = _coerce_float(raw.get("vad_threshold"), defaults.vad_threshold, 0.001, 0.5)
    cfg.silence_ms = _coerce_int(raw.get("silence_ms"), defaults.silence_ms, 250, 2000)
    cfg.max_utterance_s = _coerce_float(raw.get("max_utterance_s"), defaults.max_utterance_s, 2.0, 60.0)
    cfg.min_speech_ms = _coerce_int(raw.get("min_speech_ms"), defaults.min_speech_ms, 50, 2000)

    # Outgoing speak settings
    cfg.speak_source_lang = _coerce_str(
        raw.get("speak_source_lang"), defaults.speak_source_lang, strip=True, non_empty=True
    )
    cfg.speak_source_mode = _coerce_enum(
        raw.get("speak_source_mode"), _VALID_SPEAK_SOURCE_MODES, defaults.speak_source_mode
    )
    cfg.speak_target_lang = _coerce_str(
        raw.get("speak_target_lang"), defaults.speak_target_lang, strip=True, non_empty=True
    )
    cfg.mic_device_name = _coerce_str(raw.get("mic_device_name"), defaults.mic_device_name)
    cfg.tts_output_device_name = _coerce_str(
        raw.get("tts_output_device_name"), defaults.tts_output_device_name
    )
    cfg.ptt_key = _coerce_str(raw.get("ptt_key"), defaults.ptt_key, strip=True, non_empty=True)
    cfg.ptt_mode = _coerce_enum(raw.get("ptt_mode"), _VALID_PTT_MODES, defaults.ptt_mode)
    cfg.hotkey_scope = _coerce_enum(raw.get("hotkey_scope"), _VALID_HOTKEY_SCOPES, defaults.hotkey_scope)
    cfg.hotkey_beep = _coerce_bool(raw.get("hotkey_beep"), defaults.hotkey_beep)
    cfg.mic_speech_prob = _coerce_float(raw.get("mic_speech_prob"), defaults.mic_speech_prob, 0.10, 0.95)
    cfg.mic_vad_threshold = _coerce_float(
        raw.get("mic_vad_threshold"), defaults.mic_vad_threshold, 0.001, 0.5
    )
    cfg.mic_silence_ms = _coerce_int(raw.get("mic_silence_ms"), defaults.mic_silence_ms, 250, 2000)
    cfg.speak_duck_during_listen = _coerce_bool(
        raw.get("speak_duck_during_listen"), defaults.speak_duck_during_listen
    )
    cfg.tts_voice_name = _coerce_str(
        raw.get("tts_voice_name"), defaults.tts_voice_name, strip=True, non_empty=True
    )
    cfg.tts_speaking_rate = _coerce_float(
        raw.get("tts_speaking_rate"), defaults.tts_speaking_rate, 0.25, 4.0
    )

    # Subtitle overlay settings
    cfg.overlay_enabled = _coerce_bool(raw.get("overlay_enabled"), defaults.overlay_enabled)
    cfg.overlay_click_through = _coerce_bool(
        raw.get("overlay_click_through"), defaults.overlay_click_through
    )
    cfg.overlay_show_original = _coerce_bool(
        raw.get("overlay_show_original"), defaults.overlay_show_original
    )
    cfg.overlay_opacity = _coerce_float(raw.get("overlay_opacity"), defaults.overlay_opacity, 0.25, 1.0)
    cfg.overlay_font_size = _coerce_int(raw.get("overlay_font_size"), defaults.overlay_font_size, 11, 32)
    cfg.overlay_max_lines = _coerce_int(raw.get("overlay_max_lines"), defaults.overlay_max_lines, 1, 8)
    cfg.overlay_auto_clear_s = _coerce_int(
        raw.get("overlay_auto_clear_s"), defaults.overlay_auto_clear_s, 0, 300
    )
    cfg.overlay_x = _coerce_optional_int(raw.get("overlay_x"))
    cfg.overlay_y = _coerce_optional_int(raw.get("overlay_y"))

    return cfg


def save_config(cfg: AppConfig, path: Path | None = None) -> Path:
    """Persist configuration atomically to config.local.json without leaving stray temp files."""
    target = path or get_config_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(asdict(cfg), ensure_ascii=False, indent=2) + "\n"
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            prefix=f".{target.name}.",
            suffix=".tmp",
            dir=str(target.parent),
            delete=False,
        ) as fh:
            tmp_path = Path(fh.name)
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        last_err: OSError | None = None
        for attempt in range(3):
            try:
                os.replace(tmp_path, target)
                tmp_path = None
                return target
            except OSError as exc:
                last_err = exc
                if attempt < 2:
                    time.sleep(0.05)
        assert last_err is not None
        raise last_err
    except Exception:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
        raise
