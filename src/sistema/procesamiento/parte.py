"""Parte de recorrida por voz (módulo A): de la nota transcripta al parte confirmado por el operador.

Recorrido de una nota (corre en su propio trabajador, después de la ruta de seguridad, que no espera a esto):

1. Baja las fotos de la API de la planta y las guarda (son evidencia y quedan atadas a su fila).
2. Extrae el parte por reglas; lo que las reglas no entienden va al LLM local, con presupuesto y timeout.
3. Anota cada lectura con los límites de alarma (código) y con el historial de 45 días del sensor (atípicos).
4. Si hay algo ambiguo (equipo, valor o unidad) pregunta, de a una cosa y con tope de preguntas. Si no, no pregunta.
5. Publica el borrador en `sistema/tablet` (`MensajeTablet` con `Pantalla.filas`) y espera la respuesta en
   `planta/respuestas`: confirma, corrige (se aplica y sale un borrador nuevo) o no se entiende (se repregunta una
   vez). Los valores atípicos se piden confirmar en el mismo borrador, sin pregunta aparte.
6. Solo con la confirmación del operador se guarda el parte confirmado (con el `ts` de la nota).

Cada paso se persiste antes de publicar: un corte de luz retoma el diálogo donde estaba. Todo lo que sale a la
tablet tiene id determinista, así un reintento no duplica nada. Un único trabajador consume notas, respuestas y
vencimientos en orden: no hay carreras entre una respuesta y su vencimiento.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timezone

from planta_contrato import FilaParte, MensajeTablet, Pantalla, RespuestaOperador, Topicos

from ..dominio import ids
from ..dominio.equipos import CatalogoEquipos
from ..dominio.numeros import decir
from ..dominio.parte import Ambiguedad, Extraccion, Fila, unificar
from ..dominio.variables import UNIDAD_HABLADA, UNIDAD_VISIBLE, VARIABLES, desde_base
from ..llm.cliente import ClienteLLM, Presupuesto
from ..llm.tareas import extraer_filas, interpretar_respuesta
from .extraccion import ExtractorReglas, revisar_valores
from .historial import Historial
from .respuestas import Interpretacion, InterpreteRespuestas

log = logging.getLogger(__name__)

ABIERTOS = ("pendiente", "preguntando", "borrador")
MAX_INTENTOS_NOTA = 3


@dataclass
class ConfigParte:
    max_preguntas: int = 2               # preguntas por nota (además del borrador)
    max_borradores: int = 4              # borradores por nota
    max_no_entendidos: int = 1           # respuestas no entendidas antes de dejarlo sin confirmar
    espera_planta_s: float = 1800.0      # sin respuesta en 30 min de planta → vencido
    espera_real_min_s: float = 60.0      # ... y al menos 1 min real (la planta puede correr a ×1800)
    vigilancia_s: float = 5.0
    timeout_s: float = 90.0              # extracción + LLM + historial de una nota (tiempo real)
    fotos_timeout_s: float = 15.0
    llm_max_llamadas: int = 3            # por nota, sumando extracción y respuestas
    llm_max_tokens: int = 4000
    historial_dias: int = 45


Reloj = Callable[[], datetime | None]
AlCerrar = Callable[[str, datetime, list[Fila], bool, list[str]], Awaitable[None]]


class AgenteParte:
    def __init__(self, repo, api, bus, catalogo: CatalogoEquipos | None, historial: Historial | None = None,
                 llm: ClienteLLM | None = None, cfg: ConfigParte | None = None, stt=None, reloj: Reloj | None = None,
                 al_cerrar: AlCerrar | None = None):
        self.repo, self.api, self.bus = repo, api, bus
        self.cfg = cfg or ConfigParte()
        self._catalogo = catalogo
        self.historial = historial or Historial(api, self.cfg.historial_dias)
        self.llm, self.stt = llm, stt
        self.reloj = reloj or (lambda: getattr(bus, "ultimo_ts_planta", None))
        # Lo que sigue al cerrar un parte (la detección en planta): confirmado o sin confirmar, con sus filas.
        self.al_cerrar = al_cerrar
        self.cola: asyncio.Queue[tuple[str, object]] = asyncio.Queue()
        self._t0: dict[str, float] = {}           # nota → momento en que se encoló (latencia real)
        self._intentos: dict[str, int] = {}
        self._venciendo: set[str] = set()

    # ------------------------------------------------------------------ entrada

    async def encolar(self, nota_id: str) -> None:
        self._t0.setdefault(nota_id, time.monotonic())
        await self.cola.put(("nota", nota_id))

    async def recibir_respuesta(self, respuesta: RespuestaOperador, *_args) -> None:
        await self.cola.put(("respuesta", respuesta))

    async def reanudar(self) -> None:
        """Después de un reinicio: notas sin parte, partes a medio extraer y mensajes que quizá no salieron."""
        for nota_id in await self.repo.notas_sin_parte():
            await self.encolar(nota_id)
        for p in await self.repo.partes_abiertos():
            if p["estado"] == "pendiente":
                await self.encolar(p["nota_id"])
            elif p["mensaje_pendiente"]:
                m = await self.repo.mensaje(p["mensaje_pendiente"])
                if m:
                    await self._publicar(m)       # idempotente por clave: si ya salió, no sale de nuevo

    async def trabajar(self) -> None:
        while True:
            tipo, dato = await self.cola.get()
            await self.manejar(tipo, dato)

    async def manejar(self, tipo: str, dato: object) -> None:
        try:
            if tipo == "nota":
                await self.procesar_nota(str(dato))
            elif tipo == "respuesta":
                await self.procesar_respuesta(dato)  # type: ignore[arg-type]
            elif tipo == "vencido":
                await self.procesar_vencido(str(dato))
        except Exception as e:  # noqa: BLE001 - un evento malo no frena a los demás
            log.exception("Error en el parte (%s %s)", tipo, getattr(dato, "id", dato))
            if tipo == "nota":
                await self._reintentar(str(dato), e)
        finally:
            if tipo == "vencido":
                self._venciendo.discard(str(dato))

    async def vigilar(self) -> None:
        """Vence las preguntas y borradores sin respuesta (en tiempo de planta, con un mínimo real)."""
        while True:
            await asyncio.sleep(self.cfg.vigilancia_s)
            await self.revisar_vencidos()

    async def revisar_vencidos(self) -> None:
        ahora = self.reloj()
        if ahora is None:
            return
        real = datetime.now(timezone.utc)
        for m in await self.repo.mensajes_esperando():
            if m["mensaje_id"] in self._venciendo:
                continue
            if (ahora - m["ts"]).total_seconds() >= self.cfg.espera_planta_s and \
                    (real - m["publicado_en"]).total_seconds() >= self.cfg.espera_real_min_s:
                self._venciendo.add(m["mensaje_id"])
                await self.cola.put(("vencido", m["mensaje_id"]))

    async def _reintentar(self, nota_id: str, error: Exception) -> None:
        n = self._intentos[nota_id] = self._intentos.get(nota_id, 0) + 1
        if n < MAX_INTENTOS_NOTA:
            await asyncio.sleep(1)
            await self.cola.put(("nota", nota_id))
            return
        try:
            await self.repo.actualizar_parte(nota_id, estado="error", motivo=str(error)[:500])
        except Exception:  # noqa: BLE001
            log.exception("No se pudo marcar el parte %s en error", nota_id)

    async def _cat(self) -> CatalogoEquipos:
        if self._catalogo is None:
            self._catalogo = CatalogoEquipos.desde_planta(await self.api.planta())
        return self._catalogo

    # ------------------------------------------------------------------ nota → extracción

    async def procesar_nota(self, nota_id: str) -> None:
        nota = await self.repo.nota(nota_id)
        if nota is None or nota["estado"] != "procesada":
            return
        await self.repo.crear_parte(nota)
        parte = await self.repo.parte(nota_id)
        if parte is None or parte["estado"] != "pendiente":
            return
        cat = await self._cat()
        limite = time.monotonic() + self.cfg.timeout_s
        met: dict = {"transcripcion_chars": len(nota.get("transcripcion") or "")}
        fotos = list(nota.get("fotos") or [])

        await self._bajar_fotos(nota_id, fotos, met)

        t = time.monotonic()
        ext = ExtractorReglas(cat).extraer(nota.get("transcripcion") or "", fotos)
        met["t_extraccion_ms"] = int((time.monotonic() - t) * 1000)

        presupuesto = self._presupuesto(met)
        if ext.sin_interpretar and self.llm is not None and not ext.seguridad:
            t = time.monotonic()
            try:
                nuevas, rechazadas = await asyncio.wait_for(
                    extraer_filas(self.llm, ext.sin_interpretar, cat, presupuesto, nota_id),
                    max(1.0, limite - time.monotonic()))
            except asyncio.TimeoutError:
                nuevas, rechazadas = [], [{"motivo": "timeout"}]
            claves = {f.clave for f in ext.filas}
            ext.filas += [f for f in nuevas if f.clave not in claves]
            revisar_valores(ext, cat)
            met.update(t_llm_extraccion_ms=int((time.monotonic() - t) * 1000), llm_filas=len(nuevas),
                       llm_rechazadas=rechazadas[:5])
        self._guardar_presupuesto(met, presupuesto)

        ext.filas = await self._anotar(ext.filas, parte["ts"], cat, limite, met)
        met.update(filas=len(ext.filas), ambiguedades=len(ext.ambiguedades), sin_interpretar=len(ext.sin_interpretar),
                   descartados=len(ext.descartados), seguridad=ext.seguridad)
        await self.repo.actualizar_parte(nota_id, extraccion=ext.model_dump(), metricas=met)
        log.info("Parte %s: %d filas, %d ambigüedades, %d sin interpretar", nota_id, len(ext.filas),
                 len(ext.ambiguedades), len(ext.sin_interpretar))
        await self._siguiente_paso(nota_id, ext, nota["ts"])

    async def _bajar_fotos(self, nota_id: str, fotos: list[str], met: dict) -> None:
        t, ok = time.monotonic(), 0
        for url in fotos:
            try:
                contenido = await asyncio.wait_for(self.api.descargar(url), self.cfg.fotos_timeout_s)
                await self.repo.guardar_adjunto(nota_id, url, "foto", contenido)
                ok += 1
            except Exception as e:  # noqa: BLE001 - sin la foto el parte sigue; queda registrado
                log.warning("No se pudo bajar la foto %s de %s: %s", url, nota_id, e)
                await self.repo.guardar_adjunto(nota_id, url, "foto", None, error=str(e)[:300] or type(e).__name__)
        met.update(fotos=len(fotos), fotos_ok=ok, t_fotos_ms=int((time.monotonic() - t) * 1000))

    async def _anotar(self, filas: list[Fila], ts: datetime, cat: CatalogoEquipos, limite: float | None = None,
                      met: dict | None = None) -> list[Fila]:
        t = time.monotonic()
        espera = max(1.0, (limite - time.monotonic()) if limite else self.cfg.timeout_s)
        try:
            filas = await asyncio.wait_for(self.historial.anotar(filas, ts, cat), espera)
        except asyncio.TimeoutError:
            log.warning("Historial: timeout; el borrador sale sin marcar atípicos")
        if met is not None:
            met.update(t_historial_ms=int((time.monotonic() - t) * 1000),
                       historial_consultas=self.historial.consultas, historial_errores=self.historial.errores,
                       atipicos=sum(f.atipico is not None for f in filas),
                       alarmas=sum(f.alarma is not None for f in filas))
        return filas

    def _presupuesto(self, met: dict) -> Presupuesto:
        return Presupuesto(self.cfg.llm_max_llamadas, self.cfg.llm_max_tokens, met.get("llm_llamadas", 0),
                           met.get("llm_tokens", 0))

    @staticmethod
    def _guardar_presupuesto(met: dict, p: Presupuesto) -> None:
        met.update(llm_llamadas=p.llamadas, llm_tokens=p.tokens)

    # ------------------------------------------------------------------ preguntar o mostrar el borrador

    async def _siguiente_paso(self, nota_id: str, ext: Extraccion, ts: datetime) -> None:
        parte = await self.repo.parte(nota_id)
        pendientes = ext.pendientes()
        if pendientes and parte["n_preguntas"] < self.cfg.max_preguntas:
            await self._preguntar(parte, ext, pendientes[0], ts)
            return
        extractor = ExtractorReglas(await self._cat())
        for a in pendientes:                  # sin más preguntas: lo plausible, a confirmar en el borrador
            aplicar_eleccion(ext, a, a.sugerido, "supuesto" if a.tipo == "equipo" else "plausibilidad", extractor)
        await self.repo.actualizar_parte(nota_id, extraccion=ext.model_dump())
        await self._borrador(parte, ext.filas, ts, ext=ext)

    async def _preguntar(self, parte: dict, ext: Extraccion, amb: Ambiguedad, ts: datetime) -> None:
        cat = await self._cat()
        n = parte["n_preguntas"] + 1
        texto, opciones = texto_pregunta(amb, ext, cat)
        m = {"mensaje_id": ids.tablet_pregunta(parte["nota_id"], n), "nota_id": parte["nota_id"], "tipo": "pregunta",
             "n": n, "ts": ts, "texto": texto, "filas": [], "opciones": opciones,
             "ambiguedad": {"indice": ext.ambiguedades.index(amb), **amb.model_dump()}, "espera_respuesta": True}
        await self.repo.guardar_mensaje(m)
        met = {**(parte.get("metricas") or {}), "preguntas": n}
        self._primer_mensaje(parte["nota_id"], met)
        await self.repo.actualizar_parte(parte["nota_id"], estado="preguntando", mensaje_pendiente=m["mensaje_id"],
                                         n_preguntas=n, extraccion=ext.model_dump(), metricas=met)
        await self._publicar(m)
        log.info("Parte %s: pregunta %d (%s «%s»)", parte["nota_id"], n, amb.tipo, amb.dicho)

    async def _borrador(self, parte: dict, filas: list[Fila], ts: datetime, encabezado: str = "",
                        ext: Extraccion | None = None) -> None:
        cat = await self._cat()
        nota_id = parte["nota_id"]
        n = parte["n_borradores"] + 1
        if n > self.cfg.max_borradores:
            await self._sin_confirmar(parte, "se agotaron los borradores sin confirmación", ts)
            return
        filas = unificar(filas)
        if not filas:
            sin_novedad = ext is None or ext.sin_novedad
            filas = [Fila(tag="PLANTA", variable="novedad",
                          observacion="sin novedad" if sin_novedad else "sin lecturas reconocidas en la nota")]
        m = {"mensaje_id": ids.tablet_borrador(nota_id, n), "nota_id": nota_id, "tipo": "borrador", "n": n, "ts": ts,
             "texto": texto_borrador(filas, cat, encabezado),
             "filas": [fila_visible(f, cat).model_dump() for f in filas], "opciones": [], "espera_respuesta": True}
        await self.repo.guardar_mensaje(m)
        met = {**(parte.get("metricas") or {}), "borradores": n}
        self._primer_mensaje(nota_id, met)
        await self.repo.actualizar_parte(nota_id, estado="borrador", mensaje_pendiente=m["mensaje_id"],
                                         n_borradores=n, filas=[f.model_dump() for f in filas], metricas=met)
        await self._publicar(m)
        log.info("Parte %s: borrador %d con %d filas", nota_id, n, len(filas))

    def _primer_mensaje(self, nota_id: str, met: dict) -> None:
        if "t_primer_mensaje_ms" not in met and nota_id in self._t0:
            met["t_primer_mensaje_ms"] = int((time.monotonic() - self._t0[nota_id]) * 1000)

    async def _publicar(self, m: dict) -> None:
        titulo = {"pregunta": "Pregunta sobre tu nota", "borrador": f"Parte de recorrida · borrador {m['n']}",
                  "aviso": "Parte de recorrida"}[m["tipo"]]
        if m["tipo"] == "aviso" and m.get("filas"):
            titulo = "Parte confirmado"
        mensaje = MensajeTablet(
            id=m["mensaje_id"], ts=m["ts"], nota_ids=[m["nota_id"]], texto=m["texto"],
            pantalla=Pantalla(titulo=titulo, filas=[FilaParte.model_validate(f) for f in m.get("filas") or []],
                              opciones=list(m.get("opciones") or [])),
            espera_respuesta=bool(m.get("espera_respuesta", True)))
        await self.bus.publicar(Topicos.TABLET, mensaje, clave=ids.clave_publicacion(Topicos.TABLET, mensaje.id))

    # ------------------------------------------------------------------ respuestas del operador

    async def procesar_respuesta(self, r: RespuestaOperador) -> None:
        msg = await self.repo.mensaje(r.mensaje_id)
        if msg is None:
            log.debug("Respuesta %s a %s: no es de un parte", r.id, r.mensaje_id)
            return
        if msg["resultado"] is not None:
            log.info("Respuesta %s repetida o tardía para %s: se ignora", r.id, r.mensaje_id)
            return
        parte = await self.repo.parte(msg["nota_id"])
        texto = (r.texto or "").strip() or await self._transcribir(r.audio_url)
        if parte is None or parte["estado"] not in ABIERTOS or parte["mensaje_pendiente"] != msg["mensaje_id"]:
            await self.repo.responder_mensaje(msg["mensaje_id"], "respondio", {"ignorada": "ya no estaba pendiente"},
                                              r.id, r.ts, texto)
            return
        if msg["tipo"] == "pregunta":
            await self._respuesta_pregunta(parte, msg, texto, r)
        else:
            await self._respuesta_borrador(parte, msg, texto, r)

    async def _transcribir(self, audio_url: str | None) -> str:
        if not audio_url or self.stt is None:
            return ""
        try:
            return (await self.stt.transcribir(await self.api.descargar(audio_url))).texto
        except Exception:  # noqa: BLE001
            log.exception("No se pudo transcribir la respuesta %s", audio_url)
            return ""

    async def _respuesta_pregunta(self, parte: dict, msg: dict, texto: str, r: RespuestaOperador) -> None:
        cat = await self._cat()
        ext = Extraccion.model_validate(parte["extraccion"])
        amb = ext.ambiguedades[msg["ambiguedad"]["indice"]]
        it = InterpreteRespuestas(cat).eleccion(texto, amb)
        extractor = ExtractorReglas(cat)
        if it.tipo == "responde":
            aplicar_eleccion(ext, amb, it.eleccion, "operador", extractor)
        else:
            aplicar_eleccion(ext, amb, amb.sugerido, "supuesto" if amb.tipo == "equipo" else "plausibilidad",
                             extractor)
        await self.repo.responder_mensaje(msg["mensaje_id"], "respondio" if it.tipo == "responde" else "no_entendido",
                                          it.resumen(), r.id, r.ts, texto)
        # Con el equipo o la unidad resueltos, la unidad por defecto o la plausibilidad pueden cambiar.
        revisar_valores(ext, cat)
        ext.filas = await self._anotar(ext.filas, parte["ts"], cat)
        await self.repo.actualizar_parte(parte["nota_id"], extraccion=ext.model_dump(), mensaje_pendiente=None)
        await self._siguiente_paso(parte["nota_id"], ext, r.ts)

    async def _respuesta_borrador(self, parte: dict, msg: dict, texto: str, r: RespuestaOperador) -> None:
        cat = await self._cat()
        filas = [Fila.model_validate(f) for f in parte["filas"]]
        interprete = InterpreteRespuestas(cat)
        it = interprete.sobre_borrador(texto, filas)
        met = dict(parte.get("metricas") or {})
        # Los partes van de a uno: una llamada inútil al LLM demora las notas que siguen.
        if it.tipo == "no_entendido" and self.llm is not None and not interprete.es_repregunta(texto):
            presupuesto = self._presupuesto(met)
            try:
                por_llm = await asyncio.wait_for(
                    interpretar_respuesta(self.llm, texto, filas, interprete, presupuesto, parte["nota_id"]),
                    self.cfg.timeout_s)
            except asyncio.TimeoutError:
                por_llm = None
            self._guardar_presupuesto(met, presupuesto)
            if por_llm is not None and por_llm.tipo != "no_entendido":
                it = por_llm
        resultado = {"confirma": "confirmo", "corrige": "corrigio"}.get(it.tipo, "no_entendido")
        if not await self.repo.responder_mensaje(msg["mensaje_id"], resultado, it.resumen(), r.id, r.ts, texto):
            return
        parte = {**parte, "metricas": met}

        if it.tipo == "confirma":
            await self._confirmar(parte, filas, msg, r)
        elif it.tipo == "corrige":
            met["correcciones"] = met.get("correcciones", 0) + len(it.cambios)
            nuevas = await self._anotar(unificar(it.filas or filas), parte["ts"], cat)
            await self._borrador(parte, nuevas, r.ts, encabezado=encabezado_correccion(it, cat))
        else:
            n = parte["n_no_entendidos"] + 1
            await self.repo.actualizar_parte(parte["nota_id"], n_no_entendidos=n, metricas=met)
            parte["n_no_entendidos"] = n
            if n > self.cfg.max_no_entendidos:
                await self._sin_confirmar(parte, "no se entendió la respuesta del operador", r.ts)
            else:
                await self._borrador(parte, filas, r.ts, encabezado="No te entendí.")

    async def procesar_vencido(self, mensaje_id: str) -> None:
        msg = await self.repo.mensaje(mensaje_id)
        if msg is None or msg["resultado"] is not None:
            return
        parte = await self.repo.parte(msg["nota_id"])
        if parte is None or parte["estado"] not in ABIERTOS or parte["mensaje_pendiente"] != mensaje_id:
            return
        if not await self.repo.responder_mensaje(mensaje_id, "vencido", {"motivo": "sin respuesta"}):
            return
        ahora = self.reloj() or msg["ts"]
        if msg["tipo"] == "pregunta":
            cat = await self._cat()
            ext = Extraccion.model_validate(parte["extraccion"])
            amb = ext.ambiguedades[msg["ambiguedad"]["indice"]]
            aplicar_eleccion(ext, amb, amb.sugerido, "supuesto" if amb.tipo == "equipo" else "plausibilidad",
                             ExtractorReglas(cat))
            await self.repo.actualizar_parte(parte["nota_id"], extraccion=ext.model_dump(), mensaje_pendiente=None)
            await self._siguiente_paso(parte["nota_id"], ext, ahora)
        else:
            await self._sin_confirmar(parte, "el operador no respondió el borrador", ahora)

    # ------------------------------------------------------------------ cierre

    async def _confirmar(self, parte: dict, filas: list[Fila], msg: dict, r: RespuestaOperador) -> None:
        cat = await self._cat()
        nota_id = parte["nota_id"]
        ext = Extraccion.model_validate(parte["extraccion"]) if parte.get("extraccion") else Extraccion()
        met = {**(parte.get("metricas") or {}), "resultado": "confirmado",
               "t_confirmacion_planta_s": round((r.ts - parte["ts"]).total_seconds(), 1)}
        if nota_id in self._t0:
            met["t_confirmacion_real_ms"] = int((time.monotonic() - self._t0.pop(nota_id)) * 1000)
        if not await self.repo.confirmar(parte, filas, msg["mensaje_id"], r.ts, ext.fotos_sin_fila, met):
            return
        aviso = {"mensaje_id": ids.tablet_parte_cierre(nota_id, True), "nota_id": nota_id, "tipo": "aviso", "n": 1,
                 "ts": r.ts, "texto": "Listo, guardé el parte. Gracias.",
                 "filas": [fila_visible(f, cat).model_dump() for f in filas], "opciones": [],
                 "espera_respuesta": False}
        await self.repo.guardar_mensaje(aviso)
        await self._publicar(aviso)
        log.info("Parte %s confirmado con %d filas (%s)", nota_id, len(filas), msg["mensaje_id"])
        await self._cerrado(nota_id, parte["ts"], filas, True, ext.fotos_sin_fila)

    async def _cerrado(self, nota_id: str, ts: datetime, filas: list[Fila], confirmado: bool,
                       fotos_sin_fila: list[str]) -> None:
        if self.al_cerrar is None:
            return
        try:
            await self.al_cerrar(nota_id, ts, filas, confirmado, fotos_sin_fila)
        except Exception:  # noqa: BLE001 - lo que siga (eventos, órdenes) no deshace el parte
            log.exception("Error después de cerrar el parte %s", nota_id)

    async def _sin_confirmar(self, parte: dict, motivo: str, ts: datetime) -> None:
        nota_id = parte["nota_id"]
        met = {**(parte.get("metricas") or {}), "resultado": "sin_confirmar"}
        await self.repo.actualizar_parte(nota_id, estado="sin_confirmar", motivo=motivo, mensaje_pendiente=None,
                                         metricas=met)
        self._t0.pop(nota_id, None)
        aviso = {"mensaje_id": ids.tablet_parte_cierre(nota_id, False), "nota_id": nota_id, "tipo": "aviso", "n": 1,
                 "ts": ts, "texto": f"No pude cerrar el parte de esta nota ({motivo}). Queda para revisar con el "
                                    "supervisor.", "filas": [], "opciones": [], "espera_respuesta": False}
        await self.repo.guardar_mensaje(aviso)
        await self._publicar(aviso)
        log.warning("Parte %s sin confirmar: %s", nota_id, motivo)
        # Lo que el operador dijo igual se evalúa (una pérdida informada no se pierde porque no confirmó): con el
        # último borrador, o con lo extraído si no llegó a haber borrador. El evento dice que no está confirmado.
        filas = [Fila.model_validate(f) for f in parte.get("filas") or []]
        ext = Extraccion.model_validate(parte["extraccion"]) if parte.get("extraccion") else Extraccion()
        await self._cerrado(nota_id, parte["ts"], unificar(filas or ext.filas), False, ext.fotos_sin_fila)


# ---------------------------------------------------------------------------------------------- reglas puras

def aplicar_eleccion(ext: Extraccion, amb: Ambiguedad, valor, resolucion: str, extractor: ExtractorReglas) -> None:
    """Aplica la resolución de una ambigüedad sobre sus filas."""
    for i in amb.filas:
        f = ext.filas[i]
        if amb.tipo == "equipo" and valor:
            cambios = {"tag": str(valor), "supuesto": resolucion != "operador"}
            if not f.unidad_dicha and f.valor is not None:
                cambios["unidad"] = extractor.unidad_instrumento(str(valor), f.variable)
            ext.filas[i] = f.model_copy(update=cambios)
        elif amb.tipo == "valor" and valor is not None:
            ext.filas[i] = f.model_copy(update={"valor": float(valor)})
        elif amb.tipo == "unidad" and valor:
            ext.filas[i] = f.model_copy(update={"unidad": str(valor), "unidad_dicha": resolucion == "operador"})
    amb.resuelta, amb.resolucion = True, resolucion  # type: ignore[assignment]


def _unidad(u: str | None) -> str:
    return UNIDAD_VISIBLE.get(u or "", u or "")


def _lectura(f: Fila) -> str:
    var = VARIABLES[f.variable]
    if f.valor is None:
        return f.observacion or var.legible
    texto = f"{decir(f.valor)} {_unidad(f.unidad)} de {var.legible}".replace("  ", " ")
    return f"{texto} ({f.observacion})" if f.observacion else texto


def fila_visible(f: Fila, cat: CatalogoEquipos) -> FilaParte:
    """La fila como se ve en la tablet: la observación suma las marcas del sistema (alarma, atípico, foto)."""
    notas = [f.observacion] if f.observacion else []
    if f.alarma:
        notas.append(f"en alarma {f.alarma}")
    if f.atipico:
        notas.append(f"atípico vs. 45 días (mediana {decir(round(desde_base(f.atipico.mediana, f.unidad), 2))} "
                     f"{_unidad(f.unidad)})")
    if f.fotos:
        notas.append("con foto" if len(f.fotos) == 1 else f"con {len(f.fotos)} fotos")
    if f.supuesto:
        notas.append("equipo a confirmar")
    return f.a_contrato(" · ".join(notas) or None)


def texto_borrador(filas: list[Fila], cat: CatalogoEquipos, encabezado: str = "") -> str:
    partes = [f"{cat.nombre(f.tag)}, {_lectura(f)}" for f in filas]
    avisos = []
    for f in filas:
        if f.atipico and f.valor is not None:
            p01, p99 = (round(desde_base(x, f.unidad), 2) for x in (f.atipico.p01, f.atipico.p99))
            avisos.append(f"Ojo: {cat.nombre(f.tag)} en {decir(f.valor)} {_unidad(f.unidad)} está fuera de lo habitual "
                          f"de los últimos 45 días (entre {decir(p01)} y {decir(p99)}).")
        if f.supuesto:
            avisos.append(f"Supuse que era {cat.nombre(f.tag)}.")
    avisos = list(dict.fromkeys(avisos))
    cuerpo = "Entendí esto de tu nota: " + "; ".join(partes) + "."
    return " ".join(x for x in (encabezado, cuerpo, *avisos, "¿Está bien o me decís qué cambio?") if x)


def texto_pregunta(amb: Ambiguedad, ext: Extraccion, cat: CatalogoEquipos) -> tuple[str, list[str]]:
    """Texto y opciones de una pregunta. Equipo: con opciones (el operador elige). Valor y unidad: texto libre."""
    filas = [ext.filas[i] for i in amb.filas]
    if amb.tipo == "equipo":
        desc = ", ".join(_lectura(f) for f in filas)
        opciones = [f"{cat.nombre(str(t))[:1].upper()}{cat.nombre(str(t))[1:]} ({t})" for t in amb.candidatos]
        return f"En tu nota dijiste «{amb.dicho}» ({desc}). ¿Cuál era?", opciones
    f = filas[0]
    var = VARIABLES[f.variable]
    hablada = UNIDAD_HABLADA.get(f.unidad or "", f.unidad or "")
    if amb.tipo == "valor" and len(amb.candidatos) >= 2:
        a, b = (decir(float(c)) for c in amb.candidatos[:2])
        return (f"En {cat.nombre(f.tag)} entendí {decir(f.valor)} de {var.legible}. ¿Fue {a} o {b} {hablada}?", [])
    if amb.tipo == "valor":
        return (f"En {cat.nombre(f.tag)} entendí {decir(f.valor)} {hablada} de {var.legible} y no puede ser. "
                "¿Cuánto marcaba?", [])
    unidades = " o en ".join(UNIDAD_HABLADA.get(str(c), str(c)) for c in amb.candidatos)
    return (f"En {cat.nombre(f.tag)} entendí {decir(f.valor)} de {var.legible} sin unidad. ¿Era en {unidades}?", [])


def encabezado_correccion(it: Interpretacion, cat: CatalogoEquipos) -> str:
    hechos = []
    for c in it.cambios:
        nombre = cat.nombre(c.get("tag") or c.get("a") or "")
        if c["op"] in ("valor", "agregar"):
            hechos.append(f"{nombre} en {decir(c['valor'])} {_unidad(c.get('unidad'))}".strip())
        elif c["op"] == "equipo":
            hechos.append(f"lo de {decir(c['valor'])} pasa a {nombre}")
        elif c["op"] == "unidad":
            hechos.append(f"{nombre} en {_unidad(c['unidad'])}")
        elif c["op"] == "quitar":
            hechos.append(f"saqué lo de {nombre}")
    return ("Corregí: " + "; ".join(hechos) + ".") if hechos else "Corregí el parte."
