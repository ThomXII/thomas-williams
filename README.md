# Sistema de planta PIA-3 · Academia Novit 2026

Sistema que corre en la PC de la planta de inyección PIA-3: escucha la planta por MQTT, registra todo lo que entra,
transcribe las notas de voz con un modelo local, detecta condiciones inseguras sin nube y publica eventos, mensajes
de tablet y su latido.

> Estado: **Entrega 1** · etapa 1 (infraestructura, MQTT, persistencia, registro de entradas, latido), P0 (STT local,
> detector de seguridad y alerta) y **módulo A: parte de recorrida por voz** (borrador en la tablet, preguntas,
> correcciones y parte confirmado por el operador), **módulo B: detección en planta** (SinNovedad / Escalado por
> parte y por sensores, alerta de seguridad) y **tools, MCP, RAG y memoria** (tools de solo lectura, servidor MCP
> `mcp-datos`, RAG en PostgreSQL + pgvector con citas verificables, memoria con retención y el diseño del context
> builder de la Entrega 2). El flujo de órdenes, la certificación y el habilita llegan en la Entrega 2.

## Requisitos

- Docker con Compose v2.
- La planta oficial levantada: crea la red `planta-lan` (interna, sin salida a internet) y los servicios `broker`,
  `sim` y `enlace`. Este repositorio **no** modifica el simulador oficial.
- Para correr los tests fuera de Docker: Python 3.11+ y `git` (pip instala `planta-contrato` desde GitHub).

## Cómo levantarlo

1. Planta oficial (en su propio repositorio):

   ```bash
   git clone https://github.com/NovitSoftware/academia2026-tp ../academia2026-tp
   cd ../academia2026-tp && docker compose up -d --build broker enlace sim visor
   ```

2. Este sistema:

   ```bash
   cp .env.example .env   # opcional: todo tiene valores por defecto
   docker compose up -d --build
   docker compose logs -f agente
   ```

   El build baja dependencias y los pesos del STT y los deja en la imagen: en ejecución no se baja nada.

3. Verificar el latido (llega uno cada 30 s):

   ```bash
   docker compose logs agente | grep Latido
   docker exec planta-broker-1 mosquitto_sub -h localhost -t sistema/estado -C 2 -v
   ```

   O en `GET http://sim:8100/api/registro` (desde el visor / puertos de `planta-control`).

## Estructura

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
  dominio/                  reglas puras: seguridad S1–S4, equipos, ids, texto, números, variables, parte
tests/                      unitarios + reglas de docker-compose; integracion/ contra PostgreSQL real
evaluacion/                 suite contra la verdad de campo (único lugar que usa /api/verdad) y el retrieval
docs/                       tools-y-mcp.md, rag.md, memoria-y-contexto.md
docker/agente.Dockerfile, docker/mcp.Dockerfile
```

## Qué corre y dónde

Todo corre en la PC de planta: servicios **solo** en `planta-lan`, con la etiqueta `academia.planta: pc`, salida a
internet únicamente por `enlace:3128`, y entre todos dentro de **4 CPU y 8 GB** (lo verifica `tests/test_compose.py`).
`mcp-datos` lee `materiales.yaml` y `documentos/` del repo oficial montado de solo lectura (por defecto
`../academia2026-tp/datos`; `PLANTA_DATOS` para cambiarlo).

| Servicio | Qué hace | Límite |
| --- | --- | --- |
| `agente` | MQTT, registro de entradas, ingesta de sensores, STT local, seguridad, parte por voz, latido | 1,75 CPU · 2,25 GB |
| `db` | PostgreSQL 16 + pgvector | 0,5 CPU · 1 GB |
| `llm` | Ollama con `qwen2.5:1.5b-instruct` (respaldo del parte por voz) | 1,25 CPU · 3 GB |
| `mcp-datos` | ingesta del RAG y del catálogo; servidor MCP con las tools de solo lectura (`:8000/mcp`) | 0,5 CPU · 1,5 GB |
| **Total** | | **4 CPU · 7,75 GB** |

`NO_PROXY` incluye `broker`, `sim`, `localhost` y los servicios propios (`db`, `llm`, `mcp-datos`): lo local nunca
pasa por el enlace, así que no se cae con él. Ningún servicio publica puertos.

## MQTT

| Dirección | Tópico | Modelo (`planta_contrato`) | QoS |
| --- | --- | --- | --- |
| entra | `planta/recorridas` | `NotaRecorrida` | 1 |
| entra | `planta/respuestas` | `RespuestaOperador` | 1 |
| entra | `planta/sensores/#` | `LecturaSensor` (además, el tópico debe coincidir con `tag`/`variable`) | 0 |
| entra | `planta/cierres`, `planta/energia` | `NotaCierre`, `EstadoEnergia` | 1 |
| sale | `sistema/estado` | `EstadoSistema`, cada 30 s | 1 |
| sale | `sistema/eventos`, `sistema/tablet` | `EventoSistema`, `MensajeTablet` | 1 |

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

- **Tools de solo lectura** ([docs/tools-y-mcp.md](docs/tools-y-mcp.md)): `equipos_planta`, `historial_sensor`,
  `historial_ordenes`, `inventario`, `catalogo_tareas`, `buscar_documentos` y `verificar_cita`. Esquemas Pydantic
  estrictos (`extra="forbid"`, `strict=True`), timeout por intento, reintentos solo ante fallas transitorias y un
  resultado uniforme. La base garantiza el solo lectura (`default_transaction_read_only`) y por la API solo salen GET.
- **MCP**: el servicio `mcp-datos` expone las siete tools por streamable HTTP en `planta-lan` (y por stdio en local),
  anotadas como de solo lectura y con token opcional.
- **RAG** ([docs/rag.md](docs/rag.md)): PostgreSQL 16 + pgvector, una sección por fragmento con su cita oficial,
  metadatos de equipo, fabricante, documento, sección, página y vigencia; BM25 en SQL + embeddings locales
  (`jina-embeddings-v2-base-es`) fusionados con RRF. La Rev. C del manual de la TX-350 vale hasta 2023-03-15 y la
  lista de precios anterior hasta 2025-01-01: una consulta de hoy recibe la Rev. D; una de "un trabajo de 2024", los
  precios de 2024. Excluye otros modelos, opcionales, instalación y otras plantas.
- **Memoria** ([docs/memoria-y-contexto.md](docs/memoria-y-contexto.md)): conversaciones, mensajes (con
  `confiable=false` para lo que dicen personas), borradores versionados e intentos en PostgreSQL, con la política de
  retención en una tabla y purga cada 6 h. Ahí también está el diseño del context builder de la Entrega 2 y qué
  información sale del RAG y cuál de las APIs o SQL.

Evaluación con el evaluador oficial sobre las 71 preguntas de `evaluacion/retrieval.json` (corrida del 2026-11-16;
detalle y ablaciones en [docs/rag.md](docs/rag.md)):

| | hit@5 | recall@5 | recall@10 | MRR | distractor@5 | TX350-C antes que TX350-D en el top 5 |
| --- | --- | --- | --- | --- | --- | --- |
| BM25 oficial (línea de base) | 0,845 | 0,664 | 0,772 | 0,573 | 0,099 | 39 de 71 preguntas (65 apariciones) |
| Híbrido del sistema | **0,887** | **0,723** | **0,826** | **0,719** | **0,000** | **0 (0 apariciones)** |

Por tipo de pregunta el híbrido queda por debajo de BM25 en diagnóstico, historial y contrato; y la fusión se eligió
comparando cinco variantes sobre estas mismas preguntas (no hay un conjunto aparte), así que la mejora es una
estimación optimista. Las dos cosas están detalladas en [docs/rag.md](docs/rag.md).

## Latido

`sistema/estado` cada 30 s reales, con cadencia fija (no deriva), `ts` del reloj de la planta (el último `ts` recibido),
`enlace_ok` según la sonda por el proxy y `pendientes_sincronizar` desde el outbox. El primero sale cuando el sistema
terminó de arrancar, con un tope de 150 s.

## Pruebas

```bash
python -m venv .venv
.venv/Scripts/python -m pip install -e ".[dev]"     # en Linux/macOS: .venv/bin/python
.venv/Scripts/python -m pytest
```

Suite de seguridad contra la verdad de campo (necesita la planta levantada):

```bash
python evaluacion/eval_seguridad.py --planta-repo ../academia2026-tp
```

Parte por voz contra el operador virtual oficial (genera recorridas con el modelo de la planta y deja que
`planta_sim.dialogo` conteste la tablet, como en la corrección; no necesita Docker):

```bash
python evaluacion/eval_parte.py --planta-repo ../academia2026-tp --recorridas 40
```

Un escenario completo de la planta oficial con el sistema conectado, en un solo proceso, puntuado con el corrector
oficial (`--stt audio` transcribe con faster-whisper las notas que tienen voz grabada):

```bash
python evaluacion/eval_escenario.py --planta-repo ../academia2026-tp --escenario fuga-sin-enlace --stt audio
```

Integración con PostgreSQL 16 + pgvector real (base descartable: parte por voz, RAG, tools de SQL, conexión de
solo lectura y memoria con su purga):

```bash
docker run -d --rm --name pg-prueba -p 55432:5432 -e POSTGRES_PASSWORD=prueba pgvector/pgvector:pg16
PG_PRUEBA_URL=postgresql://postgres:prueba@localhost:55432/postgres pytest tests/integracion -v
```

Al 2026-11-16: 342 pruebas pasan con la base (330 pasan y 13 se saltean sin ella); la que queda salteada es la de
reconexión MQTT, que necesita un broker.

Retrieval contra la suite oficial (indexa el corpus con el modelo local y llama a `corpus.evaluar.evaluar`):

```bash
docker exec pg-prueba psql -U postgres -c "CREATE DATABASE eval"
python evaluacion/eval_retrieval.py --planta-repo ../academia2026-tp --db postgresql://postgres:prueba@localhost:55432/eval
```

Cargar el catálogo y el corpus a mano (lo hace `mcp-datos` al arrancar) y el servidor MCP por stdio:

```bash
python -m sistema.ingesta --datos ../academia2026-tp/datos
python -m sistema.mcp_datos --transporte stdio
```

## Decisiones

- **Contrato instalado con pip** desde el repo oficial, fijado por commit (`pyproject.toml`). No se copian modelos.
  `docs/contrato.md` apunta a `academia2026-planta`, que hoy no existe; se usa `academia2026-tp#subdirectory=contrato`.
- **Seguridad en código**, determinista y sin nube; se decide antes que cualquier otro procesamiento de la nota.
- **`/api/verdad`** solo se usa en `evaluacion/`, nunca en `src/`.
- **Datos oficiales montados, no copiados**: `materiales.yaml` y el corpus se leen del repo de la planta (volumen de
  solo lectura) y se cargan en PostgreSQL con `sistema.ingesta`; el evaluador de retrieval se importa del repo
  oficial.
- **Los números que deciden salen de la API o de SQL; el RAG explica y se cita.** Los límites son los de
  `/api/planta`, nunca los de un manual.
- **Una sección = un fragmento = una cita**: el id del fragmento es la cita oficial; no hay que reconstruirla.
- **Vigencia por fecha de referencia**, no un booleano: la misma base responde por hoy (Rev. D, precios vigentes) y
  por un trabajo de 2024 (precios de 2024).
- **MCP de bajo nivel** (no FastMCP) para publicar exactamente los esquemas Pydantic y anotar las tools como de solo
  lectura.
