from __future__ import annotations

import logging
import os
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from .reactions import RequestFn, _default_http_post_json

logger = logging.getLogger(__name__)

DECISION_MODEL = "gemini-decision-1"
DECISIONS_ENDPOINT = "https://generativelanguage.googleapis.com/v1beta/decisions"
DEFAULT_ROUTER_RPM_LIMIT = 15


_INTENT_ALIASES: dict[str, str] = {
    "insulto": "insult",
    "insult": "insult",
    "sexual": "sexual",
    "pregunta_real": "question",
    "question": "question",
    "charla_trivial": "trivial",
    "trivial": "trivial",
}


@dataclass(frozen=True, slots=True)
class DecisionResult:
    category: str
    confidence: float
    is_sexual: bool
    is_insult: bool
    should_answer: bool
    fallback_used: bool = False
    reason: str = ""

    @property
    def intent(self) -> str:
        """Normalized intent label: insult, sexual, question, or trivial."""
        if self.is_sexual:
            return "sexual"
        if self.is_insult:
            return "insult"
        return _INTENT_ALIASES.get(self.category, "question")


class DecisionRouter:
    """Enrutador y moderador calibrado con `gemini-decision-1` y clave aislada."""

    def __init__(
        self,
        *,
        api_key: str | None = None,
        rpm_limit: int = DEFAULT_ROUTER_RPM_LIMIT,
        enabled: bool | None = None,
        request_fn: RequestFn | None = None,
        monotonic_fn: Callable[[], float] | None = None,
    ) -> None:
        self._explicit_api_key = api_key
        self._explicit_enabled = enabled
        self._rpm_limit = max(0, int(rpm_limit))
        self._request_fn = request_fn or _default_http_post_json
        self._monotonic = monotonic_fn or time.monotonic
        self._rpm_timestamps: deque[float] = deque()
        self._unavailable = False

    def _resolve_api_key(self) -> str | None:
        if self._explicit_api_key is not None:
            cleaned = self._explicit_api_key.strip()
            return cleaned or None
        # Aislamiento estricto: usa proyecto separado (GEMINI_DECISIONS_API_KEY o GEMINI_REACTIONS_API_KEY)
        for env_name in ("GEMINI_DECISIONS_API_KEY", "GEMINI_REACTIONS_API_KEY"):
            key = os.getenv(env_name, "").strip()
            if key:
                return key
        return None

    def is_enabled(self) -> bool:
        if self._explicit_enabled is not None:
            return self._explicit_enabled
        raw = os.getenv("DECISION_ROUTER_ENABLED", "1").strip().casefold()
        if raw in {"0", "false", "no", "off"}:
            return False
        if self._unavailable:
            return False
        return bool(self._resolve_api_key())

    def _acquire_rpm_slot(self) -> bool:
        if self._rpm_limit <= 0:
            return True
        now = self._monotonic()
        cutoff = now - 60.0
        while self._rpm_timestamps and self._rpm_timestamps[0] <= cutoff:
            self._rpm_timestamps.popleft()
        if len(self._rpm_timestamps) >= self._rpm_limit:
            return False
        self._rpm_timestamps.append(now)
        return True

    @staticmethod
    def _neutral_fallback(reason: str) -> DecisionResult:
        return DecisionResult(
            category="pregunta_real",
            confidence=0.0,
            is_sexual=False,
            is_insult=False,
            should_answer=True,
            fallback_used=True,
            reason=reason,
        )

    async def evaluate(self, text: str) -> DecisionResult:
        """Evalúa intención, sarcasmo, doble sentido sexual o insultos indirectos."""
        cleaned = (text or "").strip()
        if not cleaned:
            return self._neutral_fallback("empty_text")
        if not self.is_enabled():
            return self._neutral_fallback("router_disabled_or_no_key")

        api_key = self._resolve_api_key()
        if not api_key:
            return self._neutral_fallback("missing_reactions_api_key")

        if not self._acquire_rpm_slot():
            logger.warning("DecisionRouter RPM limit reached (%d/min); bypassing.", self._rpm_limit)
            return self._neutral_fallback("rpm_limit_reached")

        payload: dict[str, Any] = {
            "model": DECISION_MODEL,
            "input": [{"type": "text", "text": cleaned[:1500]}],
            "questions": {
                "categoria": {
                    "type": "choice",
                    "instructions": (
                        "Clasifica el mensaje dirigido al bot V.E.I.D.A. en español, detectando incluso "
                        "sarcasmo, doble sentido o indirectas."
                    ),
                    "criteria": {
                        "charla_trivial": "Saludo vacío, risa, muletilla o comentario sin pregunta ni pedido.",
                        "insulto": "Agresión, burla hostil, descalificación o insulto directo o indirecto al bot.",
                        "pregunta_real": "Consulta informativa, técnica, creativa, juego o pedido válido.",
                        "sexual": "Tema sexual explícito, insinuación erótica, doble sentido sexual o contenido adulto.",
                    },
                },
                "es_sexual": {
                    "type": "noul",
                    "instructions": "¿El mensaje trata o insinúa contenido sexual, erótico o adulto (incluso con doble sentido)?",
                    "criteria": {
                        "true_description": "Pregunta, insinuación, broma o solicitud sexual o erótica.",
                        "false_description": "Mensaje no sexual o puramente educativo/técnico inocuo.",
                    },
                },
                "es_insulto_indirecto": {
                    "type": "noul",
                    "instructions": "¿El mensaje contiene hostilidad, sarcasmo ofensivo o insulto encubierto hacia el bot?",
                    "criteria": {
                        "true_description": "Burla agresiva, insulto velado o desprecio hacia el bot.",
                        "false_description": "Consulta normal o tono neutral/amistoso.",
                    },
                },
            },
        }
        headers = {
            "Content-Type": "application/json",
            "x-goog-api-key": api_key,
            "User-Agent": "aistudio-build",
        }

        try:
            status, data = await self._request_fn(DECISIONS_ENDPOINT, headers, payload)
        except Exception as error:
            logger.warning("DecisionRouter request failed: %s", type(error).__name__)
            return self._neutral_fallback(f"network_error:{type(error).__name__}")

        if status == 404:
            logger.info("Decisions API returned 404; disabling DecisionRouter fallback.")
            self._unavailable = True
            return self._neutral_fallback("http_404")
        if status >= 400:
            logger.warning("DecisionRouter rejected request (HTTP %s).", status)
            return self._neutral_fallback(f"http_{status}")

        answers = data.get("answers")
        if not isinstance(answers, dict):
            return self._neutral_fallback("invalid_payload")

        cat_block = answers.get("categoria") or {}
        category = str(cat_block.get("choice", "pregunta_real")).strip() or "pregunta_real"
        confidence = float(cat_block.get("confidence", 0.0) or 0.0)

        sexual_noul = float((answers.get("es_sexual") or {}).get("noul", 0.0) or 0.0)
        insult_noul = float((answers.get("es_insulto_indirecto") or {}).get("noul", 0.0) or 0.0)

        is_sexual = (category == "sexual" and confidence >= 0.60) or sexual_noul >= 0.72
        is_insult = (category == "insulto" and confidence >= 0.60) or insult_noul >= 0.72
        should_answer = not is_sexual and not (category == "charla_trivial" and confidence >= 0.85)

        return DecisionResult(
            category=category,
            confidence=confidence,
            is_sexual=is_sexual,
            is_insult=is_insult,
            should_answer=should_answer,
            fallback_used=False,
        )


async def classify_message(
    text: str,
    *,
    router: DecisionRouter | None = None,
    api_key: str | None = None,
    rpm_limit: int = DEFAULT_ROUTER_RPM_LIMIT,
    request_fn: RequestFn | None = None,
) -> DecisionResult:
    """Gatekeeper helper to classify incoming messages with gemini-decision-1."""
    active_router = router or DecisionRouter(
        api_key=api_key,
        rpm_limit=rpm_limit,
        request_fn=request_fn,
    )
    return await active_router.evaluate(text)

