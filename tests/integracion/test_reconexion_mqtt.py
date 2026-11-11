"""Reconexión real contra un broker Mosquitto descartable (nunca el de la planta).

Se corre a mano, con un broker propio:

    docker run -d --rm --name mqtt-prueba -p 18830:1883 eclipse-mosquitto:2.0.20 mosquitto -c /mosquitto-no-auth.conf
    MQTT_PRUEBA_PUERTO=18830 MQTT_PRUEBA_CONTENEDOR=mqtt-prueba pytest tests/integracion -v
    docker stop mqtt-prueba

El test reinicia ese contenedor para cortar la conexión. En Git Bash (Windows), anteponer MSYS_NO_PATHCONV=1 al
`docker run` para que no reescriba la ruta del archivo de configuración.
"""

import asyncio
import json
import os
import subprocess
from datetime import datetime, timezone

import aiomqtt
import pytest
from planta_contrato import EstadoSistema, Topicos

from sistema.integraciones.mqtt import BusPlanta

PUERTO = os.environ.get("MQTT_PRUEBA_PUERTO")
CONTENEDOR = os.environ.get("MQTT_PRUEBA_CONTENEDOR")

pytestmark = pytest.mark.skipif(not (PUERTO and CONTENEDOR), reason="Necesita un broker descartable (ver docstring)")

LECTURA = {"tag": "B-102", "variable": "presion_descarga", "valor": 110.0, "unidad": "kg/cm2",
           "ts": "2026-11-05T09:40:00+00:00", "calidad": "buena"}


def _correr(coro):
    # aiomqtt (paho) necesita un loop con add_reader: en Windows, SelectorEventLoop.
    with asyncio.Runner(loop_factory=asyncio.SelectorEventLoop) as r:
        return r.run(coro)


async def _esperar(cond, timeout=20.0):
    loop = asyncio.get_running_loop()
    fin = loop.time() + timeout
    while not cond():
        if loop.time() > fin:
            raise TimeoutError
        await asyncio.sleep(0.1)


async def _escenario():
    bus = BusPlanta("localhost", int(PUERTO), "prueba-reconexion", keepalive_s=5, reconexion_max_s=2)
    tareas = bus.tareas()
    recibidos: list[str] = []

    async def observador():
        while True:
            try:
                async with aiomqtt.Client("localhost", int(PUERTO), identifier="observador") as c:
                    await c.subscribe(Topicos.ESTADO, qos=1)
                    async for m in c.messages:
                        recibidos.append(m.payload.decode())
            except aiomqtt.MqttError:
                await asyncio.sleep(0.5)

    obs = asyncio.create_task(observador())
    try:
        await asyncio.wait_for(bus.conectado.wait(), 10)

        # 1. Entrada: una lectura por planta/sensores/# llega validada a la cola de sensores.
        async with aiomqtt.Client("localhost", int(PUERTO), identifier="planta-falsa") as p:
            await p.publish("planta/sensores/B-102/presion_descarga", json.dumps(LECTURA), qos=1)
        rec = await asyncio.wait_for(bus.sensores.get(), 10)
        assert rec.valido and rec.modelo.valor == 110.0

        # 2. Corte: se reinicia el broker; el bus detecta la caída y vuelve a conectarse y suscribirse solo.
        subprocess.run(["docker", "restart", "-t", "0", CONTENEDOR], check=True, capture_output=True)
        await _esperar(lambda: bus.reconexiones >= 1 and bus.conectado.is_set(), 30)

        # 3. Después de reconectar: la suscripción sigue viva y lo que se publica sale y valida.
        async with aiomqtt.Client("localhost", int(PUERTO), identifier="planta-falsa") as p:
            await p.publish("planta/sensores/B-102/presion_descarga", json.dumps({**LECTURA, "valor": 111.0}), qos=1)
        rec = await asyncio.wait_for(bus.sensores.get(), 10)
        assert rec.modelo.valor == 111.0

        await asyncio.sleep(2)   # el observador también perdió la conexión: le damos tiempo a volver
        e = EstadoSistema(ts=datetime.now(timezone.utc), sistema="prueba", enlace_ok=False, pendientes_sincronizar=0)
        assert await bus.publicar(Topicos.ESTADO, e, descartable=True)
        await _esperar(lambda: any('"sistema":"prueba"' in r for r in recibidos), 15)
        EstadoSistema.model_validate_json(recibidos[-1])
        return bus.reconexiones
    finally:
        for t in [*tareas, obs]:
            t.cancel()
        await asyncio.gather(*tareas, obs, return_exceptions=True)


def test_reconecta_y_resuscribe_tras_reinicio_del_broker():
    assert _correr(_escenario()) >= 1
