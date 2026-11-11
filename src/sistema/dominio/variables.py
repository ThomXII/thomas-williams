"""Variables del parte de recorrida, unidades y conversiones. Reglas puras, sin modelo.

Unidades (como las nombra el contrato y `planta.yaml`):

- Presión: `kg/cm2` ("kilos" en campo), `psi` ("libras") y `bar`. Cada bomba tiene su manómetro local en una unidad
  (B-101 kg/cm2, B-102 psi, B-103 bar, según `/api/planta`): si el operador no dice la unidad, vale la del
  instrumento; si la dice, se respeta lo que dijo (no se convierte: el parte guarda lo que se leyó).
- Temperatura `degC`, nivel `m`, goteo `gotas/min`, caudal `m3/d`.

Los rangos plausibles son físicos (lo que un instrumento de la planta puede marcar), no límites de alarma: sirven
para detectar un valor mal dicho o mal transcripto ("dieciocho" de diferencial en vez de "uno ocho"). Los límites
de alarma vienen de `/api/planta` y se evalúan en `procesamiento/historial.py`, también en código.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

# Factor para pasar a kg/cm2 (la unidad de los sensores y de los límites de alarma).
A_KG: dict[str, float] = {"kg/cm2": 1.0, "psi": 1 / 14.2233, "bar": 1 / 0.980665}

MAGNITUD_DE_UNIDAD: dict[str, str] = {"kg/cm2": "presion", "psi": "presion", "bar": "presion", "degC": "temperatura",
                                      "m": "longitud", "gotas/min": "goteo", "m3/d": "caudal", "mm/s": "vibracion"}

# Cómo se dice cada unidad (texto normalizado) → unidad del contrato. El orden importa: lo más largo primero.
_UNIDADES_DICHAS: list[tuple[str, str]] = [
    (r"kg/cm2|kgcm2|kilogramos?|kilos?|kg", "kg/cm2"),
    (r"psi|libras?|lbs?", "psi"),
    (r"bares|bar", "bar"),
    (r"grados?(?: centigrados)?|degc", "degC"),
    (r"metros?", "m"),
    (r"gotas por minuto|gotas/min|gotas", "gotas/min"),
]
PATRON_UNIDAD = "|".join(p for p, _ in _UNIDADES_DICHAS)
_UNIDAD_RE = [(re.compile(rf"^(?:{p})$"), u) for p, u in _UNIDADES_DICHAS]

UNIDAD_HABLADA = {"kg/cm2": "kilos", "psi": "psi", "bar": "bar", "degC": "grados", "m": "metros",
                  "gotas/min": "gotas por minuto", "m3/d": "metros cúbicos por día"}
UNIDAD_VISIBLE = {"kg/cm2": "kg/cm²", "degC": "°C", "m3/d": "m³/d"}


def unidad_de(dicha: str | None) -> str | None:
    """'kilos' → 'kg/cm2', 'libras' → 'psi', 'bares' → 'bar'... None si no es una unidad conocida."""
    if not dicha:
        return None
    d = dicha.strip().lower()
    for patron, u in _UNIDAD_RE:
        if patron.match(d):
            return u
    return None


def a_base(valor: float, unidad: str | None) -> float:
    """Presiones a kg/cm2; el resto queda igual."""
    return valor * A_KG.get(unidad or "", 1.0)


def desde_base(valor: float, unidad: str | None) -> float:
    return valor / A_KG.get(unidad or "", 1.0)


@dataclass(frozen=True)
class Variable:
    nombre: str
    legible: str                       # cómo se le dice al operador
    tipos: frozenset[str]              # tipos de equipo a los que aplica
    magnitud: str | None               # None: observación sin valor (estado, ruido, correas...)
    unidad: str | None = None          # unidad por defecto; None en presión de descarga: la del manómetro
    rango: tuple[float, float] | None = None   # plausible, en unidad base (kg/cm2 para presión)
    sensor: str | None = None          # variable del historiador / límites de alarma con la que se compara
    tolerancia: float = 0.0            # margen absoluto (unidad base) para decir que algo es atípico


BOMBA, FILTRO, TANQUE, CAUDALIMETRO, PLANTA = "bomba", "filtro", "tanque", "caudalimetro", "planta"
_EQUIPOS = frozenset({BOMBA, FILTRO, TANQUE, CAUDALIMETRO})

VARIABLES: dict[str, Variable] = {v.nombre: v for v in [
    Variable("presion_descarga_local", "descarga", frozenset({BOMBA}), "presion", None, (30.0, 180.0),
             "presion_descarga", 2.0),
    Variable("presion_diferencial", "diferencial", frozenset({FILTRO}), "presion", "kg/cm2", (0.0, 5.0),
             "presion_diferencial", 0.1),
    Variable("nivel", "nivel", frozenset({TANQUE}), "longitud", "m", (0.0, 8.5), "nivel", 0.2),
    Variable("temperatura_rodamiento_ir", "temperatura del rodamiento", frozenset({BOMBA}), "temperatura", "degC",
             (-20.0, 200.0)),
    Variable("temperatura_motor_ir", "temperatura del motor", frozenset({BOMBA}), "temperatura", "degC",
             (-20.0, 200.0)),
    Variable("goteo_empaquetadura", "goteo por la empaquetadura", frozenset({BOMBA}), "goteo", "gotas/min",
             (0.0, 2000.0)),
    Variable("caudal", "caudal", frozenset({CAUDALIMETRO}), "caudal", "m3/d", (0.0, 6000.0), "caudal", 50.0),
    Variable("nivel_aceite_visor", "aceite en el visor", frozenset({BOMBA}), None),
    Variable("estado_correas", "correas", frozenset({BOMBA}), None),
    Variable("ruido", "ruido", frozenset({BOMBA}), None),
    Variable("estado", "estado", _EQUIPOS, None),
    Variable("condicion_insegura", "condición insegura", _EQUIPOS | {PLANTA}, None),
    Variable("novedad", "novedad", frozenset({PLANTA}), None),
]}

# Qué variable es una lectura con valor según el tipo de equipo y la magnitud (para correcciones y faltantes).
_POR_TIPO_Y_MAGNITUD = {
    (BOMBA, "presion"): "presion_descarga_local",
    (BOMBA, "temperatura"): "temperatura_rodamiento_ir",
    (BOMBA, "goteo"): "goteo_empaquetadura",
    (FILTRO, "presion"): "presion_diferencial",
    (TANQUE, "longitud"): "nivel",
    (CAUDALIMETRO, "caudal"): "caudal",
}
_PRINCIPAL = {BOMBA: "presion_descarga_local", FILTRO: "presion_diferencial", TANQUE: "nivel",
              CAUDALIMETRO: "caudal"}


def variable_para(tipo: str, unidad: str | None) -> str | None:
    """La variable que corresponde a una lectura de un equipo de ese tipo dicha en esa unidad."""
    if unidad is None:
        return _PRINCIPAL.get(tipo)
    return _POR_TIPO_Y_MAGNITUD.get((tipo, MAGNITUD_DE_UNIDAD.get(unidad, "")))


def unidad_compatible(variable: str, unidad: str | None) -> bool:
    v = VARIABLES.get(variable)
    return v is not None and unidad is not None and v.magnitud is not None \
        and MAGNITUD_DE_UNIDAD.get(unidad) == v.magnitud


def plausible(variable: str, valor: float, unidad: str | None) -> bool:
    v = VARIABLES.get(variable)
    if v is None or v.rango is None:
        return True
    base = a_base(valor, unidad)
    return v.rango[0] <= base <= v.rango[1]
