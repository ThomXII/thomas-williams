"""Memoria en PostgreSQL: conversaciones, mensajes, borradores versionados e intentos, y su retención.

- Todo se escribe antes de usarse (un corte de luz no pierde el hilo) y es idempotente donde puede repetirse.
- Los mensajes de personas o traídos de la planta se guardan con `confiable=false`: el context builder los entrega al
  modelo como datos delimitados, nunca como instrucciones.
- `purgar` aplica `politica_retencion` (docs/memoria-y-contexto.md) en una transacción y devuelve qué borró.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool

Canal = Literal["tablet", "mcp", "agente", "supervisor"]
Tema = Literal["parte", "anomalia", "orden", "consulta"]
Rol = Literal["operador", "supervisor", "sistema", "asistente", "herramienta"]
TipoBorrador = Literal["analisis", "parte", "orden", "respuesta"]
ROLES_CONFIABLES = {"sistema", "herramienta"}


class RepoMemoria:
    def __init__(self, pool: AsyncConnectionPool):
        self.pool = pool

    # ------------------------------------------------------------------ conversaciones

    async def abrir(self, conversacion_id: str, *, canal: Canal, tema: Tema, equipo: str | None = None,
                    referencia: str | None = None, ts_planta: datetime | None = None) -> bool:
        """Abre la conversación si no existía. Devuelve True si es nueva (idempotente por id)."""
        async with self.pool.connection() as c:
            cur = await c.execute(
                """INSERT INTO conversaciones (id, canal, tema, equipo, referencia, ts_planta)
                   VALUES (%s, %s, %s, %s, %s, %s) ON CONFLICT (id) DO NOTHING""",
                (conversacion_id, canal, tema, equipo, referencia, ts_planta))
            return cur.rowcount == 1

    async def cerrar(self, conversacion_id: str, resumen: str | None = None, evidencia: bool = False) -> None:
        async with self.pool.connection() as c:
            await c.execute(
                """UPDATE conversaciones SET estado = 'cerrada', cerrada_en = now(), actualizada_en = now(),
                       resumen = coalesce(%s, resumen),
                       retencion = CASE WHEN %s THEN 'evidencia' ELSE retencion END
                   WHERE id = %s""", (resumen, evidencia, conversacion_id))

    async def marcar_evidencia(self, conversacion_id: str) -> None:
        async with self.pool.connection() as c:
            await c.execute("UPDATE conversaciones SET retencion = 'evidencia' WHERE id = %s", (conversacion_id,))

    async def conversacion(self, conversacion_id: str) -> dict | None:
        async with self.pool.connection() as c:
            return await (await c.execute("SELECT * FROM conversaciones WHERE id = %s",
                                          (conversacion_id,))).fetchone()

    async def recientes(self, equipo: str, tema: Tema | None = None, limite: int = 5) -> list[dict]:
        """Últimas conversaciones cerradas de un equipo (memoria entre análisis), con su resumen."""
        async with self.pool.connection() as c:
            return await (await c.execute(
                """SELECT id, tema, referencia, estado, ts_planta, cerrada_en, resumen FROM conversaciones
                   WHERE equipo = %s AND (%s::text IS NULL OR tema = %s) AND estado <> 'abierta'
                   ORDER BY coalesce(ts_planta, abierta_en) DESC LIMIT %s""",
                (equipo, tema, tema, limite))).fetchall()

    # ------------------------------------------------------------------ mensajes

    async def agregar_mensaje(self, conversacion_id: str, rol: Rol, contenido: str, *, datos: Any = None,
                              ts_planta: datetime | None = None) -> int:
        """Agrega un mensaje con el número siguiente. Devuelve su número."""
        async with self.pool.connection() as c, c.transaction():
            await c.execute("SELECT 1 FROM conversaciones WHERE id = %s FOR UPDATE", (conversacion_id,))
            fila = await (await c.execute(
                """INSERT INTO conversacion_mensajes (conversacion_id, n, rol, contenido, datos, confiable, ts_planta)
                   SELECT %s, coalesce(max(n), 0) + 1, %s, %s, %s, %s, %s
                   FROM conversacion_mensajes WHERE conversacion_id = %s
                   RETURNING n""",
                (conversacion_id, rol, contenido, Jsonb(datos) if datos is not None else None,
                 rol in ROLES_CONFIABLES, ts_planta, conversacion_id))).fetchone()
            await c.execute("UPDATE conversaciones SET actualizada_en = now() WHERE id = %s", (conversacion_id,))
            return int(fila["n"])

    async def mensajes(self, conversacion_id: str, ultimos: int = 20) -> list[dict]:
        async with self.pool.connection() as c:
            filas = await (await c.execute(
                """SELECT n, rol, contenido, datos, confiable, ts_planta FROM conversacion_mensajes
                   WHERE conversacion_id = %s ORDER BY n DESC LIMIT %s""", (conversacion_id, ultimos))).fetchall()
        return list(reversed(filas))

    # ------------------------------------------------------------------ borradores

    async def guardar_borrador(self, conversacion_id: str, tipo: TipoBorrador, contenido: dict,
                               motivo: str | None = None) -> int:
        """Nueva versión vigente; la anterior queda `reemplazado`. Devuelve el número de versión."""
        async with self.pool.connection() as c, c.transaction():
            await c.execute("SELECT 1 FROM conversaciones WHERE id = %s FOR UPDATE", (conversacion_id,))
            await c.execute(
                """UPDATE borradores SET estado = 'reemplazado', cambiado_en = now()
                   WHERE conversacion_id = %s AND tipo = %s AND estado = 'vigente'""", (conversacion_id, tipo))
            fila = await (await c.execute(
                """INSERT INTO borradores (conversacion_id, tipo, version, contenido, motivo)
                   SELECT %s, %s, coalesce(max(version), 0) + 1, %s, %s
                   FROM borradores WHERE conversacion_id = %s AND tipo = %s
                   RETURNING version""",
                (conversacion_id, tipo, Jsonb(contenido), motivo, conversacion_id, tipo))).fetchone()
            await c.execute("UPDATE conversaciones SET actualizada_en = now() WHERE id = %s", (conversacion_id,))
            return int(fila["version"])

    async def borrador_vigente(self, conversacion_id: str, tipo: TipoBorrador) -> dict | None:
        async with self.pool.connection() as c:
            return await (await c.execute(
                """SELECT version, contenido, estado, motivo, creado_en FROM borradores
                   WHERE conversacion_id = %s AND tipo = %s AND estado IN ('vigente', 'confirmado')
                   ORDER BY version DESC LIMIT 1""", (conversacion_id, tipo))).fetchone()

    async def cerrar_borrador(self, conversacion_id: str, tipo: TipoBorrador,
                              estado: Literal["confirmado", "descartado"], motivo: str | None = None) -> bool:
        async with self.pool.connection() as c:
            cur = await c.execute(
                """UPDATE borradores SET estado = %s, motivo = coalesce(%s, motivo), cambiado_en = now()
                   WHERE conversacion_id = %s AND tipo = %s AND estado = 'vigente'""",
                (estado, motivo, conversacion_id, tipo))
            return cur.rowcount == 1

    # ------------------------------------------------------------------ intentos (RegistroIntentos)

    async def registrar_intento(self, *, tipo: str, nombre: str, entrada: dict, ok: bool, salida: dict | None,
                                error: str | None, intentos: int, duracion_ms: int, origen: str,
                                conversacion_id: str | None, tokens_entrada: int | None = None,
                                tokens_salida: int | None = None) -> None:
        async with self.pool.connection() as c:
            await c.execute(
                """INSERT INTO intentos (conversacion_id, tipo, nombre, origen, entrada, salida, ok, error, intentos,
                                         duracion_ms, tokens_entrada, tokens_salida)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)""",
                (conversacion_id, tipo, nombre, origen, Jsonb(entrada), Jsonb(salida) if salida is not None else None,
                 ok, error, intentos, duracion_ms, tokens_entrada, tokens_salida))

    async def intentos(self, conversacion_id: str | None = None, limite: int = 50) -> list[dict]:
        async with self.pool.connection() as c:
            return await (await c.execute(
                """SELECT * FROM intentos WHERE (%s::text IS NULL OR conversacion_id = %s)
                   ORDER BY id DESC LIMIT %s""", (conversacion_id, conversacion_id, limite))).fetchall()

    # ------------------------------------------------------------------ retención

    async def politica(self) -> dict[str, int | None]:
        async with self.pool.connection() as c:
            filas = await (await c.execute("SELECT clase, dias FROM politica_retencion")).fetchall()
        return {r["clase"]: r["dias"] for r in filas}

    async def purgar(self, ahora: datetime | None = None) -> dict[str, int]:
        """Aplica la política de retención. Lo marcado como evidencia no se borra nunca por tiempo."""
        p = await self.politica()
        borrado: dict[str, int] = {}
        async with self.pool.connection() as c, c.transaction():
            ahora = ahora or (await (await c.execute("SELECT now() AS t")).fetchone())["t"]

            async def ejecutar(clave: str, sql: str, *params: Any) -> None:
                borrado[clave] = (await c.execute(sql, params)).rowcount

            if p.get("inactividad_vence"):
                await ejecutar("conversaciones_vencidas",
                               """UPDATE conversaciones SET estado = 'vencida', cerrada_en = %s
                                  WHERE estado = 'abierta' AND actualizada_en < %s - make_interval(days => %s)""",
                               ahora, ahora, p["inactividad_vence"])
            for clase, tema_sql in (("conversacion_consulta", "tema = 'consulta'"),
                                    ("conversacion_operativa", "tema <> 'consulta'")):
                if p.get(clase):
                    await ejecutar(clase,
                                   f"""DELETE FROM conversaciones
                                       WHERE {tema_sql} AND retencion = 'operativa' AND estado <> 'abierta'
                                         AND coalesce(cerrada_en, actualizada_en) < %s - make_interval(days => %s)""",
                                   ahora, p[clase])
            if p.get("borrador_descartado"):
                await ejecutar("borradores",
                               """DELETE FROM borradores b USING conversaciones c
                                  WHERE c.id = b.conversacion_id AND c.estado <> 'abierta'
                                    AND c.retencion = 'operativa' AND b.estado IN ('reemplazado', 'descartado')
                                    AND b.cambiado_en < %s - make_interval(days => %s)""",
                               ahora, p["borrador_descartado"])
            for clase, ok in (("intento_ok", True), ("intento_error", False)):
                if p.get(clase):
                    await ejecutar(clase,
                                   """DELETE FROM intentos i
                                      WHERE i.ok = %s AND i.creado_en < %s - make_interval(days => %s)
                                        AND NOT EXISTS (SELECT 1 FROM conversaciones c
                                                        WHERE c.id = i.conversacion_id AND c.retencion = 'evidencia')""",
                                   ok, ahora, p[clase])
            if p.get("telemetria"):   # 009: trazas y métricas (la auditoría no se purga nunca)
                await ejecutar("trazas", "DELETE FROM trazas WHERE inicio < %s - make_interval(days => %s)",
                               ahora, p["telemetria"])
                await ejecutar("metricas", "DELETE FROM metricas WHERE ts < %s - make_interval(days => %s)",
                               ahora, p["telemetria"])
        return borrado
