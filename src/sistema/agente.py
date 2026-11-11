"""Proceso principal del agente de planta.

Orden de arranque (importa para la corrección: el corrector suelta el reloj de la planta con el primer latido):
1. MQTT: conecta y se suscribe enseguida; lo que llega se encola y no se pierde mientras el resto arranca.
2. Postgres (migraciones) y STT (pesos locales) en paralelo.
3. Retoma lo que quedó a medio hacer (notas y publicaciones) y empieza a consumir la cola.
4. Primer latido cuando todo está listo, o al tope configurado; después, cada 30 s reales.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import signal
import sys
import time
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone

from planta_contrato import EstadoSistema, NotaRecorrida, Topicos

from .config import Config, config
from .dominio.equipos import CatalogoEquipos
from .integraciones.api_planta import ApiPlanta
from .integraciones.enlace import MonitorEnlace
from .integraciones.mqtt import BusPlanta
from .persistencia.db import Db
from .procesamiento.entrada import Despachador, IngestaSensores
from .procesamiento.notas import ProcesadorNotas
from .procesamiento.stt import Transcriptor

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
        self.listo = asyncio.Event()
        self._pendientes = 0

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

    async def correr(self) -> None:
        tareas = [*self.bus.tareas(),
                  _supervisada("enlace", self.enlace.correr),
                  _supervisada("latido", self._latido)]

        await asyncio.gather(self._preparar_db(), asyncio.to_thread(self.stt.cargar))
        catalogo = await self._catalogo()
        assert self.db is not None
        self.procesador = ProcesadorNotas(self.db, self.api, self.stt, self.bus, catalogo,
                                          self.cfg.seguridad_objetivo_s)
        for p in await self.db.publicaciones_pendientes():
            await self.bus.reencolar(p["clave"], p["topico"], _json(p["payload"]))
        await self.procesador.reanudar()

        # Entrada: registro de todo lo que llega y reparto por tipo. Respuestas, cierres y energía quedan
        # registrados; sus manejadores llegan con el agente de voz (P1) y la E2.
        procesador = self.procesador
        self.despachador = Despachador(self.bus.entrada, self.db)
        self.despachador.manejar(NotaRecorrida, lambda nota, rec: procesador.recibir(nota, rec.recibido_mono))
        self.ingesta = IngestaSensores(self.bus.sensores, self.db, self.cfg.sensores_lote_max,
                                       self.cfg.sensores_lote_espera_s)
        tareas += [_supervisada("notas", self.procesador.trabajar),
                   _supervisada("despachar", self.despachador.correr),
                   _supervisada("sensores", self.ingesta.correr)]
        self.listo.set()
        log.info("Sistema listo")
        try:
            await asyncio.gather(*tareas)
        finally:
            for t in tareas:
                t.cancel()
            await self.api.cerrar()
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


def _json(payload) -> str:
    import json
    return payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)


async def _main() -> None:
    cfg = config()
    logging.basicConfig(level=cfg.log_level, stream=sys.stdout,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)   # la sonda del enlace y la API ensucian el log
    agente = Agente(cfg)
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
