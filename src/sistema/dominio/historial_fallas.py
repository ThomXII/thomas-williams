"""Patrones del historial de órdenes que cambian la causa probable (MBP-4 §6.14).

El historial (`/api/historial-ordenes?equipo=`) es texto libre de campo, con abreviaturas, errores de tipeo y el
código de falla sin cargar en casi la mitad. Se lee con expresiones tolerantes sobre el texto normalizado (sin tildes,
con las abreviaturas expandidas) y con las tareas, que sí vienen bien. Los cinco patrones del anexo:

| Patrón | Síntoma actual | Lo que dice el historial | Causa y acción |
| --- | --- | --- | --- |
| acople | vibración (sin golpeteo) | vibración que siguió después de cambiar válvulas, o acople desalineado | F06: T-B-ALI |
| émbolo | goteo de empaquetadura | empaquetadura que dura semanas o émbolo rayado | F01 con émbolo: T-B-EMP + NO-ESTANDAR |
| cartucho roto | válvulas gastadas | válvulas gastadas en otra bomba hace pocos días | F08 en el F-201B: T-F-CAR |
| filtro primario | cavitación | cavitación que era el filtro A tapado | F09: T-F-CAR en el F-201A |
| retén del piñón | aceite bajo | reposiciones de aceite seguidas o retén del piñón | F04 con retén: T-B-ACE + NO-ESTANDAR |
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from .materiales import NO_ESTANDAR
from .texto import normalizar


@dataclass
class Patron:
    nombre: str
    falla: str
    puntos: float
    evidencia: str
    citas: list[str] = field(default_factory=list)
    accion: list[str] = field(default_factory=list)          # tareas si el patrón define la acción
    accion_equipo: str | None = None                          # si la acción va en otro equipo


_ACOPLE = re.compile(r"\bacop|desalin|alinea|elastom")
# "sigue vibrando despues de cambiar valvulas", "otra vez vibra la uno": vibración que vuelve.
_VIBRA_VUELVE = re.compile(r"(?:sigue|vuelve|otra vez|de nuevo)\b.{0,30}\bvibr|\bvibr\w*.{0,40}despues de cambiar")
_EMBOLO = re.compile(r"\bembol\w*\b.{0,40}(?:raya|rayad|surco|marca)|(?:raya|rayad|surco)\w*.{0,30}\bembol")
_RETEN = re.compile(r"\bret[eé]n\b|\bpi[nñ]on\b")
_CAVITA = re.compile(r"cavit|piedra")
_FILTRO_A = re.compile(r"\bfa\b|primario|f-?201a|filtro a\b")


def _texto(o: dict) -> str:
    from ..rag.corpus import expandir_abreviaturas
    t = " ".join(str(o.get(k) or "") for k in ("aviso", "trabajo_realizado", "descripcion"))
    return normalizar(f"{t} {expandir_abreviaturas(t)}")


def _fecha(o: dict) -> datetime | None:
    v = o.get("fecha") or o.get("fecha_aviso")
    if isinstance(v, datetime):
        return v
    try:
        return datetime.fromisoformat(str(v)) if v else None
    except ValueError:
        return None


def _cita(o: dict) -> str:
    return o.get("cita") or f"historial {o.get('id')}"


def _recientes(historial: list[dict], dias: float, ref: datetime | None) -> list[dict]:
    fechas = [f for o in historial if (f := _fecha(o))]
    if not fechas:
        return []
    ref = ref or max(fechas)
    return [o for o in historial if (f := _fecha(o)) and ref - timedelta(days=dias) <= f <= ref]


def buscar_patrones(s, historial: list[dict], recientes: list[dict], ahora: datetime | None = None) -> list[Patron]:
    """`s`: `diagnostico.Sintomas`. `historial`: órdenes del equipo. `recientes`: diagnósticos de este sistema en
    otros equipos ({equipo, codigo, ts})."""
    if s.tipo_equipo != "bomba":
        return []
    patrones: list[Patron] = []
    propios = [o for o in historial if o.get("equipo") in (None, s.equipo)]
    textos = [(o, _texto(o)) for o in propios]

    vibra = s.alarmas.get("vibracion") == "alta" or s.obs("vibra") is not None
    golpeteo = s.obs("golpeteo") is not None
    if vibra and not golpeteo and s.obs("rodamiento") is None:
        acople = [o for o, t in textos if _ACOPLE.search(t) or ("T-B-ALI" in (o.get("tareas") or []))]
        vib_valv = [o for o, t in textos if _VIBRA_VUELVE.search(t)]
        if acople or vib_valv:
            ordenes = (acople + vib_valv)[:4]
            patrones.append(Patron(
                "acople", "F06", 3.0,
                f"{s.equipo} ya tuvo vibración que no se fue cambiando válvulas y era el acople "
                f"({', '.join(_cita(o) for o in ordenes)})", [_cita(o) for o in ordenes]))

    goteo = s.obs("empaquetadura", "gotea", "goteo", "pierde") is not None or \
        s.alarmas.get("goteo_empaquetadura") == "alta"
    if goteo:
        # Dos cambios en pocos meses es lo normal (F01 es la falla más frecuente): hace falta el émbolo rayado en el
        # texto de campo o tres cambios en 90 días.
        emp = [o for o in _recientes(propios, 90, ahora) if "T-B-EMP" in (o.get("tareas") or [])]
        rayado = [o for o, t in textos if _EMBOLO.search(t)]
        if len(emp) >= 3 or rayado:
            ordenes = (rayado or emp)[:4]
            patrones.append(Patron(
                "embolo", "F01", 1.0,
                f"la empaquetadura de {s.equipo} dura semanas: émbolo rayado, no se resuelve solo con el kit "
                f"({', '.join(_cita(o) for o in ordenes)}; MBP-4 §6.3)", [_cita(o) for o in ordenes],
                accion=["T-B-EMP", NO_ESTANDAR]))

    if golpeteo:
        otras = [r for r in recientes if r.get("equipo") != s.equipo and r.get("codigo") == "F02"
                 and (ahora is None or r.get("ts") is None or ahora - r["ts"] <= timedelta(days=7))]
        if otras:
            patrones.append(Patron(
                "cartucho_roto", "F08", 2.0,
                f"válvulas gastadas en {s.equipo} y en {', '.join(sorted({r['equipo'] for r in otras}))} en pocos "
                "días: sospechar de un cartucho roto en el F-201B que deja pasar sólidos (MBP-4 §6.4 y §6.10)",
                ["MBP-4 §6.10"], accion=["T-F-CAR"], accion_equipo="F-201B"))

    if s.obs("piedras", "cavit") or s.alarmas.get("presion_succion") == "baja":
        cav = [o for o, t in textos if _CAVITA.search(t) and _FILTRO_A.search(t)]
        if cav:
            patrones.append(Patron(
                "filtro_primario", "F09", 1.0,
                f"la cavitación de {s.equipo} ya fue el filtro primario colmatado ({', '.join(_cita(o) for o in cav[:3])})",
                [_cita(o) for o in cav[:3]], accion=["T-F-CAR"], accion_equipo="F-201A"))

    if s.obs("aceite bajo", "nivel de aceite", "falta aceite", "visor") or s.alarmas.get("temperatura_aceite") == "alta":
        ace = [o for o in _recientes(propios, 60, ahora) if "T-B-ACE" in (o.get("tareas") or [])]
        reten = [o for o, t in textos if _RETEN.search(t)]
        if len(ace) >= 3 or reten:
            ordenes = (reten or ace)[:4]
            patrones.append(Patron(
                "reten_pinon", "F04", 1.0,
                f"{s.equipo} consume aceite: reposiciones seguidas, pierde por el retén del piñón "
                f"({', '.join(_cita(o) for o in ordenes)})", [_cita(o) for o in ordenes],
                accion=["T-B-ACE", NO_ESTANDAR]))
    return patrones


# ------------------------------------------------------------------------------------------------ falla de una orden

# Tarea → falla que resuelve (docs/fallas.md del repo oficial). Las de inspección no dicen la falla por sí solas.
FALLA_DE_TAREA = {"T-B-EMP": "F01", "T-B-VAL": "F02", "T-B-ROD": "F03", "T-B-ACE": "F04", "T-B-COR": "F05",
                  "T-B-ALI": "F06", "T-F-CAR": "F07", "T-I-CAL": "F10"}
_ROTO = re.compile(r"\broto\b|\brotura\b|\bpartid|\b(?:fuera|salido) del asiento|\bsin filtrar\b|"
                   r"\bcayo\b.{0,30}diferencial|diferencial.{0,30}\b(?:cayo|bajo de golpe)")
_VIBRA_SIGUE = re.compile(r"\bvibr\w*.{0,20}\b(?:sigue|no se fue)")   # cambió válvulas y siguió vibrando
_RODAMIENTO = re.compile(r"\brodamient|\bcigu?en")


def inferir_falla(o: dict) -> str | None:
    """La falla real de una orden del historial cuando `codigo_falla` no está cargado (casi la mitad).

    Primero la tarea (que viene bien); el texto libre corrige los casos que la tarea no distingue: el cartucho roto
    (F08) y la cavitación (F09) que se resolvieron cambiando cartuchos, el acople (F06) detrás de una vibración o de
    un cambio de válvulas, y el rodamiento (F03) detrás de una inspección de vibraciones. Se mide contra
    `historial_verdad.json` en la evaluación (`evaluacion/evaluar.py`)."""
    t = _texto(o)
    tareas = list(o.get("tareas") or [])
    if "T-F-CAR" in tareas:
        if _ROTO.search(t):
            return "F08"
        if _CAVITA.search(t):
            return "F09"
        return "F07"
    if _ACOPLE.search(t) or _VIBRA_VUELVE.search(t) or _VIBRA_SIGUE.search(t):
        return "F06"
    for tarea in tareas:
        if tarea in FALLA_DE_TAREA:
            return FALLA_DE_TAREA[tarea]
    if _CAVITA.search(t):
        return "F09"
    if _RODAMIENTO.search(t):
        return "F03"
    if _RETEN.search(t) or "aceite" in t:
        return "F04"
    return None
