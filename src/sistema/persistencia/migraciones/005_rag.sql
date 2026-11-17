-- RAG documental (Entrega 1 · bloque RAG): documentos, fragmentos con metadatos y vigencia, términos para BM25 y
-- vectores de pgvector. Todo se indexa con `python -m sistema.ingesta` desde el corpus oficial; la búsqueda solo lee.
CREATE EXTENSION IF NOT EXISTS vector;
CREATE EXTENSION IF NOT EXISTS unaccent;

-- Español sin tildes: "válvula" y "valvula" (como se escribe en el campo) dan el mismo lexema.
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_ts_config WHERE cfgname = 'es_sin_tildes') THEN
        CREATE TEXT SEARCH CONFIGURATION es_sin_tildes (COPY = spanish);
        ALTER TEXT SEARCH CONFIGURATION es_sin_tildes
            ALTER MAPPING FOR hword, hword_part, word WITH unaccent, spanish_stem;
    END IF;
END $$;

-- Un documento del corpus (una revisión de un manual, el contrato, el historial de órdenes).
CREATE TABLE IF NOT EXISTS rag_documentos (
    id               text PRIMARY KEY,                -- "TX350-D", "historial"
    codigo           text,                            -- mismo código para todas las revisiones (MT-TX350-ES)
    titulo           text NOT NULL,
    revision         text,
    tipo             text NOT NULL,                   -- manual_fabricante, manual_operadora, contrato, historial
    emisor           text,
    fabricante       text,
    modelo           text,                            -- TX-350, FC-48 (manuales de fabricante)
    equipos          text[] NOT NULL DEFAULT '{}',    -- equipos de PIA-3 a los que aplica
    vigente          boolean NOT NULL,                -- lo que dice el índice oficial hoy
    vigente_desde    date,
    vigente_hasta    date,                            -- fecha en que lo reemplazó la revisión siguiente
    reemplaza        text,
    reemplazado_por  text,
    archivo_pdf      text,
    archivo_md       text,
    sha256           text NOT NULL,
    indexado_en      timestamptz NOT NULL DEFAULT now()
);

-- Un fragmento recuperable: una sección de un documento o una orden del historial. Su id es la cita.
CREATE TABLE IF NOT EXISTS rag_fragmentos (
    id                text PRIMARY KEY,               -- "TX350-D §3.2", "historial OT-25-0026"
    documento_id      text NOT NULL REFERENCES rag_documentos (id) ON DELETE CASCADE,
    numero            text NOT NULL,
    titulo            text NOT NULL,
    pagina            integer,
    capitulo          text,                           -- número del capítulo ("3" para §3.2)
    texto             text NOT NULL,                  -- texto original, el que se cita
    texto_busqueda    text NOT NULL,                  -- encabezado + texto (+ abreviaturas expandidas)
    equipos           text[] NOT NULL DEFAULT '{}',
    fabricante        text,
    modelo            text,
    revision          text,
    -- Vigencia del fragmento (puede ser más angosta que la del documento: la lista de precios del contrato
    -- anterior vale hasta el día en que empezó el nuevo). NULL = sin límite.
    vigente_desde     date,
    vigente_hasta     date,
    -- Si aplica a los equipos de PIA-3 en operación (otros modelos, opcionales, instalación, otras plantas: no).
    aplica            boolean NOT NULL DEFAULT true,
    motivo_no_aplica  text,
    solo_titulo       boolean NOT NULL DEFAULT false, -- encabezado de capítulo sin cuerpo
    fecha             date,                           -- órdenes: fecha del aviso
    tareas            text[] NOT NULL DEFAULT '{}',   -- órdenes: tareas
    sha256            text NOT NULL,                  -- del texto original: permite verificar una cita
    largo             integer NOT NULL DEFAULT 0,     -- cantidad de lexemas (BM25)
    tsv               tsvector NOT NULL,
    embedding         vector(768),
    modelo_embedding  text,
    huella_embedding  text,                           -- sha256 de (modelo, texto_busqueda): no re-embeber igual
    indexado_en       timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS rag_fragmentos_doc_idx ON rag_fragmentos (documento_id);
CREATE INDEX IF NOT EXISTS rag_fragmentos_equipos_idx ON rag_fragmentos USING gin (equipos);
CREATE INDEX IF NOT EXISTS rag_fragmentos_tsv_idx ON rag_fragmentos USING gin (tsv);
CREATE INDEX IF NOT EXISTS rag_fragmentos_embedding_idx ON rag_fragmentos USING hnsw (embedding vector_cosine_ops);

-- Frecuencia de cada lexema en cada fragmento: BM25 calculado en PostgreSQL (ts_rank no usa IDF).
CREATE TABLE IF NOT EXISTS rag_terminos (
    fragmento_id  text NOT NULL REFERENCES rag_fragmentos (id) ON DELETE CASCADE,
    lexema        text NOT NULL,
    tf            integer NOT NULL,
    PRIMARY KEY (lexema, fragmento_id)
);
CREATE INDEX IF NOT EXISTS rag_terminos_fragmento_idx ON rag_terminos (fragmento_id);
