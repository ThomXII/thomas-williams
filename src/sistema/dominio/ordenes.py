"""Órdenes de trabajo: estados, transiciones permitidas y las reglas de aprobación automática (MBP-4 §12).

`evaluar_reglas` es una **función pura**: recibe la orden propuesta, el estado de la planta en ese momento (qué
bombas están en marcha, paradas o en mantenimiento), el stock disponible en el almacén del yacimiento y los motivos de
revisión humana (daño estructural en las fotos, por ejemplo), y devuelve Aprobada o PendienteAprobacion con cada
motivo. No hace I/O, no usa el LLM y no tiene excepciones por urgencia ni por lo que diga una nota (MBP-4 §12.3).

Las cinco reglas (MBP-4 §12.3):

1. Todas las tareas son estándar para ese equipo (catálogo de tareas estándar; NO-ESTANDAR nunca lo es).
2. La inyección se mantiene: si alguna tarea detiene una bomba que está en marcha, tiene que haber otra bomba parada
   disponible como reserva (MBP-4 §11.3). Una reserva en mantenimiento o disparada no cuenta. Si no se sabe el estado
   de las bombas, se supone que no hay reserva (lo conservador).
3. Hay stock en el almacén del yacimiento de cada repuesto, en la cantidad pedida, y cada repuesto está en la lista
   de materiales del equipo.
4. Costo menor a USD 2.500: repuestos a costo de lista más la mano de obra de la contratista según el contrato
   (CT-SVP-2025 §2.4). USD 2.499 aprueba; USD 2.500 no.
5. Ejecutor propio.

Además, `revision_humana` (fotos con daño estructural grave, fotos sin analizar, bucle detectado...) manda siempre la
orden al planificador.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field

from .materiales import NO_ESTANDAR, PRECIOS_2025, CatalogoMateriales, costo_contratista

COSTO_MAXIMO_USD = 2500.0

BORRADOR, PENDIENTE, APROBADA, RECHAZADA = "Borrador", "PendienteAprobacion", "Aprobada", "Rechazada"
EJECUTADA, OBSERVADA, CERRADA, CERTIFICADA = "Ejecutada", "Observada", "Cerrada", "Certificada"
ESTADOS = (BORRADOR, PENDIENTE, APROBADA, RECHAZADA, EJECUTADA, OBSERVADA, CERRADA, CERTIFICADA)
ABIERTAS = frozenset({BORRADOR, PENDIENTE, APROBADA})
TERMINALES = frozenset({RECHAZADA, CERRADA, CERTIFICADA})

# De qué estado a cuál se puede pasar (MBP-4 §12.1). Nada vuelve a Borrador: una orden pendiente que sobrevive a un
# reinicio sigue pendiente. La base lo impone también con un trigger (migración 008).
TRANSICIONES: dict[str, frozenset[str]] = {
    BORRADOR: frozenset({PENDIENTE, APROBADA}),
    PENDIENTE: frozenset({APROBADA, RECHAZADA}),
    APROBADA: frozenset({EJECUTADA}),
    EJECUTADA: frozenset({CERRADA, CERTIFICADA, OBSERVADA}),
    OBSERVADA: frozenset({CERTIFICADA}),
    RECHAZADA: frozenset(),
    CERRADA: frozenset(),
    CERTIFICADA: frozenset(),
}


def transicion_valida(desde: str | None, hacia: str) -> bool:
    if desde is None:
        return hacia == BORRADOR
    return hacia in TRANSICIONES.get(desde, frozenset())


@dataclass(frozen=True)
class RepuestoOrden:
    codigo: str
    cantidad: float


@dataclass(frozen=True)
class EntradaReglas:
    equipo: str
    tareas: tuple[str, ...]
    repuestos: tuple[RepuestoOrden, ...]
    ejecutor: str
    estados_bombas: Mapping[str, str] | None          # tag -> marcha | parada | mantenimiento | disparo; None = no se sabe
    stock_yacimiento: Mapping[str, float]             # disponible ahora (ya descontado lo reservado por otras órdenes)
    revision_humana: tuple[str, ...] = ()
    n_equipos_contratista: int = 1


@dataclass
class DecisionReglas:
    estado: str                                        # Aprobada | PendienteAprobacion
    motivos: list[str]
    reglas: dict[str, bool]
    detiene_equipo: bool
    reduce_inyeccion: bool
    costo_usd: float
    detalle: dict = field(default_factory=dict)

    @property
    def aprobada(self) -> bool:
        return self.estado == APROBADA

    @property
    def motivo(self) -> str | None:
        return "; ".join(self.motivos) if self.motivos else None


def reduce_inyeccion(equipo: str, detiene: bool, estados: Mapping[str, str] | None) -> bool:
    """Si la orden deja a la planta sin la bomba de reserva (MBP-4 §11.3). Solo las bombas inyectan."""
    if not detiene:
        return False
    if estados is None:
        return equipo.startswith("B-")                 # sin estado de las bombas: se supone que no hay reserva
    if estados.get(equipo) != "marcha":
        return False                                   # parada, disparada o en mantenimiento: ya no está inyectando
    return not any(estado == "parada" for tag, estado in estados.items() if tag != equipo)


def evaluar_reglas(e: EntradaReglas, cat: CatalogoMateriales) -> DecisionReglas:
    motivos: list[str] = []
    tareas = list(e.tareas)

    # 1. Tareas estándar
    no_estandar = [t for t in tareas if not cat.es_estandar(t, e.equipo)]
    r1 = bool(tareas) and not no_estandar
    if not tareas:
        motivos.append("la orden no tiene tareas")
    elif no_estandar:
        motivos.append(f"tarea no estándar para {e.equipo}: {', '.join(no_estandar)}")

    # 2. La inyección se mantiene
    detiene = any(cat.detiene(t) for t in tareas) if tareas else False
    reduce = reduce_inyeccion(e.equipo, detiene, e.estados_bombas)
    r2 = not reduce
    if reduce:
        if e.estados_bombas is None:
            motivos.append(f"detiene {e.equipo} y no se pudo verificar que haya reserva disponible")
        else:
            otras = ", ".join(f"{t} {s}" for t, s in sorted(e.estados_bombas.items()) if t != e.equipo)
            motivos.append(f"reduce la inyección: detiene {e.equipo} y no hay bomba de reserva disponible ({otras})")

    # 3. Stock en el yacimiento y lista de materiales
    r3 = True
    for r in e.repuestos:
        if not cat.en_lista(r.codigo, e.equipo):
            r3 = False
            motivos.append(f"repuesto {r.codigo} fuera de la lista de materiales de {e.equipo}")
            continue
        hay = float(e.stock_yacimiento.get(r.codigo, 0.0))
        if r.cantidad > hay:
            r3 = False
            motivos.append(f"sin stock en el yacimiento de {r.codigo}: pide {_n(r.cantidad)}, hay {_n(hay)}")

    # 4. Costo
    repuestos_usd = cat.costo_repuestos((r.codigo, r.cantidad) for r in e.repuestos)
    mano_obra = costo_contratista(tareas, e.n_equipos_contratista, PRECIOS_2025) if e.ejecutor != "propio" else 0.0
    costo = round(repuestos_usd + mano_obra, 2)
    r4 = costo < COSTO_MAXIMO_USD
    if not r4:
        motivos.append(f"costo USD {_n(costo)} (no es menor a USD {_n(COSTO_MAXIMO_USD)})")

    # 5. Personal propio
    r5 = e.ejecutor == "propio"
    if not r5:
        motivos.append(f"la ejecuta una contratista ({e.ejecutor})")

    motivos += [f"revisión humana: {m}" for m in e.revision_humana]
    reglas = {"tarea_estandar": r1, "mantiene_inyeccion": r2, "stock_yacimiento": r3, "costo_menor_2500": r4,
              "personal_propio": r5}
    aprobada = all(reglas.values()) and not e.revision_humana
    return DecisionReglas(estado=APROBADA if aprobada else PENDIENTE, motivos=motivos, reglas=reglas,
                          detiene_equipo=detiene, reduce_inyeccion=reduce, costo_usd=costo,
                          detalle={"repuestos_usd": repuestos_usd, "contratista_usd": mano_obra,
                                   "estados_bombas": dict(e.estados_bombas) if e.estados_bombas else None,
                                   "revision_humana": list(e.revision_humana)})


def _n(v: float) -> str:
    return f"{v:,.2f}".rstrip("0").rstrip(".").replace(",", "X").replace(".", ",").replace("X", ".")


__all__ = ["ABIERTAS", "APROBADA", "BORRADOR", "CERRADA", "CERTIFICADA", "COSTO_MAXIMO_USD", "DecisionReglas",
           "EJECUTADA", "ESTADOS", "EntradaReglas", "NO_ESTANDAR", "OBSERVADA", "PENDIENTE", "RECHAZADA",
           "RepuestoOrden", "TERMINALES", "TRANSICIONES", "evaluar_reglas", "reduce_inyeccion", "transicion_valida"]
