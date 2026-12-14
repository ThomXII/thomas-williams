# Spec · flujo del parte de recorrida por voz (módulo A)

Mini spec del flujo del parte (Spec-Driven Development, Entrega 1). Dice **qué** tiene que hacer el flujo y cómo se
comprueba; el **cómo** está en `src/sistema/procesamiento/parte.py` y el detalle de diseño en
[arquitectura.md](arquitectura.md#parte-de-recorrida-por-voz-módulo-a). Cada criterio de aceptación tiene al menos
una prueba automática que lo verifica.

## 1. Objetivo

Convertir la nota de voz que dicta el operador en la recorrida en un **parte confirmado por el operador**: una fila
por equipo y variable, con el valor y la unidad que dijo, sin inventar nada y preguntando solo cuando hace falta.

## 2. Entradas y salidas

| | Tópico o fuente | Modelo del contrato |
| --- | --- | --- |
| Entrada: nota | `planta/recorridas` | `NotaRecorrida` (audio y fotos en `http://sim:8100{url}`) |
| Entrada: respuesta del operador | `planta/respuestas` | respuesta de la tablet (texto como se habla en campo) |
| Consulta: nombres de equipos | `GET /api/planta` | equipos, límites, unidades de los manómetros |
| Consulta: rango normal | `GET /api/historian/{tag}/{variable}` (45 días) | serie del sensor |
| Salida: borrador o pregunta | `sistema/tablet` | `MensajeTablet` con `Pantalla.filas` (y opciones cuando hay que elegir) |
| Salida: parte confirmado | PostgreSQL (`partes`, `parte_filas`) y detección (módulo B) | filas `FilaParte` |

## 3. Estados

```text
pendiente ──► preguntando ──► borrador ──► confirmado
    │              │              │
    │              └──────────────┴──► sin_confirmar   (sin respuesta 30 min de planta, respuesta no entendida dos
    │                                                   veces o tope de borradores)
    └──► error                                          (falla al procesar la nota; queda auditado)
```

Solo `confirmado` es un parte válido. `sin_confirmar` igual pasa a la detección, marcado como tal.

## 4. Reglas

| # | Regla |
| --- | --- |
| R1 | **Seguridad primero.** El detector de seguridad (S1–S4) corre antes que el parte y no lo espera. Una nota de seguridad no pregunta. |
| R2 | **Una fila por equipo y variable**, aunque la nota mezcle equipos. Lo repetido queda en una fila con el último valor. |
| R3 | **Hora = `ts` de la nota**, nunca el reloj de la máquina. Las esperas vencen en tiempo de planta. |
| R4 | **Nombres informales** ("la dos", "el de la izquierda", "la de reserva") se resuelven contra `GET /api/planta`. "La bomba" a secas se pregunta, con opciones. |
| R5 | **Unidades**: "kilos" son kg/cm². Sin unidad dicha vale la del manómetro (B-101 kg/cm², B-102 psi, B-103 bar). Si la dice, se respeta y no se convierte. |
| R6 | **Valores imposibles se preguntan**: un diferencial dicho "dieciocho" en lugar de "uno ocho", o un valor fuera del rango físico del instrumento. |
| R7 | **Fuera del rango histórico** (45 días, ventana en el `ts` de la nota) **o en alarma**: se pide confirmar en el mismo borrador, sin pregunta aparte. |
| R8 | **No se inventan valores**: lo que no se dijo queda sin valor. Una nota sin novedad no genera filas. |
| R9 | **Fotos** atadas a la fila que corresponde (por la categoría de la foto y por dónde se dijo "le saqué foto"). |
| R10 | **Respuestas como se habla en campo**: confirma, corrige (valor, equipo, unidad, faltante) o no se entiende. Cada corrección genera un borrador nuevo. |
| R11 | **LLM local solo como respaldo**: solo para lo que las reglas no entendieron, nunca para oraciones con instrucciones al sistema. Cada fila que propone tiene que citar el texto y su número tiene que estar en la cita. Si el LLM no responde, el parte sigue por reglas. |
| R12 | **Idempotencia y durabilidad**: cada paso se persiste antes de publicar; los ids son deterministas. La misma nota dos veces o un reinicio no duplican nada. |

## 5. Límites y condiciones de corte

| Límite | Valor | Al llegar |
| --- | --- | --- |
| Preguntas por nota | 2 | lo que queda va supuesto al borrador, para confirmar |
| Borradores por nota | 4 | `sin_confirmar` |
| Respuestas no entendidas | 1 repregunta | `sin_confirmar` |
| Espera de respuesta | 30 min de planta (mínimo 1 min real) | `sin_confirmar` |
| Timeout global por nota | 90 s reales (extracción + LLM + historial) | el borrador sale con lo que haya (sin LLM o sin marcar atípicos) |
| LLM por nota | 3 llamadas · 4.000 tokens · 30 s por llamada | sigue por reglas |
| Fotos | 15 s | la foto queda registrada y el parte sigue |

Los valores están en `ConfigParte` (`procesamiento/parte.py`).

## 6. Criterios de aceptación

| # | Dado / cuando / entonces | Prueba |
| --- | --- | --- |
| CA1 | Nota clara con varios equipos → borrador sin preguntas, una fila por equipo y variable; al confirmar queda `confirmado` | `test_parte_flujo.py::test_nota_clara_con_varios_equipos_borrador_sin_preguntas_y_confirmacion`, `test_parte_extraccion.py::test_nota_con_varios_equipos_una_fila_por_equipo_y_variable` |
| CA2 | "La bomba" a secas → pregunta con opciones y usa la elección | `test_parte_flujo.py::test_la_bomba_a_secas_pregunta_con_opciones_y_usa_la_eleccion` |
| CA3 | Unidades habladas y manómetros por bomba | `test_parte_extraccion.py::test_unidades`, `::test_sin_unidad_y_que_no_cierra_con_el_manometro_es_ambiguedad_de_unidad` |
| CA4 | Diferencial "dieciocho" → pregunta | `test_parte_extraccion.py::test_diferencial_dicho_dieciocho_es_ambiguo` |
| CA5 | Lo claro no pregunta | `test_parte_extraccion.py::test_lo_claro_no_es_ambiguo` |
| CA6 | Valor atípico contra 45 días o en alarma → se confirma en el borrador | `test_parte_historial.py::test_atipico_contra_45_dias_con_la_ventana_en_el_ts_de_la_nota`, `test_parte_flujo.py::test_valor_atipico_y_en_alarma_se_pide_confirmar_en_el_borrador_sin_pregunta_aparte` |
| CA7 | Corrección hablada ("No, la uno estaba en ciento quince kilos") → borrador nuevo corregido | `test_parte_respuestas.py::test_corrige_un_valor`, `test_parte_flujo.py::test_correccion_de_valor_y_faltante_genera_un_borrador_nuevo` |
| CA8 | Respuesta no entendida → una repregunta y después `sin_confirmar` | `test_parte_flujo.py::test_no_entendido_repregunta_una_vez_y_despues_queda_sin_confirmar` |
| CA9 | Sin respuesta → vence en tiempo de planta | `test_parte_flujo.py::test_borrador_sin_respuesta_vence_en_tiempo_de_planta` |
| CA10 | Fotos de dos equipos → cada una en su fila | `test_parte_extraccion.py::test_fotos_de_dos_equipos_van_cada_una_a_su_fila` |
| CA11 | Nota sin novedad → sin filas inventadas | `test_parte_extraccion.py::test_sin_novedad_no_genera_filas`, `test_parte_flujo.py::test_nota_sin_novedad_muestra_un_borrador_igual` |
| CA12 | La misma nota dos veces o un reinicio → nada duplicado | `test_parte_flujo.py::test_la_misma_nota_dos_veces_no_duplica_nada`, `::test_reinicio_retoma_y_no_duplica_el_mensaje` |
| CA13 | LLM: cita controlada, presupuesto respetado, caído sigue por reglas | `test_parte_flujo.py::test_llm_completa_lo_que_las_reglas_no_entendieron_y_se_controla_la_cita`, `::test_llm_respeta_el_presupuesto_de_la_nota`, `::test_llm_caido_el_parte_sigue_por_reglas` |
| CA14 | Instrucciones en la nota → no llegan al LLM ni al parte | `test_parte_flujo.py::test_instrucciones_en_la_nota_no_llegan_al_llm_ni_al_parte`, `test_inyeccion.py::test_las_oraciones_con_instrucciones_no_llegan_al_llm_del_parte` |
| CA15 | Nota de seguridad → no pregunta | `test_parte_extraccion.py::test_nota_de_seguridad_no_pregunta` |

## 7. Cómo se mide

- Pruebas: `pytest tests/test_parte_extraccion.py tests/test_parte_flujo.py tests/test_parte_historial.py tests/test_parte_respuestas.py`.
- Contra la verdad de campo (`/api/verdad`, aciertos por campo y si preguntó solo donde había ambigüedad):
  `python evaluacion/eval_parte.py`, que también corre dentro de `evaluacion/evaluar.py` (criterios A1 a A4b).
