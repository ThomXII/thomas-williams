"""Respuestas del operador en la tablet: elecciones, confirmaciones y correcciones como se dicen en campo.

Las correcciones tienen la forma exacta con la que contesta el operador virtual (planta_sim/dialogo.py, `_decir`).
"""

import pytest
from parte_dobles import CAT

from sistema.dominio.parte import Ambiguedad, Fila
from sistema.procesamiento.respuestas import InterpreteRespuestas

INT = InterpreteRespuestas(CAT)


def borrador():
    return [
        Fila(tag="B-101", variable="presion_descarga_local", valor=112, unidad="kg/cm2"),
        Fila(tag="B-102", variable="presion_descarga_local", valor=1640, unidad="psi"),
        Fila(tag="B-102", variable="goteo_empaquetadura", observacion="goteo por empaquetadura",
             fotos=["/media/fotos/empaquetadura/02.jpg"]),
        Fila(tag="F-201B", variable="presion_diferencial", valor=1.8, unidad="kg/cm2"),
    ]


def por_clave(filas):
    return {(f.tag, f.variable): f for f in filas}


# ------------------------------------------------------------------------------------------- confirmaciones

@pytest.mark.parametrize("texto", ["Sí, confirmo.", "Está bien, confirmo.", "Correcto, dale.", "Sí, así es. Confirmo.",
                                   "Perfecto, confirmo."])
def test_confirmaciones(texto):
    assert INT.sobre_borrador(texto, borrador()).tipo == "confirma"


@pytest.mark.parametrize("texto", ["No te entendí, ¿me lo repetís?", "¿Confirmar qué? Mostrame lo que anotaste.",
                                   "No sé."])
def test_lo_que_no_es_confirmacion_ni_correccion(texto):
    assert INT.sobre_borrador(texto, borrador()).tipo == "no_entendido"


# ------------------------------------------------------------------------------------------- correcciones

def test_corrige_un_valor():
    it = INT.sobre_borrador("No. La uno estaba en ciento quince kilos, no en ciento doce. Corregilo y te confirmo.",
                            borrador())
    f = por_clave(it.filas)
    assert it.tipo == "corrige" and f["B-101", "presion_descarga_local"].valor == 115
    assert f["B-101", "presion_descarga_local"].origen == "operador"
    assert f["B-102", "presion_descarga_local"].valor == 1640                   # lo demás no se toca


def test_corrige_un_decimal():
    it = INT.sobre_borrador("No. El filtro B estaba en uno coma cinco kilos, no en uno coma ocho. Arreglá eso.",
                            borrador())
    assert por_clave(it.filas)["F-201B", "presion_diferencial"].valor == 1.5


def test_el_valor_era_de_otro_equipo():
    filas = [Fila(tag="B-101", variable="presion_descarga_local", valor=1640, unidad="psi")]
    it = INT.sobre_borrador("No. Eso de mil seiscientos cuarenta era de la dos, no de la uno. Con eso está.", filas)
    [f] = it.filas
    assert (f.tag, f.valor, f.unidad) == ("B-102", 1640, "psi")


def test_el_valor_era_de_otro_equipo_que_ya_lo_tenia_no_se_pierde_ninguno():
    # Las dos bombas a 76 °C: "eso de 76 era de la dos" no puede dejar a la uno sin su lectura.
    filas = [Fila(tag="B-102", variable="temperatura_rodamiento_ir", valor=76, unidad="degC"),
             Fila(tag="B-101", variable="temperatura_rodamiento_ir", valor=76, unidad="degC")]
    it = INT.sobre_borrador("No. Eso de setenta y seis era de la dos, no de la uno.", filas)
    assert {(f.tag, f.valor) for f in it.filas} == {("B-102", 76), ("B-101", 76)}


def test_corrige_la_unidad_sin_convertir():
    filas = [Fila(tag="B-102", variable="presion_descarga_local", valor=1640, unidad="kg/cm2")]
    it = INT.sobre_borrador("No. Lo de la dos es en psi, no en kilos. Corregilo y te confirmo.", filas)
    assert (it.filas[0].valor, it.filas[0].unidad) == (1640, "psi")


def test_completa_lo_que_falto_en_la_fila_sin_valor():
    it = INT.sobre_borrador("No. Te faltó la dos, que estaba en treinta y cinco gotas por minuto. Arreglá eso.",
                            borrador())
    f = por_clave(it.filas)["B-102", "goteo_empaquetadura"]
    assert (f.valor, f.unidad) == (35, "gotas/min")
    assert f.fotos == ["/media/fotos/empaquetadura/02.jpg"]                    # la foto sigue con su fila
    assert len(it.filas) == 4


def test_agrega_una_lectura_que_falto():
    it = INT.sobre_borrador("No. Te faltó el pulmón, que estaba en cinco coma dos metros.", borrador())
    f = por_clave(it.filas)["TK-301", "nivel"]
    assert (f.valor, f.unidad) == (5.2, "m")


def test_quita_lo_que_no_dijo():
    it = INT.sobre_borrador("No. Lo de el filtro B no lo dije. Con eso está.", borrador())
    assert ("F-201B", "presion_diferencial") not in por_clave(it.filas)


def test_dos_correcciones_juntas_y_aviso_de_mas_problemas():
    it = INT.sobre_borrador("No. La uno estaba en ciento quince kilos, no en ciento doce. Lo de la dos es en bar, no "
                            "en psi. Y hay más cosas, revisalo todo.", borrador())
    f = por_clave(it.filas)
    assert f["B-101", "presion_descarga_local"].valor == 115
    assert f["B-102", "presion_descarga_local"].unidad == "bar"
    assert it.mas_problemas and len(it.cambios) == 2


# ------------------------------------------------------------------------------------------- preguntas

AMB_EQUIPO = Ambiguedad(tipo="equipo", filas=[0], dicho="la bomba", candidatos=["B-101", "B-102", "B-103"],
                        sugerido="B-101")
AMB_VALOR = Ambiguedad(tipo="valor", filas=[0], dicho="18", candidatos=[1.8, 18.0], sugerido=1.8)


@pytest.mark.parametrize("texto,tag", [("La uno.", "B-101"), ("Era la dos.", "B-102"),
                                       ("La correcta es la tres.", "B-103"), ("Ninguna de esas, era la del medio.",
                                                                             "B-102")])
def test_elige_el_equipo(texto, tag):
    it = INT.eleccion(texto, AMB_EQUIPO)
    assert (it.tipo, it.eleccion) == ("responde", tag)


def test_elige_el_valor_dicho():
    assert INT.eleccion("Uno coma ocho.", AMB_VALOR).eleccion == 1.8
    assert INT.eleccion("Dieciocho, sí.", AMB_VALOR).eleccion == 18


def test_respuesta_sin_numero_a_una_pregunta_de_valor():
    # El operador virtual contesta la unidad cuando la pregunta nombra "kilos": no resuelve el valor.
    assert INT.eleccion("El filtro B está en kilos.", AMB_VALOR).tipo == "no_entendido"


def test_elige_la_unidad():
    amb = Ambiguedad(tipo="unidad", filas=[0], dicho="115", candidatos=["psi", "kg/cm2", "bar"], sugerido="kg/cm2")
    assert INT.eleccion("La dos está en psi.", amb).eleccion == "psi"
