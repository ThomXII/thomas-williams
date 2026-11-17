"""Tools de búsqueda documental (RAG en PostgreSQL + pgvector): buscar con citas y verificar una cita."""

from __future__ import annotations

from ..rag.modelos import CitaVerificada, ConsultaDocumentos, RespuestaDocumentos, VerificarCita
from .base import ErrorHerramienta, Fuentes


def _buscador(f: Fuentes):
    if f.buscador is None:
        raise ErrorHerramienta("no_disponible", "La búsqueda documental no está configurada")
    return f.buscador


async def buscar_documentos(f: Fuentes, c: ConsultaDocumentos) -> RespuestaDocumentos:
    return await _buscador(f).buscar(c)


async def verificar_cita(f: Fuentes, c: VerificarCita) -> CitaVerificada:
    return await _buscador(f).verificar(c)
