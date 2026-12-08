"""Central de mantenimiento (API, web y CLI) y la sincronización con la planta por el enlace."""

from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from ordenes_dobles import SIN_RESERVA, BusFalso
from starlette.testclient import TestClient
from test_flujo_ordenes import Sistema, ev_parte

from sistema.central import cli
from sistema.central.almacen import AlmacenCentral
from sistema.central.app import crear_app
from sistema.ordenes.repositorio import RepoOrdenesMemoria
from sistema.ordenes.sincronizacion import SincronizadorCentral


def orden(estado="PendienteAprobacion", ejecutor="propio", version=2, oid="OT-SIS-0001"):
    return {"tipo": "orden", "orden": {"id": oid, "version": version, "estado": estado, "equipo": "B-102",
                                       "tareas": ["T-B-VAL"], "ejecutor": ejecutor, "detiene_equipo": True,
                                       "reduce_inyeccion": True, "correlacion_id": "COR-X", "evento_ids": ["EV-1"],
                                       "motivo": "reduce la inyección <script>", "repuestos": [], "ts": "2026-11-04",
                                       "costo_usd": 1900, "analisis": {}, "habilita": None,
                                       "monto_habilita_usd": None}}


def test_decisiones_validan_rol_estado_y_motivo():
    a = AlmacenCentral()
    a.recibir([orden()])
    assert a.decidir("OT-SIS-0001", "cerrar", None, None)[0] is False
    assert a.decidir("OT-SIS-0001", "rechazar", "jp", "")[0] is False          # el rechazo requiere motivo
    ok, _, d = a.decidir("OT-SIS-0001", "aprobar", "jp", None)
    assert ok and d["rol"] == "planificador" and d["estado"] == "enviada"
    assert a.decidir("OT-SIS-0001", "rechazar", "jp", "x")[0] is False          # ya hay una enviada
    a.recibir([{"tipo": "decision", "id": d["id"], "estado": "aplicada", "resultado": "ok"}])
    assert a.decisiones("aplicada")[0]["id"] == d["id"]


def test_version_vieja_no_pisa_la_nueva():
    a = AlmacenCentral()
    a.recibir([orden(version=3, estado="Aprobada")])
    a.recibir([orden(version=2)])
    assert a.orden("OT-SIS-0001")["estado"] == "Aprobada"


def test_web_y_api():
    a = AlmacenCentral()
    a.recibir([orden(), orden("Ejecutada", "Servipat", oid="OT-SIS-0002")])
    c = TestClient(crear_app(a))
    pagina = c.get("/").text
    assert "Pendientes de aprobación (1)" in pagina and "Certificar y emitir habilita" in pagina
    assert "<script>" not in pagina                                     # el texto de la planta se escapa
    r = c.post("/ordenes/OT-SIS-0001/aprobar", data={"quien": "JP", "motivo": ""}, follow_redirects=False,
               headers={"Origin": "http://testserver"})
    assert r.status_code == 303
    assert "esperando a la planta" in c.get("/").text
    r = c.post("/api/ordenes/OT-SIS-0002/observar", json={"quien": "insp", "motivo": ""})
    assert r.status_code == 409
    r = c.post("/api/ordenes/OT-SIS-0002/observar", json={"quien": "insp", "motivo": "horas de más"})
    assert r.status_code == 200 and r.json()["decision"]["rol"] == "inspector"


def test_sync_con_token():
    a = AlmacenCentral()
    c = TestClient(crear_app(a, token="t"))
    assert c.post("/api/sync", json={"items": []}).status_code == 401
    assert c.post("/api/sync", json={"items": [orden()]}, headers={"Authorization": "Bearer t"}).json()["recibidos"] == 1


async def test_sincronizacion_de_punta_a_punta():
    """Planta → Central (outbox), planificador aprueba en la Central, la planta aplica y confirma."""
    repo, bus = RepoOrdenesMemoria(), BusFalso()
    s = Sistema(repo, bus, SIN_RESERVA)
    await s.escalar(*ev_parte("NOTA-1", "B-102", "golpeteo metálico"))
    (o,) = await repo.listar()
    almacen = AlmacenCentral()
    http = httpx.AsyncClient(transport=httpx.ASGITransport(app=crear_app(almacen)), base_url="http://central")
    sync = SincronizadorCentral(repo, s.servicio, "http://central", http=http)
    await sync.ciclo()
    assert almacen.orden(o.id)["estado"] == "PendienteAprobacion" and repo.pendientes_sincronizar() == 0
    ok, _, d = almacen.decidir(o.id, "aprobar", "Juan Pablo", "hay reserva desde las 14")
    assert ok
    await sync.ciclo()                                   # baja la decisión y la aplica
    assert (await repo.obtener(o.id)).estado == "Aprobada"
    assert bus.ordenes()[-1]["estado"] == "Aprobada"
    await sync.ciclo()                                   # sube el estado nuevo y el resultado
    assert almacen.orden(o.id)["estado"] == "Aprobada"
    assert almacen.decisiones(orden_id=o.id)[0]["estado"] == "aplicada"
    await sync.ciclo()                                   # la decisión ya aplicada no se vuelve a aplicar
    assert len([t for t in repo.transiciones if t["orden_id"] == o.id and t["a"] == "Aprobada"]) == 1


async def test_sin_enlace_lo_pendiente_espera():
    repo, bus = RepoOrdenesMemoria(), BusFalso()
    s = Sistema(repo, bus, SIN_RESERVA)
    await s.escalar(*ev_parte("NOTA-1", "B-102", "golpeteo metálico"))

    def caido(request):
        raise httpx.ConnectError("enlace caído")

    sync = SincronizadorCentral(repo, s.servicio, "http://central",
                                http=httpx.AsyncClient(transport=httpx.MockTransport(caido), base_url="http://central"))
    with pytest.raises(httpx.ConnectError):
        await sync.ciclo()
    assert repo.pendientes_sincronizar() == 2


def test_cli(monkeypatch, capsys):
    a = AlmacenCentral()
    a.recibir([orden()])
    real = TestClient(crear_app(a), base_url="http://localhost:8200")
    monkeypatch.setattr(cli.httpx, "Client", lambda **k: real)
    assert cli.main(["listar"]) == 0
    assert "OT-SIS-0001" in capsys.readouterr().out
    assert cli.main(["aprobar", "OT-SIS-0001", "--quien", "jp"]) == 0
    assert cli.main(["rechazar", "OT-SIS-0001"]) == 1


# ---------------------------------------------------------------------------------------------- seguridad


def test_con_token_toda_la_api_pide_autenticacion():
    a = AlmacenCentral()
    a.recibir([orden()])
    c = TestClient(crear_app(a, token="secreto"))
    bien = {"Authorization": "Bearer secreto"}
    for metodo, ruta in [("get", "/api/ordenes"), ("get", "/api/ordenes/OT-SIS-0001"),
                         ("post", "/api/ordenes/OT-SIS-0001/aprobar"), ("get", "/api/sync/decisiones")]:
        assert getattr(c, metodo)(ruta).status_code == 401, ruta
        assert getattr(c, metodo)(ruta, headers={"Authorization": "Bearer otro"}).status_code == 401, ruta
    assert c.get("/api/ordenes", headers=bien).status_code == 200
    assert c.post("/api/ordenes/OT-SIS-0001/aprobar", json={"quien": "jp"}, headers=bien).status_code == 200
    assert c.get("/salud").status_code == 200                       # el healthcheck no pide token


@pytest.mark.parametrize("cabeceras", [{}, {"Origin": "http://atacante.example"},
                                       {"Referer": "http://atacante.example/pagina"}])
def test_formulario_de_otro_origen_se_rechaza(cabeceras):
    a = AlmacenCentral()
    a.recibir([orden()])
    c = TestClient(crear_app(a))
    r = c.post("/ordenes/OT-SIS-0001/aprobar", data={"quien": "x"}, headers=cabeceras, follow_redirects=False)
    assert r.status_code == 403
    assert a.decisiones() == []                                     # no se mandó nada a la planta


def test_formulario_del_mismo_origen_por_referer():
    a = AlmacenCentral()
    a.recibir([orden()])
    c = TestClient(crear_app(a))
    r = c.post("/ordenes/OT-SIS-0001/aprobar", data={"quien": "x"}, follow_redirects=False,
               headers={"Referer": "http://testserver/"})
    assert r.status_code == 303 and r.headers["location"].startswith("/?mensaje=")


def test_cabeceras_de_seguridad():
    c = TestClient(crear_app(AlmacenCentral()))
    for ruta in ("/", "/api/ordenes", "/salud"):
        h = c.get(ruta).headers
        assert "script-src" not in h["content-security-policy"] and "default-src 'none'" in h["content-security-policy"]
        assert "frame-ancestors 'none'" in h["content-security-policy"]
        assert h["x-content-type-options"] == "nosniff" and h["x-frame-options"] == "DENY"


@pytest.mark.parametrize("cuerpo,estado", [(b"{roto", 400), (b"[1, 2]", 400), (b'"texto"', 400),
                                           (b'{"items": "no"}', 400), (b'{"items": [{"tipo": "orden"}]}', 400),
                                           (b'{"items": [{"tipo": "decision"}]}', 400)])
def test_cuerpos_invalidos_son_4xx_no_500(cuerpo, estado):
    c = TestClient(crear_app(AlmacenCentral()), raise_server_exceptions=False)
    assert c.post("/api/sync", content=cuerpo, headers={"content-type": "application/json"}).status_code == estado


def test_cuerpo_demasiado_grande():
    c = TestClient(crear_app(AlmacenCentral()), raise_server_exceptions=False)
    grande = b'{"items": [], "relleno": "' + b"x" * (3 * 2**20) + b'"}'
    assert c.post("/api/sync", content=grande, headers={"content-type": "application/json"}).status_code == 413


def test_quien_y_motivo_se_acotan_y_se_escapan():
    a = AlmacenCentral()
    a.recibir([orden()])
    c = TestClient(crear_app(a))
    r = c.post("/api/ordenes/OT-SIS-0001/rechazar", json={"quien": ["no", "texto"], "motivo": "<b>" + "m" * 5000})
    d = r.json()["decision"]
    assert r.status_code == 200 and d["quien"] == "planificador" and len(d["motivo"]) == 1000
    assert "<b>mmm" not in c.get("/").text


def test_mensaje_de_la_redireccion_va_codificado():
    a = AlmacenCentral()
    a.recibir([orden()])
    c = TestClient(crear_app(a))
    r = c.post("/ordenes/OT-SIS-0001/observar", data={"quien": "x"}, follow_redirects=False,
               headers={"Origin": "http://testserver"})
    ubicacion = r.headers["location"]
    assert " " not in ubicacion and ubicacion.startswith("/?mensaje=")
    assert parse_qs(urlsplit(ubicacion).query)["mensaje"] == ["error: observar requiere un motivo"]


def test_cli_manda_el_token(monkeypatch, capsys):
    a = AlmacenCentral()
    a.recibir([orden()])
    clientes = {}

    def cliente(**k):
        clientes["k"] = k
        return TestClient(crear_app(a, token="t"), base_url="http://localhost:8200", headers=dict(k.get("headers") or {}))

    monkeypatch.setattr(cli.httpx, "Client", cliente)
    assert cli.main(["--token", "t", "listar"]) == 0
    assert clientes["k"]["headers"] == {"Authorization": "Bearer t"}
    assert cli.main(["listar"]) == 1                                # sin token: 401, sin traza
    assert "error 401" in capsys.readouterr().out
