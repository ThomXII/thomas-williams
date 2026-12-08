"""Backoff con jitter y circuit breaker para lo que sale por el enlace (`enlace:3128`).

Lo que depende del enlace (la Central de mantenimiento y el modelo de visión de NVIDIA) tiene **un breaker por
dependencia**, nunca uno global: si se cae NVIDIA, la Central sigue sincronizando.

```
            N fallas seguidas                    pasó la espera
 CERRADO ───────────────────────► ABIERTO ───────────────────────► SEMIABIERTO
    ▲                               ▲  (falla al instante,            │  deja pasar UNA llamada de prueba
    │                               │   sin tocar la red)              │
    │          éxito                │            falla                 │
    └───────────────────────────────┼──────────────────────────────────┤
                                    └──────────────────────────────────┘
```

- Mientras está **abierto** no se llama: lo que tenía que subir queda en el outbox (persistente) y el latido lo
  informa en `pendientes_sincronizar`. La planta no se entera: nada de la planta depende del enlace.
- Cada vez que la prueba del semiabierto falla, la espera se duplica (con jitter) hasta `max_abierto_s`: con el
  enlace caído horas no se martilla el proxy.
- **Backoff full jitter** (`aleatorio(0, min(tope, base·2^intento))`): los reintentos de varios trabajadores no salen
  todos juntos cuando vuelve el enlace (thundering herd).
- Los errores **permanentes** (401, 403, 400, 422) no se reintentan ni abren el breaker: no es el enlace. 429 tampoco
  abre el breaker (es cuota, no caída), pero sí espera.

Cada cambio de estado queda en el log estructurado, en las métricas (`breaker_estado{dependencia}`) y en la auditoría.
"""

from __future__ import annotations

import logging
import random
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import TypeVar

import httpx

from ..observabilidad import metricas
from ..observabilidad.auditoria import auditar

log = logging.getLogger(__name__)

T = TypeVar("T")

CERRADO, ABIERTO, SEMIABIERTO = "cerrado", "abierto", "semiabierto"
_VALOR_ESTADO = {CERRADO: 0, SEMIABIERTO: 1, ABIERTO: 2}


@dataclass(frozen=True)
class Backoff:
    """Espera exponencial con full jitter. `intento` empieza en 0."""

    base_s: float = 1.0
    tope_s: float = 30.0

    def techo(self, intento: int) -> float:
        return min(self.tope_s, self.base_s * (2 ** max(0, intento)))

    def espera(self, intento: int, azar: Callable[[float, float], float] = random.uniform) -> float:
        return azar(0.0, self.techo(intento))


class CircuitoAbierto(RuntimeError):
    """La dependencia está abierta: no se llamó (falla rápido)."""

    def __init__(self, dependencia: str, reintenta_en_s: float):
        super().__init__(f"circuito {dependencia} abierto: se reintenta en {reintenta_en_s:.0f} s")
        self.dependencia, self.reintenta_en_s = dependencia, reintenta_en_s


def es_transitorio(e: BaseException) -> bool:
    """Lo que vale la pena reintentar: red, timeout, 408, 429 y 5xx. El resto es permanente."""
    if isinstance(e, (httpx.TransportError, httpx.TimeoutException, TimeoutError, ConnectionError)):
        return True
    if isinstance(e, httpx.HTTPStatusError):
        c = e.response.status_code
        return c in (408, 429) or c >= 500
    return False


def cuenta_para_el_breaker(e: BaseException) -> bool:
    """429 es cuota, no caída: espera, pero no abre el circuito."""
    if isinstance(e, httpx.HTTPStatusError) and e.response.status_code == 429:
        return False
    return es_transitorio(e)


class CircuitBreaker:
    def __init__(self, dependencia: str, umbral_fallas: int = 3, abierto_s: float = 15.0,
                 max_abierto_s: float = 300.0, reloj: Callable[[], float] = time.monotonic,
                 azar: Callable[[float, float], float] = random.uniform):
        self.dependencia = dependencia
        self.umbral_fallas = umbral_fallas
        self.abierto_s, self.max_abierto_s = abierto_s, max_abierto_s
        self._reloj, self._azar = reloj, azar
        self._estado = CERRADO
        self._fallas = 0
        self._aperturas = 0               # aperturas seguidas (sin un éxito en el medio): agranda la espera
        self._hasta = 0.0
        self._prueba_en_curso = False
        self.contadores = {"exitos": 0, "fallas": 0, "rechazadas": 0, "aperturas": 0}
        metricas.gauge("breaker_estado", 0, dependencia=dependencia)

    # ------------------------------------------------------------------ estado

    @property
    def estado(self) -> str:
        if self._estado == ABIERTO and self._reloj() >= self._hasta:
            self._cambiar(SEMIABIERTO, "pasó la espera: se prueba una llamada")
        return self._estado

    def reintenta_en_s(self) -> float:
        return max(0.0, self._hasta - self._reloj()) if self._estado == ABIERTO else 0.0

    def _cambiar(self, estado: str, motivo: str) -> None:
        if estado == self._estado:
            return
        anterior, self._estado = self._estado, estado
        metricas.gauge("breaker_estado", _VALOR_ESTADO[estado], dependencia=self.dependencia)
        metricas.contador("breaker_cambios", dependencia=self.dependencia, a=estado)
        nivel = logging.WARNING if estado == ABIERTO else logging.INFO
        log.log(nivel, "Circuito %s: %s → %s (%s)", self.dependencia, anterior, estado, motivo,
                extra={"datos": {"dependencia": self.dependencia, "de": anterior, "a": estado, "motivo": motivo}})
        auditar("enlace.breaker", actor="sistema", objeto=self.dependencia, resultado=estado,
                detalle={"de": anterior, "motivo": motivo, "fallas_seguidas": self._fallas})

    def deja_pasar(self) -> bool:
        estado = self.estado
        if estado == CERRADO:
            return True
        if estado == SEMIABIERTO and not self._prueba_en_curso:
            self._prueba_en_curso = True
            return True
        self.contadores["rechazadas"] += 1
        return False

    def exito(self) -> None:
        self.contadores["exitos"] += 1
        self._fallas, self._aperturas, self._prueba_en_curso = 0, 0, False
        self._cambiar(CERRADO, "respondió")

    def falla(self, error: BaseException | str | None = None) -> None:
        self.contadores["fallas"] += 1
        self._prueba_en_curso = False
        if isinstance(error, BaseException) and not cuenta_para_el_breaker(error):
            return
        self._fallas += 1
        if self._estado == SEMIABIERTO or self._fallas >= self.umbral_fallas:
            self._abrir(error)

    def _abrir(self, error) -> None:
        self._aperturas += 1
        self.contadores["aperturas"] += 1
        techo = min(self.max_abierto_s, self.abierto_s * (2 ** (self._aperturas - 1)))
        espera = self._azar(techo / 2, techo)            # jitter acotado: nunca menos de la mitad
        self._hasta = self._reloj() + espera
        motivo = type(error).__name__ if isinstance(error, BaseException) else (error or "fallas")
        self._cambiar(ABIERTO, f"{self._fallas} fallas seguidas ({motivo}); espera {espera:.0f} s")

    # ------------------------------------------------------------------ uso

    async def llamar(self, fabrica: Callable[[], Awaitable[T]]) -> T:
        """Llama si el circuito lo permite; registra éxito o falla. Abierto → `CircuitoAbierto` sin tocar la red."""
        if not self.deja_pasar():
            raise CircuitoAbierto(self.dependencia, self.reintenta_en_s())
        try:
            resultado = await fabrica()
        except BaseException as e:
            if isinstance(e, Exception):
                self.falla(e)
            else:                                  # cancelación: no es culpa de la dependencia
                self._prueba_en_curso = False
            raise
        self.exito()
        return resultado

    def a_dict(self) -> dict:
        return {"dependencia": self.dependencia, "estado": self.estado, "fallas_seguidas": self._fallas,
                "reintenta_en_s": round(self.reintenta_en_s(), 1), **self.contadores}
