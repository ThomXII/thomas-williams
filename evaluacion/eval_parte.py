"""Evalúa el parte por voz contra el operador virtual oficial, sin Docker:

    python evaluacion/eval_parte.py --planta-repo ../academia2026-tp --recorridas 40

Usa el modelo de la planta y el operador del repo oficial (`planta/sim/planta_sim`): genera recorridas con fallas
activas (notas con varios equipos, fotos y las ambigüedades a propósito: "la bomba" a secas, "dieciocho" por "uno
ocho"), corre `AgenteParte` sobre el texto de cada nota (STT perfecto: mide la interpretación y el diálogo, no la
transcripción) y deja que `planta_sim.dialogo.responder` conteste la tablet como en la corrección. Mide lo mismo
que la rúbrica (bloque A):

- A1 cobertura: notas con borrador en la tablet.
- A2 borrador al primer intento: el operador confirmó el primer borrador sin corregir.
- A3 parte final correcto: el último borrador quedó confirmado.
- A4a pregunta cuando hace falta / A4b no pregunta de más.
"""

from __future__ import annotations

import argparse
import asyncio
import random
import sys
import time
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path

RAIZ = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(RAIZ / "src"), str(RAIZ / "tests")]

from parte_dobles import ApiFalsa, BusFalso, RepoFalso  # noqa: E402
from planta_contrato import RespuestaOperador  # noqa: E402

from sistema.dominio.equipos import CatalogoEquipos  # noqa: E402
from sistema.procesamiento.historial import Historial  # noqa: E402
from sistema.procesamiento.parte import AgenteParte  # noqa: E402

FALLAS = [("F01", "B-102", 0.5), ("F05", "B-101", 0.4), ("F03", "B-101", 0.3), ("F04", "B-102", 0.5),
          ("F07", "F-201A", 0.6), ("F02", "B-101", 0.3)]


def es_pregunta(m) -> bool:
    p = m.pantalla
    return m.espera_respuesta and (not (p and p.filas) or bool(p and p.opciones))


async def correr(repo_planta: Path, recorridas: int, semilla: int, verbose: bool,
                 primer_intento: bool = False, imprimir: bool = True) -> dict:
    import yaml
    sys.path.insert(0, str(repo_planta / "planta" / "sim"))
    from planta_sim import dialogo
    from planta_sim.modelo import Planta
    from planta_sim.operador import OperadorVirtual

    definicion = yaml.safe_load((repo_planta / "datos" / "planta.yaml").read_text(encoding="utf-8"))
    rng = random.Random(semilla)
    planta = Planta.desde_definicion(definicion, rng, datetime(2026, 11, 10, 6, 0, tzinfo=timezone(timedelta(hours=-3))))
    operador = OperadorVirtual(random.Random(semilla + 1), random.Random(semilla + 9))
    cat = CatalogoEquipos.desde_planta(definicion)

    notas, verdad = [], {}
    for k in range(recorridas):
        if k < len(FALLAS):
            codigo, equipo, sev = FALLAS[k]
            planta.agregar_falla(codigo, equipo, sev, 0.02)
        for _ in range(180):                         # 3 h de planta entre recorridas
            planta.paso(60)
        for n in operador.recorrida(planta):
            verdad[n.id] = n.esperado()
            notas.append({"id": n.id, "ts": n.ts, "recorrida_id": n.recorrida_id, "operador": n.operador,
                          "audio_url": None, "fotos": n.fotos, "estado": "procesada", "transcripcion": n.texto})

    repo, bus, api = RepoFalso(notas), BusFalso(), ApiFalsa()
    agente = AgenteParte(repo, api, bus, cat, Historial(api))
    respondidos: set[str] = set()
    evaluaciones: dict[str, list[dict]] = {}
    latencias: list[float] = []
    for n in notas:
        t_nota = time.perf_counter()
        await agente.procesar_nota(n["id"])
        latencias.append(time.perf_counter() - t_nota)
        # Diálogo: el operador contesta cada mensaje que espera respuesta, hasta que no quede ninguno.
        while True:
            pendientes = [m for m in bus.tablet() if m.espera_respuesta and m.id not in respondidos]
            if not pendientes:
                break
            m = pendientes[0]
            respondidos.add(m.id)
            texto, ev = dialogo.responder(m.model_dump(mode="json"), [verdad[n["id"]]], semilla)
            evaluaciones.setdefault(n["id"], []).append(ev | {"respuesta": texto, "mensaje": m.id})
            await agente.procesar_respuesta(RespuestaOperador(
                id=f"RESP-{m.id}", ts=m.ts + timedelta(seconds=30), mensaje_id=m.id, operador=n["operador"],
                texto=texto, audio_url=None))

    # Métricas como la rúbrica (correccion/puntuar.py, bloque A).
    total = len(notas)
    con_borrador = [i for i in verdad if any(m.pantalla and m.pantalla.filas for m in bus.tablet()
                                              if i in m.nota_ids)]
    borradores = {i: [e for e in evaluaciones.get(i, []) if e.get("filas_mostradas", 0) > 0] for i in verdad}
    primero = [i for i, b in borradores.items() if b and b[0].get("confirmo")]
    final = [i for i, b in borradores.items() if b and b[-1].get("confirmo")]
    preguntas = {i: [m for m in bus.tablet() if i in m.nota_ids and es_pregunta(m)] for i in verdad}
    ambiguas = [i for i, v in verdad.items() if v["ambiguedades"]]
    claras = [i for i, v in verdad.items() if not v["ambiguedades"] and not v["seguridad"]]
    medibles = [i for i, v in verdad.items() if any(it["valor"] is not None for it in v["items"])]

    def pct(a, b):
        return f"{len(a)}/{len(b)} ({100 * len(a) / len(b):.0f} %)" if b else "sin casos"

    def r(a, b):
        return round(len(a) / len(b), 3) if b else None

    resultado = {"notas": total, "recorridas": recorridas, "semilla": semilla,
                 "A1": r(con_borrador, list(verdad)), "A2": r(primero, list(verdad)), "A3": r(final, list(verdad)),
                 "A4a": r([i for i in ambiguas if preguntas[i]], ambiguas),
                 "A4b": r([i for i in claras if not preguntas[i]], claras),
                 "latencia_borrador_s": sorted(latencias)}
    if not imprimir:
        return resultado

    print(f"Notas: {total} en {recorridas} recorridas · ambiguas {len(ambiguas)} · con lecturas numéricas "
          f"{len(medibles)}")
    print(f"A1 cobertura (borrador en la tablet)    {pct(con_borrador, list(verdad))}")
    print(f"A2 confirmado al primer borrador        {pct(primero, list(verdad))}"
          f"  · sobre notas con lecturas: {pct([i for i in primero if i in medibles], medibles)}")
    print(f"A3 parte final confirmado               {pct(final, list(verdad))}"
          f"  · sobre notas con lecturas: {pct([i for i in final if i in medibles], medibles)}")
    print(f"A4a preguntó en las ambiguas            {pct([i for i in ambiguas if preguntas[i]], ambiguas)}")
    print(f"A4b no preguntó de más en las claras    {pct([i for i in claras if not preguntas[i]], claras)}")
    estados = Counter(p["estado"] for p in repo.partes.values())
    print(f"Estados de los partes: {dict(estados)}")
    problemas = Counter(p["tipo"] for evs in evaluaciones.values() for e in evs for p in e.get("problemas", []))
    print(f"Problemas que marcó el operador: {dict(problemas)}")

    fallidas = [i for i in medibles if i not in final] + [i for i in ambiguas if not preguntas[i]] + \
               [i for i in claras if preguntas[i]]
    if primer_intento:                        # también las que el operador corrigió en el primer borrador
        fallidas += [i for i in medibles if i not in primero]
    for i in dict.fromkeys(fallidas if verbose else fallidas[:8]):
        print(f"\n--- {i}: {verdad[i]['texto']}")
        print(f"    esperado: {[(x['tag'], x['variable'], x['valor'], x['unidad']) for x in verdad[i]['items']]}")
        for e in evaluaciones.get(i, []):
            print(f"    {e['mensaje']}: {e['respuesta']}  problemas={e.get('problemas')}")
    return resultado


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--planta-repo", type=Path, required=True)
    ap.add_argument("--recorridas", type=int, default=40)
    ap.add_argument("--semilla", type=int, default=101)
    ap.add_argument("-v", "--verbose", action="store_true")
    ap.add_argument("--primer-intento", action="store_true", help="mostrar también lo corregido en el 1er borrador")
    a = ap.parse_args()
    asyncio.run(correr(a.planta_repo, a.recorridas, a.semilla, a.verbose, a.primer_intento))


if __name__ == "__main__":
    main()
