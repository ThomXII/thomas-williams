"""Observabilidad contra PostgreSQL real: el exportador baja spans, auditoría y métricas; la auditoría es solo de
agregado (el trigger rechaza UPDATE y DELETE) y la purga de telemetría no la toca.

    PG_PRUEBA_URL=postgresql://postgres:prueba@localhost:55432/postgres pytest tests/integracion -v
"""

from datetime import datetime, timedelta, timezone

import psycopg
import pytest
from pg_prueba import URL, base_limpia, correr

from sistema.observabilidad import auditoria, metricas, trazas
from sistema.observabilidad.auditoria import auditar
from sistema.observabilidad.contexto import con_correlacion
from sistema.observabilidad.exportador import ExportadorDb
from sistema.observabilidad.trazas import span
from sistema.persistencia.memoria import RepoMemoria

pytestmark = pytest.mark.skipif(not URL, reason="Necesita una base descartable (ver tests/integracion)")


def test_exportador_auditoria_inmutable_y_purga():
    async def prueba():
        pool = await base_limpia()
        trazas.reiniciar()
        auditoria.reiniciar()
        metricas.reiniciar()
        try:
            with con_correlacion("COR-N-77"), span("nota.procesar", **{"pia3.nota_id": "N-77"}):
                with span("stt.transcribir"):
                    pass
                auditar("seguridad.evaluar", actor="reglas:seguridad", objeto="N-77", resultado="segura")
            metricas.contador("notas_procesadas", resultado="segura")
            exp = ExportadorDb(pool, version="pia3@3.0.0")
            assert await exp.exportar() == (2, 1)
            assert await exp.exportar() == (0, 0)                      # no se reexporta
            await exp.instantanea()
            async with pool.connection() as c:
                spans = await (await c.execute(
                    "SELECT nombre, padre_id IS NULL AS raiz FROM trazas WHERE traza_id = 'COR-N-77' ORDER BY nombre"
                )).fetchall()
                assert [(s["nombre"], s["raiz"]) for s in spans] == [("nota.procesar", True), ("stt.transcribir", False)]
                a = await (await c.execute("SELECT * FROM auditoria")).fetchone()
                assert (a["accion"], a["correlacion_id"], a["resultado"]) == ("seguridad.evaluar", "COR-N-77", "segura")
                m = await (await c.execute("SELECT datos FROM metricas")).fetchone()
                assert m["datos"]["contadores"]["notas_procesadas{resultado=segura}"] == 1
                # Solo de agregado.
                for sql in ("UPDATE auditoria SET resultado = 'insegura'", "DELETE FROM auditoria"):
                    with pytest.raises(psycopg.errors.RaiseException, match="solo de agregado"):
                        await c.execute(sql)
                # La purga de telemetría borra trazas viejas y nunca la auditoría.
                await c.execute("UPDATE trazas SET inicio = inicio - interval '40 days'")
            borrado = await RepoMemoria(pool).purgar(datetime.now(timezone.utc) + timedelta(minutes=1))
            assert borrado["trazas"] == 2
            async with pool.connection() as c:
                assert (await (await c.execute("SELECT count(*) AS n FROM auditoria")).fetchone())["n"] == 1
        finally:
            await pool.close()

    correr(prueba())
