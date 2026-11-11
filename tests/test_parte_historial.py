"""Límites de alarma (en código) e historial de 45 días del sensor (atípicos), con la ventana en el ts de la nota."""

from datetime import timedelta

import pytest
from parte_dobles import CAT, TS, ApiFalsa

from sistema.dominio.parte import Fila
from sistema.procesamiento.historial import Historial, alarma


def descarga(tag, valor, unidad):
    return Fila(tag=tag, variable="presion_descarga_local", valor=valor, unidad=unidad)


@pytest.mark.parametrize("fila,esperado", [
    (descarga("B-101", 112, "kg/cm2"), None),
    (descarga("B-101", 126, "kg/cm2"), "alta"),          # alarma_alta 125 kg/cm²
    (descarga("B-101", 94, "kg/cm2"), "baja"),           # alarma_baja 95
    (descarga("B-102", 1640, "psi"), None),              # 1640 psi = 115,3 kg/cm²
    (descarga("B-102", 1800, "psi"), "alta"),            # 1800 psi = 126,6 kg/cm²
    (descarga("B-103", 124, "bar"), "alta"),             # 124 bar = 126,4 kg/cm²
    (Fila(tag="F-201A", variable="presion_diferencial", valor=1.6, unidad="kg/cm2"), "alta"),
    (Fila(tag="F-201A", variable="presion_diferencial", valor=0.1, unidad="kg/cm2"), "baja"),
    (Fila(tag="B-101", variable="temperatura_rodamiento_ir", valor=95, unidad="degC"), None),   # sin sensor
    (Fila(tag="B-101", variable="goteo_empaquetadura", observacion="goteo"), None),
])
def test_limites_de_alarma_en_codigo(fila, esperado):
    assert alarma(fila, CAT) == esperado


def _normal(base=112.0, n=600):
    return [base + ((i % 21) - 10) * 0.25 for i in range(n)]      # 109,5 a 114,5 kg/cm²


async def test_atipico_contra_45_dias_con_la_ventana_en_el_ts_de_la_nota():
    api = ApiFalsa({("B-101", "presion_descarga"): _normal(), ("B-102", "presion_descarga"): _normal()})
    h = Historial(api)
    filas = await h.anotar([descarga("B-101", 140, "kg/cm2"), descarga("B-102", 1600, "psi")], TS, CAT)
    assert filas[0].atipico is not None and filas[0].atipico.muestras == 600
    assert filas[0].alarma == "alta"
    assert filas[1].atipico is None                             # 1600 psi = 112,5 kg/cm²: lo de siempre
    tag, variable, desde, hasta = api.consultas[0]
    assert (tag, variable, hasta, hasta - desde) == ("B-101", "presion_descarga", TS, timedelta(days=45))


async def test_un_valor_bajo_tambien_es_atipico():
    h = Historial(ApiFalsa({("B-101", "presion_descarga"): _normal()}))
    [f] = await h.anotar([descarga("B-101", 100, "kg/cm2")], TS, CAT)
    assert f.atipico is not None and f.alarma is None            # atípico pero dentro de los límites de alarma


async def test_bomba_parada_en_el_historial_no_cuenta_como_rango_normal():
    h = Historial(ApiFalsa({("B-101", "presion_descarga"): [0.0] * 300 + _normal(n=300)}))
    [f] = await h.anotar([descarga("B-101", 113, "kg/cm2")], TS, CAT)
    assert f.atipico is None


async def test_historial_caido_o_corto_no_marca_nada():
    h = Historial(ApiFalsa(historial_cae=True))
    [f] = await h.anotar([descarga("B-101", 140, "kg/cm2")], TS, CAT)
    assert f.atipico is None and f.alarma == "alta" and h.errores == 1
    h = Historial(ApiFalsa({("B-101", "presion_descarga"): _normal(n=10)}))
    [f] = await h.anotar([descarga("B-101", 140, "kg/cm2")], TS, CAT)
    assert f.atipico is None


async def test_cache_por_reloj_de_planta():
    api = ApiFalsa({("B-101", "presion_descarga"): _normal()})
    h = Historial(api)
    await h.anotar([descarga("B-101", 112, "kg/cm2")], TS, CAT)
    await h.anotar([descarga("B-101", 113, "kg/cm2")], TS + timedelta(hours=1), CAT)
    assert len(api.consultas) == 1
    await h.anotar([descarga("B-101", 113, "kg/cm2")], TS + timedelta(hours=7), CAT)
    assert len(api.consultas) == 2
