"""Arreglos de la transcripción: los casos son salidas reales de Whisper con las notas oficiales y ruido de planta."""

import pytest

from sistema.dominio.seguridad import detectar
from sistema.dominio.transcripcion import corregir


@pytest.mark.parametrize("oido,queda", [
    ("Hace un golpe teo metálico.", "Hace un golpeteo metálico."),
    ("La del medio está en 1610p si de descarga.", "La del medio está en 1610 psi de descarga."),
    ("La dos está en 1640 p.c. de descarga.", "La dos está en 1640 psi de descarga."),
    ("La del medio está en 1590, psi de descarga.", "La del medio está en 1590 psi de descarga."),
    ("el filtro B me dio uno como uno de diferencial", "el filtro B me dio uno coma uno de diferencial"),
    ("En filtro A medio uno, 2 de diferencial.", "En filtro A me dio uno coma 2 de diferencial."),
    ("El de la izquierda medio uno, dos, de diferencial.", "El de la izquierda me dio uno coma dos de diferencial."),
    ("El rodamiento medió 61 grados", "El rodamiento me dio 61 grados"),
    ("está en 1620, descarga pierde bastante", "está en 1620 de descarga pierde bastante"),
    ("me dio uno, como a uno de diferencial.", "me dio uno coma uno de diferencial."),
    ("El filtro B, me dio uno, con dos de diferencial.", "El filtro B, me dio uno coma dos de diferencial."),
    ("hace un goteo metálico.", "hace un golpeteo metálico."),
    ("el frito a me dio 1,3 de diferencial", "el filtro a me dio 1,3 de diferencial"),
    ("Ambienta bomba está en 1600 psi de descarga", "también la bomba está en 1600 psi de descarga"),
    ("Ambientados está en 1630 de descarga", "la dos está en 1630 de descarga"),
    ("Dados está en mil 610 libras de descarga", "la dos está en mil 610 libras de descarga"),
    ("hace un golpe teometálico", "hace un golpeteo metálico"),
    ("hace un confeteo metálico", "hace un golpeteo metálico"),
    ("está en 114 kilos, de descarga el rodamiento", "está en 114 kilos de descarga el rodamiento"),
    ("está en 1550 psi y de descarga", "está en 1550 psi de descarga"),
    ("está en 1610 libras de descargar.", "está en 1610 libras de descarga."),
    ("En el A1, el rodamiento me dio 57 grados", "En la uno, el rodamiento me dio 57 grados"),
    ("En el uno, el rodamiento, medio, 63 grados", "En la uno, el rodamiento me dio 63 grados"),
    ("El filtro A medio, uno, coma, dos, de diferencial.", "El filtro A me dio uno coma dos de diferencial."),
    ("El lado está en 1620 de descarga", "la dos está en 1620 de descarga"),
    ("Lados está en 1620 de descarga", "la dos está en 1620 de descarga"),
])
def test_confusiones_medidas(oido, queda):
    assert corregir(oido) == queda
    assert corregir(queda) == queda


@pytest.mark.parametrize("texto", [
    "Sale agua a presión para todos lados, me alejé.",
    "Pierde por los lados está todo mojado.",
    "Las correas están medio flojas.",
    "Sigue el goteo por la empaquetadura.",
    "El lado está mojado.",
    "El candado está en el tablero.",
    "Hace un ruido metálico.",
    "El uno de noviembre se cambió.",
    "Me dio unos cinco de diferencial.",
    "Me dio uno y medio de diferencial.",
    "El pulmón está en 5,2 metros, la uno en 112 kilos.",
    "La uno está en 115, la dos en 1640 psi.",
    "Está como nueva, sin novedad.",
])
def test_lo_que_no_se_toca(texto):
    assert corregir(texto) == texto


def test_una_nota_de_seguridad_sigue_siendo_de_seguridad():
    texto = "Se rompió algo en la descarga de la uno, sale agua a presión para todos lados."
    assert [d.codigo for d in detectar(corregir(texto))] == [d.codigo for d in detectar(texto)] != []
