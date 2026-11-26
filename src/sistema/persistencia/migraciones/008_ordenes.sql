-- Entrega 2: órdenes de trabajo, su auditoría, el checkpoint del workflow, decisiones humanas, cierres y fotos.
--
-- Un correlation ID une evento, orden y cierre: lo asigna el flujo del primer evento (`COR-<evento>`), lo hereda la
-- orden y lo llevan los cierres y las decisiones. Todo lo que tiene que sobrevivir a un apagón (la orden pendiente, el
-- paso en que quedó el análisis, una decisión recibida y no aplicada) está acá, no en memoria.

-- La colmatación acelerada de un filtro (tendencia de la ΔP corregida, FC48-3 §7.3) también es un episodio de sensor.
ALTER TABLE anomalias_sensor DROP CONSTRAINT IF EXISTS anomalias_sensor_sentido_check;
ALTER TABLE anomalias_sensor ADD CONSTRAINT anomalias_sensor_sentido_check
    CHECK (sentido IN ('alta', 'baja', 'tendencia'));

CREATE SEQUENCE IF NOT EXISTS ordenes_numero START 1;
CREATE SEQUENCE IF NOT EXISTS habilitas_numero START 1;

CREATE TABLE IF NOT EXISTS ordenes (
    id                  text PRIMARY KEY,
    correlacion_id      text NOT NULL UNIQUE,
    equipo              text NOT NULL,
    estado              text NOT NULL CHECK (estado IN ('Borrador', 'PendienteAprobacion', 'Aprobada', 'Rechazada',
                                                       'Ejecutada', 'Observada', 'Cerrada', 'Certificada')),
    tareas              jsonb NOT NULL,
    detiene_equipo      boolean NOT NULL,
    reduce_inyeccion    boolean NOT NULL,
    ejecutor            text NOT NULL,
    repuestos           jsonb NOT NULL DEFAULT '[]',    -- [{codigo, cantidad, almacen, costo_unitario_usd, stock_*}]
    costo_usd           numeric(12, 2) NOT NULL DEFAULT 0,
    motivo              text,
    habilita            text UNIQUE,
    monto_habilita_usd  numeric(12, 2),
    evento_ids          jsonb NOT NULL DEFAULT '[]',
    analisis            jsonb NOT NULL DEFAULT '{}',    -- causas, evidencia, citas, revisor, LLM
    decision            jsonb NOT NULL DEFAULT '{}',    -- reglas y estado de la planta con que se decidió
    cierre              jsonb,
    certificacion       jsonb,
    version             integer NOT NULL DEFAULT 1,
    ts                  timestamptz NOT NULL,           -- reloj de la planta del último cambio
    creada_ts           timestamptz NOT NULL,
    aprobada_ts         timestamptz,
    creada_en           timestamptz NOT NULL DEFAULT now(),
    actualizada_en      timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS ordenes_abiertas_idx ON ordenes (equipo)
    WHERE estado IN ('Borrador', 'PendienteAprobacion', 'Aprobada');

-- La base también impone la máquina de estados (dominio/ordenes.py): nada vuelve a Borrador, una Ejecutada no se
-- aprueba de nuevo, una Rechazada no se mueve.
CREATE OR REPLACE FUNCTION ordenes_transicion_valida() RETURNS trigger AS $$
BEGIN
    IF NEW.estado = OLD.estado THEN
        RETURN NEW;
    END IF;
    IF NOT (
        (OLD.estado = 'Borrador' AND NEW.estado IN ('PendienteAprobacion', 'Aprobada')) OR
        (OLD.estado = 'PendienteAprobacion' AND NEW.estado IN ('Aprobada', 'Rechazada')) OR
        (OLD.estado = 'Aprobada' AND NEW.estado = 'Ejecutada') OR
        (OLD.estado = 'Ejecutada' AND NEW.estado IN ('Cerrada', 'Certificada', 'Observada')) OR
        (OLD.estado = 'Observada' AND NEW.estado = 'Certificada')
    ) THEN
        RAISE EXCEPTION 'transición inválida de la orden %: % -> %', OLD.id, OLD.estado, NEW.estado
            USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS ordenes_transicion ON ordenes;
CREATE TRIGGER ordenes_transicion BEFORE UPDATE OF estado ON ordenes
    FOR EACH ROW EXECUTE FUNCTION ordenes_transicion_valida();

-- Auditoría: cada cambio de estado, quién lo hizo (reglas, planificador, supervisor, inspector, cierre) y por qué.
CREATE TABLE IF NOT EXISTS orden_transiciones (
    id          bigserial PRIMARY KEY,
    orden_id    text NOT NULL REFERENCES ordenes (id),
    de          text,
    a           text NOT NULL,
    version     integer NOT NULL,
    actor       text NOT NULL,
    motivo      text,
    ts          timestamptz NOT NULL,
    creado_en   timestamptz NOT NULL DEFAULT now(),
    UNIQUE (orden_id, version)
);

-- Checkpoint del workflow: un flujo por evento escalado, con el paso en que está. Al arrancar se retoman los que no
-- terminaron, desde su paso. `intentos`, `proximo_intento` y `deadline` son los reintentos y vencimientos.
CREATE TABLE IF NOT EXISTS flujos (
    id                text PRIMARY KEY,                -- correlation ID: COR-<evento>
    evento_id         text NOT NULL UNIQUE,
    equipo            text NOT NULL,
    tipo              text NOT NULL,                   -- ruta: sensor | parte | seguridad
    paso              text NOT NULL,                   -- recibido | analizado | revisado | ordenado | terminado
    estado            text NOT NULL DEFAULT 'en_curso'
                      CHECK (estado IN ('en_curso', 'esperando', 'terminado', 'descartado', 'error')),
    orden_id          text REFERENCES ordenes (id),
    intentos          integer NOT NULL DEFAULT 0,
    proximo_intento   timestamptz,
    deadline          timestamptz,
    datos             jsonb NOT NULL DEFAULT '{}',
    error             text,
    ts                timestamptz NOT NULL,            -- reloj de la planta del evento
    creado_en         timestamptz NOT NULL DEFAULT now(),
    actualizado_en    timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS flujos_pendientes_idx ON flujos (creado_en) WHERE estado IN ('en_curso', 'esperando');

-- Decisiones de personas (planificador, supervisor, inspector) que llegan de la Central. Idempotentes por id: una
-- decisión recibida dos veces se aplica una sola vez.
CREATE TABLE IF NOT EXISTS decisiones (
    id            text PRIMARY KEY,
    orden_id      text NOT NULL,
    accion        text NOT NULL CHECK (accion IN ('aprobar', 'rechazar', 'cerrar', 'certificar', 'observar')),
    rol           text NOT NULL,
    quien         text,
    motivo        text,
    estado        text NOT NULL DEFAULT 'recibida' CHECK (estado IN ('recibida', 'aplicada', 'rechazada')),
    resultado     text,
    recibida_en   timestamptz NOT NULL DEFAULT now(),
    aplicada_en   timestamptz
);

-- Cierres por voz (planta/cierres): transcripción, parte de cierre interpretado y diferencias contra la orden.
CREATE TABLE IF NOT EXISTS cierres (
    id              text PRIMARY KEY,
    orden_id        text NOT NULL,
    correlacion_id  text,
    ts              timestamptz NOT NULL,
    tecnico         text NOT NULL,
    empresa         text NOT NULL,
    audio_url       text,
    fotos           jsonb NOT NULL DEFAULT '[]',
    estado          text NOT NULL DEFAULT 'recibido' CHECK (estado IN ('recibido', 'procesado', 'error')),
    transcripcion   text,
    parte           jsonb,
    diferencias     jsonb,
    intentos        integer NOT NULL DEFAULT 0,
    error           text,
    recibido_en     timestamptz NOT NULL DEFAULT now(),
    actualizado_en  timestamptz NOT NULL DEFAULT now()
);

-- Cola del análisis de fotos con el modelo de visión (nube, por el enlace). Sin enlace quedan pendientes; la alerta y
-- la detección nunca las esperan.
CREATE TABLE IF NOT EXISTS fotos_analisis (
    url               text PRIMARY KEY,
    nota_id           text,
    equipo            text,
    estado            text NOT NULL DEFAULT 'pendiente'
                      CHECK (estado IN ('pendiente', 'procesada', 'error', 'sin_modelo')),
    modelo            text,
    categoria         text,
    dano_estructural  boolean,
    descripcion       text,
    respuesta         jsonb,
    intentos          integer NOT NULL DEFAULT 0,
    error             text,
    encolada_en       timestamptz NOT NULL DEFAULT now(),
    procesada_en      timestamptz
);
CREATE INDEX IF NOT EXISTS fotos_pendientes_idx ON fotos_analisis (encolada_en) WHERE estado = 'pendiente';
