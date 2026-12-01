from __future__ import annotations

import asyncio
import logging
import urllib.request
from typing import Any

try:
    from google.genai import types
except ModuleNotFoundError:  # pragma: no cover - entornos sin google-genai instalado
    types = None  # type: ignore[assignment]

logger = logging.getLogger(__name__)

SUPPORTED_IMAGE_MIME_TYPES = {
    "image/png",
    "image/jpeg",
    "image/jpg",
    "image/webp",
}
_EXT_TO_MIME = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
}
MAX_ATTACHMENT_BYTES = 8 * 1024 * 1024  # 8 MB máximo seguro en memoria
MAX_ATTACHMENTS_PER_MESSAGE = 3


def resolve_image_mime_type(attachment: Any) -> str | None:
    """Determina si el adjunto corresponde a PNG, JPEG o WebP."""
    raw_ct = str(getattr(attachment, "content_type", "") or "").split(";")[0].strip().lower()
    if raw_ct in SUPPORTED_IMAGE_MIME_TYPES:
        return "image/jpeg" if raw_ct == "image/jpg" else raw_ct

    filename = str(getattr(attachment, "filename", "") or "").strip().lower()
    for ext, mime in _EXT_TO_MIME.items():
        if filename.endswith(ext):
            return mime
    return None


async def read_attachment_image_bytes(
    attachment: Any,
    *,
    max_bytes: int = MAX_ATTACHMENT_BYTES,
) -> tuple[bytes, str] | None:
    """Lee los bytes de un adjunto de imagen reutilizando descarga segura en memoria."""
    mime_type = resolve_image_mime_type(attachment)
    if mime_type is None:
        return None

    declared_size = getattr(attachment, "size", None)
    if isinstance(declared_size, int) and declared_size > max_bytes:
        logger.warning(
            "Skipped oversized image attachment (%d bytes > %d).",
            declared_size,
            max_bytes,
        )
        return None

    # 1. Usar attachment.read() de discord.py si existe
    read_fn = getattr(attachment, "read", None)
    if callable(read_fn):
        try:
            data = await read_fn()
            if data and len(data) <= max_bytes:
                return bytes(data), mime_type
            logger.warning("Image attachment empty or exceeded %d bytes after read.", max_bytes)
            return None
        except Exception as error:
            logger.debug("attachment.read() failed, trying URL fallback: %s", error)

    # 2. Fallback idéntico a critique_avatar usando urllib en executor
    url = str(getattr(attachment, "url", "") or "").strip()
    if not url:
        return None

    loop = asyncio.get_running_loop()

    def _download() -> bytes:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=6) as resp:
            chunk = resp.read(max_bytes + 1)
            if len(chunk) > max_bytes:
                raise ValueError("Attachment exceeded max allowed bytes.")
            return chunk

    try:
        data = await loop.run_in_executor(None, _download)
        if not data:
            return None
        return data, mime_type
    except Exception as error:
        logger.warning("Could not download Discord image attachment: %s", error)
        return None


async def collect_message_images(
    attachments: Any,
    *,
    max_images: int = MAX_ATTACHMENTS_PER_MESSAGE,
    max_bytes: int = MAX_ATTACHMENT_BYTES,
) -> list[tuple[bytes, str]]:
    """Extrae hasta `max_images` imágenes válidas de `message.attachments`."""
    if not attachments:
        return []
    results: list[tuple[bytes, str]] = []
    for att in attachments:
        if len(results) >= max_images:
            break
        loaded = await read_attachment_image_bytes(att, max_bytes=max_bytes)
        if loaded is not None:
            results.append(loaded)
    return results


def build_image_parts(images: list[tuple[bytes, str]]) -> list[Any]:
    if types is None:
        return [
            {"inline_data": {"data": img_bytes, "mime_type": mime_type}}
            for img_bytes, mime_type in images
        ]
    return [
        types.Part.from_bytes(data=img_bytes, mime_type=mime_type)
        for img_bytes, mime_type in images
    ]
