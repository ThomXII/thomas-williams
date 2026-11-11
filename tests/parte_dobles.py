"""Dobles de prueba del parte por voz: la planta real (datos de `GET /api/planta`), la API, el bus y el repositorio.

`PLANTA` copia equipos, manómetros y sensores de `datos/planta.yaml` del repo oficial (commit fijado en
pyproject.toml). El repositorio en memoria imita la semántica de `RepoPartes` (idempotencia, respuesta única por
mensaje); el test de integración con PostgreSQL corre lo mismo contra la base real.
"""

from __future__ import annotations

import copy
from datetime import datetime, timedelta, timezone

from planta_contrato import MensajeTablet, RespuestaOperador, Topicos

from sistema.dominio import ids
from sistema.dominio.equipos import CatalogoEquipos
from sistema.dominio.parte import Fila
from sistema.integraciones.mqtt import serializar

PLANTA = {
    "equipos": [
        {"tag": "B-101", "tipo": "bomba", "descripcion": "Bomba alternativa triplex 1",
         "nombres": ["la uno", "la 1", "la de la punta", "la del portón", "bomba uno"],
         "manometro_local": {"unidad": "kg/cm2"}},
        {"tag": "B-102", "tipo": "bomba", "descripcion": "Bomba alternativa triplex 2",
         "nombres": ["la dos", "la 2", "la del medio", "bomba dos"], "manometro_local": {"unidad": "psi"}},
        {"tag": "B-103", "tipo": "bomba", "descripcion": "Bomba alternativa triplex 3",
         "nombres": ["la tres", "la 3", "la del fondo", "la de reserva", "bomba tres"],
         "manometro_local": {"unidad": "bar"}},
        {"tag": "F-201A", "tipo": "filtro", "descripcion": "Filtro de cartuchos primario 25 µm",
         "nombres": ["el filtro A", "el primario", "el de la izquierda", "el grueso"]},
        {"tag": "F-201B", "tipo": "filtro", "descripcion": "Filtro de cartuchos secundario 10 µm",
         "nombres": ["el filtro B", "el secundario", "el de la derecha", "el fino"]},
        {"tag": "TK-301", "tipo": "tanque", "descripcion": "Tanque pulmón de agua tratada",
         "nombres": ["el pulmón", "el tanque", "el tanque pulmón"]},
        {"tag": "FT-401", "tipo": "caudalimetro", "descripcion": "Caudalímetro del colector de inyección",
         "nombres": ["el caudalímetro", "el colector"]},
    ],
    "sensores": [
        *[{"tag": b, "variable": "presion_descarga", "unidad": "kg/cm2", "alarma_alta": 125, "alarma_baja": 95}
          for b in ("B-101", "B-102", "B-103")],
        *[{"tag": f, "variable": "presion_diferencial", "unidad": "kg/cm2", "alarma_alta": 1.5, "alarma_baja": 0.15}
          for f in ("F-201A", "F-201B")],
        {"tag": "FT-401", "variable": "caudal", "unidad": "m3/d", "alarma_baja": 2200},
    ],
}

CAT = CatalogoEquipos.desde_planta(PLANTA)
TS = datetime(2026, 11, 10, 9, 40, tzinfo=timezone(timedelta(hours=-3)))


def nota(nota_id: str, texto: str, fotos: list[str] | None = None, ts: datetime = TS) -> dict:
    """Una nota ya transcripta (estado 'procesada'), como la deja ProcesadorNotas."""
    return {"id": nota_id, "ts": ts, "recorrida_id": "REC-00007", "operador": "Héctor Llancafil",
            "audio_url": f"/media/notas/{nota_id}.wav", "fotos": fotos or [], "estado": "procesada",
            "transcripcion": texto}


def respuesta(mensaje_id: str, texto: str, ts: datetime | None = None, rid: str | None = None) -> RespuestaOperador:
    return RespuestaOperador(id=rid or f"RESP-{mensaje_id}", ts=ts or TS + timedelta(minutes=1), mensaje_id=mensaje_id,
                             operador="Héctor Llancafil", texto=texto, audio_url=None)


class ApiFalsa:
    def __init__(self, historial: dict[tuple[str, str], list[float]] | None = None, fotos_rotas: set | None = None,
                 historial_cae: bool = False):
        self.historial = historial or {}
        self.fotos_rotas = fotos_rotas or set()
        self.historial_cae = historial_cae
        self.consultas: list[tuple[str, str, datetime, datetime]] = []
        self.descargas: list[str] = []

    async def planta(self) -> dict:
        return PLANTA

    async def descargar(self, url: str) -> bytes:
        self.descargas.append(url)
        if url in self.fotos_rotas:
            raise ConnectionError("404")
        return f"JPEG {url}".encode()

    async def historian(self, tag, variable, desde=None, hasta=None):
        self.consultas.append((tag, variable, desde, hasta))
        if self.historial_cae:
            raise ConnectionError("historiador caído")
        vals = self.historial.get((tag, variable), [])
        return [{"ts": (hasta - timedelta(minutes=i)).isoformat(), "valor": v} for i, v in enumerate(vals)]


class BusFalso:
    """Valida contra el contrato como el bus real (`serializar`) y es idempotente por clave."""

    def __init__(self):
        self.publicados: list[tuple[str, MensajeTablet]] = []
        self._claves: set[str] = set()
        self.ultimo_ts_planta: datetime | None = None

    async def publicar(self, topico, modelo, clave=None, descartable=False):
        texto = serializar(topico, modelo)
        if clave in self._claves:
            return False
        if clave:
            self._claves.add(clave)
        self.publicados.append((topico, MensajeTablet.model_validate_json(texto)))
        return True

    def tablet(self) -> list[MensajeTablet]:
        return [m for t, m in self.publicados if t == Topicos.TABLET]

    def ultimo(self) -> MensajeTablet:
        return self.tablet()[-1]


class RepoFalso:
    def __init__(self, notas: list[dict] | None = None):
        self.notas = {n["id"]: n for n in notas or []}
        self.partes: dict[str, dict] = {}
        self.mensajes: dict[str, dict] = {}
        self.confirmados: dict[str, dict] = {}
        self.adjuntos: dict[tuple[str, str], dict] = {}
        self.llamadas: list = []

    async def nota(self, nota_id):
        return copy.deepcopy(self.notas.get(nota_id))

    async def notas_sin_parte(self):
        return [n for n, v in self.notas.items() if v["estado"] == "procesada" and n not in self.partes]

    async def guardar_adjunto(self, nota_id, url, tipo, contenido, error=None, guardar_contenido=True):
        self.adjuntos[(nota_id, url)] = {"tipo": tipo, "contenido": contenido, "error": error}

    async def crear_parte(self, nota):
        if nota["id"] in self.partes:
            return False
        self.partes[nota["id"]] = {"nota_id": nota["id"], "ts": nota["ts"], "recorrida_id": nota["recorrida_id"],
                                   "operador": nota["operador"], "estado": "pendiente", "extraccion": None,
                                   "filas": [], "mensaje_pendiente": None, "n_preguntas": 0, "n_borradores": 0,
                                   "n_no_entendidos": 0, "motivo": None, "metricas": {}}
        return True

    async def parte(self, nota_id):
        return copy.deepcopy(self.partes.get(nota_id))

    async def actualizar_parte(self, nota_id, **campos):
        self.partes[nota_id].update(copy.deepcopy(campos))

    async def partes_abiertos(self):
        return [copy.deepcopy(p) for p in self.partes.values() if p["estado"] in ("pendiente", "preguntando",
                                                                                  "borrador")]

    async def guardar_mensaje(self, m):
        self.mensajes.setdefault(m["mensaje_id"], {**copy.deepcopy(m), "resultado": None,
                                                   "publicado_en": datetime.now(timezone.utc)})

    async def mensaje(self, mensaje_id):
        return copy.deepcopy(self.mensajes.get(mensaje_id))

    async def responder_mensaje(self, mensaje_id, resultado, interpretacion, respuesta_id=None, respuesta_ts=None,
                                texto=None):
        m = self.mensajes[mensaje_id]
        if m["resultado"] is not None:
            return False
        m.update(resultado=resultado, interpretacion=interpretacion, respuesta_id=respuesta_id,
                 respuesta_ts=respuesta_ts, respuesta_texto=texto)
        return True

    async def mensajes_esperando(self):
        return [copy.deepcopy(m) for m in self.mensajes.values()
                if m["resultado"] is None and m.get("espera_respuesta", True)
                and self.partes[m["nota_id"]]["mensaje_pendiente"] == m["mensaje_id"]]

    async def confirmar(self, parte, filas: list[Fila], mensaje_id, confirmado_ts, fotos_sin_fila, metricas):
        pid = ids.parte(parte["nota_id"])
        if pid in self.confirmados:
            return False
        claves = [(f.tag, f.variable) for f in filas]
        assert len(claves) == len(set(claves)), "una fila por equipo y variable"
        self.confirmados[pid] = {"nota_id": parte["nota_id"], "ts": parte["ts"], "mensaje_id": mensaje_id,
                                 "confirmado_ts": confirmado_ts, "filas": [f.model_dump() for f in filas],
                                 "fotos_sin_fila": fotos_sin_fila}
        self.partes[parte["nota_id"]].update(estado="confirmado", mensaje_pendiente=None,
                                             filas=[f.model_dump() for f in filas], metricas=metricas)
        return True

    async def registrar_llamada(self, nota_id, llamada):
        self.llamadas.append((nota_id, llamada))
