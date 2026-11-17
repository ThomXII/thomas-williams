"""Tools de la API de la planta (solo GET, en planta-lan): equipos, historial de sensores e historial de órdenes."""

from __future__ import annotations

import re
from collections import Counter
from datetime import date, datetime, time, timedelta
from typing import Annotated, Literal

from pydantic import AwareDatetime, Field, StringConstraints, model_validator

from ..dominio.texto import normalizar
from ..rag.corpus import expandir_abreviaturas
from ..rag.modelos import Tag
from .base import ErrorHerramienta, Estricto, Fuentes, con_reintentos, es_transitorio

Variable = Literal["presion_succion", "presion_descarga", "temperatura_aceite", "vibracion", "presion_diferencial",
                   "caudal"]
TipoEquipo = Literal["bomba", "filtro", "tanque", "caudalimetro"]
TareaCodigo = Annotated[str, StringConstraints(pattern=r"^[A-Z]+(-[A-Z]+)+$", max_length=12)]
CodigoFalla = Annotated[str, StringConstraints(pattern=r"^F(0[1-9]|10)$")]
MAX_VENTANA = timedelta(days=45)


# ---------------------------------------------------------------------- equipos de planta


class ConsultaEquipos(Estricto):
    """Equipos de PIA-3 con sus nombres informales, sensores y límites de alarma (`GET /api/planta`)."""

    equipo: Tag | None = Field(default=None, description="Un equipo; sin equipo, todos")
    tipo: TipoEquipo | None = None
    incluir_sensores: bool = True


class SensorPlanta(Estricto):
    variable: str
    unidad: str
    alarma_alta: float | None
    alarma_baja: float | None
    disparo: float | None


class EquipoPlanta(Estricto):
    tag: str
    tipo: str
    descripcion: str
    fabricante: str | None
    modelo: str | None
    nombres: list[str]
    manometro_local_unidad: str | None
    rol_inicial: str | None = Field(description="Rol al arrancar la planta (no el estado actual)")
    sensores: list[SensorPlanta]


class EquiposPlanta(Estricto):
    planta: str | None
    equipos: list[EquipoPlanta]
    fuente: str = "GET /api/planta"


async def equipos_planta(f: Fuentes, c: ConsultaEquipos) -> EquiposPlanta:
    p = await f.planta.planta()
    equipos = []
    for e in p.get("equipos", []):
        if (c.equipo and e["tag"] != c.equipo) or (c.tipo and e.get("tipo") != c.tipo):
            continue
        sensores = [SensorPlanta(variable=s["variable"], unidad=s["unidad"], alarma_alta=s.get("alarma_alta"),
                                 alarma_baja=s.get("alarma_baja"), disparo=s.get("disparo"))
                    for s in p.get("sensores", []) if s["tag"] == e["tag"]] if c.incluir_sensores else []
        equipos.append(EquipoPlanta(
            tag=e["tag"], tipo=e.get("tipo", ""), descripcion=e.get("descripcion", ""),
            fabricante=e.get("fabricante"), modelo=e.get("modelo"), nombres=list(e.get("nombres", [])),
            manometro_local_unidad=(e.get("manometro_local") or {}).get("unidad"), rol_inicial=e.get("rol_inicial"),
            sensores=sensores))
    if c.equipo and not equipos:
        raise ErrorHerramienta("no_encontrado", f"No hay un equipo {c.equipo} en la planta")
    return EquiposPlanta(planta=(p.get("planta") or {}).get("nombre"), equipos=equipos)


# ---------------------------------------------------------------------- historial de sensores


class ConsultaSensor(Estricto):
    """Historial de un sensor (una muestra por minuto, hasta 45 días), resumido y con su tendencia."""

    tag: Tag
    variable: Variable
    desde: AwareDatetime = Field(description="Inicio, con zona horaria (reloj de la planta)")
    hasta: AwareDatetime = Field(description="Fin, con zona horaria")
    max_puntos: int = Field(default=120, ge=10, le=1000,
                            description="Si hay más muestras, se agregan en intervalos (promedio, mínimo y máximo)")

    @model_validator(mode="after")
    def _ventana(self) -> "ConsultaSensor":
        if self.hasta <= self.desde:
            raise ValueError("hasta tiene que ser posterior a desde")
        if self.hasta - self.desde > MAX_VENTANA:
            raise ValueError("la ventana no puede superar 45 días (lo que guarda el historiador)")
        return self


class PuntoSensor(Estricto):
    ts: datetime
    valor: float = Field(description="Promedio del intervalo (o la muestra, si no se agregó)")
    minimo: float
    maximo: float
    n: int


class ResumenSensor(Estricto):
    n_muestras: int
    primero: float
    ultimo: float
    minimo: float
    maximo: float
    promedio: float
    pendiente_por_hora: float | None
    muestras_sobre_alarma_alta: int
    muestras_bajo_alarma_baja: int
    muestras_sobre_disparo: int


class HistorialSensor(Estricto):
    tag: str
    variable: str
    unidad: str
    alarma_alta: float | None
    alarma_baja: float | None
    disparo: float | None
    desde: datetime
    hasta: datetime
    fuente: Literal["historiador", "lecturas_locales"]
    agregado: bool
    resumen: ResumenSensor | None
    puntos: list[PuntoSensor]


def _pendiente(muestras: list[tuple[datetime, float]]) -> float | None:
    if len(muestras) < 2:
        return None
    t0 = muestras[0][0]
    xs = [(t - t0).total_seconds() / 3600 for t, _ in muestras]
    ys = [v for _, v in muestras]
    mx, my = sum(xs) / len(xs), sum(ys) / len(ys)
    den = sum((x - mx) ** 2 for x in xs)
    return round(sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / den, 4) if den else None


def _agregar(muestras: list[tuple[datetime, float]], max_puntos: int) -> list[PuntoSensor]:
    if len(muestras) <= max_puntos:
        return [PuntoSensor(ts=t, valor=v, minimo=v, maximo=v, n=1) for t, v in muestras]
    tamano = -(-len(muestras) // max_puntos)
    puntos = []
    for i in range(0, len(muestras), tamano):
        grupo = muestras[i:i + tamano]
        vals = [v for _, v in grupo]
        puntos.append(PuntoSensor(ts=grupo[0][0], valor=round(sum(vals) / len(vals), 4), minimo=min(vals),
                                  maximo=max(vals), n=len(vals)))
    return puntos


async def historial_sensor(f: Fuentes, c: ConsultaSensor) -> HistorialSensor:
    p = await f.planta.planta()
    sensor = next((s for s in p.get("sensores", []) if s["tag"] == c.tag and s["variable"] == c.variable), None)
    if sensor is None:
        raise ErrorHerramienta("no_encontrado", f"{c.tag} no tiene sensor de {c.variable}")
    fuente = "historiador"
    try:
        crudas = await con_reintentos(lambda: f.planta.historian(c.tag, c.variable, c.desde, c.hasta))
    except Exception as e:
        if f.lecturas is None or not es_transitorio(e):
            raise
        # El historiador no respondió: lo que llegó por MQTT a la base local.
        crudas = await f.lecturas.lecturas(c.tag, c.variable, c.desde, c.hasta, limite=MAX_VENTANA.days * 1440)
        fuente = "lecturas_locales"
    muestras = sorted((_ts(m["ts"]), float(m["valor"])) for m in crudas if m.get("valor") is not None)
    muestras = [(t, v) for t, v in muestras if c.desde <= t <= c.hasta]
    alta, baja, disparo = sensor.get("alarma_alta"), sensor.get("alarma_baja"), sensor.get("disparo")
    resumen = None
    if muestras:
        vals = [v for _, v in muestras]
        resumen = ResumenSensor(
            n_muestras=len(vals), primero=vals[0], ultimo=vals[-1], minimo=min(vals), maximo=max(vals),
            promedio=round(sum(vals) / len(vals), 4), pendiente_por_hora=_pendiente(muestras),
            muestras_sobre_alarma_alta=sum(v > alta for v in vals) if alta is not None else 0,
            muestras_bajo_alarma_baja=sum(v < baja for v in vals) if baja is not None else 0,
            muestras_sobre_disparo=sum(v >= disparo for v in vals) if disparo is not None else 0)
    return HistorialSensor(tag=c.tag, variable=c.variable, unidad=sensor["unidad"], alarma_alta=alta,
                           alarma_baja=baja, disparo=disparo, desde=c.desde, hasta=c.hasta, fuente=fuente,
                           agregado=len(muestras) > c.max_puntos, resumen=resumen,
                           puntos=_agregar(muestras, c.max_puntos))


def _ts(valor: str | datetime) -> datetime:
    return valor if isinstance(valor, datetime) else datetime.fromisoformat(valor)


# ---------------------------------------------------------------------- historial de órdenes


class ConsultaOrdenes(Estricto):
    """Órdenes de trabajo de PIA-3: dos años del archivo (texto libre de campo) más las del simulador."""

    equipo: Tag | None = None
    desde: date | None = None
    hasta: date | None = None
    tarea: TareaCodigo | None = Field(default=None, description="T-B-EMP, T-B-VAL, I-VIB…")
    codigo_falla: CodigoFalla | None = Field(default=None, description="F01-F10 (falta en casi la mitad)")
    texto: str | None = Field(default=None, min_length=3, max_length=100,
                              description="Palabras que tienen que aparecer en el aviso o el trabajo realizado")
    limite: int = Field(default=20, ge=1, le=100)
    mas_recientes_primero: bool = True

    @model_validator(mode="after")
    def _fechas(self) -> "ConsultaOrdenes":
        if self.desde and self.hasta and self.hasta < self.desde:
            raise ValueError("hasta no puede ser anterior a desde")
        return self


class RepuestoUsado(Estricto):
    codigo: str
    cantidad: float


class OrdenHistorial(Estricto):
    id: str
    cita: str = Field(description="Cómo se cita: 'historial OT-25-0026'")
    origen: str
    fecha: datetime | None
    fecha_cierre: datetime | None
    equipo: str
    tipo: str | None
    tareas: list[str]
    ejecutor: str | None
    aviso: str | None
    trabajo_realizado: str | None
    repuestos: list[RepuestoUsado]
    horas: float | None
    codigo_falla: str | None
    estado: str | None


class HistorialOrdenes(Estricto):
    total: int = Field(description="Órdenes que cumplen el filtro (antes del límite)")
    ordenes: list[OrdenHistorial]
    por_tarea: dict[str, int]
    por_codigo_falla: dict[str, int]
    sin_codigo_falla: int


def _texto_orden(o: dict) -> str:
    t = " ".join(str(o.get(k) or "") for k in ("aviso", "trabajo_realizado", "descripcion"))
    return normalizar(f"{t} {expandir_abreviaturas(t)}")


def _coincide(texto: str, consulta: str) -> bool:
    palabras = [p[:5] for p in re.findall(r"[a-z0-9]+", normalizar(consulta)) if len(p) >= 3]
    return all(re.search(rf"\b{re.escape(p)}", texto) for p in palabras)


async def historial_ordenes(f: Fuentes, c: ConsultaOrdenes) -> HistorialOrdenes:
    desde = datetime.combine(c.desde, time.min) if c.desde else None
    hasta = datetime.combine(c.hasta, time.max) if c.hasta else None
    crudas = await f.planta.historial_ordenes(c.equipo, desde, hasta)
    ordenes = []
    for o in crudas:
        fecha = _ts(o["fecha"]) if o.get("fecha") else (_ts(o["fecha_aviso"]) if o.get("fecha_aviso") else None)
        if c.equipo and o.get("equipo") != c.equipo:
            continue
        if fecha and ((c.desde and fecha.date() < c.desde) or (c.hasta and fecha.date() > c.hasta)):
            continue
        if c.tarea and c.tarea not in (o.get("tareas") or []):
            continue
        if c.codigo_falla and o.get("codigo_falla") != c.codigo_falla:
            continue
        if c.texto and not _coincide(_texto_orden(o), c.texto):
            continue
        ordenes.append(OrdenHistorial(
            id=o["id"], cita=f"historial {o['id']}", origen=o.get("origen") or "archivo", fecha=fecha,
            fecha_cierre=_ts(o["fecha_cierre"]) if o.get("fecha_cierre") else None, equipo=o.get("equipo", ""),
            tipo=o.get("tipo"), tareas=list(o.get("tareas") or []), ejecutor=o.get("ejecutor"),
            aviso=o.get("aviso"), trabajo_realizado=o.get("trabajo_realizado") or o.get("descripcion"),
            repuestos=[RepuestoUsado(codigo=r["codigo"], cantidad=float(r["cantidad"]))
                       for r in o.get("repuestos") or []],
            horas=float(o["horas"]) if o.get("horas") is not None else None, codigo_falla=o.get("codigo_falla"),
            estado=o.get("estado")))
    ordenes.sort(key=lambda o: o.fecha.isoformat() if o.fecha else "", reverse=c.mas_recientes_primero)
    return HistorialOrdenes(
        total=len(ordenes), ordenes=ordenes[:c.limite],
        por_tarea=dict(Counter(t for o in ordenes for t in o.tareas).most_common()),
        por_codigo_falla=dict(Counter(o.codigo_falla for o in ordenes if o.codigo_falla).most_common()),
        sin_codigo_falla=sum(o.codigo_falla is None for o in ordenes))
