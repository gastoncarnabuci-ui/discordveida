from __future__ import annotations

import os
import re
import unicodedata
from typing import Any

try:
    from google.genai import types
except ModuleNotFoundError:  # pragma: no cover - entornos sin google-genai instalado
    types = None  # type: ignore[assignment]

_SEARCH_TRIGGER_RE = re.compile(
    r"^(?:decime\s+que\s+es|busca|investiga)\b",
    re.IGNORECASE,
)


def _strip_accents(text: str) -> str:
    cleaned = unicodedata.normalize("NFKD", text or "")
    return "".join(ch for ch in cleaned if not unicodedata.combining(ch))


def should_enable_google_search(text: str) -> bool:
    """Activa google_search solo si el mensaje arranca con disparadores explícitos."""
    raw = os.getenv("GOOGLE_SEARCH_GROUNDING_ENABLED", "1").strip().casefold()
    if raw in {"0", "false", "no", "off"}:
        return False

    cleaned = _strip_accents(text).strip()
    if not cleaned:
        return False
    return bool(_SEARCH_TRIGGER_RE.match(cleaned))


def build_generate_config(
    *,
    system_instruction: str,
    max_output_tokens: int,
    enable_search: bool = False,
) -> Any:
    """Construye GenerateContentConfig añadiendo google_search únicamente bajo demanda."""
    kwargs: dict[str, Any] = {
        "system_instruction": system_instruction,
        "max_output_tokens": max_output_tokens,
    }
    if enable_search:
        kwargs["tools"] = [{"google_search": {}}]
    if types is None:
        return kwargs
    return types.GenerateContentConfig(**kwargs)
