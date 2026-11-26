"""Datos para las pruebas de órdenes: copia de `datos/materiales.yaml` y `datos/planta.yaml` del repo oficial (lo que
hace falta) y la ruta al repo oficial para las pruebas que validan contra sus archivos (se saltean si no está)."""

from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

AR = timezone(timedelta(hours=-3))
T0 = datetime(2026, 11, 4, 8, 0, tzinfo=AR)
OFICIAL = Path(os.environ.get("PLANTA_REPO", Path(__file__).resolve().parents[2] / "academia2026-tp"))

MATERIALES = {
    "repuestos": [
        {"codigo": "TX-EMP-KIT", "nombre": "kit de empaquetadura TX-350 (3 émbolos)", "unidad": "kit", "costo_usd": 420,
         "stock": {"yacimiento": 3, "central": 12}},
        {"codigo": "TX-VAL-KIT", "nombre": "kit de válvulas de succión y descarga TX-350", "unidad": "kit",
         "costo_usd": 1900, "stock": {"yacimiento": 1, "central": 4}},
        {"codigo": "TX-ROD-CIG", "nombre": "juego de rodamientos de cigüeñal TX-350", "unidad": "juego",
         "costo_usd": 2650, "stock": {"yacimiento": 0, "central": 2}},
        {"codigo": "TX-SELLO-CAR", "nombre": "juego de sellos de cárter TX-350", "unidad": "juego", "costo_usd": 310,
         "stock": {"yacimiento": 2, "central": 6}},
        {"codigo": "ACE-ISO220", "nombre": "aceite ISO VG 220 para cárter", "unidad": "litro", "costo_usd": 9,
         "stock": {"yacimiento": 120, "central": 800}},
        {"codigo": "COR-5V-1800", "nombre": "correa 5V-1800", "unidad": "unidad", "costo_usd": 65,
         "stock": {"yacimiento": 8, "central": 40}},
        {"codigo": "ACO-ELAST-90", "nombre": "elastómero de acople tamaño 90", "unidad": "unidad", "costo_usd": 150,
         "stock": {"yacimiento": 1, "central": 5}},
        {"codigo": "FC-CART-25", "nombre": "cartucho filtrante 25 µm", "unidad": "unidad", "costo_usd": 14,
         "stock": {"yacimiento": 96, "central": 600}},
        {"codigo": "FC-CART-10", "nombre": "cartucho filtrante 10 µm", "unidad": "unidad", "costo_usd": 17,
         "stock": {"yacimiento": 40, "central": 600}},
        {"codigo": "FC-JUNTA-TAPA", "nombre": "junta de tapa de filtro FC-48", "unidad": "unidad", "costo_usd": 85,
         "stock": {"yacimiento": 2, "central": 10}},
        {"codigo": "INS-TRANS-P", "nombre": "transmisor de presión 0-250 kg/cm2", "unidad": "unidad", "costo_usd": 980,
         "stock": {"yacimiento": 1, "central": 3}},
    ],
    "lista_materiales": {
        **{b: ["TX-EMP-KIT", "TX-VAL-KIT", "TX-ROD-CIG", "TX-SELLO-CAR", "ACE-ISO220", "COR-5V-1800", "ACO-ELAST-90",
               "INS-TRANS-P"] for b in ("B-101", "B-102", "B-103")},
        "F-201A": ["FC-CART-25", "FC-JUNTA-TAPA", "INS-TRANS-P"],
        "F-201B": ["FC-CART-10", "FC-JUNTA-TAPA", "INS-TRANS-P"],
    },
    "tareas_estandar": [
        {"codigo": "T-B-EMP", "nombre": "Cambio de empaquetadura", "equipos": ["B-101", "B-102", "B-103"],
         "detiene": True, "horas": 4, "ejecutor": "propio", "repuestos": [{"codigo": "TX-EMP-KIT", "cantidad": 1}]},
        {"codigo": "T-B-VAL", "nombre": "Cambio de válvulas de succión y descarga", "equipos": ["B-101", "B-102", "B-103"],
         "detiene": True, "horas": 6, "ejecutor": "propio", "repuestos": [{"codigo": "TX-VAL-KIT", "cantidad": 1}]},
        {"codigo": "T-B-ACE", "nombre": "Reposición de aceite del cárter", "equipos": ["B-101", "B-102", "B-103"],
         "detiene": False, "horas": 0.5, "ejecutor": "propio", "repuestos": [{"codigo": "ACE-ISO220", "cantidad": 8}]},
        {"codigo": "T-B-COR", "nombre": "Cambio de correas", "equipos": ["B-101", "B-102", "B-103"], "detiene": True,
         "horas": 2, "ejecutor": "propio", "repuestos": [{"codigo": "COR-5V-1800", "cantidad": 4}]},
        {"codigo": "T-F-CAR", "nombre": "Cambio de cartuchos", "equipos": ["F-201A"], "detiene": False, "horas": 3,
         "ejecutor": "propio", "repuestos": [{"codigo": "FC-CART-25", "cantidad": 48}]},
        {"codigo": "T-F-CAR", "nombre": "Cambio de cartuchos", "equipos": ["F-201B"], "detiene": False, "horas": 3,
         "ejecutor": "propio", "repuestos": [{"codigo": "FC-CART-10", "cantidad": 48}]},
        {"codigo": "T-I-CAL", "nombre": "Calibración de instrumento",
         "equipos": ["B-101", "B-102", "B-103", "F-201A", "F-201B", "FT-401"], "detiene": False, "horas": 1,
         "ejecutor": "propio", "repuestos": []},
    ],
    "tareas_no_estandar": [
        {"codigo": "T-B-ROD", "nombre": "Cambio de rodamientos del cigüeñal", "detiene": True, "horas": 16,
         "ejecutor": "contratista"},
        {"codigo": "T-B-ALI", "nombre": "Alineación láser de acople", "detiene": True, "horas": 5,
         "ejecutor": "contratista"},
        {"codigo": "I-VIB", "nombre": "Análisis de vibraciones con colector", "detiene": False, "horas": 1,
         "ejecutor": "contratista"},
        {"codigo": "I-VAL", "nombre": "Revisión de válvulas", "detiene": True, "horas": 2, "ejecutor": "propio"},
    ],
}


def catalogo():
    from sistema.dominio.materiales import CatalogoMateriales
    return CatalogoMateriales.desde_materiales(MATERIALES)


def stock_yacimiento() -> dict[str, float]:
    return {r["codigo"]: float(r["stock"]["yacimiento"]) for r in MATERIALES["repuestos"]}


CON_RESERVA = {"B-101": "marcha", "B-102": "marcha", "B-103": "parada"}
SIN_RESERVA = {"B-101": "marcha", "B-102": "marcha", "B-103": "mantenimiento"}


class RepoRagArchivo:
    """Lo que necesita `rag.buscador.Buscador.verificar` (`fragmentos`), leído del corpus oficial con el cargador de la
    Entrega 1 (vigencia y aplicabilidad incluidas), sin PostgreSQL. La búsqueda no devuelve nada."""

    def __init__(self, base: Path):
        from sistema.rag.corpus import cargar
        corpus = cargar(base)
        self.filas = {}
        for f in corpus.fragmentos:
            doc = corpus.documento(f.documento_id)
            self.filas[f.id] = {"documento_id": f.documento_id, "texto": f.texto, "vigente_desde": f.vigente_desde,
                                "vigente_hasta": f.vigente_hasta, "aplica": f.aplica,
                                "motivo_no_aplica": f.motivo_no_aplica, "equipos": list(f.equipos),
                                "revision": f.revision, "pagina": f.pagina, "sha256": f.sha256,
                                "titulo_documento": doc.titulo if doc else "", "numero": f.numero, "titulo": f.titulo,
                                "archivo_pdf": None, "archivo_md": None, "documento_vigente": True,
                                "fecha": f.fecha}

    async def fragmentos(self, citas):
        return {c: self.filas[c] for c in citas if c in self.filas}

    async def lexica(self, consulta, filtros, n):
        return []


class BusFalso:
    """Bus en memoria: valida contra el contrato como el real y es idempotente por clave."""

    def __init__(self):
        self.publicados: list[tuple[str, dict]] = []
        self._claves: set[str] = set()
        self.ultimo_ts_planta = None

    async def publicar(self, topico, modelo, clave=None, descartable=False):
        import json

        from sistema.integraciones.mqtt import serializar
        texto = serializar(topico, modelo)
        if clave and clave in self._claves:
            return False
        if clave:
            self._claves.add(clave)
        self.publicados.append((topico, json.loads(texto)))
        return True

    def ordenes(self) -> list[dict]:
        return [p for t, p in self.publicados if t == "sistema/ordenes"]
