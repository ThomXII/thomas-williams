# Observabilidad (entrega final, 5.3)

Cuatro piezas, todas en `src/sistema/observabilidad/`, sin dependencias nuevas y dentro de la PC de planta (nada sale
por el enlace): **logs estructurados**, **trazas por correlation ID**, **métricas** y **auditoría** de cada decisión.
Trazas, métricas y auditoría se guardan en PostgreSQL (migración `009_observabilidad.sql`) para poder mirarlas
después de un corte de luz.

## Correlation ID

Todo lo que dispara una nota o un evento lleva el mismo id, propagado con `contextvars` (también entre tareas
asyncio):

| Origen | Correlation ID | Lo comparten |
| --- | --- | --- |
| nota de recorrida | `COR-<nota_id>` | STT, seguridad, alerta, parte, eventos del parte |
| evento escalado | `COR-<evento_id>` | flujo de la orden, análisis, LLM, reglas, orden, decisiones, cierre, habilita |

Es el mismo id que la orden guarda en `ordenes.correlacion_id` desde la Entrega 2, así que una orden se sigue desde
la nota hasta el habilita.

## Logs

`LOG_FORMATO=json` (por defecto en Docker): una línea JSON por evento con `ts`, `nivel`, `logger`, `msg`,
`servicio`, `version` (`pia3@3.0.0+<hash>`), `correlacion_id`, `span_id`, `datos` (campos estructurados del
`extra`) y `error` (con traza). `LOG_FORMATO=texto` para leer en consola. La transcripción de una nota no se loguea
(queda en la base, con su retención); el log lleva largos, ids y tiempos.

```bash
docker compose logs agente | jq 'select(.correlacion_id=="COR-NOTA-00007")'
```

## Trazas

`span(nombre, **atributos)` mide un tramo y lo anida bajo el span activo. Nombres:

| Span | Qué mide |
| --- | --- |
| `nota.procesar` → `audio.descargar`, `stt.transcribir`, `seguridad.evaluar` | la nota hasta la alerta |
| `flujo.recibido`, `flujo.analizado`, `flujo.revisado`, `flujo.ordenado` | cada paso del workflow de la orden |
| `chat <modelo>` | cada llamada a un modelo (LLM local o visión), con atributos `gen_ai.*` de OpenTelemetry (`gen_ai.request.model`, `gen_ai.usage.input_tokens`, `gen_ai.usage.output_tokens`, `gen_ai.operation.name`) y el id del prompt (`pia3.prompt`: `analisis@1.0.0`) |
| `central.sincronizar` | un ciclo de outbox y decisiones con la Central |

El exportador (`ExportadorDb`, tarea supervisada del agente) los baja a la tabla `trazas` cada 5 s en lote; si la
base no está, los vuelve a encolar (buffer acotado: 20 000 spans).

```bash
docker compose exec agente python -m sistema.observabilidad traza NOTA-00007     # una nota
docker compose exec agente python -m sistema.observabilidad traza OT-SIS-0003    # una orden, punta a punta
```

`traza` junta en orden de tiempo los spans (con duración y estado), la auditoría y las transiciones de la orden.

## Métricas

Contadores, gauges e histogramas (p50/p95) con etiquetas, en memoria; una instantánea por minuto va a la tabla
`metricas` y al log. `prometheus()` las deja en formato de exposición si se quiere un scraper.

| Métrica | Para qué |
| --- | --- |
| `alerta_seguridad_s` | nota → alerta publicada, en segundos reales (**el SLO**) |
| `stt_duracion_s` | tiempo del STT local (lo que más pesa en la alerta) |
| `notas_procesadas{resultado}`, `eventos_publicados{tipo}`, `ordenes_decididas{estado}` | volumen y resultado |
| `llm_llamadas{proposito,ok}`, `llm_tokens{proposito,sentido}`, `llm_duracion_s{proposito}` | uso y costo del LLM |
| `vision_llamadas{ok}`, `vision_duracion_s` | modelo de visión (por el enlace) |
| `herramienta_llamadas{tool,ok}`, `herramienta_duracion_s{tool}` | tools |
| `breaker_estado{dependencia}`, `breaker_cambios{dependencia,a}`, `central_fallas`, `outbox_subidos` | enlace y Central |
| `guardrail_inyeccion{origen}` | notas y cierres con instrucciones para el sistema |

```bash
docker compose exec agente python -m sistema.observabilidad metricas
docker compose exec agente python -m sistema.observabilidad slo --horas 24
```

`slo` calcula, sobre la auditoría `seguridad.alerta` de las últimas horas, el p95 de la demora real y el porcentaje de
alertas a tiempo, y sale con código 1 si no se cumple (sirve para una alarma de cron).

## Auditoría

Registro **solo de agregado** de cada decisión, sin muestreo: la tabla `auditoria` tiene un trigger que rechaza
`UPDATE` y `DELETE`, y no entra en la purga de telemetría. Cada registro lleva acción, actor, objeto, resultado,
correlation ID, versión del manifiesto y su hash, y el detalle en JSON.

| Acción | Actor | Qué queda |
| --- | --- | --- |
| `seguridad.evaluar` | `reglas:seguridad` | segura / insegura, condiciones S1–S4 y la evidencia (el texto que la disparó) |
| `seguridad.alerta` | `reglas:seguridad` | alerta publicada y su demora real |
| `guardrail.inyeccion` | `guardrail:entrada@1.0.0` | reglas que se activaron; efecto: ninguno |
| `deteccion.clasificar` | `reglas:deteccion` | SinNovedad / Escalado de cada evento con sus motivos |
| `llm.llamada` | `llm:<modelo>` | propósito, prompt versionado, tokens, duración, ok |
| `analisis.causa` | `llm+codigo` | propuesta del LLM frente a la causa efectiva, desempate, citas descartadas |
| `orden.reglas` | `reglas:aprobacion` | resultado de cada una de las 5 reglas, motivo, revisión humana, estado de las bombas |
| `orden.decision` | `planificador:<quien>`, `supervisor:...`, `inspector:...` | aprobar, rechazar, cerrar, certificar, observar |
| `orden.cierre` | `cierre:<técnico>` | parte de cierre y diferencias contra la orden |
| `enlace.breaker` | `sistema` | cambios de estado del circuit breaker |
| `version.desvio` | `sistema` | la configuración en ejecución difiere del manifiesto |

```bash
docker compose exec agente python -m sistema.observabilidad auditoria --accion orden.reglas --ultimos 20
```

## Retención

`politica_retencion` (Entrega 1) suma la clase `telemetria`: spans e instantáneas de métricas se purgan a los 30 días
en la purga de cada 6 h. La auditoría no se purga.

## Pruebas

`tests/test_observabilidad.py` (campos del log JSON, spans anidados con el mismo correlation ID, percentiles y formato
Prometheus, SLO, auditoría de reglas y decisiones, spans del workflow, manifiesto) y
`tests/integracion/test_observabilidad_postgres.py` (exportador, trigger de solo agregado, purga).
