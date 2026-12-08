"""Correlation ID y span actual, propagados con `contextvars` (pasan a las tareas que se crean adentro).

El correlation ID sale del hecho que originó el trabajo, nunca de un número al azar:

| Origen | Correlation ID |
| --- | --- |
| Nota de recorrida | `COR-<nota_id>` |
| Escalado o alerta que entra al workflow de órdenes | `COR-<evento_id>` (el evento lleva el id de la nota: `EV-<nota>-<tag>`) |
| Cierre por voz | el de la orden que cierra |

Así `python -m sistema.observabilidad traza <nota_id>` encuentra todo lo que hizo esa nota, de la alerta al cierre.
"""

from __future__ import annotations

import contextlib
from collections.abc import Iterator
from contextvars import ContextVar

_correlacion: ContextVar[str | None] = ContextVar("correlacion_id", default=None)
_span: ContextVar[str | None] = ContextVar("span_id", default=None)


def correlacion() -> str | None:
    return _correlacion.get()


def span_actual() -> str | None:
    return _span.get()


def correlacion_de_nota(nota_id: str) -> str:
    return f"COR-{nota_id}"


@contextlib.contextmanager
def con_correlacion(correlacion_id: str | None) -> Iterator[str | None]:
    """Fija el correlation ID mientras dura el bloque (si viene None, deja el que había)."""
    if correlacion_id is None:
        yield _correlacion.get()
        return
    token = _correlacion.set(correlacion_id)
    try:
        yield correlacion_id
    finally:
        _correlacion.reset(token)


def fijar_span(span_id: str | None):
    return _span.set(span_id)


def restaurar_span(token) -> None:
    _span.reset(token)
