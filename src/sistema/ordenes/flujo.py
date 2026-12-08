"""Workflow explícito del escalado a la orden, con checkpoint en PostgreSQL.

```
Escalado / AlertaSeguridad ──► recibido ──► analizado ──► revisado ──► ordenado ──► terminado
     (ruteo)                    (análisis:    (revisor:     (borrador → reglas → Aprobada | PendienteAprobacion,
                                 código + LLM)  citas y       o se suma a la orden abierta del mismo equipo)
                                                repuestos)
```

- Cada flujo es una fila de `flujos` (id = correlation ID `COR-<evento>`). Cada paso termina guardando su resultado y
  el paso siguiente: si la PC se apaga de golpe, al volver se retoma desde el último paso guardado, con el mismo id y
  sin duplicar la orden (la orden se crea una sola vez por flujo y su id queda en el flujo).
- **Reintentos**: un paso que falla se reintenta con espera exponencial con jitter (hasta `max_intentos`); después el flujo
  queda en `error` con el motivo, a la vista en la Central.
- **Deadline**: si el análisis con LLM o la espera de las fotos se pasan del deadline, se sigue con lo que hay (el
  diagnóstico del código; las fotos pendientes van como motivo de revisión humana si importan).
- **Detección de bucles**: un tope de pasos por flujo; un tope de flujos por equipo en pocas horas (se suman a la
  orden abierta sin analizar otra vez); no se vuelve a abrir una orden igual a una que el planificador acaba de
  rechazar; y si la misma tarea ya se ejecutó varias veces en pocos días, la orden nueva va a revisión humana.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
from datetime import datetime, timedelta, timezone

from planta_contrato import EventoSistema

from ..dominio.ordenes import ABIERTAS, RECHAZADA
from ..integraciones.resiliencia import Backoff
from ..observabilidad.contexto import con_correlacion
from ..observabilidad.trazas import span
from ..procesamiento.ruteo import ruta_evento
from .servicio import Propuesta

log = logging.getLogger(__name__)

MAX_PASOS = 12
BACKOFF = Backoff(base_s=2.0, tope_s=60.0)
BUCLE_FLUJOS = 8                     # flujos del mismo equipo en BUCLE_VENTANA: los siguientes no se re-analizan
BUCLE_VENTANA = timedelta(hours=6)
RECHAZO_RECIENTE = timedelta(hours=24)
REPETICION_EJECUTADAS = 2            # misma tarea ejecutada estas veces en REPETICION_VENTANA → revisión humana
REPETICION_VENTANA = timedelta(days=7)
CATEGORIAS_CRITICAS = ("rotura",)    # fotos que pueden mostrar daño estructural (carpeta de la cámara de planta)


def _ts(v) -> datetime:
    return v if isinstance(v, datetime) else datetime.fromisoformat(v)


class FlujoOrdenes:
    def __init__(self, repo, servicio, analizador, revisor, catalogo, enlace_ok: Callable[[], bool] = lambda: True,
                 espera_fotos_s: float = 90.0, deadline_s: float = 600.0, max_intentos: int = 5,
                 usar_llm: bool = True, encolar_fotos=None, memoria=None):
        self.repo, self.servicio, self.analizador, self.revisor = repo, servicio, analizador, revisor
        self.memoria = memoria          # persistencia.memoria.RepoMemoria: una conversación de análisis por flujo
        self._catalogo = catalogo
        self.enlace_ok = enlace_ok
        self.espera_fotos_s = espera_fotos_s
        self.deadline_s = deadline_s
        self.max_intentos = max_intentos
        self.usar_llm = usar_llm
        self.encolar_fotos = encolar_fotos
        self.cola: asyncio.Queue[str] = asyncio.Queue()
        self._en_cola: set[str] = set()
        self.contadores = {"recibidos": 0, "ordenes": 0, "sumados": 0, "sin_orden": 0, "errores": 0, "bucles": 0}

    # ------------------------------------------------------------------ entrada

    async def recibir(self, evento: EventoSistema, contexto: dict) -> str | None:
        ruta = ruta_evento(evento)
        if ruta is None:
            return None
        flujo_id = f"COR-{evento.id}"
        ahora = datetime.now(timezone.utc)
        nuevo = await self.repo.flujo_crear({
            "id": flujo_id, "evento_id": evento.id, "equipo": evento.equipo, "tipo": ruta, "paso": "recibido",
            "ts": evento.ts, "deadline": ahora + timedelta(seconds=self.deadline_s),
            "datos": {"evento": evento.model_dump(mode="json"), "contexto": _jsonable(contexto), "pasos": 0}})
        if not nuevo:
            return flujo_id
        self.contadores["recibidos"] += 1
        if self.memoria is not None:
            try:   # la memoria del análisis (E1): ahí quedan los intentos de cada tool con este correlation ID
                await self.memoria.abrir(flujo_id, canal="agente", tema="anomalia", equipo=evento.equipo,
                                         referencia=evento.id, ts_planta=evento.ts)
            except Exception as e:  # noqa: BLE001
                log.warning("No se pudo abrir la memoria de %s: %s", flujo_id, e)
        fotos = list(dict.fromkeys(contexto.get("fotos") or []))
        if fotos and self.encolar_fotos is not None:
            try:
                await self.encolar_fotos(fotos, (evento.nota_ids or [None])[0], evento.equipo)
            except Exception:  # noqa: BLE001
                log.exception("No se pudieron encolar las fotos de %s", evento.id)
        await self._encolar(flujo_id)
        return flujo_id

    async def _encolar(self, flujo_id: str) -> None:
        if flujo_id not in self._en_cola:
            self._en_cola.add(flujo_id)
            await self.cola.put(flujo_id)

    async def reanudar(self) -> int:
        """Después de un reinicio: los flujos que no terminaron siguen desde su último paso guardado."""
        pendientes = await self.repo.flujos_pendientes()
        for f in pendientes:
            await self._encolar(f["id"])
        if pendientes:
            log.info("Workflow: se retoman %d flujos", len(pendientes))
        return len(pendientes)

    # ------------------------------------------------------------------ trabajador

    async def trabajar(self) -> None:
        while True:
            flujo_id = await self.cola.get()
            self._en_cola.discard(flujo_id)
            await self.procesar(flujo_id)

    async def procesar(self, flujo_id: str) -> None:
        with con_correlacion(flujo_id):
            await self._procesar(flujo_id)

    async def _procesar(self, flujo_id: str) -> None:
        f = await self.repo.flujo(flujo_id)
        if f is None or f["estado"] not in ("en_curso", "esperando"):
            return
        if f.get("proximo_intento") and _ts(f["proximo_intento"]) > datetime.now(timezone.utc):
            asyncio.get_running_loop().call_later(
                max(0.5, (_ts(f["proximo_intento"]) - datetime.now(timezone.utc)).total_seconds()),
                lambda: asyncio.ensure_future(self._encolar(flujo_id)))
            return
        datos = f["datos"]
        datos["pasos"] = datos.get("pasos", 0) + 1
        if datos["pasos"] > MAX_PASOS:
            self.contadores["bucles"] += 1
            await self.repo.flujo_guardar(flujo_id, estado="error", datos=datos,
                                          error=f"bucle: más de {MAX_PASOS} pasos sin terminar")
            log.error("Flujo %s cortado por bucle", flujo_id)
            return
        try:
            with span(f"flujo.{f['paso']}", **{"pia3.equipo": f.get("equipo"), "pia3.evento_id": f.get("evento_id"),
                                               "pia3.intento": (f.get("intentos") or 0) + 1}):
                siguiente = await self._paso(f)
        except Exception as e:  # noqa: BLE001 — un paso que falla se reintenta con espera
            intentos = (f.get("intentos") or 0) + 1
            self.contadores["errores"] += 1
            log.exception("Flujo %s falló en %s (intento %d)", flujo_id, f["paso"], intentos)
            if intentos >= self.max_intentos:
                await self.repo.flujo_guardar(flujo_id, estado="error", intentos=intentos, datos=datos,
                                              error=f"{f['paso']}: {type(e).__name__}: {e}"[:500])
                return
            espera = max(0.5, BACKOFF.espera(intentos))      # full jitter: los flujos no se reintentan en manada
            await self.repo.flujo_guardar(flujo_id, intentos=intentos, datos=datos,
                                          proximo_intento=datetime.now(timezone.utc) + timedelta(seconds=espera),
                                          error=f"{type(e).__name__}: {e}"[:500])
            asyncio.get_running_loop().call_later(espera, lambda: asyncio.ensure_future(self._encolar(flujo_id)))
            return
        if siguiente:
            await self._encolar(flujo_id)

    def _vencido(self, f: dict) -> bool:
        return bool(f.get("deadline")) and _ts(f["deadline"]) < datetime.now(timezone.utc)

    async def _paso(self, f: dict) -> bool:
        """Ejecuta el paso actual, guarda el checkpoint y devuelve si hay que seguir."""
        paso, datos, fid = f["paso"], f["datos"], f["id"]

        if paso == "recibido":
            # Bucle: demasiados flujos del mismo equipo en poco tiempo → se suman a la orden abierta sin re-analizar.
            recientes = await self.repo.flujos_de(f["equipo"], _ts(f["ts"]) - BUCLE_VENTANA)
            abiertas = await self.repo.listar(ABIERTAS, f["equipo"])
            if len(recientes) > BUCLE_FLUJOS and abiertas:
                self.contadores["bucles"] += 1
                o = await self.servicio.sumar_evidencia(abiertas[0].id, f["evento_id"])
                await self.repo.flujo_guardar(fid, paso="terminado", estado="terminado", orden_id=o.id, datos=datos,
                                              error=f"{len(recientes)} escalados de {f['equipo']} en "
                                                    f"{BUCLE_VENTANA}: se suma a {o.id} sin re-analizar")
                return False
            # Solo vale la pena el LLM si va a salir una orden nueva (no hay una abierta del equipo).
            usar_llm = self.usar_llm and not abiertas and not self._vencido(f)
            analisis = await self.analizador.analizar(f, usar_llm=usar_llm)
            datos["analisis"] = analisis
            datos["diagnostico"] = analisis["diagnostico"]
            await self.repo.flujo_guardar(fid, paso="analizado", datos=datos, intentos=0, proximo_intento=None)
            return True

        if paso == "analizado":
            dx = datos["diagnostico"]
            if not dx["requiere_orden"]:
                self.contadores["sin_orden"] += 1
                await self.repo.flujo_guardar(fid, paso="terminado", estado="terminado", datos=datos)
                await self._cerrar_memoria(fid, f"sin orden: {dx.get('motivo_sin_orden')}")
                log.info("Flujo %s sin orden: %s", fid, dx.get("motivo_sin_orden"))
                return False
            # Fotos: con enlace se espera un rato su análisis; sin enlace (o vencido) se sigue.
            pendientes = await self._fotos_pendientes(datos)
            espera_hasta = datos.setdefault("fotos_espera_hasta", time.time() + self.espera_fotos_s)
            if pendientes and self.enlace_ok() and time.time() < espera_hasta and not self._vencido(f):
                await self.repo.flujo_guardar(fid, estado="esperando", datos=datos,
                                              proximo_intento=datetime.now(timezone.utc) + timedelta(seconds=3))
                asyncio.get_running_loop().call_later(3, lambda: asyncio.ensure_future(self._encolar(fid)))
                return False
            procesadas = {x["url"] for x in datos["analisis"]["sintomas"]["fotos"] if x["estado"] == "procesada"}
            ahora_procesadas = {u for u in datos.get("fotos_urls", []) if u not in pendientes}
            if ahora_procesadas - procesadas and await self._alguna_procesada(ahora_procesadas - procesadas):
                # Llegó el análisis de alguna foto mientras tanto: se re-diagnostica con él (sin volver al LLM).
                analisis = await self.analizador.analizar(f | {"datos": datos}, usar_llm=False)
                analisis["llm"] = datos["analisis"].get("llm")
                datos["analisis"], datos["diagnostico"] = analisis, analisis["diagnostico"]
            cat = await self._catalogo()
            revision = await self.revisor.revisar(datos["analisis"], cat, _ts(f["ts"]), fid)
            datos["revision"] = revision
            datos["fotos_sin_analizar"] = pendientes
            urls = datos.get("fotos_urls", [])
            procesadas = {x["url"] for x in await self.repo.fotos(urls) if x["estado"] == "procesada"}
            datos["fotos_no_analizadas"] = [u for u in urls if u not in procesadas]
            await self.repo.flujo_guardar(fid, paso="revisado", estado="en_curso", datos=datos, proximo_intento=None)
            return True

        if paso == "revisado":
            orden_ids = list(datos.get("ordenes", []))
            hechas = {x["equipo"] for x in datos.get("acciones_hechas", [])}
            for accion in datos["diagnostico"]["acciones"]:
                if accion["equipo"] in hechas:
                    continue
                orden_id, como = await self._ordenar(f, accion, datos)
                datos.setdefault("acciones_hechas", []).append({"equipo": accion["equipo"], "orden_id": orden_id,
                                                                "como": como})
                if orden_id:
                    orden_ids.append(orden_id)
                datos["ordenes"] = orden_ids
                # Checkpoint por acción: si se corta acá, no se vuelve a crear la orden de esta acción.
                await self.repo.flujo_guardar(fid, datos=datos, orden_id=orden_ids[0] if orden_ids else None)
            await self.repo.flujo_guardar(fid, paso="terminado", estado="terminado", datos=datos,
                                          orden_id=orden_ids[0] if orden_ids else None)
            causas = datos["diagnostico"]["causas"]
            hechas_txt = ", ".join("{} ({})".format(x["orden_id"], x["como"]) for x in datos.get("acciones_hechas", []))
            await self._cerrar_memoria(fid, f"{causas[0]['codigo']} {causas[0]['nombre']} → {hechas_txt}"
                                       if causas else None)
            return False
        return False

    async def _cerrar_memoria(self, fid: str, resumen: str | None) -> None:
        if self.memoria is None:
            return
        try:
            await self.memoria.cerrar(fid, resumen=resumen, evidencia=True)
        except Exception as e:  # noqa: BLE001
            log.warning("No se pudo cerrar la memoria de %s: %s", fid, e)

    async def _fotos_pendientes(self, datos: dict) -> list[str]:
        urls = list(dict.fromkeys((datos.get("contexto") or {}).get("fotos") or []))
        datos["fotos_urls"] = urls
        if not urls:
            return []
        fotos = await self.repo.fotos(urls)
        return [x["url"] for x in fotos if x["estado"] == "pendiente"]

    async def _alguna_procesada(self, urls: set[str]) -> bool:
        return any(x["estado"] == "procesada" for x in await self.repo.fotos(sorted(urls)))

    async def _ordenar(self, f: dict, accion: dict, datos: dict) -> tuple[str | None, str]:
        equipo, tareas = accion["equipo"], list(accion["tareas"])
        ts = _ts(f["ts"])
        correlacion = f["id"] if not datos.get("acciones_hechas") else f"{f['id']}-{equipo}"
        # Si el proceso murió después de crear la orden y antes del checkpoint: es la misma orden, no otra.
        existente = await self.repo.por_correlacion(correlacion)
        if existente is not None:
            o = await self.servicio.retomar(existente.id)
            return o.id, "retomada"
        abiertas = await self.repo.listar(ABIERTAS, equipo)
        principal = (datos["diagnostico"]["causas"] or [{}])[0].get("codigo")
        resumen = {"evento": f["evento_id"], "causa": principal, "acciones": tareas,
                   "justificacion": accion["justificacion"]}
        for o in abiertas:
            causa_o = ((o.analisis.get("diagnostico") or {}).get("causas") or [{}])[0].get("codigo")
            if set(o.tareas) & set(tareas) or accion["inspeccion"] or causa_o == principal:
                await self.servicio.sumar_evidencia(o.id, f["evento_id"], resumen)
                self.contadores["sumados"] += 1
                log.info("Flujo %s: se suma a %s (%s %s)", f["id"], o.id, equipo, o.tareas)
                return o.id, "sumada"
        todas = await self.repo.listar(None, equipo)
        rechazada = next((o for o in reversed(todas) if o.estado == RECHAZADA and set(o.tareas) == set(tareas)
                          and ts - o.ts <= RECHAZO_RECIENTE), None)
        if rechazada is not None:
            log.info("Flujo %s: %s %s ya rechazada por el planificador (%s): no se reabre", f["id"], equipo, tareas,
                     rechazada.id)
            return None, f"rechazada recientemente ({rechazada.id})"
        revision = list(datos["diagnostico"].get("revision_humana") or [])
        repetidas = [o for o in todas if set(o.tareas) == set(tareas) and o.estado not in (*ABIERTAS, RECHAZADA)
                     and ts - o.ts <= REPETICION_VENTANA]
        if len(repetidas) >= REPETICION_EJECUTADAS:
            revision.append(f"la misma tarea ya se ejecutó {len(repetidas)} veces en 7 días "
                            f"({', '.join(o.id for o in repetidas)}): la causa de fondo puede ser otra")
        # Fotos que no se pudieron analizar (sin enlace, sin modelo o con error): si son de una condición insegura o
        # de una rotura, no se puede descartar daño estructural y la orden va a una persona.
        sin_analizar = datos.get("fotos_no_analizadas") or []
        criticas = [u for u in sin_analizar if any(c in u for c in CATEGORIAS_CRITICAS)]
        if criticas or (sin_analizar and f["tipo"] == "seguridad"):
            revision.append(f"{len(criticas or sin_analizar)} foto(s) de la condición sin analizar: no se puede "
                            "descartar daño estructural")
        analisis = {"diagnostico": datos["diagnostico"], "revision": datos.get("revision"),
                    "llm": datos["analisis"].get("llm"), "sintomas": datos["analisis"].get("sintomas"),
                    "faltantes": datos["analisis"].get("faltantes"), "accion": accion, "flujo": f["id"]}
        evento_ids = [f["evento_id"]]
        o = await self.servicio.proponer(Propuesta(equipo=equipo, tareas=tareas, evento_ids=evento_ids,
                                                   correlacion_id=correlacion, ts=ts, analisis=analisis,
                                                   revision_humana=revision))
        self.contadores["ordenes"] += 1
        return o.id, "creada"


def _jsonable(x):
    import json
    return json.loads(json.dumps(x, default=str))
