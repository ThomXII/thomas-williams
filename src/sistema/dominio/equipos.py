"""Equipos de la planta según `GET /api/planta`: nombres informales, manómetros locales y límites de alarma.

- `mencionados`: TAG de los equipos nombrados en un texto (lo usa la alerta de seguridad).
- `marcar`: reemplaza cada nombre por una marca `<eq:TAG>` en el texto normalizado del extractor del parte. Lo que
  no alcanza para saber el equipo ("la bomba" a secas, "el filtro" a secas) queda como `<eq?:bomba>`: es una
  ambigüedad y se le pregunta al operador.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from .texto import normalizar

# Nombres genéricos: dicen el tipo de equipo pero no cuál.
_GENERICOS = [
    (re.compile(r"(?<![\w<:])(?:la|esa|esta|una) bomba(?![\w>])"), "bomba"),
    (re.compile(r"(?<![\w<:])(?:el|ese|este|un) filtro(?![\w>])"), "filtro"),
]
MARCA_EQUIPO = re.compile(r"<eq(?P<amb>\?)?:(?P<id>[^>]+)>")


@dataclass(frozen=True)
class Equipo:
    tag: str
    tipo: str
    descripcion: str
    nombres: tuple[str, ...]
    manometro: str | None = None       # unidad del manómetro local (bombas)

    @property
    def nombre(self) -> str:
        """Cómo se lo nombra en la tablet: el primer nombre informal ("la uno"), o el TAG."""
        return self.nombres[0] if self.nombres else self.tag


@dataclass
class CatalogoEquipos:
    lista: list[Equipo]
    # (tag, variable del sensor) → {"alarma_alta": ..., "alarma_baja": ..., "disparo": ..., "unidad": ...}
    limites: dict[tuple[str, str], dict] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.equipos = {e.tag: e for e in self.lista}
        alias: list[tuple[str, str]] = []
        for e in self.lista:
            for nombre in (e.tag, e.tag.replace("-", " "), *e.nombres):
                n = normalizar(nombre)
                if n:
                    alias.append((n, e.tag))
        # Los alias más largos primero: "el filtro a" antes que "el filtro".
        alias.sort(key=lambda a: -len(a[0]))
        self._alias = [(re.compile(rf"(?<![\w<:]){re.escape(n)}(?![\w>])"), tag) for n, tag in alias]

    @classmethod
    def desde_planta(cls, planta: dict) -> "CatalogoEquipos":
        equipos = [Equipo(e["tag"], e.get("tipo", ""), e.get("descripcion", ""), tuple(e.get("nombres", [])),
                          (e.get("manometro_local") or {}).get("unidad"))
                   for e in planta.get("equipos", [])]
        limites = {(s["tag"], s["variable"]): {k: s[k] for k in ("alarma_alta", "alarma_baja", "disparo", "unidad")
                                               if k in s}
                   for s in planta.get("sensores", [])}
        return cls(equipos, limites)

    def tipo(self, tag: str) -> str | None:
        e = self.equipos.get(tag)
        return e.tipo if e else ("planta" if tag == "PLANTA" else None)

    def nombre(self, tag: str) -> str:
        e = self.equipos.get(tag)
        return e.nombre if e else ("la planta" if tag == "PLANTA" else tag)

    def de_tipo(self, *tipos: str) -> list[str]:
        return [e.tag for e in self.lista if e.tipo in tipos]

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

    def marcar(self, texto_normalizado: str) -> str:
        """Reemplaza nombres de equipos por `<eq:TAG>` y los genéricos por `<eq?:tipo>`."""
        t = texto_normalizado
        for patron, tag in self._alias:
            t = patron.sub(f"<eq:{tag}>", t)
        for patron, tipo in _GENERICOS:
            t = patron.sub(f"<eq?:{tipo}>", t)
        return t
