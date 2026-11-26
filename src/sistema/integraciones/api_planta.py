"""Cliente HTTP de la API de la planta (`http://sim:8100`), en planta-lan: no pasa por el enlace.

Solo usa las rutas del contrato. `/api/verdad` no se usa acá: es solo para la suite de evaluación.
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any

import httpx
from tenacity import AsyncRetrying, retry_if_exception_type, stop_after_attempt, wait_exponential

log = logging.getLogger(__name__)

_REINTENTABLE = (httpx.TransportError, httpx.HTTPStatusError)


class ApiPlanta:
    def __init__(self, base_url: str, timeout_s: float = 10.0, intentos: int = 4):
        # trust_env=False: la planta está en la LAN; nunca se va por el proxy del enlace.
        self._http = httpx.AsyncClient(base_url=base_url, timeout=timeout_s, trust_env=False)
        self._intentos = intentos

    async def _get(self, ruta: str, **params: Any) -> httpx.Response:
        async for intento in AsyncRetrying(stop=stop_after_attempt(self._intentos),
                                           wait=wait_exponential(multiplier=0.3, max=3),
                                           retry=retry_if_exception_type(_REINTENTABLE), reraise=True):
            with intento:
                r = await self._http.get(ruta, params={k: v for k, v in params.items() if v is not None})
                if r.status_code >= 500:
                    r.raise_for_status()
                return r
        raise RuntimeError("inalcanzable")

    async def planta(self) -> dict:
        """Equipos, nombres informales, sensores y límites de alarma."""
        r = await self._get("/api/planta")
        r.raise_for_status()
        return r.json()

    async def estado_bombas(self) -> dict[str, str]:
        """Estado de marcha de cada bomba según el control de la planta: marcha | parada | mantenimiento | disparo.

        Es la señal del sistema de control (la que ve el operador en la sala): de `/api/estado` se lee solo
        `bombas[].estado`, nunca las fallas. La usan las reglas de aprobación para saber si hay reserva disponible."""
        r = await self._get("/api/estado")
        r.raise_for_status()
        return {b["tag"]: b["estado"] for b in r.json().get("bombas", []) if b.get("tag") and b.get("estado")}

    async def historian(self, tag: str, variable: str, desde: datetime | None = None,
                        hasta: datetime | None = None) -> list[dict]:
        """Historial de un sensor (una muestra por minuto, hasta 45 días): `[{"ts": ..., "valor": ...}]`."""
        r = await self._get(f"/api/historian/{tag}/{variable}", desde=desde.isoformat() if desde else None,
                            hasta=hasta.isoformat() if hasta else None)
        if r.status_code == 404:
            return []
        r.raise_for_status()
        return r.json()

    async def historial_ordenes(self, equipo: str | None = None, desde: datetime | None = None,
                                hasta: datetime | None = None) -> list[dict]:
        """Órdenes de trabajo: dos años del archivo (texto libre de campo) más las del precalentamiento."""
        r = await self._get("/api/historial-ordenes", equipo=equipo, desde=desde.isoformat() if desde else None,
                            hasta=hasta.isoformat() if hasta else None)
        r.raise_for_status()
        return r.json()

    async def descargar(self, url: str) -> bytes:
        """Audio o foto servidos por la planta (`audio_url`, `fotos`): rutas relativas a la API."""
        r = await self._get(url)
        r.raise_for_status()
        return r.content

    async def cerrar(self) -> None:
        await self._http.aclose()
