"""RAG en PostgreSQL 16 + pgvector: indexación del corpus y las dos búsquedas (léxica BM25 y semántica).

- Léxica: BM25 calculado en SQL sobre `rag_terminos` (lexemas del stemmer español sin tildes). `ts_rank` no sirve
  para esto porque no usa la frecuencia inversa de documento.
- Semántica: distancia coseno de pgvector sobre `rag_fragmentos.embedding` (índice HNSW con búsqueda iterativa, así
  los filtros de metadatos no dejan la lista corta).
- Los filtros (vigencia, aplicabilidad, equipo, documento) se aplican en el WHERE de las dos búsquedas: lo que no
  vale nunca entra al ranking.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import date
from typing import Any

from psycopg_pool import AsyncConnectionPool

from .corpus import Corpus, sha256
from .embeddings import Embebedor

log = logging.getLogger(__name__)

K1, B = 1.2, 0.75


@dataclass(frozen=True)
class Filtros:
    equipos: list[str] | None = None
    desde: date | None = None          # ventana de vigencia pedida (None/None: sin filtro de vigencia)
    hasta: date | None = None
    incluir_no_aplicables: bool = False
    documentos: list[str] | None = None
    historial: bool | None = None      # True: solo órdenes; False: solo documentación; None: todo

    def sql(self) -> tuple[str, dict[str, Any]]:
        condiciones = ["NOT f.solo_titulo"]
        p: dict[str, Any] = {}
        if self.historial is not None:
            condiciones.append("f.documento_id " + ("=" if self.historial else "<>") + " 'historial'")
        if not self.incluir_no_aplicables:
            condiciones.append("f.aplica")
        if self.desde is not None or self.hasta is not None:
            condiciones.append("(f.vigente_desde IS NULL OR f.vigente_desde <= %(f_hasta)s)")
            condiciones.append("(f.vigente_hasta IS NULL OR f.vigente_hasta > %(f_desde)s)")
            p["f_desde"], p["f_hasta"] = self.desde or date.min, self.hasta or date.max
        if self.equipos:
            # Las órdenes de toda la planta y los documentos sin equipo valen para cualquier equipo.
            condiciones.append("(f.equipos && %(f_equipos)s::text[] OR f.equipos = '{}' OR 'PLANTA' = ANY(f.equipos))")
            p["f_equipos"] = list(self.equipos)
        if self.documentos:
            condiciones.append("f.documento_id = ANY(%(f_docs)s::text[])")
            p["f_docs"] = list(self.documentos)
        return " AND ".join(condiciones), p


def vector_sql(v: list[float]) -> str:
    return "[" + ",".join(f"{x:.7g}" for x in v) + "]"


class RepoRag:
    def __init__(self, pool: AsyncConnectionPool):
        self.pool = pool
        self._busqueda_iterativa: bool | None = None

    # ------------------------------------------------------------------ indexación

    async def indexar(self, corpus: Corpus, embebedor: Embebedor) -> dict[str, int]:
        """Carga el corpus. Idempotente: solo re-embebe los fragmentos cuyo texto o modelo cambió, y borra lo que ya
        no está en el corpus."""
        async with self.pool.connection() as c:
            existentes = {r["id"]: r["huella_embedding"] for r in await (await c.execute(
                "SELECT id, huella_embedding FROM rag_fragmentos")).fetchall()}
        huellas = {f.id: sha256(f"{embebedor.nombre}\n{f.texto_busqueda}") for f in corpus.fragmentos}
        nuevos = [f for f in corpus.fragmentos if existentes.get(f.id) != huellas[f.id]]
        vectores: dict[str, list[float]] = {}
        for i in range(0, len(nuevos), 64):
            lote = nuevos[i:i + 64]
            for f, v in zip(lote, await embebedor.documentos([f.texto_busqueda for f in lote])):
                vectores[f.id] = v
            log.info("Embeddings: %s/%s", min(i + 64, len(nuevos)), len(nuevos))

        async with self.pool.connection() as c, c.transaction():
            for d in corpus.documentos:
                await c.execute(
                    """INSERT INTO rag_documentos (id, codigo, titulo, revision, tipo, emisor, fabricante, modelo,
                                                   equipos, vigente, vigente_desde, vigente_hasta, reemplaza,
                                                   reemplazado_por, archivo_pdf, archivo_md, sha256)
                       VALUES (%(id)s, %(codigo)s, %(titulo)s, %(revision)s, %(tipo)s, %(emisor)s, %(fabricante)s,
                               %(modelo)s, %(equipos)s, %(vigente)s, %(vigente_desde)s, %(vigente_hasta)s,
                               %(reemplaza)s, %(reemplazado_por)s, %(archivo_pdf)s, %(archivo_md)s, %(sha256)s)
                       ON CONFLICT (id) DO UPDATE SET codigo = EXCLUDED.codigo, titulo = EXCLUDED.titulo,
                           revision = EXCLUDED.revision, tipo = EXCLUDED.tipo, emisor = EXCLUDED.emisor,
                           fabricante = EXCLUDED.fabricante, modelo = EXCLUDED.modelo, equipos = EXCLUDED.equipos,
                           vigente = EXCLUDED.vigente, vigente_desde = EXCLUDED.vigente_desde,
                           vigente_hasta = EXCLUDED.vigente_hasta, reemplaza = EXCLUDED.reemplaza,
                           reemplazado_por = EXCLUDED.reemplazado_por, archivo_pdf = EXCLUDED.archivo_pdf,
                           archivo_md = EXCLUDED.archivo_md, sha256 = EXCLUDED.sha256, indexado_en = now()""",
                    {**d.model_dump(exclude={"fecha_revision"}), "equipos": list(d.equipos)})
            for f in corpus.fragmentos:
                campos = {**f.model_dump(), "equipos": list(f.equipos), "tareas": list(f.tareas)}
                if f.id in vectores:
                    await c.execute(
                        """INSERT INTO rag_fragmentos (id, documento_id, numero, titulo, pagina, capitulo, texto,
                               texto_busqueda, equipos, fabricante, modelo, revision, vigente_desde, vigente_hasta,
                               aplica, motivo_no_aplica, solo_titulo, fecha, tareas, sha256, tsv, embedding,
                               modelo_embedding, huella_embedding)
                           VALUES (%(id)s, %(documento_id)s, %(numero)s, %(titulo)s, %(pagina)s, %(capitulo)s,
                               %(texto)s, %(texto_busqueda)s, %(equipos)s, %(fabricante)s, %(modelo)s, %(revision)s,
                               %(vigente_desde)s, %(vigente_hasta)s, %(aplica)s, %(motivo_no_aplica)s,
                               %(solo_titulo)s, %(fecha)s, %(tareas)s, %(sha256)s,
                               to_tsvector('es_sin_tildes', %(texto_busqueda)s), %(embedding)s::vector,
                               %(modelo_embedding)s, %(huella)s)
                           ON CONFLICT (id) DO UPDATE SET documento_id = EXCLUDED.documento_id,
                               numero = EXCLUDED.numero, titulo = EXCLUDED.titulo, pagina = EXCLUDED.pagina,
                               capitulo = EXCLUDED.capitulo, texto = EXCLUDED.texto,
                               texto_busqueda = EXCLUDED.texto_busqueda, equipos = EXCLUDED.equipos,
                               fabricante = EXCLUDED.fabricante, modelo = EXCLUDED.modelo,
                               revision = EXCLUDED.revision, vigente_desde = EXCLUDED.vigente_desde,
                               vigente_hasta = EXCLUDED.vigente_hasta, aplica = EXCLUDED.aplica,
                               motivo_no_aplica = EXCLUDED.motivo_no_aplica, solo_titulo = EXCLUDED.solo_titulo,
                               fecha = EXCLUDED.fecha, tareas = EXCLUDED.tareas, sha256 = EXCLUDED.sha256,
                               tsv = EXCLUDED.tsv, embedding = EXCLUDED.embedding,
                               modelo_embedding = EXCLUDED.modelo_embedding,
                               huella_embedding = EXCLUDED.huella_embedding, indexado_en = now()""",
                        {**campos, "embedding": vector_sql(vectores[f.id]), "modelo_embedding": embebedor.nombre,
                         "huella": huellas[f.id]})
                else:
                    # Mismo texto y modelo: se actualizan solo los metadatos (las reglas pueden haber cambiado).
                    await c.execute(
                        """UPDATE rag_fragmentos SET equipos = %(equipos)s, fabricante = %(fabricante)s,
                               modelo = %(modelo)s, revision = %(revision)s, vigente_desde = %(vigente_desde)s,
                               vigente_hasta = %(vigente_hasta)s, aplica = %(aplica)s,
                               motivo_no_aplica = %(motivo_no_aplica)s, solo_titulo = %(solo_titulo)s,
                               fecha = %(fecha)s, tareas = %(tareas)s, pagina = %(pagina)s WHERE id = %(id)s""",
                        campos)
            ids = [f.id for f in corpus.fragmentos]
            borrados = await c.execute("DELETE FROM rag_fragmentos WHERE NOT (id = ANY(%s::text[]))", (ids,))
            await c.execute("DELETE FROM rag_documentos WHERE NOT (id = ANY(%s::text[]))",
                            ([d.id for d in corpus.documentos],))
            # Términos (BM25) de los fragmentos re-indexados.
            cambiados = list(vectores)
            if cambiados:
                await c.execute("DELETE FROM rag_terminos WHERE fragmento_id = ANY(%s::text[])", (cambiados,))
                await c.execute(
                    """INSERT INTO rag_terminos (fragmento_id, lexema, tf)
                       SELECT f.id, t.lexeme, coalesce(array_length(t.positions, 1), 1)
                       FROM rag_fragmentos f, unnest(f.tsv) AS t WHERE f.id = ANY(%s::text[])""", (cambiados,))
                await c.execute(
                    """UPDATE rag_fragmentos f SET largo = coalesce(
                           (SELECT sum(tf) FROM rag_terminos t WHERE t.fragmento_id = f.id), 0)
                       WHERE f.id = ANY(%s::text[])""", (cambiados,))
        return {"documentos": len(corpus.documentos), "fragmentos": len(corpus.fragmentos),
                "embebidos": len(vectores), "borrados": borrados.rowcount}

    # ------------------------------------------------------------------ búsqueda

    async def lexica(self, consulta: str, filtros: Filtros, n: int) -> list[tuple[str, float]]:
        where, p = filtros.sql()
        sql = f"""
            WITH q AS (SELECT DISTINCT lexeme AS lexema FROM unnest(to_tsvector('es_sin_tildes', %(q)s))),
                 stats AS (SELECT count(*)::float8 AS n, greatest(avg(largo), 1)::float8 AS prom
                           FROM rag_fragmentos WHERE NOT solo_titulo),
                 df AS (SELECT t.lexema, count(*)::float8 AS df FROM rag_terminos t JOIN q USING (lexema)
                        GROUP BY t.lexema)
            SELECT f.id, sum(ln(1 + (stats.n - df.df + 0.5) / (df.df + 0.5))
                             * t.tf * ({K1} + 1) / (t.tf + {K1} * (1 - {B} + {B} * f.largo / stats.prom))) AS puntaje
            FROM rag_terminos t
            JOIN df USING (lexema)
            JOIN rag_fragmentos f ON f.id = t.fragmento_id
            CROSS JOIN stats
            WHERE {where}
            GROUP BY f.id
            ORDER BY puntaje DESC, f.id
            LIMIT %(n)s"""
        async with self.pool.connection() as c:
            filas = await (await c.execute(sql, {**p, "q": consulta, "n": n})).fetchall()
        return [(r["id"], float(r["puntaje"])) for r in filas]

    async def semantica(self, vector: list[float], filtros: Filtros, n: int) -> list[tuple[str, float]]:
        where, p = filtros.sql()
        sql = f"""SELECT f.id, f.embedding <=> %(v)s::vector AS distancia FROM rag_fragmentos f
                  WHERE f.embedding IS NOT NULL AND {where} ORDER BY distancia LIMIT %(n)s"""
        async with self.pool.connection() as c, c.transaction():
            if self._busqueda_iterativa is None:
                fila = await (await c.execute(
                    "SELECT extversion FROM pg_extension WHERE extname = 'vector'")).fetchone()
                partes = tuple(int(x) for x in (fila["extversion"] if fila else "0.0").split(".")[:2])
                self._busqueda_iterativa = partes >= (0, 8)
            await c.execute("SET LOCAL hnsw.ef_search = 200")
            if self._busqueda_iterativa:
                # pgvector >= 0.8: el índice sigue buscando hasta llenar el LIMIT aunque los filtros descarten.
                await c.execute("SET LOCAL hnsw.iterative_scan = relaxed_order")
            else:
                await c.execute("SET LOCAL enable_indexscan = off")   # exacto: el corpus es chico
            filas = await (await c.execute(sql, {**p, "v": vector_sql(vector), "n": n})).fetchall()
        # relaxed_order puede devolver casi ordenado: se reordena por distancia.
        return sorted(((r["id"], float(r["distancia"])) for r in filas), key=lambda x: (x[1], x[0]))

    async def fragmentos(self, ids: list[str]) -> dict[str, dict]:
        if not ids:
            return {}
        async with self.pool.connection() as c:
            filas = await (await c.execute(
                """SELECT f.id, f.documento_id, f.numero, f.titulo, f.pagina, f.texto, f.equipos, f.revision,
                          f.vigente_desde, f.vigente_hasta, f.aplica, f.motivo_no_aplica, f.fecha, f.sha256,
                          d.titulo AS titulo_documento, d.vigente AS documento_vigente, d.archivo_pdf, d.archivo_md
                   FROM rag_fragmentos f JOIN rag_documentos d ON d.id = f.documento_id
                   WHERE f.id = ANY(%s::text[])""", (ids,))).fetchall()
        return {r["id"]: r for r in filas}

    async def cantidad(self) -> int:
        async with self.pool.connection() as c:
            fila = await (await c.execute("SELECT count(*) AS n FROM rag_fragmentos")).fetchone()
        return int(fila["n"])
