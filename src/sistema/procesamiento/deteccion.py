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
from ..dominio import tendencia_filtros
from ..dominio.equipos import CatalogoEquipos
from ..dominio.parte import Fila
from ..dominio.variables import VARIABLES
from ..observabilidad import metricas
from ..observabilidad.auditoria import auditar
from ..observabilidad.contexto import con_correlacion, correlacion_de_nota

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
                 al_escalar: Callable[[EventoSistema, dict], Awaitable[None]] | None = None,
                 en_trabajo: Callable[[str], bool] | None = None):
        self.cat, self.bus, self.db, self.repo = catalogo, bus, db, repo
        self.regla = regla or ReglaSostenida()
        self.memoria = MemoriaSensores()
        self._detectores: dict[tuple[str, str], DetectorSostenido] = {}
        self.al_escalar = al_escalar           # lo que sigue: el workflow de análisis y órdenes (E2)
        # Equipos con una orden aprobada en curso: la cuadrilla los para, los pone en bypass o los desarma; lo que
        # marquen sus sensores mientras tanto no es una falla nueva.
        self.en_trabajo = en_trabajo
        self._tendencias: dict[str, dict] = {}            # filtro -> episodio de colmatación acelerada abierto
        self._ultima_tendencia: dict[str, datetime] = {}
        self.contadores = {"lecturas": 0, "picos": 0, "escalados_sensor": 0, "eventos_parte": 0,
                           "ignoradas_bomba_parada": 0, "ignoradas_en_trabajo": 0, "escalados_tendencia": 0}

    # ------------------------------------------------------------------ arranque

    async def reanudar(self) -> None:
        """Episodios de sensores que ya se escalaron antes de un reinicio: no se vuelven a publicar."""
        if self.repo is None:
            return
        for e in await self.repo.ultimos_cierres():
            if e["sentido"] == "tendencia":
                continue
            d = self._detector(e["tag"], e["variable"])
            if d is not None:
                d.ultimo_cierre = Episodio(e["tag"], e["variable"], e["sentido"], e["inicio"], e["ultimo"],
                                           e["muestras"], e["extremo"], True, e["evento_id"], dentro_desde=e["fin"])
        for e in await self.repo.episodios_abiertos():
            if e["sentido"] == "tendencia":
                self._tendencias[e["tag"]] = {"evento_id": e["evento_id"], "inicio": e["inicio"],
                                              "pico": e["extremo"]}
                continue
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
        if lec.variable == "presion_diferencial" and valor is not None:
            await self._tendencia_filtro(lec.tag, lec.ts)
        d = self._detector(lec.tag, lec.variable)
        if d is None:
            return
        if valor is not None and self.en_trabajo is not None and self.en_trabajo(lec.tag):
            self.contadores["ignoradas_en_trabajo"] += 1
            valor = None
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

    # ------------------------------------------------------------------ tendencia de los filtros

    async def _tendencia_filtro(self, tag: str, ts: datetime) -> None:
        """Colmatación acelerada (`dominio/tendencia_filtros.py`): una vez cada 5 min de planta por filtro."""
        if tag not in tendencia_filtros.VIDA_TIPICA_DIAS:
            return
        ultima = self._ultima_tendencia.get(tag)
        if ultima is not None and ts - ultima < PASO_MEMORIA:
            return
        self._ultima_tendencia[tag] = ts
        abierto = self._tendencias.get(tag)
        corregido = tendencia_filtros.dp_corregido(self.memoria.valor(tag, "presion_diferencial"),
                                                   self.memoria.valor("FT-401", "caudal"))
        if abierto is not None:
            # Se cierra cuando cambiaron los cartuchos (la ΔP corregida bajó mucho) o a los dos días.
            if corregido is not None:
                abierto["pico"] = max(abierto["pico"], corregido)
            bajo = corregido is not None and corregido < abierto["pico"] - 0.3
            if bajo or ts - abierto["inicio"] > timedelta(hours=48):
                del self._tendencias[tag]
                if self.repo is not None:
                    await self.repo.cerrar_episodio(abierto["evento_id"], ts)
            return
        if self.en_trabajo is not None and self.en_trabajo(tag):
            return
        t = tendencia_filtros.evaluar(tag, self.memoria.serie(tag, "presion_diferencial", ts),
                                      self.memoria.serie("FT-401", "caudal", ts), ts)
        if t is None or not t.escalar:
            return
        evento_id = f"EV-S-{tag}-presion_diferencial-tendencia-{t.desde.strftime('%Y%m%dT%H%M')}"
        self._tendencias[tag] = {"evento_id": evento_id, "inicio": ts, "pico": t.dp_corregido}
        resumen = (f"{tag}: colmatación acelerada de los cartuchos. ΔP corregida por caudal {_n(t.dp_corregido)} "
                   f"kg/cm² subiendo {t.pendiente_por_hora:.3f}/h ({t.pendiente_por_hora / t.normal_por_hora:.0f} "
                   f"veces la vida típica); llega a 1,5 en {t.horas_a_cambio:.0f} h, antes de lo que tarda el "
                   "repuesto del central (FC48-3 §7.3)")
        evento = EventoSistema(id=evento_id, ts=ts, tipo=TipoEvento.escalado, equipo=tag, origen="sensor",
                               resumen=resumen[:500])
        lim = (self.cat.limites.get((tag, "presion_diferencial")) if self.cat else None) or {}
        contexto = {"regla": "tendencia", "variable": "presion_diferencial", "sentido": "tendencia",
                    "tendencia_corregida": t.a_dict(), "limite": lim,
                    "fuente_limite": "inventario de la planta (/api/planta) y FC48-3 §3.2 y §7.3",
                    "inicio": t.desde.isoformat(), "ultimo": ts.isoformat(),
                    "tendencias": self.memoria.tendencias(tag, ts)}
        if self.repo is not None:
            await self.repo.abrir_episodio(Episodio(tag, "presion_diferencial", "tendencia", t.desde, ts, t.muestras,
                                                    t.dp_corregido, True, evento_id))
        await self._publicar(evento, contexto)
        self.contadores["escalados_tendencia"] += 1
        log.warning("ESCALADO por tendencia: %s", resumen)

    def ultimos_valores(self) -> dict[str, dict]:
        """Último valor de cada sensor por equipo (para mirar otros equipos en el diagnóstico: filtros, tanque)."""
        salida: dict[str, dict] = {}
        for (tag, variable), (_, valor) in self.memoria.ultimo.items():
            if valor is not None:
                salida.setdefault(tag, {})[variable] = valor
        return salida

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
        nota = (evento.nota_ids or [None])[0]
        with con_correlacion(correlacion_de_nota(nota) if nota else f"COR-{evento.id}"):
            tipo = evento.tipo.value if hasattr(evento.tipo, "value") else str(evento.tipo)
            metricas.contador("eventos_publicados", tipo=tipo)
            auditar("deteccion.clasificar", actor="reglas:deteccion", objeto=evento.equipo, resultado=tipo,
                    detalle={"evento_id": evento.id, "origen": evento.origen, "resumen": evento.resumen,
                             "motivos": (contexto or {}).get("motivos"), "regla": (contexto or {}).get("regla")})
            await self._publicar_evento(evento, contexto)

    async def _publicar_evento(self, evento: EventoSistema, contexto: dict) -> None:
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
