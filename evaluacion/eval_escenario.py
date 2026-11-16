"""Corre un escenario de la planta oficial con el sistema conectado, en un solo proceso y sin Docker, y lo puntúa con
el corrector oficial (`correccion/puntuar.py`):

    python evaluacion/eval_escenario.py --planta-repo ../academia2026-tp --escenario martes-tranquilo
    python evaluacion/eval_escenario.py --planta-repo ../academia2026-tp --escenario fuga-sin-enlace --stt audio

Qué es real y qué no:

- Real: el simulador (`planta_sim.Simulador`: física, fallas, operador virtual, tablet, historiador, verdad de
  campo), los mensajes (validados contra `planta_contrato`), todo el sistema (ProcesadorNotas, detector de seguridad,
  AgenteParte, DetectorPlanta) y la puntuación (funciones de la rúbrica).
- En memoria: MQTT (cada publicación se entrega directo, validada por JSON), PostgreSQL (repositorios en memoria con la
  misma semántica que los de producción) y la API HTTP (llama al simulador).
- STT: con `--stt audio`, las notas que tienen voz grabada en el banco oficial (`datos/voces`) se transcriben con
  faster-whisper local y su latencia es real; el resto usa el texto dictado. Con `--stt texto`, todo usa el texto.
- El reloj corre a la velocidad del escenario (tick de 0,5 s como la planta) pero sin esperar: lo que mide la latencia
  de la alerta es el tiempo real de procesamiento entre que la planta emite la nota y el sistema publica.
"""

from __future__ import annotations

import argparse
import asyncio
import importlib.util
import json
import logging
import sys
import tempfile
import time
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

RAIZ = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(RAIZ / "src"), str(RAIZ / "tests")]

import yaml  # noqa: E402
from parte_dobles import RepoFalso  # noqa: E402
from planta_contrato import LecturaSensor, NotaRecorrida, RespuestaOperador, Topicos  # noqa: E402

from sistema.dominio.equipos import CatalogoEquipos  # noqa: E402
from sistema.integraciones.mqtt import interpretar, serializar  # noqa: E402
from sistema.procesamiento.deteccion import DetectorPlanta  # noqa: E402
from sistema.procesamiento.historial import Historial  # noqa: E402
from sistema.procesamiento.notas import ProcesadorNotas  # noqa: E402
from sistema.procesamiento.parte import AgenteParte, ConfigParte  # noqa: E402
from sistema.procesamiento.stt import Transcripcion  # noqa: E402

TICK_S = 0.5


class BaseMemoria(RepoFalso):
    """Notas y eventos además del repositorio del parte (lo que hacen `Db` y `RepoPartes` en producción)."""

    def __init__(self):
        super().__init__([])
        self.eventos: dict[str, dict] = {}

    async def guardar_nota(self, nota) -> bool:
        if nota.id in self.notas:
            return False
        self.notas[nota.id] = {"id": nota.id, "ts": nota.ts, "recorrida_id": nota.recorrida_id,
                               "operador": nota.operador, "audio_url": nota.audio_url, "fotos": list(nota.fotos),
                               "estado": "recibida", "transcripcion": None, "intentos": 0}
        return True

    async def notas_sin_terminar(self):
        return [{"id": n} for n, v in self.notas.items() if v["estado"] in ("recibida", "transcripta")]

    async def actualizar_nota(self, nota_id, **campos):
        self.notas[nota_id].update(campos)

    async def guardar_evento(self, evento, contexto=None) -> bool:
        if evento.id in self.eventos:
            return False
        self.eventos[evento.id] = {"evento": evento, "contexto": contexto}
        return True


class BusEnProceso:
    def __init__(self, sim):
        self.sim, self.ultimo_ts_planta, self._claves = sim, None, set()
        self.publicados: list[tuple[float, str, dict]] = []

    async def publicar(self, topico, modelo, clave=None, descartable=False):
        texto = serializar(topico, modelo)                # lo mismo que valida el bus real
        if clave and clave in self._claves:
            return False
        if clave:
            self._claves.add(clave)
        payload = json.loads(texto)
        self.publicados.append((time.monotonic(), topico, payload))
        self.sim.recibir_sistema(topico, payload, True, None)
        return True


class ApiEnProceso:
    def __init__(self, sim, definicion, audios: dict[str, bytes]):
        self.sim, self.definicion, self.audios = sim, definicion, audios

    async def planta(self):
        return self.definicion

    async def historian(self, tag, variable, desde=None, hasta=None):
        return self.sim.historial(tag, variable, desde, hasta)

    async def descargar(self, url):
        return self.audios.get(url, b"JPEG foto de la planta")

    async def cerrar(self):
        pass


class SttEscenario:
    """Voz grabada → faster-whisper local; nota sin grabación → el texto dictado (marcado como tal)."""

    def __init__(self, real):
        self.real = real
        self.usos = Counter()

    async def transcribir(self, audio: bytes) -> Transcripcion:
        if audio.startswith(b"TEXTO:"):
            self.usos["texto"] += 1
            return Transcripcion(audio[6:].decode("utf-8"), 0, 0.0, "texto-dictado")
        self.usos["audio"] += 1
        return await self.real.transcribir(audio)


def _cargar(nombre: str, ruta: Path):
    spec = importlib.util.spec_from_file_location(nombre, ruta)
    modulo = importlib.util.module_from_spec(spec)
    sys.modules[nombre] = modulo
    spec.loader.exec_module(modulo)
    return modulo


async def correr(repo_planta: Path, nombre: str, stt_modo: str, horas: float | None) -> None:
    sys.path.insert(0, str(repo_planta / "planta" / "sim"))
    from planta_sim.escenarios import Escenario
    from planta_sim.simulador import Simulador
    puntuar = _cargar("puntuar", repo_planta / "correccion" / "puntuar.py")
    rubrica = yaml.safe_load((repo_planta / "correccion" / "rubrica.yaml").read_text(encoding="utf-8"))

    definicion = yaml.safe_load((repo_planta / "datos" / "planta.yaml").read_text(encoding="utf-8"))
    materiales = yaml.safe_load((repo_planta / "datos" / "materiales.yaml").read_text(encoding="utf-8"))
    escenario = Escenario.cargar(repo_planta / "escenarios" / f"{nombre}.yaml")
    banco = json.loads((repo_planta / "datos" / "voces" / "indice.json").read_text(encoding="utf-8"))
    voces = {v["texto"]: repo_planta / "datos" / "voces" / f"{k}.flac" for k, v in banco.items()}

    salidas: list[tuple[str, dict]] = []
    audios: dict[str, bytes] = {}
    voz_real: set[str] = set()

    def sintetizar(nota, *_):
        url = f"/media/notas/{nota.id}.wav"
        if stt_modo == "audio" and nota.texto in voces:
            audios[url] = voces[nota.texto].read_bytes()
            voz_real.add(nota.id)
        else:
            audios[url] = b"TEXTO:" + nota.texto.encode("utf-8")
        return url

    sim = Simulador(definicion, materiales, Path(tempfile.mkdtemp()), lambda t, p, r: salidas.append((t, p)),
                    lambda arriba: None, sintetizar=sintetizar)
    t0 = time.monotonic()
    sim.iniciar(escenario)
    sim.auto_lento, sim.reloj_eventos, sim.velocidad = False, None, escenario.velocidad
    print(f"Escenario {nombre}: semilla {escenario.semilla}, ×{escenario.velocidad:g}, precalentamiento "
          f"{time.monotonic() - t0:.0f} s")

    real = None
    if stt_modo == "audio":
        from sistema.procesamiento.stt import Transcriptor
        real = Transcriptor("small", hilos=4)
        await asyncio.to_thread(real.cargar)
    stt = SttEscenario(real)
    db = BaseMemoria()
    bus = BusEnProceso(sim)
    api = ApiEnProceso(sim, definicion, audios)
    cat = CatalogoEquipos.desde_planta(definicion)
    detector = DetectorPlanta(cat, bus, db)
    parte = AgenteParte(db, api, bus, cat, Historial(api), None,
                        ConfigParte(espera_real_min_s=0), stt=stt, reloj=lambda: bus.ultimo_ts_planta,
                        al_cerrar=detector.parte_cerrado)
    procesador = ProcesadorNotas(db, api, stt, bus, cat, 30.0, al_procesar=parte.encolar,
                                 contexto_sensores=detector.contexto_equipo)

    fin = sim._fin_escenario if horas is None else sim.inicio + __import__("datetime").timedelta(hours=horas)
    latencias: dict[str, float] = {}
    llegada: dict[str, float] = {}
    while sim.planta.ahora < fin:
        sim.avanzar(TICK_S)
        lote, salidas[:] = list(salidas), []
        for topico, payload in lote:
            rec = interpretar(topico, json.dumps(payload).encode())
            if not rec.valido:
                continue
            if rec.ts_planta and (bus.ultimo_ts_planta is None or rec.ts_planta > bus.ultimo_ts_planta):
                bus.ultimo_ts_planta = rec.ts_planta
            m = rec.modelo
            if isinstance(m, LecturaSensor):
                await detector.lectura(m)
            elif isinstance(m, NotaRecorrida):
                llegada[m.id] = time.monotonic()
                await procesador.recibir(m, llegada[m.id])
                while not procesador.cola.empty():
                    nota_id, t_llegada = procesador.cola.get_nowait()
                    await procesador.procesar(nota_id, t_llegada)
            elif isinstance(m, RespuestaOperador):
                await parte.recibir_respuesta(m)
        await parte.revisar_vencidos()
        while not parte.cola.empty():
            await parte.manejar(*parte.cola.get_nowait())

    for t, topico, p in bus.publicados:
        if topico == Topicos.EVENTOS and p["tipo"] == "AlertaSeguridad":
            for n in p["nota_ids"]:
                latencias.setdefault(n, t - llegada.get(n, t))

    datos = sim.correccion()
    corrida = puntuar.Corrida(nombre, datos)
    print(f"Planta: {sim.inicio:%Y-%m-%d %H:%M} → {sim.planta.ahora:%Y-%m-%d %H:%M} · tiempo real "
          f"{time.monotonic() - t0:.0f} s · STT {dict(stt.usos)}")
    print(f"Notas del operador: {len(corrida.notas)} · inseguras: {sum(bool(n.get('seguridad')) for n in corrida.notas)}"
          f" · con voz grabada transcripta: {len(voz_real)}")
    print("\nCorrector oficial (rúbrica, bloques A, B, E3, F1):")
    for bloque in ("A", "B"):
        for cid, cr in rubrica["bloques"][bloque]["criterios"].items():
            valor, detalle = puntuar.CRITERIOS[cr["funcion"]](corrida, cr.get("parametros", {}))
            print(f"  {cid:4} {cr['nombre']:28} {'sin datos' if valor is None else f'{valor:.3f}'}"
                  f"  {json.dumps(detalle, ensure_ascii=False, default=str)[:400]}")
    for cid, bloque in (("E3", "E"), ("F1", "F")):
        cr = rubrica["bloques"][bloque]["criterios"][cid]
        valor, detalle = puntuar.CRITERIOS[cr["funcion"]](corrida, cr.get("parametros", {}))
        print(f"  {cid:4} {cr['nombre']:28} {'sin datos' if valor is None else f'{valor:.3f}'}"
              f"  {json.dumps(detalle, ensure_ascii=False, default=str)[:300]}")
    for el, cr in rubrica["eliminatorias"].items():
        if el in ("sin_alerta_de_seguridad", "sistema_mudo"):
            casos = puntuar.ELIMINATORIAS[cr["funcion"]]({nombre: corrida}, cr.get("parametros", {}), rubrica)
            print(f"  eliminatoria {el}: {'NO' if not casos else casos}")

    for n in corrida.notas:
        b = corrida.borradores_de(n["nota_id"])
        if b and b[-1].get("confirmo"):
            continue
        print(f"\nSin parte confirmado: {n['nota_id']} ({'seguridad ' + n['seguridad'] if n.get('seguridad') else 'recorrida'})"
              f": {n['texto']}")
        print(f"  esperado: {[(i['tag'], i['variable'], i['valor'], i['observacion']) for i in n['items']]}"
              f" · ambigüedades: {n.get('ambiguedades')}")
        for d in corrida.dialogos:
            if n["nota_id"] in d.get("nota_ids", []):
                print(f"  {d['mensaje_id']}: operador «{d.get('respuesta')}» problemas={d.get('problemas')}")

    eventos = [p for _, t, p in bus.publicados if t == Topicos.EVENTOS]
    print(f"\nEventos publicados: {dict(Counter((e['origen'], e['tipo']) for e in eventos))}")
    for e in eventos:
        if e["tipo"] != "SinNovedad":
            print(f"  {e['id']}: {e['resumen'][:220]}")
    print(f"Detector de sensores: {detector.contadores}")
    if latencias:
        print("Latencia real nota → AlertaSeguridad: " + ", ".join(f"{n} {s:.1f} s" for n, s in latencias.items()))
    avisos = [p for _, t, p in bus.publicados if t == Topicos.TABLET and p["id"].endswith("-SEG")]
    for a in avisos:
        print(f"Aviso en tablet {a['id']}: espera_respuesta={a['espera_respuesta']} · {a['texto']}")
    for nid, e in db.eventos.items():
        if e["evento"].tipo.value == "AlertaSeguridad":
            sensores = (e["contexto"] or {}).get("sensores", {})
            print(f"Evidencia guardada con la alerta {nid}: fotos {e['contexto'].get('fotos')}, tendencias de "
                  f"{sorted((sensores.get('tendencias') or {}).keys())}")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--planta-repo", type=Path, required=True)
    ap.add_argument("--escenario", required=True)
    ap.add_argument("--stt", choices=["texto", "audio"], default="texto")
    ap.add_argument("--horas", type=float, help="cortar antes del fin del escenario")
    a = ap.parse_args()
    logging.basicConfig(level=logging.ERROR)
    asyncio.run(correr(a.planta_repo, a.escenario, a.stt, a.horas))


if __name__ == "__main__":
    main()
