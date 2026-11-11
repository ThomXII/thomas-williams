"""Normalización de texto en castellano de campo (sin tildes, minúsculas, puntuación como espacio)."""

from __future__ import annotations

import re
import unicodedata

_NO_ALFANUM = re.compile(r"[^a-z0-9ñ/\-\s]")
_ESPACIOS = re.compile(r"\s+")


def normalizar(texto: str | None) -> str:
    t = unicodedata.normalize("NFKD", (texto or "").lower())
    t = "".join(c for c in t if not unicodedata.combining(c))
    t = _NO_ALFANUM.sub(" ", t)
    return _ESPACIOS.sub(" ", t).strip()


def oraciones(texto: str | None) -> list[str]:
    """Corta en oraciones (antes de normalizar, porque la puntuación se pierde)."""
    partes = re.split(r"(?<=[.!?;])\s+|\n+", texto or "")
    return [p for p in (normalizar(x) for x in partes) if p]
