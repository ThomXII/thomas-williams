"""Entrada desde la planta: validación contra planta_contrato, suscripciones, registro y despacho."""

import asyncio
import json
from datetime import datetime, timezone

import pytest
from planta_contrato import (
    EstadoEnergia,
    LecturaSensor,
    NotaCierre,
    NotaRecorrida,
    RespuestaOperador,
    Topicos,
)

from sistema.integraciones.mqtt import SUSCRIPCIONES, TOPICO_SENSORES, BusPlanta, interpretar
from sistema.procesamiento.entrada import Despachador, IngestaSensores

TS = "2026-11-05T09:40:00+00:00"
NOTA = {"id": "NOTA-00001", "ts": TS, "operador": "Héctor", "audio_url": "/media/notas/NOTA-00001.wav",
        "fotos": [], "recorrida_id": "REC-0001"}
RESPUESTA = {"id": "RESP-1", "ts": TS, "mensaje_id": "MT-1", "operador": "Héctor", "texto": "sí, la uno",
             "audio_url": None}
LECTURA = {"tag": "B-102", "variable": "presion_descarga", "valor": 112.5, "unidad": "kg/cm2", "ts": TS,
           "calidad": "buena"}


def _b(d) -> bytes:
    return json.dumps(d).encode()


# ------------------------------------------------------------------------------------------- suscripciones

def test_suscripciones_pedidas_por_la_etapa():
    topicos = {t for t, _ in SUSCRIPCIONES}
    assert {"planta/recorridas", "planta/respuestas", "planta/sensores/#"} <= topicos
    assert TOPICO_SENSORES == "planta/sensores/#"
    # Los sensores en QoS 0 (volumen), el resto en QoS 1.
    assert dict(SUSCRIPCIONES)["planta/sensores/#"] == 0
    assert dict(SUSCRIPCIONES)["planta/recorridas"] == 1


# ------------------------------------------------------------------------------------------- validación

@pytest.mark.parametrize("topico,payload,modelo", [
    (Topicos.RECORRIDAS, NOTA, NotaRecorrida),
    (Topicos.RESPUESTAS, RESPUESTA, RespuestaOperador),
    (Topicos.CIERRES, {"id": "C-1", "ts": TS, "orden_id": "OT-1", "tecnico": "Ana", "empresa": "propio",
                       "audio_url": None}, NotaCierre),
    (Topicos.ENERGIA, {"ts": TS, "hay_energia": False}, EstadoEnergia),
    ("planta/sensores/B-102/presion_descarga", LECTURA, LecturaSensor),
])
def test_cada_topico_valida_con_su_modelo_del_contrato(topico, payload, modelo):
    rec = interpretar(topico, _b(payload))
    assert rec.valido and isinstance(rec.modelo, modelo)
    assert rec.tipo == modelo.__name__
    assert rec.ts_planta == datetime(2026, 11, 5, 9, 40, tzinfo=timezone.utc)


def test_sensor_sin_dato_es_valido():
    rec = interpretar("planta/sensores/B-102/presion_descarga", _b({**LECTURA, "valor": None, "calidad": "sin_dato"}))
    assert rec.valido and rec.modelo.valor is None


@pytest.mark.parametrize("topico,payload,fragmento", [
    (Topicos.RECORRIDAS, b"no es json", "Invalid JSON"),
    (Topicos.RECORRIDAS, _b({**NOTA, "extra": 1}), "extra"),             # el contrato prohíbe campos extra
    (Topicos.RESPUESTAS, _b({k: v for k, v in RESPUESTA.items() if k != "texto"}), "texto"),
    ("planta/sensores/B-102/presion_descarga", _b({**LECTURA, "calidad": "mala"}), "calidad"),
    ("planta/sensores/B-101/presion_descarga", _b(LECTURA), "no coincide"),   # tópico y payload distintos
    ("planta/desconocido", _b({}), "sin modelo"),
])
def test_mensajes_invalidos_se_marcan_con_su_error(topico, payload, fragmento):
    rec = interpretar(topico, payload)
    assert not rec.valido and rec.modelo is None
    assert fragmento.lower() in rec.error.lower()


def test_payload_no_json_se_guarda_crudo():
    rec = interpretar(Topicos.RECORRIDAS, b"\xff basura")
    assert rec.payload_json() == {"_crudo": "� basura"}


# ------------------------------------------------------------------------------------------- bus: recepción

def test_bus_reparte_sensores_y_resto_en_colas_distintas():
    bus = BusPlanta("broker", 1883, "test")
    bus._recibir("planta/sensores/B-102/presion_descarga", _b(LECTURA))
    bus._recibir(Topicos.RECORRIDAS, _b(NOTA))
    bus._recibir(Topicos.RECORRIDAS, b"{}")               # inválido: también se entrega, para registrarlo
    assert bus.sensores.qsize() == 1 and bus.entrada.qsize() == 2
    assert bus.ultimo_ts_planta == datetime(2026, 11, 5, 9, 40, tzinfo=timezone.utc)


def test_cola_de_sensores_llena_descarta_lo_mas_viejo():
    bus = BusPlanta("broker", 1883, "test", sensores=asyncio.Queue(maxsize=2))
    for i in range(3):
        bus._recibir("planta/sensores/B-102/presion_descarga", _b({**LECTURA, "valor": float(i)}))
    assert [bus.sensores.get_nowait().modelo.valor for _ in range(2)] == [1.0, 2.0]
    assert bus.descartados == 1


async def test_latido_descartable_no_se_encola_sin_conexion():
    from planta_contrato import EstadoSistema
    bus = BusPlanta("broker", 1883, "test")
    e = EstadoSistema(ts=TS, sistema="s", enlace_ok=True, pendientes_sincronizar=0)
    assert await bus.publicar(Topicos.ESTADO, e, descartable=True) is False
    bus.conectado.set()
    assert await bus.publicar(Topicos.ESTADO, e, descartable=True) is True
    assert bus._salida.qsize() == 1


# ------------------------------------------------------------------------------------------- despacho

class RegistroFalso:
    def __init__(self, falla_registro: int = 0, falla_lecturas: int = 0):
        self.entradas, self.lecturas, self._vistos = [], [], set()
        self.falla_registro, self.falla_lecturas = falla_registro, falla_lecturas

    async def registrar_entrada(self, rec):
        if self.falla_registro:
            self.falla_registro -= 1
            raise ConnectionError("base caída")
        clave = (rec.topico, rec.mensaje_id)
        dup = rec.valido and rec.mensaje_id is not None and clave in self._vistos
        if rec.valido and rec.mensaje_id:
            self._vistos.add(clave)
        self.entradas.append((rec, dup))
        return dup

    async def insertar_lecturas(self, recs):
        if self.falla_lecturas:
            self.falla_lecturas -= 1
            raise ConnectionError("base caída")
        self.lecturas.extend(recs)


async def test_despachador_registra_todo_y_reparte_solo_lo_valido():
    reg, recibidas = RegistroFalso(), []
    d = Despachador(asyncio.Queue(), reg)

    async def manejar_nota(nota, rec):
        recibidas.append(nota.id)

    d.manejar(NotaRecorrida, manejar_nota)
    for payload in (_b(NOTA), b"{}", _b(NOTA)):
        await d.procesar(interpretar(Topicos.RECORRIDAS, payload))
    await d.procesar(interpretar(Topicos.RESPUESTAS, _b(RESPUESTA)))   # sin manejador: solo se registra

    assert len(reg.entradas) == 4
    assert [dup for _, dup in reg.entradas] == [False, False, True, False]
    assert recibidas == ["NOTA-00001", "NOTA-00001"]   # el manejador es idempotente; el registro marca el dup
    assert d.contadores["invalidos"] == 1 and d.contadores["RespuestaOperador"] == 1


async def test_despachador_sigue_si_falla_la_base_o_un_manejador():
    reg = RegistroFalso(falla_registro=1)
    d = Despachador(asyncio.Queue(), reg)
    llamadas = []

    async def explota(nota, rec):
        llamadas.append(nota.id)
        raise RuntimeError("bug")

    d.manejar(NotaRecorrida, explota)
    await d.procesar(interpretar(Topicos.RECORRIDAS, _b(NOTA)))   # sin registro, pero la nota se procesa igual
    await d.procesar(interpretar(Topicos.RECORRIDAS, _b({**NOTA, "id": "NOTA-00002"})))
    assert llamadas == ["NOTA-00001", "NOTA-00002"]
    assert d.contadores["error_registro"] == 1 and d.contadores["error_manejador"] == 2


# ------------------------------------------------------------------------------------------- ingesta sensores

def _lectura(i: int, valida: bool = True):
    payload = {**LECTURA, "valor": float(i), "ts": f"2026-11-05T09:{i:02d}:00+00:00"}
    if not valida:
        payload["calidad"] = "rota"
    return interpretar("planta/sensores/B-102/presion_descarga", _b(payload))


async def test_ingesta_junta_por_cantidad_y_separa_invalidas():
    cola = asyncio.Queue()
    for i in range(5):
        cola.put_nowait(_lectura(i, valida=i != 2))
    reg = RegistroFalso()
    ing = IngestaSensores(cola, reg, lote_max=5, espera_max_s=5)
    lote = await ing._juntar()
    assert len(lote) == 5
    await ing.guardar(lote)
    assert len(reg.lecturas) == 4 and len(reg.entradas) == 1 and not reg.entradas[0][0].valido
    assert ing.insertadas == 4 and ing.invalidas == 1


async def test_ingesta_corta_el_lote_por_tiempo():
    cola = asyncio.Queue()
    cola.put_nowait(_lectura(1))
    ing = IngestaSensores(cola, RegistroFalso(), lote_max=500, espera_max_s=0.05)
    assert len(await asyncio.wait_for(ing._juntar(), 1)) == 1


async def test_ingesta_reintenta_el_lote_si_la_base_falla():
    cola = asyncio.Queue()
    for i in range(3):
        cola.put_nowait(_lectura(i))
    reg = RegistroFalso(falla_lecturas=2)
    ing = IngestaSensores(cola, reg, lote_max=3, espera_max_s=0.05, reintento_s=0.01)
    tarea = asyncio.create_task(ing.correr())
    for _ in range(100):
        if reg.lecturas:
            break
        await asyncio.sleep(0.01)
    tarea.cancel()
    assert len(reg.lecturas) == 3 and ing.insertadas == 3
