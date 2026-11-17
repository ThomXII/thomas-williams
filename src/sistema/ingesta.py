"""Carga los datos oficiales de la planta en PostgreSQL: catálogo de materiales y tareas, y el corpus del RAG.

    python -m sistema.ingesta                         # usa PLANTA_DATOS_DIR (/planta/datos en Docker)
    python -m sistema.ingesta --datos ../academia2026-tp/datos --solo corpus

Lee `materiales.yaml` y `documentos/` del repo oficial (montado de solo lectura; no se copian al repo). Es idempotente:
el catálogo se reemplaza en una transacción y el corpus solo re-embebe los fragmentos que cambiaron. Es el único
proceso que escribe esas tablas; las tools solo las leen.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
from pathlib import Path

from .config import Config
from .persistencia.catalogo import RepoCatalogo, cargar_materiales
from .persistencia.db import Db
from .rag.corpus import cargar
from .rag.embeddings import EmbebedorLocal
from .rag.repositorio import RepoRag

log = logging.getLogger("sistema.ingesta")


async def ingerir(cfg: Config, datos: Path, solo: str | None = None) -> dict:
    db = await Db.conectar(cfg.database_url)
    try:
        await db.migrar()
        resultado: dict = {}
        if solo in (None, "catalogo"):
            resultado["catalogo"] = await RepoCatalogo(db.pool).cargar(cargar_materiales(datos / "materiales.yaml"))
        if solo in (None, "corpus"):
            corpus = cargar(datos / "documentos")
            embebedor = EmbebedorLocal(cfg.rag_modelo, cfg.rag_cache_dir, cfg.rag_hilos)
            resultado["corpus"] = await RepoRag(db.pool).indexar(corpus, embebedor)
        return resultado
    finally:
        await db.cerrar()


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--datos", type=Path, default=None, help="carpeta datos/ del repo oficial de la planta")
    ap.add_argument("--solo", choices=["catalogo", "corpus"], default=None)
    a = ap.parse_args()
    cfg = Config()
    logging.basicConfig(level=cfg.log_level, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    datos = a.datos or Path(cfg.planta_datos_dir)
    with asyncio.Runner(loop_factory=asyncio.SelectorEventLoop if sys.platform == "win32" else None) as r:
        resultado = r.run(ingerir(cfg, datos, a.solo))
    log.info("Ingesta terminada: %s", resultado)


if __name__ == "__main__":
    main()
