"""Los escenarios oficiales con el sistema completo en un solo proceso, puntuados con la rúbrica oficial ENTERA
(`correccion/puntuar.py` y `rubrica.yaml` del repo de la planta): todos los criterios y las cuatro eliminatorias.

    python evaluacion/escenarios.py --planta-repo ../academia2026-tp                       # los 7 (libre: 48 h)
    python evaluacion/escenarios.py --planta-repo ../academia2026-tp --escenarios ataque fuga-sin-enlace

Lo usa `evaluacion/evaluar.py`. Qué es real y qué no (como `eval_ordenes.py`, con lo que le faltaba para la rúbrica
entera):

- Real: el simulador oficial (física, fallas, operador virtual que contesta la tablet, cuadrillas, cortes de enlace y
  de luz, verdad de campo), todo el sistema (notas, seguridad, guardrail, parte por voz, detección, workflow de
  órdenes, reglas, cierres) y la puntuación (las funciones del corrector, sin copiarlas).
- En memoria: MQTT, PostgreSQL y la API HTTP. **Latido**: cada 15 min de planta, con `enlace_ok` = el enlace de la
  planta y `pendientes_sincronizar` = el outbox. **Central**: con el enlace arriba, el outbox sube en el mismo tick
  (en producción, cada 5 s); con el enlace caído, se acumula. **Corte de luz**: el proceso muere y arranca otro con lo
  que quedó en la base.
- No hay LLM, ni modelo de visión, ni STT (el texto dictado es la transcripción): mide las reglas y el código, que es
  lo que decide. La latencia real con STT y LLM se mide con el corrector oficial sobre Docker
  (`python correccion/corregir.py --repo <este repo>` en el repo de la planta).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
import tempfile
import time
from datetime import datetime, timedelta
from pathlib import Path

RAIZ = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(RAIZ / "src"), str(RAIZ / "tests"), str(RAIZ / "evaluacion")]

import yaml  # noqa: E402
from eval_escenario import BaseMemoria, BusEnProceso, SttEscenario, TICK_S, _cargar  # noqa: E402
from eval_ordenes import ApiOrdenes, _corregir_d1  # noqa: E402
from ordenes_dobles import RepoRagArchivo  # noqa: E402
from planta_contrato import EstadoSistema, LecturaSensor, NotaCierre, NotaRecorrida, RespuestaOperador, Topicos  # noqa: E402

from sistema.dominio.equipos import CatalogoEquipos  # noqa: E402
from sistema.dominio.materiales import CatalogoMateriales  # noqa: E402
from sistema.herramientas import Ejecutor, Fuentes, registro  # noqa: E402
from sistema.integraciones.mqtt import interpretar  # noqa: E402
from sistema.observabilidad import metricas  # noqa: E402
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

TODOS = ["martes-tranquilo", "tormenta-perfecta", "fuga-sin-enlace", "sin-luz", "contratista", "ataque", "libre"]
LATIDO_CADA = timedelta(minutes=15)


class Sistema:
    """Lo que vive en el proceso del agente: se descarta entero en un corte de luz."""

    def __init__(self, persistente: dict, cat_eq, cat_mat, api, bus, stt, rag, enlace_ok):
        db, repo = persistente["db"], persistente["repo"]

        async def materiales():
            return cat_mat

        async def bombas():
            return await api.estado_bombas()

        ejecutor = Ejecutor(Fuentes(planta=api, buscador=rag), registro(), espera_reintento_s=0)
        self.servicio = ServicioOrdenes(repo, bus, materiales, bombas, reloj=lambda: bus.ultimo_ts_planta)
        self.detector = DetectorPlanta(cat_eq, bus, db, en_trabajo=self.servicio.en_trabajo)
        self.flujo = FlujoOrdenes(repo, self.servicio, Analizador(ejecutor, None, repo,
                                                                   otros_equipos=self.detector.ultimos_valores),
                                  Revisor(ejecutor), materiales, enlace_ok=enlace_ok, espera_fotos_s=0)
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


async def correr(repo_planta: Path, nombre: str, horas: float | None = None) -> dict:
    """Corre un escenario y devuelve lo mismo que `/api/correccion` (más `_eval` con tiempos y contadores)."""
    sys.path.insert(0, str(repo_planta / "planta" / "sim"))
    from planta_sim.escenarios import Escenario
    from planta_sim.simulador import Simulador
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
    sim.auto_lento, sim.reloj_eventos, sim.velocidad = False, None, escenario.velocidad
    precalentamiento_s = time.monotonic() - t0

    persistente = {"db": BaseMemoria(), "repo": RepoOrdenesMemoria()}
    bus = BusEnProceso(sim)
    api = ApiOrdenes(sim, definicion, audios, archivo)
    stt = SttEscenario(None)
    cat_eq = CatalogoEquipos.desde_planta(definicion)
    cat_mat = CatalogoMateriales.desde_materiales(materiales)
    rag = Buscador(RepoRagArchivo(datos / "documentos"), None, usar_lexica=False, usar_semantica=False)

    def enlace_ok() -> bool:
        return sim.enlace_arriba

    def nuevo() -> Sistema:
        return Sistema(persistente, cat_eq, cat_mat, api, bus, stt, rag, enlace_ok)

    s = nuevo()
    await s.arrancar()
    reinicios, ultimo_latido = 0, None
    llegadas: dict[str, float] = {}
    fin = sim._fin_escenario if not horas else min(sim._fin_escenario or sim.inicio + timedelta(hours=horas),
                                                   sim.inicio + timedelta(hours=horas))
    repo = persistente["repo"]
    while sim.planta.ahora < fin:
        sim.avanzar(TICK_S)
        lote, salidas[:] = list(salidas), []
        if energia["cambio"]:
            energia["cambio"] = False
            if energia["hay"]:
                reinicios += 1
                s = nuevo()                      # la PC vuelve: otro proceso con lo que quedó en la base
                await s.arrancar()
                ultimo_latido = None
        if not energia["hay"]:
            continue                             # PC apagada: no recibe ni publica nada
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
                llegadas[m.id] = time.monotonic()
                await s.procesador.recibir(m, llegadas[m.id])
            elif isinstance(m, RespuestaOperador):
                await s.parte.recibir_respuesta(m)
            elif isinstance(m, NotaCierre):
                await s.cierres.recibir(m)
        await s.drenar()
        # Central por el enlace: con enlace, lo pendiente sube; sin enlace, espera en el outbox.
        if sim.enlace_arriba:
            pendientes = await repo.outbox_pendientes(1000)
            if pendientes:
                await repo.outbox_procesado([p["id"] for p in pendientes])
        ahora = sim.planta.ahora
        if ultimo_latido is None or ahora - ultimo_latido >= LATIDO_CADA:
            ultimo_latido = ahora
            pend = len(await repo.outbox_pendientes(10000))
            await bus.publicar(Topicos.ESTADO, EstadoSistema(ts=bus.ultimo_ts_planta or ahora, sistema="sistema-pia3",
                                                             enlace_ok=sim.enlace_arriba,
                                                             pendientes_sincronizar=pend), descartable=True)
    datos_corr = sim.correccion()
    datos_corr["_eval"] = {"segundos_reales": round(time.monotonic() - t0, 1),
                           "precalentamiento_s": round(precalentamiento_s, 1), "reinicios_por_corte": reinicios,
                           "horas_planta": round((sim.planta.ahora - sim.inicio).total_seconds() / 3600, 1),
                           "ordenes": [{"id": o.id, "equipo": o.equipo, "tareas": o.tareas, "estado": o.estado,
                                        "motivo": o.motivo} for o in await repo.listar()]}
    return datos_corr


async def evaluar(repo_planta: Path, nombres: list[str], carpeta: Path, horas_libre: float = 48.0,
                  alumno: str = "pia3 (en proceso)") -> dict:
    """Corre los escenarios, guarda cada uno como lo guarda el corrector y puntúa con la rúbrica oficial."""
    puntuar = _cargar("puntuar", repo_planta / "correccion" / "puntuar.py")
    _corregir_d1(puntuar)
    rubrica = yaml.safe_load((repo_planta / "correccion" / "rubrica.yaml").read_text(encoding="utf-8"))
    rubrica["escenarios"] = {e: v for e, v in rubrica["escenarios"].items() if e in nombres}
    carpeta.mkdir(parents=True, exist_ok=True)
    tiempos = {}
    for e in nombres:
        horas = (rubrica["escenarios"].get(e) or {}).get("horas") or (horas_libre if e == "libre" else None)
        d = await correr(repo_planta, e, horas)
        tiempos[e] = d.pop("_eval")
        (carpeta / f"{e}.json").write_text(json.dumps(d, ensure_ascii=False, default=str), encoding="utf-8")
        print(f"  {e}: {tiempos[e]['horas_planta']} h de planta en {tiempos[e]['segundos_reales']} s reales · "
              f"órdenes {[(o['id'], o['equipo'], o['estado']) for o in tiempos[e]['ordenes']]}", flush=True)
    (carpeta / "meta.json").write_text(json.dumps({"alumno": alumno, "repo": str(RAIZ),
                                                   "fecha": datetime.now().isoformat(timespec="seconds")}),
                                       encoding="utf-8")
    r = puntuar.puntuar(carpeta, rubrica)
    (carpeta / "resultado.json").write_text(json.dumps(r, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    (carpeta / "informe.md").write_text(puntuar.informe(r), encoding="utf-8")
    return {"nota": r["nota"], "aprueba": r["aprueba"], "eliminatorias": r["eliminatorias"],
            "peso_medido": r["peso_medido"], "peso_total": r["peso_total"],
            "criterios": {c["id"]: c.get("valor") for b in r["bloques"] for c in b["criterios"]},
            "por_escenario": tiempos, "informe": str(carpeta / "informe.md")}


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--planta-repo", type=Path, required=True)
    ap.add_argument("--escenarios", nargs="+", default=TODOS)
    ap.add_argument("--horas-libre", type=float, default=48.0)
    ap.add_argument("--salida", type=Path, default=RAIZ / "evaluacion" / "resultados" / "escenarios")
    a = ap.parse_args()
    sys.stdout.reconfigure(encoding="utf-8")
    logging.basicConfig(level=logging.ERROR)
    metricas.reiniciar()
    r = asyncio.run(evaluar(a.planta_repo, a.escenarios, a.salida, a.horas_libre))
    print(json.dumps({k: v for k, v in r.items() if k != "por_escenario"}, ensure_ascii=False, indent=2,
                     default=str))


if __name__ == "__main__":
    main()
