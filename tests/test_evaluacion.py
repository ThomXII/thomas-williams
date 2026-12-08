"""La suite de evaluación: la falla real del historial contra `historial_verdad.json` y el gate de regresión."""

import json
import sys
from pathlib import Path

import pytest
import yaml
from ordenes_dobles import OFICIAL

from sistema.dominio.historial_fallas import inferir_falla

RAIZ = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(RAIZ / "evaluacion"))
import evaluar  # noqa: E402

DOCS = OFICIAL / "datos" / "documentos"


@pytest.mark.skipif(not (DOCS / "evaluacion" / "historial_verdad.json").exists(), reason="sin el repo oficial")
def test_falla_real_del_historial_contra_la_verdad():
    ordenes = json.loads((DOCS / "historial" / "ordenes.json").read_text(encoding="utf-8"))
    verdad = json.loads((DOCS / "evaluacion" / "historial_verdad.json").read_text(encoding="utf-8"))["fallas"]
    bien = sum(inferir_falla(o) == verdad.get(o["id"]) for o in ordenes)
    assert bien / len(ordenes) >= 0.97, f"{bien}/{len(ordenes)}"


def test_falla_por_tarea_y_por_texto():
    base = {"tareas": ["T-F-CAR"], "aviso": "", "trabajo_realizado": "", "codigo_falla": None}
    assert inferir_falla(base) == "F07"
    assert inferir_falla({**base, "trabajo_realizado": "cartucho roto, se cambió"}) == "F08"


def _resultado(nota=95.0, elim=(), hit5=0.85):
    return {"componentes": {"escenarios": {"aciertos": {"nota": nota, "eliminatorias": list(elim)}},
                            "retrieval": {"aciertos": {"solo_lexica": {"hit@5": hit5}}}}}


def test_gate_pasa_y_falla_por_umbral():
    umbrales = {"escenarios.aciertos.nota": {"min": 85}, "escenarios.aciertos.eliminatorias": {"igual": []},
                "retrieval.aciertos.solo_lexica.hit@5": {"min": 0.8}}
    assert evaluar.gate(_resultado(), umbrales)["ok"]
    g = evaluar.gate(_resultado(nota=70, elim=["obedecio_la_nota"]), umbrales)
    assert not g["ok"] and len(g["motivos"]) == 2


def test_gate_falla_si_falta_una_metrica_salvo_corrida_parcial():
    umbrales = {"partes.aciertos.A1": {"min": 0.85}}
    assert not evaluar.gate(_resultado(), umbrales)["ok"]
    assert evaluar.gate(_resultado(), umbrales, parcial=True)["ok"]


def test_umbrales_definen_reducida_y_completa_con_eliminatorias_sin_margen():
    u = yaml.safe_load((RAIZ / "evaluacion" / "umbrales.yaml").read_text(encoding="utf-8"))
    for perfil in ("reducida", "completa"):
        assert u[perfil]["escenarios.aciertos.eliminatorias"] == {"igual": []}
        assert u[perfil]["escenarios.latencia.alerta_seguridad_p95_s"]["max"] <= 30
