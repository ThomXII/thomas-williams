"""PostgreSQL: pool, migraciones y repositorios del P0."""

from __future__ import annotations

import asyncio
import json
import logging
from importlib import resources
from typing import Any

from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool

from .sql import asignaciones

log = logging.getLogger(__name__)


class Db:
    def __init__(self, pool: AsyncConnectionPool):
        self.pool = pool

    @classmethod
    async def conectar(cls, url: str, intentos: int = 60) -> "Db":
        pool = AsyncConnectionPool(url, min_size=1, max_size=5, open=False,
                                   kwargs={"autocommit": True, "row_factory": dict_row})
        for i in range(intentos):
            try:
                await pool.open(wait=True, timeout=5)
                break
            except Exception as e:  # noqa: BLE001
                log.info("Esperando a Postgres (%s/%s): %s", i + 1, intentos, e)
                await asyncio.sleep(1)
        else:
            raise RuntimeError("Postgres no respondió")
        return cls(pool)

    async def migrar(self) -> None:
        async with self.pool.connection() as c:
            # El agente y mcp-datos migran al arrancar: un lock de sesión evita que lo hagan a la vez.
            await c.execute("SELECT pg_advisory_lock(727001)")
            try:
                await self._migrar(c)
            finally:
                await c.execute("SELECT pg_advisory_unlock(727001)")

    async def _migrar(self, c) -> None:
        await c.execute("CREATE TABLE IF NOT EXISTS migraciones (nombre text PRIMARY KEY, aplicada_en timestamptz DEFAULT now())")
        aplicadas = {r["nombre"] for r in await (await c.execute("SELECT nombre FROM migraciones")).fetchall()}
        carpeta = resources.files("sistema.persistencia") / "migraciones"
        for archivo in sorted(carpeta.iterdir(), key=lambda p: p.name):
            if not archivo.name.endswith(".sql") or archivo.name in aplicadas:
                continue
            async with c.transaction():
                await c.execute(archivo.read_text(encoding="utf-8"))
                await c.execute("INSERT INTO migraciones (nombre) VALUES (%s)", (archivo.name,))
            log.info("Migración aplicada: %s", archivo.name)

    async def cerrar(self) -> None:
        await self.pool.close()

    # ------------------------------------------------------------------ notas

    async def guardar_nota(self, nota: Any) -> bool:
        """Inserta la nota si no existía. Devuelve True si es nueva."""
        async with self.pool.connection() as c:
            cur = await c.execute(
                """INSERT INTO notas (id, ts, recorrida_id, operador, audio_url, fotos, vivo)
                   VALUES (%s, %s, %s, %s, %s, %s, %s) ON CONFLICT (id) DO NOTHING""",
                (nota.id, nota.ts, nota.recorrida_id, nota.operador, nota.audio_url, Jsonb(nota.fotos),
                 nota.id.startswith("VIVO-")))
            return cur.rowcount == 1

    async def nota(self, nota_id: str) -> dict | None:
        async with self.pool.connection() as c:
            return await (await c.execute("SELECT * FROM notas WHERE id = %s", (nota_id,))).fetchone()

    async def notas_sin_terminar(self) -> list[dict]:
        async with self.pool.connection() as c:
            return await (await c.execute(
                "SELECT id FROM notas WHERE estado IN ('recibida', 'transcripta') ORDER BY ts")).fetchall()

    async def actualizar_nota(self, nota_id: str, **campos: Any) -> None:
        if not campos:
            return
        columnas = asignaciones(campos, nombrados=False)
        async with self.pool.connection() as c:
            await c.execute(f"UPDATE notas SET {columnas}, actualizada_en = now() WHERE id = %s",
                            (*campos.values(), nota_id))

    # ------------------------------------------------------------------ eventos

    async def guardar_evento(self, evento: Any, contexto: dict | None = None) -> bool:
        async with self.pool.connection() as c:
            cur = await c.execute(
                """INSERT INTO eventos (id, ts, tipo, equipo, origen, parte_id, nota_ids, resumen, contexto)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s) ON CONFLICT (id) DO NOTHING""",
                (evento.id, evento.ts, evento.tipo.value, evento.equipo, evento.origen, evento.parte_id,
                 Jsonb(evento.nota_ids), evento.resumen, Jsonb(contexto or {})))
            return cur.rowcount == 1

    # ------------------------------------------------------------------ publicaciones (RegistroPublicaciones)

    async def registrar(self, clave: str, topico: str, mensaje_id: str | None, payload: str) -> bool:
        async with self.pool.connection() as c:
            cur = await c.execute(
                """INSERT INTO publicaciones (clave, topico, mensaje_id, payload)
                   VALUES (%s, %s, %s, %s) ON CONFLICT (clave) DO NOTHING""",
                (clave, topico, mensaje_id, Jsonb(json.loads(payload))))
            return cur.rowcount == 1

    async def marcar_enviada(self, clave: str) -> None:
        async with self.pool.connection() as c:
            await c.execute("UPDATE publicaciones SET estado = 'enviada', enviada_en = now() WHERE clave = %s",
                            (clave,))

    async def publicaciones_pendientes(self) -> list[dict]:
        async with self.pool.connection() as c:
            return await (await c.execute(
                "SELECT clave, topico, payload FROM publicaciones WHERE estado = 'pendiente' ORDER BY creada_en"
            )).fetchall()

    # ------------------------------------------------------------------ entradas

    async def registrar_entrada(self, rec: Any) -> bool:
        """Registra un mensaje recibido (`integraciones.mqtt.Recepcion`). Devuelve True si es duplicado:
        mismo tópico e id que una entrada válida ya registrada."""
        async with self.pool.connection() as c:
            fila = await (await c.execute(
                """INSERT INTO entradas (topico, tipo, mensaje_id, ts_planta, valido, error, duplicado, payload,
                                         recibido_en)
                   VALUES (%(topico)s, %(tipo)s, %(mensaje_id)s, %(ts)s, %(valido)s, %(error)s,
                           %(mensaje_id)s::text IS NOT NULL AND %(valido)s::boolean AND EXISTS (
                               SELECT 1 FROM entradas
                               WHERE topico = %(topico)s::text AND mensaje_id = %(mensaje_id)s::text AND valido),
                           %(payload)s, %(recibido_en)s)
                   RETURNING duplicado""",
                {"topico": rec.topico, "tipo": rec.tipo, "mensaje_id": rec.mensaje_id, "ts": rec.ts_planta,
                 "valido": rec.valido, "error": rec.error, "payload": Jsonb(rec.payload_json()),
                 "recibido_en": rec.recibido_en})).fetchone()
            return bool(fila["duplicado"])

    async def insertar_lecturas(self, recs: list[Any]) -> None:
        """Inserta un lote de lecturas de sensores válidas. Las repetidas (tag, variable, ts) se ignoran."""
        if not recs:
            return
        filas = [(r.modelo.tag, r.modelo.variable, r.modelo.ts, r.modelo.valor, r.modelo.unidad,
                  r.modelo.calidad.value, r.recibido_en) for r in recs]
        async with self.pool.connection() as c:
            async with c.cursor() as cur:
                await cur.executemany(
                    """INSERT INTO lecturas_sensor (tag, variable, ts, valor, unidad, calidad, recibido_en)
                       VALUES (%s, %s, %s, %s, %s, %s, %s) ON CONFLICT DO NOTHING""", filas)

    # ------------------------------------------------------------------ outbox

    async def pendientes_sincronizar(self) -> int:
        async with self.pool.connection() as c:
            r = await (await c.execute("SELECT count(*) AS n FROM outbox WHERE estado = 'pendiente'")).fetchone()
            return int(r["n"])
