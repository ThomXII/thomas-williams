"""Baja a PostgreSQL lo que juntaron las trazas y la auditoría en memoria, y guarda una instantánea de las métricas.

Corre como tarea supervisada del agente. Si la base no responde, lo pendiente espera en memoria (la auditoría tiene
lugar para 200.000 registros) y se reintenta en el próximo ciclo: la observabilidad nunca frena a la planta.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time

from psycopg.types.json import Jsonb

from . import auditoria, metricas, trazas

log = logging.getLogger(__name__)


def _tomar(cola, n: int) -> list[dict]:
    lote = []
    while cola and len(lote) < n:
        lote.append(cola.popleft())
    return lote


class ExportadorDb:
    def __init__(self, pool, cada_s: float = 5.0, metricas_cada_s: float = 60.0, version: str | None = None):
        self.pool, self.cada_s, self.metricas_cada_s, self.version = pool, cada_s, metricas_cada_s, version
        self._ultima_instantanea = 0.0

    async def exportar(self) -> tuple[int, int]:
        spans = _tomar(trazas.PENDIENTES, 1000)
        audits = _tomar(auditoria.PENDIENTES, 1000)
        try:
            async with self.pool.connection() as c, c.transaction():
                if spans:
                    async with c.cursor() as cur:
                        await cur.executemany(
                            """INSERT INTO trazas (span_id, traza_id, padre_id, nombre, inicio, duracion_ms, estado,
                                                   error, atributos)
                               VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s) ON CONFLICT (span_id) DO NOTHING""",
                            [(s["span_id"], s["traza_id"], s["padre_id"], s["nombre"], s["inicio"], s["duracion_ms"],
                              s["estado"], s["error"], Jsonb(_jsonable(s["atributos"]))) for s in spans])
                if audits:
                    async with c.cursor() as cur:
                        await cur.executemany(
                            """INSERT INTO auditoria (ts, accion, actor, objeto, resultado, correlacion_id, version,
                                                      manifiesto_hash, detalle)
                               VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)""",
                            [(a["ts"], a["accion"], a["actor"], a["objeto"], a["resultado"], a["correlacion_id"],
                              a["version"], a["manifiesto_hash"], Jsonb(_jsonable(a["detalle"]))) for a in audits])
        except Exception as e:  # noqa: BLE001 — se devuelven a la cola y se reintenta
            trazas.PENDIENTES.extendleft(reversed(spans))
            auditoria.PENDIENTES.extendleft(reversed(audits))
            log.warning("No se pudo exportar la observabilidad (%s): queda en memoria", e)
            return 0, 0
        return len(spans), len(audits)

    async def instantanea(self) -> dict:
        datos = metricas.instantanea()
        log.info("Métricas", extra={"datos": {"metricas": datos}})
        async with self.pool.connection() as c:
            await c.execute("INSERT INTO metricas (ts, version, datos) VALUES (now(), %s, %s) ON CONFLICT DO NOTHING",
                            (self.version, Jsonb(datos)))
        return datos

    async def correr(self) -> None:
        while True:
            await self.exportar()
            if time.monotonic() - self._ultima_instantanea >= self.metricas_cada_s:
                self._ultima_instantanea = time.monotonic()
                try:
                    await self.instantanea()
                except Exception as e:  # noqa: BLE001
                    log.warning("No se pudo guardar la instantánea de métricas: %s", e)
            await asyncio.sleep(self.cada_s)


def _jsonable(x):
    return json.loads(json.dumps(x, ensure_ascii=False, default=str))
