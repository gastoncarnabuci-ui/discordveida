from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
import urllib.error
import urllib.request
from collections import deque
from collections.abc import Awaitable, Callable
from typing import Any

logger = logging.getLogger(__name__)

DECISIONS_MODEL = "gemini-decision-1"
FLASH_LITE_MODEL = "gemini-3.1-flash-lite"
EMBEDDING_MODEL = "gemini-embedding-2"
DECISIONS_ENDPOINT = "https://generativelanguage.googleapis.com/v1beta/decisions"
FLASH_LITE_ENDPOINT = (
    f"https://generativelanguage.googleapis.com/v1beta/models/{FLASH_LITE_MODEL}:generateContent"
)
EMBEDDING_ENDPOINT = (
    f"https://generativelanguage.googleapis.com/v1beta/models/{EMBEDDING_MODEL}:embedContent"
)
BATCH_EMBEDDING_ENDPOINT = (
    f"https://generativelanguage.googleapis.com/v1beta/models/{EMBEDDING_MODEL}:batchEmbedContents"
)
NATURAL_LANGUAGE_ENDPOINT = (
    "https://language.googleapis.com/v1/documents:analyzeSentiment"
)

DEFAULT_REACTION_COOLDOWN_SECONDS = 8.0
DEFAULT_REACTION_RPM_LIMIT = 10
MIN_REACTION_MESSAGE_LENGTH = 3
MAX_REACTION_MESSAGE_LENGTH = 800

REACTION_EMOJI_MAP: dict[str, str] = {
    "agree": "👍",
    "celebrate": "🎉",
    "curious": "🤔",
    "funny": "😂",
    "heart": "💜",
    "shocked": "🤯",
    "skeptical": "🤨",
}

ALLOWED_REACTIONS = tuple(REACTION_EMOJI_MAP.values())
_COMMAND_PREFIXES = ("/", "!")
_EMBEDDING_PROTOTYPES: tuple[tuple[str, str], ...] = (
    ("funny", "chiste gracioso risa jajaja meme broma sarcasmo"),
    ("celebrate", "felicidades ganamos logro victoria fiesta genial increíble"),
    ("heart", "gracias cariño abrazo te quiero qué lindo apoyo"),
    ("curious", "pregunta duda cómo funciona por qué misterio interesante"),
    ("shocked", "qué locura imposible no lo puedo creer sorprendente"),
    ("skeptical", "sospechoso dudoso raro seguro no me convence"),
    ("agree", "totalmente de acuerdo buena idea exacto sí claro"),
)
_EMBEDDING_MIN_SIMILARITY = 0.45

RequestFn = Callable[[str, dict[str, str], dict[str, Any]], Awaitable[tuple[int, dict[str, Any]]]]


def _cosine_similarity(a: list[float], b: list[float]) -> float:
    if not a or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    norm_a = sum(x * x for x in a) ** 0.5
    norm_b = sum(y * y for y in b) ** 0.5
    if norm_a == 0.0 or norm_b == 0.0:
        return 0.0
    return dot / (norm_a * norm_b)


def _parse_float_env(name: str, default: float) -> float:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = float(raw.strip())
    except ValueError:
        logger.warning("%s=%r is invalid; using default %s.", name, raw, default)
        return default
    return max(0.0, value)


def _parse_int_env(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = int(raw.strip())
    except ValueError:
        logger.warning("%s=%r is invalid; using default %s.", name, raw, default)
        return default
    return max(0, value)


def _extract_json_object(raw_text: str) -> dict[str, Any] | None:
    cleaned = raw_text.strip()
    if not cleaned:
        return None
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", cleaned, flags=re.IGNORECASE).strip()
    try:
        parsed = json.loads(cleaned)
    except (json.JSONDecodeError, TypeError):
        return None
    return parsed if isinstance(parsed, dict) else None


def map_sentiment_to_emoji(score: float, magnitude: float) -> str | None:
    """Map Google Cloud Natural Language sentiment scores to a Discord emoji."""
    if magnitude < 0.4:
        return None
    if score >= 0.75:
        return "💜"
    if score >= 0.45:
        return "🎉"
    if score >= 0.25:
        return "👍"
    if score <= -0.6:
        return "💀"
    if score <= -0.25:
        return "🤨"
    if magnitude >= 0.9:
        return "🤯"
    return None


async def _default_http_post_json(
    url: str,
    headers: dict[str, str],
    payload: dict[str, Any],
    timeout_seconds: float = 8.0,
) -> tuple[int, dict[str, Any]]:
    """Execute an HTTPS JSON POST using aiohttp if installed, else urllib in a thread."""
    try:
        import aiohttp  # type: ignore[import-not-found]
    except ImportError:
        aiohttp = None

    body = json.dumps(payload).encode("utf-8")

    if aiohttp is not None:
        timeout = aiohttp.ClientTimeout(total=timeout_seconds)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.post(url, headers=headers, data=body) as resp:
                text = await resp.text()
                try:
                    parsed = json.loads(text) if text else {}
                except json.JSONDecodeError:
                    parsed = {"raw": text[:300]}
                if not isinstance(parsed, dict):
                    parsed = {}
                return resp.status, parsed

    def _sync_post() -> tuple[int, dict[str, Any]]:
        req = urllib.request.Request(url, data=body, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=timeout_seconds) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
                parsed = json.loads(raw) if raw else {}
                return resp.status, parsed if isinstance(parsed, dict) else {}
        except urllib.error.HTTPError as err:
            raw = err.read().decode("utf-8", errors="replace")
            try:
                parsed = json.loads(raw) if raw else {}
            except json.JSONDecodeError:
                parsed = {"raw": raw[:300]}
            return err.code, parsed if isinstance(parsed, dict) else {}

    return await asyncio.to_thread(_sync_post)


class MessageReactionService:
    """Reacts to Discord messages using a separate Google API from the main Q&A flow."""

    def __init__(
        self,
        *,
        provider: str | None = None,
        api_key: str | None = None,
        language_api_key: str | None = None,
        cooldown_seconds: float | None = None,
        rpm_limit: int | None = None,
        request_fn: RequestFn | None = None,
        monotonic_fn: Callable[[], float] | None = None,
    ) -> None:
        self._explicit_provider = provider
        self._explicit_api_key = api_key
        self._explicit_language_key = language_api_key
        self._cooldown_seconds = (
            cooldown_seconds
            if cooldown_seconds is not None
            else _parse_float_env("REACTION_COOLDOWN_SECONDS", DEFAULT_REACTION_COOLDOWN_SECONDS)
        )
        self._rpm_limit = (
            rpm_limit
            if rpm_limit is not None
            else _parse_int_env("REACTION_RPM_LIMIT", DEFAULT_REACTION_RPM_LIMIT)
        )
        self._request_fn = request_fn or _default_http_post_json
        self._monotonic = monotonic_fn or time.monotonic
        self._channel_last_reaction: dict[int, float] = {}
        self._rpm_timestamps: deque[float] = deque()
        self._decisions_unavailable = False
        self._prototype_embeddings: dict[str, list[float]] | None = None

    def _resolve_provider_and_key(self) -> tuple[str, str | None]:
        configured_provider = (
            self._explicit_provider
            if self._explicit_provider is not None
            else os.getenv("REACTION_API_PROVIDER", "")
        ).strip().lower()

        language_key = (
            self._explicit_language_key
            if self._explicit_language_key is not None
            else os.getenv("GOOGLE_LANGUAGE_API_KEY", "").strip()
        )
        reaction_key = (
            self._explicit_api_key
            if self._explicit_api_key is not None
            else (
                os.getenv("GEMINI_REACTIONS_API_KEY", "").strip()
                or os.getenv("GOOGLE_REACTIONS_API_KEY", "").strip()
                or os.getenv("REACTION_API_KEY", "").strip()
            )
        )
        fallback_gemini_key = os.getenv("GEMINI_API_KEY", "").strip()

        if configured_provider in {"off", "disabled", "none"}:
            return "disabled", None

        if configured_provider == "natural_language":
            return "natural_language", language_key or reaction_key or None

        if configured_provider == "flash_lite":
            return "flash_lite", reaction_key or fallback_gemini_key or None

        if configured_provider == "embedding":
            return "embedding", reaction_key or fallback_gemini_key or None

        if not configured_provider and language_key and not reaction_key:
            return "natural_language", language_key

        if self._decisions_unavailable and (reaction_key or fallback_gemini_key):
            return "flash_lite", reaction_key or fallback_gemini_key

        return "decisions", reaction_key or fallback_gemini_key or None

    def is_configured(self) -> bool:
        provider, api_key = self._resolve_provider_and_key()
        return provider != "disabled" and bool(api_key)

    def active_provider(self) -> str:
        provider, _ = self._resolve_provider_and_key()
        return provider

    def shares_api_key_with(self, other_api_key: str | None) -> bool:
        provider, key = self._resolve_provider_and_key()
        if provider == "disabled" or not key:
            return False
        other = (other_api_key or "").strip()
        return bool(other and key == other)

    def _should_skip_text(self, content: str) -> bool:
        text = content.strip()
        if len(text) < MIN_REACTION_MESSAGE_LENGTH:
            return True
        if text.startswith(_COMMAND_PREFIXES):
            return True
        # Skip messages consisting solely of raw Discord mentions/links
        stripped_mentions = re.sub(r"<[@#][!&]?\d+>|https?://\S+", "", text).strip()
        return len(stripped_mentions) < MIN_REACTION_MESSAGE_LENGTH

    def _acquire_budget(self, channel_id: int) -> bool:
        now = self._monotonic()
        last = self._channel_last_reaction.get(channel_id)
        if last is not None and (now - last) < self._cooldown_seconds:
            return False

        cutoff = now - 60.0
        while self._rpm_timestamps and self._rpm_timestamps[0] <= cutoff:
            self._rpm_timestamps.popleft()
        if self._rpm_limit > 0 and len(self._rpm_timestamps) >= self._rpm_limit:
            return False

        self._rpm_timestamps.append(now)
        self._channel_last_reaction[channel_id] = now
        return True

    async def choose_reaction(self, channel_id: int, content: str) -> str | None:
        """Select a Discord emoji reaction using a secondary Google API, or return None."""
        provider, api_key = self._resolve_provider_and_key()
        if provider == "disabled" or not api_key:
            return None
        if self._should_skip_text(content):
            return None
        if not self._acquire_budget(channel_id):
            return None

        excerpt = content.strip()[:MAX_REACTION_MESSAGE_LENGTH]
        if provider == "natural_language":
            return await self._choose_via_natural_language(api_key, excerpt)
        if provider == "flash_lite":
            return await self._choose_via_flash_lite(api_key, excerpt)
        if provider == "embedding":
            return await self._choose_via_embedding(api_key, excerpt)

        emoji, fallback_to_flash_lite = await self._choose_via_decisions(api_key, excerpt)
        if fallback_to_flash_lite:
            self._decisions_unavailable = True
            return await self._choose_via_flash_lite(api_key, excerpt)
        return emoji

    async def _choose_via_decisions(
        self,
        api_key: str,
        text: str,
    ) -> tuple[str | None, bool]:
        payload: dict[str, Any] = {
            "model": DECISIONS_MODEL,
            "input": [{"type": "text", "text": text}],
            "questions": {
                "should_react": {
                    "type": "noul",
                    "instructions": (
                        "Does this Discord chat message merit an expressive emoji reaction "
                        "(e.g. joke, achievement, greeting, surprise, curiosity, kindness, "
                        "or strong opinion) rather than mundane filler?"
                    ),
                    "criteria": {
                        "true_description": (
                            "Funny, celebratory, surprising, warm, thoughtful, or clearly expressive message."
                        ),
                        "false_description": (
                            "Mundane acknowledgment, noise, spam, or neutral filler."
                        ),
                    },
                },
                "reaction": {
                    "type": "choice",
                    "instructions": "Pick the single best Discord emoji category for this message.",
                    "criteria": {
                        "agree": "Solid point, helpful statement, or friendly greeting.",
                        "celebrate": "Good news, win, milestone, birthday, or achievement.",
                        "curious": "Interesting question, mystery, or intriguing idea.",
                        "funny": "Joke, sarcasm, meme, or something amusing.",
                        "heart": "Kindness, gratitude, affection, or wholesome support.",
                        "other": "Neutral or unclear fit.",
                        "shocked": "Surprising, dramatic, chaotic, or wild claim.",
                        "skeptical": "Dubious, absurd, ironic, or suspicious claim.",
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
            logger.warning("Decisions API reaction request failed: %s", type(error).__name__)
            return None, False

        if status == 404:
            logger.info(
                "Decisions API returned 404 for %s; falling back to %s for message reactions.",
                DECISIONS_MODEL,
                FLASH_LITE_MODEL,
            )
            return None, True
        if status >= 400:
            logger.warning("Decisions API reaction request rejected (HTTP %s).", status)
            return None, False

        answers = data.get("answers")
        if not isinstance(answers, dict):
            return None, False

        should_react = answers.get("should_react")
        if not isinstance(should_react, dict):
            return None, False
        noul = should_react.get("noul")
        if not isinstance(noul, (int, float)) or float(noul) < 0.55:
            return None, False

        reaction = answers.get("reaction")
        if not isinstance(reaction, dict):
            return None, False
        choice = str(reaction.get("choice", "")).strip()
        confidence = reaction.get("confidence", 0.0)
        if choice == "other" or not isinstance(confidence, (int, float)) or float(confidence) < 0.35:
            return None, False
        return REACTION_EMOJI_MAP.get(choice), False

    async def _choose_via_flash_lite(self, api_key: str, text: str) -> str | None:
        payload: dict[str, Any] = {
            "contents": [
                {
                    "role": "user",
                    "parts": [
                        {
                            "text": (
                                "Clasifica si este mensaje de Discord merece una reacción con emoji "
                                "y elige uno de: 👍, 🎉, 🤔, 😂, 💜, 🤯, 🤨. "
                                "Si es trivial o neutro, responde react=false.\n\n"
                                f"Mensaje:\n{text}"
                            )
                        }
                    ],
                }
            ],
            "generationConfig": {
                "responseMimeType": "application/json",
                "responseSchema": {
                    "type": "OBJECT",
                    "properties": {
                        "react": {"type": "BOOLEAN"},
                        "emoji": {"type": "STRING"},
                    },
                    "required": ["react", "emoji"],
                },
                "thinkingConfig": {"thinkingLevel": "MINIMAL"},
            },
        }
        headers = {
            "Content-Type": "application/json",
            "x-goog-api-key": api_key,
            "User-Agent": "aistudio-build",
        }
        try:
            status, data = await self._request_fn(FLASH_LITE_ENDPOINT, headers, payload)
        except Exception as error:
            logger.warning("Flash Lite reaction request failed: %s", type(error).__name__)
            return None

        if status >= 400:
            logger.warning("Flash Lite reaction request rejected (HTTP %s).", status)
            return None

        candidates = data.get("candidates")
        if not isinstance(candidates, list) or not candidates:
            return None
        parts = candidates[0].get("content", {}).get("parts", [])
        raw_text = "".join(
            str(part.get("text", ""))
            for part in parts
            if isinstance(part, dict) and part.get("text")
        )
        parsed = _extract_json_object(raw_text)
        if not parsed or not parsed.get("react"):
            return None
        emoji = str(parsed.get("emoji", "")).strip()
        return emoji if emoji in ALLOWED_REACTIONS else None

    async def _choose_via_natural_language(self, api_key: str, text: str) -> str | None:
        payload: dict[str, Any] = {
            "document": {"type": "PLAIN_TEXT", "content": text},
            "encodingType": "UTF8",
        }
        headers = {
            "Content-Type": "application/json",
            "x-goog-api-key": api_key,
        }
        try:
            status, data = await self._request_fn(NATURAL_LANGUAGE_ENDPOINT, headers, payload)
        except Exception as error:
            logger.warning("Cloud Natural Language reaction request failed: %s", type(error).__name__)
            return None

        if status >= 400:
            logger.warning("Cloud Natural Language API rejected request (HTTP %s).", status)
            return None

        sentiment = data.get("documentSentiment")
        if not isinstance(sentiment, dict):
            return None
        score = sentiment.get("score")
        magnitude = sentiment.get("magnitude")
        if not isinstance(score, (int, float)) or not isinstance(magnitude, (int, float)):
            return None
        return map_sentiment_to_emoji(float(score), float(magnitude))

    async def _ensure_prototype_embeddings(self, api_key: str) -> dict[str, list[float]] | None:
        if self._prototype_embeddings is not None:
            return self._prototype_embeddings
        headers = {
            "Content-Type": "application/json",
            "x-goog-api-key": api_key,
            "User-Agent": "aistudio-build",
        }
        requests_payload = {
            "requests": [
                {
                    "model": f"models/{EMBEDDING_MODEL}",
                    "content": {"parts": [{"text": phrase}]},
                }
                for _, phrase in _EMBEDDING_PROTOTYPES
            ]
        }
        try:
            status, data = await self._request_fn(BATCH_EMBEDDING_ENDPOINT, headers, requests_payload)
        except Exception as error:
            logger.warning("Gemini embedding batch failed: %s", type(error).__name__)
            return None
        if status >= 400:
            logger.warning("Gemini embedding batch rejected (HTTP %s).", status)
            return None
        embeddings = data.get("embeddings")
        if not isinstance(embeddings, list) or len(embeddings) != len(_EMBEDDING_PROTOTYPES):
            return None
        loaded: dict[str, list[float]] = {}
        for (category, _), item in zip(_EMBEDDING_PROTOTYPES, embeddings):
            values = item.get("values") if isinstance(item, dict) else None
            if not isinstance(values, list) or not values:
                return None
            loaded[category] = [float(v) for v in values]
        self._prototype_embeddings = loaded
        return loaded

    async def _choose_via_embedding(self, api_key: str, text: str) -> str | None:
        prototypes = await self._ensure_prototype_embeddings(api_key)
        if not prototypes:
            return None
        headers = {
            "Content-Type": "application/json",
            "x-goog-api-key": api_key,
            "User-Agent": "aistudio-build",
        }
        payload: dict[str, Any] = {
            "model": f"models/{EMBEDDING_MODEL}",
            "content": {"parts": [{"text": text}]},
        }
        try:
            status, data = await self._request_fn(EMBEDDING_ENDPOINT, headers, payload)
        except Exception as error:
            logger.warning("Gemini embedding reaction request failed: %s", type(error).__name__)
            return None
        if status >= 400:
            logger.warning("Gemini embedding reaction rejected (HTTP %s).", status)
            return None
        emb = data.get("embedding")
        values = emb.get("values") if isinstance(emb, dict) else None
        if not isinstance(values, list) or not values:
            return None
        msg_vec = [float(v) for v in values]
        best_category = ""
        best_score = -1.0
        for category, proto_vec in prototypes.items():
            sim = _cosine_similarity(msg_vec, proto_vec)
            if sim > best_score:
                best_score = sim
                best_category = category
        if best_score < _EMBEDDING_MIN_SIMILARITY:
            return None
        return REACTION_EMOJI_MAP.get(best_category)

    async def close(self) -> None:
        return None
