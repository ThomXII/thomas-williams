"""Cliente del LLM local (servicio `llm` en planta-lan, API compatible con OpenAI: Ollama o llama.cpp).

- Solo modelos de la lista autorizada y solo en la LAN (`trust_env=False`: nunca sale por el enlace).
- Salida estructurada: se pide JSON y se valida con el modelo Pydantic que corresponda; si no valida, un único
  reintento con el error. Lo que no valida no se usa.
- Presupuesto por nota: tope de llamadas y de tokens. Cada llamada tiene timeout. Si el servicio no responde, se
  deja de intentar por un rato, el doble cada vez que vuelve a fallar (el parte sigue por reglas).
- Cada llamada queda registrada (tokens, tiempo, resultado, versión del prompt) para las métricas, con un span
  `chat <modelo>` (atributos `gen_ai.*`) y un registro `llm.llamada` en la auditoría.
- Costo: los modelos son locales (sin costo por token); se informan tokens y tiempo de CPU, que son lo que se paga.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass
from typing import TypeVar

import httpx
from pydantic import BaseModel, ValidationError

from ..observabilidad import metricas
from ..observabilidad.auditoria import auditar
from ..observabilidad.trazas import span

log = logging.getLogger(__name__)

PAUSA_MAXIMA_S = 900.0

# Modelos que pueden correr en la PC de planta (CPU, ≤ 3 GB): pesos abiertos, sin datos de la planta afuera.
MODELOS_LLM_AUTORIZADOS = frozenset({"qwen2.5:1.5b-instruct", "qwen2.5:3b-instruct", "llama3.2:3b",
                                     "llama3.2:1b"})

T = TypeVar("T", bound=BaseModel)


@dataclass
class Presupuesto:
    max_llamadas: int = 3
    max_tokens: int = 4000
    llamadas: int = 0
    tokens: int = 0

    def disponible(self) -> bool:
        return self.llamadas < self.max_llamadas and self.tokens < self.max_tokens


@dataclass
class Llamada:
    proposito: str
    modelo: str
    ok: bool
    intento: int
    tokens_entrada: int = 0
    tokens_salida: int = 0
    ms: int = 0
    error: str | None = None
    prompt: str | None = None            # "analisis@1.0.0": la versión que fijó el manifiesto


Registro = Callable[[str | None, Llamada], Awaitable[None]]


class ClienteLLM:
    def __init__(self, url: str, modelo: str, timeout_s: float = 30.0, max_tokens: int = 400,
                 registrar: Registro | None = None, http: httpx.AsyncClient | None = None,
                 pausa_si_cae_s: float = 60.0):
        if modelo not in MODELOS_LLM_AUTORIZADOS:
            raise ValueError(f"Modelo LLM no autorizado: {modelo!r} (autorizados: {sorted(MODELOS_LLM_AUTORIZADOS)})")
        self.modelo, self.timeout_s, self.max_tokens = modelo, timeout_s, max_tokens
        self.registrar = registrar
        self._http = http or httpx.AsyncClient(base_url=url.rstrip("/"), timeout=timeout_s, trust_env=False)
        self._pausa_si_cae_s = pausa_si_cae_s
        self._caido_hasta = 0.0
        self._fallas_seguidas = 0

    @property
    def disponible(self) -> bool:
        return time.monotonic() >= self._caido_hasta

    async def _anotar(self, nota_id: str | None, llamada: Llamada) -> None:
        if self.registrar is None:
            return
        try:
            await self.registrar(nota_id, llamada)
        except Exception:  # noqa: BLE001 - la métrica no frena el parte
            log.exception("No se pudo registrar la llamada al LLM")

    async def estructurado(self, esquema: type[T], sistema: str, usuario: str, presupuesto: Presupuesto,
                           proposito: str, nota_id: str | None = None) -> T | None:
        if not self.disponible:
            return None
        mensajes = [{"role": "system", "content": sistema}, {"role": "user", "content": usuario}]
        prompt_id = _prompt_id(proposito)
        with span(f"chat {self.modelo}", **{"gen_ai.operation.name": "chat", "gen_ai.provider.name": "ollama",
                                             "gen_ai.request.model": self.modelo, "gen_ai.request.temperature": 0,
                                             "gen_ai.request.max_tokens": self.max_tokens,
                                             "pia3.proposito": proposito, "pia3.prompt": prompt_id,
                                             "pia3.nota_id": nota_id}) as s:
            uso = {"gen_ai.usage.input_tokens": 0, "gen_ai.usage.output_tokens": 0}
            resultado = await self._intentos(esquema, mensajes, presupuesto, proposito, nota_id, prompt_id, uso)
            s.poner(**uso, **{"pia3.valido": resultado is not None})
            return resultado

    async def _intentos(self, esquema: type[T], mensajes: list[dict], presupuesto: Presupuesto, proposito: str,
                        nota_id: str | None, prompt_id: str | None, uso_span: dict | None = None) -> T | None:
        for intento in (1, 2):
            if not presupuesto.disponible():
                await self._anotar(nota_id, Llamada(proposito, self.modelo, False, intento, error="sin presupuesto"))
                return None
            presupuesto.llamadas += 1
            t0 = time.monotonic()
            llamada = Llamada(proposito, self.modelo, False, intento, prompt=prompt_id)
            try:
                r = await asyncio.wait_for(self._http.post("/chat/completions", json={
                    "model": self.modelo, "messages": mensajes, "temperature": 0, "max_tokens": self.max_tokens,
                    "response_format": {"type": "json_object"}}), self.timeout_s)
                r.raise_for_status()
                self._fallas_seguidas = 0
                datos = r.json()
                uso = datos.get("usage") or {}
                llamada.tokens_entrada = int(uso.get("prompt_tokens", 0))
                llamada.tokens_salida = int(uso.get("completion_tokens", 0))
                presupuesto.tokens += llamada.tokens_entrada + llamada.tokens_salida
                if uso_span is not None:
                    uso_span["gen_ai.usage.input_tokens"] += llamada.tokens_entrada
                    uso_span["gen_ai.usage.output_tokens"] += llamada.tokens_salida
                contenido = datos["choices"][0]["message"]["content"]
                resultado = esquema.model_validate_json(contenido)
                llamada.ok = True
                return resultado
            except ValidationError as e:
                llamada.error = f"no validó: {str(e)[:300]}"
                mensajes += [{"role": "assistant", "content": contenido},
                             {"role": "user", "content": f"Tu respuesta no cumple el esquema ({e.error_count()} "
                                                         "errores). Devolvé solo el JSON corregido."}]
            except (httpx.HTTPError, asyncio.TimeoutError, KeyError, IndexError, ValueError, TypeError) as e:
                llamada.error = f"{type(e).__name__}: {str(e)[:300]}"
                pausa = min(PAUSA_MAXIMA_S, self._pausa_si_cae_s * 2 ** min(self._fallas_seguidas, 10))
                self._fallas_seguidas += 1
                self._caido_hasta = time.monotonic() + pausa
                log.warning("LLM no disponible (%s); el parte sigue por reglas", llamada.error)
                return None
            finally:
                llamada.ms = int((time.monotonic() - t0) * 1000)
                _medir(llamada)
                await self._anotar(nota_id, llamada)
        return None

    async def cerrar(self) -> None:
        await self._http.aclose()


def _prompt_id(proposito: str) -> str | None:
    try:
        from ..versionado import cargar
        return cargar().datos.get("prompts", {}).get(proposito)
    except Exception:  # noqa: BLE001 — sin manifiesto la llamada sale igual
        return None


def _medir(llamada: Llamada) -> None:
    metricas.contador("llm_llamadas", proposito=llamada.proposito, ok=llamada.ok)
    metricas.contador("llm_tokens", llamada.tokens_entrada, proposito=llamada.proposito, sentido="entrada")
    metricas.contador("llm_tokens", llamada.tokens_salida, proposito=llamada.proposito, sentido="salida")
    metricas.observar("llm_duracion_s", llamada.ms / 1000, proposito=llamada.proposito)
    auditar("llm.llamada", actor=f"llm:{llamada.modelo}", objeto=llamada.proposito,
            resultado="valido" if llamada.ok else "descartado", detalle=asdict(llamada))


def a_dict(llamada: Llamada) -> dict:
    return asdict(llamada)


def json_compacto(datos) -> str:
    return json.dumps(datos, ensure_ascii=False, separators=(",", ":"))
