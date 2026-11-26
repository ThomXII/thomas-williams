# Del evento a la orden: workflow, reglas, aprobación humana y cierre (Entrega 2)

## Qué es workflow fijo y qué es agente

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

- **Workflow fijo**: el ruteo, los pasos del flujo, las reglas de aprobación, la deduplicación, los reintentos y
  deadlines, la detección de bucles y las transiciones de estado. Todo código determinista y probado.
- **Agente**: el paso de análisis con el LLM local, que recibe el contexto armado con las tools (MCP/Ejecutor) y
  explica las causas. No escribe órdenes, no elige tareas fuera de la lista ni repuestos, y su salida pasa por el
  revisor. Si no está, el flujo sigue con el diagnóstico del código.

## Ruteo por tipo de mensaje

`procesamiento/ruteo.py` documenta la tabla: seguridad, parte, respuesta del operador, sensor, cierre, energía y los
eventos que entran al workflow (Escalado por sensor o parte, AlertaSeguridad S1/S3 sobre un equipo).

## Análisis (`ordenes/analisis.py`, `dominio/diagnostico.py`, `dominio/historial_fallas.py`)

- **Evidencia**: parte confirmado (lecturas y observaciones del operador), tendencia de los sensores, fotos ya
  analizadas, estado de los otros equipos (filtros y tanque para la cavitación) y la evidencia de los escalados de
  las últimas 24 h del mismo equipo (después del último trabajo hecho).
- **Manuales**: el catálogo de fallas del MBP-4 (cap. 6), la guía por síntoma (cap. 7) y las tablas de fallas de los
  fabricantes (TX350-D cap. 8, FC48-3 cap. 8). Cada causa lleva sus citas.
- **Historial** (`historial_ordenes`, texto libre con abreviaturas): acople que vuelve después de cambiar válvulas
  (B-101), émbolo rayado (B-103), válvulas gastadas en dos bombas en pocos días (cartucho roto en el F-201B), cavitación
  que era el filtro primario (B-102) y consumo de aceite por el retén del piñón (B-102).
- **Causas en orden** con evidencia y lo que falta para confirmarlas. Si la evidencia no alcanza (puntaje bajo o dos
  causas parejas que piden tareas distintas), la acción es una inspección: I-VIB para vibración y rodamientos, I-VAL
  para el extremo hidráulico.
- **Casos especiales**: F09 (cavitación) → la orden va al filtro (o se informa el tanque bajo), nunca a la bomba;
  F10 (sensor con deriva) → no exige orden.
- **Colmatación acelerada** (`dominio/tendencia_filtros.py`): la ΔP corregida por caudal (FC48-3 §7.1) sube varias
  veces más rápido que la vida típica y llega al valor de cambio antes de que pueda llegar un pedido del central
  (FC48-3 §7.3, MBP-4 §14.1). Es lo que escala `sin-luz` antes del corte, sin esperar la alarma de 1,5.

## OrdenSistema completa

Tareas del catálogo o `NO-ESTANDAR`; `detiene_equipo`; `reduce_inyeccion` según el estado de marcha real de las
bombas en ese momento (`/api/estado`: solo `bombas[].estado`, la señal del control; nunca las fallas); `ejecutor`;
repuestos con cantidad (y, en la Central, almacén donde hay disponibilidad —yacimiento o central— y costo unitario);
`evento_ids`. El stock disponible descuenta lo reservado por otras órdenes abiertas y lo consumido por los cierres.

## Reglas (`dominio/ordenes.py`)

Función pura con las cinco reglas del MBP-4 §12.3 más la revisión humana (daño estructural, fotos de una condición
insegura sin analizar, tarea repetida muchas veces). Cada Pendiente lleva su motivo. Es la única forma de que una
orden quede Aprobada sin una persona: `ServicioOrdenes` es el único que escribe órdenes, y la base impone la máquina
de estados con un trigger.

## Durabilidad

- `flujos` es el checkpoint (id = correlation ID). Si la PC se apaga de golpe, al volver cada flujo sigue desde su
  último paso guardado; si murió entre crear la orden y decidirla, se busca por correlación y se decide esa misma.
- Una orden pendiente sigue pendiente con el mismo id: nada vuelve a Borrador (código y trigger), los eventos nuevos
  del mismo equipo se suman a ella y no se abre otra igual.
- Reintentos con espera exponencial, deadline del flujo (después sigue sin LLM ni fotos), tope de pasos por flujo,
  tope de escalados por equipo, no reabrir lo que el planificador acaba de rechazar.

## Central de mantenimiento (`central/`)

Fuera de la PC de planta (no se apaga con el corte de luz), en `planta-control`, `http://localhost:8200`:

- Planificador: aprobar o rechazar (con motivo) las pendientes. Supervisor: cerrar el trabajo propio ejecutado.
  Inspector: certificar (emite el habilita `HAB-AAAA-NNNN` con el monto calculado) u observar (con motivo).
- Web, API JSON y CLI (`python -m sistema.central.cli listar | aprobar OT-SIS-0002 --quien ... --motivo ...`).
- La planta sube el estado de las órdenes (outbox) y baja las decisiones cada 5 s **por el enlace**. Sin enlace,
  `pendientes_sincronizar` crece en el latido y las decisiones esperan; al volver se sincroniza en orden.

## Multimodal (`ordenes/fotos.py`)

Las fotos de cada escalado o alerta se encolan; un trabajador las manda al modelo de visión de NVIDIA (lista cerrada
en `MODELOS_VISION_AUTORIZADOS`) cuando hay enlace. Responde categoría (empaquetadura, correas, acople, manómetro,
filtro, línea de descarga), daño estructural y severidad, en JSON validado. Sin enlace la foto queda en cola; la
alerta y la detección no dependen de ella. Si una foto con daño estructural se analiza después de decidir, queda
anotada en la orden para el planificador.

## Cierre y certificación (`ordenes/cierres.py`, `dominio/cierre.py`, `dominio/certificacion.py`)

- `planta/cierres` → STT local → parte de cierre (tareas, repuestos, horas, "probé a ciento diez kilos, sin pérdida").
- Diferencias: tareas pedidas contra hechas, repuestos reservados contra usados, horas imposibles (desde la
  aprobación hasta el cierre y la duración de catálogo) y prueba. La orden pasa a **Ejecutada**.
- Propio: el supervisor la deja **Cerrada**. Contratista: el inspector la deja **Certificada** (habilita y monto) u
  **Observada** con motivo. El monto sale de la orden y de la lista de precios de CT-SVP-2025 vigente a la fecha de
  inicio, nunca del cierre; está validado contra los doce casos de `cierres_ejemplo.json` (movilización mal cobrada,
  recargo de horas extra, lista de precios vieja, repuestos no autorizados, horas de más).
