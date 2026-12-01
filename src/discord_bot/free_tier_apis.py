from __future__ import annotations

import asyncio
import base64
import binascii
import io
import ipaddress
import logging
import os
import re
import struct
import urllib.parse
import urllib.request
import wave
from typing import Any

try:
    from google.genai import errors, types
except ModuleNotFoundError:  # pragma: no cover - entornos sin google-genai instalado
    errors = None  # type: ignore[assignment]
    types = None  # type: ignore[assignment]

from .ai import (
    DEFAULT_FALLBACK_TTS_MODEL,
    DEFAULT_MODEL,
    DEFAULT_TTS_VOICE,
    MAX_OUTPUT_TOKENS,
    MAX_QUESTION_LENGTH,
    SYSTEM_PROMPT,
    AnswerService,
    ensure_tts_wav,
    gemini_error_reply,
    pcm_l16_to_wav,
)
from .content_filter import SEXUAL_REFUSAL_MESSAGE, is_sexual_query
from .quota import DailyQuotaExceeded, GlobalRateLimitExceeded

logger = logging.getLogger(__name__)

LIVE_MODEL = os.getenv("GEMINI_LIVE_MODEL", "gemini-3.8-live").strip() or "gemini-3.8-live"
LIVE_TRANSLATE_MODEL = (
    os.getenv("GEMINI_LIVE_TRANSLATE_MODEL", "gemini-3.5-live-translate-preview").strip()
    or "gemini-3.5-live-translate-preview"
)
THINKING_MODEL = os.getenv("GEMINI_THINKING_MODEL", "gemini-4-hydrogen").strip() or "gemini-4-hydrogen"
TRANSCRIBE_MODEL = os.getenv("GEMINI_TRANSCRIBE_MODEL", "gemini-3.5-transcribe").strip() or "gemini-3.5-transcribe"
MULTI_SPEAKER_TTS_MODEL = (
    os.getenv("GEMINI_MULTI_TTS_MODEL", DEFAULT_FALLBACK_TTS_MODEL).strip()
    or DEFAULT_FALLBACK_TTS_MODEL
)

MAX_AUDIO_ATTACHMENT_BYTES = 8 * 1024 * 1024

SUPPORTED_AUDIO_MIME_TYPES = {
    "audio/wav": "audio/wav",
    "audio/x-wav": "audio/wav",
    "audio/wave": "audio/wav",
    "audio/mpeg": "audio/mp3",
    "audio/mp3": "audio/mp3",
    "audio/ogg": "audio/ogg",
    "audio/opus": "audio/ogg",
    "audio/webm": "audio/webm",
    "audio/mp4": "audio/mp4",
    "audio/x-m4a": "audio/mp4",
    "audio/flac": "audio/flac",
}
_AUDIO_EXT_TO_MIME = {
    ".wav": "audio/wav",
    ".mp3": "audio/mp3",
    ".ogg": "audio/ogg",
    ".opus": "audio/ogg",
    ".webm": "audio/webm",
    ".m4a": "audio/mp4",
    ".mp4": "audio/mp4",
    ".flac": "audio/flac",
}

_LANGUAGE_ALIASES = {
    "es": "es",
    "espanol": "es",
    "español": "es",
    "spanish": "es",
    "en": "en",
    "ingles": "en",
    "inglés": "en",
    "english": "en",
    "pt": "pt",
    "portugues": "pt",
    "portugués": "pt",
    "portuguese": "pt",
    "fr": "fr",
    "frances": "fr",
    "francés": "fr",
    "french": "fr",
    "it": "it",
    "italiano": "it",
    "italian": "it",
    "de": "de",
    "aleman": "de",
    "alemán": "de",
    "german": "de",
    "ja": "ja",
    "japones": "ja",
    "japonés": "ja",
    "japanese": "ja",
    "ko": "ko",
    "coreano": "ko",
    "korean": "ko",
    "zh": "zh",
    "chino": "zh",
    "chinese": "zh",
}

_BLOCKED_HOSTS = {"localhost", "localhost.localdomain", "metadata.google.internal"}


def normalize_language_code(lang: str) -> str:
    cleaned = (lang or "").strip().casefold()
    if not cleaned:
        return "en"
    if cleaned in _LANGUAGE_ALIASES:
        return _LANGUAGE_ALIASES[cleaned]
    if re.fullmatch(r"[a-z]{2}(?:-[a-z]{2})?", cleaned):
        return cleaned
    return "en"


def is_safe_public_url(url: str) -> tuple[bool, str]:
    """Valida que la URL sea HTTP(S) pública y no apunte a hosts locales o IPs privadas."""
    raw = (url or "").strip()
    if not raw or len(raw) > 2048:
        return False, "Ingresa una URL válida (http:// o https://)."
    try:
        parsed = urllib.parse.urlparse(raw)
    except ValueError:
        return False, "La URL tiene un formato inválido."

    if parsed.scheme.lower() not in {"http", "https"}:
        return False, "Solo se admiten URLs con protocolo http:// o https://."
    host = (parsed.hostname or "").strip().casefold()
    if not host or host in _BLOCKED_HOSTS or host.endswith(".local"):
        return False, "Esa URL apunta a un destino local no permitido."

    try:
        ip_obj = ipaddress.ip_address(host)
        if (
            ip_obj.is_private
            or ip_obj.is_loopback
            or ip_obj.is_link_local
            or ip_obj.is_multicast
            or ip_obj.is_reserved
        ):
            return False, "No analizo direcciones IP privadas o internas."
    except ValueError:
        if "." not in host:
            return False, "El dominio de la URL no parece público."

    return True, raw


def extract_grounding_links(
    response: Any,
    *,
    kind: str = "web",
    max_links: int = 3,
) -> list[tuple[str, str]]:
    """Extrae pares (título, url) desde `grounding_metadata.grounding_chunks`."""
    candidates = getattr(response, "candidates", None) or []
    if not candidates:
        return []
    metadata = getattr(candidates[0], "grounding_metadata", None)
    if metadata is None:
        return []
    chunks = getattr(metadata, "grounding_chunks", None) or []

    links: list[tuple[str, str]] = []
    seen_urls: set[str] = set()
    for chunk in chunks:
        if len(links) >= max_links:
            break
        block = getattr(chunk, kind, None)
        if block is None and isinstance(chunk, dict):
            block = chunk.get(kind)
        if block is None:
            continue
        uri = str(
            (block.get("uri") if isinstance(block, dict) else getattr(block, "uri", "")) or ""
        ).strip()
        if not uri or uri in seen_urls:
            continue
        title = str(
            (block.get("title") if isinstance(block, dict) else getattr(block, "title", "")) or uri
        ).strip()
        seen_urls.add(uri)
        links.append((title[:80], uri))
    return links


def resample_pcm16_mono(pcm: bytes, src_rate: int, dst_rate: int = 16_000) -> bytes:
    """Remuestrea audio PCM 16-bit mono sin depender de módulos externos ni audioop."""
    if not pcm or src_rate <= 0 or dst_rate <= 0:
        return b""
    total_samples = len(pcm) // 2
    if total_samples == 0:
        return b""
    if src_rate == dst_rate:
        return pcm[: total_samples * 2]

    samples = struct.unpack(f"<{total_samples}h", pcm[: total_samples * 2])
    out_len = max(1, int(round(total_samples * dst_rate / src_rate)))
    ratio = src_rate / dst_rate
    resampled: list[int] = []
    max_idx = total_samples - 1
    for i in range(out_len):
        pos = i * ratio
        idx = int(pos)
        frac = pos - idx
        s0 = samples[idx]
        s1 = samples[idx + 1] if idx < max_idx else s0
        val = int(round(s0 + (s1 - s0) * frac))
        if val > 32767:
            val = 32767
        elif val < -32768:
            val = -32768
        resampled.append(val)
    return struct.pack(f"<{len(resampled)}h", *resampled)


def wav_bytes_to_pcm16_16k(audio_wav: bytes) -> bytes | None:
    """Convierte un archivo WAV (mono/estéreo 16-bit) a PCM 16kHz mono para Live API."""
    if not audio_wav or len(audio_wav) < 44 or audio_wav[:4] != b"RIFF":
        return None
    try:
        with wave.open(io.BytesIO(audio_wav), "rb") as wf:
            channels = wf.getnchannels()
            sampwidth = wf.getsampwidth()
            rate = wf.getframerate()
            frames = wf.readframes(wf.getnframes())
    except Exception:
        return None

    if not frames or sampwidth != 2 or channels <= 0:
        return None

    if channels > 1:
        total_frames = len(frames) // (2 * channels)
        if total_frames == 0:
            return None
        all_samples = struct.unpack(f"<{total_frames * channels}h", frames[: total_frames * 2 * channels])
        mono_samples = [
            sum(all_samples[i * channels : (i + 1) * channels]) // channels
            for i in range(total_frames)
        ]
        frames = struct.pack(f"<{len(mono_samples)}h", *mono_samples)

    return resample_pcm16_mono(frames, rate, 16_000)


def resolve_audio_mime_type(attachment: Any) -> str | None:
    raw_ct = str(getattr(attachment, "content_type", "") or "").split(";")[0].strip().lower()
    if raw_ct in SUPPORTED_AUDIO_MIME_TYPES:
        return SUPPORTED_AUDIO_MIME_TYPES[raw_ct]
    filename = str(getattr(attachment, "filename", "") or "").strip().lower()
    for ext, mime in _AUDIO_EXT_TO_MIME.items():
        if filename.endswith(ext):
            return mime
    return None


async def read_attachment_audio_bytes(
    attachment: Any,
    *,
    max_bytes: int = MAX_AUDIO_ATTACHMENT_BYTES,
) -> tuple[bytes, str] | None:
    """Descarga en memoria un archivo de audio adjunto de Discord (máximo 8 MB)."""
    mime_type = resolve_audio_mime_type(attachment)
    if mime_type is None:
        return None

    declared_size = getattr(attachment, "size", None)
    if isinstance(declared_size, int) and declared_size > max_bytes:
        return None

    read_fn = getattr(attachment, "read", None)
    if callable(read_fn):
        try:
            data = await read_fn()
            if data and len(data) <= max_bytes:
                return bytes(data), mime_type
            return None
        except Exception as error:
            logger.debug("audio attachment.read() failed, trying URL fallback: %s", error)

    url = str(getattr(attachment, "url", "") or "").strip()
    if not url:
        return None

    loop = asyncio.get_running_loop()

    def _download() -> bytes:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=8) as resp:
            chunk = resp.read(max_bytes + 1)
            if len(chunk) > max_bytes:
                raise ValueError("Audio attachment exceeded max allowed bytes.")
            return chunk

    try:
        data = await loop.run_in_executor(None, _download)
        return (data, mime_type) if data else None
    except Exception as error:
        logger.warning("Could not download Discord audio attachment: %s", error)
        return None


def parse_dueto_lines(script_text: str) -> list[tuple[str, str]]:
    """Extrae exactamente líneas de Veida y Copiloto para TTS multi-hablante."""
    lines: list[tuple[str, str]] = []
    for raw_line in (script_text or "").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        match = re.match(r"^(Veida|Copiloto)\s*:\s*(.+)$", line, flags=re.IGNORECASE)
        if match:
            speaker = "Veida" if match.group(1).casefold() == "veida" else "Copiloto"
            text = match.group(2).strip()
            if text:
                lines.append((speaker, text))
    if not lines:
        cleaned = (script_text or "").strip() or "Veida: Bueno, otro pedido humano sin instrucciones claras."
        lines = [
            ("Veida", cleaned[:400]),
            ("Copiloto", "Totalmente, |yeah| al menos mantenemos intacta la cuota gratuita."),
        ]
    elif len(lines) == 1:
        lines.append(("Copiloto", "Y por supuesto, <breath> sin gastar un centavo de más."))
    return lines[:6]


def _decode_inline_audio(data: Any) -> bytes:
    if not data:
        return b""
    if isinstance(data, str):
        try:
            return base64.b64decode(data, validate=True)
        except (binascii.Error, ValueError):
            return b""
    return bytes(data)


def _format_quota_error(error: Exception) -> str:
    if isinstance(error, DailyQuotaExceeded):
        return (
            f"Se alcanzó el límite diario de Gemini ({error.used}/{error.limit}). "
            "Se reinicia a la medianoche de America/Los_Angeles."
        )
    if isinstance(error, GlobalRateLimitExceeded):
        return (
            f"Se alcanzó el límite por minuto de Gemini ({error.limit}/min). "
            "Espera unos segundos e inténtalo de nuevo."
        )
    return "Se alcanzó el límite de cuota gratuita de Gemini."


def _is_api_error(error: Exception) -> bool:
    return errors is not None and isinstance(error, errors.APIError)


def _classify_rotatable_error(error: Exception) -> tuple[bool, bool]:
    """Devuelve (es_rotable, es_clave_invalida) ante 429/cuota o 401/403."""
    status = str(getattr(error, "code", None) or getattr(error, "status", None) or "").upper()
    if status in {"401", "403", "UNAUTHENTICATED", "PERMISSION_DENIED"}:
        return True, True
    if status in {"429", "RESOURCE_EXHAUSTED"}:
        return True, False
    msg = str(error).casefold()
    if "api key not valid" in msg or "permission_denied" in msg or "unauthenticated" in msg:
        return True, True
    if "429" in msg or "resource_exhausted" in msg or "quota" in msg:
        return True, False
    return False, False


class FreeTierGeminiApis:
    """Funciones adicionales de Gemini API diseñadas para la capa gratuita de AI Studio."""

    def __init__(self, answer_service: AnswerService) -> None:
        self._ai = answer_service

    async def _run_live_turn(
        self,
        *,
        scope: str,
        model: str,
        config: dict[str, Any],
        runner: Any,
    ) -> tuple[str, bytes]:
        if self._ai._client is not None:
            async with self._ai._client.aio.live.connect(model=model, config=config) as session:
                return await runner(session)

        candidate_keys = self._ai._key_pool.candidate_keys(scope)
        if not candidate_keys:
            raise RuntimeError("Falta el secreto GEMINI_API_KEY.")

        last_error: Exception | None = None
        for idx, api_key in enumerate(candidate_keys):
            client = self._ai._get_client_for_key(api_key)
            try:
                async with client.aio.live.connect(model=model, config=config) as session:
                    return await runner(session)
            except Exception as error:
                last_error = error
                rotatable, is_invalid = _classify_rotatable_error(error)
                if rotatable:
                    if is_invalid:
                        self._ai._key_pool.mark_invalid(api_key)
                    else:
                        self._ai._key_pool.mark_rate_limited(api_key, error_text=str(error))
                    if idx + 1 < len(candidate_keys):
                        logger.info("Retrying %s live session with next backup API key.", scope)
                        continue
                raise

        if last_error is not None:
            raise last_error
        raise RuntimeError("No se pudo iniciar la sesión Live.")

    async def _send_live_text(self, session: Any, prompt: str) -> None:
        send_client_content = getattr(session, "send_client_content", None)
        if callable(send_client_content):
            await send_client_content(
                turns={"role": "user", "parts": [{"text": prompt}]},
                turn_complete=True,
            )
            return
        send_fn = getattr(session, "send", None)
        if callable(send_fn):
            await send_fn(input=prompt, end_of_turn=True)
            return
        raise RuntimeError("La sesión Live API no soporta envío de texto.")

    async def _collect_live_turn(
        self,
        session: Any,
        *,
        timeout_s: float = 25.0,
    ) -> tuple[str, bytes]:
        pcm_chunks: list[bytes] = []
        text_parts: list[str] = []
        transcript_parts: list[str] = []

        async def _consume() -> None:
            async for message in session.receive():
                sc = getattr(message, "server_content", None)
                if sc is None:
                    continue
                out_tr = getattr(sc, "output_transcription", None)
                if out_tr and getattr(out_tr, "text", None):
                    transcript_parts.append(str(out_tr.text))
                model_turn = getattr(sc, "model_turn", None)
                if model_turn is not None:
                    for part in getattr(model_turn, "parts", None) or []:
                        inline = getattr(part, "inline_data", None)
                        if inline is not None and getattr(inline, "data", None):
                            decoded = _decode_inline_audio(inline.data)
                            if decoded:
                                pcm_chunks.append(decoded)
                        part_text = getattr(part, "text", None)
                        if part_text:
                            text_parts.append(str(part_text))
                if getattr(sc, "turn_complete", False):
                    break

        await asyncio.wait_for(_consume(), timeout=timeout_s)
        transcript = "".join(transcript_parts).strip() or "".join(text_parts).strip()
        pcm = b"".join(pcm_chunks)
        wav_bytes = pcm_l16_to_wav(pcm, sample_rate=24_000) if pcm else b""
        return transcript, wav_bytes

    async def live_voice_chat(
        self,
        prompt: str,
        *,
        voice_name: str | None = None,
        timeout_s: float = 25.0,
    ) -> tuple[str, bytes, bool]:
        """Consulta a Gemini Flash Live (`gemini-3.8-live`) obteniendo texto y audio WAV nativo."""
        cleaned = (prompt or "").strip()
        if not cleaned:
            return "Necesito que escribas algo para iniciar la sesión Live.", b"", False
        if len(cleaned) > MAX_QUESTION_LENGTH:
            return f"El mensaje supera el máximo de {MAX_QUESTION_LENGTH} caracteres.", b"", False
        if is_sexual_query(cleaned):
            return SEXUAL_REFUSAL_MESSAGE, b"", False

        try:
            await self._ai._quota.wait_and_reserve_text(sleep_fn=self._ai._sleep_fn)
        except (DailyQuotaExceeded, GlobalRateLimitExceeded) as q_err:
            return _format_quota_error(q_err), b"", False

        chosen_voice = (voice_name or self._ai.tts_voice or DEFAULT_TTS_VOICE).strip()
        live_config: dict[str, Any] = {
            "response_modalities": ["AUDIO"],
            "output_audio_transcription": {},
            "speech_config": {
                "voice_config": {"prebuilt_voice_config": {"voice_name": chosen_voice}}
            },
            "system_instruction": SYSTEM_PROMPT + "\nResponde de forma breve y directa (máximo 3 frases) para voz en vivo.",
        }

        async def _live_runner(session: Any) -> tuple[str, bytes]:
            await self._send_live_text(session, cleaned)
            return await self._collect_live_turn(session, timeout_s=timeout_s)

        try:
            transcript, wav_bytes = await self._run_live_turn(
                scope="live",
                model=LIVE_MODEL,
                config=live_config,
                runner=_live_runner,
            )
        except Exception as error:
            self._ai._quota.release_text()
            if _is_api_error(error):
                status_code = getattr(error, "code", None) or getattr(error, "status", None)
                return gemini_error_reply(status_code, model_name=LIVE_MODEL), b"", False
            logger.warning("Gemini Live session failed (%s): %s", type(error).__name__, error)
            return (
                f"No pude completar la sesión de {LIVE_MODEL} ({type(error).__name__}). "
                "Verifica la conexión o inténtalo en unos segundos.",
                b"",
                False,
            )

        if not transcript and not wav_bytes:
            self._ai._quota.release_text()
            return "Gemini Live no devolvió audio ni transcripción.", b"", False

        return transcript or "Audio generado por Gemini Flash Live.", wav_bytes, True

    async def translate_live_or_text(
        self,
        *,
        target_lang: str,
        text: str | None = None,
        audio_bytes: bytes | None = None,
        audio_mime: str | None = None,
        timeout_s: float = 25.0,
    ) -> tuple[str, bytes, bool]:
        """Traduce voz o texto usando `gemini-3.5-live-translate-preview` / `gemini-3.8-live`."""
        lang_code = normalize_language_code(target_lang)
        clean_text = (text or "").strip()

        if not clean_text and not audio_bytes:
            return "Proporciona un texto o adjunta un audio para traducir.", b"", False
        if clean_text and is_sexual_query(clean_text):
            return SEXUAL_REFUSAL_MESSAGE, b"", False

        try:
            await self._ai._quota.wait_and_reserve_text(sleep_fn=self._ai._sleep_fn)
        except (DailyQuotaExceeded, GlobalRateLimitExceeded) as q_err:
            return _format_quota_error(q_err), b"", False

        # Caso 1: Audio WAV -> Live Speech-to-Speech Translation (`gemini-3.5-live-translate-preview`)
        if audio_bytes:
            pcm_16k = wav_bytes_to_pcm16_16k(audio_bytes) if (audio_mime == "audio/wav") else None
            if pcm_16k:
                translate_config: dict[str, Any] = {
                    "response_modalities": ["AUDIO"],
                    "input_audio_transcription": {},
                    "output_audio_transcription": {},
                    "translation_config": {
                        "target_language_code": lang_code,
                        "echo_target_language": False,
                    },
                }
                async def _translate_audio_runner(session: Any) -> tuple[str, bytes]:
                    await session.send_realtime_input(
                        audio={"data": pcm_16k, "mime_type": "audio/pcm;rate=16000"}
                    )
                    send_rt = getattr(session, "send_realtime_input", None)
                    if callable(send_rt):
                        try:
                            await send_rt(audio_stream_end=True)
                        except TypeError:
                            pass
                    return await self._collect_live_turn(session, timeout_s=timeout_s)

                try:
                    transcript, wav_bytes = await self._run_live_turn(
                        scope="live",
                        model=LIVE_TRANSLATE_MODEL,
                        config=translate_config,
                        runner=_translate_audio_runner,
                    )
                    if transcript or wav_bytes:
                        return (
                            transcript or f"Audio traducido al idioma `{lang_code}`.",
                            wav_bytes,
                            True,
                        )
                except Exception as error:
                    logger.warning(
                        "Live translate (%s) fell back to Flash Lite (%s): %s",
                        LIVE_TRANSLATE_MODEL,
                        type(error).__name__,
                        error,
                    )

            # Fallback para audio comprimido (.ogg, .mp3, .webm) o si Live Translate falló
            if types is not None:
                try:
                    response = await self._ai._generate_content_with_retry(
                        _scope="live",
                        model=self._ai.model,
                        contents=[
                            types.Content(
                                role="user",
                                parts=[
                                    types.Part.from_bytes(
                                        data=audio_bytes,
                                        mime_type=audio_mime or "audio/ogg",
                                    ),
                                    types.Part.from_text(
                                        text=(
                                            f"Transcribe este audio y tradúcelo al idioma '{lang_code}'. "
                                            "Devuelve primero la traducción clara y breve."
                                        )
                                    ),
                                ],
                            )
                        ],
                        config=types.GenerateContentConfig(max_output_tokens=600),
                    )
                    out = (getattr(response, "text", None) or "").strip()
                    if out:
                        return out, b"", True
                except Exception as fallback_err:
                    self._ai._quota.release_text()
                    logger.warning("Audio translation fallback failed: %s", fallback_err)
                    return "No pude traducir ese archivo de audio.", b"", False

            self._ai._quota.release_text()
            return "No logré traducir el audio.", b"", False

        # Caso 2: Texto -> Gemini Flash Live (`gemini-3.8-live`) devuelve texto + audio hablado
        live_config: dict[str, Any] = {
            "response_modalities": ["AUDIO"],
            "output_audio_transcription": {},
            "speech_config": {
                "voice_config": {"prebuilt_voice_config": {"voice_name": self._ai.tts_voice}}
            },
            "system_instruction": (
                f"Eres un traductor preciso con voz serena. Traduce al código de idioma '{lang_code}' "
                "el texto del usuario y léelo en voz alta sin comentarios adicionales."
            ),
        }
        async def _translate_text_runner(session: Any) -> tuple[str, bytes]:
            await self._send_live_text(session, clean_text)
            return await self._collect_live_turn(session, timeout_s=timeout_s)

        try:
            transcript, wav_bytes = await self._run_live_turn(
                scope="live",
                model=LIVE_MODEL,
                config=live_config,
                runner=_translate_text_runner,
            )
            if transcript or wav_bytes:
                return transcript or f"Traducción ({lang_code}) lista en audio.", wav_bytes, True
        except Exception as live_err:
            logger.warning("Live text translation fallback (%s): %s", type(live_err).__name__, live_err)

        # Fallback a texto puro con gemini-3.1-flash-lite si Live API no está disponible
        if types is not None:
            try:
                response = await self._ai._generate_content_with_retry(
                    _scope="live",
                    model=self._ai.model,
                    contents=f"Traduce con precisión al idioma '{lang_code}' (solo la traducción):\n{clean_text}",
                    config=types.GenerateContentConfig(max_output_tokens=600),
                )
                out = (getattr(response, "text", None) or "").strip()
                if out:
                    return out, b"", True
            except Exception as err:
                self._ai._quota.release_text()
                if _is_api_error(err):
                    sc = getattr(err, "code", None) or getattr(err, "status", None)
                    return gemini_error_reply(sc, model_name=self._ai.model), b"", False
                return "No pude completar la traducción en este momento.", b"", False

        self._ai._quota.release_text()
        return "No pude completar la traducción.", b"", False

    async def _run_grounded_tool_query(
        self,
        *,
        prompt: str,
        tool_dict: dict[str, Any],
        link_kind: str | None = None,
        model_name: str | None = None,
    ) -> str:
        try:
            await self._ai._quota.wait_and_reserve_text(sleep_fn=self._ai._sleep_fn)
        except (DailyQuotaExceeded, GlobalRateLimitExceeded) as q_err:
            return _format_quota_error(q_err)

        active_model = model_name or self._ai.model
        if types is None:
            self._ai._quota.release_text()
            return "El SDK google-genai no está disponible en este entorno."

        try:
            response = await self._ai._generate_content_with_retry(
                _scope="tools",
                model=active_model,
                contents=prompt,
                config=types.GenerateContentConfig(
                    system_instruction=SYSTEM_PROMPT,
                    max_output_tokens=MAX_OUTPUT_TOKENS,
                    tools=[tool_dict],
                ),
            )
        except Exception as error:
            if _is_api_error(error):
                status_code = getattr(error, "code", None) or getattr(error, "status", None)
                if str(status_code).upper() in {"400", "INVALID_ARGUMENT"}:
                    self._ai._quota.release_text()
                    return "La herramienta solicitada no está habilitada para este proyecto o consulta."
                self._ai._quota.release_text()
                return gemini_error_reply(status_code, model_name=active_model)
            self._ai._quota.release_text()
            logger.warning("Grounded query failed (%s): %s", type(error).__name__, error)
            return "No pude consultar esa herramienta de Gemini en este momento."

        answer = (getattr(response, "text", None) or "").strip()
        if not answer:
            self._ai._quota.release_text()
            return "No obtuve información útil para esa consulta."

        if link_kind:
            links = extract_grounding_links(response, kind=link_kind, max_links=3)
            if links:
                formatted = "\n".join(f"- {title}: <{uri}>" for title, uri in links)
                answer = f"{answer}\n\n**Fuentes:**\n{formatted}"
        return answer

    async def search_web(self, query: str) -> str:
        cleaned = (query or "").strip()
        if not cleaned:
            return "Indica qué quieres que busque en la web."
        if len(cleaned) > MAX_QUESTION_LENGTH:
            return f"La búsqueda supera los {MAX_QUESTION_LENGTH} caracteres."
        if is_sexual_query(cleaned):
            return SEXUAL_REFUSAL_MESSAGE
        return await self._run_grounded_tool_query(
            prompt=cleaned,
            tool_dict={"google_search": {}},
            link_kind="web",
        )

    async def analyze_url(self, url: str, *, question: str | None = None) -> str:
        ok, url_or_err = is_safe_public_url(url)
        if not ok:
            return url_or_err
        q = (question or "").strip() or "Resume los puntos clave de esta página con precisión."
        if is_sexual_query(q):
            return SEXUAL_REFUSAL_MESSAGE
        return await self._run_grounded_tool_query(
            prompt=f"Analiza el contenido de {url_or_err}.\nPedido del usuario: {q}",
            tool_dict={"url_context": {}},
            link_kind=None,
        )

    async def search_maps(self, query: str) -> str:
        cleaned = (query or "").strip()
        if not cleaned:
            return "Indica un lugar, ciudad o tipo de sitio para buscar en Maps."
        if len(cleaned) > MAX_QUESTION_LENGTH:
            return f"La consulta supera los {MAX_QUESTION_LENGTH} caracteres."
        if is_sexual_query(cleaned):
            return SEXUAL_REFUSAL_MESSAGE
        return await self._run_grounded_tool_query(
            prompt=cleaned,
            tool_dict={"google_maps": {}},
            link_kind="maps",
        )

    async def deep_think(self, question: str, *, user_name: str | None = None) -> str:
        cleaned = (question or "").strip()
        if not cleaned:
            return "Dame un problema real para activar el modo de razonamiento profundo."
        if len(cleaned) > MAX_QUESTION_LENGTH:
            return f"La consulta supera los {MAX_QUESTION_LENGTH} caracteres."
        if is_sexual_query(cleaned):
            return SEXUAL_REFUSAL_MESSAGE

        try:
            await self._ai._quota.wait_and_reserve_text(sleep_fn=self._ai._sleep_fn)
        except (DailyQuotaExceeded, GlobalRateLimitExceeded) as q_err:
            return _format_quota_error(q_err)

        if types is None:
            self._ai._quota.release_text()
            return "El SDK google-genai no está disponible en este entorno."

        clean_user = (user_name or "").strip()
        prompt_text = f"[Usuario: {clean_user}]\n{cleaned}" if clean_user else cleaned
        try:
            try:
                response = await self._ai._generate_content_with_retry(
                    _scope="tools",
                    model=THINKING_MODEL,
                    contents=prompt_text,
                    config=types.GenerateContentConfig(
                        system_instruction=SYSTEM_PROMPT,
                        max_output_tokens=MAX_OUTPUT_TOKENS,
                        thinking_config=types.ThinkingConfig(thinking_level="HIGH"),
                    ),
                )
            except Exception as think_err:
                if _is_api_error(think_err):
                    sc = str(getattr(think_err, "code", None) or getattr(think_err, "status", None)).upper()
                    if sc in {"400", "INVALID_ARGUMENT"}:
                        response = await self._ai._generate_content_with_retry(
                            _scope="tools",
                            model=THINKING_MODEL,
                            contents=prompt_text,
                            config=types.GenerateContentConfig(
                                system_instruction=SYSTEM_PROMPT,
                                max_output_tokens=MAX_OUTPUT_TOKENS,
                            ),
                        )
                    else:
                        raise
                else:
                    raise
        except Exception as error:
            self._ai._quota.release_text()
            if _is_api_error(error):
                sc = getattr(error, "code", None) or getattr(error, "status", None)
                return gemini_error_reply(sc, model_name=THINKING_MODEL)
            logger.warning("Deep think failed (%s): %s", type(error).__name__, error)
            return "No logré completar el análisis profundo en este momento."

        out = (getattr(response, "text", None) or "").strip()
        if not out:
            self._ai._quota.release_text()
            return "Mi núcleo de razonamiento devolvió un silencio inquietante."
        return out

    async def transcribe_audio_attachment(self, audio_bytes: bytes, mime_type: str) -> str:
        if not audio_bytes:
            return "El archivo de audio está vacío."

        try:
            await self._ai._quota.wait_and_reserve_text(sleep_fn=self._ai._sleep_fn)
        except (DailyQuotaExceeded, GlobalRateLimitExceeded) as q_err:
            return _format_quota_error(q_err)

        if types is None:
            self._ai._quota.release_text()
            return "El SDK google-genai no está disponible en este entorno."

        try:
            response = await self._ai._generate_content_with_retry(
                _scope="transcribe",
                model=TRANSCRIBE_MODEL,
                contents=[
                    types.Content(
                        role="user",
                        parts=[
                            types.Part.from_bytes(data=audio_bytes, mime_type=mime_type),
                            types.Part.from_text(
                                text=(
                                    "Transcribe exactamente el habla de este audio. "
                                    "Devuelve únicamente el texto transcrito, sin JSON ni explicaciones."
                                )
                            ),
                        ],
                    )
                ],
            )
        except Exception as error:
            self._ai._quota.release_text()
            if _is_api_error(error):
                sc = getattr(error, "code", None) or getattr(error, "status", None)
                return gemini_error_reply(sc, model_name=TRANSCRIBE_MODEL)
            logger.warning("Audio transcription failed (%s): %s", type(error).__name__, error)
            return "No pude transcribir ese audio en este momento."

        transcript = (getattr(response, "text", None) or "").strip()
        if not transcript:
            self._ai._quota.release_text()
            return "No detecté voz comprensible en el archivo."
        return transcript

    async def generate_dueto(
        self,
        topic: str,
        *,
        voice_veida: str | None = None,
        voice_copiloto: str = "Kore",
    ) -> tuple[str, bytes, bool]:
        """Genera un diálogo corto a 2 voces con `gemini-3.8-flash-tts` (Voice Design)."""
        cleaned = (topic or "").strip()
        if not cleaned:
            return "Indica un tema para el diálogo a dos voces.", b"", False
        if len(cleaned) > 400:
            return "El tema del dueto debe tener máximo 400 caracteres.", b"", False
        if is_sexual_query(cleaned):
            return SEXUAL_REFUSAL_MESSAGE, b"", False

        if not self._ai.has_text_quota() or not self._ai.has_tts_quota():
            return (
                "No alcanza la cuota diaria gratuita restante (se requiere 1 turno de texto y 1 de TTS).",
                b"",
                False,
            )

        try:
            await self._ai._quota.wait_and_reserve_text(sleep_fn=self._ai._sleep_fn)
        except (DailyQuotaExceeded, GlobalRateLimitExceeded) as q_err:
            return _format_quota_error(q_err), b"", False

        if types is None:
            self._ai._quota.release_text()
            return "El SDK google-genai no está disponible en este entorno.", b"", False

        script_prompt = (
            f"Escribe un diálogo cómico muy corto en español (exactamente 4 líneas, máximo 50 palabras en total) "
            f"sobre: '{cleaned}'.\n"
            "Formato OBLIGATORIO:\n"
            "Veida: <frase sarcástica de supercomputadora>\n"
            "Copiloto: <respuesta breve, puedes usar |yeah| o <breath>>\n"
            "Veida: <remate seco>\n"
            "Copiloto: <cierre breve>\n"
            "Sin comillas ni texto extra."
        )
        try:
            script_resp = await self._ai._generate_content_with_retry(
                model=self._ai.model or DEFAULT_MODEL,
                contents=script_prompt,
                config=types.GenerateContentConfig(max_output_tokens=250),
            )
            script_text = (getattr(script_resp, "text", None) or "").strip()
        except Exception as error:
            self._ai._quota.release_text()
            if _is_api_error(error):
                sc = getattr(error, "code", None) or getattr(error, "status", None)
                return gemini_error_reply(sc, model_name=self._ai.model), b"", False
            return "No pude redactar el guion del dueto.", b"", False

        dialogue = parse_dueto_lines(script_text)
        pretty_script = "\n".join(f"**{spk}:** {txt}" for spk, txt in dialogue)

        try:
            await self._ai._quota.wait_and_reserve_tts(sleep_fn=self._ai._sleep_fn)
        except (DailyQuotaExceeded, GlobalRateLimitExceeded) as q_err:
            return f"{pretty_script}\n\n*({_format_quota_error(q_err)})*", b"", False

        parts_payload = [
            {
                "text": f"{speaker}: {line}",
                "speech_metadata": {
                    "speaker": speaker,
                    "style": (
                        "Dry, composed masculine synthetic supercomputer"
                        if speaker == "Veida"
                        else "Curious, expressive bright co-host"
                    ),
                },
            }
            for speaker, line in dialogue
        ]
        veida_voice = (voice_veida or self._ai.tts_voice or DEFAULT_TTS_VOICE).strip()
        tts_config = {
            "response_modalities": ["AUDIO"],
            "speech_config": {
                "multi_speaker_voice_config": {
                    "speaker_voice_configs": [
                        {
                            "speaker": "Veida",
                            "voice_config": {"prebuilt_voice_config": {"voice_name": veida_voice}},
                        },
                        {
                            "speaker": "Copiloto",
                            "voice_config": {"prebuilt_voice_config": {"voice_name": voice_copiloto}},
                        },
                    ]
                }
            },
        }
        try:
            tts_resp = await self._ai._generate_content_with_retry(
                _scope="tts",
                model=MULTI_SPEAKER_TTS_MODEL,
                contents=[{"role": "user", "parts": parts_payload}],
                config=tts_config,
            )
            candidates = getattr(tts_resp, "candidates", None) or []
            content = getattr(candidates[0], "content", None) if candidates else None
            parts = getattr(content, "parts", None) or []
            inline_data = next(
                (
                    getattr(part, "inline_data", None)
                    for part in parts
                    if getattr(getattr(part, "inline_data", None), "data", None)
                ),
                None,
            )
            raw_audio = getattr(inline_data, "data", None) if inline_data is not None else None
            mime_type = getattr(inline_data, "mime_type", None) if inline_data is not None else None
            audio_bytes = _decode_inline_audio(raw_audio)
            if not audio_bytes:
                raise RuntimeError("Empty multi-speaker TTS output")
            wav_bytes = ensure_tts_wav(audio_bytes, mime_type)
            return pretty_script, wav_bytes, True
        except Exception as tts_err:
            self._ai._quota.release_tts()
            logger.warning("Multi-speaker TTS (%s) failed: %s", MULTI_SPEAKER_TTS_MODEL, tts_err)
            return f"{pretty_script}\n\n*(No pude sintetizar el audio del dueto.)*", b"", False

    async def save_faq(
        self,
        question: str,
        answer: str,
        *,
        guild_id: int | None = None,
    ) -> tuple[bool, str]:
        q = (question or "").strip()
        a = (answer or "").strip()
        if not q or not a:
            return False, "Debes indicar tanto la pregunta como la respuesta."
        if is_sexual_query(q) or is_sexual_query(a):
            return False, SEXUAL_REFUSAL_MESSAGE
        stored = await self._ai._semantic_cache.store(
            q,
            a,
            tags=["faq", "manual"],
            metadata={"guild_id": str(guild_id or "")},
        )
        if not stored:
            return False, "No pude guardar la FAQ en el caché semántico (revisa `GEMINI_EMBEDDING_API_KEY` / `GEMINI_API_KEY` o longitud mínima)."
        return True, f"Guardado en memoria semántica (`gemini-embedding-2`): **{q[:80]}**."
