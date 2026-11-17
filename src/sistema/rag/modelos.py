"""Esquemas de entrada y salida de la búsqueda documental (estrictos: `extra="forbid"`, `strict=True`)."""

from __future__ import annotations

from datetime import date
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

Tag = Annotated[str, StringConstraints(pattern=r"^(B-10[1-3]|F-201[AB]|TK-301|FT-401|PLANTA)$")]
Cita = Annotated[str, StringConstraints(min_length=3, max_length=60,
                                        pattern=r"^([A-Z0-9-]+ §[A-Z0-9.]+|historial OT-\d{2}-\d{4})$")]
DocId = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9-]{2,20}$")]


class Estricto(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class ConsultaDocumentos(Estricto):
    """Búsqueda en manuales, buenas prácticas, contrato y el historial de órdenes."""

    consulta: str = Field(min_length=3, max_length=500, description="Pregunta o síntoma en castellano de planta")
    k: int = Field(default=5, ge=1, le=20, description="Cantidad de fragmentos a devolver")
    equipo: Tag | None = Field(default=None, description="Solo documentación que aplica a este equipo")
    fecha_referencia: date | None = Field(
        default=None, description="Fecha para la que vale la respuesta (revisión y lista de precios de ese momento). "
                                  "Sin fecha: la que se diga en la consulta (un año) o la de hoy")
    documentos: list[DocId] | None = Field(default=None, max_length=10, description="Limitar a estos documentos")
    incluir_reemplazadas: bool = Field(
        default=False, description="Incluir revisiones reemplazadas (solo para comparar revisiones; nunca para operar)")
    incluir_no_aplicables: bool = Field(
        default=False, description="Incluir otros modelos, opcionales, instalación y otras plantas")


class ResultadoDocumento(Estricto):
    cita: Cita
    documento: str
    titulo_documento: str
    revision: str | None
    seccion: str
    titulo: str
    pagina: int | None
    archivo: str | None = Field(description="Ruta en la API de la planta (/documentos/...), con la página del PDF")
    vigente_desde: date | None
    vigente_hasta: date | None
    documento_vigente: bool = Field(description="La revisión es la vigente hoy según el índice oficial")
    equipos: list[str]
    fecha: date | None = Field(description="Órdenes: fecha del aviso")
    texto: str
    sha256: str = Field(description="sha256 del texto completo de la sección: verifica que la cita no cambió")
    puntaje: float
    rango_lexico: int | None
    rango_semantico: int | None


class FiltrosAplicados(Estricto):
    equipos: list[str] | None
    equipos_de: str = Field(description="parametro | consulta | ninguno")
    ventana_desde: date | None
    ventana_hasta: date | None
    ventana_de: str = Field(description="parametro | consulta | hoy | sin_filtro")
    excluye_reemplazadas: bool
    excluye_no_aplicables: bool
    documentos: list[str] | None


class RespuestaDocumentos(Estricto):
    consulta: str
    resultados: list[ResultadoDocumento]
    filtros: FiltrosAplicados


class VerificarCita(Estricto):
    """Verifica que una cita exista, que el extracto esté literalmente en esa sección y que valga a la fecha."""

    cita: Cita
    extracto: str | None = Field(default=None, min_length=3, max_length=1000)
    fecha_referencia: date | None = None
    equipo: Tag | None = None


class CitaVerificada(Estricto):
    cita: str
    existe: bool
    extracto_presente: bool | None
    vigente_en_fecha: bool | None
    aplica: bool | None
    aplica_al_equipo: bool | None
    documento: str | None
    revision: str | None
    pagina: int | None
    sha256: str | None
    valida: bool = Field(description="Existe, el extracto está, vale a la fecha y aplica")
    motivos: list[str]
