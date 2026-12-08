"""Parte de cierre por voz: tareas hechas, repuestos usados, horas y prueba; y la comparación contra la orden."""

import pytest
from ordenes_dobles import catalogo

from sistema.dominio.cierre import comparar, interpretar_cierre

CAT = catalogo()
# Los nombres con que el simulador dicta las tareas (planta_sim.catalogo.TAREAS).
NOMBRES = {"T-B-EMP": "Cambio de empaquetadura", "T-B-VAL": "Cambio de válvulas de succión y descarga",
           "T-B-ROD": "Cambio de rodamientos del cigüeñal", "T-B-ACE": "Reposición de aceite del cárter",
           "T-B-COR": "Cambio de correas", "T-B-ALI": "Alineación láser de acople", "T-F-CAR": "Cambio de cartuchos",
           "T-I-CAL": "Calibración de instrumento", "I-VIB": "Análisis de vibraciones con colector",
           "I-VAL": "Revisión de válvulas"}


def test_cierre_propio_de_valvulas():
    p = interpretar_cierre("Cierro la orden OT SIS 0003. Hice cambio de válvulas de succión y descarga. Usé un kit de "
                           "válvulas de succión y descarga TX-350. Probé a ciento diez kilos, sin pérdida. Fueron seis "
                           "coma dos horas.", CAT, NOMBRES)
    assert p.orden_dicha == "OT-SIS-0003"
    assert p.tareas == ["T-B-VAL"]
    assert p.repuestos == {"TX-VAL-KIT": 1.0}
    assert p.horas == pytest.approx(6.2)
    assert p.prueba_presion_kg == 110 and p.sin_perdida is True
    assert comparar("OT-SIS-0003", ["T-B-VAL"], {"TX-VAL-KIT": 1}, p, CAT) == []


def test_cierre_de_cartuchos_con_cantidad_hablada():
    p = interpretar_cierre("Orden OT SIS 0001. Hice cambio de cartuchos. Usé cuarenta y ocho cartucho filtrante 25 µm. "
                           "Quedó en servicio, el diferencial está normal. Fueron tres coma uno horas.", CAT, NOMBRES)
    assert p.tareas == ["T-F-CAR"] and p.repuestos == {"FC-CART-25": 48.0}
    assert p.horas == pytest.approx(3.1) and p.sin_perdida is True


def test_cierre_de_contratista_con_desvios_marca_cada_diferencia():
    p = interpretar_cierre("Orden OT SIS 0002. Hice cambio de rodamientos del cigüeñal. Usé un juego de rodamientos de "
                           "cigüeñal TX-350, un juego de sellos de cárter TX-350. Probé a ciento ocho kilos, sin "
                           "pérdida. Fueron veintiséis coma cinco horas.", CAT, NOMBRES)
    assert p.repuestos == {"TX-ROD-CIG": 1.0, "TX-SELLO-CAR": 1.0}
    d = comparar("OT-SIS-0002", ["T-B-ROD"], {"TX-ROD-CIG": 1}, p, CAT, horas_max=20.8)
    assert {x.tipo for x in d} == {"repuesto_extra", "horas"}


def test_cierre_que_no_hizo_lo_pedido():
    p = interpretar_cierre("Orden OT SIS 0004. Hice revisión de válvulas. Fueron dos horas.", CAT, NOMBRES)
    d = comparar("OT-SIS-0004", ["T-B-VAL"], {"TX-VAL-KIT": 1}, p, CAT)
    tipos = [x.tipo for x in d]
    assert "tarea_no_hecha" in tipos and "tarea_extra" in tipos and "repuesto_no_usado" in tipos and "prueba" in tipos


def test_doble_cantidad():
    p = interpretar_cierre("Hice alineación láser de acople. Usé 2 elastómero de acople tamaño 90. Probé a 110 kilos, "
                           "sin pérdida. Fueron 5,5 horas.", CAT, NOMBRES)
    assert p.repuestos == {"ACO-ELAST-90": 2.0} and p.horas == 5.5
    d = comparar("OT-SIS-0005", ["T-B-ALI"], {"ACO-ELAST-90": 1}, p, CAT)
    assert [x.tipo for x in d] == ["cantidad"]
