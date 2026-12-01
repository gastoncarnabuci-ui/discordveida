from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import os
import re
import sys
import tempfile
import unicodedata
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .reactions import (
    BATCH_EMBEDDING_ENDPOINT,
    EMBEDDING_ENDPOINT,
    EMBEDDING_MODEL,
    RequestFn,
    _cosine_similarity,
    _default_http_post_json,
)

logger = logging.getLogger(__name__)

DEFAULT_SIMILARITY_THRESHOLD = 0.88
DEFAULT_SEMANTIC_CACHE_FILE = "data/semantic_cache.json"
DEFAULT_MAX_CACHE_ENTRIES = 500
DEFAULT_MIN_QUESTION_CHARS = 8
DUPLICATE_SIMILARITY_THRESHOLD = 0.97

_NON_ALNUM_RE = re.compile(r"[^a-z0-9\s]+")
_MULTISPACE_RE = re.compile(r"\s+")

DEFAULT_INITIAL_FAQS: tuple[dict[str, Any], ...] = (
    {
        "question": "¿Qué comandos tenés?",
        "answer": (
            "Mis comandos son `/preguntar` para consultas de texto, `/llamar` y `/salir` para voz, "
            "`/escuchar` y `/callar` para micrófono (rol Owners), `/probarvoz` para testear audio y `/ayuda`."
        ),
        "tags": ["faq", "comandos", "ayuda"],
    },
    {
        "question": "¿Cómo hago para hablar contigo en llamada de voz?",
        "answer": (
            "Entrá a un canal de voz y usá `/llamar` (si tenés rol Owners entro solo) y luego `/escuchar` "
            "para activar el reconocimiento de voz. Usá `/callar` o `/salir` cuando termines."
        ),
        "tags": ["faq", "voz", "llamada"],
    },
    {
        "question": "¿Guardás grabaciones o lo que hablo por micrófono?",
        "answer": (
            "No. El audio solo se procesa en memoria mientras `/escuchar` está activo y no se guarda "
            "ninguna grabación en disco."
        ),
        "tags": ["faq", "privacidad", "audio"],
    },
    {
        "question": "¿Por qué no respondés mensajes sueltos en #general?",
        "answer": (
            "Por diseño y ahorro de cuota gratuita solo contesto cuando me mencionan, responden a un mensaje mío "
            "o usan `/preguntar`. No interrumpo charlas abiertas en `#general`."
        ),
        "tags": ["faq", "general", "mencion"],
    },
)


def normalize_cache_text(text: str) -> str:
    """Normalize text for exact pre-embedding deduplication and fast lookup."""
    cleaned = unicodedata.normalize("NFKD", text or "")
    cleaned = "".join(ch for ch in cleaned if not unicodedata.combining(ch))
    cleaned = cleaned.casefold()
    cleaned = _NON_ALNUM_RE.sub(" ", cleaned)
    return _MULTISPACE_RE.sub(" ", cleaned).strip()


def resolve_embedding_api_key(explicit_api_key: str | None = None) -> str | None:
    """Reuse the same Google API key hierarchy as reactions.py for gemini-embedding-2."""
    if explicit_api_key is not None:
        cleaned = explicit_api_key.strip()
        return cleaned or None
    for env_name in (
        "GEMINI_EMBEDDING_API_KEY",
        "GEMINI_EMBEDDINGS_API_KEY",
        "GEMINI_REACTIONS_API_KEY",
        "GOOGLE_REACTIONS_API_KEY",
        "REACTION_API_KEY",
        "GEMINI_API_KEY",
    ):
        value = os.getenv(env_name, "").strip()
        if value:
            return value
    return None


def _parse_threshold(raw_value: str | None, default: float) -> float:
    if raw_value is None or not raw_value.strip():
        return default
    try:
        parsed = float(raw_value.strip())
    except ValueError:
        logger.warning("SEMANTIC_CACHE_THRESHOLD=%r is invalid; using %.2f.", raw_value, default)
        return default
    if not (0.0 <= parsed <= 1.0):
        logger.warning("SEMANTIC_CACHE_THRESHOLD=%.2f out of [0, 1]; using %.2f.", parsed, default)
        return default
    return parsed


SIMILARITY_THRESHOLD = _parse_threshold(
    os.getenv("SEMANTIC_CACHE_THRESHOLD"),
    DEFAULT_SIMILARITY_THRESHOLD,
)


def _is_valid_vector(vec: Any) -> list[float] | None:
    if not isinstance(vec, list) or not vec:
        return None
    cleaned: list[float] = []
    for item in vec:
        if not isinstance(item, (int, float)) or isinstance(item, bool):
            return None
        val = float(item)
        if not math.isfinite(val):
            return None
        cleaned.append(val)
    return cleaned


@dataclass(slots=True)
class SemanticCacheEntry:
    entry_id: str
    question: str
    normalized_question: str
    answer: str
    embedding: list[float]
    model: str = EMBEDDING_MODEL
    created_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    hits: int = 0
    tags: list[str] = field(default_factory=list)
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "entry_id": self.entry_id,
            "question": self.question,
            "normalized_question": self.normalized_question,
            "answer": self.answer,
            "embedding": self.embedding,
            "model": self.model,
            "created_at": self.created_at,
            "hits": self.hits,
            "tags": self.tags,
            "metadata": self.metadata,
        }

    @classmethod
    def from_dict(cls, raw: Any) -> SemanticCacheEntry | None:
        if not isinstance(raw, dict):
            return None
        question = str(raw.get("question", "")).strip()
        answer = str(raw.get("answer", "")).strip()
        embedding = _is_valid_vector(raw.get("embedding"))
        if not question or not answer or embedding is None:
            return None
        norm = str(raw.get("normalized_question") or normalize_cache_text(question)).strip()
        entry_id = str(raw.get("entry_id") or hashlib.sha256(norm.encode("utf-8")).hexdigest()[:16])
        raw_hits = raw.get("hits", 0)
        hits = int(raw_hits) if isinstance(raw_hits, int) and raw_hits >= 0 else 0
        raw_tags = raw.get("tags")
        tags = [str(t) for t in raw_tags] if isinstance(raw_tags, list) else []
        raw_meta = raw.get("metadata")
        metadata = dict(raw_meta) if isinstance(raw_meta, dict) else {}
        return cls(
            entry_id=entry_id,
            question=question,
            normalized_question=norm,
            answer=answer,
            embedding=embedding,
            model=str(raw.get("model") or EMBEDDING_MODEL),
            created_at=str(raw.get("created_at") or datetime.now(timezone.utc).isoformat()),
            hits=hits,
            tags=tags,
            metadata=metadata,
        )


@dataclass(frozen=True, slots=True)
class SemanticMatch:
    entry_id: str
    matched_question: str
    answer: str
    similarity: float
    tags: tuple[str, ...]
    metadata: dict[str, Any]


class SemanticCache:
    """Memoria semántica y caché local con embeddings `gemini-embedding-2`."""

    def __init__(
        self,
        *,
        cache_file: str | Path | None = None,
        similarity_threshold: float | None = None,
        max_entries: int = DEFAULT_MAX_CACHE_ENTRIES,
        min_question_chars: int = DEFAULT_MIN_QUESTION_CHARS,
        api_key: str | None = None,
        enabled: bool | None = None,
        request_fn: RequestFn | None = None,
    ) -> None:
        self._explicit_enabled = enabled
        self._explicit_api_key = api_key
        self._explicit_cache_file = Path(cache_file) if cache_file is not None else None
        self.path = Path(
            cache_file
            or os.getenv("SEMANTIC_CACHE_FILE", DEFAULT_SEMANTIC_CACHE_FILE).strip()
            or DEFAULT_SEMANTIC_CACHE_FILE
        )
        self.similarity_threshold = (
            float(similarity_threshold)
            if similarity_threshold is not None
            else _parse_threshold(os.getenv("SEMANTIC_CACHE_THRESHOLD"), SIMILARITY_THRESHOLD)
        )
        self.max_entries = max(1, int(max_entries))
        self.min_question_chars = max(1, int(min_question_chars))
        self._request_fn = request_fn or _default_http_post_json
        self._io_lock = asyncio.Lock()
        self._entries: list[SemanticCacheEntry] = []
        self._query_embedding_memo: dict[str, list[float]] = {}
        self._load_from_disk()

    def is_enabled(self) -> bool:
        if self._explicit_enabled is not None:
            return self._explicit_enabled
        # En unit tests sin archivo ni request_fn explícito, evitar I/O/red involuntarios
        if self._explicit_cache_file is None and "unittest" in sys.modules:
            return False
        raw = os.getenv("SEMANTIC_CACHE_ENABLED", "1").strip().casefold()
        return raw not in {"0", "false", "no", "off"}

    def _api_key(self) -> str | None:
        return resolve_embedding_api_key(self._explicit_api_key)

    def entries(self) -> list[SemanticCacheEntry]:
        return list(self._entries)

    def _load_from_disk(self) -> None:
        if not self.is_enabled():
            return
        if not self.path.exists():
            return
        try:
            raw_text = self.path.read_text(encoding="utf-8")
            parsed = json.loads(raw_text)
        except (OSError, json.JSONDecodeError, ValueError) as error:
            logger.warning("Could not read semantic cache %s (%s); starting empty.", self.path, error)
            self._entries = []
            return

        raw_entries = parsed.get("entries") if isinstance(parsed, dict) else parsed
        if not isinstance(raw_entries, list):
            logger.warning("Semantic cache %s has unexpected format; ignoring.", self.path)
            self._entries = []
            return

        loaded: list[SemanticCacheEntry] = []
        corrupt_count = 0
        for item in raw_entries:
            entry = SemanticCacheEntry.from_dict(item)
            if entry is None:
                corrupt_count += 1
                continue
            loaded.append(entry)

        if corrupt_count:
            logger.warning("Skipped %d corrupt entries while loading %s.", corrupt_count, self.path)
        self._entries = loaded[-self.max_entries :]

    def _save_to_disk_sync(self) -> None:
        if not self.is_enabled():
            return
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            payload = {
                "model": EMBEDDING_MODEL,
                "similarity_threshold": self.similarity_threshold,
                "updated_at": datetime.now(timezone.utc).isoformat(),
                "entries": [entry.to_dict() for entry in self._entries],
            }
            fd, tmp_name = tempfile.mkstemp(
                prefix=".semantic_cache_",
                suffix=".tmp",
                dir=str(self.path.parent),
            )
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    json.dump(payload, handle, ensure_ascii=False, indent=2)
                os.replace(tmp_name, self.path)
            except Exception:
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass
                raise
        except OSError as error:
            logger.warning("Could not persist semantic cache %s: %s", self.path, error)

    @staticmethod
    def cosine_similarity(vec_a: Sequence[float], vec_b: Sequence[float]) -> float:
        return _cosine_similarity(list(vec_a), list(vec_b))

    async def embed_text(self, text: str) -> list[float] | None:
        cleaned = (text or "").strip()
        if not cleaned or not self.is_enabled():
            return None

        norm = normalize_cache_text(cleaned)
        if norm and norm in self._query_embedding_memo:
            return self._query_embedding_memo[norm]

        api_key = self._api_key()
        if not api_key:
            return None

        headers = {
            "Content-Type": "application/json",
            "x-goog-api-key": api_key,
            "User-Agent": "aistudio-build",
        }
        payload: dict[str, Any] = {
            "model": f"models/{EMBEDDING_MODEL}",
            "content": {"parts": [{"text": cleaned}]},
        }
        try:
            status, data = await self._request_fn(EMBEDDING_ENDPOINT, headers, payload)
        except Exception as error:
            logger.warning("Semantic cache embedding request failed: %s", type(error).__name__)
            return None

        if status >= 400:
            logger.warning("Semantic cache embedding rejected (HTTP %s).", status)
            return None

        emb = data.get("embedding")
        values = emb.get("values") if isinstance(emb, dict) else None
        vector = _is_valid_vector(values)
        if vector is None:
            logger.warning("Semantic cache received invalid embedding payload.")
            return None

        if norm:
            if len(self._query_embedding_memo) >= 128:
                self._query_embedding_memo.clear()
            self._query_embedding_memo[norm] = vector
        return vector

    async def embed_batch(self, texts: Sequence[str]) -> list[list[float] | None]:
        cleaned_texts = [(t or "").strip() for t in texts]
        if not cleaned_texts or not self.is_enabled():
            return [None for _ in cleaned_texts]

        api_key = self._api_key()
        if not api_key:
            return [None for _ in cleaned_texts]

        headers = {
            "Content-Type": "application/json",
            "x-goog-api-key": api_key,
            "User-Agent": "aistudio-build",
        }
        payload: dict[str, Any] = {
            "requests": [
                {
                    "model": f"models/{EMBEDDING_MODEL}",
                    "content": {"parts": [{"text": text}]},
                }
                for text in cleaned_texts
            ]
        }
        try:
            status, data = await self._request_fn(BATCH_EMBEDDING_ENDPOINT, headers, payload)
        except Exception as error:
            logger.warning("Semantic cache batch embedding failed: %s", type(error).__name__)
            return [None for _ in cleaned_texts]

        if status >= 400:
            logger.warning("Semantic cache batch embedding rejected (HTTP %s).", status)
            return [None for _ in cleaned_texts]

        raw_embeddings = data.get("embeddings")
        if not isinstance(raw_embeddings, list):
            return [None for _ in cleaned_texts]

        results: list[list[float] | None] = []
        for idx in range(len(cleaned_texts)):
            item = raw_embeddings[idx] if idx < len(raw_embeddings) else None
            values = item.get("values") if isinstance(item, dict) else None
            results.append(_is_valid_vector(values))
        return results

    async def lookup(
        self,
        question: str,
        *,
        min_similarity: float | None = None,
    ) -> SemanticMatch | None:
        if not self.is_enabled() or not self._entries:
            return None

        cleaned = (question or "").strip()
        if len(cleaned) < self.min_question_chars:
            return None

        norm = normalize_cache_text(cleaned)
        if not norm:
            return None

        # Ruta rápida exacta: 0 llamadas a la API si la pregunta normalizada ya existe
        for entry in self._entries:
            if entry.normalized_question == norm:
                entry.hits += 1
                return SemanticMatch(
                    entry_id=entry.entry_id,
                    matched_question=entry.question,
                    answer=entry.answer,
                    similarity=1.0,
                    tags=tuple(entry.tags),
                    metadata=dict(entry.metadata),
                )

        query_vec = await self.embed_text(cleaned)
        if query_vec is None:
            return None

        threshold = self.similarity_threshold if min_similarity is None else float(min_similarity)
        best_entry: SemanticCacheEntry | None = None
        best_score = -1.0

        for entry in self._entries:
            if len(entry.embedding) != len(query_vec):
                continue
            score = _cosine_similarity(query_vec, entry.embedding)
            if score > best_score:
                best_score = score
                best_entry = entry

        if best_entry is None or best_score < threshold:
            return None

        best_entry.hits += 1
        return SemanticMatch(
            entry_id=best_entry.entry_id,
            matched_question=best_entry.question,
            answer=best_entry.answer,
            similarity=best_score,
            tags=tuple(best_entry.tags),
            metadata=dict(best_entry.metadata),
        )

    async def store(
        self,
        question: str,
        answer: str,
        *,
        tags: Iterable[str] | None = None,
        metadata: dict[str, Any] | None = None,
        embedding: list[float] | None = None,
        overwrite: bool = False,
    ) -> bool:
        if not self.is_enabled():
            return False

        clean_q = (question or "").strip()
        clean_a = (answer or "").strip()
        if len(clean_q) < self.min_question_chars or not clean_a:
            return False

        norm = normalize_cache_text(clean_q)
        if not norm:
            return False

        vector = _is_valid_vector(embedding) if embedding is not None else await self.embed_text(clean_q)
        if vector is None:
            return False

        tag_list = sorted({str(t).strip() for t in (tags or ()) if str(t).strip()})
        meta_dict = dict(metadata) if metadata else {}
        entry_id = hashlib.sha256(norm.encode("utf-8")).hexdigest()[:16]

        async with self._io_lock:
            for idx, existing in enumerate(self._entries):
                same_norm = existing.normalized_question == norm
                near_dup = (
                    len(existing.embedding) == len(vector)
                    and _cosine_similarity(vector, existing.embedding) >= DUPLICATE_SIMILARITY_THRESHOLD
                )
                if same_norm or near_dup:
                    if not overwrite:
                        return False
                    self._entries[idx] = SemanticCacheEntry(
                        entry_id=existing.entry_id,
                        question=clean_q,
                        normalized_question=norm,
                        answer=clean_a,
                        embedding=vector,
                        model=EMBEDDING_MODEL,
                        hits=existing.hits,
                        tags=tag_list or existing.tags,
                        metadata={**existing.metadata, **meta_dict},
                    )
                    self._save_to_disk_sync()
                    return True

            entry = SemanticCacheEntry(
                entry_id=entry_id,
                question=clean_q,
                normalized_question=norm,
                answer=clean_a,
                embedding=vector,
                model=EMBEDDING_MODEL,
                tags=tag_list,
                metadata=meta_dict,
            )
            self._entries.append(entry)
            if len(self._entries) > self.max_entries:
                # Conservar las entradas FAQ o más usadas y recortar las más viejas
                self._entries = self._entries[-self.max_entries :]
            self._save_to_disk_sync()
            return True

    async def preload_faqs(
        self,
        faqs: Iterable[dict[str, Any] | tuple[str, str]] = DEFAULT_INITIAL_FAQS,
        *,
        overwrite: bool = False,
    ) -> int:
        """Precarga una lista de preguntas frecuentes usando batchEmbedContents."""
        if not self.is_enabled():
            return 0

        existing_norms = {entry.normalized_question for entry in self._entries}
        pending: list[tuple[str, str, list[str], dict[str, Any]]] = []

        for item in faqs:
            if isinstance(item, tuple) and len(item) >= 2:
                q, a = str(item[0]).strip(), str(item[1]).strip()
                tags = ["faq"]
                meta: dict[str, Any] = {"source": "faq"}
            elif isinstance(item, dict):
                q = str(item.get("question", "")).strip()
                a = str(item.get("answer", "")).strip()
                raw_tags = item.get("tags")
                tags = [str(t) for t in raw_tags] if isinstance(raw_tags, list) else ["faq"]
                if "faq" not in tags:
                    tags.append("faq")
                raw_meta = item.get("metadata")
                meta = dict(raw_meta) if isinstance(raw_meta, dict) else {"source": "faq"}
            else:
                continue

            norm = normalize_cache_text(q)
            if not q or not a or not norm:
                continue
            if not overwrite and norm in existing_norms:
                continue
            pending.append((q, a, tags, meta))
            existing_norms.add(norm)

        if not pending:
            return 0

        vectors = await self.embed_batch([q for q, _, _, _ in pending])
        added = 0
        for (q, a, tags, meta), vec in zip(pending, vectors):
            if vec is None:
                continue
            stored = await self.store(
                q,
                a,
                tags=tags,
                metadata=meta,
                embedding=vec,
                overwrite=overwrite,
            )
            if stored:
                added += 1
        return added


def calculate_cosine_similarity(vec_a: Sequence[float], vec_b: Sequence[float]) -> float:
    """Calculate cosine similarity in [-1.0, 1.0] between two embedding vectors."""
    if not vec_a or not vec_b or len(vec_a) != len(vec_b):
        return 0.0
    return _cosine_similarity(list(vec_a), list(vec_b))


async def get_embedding(
    text: str,
    *,
    api_key: str | None = None,
    model: str = EMBEDDING_MODEL,
    request_fn: RequestFn | None = None,
) -> list[float] | None:
    """Fetch a text embedding from Gemini (`gemini-embedding-2`) safely."""
    cleaned = (text or "").strip()
    if not cleaned:
        return None

    resolved_key = resolve_embedding_api_key(api_key)
    if not resolved_key:
        return None

    requester = request_fn or _default_http_post_json
    headers = {
        "Content-Type": "application/json",
        "x-goog-api-key": resolved_key,
        "User-Agent": "aistudio-build",
    }
    payload: dict[str, Any] = {
        "model": f"models/{model}",
        "content": {"parts": [{"text": cleaned}]},
    }
    try:
        status, data = await requester(EMBEDDING_ENDPOINT, headers, payload)
    except Exception as error:
        logger.warning("Semantic cache get_embedding failed: %s", type(error).__name__)
        return None

    if status >= 400:
        logger.warning("Semantic cache get_embedding rejected (HTTP %s).", status)
        return None

    emb = data.get("embedding")
    values = emb.get("values") if isinstance(emb, dict) else None
    return _is_valid_vector(values)


def load_cache(
    cache_file: str | Path | None = None,
    *,
    max_entries: int = DEFAULT_MAX_CACHE_ENTRIES,
) -> list[dict[str, Any]]:
    """Load validated cached interaction entries from the local JSON file."""
    path = Path(
        cache_file
        or os.getenv("SEMANTIC_CACHE_FILE", DEFAULT_SEMANTIC_CACHE_FILE).strip()
        or DEFAULT_SEMANTIC_CACHE_FILE
    )
    if not path.exists():
        return []
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, ValueError) as error:
        logger.warning("Could not read semantic cache %s (%s); returning empty list.", path, error)
        return []

    raw_entries = parsed.get("entries") if isinstance(parsed, dict) else parsed
    if not isinstance(raw_entries, list):
        logger.warning("Semantic cache %s has unexpected format; returning empty list.", path)
        return []

    entries: list[dict[str, Any]] = []
    for item in raw_entries:
        entry = SemanticCacheEntry.from_dict(item)
        if entry is not None:
            entries.append(entry.to_dict())
    return entries[-max(1, int(max_entries)) :]


async def save_interaction(
    question: str,
    answer: str,
    *,
    cache_file: str | Path | None = None,
    embedding: Sequence[float] | None = None,
    api_key: str | None = None,
    request_fn: RequestFn | None = None,
    tags: Iterable[str] | None = None,
    metadata: dict[str, Any] | None = None,
    overwrite: bool = False,
) -> bool:
    """Embed (if needed) and persist a Q&A interaction into the local JSON semantic cache."""
    resolved_path = Path(
        cache_file
        or os.getenv("SEMANTIC_CACHE_FILE", DEFAULT_SEMANTIC_CACHE_FILE).strip()
        or DEFAULT_SEMANTIC_CACHE_FILE
    )
    cache = SemanticCache(
        cache_file=resolved_path,
        api_key=api_key,
        enabled=True,
        request_fn=request_fn,
    )
    vec = list(embedding) if embedding is not None else await get_embedding(
        question,
        api_key=api_key,
        request_fn=request_fn,
    )
    if vec is None:
        return False
    return await cache.store(
        question,
        answer,
        tags=tags,
        metadata=metadata,
        embedding=vec,
        overwrite=overwrite,
    )


async def lookup_cached_response(
    question: str,
    *,
    cache: SemanticCache | None = None,
    cache_file: str | Path | None = None,
    threshold: float = SIMILARITY_THRESHOLD,
    api_key: str | None = None,
    request_fn: RequestFn | None = None,
) -> str | None:
    """Hook sencillo para consultar la caché semántica antes de invocar al modelo generativo."""
    active_cache = cache or SemanticCache(
        cache_file=cache_file,
        similarity_threshold=threshold,
        api_key=api_key,
        request_fn=request_fn,
    )
    match = await active_cache.lookup(question, min_similarity=threshold)
    return match.answer if match is not None else None

