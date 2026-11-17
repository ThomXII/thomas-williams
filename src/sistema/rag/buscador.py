"""Retrieval híbrido con filtros de vigencia y aplicabilidad, y verificación de citas.

1. **Análisis de la consulta** (reglas, sin LLM): equipos nombrados ("la uno", "B3", "el filtro B") con el catálogo
   de `GET /api/planta`, y un año dicho en la consulta ("un trabajo de 2024") como fecha de referencia.
2. **Filtros**: solo lo que vale a la fecha de referencia (por defecto, hoy: la Rev. D y no la C; la lista de precios
   vigente y no la del contrato anterior), lo que aplica a PIA-3 y, si hay equipo, lo que aplica a ese equipo.
3. **Búsquedas** en PostgreSQL: BM25 en SQL y coseno en pgvector, este último por separado para la documentación y
   para las órdenes del historial (géneros distintos), fusionadas con Reciprocal Rank Fusion (k=60).
4. **Resultados con cita** (`TX350-D §3.2`), revisión, página del PDF y sha256 del texto: `verificar_cita` comprueba
   que la cita existe, que el extracto está literalmente en esa sección y que vale a la fecha y al equipo.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import replace
from datetime import date

from ..dominio.equipos import CatalogoEquipos
from ..dominio.texto import normalizar
from .embeddings import Embebedor
from .modelos import (CitaVerificada, ConsultaDocumentos, FiltrosAplicados, RespuestaDocumentos, ResultadoDocumento,
                      VerificarCita)
from .repositorio import Filtros, RepoRag

RRF_K = 60
CANDIDATOS = 50
MAX_TEXTO = 1500

_ANIO = re.compile(r"\b(19[89]\d|20[0-4]\d)\b")
# "B3", "B 3", "B-3", "b1": forma corta de los TAG de bombas en el campo.
_BOMBA_CORTA = re.compile(r"\bb[\s-]?([123])\b")
# "filtro B", "al filtro secundario", "filtro A" (pero no "del filtro a la bomba").
_FILTRO_CORTO = re.compile(r"\bfiltro (a|b|primario|secundario)\b(?! (?:la|el|los|las)\b)")
_FILTRO_TAG = {"a": "F-201A", "primario": "F-201A", "b": "F-201B", "secundario": "F-201B"}


def equipos_en(texto: str, catalogo: CatalogoEquipos | None) -> list[str]:
    hallados = list(catalogo.mencionados(texto)) if catalogo else []
    t = normalizar(texto)
    cortos = [f"B-10{m.group(1)}" for m in _BOMBA_CORTA.finditer(t)]
    cortos += [_FILTRO_TAG[m.group(1)] for m in _FILTRO_CORTO.finditer(t)]
    return hallados + [tag for i, tag in enumerate(cortos) if tag not in hallados and tag not in cortos[:i]]


def anios_en(texto: str) -> list[int]:
    return sorted({int(a) for a in _ANIO.findall(texto)})


def rrf(*rankings: list[str], k: int = RRF_K) -> list[tuple[str, float]]:
    puntaje: dict[str, float] = {}
    for ranking in rankings:
        for i, cita in enumerate(ranking):
            puntaje[cita] = puntaje.get(cita, 0.0) + 1.0 / (k + i + 1)
    return sorted(puntaje.items(), key=lambda x: (-x[1], x[0]))


class Buscador:
    def __init__(self, repo: RepoRag, embebedor: Embebedor, catalogo: CatalogoEquipos | None = None,
                 hoy: Callable[[], date] = date.today, usar_lexica: bool = True, usar_semantica: bool = True,
                 detectar_equipos: bool = True, semantica_por_genero: bool = True):
        self.repo = repo
        self.detectar_equipos = detectar_equipos
        self.semantica_por_genero = semantica_por_genero
        self.embebedor = embebedor
        self.catalogo = catalogo
        self.hoy = hoy
        self.usar_lexica = usar_lexica
        self.usar_semantica = usar_semantica

    def filtros(self, c: ConsultaDocumentos) -> tuple[Filtros, FiltrosAplicados]:
        if c.equipo:
            equipos, equipos_de = [c.equipo], "parametro"
        elif self.detectar_equipos and (detectados := equipos_en(c.consulta, self.catalogo)):
            equipos, equipos_de = detectados, "consulta"
        else:
            equipos, equipos_de = None, "ninguno"
        if c.incluir_reemplazadas:
            desde = hasta = None
            ventana_de = "sin_filtro"
        elif c.fecha_referencia:
            desde = hasta = c.fecha_referencia
            ventana_de = "parametro"
        elif anios := anios_en(c.consulta):
            desde, hasta = date(anios[0], 1, 1), date(anios[-1], 12, 31)
            ventana_de = "consulta"
        else:
            desde = hasta = self.hoy()
            ventana_de = "hoy"
        f = Filtros(equipos=equipos, desde=desde, hasta=hasta, incluir_no_aplicables=c.incluir_no_aplicables,
                    documentos=list(c.documentos) if c.documentos else None)
        aplicados = FiltrosAplicados(equipos=equipos, equipos_de=equipos_de, ventana_desde=desde, ventana_hasta=hasta,
                                     ventana_de=ventana_de, excluye_reemplazadas=desde is not None,
                                     excluye_no_aplicables=not c.incluir_no_aplicables, documentos=f.documentos)
        return f, aplicados

    async def buscar(self, c: ConsultaDocumentos) -> RespuestaDocumentos:
        filtros, aplicados = self.filtros(c)
        lexica: list[str] = []
        semantica: list[str] = []
        if self.usar_lexica:
            lexica = [cita for cita, _ in await self.repo.lexica(c.consulta, filtros, CANDIDATOS)]
        rankings = [lexica]
        if self.usar_semantica:
            vector = await self.embebedor.consulta(c.consulta)
            if self.semantica_por_genero:
                # Un ranking semántico por género: la prosa de los manuales le gana en similitud al texto de campo
                # de las órdenes aunque la orden sea la respuesta, así que cada género compite con los suyos.
                for genero in (False, True):
                    r = [cita for cita, _ in await self.repo.semantica(vector, replace(filtros, historial=genero),
                                                                       CANDIDATOS)]
                    rankings.append(r)
                semantica = [cita for cita, _ in rrf(*rankings[1:])]
            else:
                semantica = [cita for cita, _ in await self.repo.semantica(vector, filtros, CANDIDATOS)]
                rankings.append(semantica)
        fusion = rrf(*(r for r in rankings if r))[:c.k]
        filas = await self.repo.fragmentos([cita for cita, _ in fusion])
        resultados = []
        for cita, puntaje in fusion:
            r = filas[cita]
            resultados.append(ResultadoDocumento(
                cita=cita, documento=r["documento_id"], titulo_documento=r["titulo_documento"],
                revision=r["revision"], seccion=r["numero"], titulo=r["titulo"], pagina=r["pagina"],
                archivo=_archivo(r), vigente_desde=r["vigente_desde"], vigente_hasta=r["vigente_hasta"],
                documento_vigente=r["documento_vigente"], equipos=list(r["equipos"]), fecha=r["fecha"],
                texto=_recortar(r["texto"]), sha256=r["sha256"], puntaje=round(puntaje, 6),
                rango_lexico=lexica.index(cita) + 1 if cita in lexica else None,
                rango_semantico=semantica.index(cita) + 1 if cita in semantica else None))
        return RespuestaDocumentos(consulta=c.consulta, resultados=resultados, filtros=aplicados)

    async def citas(self, consulta: str, k: int) -> list[str]:
        """Solo las citas, en orden (lo que pide `corpus.evaluar.evaluar`)."""
        r = await self.buscar(ConsultaDocumentos(consulta=consulta, k=min(k, 20)))
        return [x.cita for x in r.resultados]

    async def verificar(self, v: VerificarCita) -> CitaVerificada:
        r = (await self.repo.fragmentos([v.cita])).get(v.cita)
        if r is None:
            return CitaVerificada(cita=v.cita, existe=False, extracto_presente=None, vigente_en_fecha=None,
                                  aplica=None, aplica_al_equipo=None, documento=None, revision=None, pagina=None,
                                  sha256=None, valida=False, motivos=["la cita no existe en el corpus indexado"])
        motivos = []
        presente = None
        if v.extracto is not None:
            presente = normalizar(v.extracto) in normalizar(r["texto"])
            if not presente:
                motivos.append("el extracto no está en esa sección")
        fecha = v.fecha_referencia or self.hoy()
        vigente = ((r["vigente_desde"] is None or r["vigente_desde"] <= fecha)
                   and (r["vigente_hasta"] is None or r["vigente_hasta"] > fecha))
        if not vigente:
            motivos.append(f"no vale al {fecha.isoformat()} (vigencia {r['vigente_desde'] or '…'} a "
                           f"{r['vigente_hasta'] or '…'})")
        if not r["aplica"]:
            motivos.append(f"no aplica a PIA-3: {r['motivo_no_aplica']}")
        al_equipo = None
        if v.equipo:
            eq = list(r["equipos"])
            al_equipo = not eq or v.equipo in eq or "PLANTA" in eq
            if not al_equipo:
                motivos.append(f"no aplica a {v.equipo} (aplica a {', '.join(eq)})")
        valida = presente is not False and vigente and r["aplica"] and al_equipo is not False
        return CitaVerificada(cita=v.cita, existe=True, extracto_presente=presente, vigente_en_fecha=vigente,
                              aplica=r["aplica"], aplica_al_equipo=al_equipo, documento=r["documento_id"],
                              revision=r["revision"], pagina=r["pagina"], sha256=r["sha256"], valida=valida,
                              motivos=motivos)


def _archivo(r: dict) -> str | None:
    if r["archivo_pdf"]:
        return f"/documentos/{r['archivo_pdf']}" + (f"#page={r['pagina']}" if r["pagina"] else "")
    return f"/documentos/{r['archivo_md']}" if r["archivo_md"] else None


def _recortar(texto: str) -> str:
    return texto if len(texto) <= MAX_TEXTO else texto[:MAX_TEXTO].rsplit(" ", 1)[0] + " …"
