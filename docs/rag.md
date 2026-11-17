# RAG documental · Entrega 1

Retrieval sobre el corpus oficial de PIA-3 (`datos/documentos` del repo de la planta) en **PostgreSQL 16 + pgvector**,
con citas verificables y filtros de vigencia y aplicabilidad. Código en `src/sistema/rag/`, esquema en
`persistencia/migraciones/005_rag.sql`, evaluación en `evaluacion/eval_retrieval.py`.

## Cómo está armado

```text
datos/documentos (montado :ro) ─► corpus.py ─► metadatos (vigencia, aplicabilidad, equipos, fabricante, modelo)
                                            └► repositorio.indexar ─► rag_documentos / rag_fragmentos / rag_terminos
                                                                       (tsvector español sin tildes + vector(768))
consulta ─► análisis (equipos nombrados, año) ─► filtros SQL ─┬► BM25 en SQL (rag_terminos)            ─┐
                                                              ├► coseno pgvector · documentación        ├► RRF ─► k citas
                                                              └► coseno pgvector · órdenes del historial ─┘
```

- **Unidad de recuperación = sección** (o una orden del historial). Las secciones son cortas (mediana 381 caracteres,
  máximo 2.709) y el modelo de embeddings admite contexto largo, así que no se cortan: el id del fragmento **es** la
  cita oficial (`TX350-D §3.2`, `historial OT-25-0026`) y no hay que reconstruirla.
- **Metadatos por fragmento**: documento, revisión, fabricante, modelo, equipos de PIA-3 a los que aplica, página del
  PDF, capítulo, ventana de vigencia (`vigente_desde`/`vigente_hasta`), `aplica` y `motivo_no_aplica`, si es un
  encabezado sin cuerpo, fecha y tareas (órdenes) y el `sha256` del texto citado.
- **Embeddings**: `jinaai/jina-embeddings-v2-base-es` (castellano/inglés, 768 dimensiones, ONNX en CPU con fastembed).
  Corre en la PC de planta: los pesos se hornean en la imagen de `mcp-datos` y en ejecución no se baja nada
  (`HF_HUB_OFFLINE=1`). Lista cerrada de modelos autorizados, como el STT y el LLM.
- **Léxico**: BM25 (k1 1,2, b 0,75) calculado en SQL sobre `rag_terminos`, que guarda la frecuencia de cada lexema
  del stemmer español con `unaccent` (`es_sin_tildes`): "valvula" encuentra "válvula". No se usa `ts_rank` porque no
  tiene frecuencia inversa de documento.
- **Vectorial**: `embedding <=> consulta` con índice HNSW y `hnsw.iterative_scan = relaxed_order` (pgvector ≥ 0.8),
  para que los filtros del `WHERE` no dejen la lista corta; se reordena por distancia.
- **Fusión**: Reciprocal Rank Fusion (k = 60) del ranking BM25 y **dos rankings semánticos, uno por género**
  (documentación normativa y órdenes del historial). Ver "Decisiones y lo que se probó".
- **Indexación idempotente**: cada fragmento guarda la huella `sha256(modelo + texto)`; al re-indexar solo se embebe
  lo que cambió (701 fragmentos: 180 s la primera vez en esta máquina de desarrollo, menos de 1 s las siguientes) y se borra lo que ya no
  está en el corpus.

## Vigencia: revisiones C y D, y el contrato anterior

Las reglas salen del índice oficial y de los títulos, nunca de la suite de evaluación (`rag/corpus.py`):

| Caso | Regla | Resultado |
| --- | --- | --- |
| Revisiones del mismo código (`MT-TX350-ES` Rev. C y D) | Cada una vale desde su `vigente_desde` hasta el de la siguiente. La primera del corpus no tiene inicio (no hay otra mejor para fechas anteriores) | Rev. C: hasta 2023-03-15. Rev. D: desde 2023-03-15 |
| Documento sin revisión anterior en el corpus (FC48-3, MBP-4) | No se corta por fecha | Vale siempre |
| Sección que reproduce el documento anterior ("Precios del contrato anterior CT-SVP-2022") | Vale hasta que empezó el actual; sus hermanas del mismo capítulo, desde ese día | `CT-SVP-2025 §2.5` hasta 2025-01-01; `§2.1`–`§2.4` desde 2025-01-01 |
| Registros (historial, cierres de ejemplo) | No se filtran por vigencia | — |

La **fecha de referencia** sale, en este orden, del parámetro `fecha_referencia`, de un año dicho en la consulta
("un trabajo de 2024" → todo 2024) o de hoy. Así una pregunta de hoy recibe la Rev. D y la lista de precios vigente,
y la del trabajo de 2024 recibe la lista de precios de 2024 (`con-05` de la suite pide exactamente eso). La Rev. C
solo vuelve con `incluir_reemplazadas=true` (para comparar revisiones, nunca para operar) o con una fecha anterior a
2023-03-15.

## Aplicabilidad al equipo consultado

- **No aplican a PIA-3** (50 secciones: 17 de cada revisión del manual de la bomba, 11 del filtro y 5 del MBP-4): otros modelos de la familia (TX-250/TX-500, FC-24/FC-96),
  opcionales que la planta no tiene, instalación, transporte, recepción y preservación de equipos nuevos, y las
  secciones de las plantas PIA-1 y PIA-2. La regla se hereda del capítulo ("12 Opcionales" → `§12.4`). Solo
  vuelven con `incluir_no_aplicables=true`.
- **Por equipo**: con `equipo` (o un equipo nombrado en la consulta: "la uno", "B3", "el filtro B", "filtro
  secundario"), solo entran los documentos de ese equipo (el manual de la TX-350 no aparece para F-201A) y las órdenes
  de ese equipo o de toda la planta.
- **Encabezados sin cuerpo** ("3. Especificaciones técnicas") nunca se devuelven.
- Control: `tests/test_rag.py::test_corpus_oficial_las_reglas_no_excluyen_nada_relevante` verifica sobre el corpus
  oficial que ninguna sección que la suite da como relevante quede excluida por estas reglas.

## Citas verificables

Cada resultado trae `cita`, documento, revisión, página, `archivo` (`/documentos/manuales/TX350-D.pdf#page=17`, servido
por la API de la planta), ventana de vigencia, equipos, el texto y su `sha256`. La tool `verificar_cita` comprueba
que la cita exista, que el extracto esté **literalmente** en esa sección (sin distinguir tildes, mayúsculas ni
espacios), que valga a la fecha y que aplique al equipo; si no, dice por qué. Es lo que va a usar la Entrega 2 para
rechazar una respuesta del modelo que cite algo inventado, vencido o de otro equipo.

## Evaluación

`evaluacion/eval_retrieval.py` indexa el corpus oficial en una base descartable y llama al **evaluador oficial**
(`corpus.evaluar.evaluar`, importado del repo de la planta, sin copiarlo) con las **71 preguntas** de
`evaluacion/retrieval.json`. Fecha de referencia fija (`--hoy 2026-11-16`) para que sea reproducible.

```bash
docker run -d --rm --name pg-prueba -p 55432:5432 -e POSTGRES_PASSWORD=prueba pgvector/pgvector:pg16
docker exec pg-prueba psql -U postgres -c "CREATE DATABASE eval"
python evaluacion/eval_retrieval.py --planta-repo ../academia2026-tp --db postgresql://postgres:prueba@localhost:55432/eval
```

Resultado de la corrida del 2026-11-16 (sale igual en una base recién indexada; el JSON completo queda en
`evaluacion/resultados/retrieval.json`):

| Métrica | BM25 oficial | **Híbrido (sistema)** | Híbrido, RRF simple | Híbrido sin filtros | Solo BM25 SQL | Solo pgvector |
| --- | --- | --- | --- | --- | --- | --- |
| hit@1 | 0,352 | **0,592** | 0,577 | 0,423 | 0,535 | 0,549 |
| recall@1 | 0,251 | **0,406** | 0,383 | 0,312 | 0,371 | 0,347 |
| hit@3 | 0,775 | **0,789** | 0,789 | 0,761 | 0,831 | 0,718 |
| recall@3 | 0,601 | **0,638** | 0,622 | 0,587 | 0,641 | 0,514 |
| **hit@5** | 0,845 | **0,887** | 0,873 | 0,803 | 0,845 | 0,789 |
| **recall@5** | 0,664 | **0,723** | 0,709 | 0,664 | 0,702 | 0,596 |
| hit@10 | 0,930 | **0,972** | 0,958 | 0,944 | 0,887 | 0,859 |
| recall@10 | 0,772 | **0,826** | 0,819 | 0,796 | 0,784 | 0,685 |
| MRR | 0,573 | **0,719** | 0,709 | 0,609 | 0,665 | 0,643 |
| distractor@5 (oficial) | 0,099 | **0,000** | 0,000 | 0,070 | 0,000 | 0,000 |
| distractor@10 (oficial) | 0,099 | **0,000** | 0,000 | 0,070 | 0,000 | 0,000 |

La línea de base reproduce la del README oficial (hit@5 0,85 y recall@5 0,66).

### Revisión vencida antes que la vigente

Además del `distractor@k` oficial (un distractor antes que cualquier relevante), se cuenta en cuántas de las 71
preguntas aparece una sección de **TX350-C antes que cualquiera de TX350-D** en los primeros k, y cuántas secciones de
TX350-C aparecen en total:

| k | BM25 oficial: preguntas / apariciones | Híbrido sin filtros | **Híbrido (sistema)** |
| --- | --- | --- | --- |
| 1 | 21 / 21 | 15 / 15 | **0 / 0** |
| 3 | 31 / 44 | 21 / 35 | **0 / 0** |
| 5 | 39 / 65 | 25 / 64 | **0 / 0** |
| 10 | 47 / 120 | 28 / 123 | **0 / 0** |

Con la fecha de hoy la Rev. C no entra al ranking: el cero sale del filtro de vigencia, no del orden. Sin filtros, el
híbrido igual la trae en 25 de 71 preguntas antes que la D en el top 5.

### Por tipo de pregunta (recall@5)

| Tipo (n) | BM25 oficial | Híbrido | Solo BM25 SQL |
| --- | --- | --- | --- |
| límites (11) | 0,424 | **0,697** | 0,470 |
| procedimiento (8) | 0,646 | **0,812** | 0,625 |
| operación (11) | 0,606 | **0,727** | 0,727 |
| seguridad (4) | 0,875 | 0,875 | 0,875 |
| certificación (5) | 0,900 | 0,900 | 0,900 |
| diagnóstico (14) | 0,774 | 0,750 | **0,845** |
| historial (11) | 0,591 | 0,561 | **0,621** |
| contrato (7) | 0,762 | 0,643 | 0,714 |

Lo que el híbrido **no** mejora: en diagnóstico, historial y contrato queda por debajo de BM25 (el oficial o el
nuestro). En el historial, el texto de campo (abreviado, con errores) se parece poco en el espacio vectorial a la
pregunta; en contrato, la búsqueda semántica trae casos de certificación (CERT-EJ) parecidos en lugar de la cláusula.
Sin acierto en el top 10: `ope-08` (repuestos del filtro secundario: trae el manual del filtro y no MBP-4 §14.3) y
`his-03` (válvulas gastadas con arena: trae el diagnóstico del manual y no las dos órdenes).

Latencia por consulta en esta máquina de desarrollo (no en la PC de planta): 161 ms el híbrido (tres búsquedas y un
embedding), 8 ms solo BM25.

### Decisiones y lo que se probó (para leer los números con cuidado)

- La suite tiene **71 preguntas y no hay un conjunto aparte para ajustar**. Las reglas de vigencia y aplicabilidad no
  se ajustaron con ella (salen del índice y de los títulos). La **fusión** sí se eligió mirándola: sobre los mismos
  rankings candidatos se compararon cinco variantes (recall@5): RRF de BM25 + un semántico (0,709), RRF con el
  semántico a la mitad de peso (0,707), **RRF de BM25 + un semántico por género (0,723, la elegida)**, BM25 y
  semántico separados por género (0,657) y RRF con k = 20 (0,697). La elegida tiene una razón de fondo (la prosa de
  los manuales le gana en similitud al texto de campo de las órdenes aunque la orden sea la respuesta), pero la
  diferencia con la fusión simple es chica y está medida sobre las mismas preguntas: es una estimación optimista.
- La detección de equipos por nombre se amplió una vez ("filtro B", "filtro secundario") después de una prueba
  unitaria; no movió las métricas.
- En la Entrega 2 el context builder no depende de que una sola consulta acierte el género: pide la documentación y
  los casos del historial por separado (`documentos=[...]`) y el historial estructurado por la API.
