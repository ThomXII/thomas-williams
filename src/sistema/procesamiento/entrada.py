"""Consumo de lo que entra desde la planta: registro persistente y reparto por tipo de mensaje.

- `Despachador`: cada mensaje (no sensor) se registra en `entradas`, válido o no, y los válidos se reparten a su
  manejador. Un error en un mensaje se registra y no frena a los siguientes.
- `IngestaSensores`: junta las lecturas en lotes (por cantidad o por tiempo) y las inserta de una vez; las inválidas
  van a `entradas` con su error. Si la base no responde, reintenta el lote sin bloquear la recepción MQTT
  (la cola del bus está acotada y descarta lo más viejo).
"""

from __future__ import annotations

import asyncio
import logging
from collections import Counter
from collections.abc import Awaitable, Callable
from typing import Protocol

from pydantic import BaseModel

from ..integraciones.mqtt import Recepcion

log = logging.getLogger(__name__)

Manejador = Callable[[BaseModel, Recepcion], Awaitable[None]]


class RegistroEntradas(Protocol):
    async def registrar_entrada(self, rec: Recepcion) -> bool: ...
    async def insertar_lecturas(self, recs: list[Recepcion]) -> None: ...


class Despachador:
    def __init__(self, cola: asyncio.Queue, registro: RegistroEntradas):
        self.cola = cola
        self.registro = registro
        self.manejadores: dict[type[BaseModel], Manejador] = {}
        self.contadores: Counter[str] = Counter()

    def manejar(self, modelo: type[BaseModel], manejador: Manejador) -> None:
        self.manejadores[modelo] = manejador

    async def procesar(self, rec: Recepcion) -> None:
        duplicado = False
        try:
            duplicado = await self.registro.registrar_entrada(rec)
        except Exception:  # noqa: BLE001 - sin registro se sigue procesando: la seguridad no espera a la base
            self.contadores["error_registro"] += 1
            log.exception("No se pudo registrar la entrada de %s", rec.topico)

        if not rec.valido:
            self.contadores["invalidos"] += 1
            return
        self.contadores[rec.tipo] += 1
        if duplicado:
            # Los manejadores son idempotentes igual; esto solo deja constancia.
            log.info("%s %s repetido", rec.tipo, rec.mensaje_id)

        manejador = self.manejadores.get(type(rec.modelo))
        if manejador is None:
            log.debug("Sin manejador todavía para %s (queda registrado)", rec.topico)
            return
        try:
            await manejador(rec.modelo, rec)
        except Exception:  # noqa: BLE001 - un mensaje malo no frena a los demás
            self.contadores["error_manejador"] += 1
            log.exception("Error manejando %s %s", rec.tipo, rec.mensaje_id)

    async def correr(self) -> None:
        while True:
            rec = await self.cola.get()
            await self.procesar(rec)


class IngestaSensores:
    def __init__(self, cola: asyncio.Queue, registro: RegistroEntradas, lote_max: int = 500,
                 espera_max_s: float = 1.0, reintento_s: float = 2.0,
                 al_recibir: Callable[[list[BaseModel]], Awaitable[None]] | None = None):
        self.cola = cola
        self.registro = registro
        # La detección ve cada lote antes de guardarlo: no depende de que la base responda.
        self.al_recibir = al_recibir
        self.lote_max = lote_max
        self.espera_max_s = espera_max_s
        self.reintento_s = reintento_s
        self.insertadas = 0
        self.invalidas = 0

    async def _juntar(self) -> list[Recepcion]:
        """Espera la primera lectura y junta las que lleguen hasta `lote_max` o `espera_max_s`."""
        lote = [await self.cola.get()]
        loop = asyncio.get_running_loop()
        limite = loop.time() + self.espera_max_s
        while len(lote) < self.lote_max:
            restante = limite - loop.time()
            if restante <= 0:
                break
            try:
                lote.append(await asyncio.wait_for(self.cola.get(), restante))
            except asyncio.TimeoutError:
                break
        return lote

    async def guardar(self, lote: list[Recepcion]) -> None:
        """Guarda el lote y lo va vaciando: si falla a mitad, el reintento no repite lo que ya se guardó."""
        validas = [r for r in lote if r.valido]
        if validas:
            await self.registro.insertar_lecturas(validas)   # idempotente por (tag, variable, ts)
            self.insertadas += len(validas)
            lote[:] = [r for r in lote if not r.valido]
        while lote:
            await self.registro.registrar_entrada(lote[0])
            self.invalidas += 1
            lote.pop(0)

    async def correr(self) -> None:
        while True:
            lote = await self._juntar()
            if self.al_recibir is not None:
                try:
                    await self.al_recibir([r.modelo for r in lote if r.valido])
                except Exception:  # noqa: BLE001 - un error de detección no frena la ingesta
                    log.exception("Error en la detección sobre un lote de sensores")
            while True:
                try:
                    await self.guardar(lote)
                    break
                except Exception as e:  # noqa: BLE001 - base caída o reiniciando: se reintenta el mismo lote
                    log.warning("No se pudo guardar un lote de %s lecturas (%s); reintento en %.0f s",
                                len(lote), e, self.reintento_s)
                    await asyncio.sleep(self.reintento_s)
