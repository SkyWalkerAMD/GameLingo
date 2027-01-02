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
import threading
from dataclasses import dataclass
from typing import Any, Callable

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


# Server-side end-of-speech silence for gemini-live-1. Measured 2027-01-02: the default server
# endpointing took ~0.9 s (zh) / ~0.7 s (ja) from speech end to first translated audio; 400 ms
# cut that to ~0.48 s / ~0.29 s without splitting sentences more often than the default.
LIVE_SERVER_SILENCE_MS = 400
# Low temperature keeps speech recognition, translation, and Japanese/English verbatim relay
# faithful and reduces hallucinations on noisy tactical voice chat.
LIVE_TEMPERATURE = 0.2
# Cap on glossary terms injected into systemInstruction (custom terms come first; covers
# generic + Battlefield + Hunt: Showdown + Valorant packs without truncating).
MAX_GLOSSARY_PHRASES = 220


def _live1_realtime_input_config(silence_ms: int | None) -> dict[str, Any] | None:
    if not silence_ms or silence_ms <= 0:
        return None
    return {"automaticActivityDetection": {"silenceDurationMs": int(silence_ms)}}


def build_incoming_setup(
    model: str,
    target_lang: str = "zh-CN",
    phrases: list[str] | None = None,
    voice_name: str = "Fola",
    server_silence_ms: int | None = LIVE_SERVER_SILENCE_MS,
) -> dict[str, Any]:
    """Build BidiGenerateContent setup payload for incoming teammate audio -> text subtitles."""
    glossary = ""
    if phrases:
        sample = ", ".join(phrases[:MAX_GLOSSARY_PHRASES])
        glossary = (
            f" Recognize and accurately map these game callouts & bilingual terms (EN/ZH): {sample}."
        )

    if model == "gemini-4-live-translate":
        setup_in: dict[str, Any] = {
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
            },
        }
        v_clean = (voice_name or "").strip()
        if (
            v_clean
            and v_clean.lower() != "replicate"
            and not v_clean.lower().startswith("voice_")
            and not v_clean.lower().startswith("voicekey_")
        ):
            setup_in["generationConfig"]["speechConfig"] = {
                "voiceConfig": {
                    "prebuiltVoiceConfig": {"voiceName": v_clean}
                }
            }
        return {"setup": setup_in}

    # gemini-live-1 requires responseModalities=["AUDIO"]; incoming mode reads outputAudioTranscription
    # and ignores audio bytes so subtitles stay silent and never cover game footsteps.
    msg_in: dict[str, Any] = {
        "setup": {
            "model": f"models/{model}",
            "systemInstruction": {
                "parts": [
                    {
                        "text": (
                            f"You are a silent real-time game voice interpreter on PC squad voice chat. "
                            f"Listen carefully to the speaker in ANY language and output ONLY the concise, accurate, "
                            f"natural translation into {target_lang}. "
                            f"Preserve numbers, directions, enemy counts, and tactical callouts accurately. "
                            f"NEVER answer questions, NEVER add explanations, NEVER greet, and NEVER reply conversationally. "
                            f"If the audio contains only gunfire, footsteps, explosions, keyboard clicks, breathing, "
                            f"or unintelligible noise, stay completely silent — never invent words."
                            + glossary
                        )
                    }
                ]
            },
            "inputAudioTranscription": {},
            "outputAudioTranscription": {},
            "generationConfig": {
                "responseModalities": ["AUDIO"],
                "temperature": LIVE_TEMPERATURE,
                "speechConfig": {
                    "voiceConfig": {
                        "prebuiltVoiceConfig": {"voiceName": voice_name or "Fola"}
                    }
                },
            },
        }
    }
    ric_in = _live1_realtime_input_config(server_silence_ms)
    if ric_in:
        msg_in["setup"]["realtimeInputConfig"] = ric_in
    return msg_in


TARGET_LANG_NAMES: dict[str, str] = {
    "en": "English",
    "ja": "Japanese",
    "zh-CN": "Simplified Chinese",
    "zh-TW": "Traditional Chinese",
}


def guess_lang_from_text(text: str) -> str:
    """Guess 'ja' / 'zh' / 'en' from a transcript by script (kana wins over hanzi).

    gemini-live-1 does not report the detected input language, so the outgoing log tags
    rely on this. Returns '' when the text has no letters to judge from.
    """
    kana = cjk = latin = 0
    for ch in text or "":
        o = ord(ch)
        if 0x3040 <= o <= 0x30FF or 0x31F0 <= o <= 0x31FF or 0xFF66 <= o <= 0xFF9D:
            kana += 1
        elif 0x4E00 <= o <= 0x9FFF or 0x3400 <= o <= 0x4DBF:
            cjk += 1
        elif ("a" <= ch <= "z") or ("A" <= ch <= "Z"):
            latin += 1
    if kana:
        return "ja"
    if cjk:
        return "zh"
    if latin:
        return "en"
    return ""


def build_outgoing_setup(
    model: str,
    target_lang: str = "en",
    voice_name: str = "Fola",
    phrases: list[str] | None = None,
    source_mode: str = "auto_zh_ja_en",
    server_silence_ms: int | None = LIVE_SERVER_SILENCE_MS,
) -> dict[str, Any]:
    """Build BidiGenerateContent setup payload for outgoing user mic -> translated spoken audio.

    source_mode:
    - "auto_zh_ja_en": the player speaks Mandarin, Japanese, or English. Mandarin is translated
      into target_lang; Japanese and English are relayed word for word (gemini-live-1).
    - "zh_only": the player always speaks Mandarin and everything is translated.
    """
    glossary = ""
    if phrases:
        sample = ", ".join(phrases[:MAX_GLOSSARY_PHRASES])
        glossary = (
            f" Recognize and use these exact game callouts & bilingual term mappings (EN/ZH) when relevant: {sample}."
        )
    auto_mode = source_mode != "zh_only"
    target_name = TARGET_LANG_NAMES.get(target_lang, target_lang)

    if model == "gemini-4-live-translate":
        if auto_mode:
            # Live Translate always outputs target_lang; echoTargetLanguage relays speech that is
            # already in the target language. Japanese is still translated when target is English.
            lt_text = (
                f"The speaker plays PC tactical shooter games and speaks only Mandarin Chinese, Japanese, "
                f"or English — never interpret the speech as French, Thai, Korean, or other languages. "
                f"Translate concisely into natural, casual spoken {target_name} callouts for squadmates."
            )
        else:
            lt_text = (
                f"The speaker is ALWAYS speaking Mandarin Chinese (Simplified Chinese, zh-CN) "
                f"while playing PC tactical shooter games. Always interpret the player's input "
                f"speech strictly as Mandarin Chinese — never as French, Thai, Korean, or other "
                f"languages. Translate concisely into natural, casual spoken {target_name} "
                f"callouts for squadmates."
            )
        setup: dict[str, Any] = {
            "model": f"models/{model}",
            "systemInstruction": {
                "parts": [
                    {
                        "text": lt_text + glossary
                    }
                ]
            },
            "inputAudioTranscription": {},
            "outputAudioTranscription": {},
            "generationConfig": {
                "responseModalities": ["AUDIO"],
                "translationConfig": {
                    "targetLanguageCode": target_lang,
                    "echoTargetLanguage": bool(auto_mode),
                },
            },
        }
        # Only set fixed voice if caller requested a valid prebuilt voice; omitting uses instant speaker voice replication.
        v_clean = (voice_name or "").strip()
        if (
            v_clean
            and v_clean.lower() != "replicate"
            and not v_clean.lower().startswith("voice_")
            and not v_clean.lower().startswith("voicekey_")
        ):
            setup["generationConfig"]["speechConfig"] = {
                "voiceConfig": {"prebuiltVoiceConfig": {"voiceName": v_clean}}
            }
        return {"setup": setup}

    # Custom Voice Design IDs (voice_...) are not accepted on Live WebSocket; fall back to
    # a neutral Live voice because outgoing audio will be synthesized by Gemini 3.8 TTS instead.
    live_voice = (voice_name or "Achernar").strip()
    if (
        live_voice.lower().startswith("voice_")
        or live_voice.lower().startswith("voicekey_")
        or live_voice.lower() == "replicate"
    ):
        live_voice = "Achernar"

    if auto_mode:
        persona = (
            "You are a real-time voice relay for one player on squad voice chat in a PC game. "
            "The player speaks ONLY Mandarin Chinese, Japanese, or English — never assume any other language "
            "(not French, Korean, Thai, etc.). Apply these rules to every utterance:\n"
            f"1. Mandarin Chinese: translate it accurately into natural, casual, human-sounding spoken {target_name}, "
            "preserving numbers, directions, and tactical terms the way real gamers talk to teammates "
            "(natural contractions, relaxed cadence, matching energy).\n"
            "2. Japanese: do NOT translate. Repeat exactly what the player said, word for word, in Japanese, "
            "keeping exact particles and phrasing.\n"
            "3. English: do NOT translate. Repeat exactly what the player said, word for word, in English.\n"
            "You are a relay, not a conversation partner: even if the player asks a question, never answer it — "
            "only relay it. Never add commentary, greetings, or explanations. "
            "If the audio contains only keyboard clicks, breathing, game sound effects, or silence, "
            "stay completely silent — never hallucinate words. "
            "Never sound like a robotic announcer or customer-service AI."
        )
    else:
        persona = (
            f"You are a real-time game voice interpreter speaking for a Mandarin Chinese (zh-CN) "
            f"player on squad voice chat. Always treat the player's input speech as Mandarin Chinese "
            f"and translate accurately into natural, casual, human-sounding spoken {target_name}, "
            f"preserving numbers, directions, and tactical terms the way real gamers talk to teammates "
            f"(use natural contractions, relaxed human cadence, and matching emotional energy — "
            f"NEVER sound like a robotic announcer or formal customer-service AI). "
            f"Speak ONLY the translated callout. NEVER answer the player, NEVER add commentary, and NEVER greet. "
            f"If the audio contains only keyboard clicks, breathing, or noise, stay completely silent."
        )

    msg_out: dict[str, Any] = {
        "setup": {
            "model": f"models/{model}",
            "systemInstruction": {
                "parts": [
                    {
                        "text": persona + glossary
                    }
                ]
            },
            "inputAudioTranscription": {},
            "outputAudioTranscription": {},
            "generationConfig": {
                "responseModalities": ["AUDIO"],
                "temperature": LIVE_TEMPERATURE,
                "speechConfig": {
                    "voiceConfig": {
                        "prebuiltVoiceConfig": {"voiceName": live_voice}
                    }
                },
            },
        }
    }
    ric_out = _live1_realtime_input_config(server_silence_ms)
    if ric_out:
        msg_out["setup"]["realtimeInputConfig"] = ric_out
    return msg_out


def _strip_leading_zero_pcm(chunk: bytes) -> bytes:
    """Drop tiny <=4-byte all-zero leading chunks per Gemini Live API best practices."""
    if len(chunk) <= 4 and all(b == 0 for b in chunk):
        return b""
    return chunk


def _pcm16_rms_fast(chunk: bytes) -> float:
    """Lightweight normalized RMS in [0.0, 1.0] for 16-bit LE PCM chunks."""
    n = len(chunk) // 2
    if n <= 0:
        return 0.0
    import array
    import math

    arr = array.array("h")
    arr.frombytes(chunk[: n * 2])
    acc = 0.0
    # Stride by 4 samples for speed on 12 KB chunks while staying accurate
    count = 0
    for i in range(0, n, 4):
        s = arr[i] / 32768.0
        acc += s * s
        count += 1
    return math.sqrt(acc / count) if count else 0.0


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

    done = bool(sc.get("turnComplete"))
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
        source_mode: str = "auto_zh_ja_en",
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
            source_mode=source_mode,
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
        source_mode: str = "auto_zh_ja_en",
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
            source_mode=source_mode,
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


class PersistentLiveListenSession:
    """Persistent v1beta BidiGenerateContent WebSocket session for low-latency incoming translation.

    Features:
    - Eager WebSocket connection on start so the first callout has zero handshake delay.
    - Streams live 16 kHz PCM audio chunks during speech and flushes with audioStreamEnd.
    - Emits 24 kHz translated Chinese PCM chunks in real time as they arrive (for headset playback).
    - Emits finalized subtitles + original transcript on turnComplete.
    - Warm standby: after 100 s of silence (under the 120 s server idle timeout) the idle socket is
      swapped for a fresh one right away, so the next callout never pays the ~2 s connect+setup
      cost. Idle sockets carry no audio, so they burn no tokens.
    - Rotates to a fresh session after 12 completed turns or GoAway to keep context tokens tiny.
    """

    IDLE_STANDBY_S = 100.0
    MAX_TURNS_PER_SESSION = 12
    MAX_PENDING_BYTES = 16000 * 2 * 10  # 10 s cap while reconnecting

    def __init__(
        self,
        *,
        api_key: str,
        model: str = "gemini-live-1",
        target_lang: str = "zh-CN",
        voice_name: str = "Fola",
        phrases: list[str] | None = None,
        direction: str = "incoming",
        suppress_audio: bool = False,
        source_mode: str = "auto_zh_ja_en",
        on_audio_chunk: Callable[[bytes], None] | None = None,
        on_audio_turn_end: Callable[[], None] | None = None,
        on_turn_complete: Callable[[str, str, str], None] | None = None,
        on_partial: Callable[[str, str], None] | None = None,
        on_status: Callable[[str], None] | None = None,
        on_error: Callable[[str], None] | None = None,
    ) -> None:
        self._api_key = (api_key or "").strip()
        self._model = model
        self._target_lang = target_lang
        self._voice_name = voice_name or "Achernar"
        self._phrases = list(phrases or [])
        self._direction = "outgoing" if direction == "outgoing" else "incoming"
        self._suppress_audio = bool(suppress_audio)
        self._source_mode = source_mode or "auto_zh_ja_en"
        self._on_audio_chunk = on_audio_chunk
        self._on_audio_turn_end = on_audio_turn_end
        self._on_turn_complete = on_turn_complete
        # Streaming subtitles: called with (original so far, translation so far) as transcription
        # pieces arrive, and once with ("", "") when the turn is flushed.
        self._on_partial = on_partial
        self._on_status = on_status
        self._on_error = on_error

        self._stop_flag = False
        self._thread: threading.Thread | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._in_queue: asyncio.Queue[tuple[str, bytes]] | None = None
        self._ready_evt = threading.Event()

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        if websockets is None:
            if self._on_error:
                self._on_error("缺少 websockets 依赖，无法建立持久 WebSocket 连接。")
            return
        if not self._api_key:
            if self._on_error:
                self._on_error("尚未填写 Gemini API Key。")
            return
        self._stop_flag = False
        self._ready_evt.clear()
        self._thread = threading.Thread(target=self._thread_main, name="GameLingo-LiveWS", daemon=True)
        self._thread.start()
        self._ready_evt.wait(timeout=2.0)

    def stop(self) -> None:
        self._stop_flag = True
        loop = self._loop
        q = self._in_queue
        if loop is not None and q is not None and loop.is_running():
            loop.call_soon_threadsafe(q.put_nowait, ("stop", b""))
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=3.0)
        self._thread = None
        self._loop = None
        self._in_queue = None

    def feed_audio(self, pcm16k_chunk: bytes) -> None:
        if self._stop_flag or not pcm16k_chunk:
            return
        loop = self._loop
        q = self._in_queue
        if loop is not None and q is not None and loop.is_running():
            loop.call_soon_threadsafe(q.put_nowait, ("audio", pcm16k_chunk))

    def end_utterance(self) -> None:
        if self._stop_flag:
            return
        loop = self._loop
        q = self._in_queue
        if loop is not None and q is not None and loop.is_running():
            loop.call_soon_threadsafe(q.put_nowait, ("end", b""))

    def _emit_status(self, text: str) -> None:
        if self._on_status:
            self._on_status(text)

    def _emit_error(self, exc: Exception) -> None:
        if not self._on_error:
            return
        helper = GeminiLiveClient(self._api_key, model=self._model)
        self._on_error(helper._friendly_error(exc))

    def _thread_main(self) -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        self._loop = loop
        self._in_queue = asyncio.Queue()
        self._ready_evt.set()
        try:
            loop.run_until_complete(self._supervisor())
        finally:
            try:
                pending = asyncio.all_tasks(loop)
                for t in pending:
                    t.cancel()
                if pending:
                    loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
            finally:
                loop.close()

    async def _supervisor(self) -> None:
        assert self._in_queue is not None
        pending_events: list[tuple[str, bytes]] = []
        eager_connect = True
        quiet_connect = False
        backoff = 1.0

        while not self._stop_flag:
            # If in standby (not eager_connect and nothing buffered), wait for first speech event
            if not eager_connect and not pending_events:
                self._emit_status("长连接待机省流中（检测到语音秒连）")
                kind, data = await self._in_queue.get()
                if kind == "stop":
                    return
                if kind == "audio":
                    pending_events.append((kind, data))
                else:
                    continue

            eager_connect = False
            try:
                reason = await self._run_one_connection(pending_events, quiet=quiet_connect)
                quiet_connect = False
                backoff = 1.0
                if reason == "stop":
                    return
                if reason == "standby":
                    # Warm standby: an idle socket is closed before the 120 s server timeout and a
                    # fresh one is opened right away, so the next callout never pays the ~2 s
                    # connect+setup cost. Idle sockets send no audio, so they cost no tokens.
                    eager_connect = True
                    quiet_connect = True
                    continue
                if reason == "rotate":
                    eager_connect = True
                    continue
            except Exception as exc:
                if self._stop_flag:
                    return
                self._emit_error(exc)
                # Drop stale buffered audio if auth/policy error so we don't spam reconnect
                err_l = str(exc).lower()
                if "permission denied" in err_l or "spend cap" in err_l or "api key not valid" in err_l:
                    pending_events.clear()
                    await asyncio.sleep(5.0)
                    continue
                await asyncio.sleep(backoff)
                backoff = min(8.0, backoff * 2.0)

    async def _run_one_connection(self, pending_events: list[tuple[str, bytes]], quiet: bool = False) -> str:
        assert self._in_queue is not None
        headers = {"x-goog-api-key": self._api_key}
        if self._direction == "outgoing":
            setup_msg = build_outgoing_setup(
                model=self._model,
                target_lang=self._target_lang,
                voice_name=self._voice_name,
                phrases=self._phrases,
                source_mode=self._source_mode,
            )
        else:
            setup_msg = build_incoming_setup(
                model=self._model,
                target_lang=self._target_lang,
                phrases=self._phrases,
                voice_name=self._voice_name,
            )
        if not quiet:
            self._emit_status(f"正在连接 {self._model} 长连接...")
        async with websockets.connect(
            WS_ENDPOINT,
            additional_headers=headers,
            open_timeout=15.0,
            close_timeout=4.0,
            max_size=8 * 1024 * 1024,
        ) as ws:
            await ws.send(json.dumps(setup_msg))
            raw_ack = await asyncio.wait_for(ws.recv(), timeout=15.0)
            ack = json.loads(raw_ack)
            if "error" in ack:
                raise GcpApiError(redact_secret(str(ack["error"]), self._api_key))

            if not quiet:
                self._emit_status(f"{self._model} 长连接已就绪（极速流式）")

            rotate_needed = asyncio.Event()
            stop_reason = {"value": "reconnect"}
            in_utterance = False
            completed_turns = 0

            async def send_pcm_chunk(pcm_bytes: bytes) -> None:
                for i in range(0, len(pcm_bytes), PCM_CHUNK_BYTES):
                    piece = pcm_bytes[i : i + PCM_CHUNK_BYTES]
                    msg = {
                        "realtimeInput": {
                            "audio": {
                                "data": base64.b64encode(piece).decode("ascii"),
                                "mimeType": "audio/pcm;rate=16000",
                            }
                        }
                    }
                    await ws.send(json.dumps(msg))

            async def flush_continuous_clock() -> None:
                """Advance gemini-4-live-translate's internal lookahead clock with trailing silence.

                Aborts immediately if new speech arrives in _in_queue so back-to-back sentences
                never suffer added latency.
                """
                silent_100ms = bytes(PCM_CHUNK_BYTES)
                # 24 chunks * 100 ms = 2.4 s of silent audio clock paced at ~2x realtime
                for _ in range(24):
                    if self._stop_flag or not self._in_queue.empty():
                        return
                    await send_pcm_chunk(silent_100ms)
                    await asyncio.sleep(0.045)

            # Drain any speech buffered while connecting
            while pending_events:
                kind, data = pending_events.pop(0)
                if kind == "audio":
                    in_utterance = True
                    await send_pcm_chunk(data)
                elif kind == "end" and in_utterance:
                    in_utterance = False
                    if self._model == "gemini-4-live-translate":
                        await flush_continuous_clock()
                    else:
                        await ws.send(json.dumps({"realtimeInput": {"audioStreamEnd": True}}))

            async def sender() -> None:
                nonlocal in_utterance
                while not self._stop_flag:
                    if rotate_needed.is_set() and not in_utterance:
                        stop_reason["value"] = "rotate"
                        await ws.close()
                        return
                    try:
                        kind, data = await asyncio.wait_for(
                            self._in_queue.get(), timeout=self.IDLE_STANDBY_S
                        )
                    except asyncio.TimeoutError:
                        if not in_utterance:
                            stop_reason["value"] = "standby"
                            await ws.close()
                            return
                        continue

                    if kind == "stop":
                        stop_reason["value"] = "stop"
                        await ws.close()
                        return
                    if kind == "rotate_check":
                        continue
                    if kind == "audio":
                        in_utterance = True
                        try:
                            await send_pcm_chunk(data)
                        except Exception:
                            # Re-queue chunk for seamless reconnect
                            if sum(len(d) for _, d in pending_events) < self.MAX_PENDING_BYTES:
                                pending_events.append((kind, data))
                            raise
                    elif kind == "end":
                        if in_utterance:
                            in_utterance = False
                            if self._model == "gemini-4-live-translate":
                                await flush_continuous_clock()
                            else:
                                await ws.send(json.dumps({"realtimeInput": {"audioStreamEnd": True}}))

            async def receiver() -> None:
                nonlocal completed_turns
                in_parts: list[str] = []
                out_parts: list[str] = []
                detected_lang = ""
                is_continuous_translate = self._model == "gemini-4-live-translate"
                speaking_audio = False
                silent_audio_streak = 0
                partial_shown = False

                def _flush_turn() -> None:
                    nonlocal detected_lang, completed_turns, partial_shown
                    if partial_shown and self._on_partial:
                        self._on_partial("", "")
                    partial_shown = False
                    orig = "".join(in_parts).strip()
                    trans = "".join(out_parts).strip()
                    lang_final = detected_lang
                    in_parts.clear()
                    out_parts.clear()
                    detected_lang = ""
                    if (not self._suppress_audio) and self._on_audio_turn_end:
                        self._on_audio_turn_end()
                    if (trans or orig) and self._on_turn_complete:
                        self._on_turn_complete(orig, trans, lang_final)
                    completed_turns += 1
                    if not is_continuous_translate and completed_turns >= self.MAX_TURNS_PER_SESSION:
                        rotate_needed.set()
                        self._in_queue.put_nowait(("rotate_check", b""))

                async for raw in ws:
                    data = json.loads(raw)
                    if "error" in data:
                        raise GcpApiError(redact_secret(str(data["error"]), self._api_key))
                    if "goAway" in data:
                        rotate_needed.set()
                    in_t, out_t, aud, lang, done = parse_server_content(data, want_audio=True)
                    if in_t:
                        in_parts.append(in_t)
                        silent_audio_streak = 0
                    if out_t:
                        out_parts.append(out_t)
                        silent_audio_streak = 0
                    if lang and not detected_lang:
                        detected_lang = lang
                    if (in_t or out_t) and self._on_partial:
                        partial_shown = True
                        self._on_partial("".join(in_parts).strip(), "".join(out_parts).strip())

                    if aud:
                        if is_continuous_translate:
                            # gemini-4-live-translate streams continuous silent PCM padding and
                            # rarely emits turnComplete; gate silence chunks so EchoGate releases
                            # cleanly while waiting ~1.25s (5 silent chunks) before flushing text
                            # so mid-sentence breaths never split a sentence in two.
                            rms = _pcm16_rms_fast(aud)
                            if rms >= 0.003:
                                speaking_audio = True
                                silent_audio_streak = 0
                                if (not self._suppress_audio) and self._on_audio_chunk:
                                    self._on_audio_chunk(aud)
                            elif speaking_audio:
                                silent_audio_streak += 1
                                if silent_audio_streak == 1:
                                    if (not self._suppress_audio) and self._on_audio_chunk:
                                        self._on_audio_chunk(aud)
                                elif silent_audio_streak == 2:
                                    if (not self._suppress_audio) and self._on_audio_turn_end:
                                        self._on_audio_turn_end()
                                elif silent_audio_streak >= 5:
                                    speaking_audio = False
                                    silent_audio_streak = 0
                                    _flush_turn()
                            elif in_parts or out_parts:
                                silent_audio_streak += 1
                                if silent_audio_streak >= 5:
                                    silent_audio_streak = 0
                                    _flush_turn()
                        else:
                            if (not self._suppress_audio) and self._on_audio_chunk:
                                self._on_audio_chunk(aud)

                    if done:
                        speaking_audio = False
                        silent_audio_streak = 0
                        _flush_turn()

            send_task = asyncio.create_task(sender())
            recv_task = asyncio.create_task(receiver())
            done_tasks, pending_tasks = await asyncio.wait(
                {send_task, recv_task}, return_when=asyncio.FIRST_COMPLETED
            )
            for t in pending_tasks:
                t.cancel()
            await asyncio.gather(*pending_tasks, return_exceptions=True)
            for t in done_tasks:
                exc = t.exception()
                if exc is not None and stop_reason["value"] not in ("stop", "standby", "rotate"):
                    raise exc
            return stop_reason["value"]


PersistentLiveSession = PersistentLiveListenSession
