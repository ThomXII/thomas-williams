"""Análisis de fotos con un modelo de visión de NVIDIA (nube, por el enlace).

- Las fotos de un escalado o de una condición insegura se **encolan** en `fotos_analisis`. Un trabajador las manda al
  modelo de visión cuando hay enlace (`integrate.api.nvidia.com`, por el proxy `enlace:3128`). Sin enlace quedan
  pendientes y se procesan en orden cuando vuelve. **Nada espera por ellas**: la alerta de seguridad y la detección
  ya salieron; el workflow de órdenes espera un rato solo si hay enlace (`flujo.py`).
- El modelo responde en JSON (validado con Pydantic): qué muestra (empaquetadura, correas, acople, manómetro, filtro,
  línea de descarga), si hay **daño estructural** y su severidad, y una descripción corta. Un daño estructural grave
  manda la orden a revisión humana, siempre.
- Solo modelos de la lista autorizada y solo la foto: no viaja ningún otro dato de la planta. Sin `NVIDIA_API_KEY`
  las fotos quedan `sin_modelo` (a la vista en la Central) y el sistema sigue igual.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import re
import time
from typing import Literal

import httpx
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from ..integraciones.resiliencia import CircuitBreaker, CircuitoAbierto
from ..observabilidad import metricas
from ..observabilidad.trazas import span
from ..versionado import prompt

log = logging.getLogger(__name__)

# Modelos de visión de NVIDIA (build.nvidia.com) autorizados para la planta.
MODELOS_VISION_AUTORIZADOS = frozenset({
    "meta/llama-3.2-11b-vision-instruct",
    "meta/llama-3.2-90b-vision-instruct",
    "microsoft/phi-3.5-vision-instruct",
    "nvidia/llama-3.1-nemotron-nano-vl-8b-v1",
})

PROMPT = prompt("vision").texto          # src/sistema/prompts, versión fijada por el manifiesto


class AnalisisFoto(BaseModel):
    model_config = ConfigDict(extra="ignore")
    categoria: Literal["empaquetadura", "correas", "acople", "manometro", "filtro", "linea_descarga",
                       "trabajo_terminado", "otra"] = "otra"
    dano_estructural: bool = False
    severidad: Literal["ninguna", "leve", "grave"] = "ninguna"
    descripcion: str = Field(default="", max_length=400)


def _json_de(texto: str) -> dict:
    m = re.search(r"\{.*\}", texto, re.S)
    if not m:
        raise ValueError("la respuesta no trae JSON")
    return json.loads(m.group(0))


class ClienteVision:
    def __init__(self, url: str, modelo: str, api_key: str, timeout_s: float = 60.0,
                 http: httpx.AsyncClient | None = None):
        if modelo not in MODELOS_VISION_AUTORIZADOS:
            raise ValueError(f"Modelo de visión no autorizado: {modelo!r}")
        self.modelo = modelo
        # trust_env=True: sale por HTTPS_PROXY (enlace:3128). Si el enlace está caído, falla rápido y se reintenta.
        self._http = http or httpx.AsyncClient(base_url=url.rstrip("/"), timeout=timeout_s, trust_env=True,
                                               headers={"Authorization": f"Bearer {api_key}"})

    async def analizar(self, imagen: bytes, tipo: str = "image/jpeg") -> tuple[AnalisisFoto, dict]:
        datos = base64.b64encode(imagen).decode()
        r = await self._http.post("/chat/completions", json={
            "model": self.modelo, "temperature": 0.0, "max_tokens": 300,
            "messages": [{"role": "user", "content": [
                {"type": "text", "text": PROMPT},
                {"type": "image_url", "image_url": {"url": f"data:{tipo};base64,{datos}"}}]}]})
        r.raise_for_status()
        cuerpo = r.json()
        texto = cuerpo["choices"][0]["message"]["content"]
        return AnalisisFoto.model_validate(_json_de(texto)), {"uso": cuerpo.get("usage"), "texto": texto[:1000]}

    async def cerrar(self) -> None:
        await self._http.aclose()


class AnalizadorFotos:
    def __init__(self, repo, api, cliente: ClienteVision | None, enlace_ok=lambda: True, max_intentos: int = 4,
                 cada_s: float = 3.0, al_procesar=None):
        self.repo, self.api, self.cliente = repo, api, cliente
        self.enlace_ok = enlace_ok
        self.max_intentos = max_intentos
        self.cada_s = cada_s
        self.al_procesar = al_procesar            # (url, AnalisisFoto) -> awaitable: avisar órdenes ya decididas
        # Un breaker propio (la Central tiene el suyo): con NVIDIA caído, la Central sigue sincronizando.
        self.breaker = CircuitBreaker("vision")
        self.contadores = {"procesadas": 0, "errores": 0, "dano_estructural": 0}

    @property
    def modelo(self) -> str | None:
        return self.cliente.modelo if self.cliente else None

    async def encolar(self, urls: list[str], nota_id: str | None, equipo: str | None) -> None:
        estado = "pendiente" if self.cliente is not None else "sin_modelo"
        for u in urls:
            await self.repo.foto_encolar(u, nota_id, equipo, estado)

    async def _imagen(self, url: str) -> bytes:
        guardada = await self.repo.foto_contenido(url)     # las bajó el parte por voz al llegar la nota
        return guardada if guardada else await self.api.descargar(url)

    async def procesar_una(self, f: dict) -> None:
        url = f["url"]
        t0 = time.monotonic()
        try:
            imagen = await self._imagen(url)
            with span(f"chat {self.modelo}", **{"gen_ai.operation.name": "chat", "gen_ai.provider.name": "nvidia",
                                                 "gen_ai.request.model": self.modelo, "pia3.prompt": prompt("vision").id,
                                                 "pia3.url": url}):
                resultado, crudo = await self.breaker.llamar(lambda: self.cliente.analizar(imagen))
            metricas.contador("vision_llamadas", ok=True)
            metricas.observar("vision_duracion_s", time.monotonic() - t0)
        except CircuitoAbierto:
            return                                  # no se llamó: la foto sigue en cola
        except (httpx.TransportError, httpx.TimeoutException) as e:
            # Enlace caído o lento: no es culpa de la foto; queda pendiente y no suma intentos.
            metricas.contador("vision_llamadas", ok=False)
            log.info("Foto %s sin enlace (%s): queda en cola", url, type(e).__name__)
            return
        except (httpx.HTTPStatusError, ValidationError, ValueError, KeyError, IndexError) as e:
            intentos = (f.get("intentos") or 0) + 1
            self.contadores["errores"] += 1
            await self.repo.foto_guardar(url, intentos=intentos, error=f"{type(e).__name__}: {e}"[:400],
                                         **({"estado": "error"} if intentos >= self.max_intentos else {}))
            log.warning("Foto %s: %s (intento %d)", url, e, intentos)
            return
        grave = resultado.dano_estructural and resultado.severidad != "leve"
        await self.repo.foto_guardar(url, estado="procesada", modelo=self.modelo, categoria=resultado.categoria,
                                     dano_estructural=grave, descripcion=resultado.descripcion,
                                     respuesta=crudo | {"ms": int((time.monotonic() - t0) * 1000)},
                                     intentos=(f.get("intentos") or 0) + 1, error=None)
        self.contadores["procesadas"] += 1
        if grave:
            self.contadores["dano_estructural"] += 1
            log.warning("Foto %s: DAÑO ESTRUCTURAL (%s)", url, resultado.descripcion)
        if self.al_procesar is not None:
            try:
                await self.al_procesar(url, resultado)
            except Exception:  # noqa: BLE001
                log.exception("Aviso de foto procesada")

    async def trabajar(self) -> None:
        while True:
            if self.cliente is not None and self.enlace_ok():
                for f in await self.repo.fotos_pendientes(5):
                    if self.breaker.estado == "abierto":
                        break                       # no se martilla el enlace: se espera a que el breaker pruebe
                    await self.procesar_una(f)
            await asyncio.sleep(self.cada_s)
