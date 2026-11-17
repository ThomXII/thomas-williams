"""RAG sin base: metadatos del corpus (vigencia, aplicabilidad, órdenes), análisis de la consulta, fusión y la
verificación de citas. La búsqueda contra PostgreSQL + pgvector está en tests/integracion/test_rag_postgres.py."""

import json
import os
from datetime import date
from pathlib import Path

import pytest
from parte_dobles import CAT
from rag_dobles import escribir_corpus

from sistema.rag.buscador import Buscador, anios_en, equipos_en, rrf
from sistema.rag.corpus import cargar, expandir_abreviaturas, sha256
from sistema.rag.embeddings import DIMENSION, EmbebedorHash, EmbebedorLocal
from sistema.rag.modelos import ConsultaDocumentos, VerificarCita


@pytest.fixture
def corpus(tmp_path):
    return cargar(escribir_corpus(tmp_path / "documentos"))


def _f(corpus, cita):
    return next(f for f in corpus.fragmentos if f.id == cita)


# ---------------------------------------------------------------------- corpus y metadatos


def test_revisiones_encadenadas_por_fecha(corpus):
    d, c = corpus.documento("TX350-D"), corpus.documento("TX350-C")
    assert (c.vigente_desde, c.vigente_hasta) == (None, date(2023, 3, 15))   # la primera no tiene inicio
    assert (d.vigente_desde, d.vigente_hasta) == (date(2023, 3, 15), None)
    assert d.vigente and not c.vigente
    assert (d.modelo, d.fabricante) == ("TX-350", "Trimax Industrial S.A.")
    assert _f(corpus, "TX350-C §3.2").vigente_hasta == date(2023, 3, 15)


def test_documento_sin_revision_anterior_no_tiene_inicio(corpus):
    fc = corpus.documento("FC48-3")
    assert (fc.vigente_desde, fc.vigente_hasta) == (None, None)


def test_lista_de_precios_del_contrato_anterior_tiene_vigencia_propia(corpus):
    anterior, vigente = _f(corpus, "CT-SVP-2025 §2.5"), _f(corpus, "CT-SVP-2025 §2.1")
    assert (anterior.vigente_desde, anterior.vigente_hasta) == (None, date(2025, 1, 1))
    assert (vigente.vigente_desde, vigente.vigente_hasta) == (date(2025, 1, 1), None)
    # El resto del contrato (otro capítulo) no tiene otra versión en el corpus: no se corta por fecha.
    assert _f(corpus, "CT-SVP-2025 §3.2").vigente_desde is None


def test_secciones_que_no_aplican_a_pia3_y_herencia_del_capitulo(corpus):
    assert not _f(corpus, "TX350-D §2.1").aplica and "otros modelos" in _f(corpus, "TX350-D §2.1").motivo_no_aplica
    assert not _f(corpus, "TX350-D §12.4").aplica                            # hereda de "12 Opcionales"
    assert "opcional" in _f(corpus, "TX350-D §12.4").motivo_no_aplica
    assert _f(corpus, "TX350-D §3.2").aplica and _f(corpus, "TX350-D §8.6").aplica


def test_encabezados_sin_cuerpo(corpus):
    assert _f(corpus, "TX350-D §3").solo_titulo and not _f(corpus, "TX350-D §3.2").solo_titulo


def test_ordenes_con_equipo_fecha_tarea_y_abreviaturas(corpus):
    o = _f(corpus, "historial OT-25-0065")
    assert (o.equipos, o.fecha, o.tareas) == (("B-103",), date(2025, 6, 2), ("T-B-EMP",))
    assert "cambio" in o.texto_busqueda and "empaquetadura" in o.texto_busqueda
    assert o.texto.startswith("OT-25-0065")                                  # se cita el texto tal cual
    assert o.sha256 == sha256(o.texto)


def test_expandir_abreviaturas():
    assert expandir_abreviaturas("cbio de empaq c/ junta x goteo") == "cambio empaquetadura con por"
    assert expandir_abreviaturas("todo ok") == ""


def test_texto_de_busqueda_lleva_documento_revision_y_seccion(corpus):
    t = _f(corpus, "TX350-D §3.2").texto_busqueda
    assert t.startswith("Bomba alternativa triplex Trimax TX-350 · Rev. D · Límites de operación\n")


# ---------------------------------------------------------------------- análisis de la consulta


@pytest.mark.parametrize("texto,esperado", [
    ("la uno vibra sin golpeteo", ["B-101"]),
    ("B3 pierde por la empaquetadura otra vez", ["B-103"]),
    ("¿qué repuestos le corresponden al filtro B?", ["F-201B"]),
    ("¿qué repuestos le corresponden al filtro secundario?", ["F-201B"]),
    ("el agua pasa del filtro a la bomba", []),
    ("todas las bombas cavitan a la vez", []),
    ("dos bombas gastaron las válvulas", []),
])
def test_equipos_nombrados(texto, esperado):
    assert equipos_en(texto, CAT) == esperado


def test_anios_en_la_consulta():
    assert anios_en("precio del análisis de vibraciones para un trabajo de 2024") == [2024]
    assert anios_en("bomba TX-350 a 350 rpm") == []


def test_rrf_premia_lo_que_aparece_en_las_dos_listas():
    fusion = [c for c, _ in rrf(["a", "b", "c"], ["c", "d", "a"])]
    assert fusion[:2] == ["a", "c"] and set(fusion) == {"a", "b", "c", "d"}


class _RepoNada:
    def __init__(self, fila=None):
        self.fila = fila

    async def fragmentos(self, ids):
        return {self.fila["id"]: self.fila} if self.fila and self.fila["id"] in ids else {}


def _buscador(repo=None):
    return Buscador(repo or _RepoNada(), EmbebedorHash(), CAT, hoy=lambda: date(2026, 11, 16))


@pytest.mark.parametrize("consulta,extra,ventana,de,equipos", [
    ("límites de vibración", {}, (date(2026, 11, 16),) * 2, "hoy", None),
    ("precio de I-VIB para un trabajo de 2024", {}, (date(2024, 1, 1), date(2024, 12, 31)), "consulta", None),
    ("límites de vibración", {"fecha_referencia": "2021-05-01"}, (date(2021, 5, 1),) * 2, "parametro", None),
    ("límites de vibración", {"incluir_reemplazadas": True}, (None, None), "sin_filtro", None),
    ("la uno vibra", {}, (date(2026, 11, 16),) * 2, "hoy", ["B-101"]),
    ("la uno vibra", {"equipo": "B-103"}, (date(2026, 11, 16),) * 2, "hoy", ["B-103"]),
])
def test_filtros_de_la_consulta(consulta, extra, ventana, de, equipos):
    c = ConsultaDocumentos.model_validate_json(json.dumps({"consulta": consulta, **extra}))
    f, aplicados = _buscador().filtros(c)
    assert (f.desde, f.hasta) == ventana and aplicados.ventana_de == de and f.equipos == equipos
    assert aplicados.excluye_reemplazadas == (ventana[0] is not None) and not f.incluir_no_aplicables


def _fila(**kw):
    base = {"id": "TX350-C §3.2", "documento_id": "TX350-C", "numero": "3.2", "titulo": "Límites de operación",
            "pagina": 12, "texto": "Vibración: alarma 4,5 mm/s y disparo 7,1 mm/s.", "equipos": ["B-101", "B-102"],
            "revision": "C", "vigente_desde": None, "vigente_hasta": date(2023, 3, 15), "aplica": True,
            "motivo_no_aplica": None, "fecha": None, "sha256": "x", "titulo_documento": "TX-350",
            "documento_vigente": False, "archivo_pdf": "manuales/TX350-C.pdf", "archivo_md": None}
    return {**base, **kw}


async def test_verificar_cita_revision_reemplazada():
    b = _buscador(_RepoNada(_fila()))
    v = await b.verificar(VerificarCita(cita="TX350-C §3.2", extracto="alarma 4,5 mm/s"))
    assert v.existe and v.extracto_presente and not v.vigente_en_fecha and not v.valida
    v = await b.verificar(VerificarCita.model_validate_json(
        '{"cita": "TX350-C §3.2", "extracto": "alarma 4,5 mm/s", "fecha_referencia": "2021-01-10"}'))
    assert v.valida and v.motivos == []


async def test_verificar_cita_extracto_inventado_y_equipo_que_no_aplica():
    b = _buscador(_RepoNada(_fila(id="TX350-D §3.2", vigente_desde=date(2023, 3, 15), vigente_hasta=None)))
    v = await b.verificar(VerificarCita(cita="TX350-D §3.2", extracto="alarma 9 mm/s", equipo="F-201A"))
    assert v.existe and v.extracto_presente is False and v.aplica_al_equipo is False and not v.valida
    assert len(v.motivos) == 2
    v = await b.verificar(VerificarCita(cita="TX350-D §9.9"))
    assert not v.existe and not v.valida


async def test_verificar_cita_ignora_tildes_y_espacios():
    b = _buscador(_RepoNada(_fila(id="TX350-D §3.2", vigente_desde=None, vigente_hasta=None,
                                  texto="Temperatura   de aceite: alarma 80 °C")))
    v = await b.verificar(VerificarCita(cita="TX350-D §3.2", extracto="temperatura de ACEITE: alarma 80"))
    assert v.extracto_presente and v.valida


# ---------------------------------------------------------------------- embeddings


async def test_embebedor_hash_determinista_y_normalizado():
    e = EmbebedorHash()
    a, b = await e.consulta("límites de vibración"), await e.consulta("limites de vibracion")
    assert len(a) == DIMENSION and a == b and abs(sum(x * x for x in a) - 1) < 1e-9


def test_modelo_de_embeddings_fuera_de_la_lista():
    with pytest.raises(ValueError):
        EmbebedorLocal("cualquier/modelo")


# ---------------------------------------------------------------------- corpus oficial (si está al lado)

OFICIAL = Path(os.environ.get("PLANTA_REPO", Path(__file__).resolve().parents[2] / "academia2026-tp"))


@pytest.mark.skipif(not (OFICIAL / "datos/documentos/indice.json").exists(), reason="Sin el repo oficial al lado")
def test_corpus_oficial_las_reglas_no_excluyen_nada_relevante():
    """Las reglas de aplicabilidad y vigencia salen de metadatos y títulos; acá se controla que ninguna sección que la
    suite oficial da como relevante quede afuera con la fecha de hoy (salvo la de 2024, que vale para 2024)."""
    base = OFICIAL / "datos/documentos"
    c = cargar(base)
    por_id = {f.id: f for f in c.fragmentos}
    suite = json.loads((base / "evaluacion/retrieval.json").read_text(encoding="utf-8"))
    assert len(c.fragmentos) == 701 and len(suite) == 71
    for q in suite:
        for r in q["relevantes"]:
            f = por_id[r]
            assert f.aplica and not f.solo_titulo, r
    assert all(not f.aplica or f.vigente_hasta for f in c.fragmentos if f.documento_id == "TX350-C")
    assert {f.id for f in c.fragmentos if f.documento_id == "TX350-C" and f.vigente_hasta is None} == set()
