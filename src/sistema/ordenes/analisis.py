"""Análisis de un escalado y paso revisor.

**Análisis** (`Analizador.analizar`): junta la evidencia (el evento con el parte confirmado, las fotos ya analizadas,
la tendencia de los sensores, el estado de los otros equipos), lee el historial de órdenes del equipo con la tool
`historial_ordenes` (texto libre de campo) y diagnostica con `dominio.diagnostico` (código: causas en orden, con su
evidencia, lo que falta para confirmarlas y su cita).

Después viene la **parte agente**: si hay un LLM local disponible, recibe el contexto armado por el context builder de
la Entrega 1 (`contexto.anomalias.ConstructorContexto`, con las tools) y las causas candidatas, y devuelve en JSON
validado el orden que propone, una explicación para el planificador y las citas que la respaldan. El LLM no puede
inventar causas ni tareas (solo elige entre las candidatas) y solo desempata causas cercanas en puntaje: lo que
decide la tarea es el puntaje del código. Si el LLM no está, no responde a tiempo o devuelve algo que no valida, el
análisis sigue con el diagnóstico del código.

**Revisor** (`Revisor.revisar`): verifica con la tool `verificar_cita` que cada cita exista y esté vigente a la
fecha del evento (la Rev. C del TX-350 no pasa) y que aplique al equipo; saca las que no. Verifica que cada repuesto
de cada acción esté en la lista de materiales del equipo y que cada tarea exista en el catálogo (o sea NO-ESTANDAR).
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import asdict
from datetime import datetime, timedelta
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from ..dominio.diagnostico import FotoAnalizada, diagnosticar, sintomas_de_evento
from ..dominio.materiales import NO_ESTANDAR, CatalogoMateriales
from ..observabilidad.auditoria import auditar
from ..versionado import prompt

log = logging.getLogger(__name__)

TIPOS = {"B": "bomba", "F": "filtro", "TK": "tanque", "FT": "caudalimetro"}


def tipo_equipo(tag: str) -> str:
    return TIPOS.get(tag.split("-")[0], "otro")


class _M(BaseModel):
    model_config = ConfigDict(extra="forbid")


class SalidaAnalisisLLM(_M):
    orden_causas: list[str] = Field(default_factory=list, max_length=5)
    explicacion: str = Field(default="", max_length=900)
    citas: list[str] = Field(default_factory=list, max_length=8)
    falta_para_confirmar: list[str] = Field(default_factory=list, max_length=5)


SISTEMA_ANALISIS = prompt("analisis").texto          # src/sistema/prompts, versión fijada por el manifiesto


class Analizador:
    def __init__(self, ejecutor=None, llm=None, repo=None, constructor=None, otros_equipos=None,
                 timeout_llm_s: float = 60.0, dias_historial: int = 400):
        self.ejecutor = ejecutor             # herramientas.Ejecutor (solo lectura)
        self.llm = llm                       # llm.cliente.ClienteLLM local
        self.repo = repo
        self.constructor = constructor       # contexto.anomalias.ConstructorContexto
        self.otros_equipos = otros_equipos   # () -> {tag: {variable: valor}}
        self.timeout_llm_s = timeout_llm_s
        self.dias_historial = dias_historial

    async def _historial(self, equipo: str, ts: datetime, flujo_id: str) -> tuple[list[dict], list[str]]:
        if self.ejecutor is None:
            return [], ["historial de órdenes (sin tools)"]
        r = await self.ejecutor.ejecutar("historial_ordenes", {
            "equipo": equipo, "desde": (ts - timedelta(days=self.dias_historial)).date().isoformat(),
            "hasta": ts.date().isoformat(), "limite": 60}, origen="analisis", conversacion_id=flujo_id)
        if not r.ok:
            return [], [f"historial de órdenes ({r.error.tipo})"]
        return r.datos["ordenes"], []

    async def fotos(self, urls: list[str]) -> list[FotoAnalizada]:
        if not urls or self.repo is None:
            return []
        filas = {f["url"]: f for f in await self.repo.fotos(urls)}
        salida = []
        for u in urls:
            f = filas.get(u)
            salida.append(FotoAnalizada(u, f["estado"] if f else "sin_modelo", f.get("categoria") if f else None,
                                        bool(f and f.get("dano_estructural")), f.get("descripcion") if f else None))
        return salida

    async def analizar(self, flujo: dict, usar_llm: bool = True) -> dict:
        datos = flujo["datos"]
        evento, contexto = datos["evento"], datos.get("contexto") or {}
        equipo = flujo["equipo"]
        ts = flujo["ts"] if isinstance(flujo["ts"], datetime) else datetime.fromisoformat(flujo["ts"])
        seguridad = None
        if evento["tipo"] == "AlertaSeguridad":
            codigos = [d.get("codigo") for d in contexto.get("detecciones") or []]
            seguridad = next((c for c in codigos if c), None)
        urls = list(dict.fromkeys(contexto.get("fotos") or []))
        fotos = await self.fotos(urls)
        if self.otros_equipos is not None:
            try:
                contexto = contexto | {"otros_equipos": self.otros_equipos()}
            except Exception as ex:  # noqa: BLE001 — el estado de los otros equipos es contexto opcional
                log.debug("Sin estado de los otros equipos para %s: %s", equipo, ex)
        s = sintomas_de_evento(equipo, tipo_equipo(equipo), flujo["tipo"], contexto, fotos, seguridad)
        previa = await self._evidencia_previa(s, flujo, ts)
        historial, faltantes = await self._historial(equipo, ts, flujo["id"])
        recientes = await self.repo.diagnosticos_recientes(ts - timedelta(days=7)) if self.repo else []
        recientes = [r for r in recientes if r["equipo"] != equipo]
        dx = diagnosticar(s, historial, recientes)
        resultado = {"sintomas": {"alarmas": s.alarmas, "observaciones": s.observaciones,
                                  "fotos": [asdict(f) for f in fotos], "seguridad": s.seguridad, "regla": s.regla},
                     "diagnostico": _dx_dict(dx), "faltantes": faltantes, "historial_leido": len(historial),
                     "evidencia_previa": previa, "llm": None}
        if usar_llm and dx.requiere_orden and self.llm is not None and len(dx.causas) > 1:
            resultado["llm"] = await self._llm(flujo, evento, contexto, s, dx, ts)
            _aplicar_llm(resultado, dx)
        return resultado

    async def _evidencia_previa(self, s, flujo: dict, ts: datetime, horas: float = 24) -> list[str]:
        """La evidencia se acumula por equipo: lo que dijo el operador y lo que estuvo en alarma en los escalados de
        las últimas horas entra en el diagnóstico de este (MBP-4 §6: cruzar el sensor con la recorrida). Así una
        vibración que llega sola por el sensor no hace perder el "ruido de rodamiento" de la recorrida de antes."""
        if self.repo is None:
            return []
        desde = ts - timedelta(hours=horas)
        # Lo de antes de un trabajo ya hecho en el equipo no cuenta: esa falla se reparó.
        hechos = [o.ts for o in await self.repo.listar(("Ejecutada", "Observada", "Cerrada", "Certificada"),
                                                       flujo["equipo"])]
        if hechos:
            desde = max(desde, max(hechos))
        usados = []
        for f in await self.repo.flujos_de(flujo["equipo"], desde):
            if f["id"] == flujo["id"]:
                continue
            sint = ((f.get("datos") or {}).get("analisis") or {}).get("sintomas") or {}
            nuevas = [o for o in sint.get("observaciones") or [] if o not in s.observaciones]
            alarmas = {k: v for k, v in (sint.get("alarmas") or {}).items() if k not in s.alarmas}
            if nuevas or alarmas:
                s.observaciones += nuevas
                s.alarmas.update(alarmas)
                usados.append(f["evento_id"])
        return usados

    async def _llm(self, flujo, evento, contexto, s, dx, ts) -> dict:
        """La parte agente: el LLM local ordena y explica las causas candidatas con el contexto del context builder."""
        from ..contexto.anomalias import Anomalia
        from ..llm.cliente import Presupuesto, json_compacto
        t0 = asyncio.get_running_loop().time()
        try:
            prompt_contexto, permitidas = "", list(dx.citas())
            if self.constructor is not None:
                variable = contexto.get("variable")
                a = Anomalia(evento_id=evento["id"], equipo=flujo["equipo"], ts=ts,
                             origen="parte" if flujo["tipo"] == "seguridad" else flujo["tipo"],
                             variable=variable, direccion=contexto.get("sentido") if contexto.get("sentido") in
                             ("alta", "baja") else None, motivos=list(contexto.get("motivos") or [])[:10],
                             observaciones=s.observaciones[:10])
                ctx = await asyncio.wait_for(self.constructor.construir(a, conversacion_id=flujo["id"]), 30)
                prompt_contexto = ctx.prompt()
                permitidas = list(dict.fromkeys(permitidas + ctx.citas_permitidas))
            candidatas = [{"codigo": c.codigo, "nombre": c.nombre, "puntaje": c.puntaje, "evidencia": c.evidencia[:4],
                           "citas": c.citas} for c in dx.causas[:5]]
            usuario = (f"{prompt_contexto}\n\n## Causas candidatas (lista cerrada)\n{json_compacto(candidatas)}\n\n"
                       f"Citas permitidas: {', '.join(permitidas)}")
            salida = await asyncio.wait_for(self.llm.estructurado(
                SalidaAnalisisLLM, SISTEMA_ANALISIS, usuario[:9000], Presupuesto(2, 6000), "analisis",
                flujo["id"]), self.timeout_llm_s)
        except (asyncio.TimeoutError, Exception) as e:  # noqa: BLE001 — sin LLM sigue el diagnóstico del código
            log.warning("Análisis sin LLM para %s: %s", flujo["id"], e)
            return {"ok": False, "error": f"{type(e).__name__}: {e}"[:300]}
        ms = int((asyncio.get_running_loop().time() - t0) * 1000)
        if salida is None:
            return {"ok": False, "error": "el LLM no respondió o no validó", "ms": ms}
        codigos = {c.codigo for c in dx.causas}
        orden = [c for c in salida.orden_causas if c in codigos]
        citas = [c for c in salida.citas if c in permitidas]
        return {"ok": True, "ms": ms, "orden_causas": orden, "explicacion": salida.explicacion,
                "citas": citas, "descartadas": [c for c in salida.citas if c not in permitidas],
                "falta_para_confirmar": salida.falta_para_confirmar}


def _aplicar_llm(resultado: dict, dx) -> None:
    """El LLM solo desempata causas cercanas: si su primera es candidata y está a menos de 0,5 de la principal."""
    llm = resultado.get("llm") or {}
    if not llm.get("ok") or not llm.get("orden_causas"):
        return
    causas = resultado["diagnostico"]["causas"]
    primera = next((c for c in causas if c["codigo"] == llm["orden_causas"][0]), None)
    if primera and primera is not causas[0] and causas[0]["puntaje"] - primera["puntaje"] < 0.5:
        llm["desempate"] = f"{primera['codigo']} sobre {causas[0]['codigo']}"
        resultado["diagnostico"]["nota_llm"] = (f"el LLM prefiere {primera['codigo']}; las acciones siguen las del "
                                                "código porque la diferencia es de desempate")
    # Registro observable de la decisión: lo que propuso el modelo y lo que quedó (decide el código).
    auditar("analisis.causa", actor="llm+codigo", objeto=resultado["diagnostico"].get("equipo"),
            resultado=causas[0]["codigo"] if causas else None,
            detalle={"propuesta_llm": llm.get("orden_causas"), "efectiva": [c["codigo"] for c in causas],
                     "desempate": llm.get("desempate"), "citas_descartadas": llm.get("descartadas")})


def _dx_dict(dx) -> dict:
    return {"equipo": dx.equipo, "requiere_orden": dx.requiere_orden, "motivo_sin_orden": dx.motivo_sin_orden,
            "evidencia_suficiente": dx.evidencia_suficiente, "revision_humana": dx.revision_humana,
            "causas": [asdict(c) for c in dx.causas], "acciones": [asdict(a) for a in dx.acciones],
            "patrones": [asdict(p) for p in dx.patrones], "citas": dx.citas()}


class Revisor:
    def __init__(self, ejecutor=None):
        self.ejecutor = ejecutor

    async def revisar(self, analisis: dict, cat: CatalogoMateriales | None, ts: datetime, flujo_id: str) -> dict:
        dx = analisis["diagnostico"]
        citas = list(dict.fromkeys(dx.get("citas", []) + ((analisis.get("llm") or {}).get("citas") or [])))
        verificadas: dict[str, dict] = {}
        for cita in citas:
            verificadas[cita] = await self._verificar(cita, dx["equipo"], ts, flujo_id)
        invalidas = [c for c, v in verificadas.items() if v["valida"] is False]
        observaciones: list[str] = []
        for c in dx["causas"]:
            c["citas"] = [x for x in c["citas"] if x not in invalidas]
        for a in dx["acciones"]:
            a["citas"] = [x for x in a["citas"] if x not in invalidas]
            if cat is not None:
                for t in a["tareas"]:
                    if t != NO_ESTANDAR and t not in cat.tareas:
                        observaciones.append(f"tarea {t} fuera del catálogo: se reemplaza por NO-ESTANDAR")
                a["tareas"] = [t if (t == NO_ESTANDAR or cat is None or t in cat.tareas) else NO_ESTANDAR
                               for t in a["tareas"]]
                a["tareas"] = list(dict.fromkeys(a["tareas"]))
                for t in a["tareas"]:
                    for codigo, _ in cat.repuestos_de(t, a["equipo"]):
                        if not cat.en_lista(codigo, a["equipo"]):
                            observaciones.append(f"{codigo} de {t} no está en la lista de materiales de {a['equipo']}")
        if (analisis.get("llm") or {}).get("citas"):
            analisis["llm"]["citas"] = [x for x in analisis["llm"]["citas"] if x not in invalidas]
        dx["citas"] = [c for c in dx["citas"] if c not in invalidas]
        sin_verificar = [c for c, v in verificadas.items() if v["valida"] is None]
        return {"citas": verificadas, "invalidas": invalidas, "sin_verificar": sin_verificar,
                "observaciones": observaciones, "ok": not invalidas and not observaciones}

    async def _verificar(self, cita: str, equipo: str, ts: datetime, flujo_id: str) -> dict:
        if self.ejecutor is None:
            return {"valida": None, "motivos": ["sin tools: no se pudo verificar"]}
        args = {"cita": cita, "fecha_referencia": ts.date().isoformat()}
        if not cita.startswith("historial"):
            args["equipo"] = equipo
        r = await self.ejecutor.ejecutar("verificar_cita", args, origen="revisor", conversacion_id=flujo_id)
        if not r.ok:
            return {"valida": None, "motivos": [f"no se pudo verificar ({r.error.tipo})"]}
        v = r.datos
        return {"valida": bool(v["valida"]), "motivos": v["motivos"], "revision": v.get("revision"),
                "pagina": v.get("pagina")}


Ruta = Literal["sensor", "parte", "seguridad"]
