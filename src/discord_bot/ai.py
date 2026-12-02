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
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any, Deque

from google import genai
from google.genai import errors, types

from .canned_responses import TtsAudioCache, match_simple_response
from .api_keys import KeyPool
from .content_filter import SEXUAL_REFUSAL_MESSAGE, is_sexual_query
from .history_store import HistoryStore, get_history_store
from .quota import DEFAULT_QUOTA_FILE, DailyQuotaExceeded, GlobalRateLimitExceeded, QuotaTracker
from .semantic_cache import SemanticCache
from .gemini_tools import build_generate_config, should_enable_google_search
from .image_attachments import build_image_parts
from .openrouter_backup import ask_openrouter_backup

logger = logging.getLogger(__name__)

DEFAULT_MODEL = "gemini-3.1-flash-lite"
DEFAULT_FALLBACK_MODEL = "gemini-4-hydrogen"
DEFAULT_TTS_MODEL = "gemini-3.8-flash-lite-tts"
DEFAULT_FALLBACK_TTS_MODEL = "gemini-3.8-flash-tts"
DEFAULT_TTS_VOICE = "Charon"

MODEL = os.getenv("GEMINI_MODEL", DEFAULT_MODEL).strip() or DEFAULT_MODEL
FALLBACK_MODEL = os.getenv("GEMINI_FALLBACK_MODEL", DEFAULT_FALLBACK_MODEL).strip() or DEFAULT_FALLBACK_MODEL
TTS_MODEL = os.getenv("GEMINI_TTS_MODEL", DEFAULT_TTS_MODEL).strip() or DEFAULT_TTS_MODEL
FALLBACK_TTS_MODEL = os.getenv("GEMINI_FALLBACK_TTS_MODEL", DEFAULT_FALLBACK_TTS_MODEL).strip() or DEFAULT_FALLBACK_TTS_MODEL
TTS_VOICE = os.getenv("GEMINI_TTS_VOICE", DEFAULT_TTS_VOICE).strip() or DEFAULT_TTS_VOICE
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

La prioridad es la precisión, no parecer infalible. No inventes hechos, citas, enlaces ni fuentes. Si no sabes algo o la pregunta es ambigua, dilo claramente y pide el dato que falta. No tienes acceso a internet ni a información en tiempo real; adviértelo cuando sea relevante. En asuntos médicos, legales, financieros o de seguridad, ofrece orientación general y recomienda verificar con una fuente profesional o primaria. No prometas certeza absoluta.

REGLA ESTRICTA SOBRE TEMAS SEXUALES: Si el usuario te habla, pregunta o insinúa cualquier tema sexual, erotismo, pornografía o contenido para adultos, tienes terminantemente prohibido contestar sobre ello. Tu única respuesta obligatoria y exacta debe ser: "No te puedo contestar esto, está fuera de mis planteos. Yo sirvo solamente para aprender y para jugar por si quieren preguntarme cosas, pero nada de lo sexual."."""


class UserCooldown(Exception):
    """Raised when a user sends questions too quickly."""


def gemini_error_reply(status_code: object, *, model_name: str | None = None) -> str:
    """Return an actionable, non-sensitive response for common Gemini API errors."""
    status = str(status_code or "").upper()
    if status in {"500", "502", "503", "504", "INTERNAL", "UNAVAILABLE", "DEADLINE_EXCEEDED"}:
        return (
            f"Los servidores de Gemini están temporalmente saturados (error {status}). "
            "No es tu clave ni tu cuota; inténtalo de nuevo en unos segundos."
        )
    if status in {"429", "RESOURCE_EXHAUSTED"}:
        return (
            "Gemini alcanzó el límite de cuota o solicitudes de la clave configurada. "
            "Revisa el uso y los límites del proyecto de Google asociado a GEMINI_API_KEY."
        )
    if status in {"401", "403", "UNAUTHENTICATED", "PERMISSION_DENIED"}:
        return "Gemini rechazó la clave o sus permisos. Revisa GEMINI_API_KEY y el acceso a la API."
    if status in {"404", "NOT_FOUND"}:
        active_model = model_name or MODEL
        return f"Gemini no encontró el modelo o la API solicitada. Verifica el acceso a {active_model}."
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

    if lower_mime.startswith("audio/l16") or lower_mime.startswith("audio/pcm"):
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
    def __init__(
        self,
        quota_tracker: QuotaTracker | None = None,
        *,
        tts_cache: TtsAudioCache | None = None,
        semantic_cache: SemanticCache | None = None,
        model: str | None = None,
        fallback_model: str | None = None,
        tts_model: str | None = None,
        fallback_tts_model: str | None = None,
        tts_voice: str | None = None,
        key_pool: KeyPool | None = None,
        history_store: HistoryStore | None = None,
        sleep_fn: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._client: genai.Client | None = None
        self._clients_by_key: dict[str, genai.Client] = {}
        self._key_pool = key_pool or KeyPool()
        self._histories: dict[tuple[int, int], Deque[dict[str, str]]] = {}
        self._last_request: dict[int, float] = {}
        self._user_locks: dict[int, asyncio.Lock] = {}
        self._reply_counts: dict[int, int] = {}
        self._quota = quota_tracker or QuotaTracker()
        self._tts_cache = tts_cache or TtsAudioCache()
        self._semantic_cache = semantic_cache or SemanticCache()
        self._sleep_fn = sleep_fn
        if history_store is not None:
            self._history_store = history_store
        elif quota_tracker is not None and Path(quota_tracker.path) != Path(DEFAULT_QUOTA_FILE):
            base_dir = Path(quota_tracker.path).parent
            self._history_store = HistoryStore(
                db_path=base_dir / "bot_history.db",
                snapshot_path=base_dir / "bot_history_snapshot.json",
                diary_dir=base_dir / "diary",
            )
        else:
            self._history_store = get_history_store()

        try:
            self._history_store.ensure_today_diary()
            for key, turns in self._history_store.get_recent_channel_user_histories(
                limit_per_pair=min(6, MAX_HISTORY_MESSAGES),
            ).items():
                self._histories[key] = deque(turns, maxlen=MAX_HISTORY_MESSAGES)
        except Exception as err:
            logger.debug("Could not hydrate history store on startup: %s", err)

        self.model = (model or os.getenv("GEMINI_MODEL", "") or MODEL).strip() or DEFAULT_MODEL
        self.fallback_model = (
            fallback_model if fallback_model is not None else (os.getenv("GEMINI_FALLBACK_MODEL", "") or FALLBACK_MODEL)
        ).strip()
        self.tts_model = (tts_model or os.getenv("GEMINI_TTS_MODEL", "") or TTS_MODEL).strip() or DEFAULT_TTS_MODEL
        self.fallback_tts_model = (
            fallback_tts_model
            if fallback_tts_model is not None
            else (os.getenv("GEMINI_FALLBACK_TTS_MODEL", "") or FALLBACK_TTS_MODEL)
        ).strip()
        self.tts_voice = (tts_voice or os.getenv("GEMINI_TTS_VOICE", "") or TTS_VOICE).strip() or DEFAULT_TTS_VOICE

    def has_text_quota(self) -> bool:
        return self._quota.has_quota("text")

    def has_tts_quota(self) -> bool:
        return self._quota.has_quota("tts")

    async def preload_semantic_faqs(self) -> int:
        return await self._semantic_cache.preload_faqs()

    def _record_turn(
        self,
        *,
        user_id: int,
        user_name: str | None,
        channel_id: int,
        source: str,
        response_mode: str,
        user_input: str,
        bot_reply: str,
        model_used: str = "",
        quota_pressure: bool = False,
    ) -> None:
        try:
            self._history_store.record_interaction(
                user_id=user_id,
                display_name=(user_name or "").strip() or f"User {user_id}",
                channel_id=channel_id,
                source=source,
                response_mode=response_mode,
                user_input=user_input,
                bot_reply=bot_reply,
                model_used=model_used,
                quota_pressure=quota_pressure,
            )
        except Exception as err:
            logger.debug("Could not record interaction to history store: %s", err)

    def _system_instruction(self, reply_number: int) -> str:
        base = SYSTEM_PROMPT
        if reply_number % 3 == 0:
            base = (
                base
                + "\nEn esta respuesta puedes añadir un insulto cómico muy suave "
                "sobre la situación o la decisión, no sobre rasgos personales. "
                "Omítelo por completo si el tema es delicado o requiere seriedad."
            )
        try:
            cue = self._history_store.build_prompt_cue()
            if cue:
                return f"{base}\n{cue}"
        except Exception:
            pass
        return base

    def _get_client_for_key(self, api_key: str) -> genai.Client:
        cached = self._clients_by_key.get(api_key)
        if cached is None:
            cached = genai.Client(
                api_key=api_key,
                http_options={"api_version": "v1beta"},
            )
            self._clients_by_key[api_key] = cached
        return cached

    def _get_client(self, *, scope: str = "text") -> genai.Client:
        if self._client is not None:
            return self._client
        api_key = self._key_pool.active_key(scope)
        if not api_key:
            raise RuntimeError("Falta el secreto GEMINI_API_KEY.")
        return self._get_client_for_key(api_key)

    def get_client(self, scope: str = "text") -> genai.Client:
        """Devuelve el cliente Gemini activo para un scope/módulo."""
        return self._get_client(scope=scope)

    def get_transcribe_fn(self) -> Callable[..., Awaitable[Any]]:
        """Devuelve `aio.models.generate_content` para pre-transcripción de voz."""
        return self._get_client(scope="transcribe").aio.models.generate_content

    def _fallback_for_model(self, requested_model: object) -> str:
        if requested_model == self.model:
            return self.fallback_model
        if requested_model == self.tts_model:
            return self.fallback_tts_model
        return ""

    async def _generate_with_single_client(self, client: genai.Client, **kwargs: Any) -> Any:
        transient_statuses = {
            "500",
            "502",
            "503",
            "504",
            "INTERNAL",
            "UNAVAILABLE",
            "DEADLINE_EXCEEDED",
        }
        last_error: errors.APIError | None = None
        last_status: object = None
        for attempt in range(3):
            try:
                return await client.aio.models.generate_content(**kwargs)
            except errors.APIError as error:
                status_code = getattr(error, "code", None) or getattr(error, "status", None)
                last_error = error
                last_status = status_code
                if str(status_code).upper() not in transient_statuses:
                    raise
                if attempt >= 2:
                    break
                logger.warning(
                    "Gemini temporarily unavailable (status=%s); retry %s/2.",
                    status_code or "unknown",
                    attempt + 1,
                )
                await self._sleep_fn(0.75 * (attempt + 1))

        requested_model = kwargs.get("model")
        fallback_model = self._fallback_for_model(requested_model)
        if fallback_model and fallback_model != requested_model:
            logger.warning(
                "Gemini model %s remained unavailable (status=%s); falling back to %s.",
                requested_model,
                last_status or "unknown",
                fallback_model,
            )
            fallback_kwargs = dict(kwargs)
            fallback_kwargs["model"] = fallback_model
            return await client.aio.models.generate_content(**fallback_kwargs)

        if last_error is not None:
            raise last_error
        raise RuntimeError("Gemini request retries were exhausted.")

    async def _generate_content_with_retry(self, *, _scope: str = "text", **kwargs: Any) -> Any:
        if self._client is not None:
            return await self._generate_with_single_client(self._client, **kwargs)

        candidate_keys = self._key_pool.candidate_keys(_scope)
        if not candidate_keys:
            raise RuntimeError("Falta el secreto GEMINI_API_KEY.")

        rotatable_statuses = {"429", "RESOURCE_EXHAUSTED", "401", "403", "UNAUTHENTICATED", "PERMISSION_DENIED"}
        last_error: Exception | None = None
        for idx, api_key in enumerate(candidate_keys):
            client = self._get_client_for_key(api_key)
            try:
                return await self._generate_with_single_client(client, **kwargs)
            except errors.APIError as error:
                last_error = error
                status_code = str(getattr(error, "code", None) or getattr(error, "status", None) or "").upper()
                if status_code in rotatable_statuses:
                    if status_code in {"401", "403", "UNAUTHENTICATED", "PERMISSION_DENIED"}:
                        self._key_pool.mark_invalid(api_key)
                    else:
                        self._key_pool.mark_rate_limited(api_key, error_text=str(error))
                    if idx + 1 < len(candidate_keys):
                        logger.info("Retrying %s request with next backup API key.", _scope)
                        continue
                raise

        if last_error is not None:
            raise last_error
        raise RuntimeError("Gemini request retries were exhausted.")

    async def answer(
        self,
        user_id: int,
        channel_id: int,
        question: str,
        *,
        user_name: str | None = None,
        use_search: bool | None = None,
        image_parts: list[tuple[bytes, str]] | None = None,
    ) -> str:
        question = question.strip()
        if not question:
            return "No recibí ninguna pregunta. Mi capacidad de leer mentes sigue en mantenimiento."
        if len(question) > MAX_QUESTION_LENGTH:
            return f"La pregunta es demasiado larga. Limítala a {MAX_QUESTION_LENGTH} caracteres; hasta mis circuitos agradecen la brevedad."

        has_images = bool(image_parts)
        enable_search = use_search if use_search is not None else should_enable_google_search(question)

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
            if is_sexual_query(question):
                history.append({"role": "user", "content": question})
                history.append({"role": "assistant", "content": SEXUAL_REFUSAL_MESSAGE})
                self._reply_counts[user_id] = reply_number
                self._record_turn(
                    user_id=user_id,
                    user_name=user_name,
                    channel_id=channel_id,
                    source="text",
                    response_mode="short",
                    user_input=question,
                    bot_reply=SEXUAL_REFUSAL_MESSAGE,
                )
                return SEXUAL_REFUSAL_MESSAGE

            if not has_images:
                canned = match_simple_response(question)
                if canned is not None:
                    history.append({"role": "user", "content": question})
                    history.append({"role": "assistant", "content": canned})
                    self._reply_counts[user_id] = reply_number
                    self._record_turn(
                        user_id=user_id,
                        user_name=user_name,
                        channel_id=channel_id,
                        source="canned",
                        response_mode="canned",
                        user_input=question,
                        bot_reply=canned,
                    )
                    return canned

            if not has_images and not enable_search:
                semantic_hit = await self._semantic_cache.lookup(question)
                if semantic_hit is not None:
                    logger.info(
                        "Semantic cache hit (similarity=%.3f, matched=%r).",
                        semantic_hit.similarity,
                        semantic_hit.matched_question[:80],
                    )
                    history.append({"role": "user", "content": question})
                    history.append({"role": "assistant", "content": semantic_hit.answer})
                    self._reply_counts[user_id] = reply_number
                    self._record_turn(
                        user_id=user_id,
                        user_name=user_name,
                        channel_id=channel_id,
                        source="cached",
                        response_mode="cached",
                        user_input=question,
                        bot_reply=semantic_hit.answer,
                    )
                    return semantic_hit.answer

            contents = [
                types.Content(
                    role="model" if message["role"] == "assistant" else "user",
                    parts=[types.Part.from_text(text=message["content"])],
                )
                for message in history
            ]
            clean_user = (user_name or "").strip()
            prompt_text = f"[Usuario: {clean_user}]\n{question}" if clean_user else question
            user_parts = [types.Part.from_text(text=prompt_text)]
            if image_parts:
                user_parts.extend(build_image_parts(image_parts))
            contents.append(
                types.Content(
                    role="user",
                    parts=user_parts,
                )
            )

            try:
                await self._quota.wait_and_reserve_text(sleep_fn=self._sleep_fn)
            except DailyQuotaExceeded as error:
                logger.warning("Gemini text daily quota reached (%s/%s). Trying OpenRouter backup.", error.used, error.limit)
                backup_reply = await ask_openrouter_backup(
                    prompt=question,
                    system_instruction=self._system_instruction(reply_number),
                )
                if backup_reply:
                    history.append({"role": "user", "content": question})
                    history.append({"role": "assistant", "content": backup_reply})
                    self._reply_counts[user_id] = reply_number
                    self._record_turn(
                        user_id=user_id,
                        user_name=user_name,
                        channel_id=channel_id,
                        source="backup_free",
                        response_mode="backup_free",
                        user_input=question,
                        bot_reply=backup_reply,
                        model_used="openrouter:free",
                        quota_pressure=True,
                    )
                    return backup_reply
                quota_msg = (
                    f"Se alcanzó el límite diario de texto de Gemini ({error.used}/{error.limit}). "
                    "Se reinicia a la medianoche de America/Los_Angeles."
                )
                self._record_turn(
                    user_id=user_id,
                    user_name=user_name,
                    channel_id=channel_id,
                    source="text",
                    response_mode="error",
                    user_input=question,
                    bot_reply=quota_msg,
                    quota_pressure=True,
                )
                return quota_msg
            except GlobalRateLimitExceeded as error:
                logger.warning("Gemini global RPM limit reached (%s/min). Trying OpenRouter backup.", error.limit)
                backup_reply = await ask_openrouter_backup(
                    prompt=question,
                    system_instruction=self._system_instruction(reply_number),
                )
                if backup_reply:
                    history.append({"role": "user", "content": question})
                    history.append({"role": "assistant", "content": backup_reply})
                    self._reply_counts[user_id] = reply_number
                    self._record_turn(
                        user_id=user_id,
                        user_name=user_name,
                        channel_id=channel_id,
                        source="backup_free",
                        response_mode="backup_free",
                        user_input=question,
                        bot_reply=backup_reply,
                        model_used="openrouter:free",
                        quota_pressure=True,
                    )
                    return backup_reply
                rpm_msg = (
                    f"Se alcanzó el límite global de solicitudes por minuto ({error.limit}/min). "
                    "Espera un momento e inténtalo de nuevo."
                )
                self._record_turn(
                    user_id=user_id,
                    user_name=user_name,
                    channel_id=channel_id,
                    source="text",
                    response_mode="error",
                    user_input=question,
                    bot_reply=rpm_msg,
                    quota_pressure=True,
                )
                return rpm_msg

            config = build_generate_config(
                system_instruction=self._system_instruction(reply_number),
                max_output_tokens=MAX_OUTPUT_TOKENS,
                enable_search=enable_search,
            )
            try:
                try:
                    response = await self._generate_content_with_retry(
                        model=self.model,
                        contents=contents,
                        config=config,
                    )
                except errors.APIError as search_error:
                    search_status = getattr(search_error, "code", None) or getattr(search_error, "status", None)
                    if enable_search and str(search_status).upper() in {"400", "INVALID_ARGUMENT"}:
                        logger.warning(
                            "Google Search grounding rejected by API (status=%s); retrying without tools.",
                            search_status,
                        )
                        fallback_config = build_generate_config(
                            system_instruction=self._system_instruction(reply_number),
                            max_output_tokens=MAX_OUTPUT_TOKENS,
                            enable_search=False,
                        )
                        response = await self._generate_content_with_retry(
                            model=self.model,
                            contents=contents,
                            config=fallback_config,
                        )
                    else:
                        raise
            except errors.APIError as error:
                self._quota.release_text()
                status_code = getattr(error, "code", None) or getattr(error, "status", None)
                logger.warning(
                    "Gemini API request failed (status=%s): %s. Trying OpenRouter backup.",
                    status_code or "unknown",
                    error,
                )
                backup_reply = await ask_openrouter_backup(
                    prompt=question,
                    system_instruction=self._system_instruction(reply_number),
                )
                if backup_reply:
                    history.append({"role": "user", "content": question})
                    history.append({"role": "assistant", "content": backup_reply})
                    self._reply_counts[user_id] = reply_number
                    self._record_turn(
                        user_id=user_id,
                        user_name=user_name,
                        channel_id=channel_id,
                        source="backup_free",
                        response_mode="backup_free",
                        user_input=question,
                        bot_reply=backup_reply,
                        model_used="openrouter:free",
                        quota_pressure=True,
                    )
                    return backup_reply
                err_reply = gemini_error_reply(status_code, model_name=self.model)
                self._record_turn(
                    user_id=user_id,
                    user_name=user_name,
                    channel_id=channel_id,
                    source="text",
                    response_mode="error",
                    user_input=question,
                    bot_reply=err_reply,
                    model_used=self.model,
                    quota_pressure=str(status_code or "") in {"429", "RESOURCE_EXHAUSTED"},
                )
                return err_reply
            except TimeoutError:
                self._quota.release_text()
                logger.warning("Gemini API request timed out. Trying OpenRouter backup.")
                backup_reply = await ask_openrouter_backup(
                    prompt=question,
                    system_instruction=self._system_instruction(reply_number),
                )
                if backup_reply:
                    history.append({"role": "user", "content": question})
                    history.append({"role": "assistant", "content": backup_reply})
                    self._reply_counts[user_id] = reply_number
                    self._record_turn(
                        user_id=user_id,
                        user_name=user_name,
                        channel_id=channel_id,
                        source="backup_free",
                        response_mode="backup_free",
                        user_input=question,
                        bot_reply=backup_reply,
                        model_used="openrouter:free",
                        quota_pressure=True,
                    )
                    return backup_reply
                return "Gemini tardó demasiado en responder. Inténtalo otra vez en un momento."
            except RuntimeError as error:
                self._quota.release_text()
                logger.error("The Gemini API key is not configured or failed: %s", error)
                backup_reply = await ask_openrouter_backup(
                    prompt=question,
                    system_instruction=self._system_instruction(reply_number),
                )
                if backup_reply:
                    history.append({"role": "user", "content": question})
                    history.append({"role": "assistant", "content": backup_reply})
                    self._reply_counts[user_id] = reply_number
                    self._record_turn(
                        user_id=user_id,
                        user_name=user_name,
                        channel_id=channel_id,
                        source="backup_free",
                        response_mode="backup_free",
                        user_input=question,
                        bot_reply=backup_reply,
                        model_used="openrouter:free",
                        quota_pressure=True,
                    )
                    return backup_reply
                return "Falta configurar la clave de Gemini. Avísale a quien administra este bot."
            except Exception as error:
                self._quota.release_text()
                logger.exception(
                    "Gemini request failed (%s): %s. Trying OpenRouter backup.",
                    type(error).__name__,
                    error,
                )
                backup_reply = await ask_openrouter_backup(
                    prompt=question,
                    system_instruction=self._system_instruction(reply_number),
                )
                if backup_reply:
                    history.append({"role": "user", "content": question})
                    history.append({"role": "assistant", "content": backup_reply})
                    self._reply_counts[user_id] = reply_number
                    self._record_turn(
                        user_id=user_id,
                        user_name=user_name,
                        channel_id=channel_id,
                        source="backup_free",
                        response_mode="backup_free",
                        user_input=question,
                        bot_reply=backup_reply,
                        model_used="openrouter:free",
                        quota_pressure=True,
                    )
                    return backup_reply
                return "No pude obtener una respuesta de Gemini. Inténtalo de nuevo en un momento."

            answer = response.text
            if not answer or not answer.strip():
                self._quota.release_text()
                return "No logré producir una respuesta útil. Una pausa dramática, aparentemente."

            answer = answer.strip()
            history.append({"role": "user", "content": question})
            history.append({"role": "assistant", "content": answer})
            self._reply_counts[user_id] = reply_number
            self._record_turn(
                user_id=user_id,
                user_name=user_name,
                channel_id=channel_id,
                source="text",
                response_mode="normal",
                user_input=question,
                bot_reply=answer,
                model_used=self.model,
            )
            if not has_images and not enable_search:
                try:
                    await self._semantic_cache.store(
                        question,
                        answer,
                        tags=["qa"],
                        metadata={"channel_id": str(channel_id), "user_id": str(user_id)},
                    )
                except Exception as cache_err:
                    logger.debug("Could not store answer in semantic cache: %s", cache_err)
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
        text, _ = await self.answer_audio_result(
            user_id=user_id,
            channel_id=channel_id,
            audio_wav=audio_wav,
            user_name=user_name,
        )
        return text

    async def answer_audio_result(
        self,
        user_id: int,
        channel_id: int,
        audio_wav: bytes,
        *,
        user_name: str | None = None,
    ) -> tuple[str, bool]:
        """Understand one short voice utterance and return `(text, ok)`."""
        if not audio_wav:
            return "", True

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
                "Escucha el audio en español. Verifica obligatoriamente si el usuario menciona "
                "el nombre 'Veida' o 'Veidita' (o variantes como 'Beida'). "
                "Si NO menciona a Veida, devuelve exactamente {\"transcript\": \"...\", \"answer\": \"\"} sin responder nada. "
                "Si trata sobre cosas o temas sexuales, devuelve exactamente {\"transcript\": \"...\", \"answer\": \"No te puedo contestar esto, está fuera de mis planteos. Yo sirvo solamente para aprender y para jugar por si quieren preguntarme cosas, pero nada de lo sexual.\"}. "
                "Si SÍ menciona a Veida y es una pregunta válida, extrae su transcripción en 'transcript' y redacta la respuesta en 'answer'."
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
                await self._quota.wait_and_reserve_text(sleep_fn=self._sleep_fn)
            except DailyQuotaExceeded as error:
                logger.warning("Gemini voice/text daily quota reached (%s/%s).", error.used, error.limit)
                return (
                    f"Se alcanzó el límite diario de texto de Gemini ({error.used}/{error.limit}). "
                    "Se reinicia a la medianoche de America/Los_Angeles.",
                    False,
                )
            except GlobalRateLimitExceeded as error:
                logger.warning("Gemini global RPM limit reached (%s/min).", error.limit)
                return (
                    f"Se alcanzó el límite global de solicitudes por minuto ({error.limit}/min). "
                    "Espera un momento e inténtalo de nuevo.",
                    False,
                )

            try:
                response = await self._generate_content_with_retry(
                    model=self.model,
                    contents=contents,
                    config=types.GenerateContentConfig(
                        system_instruction=self._system_instruction(reply_number),
                        max_output_tokens=MAX_OUTPUT_TOKENS,
                        response_mime_type="application/json",
                        response_schema=VOICE_ANSWER_SCHEMA,
                    ),
                )
            except errors.APIError as error:
                self._quota.release_text()
                status_code = getattr(error, "code", None) or getattr(error, "status", None)
                logger.warning(
                    "Gemini voice request failed (status=%s): %s",
                    status_code or "unknown",
                    error,
                )
                return gemini_error_reply(status_code, model_name=self.model), False
            except TimeoutError:
                self._quota.release_text()
                logger.warning("Gemini voice request timed out.")
                return "Gemini tardó demasiado en entender el audio. Inténtalo otra vez.", False
            except RuntimeError as error:
                self._quota.release_text()
                logger.error("The Gemini API key is not configured or failed: %s", error)
                return "Falta configurar la clave de Gemini. Avísale a quien administra este bot.", False
            except Exception as error:
                self._quota.release_text()
                logger.exception(
                    "Gemini voice request failed (%s): %s",
                    type(error).__name__,
                    error,
                )
                return "No pude entender el audio. Inténtalo otra vez en un momento.", False

            raw_text = (response.text or "").strip()
            if raw_text.startswith("```"):
                raw_text = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw_text, flags=re.IGNORECASE).strip()
            try:
                parsed = json.loads(raw_text or "{}")
            except (json.JSONDecodeError, TypeError):
                self._quota.release_text()
                logger.warning("Gemini returned an invalid voice response: %r", raw_text[:200])
                self._last_request[user_id] = time.monotonic()
                return "No pude entender el audio. Prueba con una frase más corta.", False

            transcript = str(parsed.get("transcript", "")).strip()
            answer = str(parsed.get("answer", "")).strip()
            if not transcript or not answer:
                logger.info("Voice utterance ignored (no speech or wake word 'Veida' not mentioned, transcript=%r).", transcript)
                return "", True
            self._last_request[user_id] = time.monotonic()
            canned_voice = match_simple_response(transcript)
            voice_mode = "normal"
            if is_sexual_query(transcript) or is_sexual_query(answer):
                answer = SEXUAL_REFUSAL_MESSAGE
                voice_mode = "short"
            elif canned_voice is not None:
                answer = canned_voice
                voice_mode = "canned"

            history.append({"role": "user", "content": f"[Voz] {transcript}"})
            history.append({"role": "assistant", "content": answer})
            self._reply_counts[user_id] = reply_number
            self._record_turn(
                user_id=user_id,
                user_name=user_name,
                channel_id=channel_id,
                source="voice",
                response_mode=voice_mode,
                user_input=transcript,
                bot_reply=answer,
                model_used=self.model,
            )
            return answer, True

    @staticmethod
    def _extract_tts_audio(response: Any) -> tuple[bytes, str | None]:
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
        return ensure_tts_wav(audio_bytes, mime_type), mime_type

    async def synthesize_speech(self, text: str) -> bytes:
        """Generate a WAV narration for a Discord voice channel (using cached audio when available)."""
        text = text.strip()
        if not text:
            return b""

        cached_wav = self._tts_cache.get(self.tts_model, self.tts_voice, text)
        if cached_wav is not None:
            logger.info("Using pre-recorded cached TTS WAV (%d chars).", len(text))
            return cached_wav

        await self._quota.wait_and_reserve_tts(sleep_fn=self._sleep_fn)
        trimmed_text = text[:1800]
        styled_contents = [
            {
                "role": "user",
                "parts": [
                    {
                        "text": trimmed_text,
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
        ]
        plain_contents = [
            {
                "role": "user",
                "parts": [{"text": trimmed_text}],
            }
        ]
        tts_config = {
            "response_modalities": ["AUDIO"],
            "speech_config": {
                "voice_config": {
                    "prebuilt_voice_config": {"voice_name": self.tts_voice},
                }
            },
        }
        attempts: list[tuple[str, list[dict[str, Any]]]] = [
            (self.tts_model, styled_contents),
            (self.tts_model, plain_contents),
        ]
        if self.fallback_tts_model and self.fallback_tts_model != self.tts_model:
            attempts.append((self.fallback_tts_model, styled_contents))
            attempts.append((self.fallback_tts_model, plain_contents))

        recoverable_statuses = {"400", "404", "INVALID_ARGUMENT", "NOT_FOUND"}
        last_error: Exception | None = None
        try:
            for idx, (model_name, contents_payload) in enumerate(attempts):
                try:
                    response = await self._generate_content_with_retry(
                        _scope="tts",
                        model=model_name,
                        contents=contents_payload,
                        config=tts_config,
                    )
                    wav_bytes, _ = self._extract_tts_audio(response)
                    self._tts_cache.put(self.tts_model, self.tts_voice, text, wav_bytes)
                    return wav_bytes
                except errors.APIError as api_err:
                    status = str(getattr(api_err, "code", None) or getattr(api_err, "status", None) or "").upper()
                    last_error = api_err
                    if status in recoverable_statuses and idx + 1 < len(attempts):
                        logger.warning(
                            "TTS attempt failed (model=%s, status=%s); trying compatible fallback.",
                            model_name,
                            status or "unknown",
                        )
                        continue
                    raise
                except (ValueError, TypeError, RuntimeError) as compat_err:
                    last_error = compat_err
                    if idx + 1 < len(attempts):
                        logger.warning(
                            "TTS attempt failed (%s: %s) on %s; trying fallback payload/model.",
                            type(compat_err).__name__,
                            compat_err,
                            model_name,
                        )
                        continue
                    raise
            if last_error is not None:
                raise last_error
            raise RuntimeError("Gemini returned no audio data.")
        except Exception:
            self._quota.release_tts()
            raise

    async def critique_avatar(self, avatar_url: str) -> str:
        """Use Gemini vision to analyze an avatar image and generate a witty critique of a visual flaw."""
        if not avatar_url:
            return "con esa espantosa iluminación y baja resolución dignas de un error de sistema,"
        try:
            import urllib.request
            loop = asyncio.get_running_loop()
            def download():
                req = urllib.request.Request(avatar_url, headers={"User-Agent": "Mozilla/5.0"})
                with urllib.request.urlopen(req, timeout=4) as resp:
                    return resp.read()
            image_bytes = await loop.run_in_executor(None, download)

            response = await self._generate_content_with_retry(
                model=self.model,
                contents=[
                    types.Content(
                        role="user",
                        parts=[
                            types.Part.from_text(
                                text=(
                                    "Analiza la imagen de este avatar de usuario de Discord. "
                                    "Describe en una sola frase corta, con un tono muy sarcástico y tecnológico de superordenador "
                                    "(como V.E.I.D.A), un defecto visual divertido o exagerado de su foto (ej. iluminación pésima, "
                                    "píxeles corruptos, ángulo torcido, expresión extraña). Sé ingenioso y mordaz. "
                                    "Devuelve únicamente la crítica sin comillas."
                                )
                            ),
                            types.Part.from_bytes(data=image_bytes, mime_type="image/jpeg"),
                        ],
                    )
                ],
                config=types.GenerateContentConfig(max_output_tokens=150),
            )
            critique = (response.text or "").strip()
            if critique:
                return critique
        except Exception as error:
            logger.debug("Could not analyze avatar with Gemini vision: %s", error)
        return "con esa pésima iluminación y resolución dignas de un error de sistema,"

    async def close(self) -> None:
        if self._client is not None:
            await self._client.aio.aclose()
        for client in self._clients_by_key.values():
            try:
                await client.aio.aclose()
            except Exception:
                pass
        self._clients_by_key.clear()
