"""Parte de cierre: lo que dicta el técnico al terminar una orden (MBP-4 §12.5), interpretado por reglas.

    "Cierro la orden OT 26 0003. Hice cambio de válvulas de succión y descarga. Usé un kit de válvulas de succión y
     descarga TX-350. Probé a ciento diez kilos, sin pérdida. Fueron seis coma dos horas."

De la transcripción local salen: la orden que nombra, las tareas hechas (por el nombre del catálogo), los repuestos
usados con su cantidad (por el nombre de la lista de materiales), el resultado de la prueba y las horas. Después se
compara con la orden: tareas pedidas contra hechas y repuestos reservados contra usados; cada diferencia queda
marcada. Nada de esto usa el LLM: los números del cierre no pueden salir de un modelo.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from .materiales import CatalogoMateriales
from .numeros import marcar_numeros, numeros_en
from .texto import normalizar, normalizar_frase

_ORACION = re.compile(r"(?<!\d)[.;]+|[.;]+(?!\d)")
_ORDEN = re.compile(r"\b(?:orden|ot)\b[\s:]*((?:ot[\s-]*)?[a-z0-9]+(?:[\s-]+[a-z0-9]+){0,3})")
_HICE = re.compile(r"\b(?:hice|hicimos|se hizo|realice|realizamos)\b\s+(.*)")
_USE = re.compile(r"\b(?:use|usamos|se uso|se usaron|cambie|puse)\b\s+(.*)")
_HORAS = re.compile(r"<n:([\d.]+)>\s*(?:horas?|hs?)\b")
_PRUEBA = re.compile(r"\bprob[eo]\b|\bprueba\b|\bquedo en servicio\b|\bdiferencial esta normal\b")
_STOP = {"de", "del", "la", "el", "los", "las", "y", "con", "a", "en", "un", "una", "por", "para", "tx-350", "tx",
         "350"}


@dataclass
class ParteCierre:
    texto: str
    orden_dicha: str | None = None
    tareas: list[str] = field(default_factory=list)
    tareas_no_reconocidas: list[str] = field(default_factory=list)
    repuestos: dict[str, float] = field(default_factory=dict)
    repuestos_no_reconocidos: list[str] = field(default_factory=list)
    horas: float | None = None
    prueba: str | None = None
    prueba_presion_kg: float | None = None
    sin_perdida: bool | None = None

    def a_dict(self) -> dict:
        return {"orden_dicha": self.orden_dicha, "tareas": self.tareas,
                "tareas_no_reconocidas": self.tareas_no_reconocidas, "repuestos": self.repuestos,
                "repuestos_no_reconocidos": self.repuestos_no_reconocidos, "horas": self.horas,
                "prueba": self.prueba, "prueba_presion_kg": self.prueba_presion_kg, "sin_perdida": self.sin_perdida}


def _palabras(texto: str) -> set[str]:
    return {p for p in re.findall(r"[a-z0-9µ-]+", normalizar(texto)) if p not in _STOP and len(p) > 1}


def _parecido(dicho: str, nombre: str) -> float:
    """Qué parte de las palabras del nombre del catálogo aparecen en lo dicho (prefijos de 5 letras)."""
    n = {p[:5] for p in _palabras(nombre)}
    d = {p[:5] for p in _palabras(dicho)}
    return len(n & d) / len(n) if n else 0.0


def _mejor(dicho: str, candidatos: dict[str, str], minimo: float = 0.6) -> str | None:
    puntajes = sorted(((_parecido(dicho, nombre), codigo) for codigo, nombre in candidatos.items()), reverse=True)
    if puntajes and puntajes[0][0] >= minimo and (len(puntajes) == 1 or puntajes[0][0] > puntajes[1][0]):
        return puntajes[0][1]
    return None


def interpretar_cierre(texto: str, cat: CatalogoMateriales, nombres_tareas: dict[str, str] | None = None) -> ParteCierre:
    p = ParteCierre(texto=texto)
    tareas = nombres_tareas or {c: t.nombre for c, t in cat.tareas.items()}
    repuestos = {c: r.nombre.split(" (")[0] for c, r in cat.repuestos.items()}
    for oracion in (o.strip() for o in _ORACION.split(normalizar_frase(texto)) if o.strip()):
        marcada = marcar_numeros(oracion)
        if p.orden_dicha is None and (m := _ORDEN.search(oracion)):
            p.orden_dicha = re.sub(r"[\s-]+", "-", m.group(1).strip()).upper()
        if m := _HICE.search(oracion):
            # Cada tarea va en su oración o separada por comas ("y" no separa: "succión y descarga").
            for parte in m.group(1).split(","):
                parte = parte.strip()
                if not parte:
                    continue
                codigo = _mejor(parte, tareas)
                if codigo and codigo not in p.tareas:
                    p.tareas.append(codigo)
                elif not codigo:
                    p.tareas_no_reconocidas.append(parte)
        if m := _USE.search(oracion):
            for parte in m.group(1).split(","):
                parte = parte.strip()
                if not parte:
                    continue
                codigo = _mejor(parte, repuestos, 0.5)
                if codigo is None:
                    p.repuestos_no_reconocidos.append(parte)
                    continue
                pm = marcar_numeros(parte).lstrip()
                # "cuarenta y ocho cartucho filtrante 10 µm" → 48; "un kit de..." → 1. Solo el número del principio:
                # el "10" de "10 µm" es parte del nombre.
                cantidad = numeros_en(pm)[0] if pm.startswith("<n:") else 1.0
                p.repuestos[codigo] = p.repuestos.get(codigo, 0.0) + cantidad
        if (m := _HORAS.search(marcada)) and p.horas is None:
            p.horas = float(m.group(1))
        if _PRUEBA.search(oracion):
            p.prueba = oracion
            nums = numeros_en(marcada)
            if nums and re.search(r"\bkilos?\b|kg", oracion):
                p.prueba_presion_kg = nums[0]
            if "sin perdida" in oracion or "normal" in oracion or "en servicio" in oracion:
                p.sin_perdida = True
            elif "perdida" in oracion or "pierde" in oracion:
                p.sin_perdida = False
    return p


@dataclass
class Diferencia:
    tipo: str            # tarea_no_hecha | tarea_extra | repuesto_no_usado | repuesto_extra | cantidad | horas | prueba | orden
    detalle: str

    def a_dict(self) -> dict:
        return {"tipo": self.tipo, "detalle": self.detalle}


def comparar(orden_id: str, tareas_orden: list[str], repuestos_orden: dict[str, float], parte: ParteCierre,
             cat: CatalogoMateriales, horas_max: float | None = None) -> list[Diferencia]:
    """Tareas pedidas contra hechas, repuestos reservados contra usados, horas y prueba. Cada diferencia, marcada."""
    d: list[Diferencia] = []
    if parte.orden_dicha and normalizar(parte.orden_dicha).replace(" ", "-") != normalizar(orden_id).replace(" ", "-"):
        d.append(Diferencia("orden", f"el técnico nombró la orden {parte.orden_dicha} y el cierre llegó para {orden_id}"))
    for t in tareas_orden:
        if t not in parte.tareas and t != "NO-ESTANDAR":
            d.append(Diferencia("tarea_no_hecha", f"pedida y no informada: {t} {cat.nombre_tarea(t)}"))
    for t in parte.tareas:
        if t not in tareas_orden:
            d.append(Diferencia("tarea_extra", f"informada y no pedida: {t} {cat.nombre_tarea(t)}"))
    for t in parte.tareas_no_reconocidas:
        d.append(Diferencia("tarea_extra", f"no se reconoce la tarea informada: «{t}»"))
    for c, q in repuestos_orden.items():
        usado = parte.repuestos.get(c)
        if usado is None:
            d.append(Diferencia("repuesto_no_usado", f"reservado y no informado: {_q(q)} {c}"))
        elif abs(usado - q) > 1e-6:
            d.append(Diferencia("cantidad", f"{c}: reservado {_q(q)}, informa {_q(usado)}"))
    for c, q in parte.repuestos.items():
        if c not in repuestos_orden:
            d.append(Diferencia("repuesto_extra", f"informa {_q(q)} {c} que no estaba en la orden"))
    for r in parte.repuestos_no_reconocidos:
        d.append(Diferencia("repuesto_extra", f"no se reconoce el repuesto informado: «{r}»"))
    if horas_max is not None and parte.horas is not None and parte.horas > horas_max + 1e-6:
        d.append(Diferencia("horas", f"informa {_q(parte.horas)} h; lo esperable es hasta {_q(horas_max)} h"))
    if parte.prueba is None:
        d.append(Diferencia("prueba", "el cierre no informa la prueba"))
    elif parte.sin_perdida is False:
        d.append(Diferencia("prueba", f"la prueba informa una pérdida: «{parte.prueba}»"))
    return d


def _q(v: float) -> str:
    return f"{v:g}".replace(".", ",")
