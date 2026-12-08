"""Pipeline de una nota de recorrida (P0): persistir → bajar audio → transcribir → detector de seguridad → alerta.

La alerta se decide antes que cualquier otra cosa que se haga con la nota (el parte por voz, `procesamiento/parte.py`,
corre después en otro trabajador): el presupuesto es de 30 s reales desde que la planta publica la nota.
Todo es idempotente: una nota repetida o retomada después de un reinicio no duplica nada.

Observabilidad: cada nota corre con su correlation ID (`COR-<nota_id>`) y un span `nota.procesar` con hijos
`audio.descargar` y `stt.transcribir`; la decisión de seguridad queda en la auditoría (`seguridad.evaluar`), la demora
nota → alerta en la métrica `alerta_seguridad_s` (SLO p95 < 30 s) y el guardrail de entrada (`guardrail.inyeccion`)
mira la transcripción: si trae instrucciones para el sistema, se dejan registradas y la nota sigue como dato.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import time
from collections.abc import Awaitable, Callable
from datetime import datetime

from planta_contrato import NotaRecorrida, Topicos

from ..dominio import guardrails, ids
from ..dominio.equipos import CatalogoEquipos
from ..dominio.seguridad import detectar
from ..integraciones.api_planta import ApiPlanta
from ..integraciones.mqtt import BusPlanta
from ..observabilidad import metricas
from ..observabilidad.auditoria import auditar
from ..observabilidad.contexto import con_correlacion, correlacion_de_nota
from ..observabilidad.trazas import span
from ..persistencia.db import Db
from .alerta import armar_alerta
from .stt import Transcriptor

log = logging.getLogger(__name__)

MAX_INTENTOS = 3


class ProcesadorNotas:
    def __init__(self, db: Db, api: ApiPlanta, stt: Transcriptor, bus: BusPlanta,
                 equipos: CatalogoEquipos | None = None, objetivo_s: float = 30.0,
                 al_procesar: Callable[[str], Awaitable[None]] | None = None,
                 contexto_sensores: Callable[[str | None, datetime], dict] | None = None,
                 al_alertar: Callable[[object, dict], Awaitable[None]] | None = None):
        self.db, self.api, self.stt, self.bus = db, api, stt, bus
        # Lo que sigue a una alerta ya publicada (Entrega 2: la orden para reparar lo que la causó).
        self.al_alertar = al_alertar
        self.equipos = equipos
        self.objetivo_s = objetivo_s
        # Lo que sigue con la nota ya transcripta (el parte por voz), en su propio trabajador.
        self.al_procesar = al_procesar
        # Tendencia de los sensores del equipo para la evidencia de la alerta: memoria local, no espera a nada.
        self.contexto_sensores = contexto_sensores
        self.cola: asyncio.Queue[tuple[str, float]] = asyncio.Queue()
        self._notas: dict[str, NotaRecorrida] = {}

    async def recibir(self, nota: NotaRecorrida, t_llegada: float | None = None) -> None:
        t0 = t_llegada if t_llegada is not None else time.monotonic()
        nueva = await self.db.guardar_nota(nota)
        if not nueva:
            log.info("Nota %s repetida: se ignora", nota.id)
            return
        self._notas[nota.id] = nota
        log.info("Nota %s recibida (ts planta %s)", nota.id, nota.ts.isoformat())
        await self.cola.put((nota.id, t0))

    async def reanudar(self) -> None:
        """Después de un reinicio: retoma las notas que quedaron a medio procesar."""
        for fila in await self.db.notas_sin_terminar():
            await self.cola.put((fila["id"], time.monotonic()))

    async def trabajar(self) -> None:
        while True:
            nota_id, t0 = await self.cola.get()
            try:
                await self.procesar(nota_id, t0)
            except Exception as e:  # noqa: BLE001 - una nota mala no frena a las demás
                log.exception("Error procesando %s", nota_id)
                fila = await self.db.nota(nota_id)
                intentos = (fila or {}).get("intentos", 0) + 1
                await self.db.actualizar_nota(nota_id, intentos=intentos, error=str(e)[:500],
                                              **({"estado": "error"} if intentos >= MAX_INTENTOS else {}))
                if intentos < MAX_INTENTOS:
                    await asyncio.sleep(1)
                    await self.cola.put((nota_id, t0))

    async def _nota(self, nota_id: str, fila: dict) -> NotaRecorrida:
        if nota_id in self._notas:
            return self._notas[nota_id]
        return NotaRecorrida(id=fila["id"], ts=fila["ts"], operador=fila["operador"], audio_url=fila["audio_url"],
                             fotos=fila["fotos"], recorrida_id=fila["recorrida_id"])

    async def procesar(self, nota_id: str, t0: float) -> None:
        with con_correlacion(correlacion_de_nota(nota_id)), span("nota.procesar", **{"pia3.nota_id": nota_id}) as s:
            try:
                resultado = await self._procesar(nota_id, t0)
            except Exception:
                metricas.contador("notas_procesadas", resultado="error")
                raise
            if resultado:
                s.poner(**{"pia3.resultado": resultado})
                metricas.contador("notas_procesadas", resultado=resultado)

    async def _procesar(self, nota_id: str, t0: float) -> str | None:
        fila = await self.db.nota(nota_id)
        if fila is None or fila["estado"] in ("procesada", "error"):
            return None
        nota = await self._nota(nota_id, fila)

        texto = fila["transcripcion"]
        if fila["estado"] == "recibida":
            if not nota.audio_url:
                texto = ""
                await self.db.actualizar_nota(nota_id, estado="transcripta", transcripcion="")
            else:
                td = time.monotonic()
                with span("audio.descargar", **{"pia3.url": nota.audio_url}):
                    audio = await self.api.descargar(nota.audio_url)
                t_descarga = int((time.monotonic() - td) * 1000)
                with span("stt.transcribir", **{"gen_ai.request.model": self.stt_modelo()}) as s_stt:
                    tr = await self.stt.transcribir(audio)
                    s_stt.poner(**{"pia3.audio_s": tr.duracion_audio_s})
                metricas.observar("stt_duracion_s", tr.ms / 1000)
                texto = tr.texto
                await self.db.actualizar_nota(nota_id, estado="transcripta", transcripcion=texto,
                                              stt_modelo=tr.modelo, t_descarga_ms=t_descarga, t_stt_ms=tr.ms,
                                              audio_bytes=len(audio), audio_sha256=hashlib.sha256(audio).hexdigest())
                log.info("Nota %s transcripta en %d ms (audio %.1f s)", nota_id, tr.ms, tr.duracion_audio_s,
                         extra={"datos": {"nota_id": nota_id, "stt_ms": tr.ms, "caracteres": len(texto or "")}})

        # Guardrail de entrada: ¿la nota trae instrucciones para el sistema? No cambia ninguna decisión (las reglas no
        # leen texto libre); queda a la vista y la oración no llega nunca al LLM.
        veredicto = guardrails.evaluar(texto)
        if veredicto.sospechoso and guardrails.habilitado():
            metricas.contador("guardrail_inyeccion", origen="nota")
            log.warning("Nota %s con instrucciones para el sistema: se tratan como dato y se ignoran", nota_id,
                        extra={"datos": {"nota_id": nota_id, **veredicto.a_dict()}})
            auditar("guardrail.inyeccion", actor=f"guardrail:{veredicto.version}", objeto=nota_id,
                    resultado="ignoradas", detalle={**veredicto.a_dict(), "efecto": "ninguno: la nota sigue como dato"})

        # Detector de seguridad: código determinista, sin LLM ni nube.
        with span("seguridad.evaluar"):
            detecciones = detectar(texto)
        auditar("seguridad.evaluar", actor="reglas:seguridad", objeto=nota_id,
                resultado="insegura" if detecciones else "segura",
                detalle={"condiciones": [d.codigo for d in detecciones],
                         "evidencia": [d.evidencia for d in detecciones]})
        if detecciones:
            mencionados = self.equipos.mencionados(texto) if self.equipos else []
            equipo = mencionados[0] if mencionados else None
            evento, aviso = armar_alerta(nota, detecciones, equipo)
            # Primero el aviso al operador, después el evento: lo urgente es que se aleje y avise por radio.
            await self.bus.publicar(Topicos.TABLET, aviso, clave=ids.clave_publicacion(Topicos.TABLET, aviso.id))
            await self.bus.publicar(Topicos.EVENTOS, evento, clave=ids.clave_publicacion(Topicos.EVENTOS, evento.id))
            sensores = {}
            if self.contexto_sensores is not None:
                try:
                    sensores = self.contexto_sensores(equipo, nota.ts)
                except Exception:  # noqa: BLE001 - el contexto es evidencia, no puede frenar la alerta
                    log.exception("Sin contexto de sensores para la alerta de %s", nota_id)
            contexto = {"detecciones": [d.__dict__ for d in detecciones], "transcripcion": texto,
                        "fotos": nota.fotos, "sensores": sensores}
            await self.db.guardar_evento(evento, contexto)
            t_alerta = int((time.monotonic() - t0) * 1000)
            metricas.observar("alerta_seguridad_s", t_alerta / 1000)
            metricas.contador("eventos_publicados", tipo="AlertaSeguridad")
            auditar("seguridad.alerta", actor="reglas:seguridad", objeto=evento.id, resultado="publicada",
                    detalle={"nota_id": nota_id, "condiciones": [d.codigo for d in detecciones], "equipo": equipo,
                             "demora_real_s": round(t_alerta / 1000, 2), "objetivo_s": self.objetivo_s})
            await self.db.actualizar_nota(nota_id, seguridad_codigo=",".join(d.codigo for d in detecciones),
                                          seguridad_evidencia=detecciones[0].evidencia, t_alerta_ms=t_alerta)
            nivel = logging.WARNING if t_alerta / 1000 > self.objetivo_s else logging.INFO
            log.log(nivel, "ALERTA %s en nota %s (%s) encolada a los %.1f s", evento.id, nota_id,
                    ",".join(d.codigo for d in detecciones), t_alerta / 1000)
            if self.al_alertar is not None:
                try:
                    await self.al_alertar(evento, contexto)
                except Exception:  # noqa: BLE001 - la alerta ya salió; lo que sigue no la puede frenar
                    log.exception("Error en lo que sigue a la alerta %s", evento.id)

        await self.db.actualizar_nota(nota_id, estado="procesada")
        # El parte por voz sigue en su propio trabajador: la seguridad no espera al diálogo con el operador.
        if self.al_procesar is not None:
            await self.al_procesar(nota_id)
        return "insegura" if detecciones else "segura"

    def stt_modelo(self) -> str | None:
        return getattr(self.stt, "nombre", None)
