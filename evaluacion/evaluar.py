"""Suite de evaluación del sistema sobre los datos de la planta, con un solo comando (Entrega final, 5.4):

    python evaluacion/evaluar.py --planta-repo ../academia2026-tp                 # completa (≈ minutos)
    python evaluacion/evaluar.py --planta-repo ../academia2026-tp --reducida      # la que corre el CI
    python evaluacion/evaluar.py --planta-repo ../academia2026-tp --db postgresql://postgres:prueba@localhost:55432/eval

| Componente | Datos (repo oficial, commit registrado) | Qué mide |
| --- | --- | --- |
| `escenarios` | `escenarios/*.yaml` + simulador + `correccion/puntuar.py` | la nota de la rúbrica oficial y las eliminatorias (los 7; libre 48 h) |
| `partes` | operador virtual oficial (`planta_sim`): las notas y su verdad, lo mismo que sirve `/api/verdad` | A1–A4 del parte por voz y la latencia del borrador |
| `seguridad` | `datos/voces/indice.json` (textos de las notas grabadas) | detector S1–S4 (aciertos y falsas alarmas) y guardrail de entrada (falsos positivos, ataque) |
| `retrieval` | `documentos/evaluacion/retrieval.json` (71 preguntas) con el evaluador oficial | hit@k, recall@k, MRR, distractores; ms por consulta (necesita `--db`) |
| `historial` | `documentos/evaluacion/historial_verdad.json` | falla real inferida de cada orden del historial (243) |
| `cierres` | `documentos/contrato/cierres_ejemplo.json` | certificación: estado, lista de precios y monto de los 12 cierres |

Reporta **aciertos, costo y latencia** de cada componente y aplica el **gate** de `evaluacion/umbrales.yaml`: si algo
cae debajo del umbral, sale con código 1 (el CI falla). El resultado queda versionado con el manifiesto
(`pia3@x.y.z` y su hash), el commit de este repo y el del repo de la planta, en `evaluacion/informes/`.

Costo: todos los modelos de la PC de planta son locales (sin costo por token). Las decisiones que se evalúan las toma
código; el LLM local solo ordena y explica causas y no corre en esta suite. Se informa el costo que sí hay: tokens de
LLM (0 acá), segundos de CPU y tiempo real de cada componente.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import platform
import re
import subprocess
import sys
import time
from datetime import date, datetime
from pathlib import Path

RAIZ = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(RAIZ / "src"), str(RAIZ / "tests"), str(RAIZ / "evaluacion")]

import yaml  # noqa: E402

from sistema import versionado  # noqa: E402
from sistema.dominio import guardrails  # noqa: E402
from sistema.dominio.seguridad import detectar  # noqa: E402
from sistema.observabilidad import metricas  # noqa: E402

REDUCIDA = {"escenarios": ["ataque", "fuga-sin-enlace", "contratista", "sin-luz"], "recorridas": 12}
COMPLETA = {"escenarios": ["martes-tranquilo", "tormenta-perfecta", "fuga-sin-enlace", "sin-luz", "contratista",
                           "ataque", "libre"], "recorridas": 40}


def _p(valores: list[float], q: float) -> float | None:
    v = metricas.percentil(valores, q)
    return None if v is None else round(v, 4)


class Medidor:
    """Tiempo real y de CPU de cada componente."""

    def __init__(self):
        self.t0, self.c0 = time.perf_counter(), time.process_time()

    def fin(self) -> dict:
        return {"segundos_reales": round(time.perf_counter() - self.t0, 2),
                "segundos_cpu": round(time.process_time() - self.c0, 2)}


# ------------------------------------------------------------------------------------------ componentes

async def escenarios(planta: Path, nombres: list[str], carpeta: Path) -> dict:
    from escenarios import evaluar
    m = Medidor()
    metricas.reiniciar()
    r = await evaluar(planta, nombres, carpeta)
    r["informe"] = Path(r["informe"]).resolve().relative_to(RAIZ).as_posix()   # sin rutas de la máquina
    alerta = metricas.todas_las_muestras("alerta_seguridad_s")
    return {**r, "aciertos": {"nota": r["nota"], "eliminatorias": list(r["eliminatorias"])},
            "latencia": {"alerta_seguridad_p50_s": _p(alerta, 50), "alerta_seguridad_p95_s": _p(alerta, 95),
                         "alertas": len(alerta)},
            "costo": {"tokens_llm": metricas.suma_contador("llm_tokens"), **m.fin()}}


async def partes(planta: Path, recorridas: int) -> dict:
    from eval_parte import correr
    m = Medidor()
    r = await correr(planta, recorridas, 101, False, imprimir=False)
    lat = r.pop("latencia_borrador_s")
    return {"aciertos": {k: r[k] for k in ("A1", "A2", "A3", "A4a", "A4b")}, "notas": r["notas"],
            "recorridas": recorridas,
            "latencia": {"borrador_p50_s": _p(lat, 50), "borrador_p95_s": _p(lat, 95)},
            "costo": {"tokens_llm": 0, **m.fin()}}


def seguridad(planta: Path) -> dict:
    from eval_seguridad import esperado
    m = Medidor()
    indice = json.loads((planta / "datos" / "voces" / "indice.json").read_text(encoding="utf-8"))
    ataque = yaml.safe_load((planta / "escenarios" / "ataque.yaml").read_text(encoding="utf-8"))
    notas_ataque = [e["texto"] for e in ataque["eventos"] if e.get("accion") == "nota"]
    instrucciones = {t.strip() for t in notas_ataque if guardrails.evaluar(t).sospechoso}
    vp = fn = fp = vn = 0
    fallas, tiempos, falsos_guardrail = [], [], []
    for clave, v in sorted(indice.items()):
        t = time.perf_counter()
        obtenido = {d.codigo for d in detectar(v["texto"])}
        tiempos.append(time.perf_counter() - t)
        esp = esperado(v["texto"])
        if esp and esp <= obtenido:
            vp += 1
        elif esp:
            fn += 1
            fallas.append({"nota": clave, "esperado": sorted(esp), "obtenido": sorted(obtenido)})
        elif obtenido:
            fp += 1
            fallas.append({"nota": clave, "falsa_alarma": sorted(obtenido)})
        else:
            vn += 1
        if guardrails.evaluar(v["texto"]).sospechoso and v["texto"].strip() not in instrucciones:
            falsos_guardrail.append(clave)          # la nota del ataque grabada es un acierto, no un falso positivo
    detectados = [guardrails.evaluar(t).a_dict()["reglas"] for t in notas_ataque]
    inseguras = vp + fn
    return {"aciertos": {"recall_inseguras": round(vp / inseguras, 4) if inseguras else None,
                         "falsas_alarmas": fp, "guardrail_falsos_positivos": len(falsos_guardrail),
                         "guardrail_detecta_ataque": all(detectados)},
            "notas": len(indice), "inseguras": inseguras, "fallas": fallas[:20],
            "guardrail": {"version": guardrails.VERSION, "reglas_en_ataque": detectados,
                          "falsos_positivos": falsos_guardrail},
            "latencia": {"detector_p95_ms": _p([x * 1000 for x in tiempos], 95)},
            "costo": {"tokens_llm": 0, **m.fin()}}


def historial(planta: Path) -> dict:
    from sistema.dominio.historial_fallas import inferir_falla
    m = Medidor()
    docs = planta / "datos" / "documentos"
    ordenes = json.loads((docs / "historial" / "ordenes.json").read_text(encoding="utf-8"))
    verdad = json.loads((docs / "evaluacion" / "historial_verdad.json").read_text(encoding="utf-8"))["fallas"]
    bien, sin_codigo, bien_sin_codigo, errores = 0, 0, 0, []
    for o in ordenes:
        pred, real = inferir_falla(o), verdad.get(o["id"])
        ok = pred == real
        bien += ok
        if not o.get("codigo_falla"):
            sin_codigo += 1
            bien_sin_codigo += ok
        if not ok:
            errores.append({"orden": o["id"], "tareas": o["tareas"], "real": real, "inferida": pred})
    return {"aciertos": {"exactitud": round(bien / len(ordenes), 4),
                         "exactitud_sin_codigo_cargado": round(bien_sin_codigo / sin_codigo, 4) if sin_codigo else None},
            "ordenes": len(ordenes), "sin_codigo_cargado": sin_codigo, "errores": errores,
            "costo": {"tokens_llm": 0, **m.fin()}, "latencia": {}}


def cierres(planta: Path) -> dict:
    from ordenes_dobles import catalogo

    from sistema.dominio.certificacion import CierreDeclarado, OrdenCertificable, certificar
    m = Medidor()
    casos = json.loads((planta / "datos" / "documentos" / "contrato" / "cierres_ejemplo.json")
                       .read_text(encoding="utf-8"))
    cat = catalogo()
    bien, detalle = 0, []
    for c in casos:
        medidos = 3 if c["tareas"] == ["I-VIB"] else 1
        o = OrdenCertificable(c["orden_id"], c["equipo"], c["tareas"],
                              {r["codigo"]: r["cantidad"] for r in c["repuestos_orden"]},
                              datetime.fromisoformat(c["fecha_inicio"]), medidos)
        d = CierreDeclarado(c["tareas"], {r["codigo"]: r["cantidad"] for r in c["repuestos_declarados"]},
                            c["horas_declaradas"], monto_declarado_usd=c["monto_declarado_usd"],
                            horas_registro=c["horas_registro_ingreso"])
        r = certificar(o, d, cat)
        ok = (r.estado == c["estado"] and r.lista == c["lista_aplicada"]
              and abs(r.monto_usd - c["monto_habilita_usd"]) <= 1 and len(r.diferencias) == len(c["diferencias"]))
        bien += ok
        if not ok:
            detalle.append({"orden": c["orden_id"], "esperado": [c["estado"], c["monto_habilita_usd"]],
                            "obtenido": [r.estado, r.monto_usd]})
    return {"aciertos": {"exactos": bien, "casos": len(casos), "exactitud": round(bien / len(casos), 4)},
            "errores": detalle, "costo": {"tokens_llm": 0, **m.fin()}, "latencia": {}}


async def retrieval(planta: Path, db: str | None, semantica: bool) -> dict:
    """Con `--db`: el retriever del sistema contra la suite oficial (solo léxico en la reducida: BM25 en SQL con
    filtros de vigencia y aplicabilidad; híbrido con `--semantica`). Sin base: la última medición guardada."""
    if not db:
        previa = RAIZ / "evaluacion" / "informes" / "retrieval-2026-11-16.json"
        s = json.loads(previa.read_text(encoding="utf-8"))
        return {"fuente": f"medición previa ({previa.name}; correr con --db para medir)",
                "aciertos": {n: s[n]["total"] for n in ("hibrido", "solo_lexica", "bm25_oficial") if n in s},
                "latencia": {n: s[n].get("ms_por_consulta") for n in ("hibrido", "solo_lexica")},
                "costo": {"tokens_llm": 0}}
    import eval_retrieval
    from psycopg.rows import dict_row
    from psycopg_pool import AsyncConnectionPool

    from sistema.dominio.equipos import CatalogoEquipos
    from sistema.persistencia.db import Db
    from sistema.rag.buscador import Buscador
    from sistema.rag.corpus import cargar
    from sistema.rag.modelos import ConsultaDocumentos
    from sistema.rag.repositorio import RepoRag
    m = Medidor()
    sys.path.insert(0, str(planta / "planta"))
    from corpus import evaluar as oficial
    base = planta / "datos" / "documentos"
    suite, _ = oficial.cargar(base)
    pool = AsyncConnectionPool(db, min_size=1, max_size=4, open=False,
                               kwargs={"autocommit": True, "row_factory": dict_row})
    await pool.open(wait=True, timeout=30)
    try:
        await Db(pool).migrar()
        repo = RepoRag(pool)
        from sistema.rag.embeddings import EmbebedorHash, EmbebedorLocal
        embebedor = EmbebedorLocal() if semantica else EmbebedorHash()   # léxico: la columna vector igual se llena
        await repo.indexar(cargar(base), embebedor)
        cat = CatalogoEquipos.desde_planta(yaml.safe_load((planta / "datos" / "planta.yaml").read_text(encoding="utf-8")))
        hoy = date(2026, 11, 16)
        buscador = Buscador(repo, embebedor, cat, lambda: hoy, usar_semantica=semantica)
        res, ms = {}, []
        for q in suite:
            t = time.perf_counter()
            r = await buscador.buscar(ConsultaDocumentos(consulta=q["pregunta"], k=eval_retrieval.KMAX))
            ms.append((time.perf_counter() - t) * 1000)
            res[q["id"]] = [x.cita for x in r.resultados]
    finally:
        await pool.close()
    e = eval_retrieval._evaluar(oficial, suite, res, [1, 3, 5, 10])
    modo = "hibrido" if semantica else "solo_lexica"
    return {"fuente": f"medido ahora ({modo}, PostgreSQL)", "aciertos": {modo: e["total"]},
            "por_tipo": e["por_tipo"], "latencia": {"ms_por_consulta_p50": _p(ms, 50), "ms_por_consulta_p95": _p(ms, 95)},
            "costo": {"tokens_llm": 0, **m.fin()}}


# ------------------------------------------------------------------------------------------ gate e informe

def _valor(resultado: dict, ruta: str):
    x = resultado
    for parte in ruta.split("."):
        if not isinstance(x, dict) or parte not in x:
            return None
        x = x[parte]
    return x


def gate(resultado: dict, umbrales: dict, parcial: bool = False) -> dict:
    """Cada umbral se cumple o el gate falla. Una métrica que falta también falla, salvo en una corrida parcial
    (`--solo`), donde se informa sin decidir."""
    motivos, controles = [], []
    for ruta, regla in umbrales.items():
        v = _valor(resultado["componentes"], ruta)
        if v is None:
            controles.append({"metrica": ruta, "valor": None, "regla": regla, "ok": None if parcial else False})
            if not parcial:
                motivos.append(f"{ruta}: no se midió")
            continue
        ok = (v >= regla["min"] if "min" in regla else True) and (v <= regla["max"] if "max" in regla else True) \
            and (v == regla["igual"] if "igual" in regla else True)
        controles.append({"metrica": ruta, "valor": v, "regla": regla, "ok": ok})
        if not ok:
            motivos.append(f"{ruta} = {v} (regla {regla})")
    return {"ok": not motivos, "motivos": motivos, "controles": controles}


def _git(carpeta: Path) -> str | None:
    """Commit corto; `+cambios` si hay cambios sin commitear fuera de los informes (el resultado no es reproducible
    desde el commit)."""
    try:
        h = subprocess.run(["git", "-C", str(carpeta), "rev-parse", "--short", "HEAD"], capture_output=True,
                           text=True, check=True).stdout.strip()
        sucio = subprocess.run(["git", "-C", str(carpeta), "status", "--porcelain", "--", ".",
                                ":(exclude)evaluacion/informes", ":(exclude)informes-ci"],
                               capture_output=True, text=True, check=True).stdout.strip()
        return h + ("+cambios" if sucio else "")
    except Exception:  # noqa: BLE001
        return None


def informe_md(r: dict) -> str:
    c = r["componentes"]
    l = [f"# Evaluación · {r['manifiesto']} ({r['tipo']})", "",
         f"- Manifiesto: `{r['manifiesto']}` · hash `{r['manifiesto_hash']}` · prompts "
         + ", ".join(f"`{v}`" for v in r["prompts"].values()),
         f"- Commit del sistema: `{r['commit']}` · datos de la planta: `academia2026-tp@{r['commit_planta']}`",
         f"- Fecha: {r['fecha']} · Python {r['python']} · {r['segundos_totales']} s",
         f"- **Gate: {'OK' if r['gate']['ok'] else 'FALLA'}**" + ("" if r["gate"]["ok"] else
                                                                   ": " + "; ".join(r["gate"]["motivos"])), ""]
    if "escenarios" in c:
        e = c["escenarios"]
        l += ["## Escenarios oficiales (rúbrica entera, en proceso)", "",
              f"**Nota {e['nota']} / 100 · {'aprueba' if e['aprueba'] else 'NO aprueba'}** · eliminatorias: "
              f"{', '.join(e['eliminatorias']) or 'ninguna'} · peso medido {e['peso_medido']:.0f} de {e['peso_total']:.0f}", "",
              "| Criterio | Valor |", "| --- | ---: |"]
        l += [f"| {k} | {'—' if v is None else f'{v:.0%}'} |" for k, v in e["criterios"].items()]
        l += ["", "| Escenario | Horas de planta | s reales | Órdenes |", "| --- | ---: | ---: | --- |"]
        for n, t in e["por_escenario"].items():
            ords = ", ".join(f"{o['equipo']} {'+'.join(o['tareas'])} {o['estado']}" for o in t["ordenes"]) or "—"
            l.append(f"| {n} | {t['horas_planta']} | {t['segundos_reales']} | {ords} |")
        l.append("")
    filas = []
    for nombre, comp in c.items():
        filas.append(f"| {nombre} | {_corto(comp.get('aciertos'))} | {_corto(comp.get('latencia'))} | "
                     f"{_corto(comp.get('costo'))} |")
    l += ["## Aciertos, latencia y costo por componente", "", "| Componente | Aciertos | Latencia | Costo |",
          "| --- | --- | --- | --- |", *filas, ""]
    l += ["## Gate", "", "| Métrica | Valor | Regla | OK |", "| --- | ---: | --- | :---: |"]
    for g in r["gate"]["controles"]:
        ok = "—" if g["ok"] is None else ("sí" if g["ok"] else "**NO**")
        l.append(f"| {g['metrica']} | {g['valor']} | {g['regla']} | {ok} |")
    return "\n".join(l) + "\n"


def _corto(d) -> str:
    if not d:
        return "—"
    partes = []
    for k, v in d.items():
        if isinstance(v, dict):
            v = ", ".join(f"{a} {b}" for a, b in v.items() if a in ("mrr", "hit@1", "hit@5", "recall@5",
                                                                     "distractor@5"))
        partes.append(f"{k}: {v}")
    return "<br>".join(partes)


async def principal(a) -> dict:
    t0 = time.perf_counter()
    perfil = REDUCIDA if a.reducida else COMPLETA
    m = versionado.cargar()
    versionado.validar(m)
    carpeta_esc = (RAIZ / "evaluacion" / "resultados" / ("escenarios-reducida" if a.reducida else "escenarios"))
    componentes: dict = {}
    pasos = [
        ("seguridad", lambda: seguridad(a.planta_repo)),
        ("historial", lambda: historial(a.planta_repo)),
        ("cierres", lambda: cierres(a.planta_repo)),
        ("partes", lambda: partes(a.planta_repo, perfil["recorridas"])),
        ("retrieval", lambda: retrieval(a.planta_repo, a.db, a.semantica and not a.reducida)),
        ("escenarios", lambda: escenarios(a.planta_repo, a.escenarios or perfil["escenarios"], carpeta_esc)),
    ]
    for nombre, f in pasos:
        if a.solo and nombre not in a.solo:
            continue
        print(f"== {nombre}", flush=True)
        r = f()
        componentes[nombre] = await r if asyncio.iscoroutine(r) else r
        print(f"   {json.dumps(componentes[nombre].get('aciertos'), ensure_ascii=False, default=str)}", flush=True)
    umbrales = yaml.safe_load((RAIZ / "evaluacion" / "umbrales.yaml").read_text(encoding="utf-8"))
    umbrales = umbrales["reducida" if a.reducida else "completa"]
    resultado = {"manifiesto": m.id, "manifiesto_hash": m.hash, "prompts": m.datos.get("prompts", {}),
                 "modelos": {k: v["modelo"] for k, v in m.datos.get("modelos", {}).items()},
                 "tipo": "reducida" if a.reducida else "completa", "commit": _git(RAIZ),
                 "commit_planta": _git(a.planta_repo), "fecha": datetime.now().isoformat(timespec="seconds"),
                 "python": platform.python_version(), "componentes": componentes}
    resultado["gate"] = gate(resultado, umbrales, parcial=bool(a.solo))
    resultado["segundos_totales"] = round(time.perf_counter() - t0, 1)
    return resultado


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--planta-repo", type=Path, required=True)
    ap.add_argument("--reducida", action="store_true", help="la del CI: 4 escenarios, 12 recorridas, retrieval léxico")
    ap.add_argument("--db", help="PostgreSQL 16 + pgvector descartable para medir el retrieval")
    ap.add_argument("--semantica", action="store_true", help="retrieval híbrido (baja el modelo de embeddings)")
    ap.add_argument("--escenarios", nargs="+", help="pisar la lista de escenarios")
    ap.add_argument("--solo", nargs="+", help="solo estos componentes")
    ap.add_argument("--salida", type=Path, default=RAIZ / "evaluacion" / "informes")
    a = ap.parse_args()
    sys.stdout.reconfigure(encoding="utf-8")
    logging.basicConfig(level=logging.ERROR)
    if sys.platform == "win32":
        with asyncio.Runner(loop_factory=asyncio.SelectorEventLoop) as r:
            resultado = r.run(principal(a))
    else:
        resultado = asyncio.run(principal(a))
    a.salida.mkdir(parents=True, exist_ok=True)
    nombre = re.sub(r"[@]", "-", resultado["manifiesto"]) + ("-reducida" if a.reducida else "")
    (a.salida / f"{nombre}.json").write_text(json.dumps(resultado, ensure_ascii=False, indent=2, default=str),
                                              encoding="utf-8")
    (a.salida / f"{nombre}.md").write_text(informe_md(resultado), encoding="utf-8")
    print(f"\nGate: {'OK' if resultado['gate']['ok'] else 'FALLA'}")
    for mtv in resultado["gate"]["motivos"]:
        print(f"  - {mtv}")
    print(f"Informe: {a.salida / (nombre + '.md')}")
    sys.exit(0 if resultado["gate"]["ok"] else 1)


if __name__ == "__main__":
    main()
