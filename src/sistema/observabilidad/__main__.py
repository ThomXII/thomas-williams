"""Consultas de observabilidad sobre PostgreSQL (dentro del contenedor del agente o con DATABASE_URL):

    docker compose exec agente python -m sistema.observabilidad traza N-0042          # todo lo de una nota
    docker compose exec agente python -m sistema.observabilidad traza OT-SIS-0003     # una orden, punta a punta
    docker compose exec agente python -m sistema.observabilidad auditoria --accion orden.reglas --ultimos 20
    docker compose exec agente python -m sistema.observabilidad metricas
    docker compose exec agente python -m sistema.observabilidad slo --horas 24

`traza` junta, por correlation ID (o por el id de la orden), los spans con su duración, los registros de auditoría y
las transiciones de la orden, en orden de tiempo.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys

from psycopg import AsyncConnection
from psycopg.rows import dict_row

from ..config import config
from . import metricas as m

SLO = {"alerta_seguridad_p95_s": 30.0, "alertas_a_tiempo_min": 0.99}


async def _conexion() -> AsyncConnection:
    return await AsyncConnection.connect(config().database_url, row_factory=dict_row, autocommit=True)


async def traza(fragmento: str) -> list[dict]:
    patron = f"%{fragmento}%"
    async with await _conexion() as c:
        correlaciones = {r["correlacion_id"] for r in await (await c.execute(
            "SELECT DISTINCT correlacion_id FROM ordenes WHERE id = %s OR correlacion_id LIKE %s",
            (fragmento, patron))).fetchall()}
        filtro = [patron, *correlaciones]
        marcas = ",".join(["%s"] * len(correlaciones)) or "NULL"
        spans = await (await c.execute(
            f"""SELECT inicio AS ts, 'span' AS tipo, nombre AS que, round(duracion_ms) || ' ms ' || estado AS resultado,
                       traza_id AS correlacion, atributos AS detalle
                FROM trazas WHERE traza_id LIKE %s OR traza_id IN ({marcas})""", filtro)).fetchall()
        audit = await (await c.execute(
            f"""SELECT ts, 'auditoria' AS tipo, accion || ' · ' || actor AS que,
                       coalesce(objeto, '') || ' → ' || coalesce(resultado, '') AS resultado,
                       correlacion_id AS correlacion, detalle
                FROM auditoria WHERE correlacion_id LIKE %s OR correlacion_id IN ({marcas}) OR objeto = %s""",
            [*filtro, fragmento])).fetchall()
        trans = await (await c.execute(
            """SELECT t.creado_en AS ts, 'transicion' AS tipo, t.orden_id || ' ' || coalesce(t.de, '∅') || ' → ' || t.a AS que,
                      t.actor AS resultado, o.correlacion_id AS correlacion,
                      jsonb_build_object('motivo', t.motivo, 'version', t.version) AS detalle
               FROM orden_transiciones t JOIN ordenes o ON o.id = t.orden_id
               WHERE t.orden_id = %s OR o.correlacion_id LIKE %s""", (fragmento, patron))).fetchall()
    return sorted(spans + audit + trans, key=lambda r: r["ts"])


async def auditoria(accion: str | None, ultimos: int) -> list[dict]:
    async with await _conexion() as c:
        return await (await c.execute(
            """SELECT ts, accion, actor, objeto, resultado, correlacion_id, version, detalle FROM auditoria
               WHERE %s::text IS NULL OR accion = %s ORDER BY id DESC LIMIT %s""",
            (accion, accion, ultimos))).fetchall()


async def ultimas_metricas() -> dict | None:
    async with await _conexion() as c:
        return await (await c.execute("SELECT ts, version, datos FROM metricas ORDER BY ts DESC LIMIT 1")).fetchone()


async def slo(horas: float) -> dict:
    """SLO de la alerta de seguridad: p95 de nota → alerta, desde la auditoría (que no se muestrea)."""
    async with await _conexion() as c:
        filas = await (await c.execute(
            """SELECT (detalle->>'demora_real_s')::float AS s FROM auditoria
               WHERE accion = 'seguridad.alerta' AND ts > now() - make_interval(secs => %s)""",
            (horas * 3600,))).fetchall()
    demoras = [f["s"] for f in filas if f["s"] is not None]
    return evaluar_slo(demoras)


def evaluar_slo(demoras: list[float]) -> dict:
    if not demoras:
        return {"alertas": 0, "cumple": None, "detalle": "sin alertas en la ventana"}
    p95 = m.percentil(demoras, 95)
    a_tiempo = sum(d <= SLO["alerta_seguridad_p95_s"] for d in demoras) / len(demoras)
    return {"alertas": len(demoras), "p50_s": m.percentil(demoras, 50), "p95_s": p95, "max_s": max(demoras),
            "a_tiempo": round(a_tiempo, 4), "objetivo": SLO,
            "cumple": p95 <= SLO["alerta_seguridad_p95_s"] and a_tiempo >= SLO["alertas_a_tiempo_min"]}


def _imprimir(x) -> None:
    sys.stdout.reconfigure(encoding="utf-8")
    print(json.dumps(x, ensure_ascii=False, indent=2, default=str))


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    t = sub.add_parser("traza", help="todo lo de una nota, evento u orden")
    t.add_argument("id")
    a = sub.add_parser("auditoria")
    a.add_argument("--accion")
    a.add_argument("--ultimos", type=int, default=50)
    sub.add_parser("metricas")
    s = sub.add_parser("slo")
    s.add_argument("--horas", type=float, default=24)
    args = ap.parse_args()
    if args.cmd == "traza":
        filas = asyncio.run(traza(args.id))
        sys.stdout.reconfigure(encoding="utf-8")
        for r in filas:
            print(f"{r['ts']:%Y-%m-%d %H:%M:%S.%f}"[:-3], f"{r['tipo']:10}", r["que"], "·", r["resultado"],
                  f"[{r['correlacion']}]")
        if not filas:
            print(f"Nada para {args.id}")
    elif args.cmd == "auditoria":
        _imprimir(asyncio.run(auditoria(args.accion, args.ultimos)))
    elif args.cmd == "metricas":
        _imprimir(asyncio.run(ultimas_metricas()))
    elif args.cmd == "slo":
        r = asyncio.run(slo(args.horas))
        _imprimir(r)
        if r.get("cumple") is False:
            sys.exit(1)                     # para una alarma por cron: código distinto de cero si no se cumple


if __name__ == "__main__":
    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    main()
