"""Qué quiso decir el operador en la tablet (`RespuestaOperador.texto`): reglas deterministas, el LLM solo si no
alcanzan (ver `llm/tareas.py`).

- A una **pregunta** contesta eligiendo ("Era la uno.", "Ninguna de esas, era la tres.") o con un valor o una unidad
  ("uno coma ocho", "en psi").
- A un **borrador** confirma ("Sí, confirmo.") o corrige como se habla en campo:
  "La uno estaba en ciento quince kilos, no en ciento doce." · "Eso de mil seiscientos cuarenta era de la dos, no de
  la uno." · "Lo de la dos es en psi, no en kilos." · "Te faltó el pulmón, que estaba en cinco coma dos metros." ·
  "Lo de la uno no lo dije." Cada corrección se aplica sobre las filas y el resultado se vuelve a validar.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Literal

from ..dominio.equipos import CatalogoEquipos
from ..dominio.numeros import numeros_en
from ..dominio.parte import Ambiguedad, Fila, unificar
from ..dominio.variables import (
    MAGNITUD_DE_UNIDAD,
    PATRON_UNIDAD,
    VARIABLES,
    a_base,
    plausible,
    unidad_compatible,
    unidad_de,
    variable_para,
)
from .extraccion import ExtractorReglas

_E = r"<eq:(?P<{n}>[^>]+)>"
_NUM = r"<n:(?P<{n}>-?[\d.]+)>"
_UN = rf"(?:\s*(?P<{{n}}>{PATRON_UNIDAD})\b)?"


def _e(n: str) -> str:
    return _E.format(n=n)


def _num(n: str) -> str:
    return _NUM.format(n=n)


def _un(n: str) -> str:
    return _UN.format(n=n)


_VERBO = r"(?:estaba|esta|era|es|son|estaban|marcaba|marca|dio|daba|tenia|tiene)"
_CORRECCIONES: list[tuple[str, re.Pattern]] = [
    ("equipo", re.compile(rf"\beso de {_num('v')}{_un('u')}\s+(?:era|es)\s+de\s+{_e('a')},?\s+no\s+de\s+{_e('b')}")),
    ("unidad", re.compile(rf"\blo de {_e('t')}\s+(?:es|era|esta|estaba)\s+en\s+(?P<u>{PATRON_UNIDAD}),?\s+"
                          rf"no\s+en\s+(?P<u2>{PATRON_UNIDAD})")),
    ("falta", re.compile(rf"\b(?:te )?falt(?:o|a) {_e('t')},?\s+que\s+{_VERBO}\s+(?:en\s+)?{_num('v')}{_un('u')}")),
    ("sobra", re.compile(rf"\blo de {_e('t')}\s+no lo (?:dije|nombre|mencione)")),
    ("valor", re.compile(rf"{_e('t')}\s+{_VERBO}\s+(?:en\s+)?{_num('v')}{_un('u')}"
                         rf"(?:\s*,?\s*no\s+(?:en\s+)?{_num('v2')}{_un('u2')})?")),
]
# Último recurso cuando la respuesta empieza con "no": "No, la uno ciento quince".
_VALOR_SUELTO = re.compile(rf"{_e('t')},?\s+(?:en\s+)?{_num('v')}{_un('u')}")
_CONFIRMA = re.compile(r"\b(?:si|confirmo|confirmado|correcto|esta bien|perfecto|asi es|dale|de acuerdo|ok|okey|"
                       r"exacto|joya)\b")
_NIEGA = re.compile(r"^\W*no\b")
_MAS = re.compile(r"\bhay mas cosas\b|\brevisalo todo\b|\bfaltan mas\b")


@dataclass
class Interpretacion:
    tipo: Literal["confirma", "corrige", "responde", "no_entendido"]
    filas: list[Fila] | None = None
    cambios: list[dict] = field(default_factory=list)
    eleccion: str | float | None = None
    mas_problemas: bool = False
    origen: Literal["reglas", "llm"] = "reglas"

    def resumen(self) -> dict:
        return {"tipo": self.tipo, "cambios": self.cambios, "eleccion": self.eleccion,
                "mas_problemas": self.mas_problemas, "origen": self.origen}


def _cerca(a: float | None, b: float | None, ua: str | None = None, ub: str | None = None) -> bool:
    if a is None or b is None:
        return False
    a, b = a_base(a, ua), a_base(b, ub)
    return abs(a - b) <= max(0.051, abs(b) * 0.015)


class InterpreteRespuestas:
    def __init__(self, catalogo: CatalogoEquipos):
        self.cat = catalogo
        self.ext = ExtractorReglas(catalogo)

    # ------------------------------------------------------------------ preguntas

    def eleccion(self, texto: str, amb: Ambiguedad) -> Interpretacion:
        marcado = self.ext.preparar(texto)
        if amb.tipo == "equipo":
            dichos = [t for t in self.cat.mencionados(texto) if t != "PLANTA"]
            elegido = next((t for t in dichos if t in amb.candidatos), None)
            if elegido is None and dichos:
                # "Ninguna de esas, era la tres": se acepta si es del mismo tipo que los candidatos.
                tipos = {self.cat.tipo(c) for c in amb.candidatos}
                elegido = next((t for t in dichos if self.cat.tipo(t) in tipos), None)
            return Interpretacion("responde", eleccion=elegido) if elegido else Interpretacion("no_entendido")
        if amb.tipo == "valor":
            numeros = numeros_en(marcado)
            elegido = next((float(c) for n in numeros for c in amb.candidatos if _cerca(n, float(c))), None)
            if elegido is None and numeros:
                elegido = numeros[-1]
            return Interpretacion("responde", eleccion=elegido) if elegido is not None \
                else Interpretacion("no_entendido")
        unidades = [unidad_de(m.group()) for m in re.finditer(rf"\b(?:{PATRON_UNIDAD})\b", marcado)]
        elegido = next((u for u in unidades if u in amb.candidatos), None)
        return Interpretacion("responde", eleccion=elegido) if elegido else Interpretacion("no_entendido")

    # ------------------------------------------------------------------ borradores

    def es_repregunta(self, texto: str) -> bool:
        """El operador contestó con otra pregunta ("¿Confirmar qué?") y no nombró ni un equipo ni un número: no hay
        ninguna corrección que sacar de ahí, tampoco para el LLM."""
        return "?" in texto and not numeros_en(self.ext.preparar(texto)) and not self.cat.mencionados(texto)

    def sobre_borrador(self, texto: str, filas: list[Fila]) -> Interpretacion:
        marcado = self.ext.preparar(texto)
        filas = [f.model_copy() for f in filas]
        cambios: list[dict] = []
        tocadas: set[tuple[str, str]] = set()
        ocupado: list[tuple[int, int]] = []

        for tipo, patron in _CORRECCIONES:
            for m in patron.finditer(marcado):
                if any(a < m.end() and m.start() < b for a, b in ocupado):
                    continue
                cambio = self._aplicar(tipo, m.groupdict(), filas, tocadas)
                if cambio:
                    ocupado.append((m.start(), m.end()))
                    cambios.append(cambio)
        if not cambios and _NIEGA.search(marcado):
            for m in _VALOR_SUELTO.finditer(marcado):
                cambio = self._aplicar("valor", m.groupdict(), filas, tocadas)
                if cambio:
                    cambios.append(cambio)

        mas = bool(_MAS.search(marcado))
        if cambios:
            return Interpretacion("corrige", filas=unificar(filas), cambios=cambios, mas_problemas=mas)
        if not _NIEGA.search(marcado) and _CONFIRMA.search(marcado):
            return Interpretacion("confirma")
        return Interpretacion("no_entendido", mas_problemas=mas)

    def _aplicar(self, tipo: str, g: dict, filas: list[Fila], tocadas: set) -> dict | None:
        u = unidad_de(g.get("u")) if g.get("u") else None
        if tipo == "valor":
            return self.cambiar_valor(filas, g["t"], float(g["v"]), u,
                                      float(g["v2"]) if g.get("v2") else None, tocadas)
        if tipo == "equipo":
            return self.cambiar_equipo(filas, float(g["v"]), u, g["a"], g["b"], tocadas)
        if tipo == "unidad":
            return self.cambiar_unidad(filas, g["t"], unidad_de(g["u"]), unidad_de(g["u2"]), tocadas)
        if tipo == "falta":
            return self.agregar(filas, g["t"], float(g["v"]), u, tocadas)
        if tipo == "sobra":
            return self.quitar(filas, g["t"], tocadas)
        return None

    # Operaciones (las usa también la interpretación con LLM). Todas dejan filas válidas o no cambian nada.

    def _nueva(self, tag: str, valor: float, unidad: str | None) -> Fila | None:
        tipo = self.cat.tipo(tag)
        variable = variable_para(tipo or "", unidad)
        if variable is None:
            return None
        unidad = unidad or self.ext.unidad_instrumento(tag, variable)
        return Fila(tag=tag, variable=variable, valor=valor, unidad=unidad, origen="operador", unidad_dicha=True,
                    fragmento="corrección del operador")

    def cambiar_valor(self, filas: list[Fila], tag: str, valor: float, unidad: str | None, anterior: float | None,
                      tocadas: set) -> dict | None:
        candidatas = [i for i, f in enumerate(filas) if f.tag == tag and f.valor is not None
                      and (unidad is None or unidad_compatible(f.variable, unidad))]
        if anterior is not None:
            exactas = [i for i in candidatas if _cerca(filas[i].valor, anterior)]
            candidatas = exactas or candidatas
        if not candidatas:
            # Sin lectura de ese equipo en el borrador: es un faltante.
            return self.agregar(filas, tag, valor, unidad, tocadas)
        i = candidatas[0]
        nueva = filas[i].model_copy(update={"valor": valor, "unidad": unidad or filas[i].unidad,
                                            "origen": "operador", "supuesto": False,
                                            "unidad_dicha": filas[i].unidad_dicha or unidad is not None})
        Fila.model_validate(nueva.model_dump())
        filas[i] = nueva
        tocadas.add(nueva.clave)
        return {"op": "valor", "tag": tag, "variable": nueva.variable, "valor": valor, "unidad": nueva.unidad}

    def cambiar_equipo(self, filas: list[Fila], valor: float, unidad: str | None, a: str, b: str,
                       tocadas: set) -> dict | None:
        i = next((i for i, f in enumerate(filas) if f.tag == b and _cerca(f.valor, valor)), None)
        if i is None:
            i = next((i for i, f in enumerate(filas) if _cerca(f.valor, valor) and f.tag != a), None)
        if i is None:
            return self.agregar(filas, a, valor, unidad, tocadas)
        f = filas[i]
        variable = f.variable if self.cat.tipo(a) in VARIABLES[f.variable].tipos \
            else variable_para(self.cat.tipo(a) or "", unidad or f.unidad)
        if variable is None:
            return None
        if any(g.clave == (a, variable) and _cerca(g.valor, valor, g.unidad, f.unidad) for g in filas):
            # "a" ya tiene esa lectura con ese valor (dos equipos que marcan lo mismo): no se le saca a "b".
            tocadas.add((a, variable))
            return {"op": "equipo", "de": b, "a": a, "variable": variable, "valor": valor, "ya_estaba": True}
        nueva = f.model_copy(update={"tag": a, "variable": variable, "origen": "operador", "supuesto": False,
                                     "unidad": unidad or f.unidad})
        Fila.model_validate(nueva.model_dump())
        # Si "a" ya tenía esa variable, la fila movida la reemplaza.
        filas[:] = [g for j, g in enumerate(filas) if j == i or g.clave != nueva.clave]
        filas[filas.index(f)] = nueva
        tocadas.add(nueva.clave)
        return {"op": "equipo", "de": b, "a": a, "variable": variable, "valor": f.valor}

    def cambiar_unidad(self, filas: list[Fila], tag: str, unidad: str | None, anterior: str | None,
                       tocadas: set) -> dict | None:
        if unidad is None:
            return None
        hechos = []
        for i, f in enumerate(filas):
            if f.tag == tag and f.valor is not None and unidad_compatible(f.variable, unidad) \
                    and (anterior is None or f.unidad == anterior or MAGNITUD_DE_UNIDAD.get(f.unidad) ==
                         MAGNITUD_DE_UNIDAD.get(unidad)):
                filas[i] = f.model_copy(update={"unidad": unidad, "unidad_dicha": True, "origen": "operador"})
                tocadas.add(f.clave)
                hechos.append(f.variable)
        return {"op": "unidad", "tag": tag, "unidad": unidad, "variables": hechos} if hechos else None

    def agregar(self, filas: list[Fila], tag: str, valor: float, unidad: str | None, tocadas: set) -> dict | None:
        tipo = self.cat.tipo(tag)
        if tipo is None:
            return None
        variable = variable_para(tipo, unidad)
        if variable is None:
            return None
        # Si ya hay una fila sin valor de esa variable (p. ej. "gotea por la empaquetadura"), se completa esa.
        i = next((i for i, f in enumerate(filas) if f.clave == (tag, variable)), None)
        unidad = unidad or self.ext.unidad_instrumento(tag, variable)
        if i is not None:
            nueva = filas[i].model_copy(update={"valor": valor, "unidad": unidad, "origen": "operador",
                                                "unidad_dicha": True})
            Fila.model_validate(nueva.model_dump())
            filas[i] = nueva
        else:
            nueva = self._nueva(tag, valor, unidad)
            if nueva is None:
                return None
            filas.append(nueva)
        tocadas.add(nueva.clave)
        return {"op": "agregar", "tag": tag, "variable": variable, "valor": valor, "unidad": unidad}

    def quitar(self, filas: list[Fila], tag: str, tocadas: set) -> dict | None:
        quitadas = [f.variable for f in filas if f.tag == tag and f.valor is not None and f.clave not in tocadas]
        if not quitadas:
            return None
        filas[:] = [f for f in filas if not (f.tag == tag and f.valor is not None and f.clave not in tocadas)]
        return {"op": "quitar", "tag": tag, "variables": quitadas}

    def valor_plausible(self, fila: Fila) -> bool:
        return fila.valor is None or plausible(fila.variable, fila.valor, fila.unidad)
