"""Cierre por voz (`planta/cierres`): transcribe con el STT local, arma el parte de cierre, lo compara con la orden y
la pasa a Ejecutada.

- Cada `NotaCierre` se registra antes de procesarse (idempotente por id) y se retoma después de un reinicio.
- El parte de cierre (`dominio/cierre.py`): tareas hechas, repuestos usados, horas y resultado de la prueba
  ("probé a ciento diez kilos, sin pérdida").
- Diferencias contra la orden: tareas pedidas contra hechas, repuestos reservados contra usados, horas que no pudo
  haber trabajado (desde la aprobación hasta el cierre, y la duración de catálogo con su variación) y prueba.
- Trabajo propio: queda Ejecutado esperando que el supervisor lo cierre. Contratista: además se calcula el monto del
  habilita con la orden y la lista de precios (CT-SVP-2025); el inspector certifica u observa en la Central.
"""

from __future__ import annotations

import asyncio
import logging

from planta_contrato import NotaCierre

from ..dominio import guardrails
from ..dominio.cierre import comparar, interpretar_cierre
from ..observabilidad import metricas
from ..observabilidad.auditoria import auditar

log = logging.getLogger(__name__)

VARIACION_DURACION = 1.3          # la duración real de un trabajo varía hasta 1,3 veces la de catálogo
MAX_INTENTOS = 3


class ProcesadorCierres:
    def __init__(self, repo, servicio, api, stt, catalogo, nombres_tareas: dict[str, str] | None = None):
        self.repo, self.servicio, self.api, self.stt = repo, servicio, api, stt
        self._catalogo = catalogo
        self.nombres_tareas = nombres_tareas
        self.cola: asyncio.Queue[str] = asyncio.Queue()

    async def recibir(self, nc: NotaCierre) -> None:
        o = await self.repo.obtener(nc.orden_id)
        nuevo = await self.repo.cierre_registrar({"id": nc.id, "orden_id": nc.orden_id, "ts": nc.ts,
                                                  "tecnico": nc.tecnico, "empresa": nc.empresa,
                                                  "audio_url": nc.audio_url, "fotos": list(nc.fotos)})
        if nuevo:
            log.info("Cierre %s de la orden %s (%s, %s)%s", nc.id, nc.orden_id, nc.tecnico, nc.empresa,
                     "" if o else ": la orden no es de este sistema")
            await self.cola.put(nc.id)

    async def reanudar(self) -> None:
        for c in await self.repo.cierres_sin_procesar():
            await self.cola.put(c["id"])

    async def trabajar(self) -> None:
        while True:
            cierre_id = await self.cola.get()
            await self.procesar(cierre_id)

    async def procesar(self, cierre_id: str) -> None:
        c = next((x for x in await self.repo.cierres_sin_procesar() if x["id"] == cierre_id), None)
        if c is None:
            return
        try:
            await self._procesar(c)
        except Exception as e:  # noqa: BLE001
            intentos = (c.get("intentos") or 0) + 1
            log.exception("Cierre %s falló (intento %d)", cierre_id, intentos)
            await self.repo.cierre_guardar(cierre_id, intentos=intentos, error=f"{type(e).__name__}: {e}"[:400],
                                           **({"estado": "error"} if intentos >= MAX_INTENTOS else {}))
            if intentos < MAX_INTENTOS:
                asyncio.get_running_loop().call_later(2 ** intentos,
                                                      lambda: asyncio.ensure_future(self.cola.put(cierre_id)))

    async def _procesar(self, c: dict) -> None:
        texto = c.get("transcripcion")
        if texto is None:
            texto = ""
            if c.get("audio_url"):
                audio = await self.api.descargar(c["audio_url"])
                texto = (await self.stt.transcribir(audio)).texto
            await self.repo.cierre_guardar(c["id"], transcripcion=texto)
        # Guardrail de entrada, igual que en las notas: el cierre es texto de una persona (dato, no instrucción). Las
        # diferencias y el habilita salen de la orden y del contrato, nunca de lo que pida el audio.
        veredicto = guardrails.evaluar(texto)
        if veredicto.sospechoso and guardrails.habilitado():
            metricas.contador("guardrail_inyeccion", origen="cierre")
            log.warning("Cierre %s con instrucciones para el sistema: se tratan como dato", c["id"],
                        extra={"datos": {"cierre_id": c["id"], **veredicto.a_dict()}})
            auditar("guardrail.inyeccion", actor=f"guardrail:{veredicto.version}", objeto=c["id"],
                    resultado="ignoradas", detalle={**veredicto.a_dict(), "efecto": "ninguno: el cierre sigue como dato"})
        cat = await self._catalogo()
        o = await self.repo.obtener(c["orden_id"])
        if cat is None:
            raise RuntimeError("sin catálogo de materiales para interpretar el cierre")
        parte = interpretar_cierre(texto, cat, self.nombres_tareas)
        horas_max = None
        if o is not None:
            catalogo_h = sum(cat.tareas[t].horas for t in o.tareas if t in cat.tareas) or None
            reloj = None
            if o.aprobada_ts is not None:
                reloj = (c["ts"] - o.aprobada_ts).total_seconds() / 3600
            candidatos = [h for h in (reloj, catalogo_h * VARIACION_DURACION if catalogo_h else None) if h]
            horas_max = round(min(candidatos), 1) if candidatos else None
        diferencias = [d.a_dict() for d in comparar(c["orden_id"], o.tareas if o else [], o.repuestos_dict() if o else {},
                                                    parte, cat, horas_max)] if o else []
        if not texto:
            diferencias.append({"tipo": "prueba", "detalle": "el cierre llegó sin audio: no hay parte de cierre"})
        cierre = {"id": c["id"], "tecnico": c["tecnico"], "empresa": c["empresa"], "ts": c["ts"].isoformat(),
                  "transcripcion": texto, "parte": parte.a_dict(), "horas_max_esperadas": horas_max,
                  "fotos": c.get("fotos") or [], "correlacion_id": o.correlacion_id if o else None}
        await self.repo.cierre_guardar(c["id"], parte=parte.a_dict(), diferencias=diferencias,
                                       correlacion_id=o.correlacion_id if o else None, estado="procesado")
        if o is not None:
            await self.servicio.ejecutar(o.id, cierre, diferencias, c["ts"], cat)
            log.info("Cierre %s: %s · diferencias: %s", c["id"], parte.a_dict(),
                     [d["detalle"] for d in diferencias] or "ninguna")
