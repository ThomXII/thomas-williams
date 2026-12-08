"""Métricas en proceso: contadores, gauges e histogramas (p50/p95), con etiquetas.

Las que se miran en la operación (docs/observabilidad.md):

| Métrica | Tipo | Qué dice |
| --- | --- | --- |
| `alerta_seguridad_s` | histograma | nota → alerta publicada, en segundos reales (SLO: p95 < 30 s) |
| `notas_procesadas{resultado}` | contador | notas por resultado (segura, insegura, error) |
| `eventos_publicados{tipo}` | contador | SinNovedad / Escalado / AlertaSeguridad |
| `ordenes_decididas{estado}` | contador | Aprobada / PendienteAprobacion (reglas en código) |
| `llm_llamadas{proposito,ok}`, `llm_tokens{proposito,sentido}`, `llm_duracion_s{proposito}` | contador / histograma | uso y costo del LLM local |
| `herramienta_llamadas{tool,ok}`, `herramienta_duracion_s{tool}` | contador / histograma | tools |
| `breaker_estado{dependencia}` | gauge | 0 cerrado, 1 semiabierto, 2 abierto |
| `guardrail_inyeccion{origen}` | contador | notas y cierres con instrucciones para el sistema (se ignoran como instrucción) |

El agente guarda una instantánea cada minuto en la tabla `metricas` y la escribe en el log;
`python -m sistema.observabilidad metricas` la muestra, y `prometheus()` la deja en formato de exposición.
"""

from __future__ import annotations

import math
import threading
from collections import deque

_lock = threading.Lock()
_contadores: dict[tuple[str, tuple], float] = {}
_gauges: dict[tuple[str, tuple], float] = {}
_histogramas: dict[tuple[str, tuple], dict] = {}
MUESTRAS = 2048


def _clave(nombre: str, etiquetas: dict) -> tuple[str, tuple]:
    return nombre, tuple(sorted((k, str(v)) for k, v in etiquetas.items()))


def contador(nombre: str, n: float = 1, **etiquetas) -> None:
    k = _clave(nombre, etiquetas)
    with _lock:
        _contadores[k] = _contadores.get(k, 0) + n


def gauge(nombre: str, valor: float, **etiquetas) -> None:
    with _lock:
        _gauges[_clave(nombre, etiquetas)] = valor


def observar(nombre: str, valor: float, **etiquetas) -> None:
    k = _clave(nombre, etiquetas)
    with _lock:
        h = _histogramas.setdefault(k, {"n": 0, "suma": 0.0, "max": 0.0, "muestras": deque(maxlen=MUESTRAS)})
        h["n"] += 1
        h["suma"] += valor
        h["max"] = max(h["max"], valor)
        h["muestras"].append(valor)


def percentil(valores, p: float) -> float | None:
    v = sorted(valores)
    if not v:
        return None
    i = max(0, min(len(v) - 1, math.ceil(p / 100 * len(v)) - 1))
    return v[i]


def _nombre(k: tuple[str, tuple]) -> str:
    nombre, et = k
    return nombre + ("{" + ",".join(f"{a}={b}" for a, b in et) + "}" if et else "")


def _r(x):
    return None if x is None else round(x, 3)


def instantanea() -> dict:
    with _lock:
        return {
            "contadores": {_nombre(k): v for k, v in sorted(_contadores.items())},
            "gauges": {_nombre(k): v for k, v in sorted(_gauges.items())},
            "histogramas": {_nombre(k): {"n": h["n"], "suma": round(h["suma"], 3), "max": round(h["max"], 3),
                                         "p50": _r(percentil(h["muestras"], 50)),
                                         "p95": _r(percentil(h["muestras"], 95))}
                            for k, h in sorted(_histogramas.items())},
        }


def valor_contador(nombre: str, **etiquetas) -> float:
    with _lock:
        return _contadores.get(_clave(nombre, etiquetas), 0)


def suma_contador(nombre: str) -> float:
    """Total de un contador sumando todas sus etiquetas."""
    with _lock:
        return sum(v for (n, _), v in _contadores.items() if n == nombre)


def muestras(nombre: str, **etiquetas) -> list[float]:
    with _lock:
        h = _histogramas.get(_clave(nombre, etiquetas))
        return list(h["muestras"]) if h else []


def todas_las_muestras(nombre: str) -> list[float]:
    with _lock:
        return [x for (n, _), h in _histogramas.items() if n == nombre for x in h["muestras"]]


def _et(et: tuple) -> str:
    return "{" + ",".join(f'{a}="{b}"' for a, b in et) + "}" if et else ""


def prometheus() -> str:
    """Formato de exposición de Prometheus (texto), por si se monta un scrape dentro de planta-lan."""
    lineas = []
    with _lock:
        for (n, et), v in sorted(_contadores.items()):
            lineas.append(f"pia3_{n}_total{_et(et)} {v}")
        for (n, et), v in sorted(_gauges.items()):
            lineas.append(f"pia3_{n}{_et(et)} {v}")
        for (n, et), h in sorted(_histogramas.items()):
            for q in (0.5, 0.95):
                lineas.append(f"pia3_{n}{_et(et + (('quantile', str(q)),))} {percentil(h['muestras'], q * 100)}")
            lineas.append(f"pia3_{n}_count{_et(et)} {h['n']}")
            lineas.append(f"pia3_{n}_sum{_et(et)} {h['suma']}")
    return "\n".join(lineas) + "\n"


def reiniciar() -> None:
    """Solo para pruebas y para la evaluación (cada corrida arranca de cero)."""
    with _lock:
        _contadores.clear()
        _gauges.clear()
        _histogramas.clear()
