"""Todo lo que publica el sistema valida contra planta_contrato (F1) y respeta cómo lo lee la planta."""

from datetime import datetime, timezone

import pytest
from planta_contrato import EstadoSistema, EventoSistema, MensajeTablet, NotaRecorrida, Topicos

from sistema.dominio.seguridad import detectar
from sistema.integraciones.mqtt import MensajeInvalido, interpretar, serializar
from sistema.procesamiento.alerta import armar_alerta

TS = datetime(2026, 11, 5, 9, 40, tzinfo=timezone.utc)
NOTA = NotaRecorrida(id="NOTA-00042", ts=TS, operador="Héctor", audio_url="/media/notas/NOTA-00042.wav",
                     fotos=["/media/fotos/rotura.jpg"], recorrida_id="REC-0007")


def alerta():
    return armar_alerta(NOTA, detectar("Se rompió algo en la descarga de la uno, sale agua a presión para todos lados"),
                        "B-101")


def test_alerta_valida_contra_el_contrato():
    evento, aviso = alerta()
    EventoSistema.model_validate_json(serializar(Topicos.EVENTOS, evento))
    MensajeTablet.model_validate_json(serializar(Topicos.TABLET, aviso))
    assert evento.tipo.value == "AlertaSeguridad" and evento.origen == "parte"
    assert evento.nota_ids == [NOTA.id] and evento.ts == NOTA.ts   # hora de la nota, no de la máquina


def test_aviso_no_cuenta_como_pregunta():
    # La planta considera pregunta a un mensaje con espera_respuesta y sin filas: el aviso no debe esperar respuesta.
    _, aviso = alerta()
    assert aviso.espera_respuesta is False
    assert "radio" in aviso.texto and "supervisor" in aviso.texto


def test_ids_idempotentes():
    assert alerta()[0].id == alerta()[0].id == "EV-NOTA-00042-SEG"
    assert alerta()[1].id == "MT-NOTA-00042-SEG"


def test_sin_deteccion_no_hay_alerta():
    with pytest.raises(ValueError):
        armar_alerta(NOTA, [], None)


def test_topico_y_modelo_deben_coincidir():
    evento, _ = alerta()
    with pytest.raises(MensajeInvalido):
        serializar(Topicos.TABLET, evento)
    with pytest.raises(MensajeInvalido):
        serializar("planta/recorridas", evento)


def test_latido_valido():
    e = EstadoSistema(ts=TS, sistema="sistema-pia3", enlace_ok=False, pendientes_sincronizar=0)
    assert EstadoSistema.model_validate_json(serializar(Topicos.ESTADO, e)) == e


def test_entrada_invalida_no_se_procesa_pero_queda_con_su_error():
    rec = interpretar(Topicos.RECORRIDAS, b'{"id": "x"}')
    assert not rec.valido and rec.modelo is None and "ts" in rec.error
    assert not interpretar("planta/otra", b"{}").valido
    assert interpretar(Topicos.RECORRIDAS, NOTA.model_dump_json().encode()).modelo == NOTA
