"""El único camino que escribe sobre órdenes.

Todo cambio de una orden pasa por `ServicioOrdenes`, de a uno (un lock), en este orden: se valida la transición
(`dominio.ordenes.transicion_valida`), se guarda con control de versión junto con su auditoría y el outbox de la
Central (una transacción), y recién después se publica en `sistema/ordenes` (idempotente por id y versión: si el
proceso muere entre guardar y publicar, la publicación pendiente sale al volver).

- **Aprobada o Pendiente** la decide solo `dominio.ordenes.evaluar_reglas` (función pura). El LLM no escribe órdenes
  y ninguna nota, foto ni documento puede aprobar nada.
- **Decisiones de personas** (llegan de la Central): el planificador aprueba o rechaza una pendiente, el supervisor
  cierra el trabajo propio ejecutado, el inspector certifica u observa el de la contratista. Cada una solo desde el
  estado que corresponde; si no, se rechaza la decisión con el motivo.
- **Cierre**: Aprobada → Ejecutada con el parte de cierre y las diferencias contra la orden; para la contratista,
  además, el monto del habilita calculado con la orden y la lista de precios (lo confirma el inspector).
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime

from planta_contrato import Topicos

from ..dominio import ordenes as d
from ..dominio.certificacion import CierreDeclarado, OrdenCertificable, certificar
from ..dominio.materiales import CatalogoMateriales
from ..dominio.ordenes import EntradaReglas, RepuestoOrden, evaluar_reglas
from ..dominio.ids import clave_publicacion
from ..observabilidad import metricas
from ..observabilidad.auditoria import auditar
from .modelo import Orden
from .repositorio import ConflictoOrden

log = logging.getLogger(__name__)

ROLES = {"aprobar": "planificador", "rechazar": "planificador", "cerrar": "supervisor", "certificar": "inspector",
         "observar": "inspector"}


@dataclass
class Propuesta:
    """Lo que sale del análisis (borrador de orden revisado), antes de las reglas."""
    equipo: str
    tareas: list[str]
    evento_ids: list[str]
    correlacion_id: str
    ts: datetime
    analisis: dict = field(default_factory=dict)
    revision_humana: list[str] = field(default_factory=list)


class ServicioOrdenes:
    def __init__(self, repo, bus, catalogo: Callable[[], Awaitable[CatalogoMateriales | None]],
                 estados_bombas: Callable[[], Awaitable[dict | None]], reloj: Callable[[], datetime | None]):
        self.repo, self.bus = repo, bus
        self._catalogo = catalogo
        self._estados_bombas = estados_bombas
        self._reloj = reloj
        self._lock = asyncio.Lock()
        self._aprobadas: dict[str, str] = {}       # orden -> equipo, mientras la cuadrilla está en camino o trabajando

    async def cargar(self) -> None:
        """Al arrancar: qué equipos tienen un trabajo aprobado en curso (para no confundir el trabajo con una falla)."""
        self._aprobadas = {o.id: o.equipo for o in await self.repo.listar([d.APROBADA])}

    def en_trabajo(self, equipo: str) -> bool:
        return equipo in self._aprobadas.values()

    def ahora(self, ts: datetime | None = None) -> datetime:
        r = self._reloj()
        return max(r, ts) if r and ts else (r or ts or datetime.now().astimezone())

    async def publicar(self, o: Orden) -> None:
        if o.estado == d.APROBADA:
            self._aprobadas[o.id] = o.equipo
        else:
            self._aprobadas.pop(o.id, None)
        await self.bus.publicar(Topicos.ORDENES, o.a_contrato(),
                                clave=clave_publicacion(Topicos.ORDENES, o.id, f"v{o.version}"))

    # ------------------------------------------------------------------ stock y repuestos

    async def stock_disponible(self, cat: CatalogoMateriales, excluir: str | None = None) -> dict[str, float]:
        """Stock de referencia del yacimiento menos lo reservado por órdenes abiertas y lo consumido por cierres."""
        consumo = await self.repo.consumo_yacimiento()
        if excluir:
            o = await self.repo.obtener(excluir)
            if o and o.estado in ("PendienteAprobacion", "Aprobada"):
                for r in o.repuestos:
                    consumo[r["codigo"]] = consumo.get(r["codigo"], 0.0) - float(r["cantidad"])
        return {c: max(0.0, r.stock.get("yacimiento", 0.0) - consumo.get(c, 0.0)) for c, r in cat.repuestos.items()}

    @staticmethod
    def repuestos_de(cat: CatalogoMateriales, equipo: str, tareas: list[str], stock: dict[str, float]) -> list[dict]:
        total: dict[str, float] = {}
        for t in tareas:
            for c, q in cat.repuestos_de(t, equipo):
                total[c] = total.get(c, 0.0) + q
        salida = []
        for c, q in total.items():
            r = cat.repuestos.get(c)
            hay_y = stock.get(c, 0.0)
            hay_c = r.stock.get("central", 0.0) if r else 0.0
            salida.append({"codigo": c, "cantidad": q, "nombre": r.nombre if r else c,
                           "costo_unitario_usd": r.costo_usd if r else None,
                           "stock_yacimiento": hay_y, "stock_central": hay_c,
                           "almacen": "yacimiento" if hay_y >= q else ("central" if hay_c >= q else "sin_stock")})
        return salida

    # ------------------------------------------------------------------ crear y decidir por reglas

    async def proponer(self, p: Propuesta) -> Orden:
        """Crea la orden en Borrador, le aplica las reglas y la deja Aprobada o PendienteAprobacion (con motivo)."""
        async with self._lock:
            cat = await self._catalogo()
            ts = self.ahora(p.ts)
            orden_id = await self.repo.siguiente_id()
            revision = list(p.revision_humana)
            if cat is None:
                revision.append("no se pudo leer el catálogo de materiales y tareas")
                stock: dict[str, float] = {}
                repuestos: list[dict] = []
                ejecutor = "propio"
            else:
                stock = await self.stock_disponible(cat)
                repuestos = self.repuestos_de(cat, p.equipo, p.tareas, stock)
                ejecutor = cat.ejecutor(p.tareas)
            o = Orden(id=orden_id, correlacion_id=p.correlacion_id, equipo=p.equipo, estado=d.BORRADOR,
                      tareas=list(p.tareas), detiene_equipo=any(cat.detiene(t) for t in p.tareas) if cat else True,
                      reduce_inyeccion=False, ejecutor=ejecutor, ts=ts, creada_ts=ts, repuestos=repuestos,
                      evento_ids=list(p.evento_ids), analisis=p.analisis | {"revision_humana": revision})
            await self.repo.crear(o, "analisis", "borrador de orden")
            await self.publicar(o)
            return await self._decidir(o, cat, stock, revision)

    async def retomar(self, orden_id: str) -> Orden:
        """Una orden que quedó en Borrador porque el proceso murió entre crearla y decidirla: se decide ahora. Si ya
        estaba decidida, se republica su estado (idempotente) y nada más."""
        async with self._lock:
            o = await self.repo.obtener(orden_id)
            if o.estado != d.BORRADOR:
                await self.publicar(o)
                return o
            cat = await self._catalogo()
            stock = await self.stock_disponible(cat) if cat else {}
            revision = list(o.analisis.get("revision_humana") or [])
            await self.publicar(o)
            return await self._decidir(o, cat, stock, revision)

    async def _decidir(self, o: Orden, cat: CatalogoMateriales | None, stock: dict, revision: list[str]) -> Orden:
        estados = await self._estados_bombas()
        e = EntradaReglas(equipo=o.equipo, tareas=tuple(o.tareas),
                          repuestos=tuple(RepuestoOrden(r["codigo"], float(r["cantidad"])) for r in o.repuestos),
                          ejecutor=o.ejecutor, estados_bombas=estados, stock_yacimiento=stock,
                          revision_humana=tuple(revision))
        if cat is None:
            dec = d.DecisionReglas(d.PENDIENTE, [f"revisión humana: {m}" for m in revision], {}, True,
                                   o.equipo.startswith("B-"), 0.0, {"estados_bombas": estados})
        else:
            dec = evaluar_reglas(e, cat)
        de = o.estado
        o.estado = dec.estado
        o.motivo = dec.motivo if dec.estado == d.PENDIENTE else None
        o.detiene_equipo, o.reduce_inyeccion, o.costo_usd = dec.detiene_equipo, dec.reduce_inyeccion, dec.costo_usd
        o.decision = {"reglas": dec.reglas, "motivos": dec.motivos, "costo_usd": dec.costo_usd, **dec.detalle,
                      "stock_yacimiento_disponible": {r["codigo"]: stock.get(r["codigo"], 0.0) for r in o.repuestos}}
        o.ts = self.ahora(o.ts)
        if dec.estado == d.APROBADA:
            o.aprobada_ts = o.ts
        o = await self.repo.transicionar(o, de, "reglas", o.motivo)
        await self.publicar(o)
        metricas.contador("ordenes_decididas", estado=o.estado)
        auditar("orden.reglas", actor="reglas:aprobacion", objeto=o.id, resultado=o.estado,
                detalle={"equipo": o.equipo, "tareas": o.tareas, "ejecutor": o.ejecutor, "costo_usd": o.costo_usd,
                         "repuestos": o.repuestos, "reglas": dec.reglas, "motivo": o.motivo,
                         "revision_humana": list(revision), "estados_bombas": estados},
                correlacion_id=o.correlacion_id)
        log.warning("Orden %s %s en %s %s%s", o.id, o.estado, o.equipo, o.tareas,
                    f": {o.motivo}" if o.motivo else "")
        return o

    async def sumar_evidencia(self, orden_id: str, evento_id: str, analisis: dict | None = None) -> Orden | None:
        """Otro evento sobre lo mismo: se agrega a la orden abierta (no se abre otra) y se republica su estado."""
        async with self._lock:
            o = await self.repo.obtener(orden_id)
            if o is None or evento_id in o.evento_ids:
                return o
            o.evento_ids.append(evento_id)
            if analisis:
                o.analisis.setdefault("eventos_sumados", []).append(analisis)
            o.ts = self.ahora(o.ts)
            o = await self.repo.actualizar(o)
            await self.publicar(o)
            return o

    async def anotar(self, orden_id: str, nota: str) -> None:
        """Una novedad sobre una orden ya decidida (una foto con daño estructural que se analizó tarde): queda en la
        orden y a la vista del planificador en la Central. No cambia el estado: eso solo lo hacen reglas o personas."""
        async with self._lock:
            o = await self.repo.obtener(orden_id)
            if o is None:
                return
            o.analisis.setdefault("notas", []).append(nota)
            o.ts = self.ahora(o.ts)
            o = await self.repo.actualizar(o)
            await self.publicar(o)

    # ------------------------------------------------------------------ decisiones de personas

    async def aplicar_decision(self, dec: dict) -> tuple[bool, str]:
        """dec: {id, orden_id, accion, quien, motivo}. Devuelve (aplicada, resultado)."""
        async with self._lock:
            o = await self.repo.obtener(dec["orden_id"])
            accion = dec["accion"]
            quien = dec.get("quien") or ROLES.get(accion, "persona")
            motivo = (dec.get("motivo") or "").strip() or None
            if o is None:
                return False, f"no existe la orden {dec['orden_id']}"
            if accion not in ROLES:
                return False, f"acción desconocida: {accion}"
            de = o.estado
            if accion in ("aprobar", "rechazar"):
                if de != d.PENDIENTE:
                    return False, f"la orden está {de}: solo se aprueba o rechaza una PendienteAprobacion"
                if accion == "rechazar" and not motivo:
                    return False, "el rechazo requiere un motivo"
                o.estado = d.APROBADA if accion == "aprobar" else d.RECHAZADA
                o.motivo = motivo if accion == "rechazar" else (f"aprobada por {quien}: {motivo}" if motivo else None)
            elif accion == "cerrar":
                if de != d.EJECUTADA or o.ejecutor != "propio":
                    return False, f"solo se cierra un trabajo propio Ejecutado (la orden está {de}, ejecutor {o.ejecutor})"
                o.estado, o.motivo = d.CERRADA, motivo
            elif accion == "certificar":
                if de not in (d.EJECUTADA, d.OBSERVADA) or o.ejecutor == "propio":
                    return False, f"solo se certifica un trabajo de contratista Ejecutado u Observado (está {de})"
                cert = o.certificacion or {}
                if cert.get("monto_usd") is None:
                    return False, "no hay monto calculado: falta el cierre de la contratista"
                o.estado = d.CERTIFICADA
                o.habilita = o.habilita or await self.repo.siguiente_habilita(self.ahora(o.ts).year)
                o.monto_habilita_usd = float(cert["monto_usd"])
                o.motivo = None
            elif accion == "observar":
                if de != d.EJECUTADA or o.ejecutor == "propio":
                    return False, f"solo se observa un trabajo de contratista Ejecutado (está {de})"
                if not motivo:
                    return False, "observar requiere un motivo"
                o.estado, o.motivo = d.OBSERVADA, motivo
            o.ts = self.ahora(o.ts)
            if o.estado == d.APROBADA:
                o.aprobada_ts = o.ts
            o.decision.setdefault("personas", []).append(
                {"decision": dec.get("id"), "accion": accion, "rol": ROLES[accion], "quien": quien, "motivo": motivo,
                 "ts": o.ts.isoformat()})
            try:
                o = await self.repo.transicionar(o, de, f"{ROLES[accion]}:{quien}", motivo)
            except ConflictoOrden as e:
                return False, str(e)
            await self.publicar(o)
            auditar("orden.decision", actor=f"{ROLES[accion]}:{quien}", objeto=o.id, resultado=o.estado,
                    detalle={"decision_id": dec.get("id"), "accion": accion, "de": de, "motivo": motivo,
                             "habilita": o.habilita, "monto_usd": o.monto_habilita_usd},
                    correlacion_id=o.correlacion_id)
            log.warning("Decisión %s sobre %s: %s → %s", accion, o.id, de, o.estado)
            return True, f"{o.id} {de} → {o.estado}"

    # ------------------------------------------------------------------ cierre

    async def ejecutar(self, orden_id: str, cierre: dict, diferencias: list[dict], ts: datetime,
                       cat: CatalogoMateriales | None = None) -> Orden | None:
        """Aprobada → Ejecutada con el parte de cierre. Para la contratista, propone el monto del habilita."""
        async with self._lock:
            o = await self.repo.obtener(orden_id)
            if o is None:
                log.error("Cierre para una orden que no existe: %s", orden_id)
                return None
            if o.estado != d.APROBADA:
                log.warning("Cierre de %s en estado %s: se guarda y no cambia el estado", orden_id, o.estado)
                o.cierre = {**cierre, "diferencias": diferencias, "fuera_de_estado": o.estado}
                o = await self.repo.actualizar(o)
                return o
            de = o.estado
            o.estado = d.EJECUTADA
            o.cierre = {**cierre, "diferencias": diferencias}
            o.ts = self.ahora(ts)
            o.motivo = None
            if o.ejecutor != "propio":
                parte = cierre.get("parte") or {}
                horas_max = cierre.get("horas_max_esperadas")
                cert = certificar(
                    OrdenCertificable(o.id, o.equipo, o.tareas, o.repuestos_dict(), o.aprobada_ts or o.creada_ts),
                    CierreDeclarado(parte.get("tareas") or [], parte.get("repuestos") or {}, parte.get("horas"),
                                    horas_max_esperadas=horas_max), cat)
                o.certificacion = cert.a_dict() | {"sugerido": cert.estado}
            o = await self.repo.transicionar(o, de, f"cierre:{cierre.get('tecnico', '')}",
                                             f"{len(diferencias)} diferencias" if diferencias else "sin diferencias")
            await self.publicar(o)
            auditar("orden.cierre", actor=f"cierre:{cierre.get('tecnico', '')}", objeto=o.id, resultado=o.estado,
                    detalle={"diferencias": diferencias, "certificacion_sugerida": (o.certificacion or {}).get("sugerido")},
                    correlacion_id=o.correlacion_id)
            log.warning("Orden %s Ejecutada (%s diferencias)", o.id, len(diferencias))
            return o
