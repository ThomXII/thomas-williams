"""Trazas: spans anidados por correlation ID, con duración, estado y atributos.

```python
with con_correlacion(f"COR-{nota.id}"), span("nota.procesar", nota_id=nota.id):
    with span("stt.transcribir", modelo="small"):
        ...
```

Los nombres siguen la idea de las convenciones GenAI de OpenTelemetry (`chat <modelo>`, `execute_tool <tool>`), con
atributos `gen_ai.*` en las llamadas a modelos y `pia3.*` para lo de la planta. Cada span terminado queda en memoria
(los últimos 5.000, para las pruebas y la evaluación) y en la cola del exportador, que lo escribe en la tabla `trazas`
de PostgreSQL. Sin muestreo: el volumen de la planta es chico (decenas de notas por día) y no hay un span por lectura
de sensor (los sensores van por lote, con métricas).
"""

from __future__ import annotations

import contextlib
import logging
import time
import uuid
from collections import deque
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import datetime, timezone

from .contexto import correlacion, fijar_span, restaurar_span, span_actual

log = logging.getLogger("sistema.trazas")

RECIENTES: deque[dict] = deque(maxlen=5000)
PENDIENTES: deque[dict] = deque(maxlen=20000)     # para el exportador (si se llena, se pierden los más viejos)


@dataclass
class Span:
    nombre: str
    traza_id: str
    span_id: str
    padre_id: str | None
    inicio: datetime
    atributos: dict = field(default_factory=dict)
    estado: str = "ok"
    error: str | None = None
    duracion_ms: float = 0.0

    def poner(self, **atributos) -> None:
        self.atributos.update({k: v for k, v in atributos.items() if v is not None})

    def a_dict(self) -> dict:
        return {"span_id": self.span_id, "traza_id": self.traza_id, "padre_id": self.padre_id, "nombre": self.nombre,
                "inicio": self.inicio.isoformat(), "duracion_ms": round(self.duracion_ms, 1), "estado": self.estado,
                "error": self.error, "atributos": self.atributos}


@contextlib.contextmanager
def span(nombre: str, **atributos) -> Iterator[Span]:
    s = Span(nombre, correlacion() or f"COR-{uuid.uuid4().hex[:10]}", uuid.uuid4().hex[:12], span_actual(),
             datetime.now(timezone.utc), {k: v for k, v in atributos.items() if v is not None})
    token = fijar_span(s.span_id)
    t0 = time.perf_counter()
    try:
        yield s
    except BaseException as e:
        s.estado = "error" if isinstance(e, Exception) else "cancelado"
        s.error = f"{type(e).__name__}: {str(e)[:300]}"
        raise
    finally:
        s.duracion_ms = (time.perf_counter() - t0) * 1000
        restaurar_span(token)
        d = s.a_dict()
        RECIENTES.append(d)
        PENDIENTES.append(d)
        log.debug("span %s %.0f ms %s", nombre, s.duracion_ms, s.estado, extra={"datos": d})


def de_traza(fragmento: str) -> list[dict]:
    """Spans en memoria cuyo correlation ID contiene el fragmento (por ejemplo, el id de una nota)."""
    return [s for s in RECIENTES if fragmento in s["traza_id"]]


def reiniciar() -> None:
    RECIENTES.clear()
    PENDIENTES.clear()
