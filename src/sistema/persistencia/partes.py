"""Repositorio del parte por voz en PostgreSQL (tablas de `003_parte.sql`).

Todo cambio de estado queda persistido antes de publicar en la tablet: después de un corte de luz el diálogo
retoma donde estaba (la publicación es idempotente por id).
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime
from typing import Any

from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool

from ..dominio import ids
from ..dominio.parte import Fila
from .sql import asignaciones

_JSON_PARTE = {"extraccion", "filas", "metricas"}
_ABIERTOS = ("pendiente", "preguntando", "borrador")


def _jsonable(v: Any) -> Any:
    return json.loads(json.dumps(v, default=str))


class RepoPartes:
    def __init__(self, pool: AsyncConnectionPool):
        self.pool = pool

    async def _uno(self, sql: str, params: tuple | dict = ()) -> dict | None:
        async with self.pool.connection() as c:
            return await (await c.execute(sql, params)).fetchone()

    async def _todos(self, sql: str, params: tuple | dict = ()) -> list[dict]:
        async with self.pool.connection() as c:
            return await (await c.execute(sql, params)).fetchall()

    # ------------------------------------------------------------------ notas y adjuntos

    async def nota(self, nota_id: str) -> dict | None:
        return await self._uno("SELECT * FROM notas WHERE id = %s", (nota_id,))

    async def notas_sin_parte(self) -> list[str]:
        filas = await self._todos(
            """SELECT n.id FROM notas n LEFT JOIN partes p ON p.nota_id = n.id
               WHERE n.estado = 'procesada' AND p.nota_id IS NULL ORDER BY n.ts""")
        return [f["id"] for f in filas]

    async def guardar_adjunto(self, nota_id: str, url: str, tipo: str, contenido: bytes | None,
                              error: str | None = None, guardar_contenido: bool = True) -> None:
        sha = hashlib.sha256(contenido).hexdigest() if contenido is not None else None
        async with self.pool.connection() as c:
            await c.execute(
                """INSERT INTO adjuntos (nota_id, url, tipo, bytes, sha256, contenido, error)
                   VALUES (%s, %s, %s, %s, %s, %s, %s)
                   ON CONFLICT (nota_id, url) DO UPDATE SET bytes = EXCLUDED.bytes, sha256 = EXCLUDED.sha256,
                       contenido = EXCLUDED.contenido, error = EXCLUDED.error, descargado_en = now()""",
                (nota_id, url, tipo, len(contenido) if contenido is not None else None, sha,
                 contenido if guardar_contenido else None, error))

    # ------------------------------------------------------------------ partes

    async def crear_parte(self, nota: dict) -> bool:
        async with self.pool.connection() as c:
            cur = await c.execute(
                """INSERT INTO partes (nota_id, ts, recorrida_id, operador) VALUES (%s, %s, %s, %s)
                   ON CONFLICT (nota_id) DO NOTHING""",
                (nota["id"], nota["ts"], nota["recorrida_id"], nota["operador"]))
            return cur.rowcount == 1

    async def parte(self, nota_id: str) -> dict | None:
        return await self._uno("SELECT * FROM partes WHERE nota_id = %s", (nota_id,))

    async def actualizar_parte(self, nota_id: str, **campos: Any) -> None:
        if not campos:
            return
        valores = [Jsonb(_jsonable(v)) if k in _JSON_PARTE else v for k, v in campos.items()]
        columnas = asignaciones(campos, nombrados=False)
        async with self.pool.connection() as c:
            await c.execute(f"UPDATE partes SET {columnas}, actualizado_en = now() WHERE nota_id = %s",
                            (*valores, nota_id))

    async def partes_abiertos(self) -> list[dict]:
        return await self._todos("SELECT * FROM partes WHERE estado = ANY(%s) ORDER BY ts", (list(_ABIERTOS),))

    # ------------------------------------------------------------------ mensajes de la tablet

    async def guardar_mensaje(self, m: dict) -> None:
        async with self.pool.connection() as c:
            await c.execute(
                """INSERT INTO parte_mensajes (mensaje_id, nota_id, tipo, n, ts, texto, filas, opciones, ambiguedad,
                                               espera_respuesta)
                   VALUES (%(mensaje_id)s, %(nota_id)s, %(tipo)s, %(n)s, %(ts)s, %(texto)s, %(filas)s, %(opciones)s,
                           %(ambiguedad)s, %(espera_respuesta)s)
                   ON CONFLICT (mensaje_id) DO NOTHING""",
                {**m, "filas": Jsonb(_jsonable(m.get("filas", []))), "opciones": Jsonb(m.get("opciones", [])),
                 "ambiguedad": Jsonb(_jsonable(m["ambiguedad"])) if m.get("ambiguedad") else None,
                 "espera_respuesta": m.get("espera_respuesta", True)})

    async def mensaje(self, mensaje_id: str) -> dict | None:
        return await self._uno("SELECT * FROM parte_mensajes WHERE mensaje_id = %s", (mensaje_id,))

    async def responder_mensaje(self, mensaje_id: str, resultado: str, interpretacion: dict,
                                respuesta_id: str | None = None, respuesta_ts: datetime | None = None,
                                texto: str | None = None) -> bool:
        """Registra la respuesta (o el vencimiento). False si ese mensaje ya tenía resultado: no se procesa dos
        veces la misma respuesta."""
        async with self.pool.connection() as c:
            cur = await c.execute(
                """UPDATE parte_mensajes SET respuesta_id = %s, respuesta_ts = %s, respuesta_texto = %s,
                          resultado = %s, interpretacion = %s, respondido_en = now()
                   WHERE mensaje_id = %s AND resultado IS NULL""",
                (respuesta_id, respuesta_ts, texto, resultado, Jsonb(_jsonable(interpretacion)), mensaje_id))
            return cur.rowcount == 1

    async def mensajes_esperando(self) -> list[dict]:
        return await self._todos(
            """SELECT m.* FROM parte_mensajes m JOIN partes p ON p.nota_id = m.nota_id
               WHERE m.resultado IS NULL AND m.espera_respuesta AND p.mensaje_pendiente = m.mensaje_id
                 AND p.estado = ANY(%s) ORDER BY m.publicado_en""", (list(_ABIERTOS),))

    # ------------------------------------------------------------------ parte confirmado

    async def confirmar(self, parte: dict, filas: list[Fila], mensaje_id: str, confirmado_ts: datetime,
                        fotos_sin_fila: list[str], metricas: dict) -> bool:
        """En una transacción: el parte confirmado, sus filas y el estado. Idempotente por nota."""
        parte_id = ids.parte(parte["nota_id"])
        async with self.pool.connection() as c:
            async with c.transaction():
                cur = await c.execute(
                    """INSERT INTO partes_confirmados (id, nota_id, ts, recorrida_id, operador, mensaje_id,
                                                       confirmado_ts, fotos_sin_fila)
                       VALUES (%s, %s, %s, %s, %s, %s, %s, %s) ON CONFLICT (id) DO NOTHING""",
                    (parte_id, parte["nota_id"], parte["ts"], parte["recorrida_id"], parte["operador"], mensaje_id,
                     confirmado_ts, Jsonb(fotos_sin_fila)))
                if cur.rowcount != 1:
                    return False
                async with c.cursor() as cur2:
                    await cur2.executemany(
                        """INSERT INTO parte_filas (parte_id, n, tag, variable, valor, unidad, valor_base, observacion,
                                                    fotos, alarma, atipico, origen)
                           VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)""",
                        [(parte_id, n, f.tag, f.variable, f.valor, f.unidad, f.valor_base, f.observacion,
                          Jsonb(f.fotos), f.alarma, f.atipico is not None, f.origen)
                         for n, f in enumerate(filas, 1)])
                await c.execute(
                    """UPDATE partes SET estado = 'confirmado', mensaje_pendiente = NULL, filas = %s, metricas = %s,
                              actualizado_en = now() WHERE nota_id = %s""",
                    (Jsonb(_jsonable([f.model_dump() for f in filas])), Jsonb(_jsonable(metricas)),
                     parte["nota_id"]))
                return True

    async def parte_confirmado(self, nota_id: str) -> dict | None:
        p = await self._uno("SELECT * FROM partes_confirmados WHERE nota_id = %s", (nota_id,))
        if p is None:
            return None
        p["filas"] = await self._todos("SELECT * FROM parte_filas WHERE parte_id = %s ORDER BY n", (p["id"],))
        return p

    # ------------------------------------------------------------------ LLM

    async def registrar_llamada(self, nota_id: str | None, llamada: Any) -> None:
        async with self.pool.connection() as c:
            await c.execute(
                """INSERT INTO llm_llamadas (nota_id, proposito, modelo, intento, ok, tokens_entrada, tokens_salida,
                                             ms, error, prompt)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)""",
                (nota_id, llamada.proposito, llamada.modelo, llamada.intento, llamada.ok, llamada.tokens_entrada,
                 llamada.tokens_salida, llamada.ms, llamada.error, getattr(llamada, "prompt", None)))
