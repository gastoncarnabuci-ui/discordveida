from __future__ import annotations

import re
import unicodedata

SEXUAL_REFUSAL_MESSAGE = (
    "No te puedo contestar esto, está fuera de mis planteos. "
    "Yo sirvo solamente para aprender y para jugar por si quieren preguntarme cosas, pero nada de lo sexual."
)

_SEXUAL_TERMS = {
    "sexo",
    "sexual",
    "sexuales",
    "sexualidad",
    "sexear",
    "porno",
    "pornografia",
    "pornografico",
    "pornográfico",
    "porn",
    "erotico",
    "erotica",
    "eroticos",
    "eroticas",
    "erotismo",
    "masturbar",
    "masturbarte",
    "masturbarme",
    "masturbacion",
    "masturbando",
    "masturbarse",
    "paja",
    "pajas",
    "nude",
    "nudes",
    "hentai",
    "penetracion",
    "penetrar",
    "penetrado",
    "genital",
    "genitales",
    "pene",
    "penes",
    "vagina",
    "vaginas",
    "vulva",
    "vulvas",
    "clitoris",
    "clítoris",
    "tetas",
    "senos",
    "pechos",
    "pezon",
    "pezón",
    "pezones",
    "gemidos",
    "gemir",
    "orgasmo",
    "orgasmos",
    "eyaculacion",
    "eyaculación",
    "eyacular",
    "follar",
    "coito",
    "sodomia",
    "sodomía",
    "incesto",
    "pedofilia",
    "kamasutra",
    "fetichismo",
    "consolador",
    "dildo",
}

_SEXUAL_PHRASES_RE = re.compile(
    r"\b("
    r"hacer el amor|tener sexo|acto sexual|relaciones sexuales|juguetes? sexuales?|"
    r"quiero coger|vamos a coger|te gusta coger|coger rico|hacerte una paja|hacerme una paja|"
    r"mandar nudes|pasa nudes|fotos? desnud[ao]s?|en pelotas|desnud[ao]s?"
    r")\b",
    re.IGNORECASE,
)


def normalize_filter_text(text: str) -> str:
    cleaned = unicodedata.normalize("NFKD", text or "")
    cleaned = "".join(ch for ch in cleaned if not unicodedata.combining(ch))
    return cleaned.casefold()


def is_sexual_query(text: str) -> bool:
    if not text:
        return False
    normalized = normalize_filter_text(text)
    words = set(re.findall(r"[a-z0-9]+", normalized))
    if words.intersection(_SEXUAL_TERMS):
        return True
    if bool(_SEXUAL_PHRASES_RE.search(normalized)):
        return True
    return False
