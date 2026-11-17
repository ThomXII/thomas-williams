# Tools de solo lectura y servidor MCP · Entrega 1

Código en `src/sistema/herramientas/` (tools y ejecutor) y `src/sistema/mcp_datos/` (servidor). Pruebas en
`tests/test_herramientas.py`, `tests/test_mcp_datos.py` y `tests/integracion/test_rag_postgres.py`.

## Las tools

| Tool | Familia | Fuente | Qué devuelve | Timeout · intentos |
| --- | --- | --- | --- | --- |
| `equipos_planta` | Equipos de planta | API `GET /api/planta` | equipos, nombres informales, fabricante, modelo, manómetro local, rol inicial, sensores con alarma alta/baja y disparo | 10 s · 3 |
| `historial_sensor` | Historial de sensores | API historiador; respaldo `lecturas_sensor` (MQTT) | muestras entre dos fechas (≤ 45 días), agregadas si son muchas (promedio, mín., máx.), resumen con pendiente por hora y muestras sobre cada límite | 20 s · 3 |
| `historial_ordenes` | Historial de órdenes | API `GET /api/historial-ordenes` | órdenes filtradas por equipo, fechas, tarea, código de falla o palabras del texto de campo (entiende `cbio`, `empaq`, `c/`…), con cita y conteos por tarea y falla | 15 s · 3 |
| `inventario` | Inventario, stock y materiales | PostgreSQL | repuestos con costo, stock en yacimiento y central, demoras de reposición (MBP-4 §14.1) y lista de materiales por equipo; informa los códigos que no existen | 5 s · 3 |
| `catalogo_tareas` | Catálogo de tareas | PostgreSQL | tareas estándar y no estándar con horas, si detienen, ejecutor, repuestos y costo de repuestos por equipo | 5 s · 3 |
| `buscar_documentos` | Búsqueda documental | PostgreSQL + pgvector | fragmentos con cita, revisión, página y sha256, filtrados por vigencia y aplicabilidad ([rag.md](rag.md)) | 30 s · 2 |
| `verificar_cita` | Búsqueda documental | PostgreSQL | si la cita existe, contiene el extracto, vale a la fecha y aplica al equipo | 10 s · 3 |

El catálogo de materiales y tareas se carga en PostgreSQL desde `datos/materiales.yaml` del repo oficial con
`python -m sistema.ingesta` (tablas de `006_catalogo.sql`); es el stock de referencia del archivo. Las reservas y los
consumos de las órdenes son de la Entrega 2.

## Esquemas estrictos

- Entrada y salida de cada tool son modelos Pydantic con `extra="forbid"` y `strict=True` (una sola base,
  `rag.modelos.Estricto`). El JSON Schema que se publica tiene `additionalProperties: false` en todos los objetos
  (lo verifica `test_esquemas_estrictos_sin_propiedades_extra`).
- La entrada se valida en **modo JSON estricto**: `"5"` no es un entero, `1` no es un booleano, las fechas van en
  ISO 8601 y las de sensores **con zona horaria** (reloj de la planta).
- Validaciones de dominio: TAG de la planta (`B-101`…`FT-401`, `PLANTA`), variables de sensor conocidas, códigos de
  tarea, repuesto y falla con su formato, `hasta > desde`, ventana de sensores ≤ 45 días (lo que guarda el
  historiador), límites de cantidad (`k` ≤ 20, `limite` ≤ 100, `max_puntos` ≤ 1000).
- Una entrada inválida no llega a la fuente: vuelve `entrada_invalida` con el campo y el motivo, sin reintentos.

## Solo lectura: quién lo garantiza

- **PostgreSQL**: las tools usan un pool propio (`persistencia/lectura.py`) cuyas conexiones arrancan con
  `default_transaction_read_only=on` y `statement_timeout` (5 s por defecto). Un INSERT por esa conexión falla con
  `ReadOnlySqlTransaction` y una consulta colgada se corta (`test_tools_con_conexion_de_solo_lectura...`).
- **API de la planta**: el cliente (`ApiPlanta`) solo tiene métodos GET y no pasa por el proxy del enlace
  (`trust_env=False`). `test_por_la_api_de_la_planta_solo_salen_get` intercepta el HTTP y comprueba que todos los
  pedidos de las tools son GET.
- **MCP**: cada tool se publica con `readOnlyHint=true`, `destructiveHint=false`, `idempotentHint=true`.
- Lo único que escribe el servicio es su propio registro de auditoría (`intentos`), por un pool aparte.

## Timeouts, reintentos y errores

`Ejecutor.ejecutar` (`herramientas/base.py`) es el único camino para llamar una tool:

- Timeout **por intento** (tabla de arriba) y reintentos con espera exponencial (0,2 s → 2 s) **solo** ante fallas
  transitorias: red, HTTP 5xx, base caída, timeout. Un 4xx, un bug o un error esperado (`no_encontrado`) no se
  reintenta. Los reintentos viven en un solo lugar: el cliente HTTP de las tools se crea con `intentos=1`.
- Resultado uniforme: `ok`, `datos` (validados contra el esquema de salida) o `error` con tipo (`entrada_invalida`,
  `herramienta_desconocida`, `no_encontrado`, `sin_datos`, `timeout`, `no_disponible`, `error_interno`), cantidad de
  intentos y duración.
- `historial_sensor` reintenta el historiador y, si sigue sin responder, contesta con las lecturas que llegaron por
  MQTT (`fuente: lecturas_locales`), y lo dice.
- Cada llamada queda en `intentos` (tool, origen, entrada, salida o su resumen, error, intentos, duración). Si la
  memoria no está disponible, la tool responde igual.

## Servidor MCP `mcp-datos`

Servidor MCP de bajo nivel del SDK oficial (`mcp`), para publicar exactamente los esquemas Pydantic y las
anotaciones. Expone las siete tools.

- **En la planta**: servicio `mcp-datos` del `docker-compose.yml`, streamable HTTP sin estado en
  `http://mcp-datos:8000/mcp` (solo `planta-lan`, sin puertos publicados), `GET /salud` para el healthcheck,
  protección contra DNS rebinding (hosts permitidos) y token opcional (`MCP_TOKEN` → `Authorization: Bearer`).
  0,5 CPU y 1,5 GB: con él, el compose suma 4 CPU y 7,75 GB (lo controla `tests/test_compose.py`). Al arrancar corre
  la ingesta (idempotente) y precalienta el modelo de embeddings.
- **Local**: `python -m sistema.mcp_datos --transporte stdio` (por ejemplo, para Claude Code o el MCP Inspector):

  ```bash
  claude mcp add pia3-datos -e DATABASE_URL=postgresql://... -e PLANTA_URL=http://localhost:8100 \
      -- python -m sistema.mcp_datos --transporte stdio
  ```

Verificado el 2026-11-16 con la imagen construida (`docker build -f docker/mcp.Dockerfile`) contra una base con el
corpus indexado y la API de la planta apagada, usando el cliente MCP oficial por streamable HTTP: sin token responde
401; con token lista las 7 tools (todas `readOnlyHint`); `buscar_documentos` devuelve citas de la Rev. D con página;
`verificar_cita` rechaza `TX350-C §3.2` por vigencia; `inventario` y `catalogo_tareas` responden desde PostgreSQL;
`equipos_planta` vuelve `no_disponible` después de 3 intentos; un argumento extra vuelve `entrada_invalida`; y las
seis llamadas quedaron en `intentos`. No se probó todavía con la planta oficial levantada en Docker.
