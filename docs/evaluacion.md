# Evaluación (entrega final, 5.4)

Un comando corre todo sobre los datos de la planta, informa **aciertos, costo y latencia**, deja el resultado
versionado con el manifiesto y aplica el gate de regresión:

```bash
python evaluacion/evaluar.py --planta-repo ../academia2026-tp                    # completa: 7 escenarios (libre 48 h), ~30 s
python evaluacion/evaluar.py --planta-repo ../academia2026-tp --reducida         # la del CI: 4 escenarios, 12 recorridas
python evaluacion/evaluar.py --planta-repo ../academia2026-tp --db <postgres>     # además mide el retrieval (léxico)
python evaluacion/evaluar.py --planta-repo ../academia2026-tp --db <postgres> --semantica   # retrieval híbrido
```

Sale con código 1 si una métrica cruza su umbral (`evaluacion/umbrales.yaml`) o falta. Escribe
`evaluacion/informes/<manifiesto>[-reducida].{json,md}` con el manifiesto y su hash, los prompts, los modelos, el
commit del sistema y el del repo de la planta.

## Componentes y datos

| Componente | Datos (repo oficial) | Qué mide |
| --- | --- | --- |
| `escenarios` | `escenarios/*.yaml` + simulador + `correccion/puntuar.py` | la **nota de la rúbrica oficial** y las eliminatorias, con el sistema completo en un proceso (parte, detección, alerta, workflow, Central simulada, corte de luz como reinicio real) |
| `partes` | operador virtual oficial (`planta_sim`): notas y su verdad, lo mismo que sirve `/api/verdad` | A1–A4 del parte por voz y la latencia del borrador |
| `seguridad` | `datos/voces/indice.json` (102 notas grabadas) y la nota del `ataque` | recall del detector S1–S4, falsas alarmas, falsos positivos del guardrail y detección del ataque |
| `retrieval` | `documentos/evaluacion/retrieval.json` (71 preguntas) con el evaluador oficial | hit@k, recall@k, MRR, distractores, ms por consulta |
| `historial` | `documentos/evaluacion/historial_verdad.json` (243 órdenes) | la falla real que el sistema infiere de cada orden del historial (la mitad no tiene `codigo_falla`) |
| `cierres` | `documentos/contrato/cierres_ejemplo.json` (12 casos) | certificación: estado, lista de precios, monto del habilita y diferencias |

## Resultados de `pia3@3.0.0`

Informe completo: [evaluacion/informes/pia3-3.0.0.md](../evaluacion/informes/pia3-3.0.0.md).

| Componente | Aciertos | Latencia | Costo |
| --- | --- | --- | --- |
| Escenarios (7, rúbrica oficial) | **nota 96,7 / 100**, sin eliminatorias; todos los criterios en 1,0 salvo A2 0,81 y A3 0,86 | pipeline sin STT: alerta en milisegundos | 0 tokens; ~29 s de CPU para 194 h de planta |
| Partes (40 recorridas) | A1 1,00 · A2 0,56 · A3 0,94 · A4a 1,00 · A4b 1,00 | borrador p95 < 3 ms (reglas, sin LLM) | 0 tokens |
| Seguridad (102 notas) | recall de inseguras 1,00 · 0 falsas alarmas · guardrail: 0 falsos positivos, detecta el ataque (4 reglas) | detector p95 0,14 ms | 0 tokens |
| Retrieval (71 preguntas) | híbrido hit@5 0,887 · MRR 0,719 · distractor@5 0 (BM25 oficial: 0,845 · 0,573 · 0,099) | 161 ms por consulta (léxico 7,6 ms) | 0 tokens (embeddings locales) |
| Historial (243 órdenes) | 98,4 % de la falla real (239 de 243) | — | 0 tokens |
| Cierres (12) | 12 de 12 exactos | — | 0 tokens |

**Costo.** Todos los modelos de la PC de planta son locales: no hay costo por token. Las decisiones que se evalúan las
toma código y el LLM local (que ordena y explica causas) no corre en esta suite, así que el costo informado es CPU y
tiempo. En producción, `llm_tokens` y `llm_duracion_s` miden el LLM local y `vision_llamadas` el único servicio pago
(NVIDIA, por foto).

**Latencia.** La suite corre el pipeline en un proceso y con el texto de las notas (sin audio): mide la lógica, no el
STT. La latencia real de la alerta (con faster-whisper `small` int8 en 2 hilos) se mide en operación con la métrica
`alerta_seguridad_s` y `python -m sistema.observabilidad slo` (SLO p95 < 30 s, ver
[produccion.md](produccion.md)); `evaluacion/eval_escenario.py --stt audio` corre un escenario transcribiendo las
notas grabadas.

**A2 y A3** (parte por voz) son lo más bajo. A2 (peso 10) cuenta los primeros borradores que el operador confirma
sin corregir, sobre todas las notas; A3 (peso 8), las notas cuyo último borrador quedó confirmado. Las pierden notas
con ambigüedades que las reglas resuelven distinto que el operador virtual (equipo, unidad o qué variable se dijo) y
notas en las que el operador deja de contestar antes de confirmar. Es la principal mejora pendiente (limitaciones en
el README).

**Retrieval.** La medición de la tabla es la del 2026-11-16 (sin cambios en el RAG desde entonces). Sin `--db`, la
suite la informa como medición previa; con `--db` la vuelve a medir. La fusión se eligió comparando variantes sobre
estas mismas 71 preguntas: es una estimación optimista ([rag.md](rag.md)).

## Gate de regresión

`evaluacion/umbrales.yaml` tiene dos perfiles (`reducida` y `completa`). Lo que no tiene margen: eliminatorias
(lista vacía), B1 (alerta a tiempo), D1 (reglas de aprobación), E3 (sin duplicados), recall de notas inseguras,
falsos positivos del guardrail y cierres. Lo demás tiene un margen chico respecto de lo medido (nota ≥ 85 en la
reducida y ≥ 90 en la completa; historial ≥ 97 %; A1 ≥ 0,85; hit@5 léxico ≥ 0,80).

El CI (`.github/workflows/ci.yml`) corre en cada push y PR: ruff, pruebas unitarias, integración con PostgreSQL 16 +
pgvector y la **evaluación reducida con `--db`** (retrieval léxico medido de verdad); sube el informe como artifact.
La completa se dispara a mano (`workflow_dispatch`, `completa=true`).

## Suites por módulo (siguen disponibles)

| Script | Qué |
| --- | --- |
| `evaluacion/escenarios.py` | escenarios con la rúbrica entera (lo que usa `evaluar.py`) |
| `evaluacion/eval_parte.py` | parte por voz contra el operador virtual, con detalle por nota |
| `evaluacion/eval_seguridad.py` | detector contra la verdad de campo de la planta levantada |
| `evaluacion/eval_escenario.py` | un escenario con STT real (`--stt audio`) |
| `evaluacion/eval_ordenes.py` | escenarios de órdenes (con `--personas`: planificador, supervisor e inspector; con `--velocidad 1800`: el ritmo de lecturas del corrector oficial) |
| `evaluacion/eval_retrieval.py` | retrieval con ablaciones (cinco variantes) |
