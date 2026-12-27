"""Gemini Live API (v1beta BidiGenerateContent WebSocket) client for GameLingo.

Supports:
- `gemini-live-1` (default): Real-time dialogue/multimodal model constrained as a pure
  simultaneous interpreter (TEXT output for incoming subtitles, AUDIO output for outgoing speech).
- `gemini-4-live-translate` (optional): Dedicated speech-to-speech translation model.

Security notes:
- Sends the Gemini API key strictly in the `x-goog-api-key` WebSocket handshake header
  (never in the URL query string).
- Redacts the API key string from all raised exception messages.
"""

from __future__ import annotations

import asyncio
import base64
import json
from dataclasses import dataclass
from typing import Any

try:
    import websockets
except ImportError:  # pragma: no cover - optional if running GCP-only unit tests
    websockets = None  # type: ignore[assignment]

from .gcp_client import GcpApiError, redact_secret

WS_ENDPOINT = (
    "wss://generativelanguage.googleapis.com/ws/"
    "google.ai.generativelanguage.v1beta.GenerativeService.BidiGenerateContent"
)

PCM_CHUNK_BYTES = 3200  # 100 ms of 16 kHz, 16-bit LE mono PCM


@dataclass
class LiveTranslationResult:
    original_text: str = ""
    translated_text: str = ""
    audio_pcm24k: bytes = b""
    detected_lang: str = ""


@dataclass
class GeminiSelfTestResult:
    connect_ok: bool = False
    connect_detail: str = ""
    translate_ok: bool = False
    translate_detail: str = ""

    @property
    def all_ok(self) -> bool:
        return self.connect_ok and self.translate_ok


def build_incoming_setup(
    model: str,
    target_lang: str = "zh-CN",
    phrases: list[str] | None = None,
    voice_name: str = "Fola",
) -> dict[str, Any]:
    """Build BidiGenerateContent setup payload for incoming teammate audio -> text subtitles."""
    glossary = ""
    if phrases:
        sample = ", ".join(phrases[:60])
        glossary = f" Keep or accurately translate these game terms: {sample}."

    if model == "gemini-4-live-translate":
        return {
            "setup": {
                "model": f"models/{model}",
                "systemInstruction": {
                    "parts": [
                        {
                            "text": (
                                "Translate game voice chat concisely and naturally."
                                + glossary
                            )
                        }
                    ]
                },
                "inputAudioTranscription": {},
                "outputAudioTranscription": {},
                "generationConfig": {
                    "responseModalities": ["AUDIO"],
                    "translationConfig": {
                        "targetLanguageCode": target_lang,
                        "echoTargetLanguage": False,
                    },
                    "speechConfig": {
                        "voiceConfig": {
                            "prebuiltVoiceConfig": {"voiceName": voice_name or "Fola"}
                        }
                    },
                },
            }
        }

    # gemini-live-1 requires responseModalities=["AUDIO"]; incoming mode reads outputAudioTranscription
    # and ignores audio bytes so subtitles stay silent and never cover game footsteps.
    return {
        "setup": {
            "model": f"models/{model}",
            "systemInstruction": {
                "parts": [
                    {
                        "text": (
                            f"You are a silent real-time game voice interpreter. "
                            f"Listen to the speaker in ANY language and output ONLY the concise, natural "
                            f"translation into {target_lang}. "
                            f"NEVER answer questions, NEVER add explanations, NEVER greet, and NEVER reply conversationally. "
                            f"If the audio contains only gunfire, footsteps, noise, or silence, stay completely silent."
                            + glossary
                        )
                    }
                ]
            },
            "inputAudioTranscription": {},
            "outputAudioTranscription": {},
            "generationConfig": {
                "responseModalities": ["AUDIO"],
                "speechConfig": {
                    "voiceConfig": {
                        "prebuiltVoiceConfig": {"voiceName": voice_name or "Fola"}
                    }
                },
            },
        }
    }


def build_outgoing_setup(
    model: str,
    target_lang: str = "en",
    voice_name: str = "Fola",
    phrases: list[str] | None = None,
) -> dict[str, Any]:
    """Build BidiGenerateContent setup payload for outgoing user mic -> translated spoken audio."""
    glossary = ""
    if phrases:
        sample = ", ".join(phrases[:60])
        glossary = f" Use accurate game terms when relevant: {sample}."

    if model == "gemini-4-live-translate":
        setup: dict[str, Any] = {
            "model": f"models/{model}",
            "systemInstruction": {
                "parts": [
                    {
                        "text": (
                            "Translate the player's voice callouts naturally and briefly for teammates."
                            + glossary
                        )
                    }
                ]
            },
            "inputAudioTranscription": {},
            "outputAudioTranscription": {},
            "generationConfig": {
                "responseModalities": ["AUDIO"],
                "translationConfig": {
                    "targetLanguageCode": target_lang,
                    "echoTargetLanguage": False,
                },
            },
        }
        # Only set fixed voice if caller requested one; omitting uses instant speaker voice replication.
        if voice_name and voice_name != "replicate":
            setup["generationConfig"]["speechConfig"] = {
                "voiceConfig": {"prebuiltVoiceConfig": {"voiceName": voice_name}}
            }
        return {"setup": setup}

    return {
        "setup": {
            "model": f"models/{model}",
            "systemInstruction": {
                "parts": [
                    {
                        "text": (
                            f"You are a real-time game voice interpreter. "
                            f"Translate the user's speech directly into natural, brief spoken {target_lang} "
                            f"for tactical game team comms. Speak ONLY the translation. "
                            f"NEVER answer the message, NEVER add commentary, and NEVER greet."
                            + glossary
                        )
                    }
                ]
            },
            "inputAudioTranscription": {},
            "outputAudioTranscription": {},
            "generationConfig": {
                "responseModalities": ["AUDIO"],
                "speechConfig": {
                    "voiceConfig": {
                        "prebuiltVoiceConfig": {"voiceName": voice_name or "Fola"}
                    }
                },
            },
        }
    }


def _strip_leading_zero_pcm(chunk: bytes) -> bytes:
    """Drop tiny <=4-byte all-zero leading chunks per Gemini Live API best practices."""
    if len(chunk) <= 4 and all(b == 0 for b in chunk):
        return b""
    return chunk


def parse_server_content(
    msg: dict[str, Any],
    *,
    want_audio: bool,
) -> tuple[str, str, bytes, str, bool]:
    """Parse one BidiGenerateContent server message.

    Returns: (input_text, output_text, audio_pcm_bytes, detected_lang, is_turn_complete)
    """
    sc = msg.get("serverContent")
    if not isinstance(sc, dict):
        return "", "", b"", "", False

    in_text = ""
    out_text = ""
    detected_lang = ""
    audio_bytes = bytearray()

    in_tr = sc.get("inputTranscription")
    if isinstance(in_tr, dict):
        in_text = str(in_tr.get("text") or "")
        if in_tr.get("languageCode"):
            detected_lang = str(in_tr["languageCode"]).strip()

    out_tr = sc.get("outputTranscription")
    if isinstance(out_tr, dict):
        out_text += str(out_tr.get("text") or "")

    model_turn = sc.get("modelTurn")
    if isinstance(model_turn, dict):
        for part in model_turn.get("parts") or []:
            if not isinstance(part, dict):
                continue
            if not want_audio and part.get("text"):
                out_text += str(part["text"])
            inline = part.get("inlineData")
            if want_audio and isinstance(inline, dict) and inline.get("data"):
                raw = base64.b64decode(inline["data"])
                raw = _strip_leading_zero_pcm(raw)
                if raw:
                    audio_bytes.extend(raw)

    done = bool(sc.get("turnComplete") or sc.get("generationComplete"))
    return in_text, out_text, bytes(audio_bytes), detected_lang, done


class GeminiLiveClient:
    """Synchronous facade over v1beta BidiGenerateContent WebSocket for GameLingo workers."""

    def __init__(self, api_key: str, model: str = "gemini-live-1", timeout_s: float = 15.0) -> None:
        self._api_key = (api_key or "").strip()
        self._model = model
        self._timeout_s = timeout_s

    def set_api_key(self, api_key: str) -> None:
        self._api_key = (api_key or "").strip()

    def set_model(self, model: str) -> None:
        self._model = model

    def _require_ready(self) -> None:
        if websockets is None:
            raise GcpApiError("缺少 websockets 依赖，无法连接 Gemini Live API。")
        if not self._api_key:
            raise GcpApiError("尚未填写 Gemini API Key（可在环境变量 GEMINI_API_KEY 或界面中填入）。")

    async def _run_session(
        self,
        setup_msg: dict[str, Any],
        *,
        pcm16k: bytes = b"",
        text_prompt: str = "",
        want_audio: bool = False,
    ) -> LiveTranslationResult:
        headers = {"x-goog-api-key": self._api_key}
        in_parts: list[str] = []
        out_parts: list[str] = []
        audio_buf = bytearray()
        detected_lang = ""

        async with websockets.connect(
            WS_ENDPOINT,
            additional_headers=headers,
            open_timeout=self._timeout_s,
            close_timeout=5.0,
            max_size=8 * 1024 * 1024,
        ) as ws:
            await ws.send(json.dumps(setup_msg))

            # Wait briefly for setupComplete before streaming media
            raw_ack = await asyncio.wait_for(ws.recv(), timeout=self._timeout_s)
            ack = json.loads(raw_ack)
            if "error" in ack:
                err_msg = redact_secret(str(ack["error"]), self._api_key)
                raise GcpApiError(f"Gemini Live 建连失败：{err_msg}")

            if pcm16k:
                for i in range(0, len(pcm16k), PCM_CHUNK_BYTES):
                    chunk = pcm16k[i : i + PCM_CHUNK_BYTES]
                    msg = {
                        "realtimeInput": {
                            "audio": {
                                "data": base64.b64encode(chunk).decode("ascii"),
                                "mimeType": "audio/pcm;rate=16000",
                            }
                        }
                    }
                    await ws.send(json.dumps(msg))
                await ws.send(json.dumps({"realtimeInput": {"audioStreamEnd": True}}))
            elif text_prompt:
                await ws.send(json.dumps({"realtimeInput": {"text": text_prompt}}))

            deadline = asyncio.get_running_loop().time() + self._timeout_s
            while True:
                remaining = deadline - asyncio.get_running_loop().time()
                if remaining <= 0:
                    break
                try:
                    raw = await asyncio.wait_for(ws.recv(), timeout=remaining)
                except asyncio.TimeoutError:
                    break
                data = json.loads(raw)
                if "error" in data:
                    err_msg = redact_secret(str(data["error"]), self._api_key)
                    raise GcpApiError(f"Gemini Live 响应错误：{err_msg}")
                in_t, out_t, aud, lang, done = parse_server_content(data, want_audio=want_audio)
                if in_t:
                    in_parts.append(in_t)
                if out_t:
                    out_parts.append(out_t)
                if aud:
                    audio_buf.extend(aud)
                if lang and not detected_lang:
                    detected_lang = lang
                if done:
                    break

        return LiveTranslationResult(
            original_text="".join(in_parts).strip(),
            translated_text="".join(out_parts).strip(),
            audio_pcm24k=bytes(audio_buf),
            detected_lang=detected_lang,
        )

    def translate_incoming_audio(
        self,
        pcm16k: bytes,
        target_lang: str = "zh-CN",
        phrases: list[str] | None = None,
        voice_name: str = "Fola",
    ) -> LiveTranslationResult:
        """Translate incoming game voice (auto-detecting any language) into text subtitles."""
        self._require_ready()
        if not pcm16k:
            return LiveTranslationResult()
        want_audio = self._model == "gemini-4-live-translate"
        setup = build_incoming_setup(
            model=self._model,
            target_lang=target_lang,
            phrases=phrases,
            voice_name=voice_name,
        )
        try:
            return asyncio.run(self._run_session(setup, pcm16k=pcm16k, want_audio=want_audio))
        except GcpApiError:
            raise
        except Exception as exc:
            raise GcpApiError(
                f"Gemini Live ({self._model}) 听译失败：{redact_secret(str(exc), self._api_key)}"
            ) from None

    def translate_outgoing_audio(
        self,
        pcm16k: bytes,
        target_lang: str = "en",
        voice_name: str = "Fola",
        phrases: list[str] | None = None,
    ) -> LiveTranslationResult:
        """Translate user's mic audio into translated spoken PCM24k audio for VB-CABLE."""
        self._require_ready()
        if not pcm16k:
            return LiveTranslationResult()
        setup = build_outgoing_setup(
            model=self._model,
            target_lang=target_lang,
            voice_name=voice_name,
            phrases=phrases,
        )
        try:
            return asyncio.run(self._run_session(setup, pcm16k=pcm16k, want_audio=True))
        except GcpApiError:
            raise
        except Exception as exc:
            raise GcpApiError(
                f"Gemini Live ({self._model}) 说译失败：{redact_secret(str(exc), self._api_key)}"
            ) from None

    def translate_text_to_audio(
        self,
        text: str,
        target_lang: str = "en",
        voice_name: str = "Fola",
        phrases: list[str] | None = None,
    ) -> LiveTranslationResult:
        """Translate typed test text into spoken PCM24k audio (uses gemini-live-1 TEXT input)."""
        self._require_ready()
        cleaned = (text or "").strip()
        if not cleaned:
            return LiveTranslationResult()
        if self._model == "gemini-4-live-translate":
            raise GcpApiError("gemini-4-live-translate 仅支持音频输入，请改用按键说话测试。")
        setup = build_outgoing_setup(
            model=self._model,
            target_lang=target_lang,
            voice_name=voice_name,
            phrases=phrases,
        )
        try:
            res = asyncio.run(self._run_session(setup, text_prompt=cleaned, want_audio=True))
            if not res.original_text:
                res.original_text = cleaned
            return res
        except GcpApiError:
            raise
        except Exception as exc:
            raise GcpApiError(
                f"Gemini Live ({self._model}) 播报测试失败：{redact_secret(str(exc), self._api_key)}"
            ) from None

    def self_test(self) -> GeminiSelfTestResult:
        """Verify WebSocket handshake + translation on the selected Gemini Live model."""
        result = GeminiSelfTestResult()
        try:
            self._require_ready()
        except GcpApiError as exc:
            result.connect_detail = str(exc)
            return result

        if self._model == "gemini-4-live-translate":
            # Verify handshake with a minimal audio-only setup check
            async def _handshake() -> None:
                headers = {"x-goog-api-key": self._api_key}
                async with websockets.connect(
                    WS_ENDPOINT,
                    additional_headers=headers,
                    open_timeout=self._timeout_s,
                    close_timeout=3.0,
                ) as ws:
                    await ws.send(json.dumps(build_incoming_setup(self._model, "zh-CN")))
                    ack = json.loads(await asyncio.wait_for(ws.recv(), timeout=self._timeout_s))
                    if "error" in ack:
                        raise GcpApiError(redact_secret(str(ack["error"]), self._api_key))

            try:
                asyncio.run(_handshake())
                result.connect_ok = True
                result.connect_detail = f"OK ({self._model} WebSocket 握手成功)"
                result.translate_ok = True
                result.translate_detail = "跳过文本自检（该模型仅接受音频输入，可直接开麦/听译测试）"
            except Exception as exc:
                result.connect_detail = self._friendly_error(exc)
            return result

        try:
            setup = build_incoming_setup(self._model, target_lang="zh-CN")
            res = asyncio.run(
                self._run_session(setup, text_prompt="Enemy team pushing left!", want_audio=False)
            )
            result.connect_ok = True
            result.connect_detail = f"OK ({self._model} WebSocket 握手成功)"
            result.translate_ok = bool(res.translated_text)
            result.translate_detail = (
                f"OK -> {res.translated_text}" if res.translated_text else "返回空文本"
            )
        except GcpApiError as exc:
            result.connect_detail = self._friendly_error(exc)
            result.translate_detail = "跳过"
        except Exception as exc:
            result.connect_detail = self._friendly_error(exc)
            result.translate_detail = "跳过"
        return result

    def _friendly_error(self, exc: Exception) -> str:
        msg = redact_secret(str(exc), self._api_key)
        lower = msg.lower()
        if "spend cap" in lower:
            return (
                f"{msg} | 提示：当前项目触发了消费上限（Spend cap），"
                "请在 Google Cloud Billing -> Budgets & alerts 中调高或解除上限后重试。"
            )
        if "permission denied" in lower or "api key not valid" in lower:
            return (
                f"{msg} | 提示：当前填写的 Key 没有调用 Gemini API 的权限"
                "（请不要填仅限 Translation/STT/TTS 三件套的 Key，改填允许调用 Gemini API 的密钥）。"
            )
        return msg
