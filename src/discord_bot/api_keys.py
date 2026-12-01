from __future__ import annotations

import logging
import os
import re
import time
from collections.abc import Callable

logger = logging.getLogger(__name__)

DEFAULT_KEY_COOLDOWN_SECONDS = 65.0
DEFAULT_DAILY_KEY_COOLDOWN_SECONDS = 3600.0
MAX_NUMBERED_SECRETS = 10

SCOPE_ENV_VARS: dict[str, tuple[str, ...]] = {
    "text": ("GEMINI_API_KEY",),
    "tts": ("GEMINI_TTS_API_KEY", "GEMINI_API_KEY"),
    "live": ("GEMINI_LIVE_API_KEY", "GEMINI_API_KEY"),
    "tools": ("GEMINI_TOOLS_API_KEY", "GEMINI_API_KEY"),
    "transcribe": ("GEMINI_TRANSCRIBE_API_KEY", "GEMINI_API_KEY"),
    "embedding": ("GEMINI_EMBEDDING_API_KEY", "GEMINI_REACTIONS_API_KEY", "GEMINI_API_KEY"),
    "reactions": ("GEMINI_REACTIONS_API_KEY",),
}


def _split_key_list(raw: str | None) -> list[str]:
    if not raw:
        return []
    parts = re.split(r"[,;\n\r]+", raw)
    return [part.strip() for part in parts if part.strip()]


def _parse_cooldown_seconds() -> float:
    raw = os.getenv("GEMINI_KEY_COOLDOWN_SECONDS", "").strip()
    if not raw:
        return DEFAULT_KEY_COOLDOWN_SECONDS
    try:
        return max(1.0, float(raw))
    except ValueError:
        return DEFAULT_KEY_COOLDOWN_SECONDS


def collect_backup_keys() -> list[str]:
    """Recoge claves de respaldo configuradas en Replit Secrets sin duplicados."""
    candidates: list[str] = []
    candidates.extend(_split_key_list(os.getenv("GEMINI_BACKUP_API_KEYS")))
    candidates.extend(_split_key_list(os.getenv("GEMINI_API_KEYS")))
    for idx in range(2, MAX_NUMBERED_SECRETS + 1):
        val = os.getenv(f"GEMINI_API_KEY_{idx}", "").strip()
        if val:
            candidates.append(val)

    deduped: list[str] = []
    seen: set[str] = set()
    for key in candidates:
        if key not in seen:
            seen.add(key)
            deduped.append(key)
    return deduped


def resolve_scope_keys(scope: str = "text", *, include_backups: bool = True) -> list[str]:
    """Devuelve la lista ordenada de claves API válidas para un módulo/scope."""
    env_names = SCOPE_ENV_VARS.get(scope, ("GEMINI_API_KEY",))
    ordered: list[str] = []
    seen: set[str] = set()

    for env_name in env_names:
        val = os.getenv(env_name, "").strip()
        if val and val not in seen:
            seen.add(val)
            ordered.append(val)

    if include_backups and scope != "reactions":
        for backup in collect_backup_keys():
            if backup not in seen:
                seen.add(backup)
                ordered.append(backup)

    return ordered


class KeyPool:
    """Administra claves Gemini por función y rotación automática ante errores 429/cuota."""

    def __init__(self, *, monotonic_fn: Callable[[], float] | None = None) -> None:
        self._monotonic = monotonic_fn or time.monotonic
        self._cooldown_until: dict[str, float] = {}

    def _is_in_cooldown(self, api_key: str, now: float) -> bool:
        until = self._cooldown_until.get(api_key)
        if until is None:
            return False
        if now >= until:
            self._cooldown_until.pop(api_key, None)
            return False
        return True

    def mark_rate_limited(
        self,
        api_key: str,
        *,
        error_text: str = "",
        cooldown_seconds: float | None = None,
    ) -> float:
        """Pone una clave en enfriamiento temporal para priorizar otras claves del pool."""
        if not api_key:
            return 0.0
        if cooldown_seconds is not None:
            duration = max(1.0, float(cooldown_seconds))
        else:
            lowered = (error_text or "").casefold()
            if any(token in lowered for token in ("per day", "daily", "rpd", "exceeded your current quota")):
                duration = DEFAULT_DAILY_KEY_COOLDOWN_SECONDS
            else:
                duration = _parse_cooldown_seconds()

        until = self._monotonic() + duration
        self._cooldown_until[api_key] = until
        logger.warning(
            "API key rotated out for %.0fs after quota/rate-limit response.",
            duration,
        )
        return duration

    def mark_invalid(self, api_key: str) -> None:
        if api_key:
            self._cooldown_until[api_key] = self._monotonic() + DEFAULT_DAILY_KEY_COOLDOWN_SECONDS

    def candidate_keys(self, scope: str = "text", *, include_backups: bool = True) -> list[str]:
        """Devuelve claves sanas primero; si todas están en cooldown, conserva el orden original."""
        keys = resolve_scope_keys(scope, include_backups=include_backups)
        if not keys:
            return []
        now = self._monotonic()
        healthy = [k for k in keys if not self._is_in_cooldown(k, now)]
        if healthy:
            return healthy
        # Si todas están en enfriamiento, ordena por la que vence antes
        return sorted(keys, key=lambda k: self._cooldown_until.get(k, 0.0))

    def active_key(self, scope: str = "text", *, include_backups: bool = True) -> str | None:
        candidates = self.candidate_keys(scope, include_backups=include_backups)
        return candidates[0] if candidates else None

