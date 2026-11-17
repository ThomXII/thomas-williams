"""Dobles de las fuentes de las tools: la planta (datos de `datos/planta.yaml` y `materiales.yaml` del repo oficial,
copiados en lo que hace falta), el almacén y las lecturas locales."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import httpx

AR = timezone(timedelta(hours=-3))
T0 = datetime(2026, 11, 10, 6, 0, tzinfo=AR)

PLANTA = {
    "planta": {"nombre": "Planta de Inyección PIA-3"},
    "equipos": [
        {"tag": "B-101", "tipo": "bomba", "descripcion": "Bomba alternativa triplex 1", "fabricante": "Trimax Industrial",
         "modelo": "TX-350", "nombres": ["la uno", "la 1"], "manometro_local": {"unidad": "kg/cm2"},
         "rol_inicial": "servicio"},
        {"tag": "B-103", "tipo": "bomba", "descripcion": "Bomba alternativa triplex 3", "fabricante": "Trimax Industrial",
         "modelo": "TX-350", "nombres": ["la tres", "la de reserva"], "manometro_local": {"unidad": "bar"},
         "rol_inicial": "reserva"},
        {"tag": "F-201B", "tipo": "filtro", "descripcion": "Filtro de cartuchos secundario 10 µm",
         "fabricante": "Filtrapat", "modelo": "FC-48", "nombres": ["el filtro B"], "cartuchos": 48},
    ],
    "sensores": [
        {"tag": "B-101", "variable": "temperatura_aceite", "unidad": "degC", "alarma_alta": 80, "disparo": 90},
        {"tag": "B-101", "variable": "vibracion", "unidad": "mm/s", "alarma_alta": 7.1, "disparo": 11.2},
        {"tag": "B-103", "variable": "vibracion", "unidad": "mm/s", "alarma_alta": 7.1, "disparo": 11.2},
        {"tag": "F-201B", "variable": "presion_diferencial", "unidad": "kg/cm2", "alarma_alta": 1.5,
         "alarma_baja": 0.15},
    ],
}

ORDENES = [
    {"id": "OT-25-0065", "fecha_aviso": "2025-06-02T08:00-03:00", "fecha_cierre": "2025-06-02T12:00-03:00",
     "equipo": "B-103", "tipo": "correctiva", "tareas": ["T-B-EMP"], "ejecutor": "propio",
     "aviso": "b3 pierde x empaq", "trabajo_realizado": "cbio de empaq, embolo rayado", "repuestos":
         [{"codigo": "TX-EMP-KIT", "cantidad": 1}], "horas": 4.0, "codigo_falla": None, "estado": "Cerrada",
     "origen": "archivo"},
    {"id": "OT-25-0024", "fecha_aviso": "2025-03-01T08:00-03:00", "equipo": "B-101", "tipo": "correctiva",
     "tareas": ["T-B-VAL"], "ejecutor": "propio", "aviso": "vibra", "trabajo_realizado": "cambio de valvulas",
     "repuestos": [{"codigo": "TX-VAL-KIT", "cantidad": 1}], "horas": 6.0, "codigo_falla": "F02",
     "estado": "Cerrada", "origen": "archivo"},
    {"id": "OT-26-0069", "fecha_aviso": "2026-09-10T08:00-03:00", "equipo": "B-103", "tipo": "correctiva",
     "tareas": ["T-B-EMP"], "ejecutor": "propio", "aviso": "goteo empaquetadura",
     "trabajo_realizado": "se cambio empaquetadura", "repuestos": [], "horas": 4.0, "codigo_falla": "F01",
     "estado": "Cerrada", "origen": "archivo"},
    # Formato de las órdenes que genera el simulador.
    {"id": "OT-H-0001", "fecha": "2026-11-05T10:00:00-03:00", "equipo": "B-103", "tareas": ["T-B-EMP"],
     "ejecutor": "propio", "descripcion": "Cambio de empaquetadura", "estado": "Cerrada", "origen": "simulador"},
]

REPUESTOS = [
    {"codigo": "TX-EMP-KIT", "nombre": "kit de empaquetadura TX-350 (3 émbolos)", "unidad": "kit",
     "costo_usd": 420.0, "stock": {"yacimiento": 3, "central": 12}, "equipos": ["B-101", "B-103"]},
    {"codigo": "TX-ROD-CIG", "nombre": "juego de rodamientos de cigüeñal TX-350", "unidad": "juego",
     "costo_usd": 2650.0, "stock": {"yacimiento": 0, "central": 2}, "equipos": ["B-101", "B-103"]},
    {"codigo": "FC-CART-10", "nombre": "cartucho filtrante 10 µm", "unidad": "unidad", "costo_usd": 17.0,
     "stock": {"yacimiento": 40, "central": 600}, "equipos": ["F-201B"]},
]

TAREAS = [
    {"codigo": "T-B-EMP", "nombre": "Cambio de empaquetadura", "estandar": True, "detiene": True, "horas": 4.0,
     "ejecutor": "propio", "equipos": ["B-101", "B-103"],
     "repuestos": [{"equipo": e, "codigo": "TX-EMP-KIT", "nombre": "kit", "cantidad": 1.0,
                    "costo_usd_unitario": 420.0} for e in ("B-101", "B-103")]},
    {"codigo": "T-F-CAR", "nombre": "Cambio de cartuchos", "estandar": True, "detiene": False, "horas": 3.0,
     "ejecutor": "propio", "equipos": ["F-201B"],
     "repuestos": [{"equipo": "F-201B", "codigo": "FC-CART-10", "nombre": "cartucho", "cantidad": 48.0,
                    "costo_usd_unitario": 17.0}]},
    {"codigo": "T-B-ROD", "nombre": "Cambio de rodamientos del cigüeñal", "estandar": False, "detiene": True,
     "horas": 16.0, "ejecutor": "contratista", "equipos": ["*"], "repuestos": []},
]


def muestras(n: int = 60, inicio: float = 6.0, paso: float = 0.05, desde: datetime = T0) -> list[dict]:
    return [{"ts": (desde + timedelta(minutes=i)).isoformat(), "valor": round(inicio + paso * i, 3)} for i in range(n)]


class ApiFalsa:
    """LectorPlanta en memoria. `fallar` hace que el historiador tire esa excepción."""

    def __init__(self, historian: list[dict] | None = None, fallar: Exception | None = None):
        self._historian = historian if historian is not None else muestras()
        self.fallar = fallar
        self.llamadas: list[tuple] = []

    async def planta(self) -> dict:
        self.llamadas.append(("planta",))
        return PLANTA

    async def historian(self, tag, variable, desde=None, hasta=None) -> list[dict]:
        self.llamadas.append(("historian", tag, variable))
        if self.fallar:
            raise self.fallar
        return list(self._historian)

    async def historial_ordenes(self, equipo=None, desde=None, hasta=None) -> list[dict]:
        self.llamadas.append(("historial_ordenes", equipo))
        return [o for o in ORDENES if not equipo or o["equipo"] == equipo]


class AlmacenFalso:
    async def repuestos(self, codigos=None, equipo=None) -> list[dict]:
        return [r for r in REPUESTOS if (codigos is None or r["codigo"] in codigos)
                and (equipo is None or equipo in r["equipos"])]

    async def almacenes(self) -> list[dict]:
        return [{"codigo": "yacimiento", "descripcion": "planta", "demora_dias_min": 0, "demora_dias_max": 0},
                {"codigo": "central", "descripcion": "Comodoro", "demora_dias_min": 3, "demora_dias_max": 5}]

    async def tareas(self, equipo=None, codigo=None, estandar=None) -> list[dict]:
        return [t for t in TAREAS if (equipo is None or equipo in t["equipos"] or "*" in t["equipos"])
                and (codigo is None or t["codigo"] == codigo) and (estandar is None or t["estandar"] == estandar)]


class LecturasFalsas:
    def __init__(self, filas: list[dict]):
        self.filas = filas

    async def lecturas(self, tag, variable, desde, hasta, limite) -> list[dict]:
        return self.filas[:limite]


def transporte_solo_get(rutas: dict[str, object], metodos: list[str]) -> httpx.MockTransport:
    """API de la planta por HTTP falso: registra el método de cada pedido (las tools solo pueden usar GET)."""

    def manejar(request: httpx.Request) -> httpx.Response:
        metodos.append(request.method)
        for prefijo, cuerpo in rutas.items():
            if request.url.path.startswith(prefijo):
                return httpx.Response(200, json=cuerpo)
        return httpx.Response(404, json={"detail": "no"})

    return httpx.MockTransport(manejar)
