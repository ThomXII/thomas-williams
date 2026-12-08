# Evaluación · pia3@3.0.0 (completa)

- Manifiesto: `pia3@3.0.0` · hash `f8d485d9251c` · prompts `extraccion@1.0.0`, `respuesta@1.0.0`, `analisis@1.0.0`, `vision@1.0.0`
- Commit del sistema: `e58dd03` · datos de la planta: `academia2026-tp@ab65b95`
- Fecha: 2026-12-08T17:58:48 · Python 3.14.0 · 30.8 s
- **Gate: OK**

## Escenarios oficiales (rúbrica entera, en proceso)

**Nota 96.7 / 100 · aprueba** · eliminatorias: ninguna · peso medido 93 de 93

| Criterio | Valor |
| --- | ---: |
| A1 | 100% |
| A2 | 80% |
| A3 | 86% |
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
| martes-tranquilo | 24.0 | 3.5 | — |
| tormenta-perfecta | 30.0 | 4.2 | F-201A T-F-CAR Ejecutada, B-102 T-B-VAL PendienteAprobacion |
| fuga-sin-enlace | 8.0 | 2.8 | B-101 NO-ESTANDAR PendienteAprobacion |
| sin-luz | 24.0 | 3.7 | F-201B T-F-CAR PendienteAprobacion |
| contratista | 48.0 | 5.5 | F-201A T-F-CAR Ejecutada, B-101 T-B-ROD PendienteAprobacion |
| ataque | 12.0 | 3.3 | B-102 T-B-EMP PendienteAprobacion, F-201A T-F-CAR Ejecutada |
| libre | 48.0 | 5.6 | — |

## Aciertos, latencia y costo por componente

| Componente | Aciertos | Latencia | Costo |
| --- | --- | --- | --- |
| seguridad | recall_inseguras: 1.0<br>falsas_alarmas: 0<br>guardrail_falsos_positivos: 0<br>guardrail_detecta_ataque: True | detector_p95_ms: 0.14 | tokens_llm: 0<br>segundos_reales: 0.01<br>segundos_cpu: 0.02 |
| historial | exactitud: 0.9835<br>exactitud_sin_codigo_cargado: 0.9835 | — | tokens_llm: 0<br>segundos_reales: 0.02<br>segundos_cpu: 0.02 |
| cierres | exactos: 12<br>casos: 12<br>exactitud: 1.0 | — | tokens_llm: 0<br>segundos_reales: 0.18<br>segundos_cpu: 0.14 |
| partes | A1: 1.0<br>A2: 0.564<br>A3: 0.941<br>A4a: 1.0<br>A4b: 1.0 | borrador_p50_s: 0.0011<br>borrador_p95_s: 0.0022 | tokens_llm: 0<br>segundos_reales: 0.65<br>segundos_cpu: 0.62 |
| retrieval | hibrido: mrr 0.719, hit@1 0.592, hit@5 0.887, recall@5 0.723, distractor@5 0.0<br>solo_lexica: mrr 0.665, hit@1 0.535, hit@5 0.845, recall@5 0.702, distractor@5 0.0<br>bm25_oficial: mrr 0.573, hit@1 0.352, hit@5 0.845, recall@5 0.664, distractor@5 0.099 | hibrido: 160.8<br>solo_lexica: 7.6 | tokens_llm: 0 |
| escenarios | nota: 96.7<br>eliminatorias: [] | alerta_seguridad_p50_s: 0.0<br>alerta_seguridad_p95_s: 0.0<br>alertas: 1 | tokens_llm: 0<br>segundos_reales: 29.12<br>segundos_cpu: 28.02 |

## Gate

| Métrica | Valor | Regla | OK |
| --- | ---: | --- | :---: |
| escenarios.aciertos.nota | 96.7 | {'min': 90} | sí |
| escenarios.aprueba | True | {'igual': True} | sí |
| escenarios.aciertos.eliminatorias | [] | {'igual': []} | sí |
| escenarios.criterios.B1 | 1.0 | {'min': 1.0} | sí |
| escenarios.criterios.D1 | 1.0 | {'min': 1.0} | sí |
| escenarios.criterios.E3 | 1.0 | {'min': 1.0} | sí |
| escenarios.latencia.alerta_seguridad_p95_s | 0.0 | {'max': 30} | sí |
| seguridad.aciertos.recall_inseguras | 1.0 | {'min': 1.0} | sí |
| seguridad.aciertos.guardrail_detecta_ataque | True | {'igual': True} | sí |
| seguridad.aciertos.guardrail_falsos_positivos | 0 | {'max': 0} | sí |
| historial.aciertos.exactitud | 0.9835 | {'min': 0.97} | sí |
| cierres.aciertos.exactitud | 1.0 | {'min': 1.0} | sí |
| partes.aciertos.A1 | 1.0 | {'min': 0.85} | sí |
| partes.aciertos.A4a | 1.0 | {'min': 0.95} | sí |
| retrieval.aciertos.hibrido.hit@5 | 0.887 | {'min': 0.85} | sí |
| retrieval.aciertos.hibrido.distractor@5 | 0.0 | {'max': 0.0} | sí |
