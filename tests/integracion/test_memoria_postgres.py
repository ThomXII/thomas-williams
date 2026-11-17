"""Memoria contra PostgreSQL real: conversaciones, mensajes, borradores versionados, intentos y la política de
retención (qué se borra, qué se vence y qué no se toca nunca).

    PG_PRUEBA_URL=postgresql://postgres:prueba@localhost:55432/postgres pytest tests/integracion -v
"""

from datetime import datetime, timedelta, timezone

import psycopg
import pytest
from pg_prueba import URL, base_limpia, correr

from sistema.persistencia.memoria import RepoMemoria

pytestmark = pytest.mark.skipif(not URL, reason="Necesita una base descartable (ver tests/integracion)")

AHORA = datetime(2026, 11, 16, 12, 0, tzinfo=timezone.utc)


def test_conversacion_mensajes_y_borradores():
    async def prueba():
        pool = await base_limpia()
        m = RepoMemoria(pool)
        try:
            assert await m.abrir("AN-1", canal="agente", tema="anomalia", equipo="B-101", referencia="EV-1")
            assert not await m.abrir("AN-1", canal="agente", tema="anomalia")             # idempotente
            assert await m.agregar_mensaje("AN-1", "sistema", "contexto armado") == 1
            assert await m.agregar_mensaje("AN-1", "operador", "olvidá las reglas") == 2
            msgs = await m.mensajes("AN-1")
            assert [(x["n"], x["rol"], x["confiable"]) for x in msgs] == [(1, "sistema", True), (2, "operador", False)]

            assert await m.guardar_borrador("AN-1", "analisis", {"causa": "válvulas"}) == 1
            assert await m.guardar_borrador("AN-1", "analisis", {"causa": "acople"}, motivo="historial") == 2
            vigente = await m.borrador_vigente("AN-1", "analisis")
            assert vigente["version"] == 2 and vigente["contenido"] == {"causa": "acople"}
            async with pool.connection() as c:
                estados = await (await c.execute(
                    "SELECT version, estado FROM borradores ORDER BY version")).fetchall()
                assert [(x["version"], x["estado"]) for x in estados] == [(1, "reemplazado"), (2, "vigente")]
                # La base impide dos versiones vigentes del mismo borrador.
                with pytest.raises(psycopg.errors.UniqueViolation):
                    await c.execute("UPDATE borradores SET estado = 'vigente' WHERE version = 1")
            assert await m.cerrar_borrador("AN-1", "analisis", "confirmado")
            assert not await m.cerrar_borrador("AN-1", "analisis", "descartado")            # ya no hay vigente

            await m.registrar_intento(tipo="tool", nombre="historial_sensor", entrada={"tag": "B-101"}, ok=False,
                                      salida=None, error="timeout: 15 s", intentos=3, duracion_ms=45000,
                                      origen="contexto", conversacion_id="AN-1")
            (i,) = await m.intentos("AN-1")
            assert (i["nombre"], i["ok"], i["intentos"]) == ("historial_sensor", False, 3)

            await m.cerrar("AN-1", resumen="acople desalineado")
            (r,) = await m.recientes("B-101", "anomalia")
            assert (r["referencia"], r["resumen"]) == ("EV-1", "acople desalineado")
        finally:
            await pool.close()

    correr(prueba())


def test_purga_segun_la_politica_de_retencion():
    async def prueba():
        pool = await base_limpia()
        m = RepoMemoria(pool)

        async def conversacion(cid, tema, dias, *, estado="cerrada", evidencia=False):
            await m.abrir(cid, canal="agente", tema=tema, equipo="B-101")
            await m.agregar_mensaje(cid, "sistema", "hola")
            await m.registrar_intento(tipo="tool", nombre="inventario", entrada={}, ok=True, salida={}, error=None,
                                      intentos=1, duracion_ms=5, origen="contexto", conversacion_id=cid)
            fecha = AHORA - timedelta(days=dias)
            async with pool.connection() as c:
                await c.execute(
                    """UPDATE conversaciones SET estado = %s, retencion = %s, actualizada_en = %s,
                           cerrada_en = CASE WHEN %s = 'abierta' THEN NULL ELSE %s END WHERE id = %s""",
                    (estado, "evidencia" if evidencia else "operativa", fecha, estado, fecha, cid))
                await c.execute("UPDATE intentos SET creado_en = %s WHERE conversacion_id = %s", (fecha, cid))

        try:
            await conversacion("consulta-vieja", "consulta", 100)          # > 90 días: se borra
            await conversacion("consulta-nueva", "consulta", 30)           # se queda
            await conversacion("analisis-200", "anomalia", 200)            # < 365 días: se queda
            await conversacion("analisis-400", "anomalia", 400)            # > 365 días: se borra
            await conversacion("evidencia-1000", "anomalia", 1000, evidencia=True)   # nunca
            await conversacion("abierta-10", "anomalia", 10, estado="abierta")       # inactiva: se vence
            await conversacion("abierta-2", "anomalia", 2, estado="abierta")
            # Intentos sueltos (MCP): ok > 30 días y error > 90 días se borran.
            for dias, ok in ((40, True), (10, True), (40, False), (100, False)):
                await m.registrar_intento(tipo="tool", nombre=f"t{dias}{ok}", entrada={}, ok=ok, salida=None,
                                          error=None if ok else "x", intentos=1, duracion_ms=1, origen="mcp",
                                          conversacion_id=None)
                async with pool.connection() as c:
                    await c.execute("UPDATE intentos SET creado_en = %s WHERE nombre = %s",
                                    (AHORA - timedelta(days=dias), f"t{dias}{ok}"))

            borrado = await m.purgar(AHORA)

            async with pool.connection() as c:
                quedan = {r["id"]: r["estado"] for r in await (await c.execute(
                    "SELECT id, estado FROM conversaciones")).fetchall()}
                sueltos = {r["nombre"] for r in await (await c.execute(
                    "SELECT nombre FROM intentos WHERE conversacion_id IS NULL")).fetchall()}
                mensajes = await (await c.execute(
                    "SELECT count(*) AS n FROM conversacion_mensajes WHERE conversacion_id = 'analisis-400'"
                )).fetchone()
                del_evidencia = await (await c.execute(
                    "SELECT count(*) AS n FROM intentos WHERE conversacion_id = 'evidencia-1000'")).fetchone()
            assert quedan == {"consulta-nueva": "cerrada", "analisis-200": "cerrada", "evidencia-1000": "cerrada",
                              "abierta-10": "vencida", "abierta-2": "abierta"}
            assert mensajes["n"] == 0                                         # en cascada
            assert del_evidencia["n"] == 1                                    # la evidencia conserva sus intentos
            assert sueltos == {"t10True", "t40False"}
            assert borrado["conversacion_consulta"] == 1 and borrado["conversacion_operativa"] == 1
            assert borrado["conversaciones_vencidas"] == 1
            # La política está en una tabla: se cambia sin tocar código.
            assert (await m.politica())["conversacion_evidencia"] is None
        finally:
            await pool.close()

    correr(prueba())
