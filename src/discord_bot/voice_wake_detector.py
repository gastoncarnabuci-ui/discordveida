from __future__ import annotations

import io
import logging
import math
import os
import re
import struct
import sys
import unicodedata
import wave
from typing import Any

try:
    from google.genai import types
except ModuleNotFoundError:  # pragma: no cover - entornos sin google-genai instalado
    types = None  # type: ignore[assignment]

logger = logging.getLogger(__name__)

TRANSCRIBE_MODEL = "gemini-3.5-transcribe"
DEFAULT_VAD_RMS_THRESHOLD = 180.0

_WAKE_PHONETIC_RE = re.compile(
    r"\b(?:veida|veidita|beida|beidita|veyda|beyda|veda|veid[ao]|v\s+e\s+i\s+d\s+a)\b",
    re.IGNORECASE,
)


def compute_wav_rms(audio_wav: bytes) -> float:
    """Calcula la energía RMS del audio WAV (16-bit PCM) sin librerías externas."""
    if not audio_wav or len(audio_wav) < 44 or audio_wav[:4] != b"RIFF":
        return 0.0
    try:
        with wave.open(io.BytesIO(audio_wav), "rb") as wf:
            sampwidth = wf.getsampwidth()
            frames = wf.readframes(wf.getnframes())
        if not frames or sampwidth != 2:
            return 0.0
        total_samples = len(frames) // 2
        if total_samples == 0:
            return 0.0
        samples = struct.unpack(f"<{total_samples}h", frames[: total_samples * 2])
        sum_sq = sum(s * s for s in samples)
        return math.sqrt(sum_sq / total_samples)
    except Exception as error:
        logger.debug("Could not compute WAV RMS: %s", error)
        return 0.0


def normalize_transcript_text(text: str) -> str:
    cleaned = unicodedata.normalize("NFKD", text or "")
    cleaned = "".join(ch for ch in cleaned if not unicodedata.combining(ch))
    return cleaned.casefold().strip()


def contains_wake_word(transcript: str) -> bool:
    """Comprueba localmente si aparece 'veida', 'beida' o variante fonética cercana."""
    normalized = normalize_transcript_text(transcript)
    if not normalized:
        return False
    return bool(_WAKE_PHONETIC_RE.search(normalized))


def strip_wake_word(transcript: str) -> str:
    """Limpia el wake word inicial para entregar una pregunta más limpia al LLM."""
    cleaned = (transcript or "").strip()
    stripped = _WAKE_PHONETIC_RE.sub("", cleaned).strip(" ,:.-")
    stripped = re.sub(r"\s{2,}", " ", stripped).strip()
    return stripped or cleaned


def _parse_rms_threshold() -> float:
    raw = os.getenv("VOICE_VAD_RMS_THRESHOLD", "").strip()
    if not raw:
        return DEFAULT_VAD_RMS_THRESHOLD
    try:
        return max(0.0, float(raw))
    except ValueError:
        return DEFAULT_VAD_RMS_THRESHOLD


class VoiceWakeGate:
    """Etapa previa en /escuchar: VAD RMS -> gemini-3.5-transcribe -> chequeo local de wake word."""

    def __init__(
        self,
        *,
        rms_threshold: float | None = None,
        transcribe_model: str = TRANSCRIBE_MODEL,
        enabled: bool | None = None,
    ) -> None:
        self.rms_threshold = (
            float(rms_threshold) if rms_threshold is not None else _parse_rms_threshold()
        )
        self.transcribe_model = (
            os.getenv("GEMINI_TRANSCRIBE_MODEL", "").strip() or transcribe_model
        )
        self._explicit_enabled = enabled

    def is_enabled(self) -> bool:
        if self._explicit_enabled is not None:
            return self._explicit_enabled
        if "unittest" in sys.modules:
            return False
        raw = os.getenv("VOICE_PRE_TRANSCRIBE_WAKE", "1").strip().casefold()
        return raw not in {"0", "false", "no", "off"}

    async def transcribe_plain(self, generate_fn: Any, audio_wav: bytes) -> str | None:
        """Transcribe audio a texto plano usando `gemini-3.5-transcribe` (sin JSON)."""
        prompt_text = (
            "Transcribe exactamente lo que se dice en este audio en español. "
            "Devuelve únicamente el texto transcrito, sin explicaciones ni formato JSON. "
            "Si no hay voz clara, devuelve una cadena vacía."
        )
        if types is not None:
            contents: Any = [
                types.Content(
                    role="user",
                    parts=[
                        types.Part.from_bytes(data=audio_wav, mime_type="audio/wav"),
                        types.Part.from_text(text=prompt_text),
                    ],
                )
            ]
        else:
            contents = [
                {
                    "role": "user",
                    "parts": [
                        {"inline_data": {"data": audio_wav, "mime_type": "audio/wav"}},
                        {"text": prompt_text},
                    ],
                }
            ]
        try:
            response = await generate_fn(
                model=self.transcribe_model,
                contents=contents,
            )
            return (getattr(response, "text", None) or "").strip()
        except Exception as error:
            logger.warning("Voice pre-transcription with %s failed: %s", self.transcribe_model, error)
            return None

    async def gate_utterance(
        self,
        generate_fn: Any,
        audio_wav: bytes,
    ) -> tuple[bool, str, str]:
        """Retorna (debe_responder, transcript, pregunta_limpia).

        Si no supera el umbral RMS o no contiene 'veida'/'beida', corta antes de gastar
        cuota en el modelo generativo y TTS.
        """
        if not audio_wav:
            return False, "", ""

        rms = compute_wav_rms(audio_wav)
        if rms < self.rms_threshold:
            logger.debug("Voice utterance below VAD RMS threshold (%.1f < %.1f).", rms, self.rms_threshold)
            return False, "", ""

        transcript = await self.transcribe_plain(generate_fn, audio_wav)
        if transcript is None:
            # Fallback seguro: si falla gemini-3.5-transcribe, permitir flujo original
            raise RuntimeError("Transcription stage failed")

        if not transcript or not contains_wake_word(transcript):
            logger.info("Voice wake word not detected locally (transcript=%r); skipping LLM.", transcript[:80])
            return False, transcript, ""

        return True, transcript, strip_wake_word(transcript)
