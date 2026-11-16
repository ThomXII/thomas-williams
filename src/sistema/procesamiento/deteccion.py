"""Detección en planta (módulo B): partes cerrados y sensores → `EventoSistema` en `sistema/eventos`.

- **Partes**: cuando el operador confirma un parte (o queda sin confirmar después de mostrarle el borrador), cada
  equipo del parte se clasifica SinNovedad o Escalado con las reglas de `dominio/deteccion.py`. Un evento por nota y
  equipo, con id determinista (`EV-{nota}-{TAG}`): repetirlo es el mismo evento.
- **Sensores**: cada lectura de `planta/sensores/#` pasa por un detector de anomalía sostenida por sensor. Solo una
  anomalía sostenida publica un Escalado (`EV-S-{TAG}-{variable}-{alta|baja}-{inicio}`); un pico aislado se cuenta y
  se descarta. Los episodios abiertos se guardan en la base: un reinicio no repite el evento.
- Los Escalados llevan contexto: lecturas y observaciones del parte, fotos, motivos, y la tendencia reciente de los
  sensores del equipo (memoria local, sin red). Todo queda en `eventos.contexto` antes de publicar.

Nada de esto usa el LLM ni la nube: corre igual sin enlace.
"""

from __future__ import annotations

import logging
from collections import deque
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta

from planta_contrato import EventoSistema, LecturaSensor, TipoEvento, Topicos

from ..dominio import ids
from ..dominio.deteccion import (
    DEPENDEN_DE_MARCHA,
    MARCHA_DESCARGA_MIN,
    MARCHA_VIBRACION_MIN,
    Clasificacion,
    DetectorSostenido,
    Episodio,
    ReglaSostenida,
    clasificar_parte,
    tendencia,
)
from ..dominio.equipos import CatalogoEquipos
from ..dominio.parte import Fila
from ..dominio.variables import VARIABLES

log = logging.getLogger(__name__)

VENTANA_MEMORIA = timedelta(hours=12)
PASO_MEMORIA = timedelta(minutes=5)          # una muestra cada 5 min de planta alcanza para la tendencia
VENTANA_TENDENCIA = timedelta(hours=6)


def id_evento_sensor(ep: Episodio) -> str:
    return f"EV-S-{ep.tag}-{ep.variable}-{ep.sentido}-{ep.inicio.strftime('%Y%m%dT%H%M')}"


class MemoriaSensores:
    """Las últimas 12 h de planta de cada sensor, submuestreadas: para la tendencia y el estado de las bombas."""

    def __init__(self):
        self._series: dict[tuple[str, str], deque] = {}
        self.ultimo: dict[tuple[str, str], tuple[datetime, float | None]] = {}

    def agregar(self, tag: str, variable: str, ts: datetime, valor: float | None) -> None:
        self.ultimo[(tag, variable)] = (ts, valor)
        if valor is None:
            return
        serie = self._series.setdefault((tag, variable), deque())
        if serie and ts - serie[-1][0] < PASO_MEMORIA:
            return
        serie.append((ts, valor))
        while serie and ts - serie[0][0] > VENTANA_MEMORIA:
            serie.popleft()

    def serie(self, tag: str, variable: str, hasta: datetime, ventana: timedelta = VENTANA_TENDENCIA) -> list:
        return [(t, v) for t, v in self._series.get((tag, variable), ()) if hasta - ventana <= t <= hasta]

    def valor(self, tag: str, variable: str, hasta: datetime | None = None,
              tolerancia: timedelta = timedelta(hours=1)) -> float | None:
        """El último valor conocido (hasta `hasta`, si se da), si no es demasiado viejo."""
        if hasta is None:
            u = self.ultimo.get((tag, variable))
            return u[1] if u else None
        previos = [(t, v) for t, v in self._series.get((tag, variable), ()) if t <= hasta]
        if previos and hasta - previos[-1][0] <= tolerancia:
            return previos[-1][1]
        u = self.ultimo.get((tag, variable))
        return u[1] if u and abs(hasta - u[0]) <= tolerancia else None

    def en_marcha(self, tag: str) -> bool | None:
        pd = self.ultimo.get((tag, "presion_descarga"))
        vib = self.ultimo.get((tag, "vibracion"))
        if pd is None and vib is None:
            return None
        return bool((pd and pd[1] is not None and pd[1] > MARCHA_DESCARGA_MIN)
                    or (vib and vib[1] is not None and vib[1] > MARCHA_VIBRACION_MIN))

    def tendencias(self, tag: str, hasta: datetime) -> dict:
        salida = {}
        for (t, variable) in self._series:
            if t == tag:
                tend = tendencia(self.serie(tag, variable, hasta))
                if tend:
                    salida[variable] = tend
        return salida


class DetectorPlanta:
    def __init__(self, catalogo: CatalogoEquipos | None, bus, db, repo=None, regla: ReglaSostenida | None = None,
                 al_escalar: Callable[[EventoSistema, dict], Awaitable[None]] | None = None):
        self.cat, self.bus, self.db, self.repo = catalogo, bus, db, repo
        self.regla = regla or ReglaSostenida()
        self.memoria = MemoriaSensores()
        self._detectores: dict[tuple[str, str], DetectorSostenido] = {}
        self.al_escalar = al_escalar           # lo que sigue (análisis y órdenes, E2)
        self.contadores = {"lecturas": 0, "picos": 0, "escalados_sensor": 0, "eventos_parte": 0,
                           "ignoradas_bomba_parada": 0}

    # ------------------------------------------------------------------ arranque

    async def reanudar(self) -> None:
        """Episodios de sensores que ya se escalaron antes de un reinicio: no se vuelven a publicar."""
        if self.repo is None:
            return
        for e in await self.repo.ultimos_cierres():
            d = self._detector(e["tag"], e["variable"])
            if d is not None:
                d.ultimo_cierre = Episodio(e["tag"], e["variable"], e["sentido"], e["inicio"], e["ultimo"],
                                           e["muestras"], e["extremo"], True, e["evento_id"], dentro_desde=e["fin"])
        for e in await self.repo.episodios_abiertos():
            d = self._detector(e["tag"], e["variable"])
            if d is not None:
                d.episodio = Episodio(e["tag"], e["variable"], e["sentido"], e["inicio"], e["ultimo"],
                                      e["muestras"], e["extremo"], True, e["evento_id"])

    # ------------------------------------------------------------------ sensores

    def _detector(self, tag: str, variable: str) -> DetectorSostenido | None:
        clave = (tag, variable)
        if clave not in self._detectores:
            if self.cat is None:            # sin /api/planta todavía: sin límites no se decide nada
                return None
            limite = self.cat.limites.get(clave)
            if not limite:
                return None
            self._detectores[clave] = DetectorSostenido(limite, tag, variable, self.regla)
        return self._detectores[clave]

    async def lecturas(self, lecturas: list[LecturaSensor]) -> None:
        for lec in sorted(lecturas, key=lambda x: x.ts):
            await self.lectura(lec)

    async def lectura(self, lec: LecturaSensor) -> None:
        self.contadores["lecturas"] += 1
        valor = lec.valor if lec.calidad.value == "buena" else None
        self.memoria.agregar(lec.tag, lec.variable, lec.ts, valor)
        d = self._detector(lec.tag, lec.variable)
        if d is None:
            return
        if valor is not None and lec.variable in DEPENDEN_DE_MARCHA and self.memoria.en_marcha(lec.tag) is False:
            # Bomba parada (reserva, mantenimiento, disparo, sin luz): su descarga es la succión. No es anomalía
            # del sensor; si la bomba está parada cuando no debería, lo dice el parte.
            self.contadores["ignoradas_bomba_parada"] += 1
            valor = None
        decision = d.lectura(lec.ts, valor)
        if decision.tipo == "pico":
            self.contadores["picos"] += 1
            log.info("Pico aislado descartado: %s %s %s", lec.tag, lec.variable, decision.episodio.sentido)
        elif decision.tipo == "escalar":
            await self._escalar_sensor(decision.episodio, lec)
        elif decision.tipo == "reabrir":
            # Volvió la misma anomalía al rato de normalizarse: es el evento ya publicado, no uno nuevo.
            self.contadores["reabiertos"] = self.contadores.get("reabiertos", 0) + 1
            log.info("Anomalía %s vuelve dentro del rearme: sin evento nuevo", decision.episodio.evento_id)
            if self.repo is not None:
                await self.repo.reabrir_episodio(decision.episodio.evento_id, decision.episodio.ultimo,
                                                 decision.episodio.muestras, decision.episodio.extremo)
        elif decision.tipo == "cerrar" and self.repo is not None:
            await self.repo.cerrar_episodio(decision.episodio.evento_id, lec.ts)
        elif decision.tipo == "fuera" and decision.episodio.escalado and self.repo is not None:
            await self.repo.actualizar_episodio(decision.episodio.evento_id, decision.episodio.ultimo,
                                                decision.episodio.muestras, decision.episodio.extremo)

    async def _escalar_sensor(self, ep: Episodio, lec: LecturaSensor) -> None:
        ep.evento_id = id_evento_sensor(ep)
        lim = self.cat.limites[(ep.tag, ep.variable)]
        umbral = lim.get("alarma_alta", lim.get("disparo")) if ep.sentido == "alta" else lim.get("alarma_baja")
        unidad = lim.get("unidad") or lec.unidad
        tend = tendencia(self.memoria.serie(ep.tag, ep.variable, ep.ultimo))
        disparo = lim.get("disparo")
        sobre_disparo = ep.sentido == "alta" and disparo is not None and ep.extremo >= disparo
        resumen = (f"{ep.tag} {ep.variable} en alarma {ep.sentido} sostenida: {_n(lec.valor)} {unidad} "
                   f"(límite {_n(umbral)}{f', disparo {_n(disparo)}' if sobre_disparo else ''}) desde las "
                   f"{ep.inicio.strftime('%H:%M')}, {ep.muestras} lecturas seguidas")
        if tend:
            resumen += f"; tendencia 6 h {_n(tend['primero'])} → {_n(tend['ultimo'])} ({tend['pendiente_por_hora']:+.2f}/h)"
        evento = EventoSistema(id=ep.evento_id, ts=ep.ultimo, tipo=TipoEvento.escalado, equipo=ep.tag,
                               origen="sensor", resumen=resumen[:500])
        contexto = {"regla": "anomalía sostenida", "variable": ep.variable, "sentido": ep.sentido,
                    "limite": lim, "fuente_limite": "inventario de la planta (/api/planta)",
                    "inicio": ep.inicio.isoformat(), "ultimo": ep.ultimo.isoformat(), "muestras": ep.muestras,
                    "extremo": ep.extremo, "sobre_disparo": sobre_disparo,
                    "tendencias": self.memoria.tendencias(ep.tag, ep.ultimo),
                    "en_marcha": self.memoria.en_marcha(ep.tag)}
        if self.repo is not None:
            await self.repo.abrir_episodio(ep)
        await self._publicar(evento, contexto)
        self.contadores["escalados_sensor"] += 1
        log.warning("ESCALADO por sensor: %s", resumen)

    # ------------------------------------------------------------------ partes

    async def parte_cerrado(self, nota_id: str, ts: datetime, filas: list[Fila], confirmado: bool,
                            fotos_sin_fila: list[str] | None = None) -> list[EventoSistema]:
        """Clasifica cada equipo del parte y publica su evento. Idempotente por nota y equipo."""
        aceite = {tag: v for tag in {f.tag for f in filas}
                  if (v := self.memoria.valor(tag, "temperatura_aceite", ts)) is not None}
        eventos = []
        limites = self.cat.limites if self.cat is not None else {}
        for c in clasificar_parte(filas, limites, aceite):
            evento, contexto = self._evento_parte(nota_id, ts, c, confirmado, fotos_sin_fila or [])
            await self._publicar(evento, contexto)
            eventos.append(evento)
            self.contadores["eventos_parte"] += 1
        log.info("Parte %s: %s", nota_id, ", ".join(f"{e.equipo or 'planta'} {e.tipo.value}" for e in eventos))
        return eventos

    def _evento_parte(self, nota_id: str, ts: datetime, c: Clasificacion, confirmado: bool,
                      fotos_sin_fila: list[str]) -> tuple[EventoSistema, dict]:
        nombre = self.cat.nombre(c.equipo) if c.equipo and self.cat else (c.equipo or "la planta")
        lecturas = "; ".join(_lectura(f) for f in c.filas)
        estado = "" if confirmado else " (parte sin confirmar por el operador)"
        if c.tipo == "Escalado":
            resumen = f"{c.equipo}: {'; '.join(c.motivos)}"
        else:
            resumen = f"{c.equipo or 'Planta'}: sin novedad" + (f" ({lecturas})" if lecturas else "")
        fotos = [u for f in c.filas for u in f.fotos] + (fotos_sin_fila if c.equipo is None else [])
        tend = self.memoria.tendencias(c.equipo, ts) if c.equipo else {}
        if c.tipo == "Escalado" and tend:
            principales = [f"{v} {_n(t['primero'])} → {_n(t['ultimo'])}" for v, t in tend.items()][:3]
            resumen += f". Tendencia 6 h: {', '.join(principales)}"
        resumen += estado
        evento = EventoSistema(id=ids.evento_parte(nota_id, c.equipo), ts=ts,
                               tipo=TipoEvento.escalado if c.tipo == "Escalado" else TipoEvento.sin_novedad,
                               equipo=c.equipo, origen="parte", parte_id=ids.parte(nota_id) if confirmado else None,
                               nota_ids=[nota_id], resumen=resumen[:500])
        contexto = {"equipo": c.equipo, "nombre": nombre, "motivos": c.motivos, "confirmado": confirmado,
                    "filas": [f.model_dump(mode="json") for f in c.filas], "fotos": fotos, "tendencias": tend,
                    "regla": "clasificación del parte (código)"}
        return evento, contexto

    # ------------------------------------------------------------------ salida

    async def _publicar(self, evento: EventoSistema, contexto: dict) -> None:
        """Primero la evidencia en la base, después la publicación (idempotente por id)."""
        if self.db is not None:
            try:
                await self.db.guardar_evento(evento, contexto)
            except Exception:  # noqa: BLE001 - sin base el evento sale igual; la evidencia queda en el log
                log.exception("No se pudo guardar el evento %s", evento.id)
        await self.bus.publicar(Topicos.EVENTOS, evento, clave=ids.clave_publicacion(Topicos.EVENTOS, evento.id))
        if evento.tipo == TipoEvento.escalado and self.al_escalar is not None:
            try:
                await self.al_escalar(evento, contexto)
            except Exception:  # noqa: BLE001
                log.exception("Error en lo que sigue al escalado %s", evento.id)

    # ------------------------------------------------------------------ contexto para la alerta de seguridad

    def contexto_equipo(self, tag: str | None, ts: datetime) -> dict:
        """Tendencia reciente de los sensores de un equipo (memoria local, instantáneo: no frena la alerta)."""
        if not tag:
            return {}
        return {"tendencias": self.memoria.tendencias(tag, ts), "en_marcha": self.memoria.en_marcha(tag)}


def _n(v) -> str:
    if v is None:
        return "?"
    return f"{v:.2f}".rstrip("0").rstrip(".").replace(".", ",")


def _lectura(f: Fila) -> str:
    var = VARIABLES.get(f.variable)
    if f.valor is None:
        return f.observacion or (var.legible if var else f.variable)
    return f"{var.legible if var else f.variable} {_n(f.valor)} {f.unidad or ''}".strip()
