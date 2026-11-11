"""Estado del enlace a internet, medido desde la PC de planta.

La única salida es el proxy `enlace:3128` (HTTP(S)_PROXY). Se sondea periódicamente una URL de la nube que el
sistema usaría; cualquier respuesta HTTP (incluso 401/404) quiere decir que el enlace está arriba. No se manda
ningún dato de la planta ni del usuario.
"""

from __future__ import annotations

import asyncio
import logging

import httpx

log = logging.getLogger(__name__)


class MonitorEnlace:
    def __init__(self, url: str, cada_s: float = 15.0, timeout_s: float = 5.0):
        self.url, self.cada_s, self.timeout_s = url, cada_s, timeout_s
        self.ok = False

    async def sondear(self) -> bool:
        try:
            # trust_env=True: usa HTTP(S)_PROXY del entorno, como cualquier llamada a la nube.
            async with httpx.AsyncClient(timeout=self.timeout_s, trust_env=True) as http:
                await http.head(self.url)
            return True
        except httpx.HTTPError:
            return False

    async def correr(self) -> None:
        while True:
            ok = await self.sondear()
            if ok != self.ok:
                log.info("Enlace %s", "arriba" if ok else "caído")
            self.ok = ok
            await asyncio.sleep(self.cada_s)
