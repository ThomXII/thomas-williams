-- Esquema inicial (P0): notas, eventos, publicaciones y outbox.
CREATE EXTENSION IF NOT EXISTS vector;

-- Cada nota de recorrida recibida, con su avance en el pipeline. Idempotente por id.
CREATE TABLE IF NOT EXISTS notas (
    id                  text PRIMARY KEY,
    ts                  timestamptz NOT NULL,          -- reloj de la planta, no el de la máquina
    recorrida_id        text NOT NULL,
    operador            text NOT NULL,
    audio_url           text,
    fotos               jsonb NOT NULL DEFAULT '[]',
    vivo                boolean NOT NULL DEFAULT false,
    estado              text NOT NULL DEFAULT 'recibida'
                        CHECK (estado IN ('recibida', 'transcripta', 'procesada', 'error')),
    transcripcion       text,
    stt_modelo          text,
    seguridad_codigo    text,                           -- S1..S4 o NULL
    seguridad_evidencia text,
    recibida_en         timestamptz NOT NULL DEFAULT now(),
    t_descarga_ms       integer,
    t_stt_ms            integer,
    t_alerta_ms         integer,                        -- desde que llegó la nota hasta encolar la alerta
    intentos            integer NOT NULL DEFAULT 0,
    error               text,
    actualizada_en      timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS notas_estado_idx ON notas (estado) WHERE estado IN ('recibida', 'transcripta');

-- Eventos decididos por el sistema (lo que sale por sistema/eventos), con su contexto.
CREATE TABLE IF NOT EXISTS eventos (
    id          text PRIMARY KEY,
    ts          timestamptz NOT NULL,
    tipo        text NOT NULL CHECK (tipo IN ('SinNovedad', 'Escalado', 'AlertaSeguridad')),
    equipo      text,
    origen      text NOT NULL CHECK (origen IN ('parte', 'sensor')),
    parte_id    text,
    nota_ids    jsonb NOT NULL DEFAULT '[]',
    resumen     text NOT NULL,
    contexto    jsonb NOT NULL DEFAULT '{}',
    creado_en   timestamptz NOT NULL DEFAULT now()
);

-- Todo lo que el sistema publica por MQTT. `clave` hace idempotente la publicación y permite reintentar
-- después de un reinicio lo que quedó encolado sin salir.
CREATE TABLE IF NOT EXISTS publicaciones (
    clave       text PRIMARY KEY,
    topico      text NOT NULL,
    mensaje_id  text,
    payload     jsonb NOT NULL,
    estado      text NOT NULL DEFAULT 'pendiente' CHECK (estado IN ('pendiente', 'enviada')),
    creada_en   timestamptz NOT NULL DEFAULT now(),
    enviada_en  timestamptz
);
CREATE INDEX IF NOT EXISTS publicaciones_pendientes_idx ON publicaciones (creada_en) WHERE estado = 'pendiente';

-- Lo que tiene que salir de la planta (nube, central) y espera al enlace. Se procesa en orden y sin duplicar.
CREATE TABLE IF NOT EXISTS outbox (
    id           bigserial PRIMARY KEY,
    clave        text NOT NULL UNIQUE,
    tipo         text NOT NULL,
    payload      jsonb NOT NULL,
    estado       text NOT NULL DEFAULT 'pendiente' CHECK (estado IN ('pendiente', 'procesado', 'error')),
    intentos     integer NOT NULL DEFAULT 0,
    creado_en    timestamptz NOT NULL DEFAULT now(),
    procesado_en timestamptz
);
CREATE INDEX IF NOT EXISTS outbox_pendientes_idx ON outbox (id) WHERE estado = 'pendiente';
