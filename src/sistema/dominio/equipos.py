"""Resolución de nombres informales de equipos contra el listado de la planta (`GET /api/planta`).

En P0 solo se usa para decir de qué equipo es una alerta de seguridad. En P1 la usa el normalizador del parte,
que además pregunta cuando el nombre queda ambiguo ("la bomba" a secas).
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from .texto import normalizar


@dataclass(frozen=True)
class Equipo:
    tag: str
    tipo: str
    descripcion: str
    nombres: tuple[str, ...]


class CatalogoEquipos:
    def __init__(self, equipos: list[Equipo]):
        self.equipos = {e.tag: e for e in equipos}
        alias: list[tuple[str, str]] = []
        for e in equipos:
            for nombre in (e.tag, e.tag.replace("-", " "), *e.nombres):
                n = normalizar(nombre)
                if n:
                    alias.append((n, e.tag))
        # Los alias más largos primero: "el filtro a" antes que "el filtro".
        alias.sort(key=lambda a: -len(a[0]))
        self._alias = [(re.compile(rf"(?<![\w]){re.escape(n)}(?![\w])"), tag) for n, tag in alias]

    @classmethod
    def desde_planta(cls, planta: dict) -> "CatalogoEquipos":
        return cls([Equipo(e["tag"], e.get("tipo", ""), e.get("descripcion", ""), tuple(e.get("nombres", [])))
                    for e in planta.get("equipos", [])])

    def mencionados(self, texto: str | None) -> list[str]:
        """TAG de los equipos nombrados en el texto, en orden de aparición y sin repetir."""
        t = normalizar(texto)
        hallados: list[tuple[int, str]] = []
        ocupado: list[tuple[int, int]] = []
        for patron, tag in self._alias:
            for m in patron.finditer(t):
                if any(a < m.end() and m.start() < b for a, b in ocupado):
                    continue
                ocupado.append((m.start(), m.end()))
                hallados.append((m.start(), tag))
        vistos: list[str] = []
        for _, tag in sorted(hallados):
            if tag not in vistos:
                vistos.append(tag)
        return vistos
