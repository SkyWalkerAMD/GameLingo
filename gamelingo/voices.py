"""Gemini v1beta Voices API (Extended Voice Library + Voice Design) and 3.8 Streaming TTS client.

Supports:
- Browsing & searching 2,000+ prebuilt voices (`GET /v1beta/voices?type=prebuilt`)
- Listing, creating, and deleting custom Voice Design personas (`POST/GET/DELETE /v1beta/voices`)
- Low-latency streaming 24 kHz raw PCM16 (`audio/l16`) synthesis via `gemini-3.8-flash-lite-tts`
  or `gemini-3.8-flash-tts` with turn-level `speech_metadata.style` acting directions.

Security notes:
- Sends the Gemini API key strictly in the `x-goog-api-key` HTTP header.
- Redacts the API key from all raised exception messages.
"""

from __future__ import annotations

import base64
import binascii
import json
import threading
from dataclasses import dataclass
from typing import Any, Callable
from urllib.parse import quote

import requests

from .gcp_client import GcpApiError, redact_secret

API_BASE = "https://generativelanguage.googleapis.com/v1beta"
VOICES_URL = f"{API_BASE}/voices"
INTERACTIONS_URL = f"{API_BASE}/interactions"

# Curated Summer Pockets-inspired Voice Design archetypes (pure vocal acoustics, zero IP names in API prompt)
VOICE_DESIGN_PRESETS: list[dict[str, str]] = [
    {
        "label": "鸣濑白羽风 (Shiroha · 清冷轻柔)",
        "display_name": "Shiroha Style (Soft Cool)",
        "gender": "female",
        "language_code": "en-US",
        "prompt": (
            "A young adult woman in her early 20s with a delicate, crystal-clear, soft-spoken voice, "
            "slightly cool and reserved yet gently warm underneath, light airy timbre and calm natural conversational cadence."
        ),
        "style": "soft-spoken, calm and slightly cool teammate on voice chat, natural human pacing with subtle alertness",
    },
    {
        "label": "空门苍风 (Ao · 慵懒俏皮)",
        "display_name": "Ao Style (Relaxed Witty)",
        "gender": "female",
        "language_code": "en-US",
        "prompt": (
            "A young adult woman in her early 20s with a smooth, slightly husky, laid-back voice, "
            "relaxed and playfully witty yet confident, speaking with an easygoing conversational rhythm."
        ),
        "style": "relaxed, casual and slightly playful teammate on voice chat, effortless natural human delivery",
    },
    {
        "label": "久岛鸥风 (Kamome · 爽朗元气)",
        "display_name": "Kamome Style (Bright Lively)",
        "gender": "female",
        "language_code": "en-US",
        "prompt": (
            "A bright, spirited young adult woman in her early 20s with a clear, crisp, energetic voice, "
            "lively and upbeat with warm natural inflection and spontaneous friendly cadence."
        ),
        "style": "bright, lively and friendly teammate on game voice chat, natural spontaneous human energy",
    },
    {
        "label": "䌷文德斯风 (Tsumugi · 软萌轻甜)",
        "display_name": "Tsumugi Style (Sweet Gentle)",
        "gender": "female",
        "language_code": "en-US",
        "prompt": (
            "A gentle, warm-hearted young adult woman in her early 20s with a sweet, melodic, higher-pitched clear voice, "
            "tender and earnest with soft vocal texture and polite conversational inflection."
        ),
        "style": "gentle, sweet and earnest teammate on voice chat, soft warm human cadence",
    },
]

TTS_STYLE_PRESETS: list[tuple[str, str]] = [
    (
        "白羽清冷 (轻柔冷静报点)",
        "soft-spoken, calm and slightly cool young teammate on voice chat, natural human pacing with subtle alertness",
    ),
    (
        "自然开黑 (真人闲聊语气)",
        "natural casual teammate on game voice chat, relaxed yet alert, authentic human cadence, not robotic",
    ),
    (
        "交火微急 (紧张临场感)",
        "alert and slightly urgent teammate calling out enemies in combat, natural human breath and rhythm",
    ),
    (
        "轻松朋友 (温暖随性)",
        "warm, easygoing and friendly gamer chatting with squadmates, natural conversational flow",
    ),
]

TTS_ENGINE_CHOICES: list[tuple[str, str]] = [
    ("自动 (定制声线用 3.8 TTS · 预设用 Live 直连)", "auto"),
    ("Gemini 3.8 Flash-Lite TTS (全音色高自然度流式)", "tts_38_lite"),
    ("Gemini 3.8 Flash TTS (最高表现力 · 略慢)", "tts_38_flash"),
]


@dataclass(frozen=True)
class VoiceProfile:
    voice_id: str
    display_name: str
    voice_type: str = "prebuilt"
    language_code: str = ""
    gender: str = ""
    pitch: str = ""
    persona: str = ""
    description: str = ""
    sample_wav_bytes: bytes = b""


def is_custom_voice_id(voice_id: str) -> bool:
    """Return True if voice_id is a Voices API designed/replicated resource ID."""
    v = (voice_id or "").strip().lower()
    return v.startswith("voice_") or v.startswith("voicekey_")


def should_use_expressive_tts(voice_id: str, engine_mode: str) -> bool:
    """Decide whether outgoing speech should synthesize via Gemini 3.8 TTS instead of Live audio."""
    if (voice_id or "").strip().lower() == "replicate":
        return False
    if is_custom_voice_id(voice_id):
        return True
    return engine_mode in ("tts_38_lite", "tts_38_flash")


def resolve_tts_model(engine_mode: str) -> str:
    if engine_mode == "tts_38_flash":
        return "gemini-3.8-flash-tts"
    return "gemini-3.8-flash-lite-tts"


def _strip_leading_zero_pcm(chunk: bytes) -> bytes:
    if len(chunk) <= 4 and all(b == 0 for b in chunk):
        return b""
    return chunk


def _parse_voice_item(item: dict[str, Any]) -> VoiceProfile:
    sample_raw = b""
    sample_obj = item.get("sampleAudio") or item.get("sample_audio")
    if isinstance(sample_obj, dict) and sample_obj.get("data"):
        try:
            sample_raw = base64.b64decode(str(sample_obj["data"]))
        except Exception:
            sample_raw = b""

    return VoiceProfile(
        voice_id=str(item.get("id") or item.get("name") or "").strip(),
        display_name=str(item.get("displayName") or item.get("display_name") or item.get("id") or "").strip(),
        voice_type=str(item.get("type") or "prebuilt").strip().lower(),
        language_code=str(item.get("languageCode") or item.get("language_code") or "").strip(),
        gender=str(item.get("gender") or "").strip().lower(),
        pitch=str(item.get("pitch") or "").strip().lower(),
        persona=str(item.get("persona") or "").strip(),
        description=str(item.get("description") or "").strip(),
        sample_wav_bytes=sample_raw,
    )


def build_tts_interaction_payload(
    text: str,
    voice_id: str,
    *,
    model: str = "gemini-3.8-flash-lite-tts",
    style: str = "",
    stream: bool = True,
) -> dict[str, Any]:
    """Build v1beta /interactions payload for Gemini 3.8 TTS."""
    content_item: dict[str, Any] = {
        "type": "text",
        "text": text.strip(),
    }
    if style.strip():
        content_item["annotations"] = [
            {
                "type": "speech_metadata",
                "style": style.strip(),
            }
        ]
    return {
        "model": model,
        "store": False,
        "input": [
            {
                "type": "user_input",
                "content": [content_item],
            }
        ],
        "response_format": {
            "type": "audio",
            "mime_type": "audio/l16",
            "sample_rate": 24000,
        },
        "generation_config": {
            "speech_config": [
                {"voice": voice_id.strip()},
            ]
        },
        "stream": bool(stream),
    }


def parse_sse_audio_delta(raw_line: str) -> bytes:
    """Extract decoded PCM16 bytes from one SSE `data:` line of /v1beta/interactions stream."""
    line = (raw_line or "").strip()
    if not line.startswith("data:"):
        return b""
    payload = line[5:].strip()
    if not payload or payload == "[DONE]":
        return b""
    try:
        obj = json.loads(payload)
    except json.JSONDecodeError:
        return b""
    if not isinstance(obj, dict):
        return b""
    if obj.get("error"):
        raise GcpApiError(str(obj["error"]))
    et = obj.get("event_type") or obj.get("eventType")
    interaction_obj = obj.get("interaction")
    status = obj.get("status")
    if status is None and isinstance(interaction_obj, dict):
        status = interaction_obj.get("status")
    if et in ("interaction.status_update", "interaction.completed", "error") and status == "failed":
        detail = (
            obj.get("message")
            or obj.get("status_message")
            or (interaction_obj.get("error") if isinstance(interaction_obj, dict) else None)
            or "Gemini 3.8 TTS 合成失败 (status=failed)"
        )
        raise GcpApiError(str(detail))
    if et != "step.delta":
        return b""
    delta = obj.get("delta")
    if isinstance(delta, dict) and delta.get("type") == "audio" and delta.get("data"):
        try:
            raw = base64.b64decode(str(delta["data"]))
        except (ValueError, binascii.Error):
            return b""
        raw = _strip_leading_zero_pcm(raw)
        even_len = len(raw) & ~1
        return raw[:even_len] if even_len else b""
    return b""


class GeminiVoicesClient:
    """REST client for Gemini Voices API and streaming Gemini 3.8 TTS."""

    def __init__(self, api_key: str, timeout_s: float = 25.0) -> None:
        self._api_key = (api_key or "").strip()
        self._timeout_s = timeout_s
        self._local = threading.local()
        self._sessions_lock = threading.Lock()
        self._all_sessions: list[requests.Session] = []
        self._session_gen = 0

    @property
    def _session(self) -> requests.Session:
        sess = getattr(self._local, "session", None)
        gen = getattr(self._local, "session_gen", -1)
        if sess is None or gen != self._session_gen:
            sess = requests.Session()
            self._local.session = sess
            self._local.session_gen = self._session_gen
            with self._sessions_lock:
                self._all_sessions.append(sess)
        return sess

    def close(self) -> None:
        with self._sessions_lock:
            self._session_gen += 1
            sessions = list(self._all_sessions)
            self._all_sessions.clear()
        for sess in sessions:
            try:
                sess.close()
            except Exception:
                pass

    def set_api_key(self, api_key: str) -> None:
        self._api_key = (api_key or "").strip()

    def _headers(self, *, json_body: bool = False) -> dict[str, str]:
        if not self._api_key:
            raise GcpApiError("尚未填写 Gemini API Key。")
        h = {"x-goog-api-key": self._api_key}
        if json_body:
            h["Content-Type"] = "application/json"
        return h

    def _raise_http_error(self, resp: requests.Response, action: str) -> None:
        try:
            body = resp.json()
            if isinstance(body, dict) and isinstance(body.get("error"), dict):
                detail = body["error"].get("message") or resp.text
            elif isinstance(body, dict) and body.get("error"):
                detail = body["error"]
            else:
                detail = resp.text
        except Exception:
            detail = resp.text
        detail_s = str(detail)[:300]
        safe = redact_secret(f"{action} HTTP {resp.status_code}: {detail_s}", self._api_key)
        raise GcpApiError(safe)

    def list_voices_page(
        self,
        *,
        voice_type: str = "prebuilt",
        language_code: str = "",
        gender: str = "",
        pitch: str = "",
        search: str = "",
        page_size: int = 80,
        page_token: str = "",
    ) -> tuple[list[VoiceProfile], str]:
        params: dict[str, Any] = {"page_size": max(1, min(500, int(page_size)))}
        if voice_type:
            params["type"] = voice_type
        if language_code and language_code != "all":
            params["language_code"] = language_code
        if gender and gender != "all":
            params["gender"] = gender
        if pitch and pitch != "all":
            params["pitch"] = pitch
        if search.strip():
            params["search"] = search.strip()
        if (page_token or "").strip():
            params["page_token"] = page_token.strip()

        try:
            resp = self._session.get(
                VOICES_URL,
                headers=self._headers(),
                params=params,
                timeout=(5.0, self._timeout_s),
            )
        except requests.RequestException as exc:
            raise GcpApiError(redact_secret(f"获取音色库失败：{exc}", self._api_key)) from None

        if resp.status_code != 200:
            self._raise_http_error(resp, "音色库查询")
        try:
            data = resp.json()
        except ValueError:
            raise GcpApiError("音色库查询返回了非 JSON 响应。") from None
        if not isinstance(data, dict):
            raise GcpApiError("音色库查询返回了异常响应格式。")
        voices = [_parse_voice_item(v) for v in (data.get("voices") or []) if isinstance(v, dict)]
        next_token = str(data.get("nextPageToken") or data.get("next_page_token") or "").strip()
        return voices, next_token

    def list_voices(
        self,
        *,
        voice_type: str = "prebuilt",
        language_code: str = "",
        gender: str = "",
        pitch: str = "",
        search: str = "",
        page_size: int = 80,
    ) -> list[VoiceProfile]:
        voices, _next_token = self.list_voices_page(
            voice_type=voice_type,
            language_code=language_code,
            gender=gender,
            pitch=pitch,
            search=search,
            page_size=page_size,
        )
        return voices

    def create_designed_voice(
        self,
        *,
        display_name: str,
        prompt: str,
        gender: str = "female",
        language_code: str = "en-US",
        model: str = "",
    ) -> VoiceProfile:
        if not prompt.strip():
            raise GcpApiError("请填写声线描述提示词。")
        voice_obj: dict[str, Any] = {
            "type": "prompted",
            "display_name": display_name.strip() or "Custom GameLingo Voice",
            "gender": gender.strip().lower() or "female",
            "language_code": language_code.strip() or "en-US",
            "prompted": {
                "input": prompt.strip(),
            },
        }
        if model.strip():
            voice_obj["model"] = model.strip()
        payload = {
            "store": True,
            "voice": voice_obj,
        }
        try:
            resp = self._session.post(
                VOICES_URL,
                headers=self._headers(json_body=True),
                json=payload,
                timeout=(5.0, 45.0),
            )
        except requests.RequestException as exc:
            raise GcpApiError(redact_secret(f"创建定制声线失败：{exc}", self._api_key)) from None

        if resp.status_code not in (200, 201):
            self._raise_http_error(resp, "Voice Design 创建")
        try:
            data = resp.json()
        except ValueError:
            raise GcpApiError("Voice Design 创建返回了非 JSON 响应。") from None
        if not isinstance(data, dict):
            raise GcpApiError("Voice Design 创建返回了异常响应格式。")
        return _parse_voice_item(data)

    def delete_voice(self, voice_id: str) -> None:
        vid = (voice_id or "").strip()
        if vid.startswith("voices/"):
            vid = vid[len("voices/") :].strip()
        if not vid:
            return
        encoded_vid = quote(vid, safe="")
        try:
            resp = self._session.delete(
                f"{VOICES_URL}/{encoded_vid}",
                headers=self._headers(),
                timeout=(5.0, self._timeout_s),
            )
        except requests.RequestException as exc:
            raise GcpApiError(redact_secret(f"删除音色失败：{exc}", self._api_key)) from None
        if resp.status_code not in (200, 204):
            self._raise_http_error(resp, "删除音色")

    def stream_tts_pcm24k(
        self,
        text: str,
        voice_id: str,
        *,
        model: str = "gemini-3.8-flash-lite-tts",
        style: str = "",
        on_chunk: Callable[[bytes], None] | None = None,
        on_done: Callable[[], None] | None = None,
    ) -> bytes:
        """Stream 24 kHz mono PCM16 audio via /v1beta/interactions and invoke on_chunk live."""
        cleaned = text.strip()
        if not cleaned:
            return b""
        payload = build_tts_interaction_payload(
            cleaned,
            voice_id,
            model=model,
            style=style,
            stream=True,
        )
        collected = bytearray()
        try:
            with self._session.post(
                INTERACTIONS_URL,
                headers=self._headers(json_body=True),
                json=payload,
                stream=True,
                timeout=(5.0, self._timeout_s),
            ) as resp:
                if resp.status_code != 200:
                    self._raise_http_error(resp, "Gemini 3.8 TTS 流式合成")
                for line in resp.iter_lines(decode_unicode=True):
                    if not line:
                        continue
                    try:
                        chunk = parse_sse_audio_delta(line)
                    except GcpApiError as exc:
                        raise GcpApiError(redact_secret(str(exc), self._api_key)) from None
                    if chunk:
                        collected.extend(chunk)
                        if on_chunk is not None:
                            on_chunk(chunk)
        except GcpApiError:
            raise
        except UnicodeDecodeError as exc:
            raise GcpApiError(
                redact_secret(f"Gemini 3.8 TTS 响应解码失败：{exc}", self._api_key)
            ) from None
        except requests.RequestException as exc:
            raise GcpApiError(
                redact_secret(f"Gemini 3.8 TTS 网络错误：{exc}", self._api_key)
            ) from None
        finally:
            if on_done is not None:
                on_done()
        return bytes(collected)
