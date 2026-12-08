"""Confiabilidad (5.2): backoff con jitter, circuit breaker por dependencia del enlace y sincronización con la Central
que no pierde ni duplica nada cuando el enlace se cae y vuelve."""

from __future__ import annotations

import httpx
import pytest

from sistema.integraciones.resiliencia import (ABIERTO, CERRADO, SEMIABIERTO, Backoff, CircuitBreaker,
                                               CircuitoAbierto, es_transitorio)
from sistema.observabilidad import auditoria, metricas
from sistema.ordenes.sincronizacion import SincronizadorCentral


class Reloj:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def _sin_azar(a, b):
    return b              # el techo: determinista


def _error(codigo: int) -> httpx.HTTPStatusError:
    r = httpx.Response(codigo, request=httpx.Request("GET", "http://central/api"))
    return httpx.HTTPStatusError(str(codigo), request=r.request, response=r)


# ------------------------------------------------------------------------------------------ backoff

def test_backoff_full_jitter_acotado():
    b = Backoff(base_s=1, tope_s=30)
    assert [b.techo(i) for i in range(7)] == [1, 2, 4, 8, 16, 30, 30]
    for i in range(10):
        assert 0 <= b.espera(i) <= b.techo(i)
    assert b.espera(3, azar=lambda a, c: c) == 8


@pytest.mark.parametrize("error,transitorio", [
    (httpx.ConnectError("proxy"), True), (httpx.ReadTimeout("lento"), True), (_error(503), True),
    (_error(429), True), (_error(408), True), (_error(401), False), (_error(403), False), (_error(422), False),
])
def test_clasificacion_de_errores(error, transitorio):
    assert es_transitorio(error) is transitorio


# ------------------------------------------------------------------------------------------ breaker

def test_breaker_abre_tras_tres_fallas_y_prueba_una_vez():
    reloj = Reloj()
    b = CircuitBreaker("prueba", umbral_fallas=3, abierto_s=15, reloj=reloj, azar=_sin_azar)
    for _ in range(2):
        assert b.deja_pasar()
        b.falla(httpx.ConnectError("x"))
    assert b.estado == CERRADO
    b.falla(httpx.ConnectError("x"))
    assert b.estado == ABIERTO and not b.deja_pasar()
    reloj.t += 15
    assert b.estado == SEMIABIERTO
    assert b.deja_pasar() and not b.deja_pasar()      # una sola llamada de prueba
    b.exito()
    assert b.estado == CERRADO and b.deja_pasar()


def test_breaker_la_espera_crece_si_la_prueba_falla():
    reloj = Reloj()
    b = CircuitBreaker("prueba", umbral_fallas=1, abierto_s=10, max_abierto_s=35, reloj=reloj, azar=_sin_azar)
    esperas = []
    for _ in range(4):
        b.deja_pasar()
        b.falla(httpx.ConnectError("x"))
        esperas.append(b.reintenta_en_s())
        reloj.t += b.reintenta_en_s()
    assert esperas == [10, 20, 35, 35]


def test_breaker_no_abre_por_cuota_ni_por_errores_permanentes():
    b = CircuitBreaker("prueba", umbral_fallas=2)
    for e in (_error(429), _error(429), _error(401), _error(401), ValueError("json")):
        b.falla(e)
    assert b.estado == CERRADO


async def test_breaker_abierto_falla_rapido_sin_llamar():
    reloj = Reloj()
    b = CircuitBreaker("prueba", umbral_fallas=1, abierto_s=30, reloj=reloj, azar=_sin_azar)
    llamadas = 0

    async def caida():
        nonlocal llamadas
        llamadas += 1
        raise httpx.ConnectError("enlace caído")

    with pytest.raises(httpx.ConnectError):
        await b.llamar(caida)
    with pytest.raises(CircuitoAbierto):
        await b.llamar(caida)
    assert llamadas == 1


def test_breakers_por_dependencia_independientes_y_auditados():
    auditoria.reiniciar()
    central, vision = CircuitBreaker("central-x", umbral_fallas=1), CircuitBreaker("vision-x", umbral_fallas=1)
    vision.falla(httpx.ConnectError("nvidia"))
    assert vision.estado == ABIERTO and central.estado == CERRADO
    cambios = auditoria.de("enlace.breaker")
    assert [(c["objeto"], c["resultado"]) for c in cambios] == [("vision-x", ABIERTO)]
    assert metricas.instantanea()["gauges"]["breaker_estado{dependencia=vision-x}"] == 2


# ------------------------------------------------------------------------------------------ Central por el enlace

class RepoSync:
    def __init__(self):
        self.outbox = [{"id": i, "payload": {"orden": f"OT-SIS-{i:04d}"}} for i in range(1, 4)]
        self.subidos: list[dict] = []
        self.decisiones: dict[str, dict] = {}

    async def outbox_pendientes(self, n):
        return self.outbox[:n]

    async def outbox_procesado(self, ids):
        self.outbox = [x for x in self.outbox if x["id"] not in ids]

    async def decision_registrar(self, d):
        self.decisiones.setdefault(d["id"], d | {"estado": "pendiente"})

    async def decisiones_sin_aplicar(self):
        return [d for d in self.decisiones.values() if d["estado"] == "pendiente"]

    async def decision_cerrar(self, i, estado, resultado):
        self.decisiones[i]["estado"] = estado


class Servicio:
    def __init__(self):
        self.aplicadas: list[str] = []

    async def aplicar_decision(self, d):
        self.aplicadas.append(d["id"])
        return True, "ok"


def _central(estado: dict, repo: RepoSync):
    def manejar(req: httpx.Request) -> httpx.Response:
        if not estado["arriba"]:
            raise httpx.ConnectError("enlace caído", request=req)
        if req.url.path == "/api/sync":
            repo.subidos.extend(__import__("json").loads(req.content)["items"])
            return httpx.Response(200, json={"ok": True})
        return httpx.Response(200, json={"decisiones": [{"id": "DEC-1", "orden_id": "OT-SIS-0001",
                                                          "accion": "aprobar", "rol": "planificador"}]})
    return httpx.AsyncClient(base_url="http://central:8200", transport=httpx.MockTransport(manejar))


async def test_enlace_caido_abre_el_breaker_y_al_volver_sube_todo_una_vez():
    estado, repo, servicio, reloj = {"arriba": False}, RepoSync(), Servicio(), Reloj()
    s = SincronizadorCentral(repo, servicio, "http://central:8200", http=_central(estado, repo),
                             breaker=CircuitBreaker("central-prueba", umbral_fallas=3, abierto_s=15, reloj=reloj,
                                                    azar=_sin_azar),
                             backoff=Backoff(base_s=5, tope_s=60), cada_s=5)
    esperas = [await s.intentar() for _ in range(5)]
    assert s.breaker.estado == ABIERTO
    assert s.breaker.contadores["fallas"] == 3                 # después de abrir, ni se intenta
    assert all(e >= 5 for e in esperas) and len(repo.outbox) == 3 and repo.subidos == []
    estado["arriba"] = True
    reloj.t += 15                                              # semiabierto: prueba una vez
    assert await s.intentar() == 5
    assert s.breaker.estado == CERRADO and s.conectada
    assert [x["orden"] for x in repo.subidos] == ["OT-SIS-0001", "OT-SIS-0002", "OT-SIS-0003"]
    assert repo.outbox == [] and servicio.aplicadas == ["DEC-1"]
    await s.intentar()                                         # la misma decisión vuelve a llegar: no se reaplica
    assert servicio.aplicadas == ["DEC-1"] and len(repo.subidos) == 3
