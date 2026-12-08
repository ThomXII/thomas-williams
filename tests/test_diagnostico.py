"""Diagnóstico: causas en orden con evidencia y cita, el historial que cambia la causa, inspección cuando la evidencia
no alcanza, y los casos especiales F09 y F10. Las citas del catálogo existen y están vigentes en el corpus oficial."""

from datetime import date

import pytest
from ordenes_dobles import OFICIAL, RepoRagArchivo

from sistema.dominio.diagnostico import (CITA_HISTORIAL, CITA_SINTOMA, CITA_TENDENCIA_FILTRO, FALLAS, FotoAnalizada,
                                         Sintomas, diagnosticar)
from sistema.rag.buscador import Buscador
from sistema.rag.modelos import VerificarCita

CORPUS = OFICIAL / "datos" / "documentos"


def bomba(equipo="B-101", **k):
    return Sintomas(equipo=equipo, tipo_equipo="bomba", origen=k.pop("origen", "parte"), **k)


def ot(id_, fecha, equipo, tareas, aviso, trabajo=""):
    return {"id": id_, "cita": f"historial {id_}", "fecha": fecha, "equipo": equipo, "tareas": tareas,
            "aviso": aviso, "trabajo_realizado": trabajo}


def test_golpeteo_es_valvulas():
    dx = diagnosticar(bomba(observaciones=["golpeteo metálico"]))
    assert dx.principal.codigo == "F02" and dx.acciones[0].tareas == ["T-B-VAL"] and not dx.acciones[0].inspeccion
    assert "MBP-4 §6.4" in dx.principal.citas and dx.principal.falta_para_confirmar


def test_ruido_y_temperatura_de_rodamiento_es_rodamiento():
    s = bomba(observaciones=["ruido de rodamiento"], alarmas={"temperatura_rodamiento_ir": "alta", "vibracion": "alta"})
    dx = diagnosticar(s)
    assert dx.principal.codigo == "F03" and dx.acciones[0].tareas == ["T-B-ROD"]
    assert [c.codigo for c in dx.causas][:1] == ["F03"] and len(dx.causas) >= 3     # causas en orden


def test_vibracion_sola_no_alcanza_pide_analisis_de_vibraciones():
    dx = diagnosticar(bomba(alarmas={"vibracion": "alta"}, origen="sensor"))
    assert not dx.evidencia_suficiente
    assert dx.acciones[0].tareas == ["I-VIB"] and dx.acciones[0].inspeccion


def test_historial_b101_vibracion_que_no_se_fue_con_valvulas_es_el_acople():
    historial = [ot("OT-25-0024", "2025-03-06T10:00-03:00", "B-101", ["I-VIB"],
                    "b1 sigue vibrando despues de cambiar valulas", "tipico desalineacion. acople caliente 61 grados"),
                 ot("OT-25-0026", "2025-03-11T10:00-03:00", "B-101", ["T-B-ALI"], "alinear acople b-101")]
    dx = diagnosticar(bomba(alarmas={"vibracion": "alta"}, origen="sensor"), historial)
    assert dx.principal.codigo == "F06" and dx.acciones[0].tareas == ["T-B-ALI"]
    assert "historial OT-25-0024" in dx.principal.citas and CITA_HISTORIAL in dx.principal.citas


def test_historial_b103_empaquetadura_que_dura_semanas_es_el_embolo():
    historial = [ot("OT-25-0078", "2025-08-12T10:00-03:00", "B-103", ["T-B-EMP"], "b3 pierde x empaquetadura",
                    "se cmabio empaq. b3 x 4ta vez. dura 5 semanas"),
                 ot("OT-25-0065", "2025-07-01T10:00-03:00", "B-103", ["T-B-EMP"], "goteo fuerte",
                    "embolo 2 rayado, pedir embolo")]
    dx = diagnosticar(bomba("B-103", observaciones=["pérdida importante por empaquetadura"]), historial)
    assert dx.principal.codigo == "F01" and dx.acciones[0].tareas == ["T-B-EMP", "NO-ESTANDAR"]


def test_valvulas_en_dos_bombas_en_pocos_dias_es_cartucho_roto():
    from datetime import datetime, timedelta, timezone
    ahora = datetime(2026, 11, 4, tzinfo=timezone.utc)
    dx = diagnosticar(bomba("B-102", observaciones=["golpeteo metálico"]), [],
                      [{"equipo": "B-101", "codigo": "F02", "ts": ahora - timedelta(days=2)}])
    assert dx.principal.codigo == "F02"
    equipos = {a.equipo: a.tareas for a in dx.acciones}
    assert equipos == {"B-102": ["T-B-VAL"], "F-201B": ["T-F-CAR"]}


def test_b102_cavita_es_el_filtro_primario():
    historial = [ot("OT-26-0034", "2026-04-15T10:00-03:00", "B-102", ["T-F-CAR"], "b2 cavita (ruido piedras) succ 0,9",
                    "no tocar la bomba: es el fa de nuevo")]
    dx = diagnosticar(bomba("B-102", observaciones=["ruido como piedras adentro"]), historial)
    assert dx.principal.codigo == "F09" and dx.principal.equipo_causa == "F-201A"
    assert [(a.equipo, a.tareas) for a in dx.acciones] == [("F-201A", ["T-F-CAR"])]


def test_b102_consumo_de_aceite_es_el_reten_del_pinon():
    historial = [ot("OT-25-0107", "2025-10-28T10:00-03:00", "B-102", ["T-B-ACE"], "b2 aceite bajo otra vez",
                    "pierde x el reten del piñon"),
                 ot("OT-25-0113", "2025-11-18T10:00-03:00", "B-102", ["T-B-ACE"], "b2 aceite bajo otra vez")]
    dx = diagnosticar(bomba("B-102", observaciones=["nivel de aceite bajo"]), historial)
    assert dx.principal.codigo == "F04" and dx.acciones[0].tareas == ["T-B-ACE", "NO-ESTANDAR"]


def test_f10_no_exige_orden():
    s = Sintomas(equipo="B-103", tipo_equipo="bomba", origen="sensor")
    from sistema.dominio import diagnostico
    t = diagnostico._Tablero()
    t.sumar("F10", 5, "valor plano")
    original = diagnostico._puntuar_bomba
    diagnostico._puntuar_bomba = lambda s_, t_: t_.sumar("F10", 5, "valor plano, sin ruido")
    try:
        dx = diagnosticar(s)
    finally:
        diagnostico._puntuar_bomba = original
    assert not dx.requiere_orden and "F10" in dx.motivo_sin_orden and dx.acciones == []


def test_filtro_con_tendencia_es_colmatacion():
    dx = diagnosticar(Sintomas(equipo="F-201B", tipo_equipo="filtro", origen="sensor", regla="tendencia",
                               alarmas={"presion_diferencial": "alta"}))
    assert dx.principal.codigo == "F07" and dx.acciones[0].tareas == ["T-F-CAR"]
    assert CITA_TENDENCIA_FILTRO in dx.principal.citas


def test_diferencial_bajo_es_cartucho_roto():
    dx = diagnosticar(Sintomas(equipo="F-201B", tipo_equipo="filtro", origen="sensor",
                               alarmas={"presion_diferencial": "baja"}))
    assert dx.principal.codigo == "F08"


def test_foto_con_dano_estructural_pide_revision():
    s = bomba(seguridad="S1", origen="seguridad",
              fotos=[FotoAnalizada("/f.jpg", "procesada", "linea_descarga", True, "niple partido")])
    dx = diagnosticar(s)
    assert dx.principal.codigo == "S1" and dx.acciones[0].tareas == ["NO-ESTANDAR"]
    assert dx.revision_humana and "daño estructural" in dx.revision_humana[0]


def test_sin_firma_no_hay_orden():
    dx = diagnosticar(bomba(observaciones=["parada, en reserva"]))
    assert not dx.requiere_orden


def _todas_las_citas() -> list[str]:
    citas = {c for f in FALLAS.values() for c in f.citas} | set(CITA_SINTOMA.values())
    citas |= {CITA_HISTORIAL, CITA_TENDENCIA_FILTRO, "TX350-D §3.2", "TX350-D §6.1", "FC48-3 §3.2", "MBP-4 §10.2"}
    return sorted(citas)


@pytest.mark.skipif(not CORPUS.exists(), reason="sin el repo oficial")
@pytest.mark.parametrize("cita", _todas_las_citas())
async def test_cada_cita_del_catalogo_existe_y_esta_vigente(cita):
    b = Buscador(RepoRagArchivo(CORPUS), None, usar_lexica=False, usar_semantica=False)
    v = await b.verificar(VerificarCita(cita=cita, fecha_referencia=date(2026, 11, 4)))
    assert v.valida, (cita, v.motivos)


@pytest.mark.skipif(not CORPUS.exists(), reason="sin el repo oficial")
async def test_la_revision_c_no_pasa_el_revisor():
    b = Buscador(RepoRagArchivo(CORPUS), None, usar_lexica=False, usar_semantica=False)
    v = await b.verificar(VerificarCita(cita="TX350-C §8.4", fecha_referencia=date(2026, 11, 4)))
    assert not v.valida and any("no vale" in m for m in v.motivos)
