"""Latido (sistema/estado): contenido válido contra el contrato, reloj de la planta y cadencia fija."""

import asyncio
import time
from datetime import datetime, timezone

from planta_contrato import EstadoSistema, Topicos

from sistema.agente import Agente
from sistema.config import Config
from sistema.integraciones.mqtt import serializar


def _agente(**kw) -> Agente:
    a = Agente(Config(latido_s=kw.pop("latido_s", 0.05), latido_primer_tope_s=0.01, **kw))
    a.enlace.ok = True
    return a


class DbFalsa:
    def __init__(self, pendientes=3, falla=False):
        self.pendientes, self.falla = pendientes, falla

    async def pendientes_sincronizar(self):
        if self.falla:
            raise ConnectionError("base caída")
        return self.pendientes


async def test_estado_usa_reloj_de_la_planta_y_pendientes():
    a = _agente(sistema_nombre="equipo-x")
    a.db = DbFalsa(pendientes=7)
    ts = datetime(2026, 11, 5, 14, 0, tzinfo=timezone.utc)
    a.bus.ultimo_ts_planta = ts
    e = await a.estado()
    assert (e.ts, e.sistema, e.enlace_ok, e.pendientes_sincronizar) == (ts, "equipo-x", True, 7)
    assert EstadoSistema.model_validate_json(serializar(Topicos.ESTADO, e)) == e


async def test_estado_sale_igual_si_la_base_falla():
    a = _agente()
    a.db = DbFalsa(pendientes=4)
    await a.estado()
    a.db.falla = True
    assert (await a.estado()).pendientes_sincronizar == 4   # último valor conocido


async def test_latido_periodico_y_validado():
    a = _agente(latido_s=0.05)
    a.bus.conectado.set()
    a.listo.set()
    tarea = asyncio.create_task(a._latido())
    await asyncio.sleep(0.23)
    tarea.cancel()
    salidas = [a.bus._salida.get_nowait() for _ in range(a.bus._salida.qsize())]
    assert 4 <= len(salidas) <= 6                       # 0, 50, 100, 150, 200 ms
    assert all(s.topico == "sistema/estado" for s in salidas)
    for s in salidas:
        EstadoSistema.model_validate_json(s.payload)


async def test_cadencia_no_deriva_aunque_armar_el_latido_tarde():
    a = _agente(latido_s=0.1)
    a.bus.conectado.set()
    a.listo.set()
    marcas = []
    original = a.estado

    async def lento():
        marcas.append(time.monotonic())
        await asyncio.sleep(0.04)                       # 40 % del período
        return await original()

    a.estado = lento
    tarea = asyncio.create_task(a._latido())
    await asyncio.sleep(0.55)
    tarea.cancel()
    intervalos = [b - x for x, b in zip(marcas, marcas[1:])]
    assert len(intervalos) >= 4
    assert all(abs(i - 0.1) < 0.03 for i in intervalos), intervalos
