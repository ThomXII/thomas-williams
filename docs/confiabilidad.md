# Confiabilidad (entrega final, 5.2)

## Idempotencia: el mismo hecho, el mismo id

MQTT con QoS 1 entrega **al menos una vez**, y la planta puede cortar la luz en cualquier momento. Todo id de lo que
el sistema publica se deriva del hecho que lo originó (`dominio/ids.py`), nunca de un contador en memoria:

| Qué | Id | Deriva de |
| --- | --- | --- |
| Alerta de seguridad | `EV-<nota>-SEG` | la nota |
| Evento del parte | `EV-<nota>-<TAG>` | la nota y el equipo |
| Evento de sensor | `EV-S-<TAG>-<variable>-<alta\|baja>-<inicio>` | el episodio de anomalía |
| Mensajes de tablet | `MT-<nota>-SEG`, `-B<n>`, `-P<n>`, `-OK` | la nota y el paso del diálogo |
| Parte | `PARTE-<nota>` | la nota |
| Flujo de la orden y correlation ID | `COR-<evento>` | el evento |
| Publicación | `<tópico>\|<id>\|<variante>` (clave única del outbox) | el mensaje |

La orden (`OT-SIS-NNNN`, secuencia de PostgreSQL) se crea **una sola vez por flujo**: el flujo `COR-<evento>` guarda
su checkpoint y el id de la orden antes de publicar, así que un reintento o un reinicio retoma el mismo flujo y la
misma orden. Las inserciones son `ON CONFLICT DO NOTHING` sobre esos ids; una nota repetida no repite la alerta ni el
parte; un escalado repetido de un equipo con orden abierta suma evidencia a esa orden. Criterio **E3** de la rúbrica:
1,0 en los 7 escenarios (incluye `sin-luz`, que mata el proceso a mitad del flujo y lo vuelve a arrancar).

## Enlace: backoff y circuit breaker

`integraciones/resiliencia.py`, con el patrón de la clase 9:

- **Backoff exponencial con jitter completo**: espera = `aleatorio(0, min(tope, base · 2^intento))`. Flujo de órdenes:
  base 2 s, tope 60 s. Sincronización con la Central: base 5 s (el ciclo normal), tope 60 s. El jitter evita que todo
  reintente junto cuando vuelve el enlace.
- **Circuit breaker por dependencia** (`central`, `vision`): **cerrado** → 3 fallas transitorias seguidas → **abierto**
  (falla rápido, sin llamar, 15 s) → **semiabierto** (una sola prueba) → cerrado si anda, o abierto de nuevo con la
  espera duplicada (tope 5 min). Cada dependencia tiene el suyo: que se caiga NVIDIA no frena la Central.
- **Qué cuenta como falla**: transporte, timeout, 408 y 5xx. Un **429** se reintenta pero **no abre** el breaker (es
  cuota, no caída); un 4xx de cliente no se reintenta.
- **Qué no depende del enlace**: la alerta de seguridad, el parte, la detección, las reglas y el LLM local. Con el
  enlace caído, lo que tiene que subir queda en el **outbox** (PostgreSQL), el latido informa `enlace_ok=false` y
  `pendientes_sincronizar`, y al volver se sube todo una vez (idempotente del lado de la Central). Las fotos quedan en
  cola sin gastar intentos.

Cada cambio de estado del breaker queda en la métrica `breaker_estado{dependencia}` y en la auditoría
(`enlace.breaker`).

## Varias notas a la vez

- La recepción MQTT nunca espera al procesamiento: los manejadores solo encolan y la nota queda en PostgreSQL antes de
  procesarse (sobrevive a un corte).
- Cada etapa tiene su cola y su trabajador supervisado (notas, parte, órdenes, cierres, fotos): si una tarea se cae,
  se relanza; una nota que falla se reintenta hasta 3 veces sin frenar a las demás.
- En la PC hay un trabajador de notas porque el límite es la CPU (STT); el código no asume uno solo:
  `tests/test_concurrencia.py` corre **8 notas, cada una recibida dos veces, con 3 trabajadores** y verifica una alerta
  por nota insegura, una traza por nota (sin mezclar correlation IDs) y ningún duplicado; y **escalados concurrentes con
  un reinicio a mitad** sin órdenes duplicadas.
- El correlation ID va en `contextvars`: cada tarea asyncio tiene el suyo, aunque corran intercaladas.

## Pruebas

| Archivo | Qué cubre |
| --- | --- |
| `tests/test_resiliencia.py` | backoff acotado, clasificación de errores, estados del breaker y su espera creciente, 429 y 401 no abren, falla rápida, breakers independientes y auditados, Central con enlace caído y vuelta: el outbox sube una vez y la decisión no se aplica dos veces |
| `tests/test_concurrencia.py` | notas concurrentes y repetidas, escalados concurrentes con reinicio |
| `tests/integracion/test_ordenes_postgres.py` | trigger de estados, reservas y checkpoint contra PostgreSQL real |
| escenarios `sin-luz` y `fuga-sin-enlace` | corte de luz y enlace caído de punta a punta, con la rúbrica oficial |
