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
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from typing import Any

import requests

STT_ENDPOINT = "https://speech.googleapis.com/v1/speech:recognize"
TRANSLATE_ENDPOINT = "https://translation.googleapis.com/language/translate/v2"
TTS_ENDPOINT = "https://texttospeech.googleapis.com/v1/text:synthesize"


class GcpApiError(RuntimeError):
    """Sanitized Google Cloud API error that never leaks the API key."""


@dataclass
class TranscriptionResult:
    text: str
    language_code: str = ""
    confidence: float = 0.0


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
    if not lower or lower.startswith("auto"):
        return ""
    if lower in ("cmn-hans-cn", "zh-cn", "zh-hans", "zh-hans-cn", "zh"):
        return "zh-CN"
    if lower in ("cmn-hant-tw", "zh-tw", "zh-hant", "zh-hant-tw", "zh-hk"):
        return "zh-TW"
    if "-" in code:
        return code.split("-", 1)[0].lower()
    return lower


def extract_pcm_from_wav(wav_bytes: bytes) -> tuple[bytes, int, int]:
    """Decode WAV container bytes returned by Cloud TTS LINEAR16 into raw PCM16."""
    if not wav_bytes or wav_bytes[:4] != b"RIFF":
        return wav_bytes, 24000, 1
    try:
        with wave.open(io.BytesIO(wav_bytes), "rb") as wf:
            if wf.getsampwidth() != 2:
                raise GcpApiError("仅支持 16-bit PCM WAV 音频。")
            rate = wf.getframerate()
            channels = wf.getnchannels()
            frames = wf.readframes(wf.getnframes())
    except GcpApiError:
        raise
    except (wave.Error, EOFError, OSError) as exc:
        raise GcpApiError(f"WAV 音频解析失败：{exc}") from None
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

    def _post_json(
        self,
        url: str,
        payload: dict[str, Any],
        service_name: str,
        *,
        use_thread_safe_request: bool = False,
    ) -> dict[str, Any]:
        headers = {"Content-Type": "application/json; charset=utf-8", **self._headers()}
        try:
            if use_thread_safe_request:
                resp = requests.post(
                    url,
                    headers=headers,
                    json=payload,
                    timeout=self._timeout_s,
                )
            else:
                resp = self._session.post(
                    url,
                    headers=headers,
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

    def transcribe_with_details(
        self,
        pcm16_16k_bytes: bytes,
        language_code: str = "en-US",
        alternative_language_codes: list[str] | None = None,
        phrases: list[str] | None = None,
        model: str = "default",
        *,
        thread_safe: bool = False,
    ) -> TranscriptionResult:
        """Transcribe 16 kHz mono LINEAR16 PCM audio, returning text, detected language, and confidence."""
        if not pcm16_16k_bytes:
            return TranscriptionResult(text="")
        config: dict[str, Any] = {
            "encoding": "LINEAR16",
            "sampleRateHertz": 16000,
            "languageCode": language_code,
            "enableAutomaticPunctuation": True,
        }
        if alternative_language_codes:
            # Cloud STT v1 allows at most 3 alternativeLanguageCodes (4 total with languageCode).
            alts = [c for c in alternative_language_codes if c and c != language_code][:3]
            if alts:
                config["alternativeLanguageCodes"] = alts
        if model and model != "default":
            config["model"] = model
        if phrases:
            config["speechContexts"] = [{"phrases": phrases[:500], "boost": 8.0}]

        payload = {
            "config": config,
            "audio": {"content": base64.b64encode(pcm16_16k_bytes).decode("ascii")},
        }
        data = self._post_json(
            STT_ENDPOINT,
            payload,
            "Speech-to-Text",
            use_thread_safe_request=thread_safe,
        )
        results = data.get("results") or []
        parts: list[str] = []
        confs: list[float] = []
        detected_lang = ""
        for item in results:
            alts = item.get("alternatives") or []
            if alts and alts[0].get("transcript"):
                parts.append(str(alts[0]["transcript"]).strip())
                if "confidence" in alts[0]:
                    try:
                        confs.append(float(alts[0]["confidence"]))
                    except (TypeError, ValueError):
                        pass
                if not detected_lang and item.get("languageCode"):
                    detected_lang = str(item["languageCode"]).strip()
        text = " ".join(parts).strip()
        avg_conf = (sum(confs) / len(confs)) if confs else (0.5 if text else 0.0)
        return TranscriptionResult(
            text=text,
            language_code=detected_lang or language_code,
            confidence=avg_conf,
        )

    def transcribe(
        self,
        pcm16_16k_bytes: bytes,
        language_code: str = "en-US",
        phrases: list[str] | None = None,
        model: str = "default",
    ) -> str:
        """Transcribe 16 kHz mono LINEAR16 PCM audio into text."""
        return self.transcribe_with_details(
            pcm16_16k_bytes,
            language_code=language_code,
            phrases=phrases,
            model=model,
        ).text

    def transcribe_auto(
        self,
        pcm16_16k_bytes: bytes,
        language_groups: list[list[str]],
        phrases: list[str] | None = None,
        model: str = "default",
    ) -> TranscriptionResult:
        """Auto-detect across >4 languages by racing 4-language STT v1 groups in parallel."""
        valid_groups = [g for g in language_groups if g]
        if not pcm16_16k_bytes or not valid_groups:
            return TranscriptionResult(text="")
        if len(valid_groups) == 1:
            g = valid_groups[0]
            return self.transcribe_with_details(
                pcm16_16k_bytes,
                language_code=g[0],
                alternative_language_codes=g[1:4],
                phrases=phrases,
                model=model,
            )

        candidates: list[TranscriptionResult] = []
        errors: list[GcpApiError] = []
        with ThreadPoolExecutor(max_workers=len(valid_groups)) as pool:
            futs = [
                pool.submit(
                    self.transcribe_with_details,
                    pcm16_16k_bytes,
                    g[0],
                    g[1:4],
                    phrases,
                    model,
                    thread_safe=True,
                )
                for g in valid_groups
            ]
            for fut in as_completed(futs):
                try:
                    res = fut.result()
                    if res.text:
                        candidates.append(res)
                except GcpApiError as exc:
                    errors.append(exc)

        if not candidates:
            if errors and len(errors) == len(valid_groups):
                raise errors[0]
            return TranscriptionResult(text="")
        candidates.sort(key=lambda r: (r.confidence, len(r.text)), reverse=True)
        return candidates[0]

    def translate_with_meta(
        self,
        text: str,
        source_lang: str,
        target_lang: str,
    ) -> tuple[str, str]:
        """Translate text via Cloud Translation v2, returning (translated_text, detected_source)."""
        cleaned = (text or "").strip()
        if not cleaned:
            return "", ""
        src = normalize_translate_lang(source_lang)
        tgt = normalize_translate_lang(target_lang)
        if src and tgt and src.lower() == tgt.lower():
            return cleaned, src

        payload: dict[str, Any] = {
            "q": cleaned,
            "target": tgt,
            "format": "text",
        }
        if src:
            payload["source"] = src
        data = self._post_json(TRANSLATE_ENDPOINT, payload, "Translation")
        translations = (data.get("data") or {}).get("translations") or []
        if not translations:
            return "", src
        item = translations[0]
        translated = html.unescape(str(item.get("translatedText", ""))).strip()
        detected = str(item.get("detectedSourceLanguage", "") or src).strip()
        return translated, detected

    def translate(
        self,
        text: str,
        source_lang: str,
        target_lang: str,
    ) -> str:
        """Translate text via Google Cloud Translation API v2."""
        translated, _detected = self.translate_with_meta(text, source_lang, target_lang)
        return translated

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
