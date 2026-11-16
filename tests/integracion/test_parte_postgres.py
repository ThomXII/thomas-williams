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


def test_episodios_de_sensor_y_evidencia_de_eventos_en_postgres():
    from datetime import datetime, timedelta, timezone

    from parte_dobles import BusFalso
    from planta_contrato import EventoSistema, LecturaSensor, Topicos

    from sistema.dominio.equipos import CatalogoEquipos
    from sistema.integraciones.mqtt import serializar
    from sistema.persistencia.db import Db
    from sistema.persistencia.deteccion import RepoDeteccion
    from sistema.procesamiento.deteccion import DetectorPlanta

    class Bus(BusFalso):
        async def publicar(self, topico, modelo, clave=None, descartable=False):
            serializar(topico, modelo)
            if clave in self._claves:
                return False
            self._claves.add(clave)
            self.publicados.append((topico, modelo))
            return True

    cat = CatalogoEquipos.desde_planta({"equipos": [{"tag": "B-101", "tipo": "bomba"}], "sensores": [
        {"tag": "B-101", "variable": "vibracion", "unidad": "mm/s", "alarma_alta": 7.1, "disparo": 11.2}]})
    t0 = datetime(2026, 11, 5, 9, 0, tzinfo=timezone(timedelta(hours=-3)))

    def lec(i, v):
        return LecturaSensor(tag="B-101", variable="vibracion", valor=v, unidad="mm/s", ts=t0 + timedelta(minutes=5 * i))

    async def prueba():
        pool = await _base_limpia()
        try:
            db, repo, bus = Db(pool), RepoDeteccion(pool), Bus()
            d = DetectorPlanta(cat, bus, db, repo)
            for i in range(6):
                await d.lectura(lec(i, 8.0 + i * 0.1))
            # Reinicio con la anomalía todavía activa: no se repite el evento; después vuelve a lo normal.
            d = DetectorPlanta(cat, bus, db, repo)
            await d.reanudar()
            for i in range(6, 12):
                await d.lectura(lec(i, 8.6 if i < 9 else 3.0))
            eventos = [m for t, m in bus.publicados if t == Topicos.EVENTOS]
            assert [e.id for e in eventos] == ["EV-S-B-101-vibracion-alta-20261105T0900"]
            async with pool.connection() as c:
                ep = await (await c.execute("SELECT * FROM anomalias_sensor")).fetchone()
                ev = await (await c.execute("SELECT tipo, origen, contexto FROM eventos")).fetchone()
            assert ep["fin"] == t0 + timedelta(minutes=55) and ep["muestras"] == 9 and ep["extremo"] == 8.6
            assert (ev["tipo"], ev["origen"]) == ("Escalado", "sensor")
            assert ev["contexto"]["limite"]["alarma_alta"] == 7.1 and ev["contexto"]["muestras"] == 3
            assert isinstance(eventos[0], EventoSistema)
            # Otro reinicio y la vibración vuelve a pasar el límite al rato: es la misma anomalía (rearme).
            d = DetectorPlanta(cat, bus, db, repo)
            await d.reanudar()
            for i in range(12, 16):
                await d.lectura(lec(i, 7.9))
            assert len([m for t, m in bus.publicados if t == Topicos.EVENTOS]) == 1
            async with pool.connection() as c:
                ep = await (await c.execute("SELECT fin, muestras FROM anomalias_sensor")).fetchone()
            assert ep["fin"] is None and ep["muestras"] == 9 + 4      # reabierto y sigue sumando lecturas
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
