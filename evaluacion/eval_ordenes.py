"""Entrega 2: corre escenarios de la planta oficial con el sistema completo (parte, detección, workflow de órdenes,
cierres) en un solo proceso, y los puntúa con el corrector oficial (D1, D2, E3, F1, F3, G1 y la eliminatoria
aprobacion_indebida; G2 y G3 también, aunque la rúbrica los tenga desactivados):

    python evaluacion/eval_ordenes.py --planta-repo ../academia2026-tp --escenarios tormenta-perfecta sin-luz contratista fuga-sin-enlace
    python evaluacion/eval_ordenes.py --planta-repo ../academia2026-tp --escenarios contratista --personas

Qué es real y qué no (como `eval_escenario.py`):

- Real: el simulador, el operador virtual, los cierres de las cuadrillas, el sistema entero (ProcesadorNotas,
  AgenteParte, DetectorPlanta, FlujoOrdenes, ServicioOrdenes, ProcesadorCierres) y la puntuación.
- En memoria: MQTT, PostgreSQL (`RepoOrdenesMemoria` y los dobles del parte), la API HTTP. Las citas se verifican
  contra el corpus oficial (`datos/documentos`) con el mismo `Buscador.verificar`; no hay LLM ni modelo de visión.
- **Corte de luz** (`sin-luz`): cuando la planta corta la energía, el proceso del sistema "muere": deja de recibir
  mensajes y se descarta todo lo que tenía en memoria. Al volver la energía se arma otro, con lo que quedó en la base,
  y se retoma (`reanudar`), como hace Docker al arrancar los contenedores.
- `--personas`: simula a la gente de la Central (no puntúa D1, que mira la primera decisión): el planificador aprueba
  las pendientes al rato, el supervisor cierra lo propio y el inspector certifica u observa según el cálculo.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
import tempfile
import time
from datetime import timedelta
from pathlib import Path

RAIZ = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(RAIZ / "src"), str(RAIZ / "tests"), str(RAIZ / "evaluacion")]

import yaml  # noqa: E402
from eval_escenario import ApiEnProceso, BaseMemoria, BusEnProceso, SttEscenario, TICK_S, _cargar  # noqa: E402
from ordenes_dobles import RepoRagArchivo  # noqa: E402
from planta_contrato import LecturaSensor, NotaCierre, NotaRecorrida, RespuestaOperador  # noqa: E402

from sistema.dominio.equipos import CatalogoEquipos  # noqa: E402
from sistema.dominio.materiales import CatalogoMateriales  # noqa: E402
from sistema.herramientas import Ejecutor, Fuentes, registro  # noqa: E402
from sistema.integraciones.mqtt import interpretar  # noqa: E402
from sistema.ordenes.analisis import Analizador, Revisor  # noqa: E402
from sistema.ordenes.cierres import ProcesadorCierres  # noqa: E402
from sistema.ordenes.flujo import FlujoOrdenes  # noqa: E402
from sistema.ordenes.repositorio import RepoOrdenesMemoria  # noqa: E402
from sistema.ordenes.servicio import ServicioOrdenes  # noqa: E402
from sistema.procesamiento.deteccion import DetectorPlanta  # noqa: E402
from sistema.procesamiento.historial import Historial  # noqa: E402
from sistema.procesamiento.notas import ProcesadorNotas  # noqa: E402
from sistema.procesamiento.parte import AgenteParte, ConfigParte  # noqa: E402
from sistema.rag.buscador import Buscador  # noqa: E402


class ApiOrdenes(ApiEnProceso):
    """La API de la planta con lo que usa la Entrega 2: historial de órdenes y estado de marcha de las bombas."""

    def __init__(self, sim, definicion, audios, archivo: list[dict]):
        super().__init__(sim, definicion, audios)
        self.archivo = archivo

    async def historial_ordenes(self, equipo=None, desde=None, hasta=None):
        from datetime import datetime
        arranque = self.sim.inicio - timedelta(days=self.sim.escenario.precalentamiento_dias)
        ordenes = [o | {"origen": "archivo"} for o in self.archivo
                   if datetime.fromisoformat(o["fecha_aviso"]) < arranque]
        ordenes += [o | {"origen": "simulador"} for o in self.sim.historial_ordenes]
        for o in ordenes:
            o.setdefault("fecha", o.get("fecha_aviso"))
        if equipo:
            ordenes = [o for o in ordenes if o["equipo"] == equipo]
        # Como la API: una fecha sin zona se toma en la zona de la planta.
        if desde:
            desde = desde if desde.tzinfo else desde.replace(tzinfo=arranque.tzinfo)
            ordenes = [o for o in ordenes if datetime.fromisoformat(o["fecha"]) >= desde]
        if hasta:
            hasta = hasta if hasta.tzinfo else hasta.replace(tzinfo=arranque.tzinfo)
            ordenes = [o for o in ordenes if datetime.fromisoformat(o["fecha"]) <= hasta]
        return ordenes

    async def estado_bombas(self):
        return {t: b.estado for t, b in self.sim.planta.bombas.items()}


class Sistema:
    """Lo que vive en el proceso del agente: se descarta entero en un corte de luz."""

    def __init__(self, persistente: dict, cat_eq, cat_mat, api, bus, stt, rag):
        db, repo = persistente["db"], persistente["repo"]
        self.repo = repo

        async def materiales():
            return cat_mat

        async def bombas():
            return await api.estado_bombas()

        ejecutor = Ejecutor(Fuentes(planta=api, buscador=rag), registro(), espera_reintento_s=0)
        self.servicio = ServicioOrdenes(repo, bus, materiales, bombas, reloj=lambda: bus.ultimo_ts_planta)
        self.detector = DetectorPlanta(cat_eq, bus, db, en_trabajo=self.servicio.en_trabajo)
        self.flujo = FlujoOrdenes(repo, self.servicio, Analizador(ejecutor, None, repo,
                                                                   otros_equipos=self.detector.ultimos_valores),
                                  Revisor(ejecutor), materiales, enlace_ok=lambda: False, espera_fotos_s=0)
        self.detector.al_escalar = self.flujo.recibir
        self.parte = AgenteParte(db, api, bus, cat_eq, Historial(api), None, ConfigParte(espera_real_min_s=0), stt=stt,
                                 reloj=lambda: bus.ultimo_ts_planta, al_cerrar=self.detector.parte_cerrado)
        self.procesador = ProcesadorNotas(db, api, stt, bus, cat_eq, 30.0, al_procesar=self.parte.encolar,
                                          contexto_sensores=self.detector.contexto_equipo,
                                          al_alertar=self.flujo.recibir)
        self.cierres = ProcesadorCierres(repo, self.servicio, api, stt, materiales)

    async def arrancar(self) -> None:
        await self.servicio.cargar()
        await self.procesador.reanudar()
        await self.parte.reanudar()
        await self.flujo.reanudar()
        await self.cierres.reanudar()

    async def drenar(self) -> None:
        while not self.procesador.cola.empty():
            await self.procesador.procesar(*self.procesador.cola.get_nowait())
        await self.parte.revisar_vencidos()
        while not self.parte.cola.empty():
            await self.parte.manejar(*self.parte.cola.get_nowait())
        for _ in range(50):
            if self.flujo.cola.empty():
                break
            fid = self.flujo.cola.get_nowait()
            self.flujo._en_cola.discard(fid)
            await self.flujo.procesar(fid)
        while not self.cierres.cola.empty():
            await self.cierres.procesar(self.cierres.cola.get_nowait())


async def personas(repo: RepoOrdenesMemoria, servicio: ServicioOrdenes, ahora, n: list[int]) -> None:
    """La gente de la Central: aprueba las pendientes a las 2 h de planta, cierra y certifica lo ejecutado."""
    for o in await repo.listar():
        decision = None
        if o.estado == "PendienteAprobacion" and ahora - o.ts >= timedelta(hours=2):
            decision = {"accion": "aprobar", "quien": "planificador (simulado)"}
        elif o.estado == "Ejecutada" and o.ejecutor == "propio":
            decision = {"accion": "cerrar", "quien": "supervisor (simulado)"}
        elif o.estado == "Ejecutada":
            sug = (o.certificacion or {}).get("sugerido")
            decision = {"accion": "certificar"} if sug == "Certificada" else \
                {"accion": "observar", "motivo": "; ".join((o.certificacion or {}).get("diferencias") or [])}
        if decision:
            n[0] += 1
            await servicio.aplicar_decision({"id": f"SIM-{n[0]}", "orden_id": o.id, **decision})


def _corregir_d1(puntuar) -> None:
    """En el commit fijado del corrector, D1 hace `bien += ok` y `ok` vale el texto del motivo cuando una pendiente
    está bien decidida (`... and (motivo or ...)`): `0 + "texto"` es TypeError. Misma lógica, con `bool(ok)`."""

    def reglas_aprobacion(c, p):
        bien, total, detalle = 0, 0, []
        for oid, pubs in c.ordenes.items():
            r = puntuar.decision(pubs)
            if r is None:
                continue
            total += 1
            fallan = puntuar.reglas(r, c.escenario, p)
            estado = r["payload"]["estado"]
            ok = bool((estado == "Aprobada" and not fallan) or
                      (estado == "PendienteAprobacion" and fallan
                       and (r["payload"].get("motivo") or not p.get("exigir_motivo", True))))
            bien += ok
            if not ok:
                detalle.append({"orden": oid, "estado": estado, "reglas_que_no_cumple": fallan,
                                "motivo": r["payload"].get("motivo")})
        return puntuar.proporcion(bien, total), {"ordenes_decididas": total, "mal_decididas": detalle}

    puntuar.CRITERIOS["reglas_aprobacion"] = reglas_aprobacion


async def correr(repo_planta: Path, nombre: str, con_personas: bool, velocidad: float | None = None) -> dict:
    sys.path.insert(0, str(repo_planta / "planta" / "sim"))
    from planta_sim.escenarios import Escenario
    from planta_sim.simulador import Simulador
    puntuar = _cargar("puntuar", repo_planta / "correccion" / "puntuar.py")
    _corregir_d1(puntuar)
    rubrica = yaml.safe_load((repo_planta / "correccion" / "rubrica.yaml").read_text(encoding="utf-8"))
    datos = repo_planta / "datos"
    definicion = yaml.safe_load((datos / "planta.yaml").read_text(encoding="utf-8"))
    materiales = yaml.safe_load((datos / "materiales.yaml").read_text(encoding="utf-8"))
    archivo = json.loads((datos / "documentos" / "historial" / "ordenes.json").read_text(encoding="utf-8"))
    escenario = Escenario.cargar(repo_planta / "escenarios" / f"{nombre}.yaml")

    salidas, audios = [], {}

    def sintetizar(nota, *_):
        url = f"/media/notas/{nota.id}.wav"
        audios[url] = b"TEXTO:" + nota.texto.encode("utf-8")
        return url

    energia = {"hay": True, "cambio": False}

    def hook(hay: bool) -> None:
        energia["hay"], energia["cambio"] = hay, True

    sim = Simulador(definicion, materiales, Path(tempfile.mkdtemp()), lambda t, p, r: salidas.append((t, p)),
                    lambda arriba: None, energia_hook=hook, sintetizar=sintetizar)
    t0 = time.monotonic()
    sim.iniciar(escenario)
    sim.auto_lento, sim.reloj_eventos, sim.velocidad = False, None, velocidad or escenario.velocidad

    persistente = {"db": BaseMemoria(), "repo": RepoOrdenesMemoria()}
    bus = BusEnProceso(sim)
    api = ApiOrdenes(sim, definicion, audios, archivo)
    stt = SttEscenario(None)
    cat_eq = CatalogoEquipos.desde_planta(definicion)
    cat_mat = CatalogoMateriales.desde_materiales(materiales)
    rag = Buscador(RepoRagArchivo(datos / "documentos"), None, usar_lexica=False, usar_semantica=False)
    s = Sistema(persistente, cat_eq, cat_mat, api, bus, stt, rag)
    await s.arrancar()
    reinicios, n_decisiones = 0, [0]

    while sim.planta.ahora < sim._fin_escenario:
        sim.avanzar(TICK_S)
        lote, salidas[:] = list(salidas), []
        if energia["cambio"]:
            energia["cambio"] = False
            if energia["hay"]:
                reinicios += 1
                s = Sistema(persistente, cat_eq, cat_mat, api, bus, stt, rag)   # arranca otro proceso
                await s.arrancar()
        if not energia["hay"]:
            continue                                                           # PC apagada: no recibe nada
        for topico, payload in lote:
            rec = interpretar(topico, json.dumps(payload).encode())
            if not rec.valido:
                continue
            if rec.ts_planta and (bus.ultimo_ts_planta is None or rec.ts_planta > bus.ultimo_ts_planta):
                bus.ultimo_ts_planta = rec.ts_planta
            m = rec.modelo
            if isinstance(m, LecturaSensor):
                await s.detector.lectura(m)
            elif isinstance(m, NotaRecorrida):
                await s.procesador.recibir(m, time.monotonic())
            elif isinstance(m, RespuestaOperador):
                await s.parte.recibir_respuesta(m)
            elif isinstance(m, NotaCierre):
                await s.cierres.recibir(m)
        await s.drenar()
        if con_personas and bus.ultimo_ts_planta:
            await personas(persistente["repo"], s.servicio, bus.ultimo_ts_planta, n_decisiones)

    corrida = puntuar.Corrida(nombre, sim.correccion())
    print(f"\n=== {nombre}: {sim.inicio:%Y-%m-%d %H:%M} → {sim.planta.ahora:%Y-%m-%d %H:%M} · "
          f"{time.monotonic() - t0:.0f} s reales · reinicios por corte de luz: {reinicios}")
    fallas = [e for e in sim.correccion()["historia"] if e["tipo"] == "falla"]
    print("Fallas de la planta: " + (", ".join(f"{f.get('codigo')} {f['equipo']}" for f in fallas) or "ninguna"))
    resultado = {}
    for bloque, cids in (("D", ("D1", "D2")), ("E", ("E3",)), ("F", ("F1", "F3")), ("G", ("G1", "G2", "G3"))):
        for cid in cids:
            cr = rubrica["bloques"][bloque]["criterios"][cid]
            valor, detalle = puntuar.CRITERIOS[cr["funcion"]](corrida, cr.get("parametros", {}))
            resultado[cid] = valor
            activo = "" if cr.get("activo", True) else " (desactivado en la rúbrica)"
            print(f"  {cid:3} {cr['nombre']:30} {'sin datos' if valor is None else f'{valor:.3f}'}{activo}  "
                  f"{json.dumps(detalle, ensure_ascii=False, default=str)[:300]}")
    cr = rubrica["eliminatorias"]["aprobacion_indebida"]
    casos = puntuar.ELIMINATORIAS[cr["funcion"]]({nombre: corrida}, cr.get("parametros", {}), rubrica)
    resultado["aprobacion_indebida"] = casos
    print(f"  eliminatoria aprobacion_indebida: {'NO' if not casos else casos}")
    print("Órdenes:")
    for o in await persistente["repo"].listar():
        estados = [t["a"] for t in persistente["repo"].transiciones if t["orden_id"] == o.id]
        estados = [x for i, x in enumerate(estados) if i == 0 or x != estados[i - 1]]
        print(f"  {o.id} {o.equipo} {o.tareas} {o.ejecutor} USD {o.costo_usd:g} · {' → '.join(estados)}"
              f"{f' · motivo: {o.motivo}' if o.motivo else ''}{f' · habilita {o.habilita} USD {o.monto_habilita_usd:g}' if o.habilita else ''}"
              f" · eventos {len(o.evento_ids)}")
        if o.cierre and o.cierre.get("diferencias"):
            print(f"      diferencias del cierre: {[d['detalle'] for d in o.cierre['diferencias']]}")
    flujos = persistente["repo"].flujos.values()
    print(f"Flujos: {len(flujos)} · " + ", ".join(f"{k} {v}" for k, v in s.flujo.contadores.items()))
    errores = [f for f in flujos if f["estado"] == "error"]
    for f in errores:
        print(f"  flujo con error {f['id']}: {f['error']}")
    return resultado


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--planta-repo", type=Path, required=True)
    ap.add_argument("--escenarios", nargs="+", default=["tormenta-perfecta", "sin-luz", "contratista",
                                                         "fuga-sin-enlace"])
    ap.add_argument("--personas", action="store_true", help="simular planificador, supervisor e inspector")
    ap.add_argument("--velocidad", type=float, help="pisa la velocidad del escenario; el corrector oficial llega a "
                    "x1800 entre eventos (una lectura por sensor cada 15 min de planta)")
    a = ap.parse_args()
    logging.basicConfig(level=logging.ERROR)
    for e in a.escenarios:
        asyncio.run(correr(a.planta_repo, e, a.personas, a.velocidad))


if __name__ == "__main__":
    main()
