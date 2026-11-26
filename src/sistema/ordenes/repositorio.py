"""Persistencia de órdenes, flujos (checkpoint), decisiones, cierres, fotos y outbox hacia la Central.

`RepoOrdenes` es el de producción (PostgreSQL). `RepoOrdenesMemoria` tiene la misma semántica en memoria (idempotencia,
versión, transiciones válidas, outbox) y lo usan las pruebas y la corrida de escenarios en un solo proceso.

Cada cambio de una orden es una transacción que, juntos: actualiza la orden con control de versión, registra la
transición en `orden_transiciones` y deja el estado nuevo en el `outbox` para la Central. Si el proceso muere en el
medio, no queda nada a medias.
"""

from __future__ import annotations

import copy
import json
from datetime import datetime, timezone
from typing import Protocol

from psycopg.types.json import Jsonb as _Jsonb

from ..dominio.ordenes import ABIERTAS, transicion_valida
from .modelo import Orden

RESERVAN = ("PendienteAprobacion", "Aprobada")               # reservan stock del yacimiento
CONSUMIERON = ("Ejecutada", "Observada", "Cerrada", "Certificada")


def _dumps(x) -> str:
    return json.dumps(x, ensure_ascii=False, default=str)


def Jsonb(x):  # noqa: N802 — JSON con fechas y dataclasses ya convertidas
    return _Jsonb(x, dumps=_dumps)


class ConflictoOrden(RuntimeError):
    """La orden cambió desde que se leyó (versión) o la transición no es válida."""


def _vista_central(o: Orden) -> dict:
    return {"tipo": "orden", "orden": o.a_dict()}


def _reservas(ordenes: list[Orden]) -> dict[str, float]:
    total: dict[str, float] = {}
    for o in ordenes:
        if o.estado in RESERVAN:
            usados = [(r["codigo"], float(r["cantidad"])) for r in o.repuestos if r.get("almacen", "yacimiento") == "yacimiento"]
        elif o.estado in CONSUMIERON:
            usados = list(((o.cierre or {}).get("parte") or {}).get("repuestos", {}).items()) or \
                [(r["codigo"], float(r["cantidad"])) for r in o.repuestos]
        else:
            continue
        for c, q in usados:
            total[c] = total.get(c, 0.0) + float(q)
    return total


class Repo(Protocol):
    async def siguiente_id(self) -> str: ...
    async def crear(self, o: Orden, actor: str, motivo: str | None = None) -> None: ...
    async def transicionar(self, o: Orden, de: str, actor: str, motivo: str | None = None) -> Orden: ...
    async def actualizar(self, o: Orden) -> Orden: ...
    async def obtener(self, orden_id: str) -> Orden | None: ...
    async def listar(self, estados=None, equipo: str | None = None) -> list[Orden]: ...
    async def consumo_yacimiento(self) -> dict[str, float]: ...


# ====================================================================================================== PostgreSQL


_COLUMNAS = ("id", "correlacion_id", "equipo", "estado", "tareas", "detiene_equipo", "reduce_inyeccion", "ejecutor",
             "repuestos", "costo_usd", "motivo", "habilita", "monto_habilita_usd", "evento_ids", "analisis", "decision",
             "cierre", "certificacion", "version", "ts", "creada_ts", "aprobada_ts")
_JSON = {"tareas", "repuestos", "evento_ids", "analisis", "decision", "cierre", "certificacion"}


def _params(o: Orden) -> dict:
    d = {k: getattr(o, k) for k in _COLUMNAS}
    for k in _JSON:
        d[k] = Jsonb(d[k]) if d[k] is not None else None
    return d


def _orden(fila: dict) -> Orden:
    d = {k: fila[k] for k in _COLUMNAS}
    d["costo_usd"] = float(d["costo_usd"] or 0)
    d["monto_habilita_usd"] = float(d["monto_habilita_usd"]) if d["monto_habilita_usd"] is not None else None
    return Orden(**d)


class RepoOrdenes:
    def __init__(self, pool):
        self.pool = pool

    # ------------------------------------------------------------------ órdenes

    async def siguiente_id(self) -> str:
        async with self.pool.connection() as c:
            n = (await (await c.execute("SELECT nextval('ordenes_numero') AS n")).fetchone())["n"]
        return f"OT-SIS-{n:04d}"

    async def siguiente_habilita(self, anio: int) -> str:
        async with self.pool.connection() as c:
            n = (await (await c.execute("SELECT nextval('habilitas_numero') AS n")).fetchone())["n"]
        return f"HAB-{anio}-{n:04d}"

    async def _log(self, c, o: Orden, de: str | None, actor: str, motivo: str | None) -> None:
        await c.execute("""INSERT INTO orden_transiciones (orden_id, de, a, version, actor, motivo, ts)
                           VALUES (%s, %s, %s, %s, %s, %s, %s) ON CONFLICT DO NOTHING""",
                        (o.id, de, o.estado, o.version, actor, motivo, o.ts))
        await c.execute("""INSERT INTO outbox (clave, tipo, payload) VALUES (%s, 'central', %s)
                           ON CONFLICT (clave) DO NOTHING""",
                        (f"central|orden|{o.id}|v{o.version}", Jsonb(_vista_central(o))))

    async def crear(self, o: Orden, actor: str, motivo: str | None = None) -> None:
        cols = ", ".join(_COLUMNAS)
        vals = ", ".join(f"%({k})s" for k in _COLUMNAS)
        async with self.pool.connection() as c, c.transaction():
            await c.execute(f"INSERT INTO ordenes ({cols}) VALUES ({vals})", _params(o))
            await self._log(c, o, None, actor, motivo)

    async def _guardar(self, o: Orden, de: str | None, actor: str, motivo: str | None) -> Orden:
        anterior = o.version
        nueva = copy.copy(o)
        nueva.version = anterior + 1
        sets = ", ".join(f"{k} = %({k})s" for k in _COLUMNAS if k not in ("id", "correlacion_id"))
        p = _params(nueva) | {"version_anterior": anterior}
        async with self.pool.connection() as c, c.transaction():
            cur = await c.execute(f"UPDATE ordenes SET {sets}, actualizada_en = now() "
                                  "WHERE id = %(id)s AND version = %(version_anterior)s", p)
            if cur.rowcount != 1:
                raise ConflictoOrden(f"la orden {o.id} cambió desde la versión {anterior}")
            await self._log(c, nueva, de, actor, motivo)
        return nueva

    async def transicionar(self, o: Orden, de: str, actor: str, motivo: str | None = None) -> Orden:
        if not transicion_valida(de, o.estado):
            raise ConflictoOrden(f"transición inválida de {o.id}: {de} -> {o.estado}")
        return await self._guardar(o, de, actor, motivo)

    async def actualizar(self, o: Orden) -> Orden:
        return await self._guardar(o, o.estado, "sistema", "evidencia actualizada")

    async def obtener(self, orden_id: str) -> Orden | None:
        async with self.pool.connection() as c:
            f = await (await c.execute("SELECT * FROM ordenes WHERE id = %s", (orden_id,))).fetchone()
        return _orden(f) if f else None

    async def por_correlacion(self, correlacion_id: str) -> Orden | None:
        async with self.pool.connection() as c:
            f = await (await c.execute("SELECT * FROM ordenes WHERE correlacion_id = %s", (correlacion_id,))).fetchone()
        return _orden(f) if f else None

    async def listar(self, estados=None, equipo: str | None = None) -> list[Orden]:
        async with self.pool.connection() as c:
            filas = await (await c.execute(
                """SELECT * FROM ordenes WHERE (%(estados)s::text[] IS NULL OR estado = ANY(%(estados)s::text[]))
                   AND (%(equipo)s::text IS NULL OR equipo = %(equipo)s) ORDER BY creada_ts, id""",
                {"estados": list(estados) if estados else None, "equipo": equipo})).fetchall()
        return [_orden(f) for f in filas]

    async def consumo_yacimiento(self) -> dict[str, float]:
        return _reservas(await self.listar(RESERVAN + CONSUMIERON))

    # ------------------------------------------------------------------ flujos (checkpoint)

    async def flujo_crear(self, f: dict) -> bool:
        async with self.pool.connection() as c:
            cur = await c.execute(
                """INSERT INTO flujos (id, evento_id, equipo, tipo, paso, estado, deadline, datos, ts)
                   VALUES (%(id)s, %(evento_id)s, %(equipo)s, %(tipo)s, %(paso)s, 'en_curso', %(deadline)s,
                           %(datos)s, %(ts)s) ON CONFLICT DO NOTHING""",
                f | {"datos": Jsonb(f.get("datos") or {}), "deadline": f.get("deadline")})
            return cur.rowcount == 1

    async def flujo_guardar(self, flujo_id: str, **campos) -> None:
        if "datos" in campos:
            campos["datos"] = Jsonb(campos["datos"])
        sets = ", ".join(f"{k} = %({k})s" for k in campos)
        async with self.pool.connection() as c:
            await c.execute(f"UPDATE flujos SET {sets}, actualizado_en = now() WHERE id = %(id)s",
                            campos | {"id": flujo_id})

    async def flujo(self, flujo_id: str) -> dict | None:
        async with self.pool.connection() as c:
            return await (await c.execute("SELECT * FROM flujos WHERE id = %s", (flujo_id,))).fetchone()

    async def flujos_pendientes(self) -> list[dict]:
        async with self.pool.connection() as c:
            return await (await c.execute(
                "SELECT * FROM flujos WHERE estado IN ('en_curso', 'esperando') ORDER BY creado_en")).fetchall()

    async def flujos_de(self, equipo: str, desde: datetime) -> list[dict]:
        async with self.pool.connection() as c:
            return await (await c.execute("SELECT * FROM flujos WHERE equipo = %s AND ts >= %s ORDER BY ts",
                                          (equipo, desde))).fetchall()

    async def diagnosticos_recientes(self, desde: datetime) -> list[dict]:
        async with self.pool.connection() as c:
            filas = await (await c.execute(
                """SELECT equipo, ts, datos->'diagnostico'->'causas'->0->>'codigo' AS codigo FROM flujos
                   WHERE ts >= %s AND datos ? 'diagnostico'""", (desde,))).fetchall()
        return [f for f in filas if f["codigo"]]

    # ------------------------------------------------------------------ decisiones

    async def decision_registrar(self, d: dict) -> bool:
        async with self.pool.connection() as c:
            cur = await c.execute(
                """INSERT INTO decisiones (id, orden_id, accion, rol, quien, motivo)
                   VALUES (%(id)s, %(orden_id)s, %(accion)s, %(rol)s, %(quien)s, %(motivo)s)
                   ON CONFLICT DO NOTHING""", d)
            return cur.rowcount == 1

    async def decision_cerrar(self, decision_id: str, estado: str, resultado: str) -> None:
        async with self.pool.connection() as c, c.transaction():
            await c.execute("UPDATE decisiones SET estado = %s, resultado = %s, aplicada_en = now() WHERE id = %s",
                            (estado, resultado, decision_id))
            await c.execute("""INSERT INTO outbox (clave, tipo, payload) VALUES (%s, 'central', %s)
                               ON CONFLICT (clave) DO NOTHING""",
                            (f"central|decision|{decision_id}", Jsonb({"tipo": "decision", "id": decision_id,
                                                                       "estado": estado, "resultado": resultado})))

    async def decisiones_sin_aplicar(self) -> list[dict]:
        async with self.pool.connection() as c:
            return await (await c.execute(
                "SELECT * FROM decisiones WHERE estado = 'recibida' ORDER BY recibida_en")).fetchall()

    async def decision(self, decision_id: str) -> dict | None:
        async with self.pool.connection() as c:
            return await (await c.execute("SELECT * FROM decisiones WHERE id = %s", (decision_id,))).fetchone()

    # ------------------------------------------------------------------ cierres

    async def cierre_registrar(self, c_: dict) -> bool:
        async with self.pool.connection() as c:
            cur = await c.execute(
                """INSERT INTO cierres (id, orden_id, ts, tecnico, empresa, audio_url, fotos)
                   VALUES (%(id)s, %(orden_id)s, %(ts)s, %(tecnico)s, %(empresa)s, %(audio_url)s, %(fotos)s)
                   ON CONFLICT DO NOTHING""", c_ | {"fotos": Jsonb(c_.get("fotos") or [])})
            return cur.rowcount == 1

    async def cierre_guardar(self, cierre_id: str, **campos) -> None:
        for k in ("parte", "diferencias"):
            if k in campos:
                campos[k] = Jsonb(campos[k])
        sets = ", ".join(f"{k} = %({k})s" for k in campos)
        async with self.pool.connection() as c:
            await c.execute(f"UPDATE cierres SET {sets}, actualizado_en = now() WHERE id = %(id)s",
                            campos | {"id": cierre_id})

    async def cierres_sin_procesar(self) -> list[dict]:
        async with self.pool.connection() as c:
            return await (await c.execute(
                "SELECT * FROM cierres WHERE estado = 'recibido' ORDER BY ts")).fetchall()

    # ------------------------------------------------------------------ fotos

    async def foto_encolar(self, url: str, nota_id: str | None, equipo: str | None, estado: str = "pendiente") -> bool:
        async with self.pool.connection() as c:
            cur = await c.execute("""INSERT INTO fotos_analisis (url, nota_id, equipo, estado) VALUES (%s, %s, %s, %s)
                                     ON CONFLICT DO NOTHING""", (url, nota_id, equipo, estado))
            return cur.rowcount == 1

    async def foto_guardar(self, url: str, **campos) -> None:
        if "respuesta" in campos:
            campos["respuesta"] = Jsonb(campos["respuesta"])
        sets = ", ".join(f"{k} = %({k})s" for k in campos)
        async with self.pool.connection() as c:
            await c.execute(f"UPDATE fotos_analisis SET {sets} WHERE url = %(url)s", campos | {"url": url})

    async def fotos_pendientes(self, limite: int = 10) -> list[dict]:
        async with self.pool.connection() as c:
            return await (await c.execute(
                "SELECT * FROM fotos_analisis WHERE estado = 'pendiente' ORDER BY encolada_en LIMIT %s",
                (limite,))).fetchall()

    async def fotos(self, urls: list[str]) -> list[dict]:
        if not urls:
            return []
        async with self.pool.connection() as c:
            return await (await c.execute("SELECT * FROM fotos_analisis WHERE url = ANY(%s)", (urls,))).fetchall()

    async def foto_contenido(self, url: str) -> bytes | None:
        async with self.pool.connection() as c:
            f = await (await c.execute("SELECT contenido FROM adjuntos WHERE url = %s AND contenido IS NOT NULL",
                                       (url,))).fetchone()
        return bytes(f["contenido"]) if f else None

    # ------------------------------------------------------------------ outbox hacia la Central

    async def outbox_pendientes(self, limite: int = 50) -> list[dict]:
        async with self.pool.connection() as c:
            return await (await c.execute(
                "SELECT id, clave, payload FROM outbox WHERE estado = 'pendiente' AND tipo = 'central' "
                "ORDER BY id LIMIT %s", (limite,))).fetchall()

    async def outbox_procesado(self, ids: list[int]) -> None:
        async with self.pool.connection() as c:
            await c.execute("UPDATE outbox SET estado = 'procesado', procesado_en = now() WHERE id = ANY(%s)", (ids,))

    async def outbox_error(self, outbox_id: int, error: str) -> None:
        async with self.pool.connection() as c:
            await c.execute("UPDATE outbox SET intentos = intentos + 1 WHERE id = %s", (outbox_id,))


# ====================================================================================================== memoria


class RepoOrdenesMemoria:
    """Misma semántica que `RepoOrdenes`, en memoria (pruebas y corrida de escenarios en un proceso)."""

    def __init__(self):
        self.ordenes: dict[str, Orden] = {}
        self.transiciones: list[dict] = []
        self.flujos: dict[str, dict] = {}
        self.decisiones: dict[str, dict] = {}
        self.cierres: dict[str, dict] = {}
        self.fotos_: dict[str, dict] = {}
        self.adjuntos: dict[str, bytes] = {}
        self.outbox: list[dict] = []
        self._n = 0
        self._hab = 0

    def _ahora(self) -> datetime:
        return datetime.now(timezone.utc)

    async def siguiente_id(self) -> str:
        self._n += 1
        return f"OT-SIS-{self._n:04d}"

    async def siguiente_habilita(self, anio: int) -> str:
        self._hab += 1
        return f"HAB-{anio}-{self._hab:04d}"

    def _log(self, o: Orden, de, actor, motivo) -> None:
        self.transiciones.append({"orden_id": o.id, "de": de, "a": o.estado, "version": o.version, "actor": actor,
                                  "motivo": motivo, "ts": o.ts})
        clave = f"central|orden|{o.id}|v{o.version}"
        if not any(x["clave"] == clave for x in self.outbox):
            self.outbox.append({"id": len(self.outbox) + 1, "clave": clave, "estado": "pendiente",
                                "payload": json.loads(json.dumps(_vista_central(o), default=str))})

    async def crear(self, o: Orden, actor: str, motivo: str | None = None) -> None:
        if o.id in self.ordenes or any(x.correlacion_id == o.correlacion_id for x in self.ordenes.values()):
            raise ConflictoOrden(f"la orden {o.id} ya existe")
        self.ordenes[o.id] = copy.deepcopy(o)
        self._log(o, None, actor, motivo)

    async def _guardar(self, o: Orden, de, actor, motivo) -> Orden:
        actual = self.ordenes.get(o.id)
        if actual is None or actual.version != o.version:
            raise ConflictoOrden(f"la orden {o.id} cambió desde la versión {o.version}")
        if actual.estado != o.estado and not transicion_valida(actual.estado, o.estado):
            raise ConflictoOrden(f"transición inválida de {o.id}: {actual.estado} -> {o.estado}")
        nueva = copy.deepcopy(o)
        nueva.version += 1
        self.ordenes[o.id] = nueva
        self._log(nueva, de, actor, motivo)
        return copy.deepcopy(nueva)

    async def transicionar(self, o: Orden, de: str, actor: str, motivo: str | None = None) -> Orden:
        if not transicion_valida(de, o.estado):
            raise ConflictoOrden(f"transición inválida de {o.id}: {de} -> {o.estado}")
        return await self._guardar(o, de, actor, motivo)

    async def actualizar(self, o: Orden) -> Orden:
        return await self._guardar(o, o.estado, "sistema", "evidencia actualizada")

    async def obtener(self, orden_id: str) -> Orden | None:
        o = self.ordenes.get(orden_id)
        return copy.deepcopy(o) if o else None

    async def por_correlacion(self, correlacion_id: str) -> Orden | None:
        o = next((x for x in self.ordenes.values() if x.correlacion_id == correlacion_id), None)
        return copy.deepcopy(o) if o else None

    async def listar(self, estados=None, equipo: str | None = None) -> list[Orden]:
        return [copy.deepcopy(o) for o in sorted(self.ordenes.values(), key=lambda x: (x.creada_ts, x.id))
                if (not estados or o.estado in estados) and (equipo is None or o.equipo == equipo)]

    async def consumo_yacimiento(self) -> dict[str, float]:
        return _reservas(list(self.ordenes.values()))

    async def flujo_crear(self, f: dict) -> bool:
        if f["id"] in self.flujos or any(x["evento_id"] == f["evento_id"] for x in self.flujos.values()):
            return False
        self.flujos[f["id"]] = {"estado": "en_curso", "orden_id": None, "intentos": 0, "proximo_intento": None,
                                "error": None, "datos": {}, "deadline": None, "creado_en": self._ahora()} | \
            copy.deepcopy(f)
        return True

    async def flujo_guardar(self, flujo_id: str, **campos) -> None:
        self.flujos[flujo_id].update(copy.deepcopy(campos))

    async def flujo(self, flujo_id: str) -> dict | None:
        f = self.flujos.get(flujo_id)
        return copy.deepcopy(f) if f else None

    async def flujos_pendientes(self) -> list[dict]:
        return [copy.deepcopy(f) for f in self.flujos.values() if f["estado"] in ("en_curso", "esperando")]

    async def flujos_de(self, equipo: str, desde: datetime) -> list[dict]:
        return [copy.deepcopy(f) for f in self.flujos.values() if f["equipo"] == equipo and f["ts"] >= desde]

    async def diagnosticos_recientes(self, desde: datetime) -> list[dict]:
        salida = []
        for f in self.flujos.values():
            causas = ((f.get("datos") or {}).get("diagnostico") or {}).get("causas") or []
            if f["ts"] >= desde and causas:
                salida.append({"equipo": f["equipo"], "ts": f["ts"], "codigo": causas[0]["codigo"]})
        return salida

    async def decision_registrar(self, d: dict) -> bool:
        if d["id"] in self.decisiones:
            return False
        self.decisiones[d["id"]] = d | {"estado": "recibida", "resultado": None, "recibida_en": self._ahora()}
        return True

    async def decision_cerrar(self, decision_id: str, estado: str, resultado: str) -> None:
        self.decisiones[decision_id].update(estado=estado, resultado=resultado)
        self.outbox.append({"id": len(self.outbox) + 1, "clave": f"central|decision|{decision_id}",
                            "estado": "pendiente", "payload": {"tipo": "decision", "id": decision_id,
                                                               "estado": estado, "resultado": resultado}})

    async def decisiones_sin_aplicar(self) -> list[dict]:
        return [dict(d) for d in self.decisiones.values() if d["estado"] == "recibida"]

    async def decision(self, decision_id: str) -> dict | None:
        return self.decisiones.get(decision_id)

    async def cierre_registrar(self, c: dict) -> bool:
        if c["id"] in self.cierres:
            return False
        self.cierres[c["id"]] = {"estado": "recibido", "intentos": 0} | c
        return True

    async def cierre_guardar(self, cierre_id: str, **campos) -> None:
        self.cierres[cierre_id].update(campos)

    async def cierres_sin_procesar(self) -> list[dict]:
        return [dict(c) for c in self.cierres.values() if c["estado"] == "recibido"]

    async def foto_encolar(self, url: str, nota_id, equipo, estado: str = "pendiente") -> bool:
        if url in self.fotos_:
            return False
        self.fotos_[url] = {"url": url, "nota_id": nota_id, "equipo": equipo, "estado": estado, "intentos": 0,
                            "categoria": None, "dano_estructural": None, "descripcion": None}
        return True

    async def foto_guardar(self, url: str, **campos) -> None:
        self.fotos_[url].update(campos)

    async def fotos_pendientes(self, limite: int = 10) -> list[dict]:
        return [dict(f) for f in self.fotos_.values() if f["estado"] == "pendiente"][:limite]

    async def fotos(self, urls: list[str]) -> list[dict]:
        return [dict(self.fotos_[u]) for u in urls if u in self.fotos_]

    async def foto_contenido(self, url: str) -> bytes | None:
        return self.adjuntos.get(url)

    async def outbox_pendientes(self, limite: int = 50) -> list[dict]:
        return [dict(x) for x in self.outbox if x["estado"] == "pendiente"][:limite]

    async def outbox_procesado(self, ids: list[int]) -> None:
        for x in self.outbox:
            if x["id"] in ids:
                x["estado"] = "procesado"

    async def outbox_error(self, outbox_id: int, error: str) -> None:
        pass

    def pendientes_sincronizar(self) -> int:
        return sum(1 for x in self.outbox if x["estado"] == "pendiente")


__all__ = ["ABIERTAS", "ConflictoOrden", "RepoOrdenes", "RepoOrdenesMemoria"]
