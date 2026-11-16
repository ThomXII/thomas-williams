"""Repositorio de los episodios de anomalía sostenida de los sensores (`004_deteccion.sql`)."""

from __future__ import annotations

from datetime import datetime

from psycopg_pool import AsyncConnectionPool


class RepoDeteccion:
    def __init__(self, pool: AsyncConnectionPool):
        self.pool = pool

    async def episodios_abiertos(self) -> list[dict]:
        async with self.pool.connection() as c:
            return await (await c.execute(
                "SELECT * FROM anomalias_sensor WHERE fin IS NULL ORDER BY inicio")).fetchall()

    async def abrir_episodio(self, ep) -> bool:
        async with self.pool.connection() as c:
            cur = await c.execute(
                """INSERT INTO anomalias_sensor (evento_id, tag, variable, sentido, inicio, ultimo, muestras, extremo)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s) ON CONFLICT (evento_id) DO NOTHING""",
                (ep.evento_id, ep.tag, ep.variable, ep.sentido, ep.inicio, ep.ultimo, ep.muestras, ep.extremo))
            return cur.rowcount == 1

    async def actualizar_episodio(self, evento_id: str, ultimo: datetime, muestras: int, extremo: float) -> None:
        async with self.pool.connection() as c:
            await c.execute("UPDATE anomalias_sensor SET ultimo = %s, muestras = %s, extremo = %s "
                            "WHERE evento_id = %s AND fin IS NULL", (ultimo, muestras, extremo, evento_id))

    async def ultimos_cierres(self) -> list[dict]:
        """El último episodio cerrado de cada sensor y sentido (para el rearme después de un reinicio)."""
        async with self.pool.connection() as c:
            return await (await c.execute(
                """SELECT DISTINCT ON (tag, variable, sentido) * FROM anomalias_sensor WHERE fin IS NOT NULL
                   ORDER BY tag, variable, sentido, fin DESC""")).fetchall()

    async def reabrir_episodio(self, evento_id: str, ultimo: datetime, muestras: int, extremo: float) -> None:
        async with self.pool.connection() as c:
            await c.execute("UPDATE anomalias_sensor SET fin = NULL, ultimo = %s, muestras = %s, extremo = %s "
                            "WHERE evento_id = %s", (ultimo, muestras, extremo, evento_id))

    async def cerrar_episodio(self, evento_id: str, fin: datetime) -> None:
        async with self.pool.connection() as c:
            await c.execute("UPDATE anomalias_sensor SET fin = %s WHERE evento_id = %s AND fin IS NULL",
                            (fin, evento_id))
