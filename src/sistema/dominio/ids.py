"""Ids deterministas: el mismo hecho produce siempre el mismo id (idempotencia ante reintentos y reinicios)."""

from __future__ import annotations


def evento_seguridad(nota_id: str) -> str:
    return f"EV-{nota_id}-SEG"


def evento_parte(nota_id: str, tag: str | None) -> str:
    return f"EV-{nota_id}-{tag or 'PLANTA'}"


def tablet_aviso_seguridad(nota_id: str) -> str:
    return f"MT-{nota_id}-SEG"


def tablet_borrador(nota_id: str, intento: int) -> str:
    return f"MT-{nota_id}-B{intento}"


def tablet_pregunta(nota_id: str, n: int) -> str:
    return f"MT-{nota_id}-P{n}"


def tablet_parte_cierre(nota_id: str, confirmado: bool) -> str:
    return f"MT-{nota_id}-{'OK' if confirmado else 'SC'}"


def parte(nota_id: str) -> str:
    return f"PARTE-{nota_id}"


def clave_publicacion(topico: str, mensaje_id: str, variante: str = "") -> str:
    return f"{topico}|{mensaje_id}|{variante}" if variante else f"{topico}|{mensaje_id}"
