from __future__ import annotations

import os
import re

PREFIX_PATTERNS = [
    r"^preguntar\s+",
    r"^pregunta\s+",
    r"^decime\s+qué\s+es\s+",
    r"^decime\s+que\s+es\s+",
]

DEFAULT_MIN_QUERY_WORDS = 2
SHORT_QUERY_REPLY = (
    "Tu mensaje es demasiado corto. Formulá una pregunta de al menos dos palabras "
    "para que gaste ciclos de procesador en responderte."
)


def limpiar_prefijos_consulta(texto: str) -> str:
    """Normaliza una consulta quitando prefijos conversacionales redundantes."""
    texto_limpio = (texto or "").strip()
    for patron in PREFIX_PATTERNS:
        if re.match(patron, texto_limpio, flags=re.IGNORECASE):
            texto_limpio = re.sub(patron, "", texto_limpio, flags=re.IGNORECASE).strip()
            break
    return texto_limpio


def extraer_consulta(contenido: str, bot_id: int) -> str | None:
    # 1. Verifica que el bot haya sido mencionado
    mencion = rf"<@!?{bot_id}>"
    if not re.search(mencion, contenido):
        return None

    # 2. Quita la mención y limpia espacios extra
    texto = re.sub(mencion, "", contenido).strip()
    if not texto:
        return None

    # 3. Si empieza con un prefijo tipo "preguntar ...", lo normaliza
    return limpiar_prefijos_consulta(texto)


def get_min_query_words() -> int:
    raw = os.getenv("MIN_MENTION_WORDS", str(DEFAULT_MIN_QUERY_WORDS)).strip()
    try:
        value = int(raw)
        return max(1, value)
    except ValueError:
        return DEFAULT_MIN_QUERY_WORDS


def es_consulta_muy_corta(texto: str, min_words: int | None = None) -> bool:
    """Devuelve True si la consulta tiene menos palabras que el mínimo requerido para Gemini."""
    cleaned = (texto or "").strip()
    if not cleaned:
        return True
    threshold = min_words if min_words is not None else get_min_query_words()
    words = re.findall(r"[A-Za-z0-9ÁÉÍÓÚáéíóúÜüÑñ]+", cleaned)
    return len(words) < threshold
