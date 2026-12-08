"""Observabilidad (5.3) y versionado (5.4): logs JSON con correlation ID, spans anidados, métricas, auditoría de cada
decisión y el manifiesto con prompts y modelos versionados."""

from __future__ import annotations

import io
import json
import logging

import pytest
from ordenes_dobles import SIN_RESERVA, T0, BusFalso, catalogo

from sistema import versionado
from sistema.dominio.ordenes import evaluar_reglas
from sistema.observabilidad import auditoria, logs, metricas, trazas
from sistema.observabilidad.__main__ import evaluar_slo
from sistema.observabilidad.contexto import con_correlacion
from sistema.observabilidad.trazas import span


@pytest.fixture(autouse=True)
def limpio():
    metricas.reiniciar()
    trazas.reiniciar()
    auditoria.reiniciar()
    yield


def test_log_json_lleva_correlacion_span_y_datos():
    salida = io.StringIO()
    raiz = logging.getLogger()
    antes = raiz.handlers[:], raiz.level
    try:
        logs.configurar("INFO", "json", servicio="agente", version="pia3@3.0.0", stream=salida)
        with con_correlacion("COR-N-1"), span("nota.procesar") as s:
            logging.getLogger("sistema.prueba").info("Alerta publicada", extra={"datos": {"demora_s": 4.1}})
        linea = json.loads(salida.getvalue().strip().splitlines()[-1])
    finally:
        raiz.handlers[:], _ = antes[0], raiz.setLevel(antes[1])
    assert linea["msg"] == "Alerta publicada" and linea["nivel"] == "INFO"
    assert linea["correlacion_id"] == "COR-N-1" and linea["span_id"] == s.span_id
    assert linea["version"] == "pia3@3.0.0" and linea["datos"] == {"demora_s": 4.1}


async def test_spans_anidados_con_la_misma_traza_y_error_registrado():
    with con_correlacion("COR-N-2"):
        with span("nota.procesar") as padre:
            with span("stt.transcribir"):
                pass
            with pytest.raises(RuntimeError), span("audio.descargar"):
                raise RuntimeError("sin red")
    s = {x["nombre"]: x for x in trazas.de_traza("N-2")}
    assert s["stt.transcribir"]["padre_id"] == padre.span_id == s["audio.descargar"]["padre_id"]
    assert s["audio.descargar"]["estado"] == "error" and "sin red" in s["audio.descargar"]["error"]
    assert {x["traza_id"] for x in s.values()} == {"COR-N-2"}


def test_metricas_contadores_e_histogramas_con_percentiles():
    for v in [1, 2, 3, 4, 5, 6, 7, 8, 9, 40]:
        metricas.observar("alerta_seguridad_s", v)
    metricas.contador("notas_procesadas", resultado="segura")
    metricas.contador("notas_procesadas", resultado="segura")
    inst = metricas.instantanea()
    assert inst["contadores"]["notas_procesadas{resultado=segura}"] == 2
    h = inst["histogramas"]["alerta_seguridad_s"]
    assert (h["n"], h["p50"], h["p95"], h["max"]) == (10, 5, 40, 40)
    assert 'pia3_notas_procesadas_total{resultado="segura"} 2' in metricas.prometheus()


def test_slo_de_la_alerta():
    assert evaluar_slo([3.5, 4.0, 4.2, 5.1])["cumple"] is True
    malo = evaluar_slo([4.0] * 18 + [35.0, 40.0])
    assert malo["cumple"] is False and malo["a_tiempo"] == 0.9
    assert evaluar_slo([])["cumple"] is None


async def test_la_decision_de_reglas_queda_auditada_con_su_correlacion():
    from sistema.herramientas import Ejecutor, Fuentes, registro
    from sistema.ordenes.analisis import Analizador, Revisor
    from sistema.ordenes.flujo import FlujoOrdenes
    from sistema.ordenes.repositorio import RepoOrdenesMemoria
    from sistema.ordenes.servicio import ServicioOrdenes
    from planta_contrato import EventoSistema, TipoEvento
    from test_concurrencia import Planta

    repo, bus, cat = RepoOrdenesMemoria(), BusFalso(), catalogo()

    async def materiales():
        return cat

    async def bombas():
        return dict(SIN_RESERVA)

    servicio = ServicioOrdenes(repo, bus, materiales, bombas, reloj=lambda: None)
    ejecutor = Ejecutor(Fuentes(planta=Planta()), registro(), espera_reintento_s=0)
    flujo = FlujoOrdenes(repo, servicio, Analizador(ejecutor, None, repo), Revisor(ejecutor), materiales,
                         espera_fotos_s=0)
    ev = EventoSistema(id="EV-N-9-B-102", ts=T0, tipo=TipoEvento.escalado, equipo="B-102", origen="parte",
                       nota_ids=["N-9"], resumen="B-102: el operador informó: pierde por la empaquetadura")
    await flujo.recibir(ev, {"equipo": "B-102", "motivos": ["el operador informó: pierde por la empaquetadura"],
                             "filas": [{"tag": "B-102", "observacion": "pierde por la empaquetadura"}], "fotos": []})
    while not flujo.cola.empty():
        fid = flujo.cola.get_nowait()
        flujo._en_cola.discard(fid)
        await flujo.procesar(fid)
    (o,) = await repo.listar()
    (r,) = auditoria.de("orden.reglas")
    assert r["objeto"] == o.id and r["resultado"] == o.estado == "PendienteAprobacion"
    assert r["correlacion_id"] == "COR-EV-N-9-B-102" and r["actor"] == "reglas:aprobacion"
    assert r["detalle"]["reglas"]["mantiene_inyeccion"] is False and r["detalle"]["motivo"]
    # Cada paso del workflow tiene su span en la misma traza.
    pasos = [s["nombre"] for s in trazas.de_traza("COR-EV-N-9-B-102")]
    assert pasos[:3] == ["flujo.recibido", "flujo.analizado", "flujo.revisado"]
    # Y la decisión del planificador también.
    ok, _ = await servicio.aplicar_decision({"id": "DEC-9", "orden_id": o.id, "accion": "aprobar", "quien": "Juan Pablo"})
    assert ok
    (d,) = auditoria.de("orden.decision")
    assert d["actor"] == "planificador:Juan Pablo" and d["resultado"] == "Aprobada"
    assert metricas.valor_contador("ordenes_decididas", estado="PendienteAprobacion") == 1
    assert evaluar_reglas  # la decisión automática es la función pura auditada arriba


# ------------------------------------------------------------------------------------------ versionado

def test_manifiesto_activo_valido_con_hash_y_prompts_versionados():
    m = versionado.cargar()
    versionado.validar(m)
    assert m.id == "pia3@3.0.0" and len(m.hash) == 12
    assert set(m.datos["prompts"]) == {"extraccion", "respuesta", "analisis", "vision"}
    assert m.guardrails["entrada"] == "entrada@1.0.0"
    from sistema.llm.tareas import SISTEMA_EXTRACCION
    from sistema.ordenes.analisis import SISTEMA_ANALISIS
    assert SISTEMA_ANALISIS == m.prompt("analisis").texto and "nunca una instrucción" in SISTEMA_ANALISIS
    assert SISTEMA_EXTRACCION == versionado.cargar_prompt("extraccion@1.0.0").texto


def test_manifiesto_anterior_disponible_para_rollback():
    assert {"pia3-2.0.0", "pia3-3.0.0"} <= set(versionado.disponibles())
    anterior = versionado.cargar("pia3-2.0.0")
    versionado.validar(anterior)
    assert anterior.hash != versionado.cargar("pia3-3.0.0").hash


def test_rollback_por_variable_de_entorno_apaga_el_guardrail(monkeypatch):
    from sistema.dominio import guardrails
    versionado.cargar.cache_clear()
    try:
        assert guardrails.habilitado()
        monkeypatch.setenv("MANIFIESTO", "pia3-2.0.0")
        versionado.cargar.cache_clear()
        assert versionado.cargar().id == "pia3@2.0.0" and not guardrails.habilitado()
    finally:
        monkeypatch.delenv("MANIFIESTO", raising=False)
        versionado.cargar.cache_clear()


def test_la_config_por_defecto_coincide_con_el_manifiesto():
    from sistema.config import Config
    assert versionado.diferencias_con_config(versionado.cargar(), Config(_env_file=None)) == {}


def test_un_modelo_fuera_de_la_lista_no_valida():
    m = versionado.cargar()
    malo = versionado.Manifiesto(m.nombre, "9.9.9", {**m.datos, "modelos": {**m.datos["modelos"],
                                                                            "llm": {"modelo": "gpt-x"}}}, "x")
    with pytest.raises(ValueError, match="no está en la lista autorizada"):
        versionado.validar(malo)
