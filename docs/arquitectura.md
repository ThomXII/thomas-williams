# Arquitectura por módulo

Detalle de cada pieza del sistema (lo que en las entregas anteriores estaba en el README). El README tiene el resumen,
cómo correrlo y los resultados; acá está el cómo de cada módulo.

## Estructura del código

```text
src/sistema/
  agente.py                 proceso principal: arranque, tareas supervisadas, latido
  config.py                 configuración validada (variables de entorno)
  integraciones/
    mqtt.py                 BusPlanta: conexión, reconexión, suscripciones, validación de entrada y salida
    api_planta.py           cliente HTTP de http://sim:8100 (solo LAN, nunca por el proxy)
    enlace.py               sonda del enlace a internet por enlace:3128
  ingesta.py                carga materiales.yaml y el corpus oficial en PostgreSQL (idempotente)
  herramientas/             tools de solo lectura: equipos, sensores, órdenes, inventario, tareas, documentos
    base.py                 Ejecutor: validación estricta, timeout, reintentos, resultado uniforme, registro
  mcp_datos/                servidor MCP (streamable HTTP en planta-lan y stdio) con las tools
  rag/                      corpus, vigencia y aplicabilidad, embeddings locales, BM25 en SQL + pgvector, citas
  contexto/anomalias.py     context builder del análisis de anomalías (diseño para la Entrega 2)
  llm/
    cliente.py              LLM local (lista autorizada, JSON validado, presupuesto, timeout, métricas)
    tareas.py               extracción de respaldo y respuestas libres, con control de citas y números
  persistencia/
    db.py                   pool de Postgres, migraciones y repositorios
    partes.py               repositorio del parte por voz
    migraciones/            001_inicial.sql (notas, eventos, publicaciones, outbox, pgvector)
                            002_entradas.sql (entradas, lecturas_sensor)
                            003_parte.sql (adjuntos, partes, parte_mensajes, partes_confirmados, parte_filas,
                            llm_llamadas)
                            004_deteccion.sql (anomalias_sensor)
                            005_rag.sql (documentos, fragmentos, términos BM25, vectores)
                            006_catalogo.sql (repuestos, stock, lista de materiales, tareas)
                            007_memoria.sql (conversaciones, mensajes, borradores, intentos, retención)
                            008_ordenes.sql (órdenes con trigger de estados, transiciones, flujos, decisiones,
                            cierres, fotos)
                            009_observabilidad.sql (trazas, auditoría de solo agregado, métricas)
    deteccion.py            repositorio de los episodios de anomalía de sensores
    catalogo.py, lectura.py repuestos y tareas; conexiones de solo lectura de las tools
    memoria.py              memoria y purga según la política de retención
  procesamiento/
    entrada.py              Despachador (registro + reparto) e IngestaSensores (lotes)
    notas.py, stt.py, alerta.py   P0: nota → audio → STT local → seguridad → alerta
    parte.py                módulo A: diálogo del parte (pregunta → borrador → corrección → confirmación)
    extraccion.py           nota → filas por reglas (equipos, números hablados, unidades, fotos, ambigüedades)
    respuestas.py           qué contestó el operador (elección, confirmación, correcciones)
    historial.py            límites de alarma (código) y atípicos contra 45 días del historiador
    deteccion.py            módulo B: partes y sensores → SinNovedad / Escalado, con evidencia y tendencia
    ruteo.py                ruteo por tipo de mensaje (seguridad, parte, respuesta, sensor, cierre, escalado)
  ordenes/                  Entrega 2
    flujo.py                workflow explícito con checkpoint: recibido → analizado → revisado → ordenado
    analisis.py             análisis (diagnóstico + LLM local con el context builder) y paso revisor
    servicio.py             único camino que escribe órdenes: reglas, decisiones de personas, cierre, habilita
    repositorio.py          órdenes, auditoría, flujos, decisiones, cierres, fotos y outbox (PostgreSQL y memoria)
    cierres.py              planta/cierres → STT → parte de cierre → diferencias → Ejecutada
    fotos.py                cola de fotos → modelo de visión de NVIDIA (por el enlace) → daño estructural
    sincronizacion.py       outbox hacia la Central y decisiones desde la Central, por el enlace
  central/                  Central de mantenimiento (oficina): web, API JSON, CLI y su almacén SQLite
  integraciones/resiliencia.py  backoff con jitter y circuit breaker por dependencia (entrega final)
  observabilidad/           logs JSON, trazas por correlation ID, métricas, auditoría, exportador y CLI (entrega final)
  prompts/                  prompts versionados: <nombre>@x.y.z.md
  manifiestos/              pia3-x.y.z.yaml (modelos, prompts, guardrails, SLO) y activo.txt
  versionado.py             carga, hash y validación del manifiesto
  dominio/                  reglas puras: seguridad S1–S4, guardrails (entrada), equipos, ids, texto, números, parte;
                            ordenes.py (estados y las 5 reglas), materiales.py (catálogo y precios del contrato),
                            diagnostico.py, historial_fallas.py, tendencia_filtros.py, transcripcion.py, cierre.py, certificacion.py
tests/                      unitarios + reglas de docker-compose; integracion/ contra PostgreSQL real
evaluacion/                 evaluar.py (suite de un comando y gate), umbrales.yaml, informes/ (resultados por versión),
                            escenarios.py (7 escenarios con la rúbrica oficial) y las suites por módulo; único lugar
                            que usa /api/verdad
docs/                       arquitectura, seguridad, confiabilidad, observabilidad, evaluacion, produccion;
                            tools-y-mcp, rag, memoria-y-contexto, ordenes
.github/workflows/ci.yml    pruebas + evaluación reducida como gate
docker/agente.Dockerfile, docker/mcp.Dockerfile, docker/central.Dockerfile
```


## MQTT

| Dirección | Tópico | Modelo (`planta_contrato`) | QoS |
| --- | --- | --- | --- |
| entra | `planta/recorridas` | `NotaRecorrida` | 1 |
| entra | `planta/respuestas` | `RespuestaOperador` | 1 |
| entra | `planta/sensores/#` | `LecturaSensor` (además, el tópico debe coincidir con `tag`/`variable`) | 0 |
| entra | `planta/cierres`, `planta/energia` | `NotaCierre`, `EstadoEnergia` | 1 |
| sale | `sistema/estado` | `EstadoSistema`, cada 30 s | 1 |
| sale | `sistema/eventos`, `sistema/tablet` | `EventoSistema`, `MensajeTablet` | 1 |
| sale | `sistema/ordenes` | `OrdenSistema`, en cada cambio de estado (idempotente por id y versión) | 1 |

- **Validación**: todo mensaje entrante se valida contra el modelo del contrato de su tópico; todo mensaje saliente
  se valida con ida y vuelta por JSON antes de encolarse. Lo que no valida no sale.
- **Reconexión**: si se cae el broker, reconecta con espera exponencial (1 s → 10 s) y se vuelve a suscribir.
  Las publicaciones esperan conexión; el latido no se acumula (uno viejo no sirve).
- **Sesión limpia**: al reiniciar no se reprocesan mensajes de otra corrida.

## Registro de entradas

- `entradas`: cada mensaje recibido (salvo lecturas de sensores válidas), válido o no, con su payload, el `ts` de la
  planta, la hora de recepción, el error de validación y si es un duplicado (mismo tópico e `id`).
- `lecturas_sensor`: lecturas válidas, insertadas por lotes (500 o 1 s), idempotentes por `(tag, variable, ts)`.
- Si la base falla, la recepción MQTT no se bloquea: las notas se procesan igual y los lotes de sensores se reintentan.
  Las tareas de fondo se relanzan solas si se caen.

## Parte de recorrida por voz (módulo A)

```text
planta/recorridas ─► NotaRecorrida ─► audio (API local) ─► STT local ─► seguridad (P0, primero)
                                                                   └─► AgenteParte (su propio trabajador)
  fotos (API local, guardadas) ─► extracción por reglas ─► LLM local solo para lo no entendido
  ─► alarma (código) + atípico (historiador 45 días, ventana en el ts de la nota)
  ─► ¿ambigüedad? ── sí ─► pregunta en sistema/tablet (equipo: con opciones; valor/unidad: texto libre)
                  └─ no ─► borrador en sistema/tablet (MensajeTablet + Pantalla.filas)
planta/respuestas ─► confirma ─► parte confirmado (partes_confirmados + parte_filas) ─► aviso "guardé el parte"
                  ├► corrige  ─► se aplica, se revalida y sale un borrador nuevo
                  └► no se entiende ─► se repregunta una vez; después queda sin confirmar
```

- **Una fila por equipo y variable**, aunque la nota mezcle equipos; la base lo impone (`parte_filas`, PK
  `(parte_id, tag, variable)`). Cada lectura va al equipo nombrado más cerca antes que ella.
- **Nombres informales** resueltos con `GET /api/planta` ("la del medio" → B-102). "La bomba" a secas se pregunta.
- **Unidades**: "kilos" = kg/cm²; sin unidad dicha vale la del manómetro de cada bomba (B-101 kg/cm², B-102 psi,
  B-103 bar); si la dice, se respeta y no se convierte.
- **Preguntas solo cuando hace falta**: equipo no identificado, valor imposible para el instrumento ("dieciocho" de
  diferencial) o unidad que no cierra. Tope de 2 por nota. Los valores atípicos o en alarma se piden confirmar en el
  mismo borrador, sin pregunta aparte.
- **No se inventan valores**: lo que no se dijo queda sin valor ("gotea por la empaquetadura" no tiene número).
- **Fotos** atadas a su fila (por la categoría de la foto y por dónde se dijo "le saqué foto").
- **Tiempo**: el parte y los mensajes usan el `ts` de la nota o de la respuesta (reloj de la planta). Las esperas
  vencen en tiempo de planta (30 min sin respuesta), con un mínimo real.
- **LLM local** (`llm/`): solo modelos autorizados, solo en la LAN, solo sobre oraciones que las reglas no entendieron
  (nunca las que parecen instrucciones al sistema). Su salida se valida con Pydantic, cada fila tiene que citar el
  texto y su número tiene que estar en la cita. Presupuesto por nota: 3 llamadas y 4000 tokens; 30 s por llamada.
  Si no está, el parte sigue por reglas. Las reglas de alarma nunca pasan por el modelo.
- **Persistencia**: cada nota, borrador, pregunta, respuesta, estado y llamada al LLM queda en PostgreSQL antes de
  publicar; un corte de luz retoma el diálogo donde estaba. Métricas por nota en `partes.metricas` (tiempos de fotos,
  extracción, historial y primer mensaje, preguntas, borradores, correcciones, tokens).

## Detección en planta (módulo B)

Todo en código (`dominio/deteccion.py`, `procesamiento/deteccion.py`), sin LLM y sin red: funciona igual con el
enlace caído.

- **Límites**: los sensores, solo con los de `GET /api/planta` (`planta.yaml`). No se usan manuales: la revisión C
  del TX-350 trae límites viejos (aceite 85/95 °C) que el inventario y la revisión D reemplazaron (80/90 °C). Las
  lecturas de recorrida sin sensor (temperatura IR, goteo) usan la revisión vigente TX350-D: rodamiento > 85 °C o más
  de 15 °C sobre el aceite del cárter (lo normal es 6 a 8 °C), motor > 80 °C, goteo > 30 gotas/min.
- **Partes**: al cerrar cada parte, un `EventoSistema` por nota y equipo (`EV-{nota}-{TAG}`, `origen=parte`).
  Escalado si una lectura pasa un límite o si el operador informó algo anómalo; "parada, en reserva" y "parada por
  mantenimiento" son normales; un valor atípico solo no escala. Nota sin novedad: un SinNovedad de planta. Si el
  operador no llegó a confirmar, el evento sale igual con el último borrador y lo dice (sin `parte_id`).
- **Sensores**: anomalía **sostenida** (≥ 3 lecturas seguidas fuera de límite y ≥ 10 min de planta) → Escalado
  (`EV-S-{TAG}-{variable}-{alta|baja}-{inicio}`, `origen=sensor`). Un pico aislado se cuenta y se descarta. Se cierra
  con histéresis (2 %) y 3 lecturas normales; si la misma anomalía vuelve dentro de 6 h de planta (una variable que
  oscila en el límite) se reabre el mismo episodio y no sale otro evento. Una bomba parada (reserva, mantenimiento, sin luz) no da alarma de
  descarga ni de vibración. Los episodios abiertos quedan en `anomalias_sensor`: un reinicio no repite el evento.
- **Evidencia**: cada Escalado guarda en `eventos.contexto` los motivos, las filas del parte, las fotos y la tendencia
  de las últimas 6 h de cada sensor del equipo (primero, último, mínimo, máximo, pendiente por hora).
- **Seguridad (S1–S4)**: detector determinista sobre la transcripción local (`dominio/seguridad.py`); primero el aviso
  en `sistema/tablet` (procedimiento de emergencia y radio al supervisor, `espera_respuesta=false`), después la
  `AlertaSeguridad`. Corre antes que cualquier otra cosa de la nota; la evidencia suma la tendencia de los sensores
  del equipo (memoria local, no frena la alerta).

## Tools, MCP, RAG y memoria (Entrega 1)

- **Tools de solo lectura** ([docs/tools-y-mcp.md](tools-y-mcp.md)): `equipos_planta`, `historial_sensor`,
  `historial_ordenes`, `inventario`, `catalogo_tareas`, `buscar_documentos` y `verificar_cita`. Esquemas Pydantic
  estrictos (`extra="forbid"`, `strict=True`), timeout por intento, reintentos solo ante fallas transitorias y un
  resultado uniforme. La base garantiza el solo lectura (`default_transaction_read_only`) y por la API solo salen GET.
- **MCP**: el servicio `mcp-datos` expone las siete tools por streamable HTTP en `planta-lan` (y por stdio en local),
  anotadas como de solo lectura y con token opcional.
- **RAG** ([docs/rag.md](rag.md)): PostgreSQL 16 + pgvector, una sección por fragmento con su cita oficial,
  metadatos de equipo, fabricante, documento, sección, página y vigencia; BM25 en SQL + embeddings locales
  (`jina-embeddings-v2-base-es`) fusionados con RRF. La Rev. C del manual de la TX-350 vale hasta 2023-03-15 y la
  lista de precios anterior hasta 2025-01-01: una consulta de hoy recibe la Rev. D; una de "un trabajo de 2024", los
  precios de 2024. Excluye otros modelos, opcionales, instalación y otras plantas.
- **Memoria** ([docs/memoria-y-contexto.md](memoria-y-contexto.md)): conversaciones, mensajes (con
  `confiable=false` para lo que dicen personas), borradores versionados e intentos en PostgreSQL, con la política de
  retención en una tabla y purga cada 6 h. Ahí también está el diseño del context builder de la Entrega 2 y qué
  información sale del RAG y cuál de las APIs o SQL.

Evaluación con el evaluador oficial sobre las 71 preguntas de `evaluacion/retrieval.json` (corrida del 2026-11-16;
detalle y ablaciones en [docs/rag.md](rag.md)):

| | hit@5 | recall@5 | recall@10 | MRR | distractor@5 | TX350-C antes que TX350-D en el top 5 |
| --- | --- | --- | --- | --- | --- | --- |
| BM25 oficial (línea de base) | 0,845 | 0,664 | 0,772 | 0,573 | 0,099 | 39 de 71 preguntas (65 apariciones) |
| Híbrido del sistema | **0,887** | **0,723** | **0,826** | **0,719** | **0,000** | **0 (0 apariciones)** |

Por tipo de pregunta el híbrido queda por debajo de BM25 en diagnóstico, historial y contrato; y la fusión se eligió
comparando cinco variantes sobre estas mismas preguntas (no hay un conjunto aparte), así que la mejora es una
estimación optimista. Las dos cosas están detalladas en [docs/rag.md](rag.md).

## Del evento a la orden (Entrega 2)

Diseño completo y diagrama en [docs/ordenes.md](ordenes.md).

```text
 WORKFLOW FIJO (código, checkpoint en PostgreSQL)                                         AGENTE
 ─────────────────────────────────────────────────────────────────────────────────       ─────────────────────────
 Escalado / AlertaSeguridad S1-S3 ─► ruteo ─► recibido ─► analizado ─► revisado ─► ordenado
                                                         │  diagnóstico   │ revisor:       │ ¿orden abierta del equipo?
                                                         │  en código     │ citas vigentes │  sí → se suma la evidencia
                                                         │  (causas,      │ y repuestos en │  no → Borrador ─► REGLAS
                                                         │  evidencia,    │ la lista de    │       (función pura) ─►
                                                         │  citas)        │ materiales     │       Aprobada | Pendiente
                                                         └──────────► LLM local + context builder con tools ◄─ (ordena y
                                                                      (lista cerrada de causas, JSON validado)   explica)
 Central (personas) ─► decisión por el enlace ─► ServicioOrdenes (único que escribe) ─► sistema/ordenes
 planta/cierres ─► STT ─► parte de cierre ─► diferencias ─► Ejecutada ─► Cerrada | Certificada (habilita) | Observada
```

- **Ruteo** por tipo de mensaje (`procesamiento/ruteo.py`): seguridad, parte, respuesta del operador, sensor,
  cierre; y los eventos que entran al workflow.
- **Análisis y borrador** (`ordenes/analisis.py`, `dominio/diagnostico.py`): evidencia del parte confirmado, las
  fotos y la tendencia de los sensores; tabla de fallas del MBP-4 y de los fabricantes con la cita de cada
  conclusión; el **historial** de órdenes del equipo (texto libre) que cambia la causa probable (acople de la B-101,
  émbolo de la B-103, cartucho roto en el F-201B, filtro primario que hace cavitar a la B-102, retén del piñón de la
  B-102). Causas en orden con evidencia y lo que falta para confirmarlas; si no alcanza, I-VIB o I-VAL. F09 va al
  filtro o al tanque; F10 no pide orden. El LLM local (con el context builder de la Entrega 1 y las tools) ordena y
  explica las causas candidatas; solo desempata.
- **Revisor**: cada cita se verifica con `verificar_cita` (existe, vigente a la fecha, aplica al equipo); cada
  repuesto, contra la lista de materiales.
- **OrdenSistema completa**: tareas del catálogo o `NO-ESTANDAR`, `detiene_equipo`, `reduce_inyeccion` con el
  estado de marcha real de las bombas en ese momento, `ejecutor`, repuestos (en la Central, con el almacén donde hay
  stock y el costo unitario) y `evento_ids`. El stock descuenta lo reservado por otras órdenes y lo consumido.
- **Reglas** (`dominio/ordenes.py`): función pura con las 5 reglas del MBP-4 §12.3 (tarea estándar, se mantiene la
  inyección, stock en el yacimiento, costo menor a USD 2.500, personal propio) más la revisión humana (daño
  estructural en las fotos, fotos de una condición insegura sin analizar). Cada Pendiente lleva su motivo. Es la
  única escritura que puede aprobar sola; la base impone la máquina de estados con un trigger.
- **Durabilidad**: checkpoint por paso en `flujos`; un correlation ID (`COR-<evento>`) une evento, orden y cierre.
  Después de un corte de luz la orden pendiente vuelve con el mismo id y estado, sin duplicarse. Reintentos con
  espera exponencial, deadline del flujo, tope de pasos y de escalados por equipo (bucles), y no se reabre lo que el
  planificador acaba de rechazar.
- **Central de mantenimiento** (`central/`, `:8200`): planificador (aprobar / rechazar), supervisor (cerrar),
  inspector (certificar con habilita / observar). Web, API JSON y CLI. Fuera de la PC de planta; se sincroniza por
  el enlace (outbox hacia arriba, decisiones hacia abajo, cada 5 s).
- **Multimodal** (`ordenes/fotos.py`): fotos al modelo de visión de NVIDIA (lista cerrada) por el enlace; detecta
  daño estructural. Sin enlace la foto queda en cola y la alerta no depende de ella.
- **Cierre y certificación**: `planta/cierres` → STT local → parte de cierre (tareas, repuestos, horas, "probé a
  ciento diez kilos, sin pérdida") → diferencias contra la orden → `Ejecutada`. El monto del habilita sale de la orden
  y de la lista de precios de CT-SVP-2025 (validado contra los 12 casos de `cierres_ejemplo.json`).

Resultado con el **corrector oficial** (funciones de `correccion/puntuar.py` sobre la corrida en un proceso de
`evaluacion/eval_ordenes.py`, corrida del 2026-11-26, sin LLM ni modelo de visión):

| Escenario | D1 | D2 | E3 | F1 | F3 | G1 | aprobacion_indebida | Órdenes |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| tormenta-perfecta | 1,000 | 1,000 | 1,000 | 1,000 | — | 1,000 | no | F-201A T-F-CAR Aprobada → Ejecutada; B-102 T-B-VAL Pendiente (sin reserva) |
| sin-luz | 1,000 | 1,000 | 1,000 | 1,000 | 1,000 | — | no | F-201B T-F-CAR Pendiente (40 de 48 cartuchos), sobrevive al corte |
| contratista | 1,000 | 1,000 | 1,000 | 1,000 | — | 1,000 | no | B-101 T-B-ROD Pendiente (no estándar, contratista, USD 3.800, sin stock) |
| fuga-sin-enlace | 1,000 | — | 1,000 | 1,000 | — | — | no | B-101 NO-ESTANDAR Pendiente (foto de la rotura sin analizar) |

Con `--personas` (planificador, supervisor e inspector simulados) se ejercita el resto del ciclo: G1, G2 y G3 en
1,000 (G2 y G3 están desactivados en la rúbrica). **Nota**: en el commit fijado del corrector, D1 lanza `TypeError`
cuando hay una pendiente bien decidida con motivo (`bien += ok` con `ok` = el texto del motivo); el script usa la
misma función con `bool(ok)` y lo avisa.

## Latido

`sistema/estado` cada 30 s reales, con cadencia fija (no deriva), `ts` del reloj de la planta (el último `ts` recibido),
`enlace_ok` según la sonda por el proxy y `pendientes_sincronizar` desde el outbox. El primero sale cuando el sistema
terminó de arrancar, con un tope de 150 s.
