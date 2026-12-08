"""SQL armado con nombres de columna: los valores van siempre como parámetros; los nombres, validados.

Los `UPDATE ... SET {columnas}` de los repositorios toman los nombres de `**campos` que arma el propio código
(nunca de la entrada del operador ni del LLM). Igual se validan acá, como defensa en profundidad: un nombre que no es
un identificador simple de SQL corta con ValueError antes de llegar a la base.
"""

from __future__ import annotations

import re
from collections.abc import Iterable

_IDENTIFICADOR = re.compile(r"[a-z_][a-z0-9_]{0,62}")


def columna(nombre: str) -> str:
    if not isinstance(nombre, str) or not _IDENTIFICADOR.fullmatch(nombre):
        raise ValueError(f"nombre de columna no permitido: {nombre!r}")
    return nombre


def asignaciones(nombres: Iterable[str], nombrados: bool = True) -> str:
    """`a = %(a)s, b = %(b)s` (o `a = %s, b = %s` con `nombrados=False`), con cada nombre validado."""
    marca = "%({})s" if nombrados else "%s"
    return ", ".join(f"{columna(k)} = {marca.format(k) if nombrados else marca}" for k in nombres)
