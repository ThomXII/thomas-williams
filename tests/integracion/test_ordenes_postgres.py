"""Órdenes contra PostgreSQL real: crear, transicionar con versión, la máquina de estados impuesta por la base
(trigger), auditoría, outbox, reservas de stock, flujos (checkpoint), decisiones, cierres y fotos.

    PG_PRUEBA_URL=postgresql://postgres:prueba@localhost:55432/postgres pytest tests/integracion -v
"""

from datetime import datetime, timedelta, timezone

import psycopg
import pytest
from pg_prueba import URL, base_limpia, correr

from sistema.ordenes.modelo import Orden
from sistema.ordenes.repositorio import ConflictoOrden, RepoOrdenes

pytestmark = pytest.mark.skipif(not URL, reason="Necesita una base descartable (ver tests/integracion)")

T = datetime(2026, 11, 6, 9, 30, tzinfo=timezone(timedelta(hours=-3)))


def orden(oid: str, cor: str, **k) -> Orden:
    base = dict(id=oid, correlacion_id=cor, equipo="F-201B", estado="Borrador", tareas=["T-F-CAR"],
                detiene_equipo=False, reduce_inyeccion=False, ejecutor="propio", ts=T, creada_ts=T,
                repuestos=[{"codigo": "FC-CART-10", "cantidad": 48, "almacen": "sin_stock"}],
                evento_ids=["EV-1"], analisis={"diagnostico": {"causas": [{"codigo": "F07"}]}, "ts": T})
    return Orden(**(base | k))


def test_ciclo_de_una_orden():
    async def prueba():
        pool = await base_limpia()
        r = RepoOrdenes(pool)
        try:
            oid = await r.siguiente_id()
            assert oid == "OT-SIS-0001"
            o = orden(oid, "COR-EV-1")
            await r.crear(o, "analisis")
            with pytest.raises(psycopg.errors.UniqueViolation):
                await r.crear(orden("OT-SIS-9", "COR-EV-1"), "analisis")         # una orden por correlación
            o.estado, o.motivo = "PendienteAprobacion", "sin stock"
            o = await r.transicionar(o, "Borrador", "reglas", o.motivo)
            assert o.version == 2
            assert await r.consumo_yacimiento() == {}       # sin stock en el yacimiento: no reserva nada de ahí
            # Versión vieja: no pisa.
            vieja = orden(oid, "COR-EV-1", estado="Aprobada", version=1)
            with pytest.raises(ConflictoOrden):
                await r.transicionar(vieja, "PendienteAprobacion", "x")
            # La base impide volver a Borrador aunque el código lo intentara.
            async with pool.connection() as c:
                with pytest.raises(psycopg.errors.CheckViolation):
                    await c.execute("UPDATE ordenes SET estado = 'Borrador' WHERE id = %s", (oid,))
            o.evento_ids.append("EV-2")
            o.repuestos = [o.repuestos[0] | {"almacen": "yacimiento"}]
            o = await r.actualizar(o)
            assert await r.consumo_yacimiento() == {"FC-CART-10": 48.0}            # reserva mientras está abierta
            leida = await r.obtener(oid)
            assert leida.estado == "PendienteAprobacion" and leida.evento_ids == ["EV-1", "EV-2"]
            assert leida.analisis["ts"] == str(T)                                 # JSON con fechas
            assert (await r.por_correlacion("COR-EV-1")).id == oid
            assert [x.id for x in await r.listar(["PendienteAprobacion"], "F-201B")] == [oid]
            async with pool.connection() as c:
                trans = await (await c.execute(
                    "SELECT de, a, actor FROM orden_transiciones ORDER BY version")).fetchall()
            assert [(t["de"], t["a"], t["actor"]) for t in trans] == [
                (None, "Borrador", "analisis"), ("Borrador", "PendienteAprobacion", "reglas"),
                ("PendienteAprobacion", "PendienteAprobacion", "sistema")]
            pend = await r.outbox_pendientes()
            assert [p["payload"]["orden"]["version"] for p in pend] == [1, 2, 3]
            await r.outbox_procesado([p["id"] for p in pend])
            assert await r.outbox_pendientes() == []
            assert (await r.siguiente_habilita(2026)).startswith("HAB-2026-")
        finally:
            await pool.close()

    correr(prueba())


def test_flujos_decisiones_cierres_y_fotos():
    async def prueba():
        pool = await base_limpia()
        r = RepoOrdenes(pool)
        try:
            f = {"id": "COR-EV-1", "evento_id": "EV-1", "equipo": "F-201B", "tipo": "sensor", "paso": "recibido",
                 "ts": T, "deadline": None, "datos": {"evento": {"id": "EV-1"}, "pasos": 0}}
            assert await r.flujo_crear(f) and not await r.flujo_crear(f)
            await r.flujo_guardar("COR-EV-1", paso="analizado", datos={"diagnostico": {"causas": [{"codigo": "F07"}]},
                                                                       "cuando": T})
            assert [x["id"] for x in await r.flujos_pendientes()] == ["COR-EV-1"]
            assert (await r.diagnosticos_recientes(T - timedelta(days=1)))[0]["codigo"] == "F07"
            assert len(await r.flujos_de("F-201B", T - timedelta(hours=1))) == 1

            d = {"id": "DEC-1", "orden_id": "OT-SIS-0001", "accion": "aprobar", "rol": "planificador",
                 "quien": "JP", "motivo": None}
            assert await r.decision_registrar(d) and not await r.decision_registrar(d)
            assert [x["id"] for x in await r.decisiones_sin_aplicar()] == ["DEC-1"]
            await r.decision_cerrar("DEC-1", "aplicada", "ok")
            assert await r.decisiones_sin_aplicar() == []

            c = {"id": "CIERRE-1", "orden_id": "OT-SIS-0001", "ts": T, "tecnico": "R", "empresa": "propio",
                 "audio_url": "/a.wav", "fotos": []}
            assert await r.cierre_registrar(c) and not await r.cierre_registrar(c)
            await r.cierre_guardar("CIERRE-1", transcripcion="hice", parte={"tareas": []}, diferencias=[],
                                   estado="procesado")
            assert await r.cierres_sin_procesar() == []

            assert await r.foto_encolar("/f.jpg", "NOTA-1", "B-101")
            await r.foto_guardar("/f.jpg", estado="procesada", dano_estructural=True, respuesta={"x": 1})
            assert (await r.fotos(["/f.jpg"]))[0]["dano_estructural"] is True
            assert await r.fotos_pendientes() == []
        finally:
            await pool.close()

    correr(prueba())
