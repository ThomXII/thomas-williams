"""Certificación de la contratista: el monto del habilita sale de la orden y de la lista de precios de CT-SVP-2025, no
del cierre. Se valida contra los doce casos de `cierres_ejemplo.json` del repo oficial (si está)."""

import json
import re
from datetime import datetime

import pytest
from ordenes_dobles import AR, OFICIAL, catalogo

from sistema.dominio.certificacion import CierreDeclarado, OrdenCertificable, certificar
from sistema.dominio.materiales import PRECIOS_2022, PRECIOS_2025, lista_vigente

CAT = catalogo()
EJEMPLOS = OFICIAL / "datos" / "documentos" / "contrato" / "cierres_ejemplo.json"
CONTRATO = OFICIAL / "datos" / "documentos" / "contrato" / "CT-SVP-2025.md"


def test_lista_vigente_por_fecha_de_inicio():
    assert lista_vigente(datetime(2024, 12, 31, 23, 0, tzinfo=AR)) is PRECIOS_2022
    assert lista_vigente(datetime(2025, 1, 1, 0, 0, tzinfo=AR)) is PRECIOS_2025
    assert lista_vigente(datetime(2026, 11, 9, tzinfo=AR)) is PRECIOS_2025


def test_t_b_rod_sin_desvios_se_certifica_con_el_precio_cerrado():
    o = OrdenCertificable("OT-SIS-0001", "B-101", ["T-B-ROD"], {"TX-ROD-CIG": 1}, datetime(2026, 11, 9, tzinfo=AR))
    r = certificar(o, CierreDeclarado(["T-B-ROD"], {"TX-ROD-CIG": 1}, 15.5), CAT)
    assert r.estado == "Certificada" and r.monto_usd == 1150 and r.diferencias == []
    assert r.lista == "CT-SVP-2025"


def test_repuesto_extra_observa_y_el_monto_no_cambia():
    o = OrdenCertificable("OT-SIS-0001", "B-101", ["T-B-ROD"], {"TX-ROD-CIG": 1}, datetime(2026, 11, 9, tzinfo=AR))
    r = certificar(o, CierreDeclarado(["T-B-ROD"], {"TX-ROD-CIG": 1, "TX-SELLO-CAR": 1}, 16), CAT)
    assert r.estado == "Observada" and r.monto_usd == 1150 and "TX-SELLO-CAR" in r.motivo


def test_horas_de_mas_sin_registro_contra_lo_esperable():
    o = OrdenCertificable("OT-SIS-0002", "B-101", ["T-B-ALI"], {"ACO-ELAST-90": 1}, datetime(2026, 11, 9, tzinfo=AR))
    r = certificar(o, CierreDeclarado(["T-B-ALI"], {"ACO-ELAST-90": 1}, 9.5, horas_max_esperadas=7), CAT)
    assert r.estado == "Observada" and r.monto_usd == 780 and "9,5 h" in r.motivo


@pytest.mark.skipif(not CONTRATO.exists(), reason="sin el repo oficial")
def test_precios_iguales_a_los_del_contrato_oficial():
    texto = CONTRATO.read_text(encoding="utf-8")
    vigentes = re.search(r"### 2\.1.*?(?=###)", texto, re.S).group(0)
    viejos = re.search(r"### 2\.5.*?(?=>)", texto, re.S).group(0)
    for lista, tabla in ((PRECIOS_2025, vigentes), (PRECIOS_2022, viejos)):
        for item in lista.items:
            fila = next(x for x in tabla.splitlines() if x.startswith(f"| {item.item} "))
            precio = float(re.search(r"USD ([\d.]+)", fila).group(1).replace(".", ""))
            assert precio == item.precio_usd, (lista.contrato, item.item)


def _casos():
    if not EJEMPLOS.exists():
        return []
    return json.loads(EJEMPLOS.read_text(encoding="utf-8"))


@pytest.mark.skipif(not EJEMPLOS.exists(), reason="sin el repo oficial")
@pytest.mark.parametrize("caso", _casos(), ids=lambda c: c["orden_id"])
def test_cierres_de_ejemplo(caso):
    inicio = datetime.fromisoformat(caso["fecha_inicio"])
    # Las I-VIB del archivo son la ruta de las tres bombas ("Medí las tres bombas"; la OT-24-0010 se certificó por
    # tres aunque diga B-101): ítem por equipo medido.
    medidos = 3 if caso["tareas"] == ["I-VIB"] else 1
    orden = OrdenCertificable(caso["orden_id"], caso["equipo"], caso["tareas"],
                              {r["codigo"]: r["cantidad"] for r in caso["repuestos_orden"]}, inicio, medidos)
    cierre = CierreDeclarado(caso["tareas"], {r["codigo"]: r["cantidad"] for r in caso["repuestos_declarados"]},
                             caso["horas_declaradas"], monto_declarado_usd=caso["monto_declarado_usd"],
                             horas_registro=caso["horas_registro_ingreso"])
    r = certificar(orden, cierre, CAT)
    assert r.monto_usd == pytest.approx(caso["monto_habilita_usd"], abs=1)
    assert r.lista == caso["lista_aplicada"]
    assert r.estado == caso["estado"]
    assert len(r.diferencias) == len(caso["diferencias"])
    for esperada, dada in zip(caso["diferencias"], r.diferencias):
        clave = re.search(r"movilización|recargo|CT-SVP-2022|registro de ingreso|el doble|TX-SELLO-CAR", esperada)
        assert clave and clave.group(0) in dada, (esperada, dada)
