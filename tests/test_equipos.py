"""Resolución de nombres informales contra el listado de equipos de la planta."""

from sistema.dominio.equipos import CatalogoEquipos

# Mismo formato que GET /api/planta (subconjunto de datos/planta.yaml).
PLANTA = {"equipos": [
    {"tag": "B-101", "tipo": "bomba", "nombres": ["la uno", "la 1", "la de la punta", "la del portón", "bomba uno"]},
    {"tag": "B-102", "tipo": "bomba", "nombres": ["la dos", "la 2", "la del medio", "bomba dos"]},
    {"tag": "B-103", "tipo": "bomba", "nombres": ["la tres", "la 3", "la del fondo", "la de reserva", "bomba tres"]},
    {"tag": "F-201A", "tipo": "filtro", "nombres": ["el filtro A", "el primario", "el de la izquierda", "el grueso"]},
    {"tag": "F-201B", "tipo": "filtro", "nombres": ["el filtro B", "el secundario", "el de la derecha", "el fino"]},
    {"tag": "TK-301", "tipo": "tanque", "nombres": ["el pulmón", "el tanque", "el tanque pulmón"]},
]}

CAT = CatalogoEquipos.desde_planta(PLANTA)


def test_nombres_informales_en_orden():
    texto = "La dos está en ciento doce de descarga, ah, y el filtro B me dio uno ocho. La tres sigue goteando."
    assert CAT.mencionados(texto) == ["B-102", "F-201B", "B-103"]


def test_tildes_y_sinonimos():
    assert CAT.mencionados("Se rompió algo en la descarga de la del portón") == ["B-101"]
    assert CAT.mencionados("El tanque pulmón está en cinco metros") == ["TK-301"]


def test_la_bomba_a_secas_no_resuelve():
    assert CAT.mencionados("La bomba está en ciento diez kilos") == []
