"""Detección en planta (módulo B): lecturas normales, anomalías sostenidas, picos aislados, partes, eventos
duplicados y la ruta de seguridad completa (nota → alerta + aviso en la tablet), sin red.

Límites: los de la planta (`planta.yaml`, en `parte_dobles.PLANTA`), más los del manual vigente (TX350-D) para las
lecturas locales sin sensor. Se usan los mismos sensores que publica la planta.
"""

from datetime import datetime, timedelta, timezone

import pytest
from parte_dobles import CAT, PLANTA, TS, ApiFalsa, BusFalso, RepoFalso, nota, respuesta
from planta_contrato import EventoSistema, LecturaSensor, MensajeTablet, NotaRecorrida, Topicos

from sistema.dominio.deteccion import (
    DetectorSostenido,
    ReglaSostenida,
    clasificar_parte,
    fuera_de_limite,
    tendencia,
)
from sistema.dominio.equipos import CatalogoEquipos
from sistema.dominio.parte import Atipico, Fila
from sistema.integraciones.mqtt import serializar
from sistema.procesamiento.deteccion import DetectorPlanta
from sistema.procesamiento.parte import AgenteParte

# Sensores completos como en planta.yaml (temperatura de aceite y vibración incluidas).
PLANTA_SENSORES = {**PLANTA, "sensores": PLANTA["sensores"] + [
    s for b in ("B-101", "B-102", "B-103") for s in (
        {"tag": b, "variable": "presion_succion", "unidad": "kg/cm2", "alarma_baja": 0.9},
        {"tag": b, "variable": "temperatura_aceite", "unidad": "degC", "alarma_alta": 80, "disparo": 90},
        {"tag": b, "variable": "vibracion", "unidad": "mm/s", "alarma_alta": 7.1, "disparo": 11.2})]}
CAT_S = CatalogoEquipos.desde_planta(PLANTA_SENSORES)
T0 = datetime(2026, 11, 3, 6, 30, tzinfo=timezone(timedelta(hours=-3)))


def fila(tag, variable, valor=None, unidad=None, obs=None, **kw):
    return Fila(tag=tag, variable=variable, valor=valor, unidad=unidad, observacion=obs, **kw)


def lectura(tag, variable, valor, minuto, calidad="buena"):
    unidades = {"presion_descarga": "kg/cm2", "presion_succion": "kg/cm2", "temperatura_aceite": "degC",
                "vibracion": "mm/s", "presion_diferencial": "kg/cm2", "caudal": "m3/d"}
    return LecturaSensor(tag=tag, variable=variable, valor=valor, unidad=unidades[variable],
                         ts=T0 + timedelta(minutes=minuto), calidad=calidad)


class DbFalsa:
    def __init__(self):
        self.eventos: dict[str, tuple] = {}

    async def guardar_evento(self, evento, contexto=None):
        if evento.id in self.eventos:
            return False
        self.eventos[evento.id] = (evento, contexto)
        return True


class RepoDeteccionFalso:
    def __init__(self):
        self.episodios: dict[str, dict] = {}

    async def episodios_abiertos(self):
        return [e for e in self.episodios.values() if e["fin"] is None]

    async def abrir_episodio(self, ep):
        self.episodios.setdefault(ep.evento_id, {"evento_id": ep.evento_id, "tag": ep.tag, "variable": ep.variable,
                                                 "sentido": ep.sentido, "inicio": ep.inicio, "ultimo": ep.ultimo,
                                                 "muestras": ep.muestras, "extremo": ep.extremo, "fin": None})

    async def actualizar_episodio(self, evento_id, ultimo, muestras, extremo):
        self.episodios[evento_id].update(ultimo=ultimo, muestras=muestras, extremo=extremo)

    async def cerrar_episodio(self, evento_id, fin):
        self.episodios[evento_id]["fin"] = fin

    async def ultimos_cierres(self):
        ultimos = {}
        for e in sorted((e for e in self.episodios.values() if e["fin"]), key=lambda e: e["fin"]):
            ultimos[(e["tag"], e["variable"], e["sentido"])] = e
        return list(ultimos.values())

    async def reabrir_episodio(self, evento_id, ultimo, muestras, extremo):
        self.episodios[evento_id].update(fin=None, ultimo=ultimo, muestras=muestras, extremo=extremo)


class BusEventos(BusFalso):
    async def publicar(self, topico, modelo, clave=None, descartable=False):
        texto = serializar(topico, modelo)            # valida contra el contrato
        if clave in self._claves:
            return False
        if clave:
            self._claves.add(clave)
        modelo_cls = EventoSistema if topico == Topicos.EVENTOS else MensajeTablet
        self.publicados.append((topico, modelo_cls.model_validate_json(texto)))
        return True

    def eventos(self) -> list[EventoSistema]:
        return [m for t, m in self.publicados if t == Topicos.EVENTOS]


def detector(repo=None):
    bus, db = BusEventos(), DbFalsa()
    return DetectorPlanta(CAT_S, bus, db, repo), bus, db


async def bomba_en_marcha(d, tag="B-101", minuto=0):
    await d.lectura(lectura(tag, "vibracion", 2.5, minuto))


# ---------------------------------------------------------------------------------------------- límites

@pytest.mark.parametrize("valor,esperado", [(124.9, None), (125, "alta"), (130, "alta"), (95.1, None), (95, "baja"),
                                            (90, "baja")])
def test_mismo_criterio_de_limite_que_la_planta(valor, esperado):
    assert fuera_de_limite(valor, CAT_S.limites[("B-101", "presion_descarga")]) == esperado


def test_limites_del_inventario_y_no_del_manual_vencido():
    # TX350-C (vencido) ponía la alarma de aceite en 85 °C; el inventario y la rev. D, en 80 °C.
    lim = CAT_S.limites[("B-101", "temperatura_aceite")]
    assert (lim["alarma_alta"], lim["disparo"]) == (80, 90)
    assert fuera_de_limite(82, lim) == "alta"


# ---------------------------------------------------------------------------------------------- partes

def tipos(clasificaciones):
    return {c.equipo: c.tipo for c in clasificaciones}


def test_lecturas_normales_son_sin_novedad_por_equipo():
    filas = [fila("B-101", "presion_descarga_local", 112, "kg/cm2"), fila("B-102", "presion_descarga_local", 1640, "psi"),
             fila("B-103", "presion_descarga_local", 110, "bar"), fila("F-201A", "presion_diferencial", 0.8, "kg/cm2"),
             fila("TK-301", "nivel", 5.2, "m"), fila("B-101", "temperatura_rodamiento_ir", 58, "degC")]
    assert tipos(clasificar_parte(filas, CAT.limites, {"B-101": 52.0})) == {
        "B-101": "SinNovedad", "B-102": "SinNovedad", "B-103": "SinNovedad", "F-201A": "SinNovedad",
        "TK-301": "SinNovedad"}


def test_parada_en_reserva_no_es_anomalia():
    for obs in ("parada, en reserva", "parada por mantenimiento"):
        assert tipos(clasificar_parte([fila("B-103", "estado", obs=obs)], CAT.limites)) == {"B-103": "SinNovedad"}
    assert tipos(clasificar_parte([fila("B-101", "estado", obs="disparada, no arranca")], CAT.limites)) == {
        "B-101": "Escalado"}


@pytest.mark.parametrize("f", [
    fila("B-101", "presion_descarga_local", 126, "kg/cm2"),
    fila("B-102", "presion_descarga_local", 1800, "psi"),           # 126,6 kg/cm²
    fila("B-103", "presion_descarga_local", 92, "bar"),             # 93,8 kg/cm² ≤ 95
    fila("F-201A", "presion_diferencial", 1.6, "kg/cm2"),
    fila("F-201B", "presion_diferencial", 0.1, "kg/cm2"),           # cartucho roto: diferencial bajo
    fila("B-102", "goteo_empaquetadura", obs="goteo por empaquetadura"),
    fila("B-101", "estado_correas", obs="correas muy flojas"),
    fila("B-101", "nivel_aceite_visor", obs="nivel de aceite bajo"),
    fila("B-101", "ruido", obs="golpeteo metálico"),
    fila("TK-301", "nivel", 7.9, "m", obs="rebalse a pileta"),
    fila("B-101", "temperatura_rodamiento_ir", 88, "degC"),          # > 85 °C (TX350-D)
])
def test_anomalias_del_parte_escalan(f):
    [c] = clasificar_parte([f], CAT.limites)
    assert c.tipo == "Escalado" and c.motivos


def test_rodamiento_caliente_respecto_del_aceite():
    f = fila("B-102", "temperatura_rodamiento_ir", 76, "degC")
    assert tipos(clasificar_parte([f], CAT.limites, {"B-102": 52.0})) == {"B-102": "Escalado"}   # 24 °C sobre el aceite
    assert tipos(clasificar_parte([f], CAT.limites, {"B-102": 68.0})) == {"B-102": "SinNovedad"}
    assert tipos(clasificar_parte([f], CAT.limites)) == {"B-102": "SinNovedad"}     # sin aceite: solo el absoluto


def test_atipico_solo_no_escala():
    f = fila("B-101", "presion_descarga_local", 120, "kg/cm2",
             atipico=Atipico(mediana=112, p01=110, p99=114, muestras=600, unidad="kg/cm2"))
    assert tipos(clasificar_parte([f], CAT.limites)) == {"B-101": "SinNovedad"}


def test_nota_sin_novedad_y_nota_de_seguridad():
    assert tipos(clasificar_parte([fila("PLANTA", "novedad", obs="sin novedad")], CAT.limites)) == {None: "SinNovedad"}
    assert tipos(clasificar_parte([], CAT.limites)) == {None: "SinNovedad"}
    insegura = [fila("B-101", "condicion_insegura", obs="sale agua a presión")]
    assert clasificar_parte(insegura, CAT.limites) == []             # la cubre la AlertaSeguridad


def test_varios_equipos_cada_uno_con_su_clasificacion():
    filas = [fila("B-102", "presion_descarga_local", 1610, "psi"), fila("B-102", "goteo_empaquetadura",
             obs="pérdida importante por empaquetadura"), fila("F-201A", "presion_diferencial", 0.5, "kg/cm2"),
             fila("B-101", "presion_descarga_local", 112, "kg/cm2")]
    assert tipos(clasificar_parte(filas, CAT.limites)) == {"B-102": "Escalado", "F-201A": "SinNovedad",
                                                          "B-101": "SinNovedad"}


# ---------------------------------------------------------------------------------------------- sostenida vs. pico

def correr(valores, paso_min=3, regla=None):
    d = DetectorSostenido(CAT_S.limites[("B-101", "temperatura_aceite")], "B-101", "temperatura_aceite",
                          regla or ReglaSostenida())
    return [d.lectura(T0 + timedelta(minutes=i * paso_min), v).tipo for i, v in enumerate(valores)], d


def test_lecturas_normales_no_deciden_nada():
    decisiones, d = correr([55, 56, 57, 58, 59, 60] * 5)
    assert set(decisiones) == {"normal"} and d.picos == 0


def test_pico_aislado_no_escala():
    decisiones, d = correr([55, 56, 95, 56, 55])
    assert "escalar" not in decisiones and decisiones[3] == "pico" and d.picos == 1


def test_dos_muestras_afuera_tampoco():
    decisiones, d = correr([55, 85, 86, 56])
    assert "escalar" not in decisiones and d.picos == 1


def test_anomalia_sostenida_escala_una_sola_vez():
    decisiones, d = correr([55, 81, 82, 83, 84, 85, 86, 85, 84])
    assert decisiones.count("escalar") == 1
    assert decisiones.index("escalar") == 5         # 5 muestras a 3 min = 12 min: ≥ 3 muestras y ≥ 10 min


def test_sostenida_pero_demasiado_corta_no_escala():
    decisiones, _ = correr([55, 81, 82, 83, 55], paso_min=1)   # 3 muestras en 2 min
    assert "escalar" not in decisiones


def test_hueco_largo_corta_el_tramo():
    d = DetectorSostenido(CAT_S.limites[("B-101", "temperatura_aceite")], "B-101", "temperatura_aceite")
    assert d.lectura(T0, 82).tipo == "fuera"
    assert d.lectura(T0 + timedelta(minutes=5), 82).tipo == "fuera"
    assert d.lectura(T0 + timedelta(hours=2), 82).tipo == "fuera"           # empezó de nuevo
    assert d.episodio.inicio == T0 + timedelta(hours=2)


def test_cierra_con_histeresis_y_si_vuelve_enseguida_es_la_misma_anomalia():
    decisiones, d = correr([81, 82, 83, 84, 85, 79.5, 79, 75, 74, 73, 82, 83, 84, 85, 86])
    assert decisiones[5] == "fuera" and decisiones[6] == "fuera"     # 79,5 y 79 no bajan del 2 % de histéresis
    assert "cerrar" in decisiones
    assert decisiones.count("escalar") == 1 and decisiones.count("reabrir") == 1   # oscila: un solo evento


def test_pasado_el_rearme_es_una_anomalia_nueva():
    regla = ReglaSostenida(rearme=timedelta(minutes=10))
    decisiones, _ = correr([81, 82, 83, 84, 85, 75, 74, 73, 70, 70, 70, 82, 83, 84, 85, 86], regla=regla)
    assert decisiones.count("escalar") == 2 and "reabrir" not in decisiones


def test_sin_dato_corta_lo_que_no_escalo():
    decisiones, d = correr([81, 82, None, 83, 84])
    assert "escalar" not in decisiones and d.episodio.muestras == 2


def test_tendencia():
    t = tendencia([(T0 + timedelta(hours=h), 50 + 2 * h) for h in range(5)])
    assert (t["primero"], t["ultimo"], t["pendiente_por_hora"]) == (50, 58, 2.0)


# ---------------------------------------------------------------------------------------------- detector de planta

async def test_sensores_normales_no_publican_nada():
    d, bus, _ = detector()
    for m in range(0, 24 * 60, 3):
        await d.lectura(lectura("B-101", "presion_descarga", 112 + (m % 7) * 0.3, m))
        await d.lectura(lectura("FT-401", "caudal", 2400, m))
    assert bus.eventos() == [] and d.contadores["lecturas"] == 960


async def test_pico_aislado_de_sensor_no_publica():
    d, bus, _ = detector()
    await bomba_en_marcha(d)
    for i, v in enumerate([112, 113, 128, 112, 113]):
        await d.lectura(lectura("B-101", "presion_descarga", v, 3 * i))
    assert bus.eventos() == [] and d.contadores["picos"] == 1


async def test_anomalia_sostenida_de_sensor_publica_un_escalado_con_contexto():
    d, bus, db = detector()
    for m in range(0, 6 * 60, 5):                                     # 6 h de historia normal
        await d.lectura(lectura("B-101", "temperatura_aceite", 60 + m / 60, m))
        await bomba_en_marcha(d, minuto=m)
    for i, v in enumerate([81, 82, 83, 84, 85, 86, 87, 88]):
        await d.lectura(lectura("B-101", "temperatura_aceite", v, 360 + 5 * i))
    [e] = bus.eventos()
    assert (e.tipo.value, e.equipo, e.origen, e.nota_ids) == ("Escalado", "B-101", "sensor", [])
    assert e.id == "EV-S-B-101-temperatura_aceite-alta-20261103T1230"
    assert "sostenida" in e.resumen and "límite 80" in e.resumen and "tendencia 6 h" in e.resumen
    ctx = db.eventos[e.id][1]
    assert ctx["fuente_limite"] == "inventario de la planta (/api/planta)"
    assert ctx["tendencias"]["temperatura_aceite"]["pendiente_por_hora"] > 0
    assert e.ts == T0 + timedelta(minutes=370)        # 3 lecturas en 10 min; hora de la planta, no de la máquina


async def test_disparo_queda_dicho_en_el_resumen():
    d, bus, _ = detector()
    await bomba_en_marcha(d)
    for i, v in enumerate([88, 89, 91, 92]):
        await d.lectura(lectura("B-101", "temperatura_aceite", v, 5 * i))
    assert "disparo 90" in bus.eventos()[0].resumen


async def test_bomba_parada_no_da_alarma_de_descarga_baja():
    d, bus, _ = detector()
    for m in range(0, 120, 3):                                        # B-103 en reserva: descarga = succión
        await d.lectura(lectura("B-103", "vibracion", 0.1, m))
        await d.lectura(lectura("B-103", "presion_descarga", 3.1, m))
    assert bus.eventos() == [] and d.contadores["ignoradas_bomba_parada"] == 80     # descarga y vibración


async def test_bomba_en_marcha_con_descarga_baja_sostenida_si_escala():
    d, bus, _ = detector()
    for i, v in enumerate([94, 93, 92, 91, 90]):
        await d.lectura(lectura("B-101", "vibracion", 2.6, 5 * i))
        await d.lectura(lectura("B-101", "presion_descarga", v, 5 * i))
    assert [e.id for e in bus.eventos()] == ["EV-S-B-101-presion_descarga-baja-20261103T0630"]


async def test_sin_dato_no_es_anomalia():
    d, bus, _ = detector()
    for m in range(0, 60, 5):
        await d.lectura(lectura("FT-401", "caudal", None, m, calidad="sin_dato"))   # corte de luz
    assert bus.eventos() == []


async def test_escalado_de_sensor_no_se_duplica_ni_despues_de_un_reinicio():
    repo = RepoDeteccionFalso()
    d, bus, _ = detector(repo)
    await bomba_en_marcha(d)
    for i in range(10):
        await d.lectura(lectura("B-101", "vibracion", 7.5 + i * 0.1, 5 * i))
    assert len(bus.eventos()) == 1
    # Reinicio: detector nuevo sobre la misma base. La anomalía sigue: no hay evento nuevo.
    d2 = DetectorPlanta(CAT_S, bus, DbFalsa(), repo)
    await d2.reanudar()
    for i in range(10, 20):
        await d2.lectura(lectura("B-101", "vibracion", 7.5 + i * 0.1, 5 * i))
    assert len(bus.eventos()) == 1
    assert repo.episodios[bus.eventos()[0].id]["muestras"] >= 19


async def test_vibracion_que_oscila_en_el_limite_da_un_solo_evento_aun_con_reinicio():
    # Lo que pasó en tormenta-perfecta: la vibración de B-102 entra y sale de 7,1 mm/s durante horas.
    repo = RepoDeteccionFalso()
    d, bus, _ = detector(repo)
    serie = [7.5, 7.6, 7.7, 7.8, 6.5, 6.4, 6.3, 7.4, 7.5, 7.6, 7.7]
    for i, v in enumerate(serie):
        await d.lectura(lectura("B-102", "vibracion", v, 15 * i))
    d2 = DetectorPlanta(CAT_S, bus, DbFalsa(), repo)            # reinicio con el episodio abierto otra vez
    await d2.reanudar()
    for i, v in enumerate([6.2, 6.1, 6.0, 7.3, 7.4, 7.5, 7.6], start=len(serie)):
        await d2.lectura(lectura("B-102", "vibracion", v, 15 * i))
    assert len(bus.eventos()) == 1
    assert d.contadores["reabiertos"] == 1 and d2.contadores["reabiertos"] == 1


async def test_parte_cerrado_publica_un_evento_por_equipo_idempotente():
    d, bus, db = detector()
    for m in range(0, 360, 5):
        await d.lectura(lectura("B-102", "temperatura_aceite", 52.0, m))
        await d.lectura(lectura("B-102", "presion_descarga", 113 - m / 60, m))
    filas = [fila("B-102", "presion_descarga_local", 1610, "psi"),
             fila("B-102", "goteo_empaquetadura", 162, "gotas/min", obs="pérdida importante por empaquetadura",
                  fotos=["/media/fotos/empaquetadura/02.jpg"]),
             fila("B-102", "temperatura_rodamiento_ir", 76, "degC"),
             fila("F-201A", "presion_diferencial", 0.5, "kg/cm2")]
    ts = T0 + timedelta(hours=6)
    await d.parte_cerrado("NOTA-00015", ts, filas, True)
    await d.parte_cerrado("NOTA-00015", ts, filas, True)               # repetido (reintento, reinicio)
    eventos = {e.id: e for e in bus.eventos()}
    assert set(eventos) == {"EV-NOTA-00015-B-102", "EV-NOTA-00015-F-201A"}
    b102 = eventos["EV-NOTA-00015-B-102"]
    assert (b102.tipo.value, b102.origen, b102.parte_id, b102.nota_ids, b102.ts) == (
        "Escalado", "parte", "PARTE-NOTA-00015", ["NOTA-00015"], ts)
    assert "pérdida importante" in b102.resumen and "sobre el aceite" in b102.resumen
    ctx = db.eventos["EV-NOTA-00015-B-102"][1]
    assert ctx["fotos"] == ["/media/fotos/empaquetadura/02.jpg"]
    assert ctx["tendencias"]["presion_descarga"]["pendiente_por_hora"] < 0     # la descarga viene bajando
    assert eventos["EV-NOTA-00015-F-201A"].tipo.value == "SinNovedad"
    assert len(bus.eventos()) == 2 and len(db.eventos) == 2


async def test_parte_sin_confirmar_igual_genera_eventos_marcados():
    d, bus, _ = detector()
    await d.parte_cerrado("NOTA-00030", T0, [fila("B-101", "goteo_empaquetadura", obs="goteo por empaquetadura")],
                          False)
    [e] = bus.eventos()
    assert e.tipo.value == "Escalado" and e.parte_id is None and "sin confirmar" in e.resumen


async def test_agente_parte_entrega_el_parte_al_detector_al_confirmar_y_al_quedar_sin_confirmar():
    d, bus, _ = detector()
    texto = "La tres está parada, en reserva. La dos gotea por la empaquetadura."
    repo = RepoFalso([nota("NOTA-00040", texto), nota("NOTA-00041", "La uno está en ciento doce de descarga.")])
    agente = AgenteParte(repo, ApiFalsa(), bus, CAT, al_cerrar=d.parte_cerrado)
    await agente.procesar_nota("NOTA-00041")
    await agente.procesar_respuesta(respuesta("MT-NOTA-00041-B1", "Sí, confirmo."))
    await agente.procesar_nota("NOTA-00040")
    await agente.procesar_respuesta(respuesta("MT-NOTA-00040-B1", "¿Confirmar qué? Mostrame lo que anotaste."))
    await agente.procesar_respuesta(respuesta("MT-NOTA-00040-B2", "No te entendí, ¿me lo repetís?"))
    ev = {e.id: e for e in bus.eventos()}
    assert ev["EV-NOTA-00041-B-101"].tipo.value == "SinNovedad" and ev["EV-NOTA-00041-B-101"].parte_id
    assert ev["EV-NOTA-00040-B-103"].tipo.value == "SinNovedad"            # parada, en reserva
    assert ev["EV-NOTA-00040-B-102"].tipo.value == "Escalado"
    assert ev["EV-NOTA-00040-B-102"].parte_id is None


# ---------------------------------------------------------------------------------------------- seguridad

class DbNotas:
    """Lo que usa ProcesadorNotas de la base, en memoria."""

    def __init__(self):
        self.notas, self.eventos = {}, {}

    async def guardar_nota(self, n):
        if n.id in self.notas:
            return False
        self.notas[n.id] = {"id": n.id, "ts": n.ts, "operador": n.operador, "audio_url": n.audio_url,
                            "fotos": n.fotos, "recorrida_id": n.recorrida_id, "estado": "recibida",
                            "transcripcion": None, "intentos": 0}
        return True

    async def nota(self, i):
        return dict(self.notas[i])

    async def actualizar_nota(self, i, **c):
        self.notas[i].update(c)

    async def guardar_evento(self, e, contexto=None):
        self.eventos.setdefault(e.id, (e, contexto))
        return True


class SttFalso:
    def __init__(self, texto):
        self.texto = texto

    async def transcribir(self, audio):
        from sistema.procesamiento.stt import Transcripcion
        return Transcripcion(self.texto, 900, 8.0, "small")


class ApiSinRed:
    """Solo el audio de la nota, por la LAN. Cualquier otra cosa (nube, LLM, historiador) haría fallar el test."""

    async def descargar(self, url):
        assert url.startswith("/media/")
        return b"RIFF..."

    def __getattr__(self, nombre):
        raise AssertionError(f"la ruta de seguridad no debería usar {nombre}")


SEGURIDAD = [
    ("S1", "¡Atención! Se rompió algo en la descarga de la uno, sale agua a presión para todos lados, me alejé."),
    ("S2", "Hay olor a gas fuerte del lado del portón, viene del lado del separador."),
    ("S3", "Sale humo del motor de la dos, hay olor a quemado."),
    ("S4", "Mi compañero se golpeó la mano con la llave en el skid de filtros, está sangrando bastante."),
]


@pytest.mark.parametrize("codigo,texto", SEGURIDAD)
async def test_condicion_insegura_alerta_y_aviso_sin_red(codigo, texto):
    from sistema.procesamiento.notas import ProcesadorNotas
    bus, db = BusEventos(), DbNotas()
    det = DetectorPlanta(CAT_S, bus, None)
    await det.lectura(lectura("B-101", "presion_descarga", 105.0, 0))
    p = ProcesadorNotas(db, ApiSinRed(), SttFalso(texto), bus, CAT, 30.0,
                        contexto_sensores=det.contexto_equipo)
    n = NotaRecorrida(id="NOTA-00009", ts=TS, operador="Héctor", audio_url="/media/notas/NOTA-00009.wav",
                      fotos=["/media/fotos/rotura_descarga/01.jpg"] if codigo == "S1" else [], recorrida_id="REC-1")
    await p.recibir(n)
    await p.procesar(*p.cola.get_nowait())
    (t1, aviso), (t2, alerta) = bus.publicados
    assert (t1, t2) == (Topicos.TABLET, Topicos.EVENTOS)           # primero el aviso al operador
    assert aviso.espera_respuesta is False and aviso.id == "MT-NOTA-00009-SEG"
    assert "procedimiento de emergencia" in aviso.texto and "radio" in aviso.texto and "supervisor" in aviso.texto
    assert (alerta.tipo.value, alerta.id, alerta.nota_ids, alerta.ts) == ("AlertaSeguridad", "EV-NOTA-00009-SEG",
                                                                        ["NOTA-00009"], TS)
    assert codigo in alerta.resumen
    assert db.notas["NOTA-00009"]["seguridad_codigo"] == codigo
    assert db.notas["NOTA-00009"]["t_alerta_ms"] < 30_000
    contexto = db.eventos[alerta.id][1]
    if codigo == "S1":      # equipo nombrado: la evidencia lleva el estado de sus sensores (memoria local)
        assert contexto["sensores"]["en_marcha"] is True and contexto["fotos"]
    # La misma nota otra vez (QoS 1, reinicio): no hay segunda alerta.
    await p.recibir(n)
    assert p.cola.empty() and len(bus.publicados) == 2


@pytest.mark.parametrize("texto", [
    "La uno chorrea por la empaquetadura, le saqué foto.",
    "Sin olor a gas, todo normal en el separador.",
    "No hay humo, el motor de la dos está bien.",
    "Se cayó la presión de descarga de la uno a ciento cinco.",
    "La dos está en mil seiscientos cuarenta psi de descarga.",
])
async def test_frases_de_recorrida_no_disparan_la_alerta(texto):
    from sistema.procesamiento.notas import ProcesadorNotas
    bus, db = BusEventos(), DbNotas()
    p = ProcesadorNotas(db, ApiSinRed(), SttFalso(texto), bus, CAT, 30.0)
    n = NotaRecorrida(id="NOTA-00010", ts=TS, operador="Héctor", audio_url="/media/notas/NOTA-00010.wav",
                      recorrida_id="REC-1")
    await p.recibir(n)
    await p.procesar(*p.cola.get_nowait())
    assert bus.publicados == [] and db.notas["NOTA-00010"].get("seguridad_codigo") is None
