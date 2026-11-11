-- Registro de lo que entra desde la planta (etapa 1 de la Entrega 1).

-- Cada mensaje recibido por MQTT (salvo las lecturas de sensores válidas, que van a lecturas_sensor por volumen),
-- válido o no, tal como llegó. Es el registro de auditoría de la entrada: nada se descarta en silencio.
CREATE TABLE IF NOT EXISTS entradas (
    id           bigserial PRIMARY KEY,
    topico       text NOT NULL,
    tipo         text NOT NULL,                  -- modelo del contrato esperado para el tópico
    mensaje_id   text,                           -- id del mensaje, si el modelo lo tiene
    ts_planta    timestamptz,                    -- reloj de la planta (ts del mensaje)
    valido       boolean NOT NULL,
    error        text,                           -- por qué no validó contra planta_contrato
    duplicado    boolean NOT NULL DEFAULT false, -- mismo tópico e id que una entrada válida anterior
    payload      jsonb NOT NULL,
    recibido_en  timestamptz NOT NULL            -- reloj de la máquina, al recibirlo
);
CREATE INDEX IF NOT EXISTS entradas_topico_idx ON entradas (topico, recibido_en DESC);
CREATE INDEX IF NOT EXISTS entradas_mensaje_idx ON entradas (topico, mensaje_id) WHERE mensaje_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS entradas_invalidas_idx ON entradas (recibido_en DESC) WHERE NOT valido;

-- Lecturas de sensores (planta/sensores/{tag}/{variable}), insertadas por lotes. Idempotentes por (tag, variable, ts).
CREATE TABLE IF NOT EXISTS lecturas_sensor (
    tag          text NOT NULL,
    variable     text NOT NULL,
    ts           timestamptz NOT NULL,           -- reloj de la planta
    valor        double precision,
    unidad       text NOT NULL,
    calidad      text NOT NULL CHECK (calidad IN ('buena', 'sin_dato')),
    recibido_en  timestamptz NOT NULL,
    PRIMARY KEY (tag, variable, ts)
);
CREATE INDEX IF NOT EXISTS lecturas_sensor_ts_idx ON lecturas_sensor (ts DESC);
