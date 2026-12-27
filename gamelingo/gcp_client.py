"""Google Cloud REST client (Speech-to-Text v1, Translation v2, Text-to-Speech v1).

Security notes:
- Sends the API key strictly in the `X-Goog-Api-Key` HTTP header (never in URLs).
- Redacts the API key string from all raised exception messages.
"""

from __future__ import annotations

import base64
import html
import io
import wave
from dataclasses import dataclass
from typing import Any

import requests

STT_ENDPOINT = "https://speech.googleapis.com/v1/speech:recognize"
TRANSLATE_ENDPOINT = "https://translation.googleapis.com/language/translate/v2"
TTS_ENDPOINT = "https://texttospeech.googleapis.com/v1/text:synthesize"


class GcpApiError(RuntimeError):
    """Sanitized Google Cloud API error that never leaks the API key."""


@dataclass
class SelfTestResult:
    translate_ok: bool = False
    translate_detail: str = ""
    tts_ok: bool = False
    tts_detail: str = ""
    stt_ok: bool = False
    stt_detail: str = ""

    @property
    def all_ok(self) -> bool:
        return self.translate_ok and self.tts_ok and self.stt_ok


def normalize_translate_lang(bcp47: str) -> str:
    """Normalize BCP-47 speech codes to Cloud Translation v2 language codes."""
    code = (bcp47 or "").strip()
    lower = code.lower()
    if lower in ("cmn-hans-cn", "zh-cn", "zh-hans", "zh-hans-cn", "zh"):
        return "zh-CN"
    if lower in ("cmn-hant-tw", "zh-tw", "zh-hant", "zh-hant-tw", "zh-hk"):
        return "zh-TW"
    if "-" in code:
        return code.split("-", 1)[0].lower()
    return lower


def extract_pcm_from_wav(wav_bytes: bytes) -> tuple[bytes, int, int]:
    """Decode WAV container bytes returned by Cloud TTS LINEAR16 into raw PCM16."""
    if wav_bytes[:4] != b"RIFF":
        return wav_bytes, 24000, 1
    with wave.open(io.BytesIO(wav_bytes), "rb") as wf:
        rate = wf.getframerate()
        channels = wf.getnchannels()
        frames = wf.readframes(wf.getnframes())
    return frames, rate, channels


def redact_secret(text: str, secret: str) -> str:
    """Replace any occurrence of the API key in diagnostic text."""
    if not secret:
        return text
    return text.replace(secret, "[REDACTED]")


class GoogleCloudClient:
    """Lightweight REST client for Google Cloud Speech, Translation, and TTS."""

    def __init__(self, api_key: str, timeout_s: float = 12.0) -> None:
        self._api_key = (api_key or "").strip()
        self._timeout_s = timeout_s
        self._session = requests.Session()
        self._session.headers.update({"Content-Type": "application/json; charset=utf-8"})

    def set_api_key(self, api_key: str) -> None:
        self._api_key = (api_key or "").strip()

    def close(self) -> None:
        self._session.close()

    def _headers(self) -> dict[str, str]:
        if not self._api_key:
            raise GcpApiError("尚未填写 Google Cloud API Key。")
        return {"X-Goog-Api-Key": self._api_key}

    def _post_json(self, url: str, payload: dict[str, Any], service_name: str) -> dict[str, Any]:
        try:
            resp = self._session.post(
                url,
                headers=self._headers(),
                json=payload,
                timeout=self._timeout_s,
            )
        except requests.RequestException as exc:
            msg = redact_secret(str(exc), self._api_key)
            raise GcpApiError(f"{service_name} 网络请求失败：{msg}") from None

        if resp.status_code >= 400:
            detail = self._parse_error_detail(resp)
            raise GcpApiError(f"{service_name} 调用失败 (HTTP {resp.status_code})：{detail}")

        try:
            return resp.json()
        except ValueError:
            raise GcpApiError(f"{service_name} 返回了非 JSON 响应。") from None

    def _parse_error_detail(self, resp: requests.Response) -> str:
        try:
            data = resp.json()
            err = data.get("error", {})
            msg = str(err.get("message") or resp.text[:300])
        except ValueError:
            msg = resp.text[:300]
        return redact_secret(msg, self._api_key)

    def transcribe(
        self,
        pcm16_16k_bytes: bytes,
        language_code: str = "en-US",
        phrases: list[str] | None = None,
        model: str = "default",
    ) -> str:
        """Transcribe 16 kHz mono LINEAR16 PCM audio into text."""
        if not pcm16_16k_bytes:
            return ""
        config: dict[str, Any] = {
            "encoding": "LINEAR16",
            "sampleRateHertz": 16000,
            "languageCode": language_code,
            "enableAutomaticPunctuation": True,
        }
        if model and model != "default":
            config["model"] = model
        if phrases:
            config["speechContexts"] = [{"phrases": phrases[:500], "boost": 8.0}]

        payload = {
            "config": config,
            "audio": {"content": base64.b64encode(pcm16_16k_bytes).decode("ascii")},
        }
        data = self._post_json(STT_ENDPOINT, payload, "Speech-to-Text")
        results = data.get("results") or []
        parts: list[str] = []
        for item in results:
            alts = item.get("alternatives") or []
            if alts and alts[0].get("transcript"):
                parts.append(str(alts[0]["transcript"]).strip())
        return " ".join(parts).strip()

    def translate(
        self,
        text: str,
        source_lang: str,
        target_lang: str,
    ) -> str:
        """Translate text via Google Cloud Translation API v2."""
        cleaned = (text or "").strip()
        if not cleaned:
            return ""
        src = normalize_translate_lang(source_lang)
        tgt = normalize_translate_lang(target_lang)
        if src.lower() == tgt.lower():
            return cleaned

        payload = {
            "q": cleaned,
            "source": src,
            "target": tgt,
            "format": "text",
        }
        data = self._post_json(TRANSLATE_ENDPOINT, payload, "Translation")
        translations = (data.get("data") or {}).get("translations") or []
        if not translations:
            return ""
        return html.unescape(str(translations[0].get("translatedText", ""))).strip()

    def synthesize(
        self,
        text: str,
        voice_name: str = "en-US-Neural2-D",
        speaking_rate: float = 1.05,
        sample_rate_hz: int = 24000,
    ) -> tuple[bytes, int, int]:
        """Synthesize text into raw LINEAR16 PCM bytes via Cloud TTS v1."""
        cleaned = (text or "").strip()
        if not cleaned:
            return b"", sample_rate_hz, 1
        lang_code = "-".join(voice_name.split("-")[:2]) if "-" in voice_name else "en-US"
        rate = max(0.5, min(2.0, float(speaking_rate)))
        payload = {
            "input": {"text": cleaned},
            "voice": {"languageCode": lang_code, "name": voice_name},
            "audioConfig": {
                "audioEncoding": "LINEAR16",
                "sampleRateHertz": sample_rate_hz,
                "speakingRate": rate,
            },
        }
        data = self._post_json(TTS_ENDPOINT, payload, "Text-to-Speech")
        audio_b64 = data.get("audioContent", "")
        if not audio_b64:
            raise GcpApiError("Text-to-Speech 未返回音频数据。")
        wav_bytes = base64.b64decode(audio_b64)
        return extract_pcm_from_wav(wav_bytes)

    def self_test(self) -> SelfTestResult:
        """Verify Translation, Text-to-Speech, and Speech-to-Text end-to-end."""
        result = SelfTestResult()

        # 1. Translation
        try:
            zh = self.translate("Copy that, moving right.", "en", "zh-CN")
            result.translate_ok = bool(zh)
            result.translate_detail = f"OK -> {zh}"
        except GcpApiError as exc:
            result.translate_detail = str(exc)

        # 2. TTS -> generates 16 kHz PCM for STT smoke check too
        sample_pcm: bytes = b""
        try:
            pcm, sr, ch = self.synthesize(
                "Enemy spotted near the compound.",
                voice_name="en-US-Standard-D",
                speaking_rate=1.0,
                sample_rate_hz=16000,
            )
            sample_pcm = pcm
            result.tts_ok = len(pcm) > 1000
            result.tts_detail = f"OK ({len(pcm)} bytes @ {sr}Hz x{ch})"
        except GcpApiError as exc:
            result.tts_detail = str(exc)

        # 3. STT using the synthesized 16 kHz clip
        if sample_pcm:
            try:
                transcript = self.transcribe(sample_pcm, language_code="en-US", model="default")
                result.stt_ok = bool(transcript)
                result.stt_detail = f"OK -> {transcript}" if transcript else "返回空文本"
            except GcpApiError as exc:
                result.stt_detail = str(exc)
        else:
            result.stt_detail = "跳过（TTS 未生成测试音频）"

        return result
