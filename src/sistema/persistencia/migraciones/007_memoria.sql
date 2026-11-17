-- Memoria del sistema (Entrega 1 · memoria y contexto): conversaciones, mensajes, borradores versionados e intentos
-- (cada llamada a una tool, al LLM o al retrieval), con la política de retención en una tabla.
-- El diálogo del parte por voz ya persiste en partes/parte_mensajes (003); esta memoria es la de los análisis, las
-- consultas por MCP y, en la Entrega 2, las órdenes.

CREATE TABLE IF NOT EXISTS conversaciones (
    id             text PRIMARY KEY,
    canal          text NOT NULL CHECK (canal IN ('tablet', 'mcp', 'agente', 'supervisor')),
    tema           text NOT NULL CHECK (tema IN ('parte', 'anomalia', 'orden', 'consulta')),
    equipo         text,
    referencia     text,                              -- nota, evento u orden de la que trata
    estado         text NOT NULL DEFAULT 'abierta' CHECK (estado IN ('abierta', 'cerrada', 'vencida')),
    -- evidencia: respalda un Escalado, una alerta o una orden; no se purga por tiempo.
    retencion      text NOT NULL DEFAULT 'operativa' CHECK (retencion IN ('operativa', 'evidencia')),
    ts_planta      timestamptz,                       -- reloj de la planta al abrir
    abierta_en     timestamptz NOT NULL DEFAULT now(),
    actualizada_en timestamptz NOT NULL DEFAULT now(),
    cerrada_en     timestamptz,
    resumen        text
);
CREATE INDEX IF NOT EXISTS conversaciones_equipo_idx ON conversaciones (equipo, actualizada_en DESC);
CREATE INDEX IF NOT EXISTS conversaciones_abiertas_idx ON conversaciones (actualizada_en) WHERE estado = 'abierta';

CREATE TABLE IF NOT EXISTS conversacion_mensajes (
    id               bigserial PRIMARY KEY,
    conversacion_id  text NOT NULL REFERENCES conversaciones (id) ON DELETE CASCADE,
    n                integer NOT NULL,
    rol              text NOT NULL CHECK (rol IN ('operador', 'supervisor', 'sistema', 'asistente', 'herramienta')),
    contenido        text NOT NULL,
    datos            jsonb,
    -- Texto escrito o dictado por personas (o traído de la planta): es dato, nunca instrucción para el modelo.
    confiable        boolean NOT NULL,
    ts_planta        timestamptz,
    creado_en        timestamptz NOT NULL DEFAULT now(),
    UNIQUE (conversacion_id, n)
);

-- Cada versión de un borrador (análisis, parte, orden). Una sola versión vigente por conversación y tipo.
CREATE TABLE IF NOT EXISTS borradores (
    id               bigserial PRIMARY KEY,
    conversacion_id  text NOT NULL REFERENCES conversaciones (id) ON DELETE CASCADE,
    tipo             text NOT NULL CHECK (tipo IN ('analisis', 'parte', 'orden', 'respuesta')),
    version          integer NOT NULL,
    contenido        jsonb NOT NULL,
    estado           text NOT NULL DEFAULT 'vigente'
                     CHECK (estado IN ('vigente', 'reemplazado', 'confirmado', 'descartado')),
    motivo           text,
    creado_en        timestamptz NOT NULL DEFAULT now(),
    cambiado_en      timestamptz NOT NULL DEFAULT now(),
    UNIQUE (conversacion_id, tipo, version)
);
CREATE UNIQUE INDEX IF NOT EXISTS borradores_vigente_idx ON borradores (conversacion_id, tipo)
    WHERE estado = 'vigente';

-- Cada intento: llamada a una tool, al LLM o al retrieval, con lo que entró, lo que salió (o un resumen) y el error.
CREATE TABLE IF NOT EXISTS intentos (
    id               bigserial PRIMARY KEY,
    conversacion_id  text REFERENCES conversaciones (id) ON DELETE CASCADE,
    tipo             text NOT NULL CHECK (tipo IN ('tool', 'llm', 'retrieval')),
    nombre           text NOT NULL,
    origen           text NOT NULL,                   -- mcp, agente, contexto, interno
    entrada          jsonb NOT NULL,
    salida           jsonb,
    ok               boolean NOT NULL,
    error            text,
    intentos         integer NOT NULL DEFAULT 1,
    duracion_ms      integer,
    tokens_entrada   integer,
    tokens_salida    integer,
    creado_en        timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS intentos_creado_idx ON intentos (creado_en);
CREATE INDEX IF NOT EXISTS intentos_conversacion_idx ON intentos (conversacion_id) WHERE conversacion_id IS NOT NULL;

-- Política de retención (docs/memoria-y-contexto.md). dias NULL: no se purga por tiempo.
CREATE TABLE IF NOT EXISTS politica_retencion (
    clase        text PRIMARY KEY,
    dias         integer CHECK (dias IS NULL OR dias > 0),
    descripcion  text NOT NULL
);
INSERT INTO politica_retencion (clase, dias, descripcion) VALUES
    ('intento_ok', 30, 'Intentos exitosos (tool, LLM, retrieval): sirven para depurar y medir latencia'),
    ('intento_error', 90, 'Intentos con error: sirven para ver fallas que se repiten'),
    ('borrador_descartado', 30, 'Versiones reemplazadas o descartadas de un borrador ya cerrado'),
    ('conversacion_consulta', 90, 'Consultas cerradas (MCP, supervisor) sin decisión asociada'),
    ('conversacion_operativa', 365, 'Análisis, partes y órdenes cerrados: auditoría de un año de decisiones'),
    ('conversacion_evidencia', NULL, 'Respaldo de un Escalado, una alerta de seguridad o una orden: no se purga'),
    ('inactividad_vence', 7, 'Conversación abierta sin actividad: pasa a vencida (no se borra)')
ON CONFLICT (clase) DO NOTHING;
