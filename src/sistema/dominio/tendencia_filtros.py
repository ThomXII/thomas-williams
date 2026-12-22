"""Colmatación acelerada de un filtro, antes de la alarma (FC-48 Rev. 3 §7.1, §7.3 y §4.2).

La alarma alta del diferencial (1,5 kg/cm²) avisa cuando ya hay que cambiar los cartuchos. Pero el FC-48 pide seguir la
tendencia de la ΔP **corregida por caudal** y programar el cambio con tiempo para tener los cartuchos en el almacén
de la planta: lo que está en el central tarda de 3 a 5 días (MBP-4 §14.1). Si los cartuchos se tapan mucho más rápido
que su vida típica (25 a 35 días el primario, 40 a 50 el secundario), es colmatación acelerada y se escala ya.

- ΔP corregida = ΔP medida × (2.400 / caudal actual)² (FC48-3 §7.1); el caudal es el del colector (FT-401).
- Pendiente de la ΔP corregida en las últimas horas (mínimos cuadrados), solo desde el último salto (un cambio de
  cartuchos o un bypass no es una tendencia).
- No depende del ritmo de muestreo: con la planta acelerada llega una lectura cada 15 min (24 en 6 h) en vez de una
  cada 5. Alcanza con pocas muestras si cubren 3 h, pero a la pendiente se le descuenta su error estándar: con
  pocas lecturas o mucho ruido hace falta una suba más clara.
- Escala si la pendiente es varias veces la de la vida típica y, a ese ritmo, llega al valor de cambio antes de que
  pueda llegar un pedido al central.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

CAUDAL_DISENO = 2400.0          # m³/d (FC48-3 §7.1, caudal programado de PIA-3)
DP_NUEVO = 0.30                 # kg/cm², cartuchos nuevos al caudal de diseño (FC48-3 §3.2)
DP_CAMBIO = 1.50                # alarma alta: cambio de cartuchos (FC48-3 §3.2)
VIDA_TIPICA_DIAS = {"F-201A": 30.0, "F-201B": 45.0}       # FC48-3 §7.3 (mitad del rango)
FACTOR_ACELERADA = 3.0          # pendiente ≥ 3 veces la de la vida típica
PENDIENTE_MINIMA = 0.004        # kg/cm² por hora: debajo de esto es ruido
HORIZONTE_H = 120.0             # 5 días: lo que tarda en llegar un pedido del central (MBP-4 §14.1)
VENTANA = timedelta(hours=6)
SPAN_MINIMO = timedelta(hours=3)
MUESTRAS_MINIMAS = 12           # 3 h a una lectura cada 15 min
SALTO = 0.08                    # kg/cm² entre dos muestras seguidas: cambio de cartuchos, bypass o arranque
CAUDAL_MINIMO = 600.0           # con menos caudal (bombas paradas) la corrección no tiene sentido


def dp_corregido(dp: float | None, caudal: float | None) -> float | None:
    if dp is None or caudal is None or caudal < CAUDAL_MINIMO:
        return None
    return dp * (CAUDAL_DISENO / caudal) ** 2


@dataclass
class Tendencia:
    pendiente_por_hora: float
    normal_por_hora: float
    dp_corregido: float
    horas_a_cambio: float | None
    muestras: int
    desde: datetime
    hasta: datetime
    error_pendiente: float = 0.0             # error estándar de la pendiente (kg/cm² por hora)

    @property
    def acelerada(self) -> bool:
        return self.pendiente_por_hora - self.error_pendiente >= max(PENDIENTE_MINIMA, FACTOR_ACELERADA * self.normal_por_hora)

    @property
    def escalar(self) -> bool:
        return self.acelerada and self.horas_a_cambio is not None and self.horas_a_cambio <= HORIZONTE_H

    def a_dict(self) -> dict:
        return {"pendiente_corregida_por_hora": round(self.pendiente_por_hora, 4),
                "error_pendiente_por_hora": round(self.error_pendiente, 4),
                "pendiente_vida_tipica_por_hora": round(self.normal_por_hora, 4),
                "dp_corregido": round(self.dp_corregido, 3),
                "horas_a_cambio": round(self.horas_a_cambio, 1) if self.horas_a_cambio is not None else None,
                "muestras": self.muestras, "desde": self.desde.isoformat(), "hasta": self.hasta.isoformat()}


def evaluar(tag: str, dp: list[tuple[datetime, float]], caudal: list[tuple[datetime, float]],
            hasta: datetime) -> Tendencia | None:
    """`dp` y `caudal`: series (ts, valor) de la memoria local. Devuelve la tendencia o None si no alcanzan los datos."""
    vida = VIDA_TIPICA_DIAS.get(tag)
    if vida is None or not dp or not caudal:
        return None
    caudales = sorted(caudal)
    puntos: list[tuple[datetime, float]] = []
    j = 0
    for t, v in sorted(dp):
        if t < hasta - VENTANA or t > hasta:
            continue
        while j + 1 < len(caudales) and abs(caudales[j + 1][0] - t) <= abs(caudales[j][0] - t):
            j += 1
        if abs(caudales[j][0] - t) > timedelta(minutes=10):
            continue
        c = dp_corregido(v, caudales[j][1])
        if c is not None:
            puntos.append((t, c))
    # Solo desde el último salto: un cambio de cartuchos o un bypass no es colmatación.
    inicio = 0
    for i in range(1, len(puntos)):
        if abs(puntos[i][1] - puntos[i - 1][1]) > SALTO:
            inicio = i
    puntos = puntos[inicio:]
    if len(puntos) < MUESTRAS_MINIMAS or puntos[-1][0] - puntos[0][0] < SPAN_MINIMO:
        return None
    t0 = puntos[0][0]
    xs = [(t - t0).total_seconds() / 3600 for t, _ in puntos]
    ys = [v for _, v in puntos]
    mx, my = sum(xs) / len(xs), sum(ys) / len(ys)
    den = sum((x - mx) ** 2 for x in xs)
    if not den:
        return None
    pendiente = sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / den
    actual = my + pendiente * (xs[-1] - mx)
    residuos = sum((y - my - pendiente * (x - mx)) ** 2 for x, y in zip(xs, ys))
    error = (residuos / (len(xs) - 2) / den) ** 0.5
    normal = (DP_CAMBIO - DP_NUEVO) / (vida * 24)
    horas = (DP_CAMBIO - actual) / pendiente if pendiente > 0 else None
    if horas is not None and horas < 0:
        horas = 0.0
    return Tendencia(pendiente, normal, actual, horas, len(puntos), puntos[0][0], puntos[-1][0], error)
