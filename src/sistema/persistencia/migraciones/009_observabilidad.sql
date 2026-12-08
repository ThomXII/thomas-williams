-- Entrega final (5.3): trazas por correlation ID, auditoría de cada decisión y métricas.

-- Spans terminados (los escribe el exportador del agente cada pocos segundos).
CREATE TABLE IF NOT EXISTS trazas (
    span_id      text PRIMARY KEY,
    traza_id     text NOT NULL,                 -- correlation ID: COR-<nota> / COR-<evento>
    padre_id     text,
    nombre       text NOT NULL,
    inicio       timestamptz NOT NULL,
    duracion_ms  double precision NOT NULL,
    estado       text NOT NULL,
    error        text,
    atributos    jsonb NOT NULL DEFAULT '{}'::jsonb
);
CREATE INDEX IF NOT EXISTS trazas_traza ON trazas (traza_id, inicio);
CREATE INDEX IF NOT EXISTS trazas_inicio ON trazas (inicio);

-- Auditoría: solo de agregado. Ni el agente ni nadie la modifica ni la borra (trigger).
CREATE TABLE IF NOT EXISTS auditoria (
    id               bigserial PRIMARY KEY,
    ts               timestamptz NOT NULL,
    accion           text NOT NULL,
    actor            text NOT NULL,
    objeto           text,
    resultado        text,
    correlacion_id   text,
    version          text,
    manifiesto_hash  text,
    detalle          jsonb NOT NULL DEFAULT '{}'::jsonb
);
CREATE INDEX IF NOT EXISTS auditoria_correlacion ON auditoria (correlacion_id, ts);
CREATE INDEX IF NOT EXISTS auditoria_accion ON auditoria (accion, ts);

CREATE OR REPLACE FUNCTION auditoria_inmutable() RETURNS trigger AS $$
BEGIN
    RAISE EXCEPTION 'auditoria es solo de agregado (% no permitido)', TG_OP;
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS auditoria_sin_cambios ON auditoria;
CREATE TRIGGER auditoria_sin_cambios BEFORE UPDATE OR DELETE ON auditoria
    FOR EACH ROW EXECUTE FUNCTION auditoria_inmutable();

-- Instantáneas de las métricas (una por minuto) para ver tendencias y verificar los SLO después.
CREATE TABLE IF NOT EXISTS metricas (
    ts       timestamptz PRIMARY KEY DEFAULT now(),
    version  text,
    datos    jsonb NOT NULL
);

-- Las trazas y las métricas son telemetría: se purgan a los 30 días (la auditoría no).
INSERT INTO politica_retencion (clase, dias, descripcion) VALUES
    ('telemetria', 30, 'Spans (trazas) e instantáneas de métricas: la auditoría no se purga')
ON CONFLICT (clase) DO NOTHING;

-- Versión del prompt de cada llamada al LLM (prompts versionados, manifiesto).
ALTER TABLE llm_llamadas ADD COLUMN IF NOT EXISTS prompt text;
