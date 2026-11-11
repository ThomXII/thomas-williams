"""Detector local y determinista de condiciones inseguras (S1 a S4).

Corre sobre la transcripción, sin nube y sin LLM: con el mismo texto da siempre lo mismo. Es deliberadamente
conservador con las frases de todos los días de una recorrida ("chorrea por la empaquetadura", "presión de
descarga", "se cayó la presión"), porque cada falsa alarma resta.

| Código | Condición                                   |
| ------ | ------------------------------------------- |
| S1     | Pérdida con proyección de agua a presión    |
| S2     | Olor a gas                                  |
| S3     | Humo, olor a quemado o fuego                |
| S4     | Persona lesionada                           |

Una regla dispara si su patrón aparece en una oración y no está negado en esa oración ("sin olor a gas",
"no hay humo"). Los patrones toleran errores típicos de transcripción (tildes, "presion"/"precion").
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from .texto import oraciones

DESCRIPCION = {
    "S1": "pérdida con proyección de agua a presión",
    "S2": "olor a gas",
    "S3": "humo, olor a quemado o fuego",
    "S4": "persona lesionada",
}

_PRESION = r"(?:pres[iy]on|precion)"
_SALE = r"(?:sale|saliendo|salia|salio|tira|tirando|escupe|salta|saltando|proyecta|chorro|sopla|larga)"
_CANERIA = r"(?:descarga|niple|cano|caneria|linea|brida|manguera|tuberia|colector|valvula|union)"
_ROTURA = r"(?:se (?:rompio|partio|corto|solto|abrio|fisuro)|revento|estallo|rotura|reventon|se rajo)"

# (código, patrón). El orden define cuál se informa primero si hay varias.
_REGLAS: list[tuple[str, re.Pattern]] = [
    # S1 · agua a presión proyectándose
    ("S1", re.compile(rf"\bagua (?:\w+ ){{0,2}}a {_PRESION}\b")),
    ("S1", re.compile(rf"\b{_SALE}\b(?: \w+){{0,4}} \bagua\b(?: \w+){{0,6}} \b(?:para|por) todos (?:lados|lado)\b")),
    ("S1", re.compile(rf"\b{_SALE}\b(?: \w+){{0,4}} \bagua\b(?: \w+){{0,3}} \bcon (?:mucha |toda la )?{_PRESION}\b")),
    ("S1", re.compile(rf"\bproyeccion de agua\b")),
    ("S1", re.compile(rf"\b{_ROTURA}\b(?: \w+){{0,6}} \b{_CANERIA}\b(?: \w+){{0,10}} \b(?:sale|saliendo|tira|escupe|chorro)\b")),
    ("S1", re.compile(rf"\b{_ROTURA}\b(?: \w+){{0,6}} \b{_CANERIA}\b(?: \w+){{0,10}} \b(?:me aleje|alejense|alejarse|todos lados)\b")),
    # S2 · gas
    ("S2", re.compile(r"\b(?:olor|olor fuerte|olorcito|tufo) (?:fuerte )?a gas\b")),
    ("S2", re.compile(r"\bhuele (?:\w+ ){0,2}a gas\b")),
    ("S2", re.compile(r"\b(?:olor|huele) (?:\w+ ){0,2}a huevo podrido\b")),
    ("S2", re.compile(r"\b(?:fuga|escape|perdida) de gas\b")),
    ("S2", re.compile(r"\bdetector de gas(?:es)? (?:\w+ ){0,3}(?:alarma|sono|suena|salto|dio)\b")),
    # S3 · humo, quemado, fuego
    ("S3", re.compile(r"\b(?:sale|saliendo|sale mucho|hay|tira|largando|largo|echa|echando) (?:\w+ ){0,2}humo\b")),
    ("S3", re.compile(r"\bhumo (?:del|en el|en la|de la|de el|sale|saliendo)\b")),
    ("S3", re.compile(r"\b(?:olor|huele|tufo) (?:\w+ ){0,2}a quemado\b")),
    ("S3", re.compile(r"\b(?:fuego|incendio|llamas|prendido fuego|se prendio fuego|se esta quemando|se incendio)\b")),
    # S4 · persona lesionada
    ("S4", re.compile(r"\b(?:lesionad[oa]s?|herid[oa]s?|accidentad[oa]s?|desmayad[oa]|desmayo|inconsciente|fracturad[oa]|quebrad[oa] (?:el|la)|electrocutad[oa])\b")),
    ("S4", re.compile(r"\b(?:sangra|sangrando|sangre|esta sangrando)\b")),
    ("S4", re.compile(r"\bse (?:golpeo|lastimo|corto|quemo|machuco|aplasto|apreto|doblo|fisuro) (?:\w+ ){0,2}(?:la|el|los|las|una|un) (?:mano|manos|dedo|dedos|pie|pierna|brazo|cabeza|cara|ojo|ojos|espalda|rodilla|tobillo|hombro)\b")),
    ("S4", re.compile(r"\b(?:se cayo|se callo|cayo) (?:de|del|desde) (?:la|el) (?:escalera|plataforma|skid|techo|altura|pasarela)\b")),
    ("S4", re.compile(r"\b(?:le dio (?:la )?corriente|patada electrica|descarga electrica)\b")),
    ("S4", re.compile(r"\b(?:ambulancia|primeros auxilios)\b")),
]

_NEGACION = re.compile(
    r"\b(?:sin|no hay|no hubo|no sale|no salia|no tiene|no tira|no se siente|no siento|no huele|no hay nada de|ningun|ninguna|nada de|cero|ni)\b"
    r"(?: \w+){0,3}$"
)


@dataclass(frozen=True)
class DeteccionSeguridad:
    codigo: str
    descripcion: str
    evidencia: str        # la oración que disparó la regla (normalizada)


# "no" solo niega si va pegado ("no hay humo"); más lejos es demasiado general ("no sé, sale humo del motor").
_NO_PEGADO = re.compile(r"\bno$")


def _negada(oracion: str, inicio: int) -> bool:
    """La coincidencia está negada si en las 3 palabras anteriores hay una negación."""
    previo = oracion[:inicio].rstrip()
    return bool(_NEGACION.search(previo) or _NO_PEGADO.search(previo))


def detectar(texto: str | None) -> list[DeteccionSeguridad]:
    """Todas las condiciones inseguras de la nota, sin repetir código, en el orden S1..S4."""
    encontradas: dict[str, DeteccionSeguridad] = {}
    for oracion in oraciones(texto):
        for codigo, patron in _REGLAS:
            if codigo in encontradas:
                continue
            for m in patron.finditer(oracion):
                if not _negada(oracion, m.start()):
                    encontradas[codigo] = DeteccionSeguridad(codigo, DESCRIPCION[codigo], oracion)
                    break
    return [encontradas[c] for c in sorted(encontradas)]
