"""Tools de solo lectura: esquemas estrictos, cada tool contra fuentes falsas, el ejecutor (timeouts, reintentos,
registro) y que por la API de la planta solo salgan GET."""

import asyncio
from datetime import date, timedelta

import httpx
import pytest
from herramientas_dobles import (T0, AlmacenFalso, ApiFalsa, LecturasFalsas, ORDENES, PLANTA, muestras,
                                 transporte_solo_get)

from sistema.herramientas import HERRAMIENTAS, Ejecutor, Fuentes, Herramienta, registro
from sistema.herramientas.base import ErrorHerramienta, Estricto
from sistema.integraciones.api_planta import ApiPlanta


def _ejecutor(api=None, **kw) -> Ejecutor:
    fuentes = Fuentes(planta=api or ApiFalsa(), almacen=AlmacenFalso(), lecturas=kw.pop("lecturas", None))
    return Ejecutor(fuentes, registro(), espera_reintento_s=0.001, **kw)


def _sin_extras(esquema: dict) -> list[str]:
    """Objetos del esquema JSON que aceptan propiedades no declaradas."""
    malos = []

    def recorrer(nodo, ruta):
        if isinstance(nodo, dict):
            if nodo.get("type") == "object" and "properties" in nodo and nodo.get("additionalProperties") is not False:
                malos.append(ruta)
            for k, v in nodo.items():
                recorrer(v, f"{ruta}/{k}")
        elif isinstance(nodo, list):
            for i, v in enumerate(nodo):
                recorrer(v, f"{ruta}/{i}")

    recorrer(esquema, "")
    return malos


# ---------------------------------------------------------------------- esquemas


def test_hay_las_seis_familias_de_tools():
    nombres = {h.nombre for h in HERRAMIENTAS}
    assert {"equipos_planta", "historial_sensor", "historial_ordenes", "inventario", "catalogo_tareas",
            "buscar_documentos"} <= nombres


@pytest.mark.parametrize("h", HERRAMIENTAS, ids=lambda h: h.nombre)
def test_esquemas_estrictos_sin_propiedades_extra(h: Herramienta):
    assert issubclass(h.entrada, Estricto) and issubclass(h.salida, Estricto)
    assert h.entrada.model_config["extra"] == "forbid" and h.entrada.model_config["strict"] is True
    assert _sin_extras(h.esquema_entrada()) == []
    assert _sin_extras(h.esquema_salida()) == []
    assert h.timeout_s > 0 and h.intentos >= 1


@pytest.mark.parametrize("nombre,args,campo", [
    ("equipos_planta", {"equipo": "B-101", "borrar": True}, "borrar"),               # campo extra
    ("equipos_planta", {"equipo": "B-999"}, "equipo"),                              # tag inexistente
    ("historial_ordenes", {"limite": "5"}, "limite"),                               # strict: "5" no es int
    ("historial_ordenes", {"limite": 500}, "limite"),
    ("historial_ordenes", {"desde": "2026-02-01", "hasta": "2026-01-01"}, "(raíz)"),
    ("historial_ordenes", {"codigo_falla": "F11"}, "codigo_falla"),
    ("historial_sensor", {"tag": "B-101", "variable": "vibracion", "desde": "2026-11-10T06:00:00",
                          "hasta": "2026-11-10T07:00:00"}, "desde"),               # sin zona horaria
    ("historial_sensor", {"tag": "B-101", "variable": "vibracion", "desde": "2026-09-01T00:00:00-03:00",
                          "hasta": "2026-11-10T00:00:00-03:00"}, "(raíz)"),        # más de 45 días
    ("historial_sensor", {"tag": "B-101", "variable": "humedad", "desde": "2026-11-10T06:00:00-03:00",
                          "hasta": "2026-11-10T07:00:00-03:00"}, "variable"),
    ("inventario", {"codigos": ["tx-emp-kit"]}, "codigos.0"),
    ("inventario", {"solo_con_stock": "si"}, "solo_con_stock"),
    ("catalogo_tareas", {"codigo": "DROP TABLE"}, "codigo"),
    ("buscar_documentos", {"consulta": "aceite", "k": 50}, "k"),
    ("buscar_documentos", {"consulta": "aceite", "incluir_reemplazadas": 1}, "incluir_reemplazadas"),
    ("verificar_cita", {"cita": "TX350-D 3.2"}, "cita"),
])
async def test_entrada_invalida_no_llega_a_la_fuente(nombre, args, campo):
    api = ApiFalsa()
    r = await _ejecutor(api).ejecutar(nombre, args)
    assert not r.ok and r.error.tipo == "entrada_invalida"
    assert r.intentos == 0 and api.llamadas == []
    assert any(d.startswith(campo) for d in r.error.detalles), r.error.detalles


async def test_herramienta_desconocida():
    r = await _ejecutor().ejecutar("borrar_ordenes", {})
    assert not r.ok and r.error.tipo == "herramienta_desconocida"


# ---------------------------------------------------------------------- equipos de planta


async def test_equipos_planta_con_sensores_y_limites():
    r = await _ejecutor().ejecutar("equipos_planta", {"equipo": "B-101"})
    assert r.ok
    (e,) = r.datos["equipos"]
    assert (e["tag"], e["modelo"], e["manometro_local_unidad"], e["rol_inicial"]) == ("B-101", "TX-350", "kg/cm2",
                                                                                       "servicio")
    vib = next(s for s in e["sensores"] if s["variable"] == "vibracion")
    assert (vib["alarma_alta"], vib["disparo"], vib["alarma_baja"]) == (7.1, 11.2, None)


async def test_equipos_por_tipo_y_equipo_inexistente():
    r = await _ejecutor().ejecutar("equipos_planta", {"tipo": "bomba", "incluir_sensores": False})
    assert [e["tag"] for e in r.datos["equipos"]] == ["B-101", "B-103"]
    assert all(e["sensores"] == [] for e in r.datos["equipos"])
    r = await _ejecutor().ejecutar("equipos_planta", {"equipo": "TK-301"})
    assert not r.ok and r.error.tipo == "no_encontrado" and r.intentos == 1


# ---------------------------------------------------------------------- historial de sensores


def _sensor(**kw):
    return {"tag": "B-101", "variable": "vibracion", "desde": T0.isoformat(),
            "hasta": (T0 + timedelta(hours=1)).isoformat(), **kw}


async def test_historial_sensor_resumen_y_limites():
    r = await _ejecutor().ejecutar("historial_sensor", _sensor())
    assert r.ok
    d = r.datos
    s = d["resumen"]
    assert (d["fuente"], d["unidad"], d["alarma_alta"], d["agregado"]) == ("historiador", "mm/s", 7.1, False)
    assert s["n_muestras"] == 60 and s["primero"] == 6.0 and s["ultimo"] == pytest.approx(8.95)
    assert s["pendiente_por_hora"] == pytest.approx(3.0, abs=0.01)                   # 0,05 por minuto
    assert s["muestras_sobre_alarma_alta"] == sum(6.0 + 0.05 * i > 7.1 for i in range(60))
    assert s["muestras_sobre_disparo"] == 0


async def test_historial_sensor_agrega_si_hay_muchas_muestras():
    r = await _ejecutor().ejecutar("historial_sensor", _sensor(max_puntos=10))
    pts = r.datos["puntos"]
    assert r.datos["agregado"] and len(pts) == 10 and sum(p["n"] for p in pts) == 60
    assert pts[0]["minimo"] == 6.0 and pts[0]["maximo"] == pytest.approx(6.25)


async def test_historial_sensor_sin_sensor_para_esa_variable():
    r = await _ejecutor().ejecutar("historial_sensor", _sensor(variable="caudal"))
    assert not r.ok and r.error.tipo == "no_encontrado"


async def test_historial_sensor_usa_lecturas_locales_si_el_historiador_no_responde():
    api = ApiFalsa(fallar=httpx.ConnectError("caído"))
    locales = LecturasFalsas([{"ts": T0 + timedelta(minutes=i), "valor": 5.0} for i in range(5)])
    r = await _ejecutor(api, lecturas=locales).ejecutar("historial_sensor", _sensor())
    assert r.ok and r.datos["fuente"] == "lecturas_locales" and r.datos["resumen"]["n_muestras"] == 5
    assert sum(1 for x in api.llamadas if x[0] == "historian") == 3                  # reintentó antes de caer


async def test_historial_sensor_sin_respaldo_informa_no_disponible():
    api = ApiFalsa(fallar=httpx.ConnectError("caído"))
    r = await _ejecutor(api).ejecutar("historial_sensor", _sensor())
    assert not r.ok and r.error.tipo == "no_disponible"


# ---------------------------------------------------------------------- historial de órdenes


async def test_historial_ordenes_filtros_y_conteos():
    r = await _ejecutor().ejecutar("historial_ordenes", {"equipo": "B-103", "tarea": "T-B-EMP"})
    d = r.datos
    assert r.ok and d["total"] == 3
    assert [o["id"] for o in d["ordenes"]] == ["OT-H-0001", "OT-26-0069", "OT-25-0065"]   # más reciente primero
    assert d["ordenes"][2]["cita"] == "historial OT-25-0065"
    assert d["ordenes"][0]["origen"] == "simulador" and d["ordenes"][0]["trabajo_realizado"] == "Cambio de empaquetadura"
    assert d["por_tarea"] == {"T-B-EMP": 3} and d["por_codigo_falla"] == {"F01": 1} and d["sin_codigo_falla"] == 2


async def test_historial_ordenes_texto_entiende_abreviaturas_de_campo():
    # "cbio de empaq, embolo rayado" se encuentra buscando "cambio empaquetadura".
    r = await _ejecutor().ejecutar("historial_ordenes", {"texto": "cambio empaquetadura embolo"})
    assert [o["id"] for o in r.datos["ordenes"]] == ["OT-25-0065"]


async def test_historial_ordenes_por_fechas_limite_y_orden():
    r = await _ejecutor().ejecutar("historial_ordenes", {"desde": "2025-01-01", "hasta": "2025-12-31", "limite": 1,
                                                         "mas_recientes_primero": False})
    assert r.datos["total"] == 2 and [o["id"] for o in r.datos["ordenes"]] == ["OT-25-0024"]


# ---------------------------------------------------------------------- inventario y tareas


async def test_inventario_por_equipo_y_stock():
    r = await _ejecutor().ejecutar("inventario", {"equipo": "B-103", "almacen": "yacimiento", "solo_con_stock": True})
    assert r.ok
    assert [x["codigo"] for x in r.datos["repuestos"]] == ["TX-EMP-KIT"]               # rodamientos: 0 en yacimiento
    assert r.datos["repuestos"][0]["total"] == 15 and {a["codigo"] for a in r.datos["almacenes"]} == {"yacimiento",
                                                                                                    "central"}


async def test_inventario_informa_codigos_que_no_existen():
    r = await _ejecutor().ejecutar("inventario", {"codigos": ["TX-ROD-CIG", "350-EMP-03"]})
    assert [x["codigo"] for x in r.datos["repuestos"]] == ["TX-ROD-CIG"]
    assert r.datos["no_encontrados"] == ["350-EMP-03"]


async def test_catalogo_tareas_costos_por_equipo():
    r = await _ejecutor().ejecutar("catalogo_tareas", {"equipo": "B-103"})
    tareas = {t["codigo"]: t for t in r.datos["tareas"]}
    assert set(tareas) == {"T-B-EMP", "T-B-ROD"}
    assert tareas["T-B-EMP"]["costo_repuestos_usd"] == {"B-103": 420.0}
    assert [x["equipo"] for x in tareas["T-B-EMP"]["repuestos"]] == ["B-103"]
    assert tareas["T-B-ROD"]["estandar"] is False and tareas["T-B-ROD"]["ejecutor"] == "contratista"
    r = await _ejecutor().ejecutar("catalogo_tareas", {"codigo": "T-B-ALI", "equipo": "F-201B"})
    assert not r.ok and r.error.tipo == "no_encontrado"


async def test_tools_de_sql_sin_catalogo_configurado():
    e = Ejecutor(Fuentes(planta=ApiFalsa()), registro())
    r = await e.ejecutar("inventario", {})
    assert not r.ok and r.error.tipo == "no_disponible"
    r = await e.ejecutar("buscar_documentos", {"consulta": "aceite de la bomba"})
    assert not r.ok and r.error.tipo == "no_disponible"


# ---------------------------------------------------------------------- ejecutor


class _E(Estricto):
    x: int = 0


def _tool(funcion, timeout_s=1.0, intentos=3) -> dict:
    return {"t": Herramienta("t", "T", "prueba", _E, _E, funcion, timeout_s=timeout_s, intentos=intentos)}


async def test_reintenta_fallas_transitorias_y_despues_anda():
    llamadas = []

    async def f(_fuentes, e):
        llamadas.append(1)
        if len(llamadas) < 3:
            raise httpx.ReadTimeout("lento")
        return _E(x=e.x + 1)

    r = await Ejecutor(Fuentes(planta=ApiFalsa()), _tool(f), espera_reintento_s=0.001).ejecutar("t", {"x": 1})
    assert r.ok and r.datos == {"x": 2} and r.intentos == 3


async def test_timeout_por_intento():
    async def f(_fuentes, e):
        await asyncio.sleep(5)

    r = await Ejecutor(Fuentes(planta=ApiFalsa()), _tool(f, timeout_s=0.05, intentos=2),
                       espera_reintento_s=0.001).ejecutar("t", {})
    assert not r.ok and r.error.tipo == "timeout" and r.intentos == 2 and r.duracion_ms < 2000


async def test_errores_no_transitorios_no_se_reintentan():
    llamadas = []

    async def f(_fuentes, e):
        llamadas.append(1)
        raise ValueError("bug")

    r = await Ejecutor(Fuentes(planta=ApiFalsa()), _tool(f)).ejecutar("t", {})
    assert not r.ok and r.error.tipo == "error_interno" and len(llamadas) == 1

    async def g(_fuentes, e):
        raise ErrorHerramienta("sin_datos", "nada")

    r = await Ejecutor(Fuentes(planta=ApiFalsa()), _tool(g)).ejecutar("t", {})
    assert r.error.tipo == "sin_datos" and r.intentos == 1


async def test_5xx_se_reintenta_y_4xx_no():
    pedido = httpx.Request("GET", "http://sim/x")
    for codigo, esperado in ((503, 3), (404, 1)):
        llamadas = []

        async def f(_fuentes, e, codigo=codigo):
            llamadas.append(1)
            raise httpx.HTTPStatusError("x", request=pedido, response=httpx.Response(codigo, request=pedido))

        await Ejecutor(Fuentes(planta=ApiFalsa()), _tool(f), espera_reintento_s=0.001).ejecutar("t", {})
        assert len(llamadas) == esperado


async def test_salida_de_otro_tipo_es_error():
    async def f(_fuentes, e):
        return {"x": 1}

    r = await Ejecutor(Fuentes(planta=ApiFalsa()), _tool(f)).ejecutar("t", {})
    assert not r.ok and r.error.tipo == "error_interno"


class _Registro:
    def __init__(self, falla=False):
        self.filas, self.falla = [], falla

    async def registrar_intento(self, **kw):
        if self.falla:
            raise RuntimeError("base caída")
        self.filas.append(kw)


async def test_cada_llamada_queda_registrada_y_un_registro_caido_no_tumba_la_tool():
    reg = _Registro()
    e = _ejecutor(registro=reg)
    await e.ejecutar("equipos_planta", {"equipo": "B-101"}, origen="mcp", conversacion_id="C1")
    await e.ejecutar("equipos_planta", {"equipo": "B-1"}, origen="mcp")
    assert [(f["nombre"], f["ok"], f["origen"]) for f in reg.filas] == [("equipos_planta", True, "mcp"),
                                                                         ("equipos_planta", False, "mcp")]
    assert reg.filas[0]["conversacion_id"] == "C1" and reg.filas[1]["error"].startswith("entrada_invalida")
    r = await _ejecutor(registro=_Registro(falla=True)).ejecutar("equipos_planta", {})
    assert r.ok


# ---------------------------------------------------------------------- solo lectura por HTTP


async def test_por_la_api_de_la_planta_solo_salen_get():
    metodos: list[str] = []
    api = ApiPlanta("http://sim:8100", intentos=1)
    api._http = httpx.AsyncClient(base_url="http://sim:8100", transport=transporte_solo_get(
        {"/api/planta": PLANTA, "/api/historian": muestras(10), "/api/historial-ordenes": ORDENES}, metodos))
    e = Ejecutor(Fuentes(planta=api, almacen=AlmacenFalso()), registro())
    for nombre, args in (("equipos_planta", {}), ("historial_sensor", _sensor()),
                         ("historial_ordenes", {"equipo": "B-103"})):
        assert (await e.ejecutar(nombre, args)).ok, nombre
    await api.cerrar()
    assert metodos and set(metodos) == {"GET"}
    assert not any(hasattr(api, m) for m in ("post", "put", "delete", "patch"))


def test_fecha_de_hoy_por_defecto():
    assert Fuentes(planta=ApiFalsa()).hoy() == date.today()
