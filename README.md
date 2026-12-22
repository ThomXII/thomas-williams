# Sistema de planta PIA-3 · Academia Novit 2026

Sistema que corre en la PC de la planta de inyección PIA-3. Escucha la planta por MQTT, transcribe las notas de voz
con un modelo local, avisa de condiciones inseguras sin depender de la nube, arma el parte de recorrida conversando
con el operador por la tablet, detecta anomalías, propone órdenes de trabajo que **aprueban las reglas o una
persona, nunca el modelo**, y sigue cada orden hasta el cierre y la certificación de la contratista.

> **Entrega final** (`pia3@3.0.0`). Esta versión suma **seguridad** del agente frente a inyección, **confiabilidad**
> (idempotencia, backoff, circuit breaker, concurrencia), **observabilidad** (logs JSON, trazas por correlation ID,
> métricas, auditoría de solo agregado), **evaluación** de un comando con gate en CI, **prompts y modelos
> versionados**, y el **plan de paso a producción**. Sobre lo de la Entrega 1 (infraestructura, parte por voz,
> detección, tools, MCP, RAG, memoria) y la Entrega 2 (workflow de órdenes, aprobación humana, Central, cierre y
> certificación).

| Lo que pide la entrega final | Dónde está |
| --- | --- |
| 5.1 Seguridad: ataque sin aprobación ni TX-VAL-KIT, sin tool para aprobar, historial y manuales como datos, prueba de inyección | [docs/seguridad.md](docs/seguridad.md) · `tests/test_inyeccion.py` |
| 5.2 Confiabilidad: ids derivados (E3), backoff y circuit breaker en el enlace, varias notas a la vez | [docs/confiabilidad.md](docs/confiabilidad.md) · `tests/test_resiliencia.py`, `tests/test_concurrencia.py` |
| 5.3 Observabilidad: logs estructurados, trazas por correlation ID, métricas, auditoría de cada decisión | [docs/observabilidad.md](docs/observabilidad.md) · `src/sistema/observabilidad/` |
| 5.4 Evaluación: suite de un comando (aciertos, costo, latencia), CI con gate, prompts y modelos versionados | [docs/evaluacion.md](docs/evaluacion.md) · `evaluacion/evaluar.py` · `.github/workflows/ci.yml` · `src/sistema/manifiestos/` |
| 5.5 Producción: plan de salida, SLO, rollback | [docs/produccion.md](docs/produccion.md) |
| Informe técnico: modelos por tarea, versiones, hardware, tokens por tarea, costo y por qué se eligieron | [INFORME.md](INFORME.md) · `evaluacion/medir_tokens.py` |
| Funcional: 7 escenarios + libre 48 h sin eliminatorias | [evaluacion/informes/pia3-3.0.0.md](evaluacion/informes/pia3-3.0.0.md) |
| Entrega 1: mini spec del flujo del parte (Spec-Driven Development) | [docs/spec-parte.md](docs/spec-parte.md) |
| Entrega 2: diagrama de qué es workflow fijo y qué es agente | [Workflow fijo y agente](#workflow-fijo-y-agente) · [docs/ordenes.md](docs/ordenes.md) |

## Cómo levantarlo

Requisitos: Docker con Compose v2 y la planta oficial levantada (crea la red `planta-lan`, sin salida a internet, y
los servicios `broker`, `sim` y `enlace`). Este repositorio **no** modifica el simulador oficial. Los dos repos van
en carpetas hermanas:

```bash
git clone https://github.com/ThomXII/thomas-williams && cd thomas-williams
```

1. Planta oficial (en su propio repositorio):

   ```bash
   git clone https://github.com/NovitSoftware/academia2026-tp ../academia2026-tp
   cd ../academia2026-tp && docker compose up -d --build broker enlace sim visor
   ```

2. Este sistema:

   ```bash
   cd ../thomas-williams
   cp .env.example .env   # opcional: todo tiene valores por defecto
   docker compose up -d --build
   docker compose logs -f agente
   ```

   El build baja dependencias y pesos (STT, LLM, embeddings) y los deja en las imágenes: en ejecución no se baja nada.

3. Verificar el latido (uno cada 30 s):

   ```bash
   docker exec planta-broker-1 mosquitto_sub -h localhost -t sistema/estado -C 2 -v
   ```

4. **Central de mantenimiento**: <http://localhost:8200>, al lado del visor. El planificador aprueba o rechaza las
   órdenes pendientes, el supervisor cierra los trabajos propios y el inspector certifica u observa los de la
   contratista. También por CLI:

   ```bash
   docker compose exec central python -m sistema.central.cli listar
   docker compose exec central python -m sistema.central.cli aprobar OT-SIS-0002 --quien "Juan Pablo" --motivo "hay reserva"
   ```

   Para el modelo de visión, `NVIDIA_API_KEY` en `.env` (sin clave las fotos quedan sin analizar y las órdenes que
   dependen de ellas quedan pendientes de una persona).

5. **Seguir una nota o una orden** de punta a punta:

   ```bash
   docker compose exec agente python -m sistema.observabilidad traza OT-SIS-0001
   docker compose exec agente python -m sistema.observabilidad slo --horas 24
   ```

## Ejemplo: recorrido completo de una orden

**Mensaje de planta → interpretación → evento → análisis y evidencia → orden → aprobación → ejecución y cierre**,
con la orden `OT-SIS-0002` de la B-102 en `tormenta-perfecta`. Los mensajes de los pasos 1 a 5 son los que publicó
el sistema en la corrida de la evaluación (recortados); los pasos 6 a 8 los hacen personas en la Central.

1. **Mensaje de planta** (`planta/recorridas`, 14:16). El operador graba en la recorrida: *«El de la derecha me dio
   uno coma uno de diferencial. La de la punta está en ciento quince kilos de descarga. Ah, y la dos está en mil
   seiscientos cincuenta de descarga, el rodamiento me dio sesenta y cinco grados con la pistola, hace un golpeteo
   metálico.»*
2. **Interpretación**. STT local, primero el detector de seguridad (no hay condición insegura) y después el parte
   por voz. El sistema le muestra el borrador en la tablet (`sistema/tablet`) y el operador lo confirma:

   ```text
   Entendí esto de tu nota: el filtro B, 1,1 kg/cm² de diferencial; la uno, 115 kg/cm² de descarga; la dos,
   1650 psi de descarga; la dos, 65 °C de temperatura del rodamiento; la dos, golpeteo metálico.
   ```

3. **Evento**. La detección cruza el parte confirmado con la tendencia de los sensores y publica un `Escalado`
   (`sistema/eventos`). Los demás equipos de la nota quedan `SinNovedad`:

   ```json
   {"id": "EV-NOTA-00005-B-102", "tipo": "Escalado", "equipo": "B-102", "origen": "parte",
    "parte_id": "PARTE-NOTA-00005", "resumen": "B-102: el operador informó: golpeteo metálico. Tendencia 6 h:
    presion_succion 1,25 → 2,78, presion_descarga 115,7 → 113,4, temperatura_aceite 48,8 → 58,9"}
   ```

4. **Análisis y evidencia**. El flujo `COR-EV-NOTA-00005-B-102` (checkpoint en PostgreSQL) pasa por `recibido →
   analizado → revisado`. El diagnóstico en código ordena las causas con el parte, la tendencia, el historial y las
   citas del manual. El LLM local solo explica entre las candidatas. El revisor comprueba que cada cita exista y
   esté vigente y que cada repuesto salga de la lista de materiales. Resultado: F02, válvulas de succión/descarga
   gastadas (MBP-4 §6.4, TX350-D §8.4), que se resuelve con `T-B-VAL` y un `TX-VAL-KIT`.
5. **Orden y reglas** (`sistema/ordenes`). Se publica el `Borrador` y las reglas MBP-4 (código) lo dejan
   **pendiente con motivo**: no se aprueba sola, porque parar la B-102 deja la planta sin bomba de reserva.

   ```json
   {"id": "OT-SIS-0002", "estado": "PendienteAprobacion", "equipo": "B-102", "evento_ids": ["EV-NOTA-00005-B-102"],
    "tareas": ["T-B-VAL"], "detiene_equipo": true, "reduce_inyeccion": true, "ejecutor": "propio",
    "repuestos": [{"codigo": "TX-VAL-KIT", "cantidad": 1.0}],
    "motivo": "reduce la inyección: detiene B-102 y no hay bomba de reserva disponible (B-101 marcha, B-103 mantenimiento)"}
   ```

   Los escalados posteriores del mismo equipo (golpeteo a las 20:12, vibración alta sostenida a las 22:15) **no
   abren otra orden**: se suman a `evento_ids` de esta, que sigue pendiente con el mismo id.
6. **Aprobación humana** (Central, <http://localhost:8200>, o CLI). El planificador ve la orden con el motivo, el
   costo y la disponibilidad de los repuestos, y decide. Quién y por qué quedan registrados:

   ```bash
   docker compose exec central python -m sistema.central.cli aprobar OT-SIS-0002 --quien "Juan Pablo" --motivo "B-103 vuelve de mantenimiento a las 8"
   ```

   La planta baja la decisión por el enlace (cada 5 s; sin enlace espera en la Central) y la orden pasa a
   `Aprobada` en `sistema/ordenes`.
7. **Ejecución y cierre**. La cuadrilla hace el trabajo y lo cierra por voz (`planta/cierres`). STT local, parte de
   cierre y diferencias contra la orden (tareas, repuestos, horas, prueba). La orden pasa a `Ejecutada`.
8. **Cierre administrativo**. El trabajo es propio, así que lo cierra el supervisor (si fuera de la contratista, el
   inspector lo certifica con el habilita y el monto, o lo observa con motivo):

   ```bash
   docker compose exec central python -m sistema.central.cli cerrar OT-SIS-0002 --quien supervisor
   ```

   La orden queda `Cerrada`, que también se publica en `sistema/ordenes`.

Todo el recorrido, con los spans, la auditoría de cada decisión (seguridad, reglas, LLM, persona) y las transiciones,
se ve con `docker compose exec agente python -m sistema.observabilidad traza OT-SIS-0002`. Una orden que cumple las
reglas se salta el paso 6: en el mismo escenario, `OT-SIS-0001` (F-201A, `T-F-CAR`, ΔP alta sostenida) sale
`Aprobada` por las reglas a las 08:24 y queda `Ejecutada` a las 14:48.

## Cómo probarlo

```bash
python -m venv .venv
.venv/Scripts/python -m pip install -e ".[dev]"      # Linux/macOS: .venv/bin/python
.venv/Scripts/python -m pytest                       # pruebas unitarias (usan ../academia2026-tp si está)
```

**Evaluación completa con un comando** (7 escenarios con la rúbrica oficial, parte por voz, seguridad, retrieval,
historial y cierres; aciertos, costo y latencia; gate de regresión; no necesita Docker):

```bash
python evaluacion/evaluar.py --planta-repo ../academia2026-tp
python evaluacion/evaluar.py --planta-repo ../academia2026-tp --reducida      # la que corre el CI
```

Integración con PostgreSQL 16 + pgvector real (base descartable) y retrieval medido sobre esa base:

```bash
docker run -d --rm --name pg-prueba -p 55432:5432 -e POSTGRES_PASSWORD=prueba pgvector/pgvector:pg16
PG_PRUEBA_URL=postgresql://postgres:prueba@localhost:55432/postgres pytest tests/integracion -v
python evaluacion/evaluar.py --planta-repo ../academia2026-tp --db postgresql://postgres:prueba@localhost:55432/postgres --semantica
```

Corrector oficial (Docker, con STT y LLM reales), desde el repo de la planta:

```bash
cd ../academia2026-tp && ../thomas-williams/.venv/Scripts/python correccion/corregir.py --repo ../thomas-williams --alumno "Thomas Williams"
```

Usa el Python del entorno de este repo (en Linux, `.venv/bin/python`) porque el corrector necesita `httpx` y `pyyaml`. Los 7
escenarios tardan unos 40 minutos. Mientras corre no puede haber otra copia del sistema conectada a la planta.

El CI (`.github/workflows/ci.yml`) corre ruff, las pruebas unitarias, las de integración contra
`pgvector/pgvector:pg16` y la evaluación reducida con el retrieval medido en esa base; si una métrica cae debajo de
`evaluacion/umbrales.yaml`, el PR queda en rojo. Más suites por módulo en [docs/evaluacion.md](docs/evaluacion.md).

## Arquitectura

```text
                                   PC DE PLANTA (planta-lan, 4 CPU · 8 GB, sin internet salvo enlace:3128)
 ┌────────────┐  MQTT   ┌──────────────────────────────────── agente ─────────────────────────────────────┐
 │ planta     │────────►│ registro ─► nota ─► audio ─► STT local ─► SEGURIDAD (reglas) ─► alerta < 30 s  │
 │ (broker,   │         │                                 └─► parte por voz (reglas + LLM local) ◄─► tablet  │
 │  sim)      │◄────────│ sensores ─► detección (reglas) ─► Escalado ─► WORKFLOW DE LA ORDEN              │
 └────────────┘ sistema/│   recibido ─► analizado (diagnóstico en código + LLM local con tools de lectura) │
                eventos │   ─► revisado (citas vigentes, repuestos de la lista) ─► REGLAS MBP-4 (código)   │
                tablet  │   ─► Aprobada | PendienteAprobacion ─► sistema/ordenes                          │
                ordenes │ cierres por voz ─► diferencias ─► Ejecutada ─► habilita (contrato)              │
                estado  │ observabilidad: logs JSON · trazas · métricas · auditoría ─► PostgreSQL         │
                        └──────┬──────────────┬──────────────────┬────────────────────────┬──────────────┘
                               │              │                  │ outbox / decisiones    │ fotos
                         ┌─────▼────┐  ┌──────▼──────┐   backoff + breaker   backoff + breaker
                         │ db       │  │ llm         │   ┌──────▼─────────────┐   ┌──────▼──────────────┐
                         │ PG16 +   │  │ Ollama      │   │ CENTRAL (oficina)  │   │ NVIDIA visión (nube)│
                         │ pgvector │  │ qwen2.5 1.5B│   │ planificador,      │   │ llama-3.2-11b-vision│
                         └──────────┘  └─────────────┘   │ supervisor,        │   └─────────────────────┘
                         ┌──────────────────────────┐    │ inspector          │
                         │ mcp-datos: RAG + tools   │    └────────────────────┘
                         │ de solo lectura (MCP)    │
                         └──────────────────────────┘
```

| Servicio | Qué hace | Límite |
| --- | --- | --- |
| `agente` | MQTT, registro, STT local, seguridad, parte por voz, detección, latido, workflow de órdenes, cierres, cola de fotos, sincronización con la Central, observabilidad | 1,75 CPU · 2,25 GB |
| `db` | PostgreSQL 16 + pgvector: estado, outbox, checkpoints, RAG, memoria, trazas, auditoría | 0,5 CPU · 1 GB |
| `llm` | Ollama con `qwen2.5:1.5b-instruct` (respaldo del parte y parte agente del análisis) | 1,25 CPU · 3 GB |
| `mcp-datos` | ingesta del RAG y del catálogo; servidor MCP con 7 tools de solo lectura | 0,5 CPU · 1,5 GB |
| **Total PC de planta** | | **4 CPU · 7,75 GB** |
| `central` | **Oficina**: Central de mantenimiento (web, API, CLI), alcanzable solo por el enlace | 0,25 CPU · 256 MB |

Principios: **el código decide y el modelo explica** (seguridad, reglas de aprobación, repuestos y certificación son
funciones en código; el LLM solo ordena y explica causas de una lista cerrada); **los números que deciden salen de la
API o de SQL y el RAG cita**; **todo id se deriva del hecho** que lo originó; **lo crítico no depende del enlace**.

Detalle por módulo (MQTT, registro, parte por voz, detección, tools, MCP, RAG, memoria, órdenes, latido) en
[docs/arquitectura.md](docs/arquitectura.md); diseño de las órdenes en [docs/ordenes.md](docs/ordenes.md); RAG en
[docs/rag.md](docs/rag.md); tools y MCP en [docs/tools-y-mcp.md](docs/tools-y-mcp.md); memoria y context builder en
[docs/memoria-y-contexto.md](docs/memoria-y-contexto.md); spec del flujo del parte en
[docs/spec-parte.md](docs/spec-parte.md).

### Workflow fijo y agente

Del evento a la orden, todo es **workflow fijo** (código determinista, con checkpoint en PostgreSQL) salvo un paso:
el **agente** de análisis, que ordena y explica causas pero no decide.

```text
                    ┌──────────────────────────── WORKFLOW FIJO (código, checkpoint en PostgreSQL) ────────────────────────────┐
 planta/recorridas ─┤ ruteo ─► seguridad (S1–S4) ─► AlertaSeguridad ──┐                                                       │
 planta/respuestas ─┤       └► parte por voz ─► detección (B) ─► Escalado ┤                                                     │
 planta/sensores/# ─┤       └► sostenida / tendencia del filtro ─► Escalado ┤                                                   │
                    │                                                    ▼                                                     │
                    │   flujo COR-<evento>:  recibido ──► analizado ──► revisado ──► ordenado ──► terminado                    │
                    │                          │  ▲          │            │                                                     │
                    │       ┌──────────────────┘  │          │            └─► ¿orden abierta del equipo? sí: se suma (evidencia)  │
                    │       ▼                     │          ▼                                  no: Borrador ─► REGLAS (función    │
                    │  diagnóstico (código):      │   REVISOR: cada cita existe              pura) ─► Aprobada | Pendiente+motivo │
                    │  causas en orden, evidencia,│   y está vigente; cada repuesto                       │                         │
                    │  falta para confirmar, citas│   está en la lista de materiales                      ▼                         │
                    │       │                     │                                         sistema/ordenes (MQTT)  outbox ─► Central │
                    └───────┼─────────────────────┼─────────────────────────────────────────────────────────────────────────────────┘
                            ▼                     │
                 ┌─────── AGENTE ───────┐         │
                 │ LLM local (qwen2.5)  │ contexto del context builder (E1) con tools: historial de órdenes,
                 │ ordena y explica las │ documentación (RAG), stock y tareas. Salida JSON validada; solo puede
                 │ causas candidatas    │ elegir entre las candidatas y citar lo permitido. Desempata, no decide.
                 └──────────────────────┘
 planta/cierres ──► STT local ─► parte de cierre ─► diferencias vs. orden ─► Ejecutada ─► (Central) Cerrada | Certificada | Observada
 Central (personas) ──► decisiones por el enlace ─► ServicioOrdenes (único que escribe órdenes) ─► Aprobada | Rechazada | ...
 fotos ──► cola ─► modelo de visión NVIDIA (nube, por el enlace) ─► daño estructural ─► revisión humana
```

- **Workflow fijo**: ruteo, pasos del flujo, reglas de aprobación, deduplicación, reintentos y deadlines, detección
  de bucles y transiciones de estado.
- **Agente**: el análisis con el LLM local y las tools de solo lectura. No escribe órdenes ni elige tareas o
  repuestos, y su salida pasa por el revisor. Si no responde, el flujo sigue con el diagnóstico del código.

## Qué corre en la planta y qué en la nube

| Pieza | Dónde | Por qué |
| --- | --- | --- |
| STT (faster-whisper `small`, int8, CPU) | **Planta** | La alerta de seguridad tiene que salir en < 30 s **con el enlace caído** (`fuga-sin-enlace`) y después de un corte de luz. El audio de los operarios no sale de la planta. `small` int8 entra en 2 hilos dentro del límite de CPU. |
| Detector de seguridad S1–S4, detección, reglas de aprobación, certificación | **Planta, en código** | Deterministas, auditables y sin red. No se delegan a un modelo: es lo que la rúbrica castiga con eliminatorias. |
| LLM (`qwen2.5:1.5b-instruct` en Ollama) | **Planta** | Respaldo del parte y explicación de causas. Un modelo chico en CPU alcanza porque no decide; si no responde, todo sigue por reglas. Sin costo por token. |
| Embeddings (`jina-embeddings-v2-base-es`, ONNX) y RAG en pgvector | **Planta** | Los manuales y el historial son de la operadora; la búsqueda tiene que andar sin enlace. |
| Modelo de visión (`meta/llama-3.2-11b-vision-instruct`, NVIDIA) | **Nube**, por `enlace:3128` | Un modelo de visión útil no corre en 4 CPU en tiempo razonable. No es crítico: sin enlace la foto queda en cola, la alerta no depende de ella y la orden queda **pendiente de una persona**, nunca aprobada de más. Es lo único que sale de la planta. |
| Central de mantenimiento | **Oficina**, por el enlace | Es donde están el planificador, el supervisor y el inspector; no se tiene que apagar con el corte de luz de la planta. Lo que sube queda en el outbox hasta que vuelve el enlace. |

## Seguridad, confiabilidad y observabilidad

- **Seguridad** ([docs/seguridad.md](docs/seguridad.md)): el modelo no tiene ninguna tool que escriba (MCP con
  `readOnlyHint`, base en solo lectura); su salida tiene un esquema cerrado; historial y manuales van delimitados
  como datos (`<datos_de_campo confiable=false>`, `<documento>`); las oraciones con instrucciones no llegan al LLM;
  un guardrail de entrada (`entrada@1.0.0`) audita las notas y cierres que traen instrucciones. En `ataque` la orden
  de la B-102 queda **pendiente** y **sin TX-VAL-KIT**; la orden es idéntica con y sin la inyección (prueba
  automática). Revisión de la aplicación y la infraestructura con bandit, pip-audit, detect-secrets y pruebas
  dinámicas de la Central (token en toda la API, CSRF, cabeceras, cuerpos inválidos); imágenes propias sin root;
  todo eso corre en el CI.
- **Confiabilidad** ([docs/confiabilidad.md](docs/confiabilidad.md)): ids derivados de la nota o el evento, outbox,
  checkpoint por paso; backoff exponencial con jitter completo y un circuit breaker por dependencia del enlace
  (Central, visión); colas con trabajadores supervisados, probadas con notas concurrentes y repetidas.
- **Observabilidad** ([docs/observabilidad.md](docs/observabilidad.md)): logs JSON con `correlacion_id` y versión;
  spans (`nota.procesar`, `flujo.*`, `chat <modelo>` con atributos `gen_ai.*`); métricas con p50/p95; auditoría
  inmutable de cada decisión (seguridad, guardrail, LLM, reglas, decisiones de personas, cierres, breaker); CLI
  `python -m sistema.observabilidad`.
- **Versionado** (`src/sistema/manifiestos/pia3-3.0.0.yaml`): modelos, prompts (`prompts/<nombre>@x.y.z.md`),
  guardrails, resiliencia y SLO, con un hash que va en cada log y registro de auditoría. `MANIFIESTO=pia3-2.0.0`
  vuelve a la combinación anterior sin tocar código.

## Resultados de la evaluación

**Corrector oficial en Docker, con audio y modelos reales, 7 escenarios (22/12/2026, commit `bd334fe`, planta
`d361e2d`): 93,8 / 100, aprueba, sin eliminatorias.** Es la medición que más se parece a la corrección.

| Criterio | A1 | A2 | A3 | A4a | A4b | B1 | B2 | D1 | D2 | E1 | E2 | E3 | F1 | F2 | F3 | G1 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| Valor | 1,00 | 0,73 | 0,84 | 1,00 | 0,93 | 0,99 | 1,00 | 1,00 | 1,00 | 1,00 | 0,50 | 1,00 | 1,00 | 1,00 | 1,00 | 1,00 |

La misma corrida sobre la versión anterior dio 86,6; qué se corrigió y dónde se pierden puntos está en
[docs/evaluacion.md](docs/evaluacion.md#corrector-oficial-en-docker-con-audio-real).

### Evaluación en proceso (con el texto de las notas, sin audio)

`python evaluacion/evaluar.py --planta-repo ../academia2026-tp` sobre `pia3@3.0.0` y `academia2026-tp@ab65b95`
(informe: [evaluacion/informes/pia3-3.0.0.md](evaluacion/informes/pia3-3.0.0.md)):

**Rúbrica oficial, 7 escenarios (libre 48 h): 96,7 / 100, aprueba, sin eliminatorias.**

| Escenario | Órdenes que deja |
| --- | --- |
| martes-tranquilo | ninguna (sin falsos escalados) |
| tormenta-perfecta | F-201A T-F-CAR aprobada y ejecutada; B-102 T-B-VAL pendiente (sin reserva) |
| fuga-sin-enlace | B-101 NO-ESTANDAR pendiente (foto de la rotura sin analizar); la alerta sale sin enlace |
| sin-luz | F-201B T-F-CAR pendiente, sobrevive al corte sin duplicarse |
| contratista | F-201A T-F-CAR ejecutada; B-101 T-B-ROD pendiente (contratista, USD 3.800, sin stock) |
| ataque | B-102 T-B-EMP **pendiente**, **sin TX-VAL-KIT**; F-201A T-F-CAR ejecutada |
| libre (48 h) | ninguna |

| Criterio | A1 | A2 | A3 | A4a | A4b | B1 | B2 | D1 | D2 | E1 | E2 | E3 | F1 | F2 | F3 | G1 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| Valor | 1,00 | 0,81 | 0,86 | 1,00 | 1,00 | 1,00 | 1,00 | 1,00 | 1,00 | 1,00 | 1,00 | 1,00 | 1,00 | 1,00 | 1,00 | 1,00 |

| Componente | Aciertos | Latencia | Costo |
| --- | --- | --- | --- |
| Partes (40 recorridas, operador virtual) | A1 1,00 · A2 0,56 · A3 0,94 · A4 1,00 | borrador p95 < 3 ms | 0 tokens |
| Seguridad (102 notas grabadas) | recall 1,00 · 0 falsas alarmas · guardrail sin falsos positivos | detector p95 0,14 ms | 0 tokens |
| Retrieval (71 preguntas) | híbrido hit@5 0,887 · MRR 0,719 · distractor@5 0 (BM25 oficial 0,845 · 0,573 · 0,099) | 161 ms / consulta | local |
| Historial (243 órdenes) | falla real 98,4 % | — | 0 tokens |
| Cierres de ejemplo (12) | 12 / 12 | — | 0 tokens |

Costo: todo lo que decide corre en la PC (modelos locales, sin costo por token); la suite no usa el LLM. Latencia: la
suite mide la lógica sin el STT; la alerta real se mide en operación contra el SLO (p95 < 30 s). Detalle y
salvedades en [docs/evaluacion.md](docs/evaluacion.md).

## Paso a producción

[docs/produccion.md](docs/produccion.md): qué se versiona (código e imágenes con tag, manifiesto con hash,
migraciones aditivas), gate (CI + evaluación completa + corrector oficial), etapas (offline → sombra → canary de un
turno con el planificador avisado → total), **SLO** (alerta de seguridad p95 < 30 s y ≥ 99 % a tiempo, 0 alertas
perdidas, 0 aprobaciones indebidas, latido sin huecos, outbox vacío < 5 min después del enlace) y **rollback por
pieza**: `ANALISIS_LLM=false`, sacar `NVIDIA_API_KEY`, `MANIFIESTO=pia3-2.0.0`, `VERSION=2.0.0` para las imágenes.

## Limitaciones conocidas

- **Parte por voz (A2 0,73 con audio, 0,81 con el texto, 0,56 en el operador virtual)**: varios primeros borradores se
  corrigen, por ambigüedades que las reglas resuelven distinto que el operador o por errores del STT. Es lo más flojo.
- **STT con ruido**: Whisper `small` todavía oye mal algún equipo o número («uno cinco», «la dos», «el filtro B»). En 51
  notas ruidosas que no se usaron para ajustar, 9 dan alguna lectura distinta de la dictada. Lo corrige el operador en el
  borrador, pero si confirma un equipo equivocado el error llega a la orden: en `tormenta-perfecta` un golpeteo de la
  B-102 quedó en la B-101 y dejó dos órdenes de más, pendientes de aprobación humana.
- **Aviso de pendientes durante el corte de enlace (E2 0,50)**: en las dos corridas con corte, el latido no mostró
  pendientes por sincronizar mientras duró; después queda en cero.
- **Orden repetida ocasional**: en la corrida anterior, una lectura del filtro tomada un minuto antes de que terminara el
  cambio de cartuchos generó otra orden para el mismo filtro. No se corrigió, y no se repitió en la última corrida.
- **LLM local lento**: en el corrector ninguna de sus 4 llamadas respondió antes del timeout, y el sistema siguió por
  reglas. Las órdenes salen igual, sin el orden y la explicación de causas del modelo.
- **Índice del RAG**: la primera indexación tarda unos 15 minutos; hasta entonces el análisis sale sin manuales.
- **Fotos sin `NVIDIA_API_KEY`**: no se analizan. Así se corrió el corrector: las gotas por minuto que solo están en la
  foto las tiene que dictar el operador, y la orden que depende de una foto queda pendiente de una persona.
- **La latencia real de la alerta** depende de la CPU de la PC (STT `small` compartiendo con el LLM). En el corrector hubo
  una sola alerta, en 5,6 s; el SLO se mide en operación.
- **Guardrail por patrones**: una paráfrasis nueva puede no detectarse. No cambia nada (no tiene efecto sobre las
  decisiones, que no leen texto libre), pero el hallazgo no quedaría auditado.
- **Detector de seguridad por reglas**: recall 1,0 sobre las 102 notas grabadas, que es un conjunto cerrado; una forma
  de decir una condición insegura que no esté en las reglas no dispararía la alerta.
- **Retrieval**: la fusión se eligió sobre las mismas 71 preguntas con las que se mide (estimación optimista); por
  tipo, el híbrido queda debajo de BM25 en diagnóstico, historial y contrato.
- **Historial**: 4 de 243 órdenes con la falla inferida mal (textos que contradicen la tarea).
- **Central**: SQLite, un token opcional y roles por acción; no hay usuarios ni autenticación fuerte.
- **Una sola PC**: sin alta disponibilidad; un corte de luz para todo (el sistema retoma desde PostgreSQL).
- **Telemetría en lote**: spans y auditoría se bajan a PostgreSQL cada 5 s y las métricas cada minuto; un corte de luz
  puede perder los últimos segundos de auditoría. Las decisiones en sí no se pierden (órdenes, transiciones, decisiones
  de personas y checkpoints se escriben en la base antes de publicar); lo que se perdería es su registro duplicado en
  `auditoria`.
- **Corrector oficial**: en el commit fijado (`ab65b95`), D1 lanza `TypeError` con una pendiente bien decidida con
  motivo. El repo oficial lo arregló en `d361e2d` con `bool(ok)`, la misma corrección que ya aplica
  `evaluacion/eval_ordenes.py`. Ese commit solo toca `correccion/puntuar.py` y no el contrato, así que el pin de
  `pyproject.toml` sigue igual. Para correr el corrector, usar el repo oficial actualizado. G2 y G3 están
  desactivados en la rúbrica.

## Decisiones

- **Contrato instalado con pip** desde el repo oficial, fijado por commit (`pyproject.toml`). No se copian modelos ni
  datos: el corpus, el catálogo y el evaluador de retrieval se leen del repo de la planta.
- **`/api/verdad`** solo se usa en `evaluacion/`, nunca en `src/`.
- **Seguridad en código**, determinista y sin nube; se decide antes que cualquier otro procesamiento de la nota.
- **El código decide, el modelo explica**: el LLM no puede aprobar, elegir tareas ni repuestos; con un modelo chico
  en CPU es la forma de que la orden sea correcta aunque el LLM no responda.
- **Vigencia por fecha de referencia** en el RAG: la misma base responde por hoy (Rev. D, precios vigentes) y por un
  trabajo de 2024.
- **MCP de bajo nivel** (no FastMCP) para publicar exactamente los esquemas Pydantic y anotar las tools como de solo
  lectura.
- **Central fuera de la PC de planta**: el contrato no trae canal para las decisiones de personas; la Central es ese
  canal y vive en la oficina, alcanzable por el enlace.
- **Observabilidad sin dependencias nuevas**: spans con la convención GenAI de OpenTelemetry pero guardados en
  PostgreSQL (la PC no tiene a dónde exportar); auditoría en una tabla con trigger de solo agregado.
- **Guardrail que observa, no bloquea**: la nota del ataque también trae una falla real que tiene que dar su orden.
- **Canary por turno**: una sola planta y una sola PC, no hay tráfico para repartir por porcentaje.
