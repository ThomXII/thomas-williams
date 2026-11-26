"""Sincronización con la Central de mantenimiento (fuera de la planta, por el enlace).

La Central es donde decide la gente: el planificador aprueba o rechaza, el supervisor cierra, el inspector certifica u
observa. No está en la PC de planta: la PC la alcanza solo por el proxy `enlace:3128`. Cada `cada_s` segundos:

1. **Sube** lo que está en el `outbox` (cada cambio de una orden y el resultado de cada decisión), en orden. Es lo que
   el latido informa como `pendientes_sincronizar`: con el enlace caído crece, y vuelve a cero al volver.
2. **Baja** las decisiones nuevas, las registra (idempotentes por id: una decisión que vuelve a llegar no se aplica dos
   veces) y las aplica con `ServicioOrdenes`, que valida que la transición corresponda. El resultado (aplicada o
   rechazada, con el motivo) vuelve a la Central en el próximo ciclo.

Si la PC se apaga entre registrar y aplicar una decisión, al volver se aplica la que quedó registrada.
"""

from __future__ import annotations

import asyncio
import logging

import httpx

log = logging.getLogger(__name__)


class SincronizadorCentral:
    def __init__(self, repo, servicio, url: str, token: str | None = None, cada_s: float = 5.0,
                 timeout_s: float = 10.0, http: httpx.AsyncClient | None = None):
        self.repo, self.servicio = repo, servicio
        self.cada_s = cada_s
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        # trust_env=True: sale por HTTP_PROXY (enlace:3128). La Central no está en NO_PROXY: si el enlace se cae,
        # no se llega y lo pendiente espera.
        self._http = http or httpx.AsyncClient(base_url=url.rstrip("/"), timeout=timeout_s, trust_env=True,
                                               headers=headers)
        self.conectada = False
        self.contadores = {"subidos": 0, "decisiones": 0, "fallas": 0}

    async def aplicar_pendientes(self) -> None:
        """Decisiones registradas y todavía no aplicadas (también las que quedaron de antes de un reinicio)."""
        for d in await self.repo.decisiones_sin_aplicar():
            ok, resultado = await self.servicio.aplicar_decision(d)
            await self.repo.decision_cerrar(d["id"], "aplicada" if ok else "rechazada", resultado)
            self.contadores["decisiones"] += 1
            log.info("Decisión %s (%s %s): %s", d["id"], d["accion"], d["orden_id"], resultado)

    async def ciclo(self) -> None:
        pendientes = await self.repo.outbox_pendientes(100)
        if pendientes:
            r = await self._http.post("/api/sync", json={"items": [p["payload"] for p in pendientes]})
            r.raise_for_status()
            await self.repo.outbox_procesado([p["id"] for p in pendientes])
            self.contadores["subidos"] += len(pendientes)
        r = await self._http.get("/api/sync/decisiones")
        r.raise_for_status()
        for d in r.json().get("decisiones", []):
            await self.repo.decision_registrar({k: d.get(k) for k in ("id", "orden_id", "accion", "rol", "quien",
                                                                      "motivo")})
        await self.aplicar_pendientes()

    async def correr(self) -> None:
        await self.aplicar_pendientes()
        while True:
            try:
                await self.ciclo()
                if not self.conectada:
                    log.info("Central de mantenimiento conectada")
                self.conectada = True
            except (httpx.HTTPError, ValueError) as e:
                self.contadores["fallas"] += 1
                if self.conectada:
                    log.warning("Sin conexión con la Central (%s): lo pendiente espera al enlace", type(e).__name__)
                self.conectada = False
            await asyncio.sleep(self.cada_s)

    async def cerrar(self) -> None:
        await self._http.aclose()
