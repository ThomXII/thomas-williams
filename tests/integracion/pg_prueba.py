"""Base descartable para las pruebas de integración (ver tests/integracion/test_parte_postgres.py)."""

from __future__ import annotations

import asyncio
import os

from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

from sistema.persistencia.db import Db

URL = os.environ.get("PG_PRUEBA_URL")


def correr(coro):
    with asyncio.Runner(loop_factory=asyncio.SelectorEventLoop) as r:
        return r.run(coro)


async def base_limpia() -> AsyncConnectionPool:
    """Esquema vacío y todas las migraciones del sistema (necesita pgvector: el RAG lo usa)."""
    pool = AsyncConnectionPool(URL, min_size=1, max_size=4, open=False,
                               kwargs={"autocommit": True, "row_factory": dict_row})
    await pool.open(wait=True, timeout=10)
    async with pool.connection() as c:
        await c.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public")
    await Db(pool).migrar()
    return pool
