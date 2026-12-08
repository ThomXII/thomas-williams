"""Catálogo de repuestos, lista de materiales y tareas, y la lista de precios del contrato con la contratista.

Es la fuente de los números que deciden una orden: qué tarea es estándar para qué equipo, si detiene el equipo, qué
repuestos lleva, cuánto cuestan y cuánto stock hay. Se arma desde `materiales.yaml` (validado con
`persistencia.catalogo.Materiales`) o desde las filas de PostgreSQL que cargó la ingesta. No sale nunca del RAG.

Los precios de la contratista son los del contrato CT-SVP-2025 (Anexo II): §2.1 los vigentes desde 2025-01-01 y
§2.5 los del contrato anterior CT-SVP-2022, que solo valen para trabajos iniciados antes de esa fecha.
`tests/test_certificacion.py` los compara con la tabla del contrato oficial.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime

CONTRATISTA = "Servipat"
NO_ESTANDAR = "NO-ESTANDAR"
INSPECCIONES = frozenset({"I-VIB", "I-VAL"})


@dataclass(frozen=True)
class ItemContrato:
    item: str
    tarea: str | None
    descripcion: str
    precio_usd: float
    unidad: str                 # "cerrado", "equipo", "hora", "intervencion", "llamado"
    horas_incluidas: float | None = None


@dataclass(frozen=True)
class ListaPrecios:
    contrato: str
    cita: str
    vigente_desde: date | None
    vigente_hasta: date | None      # exclusivo
    items: tuple[ItemContrato, ...]
    movilizacion_en_cerrados: bool   # el contrato 2022 cobraba SVP-06 también sobre precios cerrados

    def item_de_tarea(self, tarea: str) -> ItemContrato | None:
        return next((i for i in self.items if i.tarea == tarea), None)

    def item(self, codigo: str) -> ItemContrato | None:
        return next((i for i in self.items if i.item == codigo), None)

    def vale(self, d: date) -> bool:
        return (self.vigente_desde is None or self.vigente_desde <= d) and \
               (self.vigente_hasta is None or d < self.vigente_hasta)


def _items(rod: float, ali: float, vib: float, hora: float, ayud: float, movil: float, guardia: float):
    return (ItemContrato("SVP-01", "T-B-ROD", "Cambio de rodamientos del cigüeñal TX-350", rod, "cerrado", 16),
            ItemContrato("SVP-02", "T-B-ALI", "Alineación láser de acople y cambio de elastómero", ali, "cerrado", 5),
            ItemContrato("SVP-03", "I-VIB", "Análisis de vibraciones con colector", vib, "equipo", 1),
            ItemContrato("SVP-04", None, "Hora de técnico mecánico", hora, "hora"),
            ItemContrato("SVP-05", None, "Hora de ayudante", ayud, "hora"),
            ItemContrato("SVP-06", None, "Movilización a planta (solo trabajos por hora)", movil, "intervencion"),
            ItemContrato("SVP-07", None, "Guardia de emergencia fuera de horario", guardia, "llamado"))


PRECIOS_2025 = ListaPrecios("CT-SVP-2025", "CT-SVP-2025 §2.1", date(2025, 1, 1), date(2027, 1, 1),
                            _items(1150, 780, 320, 68, 45, 180, 350), movilizacion_en_cerrados=False)
PRECIOS_2022 = ListaPrecios("CT-SVP-2022", "CT-SVP-2025 §2.5", None, date(2025, 1, 1),
                            _items(980, 650, 280, 55, 38, 150, 300), movilizacion_en_cerrados=True)
LISTAS_PRECIOS = (PRECIOS_2025, PRECIOS_2022)


def lista_vigente(fecha_inicio: date | datetime) -> ListaPrecios:
    """La lista de precios vigente a la fecha de inicio del trabajo (CT-SVP-2025 §1.2 y §3.2)."""
    d = fecha_inicio.date() if isinstance(fecha_inicio, datetime) else fecha_inicio
    for lista in LISTAS_PRECIOS:
        if lista.vale(d):
            return lista
    return PRECIOS_2025


@dataclass(frozen=True)
class Repuesto:
    codigo: str
    nombre: str
    unidad: str
    costo_usd: float
    stock: dict[str, float]


@dataclass(frozen=True)
class Tarea:
    codigo: str
    nombre: str
    estandar: bool
    detiene: bool
    horas: float
    ejecutor: str                                   # "propio" | "contratista"
    repuestos: dict[str, tuple[tuple[str, float], ...]] = field(default_factory=dict)   # equipo -> ((código, cant),)
    equipos: frozenset[str] = frozenset()           # vacío: no estándar, no atada a un equipo


# Repuestos que lleva cada tarea no estándar en una TX-350 (CT-SVP-2025 §2.4: rodamientos USD 2.650, elastómero
# USD 150). El catálogo de la planta no los trae porque no son tareas del plan.
REPUESTOS_NO_ESTANDAR = {"T-B-ROD": (("TX-ROD-CIG", 1.0),), "T-B-ALI": (("ACO-ELAST-90", 1.0),)}


@dataclass
class CatalogoMateriales:
    repuestos: dict[str, Repuesto]
    lista_materiales: dict[str, frozenset[str]]
    tareas: dict[str, Tarea]

    # ------------------------------------------------------------------ construcción

    @classmethod
    def desde_materiales(cls, m) -> "CatalogoMateriales":
        """Desde `persistencia.catalogo.Materiales` (materiales.yaml validado) o el dict del YAML."""
        if isinstance(m, dict):
            from ..persistencia.catalogo import Materiales
            m = Materiales.model_validate(m)
        repuestos = {r.codigo: Repuesto(r.codigo, r.nombre, r.unidad, float(r.costo_usd), dict(r.stock))
                     for r in m.repuestos}
        tareas: dict[str, Tarea] = {}
        for estandar, lista in ((True, m.tareas_estandar), (False, m.tareas_no_estandar)):
            for t in lista:
                previa = tareas.get(t.codigo)
                reps = dict(previa.repuestos) if previa else {}
                for eq in t.equipos:
                    reps[eq] = tuple((r.codigo, float(r.cantidad)) for r in t.repuestos)
                equipos = (previa.equipos if previa else frozenset()) | frozenset(t.equipos)
                tareas[t.codigo] = Tarea(t.codigo, t.nombre, estandar, t.detiene, float(t.horas), t.ejecutor,
                                         reps, equipos)
        bom = {eq: frozenset(cs) for eq, cs in m.lista_materiales.items()}
        return cls(repuestos, bom, tareas)

    @classmethod
    def desde_filas(cls, repuestos: list[dict], tareas: list[dict]) -> "CatalogoMateriales":
        """Desde `RepoCatalogo.repuestos()` y `RepoCatalogo.tareas()` (lo que cargó la ingesta en PostgreSQL)."""
        reps = {r["codigo"]: Repuesto(r["codigo"], r["nombre"], r["unidad"], float(r["costo_usd"]),
                                      {k: float(v) for k, v in (r["stock"] or {}).items()}) for r in repuestos}
        bom: dict[str, set[str]] = {}
        for r in repuestos:
            for eq in r["equipos"] or []:
                bom.setdefault(eq, set()).add(r["codigo"])
        ts: dict[str, Tarea] = {}
        for t in tareas:
            equipos = frozenset(e for e in t["equipos"] if e != "*")
            por_equipo: dict[str, list[tuple[str, float]]] = {eq: [] for eq in equipos}
            for r in t["repuestos"] or []:
                por_equipo.setdefault(r["equipo"], []).append((r["codigo"], float(r["cantidad"])))
            ts[t["codigo"]] = Tarea(t["codigo"], t["nombre"], bool(t["estandar"]), bool(t["detiene"]),
                                    float(t["horas"]), t["ejecutor"],
                                    {eq: tuple(sorted(v)) for eq, v in por_equipo.items()}, equipos)
        return cls(reps, {eq: frozenset(v) for eq, v in bom.items()}, ts)

    # ------------------------------------------------------------------ consultas

    def es_estandar(self, tarea: str, equipo: str) -> bool:
        t = self.tareas.get(tarea)
        return bool(t and t.estandar and equipo in t.equipos)

    def detiene(self, tarea: str) -> bool:
        """Si la tarea detiene el equipo. Una tarea desconocida o NO-ESTANDAR se supone que sí (lo conservador)."""
        t = self.tareas.get(tarea)
        return True if t is None else t.detiene

    def ejecutor(self, tareas: list[str] | tuple[str, ...]) -> str:
        """'propio' o el nombre de la contratista si alguna tarea es de la contratista."""
        if any((t := self.tareas.get(x)) is not None and t.ejecutor == "contratista" for x in tareas):
            return CONTRATISTA
        return "propio"

    def repuestos_de(self, tarea: str, equipo: str) -> tuple[tuple[str, float], ...]:
        t = self.tareas.get(tarea)
        if t is not None and equipo in t.repuestos:
            return t.repuestos[equipo]
        return REPUESTOS_NO_ESTANDAR.get(tarea, ())

    def en_lista(self, codigo: str, equipo: str) -> bool:
        return codigo in self.lista_materiales.get(equipo, frozenset())

    def costo_repuestos(self, repuestos) -> float:
        return round(sum(self.repuestos[c].costo_usd * q for c, q in repuestos if c in self.repuestos), 2)

    def stock(self, codigo: str, almacen: str = "yacimiento") -> float:
        r = self.repuestos.get(codigo)
        return float(r.stock.get(almacen, 0.0)) if r else 0.0

    def nombre_tarea(self, codigo: str) -> str:
        t = self.tareas.get(codigo)
        return t.nombre if t else ("Tarea no estándar" if codigo == NO_ESTANDAR else codigo)


def costo_contratista(tareas, n_equipos: int = 1, lista: ListaPrecios = PRECIOS_2025) -> float:
    """Precio del contrato de las tareas de una orden (MBP-4 §12.3, regla 4: mano de obra de contratista)."""
    total = 0.0
    for t in tareas:
        item = lista.item_de_tarea(t)
        if item is not None:
            total += item.precio_usd * (n_equipos if item.unidad == "equipo" else 1)
    return round(total, 2)
