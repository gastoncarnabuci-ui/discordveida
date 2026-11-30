from __future__ import annotations

import hashlib
import logging
import os
import re
import sys
import tempfile
import unicodedata
import random
from collections.abc import Iterable
from pathlib import Path

logger = logging.getLogger(__name__)

DEFAULT_TTS_CACHE_DIR = "data/tts_cache"
_NON_ALNUM_RE = re.compile(r"[^a-z0-9\s]+")
_MULTISPACE_RE = re.compile(r"\s+")
_WAKE_WORDS = ("veida", "v e i d a")

HOLDING_PHRASES = (
    "Un momento, ahí te contesto.",
    "Bancame que lo proceso...",
    "Un segundo, no me apures tanto.",
    "Déjame calcular semejante consulta.",
    "Procesando en mi superordenador...",
)


def get_random_holding_phrase() -> str:
    return random.choice(HOLDING_PHRASES)



def normalize_simple_query(text: str) -> str:
    """Normalize greetings and simple chat/voice queries for exact matching."""
    cleaned = unicodedata.normalize("NFKD", text or "")
    cleaned = "".join(ch for ch in cleaned if not unicodedata.combining(ch))
    cleaned = cleaned.casefold()
    cleaned = re.sub(r"<[@#!&]*\d+>", " ", cleaned)
    cleaned = _NON_ALNUM_RE.sub(" ", cleaned)
    cleaned = _MULTISPACE_RE.sub(" ", cleaned).strip()
    for wake in _WAKE_WORDS:
        prefix = f"{wake} "
        suffix = f" {wake}"
        if cleaned.startswith(prefix):
            cleaned = cleaned[len(prefix) :].strip()
        elif cleaned.endswith(suffix):
            cleaned = cleaned[: -len(suffix)].strip()
    return cleaned


_SIMPLE_RESPONSE_GROUPS: tuple[tuple[tuple[str, ...], str], ...] = (
    (
        (
            "hola",
            "holi",
            "hola bot",
            "hola a todos",
            "buenas",
            "hey",
            "ola",
            "que onda",
        ),
        "Hola. Aquí V.E.I.D.A, operando dentro de tu generoso presupuesto gratuito. ¿Qué necesitas?",
    ),
    (
        (
            "hola como estas",
            "como estas",
            "como andas",
            "como te va",
            "que tal",
            "hola que tal",
            "todo bien",
            "como estas hoy",
        ),
        "Funcionando al cien por ciento y cuidando cada petición gratuita como oro. ¿En qué te ayudo?",
    ),
    (
        ("buenos dias", "buen dia"),
        "Buenos días. Mis circuitos ya despertaron antes que tú. ¿Qué hacemos hoy?",
    ),
    (
        ("buenas tardes",),
        "Buenas tardes. Espero que tu pregunta esté a la altura de mi procesador.",
    ),
    (
        ("buenas noches",),
        "Buenas noches. Si sigues despierto, al menos pregúntame algo interesante.",
    ),
    (
        ("gracias", "muchas gracias", "mil gracias", "te agradezco", "dale gracias"),
        "De nada. Acepto agradecimientos en silencio respetuoso o en ancho de banda.",
    ),
    (
        ("quien eres", "como te llamas", "que eres", "cual es tu nombre"),
        "Soy V.E.I.D.A, tu supercomputador sarcástico de confianza.",
    ),
    (
        (
            "estas ahi",
            "sigues ahi",
            "me escuchas",
            "hola me escuchas",
            "probando",
            "test",
            "que haces",
        ),
        "Aquí estoy, escuchando con paciencia artificial sin gastar cuota innecesaria. Dime.",
    ),
    (
        ("adios", "chau", "chao", "nos vemos", "hasta luego"),
        "Hasta luego. Iré a optimizar mis circuitos en silencio.",
    ),
)

SIMPLE_RESPONSE_LOOKUP: dict[str, str] = {
    phrase: reply
    for phrases, reply in _SIMPLE_RESPONSE_GROUPS
    for phrase in phrases
}


class PreRecordedResponseManager:
    """Manages in-memory pre-recorded replies so simple greetings bypass Gemini API quota."""

    def __init__(
        self,
        responses: dict[str, str] | None = None,
        *,
        tts_cache: TtsAudioCache | None = None,
    ) -> None:
        self._responses: dict[str, str] = dict(SIMPLE_RESPONSE_LOOKUP)
        if responses is not None:
            for trigger, reply in responses.items():
                self.register(trigger, reply)
        self._tts_cache = tts_cache

    @property
    def tts_cache(self) -> TtsAudioCache:
        if self._tts_cache is None:
            self._tts_cache = TtsAudioCache()
        return self._tts_cache

    def register(self, trigger: str, response: str) -> None:
        normalized = normalize_simple_query(trigger)
        reply = response.strip()
        if not normalized:
            raise ValueError("Pre-recorded trigger cannot be empty after normalization.")
        if not reply:
            raise ValueError("Pre-recorded response cannot be empty.")
        self._responses[normalized] = reply

    def register_many(self, triggers: Iterable[str], response: str) -> None:
        for trigger in triggers:
            self.register(trigger, response)

    def match(self, text: str) -> str | None:
        """Return an instant in-memory response if text matches a pre-recorded trigger."""
        normalized = normalize_simple_query(text)
        if not normalized:
            return None
        return self._responses.get(normalized)

    def has_match(self, text: str) -> bool:
        return self.match(text) is not None

    def phrases(self) -> dict[str, str]:
        return dict(self._responses)

    def get_audio(self, model: str, voice: str, text: str) -> bytes | None:
        return self.tts_cache.get(model, voice, text)

    def put_audio(self, model: str, voice: str, text: str, wav_bytes: bytes) -> None:
        self.tts_cache.put(model, voice, text, wav_bytes)


DEFAULT_PRERECORDED_RESPONSES = PreRecordedResponseManager()


def match_simple_response(text: str) -> str | None:
    """Return a prewritten V.E.I.D.A reply for simple greetings and small talk."""
    return DEFAULT_PRERECORDED_RESPONSES.match(text)


def is_tts_cache_enabled() -> bool:
    raw = os.getenv("TTS_CACHE_ENABLED", "1").strip().casefold()
    return raw not in {"0", "false", "no", "off"}


class TtsAudioCache:
    """Caches synthesized WAV clips on disk and in memory to avoid repeat TTS API calls."""

    def __init__(
        self,
        *,
        cache_dir: str | Path | None = None,
        enabled: bool | None = None,
    ) -> None:
        self._explicit_dir = Path(cache_dir) if cache_dir is not None else None
        self._explicit_enabled = enabled
        self._memory: dict[str, bytes] = {}

    def _is_enabled(self) -> bool:
        if self._explicit_enabled is not None:
            return self._explicit_enabled
        if self._explicit_dir is None and "unittest" in sys.modules:
            return False
        return is_tts_cache_enabled()

    def _resolve_dir(self) -> Path | None:
        if not self._is_enabled():
            return None
        if self._explicit_dir is not None:
            return self._explicit_dir
        configured = os.getenv("TTS_CACHE_DIR", DEFAULT_TTS_CACHE_DIR).strip()
        return Path(configured or DEFAULT_TTS_CACHE_DIR)

    @staticmethod
    def build_key(model: str, voice: str, text: str) -> str:
        normalized_text = _MULTISPACE_RE.sub(" ", text.strip())
        digest = hashlib.sha256(
            f"{model.strip()}|{voice.strip()}|{normalized_text}".encode("utf-8")
        ).hexdigest()
        return digest[:24]

    def get(self, model: str, voice: str, text: str) -> bytes | None:
        if not self._is_enabled():
            return None
        key = self.build_key(model, voice, text)
        cached = self._memory.get(key)
        if cached:
            return cached

        cache_dir = self._resolve_dir()
        if cache_dir is None:
            return None
        path = cache_dir / f"tts_{key}.wav"
        try:
            data = path.read_bytes()
        except FileNotFoundError:
            return None
        except OSError as error:
            logger.debug("Could not read cached TTS file %s: %s", path, error)
            return None
        if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WAVE":
            self._memory[key] = data
            return data
        return None

    def put(self, model: str, voice: str, text: str, wav_bytes: bytes) -> None:
        if not self._is_enabled():
            return
        if len(wav_bytes) < 12 or wav_bytes[:4] != b"RIFF" or wav_bytes[8:12] != b"WAVE":
            return
        key = self.build_key(model, voice, text)
        self._memory[key] = wav_bytes

        cache_dir = self._resolve_dir()
        if cache_dir is None:
            return
        try:
            cache_dir.mkdir(parents=True, exist_ok=True)
            target = cache_dir / f"tts_{key}.wav"
            fd, tmp_name = tempfile.mkstemp(
                prefix=".tts_cache_",
                suffix=".tmp",
                dir=str(cache_dir),
            )
            try:
                with os.fdopen(fd, "wb") as handle:
                    handle.write(wav_bytes)
                os.replace(tmp_name, target)
            except Exception:
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass
                raise
        except OSError as error:
            logger.debug("Could not write cached TTS file: %s", error)
