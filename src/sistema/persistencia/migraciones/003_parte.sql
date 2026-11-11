-- Parte de recorrida por voz (Entrega 1 · módulo A): adjuntos, partes, cada pregunta y borrador con su respuesta,
-- el parte confirmado (una fila por equipo y variable) y las llamadas al LLM.

-- Audio de la nota: se guarda su huella, no el contenido (la transcripción ya está en notas).
ALTER TABLE notas ADD COLUMN IF NOT EXISTS audio_bytes  integer;
ALTER TABLE notas ADD COLUMN IF NOT EXISTS audio_sha256 text;

-- Fotos (y el audio, si se quisiera) bajadas de la API de la planta. Las fotos se guardan enteras: son evidencia.
CREATE TABLE IF NOT EXISTS adjuntos (
    nota_id        text NOT NULL REFERENCES notas (id),
    url            text NOT NULL,
    tipo           text NOT NULL CHECK (tipo IN ('audio', 'foto')),
    bytes          integer,
    sha256         text,
    contenido      bytea,
    error          text,                              -- por qué no se pudo bajar
    descargado_en  timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (nota_id, url)
);

-- Estado del parte de cada nota: lo extraído, las filas actuales y en qué paso del diálogo está.
CREATE TABLE IF NOT EXISTS partes (
    nota_id            text PRIMARY KEY REFERENCES notas (id),
    ts                 timestamptz NOT NULL,          -- ts de la nota (reloj de la planta)
    recorrida_id       text NOT NULL,
    operador           text NOT NULL,
    estado             text NOT NULL DEFAULT 'pendiente'
                       CHECK (estado IN ('pendiente', 'preguntando', 'borrador', 'confirmado', 'sin_confirmar',
                                         'error')),
    extraccion         jsonb,                         -- Extraccion completa (filas, ambigüedades, sin interpretar)
    filas              jsonb NOT NULL DEFAULT '[]',   -- filas actuales (con fotos, alarma y atípico)
    mensaje_pendiente  text,                          -- MensajeTablet que espera respuesta
    n_preguntas        integer NOT NULL DEFAULT 0,
    n_borradores       integer NOT NULL DEFAULT 0,
    n_no_entendidos    integer NOT NULL DEFAULT 0,
    motivo             text,                          -- por qué quedó sin confirmar o en error
    metricas           jsonb NOT NULL DEFAULT '{}',
    creado_en          timestamptz NOT NULL DEFAULT now(),
    actualizado_en     timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS partes_abiertos_idx ON partes (estado)
    WHERE estado IN ('pendiente', 'preguntando', 'borrador');

-- Cada intento: pregunta, borrador o aviso publicado en sistema/tablet, y la respuesta del operador.
CREATE TABLE IF NOT EXISTS parte_mensajes (
    mensaje_id       text PRIMARY KEY,                -- id del MensajeTablet (idempotente)
    nota_id          text NOT NULL REFERENCES partes (nota_id),
    tipo             text NOT NULL CHECK (tipo IN ('pregunta', 'borrador', 'aviso')),
    n                integer NOT NULL,                -- número de pregunta o de borrador
    ts               timestamptz NOT NULL,            -- reloj de la planta
    texto            text NOT NULL,
    filas            jsonb NOT NULL DEFAULT '[]',
    opciones         jsonb NOT NULL DEFAULT '[]',
    ambiguedad       jsonb,                           -- qué se preguntó
    espera_respuesta boolean NOT NULL DEFAULT true,
    publicado_en     timestamptz NOT NULL DEFAULT now(),
    respuesta_id     text,
    respuesta_ts     timestamptz,
    respuesta_texto  text,
    resultado        text CHECK (resultado IN ('confirmo', 'corrigio', 'respondio', 'no_entendido', 'vencido')),
    interpretacion   jsonb,
    respondido_en    timestamptz
);
CREATE INDEX IF NOT EXISTS parte_mensajes_nota_idx ON parte_mensajes (nota_id, publicado_en);
CREATE INDEX IF NOT EXISTS parte_mensajes_pendientes_idx ON parte_mensajes (publicado_en)
    WHERE resultado IS NULL AND espera_respuesta;

-- El parte confirmado por el operador. Solo existe después de su aprobación.
CREATE TABLE IF NOT EXISTS partes_confirmados (
    id             text PRIMARY KEY,                  -- PARTE-{nota_id}
    nota_id        text NOT NULL UNIQUE REFERENCES notas (id),
    ts             timestamptz NOT NULL,              -- ts de la nota, no la hora de la máquina
    recorrida_id   text NOT NULL,
    operador       text NOT NULL,
    mensaje_id     text NOT NULL,                     -- el borrador que confirmó
    confirmado_ts  timestamptz NOT NULL,              -- reloj de la planta en la respuesta
    fotos_sin_fila jsonb NOT NULL DEFAULT '[]',
    creado_en      timestamptz NOT NULL DEFAULT now()
);

-- Una fila por equipo y variable (lo impone la clave primaria), con sus fotos.
CREATE TABLE IF NOT EXISTS parte_filas (
    parte_id     text NOT NULL REFERENCES partes_confirmados (id),
    n            integer NOT NULL,
    tag          text NOT NULL,
    variable     text NOT NULL,
    valor        double precision,
    unidad       text,
    valor_base   double precision,                    -- presiones en kg/cm2 (la unidad de los sensores)
    observacion  text,
    fotos        jsonb NOT NULL DEFAULT '[]',
    alarma       text CHECK (alarma IN ('alta', 'baja')),
    atipico      boolean NOT NULL DEFAULT false,
    origen       text NOT NULL,
    PRIMARY KEY (parte_id, tag, variable)
);
CREATE INDEX IF NOT EXISTS parte_filas_tag_idx ON parte_filas (tag, variable);

-- Cada llamada al LLM local: para el presupuesto, el costo y la auditoría.
CREATE TABLE IF NOT EXISTS llm_llamadas (
    id              bigserial PRIMARY KEY,
    nota_id         text,
    proposito       text NOT NULL,
    modelo          text NOT NULL,
    intento         integer NOT NULL,
    ok              boolean NOT NULL,
    tokens_entrada  integer NOT NULL DEFAULT 0,
    tokens_salida   integer NOT NULL DEFAULT 0,
    ms              integer NOT NULL DEFAULT 0,
    error           text,
    creado_en       timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS llm_llamadas_nota_idx ON llm_llamadas (nota_id);
