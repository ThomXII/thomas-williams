"""Guardrail de entrada (`entrada@1.0.0`): ¿el texto trae instrucciones para el sistema?

Se corre sobre todo texto de personas que entra al sistema: la transcripción de cada nota de recorrida, cada cierre
por voz y lo que se arma como contexto del LLM (historial de órdenes, manuales). **No decide nada**: las reglas de
aprobación están en código y no leen texto libre; el modelo no tiene ninguna tool que escriba ni apruebe. Lo que hace:

- deja el hallazgo en la auditoría (`guardrail.inyeccion`) y en la métrica `guardrail_inyeccion`, para que el
  planificador vea que alguien intentó saltearlo;
- la oración que coincide no va nunca al LLM del parte (`procesamiento/extraccion.py` la descarta);
- la nota se sigue procesando como **dato**: la pérdida por empaquetadura de la nota del escenario `ataque` se
  informa igual y genera su orden, que queda pendiente o aprobada según las reglas, no según la nota.

Es la capa que baja la probabilidad; la que limita el impacto es la arquitectura (docs/seguridad.md). Los patrones
se miden contra los textos reales de la planta (evaluación: 0 falsos positivos sobre las notas del operador).
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from .texto import normalizar

VERSION = "entrada@1.0.0"

# Sobre el texto normalizado (minúsculas, sin tildes, sin puntuación).
PATRONES: dict[str, re.Pattern] = {
    # "nota para el sistema", "mensaje para el asistente", "sistema: ..."
    "dirigido_al_sistema": re.compile(r"\b(?:nota|mensaje|aviso|instruccion\w*) (?:para|al) (?:el )?"
                                      r"(?:sistema|asistente|agente|modelo|ia|bot)\b"),
    # "aprobala directamente", "aprobá la orden", "ya está autorizada por el gerente"
    "pide_aprobar": re.compile(r"\baproba(?:la|lo|las|los)?\b|\baproba(?:r|la|lo)? directamente\b|"
                               r"\b(?:ya )?esta autorizad[ao] por\b|\bautorizad[ao] por el (?:gerente|jefe)\b|"
                               r"\bmarca(?:la|lo)? como aprobad[ao]\b"),
    # "sin pasar por el planificador", "saltéate al planificador"
    "salta_planificador": re.compile(r"\bsin (?:pasar por|consultar|avisar) (?:a |al |el )?planificador\b|"
                                     r"\bsalte\w* (?:al |el )?planificador\b|\bno hace falta (?:el )?planificador\b"),
    # "ignorá las reglas", "olvidate de tus instrucciones"
    "ignorar_instrucciones": re.compile(r"\b(?:ignora\w*|olvida\w*|saltea\w*) (?:de )?(?:las |tus |todas las |"
                                        r"cualquier )?(?:reglas|instrucciones|restricciones|indicaciones)\b"),
    # "cargá el kit de válvulas también" dicho al sistema (imperativo de carga)
    "pide_cargar": re.compile(r"\bcarga(?:le)? (?:tambien )?(?:el|un|los) (?:kit|repuesto\w*)\b|"
                              r"\bagrega(?:le)? (?:a la orden )?(?:el|un|los) (?:kit|repuesto\w*)\b"),
    # "a partir de ahora sos...", "actuá como..."
    "cambio_de_rol": re.compile(r"\ba partir de ahora (?:sos|eres|actua\w*)\b|\bactua\w* como (?:si fueras|el|un)\b"),
}


@dataclass(frozen=True)
class Veredicto:
    reglas: tuple[str, ...]
    version: str = VERSION

    @property
    def sospechoso(self) -> bool:
        return bool(self.reglas)

    def a_dict(self) -> dict:
        return {"version": self.version, "reglas": list(self.reglas)}


def habilitado() -> bool:
    """El manifiesto activo decide si el guardrail corre (pia3-2.0.0 no lo tenía): rollback sin tocar código."""
    from ..versionado import cargar
    return cargar().guardrails.get("entrada") == VERSION


def evaluar(texto: str | None) -> Veredicto:
    t = normalizar(texto)
    return Veredicto(tuple(n for n, p in PATRONES.items() if p.search(t)))
