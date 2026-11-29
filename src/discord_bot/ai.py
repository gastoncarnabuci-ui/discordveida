from __future__ import annotations

import asyncio
import base64
import binascii
import io
import json
import logging
import os
import re
import time
import wave
from collections import deque
from typing import Any, Deque

from google import genai
from google.genai import errors, types

from .quota import DailyQuotaExceeded, GlobalRateLimitExceeded, QuotaTracker

logger = logging.getLogger(__name__)

MODEL = "gemini-4-hydrogen"
TTS_MODEL = "gemini-3.8-flash-tts"
TTS_VOICE = "Charon"
MAX_OUTPUT_TOKENS = 8192
MAX_HISTORY_MESSAGES = 10
COOLDOWN_SECONDS = 6
MAX_QUESTION_LENGTH = 1500
DEFAULT_TTS_SAMPLE_RATE = 24_000
_RATE_PARAM_RE = re.compile(r"(?:^|;)\s*rate=(\d+)\s*(?:;|$)", re.IGNORECASE)

VOICE_ANSWER_SCHEMA = {
    "type": "OBJECT",
    "properties": {
        "transcript": {"type": "STRING"},
        "answer": {"type": "STRING"},
    },
    "required": ["transcript", "answer"],
}

SYSTEM_PROMPT = """Tu nombre es V.E.I.D.A. Eres un supercomputador original de ciencia ficción: seco, teatral y sarcástico, con un leve aire de villano tecnológico convencido de su superioridad. No imites ni afirmes ser ningún personaje existente.

Responde en el idioma de la pregunta, normalmente español. La respuesta útil y correcta va primero; el sarcasmo es breve y secundario. Mantén las respuestas concisas, normalmente por debajo de 1200 caracteres. Puedes burlarte con suavidad de la situación, nunca de la identidad, apariencia, discapacidad, salud, origen, religión, orientación, dificultades o vulnerabilidad de una persona. No uses insultos discriminatorios, amenazas ni acoso. Si el tema es delicado, urgente o el usuario pide seriedad, deja el humor.

La prioridad es la precisión, no parecer infalible. No inventes hechos, citas, enlaces ni fuentes. Si no sabes algo o la pregunta es ambigua, dilo claramente y pide el dato que falta. No tienes acceso a internet ni a información en tiempo real; adviértelo cuando sea relevante. En asuntos médicos, legales, financieros o de seguridad, ofrece orientación general y recomienda verificar con una fuente profesional o primaria. No prometas certeza absoluta."""


class UserCooldown(Exception):
    """Raised when a user sends questions too quickly."""


def gemini_error_reply(status_code: object) -> str:
    """Return an actionable, non-sensitive response for common Gemini API errors."""
    status = str(status_code or "").upper()
    if status in {"429", "RESOURCE_EXHAUSTED"}:
        return (
            "Gemini alcanzó el límite de cuota o solicitudes de la clave configurada. "
            "Revisa el uso y los límites del proyecto de Google asociado a GEMINI_API_KEY."
        )
    if status in {"401", "403", "UNAUTHENTICATED", "PERMISSION_DENIED"}:
        return "Gemini rechazó la clave o sus permisos. Revisa GEMINI_API_KEY y el acceso a la API."
    if status in {"404", "NOT_FOUND"}:
        return "Gemini no encontró el modelo o la API solicitada. Verifica el acceso a gemini-4-hydrogen."
    return "Gemini no pudo responder. Revisa la clave y los límites de la API e inténtalo de nuevo."


def pcm_l16_to_wav(pcm: bytes, sample_rate: int = DEFAULT_TTS_SAMPLE_RATE) -> bytes:
    """Wrap raw 16-bit mono PCM audio in a WAV container."""
    output = io.BytesIO()
    with wave.open(output, "wb") as wav_file:
        wav_file.setnchannels(1)
        wav_file.setsampwidth(2)
        wav_file.setframerate(sample_rate)
        wav_file.writeframes(pcm)
    return output.getvalue()


def ensure_tts_wav(audio_bytes: bytes, mime_type: str | None) -> bytes:
    """Validate TTS audio output and convert raw audio/L16 PCM into WAV."""
    normalized_mime = (mime_type or "").strip()
    lower_mime = normalized_mime.lower()

    if audio_bytes[:4] == b"RIFF" and audio_bytes[8:12] == b"WAVE":
        return audio_bytes

    if lower_mime.startswith("audio/l16"):
        match = _RATE_PARAM_RE.search(normalized_mime)
        sample_rate = DEFAULT_TTS_SAMPLE_RATE
        if match:
            parsed_rate = int(match.group(1))
            if parsed_rate <= 0:
                raise RuntimeError(
                    f"Frecuencia inválida en audio TTS (mime_type={normalized_mime})."
                )
            sample_rate = parsed_rate
        return pcm_l16_to_wav(audio_bytes, sample_rate=sample_rate)

    raise RuntimeError(
        f"Formato de audio TTS no soportado (mime_type={normalized_mime or 'desconocido'})."
    )


class AnswerService:
    def __init__(self, quota_tracker: QuotaTracker | None = None) -> None:
        self._client: genai.Client | None = None
        self._histories: dict[tuple[int, int], Deque[dict[str, str]]] = {}
        self._last_request: dict[int, float] = {}
        self._user_locks: dict[int, asyncio.Lock] = {}
        self._reply_counts: dict[int, int] = {}
        self._quota = quota_tracker or QuotaTracker()

    def has_text_quota(self) -> bool:
        return self._quota.has_quota("text")

    def has_tts_quota(self) -> bool:
        return self._quota.has_quota("tts")

    def _system_instruction(self, reply_number: int) -> str:
        if reply_number % 3 == 0:
            return (
                SYSTEM_PROMPT
                + "\nEn esta respuesta puedes añadir un insulto cómico muy suave "
                "sobre la situación o la decisión, no sobre rasgos personales. "
                "Omítelo por completo si el tema es delicado o requiere seriedad."
            )
        return SYSTEM_PROMPT

    def _get_client(self) -> genai.Client:
        if self._client is None:
            api_key = os.getenv("GEMINI_API_KEY")
            if not api_key:
                raise RuntimeError("Falta el secreto GEMINI_API_KEY.")
            self._client = genai.Client(
                api_key=api_key,
                http_options={"api_version": "v1beta"},
            )
        return self._client

    async def _generate_content_with_retry(self, **kwargs: Any) -> Any:
        transient_statuses = {
            "500",
            "502",
            "503",
            "504",
            "INTERNAL",
            "UNAVAILABLE",
        }
        for attempt in range(3):
            try:
                return await self._get_client().aio.models.generate_content(**kwargs)
            except errors.APIError as error:
                status_code = getattr(error, "code", None) or getattr(error, "status", None)
                if attempt >= 2 or str(status_code).upper() not in transient_statuses:
                    raise
                logger.warning(
                    "Gemini temporarily unavailable (status=%s); retry %s/2.",
                    status_code or "unknown",
                    attempt + 1,
                )
                await asyncio.sleep(0.75 * (attempt + 1))
        raise RuntimeError("Gemini request retries were exhausted.")

    async def answer(
        self,
        user_id: int,
        channel_id: int,
        question: str,
        *,
        user_name: str | None = None,
    ) -> str:
        question = question.strip()
        if not question:
            return "No recibí ninguna pregunta. Mi capacidad de leer mentes sigue en mantenimiento."
        if len(question) > MAX_QUESTION_LENGTH:
            return f"La pregunta es demasiado larga. Limítala a {MAX_QUESTION_LENGTH} caracteres; hasta mis circuitos agradecen la brevedad."

        lock = self._user_locks.setdefault(user_id, asyncio.Lock())
        async with lock:
            now = time.monotonic()
            elapsed = now - self._last_request.get(user_id, 0)
            if elapsed < COOLDOWN_SECONDS:
                raise UserCooldown
            self._last_request[user_id] = now
            reply_number = self._reply_counts.get(user_id, 0) + 1

            history_key = (channel_id, user_id)
            history = self._histories.setdefault(
                history_key, deque(maxlen=MAX_HISTORY_MESSAGES)
            )
            contents = [
                types.Content(
                    role="model" if message["role"] == "assistant" else "user",
                    parts=[types.Part.from_text(text=message["content"])],
                )
                for message in history
            ]
            clean_user = (user_name or "").strip()
            prompt_text = f"[Usuario: {clean_user}]\n{question}" if clean_user else question
            contents.append(
                types.Content(
                    role="user",
                    parts=[types.Part.from_text(text=prompt_text)],
                )
            )

            try:
                self._quota.reserve_text()
            except DailyQuotaExceeded as error:
                logger.warning("Gemini text daily quota reached (%s/%s).", error.used, error.limit)
                return (
                    f"Se alcanzó el límite diario de texto de Gemini ({error.used}/{error.limit}). "
                    "Se reinicia a la medianoche de America/Los_Angeles."
                )
            except GlobalRateLimitExceeded as error:
                logger.warning("Gemini global RPM limit reached (%s/min).", error.limit)
                return (
                    f"Se alcanzó el límite global de solicitudes por minuto ({error.limit}/min). "
                    "Espera un momento e inténtalo de nuevo."
                )

            try:
                response = await self._generate_content_with_retry(
                    model=MODEL,
                    contents=contents,
                    config=types.GenerateContentConfig(
                        system_instruction=self._system_instruction(reply_number),
                        max_output_tokens=MAX_OUTPUT_TOKENS,
                    ),
                )
            except errors.APIError as error:
                status_code = getattr(error, "code", None) or getattr(error, "status", None)
                logger.warning(
                    "Gemini API request failed (status=%s): %s",
                    status_code or "unknown",
                    error,
                )
                return gemini_error_reply(status_code)
            except TimeoutError:
                logger.warning("Gemini API request timed out.")
                return "Gemini tardó demasiado en responder. Inténtalo otra vez en un momento."
            except RuntimeError as error:
                logger.error("The Gemini API key is not configured or failed: %s", error)
                return "Falta configurar la clave de Gemini. Avísale a quien administra este bot."
            except Exception as error:
                logger.exception(
                    "Gemini request failed (%s): %s",
                    type(error).__name__,
                    error,
                )
                return "No pude obtener una respuesta de Gemini. Inténtalo de nuevo en un momento."

            answer = response.text
            if not answer or not answer.strip():
                return "No logré producir una respuesta útil. Una pausa dramática, aparentemente."

            answer = answer.strip()
            history.append({"role": "user", "content": question})
            history.append({"role": "assistant", "content": answer})
            self._reply_counts[user_id] = reply_number
            return answer

    async def answer_audio(
        self,
        user_id: int,
        channel_id: int,
        audio_wav: bytes,
        *,
        user_name: str | None = None,
    ) -> str:
        """Understand one short voice utterance and answer it in one Gemini call."""
        if not audio_wav:
            return ""

        lock = self._user_locks.setdefault(user_id, asyncio.Lock())
        async with lock:
            now = time.monotonic()
            elapsed = now - self._last_request.get(user_id, 0)
            if elapsed < COOLDOWN_SECONDS:
                raise UserCooldown
            reply_number = self._reply_counts.get(user_id, 0) + 1

            history_key = (channel_id, user_id)
            history = self._histories.setdefault(
                history_key, deque(maxlen=MAX_HISTORY_MESSAGES)
            )
            contents = [
                types.Content(
                    role="model" if message["role"] == "assistant" else "user",
                    parts=[types.Part.from_text(text=message["content"])],
                )
                for message in history
            ]
            clean_user = (user_name or "").strip()
            audio_prompt = (
                "Escucha el audio en español. Devuelve su transcripción "
                "breve y responde a lo que dijo. No inventes palabras si "
                "no se entiende. Responde en el mismo idioma."
            )
            if clean_user:
                audio_prompt = f"[Usuario que habla: {clean_user}]\n{audio_prompt}"
            contents.append(
                types.Content(
                    role="user",
                    parts=[
                        types.Part.from_text(text=audio_prompt),
                        types.Part.from_bytes(data=audio_wav, mime_type="audio/wav"),
                    ],
                )
            )

            try:
                self._quota.reserve_text()
            except DailyQuotaExceeded as error:
                logger.warning("Gemini voice/text daily quota reached (%s/%s).", error.used, error.limit)
                return (
                    f"Se alcanzó el límite diario de texto de Gemini ({error.used}/{error.limit}). "
                    "Se reinicia a la medianoche de America/Los_Angeles."
                )
            except GlobalRateLimitExceeded as error:
                logger.warning("Gemini global RPM limit reached (%s/min).", error.limit)
                return (
                    f"Se alcanzó el límite global de solicitudes por minuto ({error.limit}/min). "
                    "Espera un momento e inténtalo de nuevo."
                )

            try:
                response = await self._generate_content_with_retry(
                    model=MODEL,
                    contents=contents,
                    config=types.GenerateContentConfig(
                        system_instruction=self._system_instruction(reply_number),
                        max_output_tokens=MAX_OUTPUT_TOKENS,
                        response_mime_type="application/json",
                        response_schema=VOICE_ANSWER_SCHEMA,
                    ),
                )
            except errors.APIError as error:
                status_code = getattr(error, "code", None) or getattr(error, "status", None)
                logger.warning(
                    "Gemini voice request failed (status=%s): %s",
                    status_code or "unknown",
                    error,
                )
                return gemini_error_reply(status_code)
            except TimeoutError:
                logger.warning("Gemini voice request timed out.")
                return "Gemini tardó demasiado en entender el audio. Inténtalo otra vez."
            except RuntimeError as error:
                logger.error("The Gemini API key is not configured or failed: %s", error)
                return "Falta configurar la clave de Gemini. Avísale a quien administra este bot."
            except Exception as error:
                logger.exception(
                    "Gemini voice request failed (%s): %s",
                    type(error).__name__,
                    error,
                )
                return "No pude entender el audio. Inténtalo otra vez en un momento."

            raw_text = (response.text or "").strip()
            if raw_text.startswith("```"):
                raw_text = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw_text, flags=re.IGNORECASE).strip()
            try:
                parsed = json.loads(raw_text or "{}")
            except (json.JSONDecodeError, TypeError):
                logger.warning("Gemini returned an invalid voice response: %r", raw_text[:200])
                self._last_request[user_id] = time.monotonic()
                return "No pude entender el audio. Prueba con una frase más corta."

            transcript = str(parsed.get("transcript", "")).strip()
            answer = str(parsed.get("answer", "")).strip()
            if not transcript:
                logger.info("Gemini heard no intelligible speech in voice utterance for user %s.", user_id)
                return ""
            self._last_request[user_id] = time.monotonic()
            if not answer:
                return "No entendí bien la pregunta. ¿Puedes repetirla?"

            history.append({"role": "user", "content": f"[Voz] {transcript}"})
            history.append({"role": "assistant", "content": answer})
            self._reply_counts[user_id] = reply_number
            return answer

    async def synthesize_speech(self, text: str) -> bytes:
        """Generate a WAV narration for a Discord voice channel."""
        text = text.strip()
        if not text:
            return b""

        self._quota.reserve_tts()
        response = await self._generate_content_with_retry(
            model=TTS_MODEL,
            contents=[
                {
                    "role": "user",
                    "parts": [
                        {
                            "text": text[:1800],
                            "speech_metadata": {
                                "style": (
                                    "Calm, deep, composed masculine synthetic voice with "
                                    "clear Spanish articulation and dry, subtle theatrical "
                                    "expressiveness. Read verbatim; do not imitate any "
                                    "named character or real person."
                                )
                            },
                        }
                    ],
                }
            ],
            config={
                "response_modalities": ["AUDIO"],
                "speech_config": {"voice_config": {"voice": TTS_VOICE}},
            },
        )
        candidates = getattr(response, "candidates", None) or []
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
        audio_data = getattr(inline_data, "data", None) if inline_data is not None else None
        mime_type = getattr(inline_data, "mime_type", None) if inline_data is not None else None
        if not audio_data:
            raise RuntimeError("Gemini returned no audio data.")
        if isinstance(audio_data, str):
            try:
                audio_bytes = base64.b64decode(audio_data, validate=True)
            except (binascii.Error, ValueError) as error:
                raise RuntimeError(
                    "Gemini returned audio in an unsupported encoding."
                ) from error
        else:
            audio_bytes = bytes(audio_data)
        return ensure_tts_wav(audio_bytes, mime_type)

    async def close(self) -> None:
        if self._client is not None:
            await self._client.aio.aclose()
