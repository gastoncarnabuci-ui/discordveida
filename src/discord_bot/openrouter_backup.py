from __future__ import annotations

import json
import logging
import os
import urllib.request
from typing import Any
import asyncio

logger = logging.getLogger(__name__)

OPENROUTER_API_URL = "https://openrouter.ai/api/v1/chat/completions"
DEFAULT_BACKUP_MODEL = "meta-llama/llama-3-8b-instruct:free"


async def ask_openrouter_backup(
    prompt: str,
    *,
    system_instruction: str | None = None,
    model: str = DEFAULT_BACKUP_MODEL,
    api_key: str | None = None,
) -> str | None:
    """Función de respaldo automático en OpenRouter para cuando todas las cuotas de Gemini fallan."""
    key = api_key or os.getenv("OPENROUTER_API_KEY", "").strip()
    if not key:
        return None

    messages: list[dict[str, str]] = []
    if system_instruction:
        messages.append({"role": "system", "content": system_instruction})
    messages.append({"role": "user", "content": prompt})

    payload: dict[str, Any] = {
        "model": model,
        "messages": messages,
        "temperature": 0.7,
        "max_tokens": 900,
    }
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {key}",
        "HTTP-Referer": "https://replit.com/@aistudio",
        "X-Title": "VEIDA Discord Bot Universal Backup",
    }

    try:
        req = urllib.request.Request(
            OPENROUTER_API_URL,
            data=json.dumps(payload).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        loop = asyncio.get_running_loop()

        def _sync_request():
            with urllib.request.urlopen(req, timeout=12) as resp:
                return json.loads(resp.read().decode("utf-8"))

        data = await loop.run_in_executor(None, _sync_request)
        choices = data.get("choices")
        if isinstance(choices, list) and choices:
            message = choices[0].get("message") or {}
            content = message.get("content")
            if isinstance(content, str) and content.strip():
                return content.strip()
    except Exception as error:
        logger.warning("OpenRouter backup failed (%s): %s", type(error).__name__, error)
    return None
