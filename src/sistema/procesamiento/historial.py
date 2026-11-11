"""Chequeos de cada lectura del parte, en código y sin LLM:

- Límites de alarma (`/api/planta`): la lectura, pasada a la unidad del sensor (kg/cm2), contra `alarma_alta` y
  `alarma_baja`. Es la misma regla que usa la planta; ningún modelo decide si algo está en alarma.
- Valor atípico: contra el historial de 45 días del sensor equivalente (`/api/historian`), con la ventana que
  termina en el `ts` de la nota (no en la hora de la máquina). Un valor fuera de [p1, p99] ± tolerancia es atípico y
  se le pide al operador que lo confirme en el mismo borrador (no es una pregunta aparte).
"""

from __future__ import annotations

import asyncio
import logging
import statistics
from datetime import datetime, timedelta

from ..dominio.equipos import CatalogoEquipos
from ..dominio.parte import Atipico, Fila
from ..dominio.variables import VARIABLES

log = logging.getLogger(__name__)

MUESTRAS_MINIMAS = 60


def alarma(fila: Fila, catalogo: CatalogoEquipos) -> str | None:
    var = VARIABLES.get(fila.variable)
    if fila.valor is None or var is None or var.sensor is None:
        return None
    lim = catalogo.limites.get((fila.tag, var.sensor))
    if not lim:
        return None
    v = fila.valor_base
    if lim.get("alarma_alta") is not None and v >= lim["alarma_alta"]:
        return "alta"
    if lim.get("alarma_baja") is not None and v <= lim["alarma_baja"]:
        return "baja"
    return None


def estadistica(valores: list[float], variable: str) -> Atipico | None:
    vals = [float(v) for v in valores if v is not None]
    if VARIABLES[variable].magnitud == "presion" and variable == "presion_descarga_local":
        vals = [v for v in vals if v > 5]          # bomba parada: no es su rango de marcha
    if len(vals) < MUESTRAS_MINIMAS:
        return None
    vals.sort()
    q = statistics.quantiles(vals, n=100, method="inclusive")
    return Atipico(mediana=statistics.median(vals), p01=q[0], p99=q[98], muestras=len(vals), unidad="kg/cm2"
                   if VARIABLES[variable].magnitud == "presion" else (VARIABLES[variable].unidad or ""))


def es_atipico(fila: Fila, est: Atipico | None) -> bool:
    if est is None or fila.valor is None:
        return False
    var = VARIABLES[fila.variable]
    tol = max(var.tolerancia, 0.03 * abs(est.mediana))
    v = fila.valor_base
    return v < est.p01 - tol or v > est.p99 + tol


class Historial:
    """Estadísticas del historiador por sensor, con caché (en reloj de la planta) para no bajar 45 días por nota."""

    def __init__(self, api, dias: int = 45, timeout_s: float = 15.0, vigencia: timedelta = timedelta(hours=6)):
        self.api, self.dias, self.timeout_s, self.vigencia = api, dias, timeout_s, vigencia
        self._cache: dict[tuple[str, str], tuple[datetime, Atipico | None]] = {}
        self.consultas = 0
        self.errores = 0

    async def estadistica(self, tag: str, variable: str, ts: datetime) -> Atipico | None:
        var = VARIABLES[variable]
        if var.sensor is None:
            return None
        clave = (tag, var.sensor)
        previo = self._cache.get(clave)
        if previo and abs(ts - previo[0]) < self.vigencia:
            return previo[1]
        self.consultas += 1
        try:
            datos = await asyncio.wait_for(
                self.api.historian(tag, var.sensor, desde=ts - timedelta(days=self.dias), hasta=ts), self.timeout_s)
        except Exception as e:  # noqa: BLE001 - sin historial el borrador sale igual, sin la marca de atípico
            self.errores += 1
            log.warning("Historial %s/%s no disponible: %s", tag, var.sensor, e)
            return None
        est = estadistica([d.get("valor") for d in datos or []], variable)
        self._cache[clave] = (ts, est)
        return est

    async def anotar(self, filas: list[Fila], ts: datetime, catalogo: CatalogoEquipos) -> list[Fila]:
        """Devuelve las filas con `alarma` y `atipico` calculados (solo las que tienen valor)."""
        async def una(f: Fila) -> Fila:
            if f.valor is None:
                return f.model_copy(update={"alarma": None, "atipico": None})
            est = await self.estadistica(f.tag, f.variable, ts)
            return f.model_copy(update={"alarma": alarma(f, catalogo),
                                        "atipico": est if es_atipico(f, est) else None})
        return list(await asyncio.gather(*(una(f) for f in filas)))
