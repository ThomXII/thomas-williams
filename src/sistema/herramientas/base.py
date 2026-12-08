"""Marco común de las tools: registro, validación estricta, timeout, reintentos y registro de cada intento.

Toda tool es de **solo lectura**: recibe un `Fuentes` que solo expone lecturas (la API de la planta con GET y una
conexión a PostgreSQL con `default_transaction_read_only=on`), valida su entrada con un modelo Pydantic estricto
(`extra="forbid"`, `strict=True`, en modo JSON: "5" no es un entero y una fecha llega en ISO 8601) y su salida con otro.

`Ejecutor.ejecutar` es el único camino para llamarlas (lo usan el servidor MCP y, en la Entrega 2, el agente):

- Entrada inválida → error `entrada_invalida`, sin reintentar.
- Cada intento con su timeout; las fallas transitorias (red, 5xx, base caída, timeout) se reintentan con espera
  exponencial; las demás no.
- Resultado uniforme (`ResultadoHerramienta`) con los datos o el error, la cantidad de intentos y la duración.
- Cada llamada queda registrada en la memoria (`intentos`) si hay un registrador; si el registro falla, la tool igual
  responde.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any, Literal, Protocol

import httpx
import psycopg
from pydantic import BaseModel, Field, ValidationError
from tenacity import AsyncRetrying, retry_if_exception, stop_after_attempt, wait_exponential

from ..observabilidad import metricas
from ..rag.modelos import Estricto  # una sola base estricta para todos los esquemas

log = logging.getLogger(__name__)


class ErrorHerramienta(Exception):
    """Error esperado y explicable (no se reintenta): `tipo` va en el resultado."""

    def __init__(self, tipo: str, mensaje: str):
        super().__init__(mensaje)
        self.tipo = tipo
        self.mensaje = mensaje


class ErrorTransitorio(Exception):
    """Falla que puede andar si se reintenta (la fuente no respondió)."""


def es_transitorio(e: BaseException) -> bool:
    if isinstance(e, (ErrorTransitorio, TimeoutError, httpx.TransportError, psycopg.OperationalError)):
        return True
    return isinstance(e, httpx.HTTPStatusError) and e.response.status_code >= 500


async def con_reintentos(fn: Callable[[], Awaitable[Any]], intentos: int = 3, espera_s: float = 0.2) -> Any:
    """Reintenta `fn` ante fallas transitorias (para las tools que tienen una fuente alternativa)."""
    async for intento in AsyncRetrying(stop=stop_after_attempt(intentos),
                                       wait=wait_exponential(multiplier=espera_s, max=2),
                                       retry=retry_if_exception(es_transitorio), reraise=True):
        with intento:
            return await fn()
    raise RuntimeError("inalcanzable")


# ---------------------------------------------------------------------- fuentes de datos (solo lectura)


class LectorPlanta(Protocol):
    async def planta(self) -> dict: ...

    async def historian(self, tag: str, variable: str, desde: datetime | None = None,
                        hasta: datetime | None = None) -> list[dict]: ...

    async def historial_ordenes(self, equipo: str | None = None, desde: datetime | None = None,
                                hasta: datetime | None = None) -> list[dict]: ...


class LectorAlmacen(Protocol):
    async def repuestos(self, codigos: list[str] | None = None, equipo: str | None = None) -> list[dict]: ...

    async def almacenes(self) -> list[dict]: ...

    async def tareas(self, equipo: str | None = None, codigo: str | None = None,
                     estandar: bool | None = None) -> list[dict]: ...


class LectorLecturas(Protocol):
    """Lecturas de sensores recibidas por MQTT (`lecturas_sensor`): respaldo si el historiador no responde."""

    async def lecturas(self, tag: str, variable: str, desde: datetime, hasta: datetime,
                       limite: int) -> list[dict]: ...


class RegistroIntentos(Protocol):
    async def registrar_intento(self, *, tipo: str, nombre: str, entrada: dict, ok: bool, salida: dict | None,
                                error: str | None, intentos: int, duracion_ms: int, origen: str,
                                conversacion_id: str | None) -> None: ...


@dataclass
class Fuentes:
    planta: LectorPlanta
    almacen: LectorAlmacen | None = None
    lecturas: LectorLecturas | None = None
    buscador: Any = None                       # rag.buscador.Buscador
    hoy: Callable[[], date] = date.today


# ---------------------------------------------------------------------- registro de tools


@dataclass(frozen=True)
class Herramienta:
    nombre: str
    titulo: str
    descripcion: str
    entrada: type[BaseModel]
    salida: type[BaseModel]
    funcion: Callable[[Fuentes, Any], Awaitable[BaseModel]]
    timeout_s: float = 10.0
    intentos: int = 3

    def esquema_entrada(self) -> dict:
        return self.entrada.model_json_schema()

    def esquema_salida(self) -> dict:
        return self.salida.model_json_schema()


class ErrorResultado(Estricto):
    tipo: Literal["entrada_invalida", "herramienta_desconocida", "no_encontrado", "sin_datos", "timeout",
                  "no_disponible", "error_interno"]
    mensaje: str
    detalles: list[str] = Field(default_factory=list)


class ResultadoHerramienta(Estricto):
    herramienta: str
    ok: bool
    datos: dict | None = None
    error: ErrorResultado | None = None
    intentos: int
    duracion_ms: int


@dataclass
class Ejecutor:
    fuentes: Fuentes
    herramientas: dict[str, Herramienta]
    registro: RegistroIntentos | None = None
    espera_reintento_s: float = 0.2

    def lista(self) -> list[Herramienta]:
        return list(self.herramientas.values())

    async def ejecutar(self, nombre: str, argumentos: dict | None, *, origen: str = "interno",
                       conversacion_id: str | None = None) -> ResultadoHerramienta:
        t0 = time.perf_counter()
        argumentos = argumentos or {}
        h = self.herramientas.get(nombre)
        intentos = 0
        datos: dict | None = None
        error: ErrorResultado | None = None
        if h is None:
            error = ErrorResultado(tipo="herramienta_desconocida", mensaje=f"No hay una herramienta {nombre!r}")
        else:
            try:
                entrada = h.entrada.model_validate_json(json.dumps(argumentos, default=str))
            except ValidationError as e:
                error = ErrorResultado(tipo="entrada_invalida", mensaje="La entrada no cumple el esquema",
                                       detalles=[f"{'.'.join(map(str, x['loc'])) or '(raíz)'}: {x['msg']}"
                                                 for x in e.errors(include_url=False)])
            else:
                try:
                    async for intento in AsyncRetrying(
                            stop=stop_after_attempt(h.intentos),
                            wait=wait_exponential(multiplier=self.espera_reintento_s, max=2),
                            retry=retry_if_exception(es_transitorio), reraise=True):
                        with intento:
                            intentos += 1
                            async with asyncio.timeout(h.timeout_s):
                                salida = await h.funcion(self.fuentes, entrada)
                    if not isinstance(salida, h.salida):
                        raise TypeError(f"{nombre} devolvió {type(salida).__name__}, no {h.salida.__name__}")
                    datos = salida.model_dump(mode="json")
                except ErrorHerramienta as e:
                    error = ErrorResultado(tipo=e.tipo, mensaje=e.mensaje)
                except TimeoutError:
                    error = ErrorResultado(tipo="timeout", mensaje=f"Sin respuesta en {h.timeout_s:g} s "
                                                                   f"({intentos} intentos)")
                except Exception as e:  # noqa: BLE001
                    if es_transitorio(e):
                        error = ErrorResultado(tipo="no_disponible", mensaje=f"La fuente no respondió: {e}")
                    else:
                        log.exception("Tool %s falló", nombre)
                        error = ErrorResultado(tipo="error_interno", mensaje=f"{type(e).__name__}: {e}")
        r = ResultadoHerramienta(herramienta=nombre, ok=error is None, datos=datos, error=error, intentos=intentos,
                                 duracion_ms=round((time.perf_counter() - t0) * 1000))
        metricas.contador("herramienta_llamadas", tool=nombre, ok=r.ok)
        metricas.observar("herramienta_duracion_s", r.duracion_ms / 1000, tool=nombre)
        await self._registrar(r, argumentos, origen, conversacion_id)
        return r

    async def _registrar(self, r: ResultadoHerramienta, argumentos: dict, origen: str,
                         conversacion_id: str | None) -> None:
        if self.registro is None:
            return
        try:
            await self.registro.registrar_intento(
                tipo="tool", nombre=r.herramienta, entrada=argumentos, ok=r.ok,
                salida=_resumen(r.datos) if r.ok else None,
                error=None if r.ok else f"{r.error.tipo}: {r.error.mensaje}", intentos=r.intentos,
                duracion_ms=r.duracion_ms, origen=origen, conversacion_id=conversacion_id)
        except Exception as e:  # noqa: BLE001 — la memoria nunca tumba una tool
            log.warning("No se pudo registrar el intento de %s: %s", r.herramienta, e)


def _resumen(datos: dict | None, max_chars: int = 4000) -> dict | None:
    """Lo que se guarda de la salida: entera si es chica; si no, sus claves y tamaños."""
    if datos is None:
        return None
    texto = json.dumps(datos, ensure_ascii=False)
    if len(texto) <= max_chars:
        return datos
    return {"recortado": True, "bytes": len(texto),
            "claves": {k: (len(v) if isinstance(v, (list, dict, str)) else v) for k, v in datos.items()}}
