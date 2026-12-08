"""Proceso principal del agente de planta.

Orden de arranque (importa para la corrección: el corrector suelta el reloj de la planta con el primer latido):
1. MQTT: conecta y se suscribe enseguida; lo que llega se encola y no se pierde mientras el resto arranca.
2. Postgres (migraciones) y STT (pesos locales) en paralelo.
3. Retoma lo que quedó a medio hacer (notas, publicaciones, flujos de órdenes, cierres, decisiones) y empieza a
   consumir la cola.
4. Primer latido cuando todo está listo, o al tope configurado; después, cada 30 s reales.

Entrega 2: los escalados y las alertas S1/S3 siguen al workflow de órdenes (`ordenes/flujo.py`), los cierres por voz a
`ordenes/cierres.py`, las fotos al modelo de visión (`ordenes/fotos.py`) y las decisiones de las personas llegan de la
Central de mantenimiento por el enlace (`ordenes/sincronizacion.py`). Todo escribe sobre órdenes por un único camino:
`ordenes/servicio.py`.

Entrega final: al arrancar se carga y valida el manifiesto (`versionado.py`: modelos y versión de cada prompt), los
logs salen en JSON con correlation ID, y la tarea `observabilidad` baja trazas, auditoría y métricas a PostgreSQL.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import signal
import time
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone

from planta_contrato import EstadoEnergia, EstadoSistema, NotaCierre, NotaRecorrida, RespuestaOperador, Topicos

from .config import Config, config
from .contexto.anomalias import ConstructorContexto
from .dominio.materiales import CatalogoMateriales
from .herramientas import Ejecutor, Fuentes, registro
from .dominio.equipos import CatalogoEquipos
from .integraciones.api_planta import ApiPlanta
from .integraciones.enlace import MonitorEnlace
from .integraciones.mqtt import BusPlanta
from .llm.cliente import ClienteLLM
from .ordenes.analisis import Analizador, Revisor
from .ordenes.cierres import ProcesadorCierres
from .ordenes.flujo import FlujoOrdenes
from .ordenes.fotos import AnalizadorFotos, ClienteVision
from .ordenes.repositorio import RepoOrdenes
from .ordenes.servicio import ServicioOrdenes
from .ordenes.sincronizacion import SincronizadorCentral
from .persistencia.catalogo import RepoCatalogo, cargar_materiales
from .persistencia.db import Db
from .persistencia.lectura import LecturasLocales, pool_lectura
from .persistencia.deteccion import RepoDeteccion
from .persistencia.memoria import RepoMemoria
from .persistencia.partes import RepoPartes
from .procesamiento.deteccion import DetectorPlanta
from .procesamiento.entrada import Despachador, IngestaSensores
from .procesamiento.historial import Historial
from .procesamiento.notas import ProcesadorNotas
from .procesamiento.parte import AgenteParte, ConfigParte
from .procesamiento.stt import Transcriptor
from .rag.buscador import Buscador
from .observabilidad import auditoria, logs
from .observabilidad.exportador import ExportadorDb
from .rag.repositorio import RepoRag
from . import versionado

log = logging.getLogger("sistema")


class Agente:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.bus = BusPlanta(cfg.mqtt_host, cfg.mqtt_port, cfg.mqtt_client_id, keepalive_s=cfg.mqtt_keepalive_s,
                             reconexion_max_s=cfg.mqtt_reconexion_max_s)
        self.despachador: Despachador | None = None
        self.ingesta: IngestaSensores | None = None
        self.enlace = MonitorEnlace(cfg.enlace_sonda_url, cfg.enlace_sonda_cada_s, cfg.enlace_sonda_timeout_s)
        self.api = ApiPlanta(cfg.planta_url, cfg.planta_timeout_s)
        self.stt = Transcriptor(cfg.stt_modelo, cfg.stt_dir, cfg.stt_hilos, cfg.stt_beam)
        self.db: Db | None = None
        self.procesador: ProcesadorNotas | None = None
        self.parte: AgenteParte | None = None
        self.detector: DetectorPlanta | None = None
        # LLM local: respaldo de las reglas del parte. Sin LLM_URL el parte va solo por reglas.
        self.llm = (ClienteLLM(cfg.llm_url, cfg.llm_modelo, cfg.llm_timeout_s, cfg.llm_max_tokens_respuesta)
                    if cfg.llm_url else None)
        self.listo = asyncio.Event()
        self._pendientes = 0
        self._materiales: CatalogoMateriales | None = None
        self._materiales_ts = 0.0
        self.lectura = None
        self.manifiesto_id: str | None = None

    # ------------------------------------------------------------------ latido

    def _ahora_planta(self) -> datetime:
        """Último ts de la planta visto; si todavía no llegó nada, el reloj de la máquina (UTC)."""
        return self.bus.ultimo_ts_planta or datetime.now(timezone.utc)

    async def estado(self) -> EstadoSistema:
        if self.db is not None:
            try:
                self._pendientes = await asyncio.wait_for(self.db.pendientes_sincronizar(), timeout=5)
            except Exception:  # noqa: BLE001 - el latido sale igual, con el último valor conocido
                log.exception("No se pudo contar pendientes")
        return EstadoSistema(ts=self._ahora_planta(), sistema=self.cfg.sistema_nombre,
                             enlace_ok=self.enlace.ok, pendientes_sincronizar=self._pendientes)

    async def _latido(self) -> None:
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(self.listo.wait(), timeout=self.cfg.latido_primer_tope_s)
        if not self.listo.is_set():
            log.warning("Primer latido por tope: el sistema todavía no terminó de arrancar")
        # Cadencia fija en tiempo real (monotónico): el tiempo de armar el latido no se acumula como deriva.
        proximo = time.monotonic()
        while True:
            try:
                estado = await self.estado()
                if await self.bus.publicar(Topicos.ESTADO, estado, descartable=True):
                    log.info("Latido: enlace_ok=%s pendientes=%s ts_planta=%s", estado.enlace_ok,
                             estado.pendientes_sincronizar, estado.ts.isoformat())
            except Exception:  # noqa: BLE001 - el latido no se corta nunca
                log.exception("No se pudo publicar el latido")
            proximo = max(proximo + self.cfg.latido_s, time.monotonic())   # si se atrasó, no sale en ráfaga
            await asyncio.sleep(proximo - time.monotonic())

    # ------------------------------------------------------------------ datos para las órdenes

    async def catalogo_materiales(self) -> CatalogoMateriales | None:
        """Repuestos, stock de referencia, lista de materiales y tareas: de PostgreSQL (lo cargó mcp-datos); si
        todavía no está, de `materiales.yaml` montado de solo lectura. Se relee cada 5 minutos."""
        if self._materiales is not None and time.monotonic() - self._materiales_ts < 300:
            return self._materiales
        try:
            repo = RepoCatalogo(self.lectura)
            reps, tareas = await repo.repuestos(), await repo.tareas()
            if reps and tareas:
                self._materiales = CatalogoMateriales.desde_filas(reps, tareas)
                self._materiales_ts = time.monotonic()
                return self._materiales
        except Exception as e:  # noqa: BLE001
            log.warning("Catálogo de materiales no disponible en la base: %s", e)
        try:
            from pathlib import Path
            self._materiales = CatalogoMateriales.desde_materiales(
                cargar_materiales(Path(self.cfg.planta_datos_dir) / "materiales.yaml"))
            self._materiales_ts = time.monotonic()
        except Exception as e:  # noqa: BLE001
            log.warning("Sin catálogo de materiales (%s): las órdenes quedan para revisión humana", e)
        return self._materiales

    async def estados_bombas(self) -> dict | None:
        """Marcha, parada, mantenimiento o disparo de cada bomba (control de la planta). None si no responde."""
        try:
            return await asyncio.wait_for(self.api.estado_bombas(), 5)
        except Exception as e:  # noqa: BLE001 — sin el dato, las reglas suponen que no hay reserva
            log.warning("No se pudo leer el estado de las bombas: %s", e)
            return None

    # ------------------------------------------------------------------ arranque

    async def _preparar_db(self) -> None:
        self.db = await Db.conectar(self.cfg.database_url)
        await self.db.migrar()
        self.bus.registro = self.db

    async def _catalogo(self) -> CatalogoEquipos | None:
        for _ in range(10):
            try:
                return CatalogoEquipos.desde_planta(await self.api.planta())
            except Exception as e:  # noqa: BLE001
                log.warning("No se pudo leer /api/planta: %s", e)
                await asyncio.sleep(2)
        return None

    async def _purgar_memoria(self) -> None:
        """Política de retención de la memoria (docs/memoria-y-contexto.md), cada `memoria_purga_cada_s`."""
        assert self.db is not None
        repo = RepoMemoria(self.db.pool)
        while True:
            try:
                borrado = await repo.purgar()
                if any(borrado.values()):
                    log.info("Memoria purgada: %s", borrado)
            except Exception as e:  # noqa: BLE001 — la purga nunca frena al agente
                log.warning("No se pudo purgar la memoria: %s", e)
            await asyncio.sleep(self.cfg.memoria_purga_cada_s)

    async def _reintentar_catalogo(self) -> None:
        """Sin /api/planta al arrancar no hay límites ni nombres: se reintenta hasta tenerlos."""
        while True:
            catalogo = await self._catalogo()
            if catalogo is not None:
                assert self.detector and self.procesador and self.parte
                self.detector.cat = self.procesador.equipos = self.parte._catalogo = catalogo
                log.info("Catálogo de la planta cargado: detección con límites de /api/planta")
                await asyncio.Event().wait()     # listo: la tarea queda quieta (si terminara, se relanzaría)
            await asyncio.sleep(10)

    async def correr(self) -> None:
        tareas = [*self.bus.tareas(),
                  _supervisada("enlace", self.enlace.correr),
                  _supervisada("latido", self._latido)]

        await asyncio.gather(self._preparar_db(), asyncio.to_thread(self.stt.cargar))
        catalogo = await self._catalogo()
        assert self.db is not None
        repo = RepoPartes(self.db.pool)
        # Detección en planta (módulo B): límites de /api/planta, reglas en código, sin LLM ni red.
        self.detector = DetectorPlanta(catalogo, self.bus, self.db, RepoDeteccion(self.db.pool))
        await self.detector.reanudar()
        detector = self.detector
        if self.llm is not None:
            self.llm.registrar = repo.registrar_llamada
        c = self.cfg
        self.parte = AgenteParte(
            repo, self.api, self.bus, catalogo, Historial(self.api, c.historial_dias), self.llm,
            ConfigParte(max_preguntas=c.parte_max_preguntas, max_borradores=c.parte_max_borradores,
                        max_no_entendidos=c.parte_max_no_entendidos, espera_planta_s=c.parte_espera_planta_s,
                        espera_real_min_s=c.parte_espera_real_min_s, timeout_s=c.parte_timeout_s,
                        llm_max_llamadas=c.llm_max_llamadas_por_nota, llm_max_tokens=c.llm_max_tokens_por_nota,
                        historial_dias=c.historial_dias),
            stt=self.stt, reloj=lambda: self.bus.ultimo_ts_planta, al_cerrar=detector.parte_cerrado)
        self.procesador = ProcesadorNotas(self.db, self.api, self.stt, self.bus, catalogo,
                                          self.cfg.seguridad_objetivo_s, al_procesar=self.parte.encolar,
                                          contexto_sensores=detector.contexto_equipo)
        # ---- Entrega 2: análisis, órdenes, fotos, cierres y Central de mantenimiento.
        self.lectura = pool_lectura(c.database_url, c.tools_statement_timeout_ms, max_size=3)
        await self.lectura.open(wait=True, timeout=30)
        api_tools = ApiPlanta(c.planta_url, c.planta_timeout_s, intentos=1)   # los reintentos los hace el Ejecutor
        # Retrieval léxico (BM25 en SQL) en el agente: el modelo de embeddings vive en mcp-datos. Las citas se
        # verifican igual contra el corpus indexado.
        buscador = Buscador(RepoRag(self.lectura), None, catalogo, usar_semantica=False)
        memoria = RepoMemoria(self.db.pool)
        ejecutor = Ejecutor(Fuentes(planta=api_tools, almacen=RepoCatalogo(self.lectura),
                                    lecturas=LecturasLocales(self.lectura), buscador=buscador),
                            registro(), registro=memoria)
        repo_ordenes = RepoOrdenes(self.db.pool)
        servicio = ServicioOrdenes(repo_ordenes, self.bus, self.catalogo_materiales, self.estados_bombas,
                                   reloj=lambda: self.bus.ultimo_ts_planta)
        await servicio.cargar()
        vision = ClienteVision(c.nvidia_url, c.vision_modelo, c.nvidia_api_key) if c.nvidia_api_key else None
        if vision is None:
            log.warning("Sin NVIDIA_API_KEY: las fotos quedan sin analizar (la detección y la alerta no dependen de ellas)")

        async def foto_procesada(url, resultado) -> None:
            if not resultado.dano_estructural:
                return
            for o in await repo_ordenes.listar():
                vistas = (o.analisis.get("sintomas") or {}).get("fotos") or []
                if any(f.get("url") == url for f in vistas):
                    await servicio.anotar(o.id, f"la foto {url}, analizada después de decidir, muestra daño "
                                                f"estructural: {resultado.descripcion}")

        fotos = AnalizadorFotos(repo_ordenes, self.api, vision, enlace_ok=lambda: self.enlace.ok,
                                al_procesar=foto_procesada)
        analizador = Analizador(ejecutor, self.llm if c.analisis_llm else None, repo_ordenes,
                                ConstructorContexto(ejecutor, memoria, presupuesto=6000),
                                otros_equipos=detector.ultimos_valores, timeout_llm_s=c.analisis_llm_timeout_s)
        flujo = FlujoOrdenes(repo_ordenes, servicio, analizador, Revisor(ejecutor), self.catalogo_materiales,
                             enlace_ok=lambda: self.enlace.ok, espera_fotos_s=c.ordenes_espera_fotos_s,
                             deadline_s=c.ordenes_deadline_s, max_intentos=c.ordenes_max_intentos,
                             usar_llm=c.analisis_llm, encolar_fotos=fotos.encolar, memoria=memoria)
        detector.al_escalar = flujo.recibir
        detector.en_trabajo = servicio.en_trabajo
        self.procesador.al_alertar = flujo.recibir
        cierres = ProcesadorCierres(repo_ordenes, servicio, self.api, self.stt, self.catalogo_materiales)
        sincro = (SincronizadorCentral(repo_ordenes, servicio, c.central_url, c.central_token, c.central_cada_s)
                  if c.central_url else None)

        for p in await self.db.publicaciones_pendientes():
            await self.bus.reencolar(p["clave"], p["topico"], _json(p["payload"]))
        await self.procesador.reanudar()
        await self.parte.reanudar()
        await flujo.reanudar()
        await cierres.reanudar()

        # Entrada: registro de todo lo que llega y reparto por tipo. Cierres y energía quedan registrados; sus
        # manejadores llegan en la E2. Los manejadores solo encolan: la recepción no espera al procesamiento.
        procesador, parte = self.procesador, self.parte
        self.despachador = Despachador(self.bus.entrada, self.db)
        self.despachador.manejar(NotaRecorrida, lambda nota, rec: procesador.recibir(nota, rec.recibido_mono))
        self.despachador.manejar(RespuestaOperador, lambda resp, rec: parte.recibir_respuesta(resp))
        self.despachador.manejar(NotaCierre, lambda nc, rec: cierres.recibir(nc))
        self.despachador.manejar(EstadoEnergia, lambda en, rec: _energia(en))
        self.ingesta = IngestaSensores(self.bus.sensores, self.db, self.cfg.sensores_lote_max,
                                       self.cfg.sensores_lote_espera_s, al_recibir=detector.lecturas)
        tareas += [_supervisada("observabilidad", ExportadorDb(self.db.pool, version=self.manifiesto_id).correr),
                   _supervisada("notas", self.procesador.trabajar),
                   _supervisada("parte", self.parte.trabajar),
                   _supervisada("parte-vigilar", self.parte.vigilar),
                   _supervisada("despachar", self.despachador.correr),
                   _supervisada("sensores", self.ingesta.correr),
                   _supervisada("memoria-purga", self._purgar_memoria),
                   _supervisada("ordenes", flujo.trabajar),
                   _supervisada("cierres", cierres.trabajar),
                   _supervisada("fotos", fotos.trabajar)]
        if sincro is not None:
            tareas.append(_supervisada("central", sincro.correr))
        if catalogo is None:
            tareas.append(_supervisada("catalogo", self._reintentar_catalogo))
        self.listo.set()
        log.info("Sistema listo")
        try:
            await asyncio.gather(*tareas)
        finally:
            for t in tareas:
                t.cancel()
            await self.api.cerrar()
            await api_tools.cerrar()
            if sincro is not None:
                await sincro.cerrar()
            if self.lectura is not None:
                await self.lectura.close()
            if self.llm is not None:
                await self.llm.cerrar()
            if self.db:
                await self.db.cerrar()


def _supervisada(nombre: str, fabrica: Callable[[], Awaitable[None]], espera_max_s: float = 30.0) -> asyncio.Task:
    """Corre un bucle de fondo y lo relanza (con espera creciente) si se cae por un error inesperado."""

    async def _correr() -> None:
        espera = 1.0
        while True:
            try:
                await fabrica()
                log.warning("La tarea %s terminó; se relanza", nombre)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                log.exception("La tarea %s se cayó; se relanza en %.0f s", nombre, espera)
            await asyncio.sleep(espera)
            espera = min(espera * 2, espera_max_s)

    return asyncio.create_task(_correr(), name=nombre)


async def _energia(e: EstadoEnergia) -> None:
    log.info("Energía de la planta: %s (ts %s)", "hay" if e.hay_energia else "CORTADA", e.ts.isoformat())


def _json(payload) -> str:
    import json
    return payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)


def preparar_version(cfg: Config) -> versionado.Manifiesto:
    """Carga y valida el manifiesto; si la configuración en uso no coincide, queda dicho (log y auditoría)."""
    m = versionado.cargar()
    versionado.validar(m)
    auditoria.fijar_version(m.id, m.hash)
    distintos = versionado.diferencias_con_config(m, cfg)
    log.info("Manifiesto %s (hash %s)", m.id, m.hash, extra={"datos": {"manifiesto": m.id, "hash": m.hash,
                                                                       "prompts": m.datos.get("prompts")}})
    if distintos:
        log.warning("La configuración no coincide con el manifiesto %s: %s", m.id, distintos)
        auditoria.auditar("version.desvio", actor="sistema", objeto=m.id, resultado="config_distinta",
                          detalle={rol: {"manifiesto": a, "config": b} for rol, (a, b) in distintos.items()})
    return m


async def _main() -> None:
    cfg = config()
    m = versionado.cargar()
    logs.configurar(cfg.log_level, cfg.log_formato, servicio="agente", version=f"{m.id}+{m.hash}")
    agente = Agente(cfg)
    agente.manifiesto_id = preparar_version(cfg).id
    tarea = asyncio.create_task(agente.correr())
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        with contextlib.suppress(NotImplementedError):   # Windows
            loop.add_signal_handler(sig, tarea.cancel)
    with contextlib.suppress(asyncio.CancelledError):
        await tarea


def main() -> None:
    asyncio.run(_main())


if __name__ == "__main__":
    main()
