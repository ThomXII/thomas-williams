"""Tools de PostgreSQL (conexión de solo lectura): inventario y stock de repuestos, catálogo de tareas."""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import Field, StringConstraints

from ..rag.modelos import Tag
from .base import ErrorHerramienta, Estricto, Fuentes
from .planta import TareaCodigo

CodigoRepuesto = Annotated[str, StringConstraints(pattern=r"^[A-Z0-9]+(-[A-Z0-9]+)+$", max_length=20)]
Almacen = Literal["yacimiento", "central"]


def _almacen(f: Fuentes):
    if f.almacen is None:
        raise ErrorHerramienta("no_disponible", "El catálogo de materiales no está configurado")
    return f.almacen


# ---------------------------------------------------------------------- inventario, stock y materiales


class ConsultaInventario(Estricto):
    """Repuestos con su costo y stock por almacén; por código o por la lista de materiales de un equipo."""

    codigos: list[CodigoRepuesto] | None = Field(default=None, min_length=1, max_length=20)
    equipo: Tag | None = Field(default=None, description="Solo los repuestos de la lista de materiales del equipo")
    almacen: Almacen | None = Field(default=None, description="Con solo_con_stock, el almacén que se mira")
    solo_con_stock: bool = False


class StockRepuesto(Estricto):
    codigo: str
    nombre: str
    unidad: str
    costo_usd: float
    stock_yacimiento: float
    stock_central: float
    total: float
    equipos: list[str] = Field(description="Equipos en cuya lista de materiales está")


class AlmacenInfo(Estricto):
    codigo: str
    descripcion: str
    demora_dias_min: int
    demora_dias_max: int


class Inventario(Estricto):
    repuestos: list[StockRepuesto]
    no_encontrados: list[str]
    almacenes: list[AlmacenInfo]
    fuente: str = "PostgreSQL (repuestos, stock_repuestos, lista_materiales)"
    nota: str = "Stock de referencia de materiales.yaml: todavía no descuenta reservas de órdenes (Entrega 2)."


async def inventario(f: Fuentes, c: ConsultaInventario) -> Inventario:
    a = _almacen(f)
    filas = await a.repuestos(list(c.codigos) if c.codigos else None, c.equipo)
    repuestos = []
    for r in filas:
        stock = r["stock"] or {}
        sy, sc = float(stock.get("yacimiento", 0)), float(stock.get("central", 0))
        mirado = {"yacimiento": sy, "central": sc}.get(c.almacen, sy + sc) if c.almacen else sy + sc
        if c.solo_con_stock and mirado <= 0:
            continue
        repuestos.append(StockRepuesto(codigo=r["codigo"], nombre=r["nombre"], unidad=r["unidad"],
                                       costo_usd=float(r["costo_usd"]), stock_yacimiento=sy, stock_central=sc,
                                       total=sy + sc, equipos=list(r["equipos"] or [])))
    encontrados = {r["codigo"] for r in filas}
    no_encontrados = [x for x in (c.codigos or []) if x not in encontrados]
    almacenes = [AlmacenInfo(**{k: x[k] for k in ("codigo", "descripcion", "demora_dias_min", "demora_dias_max")})
                 for x in await a.almacenes()]
    return Inventario(repuestos=repuestos, no_encontrados=no_encontrados, almacenes=almacenes)


# ---------------------------------------------------------------------- catálogo de tareas


class ConsultaTareas(Estricto):
    """Tareas del plan de mantenimiento: estándar (con sus repuestos) y no estándar."""

    equipo: Tag | None = Field(default=None, description="Las que se le pueden hacer a este equipo")
    codigo: TareaCodigo | None = None
    estandar: bool | None = None


class RepuestoTarea(Estricto):
    equipo: str
    codigo: str
    nombre: str
    cantidad: float
    costo_usd_unitario: float
    subtotal_usd: float


class TareaCatalogo(Estricto):
    codigo: str
    nombre: str
    estandar: bool
    equipos: list[str] = Field(description="'*' si no está atada a un equipo (no estándar)")
    detiene: bool
    horas: float
    ejecutor: Literal["propio", "contratista"]
    repuestos: list[RepuestoTarea]
    costo_repuestos_usd: dict[str, float] = Field(description="Costo de los repuestos por equipo")


class CatalogoTareas(Estricto):
    tareas: list[TareaCatalogo]
    fuente: str = "PostgreSQL (tareas_catalogo, tareas_repuestos)"


async def catalogo_tareas(f: Fuentes, c: ConsultaTareas) -> CatalogoTareas:
    filas = await _almacen(f).tareas(c.equipo, c.codigo, c.estandar)
    if c.codigo and not filas:
        raise ErrorHerramienta("no_encontrado", f"No hay una tarea {c.codigo}"
                                                + (f" para {c.equipo}" if c.equipo else ""))
    tareas = []
    for t in filas:
        repuestos = [RepuestoTarea(equipo=r["equipo"], codigo=r["codigo"], nombre=r["nombre"],
                                   cantidad=float(r["cantidad"]), costo_usd_unitario=float(r["costo_usd_unitario"]),
                                   subtotal_usd=round(float(r["cantidad"]) * float(r["costo_usd_unitario"]), 2))
                     for r in t["repuestos"] if not c.equipo or r["equipo"] == c.equipo]
        repuestos.sort(key=lambda r: (r.equipo, r.codigo))
        costos: dict[str, float] = {}
        for r in repuestos:
            costos[r.equipo] = round(costos.get(r.equipo, 0.0) + r.subtotal_usd, 2)
        equipos = [e for e in t["equipos"] if not c.equipo or e in (c.equipo, "*")]
        tareas.append(TareaCatalogo(codigo=t["codigo"], nombre=t["nombre"], estandar=t["estandar"],
                                    equipos=equipos, detiene=t["detiene"], horas=float(t["horas"]),
                                    ejecutor=t["ejecutor"], repuestos=repuestos, costo_repuestos_usd=costos))
    return CatalogoTareas(tareas=tareas)
