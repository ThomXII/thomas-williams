"""Confiabilidad (5.2): varias notas a la vez, la misma nota repetida (QoS 1) y un reinicio a mitad de camino.

Los ids salen de la nota (`dominio/ids.py`): el evento de la nota N sobre la B-102 es `EV-N-B-102` venga cuantas veces
venga, y el flujo de órdenes es `COR-EV-N-B-102`. Por eso un reintento o un reinicio no duplica nada (E3).
"""

from __future__ import annotations

import asyncio

from ordenes_dobles import SIN_RESERVA, T0, BusFalso, catalogo
from parte_dobles import CAT
from planta_contrato import EventoSistema, NotaRecorrida, TipoEvento
from test_deteccion import ApiSinRed, BusEventos, DbNotas

from sistema.dominio import ids
from sistema.herramientas import Ejecutor, Fuentes, registro
from sistema.observabilidad import trazas
from sistema.ordenes.analisis import Analizador, Revisor
from sistema.ordenes.flujo import FlujoOrdenes
from sistema.ordenes.repositorio import RepoOrdenesMemoria
from sistema.ordenes.servicio import ServicioOrdenes
from sistema.procesamiento.notas import ProcesadorNotas
from sistema.procesamiento.stt import Transcripcion

TEXTOS = {
    "N-01": "Sale agua a presión para todos lados en la descarga de la uno, me alejé.",
    "N-02": "La dos pierde por la empaquetadura.",
    "N-03": "Hay olor a gas cerca del separador.",
    "N-04": "La tres está parada, en reserva.",
    "N-05": "Sale humo del motor de la dos.",
    "N-06": "El filtro A da uno ocho de diferencial.",
    "N-07": "Todo normal en el tanque pulmón.",
    "N-08": "Sale agua a presión para todos lados por la brida de la tres.",
}


class SttLento:
    """Transcribe por la URL con una demora: las notas se pisan en el tiempo."""

    nombre = "doble"

    async def transcribir(self, audio: bytes) -> Transcripcion:
        await asyncio.sleep(0.01)
        nota = audio.decode().split("/")[-1].removesuffix(".wav")
        return Transcripcion(TEXTOS[nota], 1, 1.0, "doble")


class Api(ApiSinRed):
    async def descargar(self, url):
        return url.encode()


def _nota(i: str) -> NotaRecorrida:
    return NotaRecorrida(id=i, ts=T0, operador="Héctor", audio_url=f"/media/notas/{i}.wav", recorrida_id="REC-C")


async def test_muchas_notas_a_la_vez_con_repetidas_y_sin_duplicados():
    bus, db = BusEventos(), DbNotas()
    p = ProcesadorNotas(db, Api(), SttLento(), bus, CAT, 30.0)
    trabajadores = [asyncio.create_task(p.trabajar()) for _ in range(3)]       # tres trabajadores sobre la cola
    # Cada nota llega dos veces (QoS 1) y todas a la vez.
    await asyncio.gather(*(p.recibir(_nota(i)) for i in TEXTOS for _ in range(2)))
    for _ in range(200):
        if all(db.notas[i]["estado"] == "procesada" for i in TEXTOS):
            break
        await asyncio.sleep(0.01)
    for t in trabajadores:
        t.cancel()
    assert all(db.notas[i]["estado"] == "procesada" for i in TEXTOS)
    alertas = [m for t, m in bus.publicados if getattr(m, "tipo", None) == TipoEvento.alerta_seguridad]
    esperadas = {"N-01", "N-03", "N-05", "N-08"}
    assert sorted(a.id for a in alertas) == sorted(ids.evento_seguridad(n) for n in esperadas)   # una por nota
    # Cada nota tiene su traza propia (correlation ID derivado de la nota), sin mezclarse.
    for n in TEXTOS:
        spans = [s for s in trazas.de_traza(f"COR-{n}") if s["nombre"] == "nota.procesar"]
        assert len(spans) == 1 and spans[0]["atributos"]["pia3.nota_id"] == n


class Planta:
    async def planta(self):
        return {"equipos": [], "sensores": []}

    async def historial_ordenes(self, equipo=None, desde=None, hasta=None):
        return []

    async def historian(self, *a, **k):
        return []


def _sistema(repo, bus):
    cat = catalogo()
    ejecutor = Ejecutor(Fuentes(planta=Planta()), registro(), espera_reintento_s=0)

    async def materiales():
        return cat

    async def bombas():
        return dict(SIN_RESERVA)

    servicio = ServicioOrdenes(repo, bus, materiales, bombas, reloj=lambda: None)
    return FlujoOrdenes(repo, servicio, Analizador(ejecutor, None, repo), Revisor(ejecutor), materiales,
                        espera_fotos_s=0)


async def test_escalados_concurrentes_y_reinicio_no_duplican_ordenes():
    repo, bus = RepoOrdenesMemoria(), BusFalso()
    flujo = _sistema(repo, bus)
    eventos = []
    for n, (eq, obs) in enumerate([("B-102", "pierde por la empaquetadura"), ("B-101", "chirrido de correas"),
                                   ("F-201A", "diferencial alto")]):
        nota = f"N-1{n}"
        eventos.append((EventoSistema(id=ids.evento_parte(nota, eq), ts=T0, tipo=TipoEvento.escalado, equipo=eq,
                                      origen="parte", nota_ids=[nota], resumen=f"{eq}: el operador informó: {obs}"),
                        {"equipo": eq, "motivos": [f"el operador informó: {obs}"], "confirmado": True,
                         "filas": [{"tag": eq, "variable": "ruido", "observacion": obs}], "fotos": [],
                         "tendencias": {}}))
    # Cada escalado llega tres veces, todos a la vez.
    await asyncio.gather(*(flujo.recibir(e, c) for e, c in eventos for _ in range(3)))
    # El proceso "muere" a mitad de camino: se procesa solo un paso de cada flujo…
    for _ in range(len(eventos)):
        fid = flujo.cola.get_nowait()
        flujo._en_cola.discard(fid)
        await flujo.procesar(fid)
    # …y arranca otro con lo que quedó en el repositorio (los mismos escalados vuelven a llegar).
    flujo2 = _sistema(repo, bus)
    await flujo2.reanudar()
    await asyncio.gather(*(flujo2.recibir(e, c) for e, c in eventos))
    while not flujo2.cola.empty():
        fid = flujo2.cola.get_nowait()
        flujo2._en_cola.discard(fid)
        await flujo2.procesar(fid)
    ordenes = await repo.listar()
    claves = [(o.equipo, tuple(o.tareas)) for o in ordenes]
    assert len(claves) == len(set(claves)) and {o.equipo for o in ordenes} <= {"B-102", "B-101", "F-201A"}
    assert len(repo.flujos) == 3                               # un flujo por escalado, id derivado del evento
    assert all(f["id"] == f"COR-{f['evento_id']}" for f in repo.flujos.values())
