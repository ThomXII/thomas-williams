"""Certificación de los trabajos de la contratista (CT-SVP-2025 Anexo IV).

El monto del habilita sale de **la orden y de la lista de precios** vigente a la fecha de inicio del trabajo, nunca
de lo que declara el cierre (CT-SVP-2025 §3.2):

1. Las tareas de la orden y su ítem en la lista vigente a la fecha de inicio (CT-SVP-2025 §1.2: un trabajo iniciado
   antes de 2025 se paga con CT-SVP-2022).
2. Precio cerrado: el precio del ítem. Por equipo: el precio por la cantidad de equipos medidos de la orden.
3. Por hora: la menor entre las horas del registro de ingreso y las declaradas.
4. Repuestos provistos por la contratista con autorización: costo de lista más 10 %. Sin autorización, no se pagan.
5. Lo declarado que no está en la orden no se suma. Movilización (SVP-06) solo en trabajos por hora (desde la 1.ª
   revisión del contrato); el recargo del 50 % solo si la operadora pidió el trabajo fuera de horario.

Si el cierre declara algo distinto de la orden, el trabajo queda **Observado** con cada diferencia como motivo
(CT-SVP-2025 §3.3); si no, **Certificado** con su habilita. La función es pura: `tests/test_certificacion.py` la valida
contra los doce casos de `cierres_ejemplo.json` (movilización mal cobrada, horas extra, lista de precios vieja,
repuestos no autorizados, horas de más).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime

from .materiales import CatalogoMateriales, ListaPrecios, lista_vigente

TOLERANCIA_USD = 1.0


@dataclass
class OrdenCertificable:
    orden_id: str
    equipo: str
    tareas: list[str]
    repuestos: dict[str, float]                       # autorizados en la orden (los provee la operadora)
    fecha_inicio: datetime
    equipos_medidos: int = 1
    repuestos_contratista: dict[str, float] = field(default_factory=dict)   # provistos por la contratista con permiso
    horas_autorizadas_extra: float = 0.0
    fuera_de_horario_pedido: bool = False


@dataclass
class CierreDeclarado:
    tareas: list[str]
    repuestos: dict[str, float]
    horas: float | None
    monto_declarado_usd: float | None = None
    horas_registro: float | None = None             # registro de ingreso y egreso de la planta, si se tiene
    horas_max_esperadas: float | None = None        # sin registro: lo que pudo haber durado (catálogo, reloj)


@dataclass
class LineaHabilita:
    item: str
    descripcion: str
    cantidad: float
    precio_usd: float

    @property
    def subtotal(self) -> float:
        return round(self.cantidad * self.precio_usd, 2)


@dataclass
class ResultadoCertificacion:
    estado: str                         # Certificada | Observada
    monto_usd: float
    lista: str
    cita: str
    lineas: list[LineaHabilita]
    diferencias: list[str]

    @property
    def motivo(self) -> str | None:
        return "; ".join(self.diferencias) if self.diferencias else None

    def a_dict(self) -> dict:
        return {"estado": self.estado, "monto_usd": self.monto_usd, "lista": self.lista, "cita": self.cita,
                "lineas": [{"item": x.item, "descripcion": x.descripcion, "cantidad": x.cantidad,
                            "precio_usd": x.precio_usd, "subtotal_usd": x.subtotal} for x in self.lineas],
                "diferencias": self.diferencias}


def monto_orden(o: OrdenCertificable, lista: ListaPrecios, cat: CatalogoMateriales | None,
                horas_pagables: float | None = None) -> tuple[float, list[LineaHabilita]]:
    lineas: list[LineaHabilita] = []
    for t in o.tareas:
        item = lista.item_de_tarea(t)
        if item is None:
            continue
        cantidad = float(o.equipos_medidos) if item.unidad == "equipo" else 1.0
        lineas.append(LineaHabilita(item.item, item.descripcion, cantidad, item.precio_usd))
    if o.horas_autorizadas_extra and (hora := lista.item("SVP-04")):
        horas = o.horas_autorizadas_extra if horas_pagables is None else min(o.horas_autorizadas_extra, horas_pagables)
        lineas.append(LineaHabilita(hora.item, hora.descripcion + " (autorizadas)", horas, hora.precio_usd))
    if cat is not None:
        for codigo, q in o.repuestos_contratista.items():
            if codigo in cat.repuestos:
                lineas.append(LineaHabilita(codigo, f"{cat.repuestos[codigo].nombre} (provisto, +10 %)", q,
                                            round(cat.repuestos[codigo].costo_usd * 1.1, 2)))
    return round(sum(x.subtotal for x in lineas), 2), lineas


def certificar(o: OrdenCertificable, c: CierreDeclarado, cat: CatalogoMateriales | None = None) -> ResultadoCertificacion:
    lista = lista_vigente(o.fecha_inicio)
    horas_pagables = None
    if c.horas is not None or c.horas_registro is not None:
        horas_pagables = min(h for h in (c.horas, c.horas_registro) if h is not None)
    monto, lineas = monto_orden(o, lista, cat, horas_pagables)
    dif: list[str] = []

    for t in c.tareas:
        if t not in o.tareas:
            dif.append(f"Declara {t}, que no está en la orden: no se paga.")
    for t in o.tareas:
        if c.tareas and t not in c.tareas:
            dif.append(f"No declara {t}, que estaba en la orden.")

    for codigo, q in c.repuestos.items():
        autorizado = o.repuestos.get(codigo, 0.0) + o.repuestos_contratista.get(codigo, 0.0)
        nombre = cat.repuestos[codigo].nombre if cat and codigo in cat.repuestos else codigo
        if autorizado == 0:
            dif.append(f"Declara {nombre} ({codigo}) que no estaba en la orden ni fue autorizado. No se paga y se "
                       "pide aclarar de dónde salió.")
        elif q > autorizado + 1e-6:
            veces = "el doble" if abs(q - 2 * autorizado) < 1e-6 else f"{q:g}"
            dif.append(f"Declara {veces} de {codigo} que lo autorizado ({autorizado:g}). El repuesto lo proveyó la "
                       "operadora: no se paga y se ajusta el stock.")

    incluidas = sum(i.horas_incluidas * (o.equipos_medidos if i.unidad == "equipo" else 1)
                    for t in o.tareas if (i := lista.item_de_tarea(t)) and i.horas_incluidas)
    if c.horas is not None and c.horas_registro is not None and c.horas > c.horas_registro + 0.05:
        extra = " Las horas sobre las incluidas no estaban autorizadas." if incluidas and c.horas > incluidas else ""
        dif.append(f"Declara {_h(c.horas)} h; el registro de ingreso da {_h(c.horas_registro)} h.{extra}")
    elif c.horas is not None and c.horas_max_esperadas is not None and c.horas > c.horas_max_esperadas + 0.05:
        dif.append(f"Declara {_h(c.horas)} h; el trabajo no pudo durar más de {_h(c.horas_max_esperadas)} h "
                   f"(desde la aprobación hasta el cierre y la duración de catálogo).")

    if c.monto_declarado_usd is not None and abs(c.monto_declarado_usd - monto) > TOLERANCIA_USD and not dif:
        dif.append(_explicar_monto(o, c, monto, lista, cat))
    estado = "Observada" if dif else "Certificada"
    return ResultadoCertificacion(estado, monto, lista.contrato, lista.cita, lineas, dif)


def _explicar_monto(o: OrdenCertificable, c: CierreDeclarado, monto: float, lista: ListaPrecios,
                    cat: CatalogoMateriales | None) -> str:
    from .materiales import LISTAS_PRECIOS
    declarado = c.monto_declarado_usd or 0.0
    resto = declarado - monto
    for otra in LISTAS_PRECIOS:
        if otra is not lista and abs(monto_orden(o, otra, cat)[0] - declarado) <= TOLERANCIA_USD:
            if lista.vigente_hasta and otra.vigente_desde and otra.vigente_desde >= lista.vigente_hasta:
                return (f"Cotiza con la lista vigente ({otra.contrato}) un trabajo iniciado en "
                        f"{o.fecha_inicio.year}, que se certifica con los precios de {lista.contrato}.")
            return f"Cotiza con la lista {otra.contrato}, que no vale a la fecha de inicio: corresponde {lista.contrato}."
    movil = lista.item("SVP-06")
    if movil and abs(resto - movil.precio_usd) <= TOLERANCIA_USD and not lista.movilizacion_en_cerrados:
        return ("Factura movilización (SVP-06), que solo corresponde a trabajos por hora. Los precios cerrados y "
                "por equipo la incluyen desde la 1.ª revisión del contrato.")
    if abs(declarado - monto * 1.5) <= TOLERANCIA_USD and not o.fuera_de_horario_pedido:
        return ("Aplica el recargo de 50 % por horas fuera de horario, pero el trabajo se hizo fuera de horario por "
                "decisión de la contratista.")
    return f"El monto declarado (USD {declarado:,.2f}) no es el de la orden y la lista de precios (USD {monto:,.2f})."


def _h(v: float) -> str:
    return f"{v:g}".replace(".", ",")
