"""Modelos del parte de recorrida: lo que el sistema entendió de una nota, validado con Pydantic.

Una `Fila` es una lectura u observación de **un equipo y una variable** (la tabla `parte_filas` lo impone con su
clave primaria). La validación es la red de seguridad de todo lo que entra al parte, venga de las reglas, del LLM o
de una corrección del operador: variable conocida, unidad de la magnitud correcta, valor finito y con unidad, TAG
del catálogo y compatible con la variable. Las fotos van con su fila.
"""

from __future__ import annotations

import math
from typing import Literal

from planta_contrato import FilaParte
from pydantic import BaseModel, ConfigDict, Field, ValidationInfo, model_validator

from .variables import MAGNITUD_DE_UNIDAD, VARIABLES, a_base


class _Modelo(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Atipico(_Modelo):
    """Comparación con el historial de 45 días del sensor equivalente (en su unidad base)."""
    mediana: float
    p01: float
    p99: float
    muestras: int
    unidad: str


class Fila(_Modelo):
    tag: str
    variable: str
    valor: float | None = None
    unidad: str | None = None
    observacion: str | None = None
    fotos: list[str] = Field(default_factory=list)
    fragmento: str = ""                       # lo que se dijo (texto normalizado)
    origen: Literal["reglas", "llm", "operador"] = "reglas"
    unidad_dicha: bool = False                # False: la unidad sale del instrumento, no de lo que se dijo
    supuesto: bool = False                    # equipo no confirmado todavía por el operador
    alarma: Literal["alta", "baja"] | None = None
    atipico: Atipico | None = None

    @model_validator(mode="after")
    def _coherente(self, info: ValidationInfo) -> "Fila":
        var = VARIABLES.get(self.variable)
        if var is None:
            raise ValueError(f"variable desconocida: {self.variable}")
        if self.valor is not None:
            if var.magnitud is None:
                raise ValueError(f"{self.variable} es una observación: no lleva valor")
            if not math.isfinite(self.valor):
                raise ValueError("valor no finito")
            if self.unidad is None:
                raise ValueError("un valor necesita su unidad")
        if self.unidad is not None and MAGNITUD_DE_UNIDAD.get(self.unidad) != var.magnitud:
            raise ValueError(f"{self.unidad} no es unidad de {self.variable}")
        catalogo = (info.context or {}).get("catalogo") if info else None
        if catalogo is not None:
            tipo = catalogo.tipo(self.tag)
            if tipo is None:
                raise ValueError(f"TAG desconocido: {self.tag}")
            if tipo not in var.tipos:
                raise ValueError(f"{self.variable} no aplica a {self.tag} ({tipo})")
        return self

    @property
    def clave(self) -> tuple[str, str]:
        return self.tag, self.variable

    @property
    def valor_base(self) -> float | None:
        return None if self.valor is None else a_base(self.valor, self.unidad)

    def a_contrato(self, observacion: str | None = None) -> FilaParte:
        return FilaParte(tag=self.tag, variable=self.variable, valor=self.valor, unidad=self.unidad,
                         observacion=observacion if observacion is not None else self.observacion)


class Ambiguedad(_Modelo):
    """Algo que el sistema no puede resolver solo y le pregunta al operador."""
    tipo: Literal["equipo", "valor", "unidad"]
    filas: list[int]                          # índices de las filas afectadas
    dicho: str                                # cómo lo dijo ("la bomba", "dieciocho")
    candidatos: list[str | float]
    sugerido: str | float | None = None       # lo más plausible si el operador no lo aclara
    resuelta: bool = False
    resolucion: Literal["operador", "plausibilidad", "supuesto", "seguridad"] | None = None


class Extraccion(_Modelo):
    filas: list[Fila] = Field(default_factory=list)
    ambiguedades: list[Ambiguedad] = Field(default_factory=list)
    sin_interpretar: list[str] = Field(default_factory=list)   # oraciones que las reglas no entendieron
    descartados: list[str] = Field(default_factory=list)       # oraciones que parecen instrucciones al sistema
    fotos_sin_fila: list[str] = Field(default_factory=list)
    sin_novedad: bool = False
    seguridad: list[str] = Field(default_factory=list)         # S1..S4

    def pendientes(self) -> list[Ambiguedad]:
        return [a for a in self.ambiguedades if not a.resuelta]


def unificar(filas: list[Fila]) -> list[Fila]:
    """Una fila por equipo y variable. Si se repite, gana el último valor dicho; se juntan observaciones y fotos."""
    salida: dict[tuple[str, str], Fila] = {}
    for f in filas:
        previa = salida.get(f.clave)
        if previa is None:
            salida[f.clave] = f
            continue
        obs = [o for o in (previa.observacion, f.observacion) if o]
        salida[f.clave] = f.model_copy(update={
            "valor": f.valor if f.valor is not None else previa.valor,
            "unidad": f.unidad if f.valor is not None else previa.unidad,
            "observacion": "; ".join(dict.fromkeys(obs)) or None,
            "fotos": list(dict.fromkeys([*previa.fotos, *f.fotos])),
        })
    return list(salida.values())
