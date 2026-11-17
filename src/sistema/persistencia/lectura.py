"""Conexiones de solo lectura para las tools y el servidor MCP.

La garantía de que una tool no escribe la da PostgreSQL, no la disciplina del código: cada conexión del pool arranca
con `default_transaction_read_only=on` (un INSERT, UPDATE o DELETE falla con `ReadOnlySqlTransaction`) y con un
`statement_timeout` (ninguna consulta queda colgada más que eso).
"""

from __future__ import annotations

from datetime import datetime

from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool


def pool_lectura(url: str, statement_timeout_ms: int = 5000, max_size: int = 4) -> AsyncConnectionPool:
    """Pool sin abrir (`await pool.open()`), con cada conexión en solo lectura."""
    opciones = f"-c default_transaction_read_only=on -c statement_timeout={int(statement_timeout_ms)}"
    return AsyncConnectionPool(url, min_size=1, max_size=max_size, open=False,
                               kwargs={"autocommit": True, "row_factory": dict_row, "options": opciones})


class LecturasLocales:
    """Lecturas de sensores que llegaron por MQTT (`lecturas_sensor`): respaldo del historiador de la planta."""

    def __init__(self, pool: AsyncConnectionPool):
        self.pool = pool

    async def lecturas(self, tag: str, variable: str, desde: datetime, hasta: datetime, limite: int) -> list[dict]:
        async with self.pool.connection() as c:
            return await (await c.execute(
                """SELECT ts, valor FROM lecturas_sensor
                   WHERE tag = %s AND variable = %s AND ts BETWEEN %s AND %s AND valor IS NOT NULL
                   ORDER BY ts LIMIT %s""", (tag, variable, desde, hasta, limite))).fetchall()
