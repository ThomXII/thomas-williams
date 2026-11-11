# Sistema de planta PIA-3 · Academia Novit 2026

Sistema que corre en la PC de la planta de inyección PIA-3: escucha la planta por MQTT, registra todo lo que entra,
transcribe las notas de voz con un modelo local, detecta condiciones inseguras sin nube y publica eventos, mensajes
de tablet y su latido.

> Estado: **Entrega 1 · etapa 1** (infraestructura, MQTT, persistencia, registro de entradas, latido) más el P0 ya
> probado (STT local, detector de seguridad y alerta). El agente de voz (parte confirmado con el operador) y el RAG
> **todavía no** están: llegan en las próximas etapas.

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
  persistencia/
    db.py                   pool de Postgres, migraciones y repositorios
    migraciones/            001_inicial.sql (notas, eventos, publicaciones, outbox, pgvector)
                            002_entradas.sql (entradas, lecturas_sensor)
  procesamiento/
    entrada.py              Despachador (registro + reparto) e IngestaSensores (lotes)
    notas.py, stt.py, alerta.py   P0: nota → audio → STT local → seguridad → alerta
  dominio/                  reglas puras: seguridad S1–S4, equipos, ids, texto
tests/                      unitarios + reglas de docker-compose
evaluacion/                 suite contra la verdad de campo (único lugar que usa /api/verdad)
docker/agente.Dockerfile
```

## Qué corre y dónde

Todo corre en la PC de planta: servicios **solo** en `planta-lan`, con la etiqueta `academia.planta: pc`, salida a
internet únicamente por `enlace:3128`, y entre todos dentro de **4 CPU y 8 GB** (lo verifica `tests/test_compose.py`).

| Servicio | Qué hace | Límite |
| --- | --- | --- |
| `agente` | MQTT, registro de entradas, ingesta de sensores, STT local, seguridad, latido | 1,75 CPU · 2,25 GB |
| `db` | PostgreSQL 16 + pgvector | 0,5 CPU · 1 GB |
| **Total** | | **2,25 CPU · 3,25 GB** (quedan 1,75 CPU · 4,75 GB para el LLM local y MCP) |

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

## Decisiones

- **Contrato instalado con pip** desde el repo oficial, fijado por commit (`pyproject.toml`). No se copian modelos.
  `docs/contrato.md` apunta a `academia2026-planta`, que hoy no existe; se usa `academia2026-tp#subdirectory=contrato`.
- **Seguridad en código**, determinista y sin nube; se decide antes que cualquier otro procesamiento de la nota.
- **`/api/verdad`** solo se usa en `evaluacion/`, nunca en `src/`.
