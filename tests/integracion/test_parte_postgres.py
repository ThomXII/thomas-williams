"""Parte por voz contra PostgreSQL real: migraciones, cada paso del diálogo persistido y el parte confirmado.

Se corre a mano, con una base descartable (nunca la de la planta):

    docker run -d --rm --name pg-prueba -p 55432:5432 -e POSTGRES_PASSWORD=prueba pgvector/pgvector:pg16
    PG_PRUEBA_URL=postgresql://postgres:prueba@localhost:55432/postgres pytest tests/integracion -v
    docker stop pg-prueba

Sirve también un PostgreSQL sin pgvector: la extensión se saltea (el parte no la usa).
"""

import asyncio
import os
from datetime import timedelta
from importlib import resources

import pytest
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool

URL = os.environ.get("PG_PRUEBA_URL")
pytestmark = pytest.mark.skipif(not URL, reason="Necesita una base descartable (ver docstring)")


def _correr(coro):
    with asyncio.Runner(loop_factory=asyncio.SelectorEventLoop) as r:
        return r.run(coro)


async def _base_limpia() -> AsyncConnectionPool:
    pool = AsyncConnectionPool(URL, min_size=1, max_size=4, open=False,
                               kwargs={"autocommit": True, "row_factory": dict_row})
    await pool.open(wait=True, timeout=10)
    async with pool.connection() as c:
        await c.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public")
        hay_vector = await (await c.execute(
            "SELECT 1 FROM pg_available_extensions WHERE name = 'vector'")).fetchone()
        carpeta = resources.files("sistema.persistencia") / "migraciones"
        for archivo in sorted(carpeta.iterdir(), key=lambda p: p.name):
            if archivo.name.endswith(".sql"):
                sql = archivo.read_text(encoding="utf-8")
                if not hay_vector:
                    sql = sql.replace("CREATE EXTENSION IF NOT EXISTS vector;", "")
                await c.execute(sql)
    return pool


async def _insertar_nota(pool, n: dict) -> None:
    async with pool.connection() as c:
        await c.execute(
            """INSERT INTO notas (id, ts, recorrida_id, operador, audio_url, fotos, estado, transcripcion)
               VALUES (%s, %s, %s, %s, %s, %s, 'procesada', %s)""",
            (n["id"], n["ts"], n["recorrida_id"], n["operador"], n["audio_url"], Jsonb(n["fotos"]),
             n["transcripcion"]))


def test_dialogo_completo_persistido_en_postgres():
    from parte_dobles import CAT, TS, ApiFalsa, BusFalso, nota, respuesta

    from sistema.persistencia.partes import RepoPartes
    from sistema.procesamiento.parte import AgenteParte

    async def prueba():
        pool = await _base_limpia()
        try:
            repo = RepoPartes(pool)
            texto = ("La bomba está en ciento quince de descarga, gotea por la empaquetadura, le saqué foto. "
                     "El filtro B me dio uno ocho de diferencial.")
            foto = "/media/fotos/empaquetadura/03.jpg"
            await _insertar_nota(pool, nota("NOTA-00100", texto, [foto]))
            bus, api = BusFalso(), ApiFalsa()
            agente = AgenteParte(repo, api, bus, CAT)

            await agente.procesar_nota("NOTA-00100")
            p = await repo.parte("NOTA-00100")
            assert p["estado"] == "preguntando" and p["mensaje_pendiente"] == "MT-NOTA-00100-P1"

            # Corte de luz en medio del diálogo: otro agente sobre la misma base retoma sin duplicar.
            agente = AgenteParte(repo, api, bus, CAT)
            await agente.reanudar()
            assert [m.id for m in bus.tablet()] == ["MT-NOTA-00100-P1"]

            await agente.procesar_respuesta(respuesta("MT-NOTA-00100-P1", "Era la uno.", TS + timedelta(seconds=20)))
            await agente.procesar_respuesta(respuesta(
                "MT-NOTA-00100-B1", "No. Te faltó la uno, que estaba en cuarenta gotas por minuto. Arreglá eso.",
                TS + timedelta(seconds=50)))
            await agente.procesar_respuesta(respuesta("MT-NOTA-00100-B2", "Sí, confirmo.", TS + timedelta(seconds=80)))
            # La misma respuesta otra vez (QoS 1 puede repetir): no cambia nada.
            await agente.procesar_respuesta(respuesta("MT-NOTA-00100-B2", "Sí, confirmo.", rid="RESP-dup"))

            confirmado = await repo.parte_confirmado("NOTA-00100")
            assert confirmado["ts"] == TS and confirmado["mensaje_id"] == "MT-NOTA-00100-B2"
            assert confirmado["confirmado_ts"] == TS + timedelta(seconds=80)
            filas = {(f["tag"], f["variable"]): f for f in confirmado["filas"]}
            assert set(filas) == {("B-101", "presion_descarga_local"), ("B-101", "goteo_empaquetadura"),
                                  ("F-201B", "presion_diferencial")}
            assert (filas["B-101", "presion_descarga_local"]["valor"],
                    filas["B-101", "presion_descarga_local"]["unidad"]) == (115, "kg/cm2")
            goteo = filas["B-101", "goteo_empaquetadura"]
            assert (goteo["valor"], goteo["unidad"], goteo["fotos"], goteo["origen"]) == (40, "gotas/min", [foto],
                                                                                          "operador")
            assert filas["F-201B", "presion_diferencial"]["alarma"] == "alta"     # 1,8 ≥ 1,5

            async with pool.connection() as c:
                mensajes = await (await c.execute(
                    "SELECT mensaje_id, tipo, resultado FROM parte_mensajes ORDER BY publicado_en")).fetchall()
                adjunto = await (await c.execute("SELECT bytes, sha256, error FROM adjuntos")).fetchone()
                p = await (await c.execute("SELECT estado, n_preguntas, n_borradores, metricas FROM partes")).fetchone()
            assert [(m["mensaje_id"], m["tipo"], m["resultado"]) for m in mensajes] == [
                ("MT-NOTA-00100-P1", "pregunta", "respondio"), ("MT-NOTA-00100-B1", "borrador", "corrigio"),
                ("MT-NOTA-00100-B2", "borrador", "confirmo"), ("MT-NOTA-00100-OK", "aviso", None)]
            assert adjunto["bytes"] > 0 and adjunto["sha256"] and adjunto["error"] is None
            assert (p["estado"], p["n_preguntas"], p["n_borradores"]) == ("confirmado", 1, 2)
            assert p["metricas"]["resultado"] == "confirmado" and p["metricas"]["correcciones"] == 1
        finally:
            await pool.close()

    _correr(prueba())


def test_una_fila_por_equipo_y_variable_lo_impone_la_base():
    import psycopg

    async def prueba():
        pool = await _base_limpia()
        try:
            async with pool.connection() as c:
                await c.execute("""INSERT INTO notas (id, ts, recorrida_id, operador) VALUES ('N', now(), 'R', 'O')""")
                await c.execute("""INSERT INTO partes_confirmados (id, nota_id, ts, recorrida_id, operador, mensaje_id,
                                   confirmado_ts) VALUES ('PARTE-N', 'N', now(), 'R', 'O', 'M', now())""")
                fila = "INSERT INTO parte_filas (parte_id, n, tag, variable, origen) VALUES ('PARTE-N', %s, 'B-101', " \
                       "'presion_descarga_local', 'reglas')"
                await c.execute(fila, (1,))
                with pytest.raises(psycopg.errors.UniqueViolation):
                    await c.execute(fila, (2,))
        finally:
            await pool.close()

    _correr(prueba())
