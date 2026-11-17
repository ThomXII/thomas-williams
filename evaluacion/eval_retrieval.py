"""Evalúa el RAG (PostgreSQL 16 + pgvector) contra la suite oficial de retrieval, con el evaluador oficial.

    docker run -d --rm --name pg-prueba -p 55432:5432 -e POSTGRES_PASSWORD=prueba pgvector/pgvector:pg16
    python evaluacion/eval_retrieval.py --planta-repo ../academia2026-tp \
        --db postgresql://postgres:prueba@localhost:55432/postgres

Qué hace:

1. Corre la línea de base BM25 oficial (`corpus.evaluar.BM25`) sobre `fragmentos.jsonl`.
2. Indexa el corpus oficial en la base (migraciones del sistema + `RepoRag.indexar` con el modelo de embeddings
   local) y evalúa con `corpus.evaluar.evaluar` (las 71 preguntas de `evaluacion/retrieval.json`):
   - `hibrido`: el retriever del sistema (BM25 en SQL + pgvector, RRF, filtros de vigencia, aplicabilidad y equipo).
   - `hibrido_rrf_simple`: un solo ranking semántico para todo el corpus (ablación de la búsqueda por género).
   - `hibrido_sin_filtros`: lo mismo sin ningún filtro de metadatos (ablación: qué aporta el filtrado).
   - `solo_lexica` y `solo_semantica`: cada mitad del híbrido, con filtros.
3. Mide la revisión vencida: en cuántas preguntas aparece una sección de TX350-C antes que cualquiera de TX350-D en
   los primeros k, y cuántas secciones de TX350-C aparecen en total. También informa el `distractor@k` oficial
   (un distractor antes que cualquier relevante).

La fecha de referencia ("hoy") se fija con `--hoy` para que la corrida sea reproducible. Guarda todo en
`evaluacion/resultados/retrieval.json` y no inventa nada: lo que imprime es lo que midió.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from datetime import date
from pathlib import Path

RAIZ = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(RAIZ / "src"))

import yaml  # noqa: E402
from psycopg.rows import dict_row  # noqa: E402
from psycopg_pool import AsyncConnectionPool  # noqa: E402

from sistema.dominio.equipos import CatalogoEquipos  # noqa: E402
from sistema.persistencia.db import Db  # noqa: E402
from sistema.rag.buscador import Buscador  # noqa: E402
from sistema.rag.corpus import cargar  # noqa: E402
from sistema.rag.embeddings import EmbebedorLocal  # noqa: E402
from sistema.rag.modelos import ConsultaDocumentos  # noqa: E402
from sistema.rag.repositorio import RepoRag  # noqa: E402

KMAX = 20


def revision_vencida(resultados: dict[str, list[str]], ks: list[int]) -> dict:
    """Por k: preguntas con TX350-C antes que cualquier TX350-D, y apariciones de TX350-C en los primeros k."""
    salida = {}
    for k in ks:
        antes, apariciones, con_c = 0, 0, 0
        for citas in resultados.values():
            top = citas[:k]
            pos_c = next((i for i, c in enumerate(top) if c.startswith("TX350-C ")), None)
            pos_d = next((i for i, c in enumerate(top) if c.startswith("TX350-D ")), None)
            apariciones += sum(c.startswith("TX350-C ") for c in top)
            con_c += pos_c is not None
            antes += pos_c is not None and (pos_d is None or pos_c < pos_d)
        salida[f"@{k}"] = {"preguntas_c_antes_que_d": antes, "preguntas_con_c": con_c, "apariciones_c": apariciones}
    return salida


async def correr(a) -> dict:
    sys.path.insert(0, str(a.planta_repo / "planta"))
    from corpus import evaluar as oficial  # el evaluador oficial, sin copiarlo

    base = a.planta_repo / "datos" / "documentos"
    suite, frags = oficial.cargar(base)
    ks = sorted(set(a.k))
    salida: dict = {"preguntas": len(suite), "fragmentos": len(frags), "hoy": a.hoy.isoformat(), "k": ks}

    bm25 = oficial.BM25(frags)
    res_bm25 = {q["id"]: bm25.buscar(q["pregunta"], KMAX) for q in suite}
    salida["bm25_oficial"] = _evaluar(oficial, suite, res_bm25, ks)

    pool = AsyncConnectionPool(a.db, min_size=1, max_size=4, open=False,
                               kwargs={"autocommit": True, "row_factory": dict_row})
    await pool.open(wait=True, timeout=30)
    try:
        await Db(pool).migrar()
        repo = RepoRag(pool)
        embebedor = EmbebedorLocal()
        corpus = cargar(base)
        t = time.perf_counter()
        salida["indexacion"] = {**await repo.indexar(corpus, embebedor), "s": round(time.perf_counter() - t, 1)}
        catalogo = CatalogoEquipos.desde_planta(
            yaml.safe_load((a.planta_repo / "datos" / "planta.yaml").read_text(encoding="utf-8")))
        hoy = lambda: a.hoy  # noqa: E731

        configs = {
            "hibrido": (Buscador(repo, embebedor, catalogo, hoy), {}),
            "hibrido_rrf_simple": (Buscador(repo, embebedor, catalogo, hoy, semantica_por_genero=False), {}),
            "hibrido_sin_filtros": (Buscador(repo, embebedor, catalogo, hoy, detectar_equipos=False),
                                    {"incluir_reemplazadas": True, "incluir_no_aplicables": True}),
            "solo_lexica": (Buscador(repo, embebedor, catalogo, hoy, usar_semantica=False), {}),
            "solo_semantica": (Buscador(repo, embebedor, catalogo, hoy, usar_lexica=False), {}),
        }
        for nombre, (buscador, extra) in configs.items():
            t = time.perf_counter()
            res = {}
            for q in suite:
                r = await buscador.buscar(ConsultaDocumentos(consulta=q["pregunta"], k=KMAX, **extra))
                res[q["id"]] = [x.cita for x in r.resultados]
            ms = (time.perf_counter() - t) * 1000 / len(suite)
            salida[nombre] = {**_evaluar(oficial, suite, res, ks), "ms_por_consulta": round(ms, 1)}
    finally:
        await pool.close()
    return salida


def _evaluar(oficial, suite: list[dict], resultados: dict[str, list[str]], ks: list[int]) -> dict:
    por_pregunta = {q["pregunta"]: resultados[q["id"]] for q in suite}
    r = oficial.evaluar(lambda pregunta, k: por_pregunta[pregunta][:k], suite, ks)
    return {"total": r["total"], "por_tipo": r["por_tipo"], "revision_vencida": revision_vencida(resultados, ks),
            "fallos": [{"id": f["id"], "top": f["top"]} for f in r["preguntas"]
                       if not f[f"hit@{max(ks)}"] or f[f"distractor@{max(ks)}"]],
            "top5": {q["id"]: resultados[q["id"]][:5] for q in suite}}


def imprimir(s: dict) -> None:
    ks = s["k"]
    nombres = [n for n in ("bm25_oficial", "hibrido", "hibrido_rrf_simple", "hibrido_sin_filtros", "solo_lexica",
                           "solo_semantica") if n in s]
    print(f"Retrieval · {s['preguntas']} preguntas · {s['fragmentos']} fragmentos · hoy={s['hoy']}")
    if "indexacion" in s:
        print(f"Indexación: {s['indexacion']}")
    metricas = ["mrr"] + [f"{m}@{k}" for k in ks for m in ("hit", "recall", "distractor")]
    print("| métrica | " + " | ".join(nombres) + " |")
    print("| --- | " + " | ".join("---" for _ in nombres) + " |")
    for m in metricas:
        print(f"| {m} | " + " | ".join(f"{s[n]['total'][m]:.3f}" for n in nombres) + " |")
    for k in ks:
        print(f"| TX350-C antes que TX350-D @{k} (preguntas) | "
              + " | ".join(str(s[n]["revision_vencida"][f"@{k}"]["preguntas_c_antes_que_d"]) for n in nombres) + " |")
        print(f"| apariciones de TX350-C @{k} | "
              + " | ".join(str(s[n]["revision_vencida"][f"@{k}"]["apariciones_c"]) for n in nombres) + " |")
    print("| ms por consulta | " + " | ".join(str(s[n].get("ms_por_consulta", "–")) for n in nombres) + " |")
    print("\nPor tipo (recall@5):")
    for tipo in s["hibrido"]["por_tipo"] if "hibrido" in s else []:
        print(f"  {tipo:14} " + "  ".join(f"{n}={s[n]['por_tipo'][tipo].get('recall@5', '–')}" for n in nombres))


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--planta-repo", type=Path, required=True)
    ap.add_argument("--db", required=True, help="PostgreSQL 16 + pgvector descartable (nunca la de la planta)")
    ap.add_argument("--k", type=int, nargs="+", default=[1, 3, 5, 10])
    ap.add_argument("--hoy", type=date.fromisoformat, default=date(2026, 11, 16))
    ap.add_argument("--salida", type=Path, default=RAIZ / "evaluacion" / "resultados" / "retrieval.json")
    ap.add_argument("--detalle", action="store_true", help="muestra las preguntas sin acierto o con distractor")
    a = ap.parse_args()
    sys.stdout.reconfigure(encoding="utf-8")
    with asyncio.Runner(loop_factory=asyncio.SelectorEventLoop) as r:
        s = r.run(correr(a))
    a.salida.parent.mkdir(parents=True, exist_ok=True)
    a.salida.write_text(json.dumps(s, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    imprimir(s)
    if a.detalle:
        for f in s["hibrido"]["fallos"]:
            print(f"\n{f['id']}: {f['top']}")
    print(f"\nGuardado en {a.salida}")


if __name__ == "__main__":
    main()
