"""Auditoría de cada decisión: quién decidió qué, con qué entrada, con qué regla o modelo y qué salió.

No es telemetría: **no se muestrea**, es solo de agregado (en PostgreSQL un trigger rechaza UPDATE y DELETE sobre
`auditoria`) y no se purga con la memoria. Lo que se audita:

| Acción | Actor | Qué queda |
| --- | --- | --- |
| `seguridad.evaluar` | `reglas:seguridad` | nota, condiciones S1–S4 detectadas, demora real hasta la alerta |
| `guardrail.inyeccion` | `guardrail:entrada@<v>` | nota, patrones que coincidieron (la nota se procesa igual, como dato) |
| `deteccion.clasificar` | `reglas:deteccion` | evento SinNovedad / Escalado por equipo, con motivos |
| `orden.reglas` | `reglas:aprobacion` | las 5 reglas con su resultado, estado y motivo (la única aprobación sin persona) |
| `orden.decision` | `planificador:<quien>`, `supervisor:…`, `inspector:…` | aprobar / rechazar / cerrar / certificar / observar |
| `orden.cierre` | `cierre:<tecnico>` | diferencias contra la orden |
| `analisis.causa` | `llm:<modelo>` | lo que propuso el LLM y lo que quedó (el código decide) |
| `llm.llamada` | `llm:<modelo>` | propósito, versión del prompt, tokens, ms, si validó |
| `enlace.breaker` | `sistema` | cambios de estado del circuito de cada dependencia |

Cada registro lleva el correlation ID, la versión del manifiesto (`pia3@x.y.z`, con su hash) y la hora real.
"""

from __future__ import annotations

import logging
from collections import deque
from datetime import datetime, timezone

from .contexto import correlacion

log = logging.getLogger("sistema.auditoria")

RECIENTES: deque[dict] = deque(maxlen=5000)
PENDIENTES: deque[dict] = deque(maxlen=200000)   # hasta que el exportador lo baje a la base
_version: dict[str, str | None] = {"version": None, "hash": None}


def fijar_version(version: str | None, hash_: str | None) -> None:
    _version.update(version=version, hash=hash_)


def auditar(accion: str, actor: str, objeto: str | None = None, resultado: str | None = None,
            detalle: dict | None = None, correlacion_id: str | None = None) -> dict:
    r = {"ts": datetime.now(timezone.utc).isoformat(), "accion": accion, "actor": actor, "objeto": objeto,
         "resultado": resultado, "correlacion_id": correlacion_id or correlacion(),
         "version": _version["version"], "manifiesto_hash": _version["hash"], "detalle": detalle or {}}
    RECIENTES.append(r)
    PENDIENTES.append(r)
    log.info("auditoría %s %s → %s", accion, objeto or "", resultado or "", extra={"datos": r})
    return r


def de(accion: str | None = None, fragmento: str | None = None) -> list[dict]:
    return [r for r in RECIENTES if (accion is None or r["accion"] == accion)
            and (fragmento is None or fragmento in (r["correlacion_id"] or "") or fragmento == r["objeto"])]


def reiniciar() -> None:
    RECIENTES.clear()
    PENDIENTES.clear()
