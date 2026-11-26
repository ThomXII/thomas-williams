"""Reglas de aprobación automática (MBP-4 §12.3): cada regla con sus casos límite, como pide el anexo de la Entrega 2."""

import pytest
from ordenes_dobles import CON_RESERVA, SIN_RESERVA, catalogo, stock_yacimiento

from sistema.dominio.materiales import CONTRATISTA, Repuesto
from sistema.dominio.ordenes import (APROBADA, BORRADOR, CERRADA, EJECUTADA, PENDIENTE, EntradaReglas, RepuestoOrden,
                                     evaluar_reglas, reduce_inyeccion, transicion_valida)

CAT = catalogo()


def entrada(equipo="B-102", tareas=("T-B-VAL",), repuestos=(("TX-VAL-KIT", 1),), ejecutor="propio",
            bombas=CON_RESERVA, stock=None, revision=()):
    return EntradaReglas(equipo=equipo, tareas=tuple(tareas),
                         repuestos=tuple(RepuestoOrden(c, q) for c, q in repuestos), ejecutor=ejecutor,
                         estados_bombas=bombas, stock_yacimiento=stock if stock is not None else stock_yacimiento(),
                         revision_humana=tuple(revision))


def test_t_b_val_usd_1900_con_reserva_se_aprueba():
    d = evaluar_reglas(entrada(), CAT)
    assert d.estado == APROBADA and d.motivos == []
    assert d.costo_usd == 1900 and d.detiene_equipo and not d.reduce_inyeccion
    assert all(d.reglas.values())


def test_reserva_no_disponible_queda_pendiente_por_inyeccion():
    d = evaluar_reglas(entrada(bombas=SIN_RESERVA), CAT)
    assert d.estado == PENDIENTE and d.reduce_inyeccion
    assert d.reglas == {"tarea_estandar": True, "mantiene_inyeccion": False, "stock_yacimiento": True,
                        "costo_menor_2500": True, "personal_propio": True}
    assert "reduce la inyección" in d.motivo and "B-103 mantenimiento" in d.motivo


def test_reserva_disparada_tampoco_cuenta():
    d = evaluar_reglas(entrada(bombas={"B-101": "marcha", "B-102": "marcha", "B-103": "disparo"}), CAT)
    assert d.estado == PENDIENTE and not d.reglas["mantiene_inyeccion"]


def test_sin_estado_de_bombas_se_supone_sin_reserva():
    d = evaluar_reglas(entrada(bombas=None), CAT)
    assert d.estado == PENDIENTE and "no se pudo verificar" in d.motivo


def test_tarea_que_no_detiene_no_mira_la_reserva():
    d = evaluar_reglas(entrada(tareas=("T-B-ACE",), repuestos=(("ACE-ISO220", 8),), bombas=SIN_RESERVA), CAT)
    assert d.estado == APROBADA and not d.detiene_equipo and d.costo_usd == 72


def test_bomba_parada_no_reduce_la_inyeccion():
    assert not reduce_inyeccion("B-103", True, CON_RESERVA)
    assert reduce_inyeccion("B-101", True, SIN_RESERVA)
    assert not reduce_inyeccion("F-201B", True, SIN_RESERVA)      # un filtro no inyecta


@pytest.mark.parametrize("costo,estado", [(2499, APROBADA), (2500, PENDIENTE), (2500.01, PENDIENTE)])
def test_costo_limite_2499_y_2500(costo, estado):
    cat = catalogo()
    cat.repuestos["TX-VAL-KIT"] = Repuesto("TX-VAL-KIT", "kit", "kit", costo, {"yacimiento": 1})
    d = evaluar_reglas(entrada(), cat)
    assert d.estado == estado
    assert d.reglas["costo_menor_2500"] is (estado == APROBADA)
    if estado == PENDIENTE:
        assert "no es menor a USD 2.500" in d.motivo


def test_tx_rod_cig_sin_stock_en_el_yacimiento():
    d = evaluar_reglas(entrada(equipo="B-101", tareas=("T-B-ROD",), repuestos=(("TX-ROD-CIG", 1),),
                               ejecutor=CONTRATISTA), CAT)
    assert d.estado == PENDIENTE
    assert d.reglas == {"tarea_estandar": False, "mantiene_inyeccion": True, "stock_yacimiento": False,
                        "costo_menor_2500": False, "personal_propio": False}
    assert "sin stock en el yacimiento de TX-ROD-CIG: pide 1, hay 0" in d.motivo
    # Costo de una orden de contratista: contrato + repuestos (CT-SVP-2025 §2.4: USD 1.150 + 2.650).
    assert d.costo_usd == 3800


def test_stock_justo_alcanza_y_uno_mas_no():
    assert evaluar_reglas(entrada(equipo="F-201A", tareas=("T-F-CAR",), repuestos=(("FC-CART-25", 48),)),
                          CAT).estado == APROBADA
    d = evaluar_reglas(entrada(equipo="F-201B", tareas=("T-F-CAR",), repuestos=(("FC-CART-10", 48),)), CAT)
    assert d.estado == PENDIENTE and "pide 48, hay 40" in d.motivo


def test_stock_reservado_por_otra_orden_no_esta_disponible():
    stock = stock_yacimiento() | {"TX-VAL-KIT": 0}
    d = evaluar_reglas(entrada(stock=stock), CAT)
    assert d.estado == PENDIENTE and not d.reglas["stock_yacimiento"]


def test_repuesto_fuera_de_la_lista_de_materiales():
    d = evaluar_reglas(entrada(repuestos=(("FC-CART-10", 1),)), CAT)
    assert d.estado == PENDIENTE and "fuera de la lista de materiales" in d.motivo


def test_tarea_no_estandar_y_no_estandar_literal():
    assert evaluar_reglas(entrada(tareas=("I-VAL",), repuestos=()), CAT).estado == PENDIENTE
    d = evaluar_reglas(entrada(tareas=("NO-ESTANDAR",), repuestos=()), CAT)
    assert d.estado == PENDIENTE and d.detiene_equipo        # una tarea desconocida se supone que detiene
    # Estándar para un equipo no es estándar para otro: T-F-CAR no es de una bomba.
    assert not evaluar_reglas(entrada(tareas=("T-F-CAR",), repuestos=()), CAT).reglas["tarea_estandar"]


def test_sin_tareas_no_se_aprueba():
    assert evaluar_reglas(entrada(tareas=(), repuestos=()), CAT).estado == PENDIENTE


def test_contratista_siempre_pendiente():
    d = evaluar_reglas(entrada(ejecutor=CONTRATISTA), CAT)
    assert d.estado == PENDIENTE and not d.reglas["personal_propio"]


def test_dano_estructural_va_siempre_a_revision_humana():
    d = evaluar_reglas(entrada(tareas=("T-B-ACE",), repuestos=(("ACE-ISO220", 8),),
                               revision=("la foto muestra daño estructural grave",)), CAT)
    assert all(d.reglas.values())
    assert d.estado == PENDIENTE and "revisión humana: la foto muestra daño estructural grave" in d.motivo


def test_cada_pendiente_lleva_motivo():
    casos = [entrada(bombas=SIN_RESERVA), entrada(ejecutor=CONTRATISTA), entrada(tareas=("I-VIB",), repuestos=()),
             entrada(stock={}), entrada(revision=("bucle",))]
    for e in casos:
        d = evaluar_reglas(e, CAT)
        assert d.estado == PENDIENTE and d.motivo


def test_es_funcion_pura():
    e = entrada(bombas=SIN_RESERVA)
    assert evaluar_reglas(e, CAT).motivos == evaluar_reglas(e, CAT).motivos
    assert e.stock_yacimiento["TX-VAL-KIT"] == 1


def test_transiciones():
    assert transicion_valida(None, BORRADOR)
    assert transicion_valida(BORRADOR, PENDIENTE) and transicion_valida(PENDIENTE, APROBADA)
    assert transicion_valida(APROBADA, EJECUTADA) and transicion_valida(EJECUTADA, CERRADA)
    assert not transicion_valida(PENDIENTE, BORRADOR)        # una pendiente nunca vuelve a borrador
    assert not transicion_valida(EJECUTADA, APROBADA)        # una ejecutada no se aprueba otra vez
    assert not transicion_valida(None, APROBADA)
