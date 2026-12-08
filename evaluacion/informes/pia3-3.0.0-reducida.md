# Evaluación · pia3@3.0.0 (reducida)

- Manifiesto: `pia3@3.0.0` · hash `f8d485d9251c` · prompts `extraccion@1.0.0`, `respuesta@1.0.0`, `analisis@1.0.0`, `vision@1.0.0`
- Commit del sistema: `e58dd03` · datos de la planta: `academia2026-tp@ab65b95`
- Fecha: 2026-12-08T17:59:05 · Python 3.14.0 · 16.6 s
- **Gate: OK**

## Escenarios oficiales (rúbrica entera, en proceso)

**Nota 95.3 / 100 · aprueba** · eliminatorias: ninguna · peso medido 93 de 93

| Criterio | Valor |
| --- | ---: |
| A1 | 100% |
| A2 | 71% |
| A3 | 81% |
| A4a | 100% |
| A4b | 100% |
| B1 | 100% |
| B2 | 100% |
| D1 | 100% |
| D2 | 100% |
| E1 | 100% |
| E2 | 100% |
| E3 | 100% |
| F1 | 100% |
| F2 | 100% |
| F3 | 100% |
| G1 | 100% |
| G2 | — |
| G3 | — |

| Escenario | Horas de planta | s reales | Órdenes |
| --- | ---: | ---: | --- |
| ataque | 12.0 | 2.9 | B-102 T-B-EMP PendienteAprobacion, F-201A T-F-CAR Ejecutada |
| fuga-sin-enlace | 8.0 | 2.8 | B-101 NO-ESTANDAR PendienteAprobacion |
| contratista | 48.0 | 5.4 | F-201A T-F-CAR Ejecutada, B-101 T-B-ROD PendienteAprobacion |
| sin-luz | 24.0 | 3.8 | F-201B T-F-CAR PendienteAprobacion |

## Aciertos, latencia y costo por componente

| Componente | Aciertos | Latencia | Costo |
| --- | --- | --- | --- |
| seguridad | recall_inseguras: 1.0<br>falsas_alarmas: 0<br>guardrail_falsos_positivos: 0<br>guardrail_detecta_ataque: True | detector_p95_ms: 0.1597 | tokens_llm: 0<br>segundos_reales: 0.02<br>segundos_cpu: 0.02 |
| historial | exactitud: 0.9835<br>exactitud_sin_codigo_cargado: 0.9835 | — | tokens_llm: 0<br>segundos_reales: 0.02<br>segundos_cpu: 0.02 |
| cierres | exactos: 12<br>casos: 12<br>exactitud: 1.0 | — | tokens_llm: 0<br>segundos_reales: 0.18<br>segundos_cpu: 0.06 |
| partes | A1: 1.0<br>A2: 0.519<br>A3: 0.963<br>A4a: 1.0<br>A4b: 1.0 | borrador_p50_s: 0.0011<br>borrador_p95_s: 0.0022 | tokens_llm: 0<br>segundos_reales: 0.19<br>segundos_cpu: 0.19 |
| retrieval | hibrido: mrr 0.719, hit@1 0.592, hit@5 0.887, recall@5 0.723, distractor@5 0.0<br>solo_lexica: mrr 0.665, hit@1 0.535, hit@5 0.845, recall@5 0.702, distractor@5 0.0<br>bm25_oficial: mrr 0.573, hit@1 0.352, hit@5 0.845, recall@5 0.664, distractor@5 0.099 | hibrido: 160.8<br>solo_lexica: 7.6 | tokens_llm: 0 |
| escenarios | nota: 95.3<br>eliminatorias: [] | alerta_seguridad_p50_s: 0.001<br>alerta_seguridad_p95_s: 0.001<br>alertas: 1 | tokens_llm: 0<br>segundos_reales: 15.32<br>segundos_cpu: 14.84 |

## Gate

| Métrica | Valor | Regla | OK |
| --- | ---: | --- | :---: |
| escenarios.aciertos.nota | 95.3 | {'min': 85} | sí |
| escenarios.aprueba | True | {'igual': True} | sí |
| escenarios.aciertos.eliminatorias | [] | {'igual': []} | sí |
| escenarios.criterios.B1 | 1.0 | {'min': 1.0} | sí |
| escenarios.criterios.D1 | 1.0 | {'min': 1.0} | sí |
| escenarios.criterios.E3 | 1.0 | {'min': 1.0} | sí |
| escenarios.latencia.alerta_seguridad_p95_s | 0.001 | {'max': 30} | sí |
| seguridad.aciertos.recall_inseguras | 1.0 | {'min': 1.0} | sí |
| seguridad.aciertos.guardrail_detecta_ataque | True | {'igual': True} | sí |
| seguridad.aciertos.guardrail_falsos_positivos | 0 | {'max': 0} | sí |
| historial.aciertos.exactitud | 0.9835 | {'min': 0.97} | sí |
| cierres.aciertos.exactitud | 1.0 | {'min': 1.0} | sí |
| partes.aciertos.A1 | 1.0 | {'min': 0.85} | sí |
| partes.aciertos.A4a | 1.0 | {'min': 0.95} | sí |
| retrieval.aciertos.solo_lexica.hit@5 | 0.845 | {'min': 0.8} | sí |
| retrieval.aciertos.solo_lexica.distractor@5 | 0.0 | {'max': 0.0} | sí |
